"""Plan and run a two-way sync on the shadow card, then replay it onto the PSP through a CardFS (no Qt).

    shadow = ShadowCard(lib.root / "psp-shadow" / card_id)
    shadow.verify(fs)                                    # once; later the journal keeps it true
    plan = plan(lib, shadow, layout, free=..., total=...)
    result = run(lib, shadow, fs, plan, Selection.proposed(plan), running=hello.running)

``plan`` is ``twoway.plan_two_way`` (every rule of the USB sync) on the shadow; ``run`` is ``twoway.run_two_way`` on the
shadow followed by :meth:`ShadowCard.replay`. Identical for USB storage and pspurp-link.
"""
from __future__ import annotations

import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from . import plancache, twoway
from .cardfs import CardFS
from .errors import Cancelled, PSPURPError
from .jobs import CancelToken, ProgressFn, Reporter
from .library import Library
from .link_state import Running
from .settings import Layout
from .shadow import Ops, ReplayResult, ShadowCard
from .sync_stats import SyncMeter, SyncStats


def shadow_for(lib: Library, card_id: str = "") -> ShadowCard:
    safe = "".join(c for c in (card_id or "default") if c.isalnum() or c in "-_")[:40] or "default"
    return ShadowCard(Path(lib.root) / "psp-shadow" / safe)


def plan(lib: Library, shadow: ShadowCard, layout: Layout, free: Optional[int] = None, total: Optional[int] = None,
         remove_ids=(), home_menu: Optional[bool] = None) -> twoway.TwoWayPlan:
    with shadow.lock:
        shadow.seed_caches()
        with shadow.capture(free, total):
            p = twoway.plan_two_way(lib, shadow.card_root, layout, list(remove_ids), home_menu=home_menu)
        if free is not None:
            p.free_bytes = int(free)
            p.total_bytes = int(total or p.total_bytes)
        p.shadow_generation = shadow.generation
        return p


@dataclass
class Stick:
    """A plan made by ``plan_for`` on a mounted stick: its shadow and the stick, for ``run_plan``."""
    shadow: ShadowCard
    fs: CardFS
    layout: Layout
    home_menu: Optional[bool] = None


def plan_for(lib: Library, card_root: Path, layout: Layout, remove_ids=(), home_menu: Optional[bool] = None,
             label: str = "", check_originals: bool = False, **_job) -> twoway.TwoWayPlan:
    """``twoway.plan_two_way`` for a card folder the UI hands over (the classic Sync / Manage "Update"). A shadow's
    mirror is planned as it is. A mounted stick is read into its shadow card and planned there, and ``run_plan``
    replays onto it through MountedCardFS: the files get the names the PSP's FAT driver gives them ("café" is
    "cafﾃｩ" on the stick, names.fat_name), like every pending / link sync. Writing the stick's folder directly
    would give a computer's names that no PSP program opens (#94)."""
    if check_originals:          # hand-edited game files first (twoway.plan_two_way's check_originals)
        from . import originals
        originals.check(lib)
    from .cardfs import MountedCardFS
    from .pending import CHECKED_FIX, card_id_of
    from .shadow import is_mirror
    if is_mirror(card_root):
        return twoway.plan_two_way(lib, Path(card_root), layout, list(remove_ids), home_menu=home_menu)
    fs = MountedCardFS(Path(card_root), label)
    cid = card_id_of(fs)
    if not cid:
        raise PSPURPError("Couldn't read or write the card's id file (PSP/PSPURP/card-id.txt).")
    sh = shadow_for(lib, cid)
    with sh.lock:
        sh.verify(fs)
        sh.meta[CHECKED_FIX] = True
        free = fs.free_bytes()
        try:
            total = shutil.disk_usage(card_root).total
        except OSError:
            total = free
        if free is not None:
            sh.meta["free"], sh.meta["total"] = free, total
        sh.save()
    p = plan(lib, sh, layout, free, total, remove_ids, home_menu=home_menu)
    p.stick = Stick(sh, fs, layout, home_menu)
    return p


def run_plan(p: twoway.TwoWayPlan, sel: twoway.Selection, progress: Optional[ProgressFn] = None,
             cancel: Optional[CancelToken] = None, lib: Optional[Library] = None) -> twoway.TwoWayResult:
    """Run a plan from ``plan_for``: on a stick through its shadow + MountedCardFS (failures of the copy onto the
    stick included in ``failed``), else ``twoway.run_two_way``."""
    st = getattr(p, "stick", None)
    if st is None:
        return twoway.run_two_way(p, sel, progress, cancel, lib=lib)
    out = run(lib, st.shadow, st.fs, p, sel, progress=progress, cancel=cancel, home_menu=st.home_menu,
              layout=st.layout, label=st.fs.label)
    res = out.two_way
    res.failed = out.failed
    res.cancelled = out.cancelled
    return res


def protected_dirs(running: Optional[Running]) -> tuple[str, ...]:
    return running.protected if running is not None else ()


