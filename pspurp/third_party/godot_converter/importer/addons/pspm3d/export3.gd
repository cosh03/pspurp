extends SceneTree
# godot-psp 3D mesh dump (Godot 3), contract work/3d/M3D.md section 1 (same output as export4.gd). Dropped into a
# scratch copy as res://addons/pspm3d/export3.gd by importer/m3d_export.py and run as `godot -s` under xvfb-run (GLES2);
# writes $PSPM3D_OUT/dump.json (+ img/N.png for textures that are not project files). Never shipped with a game.
# prim: Godot 4 numbering (3 triangles, 4 triangle strip, 0-2 points/lines/line strip); G3-only kinds = 100 + G3 value.
const SCN_EXT = ["tscn", "scn", "tres", "res", "material", "mesh", "meshlib"]
const IMP_EXT = ["glb", "gltf", "dae", "obj", "fbx", "escn", "blend"]
const KNOWN = ["Spatial", "MeshInstance", "Camera", "DirectionalLight", "OmniLight", "SpotLight", "Position3D"]
const NODE_PROPS = ["light_color", "light_energy", "light_indirect_energy", "light_negative", "light_specular",
	"shadow_enabled", "omni_range", "omni_attenuation", "spot_range", "spot_attenuation", "spot_angle",
	"spot_angle_attenuation", "directional_shadow_mode", "projection", "fov", "size", "near", "far", "current",
	"keep_aspect", "h_offset", "v_offset", "cast_shadow"]
const PRIM = {0: 0, 1: 1, 2: 2, 3: 103, 4: 3, 5: 4, 6: 106}
var out = ""
var meshes = {}
var scenes = {}
var images = {}
var notes = {}
var seen = {}
var img_keys = {}
var nimg = 0
var cur = ""
var tidx = {}


func _initialize():
	out = OS.get_environment("PSPM3D_OUT")
	var dd = Directory.new()
	dd.make_dir_recursive(out.plus_file("img"))
	var files = []
	_list("res://", files)
	files.sort()
	for p in files:
		var ext = p.get_extension().to_lower()
		cur = p
		tidx = _index(p) if ext in ["tscn", "tres"] else {}
		if ext in IMP_EXT:
			_imported(p)
		elif ext in SCN_EXT:
			var r = ResourceLoader.load(p)
			if r == null:
				_note("load failed: " + p)
			elif r is PackedScene:
				_state(r.get_state())
				_csg(r)
			else:
				_walk(r, "@res")
	var vi = Engine.get_version_info()
	var d = {"godot": "%d.%d.%d" % [vi["major"], vi["minor"], vi["patch"]], "meshes": meshes, "scenes": scenes,
		"images": images, "notes": notes}
	var f = File.new()
	f.open(out.plus_file("dump.json"), File.WRITE)
	f.store_string(JSON.print(d, "", true))
	f.close()
	print("PSPM3D done meshes=%d scenes=%d images=%d" % [meshes.size(), scenes.size(), images.size()])
	quit()


func _note(s):
	notes[s] = int(notes.get(s, 0)) + 1


func _list(dir, acc):
	var da = Directory.new()
	if da.open(dir) != OK or da.file_exists(dir.plus_file(".gdignore")):
		return
	da.list_dir_begin(true, true)
	var n = da.get_next()
	while n != "":
		var p = dir.plus_file(n)
		if da.current_is_dir():
			if p != "res://addons/pspm3d" and p != "res://addons/pspref":
				_list(p, acc)
		else:
			acc.append(p)
		n = da.get_next()
	da.list_dir_end()


func _real_file(path):
	return path != "" and not path.begins_with("res://.import/") and path.find("::") == -1


func _imported(path):
	if not ResourceLoader.exists(path):
		_note("not imported: " + path)
		return
	var r = ResourceLoader.load(path)
	if r is Mesh:
		_mesh(r, path, null)
		return
	if not (r is PackedScene):
		_note("imported file is not a scene/mesh: " + path)
		return
	var root = r.instance()
	if root == null:
		_note("instance failed: " + path)
		return
	var nodes = []
	var ctx = {"scene": path, "n": 0}
	_node(root, -1, nodes, ctx)
	scenes[path] = {"nodes": nodes}
	root.free()


