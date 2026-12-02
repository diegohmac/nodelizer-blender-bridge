# SPDX-License-Identifier: GPL-3.0-or-later
"""Animation clips: the layout a scene keeps them in, and the clip file the host reads.

A clip is one action. Each action has an id (`nodelizer_id`, 12 hex characters), a fake user, a
manual frame range and one layer with one keyframe strip, whose channel bags hold its curves, one
slot per datablock it moves. Each datablock a clip moves has one muted NLA track named after the
clip, holding one strip of the action with the datablock's slot, and no datablock has an active
action. So nothing plays, every object and bone stays at rest, and both exporters still find every
clip. `normalize` puts a scene into this layout after an import and when a .blend is loaded.

The clip file (`anim/<sha256>.bin`) is a mesh file (see meshfile.py) of kind `clip`: each channel
the canvas lists, with its keys exactly as Blender holds them. See docs/PROTOCOL.md.

The bridge never calls `fcurve.update()`. A curve's extrapolation and smoothing are set before
its keys are written, since setting them makes Blender recalculate the handles.
"""

from __future__ import annotations

import contextlib
import hashlib
import inspect
import math
import os
import re
import struct
import sys

import bpy

from . import meshfile
from .worker_protocol import (
    CURVE_PATHS,
    MAX_BONE_NAME,
    MAX_COORDINATE,
    MAX_CURVE_CHANNELS,
    MAX_CURVE_KEYS,
    MAX_FRAME,
    MAX_NAME_BYTES,
    TRIM as _SPACE,
    RequestError,
)

ID_PROP = "nodelizer_id"
SOURCE_PROP = "nodelizer_source_name"
_ID = re.compile(r"^[a-f0-9]{12}$")

# The file's codes, by Blender's names. The file never holds Blender's own enum numbers.
PATHS = (
    "location",
    "rotation_quaternion",
    "rotation_euler",
    "rotation_axis_angle",
    "scale",
    "value",
)
# How many numbers each path has: quaternions are w first, axis angle is the angle first.
PATH_WIDTH = (3, 4, 3, 4, 3, 1)
SHAPE_PATH = PATHS.index("value")
EXTRAPOLATIONS = ("CONSTANT", "LINEAR")
INTERPOLATIONS = (
    "CONSTANT",
    "LINEAR",
    "BEZIER",
    "SINE",
    "QUAD",
    "CUBIC",
    "QUART",
    "QUINT",
    "EXPO",
    "CIRC",
    "BACK",
    "BOUNCE",
    "ELASTIC",
)
EASINGS = ("AUTO", "EASE_IN", "EASE_OUT", "EASE_IN_OUT")
HANDLE_TYPES = ("FREE", "ALIGNED", "VECTOR", "AUTO", "AUTO_CLAMPED")
# channelFlags bits.
FLAG_CONTINUOUS = 1
FLAG_MUTED = 2
FLAG_MODIFIERS = 4
# back, amplitude and period as Blender gives a key it inserts.
EASE_DEFAULTS = (1.70158, 0.8, 4.1)
# Targets sort objects before bones before shape keys.
_TARGET_ORDER = {"object": 0, "bone": 1, "shape": 2}

# What the importers leave in names, dropped as the app's viewer drops them (`clipLabel`).
_LEADING = "Armature|"
_TRAILING = "|baselayer"
# Frame rates a GLB's keys are checked against, slowest first, when it sets the scene's rate.
GLB_RATES = (24, 25, 30, 50, 60)
# How far from a whole frame a frame may be and still count as on it.
WHOLE = 1e-3

_BONE_PATH = re.compile(r'^pose\.bones\["((?:[^"\\]|\\.)*)"\]\.([a-z_]+)$')
_SHAPE_PATH = re.compile(r'^key_blocks\["((?:[^"\\]|\\.)*)"\]\.value$')


# Names and ids, without Blender.


def trim(text: str) -> str:
    return text.strip(_SPACE)


def cut(text: str, limit: int = MAX_NAME_BYTES) -> str:
    """At most `limit` bytes of UTF-8, never half a character, with no space left at the end."""
    data = text.encode("utf-8")
    if len(data) <= limit:
        return text
    return trim(data[:limit].decode("utf-8", errors="ignore"))


def clean_name(name: str, names: dict | None = None) -> str:
    """A name as the app's viewer shows it: trimmed, without one leading `Armature|` or a trailing
    `|baselayer`, and the catalog's name for it when `names` has one. Empty when nothing is left."""
    text = trim(name)
    if text.startswith(_LEADING):
        text = text[len(_LEADING) :]
    if text.endswith(_TRAILING):
        text = text[: -len(_TRAILING)]
    text = trim(text)
    if text and names:
        text = trim(names.get(text) or text)
    return text


def numbered(base: str, taken) -> str:
    """`base`, or the first of `base 2`, `base 3` and so on that isn't taken, all within 63 bytes."""
    base = cut(base)
    if base not in taken:
        return base
    number = 2
    while True:
        suffix = f" {number}"
        name = cut(base, MAX_NAME_BYTES - len(suffix)) + suffix
        if name not in taken:
            return name
        number += 1


def clip_id(name: str, taken) -> str:
    """The id made from a clip's name, the same on every computer, hashed again while taken."""
    value = hashlib.sha1(f"clip\0{name}".encode("utf-8")).hexdigest()[:12]
    while value in taken:
        value = hashlib.sha1(value.encode("utf-8")).hexdigest()[:12]
    return value


def valid_id(value) -> bool:
    return isinstance(value, str) and bool(_ID.match(value))


def snap(frame: float) -> float:
    """A frame within a thousandth of a whole one becomes that whole one."""
    whole = round(frame)
    return float(whole) if abs(frame - whole) <= WHOLE else frame


def clip_range(first: float, last: float) -> tuple[float, float]:
    """The range a clip gets from its keys: whole frames, outward. A key within a thousandth of a
    whole frame counts as on it, so float error never adds a frame."""
    start = math.floor(snap(first))
    end = math.ceil(snap(last))
    return float(start), float(max(start, end))


def glb_rate(frames, read_at: float) -> int:
    """The rate a GLB's keys sit on, read at `read_at` frames a second: the slowest of 24, 25, 30,
    50 and 60 that puts every key on a whole frame, else 24."""
    for rate in GLB_RATES:
        factor = rate / read_at
        if all(abs(frame * factor - round(frame * factor)) <= WHOLE for frame in frames):
            return rate
    return 24


def parse_path(data_path: str):
    """`(kind, name, path)` for a curve's data path: `("object", None, path)`, `("bone", bone,
    path)` or `("shape", key, "value")`. None for any other path."""
    if data_path in PATHS[:SHAPE_PATH]:
        return "object", None, data_path
    match = _BONE_PATH.match(data_path)
    if match and match.group(2) in PATHS[:SHAPE_PATH]:
        return "bone", _unescape(match.group(1)), match.group(2)
    match = _SHAPE_PATH.match(data_path)
    if match:
        return "shape", _unescape(match.group(1)), "value"
    return None


def _unescape(text: str) -> str:
    return re.sub(r"\\(.)", r"\1", text)


def target_key(target: dict):
    kind = "shape" if "shape" in target else "bone" if "bone" in target else "object"
    return (target["object"], _TARGET_ORDER[kind], target.get(kind, ""))


class _Raw(bytes):
    def tobytes(self):
        return bytes(self)


def _join(parts) -> _Raw:
    return _Raw(b"".join(part.tobytes() for part in parts))


_KEY_FIELDS = ("frame", "value", "interpolation", "easing", "handleTypes", "handles", "ease")


def _channel_bytes(channel: dict) -> tuple:
    """What two tied targets' copies of a channel must share, bit for bit."""
    return (
        channel["path"],
        channel["index"],
        channel["extrapolation"],
        channel["flags"],
        *(channel[field].tobytes() for field in _KEY_FIELDS),
    )


def _tie_groups(ties, place: dict, ranked: list) -> list[list[int]]:
    """`ties` as groups of places in the targets, each group increasing and the groups in the order
    of their first target, once every rule of a tie holds: at least two targets in a group, no
    target in two groups, one kind and one name in a group, and the same channels holding the same
    keys, bit for bit, on every target of a group."""
    held: dict = {}
    for channel in ranked:
        held.setdefault(place[target_key(channel["target"])], []).append(_channel_bytes(channel))
    groups = []
    seen = set()
    for group in ties or ():
        places = sorted({place[target_key(target)] for target in group})
        if len(places) < 2 or len(places) != len(group):
            raise ValueError("a tie holds two targets or more, each once")
        if seen & set(places):
            raise ValueError("a target is in two ties")
        seen.update(places)
        kinds = {(target.get("bone"), target.get("shape"), "bone" in target, "shape" in target) for target in group}
        if len(kinds) != 1:
            raise ValueError("the targets of a tie are of one kind and one name")
        first = held.get(places[0], [])
        if any(held.get(other, []) != first for other in places[1:]):
            raise ValueError("the targets of a tie hold different keys")
        groups.append(places)
    return sorted(groups)


