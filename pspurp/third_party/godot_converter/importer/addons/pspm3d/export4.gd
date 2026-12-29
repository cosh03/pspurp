extends SceneTree
# godot-psp 3D mesh dump (Godot 4), contract work/3d/M3D.md section 1. Dropped into a scratch copy as
# res://addons/pspm3d/export4.gd by importer/m3d_export.py and run as `godot --headless -s`; writes $PSPM3D_OUT/dump.json
# (+ img/N.png for textures that are not project files). Never shipped with a game.
const SCN_EXT := ["tscn", "scn", "tres", "res", "material", "mesh", "meshlib"]
const IMP_EXT := ["glb", "gltf", "dae", "obj", "fbx", "escn", "blend"]
const NODE_PROPS := ["light_color", "light_energy", "light_indirect_energy", "light_negative", "light_specular",
	"shadow_enabled", "omni_range", "omni_attenuation", "spot_range", "spot_attenuation", "spot_angle",
	"spot_angle_attenuation", "directional_shadow_mode", "projection", "fov", "size", "near", "far", "current",
	"keep_aspect", "h_offset", "v_offset", "cast_shadow", "sky_mode"]
var out := ""
var meshes := {}
var scenes := {}
var images := {}
var notes := {}
var seen := {}          # instance id -> key (meshes), or true (other walked resources)
var img_keys := {}      # texture instance id -> images/tex key
var nimg := 0
var cur := ""           # file being walked (notes, keys of path-less sub-resources)
var tidx := {}          # _index(cur)


func _initialize() -> void:
	out = OS.get_environment("PSPM3D_OUT")
	DirAccess.make_dir_recursive_absolute(out.path_join("img"))
	var files: Array = []
	_list("res://", files)
	files.sort()
	for p in files:
		var ext: String = p.get_extension().to_lower()
		cur = p
		tidx = _index(p) if ext in ["tscn", "tres"] else {}
		if ext in IMP_EXT:
			_imported(p)
		elif ext in SCN_EXT:
			# REPLACE: a file preloaded earlier by a script can come back from the cache with path-less sub-resources
			var r = ResourceLoader.load(p, "", ResourceLoader.CACHE_MODE_REPLACE)
			if r == null:
				_note("load failed: " + p)
			elif r is PackedScene:
				_state(r.get_state())
				_csg(r)
			else:
				_walk(r, "@res")
	var d := {"godot": "%d.%d.%d" % [Engine.get_version_info().major, Engine.get_version_info().minor,
		Engine.get_version_info().patch], "meshes": meshes, "scenes": scenes, "images": images, "notes": notes}
	var f := FileAccess.open(out.path_join("dump.json"), FileAccess.WRITE)
	f.store_string(JSON.stringify(d, "", true, true))
	f.close()
	print("PSPM3D done meshes=%d scenes=%d images=%d" % [meshes.size(), scenes.size(), images.size()])
	quit()


func _note(s: String) -> void:
	notes[s] = int(notes.get(s, 0)) + 1


func _list(dir: String, acc: Array) -> void:
	var da := DirAccess.open(dir)
	if da == null or da.file_exists(".gdignore"):
		return
	da.include_hidden = false
	da.list_dir_begin()
	var n := da.get_next()
	while n != "":
		if not n.begins_with("."):
			var p := dir.path_join(n)
			if da.current_is_dir():
				if p != "res://addons/pspm3d" and p != "res://addons/pspref":
					_list(p, acc)
			else:
				acc.append(p)
		n = da.get_next()


func _real_file(path: String) -> bool:
	return path != "" and not path.begins_with("res://.godot/") and not "::" in path


func _imported(path: String) -> void:
	if not ResourceLoader.exists(path):
		_note("not imported: " + path)
		return
	var r = ResourceLoader.load(path)
	if r is Mesh:
		_mesh(r, path, "")
		return
	if not (r is PackedScene):
		_note("imported file is not a scene/mesh: " + path)
		return
	var root: Node = r.instantiate()
	if root == null:
		_note("instantiate failed: " + path)
		return
	var nodes: Array = []
	var ctx := {"scene": path, "n": 0}
	_node(root, -1, nodes, ctx)
	scenes[path] = {"nodes": nodes}
	root.free()


func _xf(t: Transform3D) -> Array:
	var b := t.basis
	return [b.x.x, b.y.x, b.z.x, b.x.y, b.y.y, b.z.y, b.x.z, b.y.z, b.z.z, t.origin.x, t.origin.y, t.origin.z]


