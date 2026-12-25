import asyncio
import os
import threading
from types import SimpleNamespace

import pytest

from sub_tools.config import config
from sub_tools.intelligence import pipeline
from sub_tools.subtitles.validator import SubtitleValidationError

SAMPLE_SRT = "1\n00:00:00,000 --> 00:00:02,000\nHello world\n"


def _make_provider(
    *,
    generate,
    accepts_audio: bool = True,
    can_transcribe_audio: bool = True,
    prepare_audio=None,
):
    return SimpleNamespace(
        accepts_audio=lambda: accepts_audio,
        can_transcribe_audio=lambda: can_transcribe_audio,
        prepare_audio=prepare_audio or (lambda: None),
        generate=generate,
    )


def _configure(monkeypatch, tmp_path, *, languages=None, retry=2, audio_file=None):
    monkeypatch.setattr(config, "output_directory", str(tmp_path))
    monkeypatch.setattr(config, "source_language", "en")
    monkeypatch.setattr(config, "languages", languages or ["es"])
    monkeypatch.setattr(config, "retry", retry)
    monkeypatch.setattr(config, "debug", False)
    monkeypatch.setattr(
        config,
        "audio_file",
        str(audio_file if audio_file is not None else tmp_path / "audio.mp3"),
    )


@pytest.mark.asyncio
async def test_atomic_write_leaves_no_tmp_file_on_success(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)

    async def fake_generate(**_kwargs):
        return SAMPLE_SRT

    monkeypatch.setattr(
        pipeline, "get_provider", lambda: _make_provider(generate=fake_generate)
    )

    output = tmp_path / "es.srt"
    await pipeline._generate_subtitles(
        output_file=str(output),
        system_instruction="test",
        duration=2.0,
    )

    assert output.read_text(encoding="utf-8") == SAMPLE_SRT
    assert list(tmp_path.glob("*.tmp")) == []


@pytest.mark.asyncio
async def test_atomic_write_cleans_up_tmp_file_on_replace_failure(
    monkeypatch, tmp_path
):
    _configure(monkeypatch, tmp_path)
    output = tmp_path / "es.srt"
    output.write_text("existing content\n", encoding="utf-8")

    async def fake_generate(**_kwargs):
        return SAMPLE_SRT

    def failing_replace(_src, _dst):
        raise OSError("disk full")

    monkeypatch.setattr(
        pipeline, "get_provider", lambda: _make_provider(generate=fake_generate)
    )
    monkeypatch.setattr(os, "replace", failing_replace)

    with pytest.raises(OSError, match="disk full"):
        await pipeline._generate_subtitles(
            output_file=str(output),
            system_instruction="test",
            duration=2.0,
        )

    assert output.read_text(encoding="utf-8") == "existing content\n"
    assert list(tmp_path.glob(".subtools-*.tmp")) == []


@pytest.mark.asyncio
async def test_exhausted_retries_raise_without_writing_file(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path, retry=2)
    calls = 0

    async def bad_generate(**_kwargs):
        nonlocal calls
        calls += 1
        return "not subtitles at all"

    monkeypatch.setattr(
        pipeline, "get_provider", lambda: _make_provider(generate=bad_generate)
    )

    output = tmp_path / "en.srt"
    with pytest.raises(SubtitleValidationError, match="after 2 attempt"):
        await pipeline._generate_subtitles(
            output_file=str(output),
            system_instruction="test",
            duration=2.0,
        )

    assert calls == 2
    assert not output.exists()
    assert list(tmp_path.glob(".subtools-*.tmp")) == []


