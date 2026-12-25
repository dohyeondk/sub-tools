import os

from sub_tools.config import config
from sub_tools.system import file as file_mod
from sub_tools.system.file import (
    ensure_output_directory,
    output_path,
    resolve_audio_path,
    should_skip,
)


class TestEnsureOutputDirectory:
    """Tests for ensure_output_directory function."""

    def test_creates_output_directory_without_changing_cwd(self, tmp_path):
        """Test that output directory is created without calling os.chdir."""
        original_cwd = os.getcwd()
        target = tmp_path / "output"

        ensure_output_directory(str(target))

        assert target.exists()
        assert target.is_dir()
        assert os.getcwd() == original_cwd

    def test_does_not_fail_if_exists(self, tmp_path):
        """Test that function doesn't fail if directory already exists."""
        original_cwd = os.getcwd()
        target = tmp_path / "output"
        os.makedirs(target)

        ensure_output_directory(str(target))  # Should not raise

        assert target.exists()
        assert os.getcwd() == original_cwd


class TestOutputPath:
    """Tests for output_path helper."""

    def test_returns_absolute_path_unchanged(self, tmp_path, monkeypatch):
        out_dir = tmp_path / "out"
        abs_file = tmp_path / "elsewhere" / "video.mp4"
        monkeypatch.setattr(config, "output_directory", str(out_dir))

        assert output_path(str(abs_file)) == str(abs_file)

    def test_joins_relative_filename_with_output_directory(self, tmp_path, monkeypatch):
        out_dir = tmp_path / "out"
        monkeypatch.setattr(config, "output_directory", str(out_dir))

        assert output_path("en.srt") == str(out_dir / "en.srt")


class TestResolveAudioPath:
    """Tests for resolve_audio_path helper."""

    def test_returns_absolute_path_unchanged(self, tmp_path, monkeypatch):
        out_dir = tmp_path / "out"
        abs_audio = tmp_path / "input" / "audio.mp3"
        monkeypatch.setattr(config, "output_directory", str(out_dir))
        monkeypatch.setattr(config, "audio_file", str(abs_audio))

        assert resolve_audio_path() == str(abs_audio)

    def test_prefers_existing_relative_path_in_cwd(self, tmp_path, monkeypatch):
        cwd_dir = tmp_path / "cwd"
        out_dir = tmp_path / "out"
        cwd_dir.mkdir()
        out_dir.mkdir()
        (cwd_dir / "audio.mp3").write_bytes(b"local")
        (out_dir / "audio.mp3").write_bytes(b"output")

        monkeypatch.chdir(cwd_dir)
        monkeypatch.setattr(config, "output_directory", str(out_dir))
        monkeypatch.setattr(config, "audio_file", "audio.mp3")

        assert resolve_audio_path() == "audio.mp3"

    def test_falls_back_to_output_directory_when_not_in_cwd(
        self, tmp_path, monkeypatch
    ):
        cwd_dir = tmp_path / "cwd"
        out_dir = tmp_path / "out"
        cwd_dir.mkdir()
        out_dir.mkdir()

        monkeypatch.chdir(cwd_dir)
        monkeypatch.setattr(config, "output_directory", str(out_dir))
        monkeypatch.setattr(config, "audio_file", "audio.mp3")

        assert resolve_audio_path() == str(out_dir / "audio.mp3")

    def test_accepts_explicit_filename_argument(self, tmp_path, monkeypatch):
        cwd_dir = tmp_path / "cwd"
        out_dir = tmp_path / "out"
        cwd_dir.mkdir()
        out_dir.mkdir()
        (cwd_dir / "clip.wav").write_bytes(b"clip")

        monkeypatch.chdir(cwd_dir)
        monkeypatch.setattr(config, "output_directory", str(out_dir))

        assert resolve_audio_path("clip.wav") == "clip.wav"
        assert resolve_audio_path("missing.wav") == str(out_dir / "missing.wav")


class TestShouldSkip:
    """Tests for should_skip helper."""

    def test_skips_existing_relative_file_in_output_directory(
        self, tmp_path, monkeypatch
    ):
        cwd_dir = tmp_path / "cwd"
        out_dir = tmp_path / "out"
        cwd_dir.mkdir()
        out_dir.mkdir()
        existing = out_dir / "en.srt"
        existing.write_text("sub", encoding="utf-8")

        warnings: list[str] = []
        monkeypatch.chdir(cwd_dir)
        monkeypatch.setattr(config, "output_directory", str(out_dir))
        monkeypatch.setattr(config, "overwrite", False)
        monkeypatch.setattr(file_mod, "warning", warnings.append)

        assert should_skip("en.srt") is True
        assert warnings == [f"File {existing} already exists. Skipping..."]

    def test_skips_existing_absolute_file_without_double_joining(
        self, tmp_path, monkeypatch
    ):
        out_dir = tmp_path / "out"
        out_dir.mkdir()
        existing = tmp_path / "elsewhere" / "video.mp4"
        existing.parent.mkdir()
        existing.write_bytes(b"video")

        warnings: list[str] = []
        monkeypatch.setattr(config, "output_directory", str(out_dir))
        monkeypatch.setattr(config, "overwrite", False)
        monkeypatch.setattr(file_mod, "warning", warnings.append)

        assert should_skip(str(existing)) is True
        assert warnings == [f"File {existing} already exists. Skipping..."]

    def test_does_not_skip_when_overwrite_true(self, tmp_path, monkeypatch):
        out_dir = tmp_path / "out"
        out_dir.mkdir()
        (out_dir / "en.srt").write_text("sub", encoding="utf-8")

        monkeypatch.setattr(config, "output_directory", str(out_dir))
        monkeypatch.setattr(config, "overwrite", True)

        assert should_skip("en.srt") is False

    def test_does_not_skip_when_file_missing(self, tmp_path, monkeypatch):
        out_dir = tmp_path / "out"
        out_dir.mkdir()

        monkeypatch.setattr(config, "output_directory", str(out_dir))
        monkeypatch.setattr(config, "overwrite", False)

        assert should_skip("en.srt") is False
