import asyncio
from types import SimpleNamespace

import anthropic
import httpx
import pytest

from sub_tools.config import config
from sub_tools.intelligence import anthropic as anthropic_provider


class _FakeClient:
    def __init__(self, *, create=None):
        self.messages = SimpleNamespace(create=create)
        self.closed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def close(self):
        self.closed = True


def _timeout_error() -> anthropic.APITimeoutError:
    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    return anthropic.APITimeoutError(request=request)


def _auth_error() -> anthropic.AuthenticationError:
    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    response = httpx.Response(status_code=401, request=request)
    return anthropic.AuthenticationError(
        message="invalid api key",
        response=response,
        body={"error": {"message": "invalid api key"}},
    )


@pytest.fixture(autouse=True)
def _reset_provider_state(monkeypatch):
    anthropic_provider.reset_clients()
    monkeypatch.setattr(anthropic_provider, "usage", {})
    monkeypatch.setattr(config, "provider", "anthropic")
    monkeypatch.setattr(config, "anthropic_api_key", "test-key")
    monkeypatch.setattr(config, "model", "claude-sonnet-4-20250514")
    monkeypatch.setattr(config, "retry", 3)
    yield
    anthropic_provider.reset_clients()


def test_accepts_and_transcribes_audio_are_false():
    assert anthropic_provider.accepts_audio() is False
    assert anthropic_provider.can_transcribe_audio() is False
    assert anthropic_provider.prepare_audio() is None


@pytest.mark.asyncio
async def test_generate_refuses_audio(monkeypatch):
    called = False

    def make_client(api_key):
        nonlocal called
        called = True
        return _FakeClient()

    monkeypatch.setattr(anthropic_provider, "AsyncAnthropic", make_client)

    with pytest.raises(RuntimeError, match="do not accept audio input"):
        await anthropic_provider.generate("sys", text="hi", with_audio=True)

    assert called is False


@pytest.mark.asyncio
async def test_speak_raises_runtime_error():
    with pytest.raises(RuntimeError, match="does not provide text-to-speech"):
        await anthropic_provider.speak("Hello", "English")


@pytest.mark.asyncio
async def test_generate_retries_transient_error_and_records_usage(monkeypatch):
    calls = 0
    sleeps = []

    async def fake_create(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise _timeout_error()
        return SimpleNamespace(
            content=[
                SimpleNamespace(type="thinking", text="internal"),
                SimpleNamespace(type="text", text="Hello "),
                SimpleNamespace(type="text", text="world"),
            ],
            usage=SimpleNamespace(input_tokens=12, output_tokens=34),
        )

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(config, "retry", 2)
    monkeypatch.setattr(anthropic_provider.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(
        anthropic_provider,
        "AsyncAnthropic",
        lambda api_key: _FakeClient(create=fake_create),
    )

    result = await anthropic_provider.generate("sys", text="hi", with_audio=False)

    assert result == "Hello world"
    assert calls == 2
    assert len(sleeps) == 1
    assert anthropic_provider.usage[config.model] == {
        "requests": 1,
        "input_tokens": 12,
        "audio_input_tokens": 0,
        "output_tokens": 34,
        "tts_characters": 0,
    }


@pytest.mark.asyncio
async def test_generate_does_not_retry_permanent_error(monkeypatch):
    calls = 0
    sleeps = []

    async def fake_create(**kwargs):
        nonlocal calls
        calls += 1
        raise _auth_error()

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(config, "retry", 3)
    monkeypatch.setattr(anthropic_provider.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(
        anthropic_provider,
        "AsyncAnthropic",
        lambda api_key: _FakeClient(create=fake_create),
    )

    with pytest.raises(anthropic.AuthenticationError):
        await anthropic_provider.generate("sys", text="hi", with_audio=False)

    assert calls == 1
    assert sleeps == []
    assert anthropic_provider.usage == {}


@pytest.mark.asyncio
async def test_generate_retry_zero_still_makes_one_attempt(monkeypatch):
    calls = 0

    async def fake_create(**kwargs):
        nonlocal calls
        calls += 1
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text="ok")],
            usage=None,
        )

    monkeypatch.setattr(config, "retry", 0)
    monkeypatch.setattr(
        anthropic_provider,
        "AsyncAnthropic",
        lambda api_key: _FakeClient(create=fake_create),
    )

    result = await anthropic_provider.generate("sys", text="hi", with_audio=False)

    assert result == "ok"
    assert calls == 1


@pytest.mark.asyncio
async def test_generate_reuses_client_within_same_loop(monkeypatch):
    created = []

    async def fake_create(**kwargs):
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text="ok")],
            usage=SimpleNamespace(input_tokens=5, output_tokens=2),
        )

    def make_client(api_key):
        client = _FakeClient(create=fake_create)
        created.append((api_key, client))
        return client

    monkeypatch.setattr(anthropic_provider, "AsyncAnthropic", make_client)

    assert (
        await anthropic_provider.generate("sys", text="one", with_audio=False) == "ok"
    )
    assert (
        await anthropic_provider.generate("sys", text="two", with_audio=False) == "ok"
    )
    assert len(created) == 1
    assert created[0][0] == "test-key"
    assert created[0][1].closed is False
    assert anthropic_provider.usage[config.model]["requests"] == 2
    assert anthropic_provider.usage[config.model]["input_tokens"] == 10
    assert anthropic_provider.usage[config.model]["output_tokens"] == 4


def test_get_client_creates_fresh_client_for_different_api_key_and_loop(monkeypatch):
    created = []

    def make_client(api_key):
        client = _FakeClient()
        created.append((api_key, client))
        return client

    monkeypatch.setattr(anthropic_provider, "AsyncAnthropic", make_client)

    async def fetch_pair():
        first = anthropic_provider._get_client()
        monkeypatch.setattr(config, "anthropic_api_key", "other-key")
        second = anthropic_provider._get_client()
        monkeypatch.setattr(config, "anthropic_api_key", "test-key")
        third = anthropic_provider._get_client()
        return first, second, third

    first, second, third = asyncio.run(fetch_pair())
    assert second is not first
    assert third is first
    assert len(created) == 2

    async def fetch_one():
        return anthropic_provider._get_client()

    fourth = asyncio.run(fetch_one())
    assert fourth is not first
    assert len(created) == 3
    assert len(anthropic_provider._clients) == 1


def test_close_clients_closes_current_loop_and_prunes_closed(monkeypatch):
    def make_client(api_key):
        return _FakeClient()

    monkeypatch.setattr(anthropic_provider, "AsyncAnthropic", make_client)

    async def fetch_one():
        return anthropic_provider._get_client()

    stale = asyncio.run(fetch_one())

    async def run_and_close():
        active = anthropic_provider._get_client()
        await anthropic_provider.close_clients()
        return active

    active = asyncio.run(run_and_close())

    assert stale.closed is False
    assert active.closed is True
    assert anthropic_provider._clients == {}
