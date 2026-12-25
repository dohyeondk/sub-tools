import os
import subprocess
import tempfile
from types import SimpleNamespace

import httpx
import pytest
from openrouter import errors

from sub_tools.config import config
from sub_tools.intelligence import audio_input, openrouter


@pytest.fixture(autouse=True)
def _reset_openrouter_state(monkeypatch):
    monkeypatch.setattr(openrouter, "_temp_files", set())
    monkeypatch.setattr(openrouter, "_send_files", {})
    monkeypatch.setattr(openrouter, "_audio_cache", {})
    monkeypatch.setattr(openrouter, "_mp3_fallback_models", set())
    monkeypatch.setattr(openrouter, "usage", {})
    monkeypatch.setattr(config, "openrouter_api_key", "test-key")
    monkeypatch.setattr(config, "provider", "openrouter")
    monkeypatch.setattr(config, "audio_model", None)
    monkeypatch.setattr(config, "tts_model", None)
    monkeypatch.setattr(config, "tts_voice", None)


class _FakeClient:
    def __init__(self, *, send_async=None, stt_async=None, tts_async=None):
        self.chat = SimpleNamespace(send_async=send_async)
        self.stt = SimpleNamespace(create_transcription_multipart_async=stt_async)
        self.tts = SimpleNamespace(create_speech_async=tts_async)

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


def test_compress_deletes_temp_file_and_decodes_stderr_on_failure(
    monkeypatch, tmp_path
):
    created = []
    real_mkstemp = tempfile.mkstemp

    def tracking_mkstemp(*args, **kwargs):
        fd, path = real_mkstemp(*args, **kwargs, dir=tmp_path)
        created.append(path)
        return fd, path

    def failing_run(*args, **kwargs):
        raise subprocess.CalledProcessError(
            1, args[0], stderr=b"bad ffmpeg bytes \xff\xfe"
        )

    monkeypatch.setattr(audio_input.tempfile, "mkstemp", tracking_mkstemp)
    monkeypatch.setattr(audio_input.subprocess, "run", failing_run)

    with pytest.raises(RuntimeError, match="bad ffmpeg bytes") as exc_info:
        openrouter._compress(str(tmp_path / "source.mp3"))

    assert "\ufffd" in str(exc_info.value)
    assert len(created) == 1
    assert not os.path.exists(created[0])
    assert created[0] not in openrouter._temp_files


def test_send_file_deletes_temp_file_when_still_oversized(monkeypatch, tmp_path):
    source = tmp_path / "big.wav"
    compressed = tmp_path / "compressed.mp3"
    source.write_bytes(b"")
    compressed.write_bytes(b"")

    def fake_compress(path):
        openrouter._temp_files.add(str(compressed))
        return str(compressed)

    monkeypatch.setattr(config, "audio_file", str(source))
    monkeypatch.setattr(openrouter, "_compress", fake_compress)
    monkeypatch.setattr(
        openrouter.os.path, "getsize", lambda _path: openrouter.MAX_FILE_BYTES + 1
    )

    with pytest.raises(RuntimeError, match="still too large"):
        openrouter._send_file()

    assert not compressed.exists()
    assert str(compressed) not in openrouter._temp_files
    assert str(source) not in openrouter._send_files


def test_cleanup_temp_files_removes_files_and_stale_caches(tmp_path):
    temp_audio = tmp_path / "temp.mp3"
    kept_audio = tmp_path / "source.mp3"
    temp_audio.write_bytes(b"temp")
    kept_audio.write_bytes(b"kept")

    openrouter._temp_files.add(str(temp_audio))
    openrouter._send_files["temp_key"] = (str(temp_audio), "mp3")
    openrouter._audio_cache["temp_key"] = ("dGVtcA==", "mp3")
    openrouter._send_files["kept_key"] = (str(kept_audio), "mp3")
    openrouter._audio_cache["kept_key"] = ("a2VwdA==", "mp3")

    openrouter.cleanup_temp_files()

    assert not temp_audio.exists()
    assert kept_audio.exists()
    assert openrouter._temp_files == set()
    assert "temp_key" not in openrouter._send_files
    assert "temp_key" not in openrouter._audio_cache
    assert openrouter._send_files["kept_key"] == (str(kept_audio), "mp3")
    assert openrouter._audio_cache["kept_key"] == ("a2VwdA==", "mp3")


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("openai/gpt-4o", False),
        ("openai/gpt-4o-mini", False),
        ("openai/gpt-4o-2024-08-06", False),
        ("openai/gpt-4o-audio-preview", True),
        ("openai/gpt-4o-mini-audio-preview", True),
    ],
)
def test_accepts_audio_narrows_gpt4o_hints(monkeypatch, model, expected):
    monkeypatch.setattr(config, "model", model)
    assert openrouter.accepts_audio() is expected