@pytest.mark.asyncio
async def test_transcribe_refuses_anthropic_audio_input(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    called = {"prepare": False, "duration": False, "generate": False}

    def fake_prepare():
        called["prepare"] = True

    def fake_duration(_path):
        called["duration"] = True
        return 2.0

    async def fake_generate(**_kwargs):
        called["generate"] = True
        return SAMPLE_SRT

    monkeypatch.setattr(
        pipeline,
        "get_provider",
        lambda: _make_provider(
            generate=fake_generate,
            accepts_audio=False,
            can_transcribe_audio=False,
            prepare_audio=fake_prepare,
        ),
    )
    monkeypatch.setattr(pipeline, "audio_duration", fake_duration)

    with pytest.raises(RuntimeError, match="Anthropic API does not accept audio"):
        await pipeline._transcribe()

    assert called == {"prepare": False, "duration": False, "generate": False}


@pytest.mark.asyncio
async def test_transcribe_offloads_blocking_audio_calls(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    loop_thread = threading.current_thread()
    threads = {}

    def fake_prepare():
        threads["prepare"] = threading.current_thread()

    def fake_duration(_path):
        threads["duration"] = threading.current_thread()
        return 2.0

    async def fake_generate(**_kwargs):
        return SAMPLE_SRT

    monkeypatch.setattr(
        pipeline,
        "get_provider",
        lambda: _make_provider(generate=fake_generate, prepare_audio=fake_prepare),
    )
    monkeypatch.setattr(pipeline, "audio_duration", fake_duration)

    await pipeline._transcribe()

    assert threads["prepare"] is not loop_thread
    assert threads["duration"] is not loop_thread
    assert (tmp_path / "en.srt").read_text(encoding="utf-8") == SAMPLE_SRT


@pytest.mark.asyncio
async def test_translate_probes_duration_once_across_languages(monkeypatch, tmp_path):
    audio_path = tmp_path / "audio.mp3"
    audio_path.write_bytes(b"fake")
    _configure(
        monkeypatch, tmp_path, languages=["es", "fr", "de"], audio_file=audio_path
    )
    (tmp_path / "en.srt").write_text(SAMPLE_SRT, encoding="utf-8")

    loop_thread = threading.current_thread()
    duration_calls = []
    prepare_threads = []

    def fake_prepare():
        prepare_threads.append(threading.current_thread())

    def fake_duration(path):
        duration_calls.append((path, threading.current_thread()))
        return 2.0

    async def fake_generate(**_kwargs):
        return SAMPLE_SRT

    monkeypatch.setattr(
        pipeline,
        "get_provider",
        lambda: _make_provider(
            generate=fake_generate,
            accepts_audio=True,
            prepare_audio=fake_prepare,
        ),
    )
    monkeypatch.setattr(pipeline, "audio_duration", fake_duration)

    await pipeline._translate()

    assert len(duration_calls) == 1
    assert duration_calls[0][0] == str(audio_path)
    assert duration_calls[0][1] is not loop_thread
    assert len(prepare_threads) == 1
    assert prepare_threads[0] is not loop_thread
    for lang in ("es", "fr", "de"):
        assert (tmp_path / f"{lang}.srt").read_text(encoding="utf-8") == SAMPLE_SRT


@pytest.mark.asyncio
async def test_translate_skips_duration_probe_for_text_only_without_audio(
    monkeypatch, tmp_path
):
    missing_audio = tmp_path / "missing.mp3"
    _configure(monkeypatch, tmp_path, languages=["es", "fr"], audio_file=missing_audio)
    (tmp_path / "en.srt").write_text(SAMPLE_SRT, encoding="utf-8")

    duration_called = False
    prepare_called = False

    def fake_prepare():
        nonlocal prepare_called
        prepare_called = True

    def fake_duration(_path):
        nonlocal duration_called
        duration_called = True
        return 2.0

    async def fake_generate(**_kwargs):
        return SAMPLE_SRT

    monkeypatch.setattr(
        pipeline,
        "get_provider",
        lambda: _make_provider(
            generate=fake_generate,
            accepts_audio=False,
            prepare_audio=fake_prepare,
        ),
    )
    monkeypatch.setattr(pipeline, "audio_duration", fake_duration)

    await pipeline._translate()

    assert duration_called is False
    assert prepare_called is False
    assert (tmp_path / "es.srt").exists()
    assert (tmp_path / "fr.srt").exists()


@pytest.mark.asyncio
async def test_translate_bounds_concurrency(monkeypatch, tmp_path):
    languages = [f"l{i}" for i in range(pipeline.TRANSLATION_CONCURRENCY + 4)]
    _configure(monkeypatch, tmp_path, languages=languages)
    (tmp_path / "en.srt").write_text(SAMPLE_SRT, encoding="utf-8")

    active = 0
    peak = 0

    async def fake_generate(**_kwargs):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.02)
        active -= 1
        return SAMPLE_SRT

    monkeypatch.setattr(
        pipeline,
        "get_provider",
        lambda: _make_provider(generate=fake_generate, accepts_audio=False),
    )
    monkeypatch.setattr(pipeline, "audio_duration", lambda _path: 2.0)

    await pipeline._translate()

    assert peak == pipeline.TRANSLATION_CONCURRENCY
    assert active == 0


@pytest.mark.asyncio
async def test_translate_cancels_sibling_tasks_on_failure(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path, languages=["es", "fr", "de"])
    (tmp_path / "en.srt").write_text(SAMPLE_SRT, encoding="utf-8")

    started = set()
    all_siblings_started = asyncio.Event()
    cancelled = set()

    async def fake_generate(system_instruction, **_kwargs):
        if "Spanish" in system_instruction:
            await all_siblings_started.wait()
            raise RuntimeError("boom")

        lang = "fr" if "French" in system_instruction else "de"
        started.add(lang)
        if started == {"fr", "de"}:
            all_siblings_started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.add(lang)
            raise

    monkeypatch.setattr(
        pipeline,
        "get_provider",
        lambda: _make_provider(generate=fake_generate, accepts_audio=False),
    )
    monkeypatch.setattr(pipeline, "audio_duration", lambda _path: 2.0)

    with pytest.raises(RuntimeError, match="boom"):
        await pipeline._translate()

    assert cancelled == {"fr", "de"}
    assert not (tmp_path / "es.srt").exists()
    assert not (tmp_path / "fr.srt").exists()
    assert not (tmp_path / "de.srt").exists()


@pytest.mark.asyncio
async def test_transcribe_resolves_relative_audio_from_cwd_with_separate_output_dir(
    monkeypatch, tmp_path
):
    cwd_dir = tmp_path / "cwd"
    out_dir = tmp_path / "out"
    cwd_dir.mkdir()
    out_dir.mkdir()
    (cwd_dir / "audio.mp3").write_bytes(b"fake")

    monkeypatch.chdir(cwd_dir)
    _configure(monkeypatch, out_dir, audio_file="audio.mp3")

    seen_duration_paths: list[str] = []

    def fake_duration(path):
        seen_duration_paths.append(path)
        return 2.0

    async def fake_generate(**_kwargs):
        return SAMPLE_SRT

    monkeypatch.setattr(
        pipeline,
        "get_provider",
        lambda: _make_provider(generate=fake_generate),
    )
    monkeypatch.setattr(pipeline, "audio_duration", fake_duration)

    await pipeline._transcribe()

    assert seen_duration_paths == ["audio.mp3"]
    assert (out_dir / "en.srt").read_text(encoding="utf-8") == SAMPLE_SRT
    assert not (cwd_dir / "en.srt").exists()
