"""Headless command line: ``python -m pspurp sync …`` / ``python -m pspurp card`` (no Qt).

Same engine as the PSP page: the card is read into the shadow card (``sync_core``), the two-way plan is made there,
the selection starts from the page's proposal and is narrowed by the flags, and the run replays onto the PSP through a
CardFS: the pspurp-link USB tunnel (PSP in developer mode / PSPLink) or a mounted memory stick (USB storage).

    pspurp sync [--dry-run] [--only ID,..] [--untick ID,..] [--remove ID,..] [--keep-pc-only ID,..] [--json]
                [--card PATH | --link] [--force] [--ignore-battery] [--no-reload]
    pspurp card [--json] [--card PATH | --link]
    pspurp names [--apply] [--json] [--card PATH]

IDs are library game ids (``pspurp card`` lists them), card keys (``card:<path>``) or a unique title prefix.
``--remove`` takes a game off the PSP this time (saves are backed up first); ``--keep-pc-only`` also marks it
"Keep on PC only" in the library so later syncs leave it off. Unticked games never get saves pushed to the PSP, and
saves from another PSP never go over this one's (the PSP page offers them).
``names`` lists file names in the game folders of a mounted stick that a computer wrote in a form PSP programs can't
open ("café" instead of the PSP's "cafﾃｩ"); ``--apply`` renames them (``card_names``).
Over the link the PSP's battery is checked (its hello): at 20 % or less and not charging the plan carries a warning
(never a block); at 5 % or less during the sync it stops between files with a message (``--ignore-battery``: don't).
Exit codes: 0 done / plan fits, 1 error (a mistyped command or flag too), 2 doesn't fit (removals suggested),
3 some items failed or the sync stopped. ``--help`` lists them (EPILOG).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from .battery import STOP_PCT
from .errors import PSPURPError
from .report import plural

EXIT_OK, EXIT_ERR, EXIT_NOFIT, EXIT_FAILED = 0, 1, 2, 3
BATTERY_POLL_S = 5.0      # how often a sync over the link re-reads the hello's battery level
NO_SPACE_LIST = 20        # files listed after a sync the full stick stopped (all of them in --json)
COMMANDS = ("sync", "card", "names")      # python -m pspurp <command> runs these without the window (__main__)
HELP_FLAGS = ("-h", "--help", "--version")   # also answered here: they used to open the window instead


class CliError(PSPURPError):
    pass


EPILOG = """\
IDs (--only, --untick, --remove, --keep-pc-only): a library game id (pspurp card lists them), a card key
(card:<path>) or a unique start of the title; several separated by commas.

exit codes:
  0  done, or the plan fits (--dry-run)
  1  error, a mistyped command or flag included
  2  doesn't fit on the memory stick (what to remove is listed)
  3  some items failed, or the sync stopped
"""


class _Parser(argparse.ArgumentParser):
    """Usage errors exit 1 (EXIT_ERR), not argparse's 2: 2 means "doesn't fit", and a script must tell a typo
    from "make room". Sub-commands use this class too (argparse passes the parser class on)."""

    def error(self, message: str):
        self.print_usage(sys.stderr)
        self.exit(EXIT_ERR, f"{self.prog}: error: {message}\n")


# ---------------------------------------------------------------- connection
@dataclass
class Conn:
    fs: object                      # CardFS
    kind: str                       # "link" | "usb-storage"
    label: str
    card_id: str
    free: Optional[int] = None
    total: Optional[int] = None
    running: object = None          # link_state.Running (link only)
    hello: object = None
    close: Callable[[], None] = field(default=lambda: None)
    hello_path: Optional[Path] = None   # link: host0:/pspurp-hello, re-read during a sync (battery)

    def fresh_hello(self):
        """The PSP's latest hello (the launcher rewrites it every 10 s); the one read at connect without a link."""
        if self.hello_path is None:
            return self.hello
        from .link_state import parse_hello
        try:
            return parse_hello(self.hello_path.read_bytes(), now=time.time())
        except OSError:
            return None


def _hello_path(host0: Optional[Path]) -> Optional[Path]:
    return (Path(host0) / "pspurp-hello") if host0 else None


