"""G3 -> G4 renames (one table for the transpiler and the importer), built from Godot's own
renames_map_3_to_4 (apidb/data/renames_3to4.json) plus the converter's hand-written extras.

    from common import renames as RN
    RN.cls("KinematicBody2D") -> "CharacterBody2D"      RN.prop("rect_size") -> "size"
    RN.func("deg2rad") -> "deg_to_rad"   RN.signal(..)  RN.enum("BUTTON_LEFT") -> "MOUSE_BUTTON_LEFT"
    RN.prop("alt", "InputEventWithModifiers") -> "alt_pressed"   (class-scoped entries from the *_disabled lists)
Names without an entry come back unchanged.
"""
import json
import os

_HERE = os.path.dirname(os.path.abspath(__file__))
_CANDIDATES = [os.path.join(_HERE, "..", "apidb", "data", "renames_3to4.json")]


def _load():
    for p in _CANDIDATES:
        if os.path.exists(p):
            with open(p) as f:
                return json.load(f)
    import apidb  # noqa: fall back to the package location
    return apidb.renames()


_R = _load()


def _pairs(key):
    return {a: b for a, b, *_ in _R.get(key, [])}


def _scoped(key):
    out = {}
    for row in _R.get(key, []):
        if len(row) >= 3:
            for c in row[2].split("--")[0].replace(",", " ").split():
                out[(c.strip(), row[0])] = row[1]
    return out


CLASS = _pairs("class_renames")
CLASS.update({"Tween": "Tween"})
CLASS.update({"Particles": "GPUParticles3D"})   # not in Godot's project converter list (was an unknown node type)
# 3.x node with begin/add_vertex/end; the upstream converter names it like 4.x's ImmediateMesh resource (engine/dynmesh3d.lua)
CLASS.update({"ImmediateGeometry": "ImmediateGeometry"})
# G3-only dialog classes: the runtime implements them under their 3.x names (gui_popup.lua; 4.x Popup/Window are embedded
# windows, not Controls)
CLASS.update({"PopupDialog": "PopupDialog", "WindowDialog": "WindowDialog"})
BUILTIN = _pairs("builtin_types_renames")
BUILTIN.update({"Quat": "Quaternion", "Transform": "Transform3D", "PoolVector2Array": "PackedVector2Array",
                "PoolVector3Array": "PackedVector3Array", "PoolRealArray": "PackedFloat32Array", "PoolIntArray": "PackedInt32Array",
                "PoolStringArray": "PackedStringArray", "PoolByteArray": "PackedByteArray", "PoolColorArray": "PackedColorArray"})
FUNC = _pairs("gdscript_function_renames")
FUNC["get_closest_points_between_segments_2d"] = "get_closest_points_between_segments"   # (upstream's list names another method)
FUNC_SCOPED = _scoped("gdscript_function_renames_disabled")
# 4.0 final keeps Camera2D.make_current() (the 4.0-dev current/set_current became enabled); renaming it to set_current() turned the
# call into set_current(null) = current off (robbertstevens_game-off-2021 levels had no camera)
FUNC_SCOPED.pop(("Camera2D", "make_current"), None)
PROP = _pairs("gdscript_properties_renames")
PROP_SCOPED = _scoped("gdscript_properties_renames_disabled")
# G3 StyleBoxTexture margin_* are texture margins (the generic margin_* -> offset_* rename is for Control)
PROP_SCOPED.update({("StyleBoxTexture", "margin_" + s): "texture_margin_" + s for s in ("left", "top", "right", "bottom")})
# G3 Label.align/valign (Align/VAlign enums, same values as 4.x Horizontal/VerticalAlignment); the importer maps the
# scene props the same way (gdimport/names.py)
PROP_SCOPED.update({("Label", "align"): "horizontal_alignment", ("Label", "valign"): "vertical_alignment"})
# G3 BoxShape.extents is the half size (4.x: size); the runtime has both
PROP_SCOPED.update({(c, "extents"): "extents" for c in ("BoxShape", "BoxShape3D")})
# G3 Viewport.input(event) = 4.x push_input
FUNC_SCOPED.update({("Viewport", "input"): "push_input"})
FUNC_SCOPED.update({("Label", "set_align"): "set_horizontal_alignment", ("Label", "get_align"): "get_horizontal_alignment",
                    ("Label", "set_valign"): "set_vertical_alignment", ("Label", "get_valign"): "get_vertical_alignment"})
