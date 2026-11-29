# SPDX-License-Identifier: GPL-3.0-or-later
"""Shading a mesh smooth by angle or flat, as Blender's Shade Smooth by Angle and Shade Flat do.

Smooth by angle sets every face smooth and marks sharp the edges whose faces meet at more than
the angle. Edges already marked sharp stay sharp, as with Blender's `keep_sharp_edges`, so a larger
angle never clears a mark. Shade flat sets every face flat and leaves the marks alone. Both act on
the mesh, so every object using it changes. The angle last used is kept on the mesh, in degrees,
for the host to show again."""

from __future__ import annotations

import math

import numpy as np

# The angle, in degrees, a mesh was last smoothed at.
ANGLE_PROP = "nodelizer_smooth_angle"


def _edge_sharp(mesh) -> np.ndarray:
    sharp = np.zeros(len(mesh.edges), dtype=bool)
    if len(sharp):
        mesh.edges.foreach_get("use_edge_sharp", sharp)
    return sharp


def apply(mesh, op: dict):
    if op["smooth"]:
        mesh.shade_smooth()
        kept = _edge_sharp(mesh)
        # Blender's Mesh API resets every mark from the angle, so the old ones are put back.
        mesh.set_sharp_from_angle(angle=math.radians(op["angle"]))
        if kept.any():
            mesh.edges.foreach_set("use_edge_sharp", _edge_sharp(mesh) | kept)
        mesh[ANGLE_PROP] = float(op["angle"])
    else:
        mesh.shade_flat()
    mesh.update()


def summary(mesh) -> str:
    """Whether every face is smooth, every face flat, or some of each. A mesh with no faces is
    flat."""
    count = len(mesh.polygons)
    smooth = np.zeros(count, dtype=bool)
    if count:
        mesh.polygons.foreach_get("use_smooth", smooth)
    if count and smooth.all():
        return "smooth"
    return "mixed" if smooth.any() else "flat"


def angle(mesh):
    """The angle the mesh was last smoothed at, or None."""
    value = mesh.get(ANGLE_PROP)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if math.isfinite(value) and 0 <= value <= 180 else None
