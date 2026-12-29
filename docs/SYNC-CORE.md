# PC sync core ("always connected", part C)

Status: **API stable** (types below are frozen for D; additions only).

## Architecture

```
library events ─┐                        ┌─ ui/pending_model.py  PendingChangesModel (Qt signals)  ← D's PSP page
settings ───────┤                        │
PSP hello ──────┼─► core/pending.py  PendingChanges (worker thread, low priority)
PSP journal ────┤        │ plans with
USB mount ──────┘        ▼
                 core/sync_core.py  plan()/run()  =  twoway.plan_two_way / run_two_way  on the SHADOW CARD
                         │
                 core/shadow.py  ShadowCard: local mirror of the stick (lib/psp-shadow/<card-id>/card)
                         │  real copies of small/read files + saves; sparse placeholders (size + SHA) for the rest
                         │  run → diff before/after → ordered ops → replay
                         ▼
                 core/cardfs.py  CardFS ── MountedCardFS (USB storage)
                                        └─ LinkCardFS(transport)  ← A's psplink_transfer
```

* One plan/run code path for both connections: the existing two-way sync (all layout, save, hand-copy, repair rules)
  runs against the shadow; big copies are only recorded (`sync._COPY_REDIRECT`, per thread); the before/after
  difference is replayed through the CardFS in a crash-safe order: card-side copies → moves (whole-folder renames
  for hand-copy takeovers / layout moves) → provisional manifests (`build_hash: ""`) → deletes (incl. replaced game
  files, freed first) → mkdirs → data files (one `push_batch`) → final manifests / `index.json` / `last_sync.json`
  → empty folders. A game whose data failed keeps its provisional manifest (shows Outdated).
* Background staging = planning: the worker re-plans whenever something changes (library event, 3-s stat
  fingerprint of library/settings/engine/runtimes, journal, selection of a removal). Planning makes card copies,
  covers, file lists and hashes, so Sync starts writing at once. A Sync started while the worker is in a round
  waits for that round (`PendingChanges._wait_worker`); the worker starts none while the sync thread is alive.
* Fast replans: inside one `plancache.planning_pass()` stats, listings, manifests and per-game results are read
  once; between passes `core/gamecache.py` keeps each game's staged file list, build hash and cover on a signature
  of its library entry (originals in `game/` by their folders only: `files.json` is the trusted list there), record
  and outside inputs, and `sync.read_manifest` keeps card manifests on their stat. Code writing into a library
  entry mid-pass calls `gamecache.touched`. A no-change replan of 90 games takes ~0.25 s (was 2-4 s).
* Hand edits of a library game's files (`games/<id>/game`, files.json not updated): `core/originals.py` compares
  each file's size + mtime with `files.stat.json` (written with every files.json), hashes only what differs and
  updates files.json, so the game shows as an update. The worker looks at a slice of the library each poll (every
  game ~every 30 s), a sync checks every game first (~0.08 s / 20k files), so do the CLI and the classic sync page.
* Instant plan on connect: hello + journal → `ShadowCard.apply_journal` (pulls only the changed small files) →
  re-plan. Full verification (`ShadowCard.verify`, a card listing + pulling changed small files) only on first
  contact, a journal gap, weekly, after an unclean USB-storage session, or `verify_now()`.
* Saves are asked for by name before anything goes over them (`ShadowCard.ask_by_name`: `sync_core._ask_for_saves` at the
  start of `run`, `saves._link_games` before a backup or restore): a listing the PSP cut short says nothing about a save the
  shadow never knew. What is found is fetched and the item decided again (`twoway.recheck_saves`); what can't be read
  leaves the game alone. A game's own folder and the ones systems keep saves in (`shadow.may_hold_saves`) are never
  swapped or trashed whole: known files go by name, then `rmdir`, so what nobody has seen stays (`ReplayResult.stayed`,
  `CoreResult.stayed`, `ShadowCard.stayed_games`). Only parts like `CharSet/` go with one rename; the emptied game
  folder follows once they are freed (`_drop_emptied`). On a mounted stick `manage.delete_card_game` does the same.
* What he chooses belongs to one memory stick: `PendingChanges._choices` by `card_key()` (ticks, removals, deferred). A tick
  that puts saves on the PSP counts only for the offer it was made on (`pending._offer`). Questions keep the
  `card_key()` / `save_origin.card_of` they were asked about; `sync_core.run` compares the stick's id file with the shadow.
