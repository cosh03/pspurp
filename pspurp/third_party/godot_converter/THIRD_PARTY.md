# Parts by others

Everything not named here is by PSPURP contributors, MIT (`LICENSE`). Nothing in this repository is under the GPL or another copyleft licence; the
finished `EBOOT.PBP` has one small part from the toolchain that is (pthread-embedded, LGPL-2.1, last table).
"In": P = in the player's files (`EBOOT.PBP`, `rt.pak`), C = in the converter, G = goes into converted games.

| Part | Where | In | By | Licence |
|---|---|---|---|---|
| Godot Engine: code ported to C, Lua and Python | `runtime/c/phys/`, `runtime/c/phys3d/`, and files in `runtime/c/`, `runtime/lua/`, `importer/`, `transpiler/` that name Godot's source files | P C | Godot Engine contributors; Juan Linietsky, Ariel Manzur | MIT, `licenses/Godot-MIT.txt` |
| Godot Engine: default themes and their icons | `runtime/lua/engine/gui/` | P | the same | MIT |
| Godot Engine: the bitmap font of Godot 3 | `importer/gdimport/data/g3_*` | C G | the same (its `COPYRIGHT.txt` names no other source for it) | MIT |
| Godot Engine: list of classes, methods, defaults and renames | `apidb/data/`, `transpiler/gd2lua/rt_accessors.txt` | C | made with the engine's own `--doctool` and API dumps; the descriptions (CC BY 3.0) are left out | MIT |
| Godot Engine: plural rules | `importer/gdimport/data/plural_rules.json` | C G | the same; from the gettext table and Unicode CLDR | MIT |
| Godot's C# library: `Mathf`, `StringExtensions`, as Lua made by CSharp.lua | `third_party/cslua/gscore/` | C G | the same | MIT |
| Bullet: GJK/EPA, hinge and 6-DOF joints, by way of Godot | `runtime/c/phys3d/gjk3d.c`, `joint3d.c` | P | Erwin Coumans, Nathanael Presson | zlib, `licenses/Bullet-zlib.txt` |
| Open Dynamics Engine: cylinder colliders, by way of Godot | `runtime/c/phys3d/sat3d.c` | P | Russell L. Smith, Alen Ladavac, Nguyen Binh | BSD-3-Clause (ODE's BSD choice), `licenses/ODE-BSD-3-Clause.txt` |
| Chipmunk2D: joint constraints, by way of Godot | `runtime/c/phys/joint2d.c` | P | Scott Lembcke | MIT, `licenses/Chipmunk-MIT.txt` |
| Easing functions, by way of Godot | `runtime/c/easing.h` | P | Robert Penner | MIT, `licenses/Penner-MIT.txt` |
| PCG32 random numbers, by way of Godot | `runtime/lua/core/gs.lua`, `runtime/c/fastpath.c`, `particles.c` | P | M.E. O'Neill | Apache-2.0, `licenses/Apache-2.0.txt`; rewritten in Lua and C |
| SMAZ code book | `importer/gdimport/opttrans.py` | C | Salvatore Sanfilippo | BSD-3-Clause, `licenses/SMAZ-BSD-3-Clause.txt` |
| Lua 5.1.5 with PSP changes | `third_party/lua-5.1.5/`, `third_party/pspurp-love/native/third_party/` | P C | PUC-Rio | MIT, `licenses/Lua-MIT.txt` |
| pspurp-love's PSP core (`native/core`, without Box2D) | `third_party/pspurp-love/`, `third_party/pspurp/` | P C | PSPURP contributors, [cosh03/pspurp-love](https://github.com/cosh03/pspurp-love) | MIT, `licenses/pspurp-love-MIT.txt` |
| FastNoiseLite | `third_party/noise/FastNoiseLite.h` | P C | Jordan Peck and contributors | MIT, in the file |
| OpenSimplex noise in C | `third_party/noise/open-simplex-noise.*` | P C | Kurt Spencer, Stephen M. Cameron; changed by Godot | public domain (Unlicense) |
| stb_image, stb_image_write | `third_party/stb/` (desktop build); the PSP build takes the same `stb_image.h` from pspdev | P | Sean Barrett and others | public domain or MIT, in the files |
| GodotSteam: names, constants, answers without Steam | `runtime/lua/engine/steam_data.lua`, `steam_const.lua` | P | GodotSteam contributors | MIT, `licenses/GodotSteam-MIT.txt` |
| gdtoolkit: GDScript grammars and indenter, changed | `gdparse/g3/`, `gdparse/g4/` | C | Pawel Lampe and contributors | MIT, `gdparse/LICENSE.gdtoolkit` |
| lark 1.2.2 | `gdparse/_vendor/lark/` | C | Erez Shinan | MIT, `gdparse/_vendor/LICENSE.lark` |
| CSharp.lua: its Lua library, changed, and our patches to the compiler | `third_party/cslua/CoreSystem.Lua/`, `patches/` | C G (C# games) | YANG Huan and contributors | Apache-2.0, `third_party/cslua/LICENSE`, `licenses/Apache-2.0.txt`; what we changed: `third_party/cslua/README.md` |
| Open Sans SemiBold 3.003 | `importer/gdimport/data/default.ttf` | C G | The Open Sans Project Authors | OFL-1.1, `licenses/OFL-1.1-OpenSans.txt` |
| Open Sans SemiBold 1.10 | `importer/gdimport/data/default_40.ttf` | C G | Google Corporation (Ascender) | Apache-2.0, `licenses/Apache-2.0.txt` |

"G": letters of these fonts, or this Lua library, become part of a converted game that uses them.

## Linked into EBOOT.PBP from the toolchain, not in this repository

| Part | Licence |
|---|---|
| PSPSDK | BSD-style, `licenses/PSPSDK-BSD.txt` |
| newlib | BSD-style licences, [COPYING.NEWLIB](https://github.com/pspdev/newlib/blob/09d1adaf18bdac953fc401deb3c04e41ae9ee510/COPYING.NEWLIB) |
| pthread-embedded: start-up and locks for newlib | LGPL-2.1, `licenses/LGPL-2.1.txt`; linked statically, everything to link the player again with a changed one is in this repository; [its source](https://github.com/pspdev/pthread-embedded/tree/97fe4ce006b420894f2bcaeb530d1f1f53111fc2) |
| libgcc | GPL-3.0 with the GCC Runtime Library Exception: no terms for the program |
| zlib 1.3.1 | zlib, `licenses/zlib.txt` |

Godot is a trademark of the Godot Foundation. Steam is a trademark of Valve. This project belongs to neither.
