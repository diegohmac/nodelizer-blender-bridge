# SPDX-License-Identifier: GPL-3.0-or-later
"""Rebuild a mesh with QuadriFlow while keeping its source intact."""

import json
import math
import os
import shutil
import subprocess
import tempfile
import time
import uuid
from time import time as wall_clock
from collections import deque
from pathlib import Path

import bmesh
import bpy
import numpy as np

from . import clips, quad_attempt, quad_openings, quad_quality as quality, scene_data, shading
from .worker_protocol import MAX_REMESH_CELLS, RequestError

REPORT_PROP = "nodelizer_quad_rebuild"
EDITED_PROP = "nodelizer_quad_rebuild_edited"
MISS_ATTR = ".nodelizer_quad_miss"
TOTAL_SECONDS = 180
SHARP_SECONDS = 42
ATTEMPTS = 6
WRAP_FACES = 48_000


def report_of(obj):
    saved = obj.get(REPORT_PROP)
    if isinstance(saved, str):
        try:
            report = json.loads(saved)
        except ValueError:
            return None
        if isinstance(report, dict) and "source" in report:
            return report
    return None


def replaced(source_id, edited=()):
    """The earlier rebuild of a source that rebuilding it again replaces: one not edited since.
    `edited` holds ids of objects edits earlier in the same list will have marked edited."""
    old = None
    for obj in scene_data.scene_objects():
        report = report_of(obj)
        if (
            report
            and report["source"] == source_id
            and not obj.get(EDITED_PROP, False)
            and obj.get(scene_data.ID_PROP) not in edited
        ):
            old = obj
    return old


def mark_edited(obj):
    if REPORT_PROP in obj:
        obj[EDITED_PROP] = True


