# PSPURP core API (for the Qt UI)

Everything is importable from `pspurp.core` (no Qt inside). Errors are `PSPURPError`
subclasses whose `str()` is a plain-language message ready to show. Long jobs take
`progress(fraction: float, message: str)` (fraction in 0..1, or -1 = indeterminate) and a
`CancelToken` (`token.cancel()` from the UI thread; the job raises `Cancelled`). Run jobs on a QThread;
progress callbacks arrive on that worker thread.

## Settings — `settings.py`
- `Settings.load() / .save()` — JSON in the app data dir (`paths.app_data_dir()`; env `PSPURP_HOME` overrides).
  Fields: `layout: Layout` (`DEFAULT_LAYOUT` = `Layout.PER_GAME` / `Layout.PSPURP`), `library_dir`, `rtp_dir` (a folder the
  user picked by hand, used when no downloaded pack fits), `auto_rtp` (download the official packs when a game needs
  them; the first-run guide sets it from the user's answer), `check_updates`, `last_card`; `extra["onboarding"]`
  = `{"step": n, "done": bool}` (UI). The itch.io token lives in its own file (`itch.token_file()`), not here.
  Helpers: `.library_path`, `.rtp_path`.
- `rtp.looks_like_rtp(folder)` — validate a picked RTP folder.

## RTP packs — `rtp_install.py`, `rtp.py`
Only the vendor's own downloads (nothing bundled); the NSIS installers are unpacked with the bundled 7-Zip, never run.
- `PACKS` (`key → RtpPack(key, engine, language, label, url, download_bytes, sha256, installed_bytes)`: `2000-en`,
  `2003-en`), `pack_for(kind)`, `total_download_bytes()`. Downloads are checked against the pinned SHA-256; a changed
  vendor file raises `RtpDownloadError` with a plain message (the user can still pick a folder by hand).
- `install_pack(key, progress, cancel, fetch=, force=False) -> InstalledPack` (idempotent; `force` re-downloads),
  `install_packs(keys, …)`, `installed_packs() -> [InstalledPack(key, label, path, size_bytes, file_count, installed)]`,
  `installed_pack(key)`, `is_installed(key)`, `installed_dir(kind)`, `rtp_dir_for(kind, manual) -> Path | None`
  (installed pack first, then the user's folder), `remove_pack(key)`. Packs live in `<app data>/rtp/<key>/` with a
  `manifest.json`; downloads are cached in `app_cache_dir()/rtp-downloads`.
- Name table (`rtp.rtp_names(kind)`, from EasyRPG's `rtp_table`, GPLv3): every official file with its names in the
  Japanese original and the fan translations. `rtp.missing_rtp_files(game_dir, kind=, codepage=) -> [MissingRef]`
  finds referenced-but-absent RTP files without any pack installed (so a `FullPackageFlag=1` game that still uses
  RTP sounds is flagged). `rtp.plan_fill / fill_rtp(game_dir, rtp_root, …, kind=)` copy the official file under the
  name the game asks for (`Sound/attack1.wav`, `ChipSet/Basis.png` from `World`); the names tried depend on the
  game's code page (`rtp.game_codepage`): Japanese games get the Japanese names, Western ones the English
  translations. A Japanese-only RTP is not downloaded (the official one is an InstallShield package 7-Zip can't open).
- Import: `import_game(…, rtp_dir=, auto_rtp=False)` fills from the installed pack for the game's engine, else
  `rtp_dir`; with `auto_rtp` it downloads the pack mid-import when the game needs it (download failure = game marked
  Needs RTP, never an error). `fill_rtp_for(lib, id, rtp_dir=None, …, auto_download=False)`,
  `games_needing_rtp(lib, deep=True)`, `fix_all_rtp(lib, rtp_dir, auto_download, progress, cancel) -> FixResult(fixed,
  nothing_to_do, failed, not_on_pc)` ("Fix all games": first `storage.mark_placeholder_games`, any engine).
- Shadow placeholders: `import_game` (every engine) raises `PlaceholderError` when the source or the copied game
  holds markers of files still on the PSP (`shadow.find_placeholders`); callers that read the shadow card fetch the
  files first (`ShadowCard.realize_game(fs, card_game)`: folder + a rom living elsewhere), over link and USB storage.

## Game systems — `systems/` (`from pspurp.core import systems`)
Everything that differs between the kinds of game PSPURP puts on the PSP lives in one `GameSystem` per system:
`rpgmaker` (EasyRPG engine), `gba` / `gb` / `gbc` / `nes` (RetroArch 1.21.0 + our tiny loader EBOOT), `pico8` (our
FAKE-08 port), `bitsy` (our Bitsy player), `love` (LOVE-WrapLua native engine, **experimental**).
- `systems.get(id) -> GameSystem`: `.id, .label` (chip: "GBA", "PICO-8", "LÖVE (experimental)"), `.long_label`
  (the record's `kind`), `.experimental`, `.standalone_only` (PICO-8 / Bitsy / LÖVE are their own player: own XMB icon
  even in the launcher layout), `.runtime` ("retroarch" or None), `.controls_hint / .saves_hint / .settings_hint`
  (plain sentences for the game page), `.effective_layout(layout)`.
- Detection: `systems.detect(folder) -> Detected(system, root, title, main_file, notes, extra)` (RPG Maker first, then
  ROM extensions / `.p8` / `.p8.png` / a Bitsy page (`exportedGameData` script, or raw `.bitsy` data) / LÖVE (folder
  with main.lua, `.love`, or a fused Windows `.exe` with the zip appended); raises `UnsupportedGameError` for other
  engines (browser-only ones named from the page: Unity, Godot, Construct, GameMaker, GDevelop, Twine, Defold, Ren'Py,
  Phaser, PuzzleScript) and `NoGameFoundError` (message lists what is supported).
- Web exports (`systems/webexport.py`) are taken apart, nothing executed: **love.js** (`game.data` + `game.js`
  `loadPackage({"files":[{filename,start,end}]})`: the data file itself as the .love, one `/game.love` slice, or the
  file_packager layout file by file) → LÖVE pipeline (`Detected.extra["form"] == "web"`); **PICO-8 web export**
  (`var _cartname=[…]` / `var _cartdat=[…]`, 32 KB ROM per cart) → each cart rebuilt as a `.p8.png` (FAKE-08 reads
  `.p8` / `.p8.png` only; label = the cart's sprite sheet; extra carts keep their names for `load()`). PICO-8 games
  with several carts keep every cart of the entry cart's folder (`load("x")` = x.p8, else x.p8.png, in the running
  cart's folder); the entry is `pico8.pick_entry_cart` (the cart no other cart loads, then one that loads others,
  then no `_main` / `_level2` suffix). PICO-8 PC versions: the carts are taken out of `data.pod`
  (`p8png.carts_from_pod`, plain 32 KB ROMs in `CFIL` entries). Titles: `pico8.pico8_title_case` ("iNTO rUINS" →
  "Into Ruins", "dank tomb" → "Dank Tomb"). Both add the
  import note `webexport.WEB_NOTE` ("Browser version – converted for PSP: …"). Listings: `love_names` (a `.data` next
  to love.js / love.wasm → `detect_from_names` = "love"), `pico8_names` (one page + one script, nothing else: only
  lets the zip through `precheck_upload`, since names alone can't tell it from other browser games). `detect_from_names(names) -> id | None` for zip
  listings; `detect_card_folder(folder, card_root) -> CardFolderInfo | None` recognises hand-installed folders
  (our loader + `pspurp-launch.txt`, a PICO-8 / Bitsy / LÖVE player folder).
- Per system: `prepare(det, gdir, rep, cancel) -> Prepared(title, rom, notes, audio_failed)` fills the library game
  folder exactly as it goes on the card (minus EBOOT.PBP / pspurp.json); `report(gdir, rom) -> CompatReport`;
  `pickable_images(gdir)`, `title_screen(gdir)`, `load_cover(path)` (a PICO-8 cart's 128x128 label); `engine_eboot()`
  (bundled player under `pspurp/runtimes/<system>/`), `brand(title, disc_id, icon0, pic1)` keeps the player's SFO
  flags (LÖVE: MEMSIZE=1 forced, for 64 MB models); `launcher_entry(title, rom)` = the keys the PSP game picker reads from the top of
  `pspurp.json` (`kind`, `title`, `rom`, `core`; the engine reads only the first 4 KB); `save_files(folder,
  card_root, rom) -> [SaveFile(label, path)]` / `save_target(folder, card_root, rom, label)` (RetroArch:
  `PSP/RETROARCH/SAVEFILES/<rom>.srm` + `SAVESTATES/`; PICO-8: `cdata/`; LÖVE: `save/`; Bitsy: none);
  `is_user_file(rel)` (saves, `psp.ini`, logs: never deleted or overwritten by a sync).
- LÖVE fixes (`systems/love.py`): `apply_general_fixes` (sounds → MP3 44.1 kHz, `utf8.lua`, default font, the general
  shim `psp_shims_pspurp.lua`: window/mouse stubs, refresh rate, GC kept running, oversized canvases drawn straight to the
  screen, fitted; view modes are the engine's Select+L); no per-game fixes (the old registry is gone: a copy it patched,
  marked `psp_fix.txt`, gets `build_state` OUTDATED = a rebuild offer; an old per-game shim becomes the general one via
  `RETIRED_SHIMS`); `compat_issues(game_dir)` (shaders, ImageData,
  physics, threads, canvas, video, mouse) — the first issue is always `love_experimental` (`EXPERIMENTAL_NOTE`).

## Runtimes — `runtimes.py`
RetroArch for the retro systems, installed on the card once (`PSP/GAME/RetroArch/`: official 1.21.0 EBOOT +
kernel_functions.prx + info + ICON0/PIC1 from a pinned buildbot download (sha256) with the bundled copy as fallback
(`official_dir(allow_download)`), plus our rebuilt cores). `plan_install(card_root) -> RuntimePlan(.needed, .files,
.config_changes, .bytes_to_write, .first_install)`, `install(plan, cancel, on_bytes)`; settings merged into
`PSP/RETROARCH/retroarch.cfg` (`CFG_KEYS`, backup `.pspurp-backup`, other lines untouched) and
`CONFIG/<core>/<core>.rmp` for gpSP, Gambatte, QuickNES (`RMP_KEYS`: A on Cross, B on Circle, left stick = D-pad; cfg also sets dead zone 0.3), a `gpSP.opt` is renamed `.disabled`. `export_entries()` for Export. Sync adds an `ActionKind.RUNTIME`
action (first) when a retro game is copied or `CardStatus.runtime_needed`; `TwoWayPlan.runtime_label/runtime_bytes`.
Bundled runtimes: `pspurp/runtimes/{retroarch,retro-launcher,pico8,bitsy,love}/` (+ `runtimes.json` with versions
and hashes; ~15 MB: cores 11 MB, PICO-8 2 MB, LÖVE 1.5 MB, Bitsy 0.3 MB, loader 0.2 MB; licences next to each).
`packaging/refresh_runtimes.py [name…]` rewrites a runtime's `files` (size, sha256) and `version` in runtimes.json.

## PSPURP launcher layout — `pspurp.py`
`Layout.PSPURP`: `PSP/GAME/PSPURP/` = launcher `EBOOT.PBP` (runtime `pspurp-launcher`, not bundled yet →
`LauncherMissing`/`SyncError`), `kernel_functions.prx`, `players/{easyrpg,pico8,bitsy,love}/` (shared players; LÖVE split
in `love_layout()`), `games/<library id>/` (each with its pspurp.json, `CardGame.in_pspurp`), `library/index.json` +
`library/covers/<id>.png` (144x80, `cover_path(lib, rec)`; written by `write_index` at the end of every `run_sync` and
after `manage.delete_card_game`). Sync adds an `ActionKind.PSPURP` action (`plan_base` → `BasePlan`); title / cover are
part of a PSPURP game's build hash. PICO-8 saves there: shared `players/pico8/cdata/`, matched by `cartdata()` keys +
`pspurp-cdata.txt`; layout switches move them (`sync._migrate_saves`). Leaving the layout removes our shared files.
PSP fonts (`romanize.py`, vendored AnyAscii in `third_party/anyascii`): an index entry gets `display_title` only when
the launcher's font (U+0020-007E, U+00A0-00FF + 10 extras) lacks a character of the title (romanised, never empty:
the id); a pspurp.json gets `title_ascii` (HOME menu, 8x8 ASCII font) whenever the title is not ASCII;
last_sync.json lines and the link's transfer label go through `launcher_safe`. An entry's `info` leaves out what the
launcher draws before it (the system's long name: `without_system`), "2003 · 58 MB" for RPG Maker, else the size.

## Library — `library.py`
- `Library(settings.library_path)`; `.games() -> list[GameRecord]` (sorted by title), `.get(id)`, `id in lib`.
  `with lib.staging():` imports made by this thread inside are temporary copies (rebuild / download again / locate
  files): `get` finds them, `games()` and library.json don't; importers add records with `register(rec)`;
  `drop_staged(id)` removes the copy's record.
- `GameRecord`: `id, title, folder, launcher_folder, kind, source, added, notes, disc_id, size_bytes,
  needs_rtp, report, audio_failed, rtp_added, icon_source, icon_box, system, rom, import_notes`; `.sys` (its
  `GameSystem`), `.experimental`; `kind` is the plain engine name ("RPG Maker 2003", "Game Boy Advance", "PICO-8"…); `.status -> GameStatus`
  (`READY` / `NEEDS_RTP` / `WARNINGS`; "Converting…" is the UI's own state while a job runs);
  `.compat -> CompatReport` (`.issues: [Issue(severity, code, message, files)]`, `.warnings`, `.total_bytes`).
- Paths for display: `lib.icon0_path(id)` (144x80 PNG), `lib.pic1_path(id)` (480x272), `lib.game_dir(id)`.
- Edit: `set_title(id, title)`, `set_notes(id, text)`, `set_icon(id, source, box=(x,y,w,h)|None)`,
  `set_background(id, source)`; `source` is a game-relative path or any image file (PNG/BMP/XYZ).
  `lib.pickable_images(id)` lists pickable pictures (title screens / covers first, per system);
  `lib.load_cover(id, source)` gives the PIL image for the crop box UI (`images.default_icon_box(size)`).
  `lib.engine_for(id)` = the player EBOOT the game is branded from.
- `remove(id)` (library only, never the card), `move_to(new_dir, progress, cancel) -> Library` (then store
  the new path in `Settings.library_dir`), `refresh(id)`.

## Add game — `importer.py`
- `import_game(path, lib, rtp_dir=settings.rtp_path, progress, cancel, auto_rtp=settings.auto_rtp) -> GameRecord` — folder, .zip,
  .7z, .rar, .lzh or installer .exe (never executed), or a single game file (ROM, `.p8`/`.p8.png`, Bitsy `.html`,
  `.love`, fused LÖVE `.exe`). Any system (`systems.detect`); the RPG Maker pipeline (audio, RTP, extensions) runs
  only for RPG Maker games, the other systems run their `prepare`. Raises `UnsupportedGameError` (XP/VX/VX Ace/MV/MZ,
  Unity…), `NoGameFoundError`, `ArchiveError`, `ToolMissingError`.
- `import_from_card(card_game, lib, progress, cancel) -> GameRecord` — add a game found on the memory stick:
  same pipeline minus `EBOOT.PBP` / `pspurp.json`, PSP-safe files kept as they are, saves become the first backup,
  title/icon/background taken from the EBOOT's PARAM.SFO / ICON0 / PIC1, no RTP needed.
- `fill_rtp_for(lib, id, rtp_dir, progress, cancel)` — after the user picks an RTP folder (for "Needs RTP").
- Lower level: `archives.extract`, `detect.detect_game`, `audio.convert_game_audio`, `rtp.fill_rtp`,
  `report.build_report`.

## Memory stick — `card.py`, `sync.py`
- `find_cards() -> list[Card]` (poll every few seconds); `card_from_path(folder)` for a manual pick;
  `looks_like_memory_stick(folder) -> (ok, reason)` to warn before using a picked folder.
  `Card.root, .label, .free_bytes, .total_bytes, .refresh()`.
- `scan_all_games(card.root) -> [CardGame]`: every game of a known system on the card (`PSP/GAME/*` and
  `PSP/GAME/PSPURP/games/*`): ours (`.managed`, has `pspurp.json` with a known `kind`) and hand-copied ones (RPG Maker:
  `RPG_RT.ldb` + `RPG_RT.lmt`; other systems: `systems.detect_card_folder`). Other homebrew is never listed or touched.
  `CardGame`: `game_id, title, path, manifest, in_pspurp, has_eboot, icon0_png, pic1_png` (from the folder's EBOOT),
  `ldb_sha` (fingerprint of RPG_RT.ldb / the ROM / game.bitsy), `size_bytes, system, rom, rom_path, card_root`,
  `.sys`, `save_files() -> [SaveFile]`, `saves()` (paths), `save_target(label)`.
  Title: manifest → EBOOT PARAM.SFO → `RPG_RT.ini GameTitle` → folder name. `scan_card()` = managed ones only.
- `match_library(lib, card_game) -> id | None`: manifest id, else same `RPG_RT.ldb` hash (title decides between
  several), else same title. `locate_game(lib, id, card.root)` = our live copy, else a hand-copied match, else a
  folder we emptied that still holds saves.
- `card_status(lib, card.root, layout) -> CardStatus`: `.games[id].state` is a `SyncState`
  (`SYNCED`, `NOT_ON_PSP`, `OUTDATED`; a hand-copied match shows `OUTDATED` with `.card_game.managed == False`),
  `.hand_copied {id: CardGame}`, `.only_on_psp: [CardGame]` (ours, no longer in the library),
  `.unmanaged: [CardGame]` (hand-copied, matching no library game), `.runtime_needed` / `.runtime_note` (RetroArch
  missing or outdated while a retro game of ours is on the card).
- `plan_sync(lib, card.root, layout, game_ids, remove_ids=()) -> SyncPlan`: `.actions` (`SyncAction.kind`:
  `COPY/UPDATE/REMOVE/LAUNCHER`, `.title`, `.bytes_to_write`, `.bytes_freed`, `.net_bytes`, `.headroom_bytes`,
  `.space_needed`, `.whole_game`, `.files_total`, `.adopt_from`), `.space_needed`, `.free_bytes`, `.fits`, `.is_empty`.
  A hand-copied folder of a library game is taken over: identical files are kept, only differing ones are written,
  nothing of the user's is deleted (its own EBOOT is replaced, or removed in the launcher layout). In the other
  layout the folder is first renamed into place (`adopt_from`; same card, no re-copy).
  Space: `space_needed(actions)` = net growth (written − replaced/removed) + the largest single copy-then-rename
  step (`headroom_bytes`: the biggest file replaced in place, or the whole game for a layout move).
- `run_sync(plan, progress, cancel) -> SyncResult`: `.done`, `.failed {title: message}`, `.cancelled`, `.eject_hint`.
  Saves (`Save*.lsd`) and folders without our `pspurp.json` are never deleted.

## Two-way sync — `twoway.py` (what the Sync dialog shows)
- `plan_two_way(lib, card.root, layout, remove_ids=()) -> TwoWayPlan`: `.items: [SyncItem]`, `.remove: [CardGame]`,
  `.free_bytes`, `.total_bytes`, `.is_empty`, `.get(key)`. `SyncItem`: `key` (library id or `card:<path>`), `title`,
  `game_id` ("" = not in the library), `card_game`, `state`, `icon_path` / `icon_png`,
  `game_action: Direction | None` (`TO_PSP` = copy/update/take over, `TO_PC` = add to the library), `game_label`,
  `game_bytes` (written), `game_net_bytes`, `game_headroom`, `game_files` / `game_files_total`, `whole_game`,
  `.space_needed`, `.game_detail()` ("Update 2 files · 8.6 MB (frees 8.1 MB)" / "Copy whole game · 182 MB"), `hand_copied`, `psp_saves` / `pc_saves: SaveSide | None` (`files, newest, count`), `pc_backup_id`,
  `save_action: Direction | None` (proposal), `save_clash` (both sides differ: the user may flip), `saves_with_game`
  (PSP-only game: saves come along when it is added), `save_note(direction)` plain words with both dates.
  Save clash rule: the side whose newest `Save*.lsd` was written last is proposed (set-wise, 2 s FAT tolerance,
  PSP wins a tie); identical sets need nothing.
- `Selection.proposed(plan)`: `.games {key: bool}`, `.saves {key: Direction | None}`; `selected_bytes(plan, sel)`
  (free space needed: net growth + one step of headroom, launcher included), `plan_fits(plan, sel)`,
  `suggest_unticks(plan, sel) -> [SyncItem]` (fewest, biggest-first PC → PSP games to untick so it fits; `[]` when
  unticking alone can't). A game added PSP → PC in a run is never copied back in the same run.
- `run_two_way(plan, sel, progress, cancel, lib=, mark_synced=True) -> TwoWayResult` (`.done [steps]`, `.failed`, `.cancelled`,
  `.added_ids`, `.eject_hint`). Order: saves PSP→PC (`backup_saves`), games PSP→PC (`import_from_card`), games
  PC→PSP (+ removals, `run_sync`), saves PC→PSP (the PSP saves are backed up first when they differ, then
  `restore_backup`). Saves are never deleted.

## Manage games on the card — `manage.py`
- `list_card_games(lib, card.root, layout) -> [CardEntry]`: every game PSPURP can see (ours + hand copies;
  other homebrew never), library games first. `CardEntry`: `card_game, title, size_bytes` (whole folder), `saves`,
  `game_id` (`""` = only on the PSP), `.in_library`, `.hand_copied`, `state` (`SYNCED` / `OUTDATED`), `icon_png`, `.path`, `.key`.
- `delete_card_game(card_game, card.root, lib=, backup_saves=True, keep_saves=False) -> DeleteResult`
  (`.freed_bytes, .saves_backed_up, .saves_kept, .moved_to_pc, .notes`). Refuses anything that isn't an RPG Maker
  game folder inside `PSP/GAME`, or is a link; never follows links; renames the folder to `*.pspurp-trash` first,
  then removes it (an interrupted delete never leaves a half game that looks whole).
- `move_to_pc(card_game, card.root, lib, progress, cancel) -> DeleteResult`: `import_from_card`, check the copy
  (same `RPG_RT.ldb`, saves became the first backup), then delete from the card; on any doubt nothing is deleted.
  Call `ctx.refresh_card()` afterwards so the card status is recomputed.

## Last-run logs from the PSP — `runlog.py` (`from pspurp.core import runlog`)
- Every player writes `lastrun.log` (format v1) into the game's folder on the card. Reading a card
  (`card_status_with_layout`, `list_card_games`; `plan_two_way` on a background thread after planning) copies it, plus the players' own logs
  (`native_log.txt`, `psp_log.txt`, `bitsy.log`, `EasyRPG-Player.log`, shared `players/pico8/pico.log` /
  `players/easyrpg/EasyRPG-Player.log` → the game that ran last on that player; size-capped) into
  `<library>/games/<id>/runlogs/<stamp>-<sha12>/`. Same content is stored once; the newest 5 runs stay.
  The card is only read, never changed. A game whose card logs have the same names, sizes and times as at the last
  read (`runlogs/card_seen.json`) is not read again.
- `parse(text|bytes) -> RunLog` (`header, title, mem, milestones, stats, errors, ooms, notes, has_exit, exit_reason,
  exit_t, leave`); `summarise(log) -> RunSummary` (`state` none/ok/crashed/error/oom, `message`, `fps_avg`,
  `mem_total_kb`, `.text` "error — …", `.chip`, `.failed`, `.details`). Garbage / truncated files never raise.
- `latest_runs(lib) -> {id: StoredRun}` (newest run of every game: `files {name: text}`, `summary`, `collected`,
  `full_text()`); `runs_for(lib, id)` (newest first), `latest_run(lib, id)`, `collect_from_status(lib, status)`.

## Saves — `saves.py`
- `backup_saves(lib, id, card_root) -> SaveBackup | None`, `backup_all(lib, card_root) -> BackupAll` (a dict id ->
  backup, game by game; `.failed`: id -> why that game's saves couldn't be backed up),
  `list_backups(lib, id)` (newest first; `.id, .label, .files, .created`; `files` are labels that may hold a
  sub-folder: `Save01.lsd`, `SAVEFILES/x.srm`, `cdata/x.p8d`, `save/slot1/run.sav`), `saves_on_card(lib, id, card_root)`.
  All of them also find a hand-copied folder of the game (`locate_game`); copies keep the files' own dates.
- `restore_conflicts(lib, id, backup_id, card_root) -> [names]` → confirm → `restore_backup(..., overwrite=names)`
  (only the agreed names are replaced: another save found at copy time raises `SavesConflict` again, nothing
  written; `overwrite=True` replaces any).
- `export_backup_zip(lib, id, backup_id, dest_zip)`, `delete_backup(lib, id, backup_id)`.

## Export — `export.py`
- `export_for_psp(lib, ids, dest, layout, as_zip=False, progress=, cancel=) -> Path` — `PSP/GAME/...` tree + READ-ME.txt.

## Controls — `engine_config.py`
- `EngineConfig.load(card_root)`; `.button_bindings() -> {action: [PSP button]}`; `.set_buttons(action, [buttons])`
  (`ValueError` on unknown/empty-for-required); `.reset_defaults()`; `.save(card_root)`.
  `ACTIONS` (action → plain label), `PSP_BUTTONS.values()` (button names). File: `PSP/GAME/EasyRPG/config.ini`,
  shared by all games.

## Updates — `updates.py`
- `check_for_updates() -> UpdateCheck` (never raises; `.error` when offline): `.app` / `.engine` are `Release`
  (`tag, name, notes, page_url, assets`), `.app_download` is the asset for this OS (open in browser, no auto-install).
- `download_engine_update(release, progress=, cancel=)` — stores the EBOOT in app data; games then show Outdated.

## itch.io — `itch.py`
Official API + public RSS/JSON only; everything takes an `http: Http` (urllib wrapper; tests pass fakes with
`get / post_form / stream`). Errors are `ItchError` (plain message, `.details`), `ItchAuthError` = sign in again.
- Browse: `SOURCES` / `SOURCES_BY_KEY` (`FeedSource.key/label/system/group/short/chip/url(page, all_platforms, filters)`; RPG Maker, retro
  (GB Studio, GBA, NES, NESmaker) and other systems (PICO-8, Bitsy, LÖVE)), `fetch_feed(source, page,
  all_platforms, http, filters) -> [ItchGame]` (36 per page, fewer = no more), `parse_feed(xml)`. Filters:
  `FeedFilters(windows_only, price, genre, tags, sort)` (hashable; `.active`, `.cleared()`, `to_dict/from_dict`),
  `feed_url(base_path, page, filters)` builds itch's canonical segment order (sort/price/genre/rest alphabetical);
  `ORDERS` = itch `SORTS` + `LOCAL_SORTS` (updated / price / title: popular feed, sorted locally). Feed items carry
  `created`/`updated` dates and `engines` (source keys). `discover_merge.MergedFeed(sources, filters)` merges one
  page per engine per round (`due()`, `add_page`, `fail`, `take_batch()`): de-duplicated by id/URL, sorted by date,
  price or title, or (popular/top) interleaved by normalised feed rank; batches append, never reshuffle;
  option tables `SORTS, PRICES, GENRES, POPULAR_TAGS` are the segments verified live; `slugify_tag(text)`.
  `ItchGame`: `url, title, cover_url, description, price_text, platforms, tags, game_id?, download_key_id?, owned`;
  props `.author, .is_free, .price_label, .has_windows, .browser_only` (HTML5 build only: EasyRPG web builds are
  downloadable too), `.downloadable, .availability` ("No Windows download").
- Engine pre-check: `zip_listing(url, http)` (one or two Range requests, `parse_zip_directory(tail, total)`),
  `precheck_upload(client, game, upload, url)` raises `UnsupportedGameError(msg, engine)` using
  `detect.engine_from_names / engine_message`; verdicts per game: `remember_verdict(game, engine)`,
  `verdict_for(game)`, `verdict_chip(engine)` (cache file `itch-engines.json`, `_v` = `VERDICTS_VERSION`; "Browser
  game" verdicts from before web exports were converted are dropped on load). Discover shows a browser-only game of
  the LÖVE / PICO-8 lists (or tags) as "Browser version – converted for PSP"; after a failed download the reason is
  shown once, in the warning box. `pick_uploads` falls back to the
  `type == "html"` zip when there is no Windows upload.
- itch.io's search page is never read (robots.txt): name lookups use the API search, then `game_index.search`.
- itch's own search (signed in): `ItchClient.search_games(query, page)` (`GET /search/games`, partial coverage) and
  `search_runnable(client, query, http, max_lookups=SEARCH_LOOKUPS, delay=SEARCH_LOOKUP_DELAY, cancel=) ->
  SearchResults(runnable, hidden, unchecked)`: each result's data.json tags (cache `itch-tags.json`), then the files
  itch scanned when the tags say nothing; `runnable_system(tags, uploads)` maps tags / files to a system ("" = none).
  Discover runs it beside the feed scan ("From itch.io search"); the feed scan of a search stops at
  `DiscoverPage.SEARCH_UP_TO` games ("Search further" adds as many) and pauses while the page is hidden.
- Covers: `cached_cover(url, http) -> Path | None` (disk cache in `paths.app_cache_dir()/itch-covers`); keep
  `COVER_WORKERS` (4) downloads at a time.
- Game id without sign-in: `resolve_game_id(game_url, http)` (public `<page>/data.json`).
- Details panel data (public only, no scraping): `game_info.game_info(url, http) -> GameInfo(screenshots, tags,
  authors[Author(name,url)], cover_image, links)` from data.json (`parse_game_data`); `more_by_developer(game, info,
  http)` reads the official `https://itch.io/games/by-<user>.xml` feed and keeps games whose data.json tags say RPG
  Pocket runs them (tags cached in `itch-tags.json`, at most `MORE_BY_LOOKUPS` lookups).
- Cover sizes: itch image URLs name their size (`/315x250%23c/`) and are signed per size, so no bigger cover can
  be requested; `image_size(url)`, `cover_pixels(w, h, dpr)`, `pick_cover_url(candidates, w, h)` choose among
  the URLs the sources give. Downloads in the UI go through `ui.download_queue.DownloadQueue` (ctx.downloads):
  one `download_and_import` at a time, waiting games kept in `itch-queue.json`.
- Sign in: `login_available()` (`ITCH_CLIENT_ID` / env `PSPURP_ITCH_CLIENT_ID`). UI thread: `srv = CallbackServer()`,
  `req = new_auth_request(srv.port)`, open `req.url` in the system browser; worker: `finish_login(srv, req, http,
  progress, cancel) -> ItchUser` (waits for `/callback`, checks state, exchanges the code with PKCE, saves the
  token 0600 via `save_token`). `load_token() / delete_token()`, `revoke_token(token)` on sign-out.
- `ItchClient(token, http)`: `.me() -> ItchUser(.name)`, `.owned_games() -> [ItchGame]` (owned-keys, paged),
  `.uploads(game_id, download_key_id) -> [Upload]`, `.download_url(upload, game_id, download_key_id)`.
  `pick_uploads(uploads, system="")` = usable uploads, best first, per system: `""` (RPG Maker / ROMs) suitable
  Windows archives (zip, 7z, rar, lzh, exe; no soundtracks/docs); `"love"` the .love file, then a Windows zip (fused
  .exe), then love.js; `"pico8"` carts (.p8 / .p8.png, zips of carts even of type other / sourcecode), then the
  browser version, and the PC versions (`is_pico8_native`: player + data.pod) only when nothing else exists.
  `guess_system(uploads, tags, hint)` (tags pico-8 / love2d, or itch's `launch_targets` engines / `pico8-cart`
  flavor on `Upload.engines / .flavors`). Picker wording: `upload_kind(u, system)`, `upload_platform_labels(u)`,
  `upload_date(u)` (`Upload.created_at`), `recommend_reason(u, system)`, `pick_hint(system)`.
- Download & add (jobs): `prepare_download(client, game, system="") -> DownloadPlan(.uploads, .system)` (resolves
  the id and reads the page's tags from data.json; refuses unowned paid games), then `download_and_import(client,
  game, upload, lib, rtp_dir, progress, cancel) -> GameRecord` (download 0..0.45, then the normal import pipeline;
  sets `rec.itch_url` + a "From itch.io" note). A zip whose listing is a PICO-8 PC version (data.pod, no carts) is
  swapped for the game's carts / browser upload before downloading (`rec.source` names the file used).
  `library_game_for(lib, game)` finds the record already added from that itch page.

## Game index — `game_index.py` (PSPURP's own list of itch.io games, no Qt)
- Server: shards on `INDEX_HOST` (R2), listed by `manifest_url()` (`<INDEX_HOST>/manifest.json`: version, day,
  per engine `url` (immutable name), `etag`, `count`, `complete`, plus the `delta` URL). A shard is fetched only when
  its etag differs from the local one; the delta (`<BASE_URL>/index/delta?since=<local day - 1>`, 410 = fetch every
  shard again) at most once a day (`DELTA_EVERY`). No manifest: local data stays; no local data either: the
  Worker's older `/index/status` + `/index/<engine>` (`shard_url`). `PSPURP_INDEX=<url>` points the manifest and the
  Worker there; `PSPURP_INDEX=off` turns syncing off (the test suite). TSV header `#v1`/`#v2\tid\tengine\tpath…`
  names the columns; `parse_tsv(text) -> [Row]`, `unpack(body)` handles multi-member gzip.
  Rows are keyed by `Row.key` (the lower-cased "user/slug" path).
- `GameIndex(root=None, url=None, clock=time.time)`: files under `app_cache_dir()/game-index` (one
  `<engine>.tsv.gz` per engine + `state.json`; deltas are appended to the shards as extra gzip members).
  `load()` reads them (no network); `sync(http, force=False) -> SyncResult(ok, available, message, downloaded,
  changed)` asks the server at most every `SYNC_EVERY` (30 min) and keeps old data on any failure.
  `default_index(load=True)` is the app-wide instance (Discover and `covers._search` share it).
- Engines → Discover sources: `Row.source_key` (`ENGINE_SOURCES`; rpg-maker by `rpgm`: 2000 → rm2000,
  2003 → rm2003, xp/vx/vxace/mv/mz → "" (never offered), unknown → `rpgmaker`, an opt-in source missing from
  `itch.DEFAULT_SOURCES`); `HIDDEN_ENGINES` (none now; Ren'Py maps to the experimental `renpy` source) are not downloaded.
- `/index/status` gives `engines[e].complete`; it is kept in `state.json` (`complete(source_key)`), and only
  complete engines serve list pages (an engine still filling would be a partial list); the search uses whatever
  is there and the footer adds "· still filling" (`summary(source_keys)`).
- Format v2 (`/index/status` "version": 2, header `#v2…`): `id` and `author` filled once the server enriched a
  game, plus `tags` (slugs, comma-joined), `shots`, `odd` ("tags:unity", "tags:godot+unity", "web-only";
  `odd_notes(odd, listed_as)` words them for Game details). A server version other than the stored one downloads
  every shard again once.
  Tags: `FeedFilters.tags` are matched locally (every tag), `tag_counts(source_keys, filters)` feeds Discover's
  "More tags" menu, and the search reads tags too (`tag_words`).
- Column `pop` (popularity rank: 1 = top, 100000+ = known only from a tag list, "" = unranked) makes Popular an
  index order (`INDEX_ORDERS` includes ""; unranked games after, recently updated first). Retro engines gba / nes /
  nesmaker map to the same source keys. `catch_up(http, engines)`: when the local copy is over an hour behind
  (`behind`), itch's newest feed of the engine's list (`feed_path`; `itch.feed_url(path, n, sort="newest")`)
  is read page by page until a known game appears, at most hourly per engine (`CATCH_UP_EVERY`); the new games
  are kept in `provisional.tsv.gz` as `Row.provisional` until a shard or delta brings them. Discover runs it after
  each sync for the selected engines.
- Queries: `can_serve(source_key, filters)` (complete engines only; orders `INDEX_ORDERS` = newest / updated / price / title, no tags, not
  "On sale"), `query(source_keys, filters, text="", order=None, page=0) -> [ItchGame]` (`page` ≥ 1: `PAGE_SIZE`
  per page, like a feed), `page(source_key, filters, n)`, `search(text, limit)` (title + author + description,
  accents/case ignored, every word, title matches first), `summary()` for the Discover footer.
  Games from the index have `from_index=True`: `prepare_download` reads their data.json first, and a missing page
  raises `ItchError(itch.GONE_MSG)`.
- Discover: `_pump` serves a list page from the index when `can_serve`, else the itch feed (popular / top rated /
  top sellers, On sale, tags, and GBA / NES / NESmaker always use feeds). While the index is ready and the filters
  allow it, the search box shows every index match at once (`DiscoverPage.INDEX_SEARCH_MAX` at most) instead of
  loading more feed pages.

## Translate — `translate/` (`from pspurp.core import translate`)
Fully automatic translation of a game into an EasyRPG language pack `Language/<Folder>/` (meta.ini + .po files,
exactly what the engine's language picker loads). No review step; every model stage runs on Opus.
- Languages: `translate.LANGUAGES` (`code → TargetLanguage(code, english, native, folder)`), `target_language(code)`
  raises `UnsupportedLanguageError` (plain message) for Chinese/Korean/etc. (the PSP build has no font for them).
  Latin, Greek, Cyrillic and Japanese work.
- Provider settings: `ProviderConfig.from_settings(settings)` / `.store(settings)` (`kind` = `"claude-code"` default,
  `"anthropic"`, `"openai-compatible"`; `model` ("" = default: `claude-opus-5-5` / `opus`), `base_url`, `effort`).
  Keys: `save_api_key(kind, key)`, `load_api_key(kind)`, `delete_api_key(kind)` (own 0600 file, never in settings.json,
  never logged). `find_claude()` → path or None (show the Claude Code option only when installed).
  `make_provider(cfg)` → provider (raises `ProviderError` with a plain message when something is missing).
- `estimate(game, code, provider, lib=lib) -> Estimate`: `units, to_translate, already_done, source_chars,
  script_tokens, whole_script_in_prompt, calls, input_tokens, cache_write_tokens, cache_read_tokens, output_tokens,
  cost_usd` (None for custom endpoints), `note` (e.g. Claude Code uses the user's plan). Fast (no network).
  Models each provider's real caching (prefix written once per run, read by every call; Claude Code's own
  ~3k-token preamble read + ~0.6k written per call), calibrated on a real run.
- Job: `translate_game(rec_or_id, code, provider, progress, cancel, lib=lib) -> TranslationResult`: `language, folder,
  files, total, translated, kept_original, problems` (plain notes on lines whose best attempt still breaks a rule),
  `usage` / `total_usage` (`Usage`: input/output/cache read/cache write tokens, calls, `.cost_usd()`), `cost_usd`,
  `encoding`, `encoding_pinned`. Refreshes the library entry, so sync/export carry `Language/` to the PSP.
  Cancel raises `Cancelled`; finished work is cached in `<library>/games/<id>/translations/<code>.json` and a re-run
  resumes (only unfinished lines are paid for). A game folder `Path` works too (cache in the app cache dir).
  Errors: `ProviderError` (`.retryable`: offline / busy / limit), `UnsupportedLanguageError`.
- Live cost ("At this pace: about $X total"): after every translated batch the job builds a `Projection`:
  `lines_done`, `lines_left`, `spent_usd` (this run), `spent_total_usd` (all runs for this game + language),
  `cost_per_line_usd`, `projected_total_usd`, `projected_run_usd` (the last three are None until 3 batches are
  done; the first batch's one-time prefix write is left out of the rate), `.text` ("At this pace: about $9.36
  total", "" while unknown). Two ways to get it: the progress `message` during translation is a
  `ProgressText` (a `str` subclass) whose `.projection` is the latest one (None before the first batch) — read
  it in the worker callback, because a Qt `str` signal drops the attribute; or pass
  `Options(on_projection=callback)` (called on the worker thread after every batch, including the last).
  Dollars are API list prices; with Claude Code the user's plan pays.
- `list_translations(rec_or_id, lib=lib) -> [InstalledTranslation(folder, name, code, description, path, files,
  made_by_pspurp)]`; `remove_translation(rec_or_id, folder, lib=lib)`.
- Stages (in `pipeline.py`): extract (`extract.py`, mirrors the engine's matching rules and its encoding choice) →
  bible (glossary, voices by face graphic, tone; chunked + per-scene summaries for very long games) → batches in
  story order with the rules + whole script + bible as the cached prefix → mechanical checks (control codes, 4 lines,
  width, PSP font glyphs, choice count, glossary names) with up to 2 fix rounds → editor review pass → .po writing.

## Your PSP and the modding wizard (psp_device.py, modding.py, library_match.py; research: docs/MODDING.md)
- `psp_device.read_device_report(card_root) -> DeviceReport | None` (PSP/GAME/PSPURP/device.json from the launcher:
  `.model` (`PspModel`: key 1000/2000/3000/street/go, `ram_mb`), `.firmware`, `.cfw_name`, `.cfw_family`
  (ark/pro/me/other/none), `.permanent` (True/False/None), `.modded`, `.emulator`); `parse_device_json(text)`.
- `psp_info(card_root) -> PspInfo(model, firmware, report, picked)`: the report, else the model picked by hand and
  remembered in the stick's PSP/PSPURP.JSON (`write_card_model(root, model, firmware)`).
- `detect_connection(card_root) -> Connection(kind usb|reader|unknown, product, detail, lun)`; `.title`
  ("PSP connected (USB)" / "Memory stick (card reader)"), `.guide_now`. Parsers: `parse_udev_properties`,
  `classify_linux`, `parse_windows_report`, `classify_windows`.
- Memory: `love_memory_verdict(image_bytes, model, eboot_memsize)`, `library_memory_warnings(lib, model)`.
- `modding.make_plan(model, (6, 61), report) -> Plan(kind, summary, downloads, notes)`; `Wizard` (steps, blocker,
  next/back, mark_prepared, verify); `download(asset)` (pinned URL + SHA-256); `stage(plan, card_root, archive,
  model, replace=False)` copies the installer to the stick (raises `StageConflict` before writing when a
  different file is in the way; `.bak` backups with replace=True) and writes PSP/GAME/PSPURP/staged.json.
- `library_match.match_game(itch_game, records) -> (record, "url"|"game_id"|"title")`, `link_to_itch(lib, rec, game)`.

## Command line — `cli.py` (`python -m pspurp sync|card`, no Qt)
- `pspurp sync [--dry-run] [--only ID,..] [--untick ID,..] [--remove ID,..] [--keep-pc-only ID,..] [--json] [--card PATH | --link] [--no-verify] [--force]`:
  the PSP page's sync without the window: reads the card into the shadow (`sync_core`), plans, starts from
  `Selection.proposed` and narrows it. IDs: library id, `PSP/GAME/X` for PSP-only games, or a unique title prefix.
  `--remove` = off the PSP this sync only (saves backed up, `psp_sync` restored after); `--keep-pc-only` also keeps it
  off later. Unticked games never push saves (PSP saves are still backed up to the PC). Refuses to run while the
  window is open (`other_app_running`, `--force`). Exit 0 ok, 1 error, 2 doesn't fit (`suggest_remove`, biggest card
  games not being synced, and `suggest_untick`), 3 items failed or the sync stopped. Dry runs write nothing to the
  card (not even the id). Over the link the plan carries `battery` {percent, charging, warning} from the hello
  (text: a `Warning:` line); a `battery.BatteryWatch` re-reads the hello every `BATTERY_POLL_S` and stops the run at
  `battery.STOP_PCT` on battery power (`stopped` in --json; `--ignore-battery` turns it off).
- `battery`: `low_warning` / `hello_warning` (<= 20 % not charging/ac: a warning, never a block), `too_low` (<= 5 %),
  `stop_message`, `BatteryWatch`. The window: `PendingChanges._battery_stop` on each hello during a sync (and at its
  start) cancels it like Stop, `SyncOutcome.stop_reason` → `make_summary(stop_reason=)`; the hub's `battery_note` and
  `SyncDialog.battery_warning()` show the warning.
  `low_warning(..., nbytes, wifi)` / `hello_warning(hello, nbytes)` (WiFi from the hello's `link_via`) also warn
  when a WiFi sync of nbytes needs more than the level above `STOP_PCT` (`wifi_need_pct`: `WIFI_BPS`,
  `WIFI_DRAIN_PCT_PER_MIN`); `PspStatus.wifi` feeds the hub's note.
- `self_files`: `rank(path)` / `is_self(path)`: PSPURP's own card files (link 1, launcher boot files incl. pending/ 2,
  menu PRX 3, plugin lists 4). The shadow replay writes them last in that order and never frees them first
  (`free_first`); `psplink_transfer` sends them (and `PushItem.verify` items) with PF_READBACK, never PF_DIRECT.
- `pspurp card [--json]`: `manage.list_card_games` with sizes and state. Card: `--card PATH`, else the link when the
  PSP is on USB as PSPLink (`psp_link.usb_mode() == "link"`, hello from host0), else the only mounted stick.

## Misc
- `report.human_size(bytes)`, `version.APP_VERSION`, `paths.engine_eboot()`, `audio.find_ffmpeg()` (None → tell user).

## Launch protocol names
- Launch files: `pspurp-launch.txt` next to a player EBOOT (per-game layout). Players send `pspurp-return=<reason>`
  to the launcher, which accepts only that tag.
- `pspurp.plan_base` drops files of ours a re-installed player no longer ships (unchanged ones only; `BasePlan.remove`).