def open_link(host0: Optional[Path] = None, connect=None, link_card: Optional[str] = None) -> Conn:
    """The PSP over pspurp-link: the hello (host0:/pspurp-hello) says which card and how full; transfers use the tunnel.
    link_card: the relay (USB or WiFi, any base port) whose hello names this card id."""
    from . import psp_link, psplink_transfer as pt
    from .cardfs import link_cardfs
    from .link_state import parse_hello
    from .pending import card_id_of
    wifi = False
    if link_card and host0 is None:
        r = psp_link.find_relay(link_card)
        if r is None:
            raise CliError(f"No PSP link names card {link_card}: is that PSP's launcher up and its relay "
                           "(USB usbhostfs_pc, or the WiFi relay) running?")
        host0, wifi = r.host0, r.wifi
        if connect is None:
            connect = lambda: pt.PspTransfer.connect(pt.tcp_connector(port=r.tunnel_port))  # noqa: E731
    host0 = host0 or psp_link.find_host0() or psp_link.start_host()
    hp = _hello_path(host0)
    if hp is None or not hp.is_file():
        raise CliError("The PSP link is not up: start the PSPURP launcher on the PSP with the USB cable in "
                       "(developer mode), or connect it as a USB drive.")
    hello = parse_hello(hp.read_bytes(), now=time.time())
    t = (connect or pt.PspTransfer.connect)()
    fs = link_cardfs(t, free=lambda: hello.free_bytes, readback=wifi)   # WiFi: the PSP reads each file back
    cid = hello.card_id or card_id_of(fs)

    def close() -> None:
        try:
            t.close()
        except Exception:  # noqa: BLE001 - closing a dead session
            pass
    return Conn(fs, "link", "PSP (link)", cid, hello.free_bytes, hello.total_bytes, hello.running, hello, close, hp)


def open_mounted(root: Optional[Path] = None, write: bool = True) -> Conn:
    """A memory stick mounted as a drive (``--card PATH`` or the only one found)."""
    from . import card as cardmod
    from .cardfs import MountedCardFS
    from .pending import card_id_of
    if root is not None:
        c = cardmod.card_from_path(Path(root))
    else:
        cards = cardmod.find_cards()
        if not cards:
            raise CliError("No PSP memory stick found. Connect the PSP (USB drive or the PSPURP launcher's link), "
                           "or pass --card PATH.")
        if len(cards) > 1:
            raise CliError("More than one memory stick is connected: pick one with --card " +
                           " | ".join(str(x.root) for x in cards))
        c = cards[0]
    fs = MountedCardFS(Path(c.root), c.label)
    cid = card_id_of(fs) if write else _read_card_id(fs, Path(c.root))
    return Conn(fs, "usb-storage", c.label or str(c.root), cid, c.free_bytes, c.total_bytes)


def _read_card_id(fs, root: Path) -> str:
    """The id without making one (dry runs write nothing): a stick without an id gets a throwaway shadow."""
    from .cardfs import CardFSNotFound
    from .pending import CARD_ID_REL
    try:
        cid = fs.read_bytes(CARD_ID_REL).decode("utf-8", "replace").strip()
        if cid:
            return cid
    except CardFSNotFound:
        pass
    import hashlib
    return "dry-" + hashlib.sha1(str(root.resolve()).encode()).hexdigest()[:12]


def open_card(card: Optional[str] = None, link: bool = False, write: bool = True,
              link_card: Optional[str] = None) -> Conn:
    if card:
        return open_mounted(Path(card), write)
    if link_card:
        return open_link(link_card=link_card)
    from . import psp_link
    if link or psp_link.usb_mode() == "link":
        return open_link()
    return open_mounted(None, write)


def other_app_running(proc: Path = Path("/proc"), me: Optional[int] = None) -> Optional[int]:
    """pid of a running PSPURP window (it syncs on its own: two writers on one card is unsafe), else None."""
    me = me if me is not None else os.getpid()
    try:
        pids = [p for p in proc.iterdir() if p.name.isdigit() and int(p.name) != me]
    except OSError:
        return None
    for p in pids:
        try:
            argv = (p / "cmdline").read_bytes().split(b"\0")
        except OSError:
            continue
        argv = [a.decode("utf-8", "replace") for a in argv if a]
        if not argv:
            continue
        if Path(argv[0]).name.lower() in ("pspurp", "pspurp.exe") and len(argv) == 1:
            return int(p.name)
        for i, a in enumerate(argv[:-1]):
            if a == "-m" and argv[i + 1] == "pspurp" and len(argv) == i + 2:
                return int(p.name)
    return None


# ---------------------------------------------------------------- planning
def _ids(s: str) -> list[str]:
    return [x.strip() for x in (s or "").split(",") if x.strip()]


def resolve(plan, wanted: list[str]) -> list:
    """IDs / card keys / unique title prefixes -> plan items (CliError on unknown or ambiguous names)."""
    out = []
    for w in wanted:
        exact = [it for it in plan.items if w in (it.key, it.game_id) or _short_key(it.key) == w.strip("/")]
        if not exact:
            low = w.lower()
            exact = [it for it in plan.items if it.title.lower().startswith(low)]
        if len(exact) != 1:
            what = "matches nothing" if not exact else "is ambiguous: " + ", ".join(
                f"{it.key} ({it.title})" for it in exact[:6])
            raise CliError(f"'{w}' {what}. See 'pspurp card' or 'pspurp sync --dry-run' for ids.")
        out.append(exact[0])
    return out


