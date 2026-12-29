# gd2lua — GDScript (Godot 3 + 4) → Lua 5.1 for gdrt (WP-T)
Contract: ARCH.md §2. Generated code calls only the runtime symbols listed in runtime/lua/core/EMIT.md.

    python3 -I transpiler/gd2lua <project> <outdir> [--check build/gdlua-t] [--gd-src DIR] [--only res://a.gd …]
Writes `<outdir>/gd/<res path>.lua` per script (WP-I's built-in scripts from `<outdir>/gd_src/<scene>__<id>.gd` →
`gd/<scene>__<id>.gd.lua`, res `res://<scene>::<id>`) and merges a `gd2lua` section into `<outdir>/report.json`
(`errors` (parse), `missing_api {name: count}`, `stats.ambiguous_div`, `syntax_errors` with --check).
`python3 -I -m gd2lua` cannot work (-I drops the cwd from sys.path), so the package dir itself is the entry.
Needs: gdparse + apidb (phase 0; repo root), common/renames.py. Host Lua: `tests/transpiler/mkgdlua.sh` → build/gdlua-t
(patched lua-5.1.5, -DPSP_LUA_FLOAT), until WP-R's build/gdlua exists.

## Pipeline
gdparse (lark, G3/G4 grammar by project major) → `gdast.py` (one small AST for both) → `project.py` (class index: bases,
class_name, autoloads incl. uid://, inner classes) → `emit.py` (scopes, static types, Lua text) → `driver.py`.
- Types are static only: literals, declarations, `:=`, API-DB returns (vague bases like Node/Object/InputEvent count as unknown),
  and "weak" untyped vars that keep their initializer type when every assignment agrees (locals: per function; members: per class).
  int `/` → idiv, int `%` → fmod, unknown `/` → float division (`stats.ambiguous_div`).
- `$Path` / `get_node("lit")` / `self.get_node("lit")` / `%Unique` (and onready vars initialised from them, untyped or declared
  with a vague class, when nothing else in the project assigns them) are typed from the .tscn nodes that carry the script
  (`scenes.py`, rules in its docstring: every owner incl. subclass-scripted nodes, instanced/inherited scenes expanded, must
  agree; scripts made by code, freed/renamed paths, `..`/absolute paths stay dynamic). Native results use direct accessors only
  when the runtime has them (`rt_accessors.txt`, regenerate with `runtime/tools/dump_accessors.sh` after runtime accessor
  changes). Report stats: `getnode_typed` / `getnode_dynamic`.
- Known receiver → direct code (`self.x`, `o:get_position()`, `S.find(s,…)`, `a[i+1]`); unknown → `G.get/G.set/iget/iset` / `o:m()`.
- Value-type component writes rebuild + write back (`v = V2(e, v.y)`, `setf` chains); unknown chains write back through setf.
- Lambdas: closures; captured locals that are reassigned anywhere get a creation-time copy, re-read at every call (Godot semantics).
- `for v in arr`: Godot re-reads the size every step (3.x and 4.x: appends are visited, erase/pop_front skip the next item, clear
  stops; reassigning the variable keeps the old container; 4.x Packed* live too, 3.x Pool* iterate a copy). Typed arrays get a
  fixed `.n` loop only when mutscan.py proves the body cannot resize (no user calls/setters/await, only read-only methods);
  else a live `if i > a.n then break end` check (3.x Pool: `G.dup` copy). Untyped containers go through `G.iter` (live).
- Statements the emitter cannot convert become `G.unsupported("res:line: why")` (logged no-op) instead of failing the file.
- G3: renames from common/renames.py (Godot's own 3→4 tables + extras), G3-only semantics via `G.g3.*`, setget bare access bypasses
  the setter, `yield` → coroutines, `.f()` super calls, `export/onready` keywords.

## Tests (WP-T hooks)
1. `python3 -I tests/transpiler/difftest.py [-v] [g3|g4] [case…]` — cases in tests/transpiler/cases/g{3,4} with stdout from real
   Godot 3.6.3 / 4.4.1 (`gen_expected.sh`, server), run on build/gdlua-t + mock_gdn via tests/transpiler/run.lua. Quirks: cases/NOTES.md.
2. `python3 -I tests/transpiler/corpus_smoke.py <corpus> <out> --lua build/gdlua-t -j 8` (
   synced by tests/transpiler/sync_server.sh) — every project of the corpus, Lua syntax load of every output.
3. `python3 -I tests/transpiler/pilot_report.py <corpus> <repos…> --out <dir> --wpi <wp-i pilots>` → PILOTS_API.md.
Core Lua runtime unit tests: `build/gdlua-t tests/transpiler/lua/run.lua`.

## Fidelity gaps (accepted for now)
One float32 number type: ints exact to 2^24; integral floats in containers print as `2.0` only when written as a literal there (`fk` text
marks, string.lua fkat; `[x]` with a float variable still prints `[2]`), JSON.stringify / var_to_str ignore the marks; StringName keys
print as `&"z"` for `d.z = v`, `d[&"z"]`, `{z = v}` and `_set(p, v)`'s `d[p]` (4.4+), not for `{p: v}` with a StringName variable.
3.x Pool*Array are values where the converter sees the holder (variables, members, returns, literals, parameters that are changed):
`d["k"].append(x)` on a Pool inside a container and `h.tp.append(x)` on another object's Pool member still change it (Godot changes a copy). 4.x Packed constructors build untagged arrays.
`$Path` typing is static (a node replaced at runtime by another script's code keeps the scene's type). G3 signal handlers run in the
order their target objects were created; several methods of one target run in connect order (Godot: StringName address, random).
