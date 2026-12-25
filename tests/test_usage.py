"""Tests for provider usage collection, formatting, reporting, and resetting."""

import importlib
import sys
import types

import pytest

from sub_tools.config import config
from sub_tools.intelligence import usage as usage_mod
from sub_tools.system import console as console_mod

main_mod = importlib.import_module("sub_tools.main")


def _install_fake_provider(monkeypatch, name: str, usage_dict: dict):
    module = types.ModuleType(name)
    module.usage = usage_dict
    monkeypatch.setitem(sys.modules, name, module)
    return module


def _clear_provider_modules(monkeypatch):
    for name in usage_mod.PROVIDER_MODULES:
        monkeypatch.delitem(sys.modules, name, raising=False)


class TestUsageBucket:
    def test_creates_default_bucket_with_optional_extras(self):
        store: dict[str, dict[str, int | float]] = {}

        base = usage_mod.usage_bucket(store, "claude-sonnet-4")
        extra = usage_mod.usage_bucket(store, "whisper-1", transcribe_seconds=0)

        assert base == {
            "requests": 0,
            "input_tokens": 0,
            "audio_input_tokens": 0,
            "output_tokens": 0,
            "tts_characters": 0,
        }
        assert extra == {
            "requests": 0,
            "input_tokens": 0,
            "audio_input_tokens": 0,
            "output_tokens": 0,
            "tts_characters": 0,
            "transcribe_seconds": 0,
        }

    def test_reuses_existing_bucket_without_overwriting_counters(self):
        store: dict[str, dict[str, int | float]] = {}

        bucket = usage_mod.usage_bucket(store, "gemini-3.8-flash", tts_output_tokens=0)
        bucket["requests"] = 3
        bucket["tts_output_tokens"] = 42

        same = usage_mod.usage_bucket(store, "gemini-3.8-flash", tts_output_tokens=0)

        assert same is bucket
        assert same["requests"] == 3
        assert same["tts_output_tokens"] == 42


class TestCollectUsage:
    def test_returns_empty_when_no_provider_modules_loaded(self, monkeypatch):
        _clear_provider_modules(monkeypatch)
        assert usage_mod.collect_usage() == {}

    def test_does_not_import_unloaded_provider_modules(self, monkeypatch):
        _clear_provider_modules(monkeypatch)
        gemini_name = "sub_tools.intelligence.gemini"
        _install_fake_provider(
            monkeypatch,
            gemini_name,
            {
                "gemini-3.8-flash": {
                    "requests": 2,
                    "input_tokens": 1234,
                    "audio_input_tokens": 800,
                    "output_tokens": 456,
                    "tts_characters": 0,
                    "tts_output_tokens": 0,
                }
            },
        )

        collected = usage_mod.collect_usage()

        assert list(collected.keys()) == ["gemini-3.8-flash"]
        for name in usage_mod.PROVIDER_MODULES:
            if name != gemini_name:
                assert name not in sys.modules

    def test_filters_zero_entries_and_returns_copies(self, monkeypatch):
        _clear_provider_modules(monkeypatch)
        source_stats = {
            "requests": 1,
            "input_tokens": 100,
            "audio_input_tokens": 0,
            "output_tokens": 25,
            "tts_characters": 0,
        }
        _install_fake_provider(
            monkeypatch,
            "sub_tools.intelligence.anthropic",
            {
                "claude-sonnet-4": source_stats,
                "claude-idle": {
                    "requests": 0,
                    "input_tokens": 0,
                    "audio_input_tokens": 0,
                    "output_tokens": 0,
                    "tts_characters": 0,
                },
            },
        )

        collected = usage_mod.collect_usage()

        assert "claude-idle" not in collected
        assert collected["claude-sonnet-4"] == source_stats
        collected["claude-sonnet-4"]["requests"] = 999
        assert source_stats["requests"] == 1

    def test_merges_overlapping_models_across_providers(self, monkeypatch):
        _clear_provider_modules(monkeypatch)
        _install_fake_provider(
            monkeypatch,
            "sub_tools.intelligence.openai",
            {
                "whisper-1": {
                    "requests": 1,
                    "transcribe_seconds": 60.0,
                }
            },
        )
        _install_fake_provider(
            monkeypatch,
            "sub_tools.intelligence.openrouter",
            {
                "whisper-1": {
                    "requests": 2,
                    "transcribe_seconds": 30.5,
                    "input_tokens": 50,
                }
            },
        )

        collected = usage_mod.collect_usage()

        assert collected == {
            "whisper-1": {
                "requests": 3,
                "transcribe_seconds": 90.5,
                "input_tokens": 50,
            }
        }

    def test_skips_none_or_malformed_provider_modules(self, monkeypatch):
        _clear_provider_modules(monkeypatch)
        monkeypatch.setitem(sys.modules, "sub_tools.intelligence.gemini", None)
        no_usage = types.ModuleType("sub_tools.intelligence.openai")
        monkeypatch.setitem(sys.modules, "sub_tools.intelligence.openai", no_usage)
        _install_fake_provider(
            monkeypatch,
            "sub_tools.intelligence.anthropic",
            {
                "bad-entry": "not-a-dict",
                "claude-test": {"requests": 1, "input_tokens": 10, "is_flag": True},
            },
        )

        assert usage_mod.collect_usage() == {
            "claude-test": {"requests": 1, "input_tokens": 10}
        }