* Several PSPs, one library (`core/save_origin.py`): a backup's folder name ends in `-card-<card id>`. A PSP with saves of
  its own, or one that has played the game, is only offered another PSP's saves (`SyncItem.save_ask`,
  `PendingItem.asked`: unticked, skipped by "tick all"); a game new there gets them. Only the name makes a backup this
  PSP's own: one without it (older builds, `-imported`) is offered, however many cards the library knows.
* Nothing goes over a PSP's saves unasked, whatever the dates say (`twoway.choose_saves`): a set the library doesn't have
  comes to the PC (also one dated earlier: the PSP's clock fell back), and for one it knows, the PSP's own later-dated
  backup is only offered. After a restore, or saves he ticked over the PSP's own (`saves.note_restored`, from
  `save_pushes.settle` once the PSP has all the files), what is on the card is copied into the library as
  `<stamp>-restored-card-<id>`, so it is this PSP's newest and the backups made before it aren't offered again. What a
  sync sends by itself gets no such mark: another PSP's newer saves are still offered.
* Saves go to the PSP file by file. `core/save_pushes.py` writes down what is on its way before the first file goes
  (`psp-shadow/<card>/save-pushes.json`: backup, what the PSP had, what it is to have); by that, `choose_saves` knows a
  push or restore that broke off and proposes the rest, ticked. A sync stopped while it prepares writes no record and
  leaves an earlier one alone. Any save that is neither from before nor from the push is
  his own play: the record is dropped and the PSP's saves win. So does a later backup of this PSP in the library
  (`save_pushes.current`), and a push he didn't pick of which nothing arrived is chosen afresh. A backup made of such a mix is `-partial`, never a head.
* Names of saves are compared by `card_names.save_key`: the PSP's name first, then lower case (never the other way
  round: "ﾌﾟ" shows as letters whose lower case is another name).
* A game only on the PSP that a cut listing left out is in no list on the PC. `ShadowCard.find_unlisted` lists the game
  folders once more by name (after a full check, on each connect, before each sync) and reads the ones it doesn't know.
* A read error is never "not there". `manifest` / `stat` / `read_bytes` / `pull` say "missing" only for a real "not
  found" (PSP status 80010002, `FileNotFoundError`; `pull`: `BatchResult.missing`), everything else raises or is in
  `BatchResult.unread`. A listing that breaks off or lacks what is still there stops the check, the shadow stays; one
  that breaks off while files are fetched leaves `needs_verify` set. A single file that can't be read is noted in
  `ShadowCard.unread`: its game is left alone and named (`core/unread.py`), the others sync. Ask `ShadowCard.trusted`
  (not `verified`) before relying on a shadow and read it with `check()`: `CHECKED_FIX` marks checks by builds that do this.
