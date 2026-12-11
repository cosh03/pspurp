#!/usr/bin/env python3
"""PSP-side cost of deletes (link T_DELETE result ms): remove of an existing file in a 200-file folder vs a missing name
(= the .part probe every delete does) vs stat, and recursive delete per file. Run under tools/psp/lockrun; writes only
ms0:/PSP/PSPURP/delcost (deleted at the end).  PSPURP_APP=<tree> python delcost.py [--port N] [--n 200] [--tag T]"""
from __future__ import annotations
import argparse, json, os, statistics, sys, time
from pathlib import Path
sys.path.insert(0, os.environ.get("PSPURP_APP", str(Path(__file__).resolve().parents[2])))
from pspurp.core import psplink_transfer as pt  # noqa: E402

BASE = "ms0:/PSP/PSPURP/delcost"


def one(t, typ, path, flags=0):
    """one command, sequential: (status, PSP-side ms, PC wall ms)"""
    t0 = time.monotonic()
    seq = t._next()
    t._w.send(typ, seq, path.encode(), flags)
    st, _c, _n, ms, _p = t._wait_result(seq, 60)
    return st, ms, (time.monotonic() - t0) * 1000


def summ(rows, name, vals):
    psp = [v[1] for v in vals]
    rows[name] = {"n": len(vals), "psp_med": statistics.median(psp), "psp_mean": round(statistics.mean(psp), 1),
                  "wall_med": round(statistics.median(v[2] for v in vals), 1), "fails": sum(1 for v in vals if v[0])}
    print(f"{name:34} {rows[name]}", flush=True)


def semantics(t) -> dict:
    """Delete results the link's folder listing cache must not change: each row is checked in a folder listed by the
    previous deletes (2nd+ delete in a row). Returns {case: ok?}."""
    S = f"{BASE}/sem"
    t.mkdirs([S, f"{S}/sub"])
    t.push_batch([pt.PushItem(b"y" * 10, f"{S}/{n}") for n in ("a.dat", "B.dat", "c.dat.part", "d.dat", "e.dat")],
                 compare="none")
    out = {}
    st = lambda p: t.stat([p]).get(p)  # noqa: E731
    one(t, pt.T_DELETE, f"{S}/a.dat")                              # 1st delete: lists nothing yet
    out["file"] = one(t, pt.T_DELETE, f"{S}/d.dat")[0] == 0 and st(f"{S}/d.dat") is None
    out["case-folded"] = one(t, pt.T_DELETE, f"{S}/b.DAT")[0] == 0 and st(f"{S}/B.dat") is None
    out["missing"] = one(t, pt.T_DELETE, f"{S}/zz.dat")[0] != 0
    out["only .part"] = one(t, pt.T_DELETE, f"{S}/c.dat")[0] == 0 and st(f"{S}/c.dat.part") is None
    out["folder"] = one(t, pt.T_DELETE, f"{S}/sub")[0] == 0 and st(f"{S}/sub") is None
    t.push_batch([pt.PushItem(b"z", f"{S}/new.dat")], compare="none")  # a PUT: the listing must be forgotten
    one(t, pt.T_DELETE, f"{S}/e.dat")
    out["after put"] = one(t, pt.T_DELETE, f"{S}/new.dat")[0] == 0 and st(f"{S}/new.dat") is None
    print("semantics", out, flush=True)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=pt.TUNNEL_PORT)
    ap.add_argument("--n", type=int, default=200)
    ap.add_argument("--tag", default="")
    a = ap.parse_args()
    rows: dict = {"n_files": a.n}
    t = pt.PspTransfer.connect(pt.tcp_connector(port=a.port))
    try:
        print(f"hello v{t.hello.version} launcher={t.hello.in_launcher} free={t.hello.card_free}")
        t.mkdirs([BASE])
        t0 = time.monotonic()
        t.push_batch([pt.PushItem(b"x" * 100, f"{BASE}/f{i:04d}.dat") for i in range(a.n)], compare="none")
        rows["create_s"] = round(time.monotonic() - t0, 2)
        summ(rows, "delete missing (probe)", [one(t, pt.T_DELETE, f"{BASE}/nope{i}.dat.part") for i in range(20)])
        summ(rows, "delete existing (remove+probe)", [one(t, pt.T_DELETE, f"{BASE}/f{i:04d}.dat") for i in range(0, a.n // 2)])
        t0 = time.monotonic()
        t.delete_batch([f"{BASE}/f{i:04d}.dat" for i in range(a.n // 2, a.n * 3 // 4)])
        rows["delete pipelined ms/file"] = round((time.monotonic() - t0) * 1000 / (a.n // 4), 1)
        print("delete pipelined ms/file", rows["delete pipelined ms/file"])
        rows["semantics"] = semantics(t)
        st, ms, wall = one(t, pt.T_DELETE, BASE, pt.DF_RECURSIVE)
        rows["rm_tree ms/file"] = round(ms / (a.n - a.n * 3 // 4), 1)
        print("rm_tree ms/file", rows["rm_tree ms/file"], "status", hex(st))
    finally:
        try:
            t.delete_batch([BASE], recursive=True)
        except Exception as e:  # noqa: BLE001
            print("cleanup:", e)
        t.close()
    rows.update(tag=a.tag, when=time.strftime("%F %T"))
    with Path(__file__).with_name("delcost-runs.jsonl").open("a") as f:
        f.write(json.dumps(rows) + "\n")


if __name__ == "__main__":
    main()
