"""
Provider-agnostic transcription and translation.

The prompts, the repair/validate loop, and the retry policy live here; the
provider modules only know how to answer one request. The provider is selected
explicitly in config, with model-name inference retained for compatibility.
"""

import asyncio
import contextlib
import os
import tempfile
from collections.abc import Callable
from pathlib import Path
from types import ModuleType

from rich.progress import Progress

from sub_tools.system.console import info, warning
from sub_tools.system.file import output_path, resolve_audio_path, should_skip
from sub_tools.system.language import get_language_name

from ..config import config
from ..media.converter import audio_duration
from ..subtitles.repair import repair_subtitles
from ..subtitles.validator import SubtitleValidationError, find_problems

TRANSLATION_CONCURRENCY = 4


def get_provider() -> ModuleType:
    """
    Return the configured provider module.
    """
    provider_name = config.resolved_provider

    if provider_name == "openai":
        from . import openai

        return openai
    if provider_name == "openrouter":
        from . import openrouter

        return openrouter
    if provider_name == "anthropic":
        from . import anthropic

        return anthropic
    if provider_name in ("google", "gemini"):
        from . import gemini

        return gemini

    raise ValueError(f"Unsupported provider: {provider_name}")


def transcribe() -> None:
    """
    Transcribe the audio into subtitles using the configured model.
    """
    if should_skip(f"{config.source_language}.srt"):
        return

    asyncio.run(_transcribe())


async def _transcribe() -> None:
    provider = get_provider()
    if not getattr(provider, "can_transcribe_audio", lambda: True)():
        raise RuntimeError(
            "The Anthropic API does not accept audio input. Use an audio-capable "
            "provider/model for transcribe, or run Anthropic for translate with an "
            "existing source SRT."
        )

    info(f"Transcribing with {config.model}...")

    language_code = config.source_language
    language = get_language_name(language_code)

    system_instruction = f"""
    You are a professional transcriptionist.
    You will receive an audio file in {language}.

    Your task is to:
    1. Listen to the audio carefully
    2. Transcribe every spoken word accurately
    3. Split the transcript into subtitle cues that follow the speech
    4. Give every cue start and end timestamps that match when the words are spoken

    CRITICAL REQUIREMENTS:
    1. Output ONLY the subtitles as plain SRT text. No code blocks, no JSON, no explanations.
    2. Preserve the SRT format perfectly (number, timestamp, text, blank line)
    3. Every timestamp must be HH:MM:SS,mmm --> HH:MM:SS,mmm, always including the
       hours field, even after the first hour of audio
    4. Cover the entire recording from beginning to end, including the final minutes
    5. Use correct punctuation and capitalization
    6. The output must be valid SRT format

    Reply with the SRT text now.
    """

    audio_path = resolve_audio_path()
    await asyncio.to_thread(provider.prepare_audio)
    duration = await asyncio.to_thread(audio_duration, audio_path)
    await _generate_subtitles(
        output_file=output_path(f"{language_code}.srt"),
        system_instruction=system_instruction,
        text=f"Transcribe this {language} audio into an SRT subtitle file.",
        thinking_level=config.transcription_thinking_level,
        duration=duration,
    )


def translate() -> None:
    """
    Translate the source subtitles into each target language using the configured model.
    """
    asyncio.run(_translate())


async def _translate() -> None:
    source_language_code = config.source_language
    source_file = output_path(f"{source_language_code}.srt")

    srt_content = await asyncio.to_thread(Path(source_file).read_text, encoding="utf-8")

    target_language_codes = [
        language
        for language in config.languages
        if language != source_language_code and not should_skip(f"{language}.srt")
    ]

    if not target_language_codes:
        return

    info(f"Translating with {config.model}...")

    with Progress() as progress:
        progress_task = progress.add_task(
            "Translation", total=len(target_language_codes)
        )

        # Prepare the audio once, before the concurrent tasks race to do it.
        # Text-only models translate without hearing the recording.
        provider = get_provider()
        with_audio = provider.accepts_audio()
        if with_audio:
            await asyncio.to_thread(provider.prepare_audio)

        audio_path = resolve_audio_path()
        duration = (
            await asyncio.to_thread(audio_duration, audio_path)
            if with_audio or await asyncio.to_thread(os.path.exists, audio_path)
            else None
        )

        semaphore = asyncio.Semaphore(TRANSLATION_CONCURRENCY)

        async def _run_language(language_code: str) -> None:
            async with semaphore:
                await _translate_language(
                    srt_content=srt_content,
                    source_language_code=source_language_code,
                    target_language_code=language_code,
                    completion=lambda: progress.update(progress_task, advance=1),
                    duration=duration,
                )

        tasks = [
            asyncio.create_task(_run_language(language_code))
            for language_code in target_language_codes
        ]

        try:
            await asyncio.gather(*tasks)
        except BaseException:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise


