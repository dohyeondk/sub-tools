import asyncio
from datetime import datetime, timedelta, timezone
import io
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import wave

from google.api_core import exceptions as google_exceptions
from google.genai import errors as genai_errors
from google.genai import types
import pytest

from sub_tools.config import config
from sub_tools.intelligence import gemini


@pytest.fixture(autouse=True)
def reset_gemini_state(monkeypatch):
    gemini.reset_clients()
    gemini._uploaded_files.clear()
    gemini._uploaded_api_keys.clear()
    gemini.usage.clear()
    monkeypatch.setattr(config, "gemini_api_key", "test-key")
    monkeypatch.setattr(config, "model", "gemini-3.8-flash")
    monkeypatch.setattr(config, "tts_model", None)
    monkeypatch.setattr(config, "tts_voice", None)
    monkeypatch.setattr(config, "retry", 3)
    yield
    gemini.reset_clients()
    gemini._uploaded_files.clear()
    gemini._uploaded_api_keys.clear()
    gemini.usage.clear()


def _fake_client(generate_content=None):
    client = MagicMock()
    client.aio.models.generate_content = generate_content or AsyncMock()
    return client


def _api_error(code: int, message: str = "error") -> genai_errors.APIError:
    return genai_errors.APIError(code, {"error": {"message": message}})


def test_generate_omits_tools_and_thoughts_from_config(monkeypatch):
    generate_content = AsyncMock(
        return_value=SimpleNamespace(text="1\n00:00:00,000 --> 00:00:01,000\nHi\n")
    )
    fake_client = _fake_client(generate_content)
    fake_audio = object()

    monkeypatch.setattr(config, "retry", 1)
    monkeypatch.setattr(gemini.genai, "Client", MagicMock(return_value=fake_client))
    monkeypatch.setattr(gemini, "prepare_audio", MagicMock(return_value=fake_audio))

    result = asyncio.run(
        gemini.generate(
            system_instruction="Transcribe audio.",
            text="Please output SRT.",
            with_audio=True,
            thinking_level="high",
        )
    )

    assert result == "1\n00:00:00,000 --> 00:00:01,000\nHi\n"
    generate_content.assert_awaited_once()
    call_kwargs = generate_content.call_args.kwargs
    gen_config = call_kwargs["config"]
    assert isinstance(gen_config, types.GenerateContentConfig)
    assert gen_config.tools is None
    assert gen_config.thinking_config is not None
    assert gen_config.thinking_config.include_thoughts is not True
    assert gen_config.thinking_config.include_thoughts is False


def test_generate_attempts_once_when_retry_is_zero(monkeypatch):
    generate_content = AsyncMock(return_value=SimpleNamespace(text="ok"))
    monkeypatch.setattr(config, "retry", 0)
    monkeypatch.setattr(
        gemini.genai, "Client", MagicMock(return_value=_fake_client(generate_content))
    )

    result = asyncio.run(gemini.generate("sys", text="hi", with_audio=False))

    assert result == "ok"
    assert generate_content.await_count == 1


@pytest.mark.parametrize("code", [429, 500, 502, 503, 504])
def test_generate_retries_retryable_api_error_codes(monkeypatch, code):
    generate_content = AsyncMock(
        side_effect=[_api_error(code), SimpleNamespace(text="recovered")]
    )
    sleep = AsyncMock()
    monkeypatch.setattr(gemini.asyncio, "sleep", sleep)
    monkeypatch.setattr(config, "retry", 2)
    monkeypatch.setattr(
        gemini.genai, "Client", MagicMock(return_value=_fake_client(generate_content))
    )

    result = asyncio.run(gemini.generate("sys", text="hi", with_audio=False))

    assert result == "recovered"
    assert generate_content.await_count == 2
    sleep.assert_awaited_once()


def test_generate_does_not_retry_non_retryable_api_error(monkeypatch):
    generate_content = AsyncMock(side_effect=_api_error(400, "bad request"))
    sleep = AsyncMock()
    monkeypatch.setattr(gemini.asyncio, "sleep", sleep)
    monkeypatch.setattr(config, "retry", 3)
    monkeypatch.setattr(
        gemini.genai, "Client", MagicMock(return_value=_fake_client(generate_content))
    )

    with pytest.raises(genai_errors.APIError) as exc_info:
        asyncio.run(gemini.generate("sys", text="hi", with_audio=False))

    assert exc_info.value.code == 400
    assert generate_content.await_count == 1
    sleep.assert_not_awaited()


