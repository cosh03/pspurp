import sys

if len(sys.argv) > 1 and sys.argv[1] == "--selftest":
    # Packaging check (no window): bundled helpers present, optionally import a game into a temp library.
    from rpg_pocket.selftest import main as selftest
    raise SystemExit(selftest(sys.argv[2:]))

from rpg_pocket.ui.app import main

raise SystemExit(main())
