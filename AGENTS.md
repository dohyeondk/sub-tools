# AGENTS.md

This file provides guidance to agents when working with code in this repository.

## Project Overview

sub-tools is a Python toolkit for converting video/audio content into accurate, multilingual subtitles using Google Gemini (default), Anthropic, OpenAI, or OpenRouter models for transcription and translation, plus text-to-speech dubbing of the results. Model output is repaired and strictly validated before it is accepted. The tool supports HLS streams, direct file URLs, and local files.

## Agent loop

```bash
./setup.sh
# If `uv` is not on PATH: source ~/.local/bin/env
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run pytest -m "not slow"
uv run sub-tools --help
```

Copy `.env.example` and export a provider key before transcribe/translate/dub.
From a source checkout, always invoke `uv run sub-tools` (or `.venv/bin/sub-tools`).

## Development Setup

```bash
# Clone and setup
git clone https://github.com/dohyeondk/sub-tools.git
cd sub-tools
./setup.sh  # installs uv and runs uv sync
```

If `uv` is not on `PATH` afterward, run `source ~/.local/bin/env`.

## Common Commands

### Running the tool
```bash
# Using installed package (full pipeline)
uv run sub-tools -i <url> --languages en es fr

# With local audio file (skip video/audio tasks)
uv run sub-tools --tasks transcribe translate --audio-file audio.mp3 --languages en

# Only transcribe without translation
uv run sub-tools --tasks transcribe --audio-file audio.mp3 --languages en

# Specify a custom Gemini model for transcription and translation (default: gemini-3.8-flash)
uv run sub-tools -i <url> --languages en --model gemini-3.6-flash

# Use an OpenAI model explicitly (needs OPENAI_API_KEY)
uv run sub-tools -i <url> --languages en --provider openai --model gpt-5.6-luna

# Use an arbitrary OpenRouter model and audio model (needs OPENROUTER_API_KEY)
uv run sub-tools --tasks transcribe translate --audio-file audio.mp3 --languages en \
  --provider openrouter --model anthropic/claude-sonnet-4 \
  --audio-model google/gemini-2.5-flash

# Dub: speak the generated subtitles into a timing-aligned {language}.mp3
uv run sub-tools --tasks transcribe translate dub --audio-file audio.mp3 --languages es
```

### Testing
```bash
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run pytest -m "not slow"
uv run pytest -v -m "not slow"
```

### Contributing

When making changes to this repository, follow the contribution guidelines in `CONTRIBUTING.md`.

### Releasing

When creating a new release:
1. Update version in `pyproject.toml`
2. Run `uv sync` to update `uv.lock`
3. Commit both files: `git commit -m "chore: Bump version to X.Y.Z"`
4. Create and push tag: `git tag vX.Y.Z && git push origin main && git push origin vX.Y.Z`

### Important: After Modifying pyproject.toml

**Always run `uv sync` after making changes to `pyproject.toml`** to update the lock file (`uv.lock`). This ensures dependencies are properly resolved and the lock file stays in sync with the project configuration.

## Architecture

### Pipeline Overview

The tool operates as a multi-stage pipeline controlled by the `--tasks` parameter:

1. **video**: Downloads media from URL (HLS or direct) → `output/video.mp4`
2. **audio**: Extracts audio track → `output/audio.mp3`
3. **signature**: Generates Shazam signature for fingerprinting (macOS only)
4. **transcribe**: The selected audio-capable model turns the audio into `{source-language}.srt`
5. **translate**: The selected model translates that file into each target language
6. **dub** (opt-in): Text-to-speech speaks each `{language}.srt` into a timing-aligned `{language}.mp3`

### Key Components

**main.py**: Entry point that orchestrates the pipeline stages sequentially.

**intelligence/pipeline.py**: Provider-agnostic transcription and translation
- `transcribe()` turns audio into subtitles; `translate()` turns those subtitles into other languages
- Both run the same loop: ask the model, repair the answer, validate it, and ask again if it cannot be saved
- Exhausting the attempts raises `SubtitleValidationError`; no partial file is written
- `get_provider()` picks the explicitly selected provider module (`config.provider`), with model-name inference retained for compatibility