def pack_clip(channels: list[dict], ties=None) -> tuple[bytes, dict]:
    """The clip file for `channels`, and its counts.

    Each channel is a dict: `target` (`{"object"}`, with `bone` or `shape`), `path` and `index`
    (codes), `extrapolation`, `flags`, and its keys, sorted by frame, each frame once, as arrays
    with `tobytes()` (numpy or `array.array`): `frame`, `value` (f32), `interpolation`, `easing`
    (u8), `handleTypes` (u8, left then right for each key), `handles` (f32, left frame, left value,
    right frame, right value for each key) and `ease` (f32, back, amplitude and period for each
    key). Targets are listed once each, sorted; channels sorted by target, path and index, each
    combination once.

    `ties` lists groups of targets that play the same curves. A tied target is listed even when it
    has no channel, which is the only way a target is listed without one. The header's `ties` gives
    each group by place in `targets`, and is left out when there is none."""
    keyed = {}
    for channel in channels:
        keyed.setdefault(target_key(channel["target"]), channel["target"])
    for group in ties or ():
        for target in group:
            keyed.setdefault(target_key(target), target)
    order = sorted(keyed)
    targets = [keyed[key] for key in order]
    place = {key: index for index, key in enumerate(order)}
    ranked = sorted(
        channels,
        key=lambda c: (place[target_key(c["target"])], c["path"], c["index"]),
    )
    seen = set()
    starts = [0]
    for channel in ranked:
        slot = (place[target_key(channel["target"])], channel["path"], channel["index"])
        if slot in seen:
            raise ValueError("a channel is given twice")
        seen.add(slot)
        if not len(channel["frame"]):
            raise ValueError("a channel has no keys")
        starts.append(starts[-1] + len(channel["frame"]))
    groups = _tie_groups(ties, place, ranked)
    count, keys = len(ranked), starts[-1]
    default = struct.pack("<3f", *EASE_DEFAULTS)
    plain = all(
        channel["ease"].tobytes() == default * len(channel["frame"]) for channel in ranked
    )
    arrays = [
        (
            "channelTarget",
            "u32",
            _Raw(struct.pack(f"<{count}I", *(place[target_key(c["target"])] for c in ranked))),
        ),
        ("channelPath", "u8", _Raw(bytes(c["path"] for c in ranked))),
        ("channelIndex", "u8", _Raw(bytes(c["index"] for c in ranked))),
        ("channelExtrapolation", "u8", _Raw(bytes(c["extrapolation"] for c in ranked))),
        ("channelFlags", "u8", _Raw(bytes(c["flags"] for c in ranked))),
        ("channelKeyStart", "u32", _Raw(struct.pack(f"<{count + 1}I", *starts))),
        ("keyFrame", "f32", _join(c["frame"] for c in ranked)),
        ("keyValue", "f32", _join(c["value"] for c in ranked)),
        ("keyInterpolation", "u8", _join(c["interpolation"] for c in ranked)),
        ("keyEasing", "u8", _join(c["easing"] for c in ranked)),
        ("keyHandleTypes", "u8", _join(c["handleTypes"] for c in ranked)),
        ("keyHandles", "f32", _join(c["handles"] for c in ranked)),
    ]
    if not plain:
        arrays.append(("keyEase", "f32", _join(c["ease"] for c in ranked)))
    counts = {"channels": count, "keys": keys}
    header = {"kind": "clip", "counts": counts, "targets": targets}
    if groups:
        header["ties"] = groups
    return meshfile.pack(arrays, header), counts


# The scene: owners of animation and what their tracks hold.


def scene_objects():
    return sorted(bpy.context.scene.objects, key=lambda o: o.name)


def owners() -> list:
    """Every datablock of the scene that can hold animation: each object, its data, its data's
    shape keys, and each material in its slots with that material's node tree."""
    found = []
    seen = set()

    def add(block):
        if block is not None and block.as_pointer() not in seen:
            seen.add(block.as_pointer())
            found.append(block)

    for obj in scene_objects():
        add(obj)
        data = obj.data
        if data is not None:
            add(data)
            add(getattr(data, "shape_keys", None))
        for slot in getattr(obj, "material_slots", ()):
            material = slot.material
            if material is not None:
                add(material)
                add(material.node_tree)
    return found


def _strips(track):
    def walk(strips):
        for strip in strips:
            yield strip
            yield from walk(strip.strips)

    yield from walk(track.strips)


def bindings() -> list[tuple]:
    """`(owner, track, strip)` for every strip of an action on every owner's tracks. This, not
    `slot.users()`, is how a slot's owners are known."""
    found = []
    for owner in owners():
        animation = getattr(owner, "animation_data", None)
        if animation is None:
            continue
        for track in animation.nla_tracks:
            for strip in _strips(track):
                if strip.action is not None:
                    found.append((owner, track, strip))
    return found


def slot_owners() -> dict:
    """(action pointer, slot handle) -> the owners whose tracks name that slot, each once."""
    found: dict = {}
    for owner, _track, strip in bindings():
        slot = strip.action_slot
        if slot is None:
            continue
        listed = found.setdefault((strip.action.as_pointer(), slot.handle), [])
        if owner not in listed:
            listed.append(owner)
    return found


def keyframe_strip(action, make: bool = False):
    """The action's one keyframe strip, made with its layer when `make` asks and there's none."""
    if not action.layers:
        if not make:
            return None
        return action.layers.new("Keys").strips.new(type="KEYFRAME")
    layer = action.layers[0]
    if not layer.strips:
        return layer.strips.new(type="KEYFRAME") if make else None
    return layer.strips[0]


def _curves(action):
    """Every curve of the action's keyframe strip, slot by slot."""
    strip = keyframe_strip(action)
    if strip is None:
        return
    for bag in strip.channelbags:
        yield from bag.fcurves


# Reading curves.


def _codes(prop: str, names) -> "np.ndarray":
    import numpy as np

    items = bpy.types.Keyframe.bl_rna.properties[prop].enum_items
    table = np.full(max(item.value for item in items) + 1, 255, dtype=np.uint8)
    for code, name in enumerate(names):
        table[items[name].value] = code
    return table


class _Tables:
    """Blender's enum numbers to the file's codes, made once per snapshot."""

    def __init__(self):
        self.interpolation = _codes("interpolation", INTERPOLATIONS)
        self.easing = _codes("easing", EASINGS)
        self.handle = _codes("handle_left_type", HANDLE_TYPES)


def read_keys(curve, tables: _Tables) -> dict | None:
    """A curve's keys as the clip file holds them, sorted by frame and each frame once. None when
    a number isn't one the file can hold."""
    import numpy as np

    points = curve.keyframe_points
    count = len(points)
    if not count:
        return None

    def get(name, dtype, width=1):
        data = np.empty(count * width, dtype=dtype)
        points.foreach_get(name, data)
        return data

    co = get("co", np.float32, 2).reshape(-1, 2)
    left = get("handle_left", np.float32, 2).reshape(-1, 2)
    right = get("handle_right", np.float32, 2).reshape(-1, 2)
    ease = np.stack(
        [get("back", np.float32), get("amplitude", np.float32), get("period", np.float32)], axis=1
    )
    order = np.argsort(co[:, 0], kind="stable")
    frames = co[order, 0]
    keep = np.ones(count, dtype=bool)
    keep[1:] = frames[1:] != frames[:-1]
    order = order[keep]
    co, left, right, ease = co[order], left[order], right[order], ease[order]
    interpolation = tables.interpolation[get("interpolation", np.int32)[order]]
    easing = tables.easing[get("easing", np.int32)[order]]
    types = np.stack(
        [
            tables.handle[get("handle_left_type", np.int32)[order]],
            tables.handle[get("handle_right_type", np.int32)[order]],
        ],
        axis=1,
    )
    handles = np.concatenate([left, right], axis=1)
    numbers = np.concatenate([co[:, 1], handles.ravel()])
    if (
        not np.isfinite(co[:, 0]).all()
        or np.abs(co[:, 0]).max() > MAX_FRAME
        or not np.isfinite(numbers).all()
        or np.abs(numbers).max() > MAX_COORDINATE
        or not np.isfinite(ease).all()
        or (interpolation == 255).any()
        or (easing == 255).any()
        or (types == 255).any()
    ):
        return None
    return {
        "frame": np.ascontiguousarray(co[:, 0]),
        "value": np.ascontiguousarray(co[:, 1]),
        "interpolation": np.ascontiguousarray(interpolation),
        "easing": np.ascontiguousarray(easing),
        "handleTypes": np.ascontiguousarray(types.ravel()),
        "handles": np.ascontiguousarray(handles.ravel()),
        "ease": np.ascontiguousarray(ease.ravel()),
    }


