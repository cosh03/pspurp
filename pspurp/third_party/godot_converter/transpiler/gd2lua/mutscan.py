"""Can a `for v in arr:` body change the size of arr?  Conservative AST scan for the fixed-length fast path.

Godot re-reads the array size every step (appends are visited, erase skips the next item), so s_for emits a live
loop unless the body provably cannot resize any array: no user code (calls, method calls outside READONLY,
setters via member/attribute assignment, await) and no size-changing method. Getters on attribute reads are not
counted (a getter that resizes the iterated array is assumed absent).
"""
from .gdast import Node

# global functions that never run user code nor resize arrays
PURE_CALLS = frozenset("""
abs absf absi acos asin atan atan2 bool ceil ceilf ceili clamp clampf clampi cos cosh deg2rad deg_to_rad ease exp
float floor floorf floori fmod fposmod int inverse_lerp is_equal_approx is_inf is_instance_valid is_nan is_zero_approx
len lerp lerp_angle lerpf log max maxf maxi min minf mini move_toward posmod pow print printerr prints printt print_debug
push_error push_warning rad2deg rad_to_deg randf randf_range randi randi_range rand_range range range_lerp remap round
roundf roundi sign signf signi sin sinh smoothstep snapped snappedf snappedi sqrt step_decimals stepify str tan tanh
typeof type_string var2str var_to_str weakref wrapf wrapi
Vector2 Vector2i Vector3 Vector3i Vector4 Vector4i Color Rect2 Rect2i Transform2D String StringName NodePath
""".split())
# methods of builtin types that neither resize arrays nor run user code
READONLY = frozenset("""
size empty is_empty has has_all find rfind count get front back min max hash keys values duplicate slice
length distance_to distance_squared_to dot cross angle angle_to angle_to_point normalized abs floor ceil round sign
snapped rotated limit_length clamp lerp move_toward is_equal_approx is_zero_approx aspect bounce reflect slide
x y w h has_point intersects encloses grow merge get_area get_center
begins_with ends_with substr left right to_lower to_upper strip_edges split format to_int to_float is_valid_int
is_valid_float pad_zeros pad_decimals capitalize replace contains to_ascii_buffer to_utf8_buffer
lighter darker to_html linear_interpolate
""".split())


def _nodes(x):
    if isinstance(x, Node):
        yield x
        for v in x.f.values():
            yield from _nodes(v)
    elif isinstance(x, (list, tuple)):
        for v in x:
            yield from _nodes(v)


def body_may_resize(body, is_local, user_funcs=()):
    """body: statement list. is_local(name) -> True for function locals (assigning them runs no setter).
    user_funcs: names of methods visible as bare calls (a user func named like a builtin shadows it)."""
    declared = set()
    for n in _nodes(body):
        if n.k == "var":
            declared.add(n.name)
    for n in _nodes(body):
        k = n.k
        if k in ("supercall", "await", "getnode"):
            return True
        if k == "call" and (n.fn not in PURE_CALLS or n.fn in user_funcs):
            return True
        if k == "mcall" and n.name not in READONLY:
            return True
        if k == "assign":
            t = n.target
            if t.k == "name":
                if not (t.id in declared or is_local(t.id)):
                    return True
            elif not (t.k == "index" and t.obj.k == "name"):   # attr (setter), obj[k] on a non-name: user code may run
                return True
    return False
