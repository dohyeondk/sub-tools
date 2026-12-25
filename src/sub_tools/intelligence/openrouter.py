"""
OpenRouter provider.

OpenRouter's official Python SDK exposes async chat, speech-to-text, and
text-to-speech methods. Audio-capable chat models can return timestamped SRT
directly; dedicated speech-to-text models are also supported when their response
includes timestamped segments.
"""

import asyncio
import atexit
import base64
import os
import re
import subprocess
import tempfile
from typing import Any

import httpx
from openrouter import OpenRouter, errors
from openrouter.utils.retries import BackoffStrategy, RetryConfig

from ..config import config
from ..system.console import info
from ..system.file import resolve_audio_path
from .retry import backoff

DEFAULT_AUDIO_MODEL = "google/gemini-2.5-flash"
DEFAULT_TTS_MODEL = "openai/gpt-4o-mini-tts"
DEFAULT_TTS_VOICE = "alloy"

# These are hints rather than a closed model registry. OpenRouter adds models
# frequently, and --audio-model is available for a model with a new name.
AUDIO_MODEL_HINTS = (
    "audio",
    "gemini",
    "omni",
    "qwen2-audio",
    "qwen3-omni",
    "voxtral",
    "realtime",
)
TRANSCRIPTION_MODEL_HINTS = (
    "whisper",
    "transcrib",
    "parakeet",
    "moonshine",
    "canary",
    "speech-to-text",
    "stt",
)

# Keep requests reasonably sized for providers behind OpenRouter. Audio input
# is base64-encoded, so a 15 MB source remains a safe size for most contexts.
MAX_FILE_BYTES = 15 * 1024 * 1024
COMPRESS_BITRATE = "32k"
COMPRESS_SAMPLE_RATE = 16_000

_RETRYABLE_ERRORS = (
    httpx.NetworkError,
    httpx.TimeoutException,
    errors.NoResponseError,
    errors.TooManyRequestsResponseError,
    errors.RequestTimeoutResponseError,
    errors.InternalServerResponseError,
    errors.BadGatewayResponseError,
    errors.ServiceUnavailableResponseError,
    errors.EdgeNetworkTimeoutResponseError,
    errors.ProviderOverloadedResponseError,
)
_UNSUPPORTED_WAV_STATUS_CODES = frozenset({400, 422})
_FORMAT_ERROR_RE = re.compile(r"response_format|(?<![a-z])format(?![a-z])|\bwav\b")

usage: dict[str, dict] = {}
_send_files: dict[str, tuple[str, str]] = {}
_audio_cache: dict[str, tuple[str, str]] = {}
_temp_files: set[str] = set()
_mp3_fallback_models: set[str] = set()


