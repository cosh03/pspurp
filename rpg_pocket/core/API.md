# RPG Pocket core API (for the Qt UI)

Everything is importable from `rpg_pocket.core` (no Qt inside). Errors are `RPGPocketError`
subclasses whose `str()` is a plain-language message ready to show. Long jobs take
`progress(fraction: float, message: str)` (fraction in 0..1, or -1 = indeterminate) and a
`CancelToken` (`token.cancel()` from the UI thread; the job raises `Cancelled`). Run jobs on a QThread;
progress callbacks arrive on that worker thread.

## Settings — `settings.py`
- `Settings.load() / .save()` — JSON in the app data dir (`paths.app_data_dir()`; env `RPG_POCKET_HOME` overrides).
  Fields: `layout: Layout` (`Layout.PER_GAME` default / `Layout.LAUNCHER`), `library_dir`, `rtp_dir` (a folder the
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
  nothing_to_do, failed)`.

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
- `import_game(path, lib, rtp_dir=settings.rtp_path, progress, cancel, auto_rtp=settings.auto_rtp) -> GameRecord` — folder, .zip,
  .7z, .rar, .lzh or installer .exe (never executed). Raises `UnsupportedGameError` (XP/VX/VX Ace/MV/MZ),
  `NoGameFoundError`, `ArchiveError`, `ToolMissingError`.
- `import_from_card(card_game, lib, progress, cancel) -> GameRecord` — add a game found on the memory stick:
  same pipeline minus `EBOOT.PBP` / `rpgpocket.json`, PSP-safe files kept as they are, saves become the first backup,
  title/icon/background taken from the EBOOT's PARAM.SFO / ICON0 / PIC1, no RTP needed.
- `fill_rtp_for(lib, id, rtp_dir, progress, cancel)` — after the user picks an RTP folder (for "Needs RTP").
- Lower level: `archives.extract`, `detect.detect_game`, `audio.convert_game_audio`, `rtp.fill_rtp`,
  `report.build_report`.

## Memory stick — `card.py`, `sync.py`
- `find_cards() -> list[Card]` (poll every few seconds); `card_from_path(folder)` for a manual pick;
  `looks_like_memory_stick(folder) -> (ok, reason)` to warn before using a picked folder.
  `Card.root, .label, .free_bytes, .total_bytes, .refresh()`.
- `scan_all_games(card.root) -> [CardGame]`: every RPG Maker 2000/2003 game on the card (`PSP/GAME/*` and
  `PSP/GAME/RPGPocket/*`): ours (`.managed`, has `rpgpocket.json`) and hand-copied ones (`RPG_RT.ldb` + `RPG_RT.lmt`
  next to an `EBOOT.PBP` or not). Other homebrew is never listed or touched. `CardGame`: `game_id, title, path,
  manifest, in_launcher, has_eboot, icon0_png, pic1_png` (from the folder's EBOOT), `ldb_sha, size_bytes, saves()`.
  Title: manifest → EBOOT PARAM.SFO → `RPG_RT.ini GameTitle` → folder name. `scan_card()` = managed ones only.
- `match_library(lib, card_game) -> id | None`: manifest id, else same `RPG_RT.ldb` hash (title decides between
  several), else same title. `locate_game(lib, id, card.root)` = our live copy, else a hand-copied match, else a
  folder we emptied that still holds saves.
- `card_status(lib, card.root, layout) -> CardStatus`: `.games[id].state` is a `SyncState`
  (`SYNCED`, `NOT_ON_PSP`, `OUTDATED`; a hand-copied match shows `OUTDATED` with `.card_game.managed == False`),
  `.hand_copied {id: CardGame}`, `.only_on_psp: [CardGame]` (ours, no longer in the library),
  `.unmanaged: [CardGame]` (hand-copied, matching no library game).
- `plan_sync(lib, card.root, layout, game_ids, remove_ids=()) -> SyncPlan`: `.actions` (`SyncAction.kind`:
  `COPY/UPDATE/REMOVE/LAUNCHER`, `.title`, `.bytes_to_write`, `.bytes_freed`, `.net_bytes`, `.headroom_bytes`,
  `.space_needed`, `.whole_game`, `.files_total`, `.adopt_from`), `.space_needed`, `.free_bytes`, `.fits`, `.is_empty`.
  A hand-copied folder of a library game is taken over: identical files are kept, only differing ones are written,
  nothing of the user's is deleted (its own EBOOT is replaced, or removed in the launcher layout). In the other
  layout the folder is first renamed into place (`adopt_from`; same card, no re-copy).
  Space: `space_needed(actions)` = net growth (written − replaced/removed) + the largest single copy-then-rename
  step (`headroom_bytes`: the biggest file replaced in place, or the whole game for a layout move).
- `run_sync(plan, progress, cancel) -> SyncResult`: `.done`, `.failed {title: message}`, `.cancelled`, `.eject_hint`.
  Saves (`Save*.lsd`) and folders without our `rpgpocket.json` are never deleted.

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
- `run_two_way(plan, sel, progress, cancel, lib=) -> TwoWayResult` (`.done [steps]`, `.failed`, `.cancelled`,
  `.added_ids`, `.eject_hint`). Order: saves PSP→PC (`backup_saves`), games PSP→PC (`import_from_card`), games
  PC→PSP (+ removals, `run_sync`), saves PC→PSP (the PSP saves are backed up first when they differ, then
  `restore_backup`). Saves are never deleted.

## Manage games on the card — `manage.py`
- `list_card_games(lib, card.root, layout) -> [CardEntry]`: every game RPG Pocket can see (ours + hand copies;
  other homebrew never), library games first. `CardEntry`: `card_game, title, size_bytes` (whole folder), `saves`,
  `game_id` (`""` = only on the PSP), `.in_library`, `.hand_copied`, `state` (`SYNCED` / `OUTDATED`), `icon_png`, `.path`, `.key`.
- `delete_card_game(card_game, card.root, lib=, backup_saves=True, keep_saves=False) -> DeleteResult`
  (`.freed_bytes, .saves_backed_up, .saves_kept, .moved_to_pc, .notes`). Refuses anything that isn't an RPG Maker
  game folder inside `PSP/GAME`, or is a link; never follows links; renames the folder to `*.rpgp-trash` first,
  then removes it (an interrupted delete never leaves a half game that looks whole).
- `move_to_pc(card_game, card.root, lib, progress, cancel) -> DeleteResult`: `import_from_card`, check the copy
  (same `RPG_RT.ldb`, saves became the first backup), then delete from the card; on any doubt nothing is deleted.
  Call `ctx.refresh_card()` afterwards so the card status is recomputed.

## Saves — `saves.py`
- `backup_saves(lib, id, card_root) -> SaveBackup | None`, `backup_all(lib, card_root)`,
  `list_backups(lib, id)` (newest first; `.id, .label, .files, .created`), `saves_on_card(lib, id, card_root)`.
  All of them also find a hand-copied folder of the game (`locate_game`); copies keep the files' own dates.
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
- Browse: `SOURCES` (`FeedSource.key/label/url(page, all_platforms, filters)`), `fetch_feed(source, page,
  all_platforms, http, filters) -> [ItchGame]` (36 per page, fewer = no more), `parse_feed(xml)`. Filters:
  `FeedFilters(windows_only, price, genre, tags, sort)` (hashable; `.active`, `.cleared()`, `to_dict/from_dict`),
  `feed_url(base_path, page, filters)` builds itch's canonical segment order (sort/price/genre/rest alphabetical);
  option tables `SORTS, PRICES, GENRES, POPULAR_TAGS` are the segments verified live; `slugify_tag(text)`.
  `ItchGame`: `url, title, cover_url, description, price_text, platforms, tags, game_id?, download_key_id?, owned`;
  props `.author, .is_free, .price_label, .has_windows, .browser_only` (HTML5 build only: EasyRPG web builds are
  downloadable too), `.downloadable, .availability` ("No Windows download").
- Engine pre-check: `zip_listing(url, http)` (one or two Range requests, `parse_zip_directory(tail, total)`),
  `precheck_upload(client, game, upload, url)` raises `UnsupportedGameError(msg, engine)` using
  `detect.engine_from_names / engine_message`; verdicts per game: `remember_verdict(game, engine)`,
  `verdict_for(game)`, `verdict_chip(engine)` (cache file `itch-engines.json`). `pick_uploads` falls back to the
  `type == "html"` zip when there is no Windows upload.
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

## Translate — `translate/` (`from rpg_pocket.core import translate`)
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
  made_by_rpg_pocket)]`; `remove_translation(rec_or_id, folder, lib=lib)`.
- Stages (in `pipeline.py`): extract (`extract.py`, mirrors the engine's matching rules and its encoding choice) →
  bible (glossary, voices by face graphic, tone; chunked + per-scene summaries for very long games) → batches in
  story order with the rules + whole script + bible as the cached prefix → mechanical checks (control codes, 4 lines,
  width, PSP font glyphs, choice count, glossary names) with up to 2 fix rounds → editor review pass → .po writing.

## Misc
- `report.human_size(bytes)`, `version.APP_VERSION`, `paths.engine_eboot()`, `audio.find_ffmpeg()` (None → tell user).