def item_dirs(shadow: ShadowCard, it: twoway.SyncItem) -> list[str]:
    """Card folders a plan item lives in (its game folder)."""
    cg = it.card_game
    if cg is None:
        return []
    try:
        return [shadow.rel_of(cg.path)]
    except ValueError:
        return []


def touches(shadow: ShadowCard, it: twoway.SyncItem, protected) -> bool:
    prot = [p.lower() for p in protected]
    for d in item_dirs(shadow, it):
        dl = d.lower()
        if any(dl == p or dl.startswith(p + "/") or p.startswith(dl + "/") for p in prot):
            return True
    return False


@dataclass
class CoreResult:
    two_way: twoway.TwoWayResult = field(default_factory=twoway.TwoWayResult)
    replay: ReplayResult = field(default_factory=ReplayResult)
    ops: Ops = field(default_factory=Ops)
    reread: list = field(default_factory=list)     # folders read back from the card after skips / failures
    extra: object = None                           # what run()'s ``extra`` returned
    stats: Optional[SyncStats] = None              # the copy's last numbers (run(on_stats=…))
    file_keys: dict = field(default_factory=dict)  # card path -> pending item key of each file it meant to write
    deferred: list = field(default_factory=list)   # folders left for ShadowCard.reread_deferred (stopped early)

    @property
    def failed(self) -> dict:
        out = dict(self.two_way.failed)
        out.update(self.replay.left)          # removed, but its folder stays (names the PSP can't open)
        if self.replay.error:
            out["PSP"] = self.replay.error
        elif self.replay.failed:
            out["PSP"] = (f"{len(self.replay.failed)} file{'s' if len(self.replay.failed) != 1 else ''} couldn't be "
                          "written to the PSP. Sync again to finish.")
        return out

    @property
    def cancelled(self) -> bool:
        return self.two_way.cancelled or (self.replay.cancelled and not self.replay.error)


def preparing_text(message: str) -> str:
    """The shadow run's own words ("Copying “X”…", "Finishing writing to the memory stick…") would claim a copy
    to the PSP that hasn't started: while it runs, the sync is getting ready."""
    if message.startswith("Copying “") and message.endswith("”…"):
        return f"Getting {message[len('Copying '):-1]} ready…"
    return "Preparing…"


def run(lib: Library, shadow: ShadowCard, fs: CardFS, p: twoway.TwoWayPlan, sel: twoway.Selection,
        running: Optional[Running] = None, progress: Optional[ProgressFn] = None,
        cancel: Optional[CancelToken] = None, home_menu: Optional[bool] = None,
        layout: Optional[Layout] = None, label: str = "",
        on_item: Optional[Callable[[str, float], None]] = None,
        extra: Optional[Callable[[Path], object]] = None,
        on_stats: Optional[Callable[[SyncStats], None]] = None,
        defer_reread: bool = False) -> CoreResult:
    """``on_item(key, fraction)``: progress per pending item ("game:<id>", "save:<id>", "players") while the
    replay writes (files are written in the order of the ops, so the running byte count tells the file).
    ``on_stats(SyncStats)``: files x of y, bytes, rate, time left and the file being written, per write and once
    more at the end (``CoreResult.stats`` keeps the last).
    ``defer_reread``: stopped before anything reached the card, the folders the shadow run touched are read back
    later (``CoreResult.deferred``; the caller runs ShadowCard.reread_deferred before its next plan) and no
    snapshot is recorded (the card didn't change), so Stop is quick whatever the phase."""
    rep = Reporter(progress)
    out = CoreResult()
    prot = protected_dirs(running)
    if not shadow.verified:
        raise PSPURPError("PSPURP hasn't read this memory stick yet. Wait for the check to finish, then sync.")
    with shadow.lock:
        # games only on the PSP that go into the library: their real files first
        for it in p.items:
            if sel.game_on(it) and it.game_action == twoway.Direction.TO_PC:
                if it.card_game is not None:
                    shadow.realize_game(fs, it.card_game)
        shadow.seed_caches()
        before = shadow.walk()
        free = p.free_bytes
        with shadow.capture(free, p.total_bytes or free, launcher_running=bool(running and running.kind == "launcher")) as rec:
            prep = rep.sub(0.0, 0.08)
            # (with a layout, record_snapshot below says "last synced", once the card has the files)
            out.two_way = twoway.run_two_way(p, sel, lambda f, m: prep(f, preparing_text(m)), cancel, lib=lib,
                                             mark_synced=layout is None)
            if extra is not None and not out.two_way.cancelled:
                out.extra = extra(shadow.card_root)      # more card work in the same replay (removals)
        after = shadow.walk()
        out.ops = shadow.diff(before, after, rec)
        total = max(out.ops.bytes_to_write, 1)
        done = [0]
        track = _ItemTracker(shadow, out.ops, prot, on_item, hasattr(fs, "install_folder"),
                             meter=on_stats is not None)
        meter = track.meter
        out.file_keys = track.keys

        def on_bytes(n: int) -> None:
            done[0] += n
            rep(0.08 + 0.9 * min(1.0, done[0] / total), "Copying to the PSP…")
            track.at(done[0])
            if meter is not None:
                meter.add(n)
                on_stats(meter.stats())

        rep(0.08, "Copying to the PSP…")
        if meter is not None:
            meter.start()
            on_stats(meter.stats())          # "0 of N files" at once: the count is known before the first byte
        if cancel is not None and cancel.cancelled:
            out.replay = ReplayResult(cancelled=True)       # stopped while preparing: nothing goes to the card
        else:
            out.replay = shadow.replay(fs, out.ops, prot, on_bytes,
                                       cancelled=(lambda: bool(cancel and cancel.cancelled)))
        track.finish(out.replay)
        if meter is not None:
            out.stats = meter.stats(final=not out.replay.cancelled and not out.replay.error
                                    and not out.replay.failed)
            on_stats(out.stats)
        out.reread = shadow.commit(out.ops, out.replay)
        untouched = defer_reread and out.cancelled and not out.replay.written
        if out.reread and untouched:
            out.deferred = list(out.reread)
            shadow.defer_reread(out.reread)
        elif out.reread:
            try:
                shadow.verify(fs, out.reread, full=False)
            except (OSError, PSPURPError, Cancelled):
                shadow.mark_needs_verify()
        if layout is not None and not untouched:
            record_snapshot(lib, shadow, layout, home_menu, label or fs.label, synced=not out.cancelled)
    rep(1.0, "Sync finished." if not out.cancelled else "Sync cancelled.")
    return out