**intelligence/gemini.py**, **intelligence/openai.py**, **intelligence/anthropic.py**, and **intelligence/openrouter.py**: Provider modules
- Each exposes the same surface: `accepts_audio()`, `prepare_audio()`, `generate(system_instruction, text, with_audio, thinking_level)`, and `speak(text, language)` returning audio bytes when TTS is available
- Prompting and validation live in pipeline.py; the providers only talk to their API and retry transient failures
- Provider selection is explicit via `--provider google|anthropic|openai|openrouter`; omitted selection infers OpenAI from `gpt-*`, Anthropic from `claude-*`, and Gemini otherwise. Each direct provider uses its matching key field; OpenRouter uses only `OPENROUTER_API_KEY` and its dashboard-managed BYOK configuration
- Gemini uses high thinking for transcription and low thinking for translation by default; the levels can be overridden with `--transcription-thinking-level` and `--translation-thinking-level`
- OpenAI text models (gpt-5.6-*) cannot hear audio: transcription is routed to `whisper-1` on the transcription API, which answers in SRT (override with `--audio-model`; `gpt-audio-*` chat models are also accepted), while the selected model translates text-only; Gemini models hear audio natively
- OpenAI audio is inlined as base64; files over 15 MB are re-encoded to mono 32 kbit/s MP3 first, which fits about an hour of speech under the 20 MB request cap. Gemini uploads the file once and caches the handle
- OpenRouter uses the official Python SDK for async chat, segment-timestamped STT, and TTS; native Anthropic is text-only, so audio work should use an audio-capable provider/model
- Providers tally per-model token/character counts in a module-level `usage` dict for cost accounting

**media/dubber.py**: Text-to-speech dubbing of generated subtitles
- Speaks each cue with the selected provider's TTS model (defaults: `gpt-4o-mini-tts` / `gemini-2.5-flash-preview-tts` / OpenRouter's routed speech model, overridable with `--tts-model` / `--tts-voice`; native Anthropic has no TTS)
- Places each cue at its start time over silence; speech longer than its slot is sped up with ffmpeg `atempo` (capped at 2x), and overruns push later cues instead of overlapping
- `[sound effects]` and `(stage directions)` are not spoken; the output MP3 matches the original recording's length
- Timing decisions (`cue_slots`, `plan_gaps`, `atempo_filter`, `speakable_text`) are pure functions tested without ffmpeg or an API key

**subtitles/repair.py**: Structural repair of model output
- Fixes only the container, never the words: code fences, missing hours fields, split timestamps, absent blank lines, timestamps demoted into subtitle text, junk cues, impossible ranges
- When translating, restores the source timings, aligning on start times if the model dropped a cue

**subtitles/validator.py**: Strict validation
- Parses SRT itself rather than using a lenient library, which accepted a file with 337 cues of content as 101 without error
- Errors mean retry (malformed, backwards, outside the audio, stops early, lost too much of a translation); warnings mean ship it and say so

**evaluation/transcription.py**: Reference-based scoring for generated SRT files
- Keeps evaluation independent from model execution so generated outputs are scored against the same input
- Delegates SubER, AS-WER, AS-CER, AS-BLEU, AS-TER, AS-chrF, t-WER, t-CER, t-BLEU, t-TER, and t-chrF to the pinned `subtitle-edit-rate` package
- Does not implement a local quality score or duplicate the package's edit-distance code
- Run through the `sub-tools-eval` script; it does not require an API key

