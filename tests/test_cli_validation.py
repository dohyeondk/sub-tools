"""Tests for CLI argument validation and Rich markup escaping in console helpers."""

import io

import pytest
from rich.console import Console

from sub_tools.arguments.parser import VALID_TASKS, build_parser
from sub_tools.system import console as console_mod


class TestCliValidation:
    def test_valid_tasks_are_accepted(self):
        args = build_parser().parse_args(["--tasks", *VALID_TASKS])
        assert args.tasks == list(VALID_TASKS)

    def test_unknown_task_is_rejected(self):
        with pytest.raises(SystemExit):
            build_parser().parse_args(["--tasks", "transcribe", "unknown-task"])

    @pytest.mark.parametrize("value", ["0", "-1", "abc"])
    def test_invalid_retry_is_rejected(self, value):
        with pytest.raises(SystemExit):
            build_parser().parse_args(["--retry", value])

    def test_positive_retry_is_accepted(self):
        args = build_parser().parse_args(["--retry", "1"])
        assert args.retry == 1

    @pytest.mark.parametrize("flag", ["--begin-gap-threshold", "--end-gap-threshold"])
    @pytest.mark.parametrize("value", ["-1", "-500", "abc"])
    def test_negative_gap_thresholds_are_rejected(self, flag, value):
        with pytest.raises(SystemExit):
            build_parser().parse_args([flag, value])

    @pytest.mark.parametrize(
        "flag,attr",
        [
            ("--begin-gap-threshold", "begin_gap_threshold"),
            ("--end-gap-threshold", "end_gap_threshold"),
        ],
    )
    def test_zero_gap_threshold_is_accepted(self, flag, attr):
        args = build_parser().parse_args([flag, "0"])
        assert getattr(args, attr) == 0


class TestConsoleMarkupEscaping:
    @pytest.mark.parametrize(
        "message",
        [
            "[Errno 2] No such file or directory",
            "closing tag [/error] inside message",
            "[sound effect] hello",
            '["a", "b"]',
        ],
    )
    def test_console_helpers_escape_brackets(self, monkeypatch, capsys, message):
        buffer = io.StringIO()
        test_console = Console(file=buffer, theme=console_mod.theme, no_color=True)
        monkeypatch.setattr(console_mod, "console", test_console)

        console_mod.info(message)
        console_mod.success(message)
        console_mod.warning(message)
        console_mod.error(message)
        console_mod.log(message)
        with console_mod.status(message):
            pass

        output = buffer.getvalue()
        assert output.count(message) >= 5

        console_mod.header(message)
        captured = capsys.readouterr()
        assert message in captured.out
