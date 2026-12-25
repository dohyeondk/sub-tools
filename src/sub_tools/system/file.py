import os

from ..config import config
from .console import warning


def ensure_output_directory(path: str) -> None:
    """
    Ensures the output directory exists.
    """
    os.makedirs(path, exist_ok=True)


def output_path(filename: str) -> str:
    """
    Return an absolute path unchanged, or place a relative filename under output_directory.
    """
    if os.path.isabs(filename):
        return filename
    return os.path.join(config.output_directory, filename)


def resolve_audio_path(filename: str | None = None) -> str:
    """
    Resolve an audio path without changing the process working directory.

    Absolute paths are returned as-is. Existing relative paths win over
    output_directory so local inputs like ``--audio-file ./audio.mp3`` work
    even when ``--output`` points elsewhere.
    """
    target = filename or config.audio_file
    if os.path.isabs(target) or os.path.exists(target):
        return target
    return output_path(target)


def should_skip(file: str) -> bool:
    """
    Checks if a file should be skipped based on existence and overwrite flag.
    """
    path = output_path(file)
    if os.path.exists(path) and not config.overwrite:
        warning(f"File {path} already exists. Skipping...")
        return True
    return False
