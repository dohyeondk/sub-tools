"""Tests for EnvDefault and main() diagnostic output."""

import argparse
import importlib
import sys

import pytest

from sub_tools.arguments.env_default import EnvDefault
from sub_tools.arguments.parser import build_parser
from sub_tools.config import config

main_mod = importlib.import_module("sub_tools.main")


@pytest.fixture
def isolated_config():
    """Snapshot and restore global config fields mutated by parse_args()."""
    snapshot = dict(config.__dict__)
    try:
        yield config
    finally:
        config.__dict__.clear()
        config.__dict__.update(snapshot)


@pytest.fixture
def patched_main(monkeypatch, isolated_config):
    """Patch external side effects in main.main() and record console calls."""
    errors: list[str] = []
    warnings: list[str] = []
    monkeypatch.setattr(main_mod, "ensure_output_directory", lambda path: None)
    monkeypatch.setattr(main_mod, "header", lambda title: None)
    monkeypatch.setattr(main_mod, "error", errors.append)
    monkeypatch.setattr(main_mod, "warning", warnings.append)
    monkeypatch.setattr(main_mod, "transcribe", lambda: None)
    monkeypatch.setattr(main_mod, "translate", lambda: None)
    monkeypatch.setattr(main_mod, "dub", lambda: None)
    for env_key in (
        "GEMINI_API_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "OPENROUTER_API_KEY",
    ):
        monkeypatch.delenv(env_key, raising=False)
    return errors, warnings


def _make_parser(env_name="TEST_API_KEY", required=True, default=None):
    parser = argparse.ArgumentParser(prog="test")
    action = parser.add_argument(
        "--api-key",
        action=EnvDefault,
        env_name=env_name,
        required=required,
        default=default,
    )
    return parser, action


class TestEnvDefault:
    def test_unset_env_keeps_default_and_required(self, monkeypatch):
        monkeypatch.delenv("TEST_API_KEY", raising=False)
        parser, action = _make_parser(required=True, default=None)

        assert action.default is None
        assert action.required is True
        assert action.env_var_empty is False
        with pytest.raises(SystemExit):
            parser.parse_args([])

    def test_unset_env_with_non_empty_default_clears_required(self, monkeypatch):
        monkeypatch.delenv("TEST_API_KEY", raising=False)
        parser, action = _make_parser(required=True, default="fallback")

        assert action.default == "fallback"
        assert action.required is False
        assert action.env_var_empty is False
        assert parser.parse_args([]).api_key == "fallback"

    def test_set_env_uses_value_and_clears_required(self, monkeypatch):
        monkeypatch.setenv("TEST_API_KEY", "env-secret")
        parser, action = _make_parser(required=True, default=None)

        assert action.default == "env-secret"
        assert action.required is False
        assert action.env_var_empty is False
        assert parser.parse_args([]).api_key == "env-secret"

    @pytest.mark.parametrize("blank_value", ["", "   ", "\t\n"])
    def test_blank_env_leaves_none_default_and_keeps_required(
        self, monkeypatch, blank_value
    ):
        monkeypatch.setenv("TEST_API_KEY", blank_value)
        parser, action = _make_parser(required=True, default=None)

        assert action.default is None
        assert action.required is True
        assert action.env_var_empty is True
        with pytest.raises(SystemExit):
            parser.parse_args([])

    @pytest.mark.parametrize("blank_value", ["", "   ", "\t\n"])
    def test_blank_env_preserves_non_empty_default(self, monkeypatch, blank_value):
        monkeypatch.setenv("TEST_API_KEY", blank_value)
        parser, action = _make_parser(required=True, default="fallback")

        assert action.default == "fallback"
        assert action.required is False
        assert action.env_var_empty is True
        assert parser.parse_args([]).api_key == "fallback"

    @pytest.mark.parametrize("env_value", [None, "env-secret", "", "   "])
    def test_explicit_cli_value_overrides_env(self, monkeypatch, env_value):
        if env_value is None:
            monkeypatch.delenv("TEST_API_KEY", raising=False)
        else:
            monkeypatch.setenv("TEST_API_KEY", env_value)
        parser, _ = _make_parser(required=True, default=None)

        assert parser.parse_args(["--api-key", "cli-secret"]).api_key == "cli-secret"

    def test_build_parser_records_blank_env_var(self, monkeypatch):
        monkeypatch.setenv("GEMINI_API_KEY", "   ")
        parser = build_parser()
        gemini_action = next(a for a in parser._actions if a.dest == "gemini_api_key")

        assert gemini_action.env_var_empty is True
        assert gemini_action.default is None
        assert parser.parse_args([]).gemini_api_key is None


