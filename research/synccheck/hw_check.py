#!/usr/bin/env python3
"""S3 card checks on the real PSP (read-only: listings, stats, pulls into a COPY of the app's shadow).

    PSPURP_APP=<checkout> python research/synccheck/hw_check.py <shadow dir> <work dir> [--port 10008] [--steps ...]

Steps (default all): full full game:<card folder> pending. The shadow is copied to <work>/shadow first (the app's
own is never touched); the PSP zone comes from its shadow.json (psp_zone_s), as the app does."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from pathlib import Path

sys.path.insert(0, os.environ.get("PSPURP_APP") or str(Path(__file__).resolve().parents[2]))
from pspurp.core import cardfs, psplink_transfer as pt, shadow as shm  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("src")
    ap.add_argument("work")
    ap.add_argument("--port", type=int, default=10008)
    ap.add_argument("--steps", default="full,full,pending")
    ap.add_argument("--tag", default="")
    a = ap.parse_args()
    work = Path(a.work)
    dst = work / "shadow"
    if not dst.exists():
        shutil.copytree(a.src, dst, symlinks=True)
    meta = json.loads((dst / "shadow.json").read_text())
    sh = shm.ShadowCard(dst)
    rows = []
    with pt.PspTransfer.connect(pt.tcp_connector(port=a.port)) as t:
        fs = cardfs.link_cardfs(t)
        fs.set_psp_zone(int(meta.get("psp_zone_s") or 0))
        pulls = [0]
        real_pull = fs.pull

        def counting(rels, dest):
            rels = list(rels)
            pulls[0] += len(rels)
            return real_pull(rels, dest)
        fs.pull = counting
        for step in a.steps.split(","):
            pulls[0] = 0
            t0 = time.perf_counter()
            if step == "full":
                out = sh.verify(fs)
            elif step.startswith("game:"):
                out = sh.verify(fs, [step[5:]], full=False)
            elif step == "pending":
                sh.meta["pending_check"] = True
                out = sh.check_pending(fs)
            elif step == "refresh":
                out = sh.refresh_real(fs)
            else:
                raise SystemExit(f"unknown step {step}")
            dt = time.perf_counter() - t0
            rows.append({"step": step, "s": round(dt, 3), "pulled": pulls[0], "out": out if isinstance(out, dict) else out,
                         "entries": len(sh.entries), "tag": a.tag})
            print(json.dumps(rows[-1]), flush=True)


if __name__ == "__main__":
    main()
