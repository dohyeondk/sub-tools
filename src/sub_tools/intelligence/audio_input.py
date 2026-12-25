"""Shared audio compression, temp-file lifecycle, and base64 encoding helpers."""

import base64
import contextlib
import os
import subprocess
import tempfile
from collections.abc import Callable

from ..system.console import info

# Requests inline base64 audio (about +33% size overhead), so keeping the source
# file under 15 MB keeps requests within typical 20 MB provider limits.
MAX_FILE_BYTES = 15 * 1024 * 1024

# Mono speech at this rate stays intelligible to models and fits roughly an hour
# of audio under the cap (32 kbit/s ≈ 14.4 MB/hour).
COMPRESS_BITRATE = "32k"
COMPRESS_SAMPLE_RATE = 16_000


def extension(path: str) -> str:
    """Return a lowercase file extension without the leading dot, defaulting to mp3."""
    return os.path.splitext(path)[1].lstrip(".").lower() or "mp3"


def remove_temp_file(path: str, temp_files: set[str]) -> None:
    """Delete a tracked temporary audio file if it exists and forget its path."""
    with contextlib.suppress(OSError):
        os.unlink(path)
    temp_files.discard(path)


def cleanup_temp_files(
    temp_files: set[str],
    send_files: dict[str, tuple[str, str]],
    audio_cache: dict[str, tuple[str, str]],
) -> None:
    """Remove tracked temporary audio files and clear cache entries referencing them."""
    removed = set(temp_files)
    for path in list(removed):
        remove_temp_file(path, temp_files)
    if not removed:
        return
    stale_keys = [
        key for key, (send_path, _) in send_files.items() if send_path in removed
    ]
    for key in stale_keys:
        send_files.pop(key, None)
        audio_cache.pop(key, None)


def compress(
    path: str,
    *,
    provider_name: str,
    temp_files: set[str],
) -> str:
    """Re-encode audio as mono low-bitrate MP3 so it fits within one request."""
    fd, compressed = tempfile.mkstemp(suffix=".mp3")
    os.close(fd)
    temp_files.add(compressed)
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        path,
        "-ac",
        "1",
        "-ar",
        str(COMPRESS_SAMPLE_RATE),
        "-b:a",
        COMPRESS_BITRATE,
        compressed,
    ]
    try:
        subprocess.run(cmd, check=True, capture_output=True)
    except (subprocess.CalledProcessError, FileNotFoundError) as error:
        remove_temp_file(compressed, temp_files)
        stderr = (
            error.stderr.decode(errors="replace")
            if isinstance(error, subprocess.CalledProcessError) and error.stderr
            else str(error)
        )
        raise RuntimeError(
            f"Failed to compress {path} for {provider_name} audio input: {stderr}"
        ) from error
    except BaseException:
        remove_temp_file(compressed, temp_files)
        raise

    info(
        f"Compressed {path} for {provider_name} audio input: "
        f"{os.path.getsize(path) / 1024 / 1024:.1f} MB → "
        f"{os.path.getsize(compressed) / 1024 / 1024:.1f} MB"
    )
    return compressed


def resolve_send_file(
    path: str,
    *,
    provider_name: str,
    send_files: dict[str, tuple[str, str]],
    temp_files: set[str],
    max_file_bytes: int = MAX_FILE_BYTES,
    compress_fn: Callable[[str], str] | None = None,
    oversized_hint: str = "",
) -> tuple[str, str]:
    """Return (path, format) to send, compressing oversized recordings once."""
    if path not in send_files:
        send_path, audio_ext = path, extension(path)
        if os.path.getsize(path) > max_file_bytes:
            if compress_fn is not None:
                send_path = compress_fn(path)
            else:
                send_path = compress(
                    path,
                    provider_name=provider_name,
                    temp_files=temp_files,
                )
            audio_ext = "mp3"
            if os.path.getsize(send_path) > max_file_bytes:
                remove_temp_file(send_path, temp_files)
                raise RuntimeError(
                    f"{path} is still too large for {provider_name} audio input after "
                    f"re-encoding at {COMPRESS_BITRATE}bit/s{oversized_hint}"
                )
        send_files[path] = (send_path, audio_ext)
    return send_files[path]


def encode_audio(
    path: str,
    *,
    audio_cache: dict[str, tuple[str, str]],
    send_file_fn: Callable[[], tuple[str, str]],
) -> tuple[str, str]:
    """Read and base64-encode the audio file once, returning (data, format)."""
    if path not in audio_cache:
        send_path, audio_ext = send_file_fn()
        with open(send_path, "rb") as audio:
            data = base64.b64encode(audio.read()).decode("ascii")
        audio_cache[path] = (data, audio_ext)
    return audio_cache[path]
