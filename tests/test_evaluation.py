import importlib.util
import io
import json
import subprocess
import sys
from pathlib import Path

import pytest

from sub_tools.evaluation import authoritative_metrics
from sub_tools.evaluation import cli as evaluation_cli


def _load_corpus_module():
    evals_dir = str(Path(__file__).resolve().parent.parent / "evals")
    spec = importlib.util.spec_from_file_location(
        "evals_corpus_test_module", Path(evals_dir) / "corpus.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    inserted = evals_dir not in sys.path
    if inserted:
        sys.path.insert(0, evals_dir)
    try:
        spec.loader.exec_module(module)
    finally:
        if inserted:
            sys.path.remove(evals_dir)
    return module


def _zero_metrics() -> dict[str, float]:
    return {
        "suber": 0.0,
        "as_wer": 0.0,
        "as_cer": 0.0,
        "as_bleu": 100.0,
        "as_ter": 0.0,
        "as_chrf": 100.0,
        "t_wer": 0.0,
        "t_cer": 0.0,
        "t_bleu": 100.0,
        "t_ter": 0.0,
        "t_chrf": 100.0,
    }


def _write_srt(path, cues):
    path.write_text("\n\n".join(cues) + "\n", encoding="utf-8")


def test_authoritative_metrics_delegate_to_subtitle_edit_rate_for_nonparallel_srt(
    tmp_path,
):
    reference_path = tmp_path / "reference.srt"
    hypothesis_path = tmp_path / "hypothesis.srt"
    _write_srt(
        reference_path,
        [
            "1\n00:00:00,000 --> 00:00:01,000\nOne two",
            "2\n00:00:01,000 --> 00:00:02,000\nThree four",
        ],
    )
    _write_srt(
        hypothesis_path,
        ["1\n00:00:00,000 --> 00:00:02,000\nOne two three four"],
    )

    result = authoritative_metrics(reference_path, hypothesis_path)

    assert set(result) == {
        "suber",
        "as_wer",
        "as_cer",
        "as_bleu",
        "as_ter",
        "as_chrf",
        "t_wer",
        "t_cer",
        "t_bleu",
        "t_ter",
        "t_chrf",
    }
    assert result["suber"] > 0.0  # segmentation differs, despite identical words
    assert result["as_wer"] == 0.0
    assert result["as_cer"] == 0.0
    assert result["as_ter"] == 0.0
    assert result["t_wer"] == 0.0
    assert result["t_cer"] == 0.0
    assert result["t_ter"] == 0.0


def test_authoritative_metrics_reports_lexical_errors(tmp_path):
    reference_path = tmp_path / "reference.srt"
    hypothesis_path = tmp_path / "hypothesis.srt"
    cue_reference = "1\n00:00:00,000 --> 00:00:02,000\nOne two"
    cue_hypothesis = "1\n00:00:00,000 --> 00:00:02,000\nOne wrong"
    _write_srt(reference_path, [cue_reference])
    _write_srt(hypothesis_path, [cue_hypothesis])

    result = authoritative_metrics(reference_path, hypothesis_path)

    assert result["suber"] > 0.0
    assert result["as_wer"] > 0.0
    assert result["as_cer"] > 0.0
    assert result["as_ter"] > 0.0
    assert result["as_chrf"] < 100.0
    assert result["t_wer"] > 0.0
    assert result["t_cer"] > 0.0
    assert result["t_ter"] > 0.0
    assert result["t_chrf"] < 100.0


def test_markdown_escapes_pipes_newlines_and_backticks():
    report = {
        "reference": "dir/ref|a`b.srt",
        "language": "en",
        "variants": [
            {"name": "model | v1\nfast", "metrics": _zero_metrics()},
            {"name": "plain", "metrics": _zero_metrics()},
        ],
    }

    rendered = evaluation_cli._markdown(report)

    assert "Reference: ``dir/ref\\|a`b.srt`` · `en`" in rendered
    assert "| model \\| v1 fast | 0.000% |" in rendered
    table_lines = [line for line in rendered.splitlines() if line.startswith("|")]
    assert len(table_lines) == 4


def test_markdown_pads_code_span_when_reference_starts_or_ends_with_backtick():
    report = {
        "reference": "`weird`",
        "language": "en",
        "variants": [{"name": "ok", "metrics": _zero_metrics()}],
    }

    rendered = evaluation_cli._markdown(report)

    assert "Reference: `` `weird` `` · `en`" in rendered


def test_evaluation_cli_writes_json_and_markdown_reports(tmp_path, monkeypatch):
    reference_path = tmp_path / "reference.srt"
    hypothesis_path = tmp_path / "hypothesis.srt"
    cue = "1\n00:00:00,000 --> 00:00:02,000\nOne two"
    _write_srt(reference_path, [cue])
    _write_srt(hypothesis_path, [cue])
    output_json = tmp_path / "reports" / "eval.json"
    output_md = tmp_path / "reports" / "eval.md"

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "sub-tools-eval",
            "--reference",
            str(reference_path),
            "--hypothesis",
            f"alpha|beta={hypothesis_path}",
            "--output",
            str(output_json),
            "--markdown",
            str(output_md),
        ],
    )

    evaluation_cli.main()

    payload = json.loads(output_json.read_text(encoding="utf-8"))
    assert payload["reference"] == str(reference_path)
    assert payload["variants"][0]["name"] == "alpha|beta"
    assert payload["variants"][0]["metrics"]["suber"] == 0.0

    md = output_md.read_text(encoding="utf-8")
    assert "| alpha\\|beta |" in md


