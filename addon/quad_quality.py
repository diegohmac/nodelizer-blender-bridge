# SPDX-License-Identifier: GPL-3.0-or-later
"""Validate QuadriFlow candidates and measure the surface miss in both directions."""

import numpy as np

VERTEX_SAMPLES = 120_000
FACE_SAMPLES = 50_000
EDGE_SAMPLES = 50_000


def sample_indices(size, limit):
    return np.arange(size) if size <= limit else np.arange(limit) * size // limit


def edges_of(starts, corners):
    following = np.roll(corners, -1)
    following[starts[1:] - 1] = corners[starts[:-1]]
    ordered = np.column_stack((corners, following))
    edges, which, counts = np.unique(np.sort(ordered, axis=1), axis=0, return_inverse=True, return_counts=True)
    winding = np.bincount(which, weights=np.where(corners < following, 1, -1))
    return edges, counts, winding


def face_triangles(starts, corners, points=None):
    """Use the sounder quad diagonal so a concave quad can still pass."""
    sizes = np.diff(starts)
    face = np.repeat(np.arange(len(sizes)), sizes - 2)
    offset = np.arange(len(face)) - np.repeat(np.cumsum(sizes - 2) - (sizes - 2), sizes - 2)
    first = starts[face]
    triangles = np.column_stack((corners[first], corners[first + offset + 1], corners[first + offset + 2]))
    if points is not None:
        quads = np.flatnonzero((sizes[face] == 4) & (offset == 0))
        if len(quads):
            a, b, c = triangles[quads].T
            d = triangles[quads + 1, 2]
            alternate = np.column_stack((a, b, d, b, c, d)).reshape(-1, 3)
            current_normals = normals(points, triangles[np.column_stack((quads, quads + 1)).ravel()])
            alternate_normals = normals(points, alternate)

            def alignment(vectors):
                left, right = vectors[::2], vectors[1::2]
                product = np.linalg.norm(left, axis=1) * np.linalg.norm(right, axis=1)
                return np.einsum("ij,ij->i", left, right) / np.maximum(product, 1e-30)

            change = alignment(alternate_normals) > alignment(current_normals)
            triangles[np.column_stack((quads[change], quads[change] + 1)).ravel()] = (
                alternate.reshape(-1, 2, 3)[change].reshape(-1, 3)
            )
    return triangles, face


def edge_lengths(points, edges):
    return np.linalg.norm(points[edges[:, 1]] - points[edges[:, 0]], axis=1)


def normals(points, triangles):
    a, b, c = np.moveaxis(points[triangles], 1, 0)
    return np.cross(b - a, c - a)


def dissolve_collapsed_edges(starts, corners, points):
    """Clean up edges QuadriFlow collapsed onto themselves before projecting."""
    edges, _, _ = edges_of(starts, corners)
    lengths = edge_lengths(points, edges)
    distance = float(np.median(lengths)) * 0.002
    short = edges[lengths <= distance]
    if not len(short):
        return starts, corners, points

    import bmesh

    bm = bmesh.new()
    try:
        verts = [bm.verts.new(point) for point in points]
        for a, b in zip(starts, starts[1:]):
            bm.faces.new([verts[index] for index in corners[a:b]])
        collapsed = [bm.edges.get((verts[a], verts[b])) for a, b in short]
        bmesh.ops.dissolve_degenerate(bm, dist=distance, edges=[edge for edge in collapsed if edge])
        loose = [vertex for vertex in bm.verts if not vertex.link_faces]
        if loose:
            bmesh.ops.delete(bm, geom=loose, context="VERTS")
        bm.verts.index_update()
        faces = [[vertex.index for vertex in face.verts] for face in bm.faces]
        if not faces:
            raise ValueError("The rebuilt surface had collapsed faces.")
        return np.r_[0, np.cumsum(list(map(len, faces)))], np.concatenate(faces), np.array([vertex.co[:] for vertex in bm.verts])
    finally:
        bm.free()


def boundary_reach(surface, typical):
    return min(surface.longest * 0.10, typical * 3)


MAX_SIDES = 32
MAX_SPAN = 8


