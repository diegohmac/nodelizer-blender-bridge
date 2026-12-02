# SPDX-License-Identifier: GPL-3.0-or-later
"""Apply an object's scale and optionally rotation while keeping children in place."""

from __future__ import annotations

import bpy
from mathutils import Matrix

from . import clips, scene_data
from .worker_protocol import RequestError

UNEVEN_RIG = "This rig is scaled unevenly. Applying would change how it poses and animates."
SHARED_DATA = "This object shares its mesh with others. Applying would reshape them too."


def _uneven(scale):
    tolerance = 1e-6 * max(abs(axis) for axis in scale)
    return max(scale) - min(scale) > tolerance


def _needs_bake(op, scale, rotation):
    return any(axis != 1 for axis in scale) or (
        op["rotation"] and any(abs(rotation[i]) > 1e-7 for i in range(1, 4))
    )


def check(op, obj, scale=None, rotation=None):
    if obj.type not in ("MESH", "ARMATURE") or obj.data is None:
        raise RequestError("only meshes and armatures can apply transforms", "op_invalid")
    scale = obj.scale if scale is None else scale
    rotation = scene_data.rotation(obj) if rotation is None else rotation
    if not _needs_bake(op, scale, rotation):
        return
    # A fake user is not another object. Count object users even outside this scene.
    if obj.data.users > 1 and any(other != obj and other.data == obj.data for other in bpy.data.objects):
        raise RequestError(SHARED_DATA, "apply_shared_data")
    if obj.type == "ARMATURE" and _uneven(scale) and not op.get("uneven"):
        raise RequestError(UNEVEN_RIG, "apply_uneven_rig")


def _action_bindings(animation):
    if animation.action:
        yield animation

    def walk(strips):
        for strip in strips:
            if strip.action:
                yield strip
            yield from walk(strip.strips)

    for track in animation.nla_tracks:
        yield from walk(track.strips)


def _curves(action, slot):
    if slot is None:
        yield from getattr(action, "fcurves", ())
        return
    for layer in action.layers:
        for strip in layer.strips:
            bag = strip.channelbag(slot)
            if bag:
                yield from bag.fcurves


def _multiply_curve(curve, factor):
    for key in curve.keyframe_points:
        # Setting the key can also move its handles. Save their original heights first.
        left, right = key.handle_left.y, key.handle_right.y
        key.co.y *= factor
        key.handle_left.y = left * factor
        key.handle_right.y = right * factor
    for point in curve.sampled_points:
        point.co.y *= factor
    # The handles are scaled above. The bridge never has Blender recalculate them.


def _pose_channels(obj, magnitude, reflected):
    """Conjugate local pose transforms by the bone's change of basis.

    Uniform scale changes only translations. For a reflection the new rest axes also differ by
    local X, so translations and rotation axes take the corresponding signs. Changing the curves
    themselves preserves interpolation, timing, and the way animations are used in the NLA.
    """
    factors = {}
    for bone in obj.pose.bones:
        channels = {"location": (-magnitude if reflected else magnitude, magnitude, magnitude)}
        if reflected:
            channels.update(
                rotation_euler=(1, -1, -1),
                rotation_quaternion=(1, 1, -1, -1),
                rotation_axis_angle=(1, 1, -1, -1),
            )
        for name, values in channels.items():
            channel = getattr(bone, name)
            setattr(bone, name, [value * factor for value, factor in zip(channel, values)])
            factors[bone.path_from_id(name)] = values

    animation = obj.animation_data
    if not animation:
        return
    bindings = {}
    for binding in _action_bindings(animation):
        bindings.setdefault((binding.action, getattr(binding, "action_slot", None)), []).append(binding)
    for (action, slot), uses in bindings.items():
        def factor_for(curve):
            values = factors.get(curve.data_path)
            return values[curve.array_index] if values and curve.array_index < len(values) else 1

        if not any(factor_for(curve) != 1 for curve in _curves(action, slot)):
            continue
        if slot:
            # Another owner of the slot would be moved wrongly by the scaled curves: the rig gets a
            # slot of its own in the same action, with copies of them. The action and its clip id
            # stay as they are.
            owners = clips.slot_owners().get((action.as_pointer(), slot.handle), [])
            if any(owner != obj for owner in owners):
                slot = clips.own_slot(obj, action, slot)
        elif action.users > len(uses) + int(action.use_fake_user):
            action = action.copy()
            for binding in uses:
                binding.action = action
        for curve in _curves(action, slot):
            factor = factor_for(curve)
            if factor != 1:
                _multiply_curve(curve, factor)


