#!/usr/bin/env python3
"""Sync-visible time of removing a game-sized folder through the app's replay (ShadowCard.replay over LinkCardFS):
file-by-file deletes (trash off) vs one rename into a trashed sibling (trash on), plus the background reclaim.
Only touches ms0:/PSP/GAME/S2TRASHTEST* (created and removed here). Run under tools/psp/lockrun.
  PSPURP_APP=<tree> python trashbench.py [--n 300] [--tag T]"""
from __future__ import annotations
import argparse, json, os, random, shutil, sys, tempfile, time
from pathlib import Path
sys.path.insert(0, os.environ.get("PSPURP_APP", str(Path(__file__).resolve().parents[2])))
from pspurp.core import cardfs, psplink_transfer as pt, shadow as shm  # noqa: E402

F = "PSP/GAME/S2TRASHTEST"
TIMELINE = Path(__file__).with_name("trashbench-timeline.txt")


def setup(fs, n, rnd):
    fs.push_batch([cardfs.PushItem(f"{F}/{'data/' if i % 3 else ''}f{i:04d}.dat", rnd.randbytes(rnd.randint(2048, 30000)))
                   for i in range(n)])


class Timeline:
    """Per-call wall times of the link transport, the card fs and the replay's steps (nested, in call order)."""
    T = ("ping", "statfs", "get_clock", "sync", "stat", "manifest", "delete_batch", "mkdirs", "rename_batch",
         "clean_parts", "push_batch", "pull", "ask")
    FS = tuple(sorted(cardfs._LINK_IO))
    SH = ("_reclaim_for", "_trash_folders", "_replay_stream", "_note_trash", "commit", "verify", "walk", "diff")

    def __init__(self):
        self.ev: list = []
        self.depth = 0
        self.t0 = time.monotonic()
        self.undo: list = []

    def wrap(self, obj, names, label):
        for n in names:
            fn = getattr(obj, n, None)
            if fn is None or not callable(fn):
                continue

            def timed(*a, _fn=fn, _n=f"{label}.{n}", **kw):
                ev = [round((time.monotonic() - self.t0) * 1000, 1), self.depth, _n, 0.0, ""]
                self.ev.append(ev)
                self.depth += 1
                t = time.monotonic()
                try:
                    return _fn(*a, **kw)
                finally:
                    self.depth -= 1
                    ev[3] = round((time.monotonic() - t) * 1000, 1)
                    if a and isinstance(a[0], (list, tuple)):
                        ev[4] = f"[{len(a[0])}]"
                    elif a and isinstance(a[0], str):
                        ev[4] = a[0][-40:]
            object.__setattr__(obj, n, timed)
            self.undo.append((obj, n))

    def unwrap(self):
        for obj, n in self.undo:
            try:
                object.__delattr__(obj, n)
            except AttributeError:
                pass
        self.undo.clear()

    def report(self, out: Path, title: str) -> dict:
        lines = [f"# {title}: {len(self.ev)} calls"] + [f"{t:9.1f} {'  ' * d}{n} {a} {ms} ms" for t, d, n, ms, a in self.ev]
        with out.open("a") as f:
            f.write("\n".join(lines) + "\n\n")
        agg: dict = {}
        for _t, d, n, ms, _a in self.ev:
            c, s = agg.get(n, (0, 0.0))
            agg[n] = (c + 1, round(s + ms, 1))
        return {n: {"calls": c, "ms": s} for n, (c, s) in sorted(agg.items(), key=lambda kv: -kv[1][1])}


def remove(fs, tmp: Path, trash: bool, tl: "Timeline | None" = None) -> float:
    sh = shm.ShadowCard(tmp)
    sh.verify(fs, [F], full=False)
    before = sh.walk()
    shutil.rmtree(sh.path(F))
    ops = sh.diff(before, sh.walk(), shm._Recorder(sh))
    old = shm.TRASH_MIN_FILES
    shm.TRASH_MIN_FILES = old if trash else 10 ** 9
    if tl:
        tl.t0 = time.monotonic()
        link = getattr(fs, "t", None)
        if link is not None:
            tl.wrap(link, Timeline.FS + ("stat_many", "_rename_or_fail"), "l")
            tl.wrap(getattr(link, "t", link), Timeline.T, "t")
        tl.wrap(fs, Timeline.FS, "fs")
        tl.wrap(sh, Timeline.SH, "sh")
    try:
        t0 = time.monotonic()
        res = sh.replay(fs, ops)
        dt = time.monotonic() - t0
        assert not res.failed, res.failed
        t1 = time.monotonic()
        sh.commit(ops, res)
        commit_s = time.monotonic() - t1
    finally:
        shm.TRASH_MIN_FILES = old
        if tl:
            tl.unwrap()
    return dt, sh, commit_s


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=pt.TUNNEL_PORT)
    ap.add_argument("--n", type=int, default=300)
    ap.add_argument("--tag", default="")
    ap.add_argument("--reps", type=int, default=1, help="trash arm runs (each with its own setup + reclaim)")
    a = ap.parse_args()
    rows: dict = {"n": a.n}
    rnd = random.Random(5)
    t = pt.PspTransfer.connect(pt.tcp_connector(port=a.port))
    tmp = Path(tempfile.mkdtemp())
    try:
        fs = cardfs.link_cardfs(t)
        print(f"hello v{t.hello.version}", flush=True)
        for arm in ["classic"] + ["trash" + (str(i + 1) if i else "") for i in range(max(1, a.reps))]:
            trash = arm.startswith("trash")
            t0 = time.monotonic()
            setup(fs, a.n, rnd)
            rows[f"{arm}_setup_s"] = round(time.monotonic() - t0, 1)
            tl = Timeline()
            dt, sh, commit_s = remove(fs, tmp / arm, trash, tl)
            rows[f"{arm}_remove_s"] = round(dt, 2)
            rows[f"{arm}_commit_s"] = round(commit_s, 2)
            rows[f"{arm}_calls"] = tl.report(TIMELINE, f"{a.tag} {arm} n={a.n} {time.strftime('%F %T')}")
            print(f"{arm}: remove {dt:.2f} s (sync-visible), commit {commit_s:.2f} s", flush=True)
            for n, v in list(rows[f"{arm}_calls"].items())[:12]:
                print(f"  {n:24s} {v['calls']:4d} x  {v['ms']:8.1f} ms", flush=True)
            if trash:
                sfx = arm[len("trash"):]
                rows["trash" + sfx] = dict(sh.meta.get("trash") or {})
                t0 = time.monotonic()
                steps = 0
                while not sh.reclaim(fs):
                    steps += 1
                rows["reclaim_s" + sfx], rows["reclaim_steps" + sfx] = round(time.monotonic() - t0, 1), steps + 1
                print(f"background reclaim {rows['reclaim_s' + sfx]} s in {steps + 1} steps", flush=True)
            assert fs.stat(F) is None and not [r for r in fs.manifest("PSP/GAME", recursive=False) if "S2TRASHTEST" in r]
        print(json.dumps(rows, indent=1), flush=True)
    finally:
        try:
            for r in fs.manifest("PSP/GAME", recursive=False):
                if "S2TRASHTEST" in r:
                    t.delete_batch(["ms0:/" + r], recursive=True)
        except Exception as e:  # noqa: BLE001
            print("cleanup:", e)
        t.close()
        shutil.rmtree(tmp, ignore_errors=True)
    rows.update(tag=a.tag, when=time.strftime("%F %T"))
    if a.port:
        with Path(__file__).with_name("trashbench-runs.jsonl").open("a") as f:
            f.write(json.dumps(rows) + "\n")


if __name__ == "__main__":
    main()
