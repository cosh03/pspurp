"""Shared engine settings on the card: ``PSP/GAME/EasyRPG/config.ini`` (EasyRPG Game_Config format).

The PSP port reads its global config from ``ms0:/PSP/GAME/EasyRPG/config.ini`` (game_config.cpp,
PLAYER_PSP) for standalone and launcher-folder games. Games started by the PSPURP launcher read
``PSP/GAME/PSPURP/players/easyrpg/config.ini`` (next to the shared engine EBOOT) instead, so in that layout the
settings are written to both files and read from the PSPURP one (the engine's own settings menu writes it).
Key bindings live in ``[Input]`` as
``ACTION=KEY[,KEY...]`` with EasyRPG key names (JOY_A = Cross on the PSP port).
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

from . import card as cardmod
from .cardfs import NOT_THERE

CONFIG_DIR = "EasyRPG"
CONFIG_NAME = "config.ini"

# EasyRPG key name -> PSP button (platform/psp/psp_input_buttons.cpp)
PSP_BUTTONS: dict[str, str] = {
    "JOY_A": "Cross", "JOY_B": "Circle", "JOY_X": "Square", "JOY_Y": "Triangle",
    "JOY_SHOULDER_LEFT": "L", "JOY_SHOULDER_RIGHT": "R", "JOY_START": "Start", "JOY_BACK": "Select",
    "JOY_DPAD_UP": "Up", "JOY_DPAD_DOWN": "Down", "JOY_DPAD_LEFT": "Left", "JOY_DPAD_RIGHT": "Right",
}
BUTTON_KEYS = {v: k for k, v in PSP_BUTTONS.items()}

# actions shown in Settings, in order, with plain names
ACTIONS: dict[str, str] = {
    "DECISION": "Confirm", "CANCEL": "Cancel / open menu", "SHIFT": "Shift", "FAST_FORWARD_A": "Fast forward",
    "SETTINGS_MENU": "Settings menu", "N1": "Number 1 (some games)", "N2": "Number 2 (some games)",
    "UP": "Up", "DOWN": "Down", "LEFT": "Left", "RIGHT": "Right",
}
PROTECTED = {"DECISION", "CANCEL", "UP", "DOWN", "LEFT", "RIGHT", "SETTINGS_MENU"}

DEFAULT_BINDINGS: dict[str, list[str]] = {
    "DECISION": ["JOY_A"], "CANCEL": ["JOY_B"], "FAST_FORWARD_A": ["JOY_X"], "SHIFT": ["JOY_Y"],
    "N1": ["JOY_SHOULDER_LEFT"], "N2": ["JOY_SHOULDER_RIGHT"], "SETTINGS_MENU": ["JOY_START"],
    "DOWN": ["JOY_DPAD_DOWN"], "LEFT": ["JOY_DPAD_LEFT"], "UP": ["JOY_DPAD_UP"], "RIGHT": ["JOY_DPAD_RIGHT"],
}

_SWAP = {"JOY_A": "JOY_B", "JOY_B": "JOY_A", "JOY_X": "JOY_Y", "JOY_Y": "JOY_X"}


def config_path(card_root: Path) -> Path:
    groot = cardmod.game_root(card_root)
    d = groot / CONFIG_DIR
    if groot.is_dir():
        for c in groot.iterdir():
            if c.name.lower() == CONFIG_DIR.lower():
                d = c
                break
    return d / CONFIG_NAME


def pspurp_config_path(card_root: Path) -> Optional[Path]:
    """players/easyrpg/config.ini of the PSPURP layout, when that player is on the card."""
    from . import pspurp
    d = pspurp.card_dir(card_root) / "players" / "easyrpg"
    return d / CONFIG_NAME if d.is_dir() else None


class EngineConfig:
    """Line-preserving editor for config.ini. Only ``[Input]`` keys we know are changed."""

    def __init__(self, text: str = "") -> None:
        self.lines = text.replace("\r\n", "\n").split("\n") if text else []
        self._bindings = self._parse_bindings()

    @classmethod
    def load(cls, card_root: Path) -> "EngineConfig":
        for p in (pspurp_config_path(card_root), config_path(card_root)):
            if p is None:
                continue
            try:
                return cls(p.read_text(encoding="utf-8", errors="replace"))
            except NOT_THERE:         # (one that can't be read raises: saved from the defaults, it would lose the rest)
                continue
        return cls()

    def _section_items(self, section: str) -> dict[str, str]:
        cur, out = None, {}
        for ln in self.lines:
            s = ln.strip()
            if s.startswith("[") and s.endswith("]"):
                cur = s[1:-1].strip().lower()
            elif cur == section.lower() and "=" in s and not s.startswith(";"):
                k, v = s.split("=", 1)
                out[k.strip()] = v.strip()
        return out

    def _parse_bindings(self) -> dict[str, list[str]]:
        items = self._section_items("Input")
        swap = items.get("GamepadSwapAbxy", "0") == "1"
        b = {k: list(v) for k, v in DEFAULT_BINDINGS.items()}
        for action in ACTIONS:
            if action in items:
                keys = [k.strip() for k in items[action].split(",") if k.strip()]
                if swap:  # show what the button really does, we save with the swap off
                    keys = [_SWAP.get(k, k) for k in keys]
                if keys or action not in PROTECTED:
                    b[action] = keys
        return b

    def bindings(self) -> dict[str, list[str]]:
        """action -> EasyRPG key names (effective, after any A/B swap)."""
        return {k: list(v) for k, v in self._bindings.items()}

    def bindings_for(self, actions) -> dict[str, list[str]]:
        """bindings() plus any other EasyRPG ``actions`` (e.g. "N3", "TOGGLE_FPS") the file sets. Those have no
        button by default (input_buttons.cpp), so an absent one is left out."""
        b = self.bindings()
        items = self._section_items("Input")
        swap = items.get("GamepadSwapAbxy", "0") == "1"
        for action in actions:
            if action in b or action not in items:
                continue
            keys = [k.strip() for k in items[action].split(",") if k.strip()]
            b[action] = [_SWAP.get(k, k) for k in keys] if swap else keys
        return b

    def set_keys(self, action: str, keys: list[str]) -> None:
        """Bind any EasyRPG action to EasyRPG key names, unchecked (the controls presets' EasyRPG default; an
        empty list for a protected action makes the engine keep its default)."""
        self._bindings[action] = list(keys)

    def button_bindings(self) -> dict[str, list[str]]:
        """action -> PSP button names, e.g. {'DECISION': ['Cross']}."""
        return {a: [PSP_BUTTONS.get(k, k) for k in ks] for a, ks in self._bindings.items()}

    def set_buttons(self, action: str, buttons: list[str]) -> None:
        """Bind an action to PSP buttons (names from PSP_BUTTONS values)."""
        if action not in ACTIONS:
            raise ValueError(f"unknown action {action}")
        keys = []
        for b in buttons:
            if b not in BUTTON_KEYS:
                raise ValueError(f"unknown PSP button {b}")
            keys.append(BUTTON_KEYS[b])
        if not keys and action in PROTECTED:
            raise ValueError(f"{ACTIONS[action]} needs at least one button")
        self._bindings[action] = keys

    def reset_defaults(self) -> None:
        self._bindings = {k: list(v) for k, v in DEFAULT_BINDINGS.items()}

    def text(self) -> str:
        values = {a: ",".join(ks) for a, ks in self._bindings.items()}
        values["GamepadSwapAbxy"] = "0"
        lines = list(self.lines)
        start = end = None
        for i, ln in enumerate(lines):
            s = ln.strip()
            if s.startswith("[") and s.endswith("]"):
                if start is not None and end is None:
                    end = i
                if s[1:-1].strip().lower() == "input":
                    start = i
        if start is None:
            while lines and lines[-1] == "":
                lines.pop()
            if lines:
                lines.append("")
            lines += ["[Input]"] + [f"{k}={v}" for k, v in values.items()] + [""]
            return "\n".join(lines)
        end = end if end is not None else len(lines)
        seen = set()
        for i in range(start + 1, end):
            s = lines[i].strip()
            if "=" in s:
                k = s.split("=", 1)[0].strip()
                if k in values:
                    lines[i] = f"{k}={values[k]}"
                    seen.add(k)
        missing = [f"{k}={v}" for k, v in values.items() if k not in seen]
        insert_at = end
        while insert_at > start + 1 and lines[insert_at - 1].strip() == "":
            insert_at -= 1
        lines[insert_at:insert_at] = missing
        return "\n".join(lines)

    def save(self, card_root: Path) -> Path:
        p = config_path(card_root)
        for target in (p, pspurp_config_path(card_root)):
            if target is None:
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_name(target.name + ".pspurp-part")
            tmp.write_text(self.text(), encoding="utf-8", newline="\n")
            os.replace(tmp, target)
        return p
