#!/usr/bin/env python3
"""S3: whole-card listing, PSP-side recursive manifest vs a PC-driven breadth-first walk that pipelines one
non-recursive manifest per folder (all folders of a level in flight at once; existing protocol, no PSP change).
Read-only. Checks both give the same entries.

    PSPURP_APP=<checkout> python research/synccheck/manifest_bfs.py [--root ms0:/PSP] [--window 64] [--seq]"""
from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, os.environ.get("PSPURP_APP") or str(Path(__file__).resolve().parents[2]))
from pspurp.core import psplink_transfer as pt  # noqa: E402


def bfs(t, root: str, window: int) -> tuple[dict, list]:
    out: dict = {}
    level = [""]
    per_level = []
    while level:
        t0 = time.perf_counter()
        nxt: list = []
        flight: dict = {}
        todo = list(level)
        while todo or flight:
            while todo and len(flight) < window:
                rel = todo.pop(0)
                seq = t._next()
                t._w.send(pt.T_MANIFEST, seq, (root + ("/" + rel if rel else "")).encode(), 0)
                flight[seq] = rel
            typ, _, s, pl = t._w.recv(120)
            rel = flight.get(s)
            if rel is None:
                continue
            if typ == pt.R_ENTRY:
                e = pt._entry(pl)
                p = (rel + "/" if rel else "") + e.path
                e.path = p
                out[p] = e
                if e.is_dir:
                    nxt.append(p)
            elif typ == pt.R_DONE:
                del flight[s]
        per_level.append((len(level), round(time.perf_counter() - t0, 2)))
        level = nxt
    return out, per_level


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=10008)
    ap.add_argument("--root", default="ms0:/PSP")
    ap.add_argument("--window", type=int, default=64)
    ap.add_argument("--seq", action="store_true", help="also list every folder one by one (sum of per-folder times)")
    ap.add_argument("--only-recursive", action="store_true",
                    help="one session with one recursive manifest, then the link's own session stats from link.log")
    a = ap.parse_args()
    if a.only_recursive:
        with pt.PspTransfer.connect(pt.tcp_connector(port=a.port)) as t:
            t0 = time.perf_counter()
            n = len(t.manifest(a.root))
            print(f"recursive alone: {time.perf_counter() - t0:.2f} s, {n} entries", flush=True)
        time.sleep(1.0)
        import tempfile
        with pt.PspTransfer.connect(pt.tcp_connector(port=a.port)) as t, tempfile.TemporaryDirectory() as d:
            for src in ("ms0:/PSP/GAME/PSPURPLINK/link.log",):
                dst = Path(d) / "link.log"
                if t.pull([(src, dst)]).ok and dst.exists():
                    lines = [x for x in dst.read_text(errors="replace").splitlines() if "xfer: session" in x]
                    print(src, *lines[-4:], sep="\n", flush=True)
                    break
        return
    with pt.PspTransfer.connect(pt.tcp_connector(port=a.port)) as t:
        t0 = time.perf_counter()
        rec = t.manifest(a.root)
        t_rec = time.perf_counter() - t0
        print(f"recursive: {t_rec:.2f} s, {len(rec)} entries, {sum(e.is_dir for e in rec.values())} folders", flush=True)
        for w in (a.window, 8):
            t0 = time.perf_counter()
            got, lv = bfs(t, a.root, w)
            t_bfs = time.perf_counter() - t0
            same = {k: (e.size, e.mtime, e.is_dir) for k, e in got.items()} == \
                   {k: (e.size, e.mtime, e.is_dir) for k, e in rec.items()}
            print(f"bfs window {w}: {t_bfs:.2f} s, {len(got)} entries, same as recursive: {same}; "
                  f"levels (folders, s): {lv}", flush=True)
        if a.seq:
            rt = []
            for _ in range(15):
                rt.append(t.ping())   # transport only: a stat costs a FAT lookup (~20 ms) itself
            rtt = sorted(rt)[len(rt) // 2]
            costs = []
            for p, e in rec.items():
                if e.is_dir:
                    t0 = time.perf_counter(); t.manifest(a.root + "/" + p, recursive=False)
                    costs.append((time.perf_counter() - t0 - rtt, p.count("/") + 2))
            by = {}
            for c, d in costs:
                by.setdefault(d, []).append(c)
            print(f"one by one: rtt {rtt*1000:.1f} ms, PSP time sum {sum(c for c, _ in costs):.2f} s; by depth "
                  f"(components: n, sum s): {[(d, len(v), round(sum(v), 2)) for d, v in sorted(by.items())]}", flush=True)


if __name__ == "__main__":
    main()