def lib_ids(lib, wanted: list[str]) -> dict[str, str]:
    """{name: library game id} for the names that are a library id or a unique library title prefix (what --only
    may name before there is a plan: their card copies are made before planning)."""
    out = {}
    games = None
    for w in wanted:
        if w in lib:
            out[w] = w
            continue
        if games is None:
            games = list(lib.games())
        hit = [g for g in games if g.title.lower().startswith(w.lower())]
        if len(hit) == 1:
            out[w] = hit[0].id
    return out


def _prepare(lib, game_ids: list[str], say) -> None:
    """Make the card copies these games are due for (a Godot game converted again, AGS libraries packed), with
    progress on stderr: only the chosen games (``sync --only``), not the whole library."""
    from . import sync
    due = sync.card_copies_due(lib, game_ids)
    for gid, why in due.items():
        title = lib.get(gid).title
        say(f"{title}: {why} first…")
        last = [-1.0]

        def progress(f, m="", title=title):
            if f - last[0] >= 0.1 or f >= 1.0:
                last[0] = f
                say(f"{max(f, 0) * 100:5.1f}% {title}: {m}")
        sync.prepare_card_copies(lib, [gid], progress=progress)


def _short_key(key: str) -> str:
    """card:<shadow>/card/PSP/GAME/X -> PSP/GAME/X (what the user types for PSP-only games)."""
    if key.startswith("card:"):
        p = key[5:].replace("\\", "/")
        i = p.find("/PSP/")
        return p[i + 1:] if i >= 0 else p
    return key


def select(plan, only=(), untick=(), remove=(), narrow: bool = False):
    """The page's proposal, narrowed: --only keeps just those games ticked (``narrow``: even when none of them is
    in the plan, e.g. a dry run's games that only get a card copy), --untick drops some, --remove ticks removal.
    Unticked games never push saves to the PSP (they'd land without their game)."""
    from . import twoway
    sel = twoway.Selection.proposed(plan)
    only_keys = {it.key for it in only}
    narrow = narrow or bool(only_keys)
    off = {it.key for it in untick}
    for it in plan.items:
        if (narrow and it.key not in only_keys) or it.key in off:
            sel.games[it.key] = False
            if sel.saves.get(it.key) == twoway.Direction.TO_PSP:
                sel.saves[it.key] = None
    for it in remove:
        sel.games[it.key] = False
        sel.remove[it.key] = True
    return sel


def need_free(plan, sel) -> tuple[int, int, int]:
    """(bytes needed, bytes the removals free, free bytes)."""
    from . import twoway, sync
    need = twoway.selected_bytes(plan, sel)
    freed = sum(it.remove_bytes for it in plan.items if sel.remove_on(it))
    return need, freed, int(plan.free_bytes or 0)


def fits(plan, sel) -> bool:
    from . import sync
    need, freed, free = need_free(plan, sel)
    return need == 0 or need + sync.SPACE_MARGIN <= free + freed


def removal_candidates(plan, sel, n: int = 5) -> list:
    """Games on the PSP that aren't being updated, biggest first (what to --remove to make room)."""
    out = []
    for it in plan.items:
        cg = it.card_game
        if cg is None or sel.game_on(it) or sel.remove_on(it) or getattr(cg, "removed", False):
            continue
        out.append((_folder_bytes(it), it))
    out.sort(key=lambda x: -x[0])
    return out[:n]


def _folder_bytes(it) -> int:
    if it.remove_bytes:
        return int(it.remove_bytes)
    try:
        return sum(f.stat().st_size for f in Path(it.card_game.path).rglob("*") if f.is_file())
    except OSError:
        return 0


def _dir(d) -> Optional[str]:
    from .twoway import Direction
    return {Direction.TO_PSP: "to_psp", Direction.TO_PC: "to_pc"}.get(d) if d else None


def describe(plan, sel) -> dict:
    from . import twoway
    items = []
    for it in plan.items:
        g, r, s = sel.game_on(it), sel.remove_on(it), sel.save_dir(it)
        items.append({
            "key": it.key, "game_id": it.game_id, "title": it.title,
            "state": getattr(it.state, "value", str(it.state) if it.state else ""),
            "game": _dir(it.game_action) if g else None,
            "remove": r, "saves": _dir(s),
            "detail": it.game_detail() if g else "", "space_needed": it.space_needed if g else 0,
            "remove_bytes": it.remove_bytes if r else 0, "pc_only": it.pc_only,
            "saves_ask": it.save_note() if it.save_ask else "",
        })
    need, freed, free = need_free(plan, sel)
    runtime = [{"label": p.label, "bytes": p.write_bytes, "files": p.files}
               for p in twoway.runtime_parts_for(plan, sel)]
    if not plan.runtime_parts and plan.runtime_label:     # a plan without the breakdown
        runtime = [{"label": plan.runtime_label, "bytes": plan.runtime_bytes, "files": 0}]
    return {"items": items, "runtime": runtime, "need_bytes": need, "freed_bytes": freed, "free_bytes": free,
            "total_bytes": int(plan.total_bytes or 0), "fits": fits(plan, sel),
            "unticked_proposals": [it.key for it in plan.items
                                   if twoway.Selection.proposed(plan).game_on(it) and not sel.game_on(it)]}


