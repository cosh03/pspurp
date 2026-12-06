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

## Open / needs owner decision
- Same fixed-name `.tmp` pattern without a lock in liked_lists, list_sharing, lists, compat_cache,
  psp_device, translate/pipeline. They look UI-thread-only, so I left them alone; worth a shared
  `atomic_write_json(path, data)` helper (unique tmp + fsync) one day.
0. Engine updates (core/updates.py) are trusted by TLS + GitHub repo only (no signature/sha in the release).
   Fine for now; a signed manifest would protect against a compromised release.
1. **Library move vs. background work** (ui/settings_page.py `_move_library`, core/library.py `move_to`).
   (The stale-library part is fixed in c4bc89d; this is the remaining race.)
   moving copies a file list, then deletes the old files. Anything the pending/convert worker, sync
   or save backup writes during the move stays in the old folder (or a library.json written by another
   thread is overwritten/lost). Suggest: refuse to move while jobs/pending/sync run, or pause them
   (needs an app-wide "busy" check). The Move button is also not disabled while a move runs (a 2nd
   click only fails with "pick an empty folder", harmless).
2. **7z CLI fallback** (core/archives.py `_run_7z`): comment says `-snl-` but the switch isn't passed.
   Bundled official 7-Zip 26 refuses dangerous (outside) links by default, so release builds are fine;
   a dev run with an old system p7zip could follow a crafted link. Option: list with `7z l -slt` first
   and refuse archives that contain symlinks, or always require the bundled 7zz.