class _Scene:
    """What a snapshot needs to know about the scene to list a clip's targets."""

    def __init__(self):
        self.objects = scene_objects()
        self.ids = {obj.as_pointer(): obj.get(ID_PROP) for obj in self.objects}
        # Each shape key datablock's object: the first by name that uses it.
        self.key_object = {}
        for obj in self.objects:
            key = getattr(obj.data, "shape_keys", None) if obj.data is not None else None
            if key is not None:
                self.key_object.setdefault(key.as_pointer(), obj)
        self.slot_owners = slot_owners()
        self.tables = _Tables()


def _target(owner, parsed, index: int, scene: _Scene) -> dict | None:
    """The target and path code a curve moves on this owner, or None when the canvas doesn't
    list it."""
    if parsed is None:
        return None
    kind, name, path = parsed
    code = PATHS.index(path)
    if index >= PATH_WIDTH[code]:
        return None
    if isinstance(owner, bpy.types.Object):
        object_id = scene.ids.get(owner.as_pointer())
        if not valid_id(object_id):
            return None
        if kind == "object":
            return {"object": object_id}
        if kind == "bone" and owner.type == "ARMATURE" and name in owner.data.bones:
            return {"object": object_id, "bone": name}
        return None
    if isinstance(owner, bpy.types.Key) and kind == "shape":
        obj = scene.key_object.get(owner.as_pointer())
        if obj is None or name not in owner.key_blocks:
            return None
        object_id = scene.ids.get(obj.as_pointer())
        if not valid_id(object_id):
            return None
        return {"object": object_id, "shape": name}
    return None


def _slot_ties(owners, bag, scene: _Scene) -> list[list[dict]]:
    """The groups of targets a slot with several owners ties: for an object slot, the owners' own
    transforms, and for each bone or shape key name the slot's curves move, the owners' targets of
    that name, where the owner has it. Groups of fewer than two are left out."""
    names = {"bone": set(), "shape": set()}
    if bag is not None:
        for curve in bag.fcurves:
            parsed = parse_path(curve.data_path)
            if parsed is not None and parsed[0] in names:
                names[parsed[0]].add(parsed[1])
    wanted = [("object", None, "location")]
    wanted += [("bone", name, "location") for name in sorted(names["bone"])]
    wanted += [("shape", name, "value") for name in sorted(names["shape"])]
    groups = []
    for parsed in wanted:
        group = []
        for owner in owners:
            target = _target(owner, parsed, 0, scene)
            if target is not None and target not in group:
                group.append(target)
        if len(group) >= 2:
            groups.append(group)
    return groups


def _merged(groups: list[list[dict]]) -> list[list[dict]]:
    """Groups that share a target become one, so no target is in two."""
    merged: list[list[dict]] = []
    for group in groups:
        keys = {target_key(target) for target in group}
        joined = [other for other in merged if keys & {target_key(t) for t in other}]
        for other in joined:
            merged.remove(other)
            group = group + [t for t in other if target_key(t) not in {target_key(g) for g in group}]
        merged.append(group)
    return merged


def read_clip(action, scene: _Scene) -> tuple[list[dict], int, list[list[dict]]]:
    """The channels of a clip the canvas lists, once for each owner of their slot, how many curves
    are kept but not listed, and the groups of targets tied by a slot with several owners."""
    channels = []
    other = 0
    ties = []
    taken = set()
    strip = keyframe_strip(action)
    if strip is None:
        return channels, other, ties
    for slot in action.slots:
        bag = strip.channelbag(slot)
        owners = scene.slot_owners.get((action.as_pointer(), slot.handle), ())
        if len(owners) > 1:
            ties.extend(_slot_ties(owners, bag, scene))
        if bag is None:
            continue
        for owner in owners:
            for curve in bag.fcurves:
                parsed = parse_path(curve.data_path)
                target = _target(owner, parsed, curve.array_index, scene)
                if target is None:
                    other += 1
                    continue
                path = PATHS.index(parsed[2])
                slot_key = (target_key(target), path, curve.array_index)
                keys = read_keys(curve, scene.tables) if slot_key not in taken else None
                if keys is None:
                    other += 1
                    continue
                taken.add(slot_key)
                flags = 0
                if curve.auto_smoothing == "CONT_ACCEL":
                    flags |= FLAG_CONTINUOUS
                if curve.mute:
                    flags |= FLAG_MUTED
                if len(curve.modifiers):
                    flags |= FLAG_MODIFIERS
                channels.append(
                    {
                        "target": target,
                        "path": path,
                        "index": curve.array_index,
                        "extrapolation": EXTRAPOLATIONS.index(curve.extrapolation),
                        "flags": flags,
                        **keys,
                    }
                )
    return channels, other, _merged(ties)


def summaries(folder: str, cache: dict) -> list[dict]:
    """Writes each clip's file into `folder/anim/` unless `cache` has it and the file is there, and
    gives the snapshot's `clips`, by name then id. `cache` maps a clip's id to its file's hash and
    entry while the scene stays loaded."""
    scene = None
    entries = []
    seen = set()
    for action in sorted(bpy.data.actions, key=lambda a: (a.name, str(a.get(ID_PROP)))):
        value = action.get(ID_PROP)
        if not valid_id(value) or value in seen:
            print(f"nodelizer: left out the animation {action.name!r}, which has no id of its own", file=sys.stderr)
            continue
        seen.add(value)
        known = cache.get(value)
        if known and os.path.isfile(os.path.join(folder, "anim", f"{known[0]}.bin")):
            entries.append(known[1])
            continue
        if scene is None:
            scene = _Scene()
        channels, other, ties = read_clip(action, scene)
        try:
            data, counts = pack_clip(channels, ties)
        except ValueError as error:
            # Only a scene laid out by hand gets here: its clip is listed without its ties.
            print(f"nodelizer: the ties of {action.name!r} are left out: {error}", file=sys.stderr)
            data, counts = pack_clip(channels)
        digest = meshfile.digest(data)
        target = os.path.join(folder, "anim", f"{digest}.bin")
        if not os.path.isfile(target):
            from .scene_data import _write

            os.makedirs(os.path.dirname(target), exist_ok=True)
            _write(target, data)
        entry = {
            "id": value,
            "name": action.name,
            "range": [float(action.frame_start), float(action.frame_end)],
            "data": digest,
            "channels": counts["channels"],
            "keys": counts["keys"],
        }
        if other:
            entry["other"] = other
        cache[value] = (digest, entry)
        entries.append(entry)
    return entries


def frame_rate() -> float:
    render = bpy.context.scene.render
    return render.fps / render.fps_base


# Bringing a model in.


_REST_PATHS = (
    "location",
    "rotation_quaternion",
    "rotation_euler",
    "rotation_axis_angle",
    "scale",
)


class Rest:
    """Objects' own transforms, their bones' poses and their shape keys' values, to put back."""

    def __init__(self, owners):
        self.items = []
        self.keys = []
        for owner in owners:
            if isinstance(owner, bpy.types.Object):
                self.items.append(_values(owner))
                if owner.type == "ARMATURE" and owner.pose is not None:
                    self.items.extend(_values(bone) for bone in owner.pose.bones)
            elif isinstance(owner, bpy.types.Key):
                self.keys.append([(block, block.value) for block in owner.key_blocks])

    def put_back(self):
        for item, mode, values in self.items:
            item.rotation_mode = mode
            for path, value in values:
                setattr(item, path, value)
        for blocks in self.keys:
            for block, value in blocks:
                block.value = value


def _values(item):
    return item, item.rotation_mode, [(path, tuple(getattr(item, path))) for path in _REST_PATHS]


@contextlib.contextmanager
def at_rest():
    """Puts every object, bone and shape key of the scene back as it was, since exporters leave
    some at the last frame they sampled, and the scene is saved after."""
    rest = Rest([block for block in owners() if isinstance(block, (bpy.types.Object, bpy.types.Key))])
    try:
        yield
    finally:
        rest.put_back()


class Capture:
    """What a scene was before an import, and every new object's and shape key's values the moment
    before the importer made its animations."""

    def __init__(self):
        scene = bpy.context.scene
        self.before = {obj.as_pointer() for obj in bpy.data.objects}
        self.rate = (scene.render.fps, scene.render.fps_base)
        self.had_clips = bool(bpy.data.actions)
        self.actions = {action.as_pointer() for action in bpy.data.actions}
        # Object pointer -> (rotation mode, {path: values}).
        self.objects: dict = {}
        # Shape key datablock pointer -> {key block name: value}.
        self.keys: dict = {}
        # "fbx" or "gltf", whichever importer made animations.
        self.read: str | None = None

    def record(self, importer: str):
        self.read = self.read or importer
        for obj in bpy.data.objects:
            pointer = obj.as_pointer()
            if pointer in self.before or pointer in self.objects:
                continue
            self.objects[pointer] = (
                obj.rotation_mode,
                {path: tuple(getattr(obj, path)) for path in _REST_PATHS},
            )
            key = getattr(obj.data, "shape_keys", None) if obj.data is not None else None
            if key is not None and key.as_pointer() not in self.keys:
                self.keys[key.as_pointer()] = {block.name: block.value for block in key.key_blocks}