SIGNAL = _pairs("gdscript_signals_renames")
SIGNAL_SCOPED = _scoped("gdscript_signals_renames_disabled")
ENUM = _pairs("enum_renames")
COLOR = _pairs("color_renames")
THEME = _pairs("theme_override_renames")
PROJECT = _pairs("project_settings_renames")

# hand-written extras the upstream converter does in code rather than tables
FUNC.update({
    "instance": "instantiate", "empty": "is_empty", "invert": "reverse", "linear_interpolate": "lerp",
    "clamped": "limit_length", "tangent": "orthogonal", "is_valid_integer": "is_valid_int", "find_last": "rfind",
    "ord_at": "unicode_at", "percent_decode": "uri_decode", "get_position_in_parent": "get_index",
    "raise": "move_to_front", "popup_centered_minsize": "popup_centered_minsize", "is_a_parent_of": "is_ancestor_of", "db2linear": "db_to_linear", "linear2db": "linear_to_db",
    "rad2deg": "rad_to_deg", "deg2rad": "deg_to_rad", "stepify": "snapped", "range_lerp": "remap", "rand_range": "randf_range",
    "str2var": "str_to_var", "var2str": "var_to_str", "bytes2var": "bytes_to_var", "var2bytes": "var_to_bytes",
    "inst2dict": "inst_to_dict", "dict2inst": "dict_to_inst", "get_action_strength": "get_action_strength",
    # pause_mode keeps its G3 name: its values differ (PROCESS 2 = process_mode ALWAYS 3); runtime g3names.lua converts
    "set_pause_mode": "set_pause_mode", "get_pause_mode": "get_pause_mode",
    # G3 R.add_child_below_node(node, child) adds child to R (after node if it is R's child): not G4 node.add_sibling(child)
    # (Cairn AreaManager: self.add_child_below_node(self, bug) re-added self); runtime node_api.lua implements the G3 call
    "add_child_below_node": "add_child_below_node",
})
# G3 CanvasItem.update() is scoped, not global: a non-CanvasItem's own update() keeps its name (Eptwalabha_ld46 CrewMember.gd:39
# calls an untyped state object's update()); an untyped receiver keeps "update" and the runtime CanvasItem alias (CI.update) covers it
FUNC.pop("update", None)
# the runtime keeps 3.x AnimationPlayer.remove_animation, and SpriteFrames.remove_animation has that name in both versions
FUNC.pop("remove_animation", None)
# method renames only valid on some receivers (G3 name, class) -> G4 name; checked before FUNC
FUNC_SCOPED.update({
    ("Array", "remove"): "remove_at", ("PackedStringArray", "remove"): "remove_at", ("PackedInt32Array", "remove"): "remove_at",
    ("PackedFloat32Array", "remove"): "remove_at", ("PackedVector2Array", "remove"): "remove_at",
    ("CanvasItem", "update"): "queue_redraw",
    ("Transform2D", "translated"): "translated_local",
    ("Camera2D", "set_process_mode"): "set_process_callback", ("Camera2D", "get_process_mode"): "get_process_callback",
    ("Timer", "set_timer_process_mode"): "set_timer_process_callback", ("Timer", "get_timer_process_mode"): "get_timer_process_callback",
})
PROP.update({"rect_position": "position", "rect_size": "size", "rect_rotation": "rotation_degrees", "rect_scale": "scale",
             "rect_pivot_offset": "pivot_offset", "rect_min_size": "custom_minimum_size", "rect_global_position": "global_position",
             "rect_clip_content": "clip_contents", "margin_left": "offset_left", "margin_right": "offset_right",
             "margin_top": "offset_top", "margin_bottom": "offset_bottom", "pause_mode": "pause_mode",
             # G3 process_mode (Timer, Camera2D, AnimationTree) is idle / physics; 4.x has that word on Node for pausing
             "process_mode": "process_callback",
             # G3 RichTextLabel keeps bbcode_text (parsed) apart from text (plain): runtime gui_rtl.lua implements both
             "bbcode_text": "bbcode_text"})
