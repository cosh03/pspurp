# Changelog

All notable changes to the PSPURP desktop app. The format follows [Keep a Changelog](https://keepachangelog.com/);
versions follow [Semantic Versioning](https://semver.org/). PSP player changes are listed here when a new build is
bundled; their own histories live in their repositories. Engine-only updates are published as `engine-N` releases.

## [Unreleased]

### Added
- Discover's **Popular** order comes from the game index too (Top rated, Top sellers and On sale still come from
  itch.io), the Game Boy Advance, NES and NESmaker lists can come from it, and games published on itch.io in the
  last few hours show up from itch's newest list until the index has them.
- The game index is downloaded from its own file host (a manifest plus one file per engine, fetched only when it
  changed); the daily update still comes from the PSPURP server.
- **Tags from the game index**: Discover's tag chips filter locally when the index serves the list (every tag
  must match), a "More tags" menu lists every tag of the chosen engines' games, most used first, with a search
  box, and the search box finds games by tag. Game details show the tags straight away, plus a short note when
  itch's engine label looks wrong (e.g. its tags say Unity) or there's only a browser version.
- **Game updates**: games you downloaded from itch.io get an “Update available” mark when the developer puts up a
  newer version. The game's details say what changed (file, date, size) and have an Update button; the Library's
  More menu checks all your itch.io games and updates them all. Updating keeps your saves, controls, notes, cover,
  lists and translations, and the next sync puts the new version on the PSP. PSPURP looks quietly once a day (Settings
  › Updates), asking itch.io only about games whose page changed since; bought games use your download keys.
- **PSP sync status without the PSP**: with nothing plugged in, the PSP page and the sidebar say whether the PSP
  matches your library since the last sync (“Up to date with your PSP”) or what the next sync brings (new games,
  updates, the launcher and players, newer saves from the PC).
- **Game controls view** in the controls editor: every control the game expects (named on its itch.io page,
  found in its code, or asked for while you played on the PSP) with the PSP button sending it now, and a warning
  for the ones no button sends. Double-click one to give it a button (or the whole d-pad). The game's details say
  how many game controls aren't mapped. The PSP's HOME-menu Controls page and the launcher's details editor have
  the same list: press Select to switch between it and the button map.
- **Game index**: Discover reads PSPURP's own list of itch.io games for the Newest, Recently updated, Price and
  Title orders, and the search box finds every matching game of the chosen engines at once (accents ignored).
  Popular, Top rated, Top sellers, On sale and tags still come straight from itch.io's lists, and everything works
  as before when the index can't be reached. The footer says how many games the index holds and when it was
  updated.
- **RPG Maker (version unknown)** engine in Discover: RPG Maker games with no version tag. Off unless you tick it,
  since some of them are MV/MZ games the PSP can't run. Games tagged XP, VX, VX Ace, MV or MZ are never listed.

