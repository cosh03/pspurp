"""User settings, stored as JSON in the app data dir (the library itself can live elsewhere)."""
from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from enum import Enum
from pathlib import Path
from typing import Optional

from . import paths


class Layout(str, Enum):
    PER_GAME = "per-game"   # PSP/GAME/<Folder>/EBOOT.PBP + game data, one XMB entry per game
    PSPURP = "pspurp"       # PSP/GAME/PSPURP/EBOOT.PBP (cover launcher) + players/<system>/ + games/<id>/ (core/pspurp.py)

    @classmethod
    def _missing_(cls, value):
        # older values: "tuprp" (the cover launcher's old name) and "launcher" (the removed text-list launcher,
        # whose games move to the cover launcher on the next sync)
        if isinstance(value, str) and value.lower() in LEGACY_LAYOUT_VALUES:
            return cls.PSPURP
        return None


LEGACY_LAYOUT_VALUES = ("tuprp", "launcher")


# The layout a new memory stick gets until the owner picks one. PSPURP is meant to become the default:
# flipping it is this one line (Settings, onboarding and sync all read DEFAULT_LAYOUT).
DEFAULT_LAYOUT = Layout.PER_GAME


@dataclass
class Settings:
    layout: Layout = DEFAULT_LAYOUT
    library_dir: str = ""          # empty = default (app data/Library)
    rtp_dir: str = ""              # empty = no RTP folder picked yet
    auto_rtp: bool = True          # download the official RTP packs when a game needs them
    check_updates: bool = True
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
        return s

    def save(self, file: Optional[Path] = None) -> None:
        file = Path(file or paths.settings_file())
        file.parent.mkdir(parents=True, exist_ok=True)
        d = asdict(self)
        d["layout"] = self.layout.value
        tmp = file.with_suffix(".tmp")
        tmp.write_text(json.dumps(d, indent=2), encoding="utf-8")
        os.replace(tmp, file)