def loops(edges, winding):
    # Follow the rim in the direction of the new face, opposite its existing neighbour.
    rim = np.where((winding > 0)[:, None], edges[:, ::-1], edges)
    outgoing, incoming = {}, {}
    for a, b in rim.tolist():
        outgoing.setdefault(a, []).append(b)
        incoming.setdefault(b, []).append(a)
    remaining = set(outgoing)
    while remaining:
        first = min(remaining)
        vertex = first
        path = []
        while vertex in remaining:
            remaining.remove(vertex)
            path.append(vertex)
            if len(outgoing[vertex]) != 1 or len(incoming.get(vertex, [])) != 1:
                break
            vertex = outgoing[vertex][0]
        if vertex == first and len(path) >= 3:
            yield path


def small_opening(loop, raw, pressed, surface, median):
    if len(loop) > MAX_SIDES:
        return False
    span = min(MAX_SPAN * median, 0.10 * surface.longest)
    return all(np.linalg.norm(points[:, None] - points, axis=2).max() <= span for points in (raw[loop], pressed[loop]))


def rim_near_outline(loop, pressed, boundary, reach):
    if boundary is None:
        return ()
    points = pressed[loop]
    mids = (points + np.roll(points, -1, axis=0)) / 2
    return [boundary.find(point)[2] <= reach for point in np.concatenate((points, mids))]


def validate(starts, corners, raw, pressed, surface, boundary):
    sizes = np.diff(starts)
    if not np.all(np.isfinite(pressed)):
        return "The rebuilt surface had invalid vertex positions.", None, 0
    if np.count_nonzero(sizes == 4) < 0.9 * len(sizes):
        return "The rebuilt surface was not mostly quads.", None, 0
    edges, uses, winding = edges_of(starts, corners)
    if np.any(uses > 2) or len(np.unique(corners)) != len(pressed):
        return "The rebuilt surface had non manifold edges or loose vertices.", None, 0
    if np.any((uses == 2) & (winding != 0)):
        return "The rebuilt surface had flipped faces.", None, 0
    lengths = edge_lengths(pressed, edges)
    typical = float(np.median(lengths))
    rim = uses == 1
    left = 0
    if np.any(rim):
        border = list(loops(edges[rim], winding[rim]))
        if sum(map(len, border)) != np.count_nonzero(rim):
            return "The rebuilt surface had a border that touches itself.", None, 0
        reach = boundary_reach(surface, typical)
        for loop in border:
            near = rim_near_outline(loop, pressed, boundary, reach)
            if near and all(near):
                continue
            if not small_opening(loop, raw, pressed, surface, typical):
                return "The rebuilt surface had a large opening away from the source border.", None, 0
            left += 1

    limit = max(8 * typical, 0.04 * surface.longest)
    if max(lengths.max(), edge_lengths(raw, edges).max()) > limit:
        return "The rebuilt surface had edges crossing too far across the mesh.", None, left

    floor = (max(typical, surface.longest * 1e-5) * 1e-4) ** 2
    if np.any(problem_faces(starts, corners, raw, pressed, floor)):
        return "The rebuilt surface had flipped, folded or collapsed faces.", edges, left
    return None, edges, left

def face_defects(starts, corners, raw, pressed, floor):
    triangles, face = face_triangles(starts, corners, pressed)
    before, after = normals(raw, triangles), normals(pressed, triangles)
    offsets = np.flatnonzero(np.r_[True, np.diff(face) != 0])
    old_faces = np.add.reduceat(before, offsets, axis=0)
    new_faces = np.add.reduceat(after, offsets, axis=0)
    dot = np.einsum("ij,ij->i", old_faces, new_faces)
    area = np.linalg.norm(old_faces, axis=1) * np.linalg.norm(new_faces, axis=1)
    defect = np.where(dot <= 0, 1 - dot / np.maximum(area, 1e-30), 0.0)

    lengths = np.linalg.norm(after, axis=1)
    np.maximum.at(defect, face[lengths <= floor], 2.0)
    same_face = face[:-1] == face[1:]
    left, right = after[:-1][same_face], after[1:][same_face]
    dot = np.einsum("ij,ij->i", left, right)
    area = lengths[:-1][same_face] * lengths[1:][same_face]
    folded = dot < -0.3 * area
    np.maximum.at(defect, face[:-1][same_face][folded], 0.7 - dot[folded] / area[folded])
    return defect


