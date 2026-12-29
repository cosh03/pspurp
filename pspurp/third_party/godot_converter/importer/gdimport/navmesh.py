"""Navigation: NavigationMesh resources packed for the player, and what the player's navigation leaves out.

pack(): `vertices` and `polygons` of a mesh (a level has a thousand polygons) become two base64 strings, `_nm_v` (little-endian
float32 x, y, z) and `_nm_p` (uint16: corner count, indices, count, ...). runtime/c/nav3.c reads them as they are; a script that asks
for the arrays gets them unpacked (engine/navigation3d.lua). As Lua tables they took about 250 KB of the PSP's memory.

gaps(): found in a game -> report.json "partial" -> gdconvert's verdict is "warn"."""
import base64
import re
import struct

from common.variant import Packed

NODES = {"NavigationLink2D", "NavigationObstacle2D"}   # 3D: links work, NavigationObstacle3D is in inert3d.INERT
BAKE = "NavigationServer (mesh baked while the game runs)"
AVOID = "NavigationAgent (avoidance between agents)"
AGENT_RIDS = "NavigationServer (agents and obstacles made by script)"
_BAKE = re.compile(r'\b(?:bake_navigation_(?:mesh|polygon)|bake_navmesh|region_bake_(?:navmesh|navigation_mesh)|bake_from_source_geometry_data(?:_async)?|'
                   r'BakeNavigation(?:Mesh|Polygon)|BakeNavmesh|RegionBakeNav\w+|BakeFromSourceGeometryData(?:Async)?)\s*\(')
_AVOID = re.compile(r'\bvelocity_computed\b|\bVelocityComputed\b|\bset_avoidance_enabled\s*\(\s*true|\bavoidance_enabled\s*=\s*true|\bAvoidanceEnabled\s*=\s*true')
_RIDS = re.compile(r'\b(?:agent_create|obstacle_create|AgentCreate|ObstacleCreate)\s*\(')
_NEW = re.compile(r'\b(NavigationLink2D|NavigationObstacle2D)\s*\.\s*new\s*\(|\bextends\s+(NavigationLink2D|NavigationObstacle2D)\b|\bnew\s+(NavigationLink2D|NavigationObstacle2D)\b')


def pack(props):
    d = dict(props)
    v, p = d.get("vertices"), d.get("polygons")
    if not isinstance(v, Packed) or not isinstance(p, list):
        return props
    try:
        xyz = [float(x) for x in v.values]
        polys = [[int(i) for i in q.values] for q in p]
    except (AttributeError, TypeError, ValueError):
        return props
    if len(xyz) % 3 or any(len(q) > 65535 or not all(0 <= i < 65536 for i in q) for q in polys):
        return props
    flat = [x for q in polys for x in [len(q)] + q]
    return [(k, x) for k, x in props if k not in ("vertices", "polygons")] + [
        ("_nm_v", base64.b64encode(struct.pack("<%df" % len(xyz), *xyz)).decode()),
        ("_nm_p", base64.b64encode(struct.pack("<%dH" % len(flat), *flat)).decode())]


def gaps(src, kind):
    """kind: gd, cs, tscn."""
    if kind == "tscn":
        return {AVOID} if re.search(r'^avoidance_enabled = true', src, re.M) else set()
    if kind == "cs":
        src = re.sub(r'//[^\n]*|/\*.*?\*/', '', src, flags=re.S)
    else:
        src = re.sub(r'#[^\n]*', '', src)
        if re.search(r'^\s*(?:tool\s+)?extends\s+Editor', src, re.M):
            return set()
    out = {next(g for g in m.groups() if g) + " (navigation)" for m in _NEW.finditer(src)}
    return out | ({BAKE} if _BAKE.search(src) else set()) | ({AVOID} if _AVOID.search(src) else set()) | ({AGENT_RIDS} if _RIDS.search(src) else set())
