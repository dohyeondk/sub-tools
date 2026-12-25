import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from google.genai import types

from sub_tools.config import config
from sub_tools.intelligence import gemini


def test_generate_omits_tools_from_config(monkeypatch):
    generate_content = AsyncMock(
        return_value=SimpleNamespace(text="1\n00:00:00,000 --> 00:00:01,000\nHi\n")
    )
    fake_client = MagicMock()
    fake_client.aio.models.generate_content = generate_content
    fake_audio = object()

    monkeypatch.setattr(config, "gemini_api_key", "test-key")
    monkeypatch.setattr(config, "model", "gemini-3.8-flash")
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
