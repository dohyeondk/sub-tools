"""Fetch the public-domain evaluation corpus from Wikimedia Commons.

Each sample is a media file whose Commons ``TimedText`` page carries a
human-authored English SRT track. Nothing fetched here is stored in the
repository: `manifest.json` records the download URL for each clip and the files
themselves are cached outside the working tree (see `paths.py`). Audio is
extracted to MP3 so every variant scores the same input.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.parse
import urllib.request
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from paths import AUDIO_DIR, MANIFEST, MEDIA_DIR, REFERENCE_DIR, cache_dir


def _resolve_version() -> str:
    try:
        return version("sub-tools")
    except PackageNotFoundError:
        return "0.0.0+local"


API = "https://commons.wikimedia.org/w/api.php"
UA = f"sub-tools-eval/{_resolve_version()} (https://github.com/dohyeondk/sub-tools)"

# name -> Commons file title
SAMPLES = {
    # 2009-04-11 was tried first and dropped because its Commons subtitle track
    # was not synchronized with the media.
    "obama-2009-06-13": "2009-06-13 President Obama's Weekly Address.ogv",
    "obama-2009-09-12": "2009-09-12 President Obama's Weekly Address.ogv",
    "obama-2009-11-28": "2009-11-28 President Obama's Weekly Address.ogv",
    "nasa-hubble-36th": '"Cosmic Sea Slug" Appears in Hubble’s 36th Birthday Image (SVS15002).webm',
    "nasa-orion-10-days": "10 Days in Orion (jsc2026m000044).webm",
}

# Reference tracks label the speaker on the first cue; no ASR system is asked to
# do diarization, so the labels are dropped rather than charged to every variant.
SPEAKER_LABEL = re.compile(
    r"^(The President|Mr\. President|PRESIDENT OBAMA)\s*:\s*", re.M
)

# One upstream track has a stray blank line between a cue's timestamp and its
# text, which orphans the text into a block of its own and makes the file
# unparseable. Rejoin those; this is a syntax fix, not an edit to the wording.
ORPHANED_TEXT = re.compile(r"(-->[^\n]*)\n\n+(?!\s*\d+\s*\n\s*\d{2}:)", re.M)


def _post(params: dict) -> dict:
    params["format"] = "json"
    request = urllib.request.Request(
        API, data=urllib.parse.urlencode(params).encode(), headers={"User-Agent": UA}
    )
    with urllib.request.urlopen(request, timeout=120) as response:
        return json.load(response)


def _download(url: str, destination: Path) -> None:
    request = urllib.request.Request(url, headers={"User-Agent": UA})
    tmp_fd, tmp_name = tempfile.mkstemp(
        dir=destination.parent, prefix=f".{destination.name}.", suffix=".part"
    )
    tmp_path = Path(tmp_name)
    try:
        with (
            urllib.request.urlopen(request, timeout=600) as response,
            os.fdopen(tmp_fd, "wb") as handle,
        ):
            tmp_fd = -1
            shutil.copyfileobj(response, handle)
        os.replace(tmp_path, destination)
    except BaseException:
        if tmp_fd >= 0:
            os.close(tmp_fd)
        tmp_path.unlink(missing_ok=True)
        raise


def _extract_audio(source: Path, audio_path: Path) -> None:
    tmp_fd, tmp_name = tempfile.mkstemp(
        dir=audio_path.parent, prefix=f".{audio_path.stem}.", suffix=".mp3"
    )
    os.close(tmp_fd)
    tmp_path = Path(tmp_name)
    try:
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-i",
                str(source),
                "-vn",
                "-ac",
                "1",
                "-ar",
                "16000",
                "-b:a",
                "64k",
                str(tmp_path),
            ],
            check=True,
            capture_output=True,
        )
        os.replace(tmp_path, audio_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _duration(seconds: float, audio_path: Path) -> float:
    """Commons reports no length for some WebM files; measure the audio instead."""

    if seconds:
        return seconds
    probe = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "csv=p=0",
            str(audio_path),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    return float(probe.stdout.strip())


def main() -> None:
    for directory in (MEDIA_DIR, AUDIO_DIR, REFERENCE_DIR):
        directory.mkdir(parents=True, exist_ok=True)
    print(f"corpus cache: {cache_dir()}")

    info = _post(
        {
            "action": "query",
            "prop": "imageinfo",
            "iiprop": "url|mime|metadata",
            "titles": "|".join("File:" + title for title in SAMPLES.values()),
        }
    )
    urls = {}
    durations = {}
    for page in info["query"]["pages"].values():
        page_title = page.get("title", "<unknown>")
        imageinfo = page.get("imageinfo")
        if not imageinfo:
            raise RuntimeError(f"Missing imageinfo for Commons page: {page_title}")
        image = imageinfo[0]
        if "url" not in image:
            raise RuntimeError(f"Missing imageinfo url for Commons page: {page_title}")
        metadata = {m["name"]: m["value"] for m in image.get("metadata") or []}
        title = page_title.removeprefix("File:")
        # The API appends analytics query params; keep the bare download URL.
        urls[title] = urllib.parse.urljoin(
            image["url"], urllib.parse.urlparse(image["url"]).path
        )
        durations[title] = float(metadata.get("length", 0))

    tracks = _post(
        {
            "action": "query",
            "prop": "revisions",
            "rvprop": "content",
            "rvslots": "main",
            "titles": "|".join(
                f"TimedText:{title}.en.srt" for title in SAMPLES.values()
            ),
        }
    )
    subtitles = {}
    for page in tracks["query"]["pages"].values():
        page_title = page.get("title", "<unknown>")
        revisions = page.get("revisions")
        if not revisions:
            raise RuntimeError(f"Missing revisions for Commons page: {page_title}")
        try:
            content = revisions[0]["slots"]["main"]["*"]
        except (KeyError, TypeError) as exc:
            raise RuntimeError(
                f"Missing revision content for Commons page: {page_title}"
            ) from exc
        title = page_title.removeprefix("TimedText:").removesuffix(".en.srt")
        subtitles[title] = content

    manifest = []
    for name, title in SAMPLES.items():
        reference_path = REFERENCE_DIR / f"{name}.srt"
        text = subtitles[title].replace("﻿", "").replace("\r\n", "\n")
        text = ORPHANED_TEXT.sub(r"\1\n", text)
        reference_path.write_text(
            SPEAKER_LABEL.sub("", text).strip() + "\n", encoding="utf-8"
        )

        audio_path = AUDIO_DIR / f"{name}.mp3"
        if not audio_path.exists() or audio_path.stat().st_size == 0:
            source = MEDIA_DIR / title
            if not source.exists() or source.stat().st_size == 0:
                _download(urls[title], source)
            _extract_audio(source, audio_path)

        duration = _duration(durations[title], audio_path)
        manifest.append(
            {
                "name": name,
                "commons_file": title,
                "source_url": urls[title],
                "subtitle_url": f"https://commons.wikimedia.org/wiki/TimedText:{urllib.parse.quote(title)}.en.srt",
                "duration_seconds": round(duration, 1),
                "cues": subtitles[title].count("-->"),
            }
        )
        print(f"{name}: {duration:.0f}s, {manifest[-1]['cues']} reference cues")

    MANIFEST.write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    print(f"total {sum(m['duration_seconds'] for m in manifest) / 60:.1f} min")


if __name__ == "__main__":
    main()
