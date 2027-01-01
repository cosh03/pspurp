import sys

from pspurp.core.child_env import give_back

give_back()     # before anything starts another program

from pspurp.core import certificates  # noqa: E402

certificates.find()     # before the first https address

if len(sys.argv) > 1 and sys.argv[1] == "--selftest":
    # Packaging check (no window): bundled helpers present, optionally import a game into a temp library.
    from pspurp.selftest import main as selftest
    raise SystemExit(selftest(sys.argv[2:]))

if len(sys.argv) > 1 and sys.argv[1] == "--renpy-worker":
    # the Ren'Py converter's worker process in a frozen build (core/renpy_convert.py starts it; no window)
    from pspurp.core.renpy_worker import main as renpy_worker
    raise SystemExit(renpy_worker(sys.argv[2:]))

if len(sys.argv) > 1 and sys.argv[1] == "--godot-worker":
    # the Godot converter's worker process in a frozen build (core/godot_convert.py starts it; no window)
    from pspurp.core.godot_worker import main as godot_worker
    raise SystemExit(godot_worker(sys.argv[2:]))

if len(sys.argv) > 1 and sys.argv[1] == "--originals-worker":
    # the process that touches the folder of the original downloads (core/originals_store.py starts it; no window)
    from pspurp.core.originals_worker import main as originals_worker
    raise SystemExit(originals_worker())

from pspurp.core.cli import COMMANDS, HELP_FLAGS  # noqa: E402 - light: argparse only

if len(sys.argv) > 1 and (sys.argv[1] in COMMANDS or sys.argv[1] in HELP_FLAGS):
    # headless command line (no window): pspurp sync [--dry-run] … / pspurp card / pspurp names (core/cli.py)
    from pspurp.core.cli import main as cli
    raise SystemExit(cli(sys.argv[1:]))

from pspurp.ui.app import main

raise SystemExit(main())
