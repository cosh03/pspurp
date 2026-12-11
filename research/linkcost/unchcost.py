#!/usr/bin/env python3
"""Timeline of an unchanged re-push on the real link: N small files in N/100 folders pushed once (LinkCardFS, as
linkbench), then pushed again unchanged twice with every send / receive timestamped: shows where the 1.6 s go.
Run under tools/psp/lockrun; writes only ms0:/PSP/PSPURP/unchcost (deleted at the end).
  PSPURP_APP=<tree> python unchcost.py [--port N] [--n 300] [--tag T]"""
from __future__ import annotations
import argparse, json, os, random, sys, tempfile, time
from collections import Counter
from pathlib import Path
sys.path.insert(0, os.environ.get("PSPURP_APP", str(Path(__file__).resolve().parents[2])))
from pspurp.core import cardfs, psplink_transfer as pt  # noqa: E402
from pspurp.core.cardfs import PushItem  # noqa: E402

BASE = "PSP/PSPURP/unchcost"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=pt.TUNNEL_PORT)
    ap.add_argument("--n", type=int, default=300)
    ap.add_argument("--tag", default="")
    ap.add_argument("--fake", default="", help=argparse.SUPPRESS)
    a = ap.parse_args()
    tmp = Path(tempfile.mkdtemp())
    r = random.Random(42)
    its = []
    for i in range(a.n):
        p = tmp / f"d{i // 100:02}/f{i:04}.dat"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(r.randbytes(int(2 ** r.uniform(9, 16))))
        its.append(PushItem(f"{BASE}/d{i // 100:02}/f{i:04}.dat", p))
    for it in its:
        it.size, it.sha = it.resolved().size, it.resolved().sha
    conn = pt.tcp_connector(port=a.port) if not a.fake else __import__("pspurp.core.psplink_fake", fromlist=["x"]).CostedFakePsp(Path(a.fake), scale=1).connector
    t = pt.PspTransfer.connect(conn)
    names = {getattr(pt, k): k for k in dir(pt) if k[:2] in ("T_", "R_")}
    ev: list = []
    os_, or_ = t._w.send, t._w.recv

    def send(typ, s, pl=b"", flags=0, *x, **k):
        ev.append((time.monotonic(), ">", names.get(typ, typ), s))
        return os_(typ, s, pl, flags, *x, **k)

    def recv(*x, **k):
        t0 = time.monotonic()
        out = or_(*x, **k)
        ev.append((time.monotonic(), "<", names.get(out[0], out[0]), out[2], round((time.monotonic() - t0) * 1000, 1)))
        return out
    t._w.send, t._w.recv = send, recv
    fs = cardfs.link_cardfs(t)
    rows: dict = {"n": a.n}
    try:
        fs.mkdirs([BASE])
        t0 = time.monotonic()
        fs.push_batch(its)
        rows["new_s"] = round(time.monotonic() - t0, 2)
        for k in range(2):
            ev.clear()
            t0 = time.monotonic()
            res = fs.push_batch(its)
            rows[f"unchanged{k}_s"] = round(time.monotonic() - t0, 3)
            rows[f"unchanged{k}_failed"] = len(res.failed)
            sends = Counter(e[2] for e in ev if e[1] == ">")
            recvs = Counter(e[2] for e in ev if e[1] == "<")
            rows[f"unchanged{k}_cmds"] = dict(sends)
            rows[f"unchanged{k}_answers"] = dict(recvs)
            # timeline: first/last event per command seq, big gaps
            tl, prev = [], t0
            for e in ev:
                gap = (e[0] - prev) * 1000
                if gap > 15 or e[1] == ">":
                    tl.append(f"+{(e[0] - t0) * 1000:7.1f} gap {gap:6.1f} {e[1]} {e[2]} {e[3]}" + (f" wait {e[4]}" if len(e) > 4 else ""))
                prev = e[0]
            tl.append(f"+{(time.monotonic() - t0) * 1000:7.1f} end (after last answer {(time.monotonic() - prev) * 1000:.1f} ms)")
            rows[f"unchanged{k}_timeline"] = tl[:80]
            print(f"unchanged {k}: {rows[f'unchanged{k}_s']} s cmds {dict(sends)}\n  " + "\n  ".join(tl[:60]), flush=True)
    finally:
        try:
            t.delete_batch(["ms0:/" + BASE], recursive=True)
        except Exception as e:  # noqa: BLE001
            print("cleanup:", e)
        t.close()
    rows.update(tag=a.tag, when=time.strftime("%F %T"))
    if not a.fake:
        with Path(__file__).with_name("unchcost-runs.jsonl").open("a") as f:
            f.write(json.dumps(rows) + "\n")


if __name__ == "__main__":
    main()
