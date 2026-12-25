import subprocess
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from sub_tools.config import config
from sub_tools.media import converter
from sub_tools.media.converter import (
    audio_duration,
    download_from_url,
    media_to_signature,
    video_to_audio,
)

# A two-second synthetic clip (ffmpeg testsrc + sine tone) checked into the
# repository, so download tests never depend on a third-party file host. It is
# served over a local HTTP server below to keep the download path honest.
FIXTURES_DIR = Path(__file__).parent / "fixtures"

# Test HLS/m3u8 stream URL; external, exercised only by the slow suite.
TEST_M3U8_URL = (
    "http://sample.vodobox.net/skate_phantom_flex_4k/skate_phantom_flex_4k.m3u8"
)


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        pass


@pytest.fixture(scope="module")
def fixture_server():
    """
    Serve tests/fixtures on a local port for the duration of the module.
    """
    handler = partial(QuietHandler, directory=str(FIXTURES_DIR))
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        yield f"http://127.0.0.1:{server.server_address[1]}"
        server.shutdown()


@pytest.fixture
def video_url(fixture_server):
    return f"{fixture_server}/video.mp4"


class TestDownloadFromUrl:
    """Integration and unit tests for download_from_url."""

    def test_downloads_video_successfully(self, tmp_path, video_url, monkeypatch):
        """Test successful video download over HTTP."""
        video_file = tmp_path / "test_video.mp4"

        monkeypatch.setattr(config, "url", video_url)
        monkeypatch.setattr(config, "video_file", str(video_file))
        monkeypatch.setattr(config, "overwrite", True)

        download_from_url()

        assert video_file.exists()
        assert video_file.stat().st_size > 0
        assert list(tmp_path.iterdir()) == [video_file]

    def test_skips_download_if_file_exists_and_no_overwrite(
        self, tmp_path, video_url, monkeypatch
    ):
        """Test that skips download if file exists and overwrite is False."""
        video_file = tmp_path / "existing_video.mp4"
        video_file.write_text("existing content")
        original_mtime = video_file.stat().st_mtime

        monkeypatch.setattr(config, "url", video_url)
        monkeypatch.setattr(config, "video_file", str(video_file))
        monkeypatch.setattr(config, "overwrite", False)

        download_from_url()

        assert video_file.read_text() == "existing content"
        assert video_file.stat().st_mtime == original_mtime

    def test_overwrites_existing_file_when_overwrite_true(
        self, tmp_path, video_url, monkeypatch
    ):
        """Test that overwrites existing file when overwrite is True."""
        video_file = tmp_path / "existing_video.mp4"
        video_file.write_text("existing content")

        monkeypatch.setattr(config, "url", video_url)
        monkeypatch.setattr(config, "video_file", str(video_file))
        monkeypatch.setattr(config, "overwrite", True)

        download_from_url()

        assert video_file.exists()
        assert video_file.stat().st_size > 100  # Much larger than "existing content"

    def test_raises_error_on_invalid_url(self, tmp_path, fixture_server, monkeypatch):
        """Test that raises RuntimeError when the file does not exist."""
        video_file = tmp_path / "invalid.mp4"

        monkeypatch.setattr(
            config, "url", f"{fixture_server}/nonexistent-video-12345.mp4"
        )
        monkeypatch.setattr(config, "video_file", str(video_file))
        monkeypatch.setattr(config, "overwrite", True)

        with pytest.raises(RuntimeError, match="Failed to download media"):
            download_from_url()

        assert not video_file.exists()
        assert list(tmp_path.iterdir()) == []

    def test_cleans_up_temp_file_on_ffmpeg_failure(self, tmp_path, monkeypatch):
        """Test atomic temp cleanup and safe stderr decoding when download fails."""
        video_file = tmp_path / "broken.mp4"
        seen_outputs: list[Path] = []

        monkeypatch.setattr(config, "url", "https://example.invalid/video.mp4")
        monkeypatch.setattr(config, "video_file", str(video_file))
        monkeypatch.setattr(config, "overwrite", True)

        def fake_run(cmd, check, capture_output):
            temp_out = Path(cmd[-1])
            seen_outputs.append(temp_out)
            temp_out.write_bytes(b"partial")
            raise subprocess.CalledProcessError(1, cmd, stderr=b"download boom \xff")

        monkeypatch.setattr(converter.subprocess, "run", fake_run)

        with pytest.raises(
            RuntimeError, match="Failed to download media.*download boom"
        ):
            download_from_url()

        assert len(seen_outputs) == 1
        assert seen_outputs[0].parent == tmp_path
        assert seen_outputs[0].suffix == ".mp4"
        assert seen_outputs[0] != video_file
        assert not video_file.exists()
        assert list(tmp_path.iterdir()) == []

    @pytest.mark.slow
    def test_downloads_hls_stream_successfully(self, tmp_path, monkeypatch):
        """Test successful HLS/m3u8 stream download."""
        video_file = tmp_path / "test_hls_video.mp4"

        monkeypatch.setattr(config, "url", TEST_M3U8_URL)
        monkeypatch.setattr(config, "video_file", str(video_file))
        monkeypatch.setattr(config, "overwrite", True)

        download_from_url()

        assert video_file.exists()
        assert video_file.stat().st_size > 0