def targets(faces, op, surface):
    if op["mode"] == "faces":
        for _ in range(5):
            yield min(op["faces"], 2**31 - 1)
        return
    maximum = faces if faces < 20_000 else max(20_000, min(faces // 4, 100_000))
    target = max(500, min(4_000, math.ceil(faces / 16)))
    if faces >= 20_000:
        # Surface area gives a useful first density even when the source has many split triangles.
        width = 1.2 * op["tolerance"] * surface.longest
        from_area = round(surface.area / width**2, -3)
        target = max(target, min(40_000, int(from_area)))
    target = min(maximum, target)
    growth = max(3 if faces >= 100_000 else 1.8, (maximum / target) ** (1 / (ATTEMPTS - 1)))
    for _ in range(ATTEMPTS):
        yield target
        if target == maximum:
            break
        target = min(maximum, math.ceil(target * growth))


def pieces(bm):
    """Vertex connected components, ranked by surface area."""
    bm.verts.index_update()
    available = {v for v in bm.verts if v.link_faces}
    component = np.empty(len(bm.verts), dtype=np.int32)
    ordered = []
    while available:
        stack = [available.pop()]
        members = []
        index = len(ordered)
        while stack:
            vertex = stack.pop()
            members.append(vertex)
            component[vertex.index] = index
            for edge in vertex.link_edges:
                other = edge.other_vert(vertex)
                if edge.link_faces and other in available:
                    available.remove(other)
                    stack.append(other)
        ordered.append(members)
    areas = [0.0] * len(ordered)
    for face in bm.faces:
        areas[component[face.verts[0].index]] += face.calc_area()
    return sorted(zip(areas, ordered), key=lambda item: -item[0])


def prepare_winding(obj, scale):
    """Weld seam splits on the disposable copy, keeping the distance in scene units."""
    for distance in (1e-5, 1e-6, 0):
        bm = bmesh.new()
        try:
            bm.from_mesh(obj.data)
            before = len(bm.verts)
            clean = not any(len(edge.link_faces) > 2 for edge in bm.edges)
            if distance:
                if isinstance(scale, float):
                    bmesh.ops.remove_doubles(bm, verts=list(bm.verts), dist=distance / scale)
                else:
                    basis = scale.to_4x4()
                    bm.transform(basis)
                    bmesh.ops.remove_doubles(bm, verts=list(bm.verts), dist=distance)
                    bm.transform(basis.inverted())
            crowded = [edge for edge in bm.edges if len(edge.link_faces) > 2]
            if distance and crowded and clean:
                # A weld can leave a few edges with three faces. Part only those, not the whole weld.
                bmesh.ops.split_edges(bm, edges=crowded)
            shared = any(len(edge.link_faces) > 2 for edge in bm.edges)
            if distance and shared:
                continue
            bmesh.ops.recalc_face_normals(bm, faces=list(bm.faces))
            details = mesh_details(bm)
            bm.to_mesh(obj.data)
            obj.data.update()
            return shared, before - len(bm.verts), details
        finally:
            bm.free()


def prepared_copy(source):
    mesh = source.data.copy()
    obj = bpy.data.objects.new("QuadriFlow repair", mesh)
    try:
        basis = source.matrix_world.to_3x3()
        matrix = np.asarray(basis, dtype=np.float64)
        metric = matrix.T @ matrix
        if np.allclose(metric, np.identity(3) * metric[0, 0], rtol=1e-6, atol=metric[0, 0] * 1e-7):
            basis = float(math.sqrt(metric[0, 0]))
        shared, welded, details = prepare_winding(obj, basis)
        return obj, shared, welded, details
    except Exception:
        remove_copy(obj)
        raise


def mesh_details(bm):
    groups = pieces(bm)
    extra_area = sum(area for area, _ in groups[1:])
    substantial = len(groups) > 1 and extra_area > sum(area for area, _ in groups) * 0.02
    return len(groups), substantial, boundary_segments(bm)


def boundary_segments(bm):
    return [(tuple(edge.verts[0].co), tuple(edge.verts[1].co)) for edge in bm.edges if edge.is_boundary]


def remove_strays(mesh):
    bm = bmesh.new()
    try:
        bm.from_mesh(mesh)
        groups = pieces(bm)
        if len(groups) > 1:
            bmesh.ops.delete(bm, geom=[v for _, group in groups[1:] for v in group], context="VERTS")
            bm.to_mesh(mesh)
            mesh.update()
        return boundary_segments(bm), len(groups) - 1
    finally:
        bm.free()


def exterior(obj, expand=0.0, contract=0.0):
    """Keep the largest sheet. Widen it temporarily if thin cracks became many tunnels."""
    bm = bmesh.new()
    try:
        bm.from_mesh(obj.data)
        groups = pieces(bm)
        if not groups:
            raise RuntimeError("Blender could not wrap the surface.")
        if len(groups) > 1:
            bmesh.ops.delete(bm, geom=[v for _, group in groups[1:] for v in group], context="VERTS")
        euler = len(bm.verts) - len(bm.edges) + len(bm.faces)
        expanded = bool(expand and euler < -126)
        offset = expand if expanded else -contract
        if offset:
            bm.normal_update()
            for vertex in bm.verts:
                vertex.co += vertex.normal * offset
        bm.to_mesh(obj.data)
        obj.data.update()
        return expanded
    finally:
        bm.free()


def voxel(obj, size):
    mesh = obj.data
    mesh.remesh_voxel_size = size
    mesh.remesh_voxel_adaptivity = 0.35
    mesh.use_remesh_preserve_volume = True
    result = bpy.ops.object.voxel_remesh()
    if "FINISHED" not in result or not len(obj.data.polygons):
        raise RuntimeError("Blender could not wrap the surface.")
    if mesh != obj.data and mesh.users == 0:
        bpy.data.meshes.remove(mesh)


def wrap_copy(obj, cells, fragmented=False):
    """Prepare one closed working mesh that all later attempts can share."""
    co, _, _ = quad_attempt.arrays(obj.data)
    size = float(np.ptp(co, axis=0).max()) / cells
    if obj.data.shape_keys is not None:
        obj.shape_key_clear()
    scene = bpy.context.scene.collection
    scene.objects.link(obj)
    try:
        with bpy.context.temp_override(object=obj, active_object=obj, selected_objects=[obj]):
            if fragmented:
                octree = obj.modifiers.new("Connect fragmented shell", "REMESH")
                octree.mode = "SMOOTH"
                octree.octree_depth = min(10, math.ceil(math.log2(cells)))
                octree.scale = 0.95
                octree.use_remove_disconnected = True
                octree.threshold = 0.7
                bpy.ops.object.modifier_apply(modifier=octree.name)
            voxel(obj, size)
            if exterior(obj, expand=3 * size):
                voxel(obj, size)
                exterior(obj, contract=2 * size)
            shell_faces = len(obj.data.polygons)
            smooth = obj.modifiers.new("Smooth voxel facets", "SMOOTH")
            smooth.factor = 0.5
            smooth.iterations = 2
            bpy.ops.object.modifier_apply(modifier=smooth.name)
            cap = 14_000 if fragmented else WRAP_FACES
            if len(obj.data.polygons) > cap:
                decimate = obj.modifiers.new("Simplify voxel facets", "DECIMATE")
                decimate.ratio = cap / len(obj.data.polygons) / 2
                bpy.ops.object.modifier_apply(modifier=decimate.name)
            if fragmented:
                smooth = obj.modifiers.new("Smooth fragmented shell", "SMOOTH")
                smooth.factor = 0.55
                smooth.iterations = 8
                bpy.ops.object.modifier_apply(modifier=smooth.name)
    finally:
        scene.objects.unlink(obj)
    return shell_faces


def remove_copy(obj):
    mesh = obj.data
    bpy.data.objects.remove(obj, do_unlink=True)
    if mesh.users == 0:
        bpy.data.meshes.remove(mesh)


class SourceSurface:
    def __init__(self, obj):
        from mathutils.bvhtree import BVHTree

        mesh = obj.data
        mesh.calc_loop_triangles()
        self.transform = np.asarray(obj.matrix_world.to_3x3(), dtype=np.float64)
        self.inverse = np.linalg.inv(self.transform)
        co, _, _ = quad_attempt.arrays(mesh)
        self.points = co @ self.transform.T
        indices = np.empty(len(mesh.loop_triangles) * 3, dtype=np.int32)
        mesh.loop_triangles.foreach_get("vertices", indices)
        self.triangles = indices.reshape(-1, 3)
        if not len(self.triangles):
            raise RuntimeError("The mesh has no surface.")
        used = np.unique(indices)
        self.longest = float(np.ptp(self.points[used], axis=0).max())
        self.tree = BVHTree.FromPolygons(self.points.tolist(), self.triangles.tolist(), all_triangles=True)
        self.samples = self.points[used[quality.sample_indices(len(used), quality.VERTEX_SAMPLES)]].tolist()
        threshold = (self.longest * 0.005) ** 2
        # Area is measured in the scene, including nonuniform object scale.
        totals = np.zeros(len(mesh.polygons))
        tri_faces = np.empty(len(self.triangles), dtype=np.int32)
        mesh.loop_triangles.foreach_get("polygon_index", tri_faces)
        self.tri_faces = tri_faces
        for start in range(0, len(self.triangles), 100_000):
            points = self.points[self.triangles[start : start + 100_000]]
            area = np.linalg.norm(np.cross(points[:, 1] - points[:, 0], points[:, 2] - points[:, 0]), axis=1) / 2
            np.add.at(totals, tri_faces[start : start + len(points)], area)
        self.area = float(totals.sum())
        large = np.flatnonzero(totals >= threshold)
        for index in large[quality.sample_indices(len(large), quality.FACE_SAMPLES)]:
            centre = self.points[list(mesh.polygons[int(index)].vertices)].mean(axis=0)
            self.samples.append(self.tree.find_nearest(centre)[0][:])

    def press(self, co):
        world = co @ self.transform.T
        if not np.all(np.isfinite(world)):
            raise ValueError("The rebuilt surface had invalid vertex positions.")
        hit = []
        for point in world.tolist():
            nearest = self.tree.find_nearest(point)[0]
            if nearest is None:
                raise ValueError("The rebuilt surface had invalid vertex positions.")
            hit.append(nearest[:])
        world = np.asarray(hit)
        return world @ self.inverse.T, world


def source_boundary(segments, surface, symmetric=False):
    if not segments:
        return None
    if symmetric:
        # Both sides of a mirrored result follow the right side's border, so its mirror image counts too.
        segments = [*segments, *(((-a[0], a[1], a[2]), (-b[0], b[1], b[2])) for a, b in segments)]
    from mathutils.kdtree import KDTree

    positions = np.asarray(segments) @ surface.transform.T
    length = np.linalg.norm(positions[:, 1] - positions[:, 0], axis=1)
    steps = np.maximum(1, np.ceil(length / (surface.longest * 0.002))).astype(int)
    tree = KDTree(int(steps.sum() + len(steps)))
    index = 0
    for (start, end), count in zip(positions, steps):
        for point in np.linspace(start, end, count + 1):
            tree.insert(point, index)
            index += 1
    tree.balance()
    return tree


def mirrored_rim(segments, surface, world, starts, corners):
    """How far a mirrored result's rim sits from the source's own border, in typical edge lengths."""
    own, both = source_boundary(segments, surface), source_boundary(segments, surface, True)
    if own is None:
        return 0
    edges, uses, _ = quality.edges_of(starts, corners)
    typical = float(np.median(quality.edge_lengths(world, edges)))
    reach = quality.boundary_reach(surface, typical)
    rim = world[np.unique(edges[uses == 1])].tolist()
    # Small openings left away from the border are not part of the outline.
    gaps = [own.find(point)[2] for point in rim if both.find(point)[2] <= reach]
    return round(max(gaps) / typical, 2) if gaps and typical else 0


def mirror_shape(raw, world, surface):
    """Give each left vertex the mirror image of its twin's place, so both sides have one shape.

    The halves leave the attempt as exact mirror images, so twins are found there. Pressing each
    side onto a lopsided source would otherwise shape them differently.
    """
    from mathutils.kdtree import KDTree

    before = raw @ surface.inverse.T
    after = world @ surface.inverse.T
    reach = surface.longest * 1e-6
    right = np.flatnonzero(before[:, 0] > reach)
    tree = KDTree(len(right))
    for index in right:
        tree.insert(before[index], int(index))
    tree.balance()
    for index in np.flatnonzero(before[:, 0] < -reach):
        x, y, z = before[index]
        _, twin, gap = tree.find((-x, y, z))
        if twin is not None and gap <= reach:
            after[index] = after[twin] * (-1, 1, 1)
    after[np.abs(before[:, 0]) <= reach, 0] = 0
    return after @ surface.transform.T


def run_attempt(source, destination, count, op, timeout, seed=0):
    command = [
        bpy.app.binary_path, "--background", "--factory-startup", "--disable-autoexec",
        "--python-exit-code", "1", "--python", str(Path(quad_attempt.__file__)), "--",
        str(source), str(destination), str(count), str(int(op["sharp"])),
        str(int(op["symmetric"])), str(os.getpid()), str(seed),
    ]
    process = subprocess.run(command, capture_output=True, text=True, timeout=timeout, check=False)
    if process.returncode or not destination.exists():
        lines = [line.split(": ", 1)[-1] for line in (process.stdout + process.stderr).splitlines() if line.startswith(("Warning: ", "Error: ", "RuntimeError: ")) and not line.startswith("Error: script failed")]
        return None, lines[-1] if lines else None
    with np.load(destination, allow_pickle=False) as arrays:
        return (arrays["co"], arrays["starts"], arrays["corners"]), None


def save_attempt_input(mesh, path, follow_sharp):
    co, starts, corners = quad_attempt.arrays(mesh)
    following = np.roll(corners, -1)
    following[starts[1:] - 1] = corners[starts[:-1]]
    side = np.abs(co[corners] - co[following]).max(axis=1)
    # Keep Blender's input scale unless its absolute edge cutoff would refuse the mesh.
    scale = 1000.0 / float(np.ptp(co, axis=0).max()) if side.min() <= 1e-4 else 1.0
    sharp = np.empty((0, 2), dtype=np.int32)
    marks = mesh.attributes.get("sharp_edge") if follow_sharp else None
    if marks is not None:
        flags = np.empty(len(mesh.edges), dtype=bool)
        marks.data.foreach_get("value", flags)
        if np.any(flags):
            edges = np.empty(len(mesh.edges) * 2, dtype=np.int32)
            mesh.edges.foreach_get("vertices", edges)
            sharp = np.sort(edges.reshape(-1, 2)[flags], axis=1)
    np.savez(path, co=co, starts=starts, corners=corners, sharp=sharp, scale=scale)


def wrap_miss(mesh, surface):
    from mathutils.bvhtree import BVHTree

    co, start, corner = quad_attempt.arrays(mesh)
    world = co @ surface.transform.T
    faces = [corner[a:b].tolist() for a, b in zip(start, start[1:])]
    tree = BVHTree.FromPolygons(world.tolist(), faces)
    forward = max(tree.find_nearest(point)[3] for point in surface.samples)
    reverse = max(surface.tree.find_nearest(point)[3] for point in world.tolist())
    return max(forward, reverse)


def prepare_wrap(copy, surface, op, piece_count, deadline):
    cells = wrap_resolution(op)
    pristine = copy.data.copy()
    refined = None
    try:
        started = time.monotonic()
        shell_faces = wrap_copy(copy, cells, piece_count >= 128)
        miss = wrap_miss(copy.data, surface)
        # A dense sheet grows roughly with the square of grid detail. Account for the
        # temporary shell and preserve at least half the remaining time for QuadriFlow.
        affordable = min(1_500_000 / shell_faces, (deadline - time.monotonic()) / max(2, 2 * (time.monotonic() - started)))
        fine = min(MAX_REMESH_CELLS, int(cells * math.sqrt(max(1, affordable))))
        if miss > op["tolerance"] * surface.longest / 3 and fine >= 1.25 * cells:
            refined = bpy.data.objects.new("Finer QuadriFlow repair", pristine)
            try:
                wrap_copy(refined, fine, piece_count >= 128)
                candidate = wrap_miss(refined.data, surface)
                if candidate <= miss:
                    previous = copy.data
                    copy.data = refined.data
                    if previous.users == 0:
                        bpy.data.meshes.remove(previous)
                    cells, miss = fine, candidate
            except (RuntimeError, ValueError):
                pass
        return {"cells": cells, "miss": miss, "seconds": round(time.monotonic() - started, 3)}
    finally:
        if refined is not None:
            # If we took this mesh, the working copy still uses it.
            remove_copy(refined)
        elif pristine.users == 0:
            bpy.data.meshes.remove(pristine)


def try_candidate(source, destination, count, op, seed, remaining, context, record):
    surface, boundary, wrapped, before = context
    destination.unlink(missing_ok=True)
    result, reason = run_attempt(source, destination, count, op, remaining, seed)
    if result is None:
        return None, reason or "Blender could not make a quad mesh."

    co, starts, corners = result
    face_count = len(starts) - 1
    if op["mode"] == "shape" and face_count > before:
        return None, "Blender made more faces than the source."

    raw = co @ surface.transform.T
    if not np.all(np.isfinite(raw)):
        return None, "The rebuilt surface had invalid vertex positions."
    starts, corners, raw = quality.dissolve_collapsed_edges(starts, corners, raw)
    face_count = len(starts) - 1
    places, world = surface.press(raw @ surface.inverse.T)
    if op["symmetric"]:
        world = mirror_shape(raw, world, surface)
        places = world @ surface.inverse.T
    starts, corners, raw, world, closed_openings, added_triangles = quad_openings.fill_openings(
        starts, corners, raw, world, surface, boundary,
    )
    record.update(closedOpenings=closed_openings, addedTriangles=added_triangles)
    if closed_openings:
        places = world @ surface.inverse.T
    if op["mode"] == "shape" and len(starts) - 1 > before:
        return None, "The repaired mesh had more faces than the source."
    reason, edges, left = quality.validate(starts, corners, raw, world, surface, boundary)
    if reason and edges is not None:
        # A mirrored rim can only follow one side's border, so the other side may need to move its rim to unfold.
        outline = None if op["symmetric"] else boundary
        world = quality.repair_projection(starts, corners, raw, world, edges, surface, outline)
        if op["symmetric"]:
            world = mirror_shape(raw, world, surface)
        places = world @ surface.inverse.T
        reason, edges, left = quality.validate(starts, corners, raw, world, surface, boundary)
        if not reason and closed_openings:
            faces = [corners[a:b] for a, b in zip(starts[face_count:], starts[face_count + 1:])]
            width = float(np.median(quality.edge_lengths(world, edges)))
            if quad_openings.support(faces, raw, world, surface, width) is None:
                reason = "A repaired opening bridged a gap in the source."
    if reason:
        return None, reason

    miss, misses, result_tree = quality.measure(surface, raw, world, starts, corners, edges, face_count)
    mirrored = 0
    if op["symmetric"]:
        # The left copies the right, so only the right says how well the quads fit the source.
        # What the whole mesh misses is how lopsided the source is.
        mirrored, miss = miss, float(misses[places[:, 0] >= 0].max(initial=0))
    record.update(quads=int(np.count_nonzero(np.diff(starts) == 4)), miss=miss, openingsLeft=left)
    return (miss, misses, places, world, starts, corners, result_tree, closed_openings, added_triangles, mirrored, left), None


def try_targets(source, destination, op, deadline, progress, attempts, counts, context, fallback_reserve=0):
    best, best_sharp, reason, end = None, False, None, "face_cap"
    pending = deque(counts)
    seeds = {False: 0, True: 0}
    sharp = op["sharp"] and not any(record["sharp"] and "reason" in record for record in attempts)
    recent = {}
    while pending:
        count = pending.popleft()
        remaining = deadline - time.monotonic() - (fallback_reserve if best is None else 0)
        # Estimate a full attempt, including validation. Leave a little time to commit the winner.
        expected = 6 + count * 0.0013
        if sharp in recent:
            previous_count, elapsed = recent[sharp]
            expected = max(expected, elapsed * count / previous_count * 1.10)
        if remaining < 1 or (best is not None and remaining < expected + 3):
            end = "time"
            break
        limit = min(remaining, SHARP_SECONDS, max(10, expected)) if sharp else remaining
        progress(count)
        started = time.monotonic()
        record = {"faces": count, "wrapped": context[2], "sharp": sharp}
        finished = True
        try:
            seed = seeds[sharp] if op["mode"] == "faces" else 0
            seeds[sharp] += 1
            candidate, reason = try_candidate(source, destination, count, {**op, "sharp": sharp}, seed, limit, context, record)
            if candidate is not None and (best is None or (candidate[0], candidate[-1]) < (best[0], best[-1])):
                best, best_sharp = candidate, sharp
        except subprocess.TimeoutExpired:
            reason = "Blender took too long."
            finished = False
        except (OSError, RuntimeError, ValueError) as error:
            reason = str(error) or "Blender could not make a quad mesh."
        finally:
            elapsed = time.monotonic() - started
            attempts.append({**record, "seconds": round(elapsed, 3),
                             **({"reason": reason} if reason else {})})
        if finished:
            recent[sharp] = count, elapsed
        if best is not None and (op["mode"] == "faces" or best[0] <= op["tolerance"] * context[0].longest):
            end = "fit"
            break
        if reason and sharp:
            sharp = False
            pending.appendleft(count)
        elif not finished:
            end = "time"
            break
    return best, best_sharp, reason, end


TEMP_PREFIX = "nodelizer-quads-"


def sweep_stale_folders(older_than=3600):
    """Remove folders a killed worker left behind. They hold a copy of a mesh."""
    limit = wall_clock() - older_than
    for folder in Path(tempfile.gettempdir()).glob(TEMP_PREFIX + "*"):
        try:
            if folder.is_dir() and folder.stat().st_mtime < limit:
                shutil.rmtree(folder, ignore_errors=True)
        except OSError:
            pass


def solve(obj, op, progress):
    deadline = time.monotonic() + TOTAL_SECONDS
    surface = SourceSurface(obj)
    if not surface.longest or not surface.tree:
        raise RuntimeError("The mesh has no surface.")
    before = len(obj.data.polygons)
    copy, shared, welded, (piece_count, substantial, segments) = prepared_copy(obj)
    best, best_sharp, reason, end, attempts, wrap, cause = None, False, None, None, [], None, None
    dropped = 0
    border = segments
    sweep_stale_folders()
    try:
        with tempfile.TemporaryDirectory(prefix=TEMP_PREFIX) as folder:
            source = Path(folder) / "source.npz"
            destination = Path(folder) / "result.npz"
            counts = list(targets(before, op, surface))
            if not shared:
                boundary = source_boundary(segments, surface, op["symmetric"])
                save_attempt_input(copy.data, source, op["sharp"])
                context = surface, boundary, False, before
                best, best_sharp, reason, end = try_targets(source, destination, op, deadline, progress, attempts, counts, context, 40)
                if best is None and piece_count > 1 and not substantial and deadline - time.monotonic() > 40:
                    # Only try pruning stray pieces after the whole welded surface has failed.
                    spare = bpy.data.objects.new("QuadriFlow without stray pieces", copy.data.copy())
                    try:
                        kept_border, pruned = remove_strays(spare.data)
                        save_attempt_input(spare.data, source, op["sharp"])
                        context = surface, source_boundary(kept_border, surface, op["symmetric"]), False, before
                        pruned_counts = counts if op["mode"] == "shape" else counts[:1]
                        best, best_sharp, reason, end = try_targets(source, destination, op, deadline, progress, attempts, pruned_counts, context, 30)
                        if best is not None:
                            dropped, border = pruned, kept_border
                    finally:
                        remove_copy(spare)
            if best is None and deadline - time.monotonic() > 1:
                cause = "pieces" if substantial else "edges" if shared else "result"
                wrap = prepare_wrap(copy, surface, op, piece_count, deadline)
                save_attempt_input(copy.data, source, op["sharp"])
                border = None
                best, best_sharp, why, end = try_targets(
                    source, destination, op, deadline, progress, attempts, counts, (surface, None, True, before),
                )
                reason = why or reason
    finally:
        remove_copy(copy)
    if best is None:
        raise RuntimeError(reason or "Blender took too long.")
    return surface, best, piece_count, attempts, wrap, cause, welded, dropped, best_sharp, end, border


def wrap_resolution(op):
    # Leave room in the tolerance for both the wrap and the retopology.
    return min(MAX_REMESH_CELLS, max(72, math.ceil(3.5 / op["tolerance"])))


def _weights(source, triangle, point, surface):
    a, b, c = surface.points[triangle]
    u, v, d = b - a, c - a, np.asarray(point) - a
    uu, uv, vv = np.dot(u, u), np.dot(u, v), np.dot(v, v)
    divisor = uu * vv - uv * uv
    s = (vv * np.dot(u, d) - uv * np.dot(v, d)) / divisor if divisor > 0 else 0
    t = (uu * np.dot(v, d) - uv * np.dot(u, d)) / divisor if divisor > 0 else 0
    parts = np.maximum((1 - s - t, s, t), 0)
    weights = {}
    for vertex, part in zip(triangle, parts / parts.sum()):
        for group in source.vertices[int(vertex)].groups:
            weights[group.group] = weights.get(group.group, 0) + part * group.weight
    return weights


def transfer(source, obj, surface, world):
    for slot in source.material_slots:
        obj.data.materials.append(slot.material)
    if len(obj.data.materials):
        for face in obj.data.polygons:
            centre = world[list(face.vertices)].mean(axis=0).tolist()
            tri = surface.tree.find_nearest(centre)[2]
            face.material_index = source.data.polygons[int(surface.tri_faces[tri])].material_index
    if source.vertex_groups:
        groups = [obj.vertex_groups.new(name=group.name) for group in source.vertex_groups]
        for index, point in enumerate(world.tolist()):
            hit, _, tri, _ = surface.tree.find_nearest(point)
            for group, value in _weights(source.data, surface.triangles[tri], hit, surface).items():
                if value > 0:
                    groups[group].add((index,), min(1, value), "REPLACE")
        for before, after in zip(source.vertex_groups, groups):
            after.lock_weight = before.lock_weight


def apply(op, source, progress):
    error = f"{source.name} could not be rebuilt as quads."
    try:
        surface, best, piece_count, attempts, wrap, cause, welded, dropped, best_sharp, end, border = solve(source, op, progress)
    except (RuntimeError, ValueError, OSError, np.linalg.LinAlgError) as cause:
        raise RequestError(f"{error} {cause}".strip(), "rebuild_failed") from cause
    miss, misses, places, world, starts, corners, result_tree, closed_openings, added_triangles, mirrored, left = best
    lost = quality.measure_lost(surface, result_tree)
    moved = mirrored_rim(border, surface, world, starts, corners) if op["symmetric"] else 0
    old = replaced(op["object"])
    names = {obj.name for obj in scene_data.scene_objects()}
    label = f"{source.name} quads"
    if old is not None:
        label = old.name
    else:
        name = label
        n = 2
        while name in names:
            name = f"{label} {n}"
            n += 1
        label = name
    mesh = bpy.data.meshes.new(label)
    made = source.copy()
    try:
        made.data = mesh
        made.vertex_groups.clear()
        made.animation_data_clear()
        made.constraints.clear()
        for modifier in list(made.modifiers):
            if modifier.type != "ARMATURE":
                made.modifiers.remove(modifier)
        quad_attempt.from_arrays(mesh, places.astype(np.float32), starts, corners)
        transfer(source, made, surface, world)
        shading.apply(mesh, {"smooth": True, "angle": 30})
        mesh.attributes.new(MISS_ATTR, "FLOAT", "POINT").data.foreach_set("value", misses)
        mesh.update()
        new_id = uuid.uuid4().hex[:12]
        made[scene_data.ID_PROP] = new_id
        if EDITED_PROP in made:
            del made[EDITED_PROP]
        report = {
            "source": op["object"],
            "sourceName": source.name,
            "mode": op["mode"],
            "tolerance": op["tolerance"],
            "faces": len(source.data.polygons),
            "quads": int(np.count_nonzero(np.diff(starts) == 4)),
            "fraction": miss / surface.longest,
            "distance": miss,
            "met": miss <= op["tolerance"] * surface.longest,
            "wrapped": bool(cause),
            "lost": lost,
            "closedOpenings": closed_openings,
            "openingsLeft": left,
            "addedTriangles": added_triangles,
            **({"sharpFallback": True} if op["sharp"] and not best_sharp else {}),
            **({"mirroredRim": moved} if moved else {}),
            **({"mirrorMiss": mirrored / surface.longest} if op["symmetric"] else {}),
            **({"searchEnd": end} if op["mode"] == "shape" else {}),
            **({"budgetSeconds": TOTAL_SECONDS} if op["mode"] == "shape" and end == "time" else {}),
            **({"welded": welded} if welded else {}),
            **({"discardedPieces": dropped} if dropped else {}),
            **({"wrapCause": cause} if cause else {}),
            **({"pieces": piece_count} if cause == "pieces" else {}),
        }
        made[REPORT_PROP] = json.dumps(report)
    except Exception:
        remove_copy(made)
        raise
    for collection in source.users_collection:
        collection.objects.link(made)
    made.matrix_world = source.matrix_world.copy()
    removed = [old[scene_data.ID_PROP]] if old else []
    if old is not None:
        # Its slots in every clip go with it, unless another object still plays them.
        slots = clips.leaving([old])
        remove_copy(old)
        clips.drop_unowned(slots)
    made.name = label
    scene_data.set_visible(source, False)
    scene_data.set_visible(made, True)
    for obj in scene_data.scene_objects():
        obj.select_set(obj == made)
    bpy.context.view_layer.objects.active = made
    counts = {"vertices": len(mesh.vertices), "edges": len(mesh.edges), "faces": len(mesh.polygons)}
    return {
        "object": op["object"], "counts": counts, "added": counts,
        "created": [{"id": new_id, "name": made.name, "counts": counts}],
        "removed": removed, "rebuild": {**report, "attempts": attempts, **({"wrap": wrap} if wrap else {})},
    }, [mesh.name_full]
