import os
import subprocess
from types import SimpleNamespace

import httpx
import openai
import pytest

from sub_tools.config import config
from sub_tools.intelligence import openai as openai_provider


class _FakeClient:
    def __init__(self, *, create=None, transcribe=None, speech=None):
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=create))
        self.audio = SimpleNamespace(
            transcriptions=SimpleNamespace(create=transcribe),
            speech=SimpleNamespace(create=speech),
        )

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


def _timeout_error() -> openai.APITimeoutError:
    request = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")
    return openai.APITimeoutError(request=request)


@pytest.fixture(autouse=True)
def _reset_provider_state(monkeypatch):
    monkeypatch.setattr(openai_provider, "_send_files", {})
    monkeypatch.setattr(openai_provider, "_audio_cache", {})
    monkeypatch.setattr(openai_provider, "_temp_files", set())
    monkeypatch.setattr(openai_provider, "usage", {})
    monkeypatch.setattr(config, "openai_api_key", "test-key")
    monkeypatch.setattr(config, "model", "gpt-5.6-luna")
    monkeypatch.setattr(config, "audio_model", None)
    monkeypatch.setattr(config, "tts_model", None)
    monkeypatch.setattr(config, "tts_voice", None)
    monkeypatch.setattr(config, "source_language", "en")
    monkeypatch.setattr(config, "retry", 3)


def test_compress_deletes_temp_file_and_replaces_invalid_stderr(tmp_path, monkeypatch):
    source = tmp_path / "input.mp3"
    source.write_bytes(b"source-audio")
    temp_file = tmp_path / "compressed.mp3"

    def fake_mkstemp(suffix=".mp3"):
        fd = os.open(temp_file, os.O_CREAT | os.O_RDWR)
        return fd, str(temp_file)

    def fake_run(cmd, check, capture_output):
        raise subprocess.CalledProcessError(
            returncode=1,
            cmd=cmd,
            stderr=b"ffmpeg error \xff\xfe",
        )

    monkeypatch.setattr(openai_provider.tempfile, "mkstemp", fake_mkstemp)
    monkeypatch.setattr(openai_provider.subprocess, "run", fake_run)

    with pytest.raises(RuntimeError, match="ffmpeg error \ufffd\ufffd"):
        openai_provider._compress(str(source))

    assert not temp_file.exists()
    assert str(temp_file) not in openai_provider._temp_files


def test_compress_deletes_temp_file_when_ffmpeg_missing(tmp_path, monkeypatch):
    source = tmp_path / "input.mp3"
    source.write_bytes(b"source-audio")
    temp_file = tmp_path / "compressed.mp3"

    def fake_mkstemp(suffix=".mp3"):
        fd = os.open(temp_file, os.O_CREAT | os.O_RDWR)
        return fd, str(temp_file)

    def fake_run(cmd, check, capture_output):
        raise FileNotFoundError("ffmpeg not found")

    monkeypatch.setattr(openai_provider.tempfile, "mkstemp", fake_mkstemp)
    monkeypatch.setattr(openai_provider.subprocess, "run", fake_run)

    with pytest.raises(RuntimeError, match="ffmpeg not found"):
        openai_provider._compress(str(source))

    assert not temp_file.exists()
    assert str(temp_file) not in openai_provider._temp_files


def test_send_file_deletes_temp_file_when_still_oversized(tmp_path, monkeypatch):
    source = tmp_path / "big.mp3"
    source.write_bytes(b"0" * 32)
    compressed = tmp_path / "still_big.mp3"
    compressed.write_bytes(b"1" * 24)

    monkeypatch.setattr(config, "audio_file", str(source))
    monkeypatch.setattr(openai_provider, "MAX_FILE_BYTES", 10)
    openai_provider._temp_files.add(str(compressed))
    monkeypatch.setattr(openai_provider, "_compress", lambda _: str(compressed))

    with pytest.raises(RuntimeError, match="still too large"):
        openai_provider._send_file()

    assert not compressed.exists()
    assert str(compressed) not in openai_provider._temp_files
    assert str(source) not in openai_provider._send_files


