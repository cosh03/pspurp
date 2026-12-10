#!/usr/bin/env python3
"""Link sync cost model: the app's replay path (ShadowCard.replay -> LinkCardFS -> psplink_transfer) against
psplink_fake.CostedFakePsp (per-command memory stick time + USB round trip from HW step tests). Prints modelled
seconds, PSP commands and PC waits per scenario. Not HW numbers: use the CRITIC's linkbench for those.
  python research/linkcost/linkcost.py [--rtt 0.021] [--scale 0.25] [scenario...]"""
from __future__ import annotations
import argparse, hashlib, json, os, sys, tempfile, time
from collections import Counter
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from pspurp.core import cardfs, psplink_transfer as pt, shadow as shm  # noqa: E402
from pspurp.core.psplink_fake import CostedFakePsp  # noqa: E402

G = "PSP/GAME/PSPURP/games"


class SF:
    def __init__(self, src: Path):
        self.src, self.size = src, src.stat().st_size
        self.sha = hashlib.sha256(src.read_bytes()).hexdigest()


def make_game(card: Path, name: str, n: int, size: int = 4096) -> None:
    d = card / G / name
    d.mkdir(parents=True, exist_ok=True)
    for i in range(n):
        (d / f"f{i:04}.dat").write_bytes(os.urandom(size))
    (d / "pspurp.json").write_text(json.dumps({"id": name, "system": "rpgmaker", "build_hash": "b0",
                                               "files": {f"f{i:04}.dat": [size, "h"] for i in range(n)}}))
    for f in d.iterdir():
        os.utime(f, (1.6e9, 1.6e9))          # written long ago (a same-size file within 2 s counts as unchanged)


def run(name, setup, change, rtt, scale):
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        card, src = tmp / "card", tmp / "src"
        card.mkdir(); src.mkdir()
        setup(card)
        fake = CostedFakePsp(card, rtt=rtt, scale=scale)
        with pt.PspTransfer.connect(fake.connector) as t:
            fs = cardfs.link_cardfs(t)
            sh = shm.ShadowCard(tmp / "shadow")
            sh.verify(fs)
            fake.model_ms.clear(); fake.log.clear()
            before = sh.walk()
            rec = shm._Recorder(sh)
            change(sh, rec, src)
            ops = sh.diff(before, sh.walk(), rec)
            t0 = time.monotonic()
            res = sh.replay(fs, ops)
            wall = time.monotonic() - t0
        cmds = Counter(pt_name(c) for c, _ in fake.log)
        psp = sum(fake.model_ms.values()) / 1000
        print(f"{name:28} model {wall / scale if scale else wall:6.2f} s (PSP work {psp:5.2f} s)  "
              f"written {len(res.written)} failed {len(res.failed)}  cmds {dict(cmds)}", flush=True)
        return wall / scale if scale else wall


def pt_name(t):
    return {v: k[2:].lower() for k, v in vars(pt).items() if k.startswith("T_") and isinstance(v, int)}.get(t, t)


def push(sh, rec, src, rel, data: bytes):
    f = src / rel.replace("/", "_")
    f.write_bytes(data)
    rec.copy(SF(f), sh.path(rel), None, None)


def touch_manifest(sh, name):
    p = sh.path(f"{G}/{name}/pspurp.json")
    m = json.loads(p.read_text())
    m["build_hash"] = f"b{time.time()}"
    p.write_text(json.dumps(m))


def sc_one(sh, rec, src):
    push(sh, rec, src, f"{G}/g1/f0007.dat", os.urandom(4096)); touch_manifest(sh, "g1")


def sc_six(sh, rec, src):
    for g in ("g1", "g2", "g3"):
        for i in (3, 9):
            push(sh, rec, src, f"{G}/{g}/f{i:04}.dat", os.urandom(4096))
        touch_manifest(sh, g)


def sc_new1000(sh, rec, src):
    for i in range(1000):
        push(sh, rec, src, f"{G}/new/d{i // 100}/f{i:04}.dat", os.urandom(512 + (i * 37) % 30000))
    p = sh.path(f"{G}/new/pspurp.json"); p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"id": "new"}))


def sc_upd100(sh, rec, src):
    for i in range(100):
        push(sh, rec, src, f"{G}/g1/f{i:04}.dat", os.urandom(4096))
    touch_manifest(sh, "g1")


def sc_big(mb):
    def f(sh, rec, src):
        push(sh, rec, src, f"{G}/g1/big{mb}.bin", os.urandom(mb * 1_000_000)); touch_manifest(sh, "g1")
    return f


def three(card):
    for g in ("g1", "g2", "g3"):
        make_game(card, g, 300)


SCEN = {"one": (three, sc_one), "six": (three, sc_six), "upd100": (three, sc_upd100), "new1000": (three, sc_new1000),
        "big50": (three, sc_big(50))}

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--rtt", type=float, default=0.021)
    ap.add_argument("--scale", type=float, default=0.25)
    ap.add_argument("names", nargs="*")
    a = ap.parse_args()
    for n in a.names or list(SCEN):
        run(n, *SCEN[n], a.rtt, a.scale)
