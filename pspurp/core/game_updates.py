"""Newer versions of games downloaded from itch.io. No Qt.

A game qualifies when it came from an itch download (``rec.origin`` names the upload). Finding updates is cheap
first, exact second:

1. **Pre-filter, no itch request** (``candidates``): PSPURP's game index carries each game page's "updated" date
   from itch's feeds. A game is a candidate when that date is later than both the version we have and our last
   check. Games the index doesn't know are checked about once a week instead; indexed ones at least monthly.
2. **Light check** (``check_games``): only the candidates' uploads are listed through itch's official API with the
   player's itch.io sign-in (``/games/<id>/uploads``, a bought game with its download key). Nothing else is asked.

The newer file is found in the same "family" as the one downloaded (``pick_update``): the same upload with a later
date or another build, or another upload of the same name pattern (version numbers ignored) or, when the old
file is gone, the one PSPURP would pick for that game's system.

``apply_update`` downloads it and imports it as the original download was, then moves the new files into the
existing game: the record keeps its title, cover, controls, notes, lists, likes, settings and save backups
(saves on the PSP are never touched by a sync), and RPG Maker translations in the game's Language folder are
carried over. The game then shows as needing an update on the PSP, so the next sync copies it.
"""
from __future__ import annotations
from .dates import mon

import re
import shutil
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from . import game_fixes, renpy_old_paks
from .errors import Cancelled, PSPURPError
from .jobs import CancelToken, ProgressFn, Reporter, check
from .library import GameRecord, Library, now_iso, rmtree_force

WEEK = 7 * 86400
MONTH = 30 * 86400
DAILY = 20 * 3600          # the automatic check runs when the last one is older than this
TIME_SLACK = 60            # seconds: itch's dates of one upload can differ a little between answers
LANG_KEEP = "update-language"


# ------------------------------------------------------------------ small helpers
def is_itch_download(rec: GameRecord) -> bool:
    """Downloaded from itch.io by PSPURP (the upload is known), not only linked to its page."""
    return bool(rec.itch_url and (rec.origin or {}).get("upload_id"))


def parse_time(iso: str) -> float:
    """Unix time of an itch / PSPURP ISO date ("2016-10-10T04:32:20Z", "…+00:00", "2016-10-10 04:32:20"); 0 if none."""
    if not iso:
        return 0.0
    s = str(iso).strip().replace(" ", "T")
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    s = re.sub(r"\.\d+(?=[+-]|$)", "", s)
    try:
        d = datetime.fromisoformat(s)
    except ValueError:
        return 0.0
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.timestamp()


def upload_time(u) -> float:
    """When this upload last got a new file (itch's updated_at, else created_at)."""
    return max(parse_time(u.updated_at), parse_time(u.created_at))


def index_key(itch_url: str) -> str:
    """"https://dev.itch.io/slug" → "dev/slug" (how PSPURP's game index keys its rows)."""
    m = re.match(r"https?://([^./]+)\.itch\.io/([^/?#]+)", (itch_url or "").strip(), re.I)
    return f"{m.group(1)}/{m.group(2)}".lower() if m else ""


_VERSION = re.compile(r"(?:v|ver|version|build|b|r)?[ _.-]?\d+(?:[._-]\d+)*[a-z]?(?=$|[ _.()\[\]-])", re.I)


def family(filename: str) -> str:
    """A file name with versions taken out: "MyGame-v1.2-win.zip" and "MyGame_v1.3_win.zip" → "mygame win"."""
    name = Path(str(filename or "")).name.lower()
    for suf in (".tar.gz", ".tar.bz2", ".tar.xz", ".p8.png"):
        if name.endswith(suf):
            name = name[: -len(suf)]
            break
    else:
        name = Path(name).stem
    name = _VERSION.sub(" ", name)
    return " ".join(w for w in re.split(r"[ _.()\[\]-]+", name) if w)


def nice_date(iso: str) -> str:
    t = parse_time(iso)
    if not t:
        return ""
    d = datetime.fromtimestamp(t)
    return f"{d.day} {mon(d)} {d.year}"


def _size(n: int) -> str:
    from .report import human_size
    return human_size(int(n)) if n else ""


