#!/usr/bin/env python3
"""Is a folder rename O(1) on the PSP (FAT)? Rename (same parent) of a 1-file folder vs a 300-file / 3-subfolder one,
then the recursive delete of the renamed folder (what a background reclaim would cost). Run under tools/psp/lockrun;
writes only ms0:/PSP/PSPURP/trashcost (deleted at the end).  PSPURP_APP=<tree> python trashcost.py [--n 300]"""
from __future__ import annotations
import argparse, json, os, sys, time
from pathlib import Path
sys.path.insert(0, os.environ.get("PSPURP_APP", str(Path(__file__).resolve().parents[2])))
from pspurp.core import psplink_transfer as pt  # noqa: E402

BASE = "ms0:/PSP/PSPURP/trashcost"


def ms(fn):
    t0 = time.monotonic()
    out = fn()
    return round((time.monotonic() - t0) * 1000, 1), out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=pt.TUNNEL_PORT)
    ap.add_argument("--n", type=int, default=300)
    ap.add_argument("--tag", default="")
    a = ap.parse_args()
    rows: dict = {"n": a.n}
    t = pt.PspTransfer.connect(pt.tcp_connector(port=a.port))
    try:
        print(f"hello v{t.hello.version}", flush=True)
        t.push_batch([pt.PushItem(b"1", f"{BASE}/small/a.dat")]
                     + [pt.PushItem(os.urandom(2048 + 37 * i), f"{BASE}/big/s{i % 3}/f{i:04d}.dat") for i in range(a.n)],
                     compare="none")
        rows["ping_ms"], _ = ms(t.ping)
        for k in ("small", "big"):
            rows[f"rename_{k}_ms"], r = ms(lambda: t.rename_batch([(f"{BASE}/{k}", f"{BASE}/{k}.pspurp-trash-1")]))
            ok = r[0].status == "ok" and t.stat([f"{BASE}/{k}.pspurp-trash-1"]).get(f"{BASE}/{k}.pspurp-trash-1") is not None
            rows[f"rename_{k}_ok"] = ok
        rows["rmtree_big_ms"], _ = ms(lambda: t.delete_batch([f"{BASE}/big.pspurp-trash-1"], recursive=True))
        rows["rmtree_big_ms_per_file"] = round(rows["rmtree_big_ms"] / a.n, 1)
        print(json.dumps(rows, indent=1), flush=True)
    finally:
        try:
            t.delete_batch([BASE], recursive=True)
        except Exception as e:  # noqa: BLE001
            print("cleanup:", e)
        t.close()
    rows.update(tag=a.tag, when=time.strftime("%F %T"))
    if a.port:
        with Path(__file__).with_name("trashcost-runs.jsonl").open("a") as f:
            f.write(json.dumps(rows) + "\n")


if __name__ == "__main__":
    main()