def problem_faces(starts, corners, raw, pressed, floor):
    return face_defects(starts, corners, raw, pressed, floor) > 0


def repair_projection(starts, corners, raw, pressed, edges, surface, outline=None):
    """Move only vertices near a fold and snap again. Keep the original rim fixed."""
    from collections import defaultdict

    step = edge_lengths(pressed, edges)
    typical = float(np.median(step))
    floor = (max(typical, surface.longest * 1e-5) * 1e-4) ** 2
    bad = face_defects(starts, corners, raw, pressed, floor)
    # A local repair helps occasional projection problems. A globally broken map is rejected.
    if not np.any(bad) or np.count_nonzero(bad) > min(512, max(8, len(bad) // 20)):
        return pressed
    sizes = np.diff(starts)
    by_corner = np.repeat(np.arange(len(sizes)), sizes)
    boundary = set()
    if outline is not None:
        _, uses, winding = edges_of(starts, corners)
        rim = uses == 1
        reach = boundary_reach(surface, typical)
        for loop in loops(edges[rim], winding[rim]):
            if any(rim_near_outline(loop, pressed, outline, reach)):
                boundary.update(loop)
    triangles, _ = face_triangles(starts, corners)
    triangle_normals = normals(raw, triangles)
    vertex_normals = np.zeros_like(raw)
    for corner in triangles.T:
        np.add.at(vertex_normals, corner, triangle_normals)
    incident = defaultdict(list)
    neighbors = defaultdict(list)
    for face, vertex in zip(by_corner, corners):
        incident[vertex].append(face)
    for a, b in edges:
        neighbors[a].append(b)
        neighbors[b].append(a)

    result = pressed.copy()
    for round_index in range(8):
        changed = False
        vertices = set(corners[bad[by_corner] > 0]) - boundary
        for vertex in sorted(vertices):
            faces = sorted(set(incident[vertex]))
            if not np.any(bad[faces]):
                continue
            local_corners = np.concatenate([corners[starts[i]:starts[i + 1]] for i in faces])
            local_start = np.r_[0, np.cumsum(sizes[faces])]
            previous = result[vertex].copy()
            centre = result[neighbors[vertex]].mean(axis=0)
            current = bad[faces]
            candidates = [
                surface.tree.find_nearest(previous + share * (centre - previous))[0]
                for share in (0.25, 0.5, 0.75, 1)
            ]
            candidates.extend(
                surface.tree.find_nearest(previous * 0.66 + result[neighbor] * 0.34)[0]
                for neighbor in neighbors[vertex]
            )
            normal = vertex_normals[vertex]
            length = np.linalg.norm(normal)
            if length:
                normal = normal / length
                radius = np.linalg.norm(raw[vertex] - previous) + typical
                for direction in (normal, -normal):
                    for target in (raw[vertex], (previous + centre) / 2):
                        hit = surface.tree.ray_cast(target + direction * radius, -direction, radius * 2)[0]
                        candidates.append(hit)
            if round_index >= 2:
                # Look for another patch of the source when the nearest sheet has a fold.
                hits = surface.tree.find_nearest_range(previous, typical)
                occupied = set()
                for point, _, _, _ in sorted(hits, key=lambda hit: hit[3]):
                    cell = tuple(np.floor((np.asarray(point) - previous) / (typical * 0.12)))
                    if cell not in occupied:
                        occupied.add(cell)
                        candidates.append(point)
                    if len(occupied) == 16:
                        break
            best_score = (np.count_nonzero(current), float(current.sum()))
            best_point, best_defects = previous, current
            for candidate in candidates:
                if candidate is None or np.linalg.norm(np.asarray(candidate) - pressed[vertex]) > typical:
                    continue
                result[vertex] = candidate
                attempt = face_defects(local_start, local_corners, raw, result, floor)
                score = (np.count_nonzero(attempt), float(attempt.sum()))
                if score < best_score:
                    best_score, best_point, best_defects = score, candidate, attempt
                    if not score[0]:
                        break
            result[vertex] = best_point
            if best_defects is not current:
                bad[faces] = best_defects
                changed = True
        if not changed or not np.any(bad):
            break
    # Local moves can stall at a fold that needs both sides of a face to move together.
    for _ in range(3):
        remaining = np.flatnonzero(bad)
        if not len(remaining) or len(remaining) > 48:
            break
        changed = False
        for face in remaining:
            if not bad[face]:
                continue
            ring = corners[starts[face]:starts[face + 1]]
            moving = np.array([v for v in ring if v not in boundary])
            if len(moving) < 2:
                continue
            faces = sorted({other for vertex in moving for other in incident[vertex]})
            local_corners = np.concatenate([corners[starts[i]:starts[i + 1]] for i in faces])
            local_start = np.r_[0, np.cumsum(sizes[faces])]
            original = result[moving].copy()
            centres = np.array([result[neighbors[v]].mean(axis=0) for v in moving])
            current = bad[faces]
            baseline = (np.count_nonzero(current), float(current.sum()))
            best_score, best_points, best_defects = baseline, original, current

            targets = [original + share * (centres - original) for share in (0.25, 0.5, 0.8)]
            centre = raw[ring].mean(axis=0)
            hits = surface.tree.find_nearest_range(centre, typical)
            occupied = set()
            for point, _, _, _ in sorted(hits, key=lambda hit: hit[3]):
                shift = np.asarray(point) - centre
                cell = tuple(np.floor(shift / (typical * 0.2)))
                if cell not in occupied:
                    occupied.add(cell)
                    targets.append(raw[moving] + shift)
                if len(occupied) == 12:
                    break

            for target in targets:
                found = [surface.tree.find_nearest(point)[0] for point in target]
                if any(point is None for point in found):
                    continue
                candidate = np.asarray(found)
                if np.any(np.linalg.norm(candidate - pressed[moving], axis=1) > typical):
                    continue
                result[moving] = candidate
                attempt = face_defects(local_start, local_corners, raw, result, floor)
                score = (np.count_nonzero(attempt), float(attempt.sum()))
                if score < best_score:
                    best_score, best_points, best_defects = score, candidate, attempt
                    if not score[0]:
                        break
            result[moving] = best_points
            if best_score < baseline:
                bad[faces] = best_defects
                changed = True
        if not changed:
            break
    return result


def largest(indices, sizes, limit):
    if len(indices) > limit:
        top = np.argpartition(sizes[indices], -limit)[-limit:]
        return indices[top]
    return indices


def measure(surface, raw, pressed, starts, corners, edges, kept=None):
    """Faces after `kept` close an opening in the source, so they have no surface to miss."""
    from mathutils.bvhtree import BVHTree

    faces = [corners[a:b].tolist() for a, b in zip(starts, starts[1:])]
    result = BVHTree.FromPolygons(pressed.tolist(), faces)
    misses = np.zeros(len(pressed), dtype=np.float32)
    kept = len(faces) if kept is None else kept
    own = np.unique(corners[: starts[kept]])
    if kept < len(faces):
        edges = edges_of(starts[: kept + 1], corners[: starts[kept]])[0]

    def record(samples, owners):
        for point, indices in zip(samples.tolist(), owners):
            distance = surface.tree.find_nearest(point)[3]
            misses[indices] = np.maximum(misses[indices], distance)

    for points in (raw, pressed):
        tree = result if points is pressed else BVHTree.FromPolygons(points.tolist(), faces)
        selected = own[sample_indices(len(own), VERTEX_SAMPLES)]
        record(points[selected], selected)
        triangles, face = face_triangles(starts, corners, points)
        triangles = triangles[face < kept]
        areas = np.linalg.norm(normals(points, triangles), axis=1)
        sampled = triangles[largest(np.arange(len(triangles)), areas, FACE_SAMPLES)]
        centres = points[sampled].mean(axis=1)
        record(np.asarray([tree.find_nearest(centre)[0][:] for centre in centres]), sampled)
        lengths = edge_lengths(points, edges)
        sampled = edges[largest(np.arange(len(edges)), lengths, EDGE_SAMPLES)]
        record(points[sampled].mean(axis=1), sampled)
    return float(misses.max()), misses, result


def measure_lost(surface, result_tree):
    """Measure lost detail once, for the result that will be kept."""
    distances = np.asarray([result_tree.find_nearest(point)[3] for point in surface.samples])
    return {"p99": float(np.quantile(distances, 0.99)), "max": float(distances.max())}