# ------------------------------------------------------------------ which file is the newer version
def pick_update(uploads: list, origin: dict, system: str = "") -> Optional[tuple]:
    """(upload, how) of a newer version of the downloaded file, or None. ``how``: "same" (the same upload got a
    new file or build), "new_file" (another upload of the same name pattern, newer), "replaced" (the old file is
    gone; the one PSPURP would pick now)."""
    from . import itch
    want = int(origin.get("upload_id") or 0)
    was = parse_time(origin.get("version", ""))
    was_build = int(origin.get("build_id") or 0)
    fam = family(origin.get("filename", ""))
    same = next((u for u in uploads if u.id == want), None)
    usable = [u for u in uploads if u.id != want and u.storage != "external"
              and not (u.type and u.type != "default" and u.type in itch.UPLOAD_TYPE_SKIP)]
    others = [u for u in usable if fam and family(u.filename) == fam and not (u.demo and not origin.get("demo"))]
    if same is not None:
        t_same = upload_time(same)
        newer_other = max((u for u in others if upload_time(u) > max(was, t_same) + TIME_SLACK),
                          key=upload_time, default=None)
        if newer_other is not None:
            return newer_other, "new_file"
        if was_build and same.build_id and same.build_id != was_build:
            return same, "same"
        if was and t_same > was + TIME_SLACK:
            return same, "same"
        return None
    if others:
        return max(others, key=upload_time), "new_file"
    best = itch.preferred_upload(uploads, system=system)
    return (best, "replaced") if best is not None else None


def update_info(upload, how: str, origin: dict) -> dict:
    """What the details dialog shows: the new file and the one the game has now."""
    return {"upload_id": upload.id, "filename": upload.filename, "label": upload.label, "size": int(upload.size or 0),
            "date": upload.updated_at or upload.created_at, "build_id": int(upload.build_id or 0), "how": how,
            "was_filename": origin.get("filename", ""), "was_date": origin.get("version", ""),
            "was_size": int(origin.get("upload_size") or 0), "found": now_iso()}


def available(rec: GameRecord) -> Optional[dict]:
    """The newer version found for this game (see ``update_info``), or None."""
    a = (rec.itch_update or {}).get("available")
    return a if isinstance(a, dict) and a.get("upload_id") else None


def describe(info: dict) -> str:
    """One plain sentence: what changed on itch.io."""
    new = info.get("label") or info.get("filename") or "a new file"
    when, size = nice_date(info.get("date", "")), _size(info.get("size", 0))
    bits = ", ".join(x for x in (when, size) if x)
    had_when, had_size = nice_date(info.get("was_date", "")), _size(info.get("was_size", 0))
    had = ", ".join(x for x in (had_when, had_size) if x)
    if info.get("how") == "same":
        head = f"The developer put a new version of “{new}” on itch.io" + (f" ({bits})" if bits else "") + "."
    elif info.get("how") == "replaced":
        head = f"The file you have is gone from itch.io; the newest download is “{new}”" + (f" ({bits})" if bits else "") + "."
    else:
        head = f"A newer file is on itch.io: “{new}”" + (f" ({bits})" if bits else "") + "."
    was = info.get("was_filename", "")
    if was or had:
        head += f" You have “{was}”" + (f" ({had})" if had else "") + "." if was else f" Yours is from {had}."
    return head


# ------------------------------------------------------------------ cheap pre-filter
def candidates(lib: Library, index=None, now: Optional[float] = None, force: bool = False) -> list[GameRecord]:
    """itch downloads worth asking itch about now (see the module notes). ``force``: every itch download."""
    now = time.time() if now is None else now
    out = []
    for rec in lib.games():
        if not is_itch_download(rec):
            continue
        if force:
            out.append(rec)
            continue
        st = rec.itch_update or {}
        if available(rec):
            continue            # already known; the button is there
        checked = parse_time(st.get("checked", ""))
        have = parse_time((rec.origin or {}).get("version", ""))
        row = index.rows.get(index_key(rec.itch_url)) if index is not None and getattr(index, "rows", None) else None
        upd = int(getattr(row, "updated", 0) or 0) if row is not None else 0
        if upd:
            since = checked or parse_time(rec.added) or now     # never checked: a month after it was added
            if upd > max(have, checked) + TIME_SLACK or now - since > MONTH:
                out.append(rec)
        elif now - checked > WEEK:
            out.append(rec)
    return out


