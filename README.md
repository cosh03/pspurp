<p align="center"><img src="assets/brand/pspurp-logo-horizontal-2x.png" width="568" alt="PSPURP – PSP Ultimate Revival Project"></p>

# PSPURP – PSP Ultimate Revival Project

**Play itch.io games on your PSP.** Games made with RPG Maker 2000/2003 (EasyRPG), PICO-8, TIC-80, LÖVE (love2d),
Bitsy, Adventure Game Studio (AGS) and, as experiments, Ren'Py (visual novels), Godot and GameMaker, plus GBA/GB/NES
homebrew, on a custom-firmware PSP. A free Windows/Linux app
that finds and downloads the games, converts them, syncs your memory stick and backs up your saves.

Website: **https://pspurp.quire-studio.com** · Download: **[latest release](https://github.com/cosh03/pspurp/releases/latest)**

PSPURP is a desktop app for Windows and Linux plus a set of PSP homebrew players. You give the app a game (a
folder, an archive, a browser build, or a free game from itch.io), it makes the game ready for the PSP and copies
it to the memory stick. On the PSP, a cover launcher shows all your games in one place, starts each one with the
right engine, and comes back to the launcher when you quit. A HOME-menu plugin gives you brightness, battery,
volume and "back to PSPURP" inside every game. Your saves stay safe and can be backed up to the PC.

## Supported engines