def other_content(fs, n: int = 6) -> list:
    """#81: the biggest removable things outside PSP/ (ISO/, VIDEO/, MUSIC/, FOUND.000, loose files) for the
    'doesn't fit' advice; [] when the card can't be listed."""
    from .card_usage import classify, outside_shadow
    try:
        items = classify(outside_shadow(fs)).items
    except Exception:  # noqa: BLE001 - only advice: a listing problem never fails the plan
        return []
    return [{"path": i.path, "label": i.label, "kind": i.kind, "bytes": i.size_bytes}
            for i in items if not i.protected and i.size_bytes > 0][:n]


def _mb(n: int) -> str:
    from .report import human_size
    return human_size(n)


def card_line(n_games: int, conn: Conn) -> str:
    """``pspurp card``'s last line: "12 games · free 1.2 GB of 3.7 GB · PSPURP"; an unknown free space is left out
    (never "free 0 bytes of 0 bytes")."""
    parts = [plural(n_games, "game")]
    if conn.free is not None:
        parts.append(f"free {_mb(conn.free)}" + (f" of {_mb(conn.total)}" if conn.total else ""))
    if conn.label:
        parts.append(conn.label)
    return " · ".join(parts)


class StopOnCtrlC:
    """While a sync runs: the first Ctrl-C asks the sync to stop after the current file (``cancel``, the same as the
    window's Stop: nothing is left half-written), the second one aborts at once. Outside the main thread (no
    signals there) it does nothing."""

    def __init__(self, cancel, out=None) -> None:
        self.cancel, self.out = cancel, out
        self._old = None
        self.pressed = 0

    def handler(self, signum=None, frame=None) -> None:
        self.pressed += 1
        if self.pressed > 1:
            raise KeyboardInterrupt
        self.cancel.cancel()
        print("Stopping after the current file… (Ctrl-C again to abort at once)", file=self.out or sys.stderr,
              flush=True)

    def __enter__(self) -> "StopOnCtrlC":
        import signal
        try:
            self._old = signal.signal(signal.SIGINT, self.handler)
        except ValueError:          # not the main thread
            self._old = None
        return self

    def __exit__(self, *exc) -> None:
        import signal
        if self._old is not None:
            signal.signal(signal.SIGINT, self._old)


def print_plan(d: dict, out=None) -> None:
    out = out or sys.stdout
    acts = [i for i in d["items"] if i["game"] or i["remove"] or i["saves"]]
    runtime = d.get("runtime") or []
    left = d.get("left_out") or []
    if not acts and not runtime:
        print("Everything else is in sync." if left else "Everything is in sync.", file=out)
    for x in left:
        print(f"  ! Not synced: “{x['title']}”: {x['reason']}", file=out)
    asked = [i["title"] for i in d["items"] if i.get("saves_ask")]
    if asked:                                  # (core/save_origin.py: every PSP keeps its own)
        print(f"  Newer saves on this PC, not copied over this PSP's own: {', '.join(f'“{t}”' for t in asked)} "
              "(tick them on the PSP page to use them)", file=out)
    for r in runtime:       # launcher / players / RetroArch / pspurp-link / HOME menu updates
        files = f", {r['files']} file{'s' if r['files'] != 1 else ''}" if r.get("files") else ""
        print(f"  {'Players & launcher':44}  {r['label']} ({_mb(r['bytes'])}{files})  [players]", file=out)
    for i in acts:
        bits = []
        if i["game"] == "to_psp":
            bits.append(i["detail"] or "copy to the PSP")
        elif i["game"] == "to_pc":
            bits.append(i["detail"] or "copy to this PC")
        if i["remove"]:
            bits.append(f"remove from the PSP (frees {_mb(i['remove_bytes'])}, saves backed up)")
        if i["saves"]:
            bits.append("saves → PSP" if i["saves"] == "to_psp" else "saves → PC")
        print(f"  {i['title'][:44]:44}  {'; '.join(bits)}  [{i['game_id'] or _short_key(i['key'])}]", file=out)
    for c in d.get("convert_first") or []:     # dry run: slow card-copy work the real sync does first
        print(f"  {c['title'][:44]:44}  first {c['reason']} (not done in a dry run; sizes may change)"
              f"  [{c['game_id']}]", file=out)
    if d["unticked_proposals"]:
        print(f"  (not this time: {plural(len(d['unticked_proposals']), 'other game')} the PSP page would offer)", file=out)
    print(f"Needs {_mb(d['need_bytes'])}, frees {_mb(d['freed_bytes'])}, free {_mb(d['free_bytes'])}"
          f" of {_mb(d['total_bytes'])}" + ("" if d["fits"] else "  — DOESN'T FIT"), file=out)