FUNC.update({"set_bbcode_text": "set_bbcode_text", "get_bbcode_text": "get_bbcode_text"})
# G3 global functions whose semantics differ: emitted as G.g3.<name>
G3_FUNCS = {"rand_range", "stepify", "str", "typeof", "parse_json", "to_json", "validate_json", "ColorN", "funcref",
            "polar2cartesian", "cartesian2polar", "dectime", "range_lerp", "convert", "len"}
# (singleton, G3 method) -> (G4 singleton, G4 method)
SINGLETON_FUNCS = {
    ("OS", "get_ticks_msec"): ("Time", "get_ticks_msec"), ("OS", "get_ticks_usec"): ("Time", "get_ticks_usec"),
    ("OS", "get_unix_time"): ("Time", "get_unix_time_from_system"), ("OS", "get_system_time_msecs"): ("Time", "get_unix_time_from_system"),
    ("OS", "get_datetime"): ("Time", "get_datetime_dict_from_system"), ("OS", "get_date"): ("Time", "get_date_dict_from_system"),
    ("OS", "get_time"): ("Time", "get_time_dict_from_system"), ("OS", "get_screen_size"): ("DisplayServer", "screen_get_size"),
    ("OS", "get_window_size"): ("DisplayServer", "window_get_size"), ("OS", "set_window_size"): ("DisplayServer", "window_set_size"),
    ("OS", "get_real_window_size"): ("DisplayServer", "window_get_size"),   # with the window's frame: a PSP screen has none
    ("OS", "set_window_fullscreen"): ("G3", "set_window_fullscreen"), ("OS", "is_window_fullscreen"): ("G3", "is_window_fullscreen"),
    ("OS", "set_window_title"): ("DisplayServer", "window_set_title"), ("OS", "set_vsync_enabled"): ("G3", "set_vsync_enabled"),
    ("OS", "set_window_position"): ("DisplayServer", "window_set_position"), ("OS", "get_window_position"): ("DisplayServer", "window_get_position"),
    ("OS", "window_fullscreen"): ("G3", "window_fullscreen"), ("OS", "set_borderless_window"): ("G3", "set_borderless_window"),
}
# RenderingServer signals -> the player's SceneTree signal of the same moment (its RenderingServer emits nothing: `await` never came back)
RS_SIGNALS = {"frame_post_draw": "process_frame_drawn"}
# RenderingServer methods the player has; any other is called through G.call: one error line and null, the calling function goes on
RS_METHODS = {"set_default_clear_color", "get_default_clear_color", "global_shader_parameter_set", "global_shader_parameter_get",
              "black_bars_set_margins", "black_bars_set_images", "set_debug_generate_wireframes", "multimesh_instance_get_transform",
              "multimesh_instance_get_color"}
SINGLETON_PROPS = {("OS", "window_fullscreen"), ("OS", "window_size"), ("OS", "vsync_enabled"), ("OS", "window_borderless"),
                   ("OS", "window_maximized"), ("OS", "window_position")}


def cls(n):
    return CLASS.get(n, n)


def builtin_type(n):
    return BUILTIN.get(n, n)


def func(n, owner=None):
    if owner is not None and (owner, n) in FUNC_SCOPED:
        return FUNC_SCOPED[(owner, n)]
    return FUNC.get(n, n)


def gfunc(n):
    return FUNC.get(n, n)


def prop(n, owner=None):
    if owner is not None and (owner, n) in PROP_SCOPED:
        return PROP_SCOPED[(owner, n)]
    return PROP.get(n, n)


def signal(n, owner=None):
    if owner is not None and (owner, n) in SIGNAL_SCOPED:
        return SIGNAL_SCOPED[(owner, n)]
    return SIGNAL.get(n, n)


def enum(n):
    return ENUM.get(n, n)


def color(n):
    """G3 ColorN / Color named constant -> G4 Color constant name"""
    return COLOR.get(n.lower(), n.upper())
