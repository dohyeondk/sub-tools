"""Tests for evaluation harness modules under evals/."""

from __future__ import annotations

import importlib
import json
import sys
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

import pytest

from sub_tools.subtitles.validator import parse_strict

EVALS_DIR = Path(__file__).resolve().parent.parent / "evals"


def _load_eval_module(name: str):
    evals_path = str(EVALS_DIR)
    if evals_path not in sys.path:
        sys.path.insert(0, evals_path)
    return importlib.import_module(name)


def _cues(content: str):
    parsed, errors = parse_strict(content)
    assert not errors, f"normalize produced invalid SRT: {errors}"
    return parsed


class TestNormalize:
    def test_delegates_to_repair_subtitles(self, monkeypatch):
        eval_normalize = _load_eval_module("normalize")
        calls: list[str] = []

        def fake_repair(text: str) -> tuple[str, list[str]]:
            calls.append(text)
            return "repaired\n", ["fake note"]

        monkeypatch.setattr(eval_normalize, "repair_subtitles", fake_repair)

        assert eval_normalize.normalize("raw") == "repaired\n"
        assert calls == ["raw"]

    def test_strips_code_fences(self):
        eval_normalize = _load_eval_module("normalize")
        raw = "```srt\n1\n00:00:01,000 --> 00:00:03,000\nHello.\n```"

        cues = _cues(eval_normalize.normalize(raw))
        assert [c.text for c in cues] == ["Hello."]

    def test_supplies_missing_hours_field(self):
        eval_normalize = _load_eval_module("normalize")
        raw = "1\n11:45,980 --> 11:51,540\nAfter ten minutes.\n"

        cues = _cues(eval_normalize.normalize(raw))
        assert cues[0].start == pytest.approx(705.98)
        assert cues[0].end == pytest.approx(711.54)

    def test_rejoins_split_timestamps(self):
        eval_normalize = _load_eval_module("normalize")
        raw = "1\n00:00:17,200 -->\n00:00:21,800\nSplit cue.\n"

        cues = _cues(eval_normalize.normalize(raw))
        assert cues[0].start == pytest.approx(17.2)
        assert cues[0].end == pytest.approx(21.8)
        assert cues[0].text == "Split cue."

    def test_recovers_demoted_timestamps(self):
        eval_normalize = _load_eval_module("normalize")
        raw = (
            "1\n00:12:00,000 --> 00:12:01,500\n"
            "00:11:45,980 --> 00:11:51,540\nReal text.\n"
        )

        cues = _cues(eval_normalize.normalize(raw))
        assert len(cues) == 1
        assert cues[0].start == pytest.approx(705.98)
        assert cues[0].text == "Real text."

    def test_inserts_missing_blank_lines(self):
        eval_normalize = _load_eval_module("normalize")
        raw = (
            "1\n00:00:01,000 --> 00:00:02,000\nFirst.\n"
            "2\n00:00:03,000 --> 00:00:04,000\nSecond.\n"
        )

        cues = _cues(eval_normalize.normalize(raw))
        assert [c.text for c in cues] == ["First.", "Second."]

    def test_unwraps_json_envelope(self):
        eval_normalize = _load_eval_module("normalize")
        raw = json.dumps(
            {
                "result": (
                    "1\n00:00:01,000 --> 00:00:03,000\nWrapped line.\n\n"
                    "2\n00:00:04,000 --> 00:00:06,000\nSecond line.\n"
                )
            }
        )

        cues = _cues(eval_normalize.normalize(raw))
        assert [c.text for c in cues] == ["Wrapped line.", "Second line."]

    def test_main_writes_scored_files_and_report(self, tmp_path, monkeypatch):
        eval_normalize = _load_eval_module("normalize")
        output_dir = tmp_path / "output" / "gemini-test"
        output_dir.mkdir(parents=True)

        clean = "1\n00:00:01,000 --> 00:00:02,000\nClean.\n"
        broken = "```srt\n1\n00:00:01,000 --> 00:00:02,000\nBroken.\n```"
        (output_dir / "clean.srt").write_text(clean, encoding="utf-8")
        (output_dir / "broken.srt").write_text(broken, encoding="utf-8")

        monkeypatch.setattr(eval_normalize, "ROOT", tmp_path)
        monkeypatch.setattr(sys, "argv", ["normalize.py", "--model", "gemini-test"])

        eval_normalize.main()

        scored_broken = (tmp_path / "scored" / "gemini-test" / "broken.srt").read_text(
            encoding="utf-8"
        )
        assert [c.text for c in _cues(scored_broken)] == ["Broken."]

        report = json.loads(
            (tmp_path / "normalization" / "gemini-test.json").read_text(
                encoding="utf-8"
            )
        )
        assert report["pipeline"] == "sub-tools"
        assert report["model"] == "gemini-test"
        assert report["variant"] == "gemini-test"
        assert report["files"] == 2
        assert report["needed_repair"] == ["broken"]
        assert "broken" in report["notes"]
        assert "clean" not in report["notes"]


class TestPaths:
    @pytest.mark.parametrize(
        ("model", "expected"),
        [
            ("gemini-2.5-flash", "gemini-2.5-flash"),
            ("google/gemini 2.5:preview", "google-gemini-2.5-preview"),
            ("  ..__model-v1__..  ", "model-v1"),
            ("a/b\\c?d", "a-b-c-d"),
        ],
    )
    def test_model_variant_sanitizes(self, model, expected):
        eval_paths = _load_eval_module("paths")
        assert eval_paths.model_variant(model) == expected

    @pytest.mark.parametrize("model", ["", "   ", "///", "._-"])
    def test_model_variant_rejects_empty_or_punctuation_only(self, model):
        eval_paths = _load_eval_module("paths")
        with pytest.raises(SystemExit):
            eval_paths.model_variant(model)

    def test_cache_dir_honors_env_override(self, tmp_path, monkeypatch):
        eval_paths = _load_eval_module("paths")
        override = tmp_path / "custom-eval-cache"
        monkeypatch.setenv("SUB_TOOLS_EVAL_CACHE", str(override))

        assert eval_paths.cache_dir() == override

    def test_cache_dir_expands_user_home(self, monkeypatch):
        eval_paths = _load_eval_module("paths")
        monkeypatch.setenv("SUB_TOOLS_EVAL_CACHE", "~/my-eval-cache")

        assert eval_paths.cache_dir() == Path("~/my-eval-cache").expanduser()

    def test_cache_dir_falls_back_to_xdg_cache_home(self, tmp_path, monkeypatch):
        eval_paths = _load_eval_module("paths")
        monkeypatch.delenv("SUB_TOOLS_EVAL_CACHE", raising=False)
        monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))

        assert eval_paths.cache_dir() == tmp_path / "sub-tools" / "evals"


class TestCorpusUserAgent:
    def test_user_agent_uses_package_version(self):
        eval_corpus = _load_eval_module("corpus")
        expected_version = version("sub-tools")

        assert (
            f"sub-tools-eval/{expected_version} "
            "(https://github.com/dohyeondk/sub-tools)"
        ) == eval_corpus.UA
        assert "sub-tools-eval/0.8 " not in eval_corpus.UA

    def test_resolve_version_falls_back_when_metadata_missing(self, monkeypatch):
        eval_corpus = _load_eval_module("corpus")

        def raise_not_found(_name: str) -> str:
            raise PackageNotFoundError("sub-tools")

        monkeypatch.setattr(eval_corpus, "version", raise_not_found)

        assert eval_corpus._resolve_version() == "0.0.0+local"
