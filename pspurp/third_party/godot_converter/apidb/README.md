# apidb: Godot API per engine version

`data/<ver>.json.gz` for 3.2.1, 3.2.3, 3.3.4, 3.4.5, 3.5.3, 3.6.3, 4.0.4, 4.1.4, 4.2.2, 4.3, 4.4.1, 4.5.2, 4.6.3, 4.7.2 (~2.6 MB total), plus
`data/renames_3to4.json` (Godot's own project-upgrade tables). Built by `ref/dump_api.sh` on the server from each official
binary: `--doctool` XML (everything incl. property defaults, builtins, @GDScript) + `--dump-extension-api` / `--gdnative-generate-json-api`
(instantiable/refcounted flags, singletons, builtin/class split). Descriptions are dropped.

Python: `import apidb; db = apidb.load("4.3")` (see `__init__.py`: pick, bases, method, prop, signal, const, member, global_func,
global_const, singleton, diff, renames). CLI: `python -I -m apidb lookup 3.6 KinematicBody2D.move_and_slide`, `diff 4.2 4.3 TileMap`,
`renames class_renames Sprite`.

## Schema
```
{version, major,
 classes:  {Name: {inherits, inst, ref, methods, props, signals, consts, enums}},
 builtins: {Vector2: {methods, props (members x/y), consts, enums, ctors: [[args]], ops: [[op, right_type, ret]]}},
 global:   {funcs (@GlobalScope utility funcs, 4.x), gdscript (@GDScript funcs; all globals in 3.x), gdscript_consts (PI, TAU, INF, NAN),
            consts, enums (@GlobalScope, e.g. Key/KEY_A), singletons {name: class}}}
method  = [ret_type, [[arg, type, default?]...], flags?]   flags: s static, v virtual, c const, * vararg
          overloaded names (G3 builtin ctors only): {"overloads": [method...]}
prop    = [type, setter, getter, default?]     default as Godot writes it ("Vector2(0, 0)", G3 "Vector2( 0, 0 )")
signal  = [[arg, type]...]       types: Godot names; "enum::Class.Enum" / "bitfield::..." for enum-typed values
```
Enum values are class constants too (`db.const("Node", "PROCESS_MODE_ALWAYS")`). Empty sections are omitted.

## Notes for the transpiler
- G3 projects: use the engine ref/run.py picks (release current at the repo's last commit, `ref.run.g3_for_date`), e.g. `load("3.2.1")`;
  `pick("3")` = 3.6.3. G4: the project's `config/features` minor (`gdparse.minor_of_project`).
- `renames_3to4.json` tables: class/enum/gdscript_function/properties/signals/builtin_types/project_settings/project_godot/input_map/
  theme_override/color/shaders. `*_disabled` rows are renames Godot's regex converter skips as ambiguous (comment names the class);
  our converter knows receiver types, so it can apply them per class. Prefer the type-aware path: resolve the member in the G3 DB, map the
  class via class_renames, then look it up in the G4 DB.
- Per-minor churn: `python -I -m apidb diff 4.2 4.3` (e.g. TileMapLayer added in 4.3).
