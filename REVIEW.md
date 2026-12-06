# Desktop review (2026-12-06, overnight, branch review-desktop)

Full suite runs on the server: copy of this branch in `~/rev-pspurp` (venv `.venv`), log `~/rev-pspurp/pytest.log`.
Quick single-file runs: `/tmp/rv_sync.sh <pytest args>` (syncs to `~/rev-pspurp-t`).

**Full suite on the final commit (7f8a839, server): 892 passed, 9 skipped, 0 failed (16 min).**

## Fixed (each commit has a test)
- 4105d91 itch download: the upload filename comes from the server; `..`, path parts (either slash) and
  FAT-bad characters could break the download or name the file badly. Now sanitised (tests/test_itch.py).
- bf40331 Sync: card-manifest paths with `..` / absolute paths could make `_delete_managed` delete outside
  the game folder. Now ignored (tests/test_review_hardening.py).
- b3f45d6 Crash log: exceptions in Qt slots / plain threads only went to stderr (none in the windowed
  build), so they were lost. Now also appended to crash.log; default hooks still run.
- 315cab3 Engine: a downloaded engine update (app data) always beat the bundled engine, so after an app
  update that bundles a newer engine the old download kept being used forever. Now the download is used only
  if its engine.json build >= the bundled one (no engine.json = placed by hand, still wins). test_sync's fake
  engine release moved from engine-3 to engine-30 (above the real bundled build 8).
- c4bc89d Move library: AppContext.replace_library swapped ctx.library but the pending/sync worker
  (core/pending.py PendingChanges) kept the old Library (root deleted by the move) and its card shadow, so
  sync/plan worked on a vanished folder until restart. New PendingChanges.set_library (reopens the card shadow
  under the new root, re-plans); test in tests/test_pending.py.
- 95b3f5b Settings.save: UI + worker threads (psp_clock.remember, backup_before_update) shared one fixed
  settings.tmp: concurrent saves raised FileNotFoundError / could tear the file. Now under a lock (test
  reproduces the failure without it).
- 447ba27 psp_snapshot: card poll (PSP page job) and the sync worker both write it; now locked, incl. the
  read-modify-write in mark_synced.

## Checked, OK
- zip/tar/rar extraction: `_safe_target` + resolve check, tar data_filter, links/devices skipped.
- py7zr (>=0.21) validates member and symlink targets.
- itch OAuth: callback server on 127.0.0.1, PKCE + state checked; Bearer token only sent to the API host.
- usbhostfs_pc relay binds loopback unless `-g` (not passed).
- pkexec udev rule install: fixed script, no user input in the shell string.
- Library save under RLock, tmp + os.replace. Packaging downloads sha256-pinned.
- pyflakes: no undefined names; 172 unused imports (not touched; cosmetic).
- PSP transfer: framed binary protocol (no shell strings); Ren'Py worker: own process group, killed on
  cancel/timeout; runtimes/RTP downloads sha256-checked; importer copies skip symlinks.

## Owner decisions (branch desktop-dec, tests/test_desktop_decisions.py)
- (a) Library move is refused while other library work runs: `Job` marks library work (it gets the Library,
  or `work="…"`), `AppContext.library_busy()` adds the pending worker / sync; the Move button is disabled with
  a tooltip saying why, and during a move the download/rebuild queues and the pending worker are held back.
- (b) Only the bundled official 7-Zip is used (`paths.find_7z`); without it 7z/RAR fallbacks fail with a clear
  "7-Zip helper is missing" message. Comment about links fixed.
- (d) `core/atomic.atomic_write_json` (unique tmp, fsync, os.replace with retry) in lists, liked_lists,
  list_sharing, psp_device, translate/pipeline (compat_cache writes no files).

## Open / needs owner decision
0. Engine updates (core/updates.py) are trusted by TLS + GitHub repo only (no signature/sha in the release).
   Fine for now; a signed manifest would protect against a compromised release.