func _val(v):
	match typeof(v):
		TYPE_COLOR:
			return ["C", v.r, v.g, v.b, v.a]
		TYPE_VECTOR3:
			return ["V3", v.x, v.y, v.z]
		TYPE_VECTOR2:
			return ["V2", v.x, v.y]
		TYPE_BOOL, TYPE_INT, TYPE_FLOAT, TYPE_STRING:
			return v
	return null


func _node(n: Node, parent: int, nodes: Array, ctx: Dictionary) -> void:
	var e := {"name": String(n.name), "type": n.get_class(), "parent": parent, "xf": null, "visible": true,
		"mesh": null, "props": {}}
	if n is Node3D:
		e["xf"] = _xf(n.transform)
		e["visible"] = n.visible
	if n is MeshInstance3D and n.mesh != null:
		e["mesh"] = _mesh(n.mesh, "", ctx)
		if n.skin != null or String(n.skeleton) != "" and n.has_node(n.skeleton) and n.get_node(n.skeleton) is Skeleton3D:
			_note("skinned mesh (bones dropped): " + ctx["scene"])
		for i in n.get_surface_override_material_count():
			if n.get_surface_override_material(i) != null:
				_note("imported surface override material (dropped)")
	elif n is AnimationPlayer:
		_note("AnimationPlayer in imported scene (animations not dumped)")
	elif not (n is Node3D) or n.get_class() not in ["Node3D", "MeshInstance3D", "Camera3D", "DirectionalLight3D",
			"OmniLight3D", "SpotLight3D", "Marker3D"]:
		_note("imported node type " + n.get_class())
	for k in NODE_PROPS:
		if k in n:
			var v = _val(n.get(k))
			if v != null:
				e["props"][k] = v
	var me := nodes.size()
	nodes.append(e)
	for c in n.get_children():
		_node(c, me, nodes, ctx)


# CSG roots of a scene (parity for importer/gdimport/csg.py): see export3.gd _csg
func _csg(ps: PackedScene) -> void:
	if not _has_csg(ps.get_state(), 0):
		return
	var inst := ps.instantiate()
	if inst == null:
		return
	_unscript(inst)
	get_root().add_child(inst)
	_csg_walk(inst, inst)
	get_root().remove_child(inst)
	inst.free()


func _has_csg(st: SceneState, depth: int) -> bool:
	for i in st.get_node_count():
		if String(st.get_node_type(i)).begins_with("CSG"):
			return true
		var sub: PackedScene = st.get_node_instance(i)
		if sub != null and depth < 8 and _has_csg(sub.get_state(), depth + 1):
			return true
	return false


func _unscript(n: Node) -> void:
	n.set_script(null)
	for c in n.get_children():
		_unscript(c)


func _csg_walk(n: Node, top: Node) -> void:
	if n is CSGShape3D and n.is_root_shape():
		n.call("_update_shape")
		var m: Array = n.get_meshes()
		if m.size() >= 2 and m[1] != null:
			_mesh(m[1], "%s::csg:%s" % [cur, String(top.get_path_to(n))], null)
	for c in n.get_children():
		_csg_walk(c, top)


func _state(st: SceneState) -> void:
	for i in st.get_node_count():
		var t := String(st.get_node_type(i))
		if t.begins_with("CSG") or t in ["GridMap", "MultiMeshInstance3D", "Sprite3D", "AnimatedSprite3D", "Label3D",
				"GPUParticles3D", "CPUParticles3D", "Skeleton3D"]:
			_note("scene node " + t)
		var loc: Dictionary = tidx.get("node:" + String(st.get_node_path(i)), {})
		for j in st.get_node_property_count(i):
			_walk(st.get_node_property_value(i, j), loc.get(String(st.get_node_property_name(i, j)), ""))


# text .tscn/.tres index: "node:<SceneState path: . / ./A / ./A/B>" / "sub:<id>" / "sub:@res" -> {property: SubResource id}. Resources a script
# preloaded while another file loaded come back without resource_path (4.1, also with CACHE_MODE_IGNORE/REPLACE):
# their key is then <file>::<id> from this index.
func _index(path: String) -> Dictionary:
	var idx := {}
	var f := FileAccess.open(path, FileAccess.READ)
	if f == null:
		return idx
	var hdr := RegEx.new()
	hdr.compile('^\\[(node|sub_resource|resource)\\b(.*)\\]\\s*$')
	var attr := RegEx.new()
	attr.compile('(\\w+)\\s*=\\s*"?([^"\\s\\]]*)"?')
	var prop := RegEx.new()
	prop.compile('^([\\w/:.]+)\\s*=\\s*SubResource\\(\\s*"?([^")\\s]+)"?\\s*\\)')
	var cur_sec := ""
	while not f.eof_reached():
		var line := f.get_line()
		var m := hdr.search(line)
		if m:
			var at := {}
			for a in attr.search_all(m.get_string(2)):
				at[a.get_string(1)] = a.get_string(2)
			if m.get_string(1) == "node":
				var par: String = at.get("parent", "")
				cur_sec = "node:" + ("." if not at.has("parent") else ("./" + at.get("name", "") if par == "." else "./" + par + "/" + at.get("name", "")))
			elif m.get_string(1) == "sub_resource":
				cur_sec = "sub:" + at.get("id", "")
			else:
				cur_sec = "sub:@res"
			idx[cur_sec] = {}
		elif cur_sec != "":
			var pm := prop.search(line)
			if pm:
				idx[cur_sec][pm.get_string(1)] = pm.get_string(2)
	return idx


