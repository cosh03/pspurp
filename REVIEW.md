# Desktop review (2026-12-06, overnight, branch review-desktop)

Full suite runs on the server: copy of this branch in `~/rev-pspurp` (venv `.venv`), log `~/rev-pspurp/pytest.log`.
Quick single-file runs: `/tmp/rv_sync.sh <pytest args>` (syncs to `~/rev-pspurp-t`).

## Fixed (each commit has a test)
- 4105d91 itch download: the upload filename comes from the server; `..`, path parts (either slash) and
  FAT-bad characters could break the download or name the file badly. Now sanitised (tests/test_itch.py).
- bf40331 Sync: card-manifest paths with `..` / absolute paths could make `_delete_managed` delete outside
  the game folder. Now ignored (tests/test_review_hardening.py).
- b3f45d6 Crash log: exceptions in Qt slots / plain threads only went to stderr (none in the windowed
  build), so they were lost. Now also appended to crash.log; default hooks still run.

## Checked, OK
- zip/tar/rar extraction: `_safe_target` + resolve check, tar data_filter, links/devices skipped.
- py7zr (>=0.21) validates member and symlink targets.
- itch OAuth: callback server on 127.0.0.1, PKCE + state checked; Bearer token only sent to the API host.
- usbhostfs_pc relay binds loopback unless `-g` (not passed).
- pkexec udev rule install: fixed script, no user input in the shell string.
- Library save under RLock, tmp + os.replace. Packaging downloads sha256-pinned.
- pyflakes: no undefined names; 172 unused imports (not touched; cosmetic).

## Open / needs owner decision
1. **Library move vs. background work** (ui/settings_page.py `_move_library`, core/library.py `move_to`):
   moving copies a file list, then deletes the old files. Anything the pending/convert worker, sync
   or save backup writes during the move stays in the old folder (or a library.json written by another
   thread is overwritten/lost). Suggest: refuse to move while jobs/pending/sync run, or pause them
   (needs an app-wide "busy" check). The Move button is also not disabled while a move runs (a 2nd
   click only fails with "pick an empty folder", harmless).
2. **7z CLI fallback** (core/archives.py `_run_7z`): comment says `-snl-` but the switch isn't passed.
   Bundled official 7-Zip 26 refuses dangerous (outside) links by default, so release builds are fine;
   a dev run with an old system p7zip could follow a crafted link. Option: list with `7z l -slt` first
   and refuse archives that contain symlinks, or always require the bundled 7zz.