### Changed
- Before downloading a game found through the index, PSPURP checks its itch.io page still exists ("This game is
  no longer on itch.io" otherwise).
- Matching your games to itch.io no longer reads itch.io's search page; it uses itch's API and the game index.

### Fixed
- Picking a tag in Discover no longer loads a dozen itch.io lists: tags are matched in the game index only (a
  note says when tags are still loading or an engine isn't in the index yet).

## [0.4.1] — 2026-12-03

### Fixed
- **PSP shutting down on wake from sleep** after quitting a game, after a sync or after an update restart while USB
  auto connect was on. Auto connect now only watches the cable; the USB storage modules load only when the PSP
  actually connects, and USB is stopped cleanly before every restart and around sleep.
- The HOME-menu plugin recognises the launcher however it was started, so it no longer treats the launcher as a
  game after a start from somewhere other than the XMB.
- A remote command from the PC app (such as *Open memory stick*) that was already handled is no longer run again
  by a launcher started later.
- itch.io matching finds games the itch API search misses, and checks each engine signal on its own (a LÖVE game
  with HTML5 and Windows uploads now matches on "Made with LÖVE").

### Changed
- Launcher updates are copied through `PSP/PSPURP/pending`; after a sync the launcher restarts only when PSPURP
  itself changed (launcher, HOME-menu plugin or plugin lists), otherwise it just reads the library again. An
  update identical to the running launcher is dropped without a restart.
- Faster sync preparation: run logs are read only when they changed, and collected in the background.
- The PSP item in the sidebar shows *Plugged in · not opened* while USB storage is on but the memory stick isn't
  opened yet, and keeps the PSP icon when its storage is open.
- Shared game lists pick up itch.io links added to your library later (including *Link to itch.io page…*).
- Settings: the controls presets buttons sit in two rows, so the page fits the smallest window without scrolling
  sideways.

## [0.4.0] — 2026-12-03

### Added
- **New PSPURP logo:** a pixel phoenix app icon, with matching branding in the app, the launcher header, the splash
  and the XMB art.
- **Controls:** per-game controls for every engine, with built-in presets and an *Auto* preset found by scanning
  the game (and its itch page) at import. Edit them in the desktop app, in the launcher's game details, or in-game
  from the HOME menu (changes apply live, no restart). Presets saved on the PSP come back at two-way sync;
  RetroArch games get per-game remaps. **Public presets** for itch.io games can be shared and picked up in
  Community, in the editor and right after *Get* in Discover.
- **PSP button** in the sidebar: shows the PSP's state (Not connected / Connected · battery / Plugged in) and opens
  its memory stick over the developer link; Eject sends the PSP back to the launcher. *Connect to PC* is back on
  in the launcher.
- **itch.io auto-matching** for games added by hand (tags, "Made with" and files decide the engine), and
  *Link to itch.io page…* on any game.
- **Liked lists** in Game lists; shared lists now **update automatically** (with retry when offline).
- **Free up space on PC** (keep only the PSP version, or keep a game only on the card and get the files back later)
  and **Backups**: settings & progress or complete, a weekly automatic backup and one before every update, restore.
- EasyRPG engine updates `engine-9` (per-game button remapping, file I/O fix) and `engine-10` (live controls)
  through the app's engine update.

### Changed
- The update check also asks GitHub for `/releases/latest`, so a new release is found even while the release
  list still lags behind.
- Bundled players and the launcher / HOME menu updated for controls and the new logo.
- The recommended layout (one PSPURP icon with game covers) is now the default and listed first.
- TIC-80 is faster: a Lua memory allocator for small objects, hardware blits for carts that draw per scanline or
  border, and continuous sound when a cart runs below 60 ticks a second.
- Clearer eject hint on the launcher's Connected-to-PC screen.

### Fixed
- Games no longer show a Crashed/Error badge for a failure recorded by an older player build; reading the card
  leaves run logs alone during a sync.
- TIC-80: sound at 24000 Hz fixes the abort that ended every cart after 1–2 minutes.
- HOME menu finds the PICO-8, AGS and EasyRPG players reliably; LÖVE reports the keys a game polls that no PSP
  button sends.

## [0.3.0] — 2026-12-02

### Added
- **New engines:** PICO-8 (FAKE-08 port), Bitsy (native player), GBA/GB/GBC/NES through RetroArch 1.21.0 with cores
  that return to PSPURP, TIC-80 (Lua carts), LÖVE (experimental, 2D; a second player with love.physics over
  Box2D 2.3.2) and Adventure Game Studio (experimental, AGS 3.6.3 port with a GE renderer).
- **PSPURP cover launcher** layout: one XMB icon, covers, filters, sorting, grid view, interface sounds; every game
  returns to it on quit; post-sync summary; *Connect to PC* from the launcher.
- **PSPURP menu** on HOME: a CFW game plugin (PRO / ME / ARK) with brightness, volume, battery, screen mode and
  *Back to PSPURP*; also registered for the XMB.
- **Your PSP** panel and **modding wizard**: model/firmware detection, ARK-5 (FasterARK) + CustomIPL or Infinity 2
  steps, installers fetched from the projects' own releases (pinned, checksum-verified).
- **Translator:** automatic EasyRPG language packs for RPG Maker games (Anthropic API, Claude Code, or a custom
  endpoint), with a game glossary, control codes kept, line-length checks and live cost projection.
- RPG Maker engine: quick save (Select + R), single autosave slot, analog stick movement, out-of-memory handling.
- Imports: browser (HTML5) builds of PICO-8, love.js, TIC-80 and Bitsy games; `.tar.*` archives; AGS data taken out
  of Windows executables and its sprite file repacked for the PSP; LÖVE pictures and sounds prepared for the card.
- Discover: one merged list over selectable engines, itch tag feeds per engine, background download queue, download
  sizes, "More by this developer", engine pre-check before downloading.
- Sync: size check and repair of damaged card files, card health check with fsck / chkdsk, *Keep on PC only*,
  *Manage games on the memory stick*, hand-installed copies taken over, faster eject.
- `lastrun.log` from each game is copied back at sync and its summary shown on the game page.
- Pixel-art theme (dark default, light option) shared with the launcher and the HOME menu.
- RTP packs download themselves when a game needs them; first-run guide.
- Community: shared game lists with likes, chat and forum, and a Support page, on pspurp.quire-studio.com.
- Docs: user guide, modding guide, engine compatibility list, contributing guide and THIRD_PARTY.md with the
  source of every bundled binary.

### Changed
- Renamed from *RPG Pocket* to **PSPURP** (PSP Ultimate Revival Project): Python package `pspurp`, data folder,
  memory stick folders. Old data and card folders are migrated on first start.
- The old text-list launcher layout was removed; the choice is now one icon per game or the cover launcher.
- All PSP players use 64 MB of RAM on 64 MB models (MEMSIZE=1) and quit through one exit path:
  L + R + Start returns to the launcher, HOME → Yes goes to the XMB.

### Fixed
- Many hardware-only PSP crashes found with real-console testing (unaligned reads in TIC-80 and AGS, import-table
  errors, heap fragmentation, sleep/resume), and the AGS managed-object slot leak that ran games out of memory.
- Release builds keep Qt's network, WebSocket and TLS modules (needed by the community chat); the self-test checks them.

## [0.2.0] — 2026-11-28

### Added
- **Discover** page for itch.io: RPG Maker 2000/2003 and EasyRPG feeds, infinite scroll, filters (order, price,
  genre, tags), engine pre-check, EasyRPG browser builds.
- itch.io sign-in (OAuth with PKCE, loopback redirect): *Download & add* for free and owned games, *Your itch games*.
- Two-way sync and PSP library auto-detection; per-memory-stick layout stored on the stick.

## [0.1.3] — 2026-11-28

### Added
- Memory Stick page opens plugged-in sticks that aren't mounted, and ejects them (Linux).

## [0.1.2] — 2026-11-28

### Added
- Crash log.

### Fixed
- Safer job release; leftovers of a crashed import are cleared.

## [0.1.1] — 2026-11-28

### Fixed
- Safer sync, saves follow layout switches, odd game names, memory stick warnings.

## [0.1.0] — 2026-11-28

### Added
- First release: import RPG Maker 2000/2003 games (folders, archives, installers), convert music and check images
  for the PSP, RTP filling, per-game EBOOTs with icons, memory stick sync, save backups, export for PSP, update
  check, Windows exe and Linux AppImage built by CI.

[Unreleased]: https://github.com/cosh03/pspurp/compare/v0.4.0...HEAD
[0.4.0]: https://github.com/cosh03/pspurp/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/cosh03/pspurp/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/cosh03/pspurp/compare/v0.1.3...v0.2.0
[0.1.3]: https://github.com/cosh03/pspurp/compare/v0.1.2...v0.1.3
[0.1.2]: https://github.com/cosh03/pspurp/compare/v0.1.1...v0.1.2
[0.1.1]: https://github.com/cosh03/pspurp/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/cosh03/pspurp/releases/tag/v0.1.0
