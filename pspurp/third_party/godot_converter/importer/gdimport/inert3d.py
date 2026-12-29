"""3D node classes the PSP player has in name only: properties are stored, methods do nothing (runtime/lua/engine/stubs3d.lua).

A game that uses one converts and starts, but what the node should do is missing, so report.json lists it under "partial" and
gdconvert's verdict is "warn". tests/importer/test_inert3d.py compares both tables with the runtime's sources: a class that gets
an implementation there must leave INERT, a new stub must enter one of them."""
import re

# G4 names; each stands for its subclasses too (3.x names arrive renamed: PathFollow -> PathFollow3D, BakedLightmap -> LightmapGI)
INERT = {
    "Path3D", "PathFollow3D", "SpringArm3D", "ShapeCast3D", "CollisionPolygon3D",
    "NavigationObstacle3D",
    "SoftBody3D", "VehicleBody3D", "VehicleWheel3D", "ConeTwistJoint3D", "SliderJoint3D",
    "Skeleton3D", "SkeletonModifier3D", "SkeletonIK3D", "BoneAttachment3D", "PhysicalBone3D", "SpringBoneCollision3D",
    "VisibleOnScreenNotifier3D", "MultiMeshInstance3D", "GPUParticlesAttractor3D", "GPUParticlesCollision3D",
    "Decal", "FogVolume", "LightmapGI", "VoxelGI", "ReflectionProbe",
    "XROrigin3D", "XRNode3D", "XRCamera3D", "XRFaceModifier3D", "OpenXRCompositionLayer", "OpenXRHand", "OpenXRVisibilityMask",
}

# stubs nobody misses in a running game, with the reason
HARMLESS = {
    "AudioListener3D": "3D sounds are heard from the camera",
    "CSGShape3D": "the importer builds the mesh (csg.py), render3d.lua draws the root",
    "ImporterMeshInstance3D": "import time only",
    "Light3D": "abstract",
    "LightmapProbe": "says nothing without its LightmapGI",
    "RootMotionView": "editor drawing only",
    "SpriteBase3D": "abstract",
}

_EXTENDS = re.compile(r'^[ \t]*(?:class\s+\w+\s+)?extends\s+(\w+)', re.M)
_GD_NEW = re.compile(r'\b([A-Z]\w*)\s*\.\s*new\s*\(')
_CS_NEW = re.compile(r'\bnew\s+(?:Godot\s*\.\s*)?([A-Z]\w*)\s*[({]')
_CS_BASE = re.compile(r'\bclass\s+\w+\s*:\s*(?:Godot\s*\.\s*)?([A-Z]\w*)')


def inert_root(names, cls):
    """The INERT class that `cls` (G4 name) is or inherits from, nearest first; None when the player does something for it."""
    api, c = names.api(), cls
    while c:
        if c in INERT:
            return c
        c = api.get(c, {}).get("inherits")
    return None


def script_classes(src, cs=False):
    """Class names (as written) a script makes with new() or extends. Scripts for the editor don't count."""
    if cs:
        src = re.sub(r'//[^\n]*|/\*.*?\*/', '', src, flags=re.S)
        return set(_CS_NEW.findall(src)) | set(_CS_BASE.findall(src))
    src = re.sub(r'#[^\n]*', '', src)
    ext = _EXTENDS.findall(src)
    if ext and ext[0].startswith("Editor"):
        return set()
    return set(ext) | set(_GD_NEW.findall(src))
