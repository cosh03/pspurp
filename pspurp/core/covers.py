"""Cover pictures: telling a real title picture from a sprite sheet / atlas, the itch.io cover of a game added from a
file (matched by title and engine), and changing a game's cover by hand (itch cover, itch screenshot, local file).

Every picture change goes through ``Library.set_icon`` / ``set_background``, so the branded EBOOT changes and the
next sync carries the new ICON0 / PIC1 / launcher cover over."""
from __future__ import annotations

import re
import unicodedata
from pathlib import Path
from typing import Callable, Optional

from PIL import Image, ImageChops, ImageStat

from .library import GameRecord, Library

# ---------------------------------------------------------------- sprite sheets and atlases
_SHEET_SUBSTR = ("sheet", "atlas", "anim", "frames", "tileset", "tilemap", "spritemap", "layer")
_SHEET_TOKENS = {"tiles", "strip", "sprites", "frame", "font", "glyphs", "spr"}
_COMPANION_EXTS = (".xml", ".json", ".atlas", ".plist", ".fnt", ".tps", ".tpsheet")
_SPRITE_DIRS = re.compile(r"sprite|anim|atlas|frame", re.I)
_LIB_DIRS = {"lib", "libs", "libraries", "library", "vendor", "thirdparty", "third_party", "external", "o-ten-one",
             "splashes", "hump", "knife"}   # bundled LÖVE libraries: their logos are not the game's
MIN_COVER = (96, 54)          # smaller pictures make a blurry icon
MAX_ASPECT = 4.0              # wider (or taller) than this: a strip, a bar, a frame row
MAX_TRANSPARENT = 0.70        # share of see-through pixels above which the picture is mostly empty


def _tokens(stem: str) -> list[str]:
    s = re.sub(r"([a-z])([A-Z])", r"\1 \2", stem)
    return [t for t in re.split(r"[^A-Za-z0-9]+", s.lower()) if t]


def sprite_lua_stems(game_root: Path) -> set[str]:
    """Stems of ``<stem>.lua`` sprite definitions (in a sprites/anim/atlas folder): the same-named picture is an
    atlas cut by that file (Friday Night Funkin' Rewritten's ``sprites/menu/girlfriend-title.lua``)."""
    out: set[str] = set()
    try:
        for p in Path(game_root).rglob("*.lua"):
            if any(_SPRITE_DIRS.search(part) for part in p.relative_to(game_root).parts[:-1]):
                out.add(p.stem.lower())
    except OSError:
        pass
    return out


def _name_reason(path: Path, lua_stems: set[str]) -> str:
    stem = path.stem.lower()
    for w in _SHEET_SUBSTR:
        if w in stem:
            return f"name says {w}"
    toks = _tokens(path.stem)
    for t in toks:
        if t in _SHEET_TOKENS:
            return f"name says {t}"
    for ext in _COMPANION_EXTS:
        if path.with_suffix(ext).is_file() or path.with_name(path.name + ext).is_file():
            return f"atlas ({path.stem}{ext} next to it)"
    if stem in lua_stems:
        return "atlas (cut by a sprite .lua)"
    return ""


def _shift_diff(img: Image.Image, dx: int, dy: int) -> float:
    w, h = img.size
    a = img.crop((0, 0, w - dx, h - dy))
    b = img.crop((dx, dy, w, h))
    return ImageStat.Stat(ImageChops.difference(a, b)).mean[0]


