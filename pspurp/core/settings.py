"""User settings, stored as JSON in the app data dir (the library itself can live elsewhere)."""
from __future__ import annotations

import json
import os
import threading
from dataclasses import asdict, dataclass, field
from enum import Enum
from pathlib import Path
from typing import Optional

from . import paths

_SAVE_LOCK = threading.Lock()


class Layout(str, Enum):
    PER_GAME = "per-game"   # PSP/GAME/<Folder>/EBOOT.PBP + game data, one XMB entry per game
    PSPURP = "pspurp"       # PSP/GAME/PSPURP/EBOOT.PBP (cover launcher) + players/<system>/ + games/<id>/ (core/pspurp.py)


# The layout a new memory stick gets until the owner picks one. PSPURP is meant to become the default:
# flipping it is this one line (Settings, onboarding and sync all read DEFAULT_LAYOUT).
DEFAULT_LAYOUT = Layout.PSPURP


# extra flag set when a settings file from before Ren'Py became a default engine is loaded: Discover adds the
# Ren'Py list to the saved engine selection once (ui/discover_page.py)
RENPY_UPGRADE = "discover_add_renpy"


@dataclass
class Settings:
    layout: Layout = DEFAULT_LAYOUT
    library_dir: str = ""          # empty = default (app data/Library)
    originals_dir: str = ""        # the folder that holds original downloads instead of the library (originals_store.py)
    originals_id: str = ""         # ... and the id in its marker file
    originals_on: bool = False     # new games' originals go there too (off while they are brought back)
    rtp_dir: str = ""              # empty = no RTP folder picked yet
    auto_rtp: bool = True          # download the official RTP packs when a game needs them
    check_updates: bool = True
    game_updates: bool = True      # look for newer versions of itch.io games once a day, quietly (core/game_updates.py)
    game_updates_at: float = 0.0   # unix time of the last automatic game-update check
    home_menu: bool = True         # PSPURP menu on HOME: install the CFW game plugin at sync (core/menu_plugin.py)
    renpy_games: bool = True       # Ren'Py import + its Discover list (experimental engine, on by default; can be hidden)
    share_compat: bool = True      # send anonymous compatibility verdicts to the community cache (core/compat_cache.py)
    psp_clock_sync: bool = True    # "Keep the PSP's clock correct": set the PSP's clock over the link (core/psp_clock.py)
    auto_sync_on_connect: bool = False   # sync as soon as the PSP connects over pspurp-link (core/pending.py)
    show_logo: bool = True         # phoenix next to the wordmark in the sidebar header (the PSP launcher has its own toggle)
    last_card: str = ""
    extra: dict = field(default_factory=dict)

    @property
    def library_path(self) -> Path:
        return Path(self.library_dir) if self.library_dir else paths.default_library_dir()

    @property
    def rtp_path(self) -> Optional[Path]:
        return Path(self.rtp_dir) if self.rtp_dir else None

    @classmethod
    def load(cls, file: Optional[Path] = None) -> "Settings":
        file = file or paths.settings_file()
        s = cls()
        try:
            data = json.loads(Path(file).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return s
        for k, v in data.items():
            if k == "layout":
                try:
                    s.layout = Layout(v)
                except ValueError:
                    pass
            elif hasattr(s, k):
                setattr(s, k, v)
        if "renpy_games" not in data:      # saved by a version before Ren'Py was a default engine
            s.extra = dict(s.extra if isinstance(s.extra, dict) else {}, **{RENPY_UPGRADE: True})
        return s

    def save(self, file: Optional[Path] = None) -> None:
        file = Path(file or paths.settings_file())
        file.parent.mkdir(parents=True, exist_ok=True)
        with _SAVE_LOCK:   # the UI and worker threads (PSP clock answer, update backup) both save
            d = asdict(self)
            d["layout"] = self.layout.value
            tmp = file.with_suffix(".tmp")
            tmp.write_text(json.dumps(d, indent=2), encoding="utf-8")
            os.replace(tmp, file)