class TestMainDiagnostics:
    def test_debug_prints_traceback(self, monkeypatch, capsys, patched_main):
        errors, _ = patched_main

        def boom():
            raise RuntimeError("boom")

        monkeypatch.setattr(main_mod, "transcribe", boom)
        monkeypatch.setattr(
            sys,
            "argv",
            ["sub-tools", "--debug", "--tasks", "transcribe", "--gemini-api-key", "k"],
        )

        with pytest.raises(SystemExit) as exc:
            main_mod.main()

        assert exc.value.code == 1
        assert errors == ["Error: boom"]
        stderr = capsys.readouterr().err
        assert "Traceback" in stderr
        assert "RuntimeError: boom" in stderr

    def test_without_debug_omits_traceback(self, monkeypatch, capsys, patched_main):
        errors, _ = patched_main

        def boom():
            raise RuntimeError("boom")

        monkeypatch.setattr(main_mod, "transcribe", boom)
        monkeypatch.setattr(
            sys,
            "argv",
            ["sub-tools", "--tasks", "transcribe", "--gemini-api-key", "k"],
        )

        with pytest.raises(SystemExit) as exc:
            main_mod.main()

        assert exc.value.code == 1
        assert errors == ["Error: boom"]
        assert "Traceback" not in capsys.readouterr().err

    @pytest.mark.parametrize("blank_value", ["", "   "])
    def test_blank_api_key_reports_empty_or_blank(
        self, monkeypatch, patched_main, blank_value
    ):
        errors, _ = patched_main
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "sub-tools",
                "--tasks",
                "transcribe",
                "--provider",
                "openai",
                "--openai-api-key",
                blank_value,
            ],
        )

        with pytest.raises(SystemExit) as exc:
            main_mod.main()

        assert exc.value.code == 1
        assert len(errors) == 1
        assert "OpenAI" in errors[0]
        assert "empty" in errors[0].lower() or "blank" in errors[0].lower()
        assert "No OpenAI API key provided" not in errors[0]

    def test_unset_api_key_reports_missing(self, monkeypatch, patched_main):
        errors, _ = patched_main
        monkeypatch.setattr(
            sys,
            "argv",
            ["sub-tools", "--tasks", "transcribe", "--provider", "openai"],
        )

        with pytest.raises(SystemExit) as exc:
            main_mod.main()

        assert exc.value.code == 1
        assert errors == ["Error: No OpenAI API key provided"]

    def test_non_gemini_non_default_thinking_levels_warn(
        self, monkeypatch, patched_main
    ):
        errors, warnings = patched_main
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "sub-tools",
                "--tasks",
                "transcribe",
                "translate",
                "--provider",
                "openai",
                "--openai-api-key",
                "k",
                "--transcription-thinking-level",
                "low",
                "--translation-thinking-level",
                "high",
            ],
        )

        main_mod.main()

        assert errors == []
        assert len(warnings) == 2
        assert "--transcription-thinking-level" in warnings[0]
        assert "openai" in warnings[0]
        assert "--translation-thinking-level" in warnings[1]
        assert "openai" in warnings[1]

    def test_non_gemini_default_thinking_levels_do_not_warn(
        self, monkeypatch, patched_main
    ):
        errors, warnings = patched_main
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "sub-tools",
                "--tasks",
                "transcribe",
                "translate",
                "--provider",
                "openai",
                "--openai-api-key",
                "k",
            ],
        )

        main_mod.main()

        assert errors == []
        assert warnings == []

    @pytest.mark.parametrize("provider", ["google", "gemini"])
    def test_gemini_non_default_thinking_levels_do_not_warn(
        self, monkeypatch, patched_main, provider
    ):
        errors, warnings = patched_main
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "sub-tools",
                "--tasks",
                "transcribe",
                "translate",
                "--provider",
                provider,
                "--gemini-api-key",
                "k",
                "--transcription-thinking-level",
                "low",
                "--translation-thinking-level",
                "high",
            ],
        )

        main_mod.main()

        assert errors == []
        assert warnings == []
