# SPDX-License-Identifier: GPL-3.0-or-later
"""Rebuild protocol checks, and surface and replacement checks when run in Blender."""

import os
import sys
import unittest

try:
    import bpy
except ImportError:
    bpy = None
WITH_BLENDER = hasattr(bpy, "data")
if WITH_BLENDER:
    import bmesh
    import numpy  # noqa: F401

sys.path.insert(0, os.path.dirname(__file__))
import blender_stubs  # noqa: F401

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from addon import worker_protocol as wp


class RebuildProtocolTests(unittest.TestCase):
    def test_modes_and_exclusive_count(self):
        common = dict(op="rebuild_quads", object="aaaaaaaaaaaa", tolerance=0.01, sharp=True, symmetric=False)
        self.assertEqual(wp._check_objects(dict(common, mode="faces", faces=20000))["faces"], 20000)
        self.assertEqual(wp._check_objects(dict(common, mode="shape"))["mode"], "shape")
        for bad in (dict(mode="faces"), dict(mode="faces", faces=0), dict(mode="shape", faces=10), dict(mode="shape", tolerance=0.1)):
            with self.assertRaises(wp.RequestError):
                wp._check_objects({**common, **bad})


@unittest.skipUnless(WITH_BLENDER, "requires Blender")
class RebuildTests(unittest.TestCase):
    def setUp(self):
        bpy.ops.wm.read_factory_settings(use_empty=True)

    def sphere(self, kind):
        from addon import scene_data
        data = bpy.data.meshes.new("Source")
        bm = bmesh.new()
        bmesh.ops.create_icosphere(bm, subdivisions=3, radius=1)
        if kind == "hole":
            bmesh.ops.delete(bm, geom=[f for f in bm.faces if f.calc_center_median().z < -0.6], context="FACES")
        if kind == "normals":
            bm.faces.ensure_lookup_table()
            bm.faces[14].normal_flip()
        if kind == "fin":
            edge = next(iter(bm.edges))
            a, b = edge.verts
            bm.faces.new((a, b, bm.verts.new((a.co + b.co) * 0.4)))
        bm.to_mesh(data)
        bm.free()
        obj = bpy.data.objects.new("Body", data)
        bpy.context.scene.collection.objects.link(obj)
        scene_data.ensure_ids()
        return obj

    def rebuild(self, obj, mode="faces", tolerance=0.01):
        from addon import edits, scene_data
        op = dict(op="rebuild_quads", object=obj[scene_data.ID_PROP], mode=mode, tolerance=tolerance, sharp=True, symmetric=False)
        if mode == "faces":
            op["faces"] = 160
        tries = []
        _, _, reports = edits.apply([op], tries.append)
        return reports[0], tries

    def test_unevenly_scaled_object_rebuilds(self):
        from addon import scene_data
        for scale in ((1, 3, 0.2), (-2, 1, 0.5)):
            with self.subTest(scale=scale):
                bpy.ops.wm.read_factory_settings(use_empty=True)
                obj = self.sphere("closed")
                obj.scale = scale
                bpy.context.view_layer.update()
                report, _ = self.rebuild(obj, tolerance=0.05)
                made = scene_data.by_id()[report["created"][0]["id"]]
                self.assertGreater(report["rebuild"]["quads"], 0)
                for row, expected in zip(made.matrix_world, obj.matrix_world):
                    for value, wanted in zip(row, expected):
                        self.assertAlmostEqual(value, wanted, places=5)

    def test_mesh_shapes_and_repairs(self):
        from addon import scene_data
        for kind in ("closed", "split", "hole", "fin", "normals"):
            with self.subTest(kind=kind):
                bpy.ops.wm.read_factory_settings(use_empty=True)
                obj = self.sphere(kind)
                if kind == "split":
                    # An import with every shared vertex duplicated still represents one sheet.
                    original = obj.data
                    vertices = [original.vertices[i].co[:] for face in original.polygons for i in face.vertices]
                    faces = [tuple(range(i, i + 3)) for i in range(0, len(vertices), 3)]
                    mesh = bpy.data.meshes.new("Split sphere")
                    mesh.from_pydata(vertices, [], faces)
                    obj.data = mesh
                polygon_count = len(obj.data.polygons)
                digest = scene_data.mesh_file(obj)[0]
                report, tries = self.rebuild(obj, tolerance=0.05 if kind == "fin" else 0.01)
                made = scene_data.by_id()[report["created"][0]["id"]]
                self.assertEqual(scene_data.mesh_file(obj)[0], digest)
                self.assertTrue(obj.hide_get())
                self.assertEqual(len(bpy.context.scene.objects), 2)
                self.assertEqual(report["rebuild"]["faces"], polygon_count)
                self.assertGreater(report["rebuild"]["quads"], 0)
                self.assertEqual(report["rebuild"]["wrapped"], kind == "fin")
                if kind == "split":
                    self.assertGreater(report["rebuild"]["welded"], 0)
                    self.assertNotIn("wrapCause", report["rebuild"])
                    self.assertNotIn("pieces", report["rebuild"])
                self.assertTrue(tries and all(target == 160 for target in tries))
                if kind == "hole":
                    bm = bmesh.new()
                    bm.from_mesh(made.data)
                    self.assertTrue(any(edge.is_boundary for edge in bm.edges))
                    bm.free()

    def test_materials_weights_replacement_and_edited_result(self):
        from addon import edits, scene_data
        obj = self.sphere("closed")
        data = obj.data
        data.materials.append(bpy.data.materials.new("North"))
        data.materials.append(bpy.data.materials.new("South"))
        for p in data.polygons:
            p.material_index = int(p.center.z < 0)
        group = obj.vertex_groups.new(name="Mask")
        group.add(list(range(len(data.vertices))), 0.6, "REPLACE")
        data.uv_layers.new(name="source UV")
        obj.shape_key_add(name="Basis")
        obj.shape_key_add(name="Wide")
        rig = bpy.data.objects.new("Rig", bpy.data.armatures.new("Rig"))
        bpy.context.scene.collection.objects.link(rig)
        obj.parent = rig
        obj.modifiers.new("Skin", "ARMATURE").object = rig
        scene_data.ensure_ids()
        report, _ = self.rebuild(obj)
        first = report["created"][0]["id"]
        made = scene_data.by_id()[first]
        self.assertEqual([slot.material.name for slot in made.material_slots], ["North", "South"])
        self.assertEqual({p.material_index for p in made.data.polygons}, {0, 1})
        self.assertTrue(all(abs(made.vertex_groups[0].weight(v.index) - 0.6) < 1e-5 for v in made.data.vertices))
        self.assertEqual(made.parent, rig)
        self.assertEqual(made.modifiers["Skin"].object, rig)
        self.assertFalse(made.data.uv_layers)
        self.assertIsNone(made.data.shape_keys)
        report, _ = self.rebuild(obj)
        self.assertEqual(report["removed"], [first])
        self.assertEqual(report["created"][0]["name"], "Body quads")
        current = report["created"][0]["id"]
        edits.apply([dict(op="set_shading", object=current, smooth=False)])
        report, _ = self.rebuild(obj)
        self.assertFalse(report["removed"])
        self.assertIn(current, scene_data.by_id())
        self.assertEqual(report["created"][0]["name"], "Body quads 2")

    def test_overlapping_pieces_form_one_closed_quad_mesh(self):
        from unittest.mock import patch
        from addon import rebuild_quads as rebuild, scene_data

        obj = self.sphere("closed")
        bm = bmesh.new()
        try:
            for index in range(12):
                sphere = bmesh.ops.create_icosphere(bm, subdivisions=3, radius=1)
                bmesh.ops.translate(bm, verts=sphere["verts"], vec=((index - 6) * 0.025, 0, 0))
            bm.to_mesh(obj.data)
        finally:
            bm.free()
        trial = rebuild.try_candidate
        def reject_direct(*args):
            return trial(*args) if args[-2][2] else (None, "Unusable direct mesh.")
        with patch.object(rebuild, "try_candidate", side_effect=reject_direct):
            report, _ = self.rebuild(obj, tolerance=0.05)
        self.assertEqual(report["rebuild"]["wrapCause"], "pieces")
        self.assertEqual(report["rebuild"]["pieces"], 12)
        made = scene_data.by_id()[report["created"][0]["id"]]
        bm = bmesh.new()
        try:
            bm.from_mesh(made.data)
            self.assertTrue(all(len(face.verts) == 4 for face in bm.faces))
            self.assertTrue(all(edge.is_manifold for edge in bm.edges))
            self.assertEqual(len(rebuild.pieces(bm)), 1)
        finally:
            bm.free()

    def test_rejects_hole_crossing_edge_and_flipped_quad(self):
        from types import SimpleNamespace
        from addon import quad_quality as quality

        surface = SimpleNamespace(longest=8.0)
        grid = numpy.array([(i, j, 0.0) for j in range(5) for i in range(5)])
        faces = [(5*j+i, 5*j+i+1, 5*(j+1)+i+1, 5*(j+1)+i) for j in range(4) for i in range(4)]

        def check(faces, points, boundary):
            corners = numpy.array(faces).flatten()
            starts = numpy.arange(0, len(corners) + 1, 4)
            return quality.validate(starts, corners, grid, points, surface, boundary)[0]

        boundary = SimpleNamespace(find=lambda point: (None, None, min(point[0], point[1], 4-point[0], 4-point[1])))
        self.assertIsNone(check(faces, grid, boundary))
        self.assertIn("large opening", check(faces[:5] + faces[6:], grid, boundary))
        crossing = grid.copy()
        crossing[12, 2] += 25
        self.assertIn("crossing", check(faces, crossing, boundary))
        flipped = grid.copy()
        flipped[12, :2] = (0.5, 0.5)
        self.assertIn("flipped", check(faces, flipped, boundary))

    def test_invalid_result_retries_on_a_wrap_and_leaves_the_source_if_it_fails(self):
        from unittest.mock import patch
        from addon import quad_attempt, rebuild_quads as rebuild, scene_data
        from addon.worker_protocol import RequestError

        source = self.sphere("closed")
        original = scene_data.mesh_file(source)[0]
        co, starts, corners = quad_attempt.arrays(source.data)
        co[0, 0] = numpy.nan
        with (
            patch.object(rebuild, "targets", return_value=[160]),
            patch.object(rebuild, "prepare_wrap", wraps=rebuild.prepare_wrap) as wrap,
            patch.object(rebuild, "run_attempt", return_value=((co, starts, corners), None)) as attempt,
        ):
            with self.assertRaisesRegex(RequestError, "Body could not be rebuilt as quads.*invalid vertex positions"):
                self.rebuild(source, tolerance=0.05)
        wrap.assert_called_once()
        self.assertEqual([call.args[3]["sharp"] for call in attempt.call_args_list], [True, False, False])
        self.assertFalse(source.hide_get())
        self.assertEqual(list(bpy.context.scene.objects), [source])
        self.assertEqual(scene_data.mesh_file(source)[0], original)

    def test_two_way_distance_and_heat_include_pulled_vertex(self):
        from types import SimpleNamespace
        from mathutils.bvhtree import BVHTree
        from addon import quad_quality as quality

        old = [(0, 0, 0), (1, 0, 0), (1, 1, 0), (0, 1, 0)]
        new = numpy.array([*old[:3], (0, 1, 0.75)])
        surface = SimpleNamespace(samples=old, longest=1.0, tree=BVHTree.FromPolygons(old, [[0, 1, 2, 3]]))
        starts, corners = numpy.array([0, 4]), numpy.arange(4)
        edges, _, _ = quality.edges_of(starts, corners)
        miss, heat, tree = quality.measure(surface, new, numpy.array(old), starts, corners, edges)
        lost = quality.measure_lost(surface, tree)
        self.assertAlmostEqual(lost["max"], 0)
        self.assertAlmostEqual(miss, 0.75)
        self.assertAlmostEqual(heat[3], miss)
        miss, _, tree = quality.measure(surface, numpy.array(old), new, starts, corners, edges)
        lost = quality.measure_lost(surface, tree)
        self.assertAlmostEqual(miss, 0.75)
        self.assertLess(lost["p99"], miss)

    def test_face_and_edge_samples_catch_a_quad_that_bridges_a_gap(self):
        from types import SimpleNamespace
        from mathutils.bvhtree import BVHTree
        from addon import quad_quality as quality

        old = [(x, y, 0) for x in (0, 1, 2, 3) for y in (0, 1)]
        new = numpy.array([old[i] for i in (0, 6, 7, 1)])
        surface = SimpleNamespace(samples=old, longest=3.0, tree=BVHTree.FromPolygons(old, [[0, 2, 3, 1], [4, 6, 7, 5]]))
        starts, corners = numpy.array([0, 4]), numpy.arange(4)
        edges, _, _ = quality.edges_of(starts, corners)
        miss, heat, tree = quality.measure(surface, new, new, starts, corners, edges)
        lost = quality.measure_lost(surface, tree)
        self.assertAlmostEqual(lost["max"], 0)
        self.assertAlmostEqual(miss, 0.5)
        self.assertAlmostEqual(heat.max(), miss)

    def test_only_small_supported_openings_are_closed(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from mathutils.bvhtree import BVHTree
        from addon import quad_openings as openings, quad_quality as quality, rebuild_quads, scene_data

        grid = numpy.array([(i, j, 0.0) for j in range(21) for i in range(21)])
        faces = [(21*j+i, 21*j+i+1, 21*(j+1)+i+1, 21*(j+1)+i) for j in range(20) for i in range(20)]
        boundary = SimpleNamespace(find=lambda p: (None, None, min(p[0], p[1], 20-p[0], 20-p[1])))
        surface = SimpleNamespace(longest=20, tree=BVHTree.FromPolygons(grid.tolist(), faces))
        hole = faces[:210] + faces[211:]
        starts, corners = openings.packed(hole)
        ends, filled, _, _, closed, triangles = openings.fill_openings(
            starts, corners, grid, grid, surface, boundary,
        )
        self.assertEqual((closed, triangles), (1, 0))
        _, count, _ = quality.edges_of(ends, filled)
        self.assertEqual(numpy.count_nonzero(count == 1), 80)
        reason, _, left = quality.validate(ends, filled, grid, grid, surface, boundary)
        self.assertIsNone(reason)
        self.assertEqual(left, 0)
        surface.tree = BVHTree.FromPolygons(grid.tolist(), hole)
        _, _, _, _, closed, triangles = openings.fill_openings(
            starts, corners, grid, grid, surface, boundary,
        )
        self.assertEqual((closed, triangles), (0, 0))
        reason, _, left = quality.validate(starts, corners, grid, grid, surface, boundary)
        self.assertIsNone(reason)
        self.assertEqual(left, 1)
        big_starts, big_corners = openings.packed(faces[:209] + faces[212:])
        reason, _, _ = quality.validate(big_starts, big_corners, grid, grid, surface, boundary)
        self.assertIn("large opening", reason)

        mesh = bpy.data.meshes.new("Source grid")
        mesh.from_pydata(grid.tolist(), [], faces)
        obj = bpy.data.objects.new("Source grid", mesh)
        bpy.context.scene.collection.objects.link(obj)
        scene_data.ensure_ids()
        with (
            patch.object(openings, "cap", return_value=[]),
            patch.object(rebuild_quads, "run_attempt", return_value=((grid, starts, corners), None)) as attempt,
        ):
            report, _ = self.rebuild(obj)
        self.assertEqual(attempt.call_count, 1)
        self.assertEqual(report["rebuild"]["openingsLeft"], 1)
        self.assertEqual(report["rebuild"]["closedOpenings"], 0)
        self.assertFalse(report["rebuild"]["wrapped"])

    def test_collapsed_quad_edge_leaves_the_surface_as_a_triangle(self):
        from addon import quad_quality as quality

        points = numpy.array([(0, 0, 0), (0, 0, 0), (1, 0, 0), (0, 1, 0)])
        starts, corners, kept = quality.dissolve_collapsed_edges(numpy.array([0, 4]), numpy.arange(4), points)
        self.assertEqual(starts.tolist(), [0, 3])
        self.assertEqual(len(kept), 3)
        self.assertEqual(set(map(tuple, kept[corners])), {(0, 0, 0), (1, 0, 0), (0, 1, 0)})

    def test_keeps_best_at_the_face_cap(self):
        from unittest.mock import patch
        from addon import quad_attempt as qa, quad_quality as quality, rebuild_quads as rebuild

        sphere = self.sphere("closed")
        records = [(miss, numpy.array([miss]), None) for miss in (0.12, 0.03, 0.03, 0.09, 0.1)]
        with (
            patch.object(rebuild, "run_attempt", return_value=(qa.arrays(sphere.data), None)),
            patch.object(quality, "validate", side_effect=[
                (None, numpy.array([]), 2), (None, numpy.array([]), 4),
                ("Large opening.", None, 0), ("Large opening.", None, 0),
                (None, numpy.array([]), 1), (None, numpy.array([]), 0), (None, numpy.array([]), 0),
            ]),
            patch.object(quality, "measure", side_effect=records),
            patch.object(rebuild, "targets", return_value=[100, 150, 200, 250, 300, 350, 400]),
        ):
            _, best, count, tries, wrap, cause, _, _, _, end, _ = rebuild.solve(
                sphere, dict(mode="shape", tolerance=0.005, sharp=False, symmetric=False), lambda _: None,
            )
        self.assertEqual(best[0], 0.03)
        self.assertIsNone(cause)
        self.assertEqual(len(tries), 7)
        self.assertEqual(best[-1], 1)
        self.assertEqual(count, 1)
        self.assertIsNone(wrap)
        self.assertEqual(end, "face_cap")

    def test_faces_that_close_an_opening_do_not_count_as_straying(self):
        from types import SimpleNamespace
        from mathutils.bvhtree import BVHTree
        from addon import quad_quality as quality

        old = [(x, y, 0) for x in (0, 1, 2, 3) for y in (0, 1)]
        surface = SimpleNamespace(samples=old, longest=3.0, tree=BVHTree.FromPolygons(old, [[0, 2, 3, 1], [4, 6, 7, 5]]))
        new = numpy.array(old, dtype=float)
        starts, corners = numpy.array([0, 4, 8, 12]), numpy.array([0, 2, 3, 1, 4, 6, 7, 5, 2, 4, 5, 3])
        edges, _, _ = quality.edges_of(starts, corners)
        self.assertAlmostEqual(quality.measure(surface, new, new, starts, corners, edges)[0], 0.5)
        self.assertAlmostEqual(quality.measure(surface, new, new, starts, corners, edges, 2)[0], 0)

    def test_a_weld_that_crowds_an_edge_still_joins_the_pieces(self):
        from addon import rebuild_quads as rebuild, scene_data

        data = bpy.data.meshes.new("Source")
        bm = bmesh.new()
        bmesh.ops.create_icosphere(bm, subdivisions=3, radius=1)
        edge = next(iter(bm.edges))
        a, b = (bm.verts.new(v.co) for v in edge.verts)
        bm.faces.new((a, b, bm.verts.new((a.co + b.co) * 0.4)))
        bmesh.ops.split_edges(bm, edges=list(bm.edges))
        bm.to_mesh(data)
        bm.free()
        obj = bpy.data.objects.new("Body", data)
        bpy.context.scene.collection.objects.link(obj)
        scene_data.ensure_ids()
        copy, shared, welded, (piece_count, _, _) = rebuild.prepared_copy(obj)
        try:
            self.assertFalse(shared)
            self.assertGreater(welded, 500)
            self.assertLessEqual(piece_count, 2)
        finally:
            rebuild.remove_copy(copy)

    def test_same_on_left_and_right_joins_the_two_halves(self):
        from addon import edits, scene_data

        obj = self.sphere("closed")
        op = dict(op="rebuild_quads", object=obj[scene_data.ID_PROP], mode="faces", faces=400, tolerance=0.01, sharp=False, symmetric=True)
        report = edits.apply([op])[2][0]
        made = scene_data.by_id()[report["created"][0]["id"]]
        bm = bmesh.new()
        bm.from_mesh(made.data)
        try:
            self.assertFalse([edge for edge in bm.edges if len(edge.link_faces) != 2])
            self.assertEqual(report["rebuild"]["closedOpenings"], 0)
        finally:
            bm.free()

    def test_same_on_left_and_right_mirrors_the_shape_of_a_lopsided_source(self):
        from addon import edits, scene_data

        obj = self.sphere("closed")
        # Swell the left side, so the two sides of the source differ in shape.
        for vertex in obj.data.vertices:
            if vertex.co.x < 0:
                vertex.co.y *= 1 - 0.3 * vertex.co.x
        op = dict(op="rebuild_quads", object=obj[scene_data.ID_PROP], mode="faces", faces=400, tolerance=0.01, sharp=False, symmetric=True)
        report = edits.apply([op])[2][0]
        made = scene_data.by_id()[report["created"][0]["id"]]
        places = {tuple(round(value, 5) for value in vertex.co) for vertex in made.data.vertices}
        self.assertTrue(all((-x, y, z) in places or (x == 0 and (0.0, y, z) in places) for x, y, z in places))
        # The right side fits the source. The left is its mirror image, which the source is not.
        self.assertGreater(report["rebuild"]["mirrorMiss"], 2 * report["rebuild"]["fraction"])

    def test_measures_how_far_a_mirrored_rim_sits_from_the_source_border(self):
        import numpy as np
        from addon import rebuild_quads as rebuild

        def sheet(name, left_top):
            # A flat sheet of faces 0.2 tall across the mirror plane. Its left side may stop short of the top.
            data = bpy.data.meshes.new(name)
            bm = bmesh.new()
            bmesh.ops.create_grid(bm, x_segments=20, y_segments=10, size=1)
            bmesh.ops.delete(bm, geom=[f for f in bm.faces if f.calc_center_median().x < 0 and f.calc_center_median().y > left_top], context="FACES")
            segments = rebuild.boundary_segments(bm)
            bm.to_mesh(data)
            bm.free()
            obj = bpy.data.objects.new(name, data)
            bpy.context.scene.collection.objects.link(obj)
            return obj, segments

        # The result is the whole sheet in quads 0.1 wide, as a mirrored rebuild of the right side makes it.
        side = np.linspace(-1, 1, 21)
        world = np.array([(x, y, 0) for y in side for x in side])
        corners = np.array([(r * 21 + c, r * 21 + c + 1, r * 21 + c + 22, r * 21 + c + 21) for r in range(20) for c in range(20)]).ravel()
        starts = np.arange(0, len(corners) + 1, 4)
        for name, left_top, expected in (("Even", 1, 0), ("Lopsided", 0.5, 4)):
            obj, segments = sheet(name, left_top)
            moved = rebuild.mirrored_rim(segments, rebuild.SourceSurface(obj), world, starts, corners)
            self.assertAlmostEqual(moved, expected, delta=0.1)

    def test_same_on_left_and_right_keeps_openings_that_cross_the_mirror_plane(self):
        from mathutils import Vector
        from mathutils.kdtree import KDTree
        from addon import edits, scene_data

        # A UV sphere is mirror symmetric across x, unlike the icosphere. Open it at the top and bottom.
        data = bpy.data.meshes.new("Source")
        bm = bmesh.new()
        bmesh.ops.create_uvsphere(bm, u_segments=32, v_segments=16, radius=1)
        bmesh.ops.delete(bm, geom=[f for f in bm.faces if not -0.6 < f.calc_center_median().z < 0.7], context="FACES")
        bm.to_mesh(data)
        bm.free()
        obj = bpy.data.objects.new("Body", data)
        bpy.context.scene.collection.objects.link(obj)
        scene_data.ensure_ids()
        op = dict(op="rebuild_quads", object=obj[scene_data.ID_PROP], mode="faces", faces=400, tolerance=0.01, sharp=False, symmetric=True)
        report = edits.apply([op])[2][0]
        made = scene_data.by_id()[report["created"][0]["id"]]
        bm = bmesh.new()
        bm.from_mesh(made.data)
        try:
            self.assertFalse([edge for edge in bm.edges if len(edge.link_faces) > 2])
            rim = [edge for edge in bm.edges if edge.is_boundary]
            self.assertTrue(rim)
            # The only openings are the source's own. Nothing stays open along the plane.
            self.assertFalse([edge for edge in rim if all(abs(v.co.x) < 1e-4 for v in edge.verts)])
            self.assertFalse([v for v in bm.verts if v.is_boundary and abs(v.co.z) < 0.35])
            self.assertFalse([v for v in bm.verts if sum(edge.is_boundary for edge in v.link_edges) > 2])
            tree = KDTree(len(bm.verts))
            for vertex in bm.verts:
                tree.insert(vertex.co, vertex.index)
            tree.balance()
            # Snapping to the source's own triangles moves twins by a little, far less than an edge.
            self.assertLess(max(tree.find(Vector((-v.co.x, v.co.y, v.co.z)))[2] for v in bm.verts), 0.02)
        finally:
            bm.free()

    def test_starts_from_area_on_dense_meshes_and_below_the_cap_on_a_coarse_sphere(self):
        from types import SimpleNamespace
        from addon import rebuild_quads as rebuild

        op = dict(mode="shape", tolerance=0.01)
        coarse = SimpleNamespace(area=12.5, longest=2.0)
        dense = SimpleNamespace(area=6.7, longest=1.52)
        self.assertEqual(list(rebuild.targets(576, op, coarse)), [500, 576])
        self.assertEqual(list(rebuild.targets(20_422, op, coarse))[-1], 20_000)
        self.assertEqual(list(rebuild.targets(497_000, op, dense)), [20_000, 60_000, 100_000])
        self.assertGreater(next(rebuild.targets(497_000, {**op, "tolerance": 0.005}, dense)), 20_000)

    def test_retries_the_same_target_without_sharp_edges(self):
        from subprocess import TimeoutExpired
        from unittest.mock import patch
        from addon import rebuild_quads as rebuild, scene_data

        original = rebuild.run_attempt
        for failure in ("Large opening.", TimeoutExpired("Blender", 10)):
            with self.subTest(failure=failure):
                obj = self.sphere("closed")
                calls = []

                def attempt(source, destination, count, op, limit, seed):
                    calls.append((count, op["sharp"], limit, seed))
                    if op["sharp"]:
                        if isinstance(failure, TimeoutExpired):
                            raise failure
                        return None, failure
                    return original(source, destination, count, op, limit, seed)

                with patch.object(rebuild, "run_attempt", side_effect=attempt):
                    report, targets = self.rebuild(obj)
                result = report["rebuild"]
                self.assertEqual(targets, [160, 160])
                self.assertEqual([(count, sharp, seed) for count, sharp, _, seed in calls],
                                 [(160, True, 0), (160, False, 0)])
                self.assertLessEqual(calls[0][2], 42)
                self.assertGreater(calls[1][2], calls[0][2])
                self.assertTrue(result["sharpFallback"])
                self.assertTrue(result["attempts"][0]["reason"])
                self.assertNotIn("reason", result["attempts"][1])
                made = scene_data.by_id()[report["created"][0]["id"]]
                self.assertTrue(rebuild.report_of(made)["sharpFallback"])

    def test_keeps_best_when_the_next_target_cannot_fit_the_budget(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from addon import rebuild_quads as rebuild

        obj = self.sphere("closed")
        clock = SimpleNamespace(seconds=0)
        measure = rebuild.quality.measure

        def expensive_measure(*args):
            clock.seconds = rebuild.TOTAL_SECONDS - 2
            _, distances, tree = measure(*args)
            return 0.2, distances, tree

        with (
            patch.object(rebuild, "time", SimpleNamespace(monotonic=lambda: clock.seconds)),
            patch.object(rebuild, "targets", return_value=[160, 200]),
            patch.object(rebuild.quality, "measure", side_effect=expensive_measure),
        ):
            report, targets = self.rebuild(obj, mode="shape")
        self.assertEqual(targets, [160])
        result = report["rebuild"]
        self.assertEqual(result["searchEnd"], "time")
        self.assertEqual(result["budgetSeconds"], 180)
        self.assertFalse(result["met"])


if __name__ == "__main__":
    unittest.main(argv=[sys.argv[0]])