class TestFormatUsageSummary:
    def test_formats_llm_audio_whisper_and_tts_models(self):
        data = {
            "gemini-3.8-flash": {
                "requests": 2,
                "input_tokens": 1234,
                "audio_input_tokens": 800,
                "output_tokens": 456,
                "tts_characters": 0,
                "tts_output_tokens": 0,
            },
            "whisper-1": {
                "requests": 1,
                "input_tokens": 0,
                "audio_input_tokens": 0,
                "output_tokens": 0,
                "tts_characters": 0,
                "transcribe_seconds": 120.5,
            },
            "gpt-4o-mini-tts": {
                "requests": 10,
                "input_tokens": 0,
                "audio_input_tokens": 0,
                "output_tokens": 0,
                "tts_characters": 412,
                "transcribe_seconds": 0,
            },
            "gemini-2.5-flash-preview-tts": {
                "requests": 3,
                "tts_characters": 150,
                "tts_output_tokens": 900,
            },
            "claude-sonnet-4": {
                "requests": 1,
                "input_tokens": 500,
                "output_tokens": 200,
            },
            "audio-only-input": {
                "requests": 1,
                "audio_input_tokens": 300,
            },
            "all-zero": {
                "requests": 0,
                "input_tokens": 0,
                "output_tokens": 0,
            },
        }

        assert usage_mod.format_usage_summary(data) == [
            "gemini-3.8-flash: 2 req, 1,234 in (800 audio), 456 out",
            "whisper-1: 1 req, 120.5s audio",
            "gpt-4o-mini-tts: 10 req, 412 chars",
            "gemini-2.5-flash-preview-tts: 3 req, 150 chars, 900 tts out",
            "claude-sonnet-4: 1 req, 500 in, 200 out",
            "audio-only-input: 1 req, 300 audio in",
        ]