func _xf(t):
	var b = t.basis
	return [b.x.x, b.y.x, b.z.x, b.x.y, b.y.y, b.z.y, b.x.z, b.y.z, b.z.z, t.origin.x, t.origin.y, t.origin.z]


func _val(v):
	match typeof(v):
		TYPE_COLOR:
			return ["C", v.r, v.g, v.b, v.a]
		TYPE_VECTOR3:
			return ["V3", v.x, v.y, v.z]
		TYPE_VECTOR2:
			return ["V2", v.x, v.y]
		TYPE_BOOL, TYPE_INT, TYPE_REAL, TYPE_STRING:
			return v
	return null


func _node(n, parent, nodes, ctx):
	var e = {"name": String(n.name), "type": n.get_class(), "parent": parent, "xf": null, "visible": true,
		"mesh": null, "props": {}}
	if n is Spatial:
		e["xf"] = _xf(n.transform)
		e["visible"] = n.visible
	if n is MeshInstance and n.mesh != null:
		e["mesh"] = _mesh(n.mesh, "", ctx)
		if n.get("skin") != null or (String(n.skeleton) != "" and n.has_node(n.skeleton) and n.get_node(n.skeleton) is Skeleton):
			_note("skinned mesh (bones dropped): " + ctx["scene"])
		for i in n.get_surface_material_count():
			if n.get_surface_material(i) != null:
				_note("imported surface override material (dropped)")
	elif n is AnimationPlayer:
		_note("AnimationPlayer in imported scene (animations not dumped)")
	elif not (n.get_class() in KNOWN):
		_note("imported node type " + n.get_class())
	for k in NODE_PROPS:
		if k in n:
			var v = _val(n.get(k))
			if v != null:
				e["props"][k] = v
	var me = nodes.size()
	nodes.append(e)
	for c in n.get_children():
		_node(c, me, nodes, ctx)


# CSG roots of a scene (parity for importer/gdimport/csg.py): instance it without scripts, enter the tree, build each
# root shape now (_update_shape is otherwise deferred) and dump get_meshes() as "<scene>::csg:<path from scene root>"
func _csg(ps):
	if not _has_csg(ps.get_state(), 0):
		return
	var inst = ps.instance()
	if inst == null:
		return
	_unscript(inst)
	get_root().add_child(inst)
	_csg_walk(inst, inst)
	get_root().remove_child(inst)
	inst.free()


func _has_csg(st, depth):
	for i in st.get_node_count():
		if String(st.get_node_type(i)).begins_with("CSG"):
			return true
		var sub = st.get_node_instance(i)
		if sub != null and depth < 8 and _has_csg(sub.get_state(), depth + 1):
			return true
	return false


func _unscript(n):
	n.set_script(null)
	for c in n.get_children():
		_unscript(c)


func _csg_walk(n, top):
	if n is CSGShape and n.is_root_shape():
		n.call("_update_shape")
		var m = n.get_meshes()
		if m.size() >= 2 and m[1] != null:
			_mesh(m[1], "%s::csg:%s" % [cur, String(top.get_path_to(n))], null)
	for c in n.get_children():
		_csg_walk(c, top)


func _state(st):
	for i in st.get_node_count():
		var t = String(st.get_node_type(i))
		if t.begins_with("CSG") or t in ["GridMap", "MultiMeshInstance", "Sprite3D", "AnimatedSprite3D", "Label3D",
				"Particles", "CPUParticles", "Skeleton"]:
			_note("scene node " + t)
		var loc = tidx.get("node:" + String(st.get_node_path(i)), {})
		for j in st.get_node_property_count(i):
			_walk(st.get_node_property_value(i, j), loc.get(String(st.get_node_property_name(i, j)), ""))


