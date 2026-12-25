import traceback

from sub_tools.intelligence.pipeline import transcribe, translate
from sub_tools.intelligence.usage import report_usage
from sub_tools.media.dubber import dub

from .arguments.parser import build_parser, parse_args
from .config import (
    DEFAULT_TRANSCRIPTION_THINKING_LEVEL,
    DEFAULT_TRANSLATION_THINKING_LEVEL,
    config,
)
from .media.converter import download_from_url, media_to_signature, video_to_audio
from .system.console import error, header, warning
from .system.file import ensure_output_directory


AI_TASKS = ("transcribe", "translate", "dub")


def main():
    parser = build_parser()
    parsed = parse_args(parser)

    step = 1

    def require_api_key() -> None:
        key = config.api_key
        if not (key and key.strip()):
            parsed.func()
            names = {
                "google": "Google/Gemini",
                "gemini": "Google/Gemini",
                "openai": "OpenAI",
                "anthropic": "Anthropic",
                "openrouter": "OpenRouter",
            }
            name = names[config.resolved_provider]
            if key is not None:
                raise Exception(f"{name} API key is empty or blank")
            raise Exception(f"No {name} API key provided")

    try:
        ensure_output_directory(config.output_directory)

        if "video" in config.tasks:
            header(f"{step}. Download Video")
            if not config.url:
                parsed.func()
                raise Exception("No URL provided")
            download_from_url()
            step += 1

        if "audio" in config.tasks:
            header(f"{step}. Video to Audio")
            video_to_audio()
            step += 1

        if "signature" in config.tasks:
            header(f"{step}. Audio to Signature")
            media_to_signature()
            step += 1

        if "transcribe" in config.tasks:
            require_api_key()
            if (
                config.resolved_provider not in ("google", "gemini")
                and config.transcription_thinking_level
                != DEFAULT_TRANSCRIPTION_THINKING_LEVEL
            ):
                warning(
                    f"--transcription-thinking-level is only used by Gemini providers "
                    f"and is ignored for {config.resolved_provider}."
                )
            header(f"{step}. Transcribe")
            transcribe()
            step += 1

        if "translate" in config.tasks:
            require_api_key()
            if (
                config.resolved_provider not in ("google", "gemini")
                and config.translation_thinking_level
                != DEFAULT_TRANSLATION_THINKING_LEVEL
            ):
                warning(
                    f"--translation-thinking-level is only used by Gemini providers "
                    f"and is ignored for {config.resolved_provider}."
                )
            header(f"{step}. Translate")
            translate()
            step += 1

        if "dub" in config.tasks:
            require_api_key()
            header(f"{step}. Dub")
            dub()
            step += 1

    except Exception as e:
        error(f"Error: {str(e)}")
        if config.debug:
            traceback.print_exc()
        exit(1)
    finally:
        if any(task in config.tasks for task in AI_TASKS):
            report_usage()