# ------------------------------------------------------------------ the itch check
@dataclass
class CheckResult:
    checked: int = 0
    found: dict = field(default_factory=dict)     # game id → update_info
    failed: dict = field(default_factory=dict)    # title → plain message
    signed_out: bool = False


class _Keys:
    """The player's download keys (bought / claimed games), fetched once per check when a game needs one."""

    def __init__(self, client) -> None:
        self.client, self.keys = client, None

    def get(self, game_id: int) -> Optional[int]:
        if self.keys is None:
            try:
                self.keys = {g.game_id: g.download_key_id for g in self.client.owned_games() if g.game_id}
            except Exception:  # noqa: BLE001 - a free game needs none; a bought one stays unchecked
                self.keys = {}
        return self.keys.get(game_id)


def _uploads(client, rec: GameRecord, keys: _Keys) -> tuple[int, list, Optional[int]]:
    from . import itch
    gid = rec.itch_game_id or itch.resolve_game_id(rec.itch_url, client.http)
    key = (rec.origin or {}).get("download_key_id") or None
    try:
        ups = client.uploads(gid, key)
    except itch.ItchAuthError:
        raise
    except itch.ItchError:
        ups = []
        if key:
            raise
    if not ups and not key:
        key = keys.get(gid)      # a bought game lists its files only with the player's key
        if key:
            ups = client.uploads(gid, key)
    return gid, ups, key


def check_games(client, lib: Library, recs: list, progress: Optional[ProgressFn] = None,
                cancel: Optional[CancelToken] = None) -> CheckResult:
    """Ask itch about these games' files (one request each) and note what is newer. Saves the library."""
    from . import itch
    rep = Reporter(progress)
    res = CheckResult()
    keys = _Keys(client)
    for i, rec in enumerate(recs):
        check(cancel)
        rep(i / max(1, len(recs)), f"Checking “{rec.title}” for updates…")
        if rec.id not in lib:
            continue
        try:
            gid, ups, key = _uploads(client, rec, keys)
        except itch.ItchAuthError:
            res.signed_out = True
            break
        except (itch.ItchError, PSPURPError, OSError, ValueError, KeyError) as e:
            res.failed[rec.title] = str(e) or "itch.io didn't answer."
            continue
        res.checked += 1
        if gid and not rec.itch_game_id:
            rec.itch_game_id = int(gid)
        if key and not (rec.origin or {}).get("download_key_id"):
            rec.origin = dict(rec.origin or {}, download_key_id=int(key))
        st = {k: v for k, v in (rec.itch_update or {}).items() if k != "available"}
        st["checked"] = now_iso()
        if ups:
            hit = pick_update(ups, rec.origin or {}, rec.system)
            if hit is not None:
                st["available"] = update_info(hit[0], hit[1], rec.origin or {})
                res.found[rec.id] = st["available"]
        rec.itch_update = st
    try:
        lib.save()
    except OSError:
        pass
    rep(1.0, "Done.")
    return res


def pending_updates(lib: Library) -> list[GameRecord]:
    return [r for r in lib.games() if is_itch_download(r) and available(r)]


# ------------------------------------------------------------------ updating a game
def _keep_language(lib: Library, gid: str) -> Optional[Path]:
    from .storage import _language_dir
    lang = _language_dir(lib.game_dir(gid))
    if lang is None:
        return None
    dst = lib.entry_dir(gid) / LANG_KEEP
    if dst.exists():
        rmtree_force(dst)
    shutil.copytree(lang, dst)
    return dst


def _merge_language(lib: Library, gid: str, kept: Optional[Path]) -> bool:
    """The player's translations (Language/<pack>) go into the new version where it has no pack of that name."""
    if kept is None or not kept.is_dir():
        return False
    from .storage import _language_dir
    gdir = lib.game_dir(gid)
    changed = False
    try:
        dest = _language_dir(gdir) or gdir / "Language"
        dest.mkdir(exist_ok=True)
        have = {p.name.lower() for p in dest.iterdir()}
        for d in kept.iterdir():
            if d.name.lower() not in have:
                (shutil.copytree if d.is_dir() else shutil.copy2)(d, dest / d.name)
                changed = True
    finally:
        rmtree_force(kept)
    return changed