def test_cleanup_temp_files_removes_files_and_clears_referencing_caches(tmp_path):
    temp_audio = tmp_path / "temp.mp3"
    temp_audio.write_bytes(b"temp")
    regular_audio = tmp_path / "regular.mp3"
    regular_audio.write_bytes(b"regular")

    openai_provider._temp_files.add(str(temp_audio))
    openai_provider._send_files["src-temp"] = (str(temp_audio), "mp3")
    openai_provider._audio_cache["src-temp"] = ("dGVtcA==", "mp3")
    openai_provider._send_files["src-regular"] = (str(regular_audio), "mp3")
    openai_provider._audio_cache["src-regular"] = ("cmVndWxhcg==", "mp3")

    openai_provider.cleanup_temp_files()

    assert not temp_audio.exists()
    assert regular_audio.exists()
    assert openai_provider._temp_files == set()
    assert "src-temp" not in openai_provider._send_files
    assert "src-temp" not in openai_provider._audio_cache
    assert openai_provider._send_files["src-regular"] == (str(regular_audio), "mp3")
    assert openai_provider._audio_cache["src-regular"] == ("cmVndWxhcg==", "mp3")


@pytest.mark.asyncio
async def test_generate_retry_zero_still_makes_one_attempt(monkeypatch):
    calls = 0

    async def fake_create(**kwargs):
        nonlocal calls
        calls += 1
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))],
            usage=None,
        )

    monkeypatch.setattr(config, "retry", 0)
    monkeypatch.setattr(
        openai_provider,
        "AsyncOpenAI",
        lambda api_key: _FakeClient(create=fake_create),
    )

    result = await openai_provider.generate("sys", text="hi", with_audio=False)

    assert result == "ok"
    assert calls == 1


@pytest.mark.asyncio
async def test_transcribe_via_api_retry_zero_still_makes_one_attempt(
    tmp_path, monkeypatch
):
    audio = tmp_path / "clip.mp3"
    audio.write_bytes(b"audio")
    calls = 0

    async def fake_transcribe(**kwargs):
        nonlocal calls
        calls += 1
        return "1\n00:00:00,000 --> 00:00:01,000\nHello\n"

    monkeypatch.setattr(config, "audio_file", str(audio))
    monkeypatch.setattr(config, "retry", 0)
    monkeypatch.setattr(
        "sub_tools.media.converter.audio_duration",
        lambda _: 1.0,
    )
    monkeypatch.setattr(
        openai_provider,
        "AsyncOpenAI",
        lambda api_key: _FakeClient(transcribe=fake_transcribe),
    )

    result = await openai_provider._transcribe_via_api("whisper-1")

    assert "Hello" in result
    assert calls == 1


