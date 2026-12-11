#!/usr/bin/env python3
"""S3: does a FAT folder's time on the PSP change when its entries change? + where the listing time goes.

    PSPURP_APP=<checkout> python research/synccheck/dir_mtime.py [--port 10008] [--steps mtime,cost]

mtime: scratch folder ms0:/S3DIRTEST (removed at the end): create / rewrite in place / rename / delete files and
sub-folders, after each step the folder's time by stat and by the parent's listing (+ the PSP's own clock).
cost: one recursive manifest of ms0:/PSP twice, then deep folders listed 3x each (cold vs warm), stat vs listing."""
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

ROOT = "ms0:/S3DIRTEST"


def dtime(t, path):
    st = t.stat([path]).get(path)
    par, _, name = path.rpartition("/")
    lst = t.manifest(par, recursive=False)
    e = lst.get(name)
    return (st.mtime if st else None), (e.mtime if e else None)


def mtime_test(t):
    t.delete_batch([ROOT], recursive=True) if t.stat([ROOT]).get(ROOT) else None
    t.mkdirs([ROOT, ROOT + "/A", ROOT + "/A/SUB"])
    rows = []

    def rec(step):
        time.sleep(0.2)
        a = dtime(t, ROOT + "/A")
        sub = dtime(t, ROOT + "/A/SUB")
        rows.append({"step": step, "A_stat": a[0], "A_list": a[1], "SUB_stat": sub[0], "SUB_list": sub[1]})
        print(json.dumps(rows[-1]), flush=True)

    def push(name, data, direct=False):
        r = t.push_batch([pt.PushItem(data, f"{ROOT}/A/{name}", mtime=int(time.time()))], compare="none",
                         direct=direct, stream=False if direct else None)
        assert r.ok if hasattr(r, "ok") else True, r

    rec("mkdir")
    for step, fn in [
        ("new file (link push)", lambda: push("F1.BIN", b"x" * 100)),
        ("rewrite same size (direct, in place)", lambda: push("F1.BIN", b"y" * 100, direct=True)),
        ("rewrite bigger (direct, in place)", lambda: push("F1.BIN", b"z" * 70000, direct=True)),
        ("replace (link push: .part + rename)", lambda: push("F1.BIN", b"w" * 200)),
        ("rename F1 -> F2", lambda: t.rename_batch([(f"{ROOT}/A/F1.BIN", f"{ROOT}/A/F2.BIN")])),
        ("new file in SUB", lambda: push("SUB/G.BIN", b"g" * 10)),
        ("mkdir A/NEW", lambda: t.mkdirs([ROOT + "/A/NEW"])),
        ("delete F2", lambda: t.delete_batch([f"{ROOT}/A/F2.BIN"])),
        ("rmdir A/NEW", lambda: t.delete_batch([ROOT + "/A/NEW"], recursive=True)),
    ]:
        time.sleep(4.2)          # FAT times: 2 s steps
        fn()
        rec(step)
    t.delete_batch([ROOT], recursive=True)
    return rows


def cost_test(t):
    out = {}
    for i in range(2):
        t0 = time.perf_counter()
        m = t.manifest("ms0:/PSP")
        out[f"full_{i}"] = round(time.perf_counter() - t0, 2)
        print(f"full manifest #{i}: {out[f'full_{i}']} s, {len(m)} entries, "
              f"{sum(1 for e in m.values() if e.is_dir)} folders", flush=True)
    dirs = sorted((p for p, e in m.items() if e.is_dir), key=lambda p: -p.count("/"))
    deep, shallow = dirs[:20], [p for p in dirs if p.count("/") <= 2][:20]
    rt = []
    for _ in range(20):
        t0 = time.perf_counter()
        t.stat(["ms0:/PSP"])
        rt.append(time.perf_counter() - t0)
    rtt = statistics.median(rt)
    out["rtt_ms"] = round(rtt * 1000, 1)
    for label, group in (("deep", deep), ("shallow", shallow)):
        lst = [[], [], []]
        sts = []
        for p in group:
            for k in range(3):
                t0 = time.perf_counter()
                t.manifest("ms0:/PSP/" + p, recursive=False)
                lst[k].append((time.perf_counter() - t0 - rtt) * 1000)
            t0 = time.perf_counter()
            t.stat(["ms0:/PSP/" + p])
            sts.append((time.perf_counter() - t0 - rtt) * 1000)
        out[label] = {"depth_avg": round(sum(p.count("/") + 1 for p in group) / len(group), 1),
                      "list_ms_median_1st_2nd_3rd": [round(statistics.median(x), 1) for x in lst],
                      "stat_after_ms_median": round(statistics.median(sts), 1)}
        print(label, json.dumps(out[label]), flush=True)
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=10008)
    ap.add_argument("--steps", default="mtime,cost")
    a = ap.parse_args()
    with pt.PspTransfer.connect(pt.tcp_connector(port=a.port)) as t:
        print("hello", t.hello.version, flush=True)
        for s in a.steps.split(","):
            res = mtime_test(t) if s == "mtime" else cost_test(t)
            print("RESULT", s, json.dumps(res), flush=True)


if __name__ == "__main__":
    main()
