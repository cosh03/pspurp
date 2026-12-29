# PSPURP user guide

PSPURP (PSP Ultimate Revival Project) puts RPG Maker 2000/2003, PICO-8, TIC-80, LÖVE, Bitsy, Adventure Game
Studio and GBA/GB/NES games on a custom-firmware PSP, and, as experiments, Ren'Py, Godot and GameMaker games. This
guide covers installing the app, adding games, syncing the memory stick, saves, modding your PSP, and fixing common
problems.

Website: https://pspurp.quire-studio.com · Downloads: https://github.com/cosh03/pspurp/releases/latest

- [1. Install](#1-install)
- [2. First run](#2-first-run)
- [3. Add games](#3-add-games)
- [4. Discover games on itch.io](#4-discover-games-on-itchio)
- [5. Sync to the memory stick](#5-sync-to-the-memory-stick)
- [6. How games appear on the PSP](#6-how-games-appear-on-the-psp)
- [7. Saves and backups](#7-saves-and-backups)
- [8. Your PSP: custom firmware](#8-your-psp-custom-firmware)
- [9. Playing on the PSP](#9-playing-on-the-psp)
- [10. Troubleshooting](#10-troubleshooting)
- [11. FAQ](#11-faq)

## 1. Install

**Windows 10/11 (64-bit):** download `PSPURP-…-windows.exe` and double-click it. There is nothing to install.
SmartScreen may say "Windows protected your PC" because the app isn't code-signed: click *More info → Run anyway*.

**Linux (x86-64):** download `PSPURP-…-linux-x86_64.AppImage`, make it executable
(`chmod +x PSPURP-*.AppImage` or *Properties → Allow executing*) and run it.

The app checks GitHub for new versions on start (turn this off in **Settings**). New PSP player builds are offered
the same way and installed on the memory stick at the next sync.

Where the app keeps its data:

| | Windows | Linux |
|---|---|---|
| Library, settings, logs | `%LOCALAPPDATA%\PSPURP` | `~/.local/share/pspurp` |
| Cache (covers, downloads) | `%LOCALAPPDATA%\PSPURP\cache` | `~/.cache/pspurp` |

Set `PSPURP_HOME` to keep everything in one folder (for example on a USB drive).

## 2. First run

A short guide asks how games should appear on the PSP (one icon per game, or one PSPURP launcher icon) and where to
keep the library. Everything can be changed later in **Settings**.

## 3. Add games

Click **Add game** or drag a file or folder onto the window. PSPURP accepts:

- a **folder** containing the game (any folder above it works too);
- **.zip, .7z, .rar, .lzh, .tar.gz/.bz2/.xz** archives;
- **self-extracting .exe installers** (the files are taken out; the .exe is never run);
- **PICO-8** `.p8` / `.p8.png` carts, **TIC-80** `.tic` carts, **LÖVE** `.love` files or folders with `main.lua`;
- **browser (HTML5) builds** made with EasyRPG, PICO-8, love.js, TIC-80 or Bitsy;
- **Godot** games: the project folder, a `.pck` or the exported game (a helper is downloaded once for exports);
- **GameMaker** games: the folder or zip with `data.win`, or the game's `.exe` (GameMaker 6 to 8.1 too);
- **AGS** games (the Windows `.exe` with its data), **GBA/GB/GBC/NES** ROMs.

The app detects the engine, converts what the PSP can't read (music, oversized pictures, AGS sprite files) into a
PSP copy, and keeps your original untouched. The game's page shows notes such as *Needs RTP* or LÖVE features the
PSP can't do. Engine details and limits: [ENGINES.md](ENGINES.md).

### The RTP (RPG Maker only)

Many RPG Maker 2000/2003 games rely on the **RTP** (Run Time Package), a free pack of shared graphics and sounds.
PSPURP downloads the official RTP packs itself when a game needs them (Settings → *download RTP automatically*).
You can also point **Settings → RTP folder** at an installed RTP and press **Add RTP files to games that need
them**. Only the files a game actually uses are copied.

## 4. Discover games on itch.io

The **Discover** page lists games from [itch.io](https://itch.io) for every supported engine (made-with lists and
tags), with covers, prices, download sizes, search and filters. Choose engines in the **Engines** menu.

Sign in with your itch.io account (*Sign in to itch.io*; your browser opens, nothing is typed into PSPURP) to get
**Download & add** on free and owned games and a list of **Your itch games**. Paid games you don't own show
*Buy on itch.io*. PSPURP only uses itch.io's official API and public feeds; your sign-in stays on this computer and
**Sign out** revokes it.

## 5. Sync to the memory stick

1. Connect the PSP (*Settings → USB Connection* on the PSP) or put the memory stick in a card reader. It appears on
   the **PSP** page (on Linux PSPURP can mount a stick that isn't mounted yet). On Linux a PSP whose PSPURP launcher
   is open can stay in it: plug in the cable and it connects by itself.
2. Tick the games you want on the PSP. The space bar shows what the sync adds and frees.
3. Press **Sync**. PSPURP copies games and the players they need, updates changed games in place, and checks every
   file's size afterwards. Damaged files can be repaired with one click.
4. Press **Eject** and wait for it before unplugging.

A sync that is interrupted (cable out, battery empty, the app closed) can't leave half a game behind unnoticed: the next
one goes on from there.

Sync is two-way: games copied to the stick by hand or by another computer are recognised and can be taken into the
library. Set a game to *Keep on PC only* to remove it from the stick without deleting it from the library.

If the stick wasn't removed cleanly, a **card health** banner offers a file system check (fsck on Linux, chkdsk on
Windows).

## 6. How games appear on the PSP

**Settings → How games appear on the PSP**:

- **One icon per game** (default): every game is its own entry under *Game → Memory Stick*, with its cover.
- **PSPURP launcher:** one *PSPURP* icon opens a cover launcher with all your games, filters and sorting. Each
  game starts in its engine and returns to the launcher when you quit.

The change is applied at the next sync; saves move along. The **PSPURP menu** (a CFW plugin) can replace the HOME
dialog inside games with brightness, volume, battery and *Back to PSPURP*; it is installed at sync for PRO and ARK
firmware and can be turned off in Settings.

## 7. Saves and backups

Saves stay in each game's folder on the memory stick (or the player's folder for PICO-8, RetroArch's save folders
for ROMs). **A sync never deletes saves**, not even when a game is updated or removed. The **Saves** page backs up
saves to the computer, restores them, and exports a backup as a .zip; it works over the link (USB or WiFi) as well
as in USB drive mode. **With two PSPs, each keeps its own progress**: newer saves from the other PSP are listed on the PSP
page without a tick, and tick them if you want to go on from there (this PSP's saves are backed up first). The same goes
for backups that don't say which PSP they are from. A backup you restore stays on the PSP: the next sync doesn't bring the
newer saves back (they stay in the save history, and you can restore them the same way). If copying saves to the PSP
breaks off, the next sync finishes it, unless you have saved on the PSP since. Ticks and removals you haven't synced yet wait for the PSP you made
them on. A game's saves aren't restored while that game runs on the PSP. RPG Maker games also get a quick save
(Select + R) and an autosave slot.

## 8. Your PSP: custom firmware

PSPURP's PSP players are homebrew, so the PSP needs custom firmware (CFW). The **Your PSP** panel on the PSP
page reads the model and firmware (written by the launcher at each start) and a wizard explains the next step:

- Firmware 6.60/6.61 without CFW: **ARK-5 via FasterARK**, made permanent with **CustomIPL**.
- Already on PRO or ME (temporary): **Infinity 2** makes it permanent; or move to ARK-5.
- The app only downloads the installers from the projects' own GitHub releases (pinned, checksum-verified), copies
  them to the stick, and shows plain steps. It never bundles Sony firmware and never writes to the PSP's system
  area; the installers run on the PSP and ask there first.

The full research, per model, with sources: [MODDING.md](MODDING.md). Modding a console always carries some risk;
keep the battery charged and follow each tool's own instructions.

## 9. Playing on the PSP

| Action | Buttons |
|---|---|
| Quit a game (back to the launcher) | **L + R + Start** (hold) |
| Leave to the XMB | **HOME → Yes** |
| RPG Maker quick save menu | **Select + R** |
| LÖVE / AGS view modes | **Select + L** |
| LÖVE / AGS mouse pointer | analog stick, Cross / Circle to click |
| Ren'Py mouse cursor on / off | **Select + R** (or *Preferences → Mouse cursor*) |

## 10. Troubleshooting

**The game doesn't appear on the PSP.** Check that the PSP runs custom firmware and that the sync finished. Games
are in `PSP/GAME/`. If the stick was full, PSPURP said so before copying.

**A game stops or returns to the launcher at once.** Sync once with the PSP connected: PSPURP copies the game's
`lastrun.log` and shows the reason on the game's page (out of memory, game error, missing file…).

**A game asks to be rebuilt after an update of PSPURP.** A newer converter shows more of it, and a Ren'Py game converted by
PSPURP 0.5 doesn't start on the new player at all. Press **Rebuild** on its page; if PSPURP asks for a file, pick the
download the game came from. The saves stay. Until then a game that still runs is left as it is on the PSP.

**No music or sound.** Remove the game and add it again (the conversion may have been interrupted). Files listed as
not convertible are damaged or in an unusual format.

**Pictures show as a checkerboard (RPG Maker).** Images over 2048 px can't be shown on the PSP; PSPURP warns about
them at import.

Checkerboards everywhere in a Japanese game (Yume Nikki …) mean it was synced by PSPURP 0.5.9 or older, which
couldn't store Japanese file names: update PSPURP and sync again. If you had added the game as a zip, add the zip once
more and sync that copy; keep the old one until you have moved your save (its save backups go when you remove it).

**The cursor drifts in a Ren'Py game.** The analog stick is worn. Set *Preferences → Stick dead zone* to Large, or
turn the cursor off with **Select + R** and play with the D-pad.

**A game is slow.** The PSP has a 333 MHz CPU and 32/64 MB of RAM. LÖVE, TIC-80 and AGS games that are heavy on a
PC will be slow; see [ENGINES.md](ENGINES.md).

**The PSP powers off or freezes when a game starts.** Please report it with the `lastrun.log` (see below). These
are usually hardware-only bugs the emulator doesn't show.

**Eject takes long / the stick reports errors.** Use **Eject** and wait; if a card health banner appears, run the
check it offers.

**A Godot or Ren'Py game couldn't be converted.** The message names the reason and a log in the data folder's
`convert-logs` (the newest few stay there). Attach it to an issue.

**The app crashed.** A `crash.log` is written to the data folder (see [Install](#1-install)). Attach it to an issue.

Report problems at https://github.com/cosh03/pspurp/issues with the game name, engine, PSP model, and logs.

## 11. FAQ

**Is PSPURP free?** Yes, free and open source (GPLv3).

**Are games included?** No. Bring your own games or download free ones from itch.io through Discover. Please
support the developers.

**Which PSP models work?** PSP-1000, 2000, 3000, Go and Street E1000 with custom firmware. LÖVE and AGS games need
the 64 MB models (everything except the PSP-1000).

**Does it work with PPSSPP?** Yes: export or sync to PPSSPP's memory stick folder. PPSSPP is faster than a real PSP,
so speed there is a best case.

**Can it run Godot or GameMaker games?** Many, experimentally: PSPURP converts them on your computer (Godot 3 and 4,
GameMaker 6 to 2024). What can't run is refused with the reason: Godot games in C#, native plug-ins, GameMaker games built as
native code (YYC). See [ENGINES.md](ENGINES.md).

**Can it run RPG Maker XP/VX/MV/MZ or Unity games?** No; those engines can't run on the PSP. Ren'Py visual
novels can, experimentally, as long as they don't rely on their own interfaces or
heavy Python.

**Will a sync delete my saves?** No. Saves are never deleted by PSPURP.

**Does PSPURP run anything from the games on my PC?** No. Installers are unpacked, never executed.

**Is PSPURP affiliated with Sony, Lexaloffle, itch.io or the engine projects?** No. It builds on their open-source
work; see the credits in the [README](../README.md#based-on--credits).
