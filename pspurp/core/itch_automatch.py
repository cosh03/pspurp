"""Automatic itch.io matching for games added from a folder / file / the memory stick (no itch page yet).

Worker side (:func:`find_matches`): for each game not tried yet (or renamed since), the strict match of
``covers.find_itch_match`` (normalised title equality + same engine), with a pause between itch requests.
UI side (:func:`apply_matches`): link the game; use the itch cover only when the game's cover is still the
automatic one. Every auto-link can be undone (:func:`undo`): the link goes, the old cover comes back and the
game is never auto-matched again. Unsure, offline, signed out: the game is left alone."""
from __future__ import annotations

import re
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from . import covers
from .library import GameRecord, Library

DELAY = 4.0             # seconds between itch.io requests
MATCH_VERSION = 3       # bump when the matcher finds more: games tried by an older one are tried again
UNDO_DIR = "pre-itch"   # entry/pre-itch/ICON0.PNG + PIC1.PNG: the pictures before the auto cover


class ThrottledHttp:
    """Wraps an ``itch.Http``: at least ``delay`` seconds between requests; notes transport / server trouble
    (``trouble``) so an offline run doesn't mark games as tried."""

    def __init__(self, http, delay: float = DELAY, sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic, cancel=None) -> None:
        self.http, self.delay, self.sleep, self.clock, self.cancel = http, delay, sleep, clock, cancel
        self._last: Optional[float] = None
        self.trouble = False

    def _wait(self) -> None:
        if self._last is not None:
            left = self.delay - (self.clock() - self._last)
            while left > 0:
                if self.cancel is not None:
                    self.cancel.check()
                step = min(left, 0.5)
                self.sleep(step)
                left -= step
        self._last = self.clock()

    def get(self, *a, **kw):
        from . import itch
        self._wait()
        try:
            r = self.http.get(*a, **kw)
        except itch.ItchError:
            self.trouble = True
            raise
        if r.status == 429 or r.status >= 500:
            self.trouble = True
        return r

    def __getattr__(self, name):
        return getattr(self.http, name)


@dataclass
class Candidate:
    id: str
    title: str


@dataclass
class Found:
    id: str
    title: str              # the title it was tried with
    game: object = None     # ItchGame, None = no sure match
    cover: bytes = b""      # the itch cover when the game may take it


def auto_cover(library: Library, rec: GameRecord) -> bool:
    """The cover is PSPURP's own guess (generated title card or the game's title screen), not a picture the
    player chose, cropped, or one that came with the game (EBOOT.PBP)."""
    src = rec.icon_source or ""
    if rec.icon_box or src == "EBOOT.PBP" or covers.is_itch_cover(library, rec):
        return False
    if not src:
        return True
    if Path(src).is_absolute():
        return False
    try:
        ts = library._title_screen(rec)
    except Exception:  # noqa: BLE001 - unreadable game folder: keep what it has
        return False
    return ts is not None and ts.relative_to(library.game_dir(rec.id)).as_posix() == src


def candidates(library: Library) -> list[Candidate]:
    """Games with no itch page that were not tried under their current title (and not switched off)."""
    out = []
    for rec in library.games():
        a = rec.itch_auto or {}
        if rec.itch_url or a.get("off") or (a.get("tried") == rec.title and int(a.get("v") or 1) >= MATCH_VERSION):
            continue
        out.append(Candidate(rec.id, rec.title))
    return out


def find_matches(library: Library, cands: list[Candidate], client, http, progress=None, cancel=None) -> list[Found]:
    """Worker thread. ``client`` / ``http`` should share one :class:`ThrottledHttp`. Stops at the first sign of
    being offline; the games not reached stay untried."""
    out = []
    for i, c in enumerate(cands):
        if cancel is not None:
            cancel.check()
        try:
            rec = library.get(c.id)
        except Exception:  # noqa: BLE001 - removed meanwhile
            continue
        if progress:
            progress(i / max(len(cands), 1), f"Looking for {c.title} on itch.io")
        gdir = library.game_dir(rec.id)
        trouble_before = getattr(http, "trouble", False)
        m = covers.find_itch_match(rec, client, http, gdir / "game" if rec.system == "love" else gdir)
        if getattr(http, "trouble", False) and not trouble_before:
            break
        f = Found(c.id, c.title)
        if m is not None:
            f.game = m[0]
            url = str(m[1].get("cover_image") or getattr(m[0], "cover_url", "") or "")
            if url and auto_cover(library, rec):
                try:
                    f.cover = covers.fetch_image(url, http)
                except Exception:  # noqa: BLE001 - linked without the cover
                    f.cover = b""
        out.append(f)
    return out


