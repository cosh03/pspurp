"""Plan and run a two-way sync on the shadow card, then replay it onto the PSP through a CardFS (no Qt).

    shadow = ShadowCard(lib.root / "psp-shadow" / card_id)
    shadow.verify(fs)                                    # once; later the journal keeps it true
    plan = plan(lib, shadow, layout, free=..., total=...)
    result = run(lib, shadow, fs, plan, Selection.proposed(plan), running=hello.running)

``plan`` is ``twoway.plan_two_way`` (every rule of the USB sync) on the shadow; ``run`` is ``twoway.run_two_way`` on the
shadow followed by :meth:`ShadowCard.replay`. Identical for USB storage and pspurp-link.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from . import plancache, twoway
from .cardfs import CardFS
from .errors import Cancelled, PSPURPError
from .jobs import CancelToken, ProgressFn, Reporter
from .library import Library
from .link_state import Running
from .settings import Layout
from .shadow import Ops, ReplayResult, ShadowCard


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

    @property
    def failed(self) -> dict:
        out = dict(self.two_way.failed)
        if self.replay.failed:
            out["PSP"] = (f"{len(self.replay.failed)} file{'s' if len(self.replay.failed) != 1 else ''} couldn't be "
                          "written to the PSP. Sync again to finish.")
        return out

    @property
    def cancelled(self) -> bool:
        return self.two_way.cancelled or self.replay.cancelled


def run(lib: Library, shadow: ShadowCard, fs: CardFS, p: twoway.TwoWayPlan, sel: twoway.Selection,
        running: Optional[Running] = None, progress: Optional[ProgressFn] = None,
        cancel: Optional[CancelToken] = None, home_menu: Optional[bool] = None,
        layout: Optional[Layout] = None, label: str = "") -> CoreResult:
    rep = Reporter(progress)
    out = CoreResult()
    prot = protected_dirs(running)
    if not shadow.verified:
        raise PSPURPError("PSPURP hasn't read this memory stick yet. Wait for the check to finish, then sync.")
    with shadow.lock:
        # games only on the PSP that go into the library: their real files first
        for it in p.items:
            if sel.game_on(it) and it.game_action == twoway.Direction.TO_PC:
                for d in item_dirs(shadow, it):
                    shadow.realize_folder(fs, d)
        shadow.seed_caches()
        before = shadow.walk()
        free = p.free_bytes
        with shadow.capture(free, p.total_bytes or free, launcher_running=bool(running and running.kind == "launcher")) as rec:
            out.two_way = twoway.run_two_way(p, sel, rep.sub(0.0, 0.08), cancel, lib=lib)
        after = shadow.walk()
        out.ops = shadow.diff(before, after, rec)
        total = max(out.ops.bytes_to_write, 1)
        done = [0]

        def on_bytes(n: int) -> None:
            done[0] += n
            rep(0.08 + 0.9 * min(1.0, done[0] / total), "Copying to the PSP…")

        rep(0.08, "Copying to the PSP…")
        out.replay = shadow.replay(fs, out.ops, prot, on_bytes,
                                   cancelled=(lambda: bool(cancel and cancel.cancelled)))
        out.reread = shadow.commit(out.ops, out.replay)
        if out.reread:
            try:
                shadow.verify(fs, out.reread, full=False)
            except (OSError, PSPURPError, Cancelled):
                shadow.mark_needs_verify()
        if layout is not None:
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