func _skip(r: Resource) -> bool:
	return r is Script or r is Texture or r is Image or r is AudioStream or r is Font or r is Animation \
		or r is TileSet or r is SpriteFrames or r is Theme or r is Shader or r is PackedScene or r is AnimationLibrary


# sid: text sub-resource id of v in the current file ("" unknown, "@res" the file's main resource)
func _walk(v, sid: String) -> void:
	if v is Array:
		for x in v:
			_walk(x, "")
		return
	if v is Dictionary:
		for x in v.values():
			_walk(x, "")
		return
	if not (v is Resource) or _skip(v):
		return
	if v is Mesh:
		_mesh(v, "", {}, sid)
		return
	var id: int = v.get_instance_id()
	if seen.has(id):
		return
	seen[id] = true
	var loc: Dictionary = tidx.get("sub:" + sid, {}) if sid != "" else {}
	for p in v.get_property_list():
		if p["usage"] & PROPERTY_USAGE_STORAGE and p["type"] in [TYPE_OBJECT, TYPE_ARRAY, TYPE_DICTIONARY]:
			_walk(v.get(p["name"]), loc.get(p["name"], ""))


# key of mesh m (dumped once); ctx = imported scene {"scene","n"} for synthetic keys
func _mesh(m: Mesh, key: String, ctx, sid := "") -> Variant:
	var id := m.get_instance_id()
	if seen.has(id):
		return seen[id]
	if key == "":
		key = m.resource_path
		var scn: bool = ctx is Dictionary and ctx.has("scene")
		if not (key != "" and (_real_file(key) or (not scn and key.contains("::") and not key.begins_with("res://.godot/")))):
			if scn:
				key = "%s::mesh%d" % [ctx["scene"], ctx["n"]]
				ctx["n"] += 1
			elif sid == "@res":
				key = cur
			elif sid != "":
				key = "%s::%s" % [cur, sid]
			else:
				_note("mesh without a resource path (skipped): %s %s" % [cur, m.get_class()])
				seen[id] = null
				return null
	seen[id] = key
	var a := m.get_aabb()
	var surfs: Array = []
	if m is ArrayMesh and m.get_blend_shape_count() > 0:
		_note("blend shapes (dropped)")
	for s in m.get_surface_count():
		surfs.append(_surface(m, s, ctx))
	meshes[key] = {"aabb": [a.position.x, a.position.y, a.position.z, a.size.x, a.size.y, a.size.z], "surfaces": surfs}
	return key


func _flat3(arr) -> Array:
	var o: Array = []
	o.resize(arr.size() * 3)
	var k := 0
	for v in arr:
		o[k] = v.x; o[k + 1] = v.y; o[k + 2] = v.z
		k += 3
	return o


