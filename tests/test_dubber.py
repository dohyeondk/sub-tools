"""
The dub task's timing decisions and runtime guards, tested without ffmpeg or an API key.
"""

import asyncio
import io
import subprocess
import wave
from pathlib import Path

import pytest

from sub_tools.media import dubber
from sub_tools.media.dubber import (
    CHANNELS,
    SAMPLE_RATE,
    SAMPLE_WIDTH,
    _dub,
    _dub_language,
    _encode_mp3,
    _speak_with_retry,
    atempo_filter,
    cue_slots,
    plan_gaps,
    speakable_text,
)
from sub_tools.subtitles.validator import Cue, SubtitleValidationError


def _make_wav(pcm: bytes) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(CHANNELS)
        wav.setsampwidth(SAMPLE_WIDTH)
        wav.setframerate(SAMPLE_RATE)
        wav.writeframes(pcm)
    return buffer.getvalue()


class _FakeHTTPError(Exception):
    def __init__(self, status_code: int, message: str = "http error"):
        super().__init__(message)
        self.status_code = status_code


class _FakeCodeError(Exception):
    def __init__(self, code: int, message: str = "api error"):
        super().__init__(message)
        self.code = code


class RateLimitError(Exception):
    pass


class APITimeoutError(Exception):
    pass


class ServiceUnavailable(Exception):
    pass


class _RateLimitWithBadRequestCode(RateLimitError):
    code = 400


class TestSpeakableText:
    def test_plain_text_is_kept(self):
        assert speakable_text("Hello there.") == "Hello there."

    def test_sound_effects_are_dropped(self):
        assert speakable_text("[door slams]") == ""

    def test_sound_effect_inside_a_line_is_removed(self):
        assert speakable_text("Wait... [gunshot] get down!") == "Wait... get down!"

    def test_parenthetical_directions_are_removed(self):
        assert speakable_text("(whispering) Come here") == "Come here"

    def test_multiline_cues_become_one_line(self):
        assert speakable_text("First line\nsecond line") == "First line second line"


class TestCueSlots:
    def test_slot_runs_to_the_next_cue(self):
        assert cue_slots([0.0, 4.0, 10.0], total_duration=12.0) == [4.0, 6.0, 2.0]

    def test_last_slot_is_unlimited_without_a_duration(self):
        assert cue_slots([0.0, 4.0], total_duration=None) == [4.0, None]

    def test_cues_sharing_a_start_get_no_slot(self):
        assert cue_slots([4.0, 4.0], total_duration=10.0) == [0.0, 6.0]


class TestPlanGaps:
    def test_segments_are_placed_at_their_start_times(self):
        gaps, pad = plan_gaps([1.0, 5.0], [2.0, 1.0], total_duration=10.0)
        assert gaps == [1.0, 2.0]
        assert pad == 4.0

    def test_overrunning_speech_pushes_the_next_segment(self):
        gaps, pad = plan_gaps([0.0, 2.0], [3.0, 1.0], total_duration=5.0)
        assert gaps == [0.0, 0.0]
        assert pad == 1.0

    def test_no_padding_without_a_duration(self):
        gaps, pad = plan_gaps([0.0], [2.0], total_duration=None)
        assert gaps == [0.0]
        assert pad == 0.0

    def test_track_never_ends_early_even_when_speech_overruns(self):
        gaps, pad = plan_gaps([0.0], [7.0], total_duration=5.0)
        assert gaps == [0.0]
        assert pad == 0.0


class TestAtempoFilter:
    def test_speech_that_fits_needs_no_filter(self):
        assert atempo_filter(1.0) is None

    def test_barely_long_speech_is_left_alone(self):
        assert atempo_filter(1.01) is None

    def test_moderate_overrun_is_a_single_stage(self):
        assert atempo_filter(1.5) == "atempo=1.50000"

    def test_large_overrun_is_chained(self):
        assert atempo_filter(3.0) == "atempo=2.00000,atempo=1.50000"


