"""Automatic game translation into EasyRPG language packs (no Qt). See API.md, "Translate"."""
from .checks import LANGUAGES, UNSUPPORTED, TargetLanguage, UnsupportedLanguageError, target_language
from .extract import Script, Unit, detect_encoding
from .extract import extract as extract_script
from .pipeline import (Estimate, Options, ProgressText, Projection, TranslationResult, estimate, list_translations,
                       remove_translation, translate_game)
from .po import InstalledTranslation
from .providers import (AnthropicProvider, ClaudeCodeProvider, OpenAICompatProvider, Provider, ProviderConfig,
                        ProviderError, Usage, delete_api_key, find_claude, load_api_key, make_provider,
                        save_api_key)

__all__ = [n for n in dir() if not n.startswith("_")]
