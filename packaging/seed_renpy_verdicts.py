"""One-off: seed the shared verdict cache (community ``/verdicts``) with the free Ren'Py games of the survey.

The games live on the server (``/mnt/coshdata/renpy-study/games/<name>/x``, analysis only — never converted for or
redistributed to anyone). There, the app's own worker analysed each one with the app's pinned analyzer
(``renpy_worker.py <vendor> check``, see ``run.sh`` next to the copied app); this script reads those analyses, applies
the app's strict rules (:func:`pspurp.core.renpy_convert.strict_verdict`) and reports them like an import would.

Usage:  python packaging/seed_renpy_verdicts.py <dir with <name>.json> [--send]      (without --send: dry run)
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pspurp.core import compat_cache as CC  # noqa: E402
from pspurp.core import renpy_convert as RC  # noqa: E402

# name → (itch page, itch game id, the upload that was downloaded and analysed)
GAMES = {
    "syrup": ("https://nomnomnami.itch.io/syrup-and-the-ultimate-sweet", 41399, 18611215),
    "stillwater": ("https://studioclump.itch.io/stillwater", 1212963, 9299761),
    "hotsprings": ("https://npckc.itch.io/one-night-hot-springs", 226937, 2436127),
    "stp": ("https://blacktabbygames.itch.io/slay-the-princess", 1642548, 7823996),
    "cemeterymary": ("https://arcadekitten.itch.io/cemetery-mary", 692326, 12914346),
    "hikeback": ("https://clowndream.itch.io/hikeback", 967828, 3585975),
    "penultima": ("https://zetareishi.itch.io/penultima", 2195133, 8417767),
    "imagining": ("https://npckc.itch.io/youre-just-imagining-it", 2603224, 11911862),
    "canidae": ("https://ozoneinteractive.itch.io/canidae", 2944802, 11629964),
    "sc2vn": ("https://teameleveneleven.itch.io/sc2vn", 35868, 103122),
    "astrasgarden": ("https://nomnomnami.itch.io/astras-garden", 1496564, 12892717),
    "tinybunny": ("https://saikono.itch.io/tiny-bunny", 590722, 2044456),
    "roadwarden": ("https://assemble-entertainment.itch.io/roadwarden", 416214, 7612243),
    "scarlethollow": ("https://blacktabbygames.itch.io/scarlet-hollow", 1012280, 19371957),
}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("dir")
    ap.add_argument("--send", action="store_true")
    a = ap.parse_args()
    counts: dict[str, int] = {}
    for name, (url, gid, upload) in sorted(GAMES.items()):
        f = Path(a.dir) / f"{name}.json"
        if not f.is_file():
            print(f"{name:16} (no analysis)")
            continue
        chk = RC.CheckResult.from_analysis(json.loads(f.read_text("utf-8")))
        p = CC.report_payload(url, gid, "renpy", upload, 0, chk.analyzer, chk.verdict, chk.codes)
        level = "NO" if chk.verdict == "NO" else ("MOSTLY-risky" if chk.risky else chk.verdict)
        counts[level] = counts.get(level, 0) + 1
        print(f"{name:16} {level:13} {','.join(chk.codes)}")
        if a.send and p is not None:
            CC.report(p)
    print(json.dumps(counts), "analyzer", RC.analyzer_version(), "(sent)" if a.send else "(dry run)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
