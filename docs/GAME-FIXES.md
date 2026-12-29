# Game fixes

Some games need changes of their own to run on the PSP: **game fixes**. Engines, players and converters stay general; what
one game needs is data in a public repo of its own (`pspurp-fixes`), which PSPURP reads and applies by itself. The file a
fix is stored in is called a pack. Code: `core/fix_pack.py` (format, checks, edits), `core/game_fixes.py` (index, signature, matching, per-game
record), `core/godot_fix.py` (Godot conversion with a pack).

## What happens
- **A game is added or converted again**: PSPURP gets the index (at most every 10 minutes), looks for a pack made for
  exactly these files, and applies it. No question is asked.
- **A game already in the library** is only looked up when its page is opened. The page says "Fix available"; the fix
  is used at the next conversion, whatever starts that. PSPURP starts none for it and saves are never touched.
- **Off switch** on the game's page, remembered per game (`games/<id>/fix-options.json`, in every backup). It counts
  from the next conversion on.
- **A pack that fails** (download, checks, an edit that doesn't fit, a conversion error): the game is converted
  without it, and the page says so and why. A game that already has its fix is not made worse: when it is converted
  again and the fix can't be used, or a needed one left the list, the present build stays and the error says why
  (without a download or a list it is tried again later). Switching the fix off converts it without.
- **No match**: nothing happens. If a file has the name a pack knows, but other content, the page has one line:
  "A fix exists for version X of this game."
- **Offline / no repo**: the index kept from last time counts. The request gives up after 5 s and is then left out for
  10 minutes. Adding a game works as before.

"Check for updates" off in the settings stops the look from a game's page; adding or converting a game still asks.

Only the whole index (and then the pack that matched) is requested. No request names a game that has no pack, and no
hash is ever sent. (Whoever serves the packs can see which pack was fetched, as with any download.)

## Trust
- `index.signed` is one file, so signature and content can't get out of step: the first line is
  `pspurp-fixes 1 <key id> <base64 Ed25519 signature>`, the rest is the JSON index. Signed are the bytes
  `PSPURP fixes index 1\n` + JSON.
- The public keys are in `game_fixes.KEYS` (`fixes-1` since 0.7.0). While that is empty PSPURP asks for nothing and applies nothing.
  `TEST_KEYS` count only together with `$PSPURP_FIXES_URL` (a test index: http(s) or file URL), and never in a packaged app.
- The index holds size and SHA-256 of every pack; a file that differs is not opened.
- `serial` grows with every index. A lower one than PSPURP has seen, or the same with other content, is not used.
- The signature is checked again each time the kept index is read.
- A stolen or withheld index can keep users on the newest index they have seen, not bring back an older one. Dropping a
  pack from the index stops it for new conversions; a game that needs it keeps the build it has.

## Index
```json
{"format": 1, "serial": 7, "made": "2026-12-29", "packs": [
  {"id": "scarlet-prism", "version": 1, "format": 1, "engine": "godot",
   "game": "SCARLET PRISM", "game_version": "1.2 (Linux)",
   "does": "Bullets rebuilt for the PSP, …", "needed": true,
   "files": [{"name": "ScarletPrism.pck", "size": 23, "sha256": "…"}], "names": ["ScarletPrism.pck"],
   "url": "dist/scarlet-prism-1.zip", "size": 12345, "sha256": "…"}]}
```
- `files`: the original files of the game. A pack fits when **all** of them are in the game's files, by size and
  SHA-256; their names don't count.
- `names`: only for the line "A fix exists for version X"; leave names out that many games use (`data.win`, `index.pck`).
- `does`: what players read, one sentence with its full stop.
- `needed`: the game does not run on the PSP without the pack; the page says so next to the switch.
- A `format` above the one this PSPURP knows, or an `engine` without support for packs, is skipped.

## Pack
A zip with `pack.json` and the files it names. `pack.json` has the index's keys `id … names`, plus `author`, `page`
(for people) and what is done:

| key | does |
|---|---|
| `project` | steps on the converter's work copy of the project, in order (Godot) |
| `lua` | `[{"script": "a/b.gd", "from": "lua/b.lua"}]`: Lua for the PSP player, put at the end of the converted script |
| `settings` | `budget_mb`, `scale_mode`, `screen_fit` for the conversion; the owner's own pick wins |
| `game_files` | `{"controls.txt": "controls.txt"}`: files put into the game folder; only names the engine allows (`GameSystem.fix_names`) |

Steps (`"do"`), all of which fail when what they expect isn't there:

| `do` | keys | |
|---|---|---|
| `remove` | `path` | a file or folder |
| `edit` | `path`, `line`, `find` + `with` or `text` | the one line whose SHA-256 is `line` (UTF-8, with its indentation, without the line end; `lines`: 2 = two lines joined by `\n`). `find`/`with` changes the one place in it, `text` replaces it, `"text": null` deletes it |
| `add` | `from`, `replace` | the pack's folder `from` goes over the project; files that exist already must be listed in `replace` |
| `drop_calls` | `names` | statements that only call one of these functions become `pass` |
| `retype` | `classes`: `{"Name": {"base": "Node", "script": "res://…"}}` | nodes and resources of a class from a native library use a script instead |
| `gamepad_only` | | the input actions keep only their gamepad events |

Every step may have a `why`. Edits change scripts, scenes, texts (`CONTENT`) and
`project.godot`, and name lines by hash, so a pack doesn't publish the authors' code.

**A pack is data.** PSPURP runs nothing from it on the PC: GDScript is translated, Lua only compiled for the PSP. Allowed
are scripts, scenes, shaders, texts, pictures, sounds and fonts (`fix_pack.CONTENT`), no C#, no libraries. Paths are
relative, `/`-separated, without `..`, hidden names, or names Windows can't store; links are refused in the pack and
never followed in the project. Limits: 16 MB per pack, 64 MB unpacked, 2000 files, 1 MB for `pack.json` and the index.

## Per game
`games/<id>/fix.json` (goes with the game files, like `files.json`): `applied` `{id, version, does, needed,
game_version}`, or `failed` `{…, why}`. `games/<id>/fix-options.json`: `{"off": true}`.
Godot builds also carry `"fix": {id, version, settings}` in `godot.json`, so the settings go in and out with the build.

A new engine: set `GameSystem.fix_names`, `fix_source`, and call `game_fixes.put_files` in `prepare` (files only) or
`game_fixes.pick` before its conversion (project steps). `fix_source` gives the folder with the originals or, when
they are kept in another folder (`originals-away.json`), their list from that record: the other disk isn't looked at.
GameMaker takes `controls.txt` and `texts.txt`, only when a game is added: the library doesn't keep its original files, so a
pack that appears later needs the game to be added again.