class TestReportAndResetUsage:
    def test_report_usage_logs_each_line_via_console_info(self, monkeypatch):
        _clear_provider_modules(monkeypatch)
        logged: list[str] = []
        monkeypatch.setattr(console_mod, "info", logged.append)
        _install_fake_provider(
            monkeypatch,
            "sub_tools.intelligence.gemini",
            {
                "gemini-3.8-flash": {
                    "requests": 2,
                    "input_tokens": 1234,
                    "audio_input_tokens": 800,
                    "output_tokens": 456,
                }
            },
        )
        _install_fake_provider(
            monkeypatch,
            "sub_tools.intelligence.openai",
            {"whisper-1": {"requests": 1, "transcribe_seconds": 120.5}},
        )

        usage_mod.report_usage()

        assert logged == [
            "gemini-3.8-flash: 2 req, 1,234 in (800 audio), 456 out",
            "whisper-1: 1 req, 120.5s audio",
        ]

    def test_report_usage_does_nothing_when_empty(self, monkeypatch):
        _clear_provider_modules(monkeypatch)
        logged: list[str] = []
        monkeypatch.setattr(console_mod, "info", logged.append)

        usage_mod.report_usage()

        assert logged == []

    def test_reset_usage_clears_loaded_provider_dicts_only(self, monkeypatch):
        _clear_provider_modules(monkeypatch)
        gemini_usage = {"gemini-3.8-flash": {"requests": 2}}
        openai_usage = {"whisper-1": {"requests": 1}}
        _install_fake_provider(
            monkeypatch, "sub_tools.intelligence.gemini", gemini_usage
        )
        _install_fake_provider(
            monkeypatch, "sub_tools.intelligence.openai", openai_usage
        )
        monkeypatch.setitem(sys.modules, "sub_tools.intelligence.anthropic", None)

        usage_mod.reset_usage()

        assert gemini_usage == {}
        assert openai_usage == {}
        assert "sub_tools.intelligence.openrouter" not in sys.modules


@pytest.fixture
def patched_main(monkeypatch):
    """Isolate config and stub side effects in main.main()."""
    snapshot = dict(config.__dict__)
    calls: list[str] = []
    monkeypatch.setattr(main_mod, "ensure_output_directory", lambda path: None)
    monkeypatch.setattr(main_mod, "header", lambda title: None)
    monkeypatch.setattr(main_mod, "error", lambda msg: None)
    monkeypatch.setattr(main_mod, "warning", lambda msg: None)
    monkeypatch.setattr(main_mod, "download_from_url", lambda: None)
    monkeypatch.setattr(main_mod, "video_to_audio", lambda: None)
    monkeypatch.setattr(main_mod, "media_to_signature", lambda: None)
    monkeypatch.setattr(main_mod, "transcribe", lambda: None)
    monkeypatch.setattr(main_mod, "translate", lambda: None)
    monkeypatch.setattr(main_mod, "dub", lambda: None)
    monkeypatch.setattr(main_mod, "report_usage", lambda: calls.append("report"))
    for env_key in (
        "GEMINI_API_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "OPENROUTER_API_KEY",
    ):
        monkeypatch.delenv(env_key, raising=False)
    try:
        yield calls
    finally:
        config.__dict__.clear()
        config.__dict__.update(snapshot)


class TestMainReportsUsage:
    @pytest.mark.parametrize("task", ["transcribe", "translate", "dub"])
    def test_reports_usage_after_ai_task_success(self, monkeypatch, patched_main, task):
        monkeypatch.setattr(
            sys,
            "argv",
            ["sub-tools", "--tasks", task, "--gemini-api-key", "k"],
        )

        main_mod.main()

        assert patched_main == ["report"]

    def test_reports_usage_even_when_ai_task_fails(self, monkeypatch, patched_main):
        def boom():
            raise RuntimeError("boom")

        monkeypatch.setattr(main_mod, "translate", boom)
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "sub-tools",
                "--tasks",
                "transcribe",
                "translate",
                "--gemini-api-key",
                "k",
            ],
        )

        with pytest.raises(SystemExit) as exc:
            main_mod.main()

        assert exc.value.code == 1
        assert patched_main == ["report"]

    def test_skips_usage_report_for_non_ai_tasks(self, monkeypatch, patched_main):
        monkeypatch.setattr(
            sys,
            "argv",
            ["sub-tools", "--tasks", "audio", "signature"],
        )

        main_mod.main()

        assert patched_main == []