def _wrap(capture: Capture, importer: str, function, **fixed):
    """`function`, recording rest values first, with the arguments in `fixed` set as given."""
    signature = inspect.signature(function)
    missing = [name for name in fixed if name not in signature.parameters]
    if missing:
        print(f"nodelizer: the {importer} importer takes no {', '.join(missing)}", file=sys.stderr)

    def wrapped(*args, **kwargs):
        capture.record(importer)
        if fixed and not missing:
            bound = signature.bind(*args, **kwargs)
            bound.arguments.update(fixed)
            args, kwargs = bound.args, bound.kwargs
        return function(*args, **kwargs)

    return wrapped


@contextlib.contextmanager
def rest_capture():
    """Records rest values during an import, by wrapping glTF's and FBX's animation functions for
    its length. A function that isn't there records nothing, and the import still works. FBX's
    takes start at frame 0, as glTF's clips do, instead of the importer's one frame later."""
    capture = Capture()
    undo = []
    try:
        from io_scene_gltf2.blender.imp import scene as gltf_scene

        stock = gltf_scene.BlenderScene.__dict__["create_animations"]
        function = stock.__func__ if isinstance(stock, staticmethod) else stock
        gltf_scene.BlenderScene.create_animations = staticmethod(_wrap(capture, "gltf", function))
        undo.append(lambda: setattr(gltf_scene.BlenderScene, "create_animations", stock))
    except (ImportError, AttributeError, KeyError):
        print("nodelizer: glTF's importer has no create_animations; rest values aren't kept", file=sys.stderr)
    try:
        from io_scene_fbx import import_fbx

        stock_fbx = import_fbx.blen_read_animations
        import_fbx.blen_read_animations = _wrap(capture, "fbx", stock_fbx, anim_offset=0.0)
        undo.append(lambda: setattr(import_fbx, "blen_read_animations", stock_fbx))
    except (ImportError, AttributeError):
        print("nodelizer: FBX's importer has no blen_read_animations; rest values aren't kept", file=sys.stderr)
    try:
        yield capture
    finally:
        for step in reversed(undo):
            step()


def _attach(owner, action, slot):
    """A muted track named after the clip on `owner`, holding one strip of it with `slot`."""
    animation = owner.animation_data_create()
    track = animation.nla_tracks.new()
    track.name = action.name
    strip = track.strips.new(action.name, int(math.floor(action.frame_range[0])), action)
    strip.action_slot = slot
    track.mute = True
    return track, strip


def _identity(bone):
    bone.location = (0.0, 0.0, 0.0)
    bone.rotation_quaternion = (1.0, 0.0, 0.0, 0.0)
    bone.rotation_euler = (0.0, 0.0, 0.0)
    bone.rotation_axis_angle = (0.0, 0.0, 1.0, 0.0)
    bone.scale = (1.0, 1.0, 1.0)


# Modifier settings that aren't copied: what it is, and how Blender's editor shows it.
_MODIFIER_FIXED = ("rna_type", "type", "is_valid", "active", "show_expanded")
# Settings that decide what others hold, such as how many coefficients a Generator has, set first.
_MODIFIER_FIRST = ("mode", "poly_order", "function_type")


def _copy_settings(source, target):
    """Every setting of a curve modifier. Twice over, so a setting Blender clamps by another, such
    as the end of a restricted range by its start, lands either way."""
    props = [
        prop
        for prop in source.bl_rna.properties
        if prop.identifier not in _MODIFIER_FIXED and not prop.is_readonly and prop.type != "COLLECTION"
    ]
    props.sort(key=lambda prop: prop.identifier not in _MODIFIER_FIRST)
    for _round in range(2):
        for prop in props:
            value = getattr(source, prop.identifier)
            if getattr(prop, "is_array", False):
                value = tuple(value)
            setattr(target, prop.identifier, value)


def _copy_modifiers(source, curve):
    """`source`'s modifiers on `curve`, in order, each with every setting, an Envelope's control
    points included, so both curves evaluate the same at every frame."""
    for old in source.modifiers:
        made = curve.modifiers.new(old.type)
        _copy_settings(old, made)
        if old.type == "ENVELOPE":
            for point in old.control_points:
                added = made.control_points.add(point.frame)
                added.min, added.max = point.min, point.max


def _copy_curve(source, bag, groups: dict):
    """A copy of `source` in `bag`: every key field, written in the bridge's order, and its
    modifiers with their settings."""
    import numpy as np

    curve = bag.fcurves.new(source.data_path, index=source.array_index)
    if source.group is not None:
        group = groups.get(source.group.name)
        if group is None:
            group = groups[source.group.name] = bag.groups.new(source.group.name)
        curve.group = group
    curve.extrapolation = source.extrapolation
    curve.auto_smoothing = source.auto_smoothing
    curve.mute = source.mute
    count = len(source.keyframe_points)
    curve.keyframe_points.clear()
    curve.keyframe_points.add(count)
    for name, dtype, width in (
        ("co", np.float32, 2),
        ("handle_left", np.float32, 2),
        ("handle_right", np.float32, 2),
        ("handle_left_type", np.int32, 1),
        ("handle_right_type", np.int32, 1),
        ("interpolation", np.int32, 1),
        ("easing", np.int32, 1),
        ("back", np.float32, 1),
        ("amplitude", np.float32, 1),
        ("period", np.float32, 1),
    ):
        data = np.empty(count * width, dtype=dtype)
        source.keyframe_points.foreach_get(name, data)
        curve.keyframe_points.foreach_set(name, data)
    _copy_modifiers(source, curve)
    return curve


def _scale_keys(action, factor: float):
    """Every key and handle frame of the action times `factor`, snapped to a whole frame when
    within a thousandth of one."""
    import numpy as np

    def scaled(data):
        data = data.astype(np.float64) * factor
        whole = np.round(data)
        return np.where(np.abs(data - whole) <= WHOLE, whole, data).astype(np.float32)

    for curve in _curves(action):
        points = curve.keyframe_points
        count = len(points)
        if not count:
            continue
        for name in ("co", "handle_left", "handle_right"):
            data = np.empty(count * 2, dtype=np.float32)
            points.foreach_get(name, data)
            data[0::2] = scaled(data[0::2])
            points.foreach_set(name, data)
    if action.use_frame_range:
        start, end = clip_range(action.frame_start * factor, action.frame_end * factor)
        _set_range(action, start, end)


def _set_range(action, start: float, end: float):
    action.use_frame_range = True
    action.frame_start = start
    action.frame_end = end


def _key_frames(action) -> list[float]:
    frames = []
    for curve in _curves(action):
        points = curve.keyframe_points
        if len(points):
            frames.append(points[0].co.x)
            frames.append(points[-1].co.x)
    return frames


def read_rate(importer: str | None) -> float:
    """The frames a second an importer turned times into frames at, in the scene it left. glTF's
    multiplies `fps` by `fps_base` and FBX's takes `fps` alone, where the scene plays
    `fps / fps_base`; they differ at rates like 29.97."""
    render = bpy.context.scene.render
    if importer == "gltf":
        return render.fps * render.fps_base
    if importer == "fbx":
        return float(render.fps)
    return render.fps / render.fps_base


@contextlib.contextmanager
def gltf_rate():
    """For the length of a glTF export, a `fps_base` that makes glTF's `fps * fps_base` the scene's
    own rate, so a clip lasts as many seconds as it plays here."""
    render = bpy.context.scene.render
    base = render.fps_base
    render.fps_base = (render.fps / base) / render.fps
    try:
        yield
    finally:
        render.fps_base = base


def settle_rate(capture: Capture, new: list):
    """The scene's frame rate after an import. A scene with no clips before takes the rate of the
    first model that has clips: an FBX's own, or for a GLB the rate its keys sit on. A model
    brought in later never changes the rate: its keys are moved to play at the same speed. Keys
    are moved too where the importer read them at another rate than the scene plays."""
    import numpy as np

    render = bpy.context.scene.render
    read_at = read_rate(capture.read)
    before = capture.rate
    if not new:
        render.fps, render.fps_base = before
        return
    if capture.had_clips:
        render.fps, render.fps_base = before
    elif capture.read == "fbx" or (render.fps, render.fps_base) != before:
        # An importer that sets the scene's rate, as FBX's does, leaves the file's own.
        pass
    else:
        frames = []
        for action in new:
            for curve in _curves(action):
                count = len(curve.keyframe_points)
                if count:
                    data = np.empty(count * 2, dtype=np.float32)
                    curve.keyframe_points.foreach_get("co", data)
                    frames.extend(float(frame) for frame in data[0::2])
        render.fps, render.fps_base = glb_rate(frames, read_at), 1.0
    factor = (render.fps / render.fps_base) / read_at
    if abs(factor - 1.0) > 1e-9:
        for action in new:
            _scale_keys(action, factor)


