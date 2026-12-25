"""
Provider selection follows from the model name alone.
"""

from sub_tools.arguments.parser import build_parser
from sub_tools.config import Config
from sub_tools.intelligence.gemini import _thinking_level


class TestProviderInference:
    def test_gemini_models_use_gemini(self):
        assert Config(model="gemini-3.8-flash").provider == "gemini"

    def test_gpt_models_use_openai(self):
        assert Config(model="gpt-5.6-luna").provider == "openai"

    def test_case_is_ignored(self):
        assert Config(model="GPT-5.6-Luna").provider == "openai"

    def test_thinking_defaults_keep_transcription_quality_and_reduce_translation_cost(
        self,
    ):
        config = Config()
        assert config.transcription_thinking_level == "high"
        assert config.translation_thinking_level == "low"

    def test_thinking_levels_are_forwarded_from_cli(self):
        args = build_parser().parse_args(
            [
                "--transcription-thinking-level",
                "low",
                "--translation-thinking-level",
                "high",
            ]
        )
        assert args.transcription_thinking_level == "low"
        assert args.translation_thinking_level == "high"

    def test_gemini_thinking_levels_use_sdk_values(self):
        from google.genai import types

        assert _thinking_level("low") is types.ThinkingLevel.LOW
        assert _thinking_level("HIGH") is types.ThinkingLevel.HIGH

    def test_anthropic_models_are_inferred(self):
        assert Config(model="claude-sonnet-4").provider == "anthropic"

    def test_explicit_provider_overrides_model_inference(self):
        config = Config(provider="openrouter", model="claude-sonnet-4")
        assert config.provider == "openrouter"
        assert config.resolved_provider == "openrouter"

    def test_assigning_provider_none_reinfers_from_model(self):
        config = Config(provider="openrouter", model="claude-sonnet-4")
        config.provider = None
        assert config.provider == "anthropic"
        assert config.resolved_provider == "anthropic"

        config.model = "gpt-5.6-luna"
        assert config.provider == "openai"
        assert config.resolved_provider == "openai"


class TestOpenAIAudioRouting:
    def test_text_models_route_audio_requests_to_the_audio_model(self, monkeypatch):
        from sub_tools.config import config
        from sub_tools.intelligence import openai as provider

        monkeypatch.setattr(config, "model", "gpt-5.6-luna")
        monkeypatch.setattr(config, "audio_model", None)
        assert provider.accepts_audio() is False
        assert provider.generation_model(with_audio=True) == "whisper-1"
        assert provider.generation_model(with_audio=False) == "gpt-5.6-luna"
        assert provider.uses_transcription_api("whisper-1") is True
        assert provider.uses_transcription_api("gpt-audio-1.5") is False

    def test_audio_models_hear_the_audio_themselves(self, monkeypatch):
        from sub_tools.config import config
        from sub_tools.intelligence import openai as provider

        monkeypatch.setattr(config, "model", "gpt-audio-1.5")
        assert provider.accepts_audio() is True
        assert provider.generation_model(with_audio=True) == "gpt-audio-1.5"

        monkeypatch.setattr(config, "model", "gpt-4o-mini-audio-preview")
        assert provider.accepts_audio() is True
        assert provider.generation_model(with_audio=True) == "gpt-4o-mini-audio-preview"

    def test_audio_model_override_is_respected(self, monkeypatch):
        from sub_tools.config import config
        from sub_tools.intelligence import openai as provider

        monkeypatch.setattr(config, "model", "gpt-5.6-luna")
        monkeypatch.setattr(config, "audio_model", "gpt-audio-mini")
        assert provider.generation_model(with_audio=True) == "gpt-audio-mini"


class TestApiKeySelection:
    def test_gemini_key_is_used_for_gemini_models(self):
        config = Config(
            model="gemini-3.8-flash", gemini_api_key="g", openai_api_key="o"
        )
        assert config.api_key == "g"

    def test_openai_key_is_used_for_openai_models(self):
        config = Config(model="gpt-5.6-luna", gemini_api_key="g", openai_api_key="o")
        assert config.api_key == "o"

    def test_explicit_provider_selects_its_key(self):
        config = Config(
            provider="anthropic",
            model="openai/gpt-5.6-luna",
            gemini_api_key="g",
            openai_api_key="o",
            anthropic_api_key="a",
            openrouter_api_key="r",
        )
        assert config.api_key == "a"

        config.set_provider("openrouter")
        assert config.api_key == "r"
