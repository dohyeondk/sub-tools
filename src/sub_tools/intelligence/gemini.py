"""
Gemini provider: one subtitle request, one text-to-speech request.

The prompting, repair, and validation loop lives in pipeline.py; this module
only talks to the API.
"""

import asyncio
import atexit
from datetime import datetime, timezone
import io
import os
import time
import wave
from typing import Optional

from google import genai
from google.api_core import exceptions as google_exceptions
from google.genai import errors as genai_errors
from google.genai import types

from ..config import config
from ..system.file import resolve_audio_path
from .retry import backoff

DEFAULT_TTS_MODEL = "gemini-2.5-flash-preview-tts"
DEFAULT_TTS_VOICE = "Sadaltager"

# The TTS endpoint returns raw PCM at this shape.
TTS_SAMPLE_RATE = 24_000

RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
FILE_POLL_INTERVAL_SECONDS = 1.0
FILE_POLL_TIMEOUT_SECONDS = 120.0

# Token and character counts per model, for cost accounting. TTS characters
# are tracked because that is what pricing quotes.
usage: dict[str, dict] = {}

_clients: dict[str | None, genai.Client] = {}
_uploaded_files: dict[tuple[str, int, int], types.File] = {}
_uploaded_api_keys: dict[tuple[str, int, int], str | None] = {}


def _get_client(api_key: str | None = None) -> genai.Client:
    """
    Return a cached Gemini client for the given (or configured) API key.
    """
    key = config.api_key if api_key is None else api_key
    client = _clients.get(key)
    if client is None:
        client = genai.Client(api_key=key)
        _clients[key] = client
    return client


def reset_clients() -> None:
    """
    Clear cached Gemini SDK clients.
    """
    _clients.clear()


def _delete_remote_file(client: genai.Client, file_obj: types.File) -> None:
    """
    Delete a remote Gemini file if it has a name, ignoring cleanup errors.
    """
    name = getattr(file_obj, "name", None)
    if not name:
        return
    try:
        client.files.delete(name=name)
    except Exception:
        pass


def cleanup_uploaded_files() -> None:
    """
    Delete tracked uploaded remote files and clear the upload cache.
    """
    for key, uploaded in list(_uploaded_files.items()):
        api_key = _uploaded_api_keys.get(key, config.api_key)
        _delete_remote_file(_get_client(api_key), uploaded)
    _uploaded_files.clear()
    _uploaded_api_keys.clear()


atexit.register(cleanup_uploaded_files)


def _is_expired(file_obj: types.File) -> bool:
    """
    Return whether a cached Gemini file upload has reached its expiration time.
    """
    expiration_time = getattr(file_obj, "expiration_time", None)
    if expiration_time is None:
        return False
    if isinstance(expiration_time, str):
        try:
            expiration_time = datetime.fromisoformat(
                expiration_time.replace("Z", "+00:00")
            )
        except ValueError:
            return False
    if not isinstance(expiration_time, datetime):
        return False
    if expiration_time.tzinfo is None:
        expiration_time = expiration_time.replace(tzinfo=timezone.utc)
    return expiration_time <= datetime.now(timezone.utc)


def _file_state_name(file_obj: types.File) -> str | None:
    """
    Normalize a Gemini File.state (enum or string) to an uppercase name.
    """
    state = getattr(file_obj, "state", None)
    if state is None:
        return None
    if isinstance(state, str):
        return state.upper()
    name = getattr(state, "name", None)
    return name.upper() if isinstance(name, str) else str(state).upper()


def _wait_for_file_active(client: genai.Client, uploaded: types.File) -> types.File:
    """
    Poll an uploaded Gemini file until it leaves PROCESSING state.
    """
    state = _file_state_name(uploaded)
    deadline = time.monotonic() + FILE_POLL_TIMEOUT_SECONDS

    while state == "PROCESSING":
        name = getattr(uploaded, "name", None)
        if not name:
            raise RuntimeError(
                "Gemini uploaded file is PROCESSING but has no resource name to poll."
            )
        if time.monotonic() >= deadline:
            raise RuntimeError(
                f"Timed out waiting for Gemini file {name!r} to become ACTIVE."
            )
        time.sleep(FILE_POLL_INTERVAL_SECONDS)
        uploaded = client.files.get(name=name)
        state = _file_state_name(uploaded)

    if state == "FAILED":
        name = getattr(uploaded, "name", None)
        error = getattr(uploaded, "error", None)
        detail = f": {error}" if error else ""
        raise RuntimeError(f"Gemini failed to process uploaded file {name!r}{detail}")

    return uploaded


def _is_retryable_error(error: Exception) -> bool:
    """
    Return whether an error represents a transient Gemini failure worth retrying.
    """
    if isinstance(
        error,
        (
            google_exceptions.ResourceExhausted,
            google_exceptions.ServiceUnavailable,
            TimeoutError,
            ConnectionError,
        ),
    ):
        return True
    if isinstance(error, genai_errors.APIError):
        return getattr(error, "code", None) in RETRYABLE_STATUS_CODES
    return False


def accepts_audio() -> bool:
    """
    Gemini generation models hear audio natively.
    """
    return True


