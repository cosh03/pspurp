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


def setup(fs, n, rnd):
    fs.push_batch([cardfs.PushItem(f"{F}/{'data/' if i % 3 else ''}f{i:04d}.dat", rnd.randbytes(rnd.randint(2048, 30000)))
                   for i in range(n)])


def remove(fs, tmp: Path, trash: bool) -> float:
    sh = shm.ShadowCard(tmp)
    sh.verify(fs, [F], full=False)
    before = sh.walk()
    shutil.rmtree(sh.path(F))
    ops = sh.diff(before, sh.walk(), shm._Recorder(sh))
    old = shm.TRASH_MIN_FILES
    shm.TRASH_MIN_FILES = old if trash else 10 ** 9
    try:
        t0 = time.monotonic()
        res = sh.replay(fs, ops)
        dt = time.monotonic() - t0
    finally:
        shm.TRASH_MIN_FILES = old
    assert not res.failed, res.failed
    sh.commit(ops, res)
    return dt, sh


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=pt.TUNNEL_PORT)
    ap.add_argument("--n", type=int, default=300)
    ap.add_argument("--tag", default="")
    a = ap.parse_args()
    rows: dict = {"n": a.n}
    rnd = random.Random(5)
    t = pt.PspTransfer.connect(pt.tcp_connector(port=a.port))
    tmp = Path(tempfile.mkdtemp())
    try:
        fs = cardfs.link_cardfs(t)
        print(f"hello v{t.hello.version}", flush=True)
        for arm in ("classic", "trash"):
            t0 = time.monotonic()
            setup(fs, a.n, rnd)
            rows[f"{arm}_setup_s"] = round(time.monotonic() - t0, 1)
            dt, sh = remove(fs, tmp / arm, arm == "trash")
            rows[f"{arm}_remove_s"] = round(dt, 2)
            print(f"{arm}: remove {dt:.2f} s (sync-visible)", flush=True)
            if arm == "trash":
                rows["trash"] = dict(sh.meta.get("trash") or {})
                t0 = time.monotonic()
                steps = 0
                while not sh.reclaim(fs):
                    steps += 1
                rows["reclaim_s"], rows["reclaim_steps"] = round(time.monotonic() - t0, 1), steps + 1
                print(f"background reclaim {rows['reclaim_s']} s in {steps + 1} steps", flush=True)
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
