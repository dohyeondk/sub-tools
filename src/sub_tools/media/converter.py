import contextlib
import os
import re
import shutil
import subprocess
import tempfile

from sub_tools.system.file import output_path, resolve_audio_path, should_skip

from ..config import config
from ..system.console import status, warning


def _temp_output_path(output_path: str) -> str:
    parent = os.path.dirname(output_path) or "."
    _, suffix = os.path.splitext(output_path)
    fd, tmp_path = tempfile.mkstemp(prefix=".subtools-", suffix=suffix, dir=parent)
    os.close(fd)
    return tmp_path


def _unlink_quietly(path: str | None) -> None:
    if path is not None:
        with contextlib.suppress(OSError):
            os.unlink(path)


def download_from_url() -> None:
    """
    Downloads media from a URL (HLS stream or direct file) and saves it as video or audio.
    """
    if should_skip(config.video_file):
        return

    if not config.url:
        raise ValueError("No input URL configured for media download.")

    video_path = output_path(config.video_file)
    tmp_path: str | None = None
    try:
        tmp_path = _temp_output_path(video_path)
        cmd = ["ffmpeg", "-y", "-i", config.url, tmp_path]
        with status("Downloading media..."):
            subprocess.run(cmd, check=True, capture_output=True)
        os.replace(tmp_path, video_path)
        tmp_path = None
    except subprocess.CalledProcessError as e:
        raise RuntimeError(
            f"Failed to download media from {config.url}: "
            f"{e.stderr.decode(errors='replace') if e.stderr else str(e)}"
        ) from e
    finally:
        _unlink_quietly(tmp_path)


def video_to_audio() -> None:
    """
    Converts a video file to an audio file using ffmpeg.
    """
    if should_skip(config.audio_file):
        return

    video_path = output_path(config.video_file)
    if (
        not os.path.isabs(config.video_file)
        and not os.path.exists(video_path)
        and os.path.exists(config.video_file)
    ):
        video_path = config.video_file
    audio_path = output_path(config.audio_file)

    tmp_path: str | None = None
    try:
        tmp_path = _temp_output_path(audio_path)
        cmd = [
            "ffmpeg",
            "-y",
            "-i",
            video_path,
            "-vn",
            "-c:a",
            "libmp3lame",
            tmp_path,
        ]
        with status("Converting video to audio..."):
            subprocess.run(cmd, check=True, capture_output=True)
        os.replace(tmp_path, audio_path)
        tmp_path = None
    except subprocess.CalledProcessError as e:
        raise RuntimeError(
            f"Failed to convert video to audio: "
            f"{e.stderr.decode(errors='replace') if e.stderr else str(e)}"
        ) from e
    finally:
        _unlink_quietly(tmp_path)


def audio_duration(path: str) -> float | None:
    """
    Return the length of the audio in seconds, or None if it cannot be measured.

    Used to check that subtitles span the recording. A missing ffprobe is not
    fatal; the checks that need a duration are skipped instead.
    """
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        path,
    ]

    try:
        result = subprocess.run(
            cmd, check=True, capture_output=True, text=True, errors="replace"
        )
        return float(result.stdout.strip())
    except (subprocess.SubprocessError, FileNotFoundError, ValueError):
        pass

    # ffprobe is normally installed with ffmpeg, but some distributions package
    # only the latter. Its input summary still contains the exact media duration.
    try:
        result = subprocess.run(
            ["ffmpeg", "-hide_banner", "-i", path],
            check=False,
            capture_output=True,
            text=True,
            errors="replace",
        )
        match = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", result.stderr)
        if match:
            hours, minutes, seconds = match.groups()
            return int(hours) * 3600 + int(minutes) * 60 + float(seconds)
    except (subprocess.SubprocessError, FileNotFoundError):
        pass

    warning("Could not measure audio duration; skipping coverage checks.")
    return None


def media_to_signature() -> None:
    """
    Generates a signature for the media file using the shazam CLI.
    """
    if should_skip(config.signature_file):
        return

    if shutil.which("shazam") is None:
        warning("Skipping signature generation: Shazam CLI not available.")
        return

    audio_path = resolve_audio_path()
    signature_path = output_path(config.signature_file)
    cmd = [
        "shazam",
        "signature",
        "--input",
        audio_path,
        "--output",
        signature_path,
    ]

    try:
        with status("Generating signature..."):
            subprocess.run(cmd, check=True, capture_output=True)
    except subprocess.CalledProcessError as e:
        raise RuntimeError(
            f"Failed to generate signature: "
            f"{e.stderr.decode(errors='replace') if e.stderr else str(e)}"
        ) from e