def apply_matches(library: Library, found: list[Found]) -> list[str]:
    """UI thread. Links the sure matches (and their covers), marks the rest as tried. Returns linked ids."""
    linked = []
    for f in found:
        if f.id not in library:
            continue
        rec = library.get(f.id)
        if rec.title != f.title or rec.itch_url or (rec.itch_auto or {}).get("off"):
            continue      # renamed / linked by hand / switched off meanwhile
        if f.game is None:
            rec.itch_auto = {"tried": f.title, "v": MATCH_VERSION}
            continue
        undo = {"icon_source": rec.icon_source, "icon_box": rec.icon_box, "background_source": rec.background_source,
                "notes": rec.notes, "itch_game_id": rec.itch_game_id, "cover": False}
        if f.cover and auto_cover(library, rec):
            keep = library.entry_dir(rec.id) / UNDO_DIR
            keep.mkdir(parents=True, exist_ok=True)
            for p in (library.icon0_path(rec.id), library.pic1_path(rec.id)):
                if p.is_file():
                    shutil.copy2(p, keep / p.name)
            try:
                dest = covers.save_cover_bytes(library, rec, f.cover)
                covers.use_picture(library, rec, dest)
                undo["cover"] = True
            except Exception:  # noqa: BLE001 - a broken picture: link only
                pass
        covers.link_to_itch(library, rec, f.game)
        rec.itch_auto = {"tried": f.title, "v": MATCH_VERSION, "linked": rec.itch_url, "when": int(time.time()), "undo": undo}
        linked.append(rec.id)
    library.save()
    return linked


def auto_linked(library: Library) -> list[GameRecord]:
    """Games linked by the auto-match that can still be undone (newest first)."""
    recs = [r for r in library.games() if (r.itch_auto or {}).get("undo") and r.itch_url == r.itch_auto.get("linked")]
    return sorted(recs, key=lambda r: -int(r.itch_auto.get("when") or 0))


def undo(library: Library, game_id: str) -> None:
    """Remove the auto link, bring the old cover back, never auto-match this game again."""
    rec = library.get(game_id)
    a = rec.itch_auto or {}
    u = a.get("undo") or {}
    if u.get("cover"):
        keep = library.entry_dir(rec.id) / UNDO_DIR
        for p in (library.icon0_path(rec.id), library.pic1_path(rec.id)):
            if (keep / p.name).is_file():
                shutil.copy2(keep / p.name, p)
        for ext in ("png", "jpg"):
            c = library.entry_dir(rec.id) / f"cover.{ext}"
            if c.is_file():
                c.unlink()
        shutil.rmtree(keep, ignore_errors=True)
        rec.icon_source = u.get("icon_source") or ""
        rec.icon_box = u.get("icon_box")
        rec.background_source = u.get("background_source") or ""
    if rec.itch_url == a.get("linked"):
        rec.itch_url = ""
        rec.itch_game_id = int(u.get("itch_game_id") or 0)
        rec.notes = u.get("notes", rec.notes)
    rec.itch_auto = {"tried": rec.title, "off": True}
    library.save()


def keep(library: Library, game_id: str) -> None:
    """The player is happy with an auto link: drop the undo data (and the old pictures)."""
    rec = library.get(game_id)
    a = dict(rec.itch_auto or {})
    a.pop("undo", None)
    shutil.rmtree(library.entry_dir(rec.id) / UNDO_DIR, ignore_errors=True)
    rec.itch_auto = a
    library.save()


# ---------------------------------------------------------------- linking by hand ("Link to itch.io page…")
_PAGE_URL = re.compile(r"^(?:https?://)?([a-z0-9][a-z0-9-]*)\.itch\.io/([^/?#\s]+)/?(?:[?#].*)?$", re.I)


def page_url(text: str) -> str:
    """``https://<creator>.itch.io/<game>`` from what the player pasted, or "" when it isn't a game page link."""
    m = _PAGE_URL.match((text or "").strip())
    if not m or m.group(2).lower() in ("data.json", "devlog", "devlogs"):
        return ""
    return f"https://{m.group(1).lower()}.itch.io/{m.group(2)}"


@dataclass
class ManualLink:
    game: object            # ItchGame
    cover: bytes = b""


def fetch_manual(text: str, http, want_cover: bool, progress=None, cancel=None) -> ManualLink:
    """Worker thread: check the pasted link is an itch game page (its data.json answers with an id), and fetch
    its cover when wanted. Raises ItchError with a plain message otherwise."""
    from . import itch
    url = page_url(text)
    if not url:
        raise itch.ItchError("That isn't an itch.io game page link. It looks like https://creator.itch.io/game.")
    try:
        data = itch.game_page_data(url, http)
    except (ValueError, AttributeError) as e:
        raise itch.ItchError("That page isn't an itch.io game page.", str(e)) from e
    except itch.ItchError as e:
        raise itch.ItchError("That page isn't an itch.io game page (or itch.io didn't answer).", e.details) from e
    links = data.get("links") or {}
    url = str(links.get("self") or url) if isinstance(links, dict) else url
    game = itch.ItchGame(url=url, title=str(data.get("title") or ""), game_id=int(data["id"]),
                         cover_url=str(data.get("cover_image") or ""))
    out = ManualLink(game)
    if want_cover and game.cover_url:
        try:
            out.cover = covers.fetch_image(game.cover_url, http)
        except Exception:  # noqa: BLE001 - linked without the cover
            out.cover = b""
    return out


def apply_manual(library: Library, game_id: str, link: ManualLink) -> bool:
    """UI thread: link the game; the itch cover replaces only PSPURP's automatic cover. True = cover taken."""
    rec = library.get(game_id)
    took = False
    if link.cover and auto_cover(library, rec):
        try:
            dest = covers.save_cover_bytes(library, rec, link.cover)
            covers.use_picture(library, rec, dest)
            took = True
        except Exception:  # noqa: BLE001 - a broken picture: link only
            took = False
    covers.link_to_itch(library, rec, link.game)
    rec.itch_auto = {"tried": rec.title, "v": MATCH_VERSION, "manual": True}
    library.save()
    return took