@pytest.mark.asyncio
async def test_generate_retries_on_api_timeout(monkeypatch):
    calls = 0
    sleeps = []

    async def fake_create(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise _timeout_error()
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="recovered"))],
            usage=None,
        )

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(config, "retry", 2)
    monkeypatch.setattr(openai_provider.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(
        openai_provider,
        "AsyncOpenAI",
        lambda api_key: _FakeClient(create=fake_create),
    )

    result = await openai_provider.generate("sys", text="hi", with_audio=False)

    assert result == "recovered"
    assert calls == 2
    assert len(sleeps) == 1


@pytest.mark.asyncio
async def test_transcribe_via_api_retries_on_api_timeout(tmp_path, monkeypatch):
    audio = tmp_path / "clip.mp3"
    audio.write_bytes(b"audio")
    calls = 0
    sleeps = []

    async def fake_transcribe(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise _timeout_error()
        return "1\n00:00:00,000 --> 00:00:01,000\nDone\n"

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(config, "audio_file", str(audio))
    monkeypatch.setattr(config, "retry", 2)
    monkeypatch.setattr(openai_provider.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(
        "sub_tools.media.converter.audio_duration",
        lambda _: 1.0,
    )
    monkeypatch.setattr(
        openai_provider,
        "AsyncOpenAI",
        lambda api_key: _FakeClient(transcribe=fake_transcribe),
    )

    result = await openai_provider._transcribe_via_api("whisper-1")

    assert "Done" in result
    assert calls == 2
    assert len(sleeps) == 1


@pytest.mark.asyncio
async def test_generate_returns_none_for_empty_choices(monkeypatch):
    async def fake_create(**kwargs):
        return SimpleNamespace(choices=[], usage=None)

    monkeypatch.setattr(
        openai_provider,
        "AsyncOpenAI",
        lambda api_key: _FakeClient(create=fake_create),
    )

    result = await openai_provider.generate("sys", text="hi", with_audio=False)

    assert result is None


@pytest.mark.asyncio
@pytest.mark.parametrize("tts_model", ["tts-1", "tts-1-hd"])
async def test_speak_omits_instructions_for_legacy_tts_models(monkeypatch, tts_model):
    captured = {}

    async def fake_speech(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(read=lambda: b"wav-bytes")

    monkeypatch.setattr(config, "tts_model", tts_model)
    monkeypatch.setattr(
        openai_provider,
        "AsyncOpenAI",
        lambda api_key: _FakeClient(speech=fake_speech),
    )

    data = await openai_provider.speak("Hello", "English")

    assert data == b"wav-bytes"
    assert "instructions" not in captured


@pytest.mark.asyncio
async def test_speak_includes_instructions_for_gpt_4o_mini_tts(monkeypatch):
    captured = {}

    async def fake_speech(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(read=lambda: b"wav-bytes")

    monkeypatch.setattr(config, "tts_model", "gpt-4o-mini-tts")
    monkeypatch.setattr(
        openai_provider,
        "AsyncOpenAI",
        lambda api_key: _FakeClient(speech=fake_speech),
    )

    data = await openai_provider.speak("Hello", "English")

    assert data == b"wav-bytes"
    assert "instructions" in captured
    assert "English" in captured["instructions"]


def test_realtime_models_not_routed_as_chat_audio(monkeypatch):
    assert "gpt-realtime" not in openai_provider.AUDIO_MODEL_PREFIXES
    assert "gpt-4o-mini-realtime" not in openai_provider.AUDIO_MODEL_PREFIXES

    for model in ("gpt-realtime", "gpt-4o-mini-realtime"):
        monkeypatch.setattr(config, "model", model)
        assert openai_provider.accepts_audio() is False

    monkeypatch.setattr(config, "model", "gpt-audio-1.5")
    assert openai_provider.accepts_audio() is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source_language", "expected"),
    [("en-US", "en"), ("pt-BR", "pt"), ("zh_TW", "zh"), ("en", "en")],
)
async def test_transcribe_via_api_normalizes_bcp47_language(
    tmp_path, monkeypatch, source_language, expected
):
    audio = tmp_path / "clip.mp3"
    audio.write_bytes(b"audio")
    captured = {}

    async def fake_transcribe(**kwargs):
        captured.update(kwargs)
        return "1\n00:00:00,000 --> 00:00:01,000\nHi\n"

    monkeypatch.setattr(config, "audio_file", str(audio))
    monkeypatch.setattr(config, "source_language", source_language)
    monkeypatch.setattr(
        "sub_tools.media.converter.audio_duration",
        lambda _: 1.0,
    )
    monkeypatch.setattr(
        openai_provider,
        "AsyncOpenAI",
        lambda api_key: _FakeClient(transcribe=fake_transcribe),
    )

    await openai_provider._transcribe_via_api("whisper-1")

    assert captured["language"] == expected
