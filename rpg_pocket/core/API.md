# RPG Pocket core API (for the Qt UI)

Everything is importable from `rpg_pocket.core` (no Qt inside). Errors are `RPGPocketError`
subclasses whose `str()` is a plain-language message ready to show. Long jobs take
`progress(fraction: float, message: str)` (fraction in 0..1, or -1 = indeterminate) and a
`CancelToken` (`token.cancel()` from the UI thread; the job raises `Cancelled`). Run jobs on a QThread;
progress callbacks arrive on that worker thread.

## Settings — `settings.py`
- `Settings.load() / .save()` — JSON in the app data dir (`paths.app_data_dir()`; env `RPG_POCKET_HOME` overrides).
  Fields: `layout: Layout` (`Layout.PER_GAME` default / `Layout.LAUNCHER`), `library_dir`, `rtp_dir`,
  `check_updates`, `last_card`. The itch.io token lives in its own file (`itch.token_file()`), not here. Helpers: `.library_path`, `.rtp_path`.
- `rtp.looks_like_rtp(folder)` — validate a picked RTP folder.

## Library — `library.py`
- `Library(settings.library_path)`; `.games() -> list[GameRecord]` (sorted by title), `.get(id)`, `id in lib`.
- `GameRecord`: `id, title, folder, launcher_folder, kind, source, added, notes, disc_id, size_bytes,
  needs_rtp, report, audio_failed, rtp_added, icon_source, icon_box`; `.status -> GameStatus`
  (`READY` / `NEEDS_RTP` / `WARNINGS`; "Converting…" is the UI's own state while a job runs);
  `.compat -> CompatReport` (`.issues: [Issue(severity, code, message, files)]`, `.warnings`, `.total_bytes`).
- Paths for display: `lib.icon0_path(id)` (144x80 PNG), `lib.pic1_path(id)` (480x272), `lib.game_dir(id)`.
- Edit: `set_title(id, title)`, `set_notes(id, text)`, `set_icon(id, source, box=(x,y,w,h)|None)`,
  `set_background(id, source)`; `source` is a game-relative path or any image file (PNG/BMP/XYZ).
  `images.list_game_images(lib.game_dir(id))` lists pickable pictures (title screens first);
  `images.load_image(path)` gives a PIL image for the crop box UI (`images.default_icon_box(size)`).
- `remove(id)` (library only, never the card), `move_to(new_dir, progress, cancel) -> Library` (then store
  the new path in `Settings.library_dir`), `refresh(id)`.

## Add game — `importer.py`
- `import_game(path, lib, rtp_dir=settings.rtp_path, progress, cancel) -> GameRecord` — folder, .zip,
  .7z, .rar, .lzh or installer .exe (never executed). Raises `UnsupportedGameError` (XP/VX/VX Ace/MV/MZ),
  `NoGameFoundError`, `ArchiveError`, `ToolMissingError`.
- `fill_rtp_for(lib, id, rtp_dir, progress, cancel)` — after the user picks an RTP folder (for "Needs RTP").
- Lower level: `archives.extract`, `detect.detect_game`, `audio.convert_game_audio`, `rtp.fill_rtp`,
  `report.build_report`.

## Memory stick — `card.py`, `sync.py`
- `find_cards() -> list[Card]` (poll every few seconds); `card_from_path(folder)` for a manual pick;
  `looks_like_memory_stick(folder) -> (ok, reason)` to warn before using a picked folder.
  `Card.root, .label, .free_bytes, .total_bytes, .refresh()`.
- `card_status(lib, card.root, layout) -> CardStatus`: `.games[id].state` is a `SyncState`
  (`SYNCED`, `NOT_ON_PSP`, `OUTDATED`), `.only_on_psp: [CardGame]` (`game_id, title, path, saves()`).
- `plan_sync(lib, card.root, layout, game_ids, remove_ids=()) -> SyncPlan`: `.actions` (`SyncAction.kind`:
  `COPY/UPDATE/REMOVE/LAUNCHER`, `.title`, `.bytes_to_write`), `.space_needed`, `.free_bytes`, `.fits`, `.is_empty`.
- `run_sync(plan, progress, cancel) -> SyncResult`: `.done`, `.failed {title: message}`, `.cancelled`, `.eject_hint`.
  Saves (`Save*.lsd`) and folders without our `rpgpocket.json` are never deleted.

## Saves — `saves.py`
- `backup_saves(lib, id, card_root) -> SaveBackup | None`, `backup_all(lib, card_root)`,
  `list_backups(lib, id)` (newest first; `.id, .label, .files, .created`), `saves_on_card(lib, id, card_root)`.
- `restore_conflicts(lib, id, backup_id, card_root) -> [names]` → confirm → `restore_backup(..., overwrite=True)`.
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
- Browse: `SOURCES` (`FeedSource.key/label/url(page, all_platforms)`), `fetch_feed(source, page, all_platforms, http)
  -> [ItchGame]` (36 per page, empty = no more), `parse_feed(xml)`. `ItchGame`: `url, title, cover_url, description,
  price_text, platforms, tags, game_id?, download_key_id?, owned`; props `.author, .is_free, .price_label,
  .has_windows, .browser_only, .availability` ("Plays in browser only" / "No Windows download").
- Covers: `cached_cover(url, http) -> Path | None` (disk cache in `paths.app_cache_dir()/itch-covers`); keep
  `COVER_WORKERS` (4) downloads at a time.
- Game id without sign-in: `resolve_game_id(game_url, http)` (public `<page>/data.json`).
- Sign in: `login_available()` (`ITCH_CLIENT_ID` / env `RPGP_ITCH_CLIENT_ID`). UI thread: `srv = CallbackServer()`,
  `req = new_auth_request(srv.port)`, open `req.url` in the system browser; worker: `finish_login(srv, req, http,
  progress, cancel) -> ItchUser` (waits for `/callback`, checks state, exchanges the code with PKCE, saves the
  token 0600 via `save_token`). `load_token() / delete_token()`, `revoke_token(token)` on sign-out.
- `ItchClient(token, http)`: `.me() -> ItchUser(.name)`, `.owned_games() -> [ItchGame]` (owned-keys, paged),
  `.uploads(game_id, download_key_id) -> [Upload]`, `.download_url(upload, game_id, download_key_id)`.
  `pick_uploads(uploads)` = suitable Windows archives, best first (zip, 7z, rar, lzh, exe; no soundtracks/docs).
- Download & add (jobs): `prepare_download(client, game) -> DownloadPlan(.uploads)` (resolves the id; refuses
  unowned paid games), then `download_and_import(client, game, upload, lib, rtp_dir, progress, cancel) -> GameRecord`
  (download 0..0.45, then the normal import pipeline; sets `rec.itch_url` + a "From itch.io" note).
  `library_game_for(lib, game)` finds the record already added from that itch page.

## Misc
- `report.human_size(bytes)`, `version.APP_VERSION`, `paths.engine_eboot()`, `audio.find_ffmpeg()` (None → tell user).