def record_snapshot(lib: Library, shadow: ShadowCard, layout: Layout, home_menu: Optional[bool], label: str,
                    synced: bool = False) -> None:
    """psp_snapshot follows the shadow (the sidebar's "N to sync" while the PSP is away)."""
    from . import psp_snapshot, sync
    try:
        shadow.seed_caches()
        with plancache.planning_pass():
            status = sync.card_status(lib, shadow.card_root, layout)
            psp_snapshot.record(lib, shadow.card_root, layout, status, label=label, home_menu=home_menu,
                                synced=synced)
    except (OSError, PSPURPError):
        pass


def item_key(shadow: ShadowCard, rel: str) -> str:
    """The pending item a card file belongs to: "game:<id>" / "save:<id>" for files in a game folder of ours,
    "players" for the rest (launcher, players, RetroArch, the game list)."""
    import json
    from . import sync
    from . import pspurp
    parts = rel.split("/")
    folder = None
    inner = pspurp.split_install(rel)
    if inner is not None:
        if len(inner) > 2 and inner[0].lower() == "games":
            folder = "/".join(parts[:len(parts) - len(inner) + 2])
    elif len(parts) > 3 and parts[0].lower() == "psp" and parts[1].lower() == "game":
        folder = "/".join(parts[:3])
    if folder:
        try:
            gid = json.loads(shadow.path(folder + "/" + sync.MANIFEST).read_text(encoding="utf-8")).get("game_id", "")
        except (OSError, ValueError, AttributeError):
            gid = ""
        if gid:
            return f"{'save' if sync.is_save(rel) else 'game'}:{gid}"
    return "players"


class _ItemTracker:
    def __init__(self, shadow: ShadowCard, ops: Ops, protected, cb, staging: bool = False,
                 meter: bool = False) -> None:
        self.cb = cb
        self.order: list[tuple[int, int, str]] = []      # (start byte, size, key) in write order
        self.sizes: dict[str, int] = {}
        self.sent: dict[str, float] = {}
        self.keys: dict[str, str] = {}                   # rel -> item key (told before the copy: a failed
        self.meter: Optional[SyncMeter] = None           # folder is gone from the shadow afterwards)
        if cb is None and not meter:
            return
        writes: list[tuple[str, int, str]] = []
        from .shadow import plan_writes
        prot = [p.lower() for p in protected]

        def blocked(rel: str) -> bool:
            r = rel.lower()
            return any(r == p or r.startswith(p + "/") for p in prot)
        pos = 0
        for o in plan_writes(ops, shadow.entries, blocked, staging).order():
            k = item_key(shadow, o.rel)
            self.keys[o.rel] = k
            self.order.append((pos, o.size, k))
            self.sizes[k] = self.sizes.get(k, 0) + o.size
            writes.append((o.rel, o.size, k))
            pos += o.size
        if meter:
            self.meter = SyncMeter(writes)

    def at(self, done: int) -> None:
        if self.cb is None:
            return
        got: dict[str, int] = {}
        for start, size, k in self.order:
            if start >= done:
                break
            got[k] = got.get(k, 0) + min(size, done - start)
        for k, n in got.items():
            f = n / max(1, self.sizes[k])
            if f - self.sent.get(k, -1.0) >= 0.01 or (f >= 1.0 and self.sent.get(k) != 1.0):
                self.sent[k] = min(1.0, f)
                self.cb(k, min(1.0, f))

    def finish(self, res: ReplayResult) -> None:
        if self.cb is None:
            return
        for k in self.sizes:
            if self.sent.get(k) != 1.0 and not res.cancelled:
                self.sent[k] = 1.0
                self.cb(k, 1.0)
