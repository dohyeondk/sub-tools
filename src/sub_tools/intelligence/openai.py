"""
OpenAI provider: one subtitle request, one text-to-speech request.

Selected by naming an OpenAI model, e.g. --model gpt-5.6-luna. Text models
cannot hear audio, so requests that need it are routed to an audio model
(whisper-1 unless --audio-model says otherwise) while the selected model
keeps the text-only work, such as translation.

The audio is inlined into each request as base64 rather than uploaded, so
recordings that would blow the request cap are first re-encoded at a speech
bitrate; that keeps roughly an hour of audio within one call.
"""

import asyncio
import atexit
import io
import os
from pathlib import Path
from typing import Any

import openai
from openai import AsyncOpenAI

from ..config import config
from ..system.console import info
from ..system.file import resolve_audio_path
from . import audio_input
from .retry import backoff
from .usage import usage_bucket

DEFAULT_AUDIO_MODEL = "whisper-1"
DEFAULT_TTS_MODEL = "gpt-4o-mini-tts"
DEFAULT_TTS_VOICE = "alloy"

# Model families that accept audio input in chat; everything else is text-only.
AUDIO_MODEL_PREFIXES = (
    "gpt-audio",
    "gpt-4o-audio",
    "gpt-4o-mini-audio",
)

# Model families served by the dedicated transcription endpoint, which returns
# SRT directly. Chat audio models (gpt-audio-*) can follow instructions but
# stop transcribing partway through long recordings; the purpose-built ASR
# models do not.
TRANSCRIPTION_API_PREFIXES = ("whisper", "gpt-4o-transcribe", "gpt-4o-mini-transcribe")

# The API caps inlined audio at 20 MB. Base64 grows data by a third, so the
# file itself must stay under this for the request to fit.
MAX_FILE_BYTES = audio_input.MAX_FILE_BYTES

# Mono speech at this rate stays intelligible to the model and fits about an
# hour of audio under the cap (32 kbit/s ≈ 14.4 MB/hour).
COMPRESS_BITRATE = audio_input.COMPRESS_BITRATE
COMPRESS_SAMPLE_RATE = audio_input.COMPRESS_SAMPLE_RATE

# Token and character counts per model, for cost accounting. TTS is billed by
# input character, not by returned audio.
usage: dict[str, dict] = {}

_audio_cache: dict[str, tuple[str, str]] = {}
_clients: dict[
    tuple[str | None, int], tuple[asyncio.AbstractEventLoop, AsyncOpenAI]
] = {}


def _prune_closed_clients() -> None:
    """Drop cached clients bound to event loops that have already closed."""
    for key, (loop, _client) in list(_clients.items()):
        if loop.is_closed():
            _clients.pop(key, None)


def _get_client() -> AsyncOpenAI:
    """Return a reusable AsyncOpenAI client for the current event loop and API key."""
    loop = asyncio.get_running_loop()
    _prune_closed_clients()
    key = (config.api_key, id(loop))
    entry = _clients.get(key)
    if entry is not None and entry[0] is loop:
        return entry[1]
    client = AsyncOpenAI(api_key=config.api_key)
    _clients[key] = (loop, client)
    return client


async def close_clients() -> None:
    """Close cached clients for the current event loop and prune closed loops."""
    current_loop = asyncio.get_running_loop()
    to_close: list[AsyncOpenAI] = []
    for key, (loop, client) in list(_clients.items()):
        if loop.is_closed():
            _clients.pop(key, None)
        elif loop is current_loop:
            _clients.pop(key, None)
            to_close.append(client)
    for client in to_close:
        await client.close()


def reset_clients() -> None:
    """Clear the cached client registry without closing underlying transports."""
    _clients.clear()


def accepts_audio() -> bool:
    """
    Whether the selected model can hear audio itself.
    """
    return config.model.lower().startswith(AUDIO_MODEL_PREFIXES)


def can_transcribe_audio() -> bool:
    """OpenAI has either chat-audio or dedicated transcription routes."""
    return True


def uses_transcription_api(model: str) -> bool:
    """
    Whether a model is served by the dedicated transcription endpoint.
    """
    return model.lower().startswith(TRANSCRIPTION_API_PREFIXES)


def generation_model(with_audio: bool) -> str:
    """
    The model a request should go to: audio requests from a text-only model
    are routed to the audio model.
    """
    if with_audio and uses_transcription_api(config.model):
        return config.model
    if with_audio and not accepts_audio():
        return config.audio_model or DEFAULT_AUDIO_MODEL
    return config.model


_send_files: dict[str, tuple[str, str]] = {}
_temp_files: set[str] = set()


def _remove_temp_file(path: str) -> None:
    """
    Delete a temporary audio file if it still exists and stop tracking it.
    """
    audio_input.remove_temp_file(path, _temp_files)


def cleanup_temp_files() -> None:
    """
    Remove tracked temporary files and clear cache entries referencing them.
    """
    audio_input.cleanup_temp_files(_temp_files, _send_files, _audio_cache)


atexit.register(cleanup_temp_files)


def _send_file() -> tuple[str, str]:
    """
    The file to actually send, as (path, format).

    Files too large to send are re-encoded for speech first; only a file that
    stays oversized after that is refused.
    """
    return audio_input.resolve_send_file(
        resolve_audio_path(),
        provider_name="OpenAI",
        send_files=_send_files,
        temp_files=_temp_files,
        max_file_bytes=MAX_FILE_BYTES,
        compress_fn=_compress,
        oversized_hint=(
            "; the cap allows about an hour of speech. "
            "Use a Gemini model for this file."
        ),
    )