def _remove_temp_file(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass
    _temp_files.discard(path)


def cleanup_temp_files() -> None:
    """Remove tracked temporary audio files and clear cache entries referencing them."""
    removed = set(_temp_files)
    for path in list(removed):
        _remove_temp_file(path)
    if not removed:
        return
    stale_keys = [
        key for key, (send_path, _) in _send_files.items() if send_path in removed
    ]
    for key in stale_keys:
        _send_files.pop(key, None)
        _audio_cache.pop(key, None)


atexit.register(cleanup_temp_files)


def accepts_audio() -> bool:
    """Whether the selected model is likely to accept chat audio input."""
    model = _model_leaf(config.model)
    return _has_hint(model, AUDIO_MODEL_HINTS) and not uses_transcription_api(
        config.model
    )


def can_transcribe_audio() -> bool:
    """OpenRouter provides chat-audio and dedicated speech-to-text routes."""
    return True


def uses_transcription_api(model: str) -> bool:
    """Whether a model looks like a dedicated OpenRouter STT model."""
    return _has_hint(_model_leaf(model), TRANSCRIPTION_MODEL_HINTS)


def generation_model(with_audio: bool) -> str:
    """Choose the configured model or an audio model for an audio request."""
    if with_audio and uses_transcription_api(config.model):
        return config.model
    if with_audio and not accepts_audio():
        return config.audio_model or DEFAULT_AUDIO_MODEL
    return config.model


def prepare_audio() -> tuple[str, str]:
    """Read and base64-encode the configured audio file once."""
    path = resolve_audio_path()
    if path not in _audio_cache:
        send_path, extension = _send_file()
        with open(send_path, "rb") as audio:
            data = base64.b64encode(audio.read()).decode("ascii")
        _audio_cache[path] = (data, extension)
    return _audio_cache[path]


async def generate(
    system_instruction: str,
    text: str | None = None,
    with_audio: bool = True,
    thinking_level: str | None = None,
) -> str | None:
    """Ask one OpenRouter model for subtitles, retrying only transient failures."""
    model = generation_model(with_audio)
    if with_audio and model != config.model:
        info(f"{config.model} cannot hear audio; listening with {model}")

    if with_audio and uses_transcription_api(model):
        return await _transcribe_via_api(model)

    content: str | list[dict[str, Any]]
    if with_audio:
        data, audio_format = prepare_audio()
        content = [
            {
                "type": "input_audio",
                "input_audio": {"data": data, "format_": audio_format},
            }
        ]
        if text:
            content.append({"type": "text", "text": text})
    else:
        content = text or ""

    attempts = max(1, config.retry)
    async with _client() as client:
        for attempt in range(attempts):
            try:
                response = await client.chat.send_async(
                    model=model,
                    messages=[
                        {"role": "system", "content": system_instruction},
                        {"role": "user", "content": content},
                    ],
                    stream=False,
                )
                _record_usage(model, response.usage)
                choices = getattr(response, "choices", None)
                if not choices:
                    return None
                return _message_text(choices[0].message)
            except _RETRYABLE_ERRORS:
                if attempt < attempts - 1:
                    await asyncio.sleep(backoff(attempt))
                    continue
                raise

    return None


async def _transcribe_via_api(model: str) -> str | None:
    """Use OpenRouter's SDK STT endpoint and preserve returned segments."""
    send_path, _ = _send_file()
    attempts = max(1, config.retry)
    async with _client() as client:
        for attempt in range(attempts):
            try:
                with open(send_path, "rb") as audio:
                    result = await client.stt.create_transcription_multipart_async(
                        file={
                            "file_name": os.path.basename(send_path),
                            "content": audio,
                        },
                        model=model,
                        language=config.source_language,
                        response_format="verbose_json",
                        timestamp_granularities=["segment"],
                    )
                _record_transcription_usage(model, result.usage)
                if result.segments:
                    return _segments_to_srt(result.segments)
                # Non-OpenAI-compatible STT providers may return text only. Returning it
                # lets the shared validation loop explain that timestamped SRT is required
                # instead of silently inventing timings.
                return result.text
            except _RETRYABLE_ERRORS:
                if attempt < attempts - 1:
                    await asyncio.sleep(backoff(attempt))
                    continue
                raise

    return None


async def speak(text: str, language: str) -> bytes:
    """Generate speech through OpenRouter's TTS endpoint."""
    model = config.tts_model or DEFAULT_TTS_MODEL
    voice = config.tts_voice or DEFAULT_TTS_VOICE
    response_format = "mp3" if model in _mp3_fallback_models else "wav"

    async with _client() as client:
        try:
            response = await client.tts.create_speech_async(
                model=model,
                input=text,
                voice=voice,
                response_format=response_format,
            )
        except Exception as error:
            if response_format != "wav" or not _is_unsupported_wav_error(error):
                raise
            if model not in _mp3_fallback_models:
                info(
                    f"{model} rejected WAV TTS output; falling back to MP3 for remaining cues"
                )
                _mp3_fallback_models.add(model)
            response = await client.tts.create_speech_async(
                model=model,
                input=text,
                voice=voice,
                response_format="mp3",
            )
        await response.aread()
        data = response.content

    bucket = _bucket(model)
    bucket["requests"] += 1
    bucket["tts_characters"] += len(text)
    return data


def _is_unsupported_wav_error(error: BaseException) -> bool:
    """Whether an error indicates the SDK or provider rejected WAV output."""
    if isinstance(error, ValueError):
        detail = str(error)
    elif (
        isinstance(error, errors.OpenRouterError)
        and error.status_code in _UNSUPPORTED_WAV_STATUS_CODES
    ):
        detail = f"{error.message} {error.body}"
    else:
        return False
    return bool(_FORMAT_ERROR_RE.search(detail.lower()))


def _client() -> OpenRouter:
    return OpenRouter(
        api_key=config.api_key,
        http_referer="https://github.com/dohyeondk/sub-tools",
        x_open_router_title="sub-tools",
        retry_config=RetryConfig("none", BackoffStrategy(0, 0, 1.0, 0), False),
    )


def _model_leaf(model: str) -> str:
    return model.rsplit("/", 1)[-1].lower()


def _has_hint(model: str, hints: tuple[str, ...]) -> bool:
    return any(hint in model for hint in hints)


def _send_file() -> tuple[str, str]:
    path = resolve_audio_path()
    if path not in _send_files:
        send_path, extension = path, _extension(path)
        if os.path.getsize(path) > MAX_FILE_BYTES:
            send_path = _compress(path)
            extension = "mp3"
            if os.path.getsize(send_path) > MAX_FILE_BYTES:
                _remove_temp_file(send_path)
                raise RuntimeError(
                    f"{path} is still too large for OpenRouter audio input after "
                    f"re-encoding at {COMPRESS_BITRATE}bit/s"
                )
        _send_files[path] = (send_path, extension)
    return _send_files[path]


def _extension(path: str) -> str:
    return os.path.splitext(path)[1].lstrip(".").lower() or "mp3"


def _compress(path: str) -> str:
    fd, compressed = tempfile.mkstemp(suffix=".mp3")
    os.close(fd)
    _temp_files.add(compressed)
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        path,
        "-ac",
        "1",
        "-ar",
        str(COMPRESS_SAMPLE_RATE),
        "-b:a",
        COMPRESS_BITRATE,
        compressed,
    ]
    try:
        subprocess.run(cmd, check=True, capture_output=True)
    except (subprocess.CalledProcessError, FileNotFoundError) as error:
        _remove_temp_file(compressed)
        stderr = (
            error.stderr.decode(errors="replace")
            if getattr(error, "stderr", None)
            else str(error)
        )
        raise RuntimeError(
            f"Failed to compress {path} for OpenRouter audio input: {stderr}"
        )
    return compressed


