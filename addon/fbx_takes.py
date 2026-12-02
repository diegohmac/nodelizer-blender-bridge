# SPDX-License-Identifier: GPL-3.0-or-later
"""One FBX take per clip.

Blender's FBX exporter makes its takes from NLA strips that play and from every action whose paths
fit an object, which in the clip layout (see clips.py) gives none of the clips, or the wrong ones.
For the length of an export, `takes()` puts its own `fbx_animations` in the exporter's place: for
each clip, by name, it gives the clip's action and slot to every exported object, and every shape
key datablock of an exported object, that has a track for it, samples it with Blender's own
`fbx_animations_do`, then puts every owner back to no action and its rest values. A clip that moves
nothing exported writes no take.
"""

from __future__ import annotations

import contextlib
import sys

import bpy

from . import clips

# The exporter's functions the hook takes the place of and calls.
HOOKS = ("fbx_animations", "fbx_animations_do")


def _owners(scene_data) -> list:
    """The exported objects and their shape key datablocks."""
    found = []
    for wrapper in scene_data.objects:
        if not wrapper.is_object:
            continue
        obj = wrapper.bdata
        found.append(obj)
        key = getattr(obj.data, "shape_keys", None) if obj.data is not None else None
        if key is not None and key not in found:
            found.append(key)
    return found


def _slot(animation, action):
    for track in animation.nla_tracks:
        for strip in clips._strips(track):
            if strip.action == action and strip.action_slot is not None:
                return strip.action_slot
    return None


def _takes(fbx_animations_do, scene_data):
    scene = scene_data.scene
    owners = _owners(scene_data)
    animated_owners = [owner for owner in owners if owner.animation_data is not None]
    saved = [
        (owner.animation_data, owner.animation_data.action, owner.animation_data.action_slot, owner.animation_data.use_nla)
        for owner in animated_owners
    ]
    rest = clips.Rest(owners)
    frame, subframe = scene.frame_current, scene.frame_subframe
    stacks = []
    animated = set()
    first, last = None, None

    def detach():
        for animation, *_ in saved:
            animation.action = None
            animation.use_nla = False
        rest.put_back()

    try:
        for action in sorted(bpy.data.actions, key=lambda a: a.name):
            detach()
            moved = False
            for owner in animated_owners:
                slot = _slot(owner.animation_data, action)
                if slot is None:
                    continue
                owner.animation_data.action = action
                owner.animation_data.action_slot = slot
                moved = True
            if not moved:
                continue
            start, end = action.frame_range
            stack = fbx_animations_do(scene_data, action, start, end, True, objects=None, force_keep=True)
            if stack is None:
                continue
            stacks.append(stack)
            first = stack[4] if first is None else min(first, stack[4])
            last = stack[5] if last is None else max(last, stack[5])
            for element, (_layer, properties) in stack[1].items():
                animated.update((element, name) for name in properties)
    finally:
        detach()
        for animation, action, slot, use_nla in saved:
            animation.action = action
            if action is not None and slot is not None:
                animation.action_slot = slot
            animation.use_nla = use_nla
        rest.put_back()
        scene.frame_set(frame, subframe=subframe)
    if first is None:
        first, last = scene.frame_start, scene.frame_end
    return stacks, animated, first, last


@contextlib.contextmanager
def takes():
    """For the length of an FBX export, one take per clip. When this Blender's exporter has no
    `fbx_animations` or `fbx_animations_do`, its own takes are written and a line goes to stderr.
    Yields whether the hook is in place."""
    replaced, sampler = HOOKS
    try:
        from io_scene_fbx import export_fbx_bin as fbx

        stock = getattr(fbx, replaced)
        do = getattr(fbx, sampler)
    except (ImportError, AttributeError):
        print("nodelizer: the FBX exporter can't take one take per clip; it writes its own", file=sys.stderr)
        yield False
        return
    setattr(fbx, replaced, lambda scene_data: _takes(do, scene_data))
    try:
        yield True
    finally:
        setattr(fbx, replaced, stock)
