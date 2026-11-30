# SPDX-License-Identifier: GPL-3.0-or-later
"""Runs one QuadriFlow attempt in a disposable Blender process."""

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


def close_seam(mesh):
    """Blender mirrors the rebuilt half without joining it, so join the two rims on the mirror plane."""
    import bmesh

    bm = bmesh.new()
    try:
        bm.from_mesh(mesh)
        lengths = sorted(edge.calc_length() for edge in bm.edges)
        if not lengths:
            return
        reach = 0.1 * lengths[len(lengths) // 2]
        seam = [v for v in bm.verts if v.is_boundary and abs(v.co.x) <= reach]
        for vertex in seam:
            vertex.co.x = 0
        bmesh.ops.remove_doubles(bm, verts=seam, dist=reach * 1e-3)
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
    mesh.use_mirror_x = symmetric == "1"
    result = bpy.ops.object.quadriflow_remesh(
        use_mesh_symmetry=mesh.use_mirror_x,
        use_preserve_sharp=sharp == "1",
        use_preserve_boundary=True,
        target_faces=int(target),
        seed=int(seed),
    )
    if "FINISHED" in result and mesh.use_mirror_x:
        close_seam(obj.data)
    if "FINISHED" in result and len(obj.data.polygons):
        co, starts, corners = arrays(obj.data)
        np.savez(destination, co=co / scale, starts=starts, corners=corners)


if __name__ == "__main__":
    main()