def test_generate_does_not_retry_generic_exception_with_status_substring(monkeypatch):
    generate_content = AsyncMock(
        side_effect=RuntimeError("failed near line 429 or 503")
    )
    sleep = AsyncMock()
    monkeypatch.setattr(gemini.asyncio, "sleep", sleep)
    monkeypatch.setattr(config, "retry", 3)
    monkeypatch.setattr(
        gemini.genai, "Client", MagicMock(return_value=_fake_client(generate_content))
    )

    with pytest.raises(RuntimeError, match="429 or 503"):
        asyncio.run(gemini.generate("sys", text="hi", with_audio=False))

    assert generate_content.await_count == 1
    sleep.assert_not_awaited()


@pytest.mark.parametrize(
    "error",
    [
        google_exceptions.ResourceExhausted("quota"),
        google_exceptions.ServiceUnavailable("unavailable"),
        TimeoutError("timed out"),
        ConnectionError("reset"),
    ],
)
def test_generate_retries_transient_transport_errors(monkeypatch, error):
    generate_content = AsyncMock(side_effect=[error, SimpleNamespace(text="ok")])
    sleep = AsyncMock()
    monkeypatch.setattr(gemini.asyncio, "sleep", sleep)
    monkeypatch.setattr(config, "retry", 2)
    monkeypatch.setattr(
        gemini.genai, "Client", MagicMock(return_value=_fake_client(generate_content))
    )

    result = asyncio.run(gemini.generate("sys", text="hi", with_audio=False))

    assert result == "ok"
    assert generate_content.await_count == 2
    sleep.assert_awaited_once()


@pytest.mark.parametrize(
    ("response", "message"),
    [
        (SimpleNamespace(candidates=None, usage_metadata=None), "no candidates"),
        (SimpleNamespace(candidates=[], usage_metadata=None), "no candidates"),
        (
            SimpleNamespace(
                candidates=[SimpleNamespace(content=SimpleNamespace(parts=[]))],
                usage_metadata=None,
            ),
            "no content parts",
        ),
        (
            SimpleNamespace(
                candidates=[
                    SimpleNamespace(
                        content=SimpleNamespace(
                            parts=[SimpleNamespace(inline_data=None)]
                        )
                    )
                ],
                usage_metadata=None,
            ),
            "no inline audio data",
        ),
        (
            SimpleNamespace(
                candidates=[
                    SimpleNamespace(
                        content=SimpleNamespace(
                            parts=[
                                SimpleNamespace(inline_data=SimpleNamespace(data=b""))
                            ]
                        )
                    )
                ],
                usage_metadata=None,
            ),
            "no inline audio data",
        ),
    ],
)
def test_speak_raises_on_missing_audio_data(monkeypatch, response, message):
    generate_content = AsyncMock(return_value=response)
    monkeypatch.setattr(
        gemini.genai, "Client", MagicMock(return_value=_fake_client(generate_content))
    )

    with pytest.raises(RuntimeError, match=message):
        asyncio.run(gemini.speak("Hello", "en"))


def test_speak_returns_wav_bytes(monkeypatch):
    pcm = b"\x00\x00" * 16
    response = SimpleNamespace(
        candidates=[
            SimpleNamespace(
                content=SimpleNamespace(
                    parts=[SimpleNamespace(inline_data=SimpleNamespace(data=pcm))]
                )
            )
        ],
        usage_metadata=SimpleNamespace(candidates_token_count=4),
    )
    generate_content = AsyncMock(return_value=response)
    monkeypatch.setattr(
        gemini.genai, "Client", MagicMock(return_value=_fake_client(generate_content))
    )

    wav_bytes = asyncio.run(gemini.speak("Hello", "en"))

    with wave.open(io.BytesIO(wav_bytes), "rb") as wav:
        assert wav.getnchannels() == 1
        assert wav.getsampwidth() == 2
        assert wav.getframerate() == gemini.TTS_SAMPLE_RATE
        assert wav.readframes(16) == pcm
    assert gemini.usage[gemini.DEFAULT_TTS_MODEL]["tts_characters"] == 5
    assert gemini.usage[gemini.DEFAULT_TTS_MODEL]["tts_output_tokens"] == 4