# ---------------------------------------------------------------- commands
def _open(opener, args, write: bool) -> Conn:
    link_card = getattr(args, "link_card", None)
    if link_card:
        if args.card:
            raise CliError("--card and --link-card exclude each other.")
        return opener(None, True, write=write, link_card=link_card)
    try:
        return opener(args.card, args.link, write=write)
    except TypeError:            # openers without the write flag (tests)
        return opener(args.card, args.link)


RELOAD_HINT = "The PSP may still show its old game list: choose Settings > Reload library on the PSP."


def _reload_launcher(conn: Conn) -> Optional[bool]:
    """After a sync over the link: the launcher reads its list again, as after one in the window. None = nothing to do."""
    if conn.kind != "link" or conn.hello_path is None:
        return None
    from .link_watch import reload_launcher
    conn.close()          # (its end syncs the memory stick; closing it again later does nothing)
    return reload_launcher(conn.hello_path.parent, conn.card_id)


def _shadow(lib, conn, verify: bool, say):
    from . import card_times, sync_core
    if not conn.card_id:
        raise CliError("Couldn't read or write the card's id file (PSP/PSPURP/card-id.txt).")
    sh = sync_core.shadow_for(lib, conn.card_id)
    card_times.set_zone(conn.fs, sh, conn.hello)
    if verify or not sh.trusted:
        say("Reading the memory stick…")
        sh.check(conn.fs)
    else:       # folders a stopped sync of the window left, files that couldn't be read: again before the plan
        sh.reread_deferred(conn.fs)
        sh.find_unlisted(conn.fs)      # games an earlier listing left out
    if conn.free is not None:
        sh.meta["free"], sh.meta["total"] = conn.free, conn.total
    return sh