async def _translate_language(
    srt_content: str,
    source_language_code: str,
    target_language_code: str,
    completion: Callable[[], None],
    duration: float | None = None,
) -> None:
    source_language = get_language_name(source_language_code)
    target_language = get_language_name(target_language_code)

    # Text-only models translate from the SRT alone; audio-capable models also
    # get the recording for context and tone.
    with_audio = get_provider().accepts_audio()
    received = (
        f"an {source_language} SRT subtitle file and the corresponding audio file"
        if with_audio
        else f"an {source_language} SRT subtitle file"
    )
    context_step = (
        "2. Listen to the audio to understand context and tone"
        if with_audio
        else "2. Use the surrounding subtitles to understand context and tone"
    )

    system_instruction = f"""
    You are a professional translator specializing in subtitle translation.
    You will receive {received}.

    Your task is to:
    1. Translate the {source_language} subtitles to {target_language}
    {context_step}
    3. Keep the exact same timing (timestamps) as the input SRT
    4. Ensure translations are natural and culturally appropriate for {target_language}

    CRITICAL REQUIREMENTS:
    1. Output ONLY the translated subtitles as plain SRT text in {target_language}. No code blocks, no JSON, no explanations.
    2. Keep ALL timestamps exactly as they are in the input SRT
    3. Return exactly the same number of cues as the input, in the same order
    4. Preserve the SRT format perfectly (number, timestamp, text, blank line)
    5. Only translate the text content, not the structure or timing
    6. All subtitle text must be in {target_language}

    Translation Guidelines:
    - Use natural, conversational {target_language}
    - Preserve the tone and meaning of the original {source_language}
    - Keep proper names in their original form unless they have standard {target_language} equivalents
    - Maintain [sound effects] in brackets
    - Use appropriate punctuation for {target_language}

    Reply with the translated SRT text in {target_language} now.
    """

    await _generate_subtitles(
        output_file=output_path(f"{target_language_code}.srt"),
        system_instruction=system_instruction,
        text=f"{source_language} SRT to translate:\n\n{srt_content}",
        reference=srt_content,
        with_audio=with_audio,
        thinking_level=config.translation_thinking_level,
        duration=duration,
    )
    completion()


async def _generate_subtitles(
    output_file: str,
    system_instruction: str,
    text: str | None = None,
    reference: str | None = None,
    with_audio: bool = True,
    thinking_level: str | None = None,
    duration: float | None = None,
) -> None:
    """
    Ask the model for subtitles, repairing and checking the answer before accepting it.

    Models get the words right far more reliably than the container, so a reply
    that fails to parse is repaired first and only re-requested if the repair
    cannot save it.
    """
    provider = get_provider()
    attempts = max(1, config.retry)
    last_errors: list[str] = []

    for attempt in range(attempts):
        content = await provider.generate(
            system_instruction=system_instruction,
            text=text,
            with_audio=with_audio,
            thinking_level=thinking_level,
        )

        if config.debug:
            await asyncio.to_thread(
                Path(f"{output_file}.attempt{attempt + 1}.raw").write_text,
                content or "",
                encoding="utf-8",
            )

        if not content or "-->" not in content:
            last_errors = ["response contained no subtitles"]
            _report_attempt(output_file, attempt, attempts, last_errors)
            continue

        repaired, notes = repair_subtitles(
            content, duration=duration, reference=reference
        )
        errors, warnings = find_problems(
            repaired, duration=duration, reference=reference
        )

        if errors:
            last_errors = errors
            _report_attempt(output_file, attempt, attempts, errors)
            continue

        _write_atomic(output_file, repaired)

        for note in notes:
            info(f"{output_file}: repaired — {note}")
        for message in warnings:
            warning(f"{output_file}: {message}")
        return

    raise SubtitleValidationError(
        f"Could not produce valid subtitles for {output_file} "
        f"after {attempts} attempt(s): {'; '.join(last_errors)}"
    )


def _write_atomic(output_file: str, content: str) -> None:
    """
    Write content to a sibling temporary file and atomically replace output_file.
    """
    parent = os.path.dirname(output_file)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=parent or ".",
            prefix=".subtools-",
            suffix=".tmp",
            delete=False,
        ) as f:
            tmp_path = f.name
            f.write(content)
        os.replace(tmp_path, output_file)
        tmp_path = None
    finally:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                os.unlink(tmp_path)


def _report_attempt(
    output_file: str, attempt: int, attempts: int, errors: list[str]
) -> None:
    """
    Explain why an answer was rejected before asking again.
    """
    reason = "; ".join(errors)
    if attempt + 1 < attempts:
        warning(
            f"{output_file}: attempt {attempt + 1}/{attempts} rejected ({reason}); retrying"
        )
    else:
        warning(f"{output_file}: attempt {attempt + 1}/{attempts} rejected ({reason})")
