# PSPURP — spec (lean)

Desktop app (Windows + Linux) that turns EasyRPG games (RPG Maker 2000/2003) into PSP-ready
games for our fixed EasyRPG PSP port, keeps a library, and syncs it with a PSP memory stick.
Target users have no technical knowledge: every message is plain language, nothing needs a terminal.

## Owner decisions (fixed)
- Python 3.11+ + PySide6 (Qt Widgets, native look). Packaged: Windows one-file .exe, Linux AppImage (PyInstaller).
- PSP layout: user setting. Default **per-game** (each game = own XMB entry, own EBOOT with title + ICON0 144x80
  + PIC1 480x272). Alternative **PSPURP launcher**: one `PSP/GAME/PSPURP/EBOOT.PBP` cover home screen
  + shared players + games in `games/<id>/` (see `pspurp/core/pspurp.py`).
- Bundled audio-only ffmpeg (static, per-OS) in `pspurp/bin/`; fall back to system ffmpeg in dev.
- RTP: user picks an RTP folder once (link to the free official RTP download); per game, copy in only the RTP
  files the game references and lacks.
- Imports: folder, .zip, .7z, .rar, .lzh, .exe self-extracting installers (extract, never run). Libraries:
  py7zr, rarfile (+ bundled unrar/7z if needed), lhafile or own LZH decoder; for .exe try 7z/zip/lzh payload sniffing.
- Published on GitHub (cosh03/pspurp, made public only after owner OK). App checks GitHub releases for app
  and engine updates (offer, never auto-install silently).
- Name: PSPURP.

## Engine facts
- Engine EBOOT = a release build of the EasyRPG Player PSP fork (GPLv3, source cosh03/pspurp-easyrpg branch psp-pspurp). Game data sits NEXT to
  the EBOOT in `PSP/GAME/<Folder>/`. Saves are `Save01.lsd`… in the game folder. Engine config:
  check src/platform/psp + src/player.cpp for where config.ini lives (was PSP/GAME/EasyRPG/config.ini).
- Engine can't play MP3/Ogg/Opus/XM etc (decoders removed for memory). Supported: WAV (PCM, IMA ADPCM), MIDI.
  Convert: Music → IMA ADPCM WAV 22050 Hz, Sound → PCM 16-bit WAV 22050 Hz (the original manual conversion script, `to22k.sh`).
  Engine 20 on also plays MP3 music at 44.1 kHz on the PSP's second processor. Off until it has run on a real PSP (`core/me_music.py`, `ENABLED`; to try it: `PSPURP_ME_MUSIC=1`).
  Keep file base names (engine looks up by name without extension).
- RAM ~24 MB free on PSP-1000. Warn (not block) for images > 2048 px wide/high (shown as checkerboard),
  total size > card free space, RPG Maker XP/VX/VX Ace/MV/MZ (unsupported → refuse with clear message).
- Detect game: RPG_RT.ldb + RPG_RT.lmt (+ Map*.lmu). Title from RPG_RT.ini `GameTitle`, else folder name.
  Encoding: Japanese games need Shift-JIS (engine auto-detects; just keep files).
- Existing manual pipeline to port: the original shell tools (stage.sh, to22k.sh, brand.sh, survey.sh). EBOOT
  branding: replace PARAM.SFO (title, DISC_ID unique per game, MEMSIZE=1, APP_VER), ICON0.PNG, PIC1.PNG,
  keep DATA.PSP. Implement PBP + SFO read/write in pure Python (no pspsdk tools).

## Features
1. **Library** (stored in app data dir, movable in settings): grid/list of games with icon, title, size,
   status chips (Ready / Needs RTP / Warnings / Converting…). Game detail: edit title, pick icon from title
   screen / any game image / file with a crop box, notes, compatibility report, remove.
2. **Add game**: big button → drop zone (drag files/folders) + "Browse…" (file or folder). Background job with
   progress: extract → detect → convert audio → RTP fill → size check → brand. Cancelable. Errors in plain words.