def _source_name(action, tracks: dict) -> str:
    """The name the clip arrived with: an importer's track name when the action is called after it,
    with or without the `.001` Blender adds when a name is taken, else the action's name."""
    for name in tracks.get(action.as_pointer(), ()):
        if action.name == name or re.fullmatch(re.escape(name) + r"\.\d{3,}", action.name):
            return name
    return action.name


def normalize(rest: Capture | None = None, names: dict | None = None) -> list[str]:
    """Puts the scene into the clip layout (docs/PROTOCOL.md). With `rest`, the capture of an
    import, objects the import made go back to their rest values and the frame rate is settled.
    A scene already in the layout doesn't change. Answers the names of the clips it made."""
    actions = sorted(bpy.data.actions, key=lambda a: a.name)
    kept = set()
    new = []
    for action in actions:
        value = action.get(ID_PROP)
        if valid_id(value) and value not in kept:
            kept.add(value)
        else:
            new.append(action)
    # Names the importers gave tracks before anything is renamed, for the names clips arrived with.
    tracks: dict = {}
    for _owner, track, strip in bindings():
        tracks.setdefault(strip.action.as_pointer(), []).append(track.name)

    # Detach: no owner keeps an active action, every clip is on a muted track.
    posed = []
    for owner in owners():
        animation = getattr(owner, "animation_data", None)
        if animation is None:
            continue
        if animation.use_tweak_mode:
            animation.use_tweak_mode = False
        action = animation.action
        if action is not None:
            slot = animation.action_slot
            if isinstance(owner, bpy.types.Object) and owner.type == "ARMATURE":
                posed.append(owner)
            animation.action = None
            on_track = any(
                strip.action == action
                and (slot is None or (strip.action_slot is not None and strip.action_slot.handle == slot.handle))
                for track in animation.nla_tracks
                for strip in _strips(track)
            )
            if slot is not None and not on_track:
                _attach(owner, action, slot)
        for track in animation.nla_tracks:
            if not track.mute and any(strip.action is not None for strip in _strips(track)):
                track.mute = True
    _bind_takes([action for action in new if action.as_pointer() not in tracks])

    bound = bindings()
    # Back to rest.
    if rest is not None:
        moved = {owner.as_pointer() for owner, _track, _strip in bound}
        for obj in scene_objects():
            pointer = obj.as_pointer()
            if pointer in rest.objects and pointer in moved:
                mode, values = rest.objects[pointer]
                obj.rotation_mode = mode
                for path, value in values.items():
                    setattr(obj, path, value)
            key = getattr(obj.data, "shape_keys", None) if obj.data is not None else None
            if key is not None and key.as_pointer() in rest.keys and key.as_pointer() in moved:
                for name, value in rest.keys[key.as_pointer()].items():
                    block = key.key_blocks.get(name)
                    if block is not None:
                        block.value = value
        posed = [
            obj
            for obj in scene_objects()
            if obj.type == "ARMATURE" and obj.as_pointer() not in rest.before and obj.as_pointer() in moved
        ]
    for rig in posed:
        for bone in rig.pose.bones:
            _identity(bone)

    takes = {}
    # Only FBX leaves actions off every track. glTF puts each of its clips on tracks, so a GLB
    # clip is never a piece of a take, whatever its name.
    pieces = [
        action
        for action in new
        if action.as_pointer() not in tracks and (rest is None or rest.read in (None, "fbx"))
    ]
    if pieces:
        pointers = [(action.as_pointer(), action) for action in new]
        gone, takes = _one_per_take(pieces, bound)
        new = [action for pointer, action in pointers if pointer not in gone]
    # Names and ids. Every name is set twice, through a name nothing has, so no clip is renamed by
    # Blender for taking another's name on the way.
    taken_names = {action.name for action in bpy.data.actions if action not in new}
    sources = {
        action.as_pointer(): takes.get(action.as_pointer()) or _source_name(action, tracks)
        for action in new
    }
    ordered = sorted(new, key=lambda a: (sources[a.as_pointer()], a.name))
    final = {}
    for number, action in enumerate(ordered, start=1):
        name = clean_name(sources[action.as_pointer()], names) or f"Animation {number}"
        name = numbered(name, taken_names)
        taken_names.add(name)
        final[action.as_pointer()] = name
    for index, action in enumerate(ordered):
        action.name = f"nodelizer clip {index} {action.as_pointer()}"[:MAX_NAME_BYTES]
    taken_ids = set(kept)
    for action in sorted(ordered, key=lambda a: final[a.as_pointer()]):
        action.name = final[action.as_pointer()]
        action[SOURCE_PROP] = sources[action.as_pointer()]
        action[ID_PROP] = clip_id(action.name, taken_ids)
        taken_ids.add(action[ID_PROP])
    if ordered:
        for _owner, track, strip in bindings():
            if strip.action in ordered:
                track.name = strip.action.name
                strip.name = strip.action.name

    if rest is not None:
        settle_rate(rest, ordered)
    for action in bpy.data.actions:
        keyframe_strip(action, make=True)
        if not action.use_frame_range:
            frames = _key_frames(action)
            start, end = clip_range(min(frames), max(frames)) if frames else (0.0, 0.0)
            _set_range(action, start, end)
        action.use_fake_user = True
    return [action.name for action in ordered]


def _bind_takes(new: list):
    """FBX makes an action for each object each take moves, named `<object>|<take>`, and gives
    only the first take's to its object. Every other one gets a muted track on the owner its name
    starts with, the longest such name of a datablock its slot can move."""
    bound = {strip.action.as_pointer() for _owner, _track, strip in bindings()}
    named = {}
    for owner in owners():
        named.setdefault(owner.name, []).append(owner)
    for action in new:
        if action.as_pointer() in bound or "|" not in action.name:
            continue
        parts = action.name.split("|")
        for cut_at in range(len(parts) - 1, 0, -1):
            prefix = "|".join(parts[:cut_at])
            matches = [
                (owner, slot)
                for owner in named.get(prefix, ())
                for slot in action.slots
                if slot.target_id_type in (owner.id_type, "UNSPECIFIED")
            ]
            if matches:
                owner, slot = matches[0]
                _attach(owner, action, slot)
                break


def _one_per_take(new: list, bound: list) -> tuple[set, dict]:
    """FBX makes one action per object per take, named `<object>|<take>`. Each take becomes one
    action: the first by owner name is kept, and each other's curves move into a new slot of it,
    named after its owner. Answers the pointers of the actions removed, and the take of each action
    kept, by pointer, the name it arrived with."""
    gone = set()
    named = {}
    owners_of: dict = {}
    strips_of: dict = {}
    for owner, _track, strip in bound:
        listed = owners_of.setdefault(strip.action.as_pointer(), [])
        if owner not in listed:
            listed.append(owner)
        strips_of.setdefault(strip.action.as_pointer(), []).append((owner, strip))
    takes: dict = {}
    for action in new:
        found = owners_of.get(action.as_pointer(), [])
        if len(found) != 1:
            continue
        prefix = f"{found[0].name}|"
        if action.name.startswith(prefix) and len(action.name) > len(prefix):
            takes.setdefault(action.name[len(prefix) :], []).append((found[0].name, action))
    for take, members in takes.items():
        members.sort(key=lambda member: member[0])
        keep = members[0][1]
        named[keep.as_pointer()] = take
        target = keyframe_strip(keep, make=True)
        for _name, action in members[1:]:
            owner, strip = strips_of[action.as_pointer()][0]
            old_slot = strip.action_slot
            slot = keep.slots.new(id_type=owner.id_type, name=owner.name)
            bag = target.channelbag(slot, ensure=True)
            source = keyframe_strip(action)
            source_bag = source.channelbag(old_slot) if source is not None and old_slot else None
            groups: dict = {}
            if source_bag is not None:
                for curve in source_bag.fcurves:
                    _copy_curve(curve, bag, groups)
            for _owner, other_strip in strips_of[action.as_pointer()]:
                other_strip.action = keep
                other_strip.action_slot = slot
            gone.add(action.as_pointer())
            bpy.data.actions.remove(action)
    return gone, named


# Edits of clips. Each is checked by worker_protocol first, then against the scene as the edits
# before it in its list leave it (`State.check`), all of them before any is made (`apply`).

