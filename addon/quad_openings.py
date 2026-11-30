# SPDX-License-Identifier: GPL-3.0-or-later
"""Close small openings introduced by QuadriFlow when the source supports a fill."""

import math

import bmesh
import numpy as np

from . import quad_quality as quality

def packed(faces):
    return np.r_[0, np.cumsum([len(face) for face in faces])], np.concatenate(faces)


def support(faces, raw, pressed, surface, typical, used_edges=None):
    """Check whether the proposed cap would span empty space on either pass."""
    starts, corners = packed(faces)
    if np.any(quality.problem_faces(starts, corners, raw, pressed, (typical * 1e-4) ** 2)):
        return None
    edges, uses, signs = quality.edges_of(starts, corners)
    if np.any(uses > 2) or np.any((uses == 2) & (signs != 0)):
        return None
    if used_edges is not None and any(tuple(edge) in used_edges for edge in edges[uses == 2]):
        return None
    limit = min(surface.longest * 0.01, typical * 0.65)
    distance = 0.0
    for points in (raw, pressed):
        triangles, _ = quality.face_triangles(starts, corners, points)
        mids = points[edges].mean(axis=1)
        centres = points[triangles].mean(axis=1)
        for point in np.concatenate((mids, centres)):
            gap = surface.tree.find_nearest(point)[3]
            if gap > limit:
                return None
            distance = max(distance, gap)
    return distance


def triangulated_fill(loop, points, pair):
    """Use Blender's concave polygon triangulation and pair compatible neighbours."""
    bm = bmesh.new()
    try:
        verts = [bm.verts.new(points[i]) for i in loop]
        original = dict(zip(verts, loop))
        face = bm.faces.new(verts)
        bm.normal_update()
        triangles = bmesh.ops.triangulate(bm, faces=[face], ngon_method="BEAUTY")["faces"]
        if pair:
            bmesh.ops.join_triangles(
                bm, faces=triangles, angle_face_threshold=math.radians(65),
                angle_shape_threshold=math.radians(75),
            )
        return [tuple(original[vertex] for vertex in face.verts) for face in bm.faces]
    except (ValueError, RuntimeError):
        return []
    finally:
        bm.free()


def cap(loop, raw, pressed, surface, median, used_edges):
    n = len(loop)
    if n <= 4:
        faces = [tuple(loop)]
        return faces if support(faces, raw, pressed, surface, median, used_edges) is not None else []
    best, distance = [], math.inf
    if n % 2 == 0:
        # Try each direction for an all quad strip, using the existing rim vertices.
        for first in range(n // 2):
            ring = loop[first:] + loop[:first]
            faces = [(ring[i], ring[i + 1], ring[-i - 2], ring[-i - 1]) for i in range(n // 2 - 1)]
            fit = support(faces, raw, pressed, surface, median, used_edges)
            if fit is not None and fit < distance:
                best, distance = faces, fit
        if best:
            return best
    for pair in (True, False):
        faces = triangulated_fill(loop, raw, pair)
        if faces and support(faces, raw, pressed, surface, median, used_edges) is not None:
            return faces
    return []


def centred_cap(loop, raw, pressed, surface, median, used_edges):
    """Try a quad patch with an interior vertex when a strip cannot follow the surface."""
    if len(loop) < 5:
        return [], raw, pressed
    rim = pressed[loop]
    centre = rim.mean(axis=0)
    centres = [centre, *(0.75 * centre + 0.25 * point for point in rim)]
    vertex = len(raw)
    best, distance = None, math.inf
    for seed in centres:
        hit = surface.tree.find_nearest(seed)[0]
        if hit is None:
            continue
        # The interior point is proposed on the source and then pressed like the rest.
        point = np.asarray(hit)
        new_raw = np.vstack((raw, point))
        new_pressed = np.vstack((pressed, surface.tree.find_nearest(point)[0]))
        for start in range(2 if len(loop) % 2 == 0 else len(loop)):
            ring = loop[start:] + loop[:start]
            faces = [
                (ring[i], ring[i + 1], ring[(i + 2) % len(ring)], vertex)
                for i in range(0, len(ring) - 1, 2)
            ]
            if len(ring) % 2:
                faces.append((ring[-1], ring[0], vertex))
            fit = support(faces, new_raw, new_pressed, surface, median, used_edges)
            if fit is not None and fit < distance:
                best, distance = (faces, new_raw, new_pressed), fit
    return best if best else ([], raw, pressed)


def fill_openings(starts, corners, raw, pressed, surface, boundary):
    edges, uses, signs = quality.edges_of(starts, corners)
    median = float(np.median(quality.edge_lengths(pressed, edges)))
    reach = quality.boundary_reach(surface, median)
    rim = uses == 1
    if not np.any(rim):
        return starts, corners, raw, pressed, 0, 0
    used_edges = set(map(tuple, edges.tolist()))
    filled, triangles, new_faces = 0, 0, []
    for loop in quality.loops(edges[rim], signs[rim]):
        if any(quality.rim_near_outline(loop, pressed, boundary, reach)):
            continue
        if not quality.small_opening(loop, raw, pressed, surface, median):
            continue
        faces = cap(loop, raw, pressed, surface, median, used_edges)
        if not faces:
            faces, raw, pressed = centred_cap(loop, raw, pressed, surface, median, used_edges)
        if faces:
            patch_edges, _, _ = quality.edges_of(*packed(faces))
            used_edges.update(map(tuple, patch_edges.tolist()))
            filled += 1
            triangles += sum(len(face) == 3 for face in faces)
            new_faces.extend(faces)
    if not new_faces:
        return starts, corners, raw, pressed, 0, 0
    extra, added = packed(new_faces)
    return np.r_[starts, starts[-1] + extra[1:]], np.r_[corners, added], raw, pressed, filled, triangles