class TestSpeakWithRetry:
    @pytest.mark.parametrize(
        "error",
        [
            ValueError("bad input"),
            RuntimeError(
                "Anthropic does not provide text-to-speech through its API; "
                "select a provider with a TTS model for the dub task."
            ),
            _FakeHTTPError(400),
            _FakeHTTPError(401),
            _FakeHTTPError(403),
            _FakeHTTPError(404),
            _FakeCodeError(400),
            _RateLimitWithBadRequestCode("bad request"),
        ],
    )
    def test_permanent_error_does_not_retry_or_sleep(self, monkeypatch, error):
        monkeypatch.setattr(dubber.config, "retry", 3)
        calls = 0
        sleeps = []

        class _Provider:
            async def speak(self, text: str, language: str) -> bytes:
                nonlocal calls
                calls += 1
                raise error

        async def fake_sleep(seconds: float) -> None:
            sleeps.append(seconds)

        monkeypatch.setattr(dubber.asyncio, "sleep", fake_sleep)

        with pytest.raises(type(error)) as exc_info:
            asyncio.run(_speak_with_retry(_Provider(), "hello", "English"))

        assert exc_info.value is error
        assert calls == 1
        assert sleeps == []

    @pytest.mark.parametrize(
        "error",
        [
            TimeoutError("timed out"),
            ConnectionError("reset"),
            _FakeHTTPError(429),
            _FakeHTTPError(500),
            _FakeHTTPError(502),
            _FakeHTTPError(503),
            _FakeHTTPError(504),
            _FakeCodeError(503),
            RateLimitError("slow down"),
            APITimeoutError("sdk timeout"),
            ServiceUnavailable("unavailable"),
        ],
    )
    def test_transient_error_retries_and_succeeds(self, monkeypatch, error):
        monkeypatch.setattr(dubber.config, "retry", 3)
        calls = 0
        sleeps = []

        class _Provider:
            async def speak(self, text: str, language: str) -> bytes:
                nonlocal calls
                calls += 1
                if calls == 1:
                    raise error
                return b"ok"

        async def fake_sleep(seconds: float) -> None:
            sleeps.append(seconds)

        monkeypatch.setattr(dubber.asyncio, "sleep", fake_sleep)

        result = asyncio.run(_speak_with_retry(_Provider(), "hello", "English"))

        assert result == b"ok"
        assert calls == 2
        assert len(sleeps) == 1

    def test_exhausted_transient_retries_raise_runtime_error(self, monkeypatch):
        monkeypatch.setattr(dubber.config, "retry", 3)
        calls = 0
        sleeps = []
        error = _FakeHTTPError(503, "down")

        class _Provider:
            async def speak(self, text: str, language: str) -> bytes:
                nonlocal calls
                calls += 1
                raise error

        async def fake_sleep(seconds: float) -> None:
            sleeps.append(seconds)

        monkeypatch.setattr(dubber.asyncio, "sleep", fake_sleep)

        with pytest.raises(RuntimeError, match="Text-to-speech failed") as exc_info:
            asyncio.run(_speak_with_retry(_Provider(), "hello", "English"))

        assert exc_info.value.__cause__ is error
        assert calls == 3
        assert len(sleeps) == 2