def cmd_sync(args, opener=open_card) -> int:
    from .settings import Settings
    from .library import open_library
    from . import battery, swap_journal, sync_core, sync, twoway
    say = (lambda m: print(m, file=sys.stderr)) if not args.json else (lambda m: None)
    if not args.dry_run and not args.force and (pid := other_app_running()):
        raise CliError(f"The PSPURP window is open (pid {pid}) and syncs the same card. Close it, or pass --force.")
    swap_journal.recover_first()
    settings = Settings.load()
    lib = open_library(settings)
    conn = _open(opener, args, write=not args.dry_run)
    try:
        sh = _shadow(lib, conn, not args.no_verify, say)
        layout, _src = sync.resolve_card_layout(sh.card_root, settings.layout)
        keep = _ids(args.keep_pc_only)
        from . import originals
        originals.check(lib)          # game files edited by hand: their file lists first (the app's worker does too)
        # card copies (a Godot game converted again by a newer converter, AGS libraries packed) take minutes: a dry
        # run makes none and lists them (convert_first), --only makes just the chosen games' ones, a full sync all
        only = _ids(args.only)
        only_lib = lib_ids(lib, only)
        prep = not (args.dry_run or only)
        if only and not args.dry_run:
            _prepare(lib, list(dict.fromkeys(only_lib.values())), say)

        def plan_now(**kw):
            return sync_core.plan(lib, sh, layout, free=conn.free, total=conn.total, home_menu=settings.home_menu,
                                  prepare=prep, **kw)
        p = plan_now()
        if only and not args.dry_run:
            # names only the plan knows (a card key, a title prefix several library games share): theirs now
            rest = [it.game_id for it in resolve(p, [w for w in only if w not in only_lib]) if it.game_id]
            if sync.card_copies_due(lib, rest):
                _prepare(lib, rest, say)
                p = plan_now()
        # Keep-on-PC-only: mark first, then re-plan so the item becomes removable (the page's own path)
        if keep:
            for it in resolve(p, keep):
                if not it.game_id:
                    raise CliError(f"'{it.title}' isn't in the library: use --remove for PSP-only games.")
                if not args.dry_run:
                    lib.set_psp_sync(it.game_id, False)
            if not args.dry_run:
                p = plan_now()
        rm_items = resolve(p, _ids(args.remove) + keep)
        lib_rm = [it for it in rm_items if it.game_id and not it.pc_only]
        psp_only_rm = [it for it in rm_items if not it.game_id]
        if psp_only_rm:   # PSP-only games leave via the plan's remove list
            p = plan_now(remove_ids=[it.card_game.game_id or it.key for it in psp_only_rm])
            rm_items = [it for it in rm_items if it.game_id]
        restore = [it.game_id for it in lib_rm]      # keep-pc-only games are pc_only by now, so not in lib_rm
        if lib_rm and not args.dry_run:
            # a library game can only leave the PSP as "Keep on PC only" (the sync never deletes what it offers back)
            for it in lib_rm:
                lib.set_psp_sync(it.game_id, False)
            p = plan_now()
            rm_items = resolve(p, [it.key for it in rm_items])
        convert_first = {}
        if args.dry_run:
            # what the real run converts / packs first: the --only games (those the plan doesn't list yet, being in
            # sync with their old card copy, are taken out of the selection: they only show here), else every game
            in_plan = {it.game_id for it in p.items if it.game_id}
            wanted = None
            if only:
                by_plan = [it.game_id for it in resolve(p, [w for w in only if w not in only_lib]) if it.game_id]
                wanted = list(dict.fromkeys(list(only_lib.values()) + by_plan))
            convert_first = sync.card_copies_due(lib, wanted)
            only = [w for w in only if not (only_lib.get(w) in convert_first and only_lib.get(w) not in in_plan)]
        sel = select(p, resolve(p, only), resolve(p, _ids(args.untick)), rm_items, narrow=bool(_ids(args.only)))
        if args.dry_run:      # show removals the run would do even though nothing was marked yet
            for it in lib_rm:
                sel.remove[it.key] = True
        d = describe(p, sel)
        asked = set(only_lib.values()) if _ids(args.only) else None       # (--only: the others aren't its business)
        d["left_out"] = [{"game_id": g, "title": lib.get(g).title, "reason": why} for g, why in p.left_out.items()
                         if asked is None or g in asked]
        d["left_out"] += [{"game_id": it.game_id, "title": it.title, "reason": it.refused} for it in p.items
                          if it.refused and not it.pc_only and (asked is None or it.game_id in asked)]
        if args.dry_run:
            d["convert_first"] = [{"game_id": g, "title": lib.get(g).title, "reason": why}
                                  for g, why in convert_first.items()]
            for it in lib_rm:          # remove_on needs pc_only, which the dry run doesn't write
                for x in d["items"]:
                    if x["key"] == it.key:
                        x["remove"], x["remove_bytes"] = True, _folder_bytes(it)
                d["freed_bytes"] += _folder_bytes(it)
            d["fits"] = d["need_bytes"] == 0 or d["need_bytes"] + sync.SPACE_MARGIN <= d["free_bytes"] + d["freed_bytes"]
        for x in p.remove:
            d["items"].append({"key": str(x.path), "game_id": "", "title": x.title, "state": "Only on PSP",
                               "game": None, "remove": True, "saves": None, "detail": "", "space_needed": 0,
                               "remove_bytes": 0, "pc_only": False})
        d["card"] = {"kind": conn.kind, "label": conn.label, "card_id": conn.card_id}
        h = conn.fresh_hello() or conn.hello
        if h is not None and getattr(h, "battery", None) is not None:      # a warning, never a block
            d["battery"] = {"percent": h.battery, "charging": bool(h.charging or h.ac),
                            "warning": battery.hello_warning(h, d["need_bytes"])}
        if not d["fits"]:
            d["suggest_remove"] = [{"key": it.key, "game_id": it.game_id, "title": it.title, "bytes": b}
                                   for b, it in removal_candidates(p, sel)]
            d["suggest_untick"] = [it.key for it in twoway.suggest_unticks(p, sel)]
            d["other_content"] = other_content(conn.fs)
        if args.json and (args.dry_run or not d["fits"]):
            print(json.dumps(d, indent=1))
        elif not args.json:
            print_plan(d)
        if not args.json and d.get("battery", {}).get("warning"):
            print(f"Warning: {d['battery']['warning']}")
        if not d["fits"]:
            if not args.json:
                print("Not enough space. Take games off the PSP with --remove ID (biggest first):")
                for s in d["suggest_remove"]:
                    print(f"  {_mb(s['bytes']):>9}  {s['title'][:44]}  [{s['game_id'] or _short_key(s['key'])}]")
                if d["suggest_untick"]:
                    print("or sync fewer games: --untick " + ",".join(d["suggest_untick"]))
                if d["other_content"]:
                    print("Not PSPURP's, at the top of the memory stick (remove what you don't need in the PSPURP "
                          "window under Make room on the stick, or by hand):")
                    for o in d["other_content"]:
                        print(f"  {_mb(o['bytes']):>9}  {o['label'][:44]}  [{o['path']}]")
            return EXIT_NOFIT
        if args.dry_run:
            return EXIT_OK
        last = [-1.0]

        def progress(f, m=""):
            if args.json:
                return
            if f < 0 or f - last[0] >= 0.05 or f >= 1.0:
                last[0] = f
                print(f"{max(f, 0) * 100:5.1f}% {m}", file=sys.stderr, flush=True)
        from .jobs import CancelToken
        cancel = CancelToken()
        # the battery at STOP_PCT on battery power stops the sync between files (cancel), with a message
        watch = battery.BatteryWatch(conn.fresh_hello if not args.ignore_battery else (lambda: None), cancel,
                                     every=BATTERY_POLL_S)
        ctrl_c = StopOnCtrlC(cancel)
        with watch, ctrl_c:
            r = sync_core.run(lib, sh, conn.fs, p, sel, running=conn.running, progress=progress,
                              home_menu=settings.home_menu, layout=layout, label=conn.label, cancel=cancel)
        from .pending import failed_file_reason
        from .sync_report import REPORT_NAME
        res = {"failed": r.failed, "cancelled": r.cancelled, "plan": d, "stayed": r.stayed,
               "failed_files": {rel: failed_file_reason(m) for rel, m in sorted(r.replay.failed.items())}}
        if r.replay.no_space:
            res["half_written"] = list(r.replay.half_written)
        if watch.reason:
            res["stopped"] = watch.reason
        elif ctrl_c.pressed and r.cancelled:
            res["stopped"] = "Stopped with Ctrl-C."
        reloaded = None
        wrote = [w for w in r.replay.written if not w.endswith("/" + REPORT_NAME)]      # (every sync writes that one)
        if wrote and not (r.failed or r.cancelled or args.no_reload):
            reloaded = _reload_launcher(conn)
            if reloaded is not None:
                res["launcher_reloaded"] = reloaded
        if args.json:
            print(json.dumps(res, indent=1, default=str))
        else:
            for t, m in r.failed.items():
                print(f"FAILED {t}: {m}")
            for t, m in r.stayed.items():         # (removed, but the PSP kept a file nobody knew of)
                print(f"{t}: {m}")
            fails = sorted(r.replay.failed.items())
            shown = fails[:NO_SPACE_LIST] if r.replay.no_space else fails     # a full stick: the reason is above
            for rel, m in shown:      # each file the PSP didn't take, and why
                print(f"  not written: {rel}: {failed_file_reason(m)}")
            if len(shown) < len(fails):
                print(f"  … and {len(fails) - len(shown)} more (--json lists them all)")
            if r.replay.no_space:
                print("Sync stopped: the memory stick is full.")
            elif r.cancelled:
                print("Sync stopped. " + (watch.reason or "The rest goes with the next sync."))
            else:
                print("Sync finished." if not r.failed else
                      f"Sync finished with {plural(len(r.failed), 'failure')}.")
            if reloaded is False:
                print(RELOAD_HINT)
        return EXIT_FAILED if (r.failed or r.cancelled) else EXIT_OK
    finally:
        if not args.dry_run:
            for gid in locals().get("restore") or ():
                try:      # --remove = this sync only: later syncs offer the game again (unlike --keep-pc-only)
                    lib.set_psp_sync(gid, True)
                except (OSError, KeyError, PSPURPError):
                    pass
        try:
            conn.fs.flush()
        except Exception:  # noqa: BLE001
            pass
        conn.close()