def test_client_disables_sdk_hidden_retries():
    client = openrouter._client()
    assert client.sdk_configuration.retry_config.strategy == "none"


@pytest.mark.asyncio
async def test_generate_returns_none_on_empty_choices(monkeypatch):
    monkeypatch.setattr(config, "model", "anthropic/claude-sonnet-4")
    monkeypatch.setattr(config, "retry", 1)

    async def fake_send_async(**kwargs):
        return SimpleNamespace(choices=[], usage=None)

    monkeypatch.setattr(
        openrouter, "_client", lambda: _FakeClient(send_async=fake_send_async)
    )

    result = await openrouter.generate("sys", "hello", with_audio=False)
    assert result is None


@pytest.mark.asyncio
async def test_generate_retries_transient_errors_and_honors_config_retry(monkeypatch):
    monkeypatch.setattr(config, "model", "anthropic/claude-sonnet-4")
    monkeypatch.setattr(config, "retry", 3)
    calls = 0
    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    async def fake_send_async(**kwargs):
        nonlocal calls
        calls += 1
        if calls < 3:
            raise errors.NoResponseError("transient")
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))],
            usage=None,
        )

    monkeypatch.setattr(openrouter.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(
        openrouter, "_client", lambda: _FakeClient(send_async=fake_send_async)
    )

    result = await openrouter.generate("sys", "hello", with_audio=False)
    assert result == "ok"
    assert calls == 3
    assert sleeps == [5, 10]


@pytest.mark.asyncio
async def test_generate_raises_after_exhausting_retries(monkeypatch):
    monkeypatch.setattr(config, "model", "anthropic/claude-sonnet-4")
    monkeypatch.setattr(config, "retry", 2)
    calls = 0
    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    async def fake_send_async(**kwargs):
        nonlocal calls
        calls += 1
        raise httpx.ConnectError("down")

    monkeypatch.setattr(openrouter.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(
        openrouter, "_client", lambda: _FakeClient(send_async=fake_send_async)
    )

    with pytest.raises(httpx.ConnectError):
        await openrouter.generate("sys", "hello", with_audio=False)

    assert calls == 2
    assert sleeps == [5]


@pytest.mark.asyncio
async def test_generate_attempts_once_when_retry_is_zero(monkeypatch):
    monkeypatch.setattr(config, "model", "anthropic/claude-sonnet-4")
    monkeypatch.setattr(config, "retry", 0)
    calls = 0

    async def fake_send_async(**kwargs):
        nonlocal calls
        calls += 1
        raise errors.NoResponseError("transient")

    monkeypatch.setattr(
        openrouter, "_client", lambda: _FakeClient(send_async=fake_send_async)
    )

    with pytest.raises(errors.NoResponseError):
        await openrouter.generate("sys", "hello", with_audio=False)

    assert calls == 1


@pytest.mark.asyncio
async def test_generate_does_not_retry_non_transient_errors(monkeypatch):
    monkeypatch.setattr(config, "model", "anthropic/claude-sonnet-4")
    monkeypatch.setattr(config, "retry", 3)
    calls = 0

    async def fake_send_async(**kwargs):
        nonlocal calls
        calls += 1
        raise RuntimeError("bad request")

    monkeypatch.setattr(
        openrouter, "_client", lambda: _FakeClient(send_async=fake_send_async)
    )

    with pytest.raises(RuntimeError, match="bad request"):
        await openrouter.generate("sys", "hello", with_audio=False)

    assert calls == 1


@pytest.mark.asyncio
async def test_transcribe_via_api_retries_transient_errors(monkeypatch, tmp_path):
    audio = tmp_path / "clip.mp3"
    audio.write_bytes(b"mp3data")
    monkeypatch.setattr(config, "audio_file", str(audio))
    monkeypatch.setattr(config, "model", "openai/whisper-large-v3")
    monkeypatch.setattr(config, "retry", 2)
    calls = 0
    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    async def fake_stt_async(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise errors.NoResponseError("transient")
        assert kwargs["file"]["content"].read() == b"mp3data"
        return SimpleNamespace(
            usage=None,
            segments=[SimpleNamespace(start=0.0, end=1.0, text="Hi")],
            text="Hi",
        )

    monkeypatch.setattr(openrouter.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(
        openrouter, "_client", lambda: _FakeClient(stt_async=fake_stt_async)
    )

    result = await openrouter.generate("sys", with_audio=True)
    assert result == "1\n00:00:00,000 --> 00:00:01,000\nHi\n"
    assert calls == 2
    assert sleeps == [5]


class _FakeAudioResponse:
    def __init__(self, content: bytes):
        self.content = content

    async def aread(self):
        return self.content


def _openrouter_error(status: int, message: str) -> errors.OpenRouterError:
    request = httpx.Request("POST", "https://openrouter.ai/api/v1/audio/speech")
    response = httpx.Response(
        status, json={"error": {"code": status, "message": message}}, request=request
    )
    if status == 400:
        data = errors.BadRequestResponseErrorData.model_validate(response.json())
        return errors.BadRequestResponseError(data, response, response.text)
    if status == 401:
        data = errors.UnauthorizedResponseErrorData.model_validate(response.json())
        return errors.UnauthorizedResponseError(data, response, response.text)
    if status == 500:
        data = errors.InternalServerResponseErrorData.model_validate(response.json())
        return errors.InternalServerResponseError(data, response, response.text)
    return errors.OpenRouterDefaultError("API error occurred", response, response.text)


@pytest.mark.asyncio
async def test_speak_requests_wav_by_default(monkeypatch):
    seen = []

    async def fake_tts_async(**kwargs):
        seen.append(kwargs)
        return _FakeAudioResponse(b"wav-bytes")

    monkeypatch.setattr(
        openrouter, "_client", lambda: _FakeClient(tts_async=fake_tts_async)
    )

    data = await openrouter.speak("Hello", "English")
    assert data == b"wav-bytes"
    assert seen == [
        {
            "model": openrouter.DEFAULT_TTS_MODEL,
            "input": "Hello",
            "voice": openrouter.DEFAULT_TTS_VOICE,
            "response_format": "wav",
        }
    ]
    assert openrouter.usage[openrouter.DEFAULT_TTS_MODEL]["requests"] == 1
    assert openrouter.usage[openrouter.DEFAULT_TTS_MODEL]["tts_characters"] == 5


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        _openrouter_error(400, "Unsupported response_format: wav"),
        _openrouter_error(422, "Invalid audio_format"),
        ValueError("response_format must be 'mp3' or 'pcm'"),
    ],
)
async def test_speak_falls_back_to_mp3_and_caches_per_model(monkeypatch, error):
    calls = []

    async def fake_tts_async(**kwargs):
        calls.append((kwargs["model"], kwargs["response_format"]))
        if kwargs["model"] == "provider/no-wav" and kwargs["response_format"] == "wav":
            raise error
        return _FakeAudioResponse(f"{kwargs['response_format']}-bytes".encode())

    monkeypatch.setattr(
        openrouter, "_client", lambda: _FakeClient(tts_async=fake_tts_async)
    )

    monkeypatch.setattr(config, "tts_model", "provider/no-wav")
    assert await openrouter.speak("One", "English") == b"mp3-bytes"
    assert await openrouter.speak("Two", "English") == b"mp3-bytes"

    monkeypatch.setattr(config, "tts_model", "provider/supports-wav")
    assert await openrouter.speak("Three", "English") == b"wav-bytes"

    assert calls == [
        ("provider/no-wav", "wav"),
        ("provider/no-wav", "mp3"),
        ("provider/no-wav", "mp3"),
        ("provider/supports-wav", "wav"),
    ]
    assert openrouter.usage["provider/no-wav"]["requests"] == 2
    assert openrouter.usage["provider/no-wav"]["tts_characters"] == 6
    assert openrouter.usage["provider/supports-wav"]["requests"] == 1
    assert openrouter.usage["provider/supports-wav"]["tts_characters"] == 5


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        _openrouter_error(401, "Invalid API key for wav"),
        _openrouter_error(500, "Server failed generating wav"),
        _openrouter_error(400, "Invalid voice"),
        RuntimeError("boom"),
    ],
)
async def test_speak_does_not_fall_back_on_unrelated_errors(monkeypatch, error):
    formats = []

    async def fake_tts_async(**kwargs):
        formats.append(kwargs["response_format"])
        raise error

    monkeypatch.setattr(
        openrouter, "_client", lambda: _FakeClient(tts_async=fake_tts_async)
    )

    with pytest.raises(type(error)):
        await openrouter.speak("Hello", "English")

    assert formats == ["wav"]
    assert openrouter._mp3_fallback_models == set()