def test_client_is_reused_per_api_key_and_reset(monkeypatch):
    pcm = b"\x00\x00" * 4
    tts_response = SimpleNamespace(
        candidates=[
            SimpleNamespace(
                content=SimpleNamespace(
                    parts=[SimpleNamespace(inline_data=SimpleNamespace(data=pcm))]
                )
            )
        ],
        usage_metadata=None,
    )
    client_one = _fake_client(
        AsyncMock(side_effect=[SimpleNamespace(text="ok"), tts_response])
    )
    client_two = _fake_client(AsyncMock(return_value=SimpleNamespace(text="ok2")))
    client_ctor = MagicMock(side_effect=[client_one, client_two])
    monkeypatch.setattr(gemini.genai, "Client", client_ctor)

    monkeypatch.setattr(config, "gemini_api_key", "key-1")
    asyncio.run(gemini.generate("sys", text="hi", with_audio=False))
    asyncio.run(gemini.speak("hi", "en"))

    assert client_ctor.call_count == 1
    client_ctor.assert_called_once_with(api_key="key-1")

    monkeypatch.setattr(config, "gemini_api_key", "key-2")
    asyncio.run(gemini.generate("sys", text="hi", with_audio=False))
    assert client_ctor.call_count == 2

    gemini.reset_clients()
    client_three = _fake_client(AsyncMock(return_value=SimpleNamespace(text="ok3")))
    client_ctor.side_effect = [client_three]
    asyncio.run(gemini.generate("sys", text="hi", with_audio=False))
    assert client_ctor.call_count == 3


@pytest.mark.parametrize("processing_state", [types.FileState.PROCESSING, "PROCESSING"])
def test_prepare_audio_polls_until_active(monkeypatch, tmp_path, processing_state):
    audio = tmp_path / "audio.mp3"
    audio.write_bytes(b"audio-bytes")
    monkeypatch.setattr(config, "audio_file", str(audio))

    processing_file = SimpleNamespace(name="files/123", state=processing_state)
    active_file = SimpleNamespace(
        name="files/123",
        state=types.FileState.ACTIVE,
        expiration_time=datetime.now(timezone.utc) + timedelta(hours=1),
    )
    fake_client = _fake_client()
    fake_client.files.upload.return_value = processing_file
    fake_client.files.get.return_value = active_file
    sleep = MagicMock()

    monkeypatch.setattr(gemini.time, "sleep", sleep)
    monkeypatch.setattr(gemini.genai, "Client", MagicMock(return_value=fake_client))

    result = gemini.prepare_audio()

    assert result is active_file
    fake_client.files.upload.assert_called_once_with(file=str(audio))
    fake_client.files.get.assert_called_once_with(name="files/123")
    sleep.assert_called_once_with(gemini.FILE_POLL_INTERVAL_SECONDS)


def test_prepare_audio_raises_and_deletes_on_failed_state(monkeypatch, tmp_path):
    audio = tmp_path / "audio.mp3"
    audio.write_bytes(b"audio-bytes")
    monkeypatch.setattr(config, "audio_file", str(audio))

    failed_file = SimpleNamespace(
        name="files/bad", state=types.FileState.FAILED, error="corrupt"
    )
    fake_client = _fake_client()
    fake_client.files.upload.return_value = SimpleNamespace(
        name="files/bad", state=types.FileState.PROCESSING
    )
    fake_client.files.get.return_value = failed_file
    monkeypatch.setattr(gemini.time, "sleep", MagicMock())
    monkeypatch.setattr(gemini.genai, "Client", MagicMock(return_value=fake_client))

    with pytest.raises(RuntimeError, match="corrupt"):
        gemini.prepare_audio()

    fake_client.files.delete.assert_called_once_with(name="files/bad")
    assert gemini._uploaded_files == {}


