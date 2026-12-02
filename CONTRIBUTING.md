# Contributing to PSPURP

Thanks for helping! PSPURP is the desktop app; each PSP player lives in its own repository (see the table in the
[README](README.md#part-of-pspurp)). Open engine bugs in the player's repository when you know which one it is,
otherwise here.

## Reporting a problem

Open an [issue](https://github.com/cosh03/pspurp/issues) with:

- the game's name and a link (itch.io page or similar) — **never attach the game files**;
- the engine, your PSP model and custom firmware;
- `lastrun.log` from the game's folder on the memory stick, and `crash.log` if the app crashed.

## Pull requests

1. Fork, create a branch, keep the change focused.
2. Run the tests: `python -m pytest` (every test gets an isolated app home; nothing touches your real settings).
3. Explain what changed and how you tested it (app, PPSSPP, or real hardware).

## Rules

- **No game files, ROMs, BIOS files or downloaded games** in the repository, tests or issues. Tests use tiny
  synthetic games and recorded feed fixtures.
- **Fix engines, not games.** Compatibility work goes into the players or the generic import steps, not into
  per-game patches.
- Third-party code and binaries keep their licence; add the licence file and a `SOURCE.txt` next to any bundled
  PSP binary in `pspurp/runtimes/` (`python packaging/refresh_runtimes.py <name>` refreshes one).
- Only official APIs for online services (itch.io OAuth + public feeds; no scraping).

By contributing you agree that your contribution is licensed under the GPLv3, like the rest of the app.