def cmd_card(args, opener=open_card) -> int:
    from .settings import Settings
    from .library import open_library
    from . import sync_core, manage, swap_journal, sync
    say = (lambda m: print(m, file=sys.stderr)) if not args.json else (lambda m: None)
    swap_journal.recover_first()
    settings = Settings.load()
    lib = open_library(settings)
    conn = _open(opener, args, write=False)
    try:
        sh = _shadow(lib, conn, not args.no_verify, say)
        layout, _src = sync.resolve_card_layout(sh.card_root, settings.layout)
        with sh.lock:
            sh.seed_caches()
            entries = manage.list_card_games(lib, sh.card_root, layout)
        rows = [{"game_id": e.game_id, "key": e.key, "title": e.title, "bytes": int(e.size_bytes or 0),
                 "state": getattr(e.state, "value", str(e.state) if e.state else ""),
                 "in_library": e.in_library, "hand_copied": e.hand_copied,
                 "saves": int(e.saves or 0)} for e in entries]
        info = {"card": {"kind": conn.kind, "label": conn.label, "card_id": conn.card_id,
                         "free_bytes": conn.free, "total_bytes": conn.total}, "games": rows}
        if args.json:
            print(json.dumps(info, indent=1))
        else:
            for r in sorted(rows, key=lambda r: -r["bytes"]):
                st = r["state"] if r["in_library"] else "only on the PSP"
                print(f"{_mb(r['bytes']):>9}  {r['title'][:44]:44}  {st:15}  {r['game_id'] or _short_key(r['key'])}")
            print(card_line(len(rows), conn))
        return EXIT_OK
    finally:
        conn.close()


