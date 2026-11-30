# SPDX-License-Identifier: GPL-3.0-or-later
"""Runs one QuadriFlow attempt in a disposable Blender process."""

import math
import os
import sys
import threading
import time

import bpy
import numpy as np


def arrays(mesh):
    co = np.empty(len(mesh.vertices) * 3, dtype=np.float32)
    starts = np.empty(len(mesh.polygons) + 1, dtype=np.int32)
    corners = np.empty(len(mesh.loops), dtype=np.int32)
    mesh.vertices.foreach_get("co", co)
    mesh.polygons.foreach_get("loop_start", starts[:-1])
    starts[-1] = len(corners)
    mesh.loops.foreach_get("vertex_index", corners)
    return co.reshape(-1, 3), starts, corners


def from_arrays(mesh, co, starts, corners):
    mesh.vertices.add(len(co))
    mesh.loops.add(len(corners))
    mesh.polygons.add(len(starts) - 1)
    mesh.vertices.foreach_set("co", co.ravel())
    mesh.loops.foreach_set("vertex_index", corners)
    mesh.polygons.foreach_set("loop_start", starts[:-1])
    mesh.update(calc_edges=True)


def median_edge(bm):
    lengths = sorted(edge.calc_length() for edge in bm.edges)
    return lengths[len(lengths) // 2] if lengths else 0.0


def keep_half(mesh):
    """Cut the mesh on the mirror plane and keep the right side. Returns the border, marking the cut."""
    import bmesh

    bm = bmesh.new()
    try:
        bm.from_mesh(mesh)
        # Points within this distance count as on the plane, so the cut never leaves tiny edges.
        reach = 0.01 * median_edge(bm)
        bmesh.ops.bisect_plane(
            bm, geom=bm.verts[:] + bm.edges[:] + bm.faces[:], dist=reach,
            plane_co=(0, 0, 0), plane_no=(1, 0, 0), clear_inner=True,
        )
        for vertex in bm.verts:
            if abs(vertex.co.x) <= reach:
                vertex.co.x = 0
        border = [(edge.verts[0].co[:], edge.verts[1].co[:]) for edge in bm.edges if edge.is_boundary]
        cut = [a[0] == 0 and b[0] == 0 for a, b in border]
        bm.to_mesh(mesh)
        return np.asarray(border, dtype=np.float64).reshape(-1, 2, 3), np.asarray(cut, dtype=bool)
    finally:
        bm.free()


def mirror_half(mesh, border, cut):
    """Put the rebuilt rim that follows the cut on the plane, then mirror and weld it to its twin."""
    import bmesh
    from mathutils import Matrix
    from mathutils.kdtree import KDTree

    bm = bmesh.new()
    try:
        bm.from_mesh(mesh)
        typical = median_edge(bm)
        if not typical:
            return
        trees = []
        for part in (border[cut], border[~cut]):
            points = [start + (end - start) * share for start, end in part
                      for share in np.linspace(0, 1, max(2, math.ceil(np.linalg.norm(end - start) / (0.2 * typical)) + 1))]
            tree = KDTree(len(points))
            for index, point in enumerate(points):
                tree.insert(point, index)
            tree.balance()
            trees.append(tree if points else None)

        def distance(tree, point):
            return tree.find(point)[2] if tree is not None else math.inf

        # QuadriFlow can open new holes nearby. Only a rim lying along the cut belongs to the seam,
        # including the corner where the cut meets a border of the source.
        seam = set()
        for vertex in bm.verts:
            if vertex.is_boundary:
                along = distance(trees[0], vertex.co)
                if along <= 2 * typical and along <= distance(trees[1], vertex.co) + 0.25 * typical:
                    seam.add(vertex)
        # A face with every corner on the seam would lie flat on the plane and meet its own twin.
        flat = [face for face in bm.faces if all(vertex in seam for vertex in face.verts)]
        bmesh.ops.delete(bm, geom=flat, context="FACES")
        seam = {vertex for vertex in bm.verts if vertex in seam}
        while True:
            # A lone vertex is where the source border nearly touches the plane, and welding it would pinch
            # the rim. An inner edge between two seam vertices would gain a third and fourth face.
            dropped = {vertex for vertex in seam if not any(edge.is_boundary and edge.other_vert(vertex) in seam for edge in vertex.link_edges)}
            dropped.update(max(edge.verts, key=lambda vertex: abs(vertex.co.x)) for edge in bm.edges
                           if not edge.is_boundary and all(vertex in seam for vertex in edge.verts))
            if not dropped:
                break
            seam -= dropped
        for vertex in seam:
            vertex.co.x = 0
        made = bmesh.ops.duplicate(bm, geom=bm.verts[:] + bm.edges[:] + bm.faces[:])
        twins = made["vert_map"]
        bmesh.ops.transform(bm, matrix=Matrix.Scale(-1, 4, (1, 0, 0)), verts=[item for item in made["geom"] if isinstance(item, bmesh.types.BMVert)])
        # A reflection keeps the corner order, so the copy would face inward.
        bmesh.ops.reverse_faces(bm, faces=[item for item in made["geom"] if isinstance(item, bmesh.types.BMFace)])
        bmesh.ops.weld_verts(bm, targetmap={twins[vertex]: vertex for vertex in seam})
        bm.to_mesh(mesh)
    finally:
        bm.free()


def main():
    source, destination, target, sharp, symmetric, parent, seed = sys.argv[sys.argv.index("--") + 1 :]
    expected = int(parent)

    def watch_parent():
        while os.getppid() == expected:
            time.sleep(1)
        os._exit(1)

    threading.Thread(target=watch_parent, daemon=True).start()
    mesh = bpy.data.meshes.new("QuadriFlow input")
    with np.load(source, allow_pickle=False) as data:
        co = data["co"]
        starts, corners = data["starts"], data["corners"]
        scale = float(data["scale"])
        from_arrays(mesh, co if scale == 1.0 else co * scale, starts, corners)
        if sharp == "1":
            marked = data["sharp"]
            if len(marked):
                edges = np.empty(len(mesh.edges) * 2, dtype=np.int32)
                mesh.edges.foreach_get("vertices", edges)
                pairs = np.sort(edges.reshape(-1, 2), axis=1).astype(np.int64)
                keys = (pairs[:, 0] << 32) | pairs[:, 1]
                wanted = (marked[:, 0].astype(np.int64) << 32) | marked[:, 1]
                flags = mesh.attributes.new("sharp_edge", "BOOLEAN", "EDGE")
                flags.data.foreach_set("value", np.isin(keys, wanted))
    obj = bpy.data.objects.new("QuadriFlow input", mesh)
    bpy.context.collection.objects.link(obj)
    bpy.context.view_layer.objects.active = obj
    obj.select_set(True)
    faces = int(target)
    if symmetric == "1":
        # Blender's own symmetry leaves a ragged, open seam. Rebuild one half and mirror it here.
        border, cut = keep_half(mesh)
        co, starts, corners = arrays(mesh)
        following = np.roll(corners, -1)
        following[starts[1:] - 1] = corners[starts[:-1]]
        if len(corners) and np.abs(co[corners] - co[following]).max(axis=1).min() <= 1e-4:
            # The cut can leave edges below Blender's absolute cutoff, as in save_attempt_input.
            grow = 1000.0 / float(np.ptp(co, axis=0).max())
            mesh.vertices.foreach_set("co", (co * grow).ravel())
            mesh.update()
            border, scale = border * grow, scale * grow
        faces = max(1, math.ceil(faces / 2))
    result = bpy.ops.object.quadriflow_remesh(
        use_mesh_symmetry=False,
        use_preserve_sharp=sharp == "1",
        use_preserve_boundary=True,
        target_faces=faces,
        seed=int(seed),
    )
    if "FINISHED" in result and symmetric == "1" and len(obj.data.polygons):
        mirror_half(obj.data, border, cut)
    if "FINISHED" in result and len(obj.data.polygons):
        co, starts, corners = arrays(obj.data)
        np.savez(destination, co=co / scale, starts=starts, corners=corners)


if __name__ == "__main__":
    main()
