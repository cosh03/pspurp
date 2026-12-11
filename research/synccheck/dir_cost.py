#!/usr/bin/env python3
"""S3: what makes a PSP folder listing cost ~20 ms (depth? path length? long names? entry count?).
Scratch folders under ms0:/S3DIRTEST (removed at the end); each listed 5x non-recursive, minus the ping round trip (transport only).

    PSPURP_APP=<checkout> python research/synccheck/dir_cost.py [--port 10008]"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, os.environ.get("PSPURP_APP") or str(Path(__file__).resolve().parents[2]))
from pspurp.core import psplink_transfer as pt  # noqa: E402

R = "ms0:/S3DIRTEST"
L = "LongFolderName_abcdefghijklmnopqrstuvwxyz_0123456789"
CASES = {
    "depth2 short, 5 short files": (f"{R}/S", [f"F{i}.BIN" for i in range(5)]),
    "depth11 short path, 5 short files": (f"{R}/a/b/c/d/e/f/g/h/i/j", [f"F{i}.BIN" for i in range(5)]),
    "depth4 long path (~180 ch), 5 short files": (f"{R}/{L}/{L}/{L}", [f"F{i}.BIN" for i in range(5)]),
    "depth2 short, 5 long-name files": (f"{R}/LN", [f"a long file name number {i}.png" for i in range(5)]),
    "depth2 short, 0 files": (f"{R}/E", []),
    "depth2 short, 60 short files": (f"{R}/M", [f"F{i}.BIN" for i in range(60)]),
}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=10008)
    ap.add_argument("--real", default="", help="comma list of real ms0:/ folders to time too")
    a = ap.parse_args()
    with pt.PspTransfer.connect(pt.tcp_connector(port=a.port)) as t:
        if t.stat([R]).get(R):
            t.delete_batch([R], recursive=True)
        for d, files in CASES.values():
            t.mkdirs([d])
            if files:
                r = t.push_batch([pt.PushItem(b"x", f"{d}/{f}", mtime=1700000000) for f in files], compare="none")
                assert r.ok, r.errors
        rt = []
        for _ in range(15):
            rt.append(t.ping())   # transport only: a stat costs a FAT lookup (~20 ms) itself
        rtt = statistics.median(rt)
        out = {"rtt_ms": round(rtt * 1000, 1)}
        cases = {k: v[0] for k, v in CASES.items()}
        cases.update({f"real {p}": p for p in a.real.split(",") if p})
        for k, d in cases.items():
            ls, ss = [], []
            for _ in range(5):
                t0 = time.perf_counter(); n = len(t.manifest(d, recursive=False)); ls.append(time.perf_counter() - t0 - rtt)
                t0 = time.perf_counter(); t.stat([d]); ss.append(time.perf_counter() - t0 - rtt)
            out[k] = {"entries": n, "list_ms": round(statistics.median(ls) * 1000, 1),
                      "stat_ms": round(statistics.median(ss) * 1000, 1)}
            print(k, json.dumps(out[k]), flush=True)
        for _ in range(3):
            t0 = time.perf_counter(); n = len(t.manifest(R)); dt = time.perf_counter() - t0 - rtt
        out["recursive S3DIRTEST"] = {"entries": n, "ms": round(dt * 1000, 1)}
        print("recursive", out["recursive S3DIRTEST"], flush=True)
        t.delete_batch([R], recursive=True)
        print("RESULT", json.dumps(out), flush=True)


if __name__ == "__main__":
    main()
