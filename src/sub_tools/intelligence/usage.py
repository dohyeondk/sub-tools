"""Collect, format, report, and reset accumulated provider usage metrics."""

import sys

from ..system import console

PROVIDER_MODULES = (
    "sub_tools.intelligence.gemini",
    "sub_tools.intelligence.openai",
    "sub_tools.intelligence.anthropic",
    "sub_tools.intelligence.openrouter",
)


def usage_bucket(
    usage: dict[str, dict[str, int | float]],
    model: str,
    **extra: int | float,
) -> dict[str, int | float]:
    """Return the per-model usage counter dict, creating it with defaults if missing."""
    return usage.setdefault(
        model,
        {
            "requests": 0,
            "input_tokens": 0,
            "audio_input_tokens": 0,
            "output_tokens": 0,
            "tts_characters": 0,
            **extra,
        },
    )


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def collect_usage() -> dict[str, dict[str, int | float]]:
    """Return copied usage counters from already-loaded provider modules.

    Only models with non-zero activity are included, and unloaded provider
    modules are skipped so reporting never imports unused SDKs.
    """
    collected: dict[str, dict[str, int | float]] = {}

    for module_name in PROVIDER_MODULES:
        module = sys.modules.get(module_name)
        if module is None:
            continue
        provider_usage = getattr(module, "usage", None)
        if not isinstance(provider_usage, dict):
            continue

        for model, stats in provider_usage.items():
            if not isinstance(stats, dict):
                continue
            numeric = {k: v for k, v in stats.items() if _is_number(v)}
            if not any(v > 0 for v in numeric.values()):
                continue

            if model not in collected:
                collected[model] = dict(numeric)
            else:
                target = collected[model]
                for key, value in numeric.items():
                    target[key] = target.get(key, 0) + value

    return collected


def format_usage_summary(usage: dict[str, dict[str, int | float]]) -> list[str]:
    """Format concise per-model usage lines showing only non-zero counters."""
    lines: list[str] = []

    for model, stats in usage.items():
        parts: list[str] = []

        requests = stats.get("requests", 0)
        if requests > 0:
            parts.append(f"{int(requests):,} req")

        input_tokens = stats.get("input_tokens", 0)
        audio_input_tokens = stats.get("audio_input_tokens", 0)
        if input_tokens > 0:
            if audio_input_tokens > 0:
                parts.append(
                    f"{int(input_tokens):,} in ({int(audio_input_tokens):,} audio)"
                )
            else:
                parts.append(f"{int(input_tokens):,} in")
        elif audio_input_tokens > 0:
            parts.append(f"{int(audio_input_tokens):,} audio in")

        output_tokens = stats.get("output_tokens", 0)
        if output_tokens > 0:
            parts.append(f"{int(output_tokens):,} out")

        transcribe_seconds = stats.get("transcribe_seconds", 0)
        if transcribe_seconds > 0:
            parts.append(f"{transcribe_seconds:.1f}s audio")

        tts_characters = stats.get("tts_characters", 0)
        if tts_characters > 0:
            parts.append(f"{int(tts_characters):,} chars")

        tts_output_tokens = stats.get("tts_output_tokens", 0)
        if tts_output_tokens > 0:
            parts.append(f"{int(tts_output_tokens):,} tts out")

        if parts:
            lines.append(f"{model}: {', '.join(parts)}")

    return lines


def report_usage() -> None:
    """Log each formatted usage line via ``system.console.info``."""
    for line in format_usage_summary(collect_usage()):
        console.info(line)


def reset_usage() -> None:
    """Clear ``usage`` dictionaries on all currently loaded provider modules."""
    for module_name in PROVIDER_MODULES:
        module = sys.modules.get(module_name)
        if module is None:
            continue
        provider_usage = getattr(module, "usage", None)
        if isinstance(provider_usage, dict):
            provider_usage.clear()
