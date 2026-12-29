"""pspurp-link over WiFi (pspurp-link WIFI.md): the per-PSP key and link.ini's ``wifi=`` switch (no Qt).

* Key: ``app_data_dir()/wifi-keys/<card_id>.key`` = 64 lowercase hex chars (32 random bytes), file 600, dir 700,
  made on first need. The card gets the same key as ``PSP/GAME/PSPURPLINK/wifi.key`` (64 hex + newline); the
  PC relay (psplink-host/wifihost.sh) only takes a PSP that proves it. The key is never logged.
* Switch: ``wifi=0|1`` in the card's link.ini. Only that line is rewritten (appended when missing). A change made
  while the PSP is away is remembered (``wifi-link.json``: card id -> on) and written by the next sync
  (``link_runtime.plan``); with the PSP connected it is written at once (``apply_live``).
"""
from __future__ import annotations

import json
import os
import re
import secrets
from pathlib import Path
from typing import Optional

from .paths import app_data_dir

LINK_DIR_REL = "PSP/GAME/PSPURPLINK"
KEY_NAME = "wifi.key"
INI_NAME = "link.ini"
KEY_REL = f"{LINK_DIR_REL}/{KEY_NAME}"
INI_REL = f"{LINK_DIR_REL}/{INI_NAME}"
CARD_ID_REL = "PSP/PSPURP/card-id.txt"          # = pending.CARD_ID_REL (no import: pending pulls in a lot)
_CID = re.compile(r"[0-9A-Za-z_-]{1,16}\Z")
_KEY = re.compile(r"[0-9a-f]{64}\Z")
_WIFI_LINE = re.compile(r"^(\s*)wifi(\s*)=([^\r\n#]*)(.*)$")


def valid_card_id(cid: str) -> bool:
    return bool(cid) and bool(_CID.match(cid))


def card_id_from_text(text: str) -> str:
    """First word of card-id.txt when it is a valid id, else ""."""
    w = (text or "").split()
    return w[0] if w and valid_card_id(w[0]) else ""


def _ci_path(root: Path, rel: str) -> Optional[Path]:
    """``root/rel`` matched case-insensitively (FAT sticks; the shadow keeps the card's own case)."""
    p = Path(root)
    for part in rel.split("/"):
        exact = p / part
        if exact.exists():
            p = exact
            continue
        try:
            p = next(c for c in p.iterdir() if c.name.lower() == part.lower())
        except (OSError, StopIteration):
            return None
    return p


def card_id_at(card_root: Path) -> str:
    p = _ci_path(card_root, CARD_ID_REL)
    try:
        return card_id_from_text(p.read_text("utf-8", "replace")) if p is not None and p.is_file() else ""
    except OSError:
        return ""


# ---- keys -----------------------------------------------------------------------------------------------------
def keys_dir() -> Path:
    d = app_data_dir() / "wifi-keys"
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(d, 0o700)
    return d


def _write_private(p: Path, data: bytes) -> None:
    """Atomic write, mode 600 from the start (never world-readable, not even for a moment)."""
    tmp = p.with_name(p.name + f".tmp{os.getpid()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, p)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def key_path(cid: str) -> Path:
    if not valid_card_id(cid):
        raise ValueError("bad card id")
    return keys_dir() / f"{cid}.key"


def key_for(cid: str) -> str:
    """This PSP's key (64 lowercase hex); made on first use."""
    p = key_path(cid)
    try:
        k = p.read_text("ascii").strip()
        if _KEY.match(k):
            if (p.stat().st_mode & 0o777) != 0o600:
                os.chmod(p, 0o600)
            return k
    except (OSError, UnicodeDecodeError):
        pass
    k = secrets.token_bytes(32).hex()
    _write_private(p, k.encode("ascii"))
    return k


def card_key_bytes(cid: str) -> bytes:
    """What ``wifi.key`` on the card holds: the key + newline."""
    return (key_for(cid) + "\n").encode("ascii")


def staged_key(cid: str) -> Path:
    """The card copy of the key as a file (the sync copies files; the shadow pushes it later), mode 600."""
    data = card_key_bytes(cid)
    p = keys_dir() / f"{cid}.card"
    try:
        if p.read_bytes() == data:
            return p
    except OSError:
        pass
    _write_private(p, data)
    return p


# ---- link.ini wifi= ------------------------------------------------------------------------------------------
def get_wifi(text: str) -> Optional[bool]:
    """link.ini's wifi= value (last line wins like the PSP's parser), None when missing."""
    v = None
    for line in (text or "").splitlines():
        m = _WIFI_LINE.match(line)
        if m:
            v = m.group(3).strip() not in ("", "0")
    return v


def set_wifi(text: str, on: bool) -> str:
    """``text`` with only its wifi= line(s) set to 1/0 (comment, spacing, line ends kept); appended if missing."""
    val = "1" if on else "0"
    lines = (text or "").splitlines(keepends=True)
    found = False
    for i, line in enumerate(lines):
        body = line.rstrip("\r\n")
        m = _WIFI_LINE.match(body)
        if not m:
            continue
        found = True
        old = m.group(3)
        lead, pad = old[:len(old) - len(old.lstrip())], old[len(old.rstrip()):]
        lines[i] = f"{m.group(1)}wifi{m.group(2)}={lead}{val}{pad}{m.group(4)}" + line[len(body):]
    if not found:
        nl = "\r\n" if any(l.endswith("\r\n") for l in lines) else "\n"
        if lines and not lines[-1].endswith(("\n", "\r")):
            lines[-1] += nl
        lines.append(f"wifi={val}{nl}")
    return "".join(lines)


def staged_ini(cid: str, data: bytes) -> Path:
    d = app_data_dir() / "link-ini"
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{cid}.ini"
    try:
        if p.read_bytes() == data:
            return p
    except OSError:
        pass
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, p)
    return p