def prepare_audio() -> tuple[str, str]:
    """
    Read and base64-encode the configured audio file once, returning (data, format).
    """
    return audio_input.encode_audio(
        resolve_audio_path(),
        audio_cache=_audio_cache,
        send_file_fn=_send_file,
    )


def _extension(path: str) -> str:
    return audio_input.extension(path)


def _whisper_language(language: str | None) -> str | None:
    """
    Normalize a BCP-47 language tag (e.g. en-US) to its primary ISO 639-1 subtag.
    """
    if not language:
        return None
    primary = language.strip().replace("_", "-").split("-", 1)[0].lower()
    return primary or None


def _compress(path: str) -> str:
    """
    Re-encode the audio as mono low-bitrate MP3 so it fits in one request.
    """
    return audio_input.compress(
        path,
        provider_name="OpenAI",
        temp_files=_temp_files,
    )


async def generate(
    system_instruction: str,
    text: str | None = None,
    with_audio: bool = True,
    thinking_level: str | None = None,
) -> str | None:
    """
    Ask the model once for subtitles, retrying only transient failures.
    """
    model = generation_model(with_audio)
    if with_audio and model != config.model:
        info(f"{config.model} cannot hear audio; listening with {model}")

    if with_audio and uses_transcription_api(model):
        return await _transcribe_via_api(model)

    content: list[dict[str, Any]] = []
    if with_audio:
        data, audio_format = prepare_audio()
        content.append(
            {
                "type": "input_audio",
                "input_audio": {"data": data, "format": audio_format},
            }
        )
    if text:
        content.append({"type": "text", "text": text})

    kwargs: dict[str, Any] = {"modalities": ["text"]} if with_audio else {}

    retries = max(1, config.retry)
    client = _get_client()
    for attempt in range(retries):
        try:
            messages: Any = [
                {"role": "system", "content": system_instruction},
                {"role": "user", "content": content},
            ]
            response = await client.chat.completions.create(
                model=model,
                messages=messages,
                **kwargs,
            )
            _record_usage(model, response.usage)
            if not response.choices:
                return None
            return response.choices[0].message.content

        except (
            openai.RateLimitError,
            openai.InternalServerError,
            openai.APIConnectionError,
            openai.APITimeoutError,
        ) as e:
            if attempt < retries - 1:
                await asyncio.sleep(backoff(attempt))
                continue
            raise e

    return None


async def _transcribe_via_api(model: str) -> str | None:
    """
    Transcribe through the dedicated endpoint, which answers in SRT directly.

    The endpoint is billed by audio minute, so seconds are tallied instead of
    tokens.
    """
    from ..media.converter import audio_duration

    send_path, _ = _send_file()
    language = _whisper_language(config.source_language)
    audio_bytes = await asyncio.to_thread(Path(send_path).read_bytes)
    filename = os.path.basename(send_path)
    retries = max(1, config.retry)

    client = _get_client()
    for attempt in range(retries):
        try:
            transcribe_kwargs: dict[str, Any] = {
                "model": model,
                "file": (filename, io.BytesIO(audio_bytes)),
                "response_format": "srt",
            }
            if language is not None:
                transcribe_kwargs["language"] = language
            result = await client.audio.transcriptions.create(**transcribe_kwargs)
            bucket = usage_bucket(usage, model, transcribe_seconds=0)
            bucket["requests"] += 1
            bucket["transcribe_seconds"] += audio_duration(resolve_audio_path()) or 0
            return result if isinstance(result, str) else getattr(result, "text", None)

        except (
            openai.RateLimitError,
            openai.InternalServerError,
            openai.APIConnectionError,
            openai.APITimeoutError,
        ) as e:
            if attempt < retries - 1:
                await asyncio.sleep(backoff(attempt))
                continue
            raise e

    return None


async def speak(text: str, language: str) -> bytes:
    """
    Turn one piece of text into speech, returned as WAV bytes.
    """
    model = config.tts_model or DEFAULT_TTS_MODEL
    kwargs: dict[str, Any] = {
        "model": model,
        "voice": config.tts_voice or DEFAULT_TTS_VOICE,
        "input": text,
        "response_format": "wav",
    }
    if not model.lower().startswith("tts-1"):
        kwargs["instructions"] = (
            f"Speak naturally in {language}, matching the pace of subtitles."
        )

    client = _get_client()
    response = await client.audio.speech.create(**kwargs)
    data = response.read()

    bucket = usage_bucket(usage, model, transcribe_seconds=0)
    bucket["requests"] += 1
    bucket["tts_characters"] += len(text)
    return data


def _record_usage(model: str, response_usage) -> None:
    if not response_usage:
        return
    bucket = usage_bucket(usage, model, transcribe_seconds=0)
    bucket["requests"] += 1
    bucket["input_tokens"] += response_usage.prompt_tokens or 0
    bucket["output_tokens"] += response_usage.completion_tokens or 0
    details = getattr(response_usage, "prompt_tokens_details", None)
    if details and getattr(details, "audio_tokens", None):
        bucket["audio_input_tokens"] += details.audio_tokens