| Games made with | PSP player | Based on | Status |
|---|---|---|---|
| RPG Maker 2000 / 2003 | [cosh03/pspurp-easyrpg (psp-pspurp)](https://github.com/cosh03/pspurp-easyrpg/tree/psp-pspurp) | [EasyRPG Player](https://easyrpg.org/) | Stable, tested on hardware |
| PICO-8 carts (`.p8`, `.p8.png`, browser builds) | [cosh03/pspurp-pico8 (psp)](https://github.com/cosh03/pspurp-pico8/tree/psp) | [FAKE-08](https://github.com/jtothebell/fake-08) by jtothebell | Works on hardware, most carts full speed |
| TIC-80 carts (`.tic`, Lua only) | [cosh03/pspurp-tic80](https://github.com/cosh03/pspurp-tic80) | [TIC-80](https://github.com/nesbox/TIC-80) by nesbox | Experimental, 69 of 99 popular carts work in the emulator |
| LÖVE (love2d) 11.x / 0.10 | [cosh03/pspurp-love](https://github.com/cosh03/pspurp-love) | [LOVE-WrapLua](https://github.com/LukeeGD/LOVE-WrapLua) + [LÖVE](https://love2d.org/)'s love.physics and [Box2D](https://box2d.org/) | Experimental, 2D games only |
| Bitsy 6.x – 8.x | [cosh03/pspurp-bitsy](https://github.com/cosh03/pspurp-bitsy) | [Bitsy](https://github.com/le-doux/bitsy) by Adam Le Doux (own native player) | Works on hardware |
| Adventure Game Studio 2.5 – 3.6 | [cosh03/pspurp-ags (psp)](https://github.com/cosh03/pspurp-ags/tree/psp) | [AGS](https://github.com/adventuregamestudio/ags) 3.6.3 | Experimental, tested on hardware with a few games |
| Ren'Py visual novels | [cosh03/pspurp-renpy](https://github.com/cosh03/pspurp-renpy) | own native player + PC converter (no Ren'Py or Python code runs on the PSP) | Experimental (on by default; Settings › Ren'Py visual novels); Slay the Princess – The Pristine Cut plays through |
| Godot 3 and 4 games | [cosh03/pspurp-godot](https://github.com/cosh03/pspurp-godot) | own native player (Lua runtime of Godot's scenes, 2D physics, UI) + own PC converter; exports are opened with [GDRE Tools](https://github.com/GDRETools/gdsdecomp) | Experimental: 2D games and small 3D ones; no C# ([Godot 3 C# only with extra tools](docs/ENGINES.md#godot)), no native plug-ins |
| GameMaker games (Studio 1 to 2024 with a data.win, and GameMaker 6 to 8.1 programs) | [cosh03/pspurp-gamemaker](https://github.com/cosh03/pspurp-gamemaker) | [Butterscotch](https://github.com/ButterscotchRunner/Butterscotch) + own PC converter | Experimental, tried in PPSSPP with 20 games; no games built as native code (YYC), no shaders, physics or 3D |
| GBA, Game Boy / Color, NES | [cosh03/pspurp-retro](https://github.com/cosh03/pspurp-retro) | [RetroArch](https://www.retroarch.com/) 1.21.0 + gpSP, Gambatte, QuickNES | Works on hardware (GBA sound can stutter) |

Games made with RPG Maker XP, VX, VX Ace, MV or MZ, Unity, Godot 4 C# games and GameMaker games built as native code
(YYC) can't run on the PSP; Ren'Py games
that are built around their own interfaces or heavy Python won't either. Details
per engine, known limits and compatibility numbers: **[docs/ENGINES.md](docs/ENGINES.md)**.

## Features

- **Import anything:** game folders, `.zip`, `.7z`, `.rar`, `.lzh`, `.tar.*`, self-extracting `.exe` installers
  (looked inside, never run), PICO-8/TIC-80 carts and browser (HTML5) builds of EasyRPG, PICO-8, love.js, Bitsy
  and TIC-80 games. Music is converted to formats the PSP can play, oversized pictures are shrunk for the card
  copy, and the original stays in your library.
- **Discover (itch.io):** browse free and paid games per engine (made-with lists and tags), with filters, covers
  and sizes. Sign in with your itch.io account (official OAuth, nothing typed into the app) to download free and
  owned games in one click.
- **Memory stick sync:** two-way sync, free-space preview, repair of damaged files, card health check, safe eject.
- **Saves:** never deleted by a sync; back up, restore and export them per game.
- **Two PSP layouts:** the PSPURP cover launcher (default): one XMB icon with covers, filters and sorting, and
  every game returns to it on quit; or one XMB icon per game.
- **HOME menu plugin** for PRO and ARK custom firmware.
- **Your PSP / modding wizard:** detects the model and firmware and walks you through making custom firmware
  permanent with the projects' own tools ([docs/MODDING.md](docs/MODDING.md)).
- **RTP helper** for RPG Maker games that need the free Run Time Package.
- **Translator:** automatic EasyRPG language packs for RPG Maker games (Anthropic API key, an
  installed Claude Code, or a custom endpoint); control codes are kept and lines are checked to fit.
- **Community:** shared game lists, chat and forum on [pspurp.quire-studio.com](https://pspurp.quire-studio.com).

## What you need

- A **PSP with custom firmware** (PSP-1000, 2000, 3000, Go or Street E1000). If your PSP already runs homebrew,
  you're set; if not, the app's *Your PSP* panel explains how ([docs/MODDING.md](docs/MODDING.md)).
- The PSP's USB cable (*Settings → USB Connection*) or a card reader.
- A 64-bit **Windows 10/11** or **Linux** computer.

## Download

Get the latest version from the [Releases page](https://github.com/cosh03/pspurp/releases/latest):

- **Windows:** `PSPURP-…-windows.exe` — double-click it, nothing to install. Windows may show "Windows protected
  your PC" the first time because the app isn't signed: click *More info → Run anyway*.
- **Linux:** `PSPURP-…-linux-x86_64.AppImage` — make it executable (`chmod +x PSPURP-*.AppImage`) and run it.

## Quick start

1. **Add a game.** Click **Add game** and pick the game's folder or download (or drag it onto the window), or
   find one on the **Discover** page.
2. **Connect your PSP** (USB mode) or put the memory stick in a card reader. It appears on the **Memory Stick** page.
3. **Sync.** Tick the games you want and press **Sync**, then eject safely. On the PSP, open **Game → Memory Stick**:
   each game has its own icon, or all of them sit behind one PSPURP cover launcher if you pick that layout
   in Settings.

The full guide (RTP, layouts, backups, troubleshooting, FAQ) is in **[docs/USER-GUIDE.md](docs/USER-GUIDE.md)**.

### Command line (Linux only)

The same sync works without the window, for scripts and terminals. This is Linux only for now: the Windows
`.exe` is a window-only build and prints nothing in a terminal.

```sh
./PSPURP-*.AppImage card                  # what's on the PSP (game ids)
./PSPURP-*.AppImage sync --dry-run        # what a sync would do
./PSPURP-*.AppImage sync --only ID,ID     # sync just these games
./PSPURP-*.AppImage --help                # every option, the ID forms and the exit codes
```

From source: `python -m pspurp card` / `sync` / `names`. Exit codes: 0 done, 1 error (a mistyped option
too), 2 doesn't fit on the memory stick, 3 some items failed or the sync stopped.

## Part of PSPURP

| Component | Repo |
|---|---|
| Desktop app (Windows/Linux) | [cosh03/pspurp](https://github.com/cosh03/pspurp) |
| PSP cover launcher | [cosh03/pspurp-launcher](https://github.com/cosh03/pspurp-launcher) |
| HOME-menu plugin (PRO/ARK) | [cosh03/pspurp-menu](https://github.com/cosh03/pspurp-menu) |
| RPG Maker 2000/2003 (EasyRPG Player fork) | [cosh03/pspurp-easyrpg, branch psp-pspurp](https://github.com/cosh03/pspurp-easyrpg/tree/psp-pspurp) |
| PICO-8 (FAKE-08 fork) | [cosh03/pspurp-pico8, branch psp](https://github.com/cosh03/pspurp-pico8/tree/psp) |
| TIC-80 | [cosh03/pspurp-tic80](https://github.com/cosh03/pspurp-tic80) |
| LÖVE (love2d) | [cosh03/pspurp-love](https://github.com/cosh03/pspurp-love) |
| Bitsy | [cosh03/pspurp-bitsy](https://github.com/cosh03/pspurp-bitsy) |
| Adventure Game Studio (AGS fork) | [cosh03/pspurp-ags, branch psp](https://github.com/cosh03/pspurp-ags/tree/psp) |
| GBA/GB/GBC/NES via RetroArch | [cosh03/pspurp-retro](https://github.com/cosh03/pspurp-retro) |
| Ren'Py visual novels | [cosh03/pspurp-renpy](https://github.com/cosh03/pspurp-renpy) |
| Godot 3 and 4 | [cosh03/pspurp-godot](https://github.com/cosh03/pspurp-godot) |
| GameMaker | [cosh03/pspurp-gamemaker](https://github.com/cosh03/pspurp-gamemaker) |
| USB link to the app | [cosh03/pspurp-link](https://github.com/cosh03/pspurp-link) |
| Fixes for single games | [cosh03/pspurp-fixes](https://github.com/cosh03/pspurp-fixes) |
| PSPLink fork (USB debugging) | [cosh03/pspurp-psplink, branch pspurp](https://github.com/cosh03/pspurp-psplink/tree/pspurp) |

The shared pixel theme used by the app, the launcher and the HOME menu is documented in [docs/THEME.md](docs/THEME.md).

## Based on / credits

PSPURP stands on the work of many open-source projects. Thank you!

- **[EasyRPG Player](https://github.com/EasyRPG/Player)** by the EasyRPG team — the RPG Maker 2000/2003 engine
  (GPLv3). PSP port by **[xeonliu](https://github.com/xeonliu/Player)**; our hardware fixes are in
  [cosh03/pspurp-easyrpg](https://github.com/cosh03/pspurp-easyrpg/tree/psp-pspurp).
- **[FAKE-08](https://github.com/jtothebell/fake-08)** by jtothebell and contributors — PICO-8 cart player (MIT),
  with z8lua by Sam Hocevar. Not affiliated with Lexaloffle; PICO-8 is a trademark of Lexaloffle Games.
- **[TIC-80](https://github.com/nesbox/TIC-80)** by Vadim Grigoruk (nesbox) and contributors (MIT).
- **[LOVE-WrapLua](https://github.com/LukeeGD/LOVE-WrapLua)** by LukeeGD, with the
  [fork by legendaryredfox](https://github.com/legendaryredfox/LOVE-WrapLua) (MIT).
- **[LÖVE](https://love2d.org/)** by the LÖVE Development Team — love.physics module (zlib) — and
  **[Box2D](https://box2d.org/)** 2.3.2 by Erin Catto (zlib). [Lua](https://www.lua.org/) 5.1 (MIT).
- **[Bitsy](https://github.com/le-doux/bitsy)** by Adam Le Doux (MIT) — our player is a native reimplementation;
  Bitsy's default font is bundled.
- **[Adventure Game Studio](https://github.com/adventuregamestudio/ags)** by Chris Jones and the AGS team
  (Artistic License 2.0).
- **[RetroArch](https://github.com/libretro/RetroArch)** and **[libretro](https://www.libretro.com/)** cores
  [gpSP](https://github.com/libretro/gpsp), [Gambatte](https://github.com/libretro/gambatte-libretro) and
  [QuickNES](https://github.com/libretro/libretro-quicknes) (GPL).
- **[pspdev / PSPSDK](https://github.com/pspdev)** toolchain and **[PSPLink](https://github.com/pspdev/psplinkusb)**
  (BSD) for building and debugging on the PSP; **[PPSSPP](https://www.ppsspp.org/)** for emulator testing.
- **[Qt / PySide6](https://www.qt.io/qt-for-python)** (LGPL) for the desktop UI.
- **[FFmpeg](https://ffmpeg.org/)** (GPL; Linux build by John Van Sickle, Windows build by gyan.dev) and
  **[7-Zip](https://www.7-zip.org/)** by Igor Pavlov (LGPL).
- Fonts: **[Press Start 2P](https://fonts.google.com/specimen/Press+Start+2P)** by CodeMan38 (OFL 1.1) and
  **[Pixel Operator](https://www.dafont.com/pixel-operator.font)** by Jayvee Enaguas (CC0); Bitstream Vera (LÖVE's
  default font).
- Custom firmware projects the modding wizard points to (never bundled): [ARK-4](https://github.com/PSP-Archive/ARK-4) /
  [ARK-5](https://github.com/PSP-Arkfive/ARK-5), [FasterARK](https://github.com/PSP-Arkfive/FasterARK),
  [CustomIPL](https://github.com/PSP-Arkfive/CustomIPL), [Infinity](https://github.com/DaveeFTW/Infinity) by DaveeFTW, PRO CFW.

Each bundled PSP binary in `pspurp/runtimes/` has its licence and a `SOURCE.txt` next to it; [THIRD_PARTY.md](THIRD_PARTY.md)
lists every bundled binary with the repository that holds its source.

RPG Maker is a trademark of its owners; PSP and PlayStation are trademarks of Sony Interactive Entertainment.
PSPURP is not affiliated with any of them, nor with itch.io. **PSPURP contains no games**: bring your own or download free ones.

## License

Copyright (c) 2026 PSPURP contributors. PSPURP is free software under the
[GNU General Public License v3](LICENSE). Bundled engines keep their own licences (see above,
[THIRD_PARTY.md](THIRD_PARTY.md) and `pspurp/runtimes/*/LICENSE*`).

## For developers

```sh
python -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python -m pspurp          # run from source (uses ffmpeg/7z from PATH)
.venv/bin/python -m pytest          # tests
python packaging/fetch-tools.py     # bundled ffmpeg + 7-Zip into pspurp/bin (pinned, sha256-checked)
python packaging/build-midi.py      # MIDI music of AGS games: small synth (needs gcc) + sound font into pspurp/bin
packaging/build-appimage.sh         # Linux AppImage; Windows: pyinstaller packaging/pspurp.spec
```

Releases are built by GitHub Actions when a `vX.Y.Z` tag is pushed. Engine updates are published as `engine-N`
releases with an `EBOOT.PBP` asset; the app offers them to users. After a new PSP player build, refresh the
bundled copy with `python packaging/refresh_runtimes.py <name>`. See [CONTRIBUTING.md](CONTRIBUTING.md) and
[CHANGELOG.md](CHANGELOG.md).
