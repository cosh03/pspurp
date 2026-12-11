#!/usr/bin/env python3
"""S3 card-check bench: a fake PSP card built from a real shadow's index (sizes, times, real small files), then the
checks the app runs, timed: full check on a fresh shadow, full check with nothing changed / 1 file changed, a game
folder re-read after a play session, connect-time refresh + pending check. Pulled-file counts per step.

    python research/synccheck/bench_check.py <shadow dir (shadow.json + card/)> <work dir> [--costed] [--prof step]

--costed: CostedFakePsp (modelled PSP time per command + 21 ms USB round trip), else plain FakePsp (PC side only)."""
from __future__ import annotations

import argparse
import cProfile
import json
import os
import pstats
import shutil
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from pspurp.core import cardfs, psplink_transfer as pt, shadow as shm  # noqa: E402
from pspurp.core.psplink_fake import CostedFakePsp, FakePsp  # noqa: E402
from pspurp.core.link_state import JournalEntry  # noqa: E402


def build_card(src: Path, card: Path) -> dict:
    meta = json.loads((src / "shadow.json").read_text())
    ents = meta["entries"]
    if (card.parent / ".built").exists():
        return ents
    shutil.rmtree(card, ignore_errors=True)
    for rel, (size, mt, _sha, real) in ents.items():
        p = card / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        s = src / "card" / rel
        if real and s.is_file():
            shutil.copyfile(s, p)
        else:
            with open(p, "wb") as f:
                f.truncate(size)
        t = int(mt) & ~1
        os.utime(p, (t, t))
    (card.parent / ".built").write_text("1")
    return ents


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("src")
    ap.add_argument("work")
    ap.add_argument("--costed", action="store_true")
    ap.add_argument("--prof", default="")
    a = ap.parse_args()
    work = Path(a.work)
    card = work / "card"
    t0 = time.perf_counter()
    ents = build_card(Path(a.src), card)
    print(f"card: {len(ents)} entries, built in {time.perf_counter() - t0:.1f}s", flush=True)
    fake = CostedFakePsp(card) if a.costed else FakePsp(card)
    shadow_dir = work / "shadow"
    shutil.rmtree(shadow_dir, ignore_errors=True)
    folders: dict = {}
    for rel in ents:
        parts = rel.split("/")
        if len(parts) > 4 and parts[2] == "PSPURP" and parts[3] == "games":
            folders["/".join(parts[:5])] = folders.get("/".join(parts[:5]), 0) + 1
    game = max(folders, key=folders.get)
    rows = []
    with pt.PspTransfer.connect(fake.connector) as t:
        fs = cardfs.link_cardfs(t)
        pulls = [0]
        real_pull = fs.pull

        def counting(rels, dest):
            rels = list(rels)
            pulls[0] += len(rels)
            return real_pull(rels, dest)
        fs.pull = counting
        sh = shm.ShadowCard(shadow_dir)

        def step(name, fn):
            pulls[0] = 0
            m0 = sum(getattr(fake, "model_ms", {}).values()) if a.costed else 0
            prof = cProfile.Profile() if a.prof == name else None
            t1 = time.perf_counter()
            if prof:
                prof.enable()
            out = fn()
            if prof:
                prof.disable()
            dt = time.perf_counter() - t1
            psp = (sum(fake.model_ms.values()) - m0) / 1000 if a.costed else 0
            rows.append((name, dt, psp, pulls[0]))
            print(f"{name:28s} {dt:7.2f}s  psp-model {psp:6.2f}s  pulled {pulls[0]}  {out if isinstance(out, dict) else ''}", flush=True)
            if prof:
                pstats.Stats(prof).sort_stats("cumulative").print_stats(25)
        step("full-fresh", lambda: sh.verify(fs))
        step("full-nochange", lambda: sh.verify(fs))
        save = next((r for r in ents if r.startswith(game + "/") and ents[r][3] and ents[r][0] > 0), None)
        if save:
            p = card / save
            p.write_bytes(p.read_bytes()[::-1])
            os.utime(p, (time.time() + 10, time.time() + 10))
        step("full-1changed", lambda: sh.verify(fs))
        step(f"game-folder({folders[game]})", lambda: sh.verify(fs, [game], full=False))
        seq = int(sh.meta.get("journal_seq") or 0)
        step("journal-play", lambda: sh.apply_journal(fs, [JournalEntry(seq + 1, "play", game, t=time.time())]))
        step("journal-nothing", lambda: sh.apply_journal(fs, [JournalEntry(seq + 1, "play", game, t=time.time())]))
        step("refresh_real", lambda: sh.refresh_real(fs))
        sh.meta["pending_check"] = True
        step("check_pending", lambda: sh.check_pending(fs))
    print(json.dumps({"rows": rows, "costed": a.costed}))


if __name__ == "__main__":
    main()