3. **PSP connection**: auto-detect memory sticks (Windows drive letters, Linux /run/media, /media, /mnt) by
   `PSP/` folder; manual pick too. Show free space, PSP model unknown is fine.
   Per game: Synced / Not on PSP / Outdated on PSP / Only on PSP. A manifest `pspurp.json` in each game
   folder on the card (game id, content hash, engine version, app version).
4. **Sync**: select games → plan view (copy/update/remove, space needed vs free) → run with progress, verify
   by size+hash, safe eject hint at the end. Never delete saves; never delete unknown folders.
5. **Saves**: back up saves of one / all games from the PSP into the library (timestamped, per game), list
   backups, restore to the PSP (confirm overwrite), export a backup as .zip.
6. **Manual / offline**: "Export for PSP…" → choose games → write a folder or a .zip with the exact
   `PSP/GAME/...` tree, plus a short READ-ME.txt "copy the PSP folder to the root of your memory stick".
7. **Settings**: layout mode, library location, RTP folder, update checks on/off, controls (edit the shared
   engine config.ini key bindings with PSP button names) — only if the engine config format is simple.
8. **Updates**: check GitHub releases on start (opt-out), show what's new, download engine EBOOT update into
   app data; games marked Outdated after an engine update.

## Repo layout
`pspurp/core/` (no Qt: library, importers, audio, rtp, pbp/sfo, card, sync, saves, export, updates),
`pspurp/ui/` (Qt), `pspurp/engine/EBOOT.PBP` (bundled engine), `tests/` (pytest, core only, use tiny
synthetic games + one real small game from the local workspace if available), `packaging/` (PyInstaller specs,
AppImage script, ffmpeg fetch script), `.github/workflows/release.yml`.

## Tasks
1. **Core** (Opus): everything in pspurp/core with a typed API + pytest suite. Progress callbacks +
   cancel tokens for long jobs.
2. **UI** (Fable): Qt app on top of core: main window, library, add-game flow, PSP panel, sync plan,
   saves, export, settings, update dialog. Light/dark following the system. Jobs on QThreads.
3. **Packaging + release** (Opus): PyInstaller onefile Windows + AppImage Linux, bundled ffmpeg/7z/unrar,
   GitHub Actions on tag; engine EBOOT pulled from an engine release. Also: commit the engine fixes to a fork
   (cosh03/pspurp-easyrpg branch psp-pspurp), verify launcher mode in PPSSPP.
4. **Final review + one fix round**; end-to-end: import Space Funeral + Kidnapped (.lzh) + a zip, export,
   sync to a fake card dir, back up / restore saves, run an exported game in PPSSPP.

## Game systems (added 0.3.0)
Besides RPG Maker 2000/2003, the app puts on the PSP: **GBA / GB / GBC / NES** ROMs (RetroArch 1.21.0 — 1.22.2 lacks
kernel_functions.prx — with OUR rebuilt gpSP/Gambatte/QuickNES cores that return to the game picker, and a 150 KB
loader EBOOT per game), **PICO-8** carts (our FAKE-08 port), **Bitsy** games (our native player; extracted from the
exported HTML) and, **experimentally**, **LÖVE** games (LOVE-WrapLua native engine; automatic fixes + a per-game fix
registry + a compatibility check shown before install). One `GameSystem` per system in `pspurp/core/systems/`
(detection, library layout, branding keeping each player's SFO flags, game-picker entry, saves, settings); proven
PSP binaries are bundled under `pspurp/runtimes/` with licences (~15 MB). RetroArch is installed on the card on the
first sync of a ROM (official files: pinned buildbot download, bundled fallback) with the hardware-tested settings
merged into `PSP/RETROARCH/retroarch.cfg` (+ gpSP remap, no gpSP.opt). PICO-8 / Bitsy / LÖVE games always get their own
XMB icon (the game picker can't start them yet); ROMs follow the stick's layout.

## Later ideas
- Sync over PC-control (developer mode): the PSP writes files itself, live progress on the PSP.
