#!/usr/bin/env python3
"""Per-command cost of the real PSP link (run under tools/psp/lockrun; writes only ms0:/PSP/PSPURP/linkcost, deleted
at the end). Calibrates psplink_fake.CMD_MS and shows the fixed cost of one push through the app's CardFS.
  PSPURP_APP=<tree> python hwcost.py [--port 10008] [--game ms0:/PSP/GAME/PSPURP/games/<id>]  -> one JSON line + table"""
from __future__ import annotations
import argparse, json, os, sys, time
from pathlib import Path
sys.path.insert(0, os.environ.get("PSPURP_APP", str(Path(__file__).resolve().parents[2])))
from pspurp.core import cardfs, psplink_transfer as pt  # noqa: E402
from pspurp.core.cardfs import PushItem  # noqa: E402

BASE = "ms0:/PSP/PSPURP/linkcost"


def tm(rows, name, fn, n=1):
    ts = []
    out = None
    for _ in range(n):
        t0 = time.monotonic()
        out = fn()
        ts.append(time.monotonic() - t0)
    ts.sort()
    rows[name] = round(ts[len(ts) // 2] * 1000, 1)
    print(f"{name:40} {rows[name]:8.1f} ms" + (f" (median of {n})" if n > 1 else ""), flush=True)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=pt.TUNNEL_PORT)
    ap.add_argument("--game", default="")
    ap.add_argument("--tag", default="")
    a = ap.parse_args()
    rows: dict = {}
    t = pt.PspTransfer.connect(pt.tcp_connector(port=a.port))
    try:
        print(f"hello v{t.hello.version} launcher={t.hello.in_launcher} free={t.hello.card_free}")
        tm(rows, "ping", t.ping, 5)
        tm(rows, "statfs", t.statfs, 3)
        games = tm(rows, "manifest games/ (1 level)", lambda: t.manifest("ms0:/PSP/GAME/PSPURP/games", recursive=False))
        game = a.game
        if not game:      # the game folder with the most top-level entries among the first 15
            best = (-1, "")
            for name in [k for k, e in games.items() if e.is_dir][:15]:
                g = f"ms0:/PSP/GAME/PSPURP/games/{name}"
                best = max(best, (len(t.manifest(g, recursive=False)), g))
            game = best[1]
        if game:
            m = tm(rows, "manifest big game folder (1 level)", lambda: t.manifest(game, recursive=False), 3)
            rows["big_folder_entries"] = len(m)
            some = sorted(k for k, e in m.items() if not e.is_dir)[:4] or ["pspurp.json"]
            tm(rows, "stat 1 path in big folder", lambda: t.stat([f"{game}/{some[0]}"]), 3)
            tm(rows, "stat 4 paths in big folder", lambda: t.stat([f"{game}/{s}" for s in some]), 3)
            tm(rows, "stat 1 missing path in big folder", lambda: t.stat([f"{game}/nope.none"]), 3)
        t.mkdirs([BASE])
        tm(rows, "stat 1 path in small folder", lambda: t.stat([f"{BASE}/x.bin"]), 3)
        data = os.urandom(4096)
        k = [0]

        def new(stream):
            k[0] += 1
            return t.push_batch([pt.PushItem(data, f"{BASE}/n{k[0]}.bin")], compare="mtime", stream=stream)
        tm(rows, "push 1 new 4 KB, journaled (v4)", lambda: new(None), 3)
        tm(rows, "push 1 new 4 KB, .part (v3 path)", lambda: new(False), 3)
        tm(rows, "push 1 replace 4 KB, journaled", lambda: t.push_batch(
            [pt.PushItem(os.urandom(4096), f"{BASE}/n1.bin")], compare="none"), 3)
        tm(rows, "push 20 new 4 KB, journaled", lambda: t.push_batch(
            [pt.PushItem(os.urandom(4096), f"{BASE}/b{i}.bin") for i in range(20)], compare="none"))
        tm(rows, "push 20 replace 4 KB, journaled", lambda: t.push_batch(
            [pt.PushItem(os.urandom(4096), f"{BASE}/b{i}.bin") for i in range(20)], compare="none"))
        tm(rows, "delete 20 files", lambda: t.delete_batch([f"{BASE}/b{i}.bin" for i in range(20)]))
        fs = cardfs.link_cardfs(t)
        seq = iter(range(100))
        rel = BASE.split(":/", 1)[1]
        tm(rows, "app CardFS.push_batch 1 file", lambda: fs.push_batch([PushItem(f"{rel}/app{next(seq)}.bin", os.urandom(4096))]), 3)
        big = os.urandom(20 << 20)
        tm(rows, "push 1 new 20 MB", lambda: t.push_batch([pt.PushItem(big, f"{BASE}/big.bin")], compare="none"))
        rows["MB_s_20MB"] = round(20 * 1.048576 / (rows["push 1 new 20 MB"] / 1000), 2)
        print(f"20 MB: {rows['MB_s_20MB']} MB/s")
    finally:
        try:
            t.delete_batch([BASE], recursive=True)
        except Exception as e:  # noqa: BLE001
            print("cleanup failed:", e)
        t.close()
    rows.update(tag=a.tag, app=os.environ.get("PSPURP_APP", ""), when=time.strftime("%F %T"))
    out = Path(__file__).with_name("hwcost-runs.jsonl")
    with out.open("a") as f:
        f.write(json.dumps(rows) + "\n")
    print("->", out)


if __name__ == "__main__":
    main()