# A set_curves file's arrays: name, type and length, counted in channels (C) or keys (K).
_CURVE_ARRAYS = (
    ("channelTarget", "u32", "C"),
    ("channelPath", "u8", "C"),
    ("channelIndex", "u8", "C"),
    ("channelExtrapolation", "u8", "C"),
    ("channelFlags", "u8", "C"),
    ("channelKeyStart", "u32", "C+1"),
    ("keyFrame", "f32", "K"),
    ("keyValue", "f32", "K"),
    ("keyInterpolation", "u8", "K"),
    ("keyEasing", "u8", "K"),
    ("keyHandleTypes", "u8", "2K"),
    ("keyHandles", "f32", "4K"),
)
_ARRAY_CODES = {"f32": "f", "u32": "I", "u8": "B"}
_KNOWN_FLAGS = FLAG_CONTINUOUS | FLAG_MUTED | FLAG_MODIFIERS
# The most targets a clip file lists.
MAX_TARGETS = 100_000
# The group Blender's own keying puts an object's curves in. A bone's go in a group named after it.
OBJECT_GROUP = "Object Transforms"


def _refuse(message: str):
    raise RequestError(message, "op_invalid")


def _unpack(kind: str, raw) -> "array.array":
    import array

    values = array.array(_ARRAY_CODES[kind], bytes(raw))
    if sys.byteorder != "little":
        values.byteswap()
    return values


def _curve_targets(value) -> list[dict]:
    if not isinstance(value, list) or len(value) > MAX_TARGETS:
        _refuse("the curves file lists its targets wrongly")
    targets = []
    for entry in value:
        if not isinstance(entry, dict) or not {"object"} <= set(entry) <= {"object", "bone", "shape"}:
            _refuse("the curves file has a damaged target")
        if not valid_id(entry["object"]) or ("bone" in entry and "shape" in entry):
            _refuse("the curves file has a damaged target")
        for kind in ("bone", "shape"):
            name = entry.get(kind)
            if kind in entry and (not isinstance(name, str) or not 1 <= len(name) <= MAX_BONE_NAME):
                _refuse("the curves file has a damaged target")
        if "shape" in entry:
            _refuse("shape keys aren't keyed here")
        if targets and target_key(targets[-1]) >= target_key(entry):
            _refuse("the curves file's targets are out of order")
        targets.append(dict(entry))
    return targets


def read_curves(op: dict) -> dict:
    """The curves a set_curves edit carries, read from its file once it checks out: its hash, a
    header of kind `curves` with the edit's counts, and every rule of the clip file. A shape key
    target, a channel whose flags say it has modifiers, a target no channel uses and `ties` are
    refused too. Runs without Blender and numpy: arrays come back as `array.array`."""
    import operator

    try:
        with open(op["file"], "rb") as handle:
            data = handle.read()
    except OSError:
        _refuse("the curves file is missing")
    if meshfile.digest(data) != op["data"]:
        _refuse("the curves file doesn't match its hash")
    try:
        header, arrays = meshfile.read(data)
    except ValueError as error:
        _refuse(str(error).replace("mesh file", "curves file"))
    if header.get("kind") != "curves":
        _refuse("not a curves file")
    if "ties" in header:
        _refuse("a curves file has no ties")
    counts = header.get("counts")
    channels = counts.get("channels") if isinstance(counts, dict) else None
    keys = counts.get("keys") if isinstance(counts, dict) else None
    if channels != op["channels"] or keys != op["count"] or type(channels) is not int or type(keys) is not int:
        _refuse("the curves file's counts don't match the edit")
    if not 1 <= channels <= MAX_CURVE_CHANNELS or not channels <= keys <= MAX_CURVE_KEYS:
        _refuse("the curves file's counts are out of range")
    targets = _curve_targets(header.get("targets"))
    lengths = {"C": channels, "C+1": channels + 1, "K": keys, "2K": 2 * keys, "4K": 4 * keys, "3K": 3 * keys}
    wanted = list(_CURVE_ARRAYS)
    if "keyEase" in arrays:
        wanted.append(("keyEase", "f32", "3K"))
    out = {"targets": targets, "channels": channels, "keys": keys, "keyEase": None}
    for name, kind, length in wanted:
        found = arrays.get(name)
        if found is None or found[0] != kind or len(found[1]) != lengths[length] * meshfile.SIZES[kind]:
            _refuse(f"the curves file's {name} is damaged")
        out[name] = _unpack(kind, found[1])

    path_count = len(CURVE_PATHS)
    widths = [width for _name, width in CURVE_PATHS]
    starts = out["channelKeyStart"]
    if starts[0] != 0 or starts[channels] != keys:
        _refuse("the curves file's keys don't add up")
    frames = out["keyFrame"]
    used = set()
    before = None
    for c in range(channels):
        target, path, index = out["channelTarget"][c], out["channelPath"][c], out["channelIndex"][c]
        if target >= len(targets):
            _refuse("a channel names a target the curves file doesn't have")
        if path >= path_count:
            _refuse("a channel's path is a shape key's or unknown")
        if index >= widths[path]:
            _refuse("a channel's index doesn't fit its path")
        if out["channelExtrapolation"][c] >= len(EXTRAPOLATIONS):
            _refuse("a channel has an unknown extrapolation")
        flags = out["channelFlags"][c]
        if flags & ~_KNOWN_FLAGS:
            _refuse("a channel has unknown flags")
        if flags & FLAG_MODIFIERS:
            _refuse("a channel says it has modifiers, which the bridge doesn't write")
        if before is not None and (target, path, index) <= before:
            _refuse("the curves file's channels are out of order")
        before = (target, path, index)
        used.add(target)
        start, end = starts[c], starts[c + 1]
        if end <= start or end > keys:
            _refuse("a channel has no keys, or its keys go back")
        run = frames[start:end]
        if not all(map(math.isfinite, run)) or max(map(abs, run)) > MAX_FRAME:
            _refuse("a key's frame is out of range")
        if not all(map(operator.lt, run[:-1], run[1:])):
            _refuse("a channel's keys are out of order")
    if len(used) != len(targets):
        _refuse("the curves file lists a target no channel uses")
    for name in ("keyValue", "keyHandles"):
        values = out[name]
        if not all(map(math.isfinite, values)) or max(map(abs, values)) > MAX_COORDINATE:
            _refuse("a key's value or handle is out of range")
    for name, limit in (
        ("keyInterpolation", len(INTERPOLATIONS)),
        ("keyEasing", len(EASINGS)),
        ("keyHandleTypes", len(HANDLE_TYPES)),
    ):
        if max(out[name]) >= limit:
            _refuse("a key has an unknown interpolation, easing or handle type")
    if "keyEase" in out and out["keyEase"] is not None and not all(map(math.isfinite, out["keyEase"])):
        _refuse("a key's easing settings aren't numbers")
    return out


def _rotation_path(mode: str) -> str:
    """The rotation path a rotation mode reads."""
    return {"QUATERNION": "rotation_quaternion", "AXIS_ANGLE": "rotation_axis_angle"}.get(mode, "rotation_euler")


def data_path(path: str, bone: str | None = None) -> str:
    if bone is None:
        return path
    return f'pose.bones["{bpy.utils.escape_identifier(bone)}"].{path}'


def find(clip: str):
    """The action holding a clip, by id: the first by name, as snapshots list it."""
    for action in sorted(bpy.data.actions, key=lambda a: a.name):
        if action.get(ID_PROP) == clip:
            return action
    return None


def _owner_key(owner):
    kind = "k" if isinstance(owner, bpy.types.Key) else "o"
    return (kind, owner.as_pointer())


def _shape_keys(obj):
    data = obj.data
    return getattr(data, "shape_keys", None) if data is not None else None