# ---- wishes (a switch flipped while the PSP was away) ---------------------------------------------------------
def _wishes_path() -> Path:
    return app_data_dir() / "wifi-link.json"


def _wishes() -> dict:
    try:
        d = json.loads(_wishes_path().read_text("utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def wanted(cid: str) -> Optional[bool]:
    v = _wishes().get(cid)
    return bool(v) if isinstance(v, bool) else None


def set_wanted(cid: str, on: Optional[bool]) -> None:
    if not valid_card_id(cid):
        return
    d = _wishes()
    if on is None:
        if cid not in d:
            return
        d.pop(cid)
    else:
        d[cid] = bool(on)
    p = _wishes_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(d, indent=1, sort_keys=True), "utf-8")
    os.replace(tmp, p)


def card_value(card_root: Path) -> Optional[bool]:
    """wifi= of the link.ini at a card root (mounted stick or shadow), None without one."""
    p = _ci_path(card_root, INI_REL)
    try:
        return get_wifi(p.read_text("utf-8", "replace")) if p is not None and p.is_file() else None
    except OSError:
        return None


def shown_value(cid: str, card_root: Optional[Path]) -> Optional[bool]:
    """What the switch shows: a waiting change, else the card's (or its shadow's) value."""
    w = wanted(cid) if valid_card_id(cid) else None
    if w is not None:
        return w
    return card_value(card_root) if card_root is not None else None


def _bundled_ini() -> bytes:
    from .systems.base import bundled_runtime
    try:
        return bundled_runtime("pspurp-link", INI_NAME).read_bytes()
    except OSError:
        return b""


def plan_files(card_root: Path, ini_planned: bool) -> dict[str, Path]:
    """Files the link plan adds: wifi.key when missing/different; link.ini when a waiting switch differs from the
    card (``ini_planned``: the bundled link.ini is being seeded, the switch applies to that one). A switch the card
    already shows is cleared."""
    cid = card_id_at(card_root)
    if not cid:
        return {}
    out: dict[str, Path] = {}
    want = card_key_bytes(cid)
    on = _ci_path(card_root, KEY_REL)
    try:
        have = on.read_bytes() if on is not None and on.is_file() else None
    except OSError:
        have = None
    if have != want:
        out[KEY_NAME] = staged_key(cid)
    w = wanted(cid)
    if w is not None:
        ini = _ci_path(card_root, INI_REL)
        try:
            cur = _bundled_ini() if ini_planned or ini is None or not ini.is_file() else ini.read_bytes()
        except OSError:
            cur = b""
        text = cur.decode("utf-8", "replace")
        new = set_wifi(text, w)
        if new != text or ini_planned:
            out[INI_NAME] = staged_ini(cid, new.encode("utf-8"))
        elif get_wifi(text) == w:
            set_wanted(cid, None)
    return out


def apply_live(fs, cid: str, on: bool, shadow_root: Optional[Path] = None) -> bool:
    """Write wifi= (and the key) to a connected PSP now (any CardFS: link or mounted stick). False: kept for the
    next sync. The shadow's copies follow so the next plan sees the card as it is."""
    from .cardfs import CardFSNotFound, NOT_THERE, PushItem
    from .errors import PSPURPError
    absent = (*NOT_THERE, CardFSNotFound)       # any other failure to read ends it below: the PSP's own link.ini and
    #                                             key are never replaced because they couldn't be read once
    if not valid_card_id(cid):
        return False
    set_wanted(cid, on)
    try:
        try:
            cur = fs.read_bytes(INI_REL)
        except absent:
            cur = _bundled_ini()
        if not cur:
            return False
        new = set_wifi(cur.decode("utf-8", "replace"), on).encode("utf-8")
        items = []
        if new != cur:
            items.append(PushItem(INI_REL, new))
        key = card_key_bytes(cid)
        try:
            have = fs.read_bytes(KEY_REL)
        except absent:
            have = None
        if have != key:
            items.append(PushItem(KEY_REL, key))
        if items and not fs.push_batch(items).ok:
            return False
    except (OSError, PSPURPError):
        return False
    set_wanted(cid, None)
    if shadow_root is not None:
        for it in items:
            p = _ci_path(shadow_root, it.rel) or Path(shadow_root) / it.rel
            try:
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(it.src)
                if it.rel == KEY_REL:
                    os.chmod(p, 0o600)
            except OSError:
                pass
    return True
