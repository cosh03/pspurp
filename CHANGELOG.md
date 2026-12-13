# Changelog

All notable changes to the PSPURP desktop app. The format follows [Keep a Changelog](https://keepachangelog.com/);
versions follow [Semantic Versioning](https://semver.org/). PSP player changes are listed here when a new build is
bundled; their own histories live in their repositories. Engine-only updates are published as `engine-N` releases.

## [Unreleased]

### Added
- Settings has a row of jump chips at the top (PSP · Library · RPG Maker · Look · Updates · itch.io · Translation · Controls · About); the section in view is lit.
- Right-clicking one game in the Library offers "Sync to PSP" and, last, "Remove from library…", like the menu for several games.
- The game page's picture row has "From itch.io…" next to "Choose a file…", for the game's itch.io cover and screenshots.
- Dragging a file over the window shows "Drop to add to your library" straight away.
- PSP page: "Set model…" in Details when the PSP didn't say which model it is (saved on the memory stick); a card reader's memory stick that wasn't opened shows "Found <drive>, not opened" with an Open button; "Choose memory stick folder…" stays in the More menu after the first connection.
- Saves over the link says why one game can't be backed up or restored there, with an "Open as USB drive" button (over WiFi: it needs the cable).

### Changed
- Radio buttons are round pixel circles with a dot, and ticked boxes get a pixel tick, so "pick one" and "pick any" no longer look alike. Bold text uses plain bold instead of semi-bold, which some Linux fonts drew as bold italic.
- Every dialog opens with a title and a short grey line saying what it's for, and puts Cancel/Close on the left and its main button on the right. Naming boxes (new list, rename, copy, category, presets, roadmap items) look the same and keep the main button greyed out while the name is empty.
- Sidebar order: Library, Discover, Game lists, PSP, Saves, then Community, Support and Settings at the bottom.
- Wherever you need to sign in to itch.io or join the community, one line and a button do it right there instead of sending you to another page.
- The RPG Maker buttons card is gone: Controls presets has an "RPG Maker default", written to EasyRPG's settings on the memory stick at the next sync. Buttons already saved on the stick (or set in EasyRPG's own menu) come back as a preset and become that default.
- The Support card no longer says "DONATION LINKS COMING SOON": without donation links from the server, "Support PSPURP on itch.io" opens cosh03.itch.io/pspurp (pay what you want). "Support the developer" in Discover has a coin icon, so the only heart is Like.
- Library: a card whose PSP copy is old says "Sync needed" instead of "Update", so it isn't mixed up with the itch.io "New version" chip. A memory stick with no games says "No games on this memory stick".
- Rebuilds no longer end with a "Rebuild finished" box: a note under the pages says what was rebuilt (Details… when something failed), and a plain success goes away by itself.
- The game page's "How it looks on the PSP" draws the game as a cover in the PSPURP launcher with the launcher layout; with one icon per game it draws the XMB, and a caption says which.
- The part that runs games on the PSP is called the "player" everywhere (Updates, Settings, LÖVE notes, the user guide); "engine" means the tool a game was made with.
- The welcome guide's first page fits without scrolling (shorter copy, the supported systems as chips). Translate's main button says "Translate", and its "Set up…" opens Settings at the Translation card.
- PSP page: the More menu only lists what works now (Start a game, Quit, Screenshot and Restart stay hidden until the PSP side takes them); USB drive mode has one button ("Back to link" for a PSP, "Eject" for a card reader); WiFi is an "Allow WiFi link" checkbox; "Copy details" and "Copy log" show "Copied ✓"; "Free up space…" is now "Make room on the stick…", so it isn't confused with space on the PC.
- "Sync now" after a repair and Update in Manage sync on the PSP page instead of the old sync window.
- `pspurp` exits 1 on a mistyped command or flag (2 still means "doesn't fit"), and `--help` lists the exit codes and the ID forms. README: the command line is Linux only for now.

## [0.6.0] — 2026-12-12

### Added
- Japanese file names on the PSP (#94): kanji, kana and half-width katakana names the PSP refused as UTF-8 are stored under their Shift-JIS bytes, so on the stick they show their real names. Sync and USB storage mode now copy them for RPG Maker games instead of leaving them out, and the bundled EasyRPG engine-16 (pspurp-easyrpg b4736622a) opens them, including files a computer copied in USB storage mode. Other engines still only open UTF-8 names, so for their games such files are left out as before. Still unsupported: names containing a kanji whose Shift-JIS code includes a backslash byte (十, 表, ソ, ...) or an NEC/IBM extension kanji.
- More memory for big games on 64 MB PSPs (Slim and later) whose custom firmware leaves games only 24 MB (e.g. ARK-4 cIPL): the HOME menu (pspurp-menu 2a557d9) gives a game that asks for 64 MB the rest of the RAM at its start. On a Slim the AGS player's heap went from 9.2 to 35.8 MB (Ladies of Sorrow runs) and TIC-80's Lua heap to 34.7 MB. On by default; `ms0:/PSP/PSPURP/xmem-off.txt` turns it off.
- pspurp-link over WiFi (developer feature, off by default): with `wifi=1` in PSP/GAME/PSPURPLINK/link.ini the launcher joins a WLAN profile and links to the PC relay over TCP (pspurp-link WIFI.md); for a PSP without the cable. The app installs the new `pspurp_wnet.prx` next to the link. Secured: the PC relay listens only on the hotspot address (10.42.0.1) and drops other subnets; each PSP gets its own random key (synced to the card as wifi.key) and must pass an HMAC challenge-response before any traffic; host0: stays restricted as over USB. Switches: launcher Settings > "WiFi link (cable out)" On/Off (live, no reboot) and a per-PSP checkbox on the app's PSP page. Fixed: turning the WiFi link Off froze the PSP (wnet's module_stop was not exported). The WiFi link no longer drops a slow transfer: the link watchdog gives a blocked send 20 s, and drops and slow sends are logged. Over WiFi the PSP's launcher now serves the app's hello/status/remote input/launch like over USB (launcher b9f55aa, wnet up flag), the WiFi link is stopped on every exit and before a dev restart, and a PSP away from the hotspot rescans every 3 s (battery) and re-inits the network after 20 misses.

- Low PSP battery and syncs: at 20 % or less and not charging, the PSP page (next to Sync), the sync dialog and `pspurp sync` warn before the sync (it still runs); at 5 % or less on battery power a running sync stops between files like Stop and says why ("Battery low: sync stopped"), instead of the PSP switching off mid-write (a Slim died at 0 % during a WiFi sync). `pspurp sync --ignore-battery` skips the stop.
- A big sync over the WiFi link warns before it starts when it would run the PSP's battery down to 5 % before the end (about 2.5 % per minute at ~150 KB/s), also above 20 %.

### Fixed
- Sleep with the WiFi link (pspurp-link 2413a67, pspurp-menu 2e829dd): the POWER switch now puts the PSP to sleep in the launcher and the WiFi link comes back by itself after the wake. Before, a slide during a WiFi copy froze the PSP for a moment without sleeping, the copy died, the link never answered again and card writes were refused until the launcher restarted. Causes: AEMU's atpro.prx blocks sleep in every game/app while the WLAN switch is on (the menu now lifts that in the PSPURP launcher only), the link stopped its USB driver under the live WiFi session, and the menu kept the card lock after a slide that didn't sleep.
- Updating PSPURP itself on the PSP: the launcher now keeps each of its current files (renamed aside) until the new one is in place, puts it back if the move fails, and repairs an update cut off by a dead battery at the next start; before, its non-EBOOT files were deleted first (launcher 997b665).
- A sync no longer deletes PSPURP's own files first: an update of pspurp-link (or the launcher) in a sync freed the old `pspurp_link.prx` at the start, and a Slim whose battery died before the new one arrived had no link left (only XMB USB mode got it back). The link, launcher and HOME menu files now go last (in that order), each through a temporary name that the PSP reads back and CRC-checks before the rename; the old file stays until then.
- `pspurp sync -n` and Players & launcher name each player update for games already on the stick ("Update the EasyRPG player") instead of calling every such update a launcher update (#94). A `pspurp sync` that doesn't fit also lists the biggest things outside PSP/ (ISO, video, music) that aren't PSPURP's.
- Free up space on the PSP page now lists what sits at the top of the memory stick, outside PSP/: VIDEO, MUSIC, PICTURE and MP_ROOT folders, ISO/, a card check's FOUND.000 and loose files (the Slim had 1 GB of video and music there that the app never showed). The stick's own marker files and Windows' System Volume Information are shown but can't be removed. A game that doesn't fit now points to On the PSP and Free up space (#81).
- WiFi link: card writes no longer all fail with 80020190 when the HOME menu plugin grows (pspurp-link d802149): the link's 48 KB WiFi receive buffer now comes from the launcher's memory instead of the small kernel pool, which keeps ~140 KB free instead of ~94 KB; the transfer writer's stack moves back into that pool when it has room (the other pool is the Media Engine's memory, wiped at every wake from sleep).
- WiFi link: copying games to the PSP over WiFi no longer fails with 80020190 on every file of a sync (pspurp-link e47adef): the link's writer thread now takes its stack from a kernel memory pool the WiFi stack doesn't use, so the memory stick's write guard keeps its safety margin.
- File names with accents or kana synced in USB storage mode now open on the PSP (#94): the PSP's FAT driver reads the UTF-8 names PSP programs pass as Shift-JIS ("café" is "cafﾃｩ" on the stick), and USB storage now writes and reads that name like the link does. `pspurp names` lists names an older version or a file manager wrote as themselves in the game folders, `--apply` renames them (identical duplicates dropped, folders merged, differing files kept); the card check counts them. Manage's Add to library, Move to this PC and save backups take a mounted stick's files under the names the PSP gives them.

### Changed
- Developer mode: games load the PSPURP link again (in-game status and journal); the HOME menu read the launcher's own note in dev.txt as a request for the old PSPLink.
- HOME menu: holding START while the PSPURP menu is open no longer powers the PSP off with another plugin's menu (ATPRO); the menu closes first.
- AGS player updated (5adfd8af5): faster script calls and translucent overlays, less memory held by games that use the raycaster plugin, fewer allocations when drawing sprites.
- Ren'Py converter (f1015e8): inline `{image=...}` pictures that aren't plain files (ATL, composites) no longer break the conversion's file table.
- WiFi link: turning it Off in the launcher's Settings no longer freezes the PSP when the link is still starting (launcher ac7fac7), and a PSP whose hotspot was switched off and on again rejoins by itself (link c70b514).
- EasyRPG engine-15 is bundled (was engine-14): Simplified Chinese games draw every character (the built-in WenQuanYi font; the engine grows by about 0.6 MB).
- TIC-80 player updated (d13c935): drawing commands run much lighter on the PSP (a pinball cart went from 65% to 41% CPU at the same frame rate), and Lua's memory allocator wastes less of the heap.
- Ren'Py converter (9c52bf4): a sound that can't be read (a video-only .webm used as audio, a damaged file) becomes a short silence and a line in the report instead of stopping the conversion.
- AGS player updated (ac5b8330b): the raycaster plugin (e.g. Terror) no longer runs out of memory or writes past its buffers, and games shown at half size or less draw into a half-size surface (faster). AGS version-6 single-file libraries (some `audio.vox`) and libraries whose first asset reaches past the first part are read by the converter.
- Ren'Py converter + player updated (e25ab80): `renpy.show(..., zorder=N)` is honoured, image names built from a number or boolean variable match, and a layeredimage's zoom also scales its animated (ATL) layers; and c653d99: `show ... zorder N` (such games write script format 7 and need this player), layeredimage layer conditions and offsets, image names with `[var]` or `-`, a faster scan for `jump expression`; and b7c2910: 3D camera (perspective / zpos / matrixtransform), sized Solid boxes, screen text outlines, speech bubbles, conditional screen defaults, Transform fit, Confirm() screens, layeredimage zoom, PNGs with a damaged ancillary chunk load, and exact glyph advances with smoother text.
- A game that crashes while started from PSPURP goes back to the launcher instead of freezing: the menu plugin (5665892) catches the CPU exception, and pspurp-link in developer mode hands its crash report on to the menu; the launcher (4e75049) logs the cause as `crash:` in launcher.log, details in PSP/PSPURP/crash.log. Bundled link (5cf94b1) also carries the xfer safety/speed work (replace keeps the old file until the rename works, async writes) and the WiFi reboot hook. Link and menu ship together; the link works without the menu (halts as before).
- WiFi link: quitting through the system HOME dialog stops the link first (launcher 0a48b44, menu e1d7e53; the launcher brings a link stopped from outside back 60 s later), a USB detach no longer drops a WiFi session (link fcccbfc), and the menu's timed return (`return-after.txt`, `launch.sh --back N`) is bundled.
- The app finds the relay by the card ID (USB or WiFi) and prefers the one that heard from the PSP last; `--link-card ID` on the command line.
- Library: an order button (Name, Recently added, Largest first, System, Needs attention first; remembered) and a "Show" filter (On the PSP, Not on the PSP, Need an update on the PSP, Need attention, New version on itch.io, Liked, Kept on PC only; each with its count, only the ones with games), combined with search and the system choice. The subtitle sums the space ("9 games · 604 MB · 6 on the PSP", breakdown by PSP and system in its tooltip), the filter line gives the shown games' size, and grid/list is remembered. Grid cards leave a plain "Ready" out so where the game is (On PSP / Not on PSP / Update) fits; the card tooltip has both. List rows no longer scroll sideways. Game details show where the game is (On PSP, up to date / needs update / Not on PSP) next to its status, and a Space section: what the game takes on this PC (game files, PSP version, save backups, pictures and logs, space freed earlier), on the PSP, and a Free up space… button. List rows say when the game was added. Several games at once: Ctrl/Shift-click or Ctrl+A ("Select all shown games" in More) shows a bar with what they take and Sync to PSP (just these games now), Keep on PC only / Put back on the PSP, Add to list and Remove… (one question; games being worked on are left alone); right-click on the selection offers the same, Delete removes; the selection survives a grid/list switch.

## [0.5.9] — 2026-12-10

### Added
- **PSP Go: choose where games go.** Beside the install location you can pick the Go's internal storage (ef0:) or
  the Memory Stick (ms0:), and move installed games between them.
- **Check memory stick goes deeper:** in USB drive mode it also runs a read-only FAT check, and at every link
  connect PSPURP warns when the card lost free space that nothing written explains (the start of the lost-space
  damage seen after a link push). Repair leftovers (FSCK*.REC) are only deleted when no game uses them.
- **Command line:** `pspurp sync` (`--dry-run`, `--only`, `--untick`, `--remove`, `--keep-pc-only`, `--json`) and
  `pspurp card` sync or list the PSP without opening the window, over the PC link or a mounted Memory Stick.

### Changed
- **LÖVE games run about 43% faster** (Whale Lord 5.9 → 8.5 fps on a PSP: optimised build, faster Lua core) and
  **load much faster**: a game's small files go to the PSP packed in one archive (psp_assets.pak, made at the next
  sync; Whale Lord's 584 pictures load in 0.2 s instead of 25 s). LÖVE player pspurp-love c78c673, plain and physics.
- **AGS player 4e2e0dcb9** (27 player commits since v0.5.8; Winter's Night as the test game):
  - **Music on the Media Engine:** music is stored as MP3 on the card copy and decoded by the PSP's second processor
    (gapless); audio takes 6-13% of the CPU instead of 35-55%. Short sounds are stored as PCM.
  - **Big animations** (room-sized transitions, full-screen cutscenes) are stored in the graphics chip's texture layout
    (card copy v7, 16-bit, current + next frame only) and read up to 6 frames ahead from the card; 32-bit sprites
    convert to 16-bit much faster.
  - **Fewer out-of-memory crashes:** textures retry after freeing caches, caches size themselves to the whole memory,
    small allocations and read-ahead buffers move to the big memory region when the small heap runs low.
  - An unreadable card no longer drops you to the XMB: the error screen waits until the launcher can be read.
  - **Sleep and wake** during a game no longer break card reads (reads, read-ahead and music pause while asleep, files
    are reopened after the wake) and music decoding restarts after the wake.
  - **Select+Cross opens the PSP on-screen keyboard** to type into a game's text boxes and input prompts.
  - A hang watchdog writes where a game stopped (threads, script position) to lastrun.log after 6 s without a frame.
  - The card copy is now made for every 32-bit game; existing card copies are rebuilt at the next sync.
- RAR and 7z archives are unpacked only with the 7-Zip bundled with PSPURP; without it you get a clear message.
- Syncing over the PC link is faster: all new games of a sync go over in one stream, the plan checks the card in one
  pipelined pass, and the PSP page no longer waits on the link or the USB stick's free space.
- A sync or transfer in progress keeps its link open; the link watcher no longer drops it.
- Ren'Py converter + player updated (de99aec): mouse mode (stick moves a cursor, on by default; Select+R toggles),
  colour emoji and `{image=}` pictures in text, NVL menus drawn in the game's own NVL screen, popups placed next to
  their button, and games start at their own text speed ("Game default" in the PSP settings). Ren'Py games built by
  older versions show as outdated; rebuild them to get these.

- EasyRPG (RPG Maker) engine-14 is bundled (was engine-8): per-game button remapping with live reload, safe card
  writes (saves are never half-written, no writes while asleep or nearly out of memory; a save cut off by a power
  loss while it replaced the old one is finished at the next start), stereo music under sound effects.
- HOME menu: the Mouse cursor item works in Ren'Py games too, and button presets are shared from the game's own
  storage (PSP Go internal storage).

### Fixed
- **Ren'Py: text pictures show up.** Games that build a picture from text (`image x = Text("...")`, e.g. PIG's
  opening lines) showed nothing; the screen stayed black after Start. They are now drawn when the game is converted,
  with the game's font, colours and text styles. Converted games pick this up at their next rebuild.
- **Western zip archives keep their file names:** names with accents (Swedish "för", French "à") from zip tools that
  don't mark UTF-8 were read as Japanese and came out garbled ("f排"); Japanese archives are still recognised. Re-import a
  game to get the right names.
- **Sync no longer fails every time on file names a PSP can't hold:** the PSP's memory stick reads names as Japanese
  Shift-JIS, so some characters (most kanji, some accented capitals) can't exist there and no PSP program could open
  them. Such files are now left out (and logged) instead of "4 files couldn't be written" and "damaged" at every sync.
- **HOME menu no longer damages the controls files:** opening and closing it over the launcher (or a game without
  controls) could write garbage over the shared presets.cfg and the last game's controls.cfg. The app now ignores a
  damaged presets.cfg on the card and rewrites it, instead of taking it as the PSP's edits (which removed your own
  presets).
- Developer mode: screenshots taken over the USB link no longer mix two frames of a busy game (pspurp-link b21e79c:
  the shown frame is copied in one go right after a vertical blank).
- **RPG Maker sound effects no longer squeak on a PSP Go (OFF's system sounds):** 8/24/32-bit WAVs are converted to
  16-bit, and engine-14 (now bundled) keeps stereo music's right channel while a mono sound effect plays.
- Ren'Py: a single script line or screen the converter can't handle is now skipped and listed, instead of failing the
  whole conversion. Showing or hiding a hint panel no longer moves the menu focus.
- Files whose names differ only in upper/lower case no longer make a sync fail or the check report them forever.
- Moving the library to another folder: the PSP sync kept using the old folder; Move now also waits for downloads,
  rebuilds and syncs to finish.
- Settings and the PSP snapshot could be torn when saved from two places at once.
- A downloaded engine update no longer hides a newer engine bundled with a later PSPURP.
- Shared game lists showed only their last game.
- The Sync dialog starts with the games ticked on the PSP page, and the page no longer says "in sync" while its
  first check is still running.
- Safety: itch.io file names and card manifest paths can no longer point a download or a sync outside their folder.
- The crash log also records errors from background work.
- **A game that quits or hits an error screen goes back to the PSPURP launcher** instead of the PSP's home screen
  (HOME menu plugin; the system HOME dialog's "Quit game" still goes to the home screen).

## [0.5.8] — 2026-12-05

### Fixed
- PICO-8 games an older PSPURP added without their carts' `#include` files (they stop at "can't find included
  file", e.g. POOM) now get "Rebuild for the PSP", which downloads them again and puts the files into the carts.
- **PSPURP now works when it is installed on the PSP Go's internal storage.** Starting a game there showed a black
  screen and then "error 80010002". The launcher now finds everything on the storage it runs from, starts games the
  way the PSP Go needs, and games come back to the launcher the same way. The PC link also uses that storage.
  USB-drive mode from the launcher is not available for an internal-storage install yet; use USB Connection on the
  XMB for that.
- **Killer Chat no longer stops responding on hint screens**, and the Ren'Py player no longer writes to the Memory
  Stick many times a second while such a screen is open.

Needs the new launcher, its kernel_functions.prx, the PC link and the Ren'Py player, which the next sync installs.
Ren'Py games need no rebuild; the converter's output did not change.

## [0.5.7] — 2026-12-05

### Fixed
- **The Memory Stick could lose all its free space after pressing HOME on the PSPURP home screen** (the PSP then
  froze, and the next start showed the stick as full although no files had grown). The HOME menu could stop the
  launcher in the middle of a write to the stick. Now the HOME menu, the launcher, the PC link and every game player
  (Ren'Py, PICO-8, TIC-80, Bitsy, LÖVE, AGS, EasyRPG) share one lock for writing to the stick: the menu only opens
  when no write is running (over a game it waits up to 2 seconds, then shows the system HOME menu instead), and
  nothing writes while it is open or the PSP goes to sleep. Nothing is written when the PSP is low on memory
  either; saves wait in memory until it is safe. The launcher no longer writes to the stick every few seconds in
  the background.
- A setting changed or a game played just as the HOME menu opened is no longer lost: the launcher waits for the
  menu to close and writes it then.

### Added
- The launcher warns at startup when the Memory Stick has (almost) no free space left: *Memory Stick needs a
  repair*. If you did not fill it, connect the PSP to PSPURP, check the memory stick and use Repair (USB drive
  mode) to get the space back.

Needs the new launcher, HOME-menu plugin, PC link and players, which the next sync installs. Ren'Py games need no
rebuild; the converter's output did not change.

## [0.5.6] — 2026-12-05

### Fixed
- Ren'Py (experimental): loading a save brings back its music, ambience and the voice line that was playing, instead
  of a silent scene until the next track starts.
- Ren'Py (experimental): waking the PSP from sleep keeps music and voice playing where they were (no more cut after
  about a second).
- **Syncing over the link no longer drops on slow or full memory sticks:** while the PSP was still busy writing, the
  PC could hear nothing for too long and give up on a healthy sync ("link lost"). The PSP now answers at least every
  half second, and the PC waits longer when many files or megabytes are still on their way.
- Rebuild (Ren'Py games an older PSPURP converted) gave no sign it was working. The button now turns into the
  rebuild: *Queued for rebuild*, then a bar with the step and its percentage (*Downloading from itch.io* →
  *Unpacking* → *Converting*) and a Cancel button, on the PSP page's *Changes* and *On your PSP* rows and on the
  game page. Several rebuilds run one after the other, the rest show *Queued*. When it ends the row goes back to
  normal (*Rebuilt* for a few seconds) or shows the error in place with *Try again*; a summary follows.
- While a rebuild converted, the PSP page could plan with the game's temporary copy in the library and then fail
  ("That game is no longer in the library") when the copy went. The copy is no longer listed or planned, and a
  plan that meets a library change mid-way is made again at once.

### Changed
- **Faster syncs over the link for many new files:** up to about 40% faster in my tests (500 small files: 10.7 files
  a second instead of 7.6). New files go straight to their final name on the PSP, and a sync cut off half-way
  (cable out, crash) is tidied up the next time the PSP connects. Needs the new PC link, which the next sync installs.
- Ren'Py: games converted by PSPURP 0.5.5 need no rebuild; the converter's output did not change.

## [0.5.5] — 2026-12-05

### Fixed
- Ren'Py (experimental): a game converted by an older PSPURP could be synced to the PSP and then refuse to start
  there ("This game needs re-converting…"). The PSP page now marks such games before they go: in *Changes* they
  say *Needs a rebuild: converted by an older PSPURP, won't start on the PSP* (or, when they still start,
  *Converted by an older PSPURP; rebuild to see more of it*) and are left unticked (tick them to copy anyway).
  Games already on the PSP get the same note under *On your PSP*.

### Added
- Install PSPURP inside an XMB category folder. The PSP page has *Install location on the PSP:
  PSP/GAME/ [ (top level) ▾ ]*: pick a `CAT_…` folder on the memory stick (Game Categories Lite / ARK categories)
  or *New category…*, and PSPURP moves there with its games, saves and players (one rename on the stick; over the
  link the PSP switches to USB drive mode for the move). The choice is kept per memory stick, and a PSPURP moved
  into a category folder by hand is found. Nothing changes for existing installs (PSP/GAME/PSPURP stays the
  default). Needs the new launcher and HOME-menu plugin, which the next sync installs.
- **Rebuild** for Ren'Py games an older PSPURP converted, on the PSP page and the game's page: it converts the
  game again from its download on this PC, or downloads it again from its itch.io page, and the next sync copies
  the new build. When neither is available, it says so.
- Bitsy: Bitsy's other built-in fonts (European small and large, Asian, Arabic) come with the player, so games that
  pick one of them as their default font show it.

### Changed
- Ren'Py (experimental): chat screens are much faster (about ten times in my tests), and easier to use: L/R switch
  between columns, the analog stick scrolls freely, the focused message stays put. Text no longer overlaps or comes
  out at the wrong size in chat screens, password steps work, and text fields show a typing cursor.
- PICO-8: games can save (`cstore` / `save`), and `printh`, `ls`, `stat` and `stop` work (a stopped game resumes
  with O/X).
- TIC-80: the audio visualiser functions (`fft` / `vqt`) work, so music-reactive games move again.
- Bitsy: the player is now complete: drawings inside text, locked exits and endings, the game's own fonts,
  right-to-left text and the low-resolution text mode.
- LÖVE: stencils, a shader fallback (tints and greyscale are drawn, other shaders draw the picture unshaded instead
  of stopping the game), the font module, and more SpriteBatch, Text, Joystick and Bezier curve methods.
- **Re-convert your Ren'Py games:** the converter's output changed again, so games built with an earlier version
  show *Rebuild*. Use the new **Rebuild** button (or add them again from their folder) to get the fixes.

## [0.5.4] — 2026-12-05

### Fixed
- Ren'Py (experimental): a crash in busy chat screens (the picture list ran past its buffer), screens that stayed
  open after a game was done with them, and missing pictures in games like The Shop of Good Memories.
- Downloads whose zip holds a compressed game named only `.bz2` / `.gz` / `.xz` (like PIG's Linux build,
  `PIG.bz2`) now unpack when added.

### Changed
- Ren'Py (experimental): more games are playable. I filled the engine gaps found in PIG, the Under Heaven Or Hell
  demo and Killer Chat's routes: chat screens that scroll, typing into a game's own text fields with the on-screen
  keyboard, pictures named at run time, high-resolution pictures, and more of the Python these games use.
- **Re-convert your Ren'Py games:** the converter's output changed, so games built with an earlier version show
  *Rebuild for the PSP*. Add them again from their folder (or re-download them) to get the fixes.

## [0.5.3] — 2026-12-05

### Fixed
- **Sync no longer freezes the window:** with many changes, every progress step redrew the whole Changes list,
  which froze PSPURP and starved the transfer to about 1 KB/s until it failed. Progress now updates only the rows
  that changed, at most 10 times a second.
- **"The PSP did not answer on the transfer link":** after one missed reply the PC link and the PSP could keep
  missing each other forever, so every file failed. The link now recovers on its own (relay from pspurp-link
  19d732e, and PSPURP waits a little longer for the PSP's first answer).

## [0.5.2] — 2026-12-04

### Fixed
- **Freezes that lost the memory stick's free space:** I traced them to card writes made while the PSP went to
  sleep or while a game had almost no free memory left. Every player (EasyRPG in engine-12, PICO-8, TIC-80, Bitsy,
  LÖVE, AGS and Ren'Py) now holds card writes across sleep and waits with them while free memory is below 1 MB.
  Saves made then are kept and written as soon as it's safe.
- **The PC link leaves games their memory:** its transfer buffers take at most 96 KB of a running game's memory
  instead of about 900 KB (the root cause of those freezes).
- Ren'Py (experimental): the player keeps a memory reserve and leaves 4 MB to the system; when memory runs low a
  save waits and shows "Not saved – low memory", then "Saved" once it lands. Voice and music come back after
  waking from sleep, and the PSP no longer dozes off during voice lines or movies.

### Changed
- **Check memory stick** now also finds lost space (free space the card no longer counts) and offers *Repair*;
  it also removes the FSCK*.REC files a repair leaves behind.
- Games added from a folder are matched to their itch.io page more often (pages with an edition subtitle, and the
  engine read from a paid game's free demo); games not matched yet are tried again, and get the itch.io cover.
- A cover found later reaches the PSP on the next sync without copying the game again.
- One-colour title screens (a main menu that is really a movie) are never used as covers.

## [0.5.1] — 2026-12-04

### Fixed
- **Memory stick corruption from PSPURP's own logs:** the PSP's FAT driver damages the card (lost lines, leaked
  clusters, stray directory entries, another file's data freed) when two threads write one file at once. Every PSP
  part now writes each log one thread at a time and caps it at 256 KB: launcher, PC link (also its transfers vs. shell
  file commands), HOME menu, and the Ren'Py, LÖVE, PICO-8, TIC-80, Bitsy and AGS players (EasyRPG in engine-11).
- **Wrong free space after USB-drive mode:** the PSP kept its old view of the card after the PC changed it; the
  launcher now restarts itself when USB-drive mode ends, before writing anything.
- **Waking from sleep:** the launcher and HOME menu wait properly again after the PSP wakes, so the link comes back
  and games resume cleanly (some waits after wake ended at once).
- **HOME menu › Back to PSPURP** asks the game to quit by itself first, so games close cleanly (this fixes the
  Ren'Py quit freeze).
- The HOME menu always has room to open: every player and the launcher keep 3 MB free for it, instead of falling
  back to the system "Quit the game?" dialog.
- Link transfers no longer drop files: the PSP shows a transfer window with the game's name and does no other card
  work while the PC copies.
- Controls detection reaches every game, and LÖVE keys reach the game.
- The USB permission prompt only shows when it's really needed (it could appear on a working setup).
- USB-drive mode: the launcher and players are no longer offered again until you eject; a newer Ren'Py build on the
  PSP is never "repaired" back to an older one.
- Windows: the PSP page says plainly that Windows syncs in USB-drive mode for now.

### Changed
- **Ren'Py (experimental) got a lot better** (Ren'Py games need one *Rebuild for the PSP*):
  - saves survive game updates and rebuilds;
  - text sizes scale with the game's own sizes, so special text keeps its look and stays readable;
  - credits screens and style tags show correctly;
  - a choice panel never covers text on screen;
  - `extend` shows the line that was said last;
  - the game's own main menu is used;
  - quitting no longer freezes;
  - Ren'Py games with simple Python (e.g. minigames that compute their own numbers) now work.
  - Games with their own Python classes and objects, text typed into name fields, and text built while playing
    now work (more chat-style games get further).
- Faster Ren'Py conversion with a cache (a rebuild takes about a quarter of the first conversion's time). The cache
  uses at most 1 GB and steps aside when your disk is nearly full; Settings › Storage shows its size.
- **Memory stick check over the link:** *Check memory stick* finds missing, emptied or unreadable game files without
  USB-drive mode (USB-drive mode adds the file-system check).
- Games whose check says *may not work* or *won't run* are listed but not ticked for sync; the PSP page's space line
  shows how much the card really grows.

### Known limits
- Tested on a PSP Street (E1000) with PRO 6.60 only. Other models and ARK-4 should work but are untested.
- The PSPURP link is still Linux-only; Windows syncs through USB-drive mode.
- Ren'Py support is experimental: simple Python and small minigames work, but games built around their own
  interfaces or heavy Python won't.

## [0.5.0] — 2026-12-04

### Added
- **Always connected (Linux):** with the cable in, the PSP talks to the app over the new **PSPURP link** instead of
  turning into a USB drive. The app brings its own link helper and starts it when the PSP is plugged in; the first
  time, it asks once for permission to use the PSP's USB connection (one small system file, your password once).
  Windows keeps syncing through USB-drive mode in 0.5: when no PC answers the link within 10 seconds, the PSP
  switches to USB-drive mode by itself. The link for Windows comes in the next release.
- **New PSP page** with a live **Changes** list: what the next sync brings (games, updates, saves, players) shows up
  as it happens, with a per-row progress bar, Disconnect, and a short history.
- **On your PSP** section on the PSP page: every game on the memory stick with its cover, engine and size, sorted by
  name or size. Remove games from the PSP (one or several), move them to the PC or add them to the library; the
  next sync does it and shows how much space it frees.
- Sync leaves room on the memory stick: when the new games and updates wouldn't leave 64 MB free, the biggest ones
  are left unticked with a note (tick them back if you like). Games copied to the PSP by hand are recognised
  instead of copied again.
- **Instant plan:** the PSP keeps a change journal, so the app knows what changed on the PSP the moment it connects,
  without rescanning the whole memory stick.
- **USB-drive mode on request:** *Connect as USB drive* on the PSP or in the app; if the link can't start, the PSP
  falls back to USB-drive mode by itself and says so (also when no PC answers the link within 10 seconds).
- **PSP clock and time zone:** the app keeps the PSP's clock correct (Settings › PSP), offers your PC's time zone
  once, and has a *Fix…* button. Save times on the card are read correctly across time zones.
- **Game updates from itch.io:** an *Update available* mark when a developer uploads a new version, with what changed
  and an Update button (saves, controls, notes and covers kept); *Update all* in the Library.
- **PSPURP game index** behind Discover: newest, recently updated, price, title and popular orders, search across all
  chosen engines, tag chips and a *More tags* menu, games published in the last hours, and Game Boy Advance / NES
  lists. Falls back to itch.io's own lists when the index can't be reached.
- **Ren'Py visual novels (experimental):** import a Ren'Py game and the app converts it for PSPURP's own Ren'Py
  player (video, text effects, the game's own look, text size, animated pictures, an on-screen keyboard when a
  game asks for your name, scenes built on their own layers, named menus, title movies, pictures that change with
  the story, mouths that move while a character speaks; pictures convert on several threads). A game converted by
  an older PSPURP shows a *Rebuild for the PSP* note, and a newer build already on the PSP is never replaced by an
  older one.
  Discover shows a compatibility verdict on each Ren'Py game (*Works*, *Mostly works*, *May not work*, *Won't run on
  PSP*); results are shared anonymously (opt out in Settings). Hide the engine in Settings › Ren'Py visual novels.
- **Game controls view** in the controls editor (desktop, HOME menu and launcher): every control the game expects
  and the PSP button that sends it, with a warning for unmapped ones.
- Community lists show itch.io covers, with a grid view.
- Settings › Theme: *Show the phoenix logo* (on by default); the sidebar shows the PSPURP pixel wordmark.
- AGS: *Text size* in the HOME menu (Auto / Off / 1.25 / 1.5 / 2×).
- TIC-80: mouse games work with the stick as a pointer and click buttons.

### Changed
- Faster, safer transfers: big folders arrive through a staging folder and one rename, a file cut off by a lost
  cable or sleep is removed instead of left half-written, and the app checks free space before sending.
- **Developer mode:** the PSP now sleeps and wakes normally. PSPURP's own link (pspurp-link) replaces PSPLink.
- UI fonts swapped for easier reading; pixel-art icons and tidier spacing.
- AGS runs smoother (The Cabin title 25–30 → 38 fps on a PSP) and hover labels no longer leave ghosts.

### Fixed
- PICO-8 carts that `#include` other files now get them baked in at import (POOM and others); missing ones are
  reported.
- A second sync right after a sync now finds nothing to do.
- Windows: no console window flashes while converting Bitsy / LÖVE audio.
- Dates read correctly on PCs set to a language other than English.
- Quitting the app while it's still checking for updates or downloading no longer ends in a crash report.

### Known limits
- Tested on a PSP Street (E1000) with PRO 6.60 only. Other models and ARK-4 should work but are untested.
- The PSPURP link is Linux-only in 0.5; Windows syncs through USB-drive mode.
- Ren'Py support is experimental: games built around their own interfaces or a lot of Python won't work.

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

[Unreleased]: https://github.com/cosh03/pspurp/compare/v0.6.0...HEAD
[0.6.0]: https://github.com/cosh03/pspurp/compare/v0.5.9...v0.6.0
[0.5.9]: https://github.com/cosh03/pspurp/compare/v0.5.8...v0.5.9
[0.5.8]: https://github.com/cosh03/pspurp/compare/v0.5.7...v0.5.8
[0.5.7]: https://github.com/cosh03/pspurp/compare/v0.5.6...v0.5.7
[0.5.6]: https://github.com/cosh03/pspurp/compare/v0.5.5...v0.5.6
[0.5.5]: https://github.com/cosh03/pspurp/compare/v0.5.4...v0.5.5
[0.5.4]: https://github.com/cosh03/pspurp/compare/v0.5.3...v0.5.4
[0.5.3]: https://github.com/cosh03/pspurp/compare/v0.5.2...v0.5.3
[0.5.2]: https://github.com/cosh03/pspurp/compare/v0.5.1...v0.5.2
[0.5.1]: https://github.com/cosh03/pspurp/compare/v0.5.0...v0.5.1
[0.5.0]: https://github.com/cosh03/pspurp/compare/v0.4.1...v0.5.0
[0.4.1]: https://github.com/cosh03/pspurp/compare/v0.4.0...v0.4.1
[0.4.0]: https://github.com/cosh03/pspurp/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/cosh03/pspurp/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/cosh03/pspurp/compare/v0.1.3...v0.2.0
[0.1.3]: https://github.com/cosh03/pspurp/compare/v0.1.2...v0.1.3
[0.1.2]: https://github.com/cosh03/pspurp/compare/v0.1.1...v0.1.2
[0.1.1]: https://github.com/cosh03/pspurp/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/cosh03/pspurp/releases/tag/v0.1.0
