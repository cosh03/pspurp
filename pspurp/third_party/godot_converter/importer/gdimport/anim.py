"""SpriteFrames, Animation and AnimationPlayer normalisation (ARCH §1.3)."""
import math
import re

from common.variant import GDict, GArray, Packed, Typed, SubRef, NPath

TRACK_TYPES = {"value", "method", "audio", "bezier", "animation"}


def sprite_frames(conv, props):
    p = {}
    for k, v in props:
        if k != "animations":
            p[k] = conv.e(v)
            continue
        arr = ["A"]
        for a in (v or []):
            if not isinstance(a, GDict):
                continue
            frames = ["A"]
            for f in (a.get("frames") or []):
                if isinstance(f, GDict):                     # G4 {"duration","texture"}
                    frames.append(["D", "texture", conv.e(f.get("texture")), "duration", conv.e(f.get("duration", 1.0))])
                else:                                       # G3 bare texture
                    frames.append(["D", "texture", conv.e(f), "duration", 1])
            arr.append(["D", "name", str(a.get("name", "default")), "speed", conv.e(a.get("speed", 5.0)),
                        "loop", bool(a.get("loop", True)), "frames", frames])
        p["animations"] = arr
    return p


def _prop_path(conv, path):
    """Rename the property part of 'Node/Sub:prop:sub' to G4. Returns (path, renamed_from)."""
    if ":" not in path:
        return path, None
    node, rest = path.split(":", 1)
    prop, _, sub = rest.partition(":")
    if conv.g3:
        p2 = conv.imp.names.prop_name(prop, True)
        if p2 != prop:
            return node + ":" + p2 + ((":" + sub) if sub else ""), prop
    return path, None


def animation(conv, props):
    d = dict(props)
    p = {"length": conv.e(d.get("length", 1.0)), "step": conv.e(d.get("step", 0.1 if conv.g3 else 1 / 30))}
    if "loop_mode" in d:
        p["loop_mode"] = d["loop_mode"]
    else:
        p["loop_mode"] = 1 if d.get("loop", False) else 0
    if d.get("resource_name"):
        p["name"] = str(d["resource_name"])
    tracks = {}
    for k, v in props:
        m = re.match(r"^tracks/(\d+)/(.*)$", k)
        if m:
            tracks.setdefault(int(m.group(1)), {})[m.group(2)] = v
    out = ["A"]
    for n in sorted(tracks):
        t = tracks[n]
        ty = str(t.get("type", "value"))
        if ty not in TRACK_TYPES:
            conv.warn("animation track type %s dropped" % ty)
            continue
        path, was = _prop_path(conv, str(t.get("path", "")))
        keys = t.get("keys") or GDict()
        if not isinstance(keys, GDict):
            keys = GDict()
        tr = ["D", "type", ty, "path", path, "interp", t.get("interp", 1), "wrap", bool(t.get("loop_wrap", True))]
        if t.get("enabled") is False:
            tr += ["enabled", False]
        if ty == "audio" and t.get("use_blend") is False:
            tr += ["use_blend", False]
        times = keys.get("times")
        tr += ["t", conv.e(times if isinstance(times, Packed) else Packed("PF", list(times or [])))]
        if ty == "value":
            vals = keys.get("values") or GArray()
            if was == "rotation" or was == "rect_rotation":         # G3 degrees -> radians
                vals = GArray(x * math.pi / 180 if isinstance(x, (int, float)) else x for x in vals)
            tr += ["update", keys.get("update", t.get("update", 0)), "v", conv.e(vals)]
        elif ty == "method":
            vals = GArray()
            for x in keys.get("values") or []:
                if isinstance(x, GDict):
                    vals.append(GDict([("method", str(x.get("method", ""))), ("args", x.get("args") or GArray())]))
            tr += ["v", conv.e(vals)]
        elif ty == "bezier":
            tr += ["v", conv.e(keys.get("points") or Packed("PF", [])), "hm", conv.e(keys.get("handle_modes") or Packed("PI", []))]
        else:                                                        # audio / animation clips
            tr += ["v", conv.e(keys.get("clips") or GArray())]
        trs = keys.get("transitions")
        if trs is not None:
            tr += ["tr", conv.e(trs)]
        if ty == "value" and "update" in t and "update" not in [tr[i] for i in range(1, len(tr), 2)]:
            tr += ["update", t["update"]]
        out.append(tr)
    p["tracks"] = out
    return p


def player_libraries(conv, props):
    """G3 AnimationPlayer anims/<name> = SubResource -> a synthetic AnimationLibrary sub + libraries={"": lib}.
    next/<a> = "<b>" (animation_set_next, G3 + G4) -> one __next = {a: b} dict (runtime engine/node_types.lua AP).
    4.6+ scenes save each library as libraries/<name> = SubResource (AnimationMixer::_set; "libraries/" = the
    unnamed one) -> merged into the libraries = {name: lib} dict older 4.x writes."""
    libs = [k for k in props if k.startswith("libraries/")]
    if libs:
        merged = props.get("libraries")
        merged = GDict(merged if isinstance(merged, GDict) else (list(merged.items()) if isinstance(merged, dict) else []))
        for k in libs:
            merged.append((k[len("libraries/"):], props.pop(k)))
        props["libraries"] = merged
    nxt = [k for k in props if k.startswith("next/")]
    if nxt:
        props["__next"] = GDict([(k[len("next/"):], props.pop(k)) for k in nxt])
    names = [k for k in props if k.startswith("anims/")]
    if not names:
        return
    data = GDict()
    for k in names:
        data.append((k[len("anims/"):], props.pop(k)))
    conv.sub.append({"type": "AnimationLibrary", "p": {"_data": conv.e(data)}})
    conv.sub_raw.append(("AnimationLibrary", None))
    sid = "__lib%d" % len(conv.sub)
    conv.sub_ids[sid] = len(conv.sub)
    props["libraries"] = GDict([("", SubRef(sid))])