class State:
    """The scene's clips as the edits of one list leave them, for checking each edit before any is
    made: their names, and for each clip which slot each object and shape key datablock is on
    (tokens: a slot's handle, or a slot an earlier edit makes) and which curves each slot holds.
    Objects gone, pieces separated and shape keys cleared by earlier edits are told to it."""

    def __init__(self, objects: dict):
        self.objects = objects
        self.gone: set = set()
        self.names = {action.name for action in bpy.data.actions}
        self.clips: dict = {}
        self._made = 0
        bound = bindings()
        for action in sorted(bpy.data.actions, key=lambda a: a.name):
            value = action.get(ID_PROP)
            if not valid_id(value) or value in self.clips:
                continue
            slots = {}
            for owner, _track, strip in bound:
                if strip.action == action and strip.action_slot is not None:
                    if isinstance(owner, (bpy.types.Object, bpy.types.Key)):
                        slots.setdefault(_owner_key(owner), ("h", strip.action_slot.handle))
            curves = {}
            strip = keyframe_strip(action)
            for slot in action.slots:
                bag = strip.channelbag(slot) if strip is not None else None
                if bag is not None:
                    curves[("h", slot.handle)] = {
                        (curve.data_path, curve.array_index): bool(len(curve.modifiers)) for curve in bag.fcurves
                    }
            self.clips[value] = {"name": action.name, "slots": slots, "curves": curves}

    # What earlier edits of the list do.

    def _users(self, data) -> list:
        return [
            obj
            for obj in scene_objects()
            if obj.data is not None and obj.data == data and obj.as_pointer() not in self.gone
        ]

    def _drop(self, key):
        for clip in self.clips.values():
            clip["slots"].pop(key, None)
            owned = set(clip["slots"].values())
            for token in [token for token in clip["curves"] if token not in owned]:
                del clip["curves"][token]

    def object_gone(self, obj):
        """A delete_object, or a join taking it in: its slots go where no other owner names them."""
        self.gone.add(obj.as_pointer())
        self._drop(_owner_key(obj))
        keys = _shape_keys(obj)
        if keys is not None and not self._users(obj.data):
            self._drop(_owner_key(keys))

    def separated(self, obj):
        """A separation: its pieces are on its slots, and their shape keys on its shape keys'."""
        keys = _shape_keys(obj)
        for clip in self.clips.values():
            for key in (_owner_key(obj), _owner_key(keys) if keys is not None else None):
                if key is not None and key in clip["slots"]:
                    self._made += 1
                    clip["slots"][("piece", self._made)] = clip["slots"][key]

    def keys_cleared(self, obj):
        """A remesh: the object's shape keys go, unless another object uses its mesh."""
        keys = _shape_keys(obj)
        if keys is not None and len(self._users(obj.data)) <= 1:
            self._drop(_owner_key(keys))

    # Checking one edit.

    def _clip(self, op: dict) -> dict:
        clip = self.clips.get(op["clip"])
        if clip is None:
            _refuse("the scene has no animation with that id")
        return clip

    def _object(self, value: str):
        obj = self.objects.get(value)
        if obj is None or obj.as_pointer() in self.gone:
            _refuse("unknown object")
        return obj

    def _new_token(self):
        self._made += 1
        return ("n", self._made)

    def _owners(self, clip: dict, token) -> list:
        return [key for key, held in clip["slots"].items() if held == token]

    def _channel(self, clip: dict, object_id: str, bone, path: str, index: int, writing: bool = True):
        """The owner and curve a channel names, once its object and bone check out. A write must
        be on the rotation path the target's rotation mode reads; a removal may name any path, so
        a curve left from another rotation mode can still go."""
        obj = self._object(object_id)
        if bone is None:
            mode = obj.rotation_mode
        else:
            if obj.type != "ARMATURE" or obj.data is None:
                _refuse("a bone's channel names an object that isn't an armature")
            if bone not in obj.data.bones or obj.pose is None:
                _refuse(f"the armature has no bone {bone!r}")
            mode = obj.pose.bones[bone].rotation_mode
        if writing and path.startswith("rotation_") and path != _rotation_path(mode):
            _refuse(f"{path} isn't the rotation its rotation mode reads")
        return _owner_key(obj), (data_path(path, bone), index)

    def check(self, op: dict):
        """Checks one edit and leaves the state as it leaves the scene. Answers what `apply` needs:
        a set_curves' curves, or None."""
        kind = op["op"]
        if kind == "set_frame_rate":
            return None
        if kind == "add_clip":
            if op["clip"] in self.clips:
                _refuse("an animation has that id already")
            if op["name"] in self.names:
                _refuse("an animation has that name already")
            made = {"name": op["name"], "slots": {}, "curves": {}}
            if "copy" in op:
                source = self.clips.get(op["copy"])
                if source is None:
                    _refuse("the scene has no animation to copy with that id")
                made["slots"] = dict(source["slots"])
                made["curves"] = {token: dict(curves) for token, curves in source["curves"].items()}
            self.clips[op["clip"]] = made
            self.names.add(op["name"])
            return None
        clip = self._clip(op)
        if kind == "remove_clip":
            del self.clips[op["clip"]]
            self.names.discard(clip["name"])
            return None
        if kind == "rename_clip":
            if op["name"] != clip["name"] and op["name"] in self.names:
                _refuse("an animation has that name already")
            self.names.discard(clip["name"])
            self.names.add(op["name"])
            clip["name"] = op["name"]
            return None
        if kind == "set_clip":
            return None
        if kind == "set_curves":
            return self._set_curves(op, clip)
        if kind == "remove_curves":
            return self._remove_curves(op, clip)
        return self._untie(op, clip)

    def _set_curves(self, op: dict, clip: dict):
        curves = read_curves(op)
        named = set()
        made = {}
        for c in range(curves["channels"]):
            target = curves["targets"][curves["channelTarget"][c]]
            path = CURVE_PATHS[curves["channelPath"][c]][0]
            owner, curve = self._channel(clip, target["object"], target.get("bone"), path, curves["channelIndex"][c])
            token = clip["slots"].get(owner)
            if token is not None:
                if clip["curves"].get(token, {}).get(curve):
                    _refuse("a channel's curve has modifiers, which the canvas can't keep")
                if (token, curve) in named:
                    _refuse("two channels are one curve, through objects that share their keys")
                named.add((token, curve))
            made.setdefault(owner, []).append(curve)
        for owner, written in made.items():
            token = clip["slots"].get(owner)
            if token is None:
                token = clip["slots"][owner] = self._new_token()
            held = clip["curves"].setdefault(token, {})
            for curve in written:
                held.setdefault(curve, False)
        return curves

    def _remove_curves(self, op: dict, clip: dict):
        named = set()
        for channel in op["channels"]:
            owner, curve = self._channel(
                clip, channel["object"], channel.get("bone"), channel["path"], channel["index"], writing=False
            )
            token = clip["slots"].get(owner)
            if token is None or curve not in clip["curves"].get(token, {}):
                _refuse("the animation has no such channel")
            if (token, curve) in named:
                _refuse("two channels are one curve, through objects that share their keys")
            named.add((token, curve))
        for token, curve in named:
            clip["curves"][token].pop(curve, None)
        for token in {token for token, _curve in named}:
            owners = self._owners(clip, token)
            if not clip["curves"][token] and len(owners) <= 1:
                for owner in owners:
                    del clip["slots"][owner]
                del clip["curves"][token]
        return None

    def _untie(self, op: dict, clip: dict):
        obj = self._object(op["object"])
        keys = _shape_keys(obj)
        owners = [_owner_key(obj)] + ([_owner_key(keys)] if keys is not None else [])
        shared = [
            owner
            for owner in owners
            if owner in clip["slots"] and len(self._owners(clip, clip["slots"][owner])) > 1
        ]
        if not shared:
            _refuse("the object shares no keys in that animation")
        for owner in shared:
            token = clip["slots"][owner]
            held = clip["curves"].get(token, {})
            if held:
                made = clip["slots"][owner] = self._new_token()
                clip["curves"][made] = dict(held)
                continue
            del clip["slots"][owner]
            rest = self._owners(clip, token)
            if len(rest) == 1:
                del clip["slots"][rest[0]]
                clip["curves"].pop(token, None)
        return None


def check(op: dict, state: State):
    """Checks one clip edit against the scene as the edits before it in its list leave it, kept in
    `state`, and leaves `state` as the edit leaves the scene. Answers what `apply` needs."""
    return state.check(op)


# Making clip edits.


def _slot_of(owner, action):
    """The slot of `action` the owner's track names, or None."""
    animation = getattr(owner, "animation_data", None)
    if animation is None:
        return None
    for track in animation.nla_tracks:
        for strip in _strips(track):
            if strip.action == action and strip.action_slot is not None:
                return strip.action_slot
    return None


def _owners_of(action, slot) -> list:
    return slot_owners().get((action.as_pointer(), slot.handle), [])


def _detach(owner, action, slot=None):
    """Removes the owner's tracks holding a strip of the action, or only of that slot of it."""
    animation = getattr(owner, "animation_data", None)
    if animation is None:
        return
    for track in list(animation.nla_tracks):
        if any(
            strip.action == action
            and (slot is None or (strip.action_slot is not None and strip.action_slot.handle == slot.handle))
            for strip in _strips(track)
        ):
            animation.nla_tracks.remove(track)


def own_slot(owner, action, slot):
    """Gives `owner` a slot of its own in `action`, named after it, holding a copy of every curve
    of `slot`, and points every strip of the owner's that named `slot` at it. The other owners of
    `slot` keep it. Answers the new slot."""
    strip = keyframe_strip(action, make=True)
    made = action.slots.new(id_type=owner.id_type, name=owner.name)
    source = strip.channelbag(slot)
    if source is not None and len(source.fcurves):
        bag = strip.channelbag(made, ensure=True)
        groups: dict = {}
        for curve in source.fcurves:
            _copy_curve(curve, bag, groups)
    animation = owner.animation_data
    for track in animation.nla_tracks:
        for each in _strips(track):
            if each.action == action and each.action_slot is not None and each.action_slot.handle == slot.handle:
                each.action_slot = made
    if animation.action == action and animation.action_slot is not None and animation.action_slot.handle == slot.handle:
        animation.action_slot = made
    return made