def test_prepare_audio_raises_and_deletes_on_poll_timeout(monkeypatch, tmp_path):
    audio = tmp_path / "audio.mp3"
    audio.write_bytes(b"audio-bytes")
    monkeypatch.setattr(config, "audio_file", str(audio))

    processing_file = SimpleNamespace(
        name="files/slow", state=types.FileState.PROCESSING
    )
    fake_client = _fake_client()
    fake_client.files.upload.return_value = processing_file
    fake_client.files.get.return_value = processing_file

    clock = iter([0.0, 200.0])
    monkeypatch.setattr(gemini.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(gemini.time, "sleep", MagicMock())
    monkeypatch.setattr(gemini.genai, "Client", MagicMock(return_value=fake_client))

    with pytest.raises(RuntimeError, match="Timed out"):
        gemini.prepare_audio()

    fake_client.files.delete.assert_called_once_with(name="files/slow")
    assert gemini._uploaded_files == {}


def test_prepare_audio_invalidates_cache_on_file_change(monkeypatch, tmp_path):
    audio = tmp_path / "audio.mp3"
    audio.write_bytes(b"v1")
    monkeypatch.setattr(config, "audio_file", str(audio))

    first_upload = SimpleNamespace(name="files/1", state=types.FileState.ACTIVE)
    second_upload = SimpleNamespace(name="files/2", state=types.FileState.ACTIVE)
    fake_client = _fake_client()
    fake_client.files.upload.side_effect = [first_upload, second_upload]
    monkeypatch.setattr(gemini.genai, "Client", MagicMock(return_value=fake_client))

    assert gemini.prepare_audio() is first_upload
    assert gemini.prepare_audio() is first_upload
    assert fake_client.files.upload.call_count == 1

    audio.write_bytes(b"version-2-longer")
    os.utime(audio, ns=(audio.stat().st_atime_ns, audio.stat().st_mtime_ns + 1_000_000))

    assert gemini.prepare_audio() is second_upload
    assert fake_client.files.upload.call_count == 2


def test_prepare_audio_reuploads_expired_cached_file(monkeypatch, tmp_path):
    audio = tmp_path / "audio.mp3"
    audio.write_bytes(b"audio-bytes")
    monkeypatch.setattr(config, "audio_file", str(audio))

    expired_upload = SimpleNamespace(
        name="files/expired",
        state=types.FileState.ACTIVE,
        expiration_time=datetime.now(timezone.utc) - timedelta(seconds=10),
    )
    fresh_upload = SimpleNamespace(
        name="files/fresh",
        state=types.FileState.ACTIVE,
        expiration_time=datetime.now(timezone.utc) + timedelta(hours=1),
    )
    fake_client = _fake_client()
    fake_client.files.upload.side_effect = [expired_upload, fresh_upload]
    monkeypatch.setattr(gemini.genai, "Client", MagicMock(return_value=fake_client))

    assert gemini.prepare_audio() is expired_upload
    assert gemini.prepare_audio() is fresh_upload
    assert fake_client.files.upload.call_count == 2


def test_cleanup_uploaded_files_deletes_and_ignores_errors(monkeypatch, tmp_path):
    first = tmp_path / "first.mp3"
    second = tmp_path / "second.mp3"
    first.write_bytes(b"a")
    second.write_bytes(b"b")

    client_one = _fake_client()
    client_one.files.upload.return_value = SimpleNamespace(
        name="files/one", state=types.FileState.ACTIVE
    )
    client_one.files.delete.side_effect = RuntimeError("already deleted")

    client_two = _fake_client()
    client_two.files.upload.return_value = SimpleNamespace(
        name="files/two", state=types.FileState.ACTIVE
    )
    monkeypatch.setattr(
        gemini.genai, "Client", MagicMock(side_effect=[client_one, client_two])
    )

    monkeypatch.setattr(config, "gemini_api_key", "key-1")
    monkeypatch.setattr(config, "audio_file", str(first))
    gemini.prepare_audio()

    monkeypatch.setattr(config, "gemini_api_key", "key-2")
    monkeypatch.setattr(config, "audio_file", str(second))
    gemini.prepare_audio()

    gemini.cleanup_uploaded_files()

    client_one.files.delete.assert_called_once_with(name="files/one")
    client_two.files.delete.assert_called_once_with(name="files/two")
    assert gemini._uploaded_files == {}
    assert gemini._uploaded_api_keys == {}
