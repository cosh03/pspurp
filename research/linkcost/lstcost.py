#!/usr/bin/env python3
"""Where a streamed listing's overhead goes, with the link as it is (no PSP build needed): recursive MANIFEST of
  F: 300 empty folders (many Dopen, few bytes = few answer flushes)
  S / L: 400 files with short / long (~150 char) names in one folder (one Dopen, 3x more answer bytes for L)
vs the same folders listed one at a time. Per-folder overhead -> F slow; per-flush (answer bytes) -> L >> S.
Run under tools/psp/lockrun; writes only ms0:/PSP/PSPURP/lstcost (deleted at the end).
  PSPURP_APP=<tree> python lstcost.py [--port N] [--tag T]"""
from __future__ import annotations
import argparse, json, os, statistics, sys, time
from pathlib import Path
sys.path.insert(0, os.environ.get("PSPURP_APP", str(Path(__file__).resolve().parents[2])))
from pspurp.core import psplink_transfer as pt  # noqa: E402

BASE = "ms0:/PSP/PSPURP/lstcost"


def tm(fn, n=3):
    ts = []
    for _ in range(n):
        t0 = time.monotonic()
        out = fn()
        ts.append((time.monotonic() - t0) * 1000)
    return round(statistics.median(ts), 1), out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=pt.TUNNEL_PORT)
    ap.add_argument("--tag", default="")
    ap.add_argument("--folders", type=int, default=300)
    ap.add_argument("--files", type=int, default=400)
    a = ap.parse_args()
    rows: dict = {}
    t = pt.PspTransfer.connect(pt.tcp_connector(port=a.port))
    try:
        print(f"hello v{t.hello.version} launcher={t.hello.in_launcher}", flush=True)
        t0 = time.monotonic()
        t.mkdirs([f"{BASE}/F/d{i:03d}" for i in range(a.folders)])
        long = "x" * 140
        t.push_batch([pt.PushItem(b"s", f"{BASE}/S/f{i:03d}") for i in range(a.files)]
                     + [pt.PushItem(b"l", f"{BASE}/L/{long}{i:03d}") for i in range(a.files)], compare="none")
        rows["setup_s"] = round(time.monotonic() - t0, 1)
        rows["ping_ms"], _ = tm(t.ping, 5)
        for k in ("F", "S", "L"):
            ms, m = tm(lambda: t.manifest(f"{BASE}/{k}", recursive=True))
            rows[f"{k}_recursive_ms"] = ms
            rows[f"{k}_entries"] = len(m)
        # F's folders one at a time (wait for each): sum of (wall - ping)
        tot = 0.0
        for i in range(a.folders):
            ms, _ = tm(lambda: t.manifest(f"{BASE}/F/d{i:03d}", recursive=False), 1)
            tot += ms - rows["ping_ms"]
        rows["F_one_by_one_psp_ms"] = round(tot, 1)
        rows["F_per_folder_streamed_ms"] = round(rows["F_recursive_ms"] / a.folders, 2)
        rows["F_per_folder_alone_ms"] = round(tot / a.folders, 2)
        print(json.dumps(rows, indent=1), flush=True)
    finally:
        try:
            t.delete_batch([BASE], recursive=True)
        except Exception as e:  # noqa: BLE001
            print("cleanup:", e)
        t.close()
    rows.update(tag=a.tag, when=time.strftime("%F %T"))
    if a.port != 0:
        with Path(__file__).with_name("lstcost-runs.jsonl").open("a") as f:
            f.write(json.dumps(rows) + "\n")


if __name__ == "__main__":
    main()