# text .tscn/.tres index: "node:<SceneState path: . / ./A / ./A/B>" / "sub:<id>" / "sub:@res" -> {property: SubResource id} (keys of path-less
# sub-resources, see export4.gd)
func _index(path):
	var idx = {}
	var f = File.new()
	if f.open(path, File.READ) != OK:
		return idx
	var hdr = RegEx.new()
	hdr.compile('^\\[(node|sub_resource|resource)\\b(.*)\\]\\s*$')
	var attr = RegEx.new()
	attr.compile('(\\w+)\\s*=\\s*"?([^"\\s\\]]*)"?')
	var prop = RegEx.new()
	prop.compile('^([\\w/:.]+)\\s*=\\s*SubResource\\(\\s*"?([^")\\s]+)"?\\s*\\)')
	var cur_sec = ""
	while not f.eof_reached():
		var line = f.get_line()
		var m = hdr.search(line)
		if m:
			var at = {}
			for a in attr.search_all(m.get_string(2)):
				at[a.get_string(1)] = a.get_string(2)
			if m.get_string(1) == "node":
				var par = at.get("parent", "")
				cur_sec = "node:" + ("." if not at.has("parent") else ("./" + at.get("name", "") if par == "." else "./" + par + "/" + at.get("name", "")))
			elif m.get_string(1) == "sub_resource":
				cur_sec = "sub:" + at.get("id", "")
			else:
				cur_sec = "sub:@res"
			idx[cur_sec] = {}
		elif cur_sec != "":
			var pm = prop.search(line)
			if pm:
				idx[cur_sec][pm.get_string(1)] = pm.get_string(2)
	f.close()
	return idx


func _skip(r):
	return r is Script or r is Texture or r is Image or r is AudioStream or r is Font or r is Animation \
		or r is TileSet or r is SpriteFrames or r is Theme or r is Shader or r is PackedScene


func _walk(v, sid):
	if typeof(v) == TYPE_ARRAY:
		for x in v:
			_walk(x, "")
		return
	if typeof(v) == TYPE_DICTIONARY:
		for x in v.values():
			_walk(x, "")
		return
	if typeof(v) != TYPE_OBJECT or not (v is Resource) or _skip(v):
		return
	if v is Mesh:
		_mesh(v, "", null, sid)
		return
	var id = v.get_instance_id()
	if seen.has(id):
		return
	seen[id] = true
	var loc = tidx.get("sub:" + sid, {}) if sid != "" else {}
	for p in v.get_property_list():
		if p["usage"] & PROPERTY_USAGE_STORAGE and p["type"] in [TYPE_OBJECT, TYPE_ARRAY, TYPE_DICTIONARY]:
			_walk(v.get(p["name"]), loc.get(p["name"], ""))


func _mesh(m, key, ctx, sid = ""):
	var id = m.get_instance_id()
	if seen.has(id):
		return seen[id]
	if key == "":
		key = m.resource_path
		var scn = ctx != null
		if not (key != "" and (_real_file(key) or (not scn and key.find("::") != -1 and not key.begins_with("res://.import/")))):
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
	var a = m.get_aabb()
	var surfs = []
	if m is ArrayMesh and m.get_blend_shape_count() > 0:
		_note("blend shapes (dropped)")
	for s in m.get_surface_count():
		surfs.append(_surface(m, s, ctx))
	meshes[key] = {"aabb": [a.position.x, a.position.y, a.position.z, a.size.x, a.size.y, a.size.z], "surfaces": surfs}
	return key


func _flat3(arr):
	var o = []
	for v in arr:
		o.append(v.x); o.append(v.y); o.append(v.z)
	return o


func _surface(m, s, ctx):
	var arr = m.surface_get_arrays(s)
	var p3 = VisualServer.mesh_surface_get_primitive_type(m.get_rid(), s)
	var d = {"prim": PRIM.get(p3, 100 + p3), "v": [], "n": null, "uv": null, "c": null, "i": null, "mat": null}
	if arr.size() <= Mesh.ARRAY_INDEX or arr[Mesh.ARRAY_VERTEX] == null:
		_note("surface without vertex data")
		return d
	d["v"] = _flat3(arr[Mesh.ARRAY_VERTEX])
	if arr[Mesh.ARRAY_NORMAL] != null and arr[Mesh.ARRAY_NORMAL].size() > 0:
		d["n"] = _flat3(arr[Mesh.ARRAY_NORMAL])
	if arr[Mesh.ARRAY_TEX_UV] != null and arr[Mesh.ARRAY_TEX_UV].size() > 0:
		var uv = []
		for t in arr[Mesh.ARRAY_TEX_UV]:
			uv.append(t.x); uv.append(t.y)
		d["uv"] = uv
	if arr[Mesh.ARRAY_COLOR] != null and arr[Mesh.ARRAY_COLOR].size() > 0:
		var c = []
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