def _blender_values(prop: str, names) -> "np.ndarray":
    """The file's codes to Blender's enum numbers."""
    import numpy as np

    items = bpy.types.Keyframe.bl_rna.properties[prop].enum_items
    return np.array([items[name].value for name in names], dtype=np.int32)


def _write_curve(curve, curves: dict, c: int, tables: dict):
    """Replaces a curve's keys with channel `c` of a set_curves file, in the bridge's write order:
    extrapolation and smoothing first, which recalculate handles, then the keys. Never update(),
    and the curve's mute stays."""
    import numpy as np

    start, end = curves["channelKeyStart"][c], curves["channelKeyStart"][c + 1]
    count = end - start

    def take(name, dtype, width=1):
        return np.frombuffer(curves[name], dtype=dtype)[start * width : end * width]

    flags = curves["channelFlags"][c]
    curve.extrapolation = EXTRAPOLATIONS[curves["channelExtrapolation"][c]]
    curve.auto_smoothing = "CONT_ACCEL" if flags & FLAG_CONTINUOUS else "NONE"
    points = curve.keyframe_points
    points.clear()
    points.add(count)
    co = np.empty(count * 2, dtype=np.float32)
    co[0::2] = take("keyFrame", np.float32)
    co[1::2] = take("keyValue", np.float32)
    handles = take("keyHandles", np.float32, 4).reshape(-1, 4)
    types = take("keyHandleTypes", np.uint8, 2).reshape(-1, 2)
    if curves["keyEase"] is not None:
        ease = take("keyEase", np.float32, 3).reshape(-1, 3)
    else:
        ease = np.tile(np.array(EASE_DEFAULTS, dtype=np.float32), (count, 1))
    points.foreach_set("co", co)
    points.foreach_set("handle_left", np.ascontiguousarray(handles[:, :2]).ravel())
    points.foreach_set("handle_right", np.ascontiguousarray(handles[:, 2:]).ravel())
    points.foreach_set("handle_left_type", tables["handle"][types[:, 0]])
    points.foreach_set("handle_right_type", tables["handle"][types[:, 1]])
    points.foreach_set("interpolation", tables["interpolation"][take("keyInterpolation", np.uint8)])
    points.foreach_set("easing", tables["easing"][take("keyEasing", np.uint8)])
    points.foreach_set("back", np.ascontiguousarray(ease[:, 0]))
    points.foreach_set("amplitude", np.ascontiguousarray(ease[:, 1]))
    points.foreach_set("period", np.ascontiguousarray(ease[:, 2]))


def _set_curves(action, curves: dict):
    from . import scene_data

    objects = scene_data.by_id()
    tables = {
        "interpolation": _blender_values("interpolation", INTERPOLATIONS),
        "easing": _blender_values("easing", EASINGS),
        "handle": _blender_values("handle_left_type", HANDLE_TYPES),
    }
    strip = keyframe_strip(action, make=True)
    bags = {}
    for c in range(curves["channels"]):
        target = curves["targets"][curves["channelTarget"][c]]
        obj = objects[target["object"]]
        bag = bags.get(obj.as_pointer())
        if bag is None:
            slot = _slot_of(obj, action)
            if slot is None:
                slot = action.slots.new(id_type="OBJECT", name=obj.name)
                _attach(obj, action, slot)
            bag = bags[obj.as_pointer()] = strip.channelbag(slot, ensure=True)
        bone = target.get("bone")
        path = data_path(CURVE_PATHS[curves["channelPath"][c]][0], bone)
        index = curves["channelIndex"][c]
        curve = bag.fcurves.find(path, index=index)
        if curve is None:
            curve = bag.fcurves.new(path, index=index, group_name=bone if bone is not None else OBJECT_GROUP)
        _write_curve(curve, curves, c, tables)


def _remove_curves(action, channels: list[dict]):
    from . import scene_data

    objects = scene_data.by_id()
    strip = keyframe_strip(action)
    touched = {}
    for channel in channels:
        obj = objects[channel["object"]]
        slot = _slot_of(obj, action)
        bag = strip.channelbag(slot)
        curve = bag.fcurves.find(data_path(channel["path"], channel.get("bone")), index=channel["index"])
        bag.fcurves.remove(curve)
        touched[slot.handle] = slot
    for slot in touched.values():
        bag = strip.channelbag(slot)
        if bag is not None and len(bag.fcurves):
            continue
        owners = _owners_of(action, slot)
        # A slot more than one owner names stays, so they stay tied, as in Blender.
        if len(owners) > 1:
            continue
        for owner in owners:
            _detach(owner, action, slot)
        action.slots.remove(slot)


def _untie(action, obj):
    """Gives the object, and its shape keys, slots of their own where they share one."""
    keys = _shape_keys(obj)
    for owner in (obj, keys):
        if owner is None:
            continue
        slot = _slot_of(owner, action)
        if slot is None:
            continue
        owners = _owners_of(action, slot)
        if len(owners) < 2:
            continue
        strip = keyframe_strip(action)
        bag = strip.channelbag(slot) if strip is not None else None
        if bag is not None and len(bag.fcurves):
            own_slot(owner, action, slot)
            continue
        # A shared slot with no curve: the owner leaves it, and a slot left with one owner goes.
        _detach(owner, action, slot)
        rest = [each for each in owners if each != owner]
        if len(rest) == 1:
            _detach(rest[0], action, slot)
            action.slots.remove(slot)


def _add_clip(op: dict):
    if "copy" in op:
        source = find(op["copy"])
        action = source.copy()
        action.name = op["name"]
        if SOURCE_PROP in action:
            del action[SOURCE_PROP]
        for owner, _track, strip in bindings():
            if strip.action == source and strip.action_slot is not None:
                handle = strip.action_slot.handle
                slot = next(each for each in action.slots if each.handle == handle)
                _attach(owner, action, slot)
    else:
        action = bpy.data.actions.new(op["name"])
        keyframe_strip(action, make=True)
    action[ID_PROP] = op["clip"]
    action.use_fake_user = True
    _set_range(action, *op["range"])
    return action


def apply(op: dict, ready):
    """Makes one clip edit, checked by `State.check`, which gave `ready`."""
    kind = op["op"]
    if kind == "set_frame_rate":
        render = bpy.context.scene.render
        render.fps = round(op["rate"])
        render.fps_base = render.fps / op["rate"]
        return
    if kind == "add_clip":
        _add_clip(op)
        return
    action = find(op["clip"])
    if kind == "remove_clip":
        # Tracks go first: removing an action leaves its strips behind with no action.
        owners = []
        for owner, _track, strip in bindings():
            if strip.action == action and owner not in owners:
                owners.append(owner)
        for owner in owners:
            _detach(owner, action)
        bpy.data.actions.remove(action)
    elif kind == "rename_clip":
        action.name = op["name"]
        for _owner, track, strip in bindings():
            if strip.action == action:
                track.name = action.name
                strip.name = action.name
    elif kind == "set_clip":
        _set_range(action, *op["range"])
    elif kind == "set_curves":
        _set_curves(action, ready)
    elif kind == "remove_curves":
        _remove_curves(action, op["channels"])
    else:
        from . import scene_data

        _untie(action, scene_data.by_id()[op["object"]])


# Objects leaving the scene.


def leaving(blocks) -> list[tuple[int, int]]:
    """`(action pointer, slot handle)` for every slot the tracks of these datablocks name. An object
    brings its data and its data's shape keys with it."""
    found = []
    expanded = []
    for block in blocks:
        if block is None:
            continue
        expanded.append(block)
        if isinstance(block, bpy.types.Object) and block.data is not None:
            expanded.append(block.data)
            keys = _shape_keys(block)
            if keys is not None:
                expanded.append(keys)
    for block in expanded:
        animation = getattr(block, "animation_data", None)
        if animation is None:
            continue
        for track in animation.nla_tracks:
            for strip in _strips(track):
                if strip.action is not None and strip.action_slot is not None:
                    pair = (strip.action.as_pointer(), strip.action_slot.handle)
                    if pair not in found:
                        found.append(pair)
    return found


def drop_unowned(slots):
    """Once the datablocks `leaving` listed are gone, removes each of their slots no owner's track
    names any more. A slot another owner still names stays with its curves."""
    owned = slot_owners()
    actions = {action.as_pointer(): action for action in bpy.data.actions}
    for pointer, handle in slots:
        action = actions.get(pointer)
        if action is None or (pointer, handle) in owned:
            continue
        slot = next((each for each in action.slots if each.handle == handle), None)
        if slot is not None:
            action.slots.remove(slot)