* Checks are incremental on the PC side: one stat request for all scope paths, one listing per folder in it; the
  mirror compares the listing with the shadow index (one local scandir walk) and, when nothing differs, writes
  nothing, runs no rules pass and keeps `generation` (no replan). The rules pass (saves + hand-copy files made real,
  `_realize_saves`) runs once per shadow content (`content_seq`, bumped with `generation`) and rules version
  (`REAL_RULES` + app version): a connect with nothing changed costs no card read. Pulls take the card's own file
  times (one pipelined stat), so a check never fetches a file again just because a pull stamped "now".
  What stays: a full check lists every folder on the PSP (HW 2026-12-11, Street: ~20 s for 958 folders / 16.4k
  files, while one 2768-file folder lists in 0.9 s); folder mtimes can't stand in for that (measured: the PSP's FAT
  never changes a folder's time after it was made, not even for new, renamed or deleted entries;
  research/synccheck/dir_mtime.py). The time is the PSP FAT driver's per-folder open (~20 ms, more at 9+ path
  levels): listing folders one at a time is not faster than the streamed recursive listing (S2's lstcost.py).
* Running game: items whose card folder is under `hello.running.protected` (game folder + its player folder) are
  `blocked` (+ `deferred` when ticked); the replay skips anything there and re-reads those folders. When the hello
  says the game quit, the deferred items sync by themselves. While the launcher runs, top-level launcher files go
  to `PSP/PSPURP/pending/` (existing launcher mechanism).
* `Settings.auto_sync_on_connect` (default False): sync the proposed selection right after a link connect.
* The classic USB-storage flow (`psp_page` + `sync_dialog`) is untouched and still works for explicit requests.

## API for D (`pspurp/ui/pending_model.py`, types from `pspurp/core/pending.py`)

```python
model = ctx.pending                     # PendingChangesModel, made on first use

# signals (always on the UI thread)
model.itemsChanged()                    # groups()/totals()/summary() changed
model.connectionChanged()               # connection() changed (state, hello: battery, free space, running game)
model.progressChanged(phase: str, fraction: float, message: str)   # "idle"|"planning"|"verifying"|"syncing"
model.syncFinished(outcome: SyncOutcome)

# read
model.connection() -> Connection        # .state ConnState(DISCONNECTED|LINK|USB_STORAGE), .label, .last_seen (unix),
                                        # .hello: Hello|None (.battery %, .charging, .free_bytes, .total_bytes,
                                        #   .launcher_version, .running: Running(kind, eboot, dir, title)), .card_root
model.groups() -> list[GroupView]       # in GROUP_ORDER, only non-empty; GroupView(id: Group, title, items: tuple,
                                        #   .selected_bytes, .selected_count)
model.items() / model.item(key) -> PendingItem
model.totals() -> Totals                # count, bytes_needed, free_bytes|None, fits, up_to_date
model.summary() -> str                  # "Up to date" | "3 to sync" | "Not connected yet"
model.progress() -> Progress            # phase, fraction, message
model.known / model.busy / model.plan (twoway.TwoWayPlan, for extra detail) / model.last_outcome

# select + act
model.set_selected(key, on) ; model.set_group_selected(Group.X, on) ; model.reset_selection()
model.sync(keys: set|None = None) -> bool      # False: busy / not connected
model.cancel() ; model.verify_now()
```

`Group`: NEW "New games", UPDATES "Updates", SAVES_FROM_PSP "Saves from the PSP", SAVES_TO_PSP "Saves from the PC",
REMOVED "Removed", FROM_PSP "Games only on the PSP", PLAYERS "Players & launcher" (titles in `GROUP_TITLES`).

`PendingItem` (frozen): `key` (stable: `game:<id>`, `save:<id>`, `import:<card key>`, `drop:<id>`, `remove:<id>`,
`players`), `group`, `title`, `detail` (plain words: "Copy to the PSP", "Update 2 files · 8 MB", save note), `subtitle`,
`game_id`, `bytes`, `files`, `selected`, `can_toggle` (False for `players`), `blocked` (reason text, "" = can sync),
`deferred`, `clash` (saves differ on both sides), `icon_path` (library ICON0) / `icon_png` (PSP-only games), `ready`.

Removed group: `remove:<id>` = a game deleted from the library that is still on the PSP (unticked by default;
ticking re-plans, then it is removed with saves kept; it is never re-imported unasked). `drop:<id>` = a "Keep on PC
only" game that can be removed from the PSP.

`SyncOutcome`: `done` (plain lines), `failed` {title: message}, `cancelled`, `deferred` (keys waiting for the running
game), `finished_at`.

## Link glue (`core/link_watch.py`, started by `ctx.pending` unless `PSPURP_NO_LINK_WATCH` is set)

`LinkWatcher` polls host0: about once a second (formats: pspurp-launcher DESIGN.md §8, parsed in `link_state.py`):
first fresh `pspurp-hello` (≤ 25 s old, PSP on the bus as 054c:01c9) → opens a `psplink_transfer` session →
`link_connected(fs, hello, journal)`; newer hello / `pspurp-journal` → `link_hello` / `link_journal`; stale hello or
link gone from the bus → `link_disconnected`. Commands to the launcher go to host0:/pspurp-input (`<seq> <text>`,
at least 0.5 s apart): `journal ack <n>` once the model took entries up to n in; `pending apply` after a link sync
that wrote something while running=launcher. `model.disconnect_link()` closes the session until the next one.
While running=game the game's folder, its player's folder and the shared save folders (RetroArch SAVEFILES /
SAVESTATES, PICO-8 cdata) are never written. A new journal id, `lost=`, a base past what we applied, or a gap in
the seqs (a torn line) ⇒ full card read. PSP times are years off on the owner's PSP: `Hello.clock_skew` /
`Hello.pc_time()` convert; the core never relies on PSP absolute times.

Whole folders (a new game, a layout move, a folder rewritten completely) are written into
`PSP/PSPURP/staging/<name>-<rand>` and renamed into place in one step (`CardFS.install_folder`; over the link:
direct pushes, no per-file .part / CRC rename / mtime: about 2× faster for small files). A replaced folder is renamed
aside first and deleted after; the staging folder is removed on failure. Saves and single files keep the safe
per-file path (.part + CRC + rename).

PSP clock (`core/psp_clock.py`): on link connect, if `Settings.psp_clock_sync` ("Keep the PSP's clock correct",
default on) and the hello's `clock_sync=1` and the launcher home screen shows and the clock is > 120 s off → the RTC
gets the PC's UTC time (quiet `notice`). Zone / summer time ≠ the PC's → `suggest_zone` once; the answer is kept per
PC zone (`Settings.extra["psp_clock_zone"]`; "yes" keeps it in line later). Manual fix works whatever clock_sync
says, only on the home screen. Model: `clockChanged` signal, `clock()` → ClockStatus (`line`, `notice`,
`suggestion`, `suggest_zone`, `can_fix`, `error`), `fix_clock(zone=False)`, `answer_clock_zone(yes)`.

Dates on the card (`core/card_times.py`): FAT keeps the PSP's local time. Every `CardFS` takes and gives UTC
(`fs.times`); code that reads or writes a mounted stick itself (`saves`, `twoway.card_side`, `psp_snapshot`,
`importer`) uses `card_times.of_card(lib, card_root)`. The PSP's zone comes from the hello and stays in the shadow card
(`meta["psp_zone_s"]`); a PSP that never told it (always on Windows, card readers, launchers without the clock) is
taken to be set like this PC, with the summer time of each file's own day. New code that opens a `MountedCardFS` for a
sync calls `card_times.set_zone(fs, shadow)`. A folder that is no FAT stick has UTC dates and is left as it is. When the
zone changes, the next check reads the small files and saves of the card once more.

Per-row progress: `itemProgress(key, fraction)` signal / `model.item_progress(key)` while a sync writes.

## Events in (the link glue / the USB card watcher)

```python
model.link_connected(fs: LinkCardFS, hello: Hello, journal: list[JournalEntry] | None)   # None = no journal
model.link_hello(hello)            # whenever battery / free / running changes (quit → deferred items sync)
model.link_journal(entries)        # new entries while connected
model.link_disconnected()
model.usb_connected(card_root, label) ; model.usb_ejecting() (before unmount) ; model.usb_disconnected()
model.library_changed(game_id="", kind="")   # also wired to ctx.library_changed / settings_changed / engine_changed
```

Parsers: `link_state.parse_hello(text)`, `link_state.parse_journal(text) -> Journal(id, base, lost, entries, head)`.
Card identity: `hello.card_id` = first word of `ms0:/PSP/PSPURP/card-id.txt` ("-" = none; the PC writes the file on
first contact, USB or link, and otherwise reads it itself).

## What the core expects from A (`LinkCardFS(transport)`)

Remote paths are `ms0:/…`. Results: `{"done": [paths], "failed": {path: msg}, "cancelled": bool}` (None = all done).

| method | contract |
|---|---|
| `push_batch(items, on_bytes=None, cancelled=None)` | items = `(src: Path or bytes, dst, size, sha256, mtime or None)`; each written to `dst.pspurp-part`, verified, renamed; resumable; parents created; mtime set when given; `on_bytes(n)` progress; `cancelled()` checked between files |
| `pull(paths, dest_dir)` | each file to `dest_dir/<card-relative path>`; also `"missing": [paths]`, the failed ones the card doesn't have |
| `delete_batch(paths)` | files only; missing = done |
| `manifest(path)` | `{ms0 path: {"size", "mtime", "dir", "sha"?}}` for everything below `path` (recursive) |
| `mkdirs(paths)`, `rmdirs(paths)` | rmdir of a non-empty folder is ignored |
| `rename(old, new)` | files and folders |
| optional `copy(src, dst)`, `stat(path)`, `free_bytes()`, `flush()` | fallbacks exist |