func _tex(t, ctx):
	if t == null:
		return null
	var id = t.get_instance_id()
	if img_keys.has(id):
		return img_keys[id]
	var key = t.resource_path
	if _real_file(key) and File.new().file_exists(key):
		img_keys[id] = key
		return key
	if key == "" or key.begins_with("res://.import/"):
		var base = ctx["scene"] if ctx != null else "res://__m3d"
		key = "%s::img%d" % [base, nimg]
	var im = t.get_data()
	if im == null:
		_note("texture without image data: " + t.get_class())
		img_keys[id] = null
		return null
	im = im.duplicate()
	if im.is_compressed():
		im.decompress()
	var rel = "img/%d.png" % nimg
	nimg += 1
	im.save_png(out.plus_file(rel))
	images[key] = rel
	img_keys[id] = key
	return key


func _material(mat, ctx):
	var d = {}
	if mat is SpatialMaterial:
		var c = mat.albedo_color
		d["albedo"] = [c.r, c.g, c.b, c.a]
		var t = mat.albedo_texture
		d["tex"] = _tex(t, ctx)
		d["unshaded"] = mat.flags_unshaded
		var tr = 0
		if mat.params_use_alpha_scissor:
			tr = 2
		elif mat.flags_transparent:
			tr = 4 if mat.params_depth_draw_mode == SpatialMaterial.DEPTH_DRAW_ALPHA_OPAQUE_PREPASS else 1
		d["transparency"] = tr
		d["scissor"] = mat.params_alpha_scissor_threshold
		d["cull"] = int(mat.params_cull_mode)
		d["vcol"] = mat.vertex_color_use_as_albedo
		d["no_depth"] = mat.flags_no_depth_test
		var fl = t.flags if t != null else Texture.FLAG_FILTER | Texture.FLAG_REPEAT
		d["filter"] = 1 if fl & Texture.FLAG_FILTER else 0
		d["repeat"] = (fl & Texture.FLAG_REPEAT) != 0
		d["uv_scale"] = [mat.uv1_scale.x, mat.uv1_scale.y]
		d["uv_off"] = [mat.uv1_offset.x, mat.uv1_offset.y]
		if mat.emission_enabled:
			var en = mat.emission_energy
			d["emission"] = [mat.emission.r * en, mat.emission.g * en, mat.emission.b * en]
		if mat.uv1_triplanar:
			d["triplanar"] = 2 if mat.flags_world_triplanar else 1
			d["uv_z"] = [mat.uv1_scale.z, mat.uv1_offset.z]
		if mat.normal_enabled:
			_note("normal map (dropped)")
		if mat.next_pass != null:
			_note("material next_pass (dropped)")
	elif mat is ShaderMaterial:
		d["shader"] = true
		var code = mat.shader.code if mat.shader != null else ""
		d["unshaded"] = code.find("unshaded") != -1
		d["cull"] = 2 if code.find("cull_disabled") != -1 else (1 if code.find("cull_front") != -1 else 0)
		d["transparency"] = 1 if code.find("ALPHA") != -1 else 0
		for p in mat.get_property_list():
			var n = p["name"]
			if not n.begins_with("shader_param/"):
				continue
			var u = n.substr(13, n.length()).to_lower()
			var v = mat.get(n)
			if v is Color and not d.has("albedo") and (u.find("albedo") != -1 or u.find("color") != -1 or u.find("colour") != -1 or u.find("tint") != -1):
				d["albedo"] = [v.r, v.g, v.b, v.a]
			elif typeof(v) == TYPE_OBJECT and v is Texture and not d.has("tex") and (u.find("albedo") != -1 or u.find("tex") != -1):
				d["tex"] = _tex(v, ctx)
		_note("ShaderMaterial (fallback)")
	else:
		_note("material type " + mat.get_class())
	return d