def _message_text(message) -> str | None:
    content = getattr(message, "content", None)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
            elif isinstance(getattr(item, "text", None), str):
                parts.append(item.text)
        return "".join(parts) or None
    return None


def _segments_to_srt(segments: list[Any]) -> str:
    cues = []
    for segment in segments:
        start_seconds = float(_field(segment, "start", 0))
        end_seconds = float(_field(segment, "end", start_seconds))
        start = _timestamp(start_seconds)
        end = _timestamp(end_seconds)
        text = str(_field(segment, "text", "")).strip()
        if text:
            cues.append(f"{len(cues) + 1}\n{start} --> {end}\n{text}\n")
    return "\n".join(cues)


def _field(value: Any, name: str, default: Any = None) -> Any:
    if isinstance(value, dict):
        return value.get(name, default)
    return getattr(value, name, default)


def _timestamp(seconds: float) -> str:
    milliseconds = max(0, round(seconds * 1000))
    hours, remainder = divmod(milliseconds, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    seconds, milliseconds = divmod(remainder, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{milliseconds:03d}"


def _bucket(model: str) -> dict:
    return usage.setdefault(
        model,
        {
            "requests": 0,
            "input_tokens": 0,
            "audio_input_tokens": 0,
            "output_tokens": 0,
            "tts_characters": 0,
            "transcribe_seconds": 0,
        },
    )


def _record_usage(model: str, response_usage) -> None:
    if not response_usage:
        return
    bucket = _bucket(model)
    bucket["requests"] += 1
    bucket["input_tokens"] += (
        getattr(response_usage, "prompt_tokens", 0)
        or getattr(response_usage, "input_tokens", 0)
        or 0
    )
    bucket["output_tokens"] += (
        getattr(response_usage, "completion_tokens", 0)
        or getattr(response_usage, "output_tokens", 0)
        or 0
    )
    details = getattr(response_usage, "prompt_tokens_details", None)
    if details and getattr(details, "audio_tokens", None):
        bucket["audio_input_tokens"] += details.audio_tokens


def _record_transcription_usage(model: str, response_usage: Any) -> None:
    bucket = _bucket(model)
    bucket["requests"] += 1
    if response_usage:
        bucket["input_tokens"] += _field(response_usage, "input_tokens", 0) or 0
        bucket["output_tokens"] += _field(response_usage, "output_tokens", 0) or 0
        bucket["transcribe_seconds"] += _field(response_usage, "seconds", 0) or 0