class TestDubValidation:
    def test_rejects_unordered_cues_before_calling_tts(self, tmp_path, monkeypatch):
        srt = (
            "1\n00:00:05,000 --> 00:00:06,000\nSecond\n\n"
            "2\n00:00:01,000 --> 00:00:02,000\nFirst\n"
        )
        (tmp_path / "en.srt").write_text(srt, encoding="utf-8")
        monkeypatch.setattr(dubber.config, "output_directory", str(tmp_path))
        monkeypatch.setattr(dubber, "audio_duration", lambda path: 10.0)

        called = False

        async def fake_dub_language(language, spoken, total_duration):
            nonlocal called
            called = True

        monkeypatch.setattr(dubber, "_dub_language", fake_dub_language)

        with pytest.raises(SubtitleValidationError, match="starts before"):
            asyncio.run(_dub(["en"]))

        assert not called

    def test_rejects_backwards_cue_before_calling_tts(self, tmp_path, monkeypatch):
        srt = "1\n00:00:05,000 --> 00:00:04,000\nBackwards\n"
        (tmp_path / "en.srt").write_text(srt, encoding="utf-8")
        monkeypatch.setattr(dubber.config, "output_directory", str(tmp_path))
        monkeypatch.setattr(dubber, "audio_duration", lambda path: 10.0)

        called = False

        async def fake_dub_language(language, spoken, total_duration):
            nonlocal called
            called = True

        monkeypatch.setattr(dubber, "_dub_language", fake_dub_language)

        with pytest.raises(SubtitleValidationError, match="ends before it starts"):
            asyncio.run(_dub(["en"]))

        assert not called

    def test_warnings_and_short_coverage_do_not_fail_dub(self, tmp_path, monkeypatch):
        # 25s cue (> max_valid_duration warning), 10s gap (> inter_item_gap warning),
        # and starts 20s in / ends well before 120s total_duration.
        srt = (
            "1\n00:00:20,000 --> 00:00:45,000\nLong cue\n\n"
            "2\n00:00:55,000 --> 00:00:57,000\nAfter gap\n"
        )
        (tmp_path / "en.srt").write_text(srt, encoding="utf-8")
        monkeypatch.setattr(dubber.config, "output_directory", str(tmp_path))
        monkeypatch.setattr(dubber, "audio_duration", lambda path: 120.0)

        captured = []

        async def fake_dub_language(language, spoken, total_duration):
            captured.append((language, len(spoken), total_duration))

        monkeypatch.setattr(dubber, "_dub_language", fake_dub_language)

        asyncio.run(_dub(["en"]))

        assert captured == [("en", 2, 120.0)]

    def test_dub_reads_srt_from_output_dir_and_audio_from_cwd(
        self, tmp_path, monkeypatch
    ):
        cwd_dir = tmp_path / "cwd"
        out_dir = tmp_path / "out"
        cwd_dir.mkdir()
        out_dir.mkdir()
        (cwd_dir / "audio.mp3").write_bytes(b"audio")
        (out_dir / "en.srt").write_text(
            "1\n00:00:00,000 --> 00:00:01,000\nHello\n", encoding="utf-8"
        )

        monkeypatch.chdir(cwd_dir)
        monkeypatch.setattr(dubber.config, "output_directory", str(out_dir))
        monkeypatch.setattr(dubber.config, "audio_file", "audio.mp3")

        seen_audio: list[str] = []

        def fake_duration(path: str) -> float:
            seen_audio.append(path)
            return 2.0

        async def fake_dub_language(language, spoken, total_duration):
            pass

        monkeypatch.setattr(dubber, "audio_duration", fake_duration)
        monkeypatch.setattr(dubber, "_dub_language", fake_dub_language)

        asyncio.run(_dub(["en"]))

        assert seen_audio == ["audio.mp3"]


