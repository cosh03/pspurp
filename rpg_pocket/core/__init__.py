"""RPG Pocket core: everything except the UI. No Qt imports here. See API.md."""
from .archives import ArchiveKind, extract, sniff
from .audio import convert_game_audio, find_ffmpeg
from .card import Card, card_from_path, find_cards, looks_like_memory_stick
from .detect import DetectedGame, EngineKind, detect_game
from .engine_config import EngineConfig
from .errors import (ArchiveError, Cancelled, CardError, NoGameFoundError, RPGPocketError, SyncError,
                     ToolMissingError, UnsupportedGameError)
from .export import export_for_psp
from .importer import fill_rtp_for, import_game
from .itch import ItchAuthError, ItchClient, ItchError, ItchGame
from .jobs import CancelToken, ProgressFn
from .library import GameRecord, GameStatus, Library
from .report import CompatReport, Issue, Severity, build_report, human_size
from .saves import (SaveBackup, backup_all, backup_saves, delete_backup, export_backup_zip, list_backups,
                    restore_backup, restore_conflicts, saves_on_card)
from .settings import Layout, Settings
from .sync import (ActionKind, CardStatus, SyncAction, SyncPlan, SyncResult, SyncState, card_status, plan_sync,
                   run_sync, scan_card)
from .updates import UpdateCheck, check_for_updates, download_engine_update
from .version import APP_NAME, APP_VERSION

__all__ = [n for n in dir() if not n.startswith("_")]
