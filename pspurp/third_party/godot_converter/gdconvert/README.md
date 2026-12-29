# gdconvert: the one convert command for PSPURP (SPEC ~/pspurp/work/godot-engine/SPEC.md §3, part C)

```
python3 -I gdconvert <src> <out> [--budget MB] [--scale-mode auto|pixel|smooth] [--screen-fit auto|fit|integer|crop]
      [--gdre PATH] [--gdlua PATH] [--svg rsvg|qt] [--music-kbps N] [--sfx-rate auto|22050|44100] [--jobs N] [--work DIR] [--keep-work] [--json] [--keep-translations]
```
In-process from the app's worker: `sys.path` += repo root, `importer/`, `transpiler/`; `from gdconvert.__main__ import main;
main([...])` (returns the exit code). Frozen apps: the importer uses a ProcessPoolExecutor, so the worker entry needs
`multiprocessing.freeze_support()` (or `--jobs 1`, still one child process).

**src**: project dir (the shallowest `project.godot` within 4 levels), `project.godot`, `.pck`, an executable with an
embedded pck (`.exe`/`.x86_64`/…; `game.exe` + `game.pck` next to it also works), a web export dir (`index.pck`), or a
`.zip`/`.tar.*` of any of these (Windows/Linux/web/macOS `.app` zips; unpacked into the scratch dir, `..`/absolute
members skipped). Engine version of exports = the PCK header (`godot.json engine`), passed to the importer.
Exports need GDRE (`--gdre`, else `$GDRE_TOOLS`, else `gdre_tools` on PATH): `gdre_tools --headless --recover=<pck|exe>
--output=<dir>`. Projects need no GDRE and no real Godot.

**Tools**: `--gdlua` (else `$GDLUA`, `<repo>/build/gdlua`, `gdlua` on PATH): host bytecode
compiler (`make -f runtime/Makefile.sdl` → `build/gdlua`; Windows: `make -f runtime/Makefile.sdl gdlua-win
WINCC="zig cc -target x86_64-windows-gnu"` → `build/win/gdlua.exe`). Without it the game Lua stays source (works,
slower boot; `bytecode: false` in godot.json and the done event); `none` asks for that, a named gdlua that does not exist is an
error (`needs:gdlua`, exit 3). `--svg qt` renders SVG textures/icons with PySide6 QtSvg instead of rsvg-convert.
`--music-kbps N` (32-128, default 96; or `$GDPSP_MUSIC_KBPS`): MP3 rate of music and sounds over 5 s, mono below 64 (32 = 0.24 MB a minute).
`--sfx-rate auto|22050|44100` (or `$GDPSP_SFX_RATE`): rate of the decoded copies of effects up to 5 s (audio.py plan_pcm). auto: mono ones
and stereo ones up to 1 s keep the source's rate (up to 44100 Hz), for at most 1 MB more card and memory than 22050 Hz stereo frames; 44100:
all of them (stereo costs twice as much, 12 MB cap); 22050: least memory. report.json import.pcm.low_rate lists what stayed at 22050 Hz.
C#: Godot 3 Mono projects/exports convert when the cs2lua toolchain is installed (`$CSLUA_HOME`: .NET SDK + built
CSharp.lua launcher, third_party/cslua/README.md; server default `/opt/cslua/tools`): cs2lua runs
after gd2lua and writes `cs/` (CoreSystem, game Lua, `cs/scripts.lua`), compiled to bytecode and packed like `gd/`.
Without the toolchain, and always for Godot 4 .NET: `unsupported:csharp`.

**Extra resource packs**: an export whose scripts call `load_resource_pack` / `LoadResourcePack` gets the other
packs of the same Godot major next to it (its folder and 2 levels below, e.g. Project Kat's `pack/*.pck`) recovered
with GDRE and merged into the project in path order (later files replace earlier ones, as at runtime; their own
project settings stay out). Translation packs (named `translation*`/`lang*`/`locale*`/`i18n`/`l10n`, or only
.po/.mo/.translation files and no scenes/scripts) are dropped unless `--keep-translations`. The main pack of an export
folder is the shallowest one (web: `index.pck`); an executable with an embedded pack wins over deeper `.pck` files.

**Paths outside the project**: a pack can hold files under the developer's own path (`D:/Programming/Game/snow.png`, `/home/...`,
`user://`, `res://../`), which GDRE can't recover. pckfix.py then gives GDRE a corrected copy of the pack in the work folder (removed
after; the source stays as it is): the first 6 bytes of such a path become `res://`, in the directory and in every file that names it.
The log lists them ("outside path in the pack").

**Files the app must vendor** (the pinned converter): `gdconvert/ importer/ transpiler/ gdparse/ apidb/ common/` +
`runtime/tools/{mkgamebc.lua,lbc.lua}` (bytecode step). Converter build = `$GDCONVERT_COMMIT`, else `PIN.json
"commit"` at the copy's root, else `git rev-parse --short HEAD`.

**out/** (only files gdconvert writes are replaced on a re-convert; `save/`, `gdrt.ini`, `controls.cfg` stay):
- `psp_assets.pak`: the whole game (LPAK v1: scripts as PSP bytecode, scenes, textures, fonts, sounds, MP3s ≤ 512 KB).
- `<rel>.mp3`: MP3s over 512 KB, loose at their game path (pcore streams them).
- `godot.json`: the result (also on refusal/crash). Card files = `card_files`.
- `gdconvert.log`, `report.json` (importer + gd2lua reports), `icon.png` (the project icon, if readable): desktop only.

**godot.json** (`format` 1): `abi` (int, common/abi.py), `converter` (commit), `source` {path, kind project|pck|exe|web,
engine}, `options` {budget_mb, scale_mode, screen_fit}, `title`, `icon` ("icon.png" or null), `godot` (3|4), `engine`
("4.3.0" / "3.5.2" / G4 minor "4.4" / G3 project: null), `verdict` ok|warn|fail, `missing` (API names gd2lua could not map +
`node:<Type>` for unknown node types and `node:<Type> (<feature>)` for a feature of a known one the player lacks, ≤ 60), `problems` (count of convert errors), `budget_mb`, `tex_est_kb`,
`scale_mode` pixel|smooth, `screen_fit` (fit mode), `tex_filter`, `viewport` [w, h], `controls` {actions (InputMap
order), psp_map {button: [actions]}: the importer's default map; buttons up/down/left/right/cross/circle/square/
triangle/l/r/start/select; psp_keys {button: key name}: a button without an action that sends a keyboard key ({"start": "Escape"} or {}); mouse_ui {mouse, clicks, buttons, focus, why}: `mouse` true = the menus need a pointer
(clickable buttons / pointer reads and no menus that navigate by focus, importer/gdimport/mouseui.py): the app then defaults
the game to stick = mouse and Cross = left click; the package does the same by itself when it has no controls.cfg}, `bytecode`, `card_files`, `card_bytes`, `card_kb` (32 KB clusters), `pak_entries`, `seconds`,
`log`; C# games: `csharp` {godot 3, files, lua_files, lua_kb, scripts, unbound_scripts, stubbed, syntax_errors,
stub_namespaces} (full cs2lua report in report.json `cs2lua`; unbound scripts count as `missing` "cs:<res>", stubbed
statements and syntax errors as `problems`); merged exports: `packs` {merged, dropped, failed} (paths relative to the
export folder). On failure: `verdict: "fail"`, `reason`, `message` (the sentence to show), `detail`.

**--json progress** (stdout, one object per line; the converters' own prints go to gdconvert.log):
`{"event": "progress", "stage": detect|recover|import|transpile|bytecode|pack, "pct": 0-100, "msg"}`, then exactly one of
`{"event": "done", "ok": true, "verdict", "title", "engine", "missing", "card_bytes", "godot_json"}` or
`{"event": "error", "reason", "message", "detail"[, "log"]}`.

**Exit / reasons**: 0 converted (verdict ok|warn); 2 refused: `unsupported:csharp` "This Godot game uses C#, which the PSP
player can't run." (Godot 4 when the game uses a C# script, `detail` names them: an autoload, scene, resource or script of the
game refers to it; a [dotnet] section, .csproj or unused .cs file alone is fine; Godot 3 Mono without the cs2lua toolchain) · `unsupported:gdextension` (GDExtension/GDNative used by the game; an editor plugin's own library
under `addons/<x>/` with a plugin.cfg is ignored) · `unsupported:godot2` (engine.cfg, pack major < 3) · `unsupported:encrypted` "This export is
encrypted." (encrypted pck directory/files, Godot 3 `.gde` scripts) · `unsupported:empty`; 3 input/tool:
`unsupported:not_godot`, `needs:gdre`, `needs:gdlua`; 1 crash: `reason: "crash"`, message "Couldn't convert this game (details in
<log>)". Texts: `gdconvert/source.py MESSAGES`.

## Card layout and launch (shared player)
```
PSP/GAME/PSPURP/players/godot/EBOOT.PBP   make -f runtime/Makefile.psp player [PLAYER=dir] -> build/psp/player/
PSP/GAME/PSPURP/players/godot/rt.pak      every runtime file (LPAK: engine/core Lua bytecode, theme PNGs, "ABI")
PSP/GAME/PSPURP/games/<id>/psp_assets.pak + big *.mp3   (gdconvert card_files)
                          controls.cfg  gdrt.ini  pspurp.json   (written by the app)
                          save/ = user:// only;  log/ = run output (log.txt, meta.json, shots; gdrt.ini out=)
                          lastrun.log, native_log.txt (pcore)
```
Launch: `{system: "godot", eboot: "players/godot/EBOOT.PBP", args: [<game folder>]}`: argv[1] = game folder, argv[2] =
the launcher EBOOT (pcore_rt_boot). Quit (get_tree().quit(), L+R+Start, OOM, fatal) chain-loads argv[2]. Module name
`PSPURP GODOT`. The player opens `<EBOOT dir>/rt.pak` (falls back to `<EBOOT dir>/rt/` loose, then `rt/` entries in
the game pak = per-game play folders, runtime/tools/playpkg.py). ABI: rt.pak "ABI" ≠ player → "The Godot player files
don't match. Sync again from PSPURP."; game manifest abi ≠ player → "This game was converted by an older/a newer PSPURP.
Sync it again from PSPURP." (pcore error screen, then back to the launcher). Games without an abi (older conversions) run.

**gdrt.ini** user keys (load time, override the conversion): `scale_mode=pixel|smooth` (also resets the fit to the mode's
default unless screen_fit is given), `screen_fit=auto|fit|integer|crop`, `filter=nearest|linear` (every texture and the
default canvas filter). Texture budget is convert time (`--budget`, reconvert). Test keys unchanged (quit_after, shots, …).

**controls.cfg** (engine godot): kinds `key:` `pad:` `mouse:` `none` and `act:<action>` = the game's InputMap action
(percent-encode spaces/commas/`%`, ≤ 39 bytes as written, i.e. encoded: `%20` counts 3; several per button allowed, mixed with other kinds).
A button the file leaves empty keeps the importer's `psp_map` and `psp_keys` (preset "godot-default" = empty file body).