**evals/**: Reproducible benchmark for the `sub-tools` transcription pipeline (see `evals/README.md`)
- Fetches a public-domain corpus with human-authored reference subtitles from Wikimedia Commons
- Runs `sub-tools` with a selected Gemini model and scores its output against the human references
- `normalize.py` applies syntax-only SRT repairs before scoring
- No media is checked in: `manifest.json` holds each clip's download URL and `corpus.py` caches the files outside the repo (`SUB_TOOLS_EVAL_CACHE`, default `~/.cache/sub-tools/evals`)

**config.py**: Central configuration dataclass
- Validation thresholds (max subtitle duration, gap thresholds)
- Shared across all modules

**arguments/parser.py**: CLI argument parsing
- `EnvDefault` custom action for environment variable fallbacks
- Dynamic version resolution from package metadata


**system/**:
- `console.py`: Rich-based CLI output formatting
- `file.py`: Output directory handling and skip-if-exists behaviour
- `language.py`: ISO language code to human-readable name mapping

**media/**:
- `converter.py`: FFmpeg wrapper for video/audio operations (all functions use config)

### Important Implementation Details

**Config-Based Architecture**: All functions use the global config object instead of parameters. Functions like `download_from_url()`, `video_to_audio()`, `transcribe()`, and `translate()` take no parameters and get values from `config`.

**Model Integration**: An audio-capable selected model produces the subtitles directly from audio, and the selected model translates them from the source subtitle file plus the audio when supported. Every answer passes through repair and validation before being written, because models get the words right far more reliably than the SRT container. Provider selection is explicit, with model-name inference retained for compatibility; all providers go through the same pipeline.

## Project Structure

```
src/sub_tools/
├── main.py              # Pipeline orchestration
├── config.py            # Configuration dataclass
├── arguments/           # CLI parsing
├── evaluation/          # Reference-based subtitle evaluation
│   ├── cli.py           # sub-tools-eval command-line wrapper
│   └── transcription.py # subtitle-edit-rate metric integration
├── intelligence/        # Transcription and translation
│   ├── pipeline.py      # Provider-agnostic prompts + repair/validate loop
│   ├── retry.py         # Shared exponential backoff helper
│   ├── audio_input.py   # Shared audio compression and temp-file cleanup
│   ├── usage.py         # Usage bucket accounting and run-end reporting
│   ├── gemini.py        # Google/Gemini provider (generate + TTS)
│   ├── openai.py        # OpenAI provider (generate + TTS)
│   ├── anthropic.py     # Anthropic text provider
│   └── openrouter.py    # OpenRouter SDK provider (chat, STT, TTS)
├── subtitles/           # SRT repair and validation
├── media/               # FFmpeg operations (video/audio conversion, dubbing)
└── system/              # Console, directory, file utilities
```

## Dependencies

- **google-genai**: Google Gemini API for transcription, translation, and TTS
- **openai**: OpenAI API for transcription, translation, and TTS (used for gpt-* models)
- **anthropic**: Anthropic Messages API for text-only subtitle translation
- **openrouter**: OpenRouter's unified model, STT, and TTS SDK
- **subtitle-edit-rate**: Pinned (`0.4.0`) reference-based subtitle evaluation metrics (SubER, AS-*, t-*)
- **rich**: Terminal UI and progress bars
- **ffmpeg** (system dependency): Video/audio conversion and dub assembly
- **pycountry**: Language code handling
- **dev dependencies**: `pytest`, `pytest-asyncio`, `ruff`, and `mypy` (`audioop-lts` was removed)

## Testing

Test coverage focuses on the parts that decide whether output ships:
- `test_anthropic_provider.py`: Anthropic audio flags and client reuse/cleanup
- `test_cli_validation.py`: CLI argument validation and Rich markup escaping
- `test_config.py`: provider selection from model name and CLI options
- `test_converter.py`: media download/conversion, duration fallback, and missing Shazam handling (live HLS test marked `slow`)
- `test_directory.py`: output directory creation and path handling
- `test_dubber.py`: dub timing decisions (slots, gaps, tempo, speakable text) and runtime guards
- `test_env_default.py`: `EnvDefault` fallback and `main()` diagnostics
- `test_evals.py`: eval normalization reuse, path helpers, and dynamic User-Agent
- `test_evaluation.py`: `sub-tools-eval` metrics, Markdown escaping, CLI output, and eval corpus downloads
- `test_gemini_provider.py`: Gemini provider retries, TTS, upload lifecycle, and client reuse
- `test_language.py`: ISO 639-1, ISO 639-3, and BCP-47 language name lookup
- `test_openai_provider.py`: OpenAI compression temp-file cleanup, realtime routing, and client reuse/cleanup
- `test_openrouter_provider.py`: OpenRouter compression cleanup, `accepts_audio` hints, and SDK retry config
- `test_pipeline.py`: atomic writes, retry exhaustion, Anthropic refusal, bounded concurrency, and cancellation
- `test_provider_selection.py`: explicit provider selection, API keys, and OpenRouter routing/SRT conversion
- `test_repair.py`: every malformed shape a model actually returned
- `test_usage.py`: provider usage collection, formatting, bucket helpers, and `main()` reporting
- `test_validator.py`: what must be rejected, including files a lenient parser accepts

No integration tests for transcription (would require an API key and real audio).