def _axis_period(img: Image.Image, axis: int) -> tuple[int, float]:
    """(period in px, how much better than the typical shift it matches: lower = stronger) along one axis.
    Nearby pixels always look alike, so a period only counts when it matches far better than shifts of half and
    three quarters of it (a real repeat, not just a smooth picture)."""
    n = img.size[axis]
    lo, hi = max(8, n // 16), n // 2
    if hi <= lo + 2:
        return 0, 1.0
    diffs = {}

    def d(p: int) -> float:
        if p not in diffs:
            diffs[p] = _shift_diff(img, p, 0) if axis == 0 else _shift_diff(img, 0, p)
        return diffs[p]
    span = range(lo, hi + 1)
    vals = sorted(d(p) for p in span)
    typical = vals[len(vals) // 2]
    if typical < 6:      # nearly flat picture: no evidence either way
        return 0, 1.0
    best = min(span, key=d)
    if d(best) > 0.5 * d(max(1, best // 2)) or d(best) > 0.6 * d(max(1, round(best * 0.75))):
        return 0, 1.0
    return best, d(best) / typical


def grid_cells(img: Image.Image) -> int:
    """How many repeated frames a regular grid in the picture holds (1 = no grid). Works on the opaque part."""
    im = img.convert("RGBA")
    bbox = im.getchannel("A").point(lambda a: 255 if a > 16 else 0).getbbox()
    if bbox:
        im = im.crop(bbox)
    bg = Image.new("RGBA", im.size, (0, 0, 0, 255))
    bg.alpha_composite(im)
    g = bg.convert("L")
    g.thumbnail((256, 256), Image.BILINEAR)
    cells = 1
    for axis in (0, 1):
        p, ratio = _axis_period(g, axis)
        if p and ratio < 0.3:
            cells *= max(1, round(g.size[axis] / p))
    return cells


def sheet_reason(path: Path, game_root: Optional[Path] = None, lua_stems: Optional[set[str]] = None) -> str:
    """Why this picture is not a cover (sprite sheet, atlas, strip, mostly empty, tiny), "" when it looks fine."""
    path = Path(path)
    if lua_stems is None:
        lua_stems = sprite_lua_stems(game_root) if game_root else set()
    r = _name_reason(path, lua_stems)
    if r:
        return r
    try:
        with Image.open(path) as im:
            im.load()
            w, h = im.size
            if w < MIN_COVER[0] or h < MIN_COVER[1]:
                return f"too small ({w}x{h})"
            if max(w / h, h / w) > MAX_ASPECT:
                return f"strip ({w}x{h})"
            img = im.convert("RGBA") if (im.mode in ("RGBA", "LA", "PA") or "transparency" in im.info) else im.convert("RGB")
    except (OSError, ValueError, Image.DecompressionBombError, ZeroDivisionError):
        return "can't be opened"
    if img.mode == "RGBA":
        a = img.getchannel("A").copy()
        a.thumbnail((256, 256))
        hist = a.histogram()
        clear = sum(hist[:17]) / max(1, a.size[0] * a.size[1])
        if clear > MAX_TRANSPARENT:
            return f"mostly transparent ({clear:.0%})"
    n = grid_cells(img)
    if n >= 4:
        return f"sprite sheet ({n} frames)"
    return ""


# preferred picture names: lower rank first
_RANK_WORDS = (
    (0, ("cover", "keyart", "titlescreen", "title", "logo", "banner", "capsule", "boxart")),
    (1, ("splash", "menubg", "menu", "intro", "header")),
    (2, ("icon",)),
)
_BG_WORDS = ("bg", "background", "back")


def name_rank(path: Path) -> Optional[int]:
    """0 = title/logo/cover/banner, 1 = splash/menu background, 2 = icon, None = not a cover name."""
    stem = path.stem.lower()
    flat = re.sub(r"[^a-z0-9]", "", stem)
    toks = _tokens(path.stem)
    for rank, words in _RANK_WORDS:
        if any(w in flat for w in words):
            if rank == 0 and any(t in _BG_WORDS for t in toks):
                return 1          # "title-bg": the backdrop behind the logo
            return rank
    return None


def best_in_game_image(game_root: Path, images: list[Path]) -> Optional[Path]:
    """The best single picture among the game's own: a cover/title/logo/banner name first (then splash / menu
    background, then icon), bigger first, never a sprite sheet or atlas."""
    def in_lib(p: Path) -> bool:
        try:
            parts = p.relative_to(game_root).parts[:-1]
        except ValueError:
            parts = p.parts[:-1]
        return any(x.lower() in _LIB_DIRS for x in parts)
    named = [(name_rank(p), p) for p in images if not in_lib(p)]
    named = [(r, p) for r, p in named if r is not None]
    if not named:
        return None
    stems = sprite_lua_stems(game_root)

    def key(rp):
        r, p = rp
        try:
            size = p.stat().st_size
        except OSError:
            size = 0
        return (r, -size)
    for _r, p in sorted(named, key=key):
        if not sheet_reason(p, game_root, stems):
            return p
    return None


# ---------------------------------------------------------------- itch.io match for games added from a file
SYSTEM_OF_LABEL = {"EasyRPG": "rpgmaker", "RPG Maker 2000": "rpgmaker", "RPG Maker 2003": "rpgmaker",
                   "PICO-8": "pico8", "TIC-80": "tic80", "Bitsy": "bitsy", "LÖVE": "love", "AGS": "ags", "Ren'Py": "renpy", "Godot": "godot", "GameMaker": "gamemaker",
                   "Game Boy": "gb", "Game Boy Advance": "gba", "NES": "nes"}
_SAME_FAMILY = {"gbc": "gb"}
_VERSION_TAIL = re.compile(r"\s*(?:[\(\[].*?[\)\]]|\bv?\d+(?:\.\d+)+\w*.*|\b(?:demo|beta|alpha|win(?:32|64)?|windows|"
                           r"linux|mac(?:os)?|web|html5?|love|psp|final|release|jam)\b.*)$", re.I)


def norm_title(s: str) -> str:
    """Comparable form of a title: no accents, case, punctuation, version / platform tail."""
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = re.sub(r"[_\-]+", " ", s)
    s = re.sub(r"([a-z])([A-Z])", r"\1 \2", s)
    prev = None
    while prev != s:
        prev, s = s, _VERSION_TAIL.sub("", s).strip()
    return re.sub(r"[^a-z0-9]+", "", s.lower())


def match_names(rec: GameRecord, game_root: Optional[Path] = None) -> list[str]:
    """Names to search itch for: the title, the file it came from, conf.lua's window title and identity."""
    names = [rec.title]
    src = (rec.source or "").split(":", 1)[-1].strip()
    if src and src.lower() not in ("psp memory stick",):
        stem = Path(src).name
        for suf in (".zip", ".love", ".7z", ".rar", ".p8.png", ".p8", ".tic", ".html", ".gba", ".gb", ".gbc", ".nes"):
            if stem.lower().endswith(suf):
                stem = stem[: -len(suf)]
                break
        names.append(stem)
    if rec.system == "love" and game_root is not None:
        from .systems.love import conf_values
        conf = conf_values(Path(game_root))
        names += [conf.get("title") or "", conf.get("identity") or ""]
    if rec.system == "renpy" and game_root is not None:
        from .systems.renpy import read_info     # config.name as the converter read it (options.rpy)
        info = read_info(Path(game_root))
        names += [str((info.get("check") or {}).get("title") or ""), str(info.get("title") or "")]
    out, seen = [], set()
    for n in names:
        k = norm_title(n)
        if len(k) >= 3 and k not in seen:
            seen.add(k)
            out.append(n)
    return out


_SUBTITLE = re.compile(r"\s+[-\u2013\u2014:|~]\s+|:\s+")
MIN_BASE = 6            # a title shorter than this (normalised) is too common to match on with a subtitle


def _base(title: str) -> str:
    """The title before its subtitle ("Slay the Princess - The Pristine Cut" -> "Slay the Princess"), or ""."""
    parts = _SUBTITLE.split(title or "", maxsplit=1)
    return parts[0] if len(parts) == 2 else ""


def title_fit(names: list[str], itch_title: str) -> int:
    """2 = a name equals the itch title (normalised); 1 = equal once a subtitle is dropped on one side (an edition
    name like "– The Pristine Cut", "Chapter 1: …"), the shared part long enough to be distinctive; 0 = no."""
    wanted = {norm_title(n) for n in names}
    it = norm_title(itch_title)
    if it in wanted:
        return 2
    b = norm_title(_base(itch_title))
    if len(b) >= MIN_BASE and b in wanted:
        return 1
    if len(it) >= MIN_BASE and any(norm_title(_base(n)) == it for n in names):
        return 1
    return 0


def _system_matches(rec_system: str, label: str) -> bool:
    s = SYSTEM_OF_LABEL.get(label, "")
    return bool(s) and _SAME_FAMILY.get(s, s) == _SAME_FAMILY.get(rec_system, rec_system)


_MADE_WITH = re.compile(r"itch\.io/games/(made-with-[a-z0-9-]+)")


def _made_with(url: str, http) -> str:
    """The engine from the page's "Made with" row (itch.io/games/made-with-…), when tags and files don't say."""
    from . import itch
    try:
        r = http.get(url, headers={"Accept": "text/html"})
    except itch.ItchError:
        return ""
    if r.status != 200 or not r.body:
        return ""
    html = r.body.decode("utf-8", "replace") if isinstance(r.body, bytes) else str(r.body)
    return itch.runnable_system(_MADE_WITH.findall(html))


_ANY_RPGMAKER = {"rpgmaker", "madewithrpgmaker"}
_UPLOAD_ENGINES = {"renpy": {"renpy"}, "love": {"love"}, "pico8": {"pico8"}, "godot": {"godot"}, "gamemaker": {"gamemaker"}}   # itch's upload "engines" per system


def _engine_agrees(rec: GameRecord, g, data: dict, client, http) -> bool:
    """Does any engine signal on the page say the game's system? Its tags, then the "Made with" row, then what
    itch found in its files. Each is checked on its own: a LÖVE game whose uploads are HTML5 + Windows (no
    .love file) still matches on its "Made with LÖVE" row."""
    from . import itch
    tags = [str(t) for t in (data.get("tags") or [])]
    if _system_matches(rec.system, itch.runnable_system(tags)):
        return True
    if any(_system_matches(rec.system, itch.RUNNABLE_TAGS.get(itch._tag_key(t), "")) for t in tags):
        return True     # also a tag runnable_system skips (Ren'Py while experimental is off): the game is here already
    if rec.system == "rpgmaker" and {itch._tag_key(t) for t in tags} & _ANY_RPGMAKER:
        return True     # a plain "rpgmaker" tag: not enough to offer a download, enough for a game we already have
    if _system_matches(rec.system, _made_with(g.url, http)):
        return True
    gid = g.game_id or (data.get("id") if isinstance(data.get("id"), int) else None)
    if gid:
        try:
            uploads = client.uploads(int(gid))
        except itch.ItchError:
            return False
        if rec.system == "love" and any("love" in u.engines or u.ext == ".love" for u in uploads):
            return True
        if any(set(u.engines) & _UPLOAD_ENGINES.get(rec.system, set()) for u in uploads):
            return True     # what itch found inside a file (a paid game's free demo counts: same engine)
        return _system_matches(rec.system, itch.runnable_system((), uploads))
    return False


def _search(client, http, q: str) -> list:
    """The API search, then PSPURP's game index (local files) when the API has nothing by that name (its
    coverage is partial: "Spectral Slash" isn't in it)."""
    from . import game_index, itch
    try:
        results = list(client.search_games(q))
    except itch.ItchError:
        results = []
    if not any(norm_title(g.title) == norm_title(q) for g in results):
        try:
            results += game_index.default_index().search(q, limit=20)
        except Exception:   # noqa: BLE001 - the index is a nicety; no index = nothing more
            pass
    return results


def find_itch_match(rec: GameRecord, client, http=None, game_root: Optional[Path] = None,
                    max_queries: int = 3) -> Optional[tuple[object, dict]]:
    """(ItchGame, data.json) of the itch page this game is, or None. Confident only: a searched name equals the
    itch title once both are normalised (or once an edition subtitle is dropped, when exactly one page fits that
    way), and the page's tags, "Made with" row or files say the same engine."""
    from . import itch
    http = http or client.http
    names = match_names(rec, game_root)
    seen: set[str] = set()
    loose: dict[str, object] = {}

    def check(g):
        try:
            data = itch.game_page_data(g.url, http)
        except (itch.ItchError, ValueError, AttributeError):
            return None
        if not _engine_agrees(rec, g, data, client, http):
            return None
        if g.game_id is None and isinstance(data.get("id"), int):
            g.game_id = data["id"]
        if not g.cover_url:
            g.cover_url = str(data.get("cover_image") or "")
        return g, data

    for q in names[:max_queries]:
        for g in _search(client, http, q)[:30]:
            key = g.url.rstrip("/").lower()
            fit = title_fit(names, g.title)
            if key in seen or not fit:
                continue
            if fit == 1:
                loose.setdefault(key, g)
                continue
            seen.add(key)
            m = check(g)
            if m is not None:
                return m
    loose = {k: g for k, g in loose.items() if k not in seen}
    if len(loose) == 1:          # two editions / chapters fit loosely: not sure which, leave it
        return check(next(iter(loose.values())))
    return None


def link_to_itch(library: Library, rec: GameRecord, game) -> None:
    rec.itch_url = game.url
    if game.game_id:
        rec.itch_game_id = int(game.game_id)
    note = f"Linked to itch.io: {game.url}"
    if note not in (rec.notes or ""):
        rec.notes = (rec.notes + "\n" if rec.notes else "") + note
    library.save()


# ---------------------------------------------------------------- applying a cover
def is_itch_cover(library: Library, rec: GameRecord) -> bool:
    """The icon is the itch cover saved next to the game (``cover.png`` / ``cover.jpg``)."""
    return bool(rec.icon_source) and Path(rec.icon_source).name.lower() in ("cover.png", "cover.jpg")


def save_cover_bytes(library: Library, rec: GameRecord, body: bytes, name: str = "cover") -> Path:
    ext = ".png" if body[:8] == b"\x89PNG\r\n\x1a\n" else ".jpg"
    entry = library.entry_dir(rec.id)
    for old in ("png", "jpg"):
        p = entry / f"{name}.{old}"
        if p.is_file() and p.suffix != ext:
            p.unlink()
    dest = entry / (name + ext)
    dest.write_bytes(body)
    return dest


def fetch_image(url: str, http) -> bytes:
    from . import itch
    r = http.get(url, headers={"Accept": "image/*"})
    if r.status != 200 or not r.body:
        raise itch.ItchError("That picture couldn't be downloaded from itch.io.", f"HTTP {r.status} for {url}")
    return r.body


def use_picture(library: Library, rec: GameRecord, path: Path) -> None:
    """Icon (ICON0, launcher cover) and background (PIC1) from this picture; a hand-made crop is dropped."""
    rec.icon_box = None
    library.set_icon(rec.id, path)
    library.set_background(rec.id, path)


def apply_itch_cover(library: Library, rec: GameRecord, http, url: str = "") -> Path:
    """Download the itch cover (``url`` or the page's data.json ``cover_image``) as cover.<ext> and use it."""
    from . import itch
    if not url:
        if not rec.itch_url:
            raise itch.ItchError("This game isn't linked to an itch.io page.")
        url = str(itch.game_page_data(rec.itch_url, http).get("cover_image") or "")
        if not url:
            raise itch.ItchError("The game's itch.io page has no cover picture.")
    dest = save_cover_bytes(library, rec, fetch_image(url, http))
    use_picture(library, rec, dest)
    return dest


def itch_pictures(itch_url: str, http) -> tuple[str, list[str]]:
    """(cover url, screenshot urls) of an itch page."""
    from . import itch
    data = itch.game_page_data(itch_url, http)
    return str(data.get("cover_image") or ""), [str(u) for u in (data.get("screenshots") or []) if u]


def apply_url_picture(library: Library, rec: GameRecord, url: str, http, name: str = "cover") -> Path:
    dest = save_cover_bytes(library, rec, fetch_image(url, http), name)
    use_picture(library, rec, dest)
    return dest


def apply_local_picture(library: Library, rec: GameRecord, file: Path) -> Path:
    """A picture from the PC: copied next to the game (so the library keeps working if the file moves)."""
    file = Path(file)
    try:
        with Image.open(file) as im:
            im.load()
            img = im.convert("RGBA")
    except (OSError, ValueError, Image.DecompressionBombError) as e:
        from .errors import PSPURPError
        raise PSPURPError("That picture can't be opened.") from e
    entry = library.entry_dir(rec.id)
    dest = entry / "cover-custom.png"
    img.save(dest)
    use_picture(library, rec, dest)
    return dest


# ---------------------------------------------------------------- one pass over the library
def refresh_cover(library: Library, rec: GameRecord, client=None, http=None,
                  log: Optional[Callable[[str], None]] = None) -> str:
    """Bring one game's cover up to the current rules. Returns what changed ("" = nothing).

    Left alone: a hand-made crop, an itch cover already in use, a picture from the PSP itself (EBOOT.PBP), a
    picture picked from a file outside the game. A game without an itch page is matched (confidently) when a
    signed-in ``client`` is given; a linked game whose system prefers the store cover gets it; any other game's
    in-game guess is re-made with the sheet-aware heuristic."""
    if rec.icon_box or is_itch_cover(library, rec) or rec.icon_source == "EBOOT.PBP":
        return ""
    if rec.icon_source and Path(rec.icon_source).is_absolute():
        return ""      # chosen by hand from a file
    gdir = library.game_dir(rec.id)
    changed = ""
    if not rec.itch_url and client is not None and rec.icon_source != "EBOOT.PBP":
        m = find_itch_match(rec, client, http, gdir / "game" if rec.system == "love" else gdir)
        if m is not None:
            link_to_itch(library, rec, m[0])
            changed = f"linked to {rec.itch_url}"
    if rec.itch_url and getattr(rec.sys, "prefers_store_cover", False) and http is not None:
        try:
            apply_itch_cover(library, rec, http)
            return (changed + "; " if changed else "") + "itch cover"
        except Exception as e:  # noqa: BLE001 - the in-game picture stays
            if log:
                log(f"{rec.title}: itch cover failed ({e})")
    ts = rec.sys.title_screen(gdir, rec.title_name)
    new = ts.relative_to(gdir).as_posix() if ts is not None else ""
    if new != (rec.icon_source or ""):
        old = rec.icon_source
        library.make_default_images(rec.id)
        library.save()
        return (changed + "; " if changed else "") + f"in-game {old or '(title card)'} -> {new or '(title card)'}"
    return changed
