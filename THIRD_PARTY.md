# Third-party components and sources

PSPURP (this app) is Copyright (c) 2026 PSPURP contributors, under the GNU GPL v3 ([LICENSE](LICENSE)).
It bundles PSP binaries built from other open-source projects and from PSPURP's own component repositories.
Every binary below has its licence and a `SOURCE.txt` next to it in the app; this page lists them in one place,
with the repository that holds the exact source.

## Bundled PSP binaries

| Binary in the app | What it is | Licence | Source |
|---|---|---|---|
| `pspurp/engine/EBOOT.PBP` | RPG Maker 2000/2003 player (EasyRPG Player, PSP port, PSPURP fixes; version in `engine.json`) | GPL-3.0-or-later | [cosh03/pspurp-easyrpg, branch psp-pspurp](https://github.com/cosh03/pspurp-easyrpg/tree/psp-pspurp), upstream [EasyRPG/Player](https://github.com/EasyRPG/Player) |
| `pspurp/runtimes/pspurp-launcher/EBOOT.PBP` | PSPURP cover launcher | MIT | [cosh03/pspurp-launcher](https://github.com/cosh03/pspurp-launcher) |
| `pspurp/runtimes/pspurp-menu/pspurp_menu.prx` | HOME-menu plugin (PRO / ARK) | MIT | [cosh03/pspurp-menu](https://github.com/cosh03/pspurp-menu) |
| `pspurp/runtimes/pico8/EBOOT.PBP` | PICO-8 cart player (FAKE-08 with a PSP platform layer) | MIT (+ parts in its `LICENSE.md`) | [cosh03/pspurp-pico8, branch psp](https://github.com/cosh03/pspurp-pico8/tree/psp), upstream [jtothebell/fake-08](https://github.com/jtothebell/fake-08) |
| `pspurp/runtimes/tic80/EBOOT.PBP` | TIC-80 player (Lua carts) | MIT; blip_buf LGPL-2.1 (statically linked, source in the repo) | [cosh03/pspurp-tic80](https://github.com/cosh03/pspurp-tic80), upstream [nesbox/TIC-80](https://github.com/nesbox/TIC-80) |
| `pspurp/runtimes/love/EBOOT.PBP`, `wrapper/`, `fixes/` | LÖVE player (native engine + LOVE-WrapLua) | MIT | [cosh03/pspurp-love](https://github.com/cosh03/pspurp-love), upstream [LukeeGD/LOVE-WrapLua](https://github.com/LukeeGD/LOVE-WrapLua) |
| `pspurp/runtimes/love-physics/EBOOT.PBP` | the same LÖVE player built with `PHYSICS=1` (love.physics from LÖVE 11.5 over Box2D 2.3.2) | MIT + zlib (LÖVE, Box2D) | [cosh03/pspurp-love](https://github.com/cosh03/pspurp-love) |
| `pspurp/runtimes/love/default.ttf` | Bitstream Vera Sans (LÖVE's default font) | Bitstream Vera licence | [GNOME](https://download.gnome.org/sources/ttf-bitstream-vera/) |
| `pspurp/runtimes/bitsy/EBOOT.PBP` | Bitsy player (native reimplementation) | MIT | [cosh03/pspurp-bitsy](https://github.com/cosh03/pspurp-bitsy) |
| `pspurp/runtimes/bitsy/fonts/ascii_small.txt` | Bitsy's default font | MIT | [le-doux/bitsy](https://github.com/le-doux/bitsy) |
| `pspurp/runtimes/ags/EBOOT.PBP`, `exception.prx` | Adventure Game Studio 3.6 engine, PSP port | Artistic License 2.0 (+ parts in its `LICENSE.md`) | [cosh03/pspurp-ags, branch psp](https://github.com/cosh03/pspurp-ags/tree/psp), upstream [adventuregamestudio/ags](https://github.com/adventuregamestudio/ags) |
| `pspurp/runtimes/renpy/EBOOT.PBP` | Ren'Py subset player (experimental; plays games converted by the app, no Ren'Py or Python on the PSP) | MIT | [cosh03/pspurp-renpy](https://github.com/cosh03/pspurp-renpy) (`proto/psp/`) |
| `pspurp/runtimes/pspurp-link/pspurp_link.prx`, `EBOOT.PBP` | PSPURP link: the PSP side of the PC connection (PSPLink-derived usbhostfs + transfer engine + clock) | BSD-3-Clause (PSPLink's) | [cosh03/pspurp-link](https://github.com/cosh03/pspurp-link), upstream [pspdev/psplinkusb](https://github.com/pspdev/psplinkusb) |
| `pspurp/runtimes/retro-launcher/EBOOT.PBP` | retro loader (starts a RetroArch core and returns to the launcher) | MIT | [cosh03/pspurp-retro](https://github.com/cosh03/pspurp-retro) |
| `pspurp/runtimes/retroarch/official/*` | RetroArch 1.21.0 PSP release, unmodified | GPL-3.0-or-later | [libretro/RetroArch, tag v1.21.0](https://github.com/libretro/RetroArch/tree/v1.21.0) |
| `pspurp/runtimes/retroarch/cores/gpsp_libretro.PBP` | RetroArch 1.21.0 + gpSP core, PSPURP patches | GPL-3.0-or-later (gpSP: GPL-2.0-or-later) | patches + build script: [cosh03/pspurp-retro](https://github.com/cosh03/pspurp-retro) (`retroarch/`); core [libretro/gpsp](https://github.com/libretro/gpsp) at b0d5d27 |
| `pspurp/runtimes/retroarch/cores/gambatte_libretro.PBP` | RetroArch 1.21.0 + Gambatte core, PSPURP patches | GPL-3.0-or-later (Gambatte: GPL-2.0) | patches + build script: [cosh03/pspurp-retro](https://github.com/cosh03/pspurp-retro); core [libretro/gambatte-libretro](https://github.com/libretro/gambatte-libretro) at b285b08 |
| `pspurp/runtimes/retroarch/cores/quicknes_libretro.PBP` | RetroArch 1.21.0 + QuickNES core, PSPURP patches | GPL-3.0-or-later (QuickNES: LGPL-2.1) | patches + build script: [cosh03/pspurp-retro](https://github.com/cosh03/pspurp-retro); core [libretro/QuickNES_Core](https://github.com/libretro/QuickNES_Core) at dbf19f7 |
| `pspurp/runtimes/gamemaker/EBOOT.PBP` | GameMaker player (Butterscotch with a PSP platform layer) | AGPL-3.0; the PSP layer MIT (parts in its `LICENSE.md`) | [cosh03/pspurp-gamemaker](https://github.com/cosh03/pspurp-gamemaker); upstream [ButterscotchRunner/Butterscotch](https://github.com/ButterscotchRunner/Butterscotch), PSP parts from [SandstoneDev/butterscotch-psp](https://github.com/SandstoneDev/butterscotch-psp) |
| `pspurp/runtimes/godot/EBOOT.PBP`, `rt.pak` | Godot player: our own program and its engine in Lua, with code ported from Godot | MIT (parts in its `LICENSE.md`) | [cosh03/pspurp-godot](https://github.com/cosh03/pspurp-godot) |

Every PSP program here is linked with the C library of the [pspdev](https://github.com/pspdev) toolchain: PSPSDK (BSD), newlib
(BSD-style), libgcc (GPL-3.0 with the GCC Runtime Library Exception) and, in all but `pspurp-link`, a small part of
[pthread-embedded](https://github.com/pspdev/pthread-embedded) (start-up and locks), which is under the GNU LGPL 2.1
(`pspurp/third_party/godot_converter/licenses/LGPL-2.1.txt`). It is linked statically: each player's complete source, named above, is what
you need to link it again with a changed one.

The exact commit each binary was built from is in its `SOURCE.txt` (or `engine.json`). The GPL source offer for
the patched RetroArch cores is in `pspurp/runtimes/retroarch/LICENCE.txt`.

## Ren'Py converter (Python, runs on the PC)

| Files in the app | What it is | Licence | Source |
|---|---|---|---|
| `pspurp/third_party/anyascii/` | AnyAscii 0.3.3, Unicode to ASCII transliteration (romanises titles the PSP's fonts lack: CJK, Cyrillic…); its data blocks packed unchanged into `blocks.zip` | ISC (`LICENSE`) | [anyascii/anyascii](https://github.com/anyascii/anyascii) |
| `pspurp/third_party/renpy_converter/proto/`, `survey/analyze.py` | PSPURP Ren'Py converter and compatibility analyzer, a pinned copy (`PIN.json`; refreshed by `packaging/sync_renpy_converter.py`) | MIT (`LICENSE`) | [cosh03/pspurp-renpy](https://github.com/cosh03/pspurp-renpy) (`proto/`) |
| `pspurp/third_party/renpy_converter/proto/DejaVuSans.ttf` | DejaVu Sans 2.37, Ren'Py's default font (baked when a game ships none) | Bitstream Vera licence + public-domain changes (`DejaVuSans-LICENSE.txt`) | [DejaVu fonts](https://dejavu-fonts.github.io/) |
| `pspurp/third_party/renpy_converter/third_party/unrpyc/` | unrpyc, the Ren'Py script decompiler (reads `.rpyc` with a stub unpickler; never runs game code) | MIT (`LICENSE` there) | [CensoredUsername/unrpyc](https://github.com/CensoredUsername/unrpyc) at the commit in `PIN.json` |
| NumPy (Python package, release builds) | array maths for the texture conversion | BSD-3-Clause | [numpy/numpy](https://github.com/numpy/numpy) |

## Godot converter (Python, runs on the PC)

| Files in the app | What it is | Licence | Source |
|---|---|---|---|
| `pspurp/third_party/godot_converter/` | the Godot → PSP converter (gdconvert), a pinned copy (`PIN.json`; refreshed by `packaging/sync_godot_converter.py`) | MIT (`LICENSE`); parts by others: `THIRD_PARTY.md` and `licenses/` there | [cosh03/pspurp-godot](https://github.com/cosh03/pspurp-godot) |
| `pspurp/third_party/godot_converter/third_party/cslua/` | CSharp.lua's Lua runtime (CoreSystem.Lua) + the Godot C# API shim, copied into converted C# games; changed by PSPURP (`README.md` there) | Apache-2.0 (`LICENSE` there) | [yanghuan/CSharp.lua](https://github.com/yanghuan/CSharp.lua) |

## Fonts and other bundled files

| File | Licence | Source |
|---|---|---|
| `pspurp/assets/fonts/PressStart2P-Regular.ttf` | SIL OFL 1.1 (`PressStart2P-OFL.txt`) | [Press Start 2P](https://fonts.google.com/specimen/Press+Start+2P) by CodeMan38 |
| `pspurp/assets/fonts/PixelOperator*.ttf` | CC0 1.0 (`PixelOperator-CC0.txt`) | [Pixel Operator](https://www.dafont.com/pixel-operator.font) by Jayvee Enaguas |

## Fetched at build time (release packages only, not in this repository)

| Tool | Licence | Source |
|---|---|---|
| FFmpeg (Linux: John Van Sickle static build; Windows: gyan.dev essentials) | GPL | [ffmpeg.org](https://ffmpeg.org/download.html) |
| TinySoundFont (`tsf.h`, `tml.h`) + stb_vorbis, in `midisynth` (source: `packaging/midisynth`) | MIT (`tml.h`: zlib); public domain or MIT | [schellingb/TinySoundFont](https://github.com/schellingb/TinySoundFont), [nothings/stb](https://github.com/nothings/stb) |
| Lua 5.1.5 with parts of the Godot player (its picture code after Godot's `image.cpp`), FastNoiseLite, OpenSimplex noise, in `gdlua` (compiles the scripts of Godot games; source: `packaging/gdlua`, built by `packaging/build-gdlua.py`) | MIT; OpenSimplex: public domain (`gdlua-License.txt`) | [lua.org](https://www.lua.org/), [Auburn/FastNoiseLite](https://github.com/Auburn/FastNoiseLite), [smcameron/open-simplex-noise-in-c](https://github.com/smcameron/open-simplex-noise-in-c) |
| UndertaleModLib + Underanalyzer, in `gmxtool` (compiles GameMaker 6 to 8.1 games; a program of its own, its source and licences beside it: `gmxtool-*`; put there by `packaging/setup_gmxtool.py`) | GPL-3.0; MPL-2.0; .NET runtime MIT | [UnderminersTeam/UndertaleModTool](https://github.com/UnderminersTeam/UndertaleModTool), [UnderminersTeam/Underanalyzer](https://github.com/UnderminersTeam/Underanalyzer) |
| FluidR3Mono_GM.sf3 (sound font for the MIDI music of AGS games: Frank Wen, mono version Michael Cowgill) | MIT | [MuseScore 2.3.2](https://github.com/musescore/MuseScore/tree/2.3.2/share/sound) |
| 7-Zip 7zz / 7z.exe | LGPL-2.1 (+ unRAR restriction) | [7-zip.org](https://www.7-zip.org/), [ip7z/7zip](https://github.com/ip7z/7zip) |
| libdbus 1.14.10 (AppImage; built without systemd by `packaging/build-dbus.sh`) | AFL-2.1 or GPL-2.0-or-later (`libdbus-License.txt`) | [dbus.freedesktop.org](https://dbus.freedesktop.org/releases/dbus/) |
| Qt for Python (PySide6) and the other Python packages in `requirements.txt` | LGPL-3.0 / their own | [qt.io](https://www.qt.io/qt-for-python), PyPI |

See `packaging/fetch-tools.py` for the exact versions and download URLs.

PSPURP contains no games.