def _reflect_rest(obj, axes):
    """The reflected Y and Z axes determine the roll, with X reversed to keep a right handed bone."""
    layer = bpy.context.view_layer
    previous = layer.objects.active
    layer.objects.active = obj
    try:
        bpy.ops.object.mode_set(mode="EDIT")
        try:
            for bone in obj.data.edit_bones:
                bone.align_roll(axes[bone.name])
        finally:
            bpy.ops.object.mode_set(mode="OBJECT")
    finally:
        layer.objects.active = previous


def _child_channels(child):
    rotation = {
        "QUATERNION": "rotation_quaternion",
        "AXIS_ANGLE": "rotation_axis_angle",
    }.get(child.rotation_mode, "rotation_euler")
    return {name: tuple(getattr(child, name)) for name in ("location", rotation, "scale")}


def bake(op, obj):
    if not _needs_bake(op, obj.scale, scene_data.rotation(obj)):
        return []

    layer = bpy.context.view_layer
    layer.update()
    effective_scale = tuple(a * b for a, b in zip(obj.scale, obj.delta_scale))
    transform = obj.matrix_basis.copy() if op["rotation"] else Matrix.Diagonal((*effective_scale, 1))
    transform.translation = (0, 0, 0)
    children = [
        (child, child.matrix_world.copy(), child.matrix_parent_inverse.copy(), _child_channels(child))
        for child in obj.children
    ]
    even_rig = obj.type == "ARMATURE" and not _uneven(effective_scale)
    reflected = even_rig and transform.determinant() < 0
    axes = {
        bone.name: transform.to_3x3() @ bone.matrix_local.to_3x3().col[2]
        for bone in obj.data.bones
    } if reflected else {}

    with scene_data.shown([obj]), bpy.context.temp_override(
        active_object=obj, object=obj, selected_objects=[obj], selected_editable_objects=[obj]
    ):
        apply = bpy.ops.object.transform_apply
        flips_normals = "corrective_flip_normals" in apply.get_rna_type().properties
        options = {"corrective_flip_normals": True} if flips_normals else {}
        result = apply(location=False, rotation=op["rotation"], scale=True, **options)
        if "FINISHED" not in result:
            raise RequestError("Blender couldn't apply the transform", "op_failed")
        if not flips_normals and obj.type == "MESH" and transform.determinant() < 0:
            obj.data.flip_normals()
        if reflected:
            _reflect_rest(obj, axes)

    if even_rig:
        _pose_channels(obj, abs(effective_scale[0]), reflected)

    # Blender adjusts child channels to compensate for the new parent. Keep the original
    # channels (which can themselves be animated) and put the full correction, including any
    # shear from the parent's old scale, in the child's parent inverse instead.
    layer.update()
    for child, world, inverse, channels in children:
        if child.parent_type == "OBJECT":
            correction = transform @ inverse
        else:
            # Bone and vertex parents have their own evaluated parent space.
            parent = child.matrix_world @ child.matrix_basis.inverted_safe() @ child.matrix_parent_inverse.inverted_safe()
            correction = parent.inverted_safe() @ world
        for name, value in channels.items():
            setattr(child, name, value)
        child.matrix_parent_inverse = (
            correction if child.parent_type == "OBJECT" else correction @ child.matrix_basis.inverted_safe()
        )

    return [obj, *(child for child, *_ in children)]
