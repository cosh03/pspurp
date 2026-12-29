# gdimport (WP-I)
Godot 3/4 project → godot-psp package (ARCH.md §1). Run on the server (Pillow, ffmpeg, rsvg-convert):
`python3 -I importer/gdimport <project> <outdir> [--target psp|desk] [--budget MB] [--min-font-px 8] [--no-assets] [--no-pak] [-j N] [--scale-mode auto|pixel|smooth] [--screen-fit auto|fit|integer|crop]`
(scale mode: ARCH.md §1.4; report.json `scale` says what auto picked and why)
(`-I` keeps the project dir off sys.path; `__main__.py` adds the repo itself). Needs `apidb/data` (phase0) or `GDPSP_APIDB=<dir>`.

Modules: `common/variant.py` (Variant text parser) · `common/cfgfile.py` (sections of .tscn/.tres/project.godot) · `common/project.py` ·
`common/lua_emit.py` · `importer/gdimport/{importer,resconv,encode,names,tiles,anim,fonts_scan,fonts,textures,audio,inputmap,pak}.py`.

## Tests (ARCH §5 WP-I hooks)
1. `pytest tests/importer` (server: `python -m pytest`): parser forms, encoding, tiles, input, pak, texture plan, golden.
2. `python3 -I tests/importer/corpus_run.py <corpus> <out> [--gdlua bin]`: all .tscn/.tres of the corpus, rate + failures,
   then every emitted .lua through `check_lua.lua` in gdlua: strict tagged-form check, then decode (+ value-type round trip)
   with the real core runtime (`runtime/lua/core/init.lua` → `G.variant`).
3. Golden: `fixtures/make_fixtures.py` writes `fixtures/{min3,min4}`; `fixtures/expected/<m>/` is the full package (WP-R input);
   `GOLDEN_UPDATE=1 pytest tests/importer/test_golden.py` regenerates it (fonts/PNG/audio compared by file list only).
4. `python3 -I tests/importer/pilot_sizes.py <corpus> <out>`: the 10 pilots, sizes vs the 12 MB texture budget → `<out>/sizes.md`.
`tests/importer/build_gdlua.sh` builds a host Lua 5.1.5 + pspurp-love patch with -DPSP_LUA_FLOAT when `build/gdlua` (WP-R) is missing.

## Where the output extends ARCH §1 (additive; the coordinator was told)
- manifest: `psp_map` values are **lists** of actions (`cross={"jump","ui_accept"}`); key events may carry a modifier string
  (`{"key","Tab","shift"}`); `input_order` (project order of actions); `settings` (plain-valued project settings for
  ProjectSettings.get_setting); tex entries add `sw, sh` (stored size), `pal=true` (8-bit palette PNG), `image=true` (importer "image").