def apply_update(client, lib: Library, game_id: str, progress: Optional[ProgressFn] = None,
                 cancel: Optional[CancelToken] = None, rtp_dir: Optional[Path] = None,
                 auto_rtp: bool = False) -> str:
    """Download the newer version and put it in place of the game's files, keeping everything of the player's.
    Returns a short note for the user."""
    from . import itch
    from .storage import _adopt_import, _drop_import
    rep = Reporter(progress)
    rec = lib.get(game_id)
    if not is_itch_download(rec):
        raise PSPURPError(f"“{rec.title}” wasn't downloaded from itch.io, so PSPURP can't update it.")
    rep(-1, f"Asking itch.io about “{rec.title}”…")
    gid, ups, key = _uploads(client, rec, _Keys(client))
    info = available(rec)
    up = next((u for u in ups if info and u.id == info.get("upload_id")), None)
    if up is None:
        hit = pick_update(ups, rec.origin or {}, rec.system)
        if hit is None:
            st = dict(rec.itch_update or {}, checked=now_iso())
            st.pop("available", None)
            rec.itch_update = st
            lib.save()
            raise PSPURPError(f"“{rec.title}” has no newer version on itch.io any more.")
        up, how = hit
        info = update_info(up, how, rec.origin or {})
    check(cancel)
    game = itch.ItchGame(url=rec.itch_url, title=rec.title, game_id=gid, download_key_id=key, owned=bool(key))
    kept = _keep_language(lib, game_id) if rec.files_state == "full" else None
    was = {"filename": (rec.origin or {}).get("filename", ""), "date": (rec.origin or {}).get("version", "")}
    new = None
    try:
        with game_fixes.instead_of(lib.entry_dir(game_id)), renpy_old_paks.replacing(lib.entry_dir(game_id)):
            new = itch.download_and_import(client, game, up, lib, rtp_dir=rtp_dir, progress=rep.sub(0.0, 0.95),
                                           auto_rtp=auto_rtp, cancel=cancel)
        if new.system != rec.system:
            raise PSPURPError(f"The new version of “{rec.title}” is a different kind of game ({new.sys.label}), so it "
                              "wasn't put in place of the one you have.")
        _adopt_import(lib, game_id, new, cancel)
        new = None
    except BaseException:
        if kept is not None and kept.exists():
            rmtree_force(kept)
        raise
    finally:
        _drop_import(lib, new)
    if _merge_language(lib, game_id, kept):
        lib.refresh(game_id)
    rec = lib.get(game_id)
    rec.itch_update = {"checked": now_iso(),
                       "done": {"at": now_iso(), "from": was["filename"], "from_date": was["date"],
                                "to": info.get("filename", up.filename), "to_date": info.get("date", "")}}
    lib.save()
    rep(1.0, f"“{rec.title}” is up to date.")
    return f"“{rec.title}” was updated to the version from {nice_date(info.get('date', '')) or 'itch.io'}."


def update_many(client, lib: Library, game_ids: list, progress: Optional[ProgressFn] = None,
                cancel: Optional[CancelToken] = None, rtp_dir: Optional[Path] = None, auto_rtp: bool = False,
                on_done: Optional[Callable[[str], None]] = None) -> tuple[list, dict]:
    """``apply_update`` one game after the other. Returns (notes, {title: message} of the ones that failed)."""
    notes, failed = [], {}
    n = max(1, len(game_ids))
    for i, gid in enumerate(game_ids):
        check(cancel)
        if gid not in lib:
            continue
        title = lib.get(gid).title

        def sub(f, m, i=i):
            if progress:
                progress((i + max(0.0, f)) / n if f >= 0 else -1, m)
        try:
            notes.append(apply_update(client, lib, gid, sub, cancel, rtp_dir=rtp_dir, auto_rtp=auto_rtp))
            if on_done:
                on_done(gid)
        except Cancelled:
            raise
        except PSPURPError as e:
            failed[title] = str(e)
        except OSError:
            failed[title] = "Reading or writing the game's files failed."
    return notes, failed