class TestVideoToAudio:
    """Integration and unit tests for video_to_audio function."""

    def test_skips_conversion_if_audio_exists_and_no_overwrite(
        self, tmp_path, video_url, monkeypatch
    ):
        """Test that skips conversion if audio file exists and overwrite is False."""
        video_file = tmp_path / "test_video.mp4"
        audio_file = tmp_path / "existing_audio.mp3"

        monkeypatch.setattr(config, "url", video_url)
        monkeypatch.setattr(config, "video_file", str(video_file))
        monkeypatch.setattr(config, "overwrite", True)

        download_from_url()

        audio_file.write_text("existing audio content")
        original_mtime = audio_file.stat().st_mtime

        monkeypatch.setattr(config, "audio_file", str(audio_file))
        monkeypatch.setattr(config, "overwrite", False)

        video_to_audio()

        assert audio_file.read_text() == "existing audio content"
        assert audio_file.stat().st_mtime == original_mtime

    def test_cleans_up_temp_file_on_ffmpeg_failure(self, tmp_path, monkeypatch):
        """Test atomic temp cleanup and safe stderr decoding when conversion fails."""
        audio_file = tmp_path / "broken.mp3"
        seen_outputs: list[Path] = []

        monkeypatch.setattr(config, "video_file", str(tmp_path / "input.mp4"))
        monkeypatch.setattr(config, "audio_file", str(audio_file))
        monkeypatch.setattr(config, "overwrite", True)

        def fake_run(cmd, check, capture_output):
            temp_out = Path(cmd[-1])
            seen_outputs.append(temp_out)
            temp_out.write_bytes(b"partial")
            raise subprocess.CalledProcessError(1, cmd, stderr=b"convert boom \xff")

        monkeypatch.setattr(converter.subprocess, "run", fake_run)

        with pytest.raises(
            RuntimeError, match="Failed to convert video to audio.*convert boom"
        ):
            video_to_audio()

        assert len(seen_outputs) == 1
        assert seen_outputs[0].parent == tmp_path
        assert seen_outputs[0].suffix == ".mp3"
        assert seen_outputs[0] != audio_file
        assert not audio_file.exists()
        assert list(tmp_path.iterdir()) == []

    def test_relative_paths_use_output_directory_with_cwd_video_fallback(
        self, tmp_path, monkeypatch
    ):
        cwd_dir = tmp_path / "cwd"
        out_dir = tmp_path / "out"
        cwd_dir.mkdir()
        out_dir.mkdir()
        cwd_video = cwd_dir / "video.mp4"
        cwd_video.write_bytes(b"video")

        seen_cmd: list[str] = []

        def fake_run(cmd, check, capture_output):
            seen_cmd.extend(cmd)
            Path(cmd[-1]).write_bytes(b"audio")

        monkeypatch.chdir(cwd_dir)
        monkeypatch.setattr(config, "output_directory", str(out_dir))
        monkeypatch.setattr(config, "video_file", "video.mp4")
        monkeypatch.setattr(config, "audio_file", "audio.mp3")
        monkeypatch.setattr(config, "overwrite", True)
        monkeypatch.setattr(converter.subprocess, "run", fake_run)

        video_to_audio()

        assert seen_cmd[seen_cmd.index("-i") + 1] == "video.mp4"
        assert (out_dir / "audio.mp3").read_bytes() == b"audio"
        assert not (cwd_dir / "audio.mp3").exists()


class TestAudioDuration:
    """Unit tests for audio_duration."""

    def test_returns_ffprobe_duration(self, monkeypatch):
        def fake_run(cmd, **kwargs):
            assert cmd[0] == "ffprobe"
            return subprocess.CompletedProcess(cmd, 0, stdout="12.345\n", stderr="")

        monkeypatch.setattr(converter.subprocess, "run", fake_run)

        assert audio_duration("clip.mp3") == pytest.approx(12.345)

    def test_falls_back_to_ffmpeg_when_ffprobe_missing(self, monkeypatch):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd[0])
            if cmd[0] == "ffprobe":
                raise FileNotFoundError("ffprobe not found")
            return subprocess.CompletedProcess(
                cmd,
                1,
                stdout="",
                stderr="Input #0, mp3, from 'clip.mp3':\n  Duration: 01:02:03.45, start: 0.0\n",
            )

        monkeypatch.setattr(converter.subprocess, "run", fake_run)

        assert audio_duration("clip.mp3") == pytest.approx(3723.45)
        assert calls == ["ffprobe", "ffmpeg"]

    def test_falls_back_to_ffmpeg_when_ffprobe_fails(self, monkeypatch):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd[0])
            if cmd[0] == "ffprobe":
                raise subprocess.CalledProcessError(1, cmd, stderr="probe failed")
            return subprocess.CompletedProcess(
                cmd,
                1,
                stdout="",
                stderr="  Duration: 00:01:30.50, bitrate: 128 kb/s\n",
            )

        monkeypatch.setattr(converter.subprocess, "run", fake_run)

        assert audio_duration("clip.mp3") == pytest.approx(90.5)
        assert calls == ["ffprobe", "ffmpeg"]

    def test_returns_none_when_both_fail(self, monkeypatch):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd[0])
            raise FileNotFoundError(f"{cmd[0]} not found")

        monkeypatch.setattr(converter.subprocess, "run", fake_run)

        assert audio_duration("clip.mp3") is None
        assert calls == ["ffprobe", "ffmpeg"]


class TestMediaToSignature:
    """Unit tests for media_to_signature."""

    def test_skips_cleanly_when_shazam_not_installed(self, tmp_path, monkeypatch):
        monkeypatch.setattr(config, "audio_file", str(tmp_path / "audio.mp3"))
        monkeypatch.setattr(config, "signature_file", str(tmp_path / "audio.shazam"))
        monkeypatch.setattr(config, "overwrite", True)
        monkeypatch.setattr(converter.shutil, "which", lambda _name: None)

        def fail_if_called(*args, **kwargs):
            pytest.fail("subprocess.run should not be called when shazam is absent")

        monkeypatch.setattr(converter.subprocess, "run", fail_if_called)

        media_to_signature()

        assert not (tmp_path / "audio.shazam").exists()