def cmd_names(args, opener=open_card) -> int:
    from . import card_names
    if args.apply and not args.force and (pid := other_app_running()):
        raise CliError(f"The PSPURP window is open (pid {pid}) and may be syncing this card. Close it, or pass --force.")
    conn = _open(opener, args, write=False)
    try:
        if conn.kind != "usb-storage" or getattr(conn.fs, "root", None) is None:
            raise CliError("Name repair needs the memory stick as a USB drive (the PSP's USB Connection or the "
                           "launcher's Connect to PC): over the link these names can't be read back.")
        root = Path(conn.fs.root)
        fixes = card_names.scan(root)
        if args.apply and fixes:
            card_names.apply(root, fixes)
            from . import card as cardmod
            cardmod._sync_card(root, "name repair")
        if args.json:
            print(json.dumps({"card": conn.label, "applied": bool(args.apply),
                              "names": [{"old": f.old, "new": f.new, "dir": f.is_dir, "result": f.result}
                                        for f in fixes]}, indent=1, ensure_ascii=False))
        else:
            for f in fixes:
                tail = f" [{f.result}]" if f.result else ""
                why = f"(spare: the PSP uses {f.stand_in})" if f.stand_in else "(the PSP can’t hold this name)"
                print(f"{f.old}  ->  {f.new or why}{tail}")
            print(card_names.summary(fixes) + ("" if args.apply or not any(f.fixable for f in fixes)
                                               else " · run with --apply to rename"))
        kept = [f for f in fixes if f.result.startswith("kept")]
        return EXIT_FAILED if kept else EXIT_OK
    finally:
        conn.close()


def build_parser() -> argparse.ArgumentParser:
    from .version import APP_VERSION
    ap = _Parser(prog="pspurp", description="PSPURP without the window. Run pspurp with no command to open the "
                                            "app.", epilog=EPILOG, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", action="version", version=f"PSPURP {APP_VERSION}")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p):
        p.add_argument("--card", metavar="PATH", help="memory stick mounted at PATH (default: auto-detect)")
        p.add_argument("--link", action="store_true", help="use the pspurp-link USB tunnel")
        p.add_argument("--link-card", metavar="ID",
                       help="use the link (USB or WiFi relay) of the PSP whose card has this id "
                            "(PSP/PSPURP/card-id.txt)")
        p.add_argument("--json", action="store_true", help="machine-readable output")
        p.add_argument("--no-verify", action="store_true",
                       help="trust the last reading of the card instead of reading it again")
    s = sub.add_parser("sync", help="sync the library with the PSP", epilog=EPILOG,
                       formatter_class=argparse.RawDescriptionHelpFormatter)
    common(s)
    s.add_argument("--dry-run", "-n", action="store_true", help="only show what would happen")
    s.add_argument("--only", default="", metavar="ID,..", help="sync only these games (others unticked)")
    s.add_argument("--untick", default="", metavar="ID,..", help="leave these games out this time")
    s.add_argument("--remove", default="", metavar="ID,..", help="take these games off the PSP (saves backed up)")
    s.add_argument("--keep-pc-only", default="", metavar="ID,..",
                   help="mark 'Keep on PC only' and take them off the PSP")
    s.add_argument("--force", action="store_true", help="run even while the PSPURP window is open")
    s.add_argument("--no-reload", action="store_true",
                   help="over the link: don't have the launcher on the PSP read its game list again afterwards")
    s.add_argument("--ignore-battery", action="store_true",
                   help=f"don't stop when the PSP's battery reaches {STOP_PCT}%% while it isn't charging")
    c = sub.add_parser("card", help="list the games on the PSP")
    common(c)
    n = sub.add_parser("names", help="find (and with --apply rename) file names PSP games can't open")
    common(n)
    n.add_argument("--apply", action="store_true", help="rename them (default: only list)")
    n.add_argument("--force", action="store_true", help="run even while the PSPURP window is open")
    return ap


def main(argv=None, opener=open_card) -> int:
    args = build_parser().parse_args(argv)
    try:
        return {"sync": cmd_sync, "names": cmd_names}.get(args.cmd, cmd_card)(args, opener=opener)
    except PSPURPError as e:
        print(f"pspurp: {e}", file=sys.stderr)
        return EXIT_ERR
    except KeyboardInterrupt:       # the second Ctrl-C during a sync (StopOnCtrlC), or one outside a sync
        print("pspurp: aborted. A file may be half-written: it shows as needing an update and the next sync "
              "fixes it.", file=sys.stderr)
        return EXIT_FAILED