- fonts: `.lua` adds `origin="baseline"` (xoff/yoff from the pen position on the baseline, yoff<0 above it), `outline=n` for outline masks;
  pages are mode-L PNGs (grey = coverage). Manifest `sizes` keys: logical size (int) and `"<size>o<n>"` for the outline mask (drawn under
  the fill). BMFont `.fnt`: one native bake `<id>_bm.lua` (sc=1) serves every size. `fonts.default={file,size,sizes}`; default face =
  G4: `importer/gdimport/data/default.ttf` (Open Sans SemiBold, OFL = Godot 4's built-in font) at 16; G3: `data/g3_default.fnt` + `_0.png`
  = Godot 3's lodpi BitmapFont (height 14, ascent 11, dumped from the real 3.x binaries by runtime/tools/theme; identical 3.2.1–3.6.3) → `default_bm.lua`.
- scenes: node `idx` (index attr), `np` (node_paths: props that hold Node exports as NodePaths), `ppath` (new child whose parent is
  inside an instance: path below node `p`), `placeholder`/`inst_path`; connections `fpath`/`tpath` when an end is inside an instance;
  `editable` items may be `{i=,path=}`. NodePath values are always `{"NP",…}`; StringName becomes a plain string.
- G3: TileMap keeps `cell_size` (G3 TileSets have none); G3 AnimationPlayer `anims/*` → a synthetic AnimationLibrary sub + `libraries`;
  DynamicFont → `FontFile` sub/res with G3 props (`font_data,size,outline_size,…`); Camera2D `enabled=current`, `zoom` kept in 3.x terms (the runtime camera reads it so);
  `pause_mode`→`process_mode` values; Control `rect_rotation` and Node2D `rotation_degrees` → `rotation` radians; Label `align/valign/autowrap`,
  TextureRect `expand/stretch_mode`, RectangleShape2D `extents`→`size`, CapsuleShape2D height, StyleBoxTexture margins, YSort→Node2D+y_sort.
  Override nodes of instanced scenes get class-specific fixups by resolving their type through the instanced scene.
- TileSet p: `tile_size`, `sources={"D", id, {"D","texture",…,"region_size","margins","separation","tiles",{"D","ax,ay",{"D","size",…,
  "collision",{"A",{"D","layer",l,"poly",PV2 (tile-centre relative),"one_way",b,"one_way_margin",m}},"alts",{"D",alt,{…}},
  "anim"/"physics"/"peering"/"custom"/flip/z_index/texture_origin…}}}}` + the TileSet's other props as is. G3 sources add `name, g3_mode`
  (0 single, 1 autotile, 2 atlas) and autotile bitmask data; an unconvertible G3 shape stays `{"layer",0,"shape",ref,"xform",T2}`.
- Animation tracks: bezier `v`=points (PF) + `hm` handle modes; audio/animation tracks `v`=clips (A of D); `enabled=false` only when off.
- Built-in GDScript sub-resources: sub `{type="GDScript", path="res://x.tscn::<id>"}`; source written to `<out>/gd_src/x.tscn__<id>.gd`,
  manifest `res["res://x.tscn::<id>"]={k="script", f="gd/x.tscn__<id>.gd.lua", src="gd_src/…"}` (WP-T transpiles gd_src too).
- report.json: `errors, warnings{file:[…]}, unknown_nodes, unmapped_props{"Class.prop":n}, dropped, tex_steps, pcm, fx, stats, seconds`.

## M2 (2026-12-16)
- Audio (ARCH §1.5, pcore_audio formats; no WAV): every sound → `gd/<res>.mp3` (an `.mp3` source keeps its name), 44.1 kHz,
  96 kbps CBR, source channels (>2 → stereo). SFX (≤5 s, not autoplay) also get `gd/<res minus .mp3>.pcm` = a header
  (`"PCM1"`, rate, 2, frames) + 16-bit stereo frames, or for mono and near-mono (L−R below −30 dB) (`"PCMM"`, rate, 1, frames) + packed
  mono samples. Rate = the source's between 22050 and 44100 Hz, chosen for all sounds together by `audio.plan_pcm` (`--sfx-rate`).
  Samples inside resources (AudioStreamWAV / AudioStreamSample `data`: 8 / 16 bit, IMA-ADPCM, QOA) become sounds too (`gen_snd`, `sndcodec.py`).
  A G4 WAV loop with `loop_end` before the end is cut there (mp3 and pcm); `loop_offset = loop_begin / rate`. Sidecars over
  12 MB in total go to 22050 Hz, then away, largest first (manifest `pcm=false`, warning per sound); `report.pcm = {bytes, cap, files,
  dropped, dropped_bytes, low_rate}` (low_rate: effects that stayed at 22050 Hz though the source has more).
  Small `.pcm` files go into psp_assets.pak (pcore reads them from the pak first).
- Default theme font (ARCH §6, measured with `tests/importer/font_ref`, 3.6.3 / 4.4.1 under ref/run.py; result in RESULTS.md):
  G4 = Open Sans SemiBold 16 px (`data/default.ttf`; ascent 18, descent 5, Label line pitch 26 = 23 + line_spacing 3).
  G3 = the engine's own BitmapFont, extracted from Godot 3.2–3.6 `font_lodpi.inc` / `font_hidpi.inc` by `data/make_g3_font.py`
  (lodpi height 14 ascent 11, pitch 17; hidpi with `gui/theme/use_hidpi`: 25/19, pitch 31) and shipped as `fonts/default_bm.lua`
  (sc=1, every glyph and advance identical to Godot: 0 px offset, same ink widths). When 14·S < 8 px it is replaced by Open Sans at
  8 px with the G3 ascent/descent/height/advances (layout identical, warning under `fonts`).
- Translations (`i18n.py`, read by runtime/lua/engine/translation.lua): CSV (`importer="csv_translation"`, or the CSV
  behind a listed `.translation`; G3 row stop, G4 "_"/wrong-length skips, 4.6 ?context/?plural/?pluralrule) →
  `gd/<dir>/<name>.<locale>.translation.lua`; `.po` → `gd/<path>.po.lua`; table `{v=1, locale, msgs={key=text}, ctx?, plural?, plural_forms?}`;
  manifest `res[...] = {k="translation", f, locale}`, `i18n = {translations = project list (only these load at start), fallback, test}`.
- report.json `fx`: `shaders` (one row per node with a material: file, node path, node type, material, shader res or "(built-in)",
  shader_type, features [screen_texture, time, vertex, light, discard, …], params, lines; "(parent)" rows for use_parent_material),
  `particles` (file, node, type, amount, lifetime, one_shot, emitting, texture, process_material summary), `materials` (material .tres),
  `shader_files` (every .gdshader/.shader). Stats `shader_nodes`, `particle_nodes`; corpus summary: `tests/importer/fx_stats.py`.
- Renames: `names.py` takes its tables from `common/renames.py` (WP-T), incl. class-scoped renames (BaseButton.group → button_group,
  Node.filename, CanvasItem signal hide → hidden), minus `pause_mode` (converted by value) and 3D-only names.
- check_lua.lua loads the real core runtime (`runtime/lua/core/init.lua`) and decodes with `G.variant`; the stub is gone. It keeps
  its own strict tagged-form check (arity, element types, unknown tags) and checks that value types round-trip through `G.variant.encode`.
  Note: core installs Godot string methods on the string metatable, so `s:match` is not Lua's there (use `string.match`).
