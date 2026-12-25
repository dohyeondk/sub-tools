"""Repair the selected sub-tools output before scoring it."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from paths import model_variant

from sub_tools.subtitles.repair import repair_subtitles

ROOT = Path(__file__).parent


def normalize(text: str) -> str:
    repaired, _ = repair_subtitles(text)
    return repaired


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Normalize one sub-tools model run before scoring."
    )
    parser.add_argument(
        "--model", required=True, help="Gemini model used to generate the subtitles."
    )
    args = parser.parse_args()

    variant = model_variant(args.model)
    source_dir = ROOT / "output" / variant
    destination = ROOT / "scored" / variant

    if not source_dir.is_dir():
        raise SystemExit(
            f"missing {source_dir}; run evals/run_subtools.py --model {args.model} first"
        )

    destination.mkdir(parents=True, exist_ok=True)
    sources = sorted(source_dir.glob("*.srt"))
    if not sources:
        raise SystemExit(
            f"no subtitles found in {source_dir}; "
            f"run evals/run_subtools.py --model {args.model} first"
        )

    repaired = []
    notes_by_file: dict[str, list[str]] = {}
    for source_file in sources:
        original = source_file.read_text(encoding="utf-8")
        fixed, notes = repair_subtitles(original)
        (destination / source_file.name).write_text(fixed, encoding="utf-8")
        if fixed.strip() != original.replace("\r\n", "\n").strip():
            repaired.append(source_file.stem)
        if notes:
            notes_by_file[source_file.stem] = notes

    report = {
        "pipeline": "sub-tools",
        "model": args.model,
        "variant": variant,
        "files": len(sources),
        "needed_repair": repaired,
        "notes": notes_by_file,
    }
    report_path = ROOT / "normalization" / f"{variant}.json"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"{args.model}: repaired {len(repaired)}/{len(sources)}")


if __name__ == "__main__":
    main()