class TestDubLanguageStreaming:
    def test_streams_track_wav_without_bytesio_buffering(self, tmp_path, monkeypatch):
        monkeypatch.setattr(dubber.config, "output_directory", str(tmp_path))

        cue1_pcm = b"\x01\x00" * (SAMPLE_RATE // 2)  # 0.5s
        cue2_pcm = b"\x02\x00" * (SAMPLE_RATE // 2)  # 0.5s
        wavs = {
            "First": _make_wav(cue1_pcm),
            "Second": _make_wav(cue2_pcm),
        }

        class _Provider:
            async def speak(self, text: str, language: str) -> bytes:
                return wavs[text]

        monkeypatch.setattr(dubber, "get_provider", lambda: _Provider())

        # Ensure _dub_language does not construct an empty BytesIO track buffer.
        real_bytes_io = io.BytesIO
        empty_buffers_created = 0

        def tracking_bytes_io(*args, **kwargs):
            nonlocal empty_buffers_created
            if not args and not kwargs:
                empty_buffers_created += 1
            return real_bytes_io(*args, **kwargs)

        monkeypatch.setattr(dubber.io, "BytesIO", tracking_bytes_io)

        encoded: dict[str, object] = {}

        def fake_encode_mp3(wav_path: str, mp3_path: str) -> None:
            encoded["wav_path"] = wav_path
            encoded["mp3_path"] = mp3_path
            with wave.open(wav_path, "rb") as out:
                encoded["channels"] = out.getnchannels()
                encoded["sampwidth"] = out.getsampwidth()
                encoded["framerate"] = out.getframerate()
                encoded["frames"] = out.readframes(out.getnframes())

        monkeypatch.setattr(dubber, "_encode_mp3", fake_encode_mp3)

        # Include a 1.5s leading gap, a 1.25s middle gap (>1s chunk), and a 1.5s tail pad.
        spoken = [
            (Cue(index=1, start=1.5, end=2.0, text="First"), "First"),
            (Cue(index=2, start=3.25, end=3.75, text="Second"), "Second"),
        ]
        asyncio.run(_dub_language("en", spoken, total_duration=5.25))

        assert empty_buffers_created == 0
        assert str(encoded["wav_path"]).endswith("track.wav")
        assert encoded["mp3_path"] == str(tmp_path / "en.mp3")
        assert encoded["channels"] == CHANNELS
        assert encoded["sampwidth"] == SAMPLE_WIDTH
        assert encoded["framerate"] == SAMPLE_RATE

        frame_bytes = SAMPLE_WIDTH * CHANNELS
        expected = (
            b"\x00" * (int(round(1.5 * SAMPLE_RATE)) * frame_bytes)
            + cue1_pcm
            + b"\x00" * (int(round(1.25 * SAMPLE_RATE)) * frame_bytes)
            + cue2_pcm
            + b"\x00" * (int(round(1.5 * SAMPLE_RATE)) * frame_bytes)
        )
        assert encoded["frames"] == expected


class TestEncodeMp3:
    def test_encodes_via_temp_mp3_and_replaces_destination(self, tmp_path, monkeypatch):
        wav_path = tmp_path / "track.wav"
        wav_path.write_bytes(b"wav")
        mp3_path = tmp_path / "en.mp3"
        seen_outputs: list[Path] = []

        def fake_run(cmd, check, capture_output):
            temp_out = Path(cmd[-1])
            seen_outputs.append(temp_out)
            temp_out.write_bytes(b"encoded-mp3")

        monkeypatch.setattr(dubber.subprocess, "run", fake_run)

        _encode_mp3(str(wav_path), str(mp3_path))

        assert len(seen_outputs) == 1
        assert seen_outputs[0].parent == tmp_path
        assert seen_outputs[0].suffix == ".mp3"
        assert seen_outputs[0] != mp3_path
        assert not seen_outputs[0].exists()
        assert mp3_path.read_bytes() == b"encoded-mp3"

    def test_cleans_up_temp_mp3_on_ffmpeg_failure(self, tmp_path, monkeypatch):
        wav_path = tmp_path / "track.wav"
        wav_path.write_bytes(b"wav")
        mp3_path = tmp_path / "en.mp3"
        seen_outputs: list[Path] = []

        def fake_run(cmd, check, capture_output):
            temp_out = Path(cmd[-1])
            seen_outputs.append(temp_out)
            temp_out.write_bytes(b"partial-mp3")
            raise subprocess.CalledProcessError(1, cmd, stderr=b"encode boom \xff")

        monkeypatch.setattr(dubber.subprocess, "run", fake_run)

        with pytest.raises(RuntimeError, match="Failed to encode.*encode boom"):
            _encode_mp3(str(wav_path), str(mp3_path))

        assert len(seen_outputs) == 1
        assert seen_outputs[0].parent == tmp_path
        assert seen_outputs[0].suffix == ".mp3"
        assert not seen_outputs[0].exists()
        assert not mp3_path.exists()
        assert sorted(tmp_path.iterdir()) == [wav_path]