def can_transcribe_audio() -> bool:
    """Gemini generation models accept audio input natively."""
    return True


def prepare_audio() -> types.File:
    """
    Upload the configured audio file once and reuse it while unchanged and unexpired.
    """
    path = resolve_audio_path()
    stat = os.stat(path)
    cache_key = (os.path.abspath(path), stat.st_size, stat.st_mtime_ns)
    cached = _uploaded_files.get(cache_key)
    if cached is not None:
        if not _is_expired(cached):
            return cached
        _uploaded_files.pop(cache_key, None)
        _uploaded_api_keys.pop(cache_key, None)

    api_key = config.api_key
    client = _get_client(api_key)
    uploaded = client.files.upload(file=path)
    try:
        uploaded = _wait_for_file_active(client, uploaded)
    except BaseException:
        _delete_remote_file(client, uploaded)
        raise
    _uploaded_files[cache_key] = uploaded
    _uploaded_api_keys[cache_key] = api_key
    return uploaded


async def generate(
    system_instruction: str,
    text: Optional[str] = None,
    with_audio: bool = True,
    thinking_level: str | None = None,
) -> Optional[str]:
    """
    Ask Gemini once for subtitles, retrying only transient server-side failures.

    ``thinking_level`` is selected by the pipeline per task: transcription
    defaults to HIGH for timing quality, while translation defaults to LOW.
    """
    client = _get_client()

    parts = [prepare_audio()] if with_audio else []
    if text:
        parts.append(types.Part.from_text(text=text))

    retries = max(1, config.retry)
    for attempt in range(retries):
        try:
            response = await client.aio.models.generate_content(
                model=config.model,
                contents=parts,
                config=types.GenerateContentConfig(
                    system_instruction=system_instruction,
                    thinking_config=types.ThinkingConfig(
                        include_thoughts=False,
                        thinking_level=_thinking_level(thinking_level or "high"),
                    ),
                ),
            )
            _record_usage(response)
            return response.text

        except Exception as e:
            if _is_retryable_error(e) and attempt < retries - 1:
                await asyncio.sleep(backoff(attempt))
                continue
            raise

    return None


def _thinking_level(value: str) -> types.ThinkingLevel:
    """
    Convert the CLI/config value to the installed SDK enum.

    google-genai 1.52 exposes LOW and HIGH for the Gemini models used here.
    Keep this conversion at the provider boundary so the rest of the pipeline
    remains provider-agnostic.
    """
    try:
        return types.ThinkingLevel[value.upper()]
    except KeyError as error:
        raise ValueError(f"Unsupported Gemini thinking level: {value!r}") from error


async def speak(text: str, language: str) -> bytes:
    """
    Turn one piece of text into speech, returned as WAV bytes.
    """
    client = _get_client()

    voice = config.tts_voice or DEFAULT_TTS_VOICE
    response = await client.aio.models.generate_content(
        model=config.tts_model or DEFAULT_TTS_MODEL,
        contents=text,
        config=types.GenerateContentConfig(
            response_modalities=["AUDIO"],
            speech_config=types.SpeechConfig(
                voice_config=types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=voice),
                ),
            ),
        ),
    )

    model = config.tts_model or DEFAULT_TTS_MODEL
    bucket = _bucket(model)
    bucket["requests"] += 1
    bucket["tts_characters"] += len(text)
    meta = getattr(response, "usage_metadata", None)
    if meta and meta.candidates_token_count:
        bucket["tts_output_tokens"] += meta.candidates_token_count

    candidates = getattr(response, "candidates", None) or []
    if not candidates:
        raise RuntimeError("Gemini TTS response contained no candidates.")
    content = getattr(candidates[0], "content", None)
    parts = getattr(content, "parts", None) or []
    if not parts:
        raise RuntimeError("Gemini TTS response contained no content parts.")
    inline_data = getattr(parts[0], "inline_data", None)
    pcm = getattr(inline_data, "data", None)
    if not pcm:
        raise RuntimeError("Gemini TTS response contained no inline audio data.")
    return _pcm_to_wav(pcm)


def _bucket(model: str) -> dict:
    return usage.setdefault(
        model,
        {
            "requests": 0,
            "input_tokens": 0,
            "audio_input_tokens": 0,
            "output_tokens": 0,
            "tts_characters": 0,
            "tts_output_tokens": 0,
        },
    )


def _record_usage(response) -> None:
    meta = getattr(response, "usage_metadata", None)
    if not meta:
        return
    bucket = _bucket(config.model)
    bucket["requests"] += 1
    bucket["input_tokens"] += meta.prompt_token_count or 0
    bucket["output_tokens"] += (meta.candidates_token_count or 0) + (
        meta.thoughts_token_count or 0
    )
    for detail in meta.prompt_tokens_details or []:
        if detail.modality == types.MediaModality.AUDIO:
            bucket["audio_input_tokens"] += detail.token_count or 0


def _pcm_to_wav(pcm: bytes) -> bytes:
    """
    Wrap the raw 16-bit mono PCM that the TTS endpoint returns in a WAV header.
    """
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(TTS_SAMPLE_RATE)
        wav.writeframes(pcm)
    return buffer.getvalue()