def test_corpus_download_streams_atomically(tmp_path, monkeypatch):
    corpus = _load_corpus_module()
    destination = tmp_path / "clip.webm"
    data = b"chunk-1-" + b"x" * 10000

    class _FakeResponse(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.close()

    monkeypatch.setattr(
        corpus.urllib.request,
        "urlopen",
        lambda request, timeout=600: _FakeResponse(data),
    )

    corpus._download("https://example.com/clip.webm", destination)

    assert destination.read_bytes() == data
    assert list(tmp_path.iterdir()) == [destination]


def test_corpus_download_cleans_up_temp_file_on_error(tmp_path, monkeypatch):
    corpus = _load_corpus_module()
    destination = tmp_path / "clip.webm"

    class _FailingResponse:
        def __init__(self):
            self.sent = False

        def read(self, size=-1):
            if not self.sent:
                self.sent = True
                return b"partial"
            raise OSError("connection reset")

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

    monkeypatch.setattr(
        corpus.urllib.request,
        "urlopen",
        lambda request, timeout=600: _FailingResponse(),
    )

    with pytest.raises(OSError, match="connection reset"):
        corpus._download("https://example.com/clip.webm", destination)

    assert not destination.exists()
    assert list(tmp_path.iterdir()) == []


def test_corpus_extract_audio_atomic_and_cleanup(tmp_path, monkeypatch):
    corpus = _load_corpus_module()
    source = tmp_path / "source.webm"
    source.write_bytes(b"video")
    audio_path = tmp_path / "out.mp3"

    def _fake_ok(cmd, check, capture_output):
        Path(cmd[-1]).write_bytes(b"mp3-bytes")
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(corpus.subprocess, "run", _fake_ok)
    corpus._extract_audio(source, audio_path)
    assert audio_path.read_bytes() == b"mp3-bytes"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["out.mp3", "source.webm"]

    def _fake_fail(cmd, check, capture_output):
        Path(cmd[-1]).write_bytes(b"partial-mp3")
        raise subprocess.CalledProcessError(1, cmd)

    monkeypatch.setattr(corpus.subprocess, "run", _fake_fail)
    with pytest.raises(subprocess.CalledProcessError):
        corpus._extract_audio(source, tmp_path / "failed.mp3")
    assert not (tmp_path / "failed.mp3").exists()
    assert sorted(p.name for p in tmp_path.iterdir()) == ["out.mp3", "source.webm"]


def test_corpus_main_guards_missing_imageinfo_and_revisions(tmp_path, monkeypatch):
    corpus = _load_corpus_module()
    monkeypatch.setattr(corpus, "MEDIA_DIR", tmp_path / "media")
    monkeypatch.setattr(corpus, "AUDIO_DIR", tmp_path / "audio")
    monkeypatch.setattr(corpus, "REFERENCE_DIR", tmp_path / "reference")
    monkeypatch.setattr(corpus, "MANIFEST", tmp_path / "manifest.json")
    monkeypatch.setattr(corpus, "SAMPLES", {"sample": "Missing.webm"})

    monkeypatch.setattr(
        corpus,
        "_post",
        lambda params: {"query": {"pages": {"1": {"title": "File:Missing.webm"}}}},
    )
    with pytest.raises(RuntimeError, match="File:Missing.webm"):
        corpus.main()

    def _fake_post(params):
        if params["prop"] == "imageinfo":
            return {
                "query": {
                    "pages": {
                        "1": {
                            "title": "File:Missing.webm",
                            "imageinfo": [
                                {
                                    "url": "https://example.com/Missing.webm?download=1",
                                    "metadata": [{"name": "length", "value": "12.3"}],
                                }
                            ],
                        }
                    }
                }
            }
        return {"query": {"pages": {"2": {"title": "TimedText:Missing.webm.en.srt"}}}}

    monkeypatch.setattr(corpus, "_post", _fake_post)
    with pytest.raises(RuntimeError, match="TimedText:Missing.webm.en.srt"):
        corpus.main()


def test_corpus_main_reextracts_zero_byte_audio(tmp_path, monkeypatch):
    corpus = _load_corpus_module()
    media_dir = tmp_path / "media"
    audio_dir = tmp_path / "audio"
    ref_dir = tmp_path / "reference"
    media_dir.mkdir()
    audio_dir.mkdir()
    monkeypatch.setattr(corpus, "MEDIA_DIR", media_dir)
    monkeypatch.setattr(corpus, "AUDIO_DIR", audio_dir)
    monkeypatch.setattr(corpus, "REFERENCE_DIR", ref_dir)
    monkeypatch.setattr(corpus, "MANIFEST", tmp_path / "manifest.json")
    monkeypatch.setattr(corpus, "SAMPLES", {"sample": "Clip.webm"})

    (audio_dir / "sample.mp3").write_bytes(b"")
    (media_dir / "Clip.webm").write_bytes(b"video-bytes")

    def _fake_post(params):
        if params["prop"] == "imageinfo":
            return {
                "query": {
                    "pages": {
                        "1": {
                            "title": "File:Clip.webm",
                            "imageinfo": [
                                {
                                    "url": "https://example.com/Clip.webm",
                                    "metadata": [{"name": "length", "value": "5.0"}],
                                }
                            ],
                        }
                    }
                }
            }
        return {
            "query": {
                "pages": {
                    "2": {
                        "title": "TimedText:Clip.webm.en.srt",
                        "revisions": [
                            {
                                "slots": {
                                    "main": {
                                        "*": "1\n00:00:00,000 --> 00:00:01,000\nHi\n"
                                    }
                                }
                            }
                        ],
                    }
                }
            }
        }

    extracted = []
    monkeypatch.setattr(corpus, "_post", _fake_post)
    monkeypatch.setattr(
        corpus,
        "_extract_audio",
        lambda src, dst: (extracted.append((src, dst)), dst.write_bytes(b"ok")),
    )

    corpus.main()

    assert extracted == [(media_dir / "Clip.webm", audio_dir / "sample.mp3")]
    assert (audio_dir / "sample.mp3").read_bytes() == b"ok"