func _surface(m: Mesh, s: int, ctx) -> Dictionary:
	var arr: Array = m.surface_get_arrays(s)
	var prim: int = int(RenderingServer.mesh_get_surface(m.get_rid(), s).get("primitive", Mesh.PRIMITIVE_TRIANGLES))
	var d := {"prim": prim, "v": [], "n": null, "uv": null, "c": null, "i": null, "mat": null}
	if arr.size() <= Mesh.ARRAY_INDEX or arr[Mesh.ARRAY_VERTEX] == null:
		_note("surface without vertex data")
		return d
	d["v"] = _flat3(arr[Mesh.ARRAY_VERTEX])
	if arr[Mesh.ARRAY_NORMAL] != null and arr[Mesh.ARRAY_NORMAL].size() > 0:
		d["n"] = _flat3(arr[Mesh.ARRAY_NORMAL])
	if arr[Mesh.ARRAY_TEX_UV] != null and arr[Mesh.ARRAY_TEX_UV].size() > 0:
		var uv: Array = []
		for t in arr[Mesh.ARRAY_TEX_UV]:
			uv.append(t.x); uv.append(t.y)
		d["uv"] = uv
	if arr[Mesh.ARRAY_COLOR] != null and arr[Mesh.ARRAY_COLOR].size() > 0:
		var c: Array = []
		for t in arr[Mesh.ARRAY_COLOR]:
			c.append(t.r); c.append(t.g); c.append(t.b); c.append(t.a)
		d["c"] = c
	if arr[Mesh.ARRAY_INDEX] != null and arr[Mesh.ARRAY_INDEX].size() > 0:
		d["i"] = Array(arr[Mesh.ARRAY_INDEX])
	if arr[Mesh.ARRAY_BONES] != null and arr[Mesh.ARRAY_BONES].size() > 0:
		_note("bone weights (dropped)")
	var mat = m.surface_get_material(s)
	if mat != null:
		d["mat"] = _material(mat, ctx)
	return d


func _tex(t: Texture, ctx) -> Variant:
	if t == null:
		return null
	var id := t.get_instance_id()
	if img_keys.has(id):
		return img_keys[id]
	var key := t.resource_path
	if _real_file(key) and FileAccess.file_exists(key):
		img_keys[id] = key
		return key
	if key == "" or key.begins_with("res://.godot/"):
		var base: String = ctx["scene"] if ctx is Dictionary and ctx.has("scene") else "res://__m3d"
		key = "%s::img%d" % [base, nimg]
	var im: Image = t.get_image() if t.has_method("get_image") else null
	if im == null:
		_note("texture without image data: " + t.get_class())
		img_keys[id] = null
		return null
	im = im.duplicate()
	if im.is_compressed():
		im.decompress()
	var rel := "img/%d.png" % nimg
	nimg += 1
	im.save_png(out.path_join(rel))
	images[key] = rel
	img_keys[id] = key
	return key


func _material(mat: Material, ctx) -> Dictionary:
	var d := {}
	if mat is BaseMaterial3D:
		var c: Color = mat.albedo_color
		d["albedo"] = [c.r, c.g, c.b, c.a]
		d["tex"] = _tex(mat.albedo_texture, ctx)
		d["unshaded"] = mat.shading_mode == BaseMaterial3D.SHADING_MODE_UNSHADED
		d["transparency"] = int(mat.transparency)
		d["scissor"] = mat.alpha_scissor_threshold
		d["cull"] = int(mat.cull_mode)
		d["vcol"] = mat.vertex_color_use_as_albedo
		d["no_depth"] = mat.no_depth_test
		var tf: int = int(mat.texture_filter)
		d["filter"] = 0 if tf in [0, 2, 4] else 1
		d["repeat"] = mat.texture_repeat
		d["uv_scale"] = [mat.uv1_scale.x, mat.uv1_scale.y]
		d["uv_off"] = [mat.uv1_offset.x, mat.uv1_offset.y]
		if mat.emission_enabled:
			var en: float = mat.emission_energy_multiplier if "emission_energy_multiplier" in mat else mat.get("emission_energy")
			d["emission"] = [mat.emission.r * en, mat.emission.g * en, mat.emission.b * en]
		if mat.uv1_triplanar:
			d["triplanar"] = 2 if mat.uv1_world_triplanar else 1
			d["uv_z"] = [mat.uv1_scale.z, mat.uv1_offset.z]
		if mat.normal_enabled:
			_note("normal map (dropped)")
		if mat.next_pass != null:
			_note("material next_pass (dropped)")
	elif mat is ShaderMaterial:
		d["shader"] = true
		var code: String = mat.shader.code if mat.shader != null else ""
		d["unshaded"] = code.contains("unshaded")
		d["cull"] = 2 if code.contains("cull_disabled") else (1 if code.contains("cull_front") else 0)
		d["transparency"] = 1 if code.contains("ALPHA") else 0
		for p in mat.get_property_list():
			var n: String = p["name"]
			if not n.begins_with("shader_parameter/"):
				continue
			var u := n.substr(17).to_lower()
			var v = mat.get(n)
			if v is Color and not d.has("albedo") and (u.contains("albedo") or u.contains("color") or u.contains("colour") or u.contains("tint")):
				d["albedo"] = [v.r, v.g, v.b, v.a]
			elif v is Texture2D and not d.has("tex") and (u.contains("albedo") or u.contains("tex")):
				d["tex"] = _tex(v, ctx)
		_note("ShaderMaterial (fallback)")
	else:
		_note("material type " + mat.get_class())
	return d
