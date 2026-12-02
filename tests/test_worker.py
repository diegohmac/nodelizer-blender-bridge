# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for the worker's request checks and its mesh file, which run without Blender."""

import array
import json
import os
import struct
import sys
import tempfile
import unittest
from pathlib import Path

try:
    import bpy
except ImportError:
    bpy = None
WITH_BLENDER = hasattr(bpy, "data")
if WITH_BLENDER:
    import bmesh  # noqa: F401
    import numpy  # noqa: F401

sys.path.insert(0, os.path.dirname(__file__))
import blender_stubs  # noqa: E402, F401

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from addon import meshfile  # noqa: E402
from addon import worker_protocol as wp  # noqa: E402

ROOT = os.path.realpath(os.sep + os.path.join("tmp", "project", "blender"))
EDITS = os.path.join(ROOT, ".edits", "node-1")


def line(message) -> bytes:
    return (json.dumps(message) + "\n").encode("utf-8")


def run(*steps, request_id="r1"):
    return line({"id": request_id, "type": "run", "steps": list(steps)})


def extrude_file(mode, *, offsets, vertices=(), edges=(), faces=()):
    components = {"faces": faces, "edges": edges, "vertices": vertices}
    return meshfile.pack(
        [
            *((name, "u32", array.array("I", values)) for name, values in components.items()),
            ("offsets", "f32", array.array("f", offsets)),
        ],
        {"kind": "extrude", "mode": mode, "counts": {name: len(v) for name, v in components.items()}},
    )


def face_file(*indices):
    return meshfile.pack(
        [("indices", "u32", array.array("I", indices))],
        {"kind": "components", "component": "faces", "counts": {"items": len(indices)}},
    )


def bridge_file(faces, *, split=None, remove=(), **overrides):
    positions = [2, -2, 0]
    sources = [0, 1, 2, 0]
    weights = [0.25, 0.5, 0.25, 0]
    if split is not None:
        positions += [1, 0, 0]
        sources += [0, 1, 0, 0]
        weights += [0.5, 0.5, 0, 0]
    starts = [0]
    for face in faces:
        starts.append(starts[-1] + len(face))
    vertices = len(overrides.get("positions", positions)) // 3
    header = {"kind": "bridge", "counts": {"vertices": vertices, "faces": len(faces)}}
    if split is not None:
        header["split"] = split
    return meshfile.pack(
        [
            (name, kind, array.array(code, overrides.get(name, values)))
            for name, kind, code, values in (
                ("positions", "f32", "f", positions),
                ("faceStart", "u32", "I", starts),
                ("faceVertex", "u32", "I", [v for face in faces for v in face]),
                ("sourceVertices", "u32", "I", sources),
                ("sourceWeights", "f32", "f", weights),
                ("like", "u32", "I", [0] * len(faces)),
                ("remove", "u32", "I", remove),
            )
        ],
        header,
    )


class RequestTests(unittest.TestCase):
    def test_takes_a_commit(self):
        request = wp.decode(
            run(
                {
                    "type": "apply",
                    "from": "n:1",
                    "to": "n:2",
                    "ops": [
                        {
                            "op": "set_transform",
                            "object": "a1b2c3d4e5f6",
                            "location": [1, 2, 3],
                            "rotation": [2, 0, 0, 0],
                        }
                    ],
                },
                {"type": "save", "blend": os.path.join(ROOT, "hero.blend")},
                {"type": "snapshot", "folder": EDITS, "name": "r2", "appearance": None},
            )
        )
        self.assertEqual([step["type"] for step in request["steps"]], ["apply", "save", "snapshot"])
        op = request["steps"][0]["ops"][0]
        # Rotations come back as unit quaternions.
        self.assertEqual(op["rotation"], [1.0, 0.0, 0.0, 0.0])
        self.assertNotIn("scale", op)

    def test_ping_and_quit_need_nothing_else(self):
        self.assertEqual(wp.decode(line({"id": "p", "type": "ping"})), {"id": "p", "type": "ping"})
        self.assertEqual(wp.decode(line({"id": "q", "type": "quit"}))["type"], "quit")

    def test_refuses_paths_outside_a_blender_folder(self):
        for blend in (
            "relative/blender/x.blend",
            os.path.join(os.sep, "tmp", "x.blend"),
            os.path.join(ROOT, "..", "blender", "x.blend"),
            os.path.join(ROOT, "x.txt"),
        ):
            with self.assertRaises(wp.RequestError, msg=blend):
                wp.decode(run({"type": "save", "blend": blend}))

    def test_an_import_knows_the_folder_its_model_is_in(self):
        source = os.path.join(EDITS, "source")
        for placed in (
            ["input.glb"],
            ["input", "knight.obj"],
            # An unpacked OBJ's own folders may be named input too; its textures may be anywhere in it.
            ["input", "input", "input.obj"],
            ["input", "a", "b", "c", "knight.obj"],
        ):
            path = os.path.join(source, *placed)
            step = wp.decode(run({"type": "import", "key": "n:1", "source": path}))["steps"][0]
            self.assertEqual((step["source"], step["root"]), (path, source), msg=path)

    def test_refuses_an_import_the_host_didnt_place(self):
        for placed in (
            ["hero.glb"],
            ["input", "knight.fbx"],
            ["input", "a", "b", "c", "d", "knight.obj"],
            ["somewhere", "knight.obj"],
        ):
            path = os.path.join(EDITS, "source", *placed)
            with self.assertRaises(wp.RequestError, msg=path):
                wp.decode(run({"type": "import", "key": "n:1", "source": path}))
        # The folder it's in must be inside a project's blender folder, not the blender folder.
        with self.assertRaises(wp.RequestError):
            wp.decode(run({"type": "import", "key": "n:1", "source": os.path.join(ROOT, "input.glb")}))

    def test_takes_a_scene_of_parts_and_copies(self):
        source = lambda n, name="input.glb": os.path.join(EDITS, "source", str(n), name)
        # No cap on parts: a large assembly is only limited by the line's size.
        parts = [
            {"id": f"{n:012x}", "name": f"Part {n}", "source": source(n)} for n in range(1, 201)
        ]
        copies = [{"id": "c0000000000a", "name": "Right arm", "of": parts[0]["id"]}]
        request = wp.decode(
            run(
                {"type": "assemble", "key": "n:1:parts", "parts": parts, "copies": copies},
                {"type": "snapshot", "folder": EDITS, "name": "r1", "appearance": "export"},
            )
        )
        step = request["steps"][0]
        self.assertEqual(len(step["parts"]), 200)
        # Each part's textures may only come from the folder it was placed in.
        self.assertEqual(step["parts"][0]["root"], os.path.join(EDITS, "source", "1"))
        self.assertEqual(step["copies"], copies)
        # An empty scene, for an assembly pressed before any model arrived.
        empty = wp.decode(run({"type": "assemble", "key": "n:1:parts", "parts": []}))
        self.assertEqual(empty["steps"][0]["copies"], [])
        # Parts arriving later go into the scene held, and a copy may name any object in it.
        later = wp.decode(
            run(
                {
                    "type": "assemble_parts",
                    "from": "n:2",
                    "to": "n:3:parts",
                    "parts": [parts[1]],
                    "copies": [{"id": "c0000000000b", "name": "Wheel 4", "of": "0123456789ab"}],
                }
            )
        )
        self.assertEqual(later["steps"][0]["from"], "n:2")

    def test_refuses_parts_that_dont_check_out(self):
        good = {"id": "2a520b2b8f0b", "name": "Arm", "source": os.path.join(EDITS, "source", "1", "input.glb")}
        cases = [
            # A model the host didn't place, or outside a blender folder.
            {"parts": [{**good, "source": os.path.join(EDITS, "source", "1", "arm.glb")}]},
            {"parts": [{**good, "source": os.path.join(ROOT, "input.glb")}]},
            {"parts": [{**good, "source": os.path.join(os.sep, "tmp", "source", "input.glb")}]},
            # Ids are the scene's own: 12 hex characters, each given once.
            {"parts": [{**good, "id": "Arm"}]},
            {"parts": [good, {**good, "name": "Arm 2"}]},
            {"parts": [good], "copies": [{"id": good["id"], "name": "Copy", "of": good["id"]}]},
            # Names are Blender's: 1 to 63 bytes.
            {"parts": [{**good, "name": ""}]},
            {"parts": [{**good, "name": "é" * 32}]},
            # Nothing else rides along.
            {"parts": [{**good, "code": "print(1)"}]},
            {"parts": [good], "copies": [{"id": "c0000000000a", "name": "Copy", "of": good["id"], "scale": -1}]},
            {"parts": good},
            # A copy of a part the step doesn't bring in.
            {"parts": [good], "copies": [{"id": "c0000000000a", "name": "Copy", "of": "0123456789ab"}]},
        ]
        for fields in cases:
            with self.assertRaises(wp.RequestError, msg=json.dumps(fields)):
                wp.decode(run({"type": "assemble", "key": "n:1:parts", **fields}))
        # Arrivals add something, and name the scene they go into.
        with self.assertRaises(wp.RequestError):
            wp.decode(run({"type": "assemble_parts", "from": "n:2", "to": "n:3", "parts": []}))
        with self.assertRaises(wp.RequestError):
            wp.decode(run({"type": "assemble_parts", "to": "n:3", "parts": [good]}))
        with self.assertRaises(wp.RequestError):
            wp.decode(run({"type": "assemble", "parts": [good]}))

    def test_refuses_unknown_steps_ops_and_fields(self):
        cases = [
            {"type": "python", "code": "print(1)"},
            {"type": "apply", "from": "a", "to": "b", "ops": [{"op": "exec"}]},
            {
                "type": "apply",
                "from": "a",
                "to": "b",
                "ops": [{"op": "set_transform", "object": "x", "location": [0, 0, 0], "code": 1}],
            },
            {
                "type": "apply",
                "from": "a",
                "to": "b",
                "ops": [{"op": "set_transform", "object": "x"}],
            },
            {"type": "export", "path": os.path.join(ROOT, "out.glb"), "format": "blend"},
            {"type": "snapshot", "folder": EDITS, "name": "../r1", "appearance": None},
        ]
        for step in cases:
            with self.assertRaises(wp.RequestError, msg=json.dumps(step)):
                wp.decode(run(step))

    def test_names_the_edit_that_is_wrong(self):
        ops = [
            {"op": "set_transform", "object": "a", "location": [0, 0, 0]},
            {"op": "set_transform", "object": "b", "location": [0, float("nan"), 0]},
        ]
        with self.assertRaises(wp.RequestError) as caught:
            wp.check_ops(json.loads(json.dumps(ops)))
        self.assertEqual(caught.exception.index, 1)
        self.assertEqual(caught.exception.code, "op_invalid")
        with self.assertRaises(wp.RequestError):
            wp.check_ops([{"op": "set_transform", "object": "a", "scale": [1, True, 1]}])
        with self.assertRaises(wp.RequestError):
            wp.check_ops([{"op": "set_transform", "object": "a", "rotation": [0, 0, 0, 0]}])

    def test_takes_vertex_edits_that_name_their_file(self):
        op = {
            "op": "set_vertices",
            "object": "a1b2c3d4e5f6",
            "count": 3,
            "data": "a" * 64,
            "file": os.path.join(EDITS, "ops", "a" * 64 + ".bin"),
        }
        self.assertEqual(wp.check_ops([op]), [op])
        for change in (
            {"count": 0},
            {"count": True},
            {"count": wp.MAX_VERTICES + 1},
            {"data": "nope"},
            {"file": os.path.join(os.sep, "tmp", "x.bin")},
            {"file": os.path.join(EDITS, "ops", "x.blend")},
            {"positions": [0, 0, 0]},
        ):
            with self.assertRaises(wp.RequestError, msg=json.dumps(change)) as caught:
                first = {"op": "set_transform", "object": "b", "scale": [1, 1, 1]}
                wp.check_ops([first, {**op, **change}])
            self.assertEqual(caught.exception.code, "op_invalid")
            self.assertEqual(caught.exception.index, 1)
        missing = dict(op)
        del missing["data"]
        with self.assertRaises(wp.RequestError):
            wp.check_ops([missing])

    def test_takes_changes_of_topology(self):
        file = {"count": 2, "data": "b" * 64, "file": os.path.join(EDITS, "ops", "b" * 64 + ".bin")}
        ops = [
            {"op": "loop_cut", "object": "a", "edges": [4, 1, 9], "cuts": 2, "factor": -0.5},
            {"op": "subdivide", "object": "a", **file, "cuts": 3},
            {
                "op": "knife",
                "object": "a",
                "points": [{"vertex": 1}, {"face": 2, "at": [0, 1, 2]}, {"edge": 5, "factor": 0.3}],
                "faces": [2, 2],
            },
            {"op": "merge", "object": "a", **file, "at": "vertex", "vertex": 4},
            {"op": "merge", "object": "a", **file, "at": "collapse"},
            {"op": "merge_by_distance", "object": "a", **file, "distance": 0.001},
            {"op": "delete", "object": "a", **file, "component": "faces"},
            {"op": "dissolve", "object": "a", **file, "component": "edges"},
        ]
        checked = wp.check_ops(ops)
        self.assertEqual(checked[0]["factor"], -0.5)
        self.assertEqual(checked[1]["component"], "edges")
        self.assertEqual(checked[3]["component"], "vertices")
        self.assertEqual(checked[2]["points"][1], {"face": 2, "at": [0.0, 1.0, 2.0]})
        for op in (
            {**ops[0], "edges": [4, 4]},
            {**ops[0], "edges": []},
            {**ops[0], "cuts": 0},
            {**ops[0], "cuts": wp.MAX_CUTS + 1},
            {**ops[0], "factor": 1},
            {**ops[0], "extra": 1},
            {**ops[2], "faces": [2]},
            {**ops[2], "points": [{"vertex": 1}, {"edge": 5, "factor": 1}], "faces": [2]},
            {**ops[2], "points": [{"vertex": 1}, {"vertex": 2, "face": 1}], "faces": [2]},
            {**ops[3], "at": "first"},
            {**ops[4], "vertex": 4},
            {k: v for k, v in ops[3].items() if k != "vertex"},
            {**ops[5], "distance": -1},
            {**ops[6], "component": "loops"},
            {k: v for k, v in ops[6].items() if k != "component"},
            {**ops[1], "count": 0},
        ):
            with self.assertRaises(wp.RequestError, msg=json.dumps(op)) as caught:
                wp.check_ops([op])
            self.assertEqual(caught.exception.code, "op_invalid")
            self.assertEqual(caught.exception.index, 0)

    def test_takes_bridges_new_faces_and_fills(self):
        file = {"count": 2, "data": "b" * 64, "file": os.path.join(EDITS, "ops", "b" * 64 + ".bin")}
        ops = [
            {"op": "bridge", "object": "a", **file},
            {"op": "fill", "object": "a", **file},
            {"op": "make_face", "object": "a", **file, "component": "vertices"},
            {"op": "make_face", "object": "a", **file, "component": "edges"},
        ]
        checked = wp.check_ops(ops)
        self.assertEqual([op["component"] for op in checked], ["edges", "edges", "vertices", "edges"])
        for op in (
            {**ops[0], "component": "edges"},
            {**ops[2], "component": "faces"},
            {k: v for k, v in ops[2].items() if k != "component"},
            {**ops[1], "count": 0},
        ):
            with self.assertRaises(wp.RequestError, msg=json.dumps(op)) as caught:
                wp.check_ops([op])
            self.assertEqual(caught.exception.code, "op_invalid")

    def test_takes_ordered_bridge_faces_as_a_topology_edit(self):
        file = os.path.join(EDITS, "ops", "b" * 64 + ".bin")
        op = {"op": "bridge_faces", "object": "a", "count": 2, "data": "b" * 64, "file": file}
        self.assertEqual(wp.check_ops([op]), [op])
        self.assertIn("bridge_faces", wp.TOPOLOGY)
        self.assertNotIn("bridge_faces", wp.UNNUMBERED)
        # One that only welds or joins makes no new face.
        self.assertEqual(wp.check_ops([{**op, "count": 0}]), [{**op, "count": 0}])
        for change in ({"count": -1}, {"data": "bad"}, {"component": "faces"}):
            with self.assertRaises(wp.RequestError) as caught:
                wp.check_ops([{**op, **change}])
            self.assertEqual(caught.exception.code, "op_invalid")

    def test_takes_extrude_and_hide_faces_as_numbered_edits(self):
        op = {"object": "a", "count": 2, "data": "b" * 64, "file": os.path.join(EDITS, "ops", "b.bin")}
        extrude = {**op, "op": "extrude"}
        hide = {**op, "op": "hide_faces", "hidden": False}
        self.assertEqual(wp.check_ops([extrude, hide]), [extrude, hide])
        self.assertIn("extrude", wp.TOPOLOGY)
        self.assertNotIn("hide_faces", wp.TOPOLOGY)
        for each in (extrude, hide):
            self.assertNotIn(each["op"], wp.UNNUMBERED)
        for bad in ({**extrude, "component": "vertices"}, {**hide, "hidden": 0}, {**hide, "count": 0}):
            with self.assertRaises(wp.RequestError) as caught:
                wp.check_ops([bad])
            self.assertEqual(caught.exception.code, "op_invalid")

    def test_reads_ordered_bridge_data_and_checks_array_lengths(self):
        split = {"edge": 3, "vertex": 1}
        count, read_split, raw = meshfile.read_bridge(bridge_file([[1, 4, 3]], split=split))
        self.assertEqual(count, 1)
        self.assertEqual(read_split, (3, 1))
        self.assertEqual(struct.unpack("<3I", raw["faceVertex"]), (1, 4, 3))
        self.assertEqual(struct.unpack("<8f", raw["sourceWeights"])[-4:], (0.5, 0.5, 0, 0))
        for data in (
            bridge_file([[1, 4, 3]], split={"edge": 0, "vertex": 2}),
            bridge_file([[1, 0, 3]], sourceVertices=[0]),
            bridge_file([[1, 0, 3]], like=[]),
        ):
            with self.assertRaises(ValueError):
                meshfile.read_bridge(data)

    def test_takes_apply_transform_with_optional_consent(self):
        scale = {"op": "apply_transform", "object": "a", "rotation": False}
        rotate = {**scale, "rotation": True, "uneven": True}
        self.assertEqual(wp.check_ops([scale, rotate]), [scale, rotate])
        self.assertIn("apply_transform", wp.UNNUMBERED)
        self.assertNotIn("apply_transform", (*wp.TOPOLOGY, *wp.OBJECTS))
        for bad in (
            {"op": "apply_transform", "object": "a"},
            {**scale, "rotation": 0},
            {**scale, "uneven": "yes"},
            {**scale, "location": False},
        ):
            with self.assertRaises(wp.RequestError) as caught:
                wp.check_op(bad, 2)
            self.assertEqual((caught.exception.code, caught.exception.index), ("op_invalid", 2))

    def test_takes_smooth_by_angle_and_flat_shading(self):
        smooth = {"op": "set_shading", "object": "a", "smooth": True, "angle": 30}
        flat = {"op": "set_shading", "object": "a", "smooth": False}
        self.assertEqual(
            wp.check_ops([smooth, flat, {**smooth, "angle": 0}, {**smooth, "angle": 180}]),
            [{**smooth, "angle": 30.0}, flat, {**smooth, "angle": 0.0}, {**smooth, "angle": 180.0}],
        )
        self.assertIn("set_shading", wp.UNNUMBERED)
        self.assertNotIn("set_shading", (*wp.TOPOLOGY, *wp.OBJECTS))
        for bad in (
            {"op": "set_shading", "object": "a"},
            {"op": "set_shading", "object": "a", "smooth": True},
            {**smooth, "angle": -1},
            {**smooth, "angle": 180.5},
            {**smooth, "angle": float("nan")},
            {**smooth, "angle": True},
            {**smooth, "angle": "30"},
            {**smooth, "smooth": 1},
            {**flat, "angle": 30},
            {**smooth, "object": "a b"},
        ):
            with self.assertRaises(wp.RequestError) as caught:
                wp.check_op(bad, 3)
            self.assertEqual((caught.exception.code, caught.exception.index), ("op_invalid", 3))

    def test_takes_joins_separations_and_remeshes(self):
        file = {"count": 2, "data": "b" * 64, "file": os.path.join(EDITS, "ops", "b" * 64 + ".bin")}
        seed = "0123456789ab"
        ops = [
            {"op": "join", "object": "a", "objects": ["b", "c"]},
            {"op": "separate", "object": "a", "mode": "loose", "seed": seed},
            {"op": "separate", "object": "a", "mode": "selection", "seed": seed, "component": "faces", **file},
            {"op": "remesh", "object": "a", "voxel_size": 1},
        ]
        checked = wp.check_ops(ops)
        self.assertEqual(checked[0]["objects"], ["b", "c"])
        self.assertEqual(checked[1], {"op": "separate", "object": "a", "mode": "loose", "seed": seed})
        self.assertEqual(checked[2]["component"], "faces")
        self.assertEqual(checked[3]["voxel_size"], 1.0)
        for op in (
            {**ops[0], "objects": []},
            {**ops[0], "objects": ["b", "b"]},
            {**ops[0], "objects": ["a"]},
            {**ops[0], "objects": ["b", 3]},
            {**ops[0], "objects": ["b"] * 0 + [str(i) for i in range(wp.MAX_JOINED + 1)]},
            {**ops[0], "extra": 1},
            {**ops[1], "mode": "material"},
            {**ops[1], "seed": "xyz"},
            {**ops[1], "component": "faces"},
            {k: v for k, v in ops[2].items() if k != "data"},
            {**ops[2], "component": "corners"},
            {**ops[3], "voxel_size": 0},
            {**ops[3], "voxel_size": "1"},
            {**ops[3], "voxel_size": float("inf")},
        ):
            with self.assertRaises(wp.RequestError, msg=json.dumps(op)) as caught:
                wp.check_ops([op])
            self.assertEqual(caught.exception.code, "op_invalid")
            self.assertEqual(caught.exception.index, 0)

    def test_takes_the_eight_clip_edits_with_their_fields_only(self):
        clip, other, obj = "a" * 12, "b" * 12, "c" * 12
        sha = "d" * 64
        file = os.path.join(EDITS, "ops", sha + ".bin")
        ops = [
            {"op": "add_clip", "clip": clip, "name": "Walk", "range": [0, 48]},
            {"op": "add_clip", "clip": other, "name": "Walk 2", "range": [-2.5, 10], "copy": clip},
            {"op": "remove_clip", "clip": clip},
            {"op": "rename_clip", "clip": clip, "name": "Run"},
            {"op": "set_clip", "clip": clip, "range": [4, 4]},
            {"op": "set_frame_rate", "rate": 29.97},
            {"op": "set_curves", "clip": clip, "channels": 2, "count": 5, "data": sha, "file": file},
            {
                "op": "remove_curves",
                "clip": clip,
                "channels": [
                    {"object": obj, "path": "location", "index": 2},
                    {"object": obj, "bone": "Hips", "path": "rotation_quaternion", "index": 3},
                ],
            },
            {"op": "untie_curves", "clip": clip, "object": obj},
        ]
        checked = wp.check_ops(json.loads(json.dumps(ops)))
        self.assertEqual([op["op"] for op in checked[1:]], list(wp.CLIPS))
        self.assertEqual(checked[0], {"op": "add_clip", "clip": clip, "name": "Walk", "range": [0.0, 48.0]})
        self.assertEqual(checked[1]["copy"], clip)
        self.assertEqual(checked[5], {"op": "set_frame_rate", "rate": 29.97})
        self.assertEqual(checked[6], {"op": "set_curves", "clip": clip, "channels": 2, "count": 5, "data": sha, "file": file})
        self.assertEqual(checked[7]["channels"][1], {"object": obj, "bone": "Hips", "path": "rotation_quaternion", "index": 3})
        self.assertEqual(checked[8], {"op": "untie_curves", "clip": clip, "object": obj})
        for op in checked[:-1]:
            self.assertNotIn("object", op)
        self.assertTrue(set(wp.CLIPS) <= set(wp.OPS) and set(wp.CLIPS) <= set(wp.UNNUMBERED))
        # Clip edits never pass through the check that reads `object`.
        self.assertEqual(wp.check_op({"op": "remove_clip", "clip": clip}, 0), {"op": "remove_clip", "clip": clip})
        channel = ops[7]["channels"][0]
        bad = [
            # Fields that aren't allowed, or are missing.
            {**ops[0], "object": obj},
            {**ops[0], "extra": 1},
            {k: v for k, v in ops[0].items() if k != "range"},
            {**ops[2], "name": "Walk"},
            {**ops[3], "range": [0, 1]},
            {**ops[4], "name": "Walk"},
            {**ops[5], "clip": clip},
            {**ops[6], "channels_list": []},
            {**ops[7], "count": 1},
            {**ops[8], "name": "Walk"},
            {k: v for k, v in ops[8].items() if k != "object"},
            # Ids.
            {**ops[0], "clip": "A" * 12},
            {**ops[0], "clip": "a" * 11},
            {**ops[1], "copy": "xyz"},
            {**ops[8], "object": "Sword"},
            # Names: 1 to 63 bytes, no NUL, nothing to trim.
            {**ops[0], "name": ""},
            {**ops[0], "name": " Walk"},
            {**ops[0], "name": "Walk\u00a0"},
            {**ops[0], "name": "W\0alk"},
            {**ops[0], "name": "é" * 32},
            {**ops[0], "name": 3},
            # Ranges.
            {**ops[0], "range": [10, 0]},
            {**ops[0], "range": [0]},
            {**ops[0], "range": [0, wp.MAX_FRAME + 1]},
            {**ops[0], "range": [0, float("nan")]},
            {**ops[0], "range": [0, True]},
            {**ops[4], "range": "0-48"},
            # Frame rates from 1 to 240.
            {**ops[5], "rate": 0.5},
            {**ops[5], "rate": 240.5},
            {**ops[5], "rate": float("inf")},
            {**ops[5], "rate": True},
            {**ops[5], "rate": "24"},
            # A curves file.
            {**ops[6], "channels": 0},
            {**ops[6], "channels": wp.MAX_CURVE_CHANNELS + 1},
            {**ops[6], "count": 1},
            {**ops[6], "count": wp.MAX_CURVE_KEYS + 1},
            {**ops[6], "channels": 1.5},
            {**ops[6], "data": "x" * 64},
            {**ops[6], "file": "/tmp/elsewhere/curves.bin"},
            {**ops[6], "file": file[:-4] + ".txt"},
            # Channels to remove.
            {**ops[7], "channels": []},
            {**ops[7], "channels": [channel] * 2},
            {**ops[7], "channels": [channel] * (wp.MAX_CURVE_CHANNELS + 1)},
            {**ops[7], "channels": [{**channel, "path": "value"}]},
            {**ops[7], "channels": [{**channel, "path": "location", "index": 3}]},
            {**ops[7], "channels": [{**channel, "path": "rotation_quaternion", "index": 4}]},
            {**ops[7], "channels": [{**channel, "index": -1}]},
            {**ops[7], "channels": [{**channel, "bone": ""}]},
            {**ops[7], "channels": [{**channel, "bone": "b" * 256}]},
            {**ops[7], "channels": [{**channel, "object": "x"}]},
            {**ops[7], "channels": [{**channel, "shape": "Smile"}]},
            {**ops[7], "channels": [{k: v for k, v in channel.items() if k != "index"}]},
            {**ops[7], "channels": ["location"]},
        ]
        for op in bad:
            with self.assertRaises(wp.RequestError, msg=repr(op)) as caught:
                wp.check_ops([ops[5], op])
            self.assertEqual(caught.exception.code, "op_invalid")
            self.assertEqual(caught.exception.index, 1)
        # The limits themselves are taken.
        for good in (
            {**ops[0], "name": "é" * 31 + "a"},
            {**ops[5], "rate": 1},
            {**ops[5], "rate": 240},
            {**ops[0], "range": [-wp.MAX_FRAME, wp.MAX_FRAME]},
            {**ops[6], "channels": wp.MAX_CURVE_CHANNELS, "count": wp.MAX_CURVE_KEYS},
            {**ops[7], "channels": [{**channel, "bone": "b" * 255}]},
        ):
            wp.check_ops([good])

    def test_takes_a_model_into_a_scene_an_export_of_some_objects_and_a_deletion(self):
        source = os.path.join(EDITS, "source", "input.glb")
        request = wp.decode(
            run(
                {"type": "add", "from": "n:1", "to": "n:2", "source": source},
                {
                    "type": "export",
                    "path": os.path.join(ROOT, "part.glb"),
                    "format": "glb",
                    "objects": ["a1b2c3d4e5f6"],
                },
                {"type": "apply", "from": "n:2", "to": "n:3", "ops": [{"op": "delete_object", "object": "a"}]},
            )
        )
        add, export, apply = request["steps"]
        self.assertEqual(add["root"], os.path.join(EDITS, "source"))
        self.assertEqual(export["objects"], ["a1b2c3d4e5f6"])
        self.assertEqual(apply["ops"], [{"op": "delete_object", "object": "a"}])
        whole = wp.decode(run({"type": "export", "path": os.path.join(ROOT, "all.glb"), "format": "glb"}))
        self.assertNotIn("objects", whole["steps"][0])
        for step in (
            {"type": "add", "from": "n:1", "to": "n:2", "source": "/tmp/elsewhere/input.glb"},
            {"type": "add", "to": "n:2", "source": source},
            {"type": "export", "path": os.path.join(ROOT, "p.glb"), "format": "glb", "objects": []},
            {"type": "export", "path": os.path.join(ROOT, "p.glb"), "format": "glb", "objects": ["a", "a"]},
            {"type": "export", "path": os.path.join(ROOT, "p.glb"), "format": "glb", "objects": "a"},
        ):
            with self.assertRaises(wp.RequestError, msg=json.dumps(step)):
                wp.decode(run(step))
        with self.assertRaises(wp.RequestError):
            wp.check_ops([{"op": "delete_object", "object": "a", "extra": 1}])

    def test_import_and_add_take_clip_names_and_nothing_else_in_them(self):
        source = os.path.join(EDITS, "source", "input.glb")
        names = {"human_000000": "Arm stretching", "x" * 255: "y" * 255, "Ação": "Ação de teste"}
        for step in (
            {"type": "import", "key": "n:1", "source": source},
            {"type": "add", "from": "n:1", "to": "n:2", "source": source},
        ):
            checked = wp.decode(run({**step, "clipNames": names}))["steps"][0]
            self.assertEqual(checked["clipNames"], names)
            self.assertNotIn("clipNames", wp.decode(run(step))["steps"][0])
            self.assertEqual(wp.decode(run({**step, "clipNames": {}}))["steps"][0]["clipNames"], {})
            many = {f"clip_{i}": f"Clip {i}" for i in range(wp.MAX_CLIP_NAMES)}
            self.assertEqual(len(wp.decode(run({**step, "clipNames": many}))["steps"][0]["clipNames"]), 5000)
            for bad in (
                [],
                "Walk",
                None,
                {**many, "one more": "One more"},
                {"": "Empty"},
                {"walk": ""},
                {"x" * 256: "Long"},
                {"walk": "y" * 256},
                {"wa\0lk": "Walk"},
                {"walk": "Wa\0lk"},
                {"walk": 1},
                {"walk": None},
                {"walk": ["Walk"]},
            ):
                with self.assertRaises(wp.RequestError, msg=repr(bad)[:80]):
                    wp.decode(run({**step, "clipNames": bad}))

    def test_takes_hiding_and_showing(self):
        hide = {"op": "set_visible", "object": "a", "visible": False}
        self.assertEqual(wp.check_ops([hide, {**hide, "visible": True}])[1]["visible"], True)
        for op in ({**hide, "visible": 0}, {"op": "set_visible", "object": "a"}, {**hide, "extra": 1}):
            with self.assertRaises(wp.RequestError, msg=json.dumps(op)) as caught:
                wp.check_ops([op])
            self.assertEqual(caught.exception.code, "op_invalid")

    def test_takes_weight_edits(self):
        file = {"count": 4, "data": "c" * 64, "file": os.path.join(EDITS, "ops", "c" * 64 + ".bin")}
        ops = [
            {"op": "add_vertex_group", "object": "a", "name": "Arm.L"},
            {"op": "set_weights", "object": "a", "groups": ["Arm.L", "Spine"], **file},
            {"op": "lock_vertex_groups", "object": "a", "groups": ["Spine"], "locked": True},
        ]
        checked = wp.check_ops(ops)
        self.assertEqual(checked[1]["groups"], ["Arm.L", "Spine"])
        self.assertEqual(checked[2]["locked"], True)
        for op in (
            {**ops[0], "name": ""},
            {**ops[0], "name": "x" * 64},
            {**ops[0], "name": "é" * 32},
            {**ops[0], "name": "a\0b"},
            {**ops[0], "extra": 1},
            {**ops[1], "groups": []},
            {**ops[1], "groups": ["Spine", "Spine"]},
            {**ops[1], "groups": ["x"] * (wp.MAX_GROUPS + 1)},
            {**ops[1], "count": 0},
            {**ops[1], "file": os.path.join(os.sep, "tmp", "x.bin")},
            {**ops[2], "locked": 1},
            {k: v for k, v in ops[2].items() if k != "locked"},
        ):
            with self.assertRaises(wp.RequestError, msg=json.dumps(op)) as caught:
                wp.check_ops([op])
            self.assertEqual(caught.exception.code, "op_invalid")
            self.assertEqual(caught.exception.index, 0)

    def test_takes_uv_edits(self):
        file = {"count": 4, "data": "d" * 64, "file": os.path.join(EDITS, "ops", "d" * 64 + ".bin")}
        ops = [
            {"op": "add_uv_layer", "object": "a", "name": "Lightmap", "copy": "UVMap"},
            {"op": "set_uvs", "object": "a", "layer": "Lightmap", **file},
            {"op": "pin_uvs", "object": "a", "layer": "Lightmap", "pinned": True, **file},
            {"op": "set_uv_layer", "object": "a", "layer": "Lightmap", "render": True},
            {"op": "add_uv_layer", "object": "a", "name": "Empty"},
        ]
        checked = wp.check_ops(ops)
        self.assertEqual(checked[0]["copy"], "UVMap")
        self.assertEqual(checked[2]["pinned"], True)
        self.assertEqual(checked[3], {"op": "set_uv_layer", "object": "a", "layer": "Lightmap", "render": True})
        self.assertNotIn("copy", checked[4])
        for op in (
            {**ops[0], "name": ""},
            {**ops[0], "name": "x" * 64},
            {**ops[0], "copy": ""},
            {**ops[0], "extra": 1},
            {**ops[1], "layer": "a\0b"},
            {**ops[1], "count": 0},
            {k: v for k, v in ops[1].items() if k != "layer"},
            {**ops[2], "pinned": 1},
            {**ops[3], "render": False},
            {"op": "set_uv_layer", "object": "a", "layer": "Lightmap"},
        ):
            with self.assertRaises(wp.RequestError, msg=json.dumps(op)) as caught:
                wp.check_ops([op])
            self.assertEqual(caught.exception.code, "op_invalid")
            self.assertEqual(caught.exception.index, 0)

    def test_takes_seams_unwraps_and_packs(self):
        file = {"count": 4, "data": "d" * 64, "file": os.path.join(EDITS, "ops", "d" * 64 + ".bin")}
        out = os.path.join(EDITS, "ops")
        ops = [
            {"op": "mark_seams", "object": "a", "seam": True, **file},
            {
                "op": "unwrap_uvs",
                "object": "a",
                "layer": "UVMap",
                "method": "ANGLE_BASED",
                "fill_holes": True,
                "correct_aspect": True,
                "margin": 0.01,
                "out": out,
                **file,
            },
            {
                "op": "pack_uvs",
                "object": "a",
                "layer": "UVMap",
                "rotate": True,
                "rotate_method": "ANY",
                "scale": True,
                "margin": 0,
                "pin": True,
                "pin_method": "LOCKED",
                "shape": "CONCAVE",
                "merge_overlap": False,
                "tile": [1, 2],
                "out": out,
                **file,
            },
        ]
        checked = wp.check_ops(ops)
        self.assertEqual(checked[0]["seam"], True)
        self.assertNotIn("keep_bounds", checked[1])
        self.assertEqual(checked[1]["out"], out)
        self.assertEqual(checked[2]["tile"], [1, 2])
        self.assertEqual(checked[2]["margin"], 0.0)
        self.assertEqual(wp.check_ops([{**ops[1], "keep_bounds": True}])[0]["keep_bounds"], True)
        for op in (
            {**ops[0], "seam": 1},
            {**ops[0], "layer": "UVMap"},
            {**ops[1], "method": "SMART"},
            {**ops[1], "margin": 0.6},
            {**ops[1], "margin": True},
            {**ops[1], "fill_holes": "yes"},
            {**ops[1], "out": os.path.join(os.sep, "tmp", "ops")},
            {k: v for k, v in ops[1].items() if k != "out"},
            {**ops[1], "rotate": True},
            {**ops[2], "tile": [10, 0]},
            {**ops[2], "tile": [0, -1]},
            {**ops[2], "tile": [0]},
            {**ops[2], "pin_method": "PINNED"},
            {**ops[2], "shape": "ROUND"},
            {**ops[2], "rotate_method": "SOME"},
            {k: v for k, v in ops[2].items() if k != "merge_overlap"},
        ):
            with self.assertRaises(wp.RequestError, msg=json.dumps(op)) as caught:
                wp.check_ops([op])
            self.assertEqual(caught.exception.code, "op_invalid")
            self.assertEqual(caught.exception.index, 0)

    def test_bad_lines_keep_their_id_when_they_have_one(self):
        with self.assertRaises(wp.RequestError):
            wp.decode(b"not json\n")
        self.assertEqual(wp.request_id(run({"type": "nope"}, request_id="abc")), "abc")
        self.assertIsNone(wp.request_id(b"[1, 2]"))
        with self.assertRaises(wp.RequestError):
            wp.decode(b"x" * (wp.MAX_LINE_BYTES + 1))

    def test_answers_start_their_own_line(self):
        data = wp.encode({"id": "a", "ok": True})
        self.assertTrue(data.startswith(b"\n" + wp.MARK.encode()))
        self.assertTrue(data.endswith(b"\n"))


@unittest.skipUnless(WITH_BLENDER, "requires Blender")
class BridgeFacesTests(unittest.TestCase):
    def setUp(self):
        from addon import topology

        self.topology = topology
        self.mesh = bpy.data.meshes.new("Bridge")
        self.obj = bpy.data.objects.new("Bridge", self.mesh)
        self.addCleanup(bpy.data.meshes.remove, self.mesh)
        self.addCleanup(bpy.data.objects.remove, self.obj)
        self.mesh.from_pydata([(0, 0, 0), (2, 0, 0), (0, 2, 0)], [], [(0, 1, 2)])
        self.mesh.update()
        for name in ("First", "Second"):
            material = bpy.data.materials.new(name)
            self.addCleanup(bpy.data.materials.remove, material)
            self.mesh.materials.append(material)
        face = self.mesh.polygons[0]
        face.material_index = 1
        face.use_smooth = True
        uvs = self.mesh.uv_layers.new().uv
        for i, uv in enumerate(((0, 0), (1, 0), (0, 1))):
            uvs[i].vector = uv
        group = self.obj.vertex_groups.new(name="Group")
        group.add([0], 1, "REPLACE")
        group.add([1], 0.5, "REPLACE")
        self.obj.shape_key_add(name="Basis")
        raised = self.obj.shape_key_add(name="Raised")
        for i, value in enumerate((1, 3, 5)):
            raised.data[i].co.z = value
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.file = Path(directory.name) / "bridge.bin"

    def build(self, data, count):
        self.file.write_bytes(data)
        op = dict(op="bridge_faces", object="a", count=count, data=meshfile.digest(data), file=self.file)
        ready = self.topology.check(op, self.mesh, [self.obj], self.topology.Topology(self.mesh))
        return self.topology.apply(self.mesh, op, ready)

    def check_face(self, index, expected, material=1, smooth=True):
        face = self.mesh.polygons[index]
        actual = list(face.vertices)
        i = actual.index(expected[0])
        self.assertEqual(actual[i:] + actual[:i], expected)
        self.assertEqual(face.material_index, material)
        self.assertEqual(face.use_smooth, smooth)
        for loop in face.loop_indices:
            self.assertEqual(tuple(self.mesh.uv_layers.active.uv[loop].vector), (0, 0))

    def test_builds_ordered_faces_and_blends_new_vertices(self):
        faces = [[1, 0, 3], [2, 1, 3]]
        report = self.build(bridge_file(faces, like=[0, 0xffffffff]), 2)
        self.assertEqual(report["loops"], 2)
        self.assertEqual(report["added"], {"vertices": 1, "edges": 3, "faces": 2})
        self.assertEqual(report["select"], {"component": "faces", "indices": [1, 2]})
        self.check_face(1, faces[0])
        self.check_face(2, faces[1], material=0, smooth=False)
        self.assertEqual(tuple(self.mesh.vertices[3].co), (2, -2, 0))
        self.assertAlmostEqual(self.obj.vertex_groups[0].weight(3), 0.5)
        self.assertEqual(tuple(self.mesh.shape_keys.key_blocks["Raised"].data[3].co), (2, -2, 3))
        for edge in self.mesh.edges:
            self.assertFalse(edge.use_seam or edge.use_edge_sharp)

    def test_splits_the_requested_edge_and_preserves_its_data(self):
        edge = next(e for e in self.mesh.edges if set(e.vertices) == {0, 1})
        edge.use_seam = edge.use_edge_sharp = True
        faces = [[1, 4, 3], [4, 0, 3]]
        self.build(bridge_file(faces, split={"edge": edge.index, "vertex": 1}), 2)
        for i, face in enumerate(faces, 1):
            self.check_face(i, face)
        self.assertEqual(tuple(self.mesh.vertices[4].co), (1, 0, 0))
        self.assertAlmostEqual(self.obj.vertex_groups[0].weight(4), 0.75)
        self.assertEqual(tuple(self.mesh.shape_keys.key_blocks["Raised"].data[4].co), (1, 0, 2))
        corner = next(l for l in self.mesh.polygons[0].loop_indices if self.mesh.loops[l].vertex_index == 4)
        self.assertEqual(tuple(self.mesh.uv_layers.active.uv[corner].vector), (0.5, 0))
        for edge in self.mesh.edges:
            marked = set(edge.vertices) in ({0, 4}, {1, 4})
            self.assertEqual(edge.use_seam, marked)
            self.assertEqual(edge.use_edge_sharp, marked)

    def test_keeps_junction_marks_when_two_or_three_sheets_are_replaced(self):
        positions = [(0, 0, 0), (2, 0, 0), (0, 2, 0), (0, 0, 2), (0, -2, 0), (2, 2, 0)]
        sheets = [(0, 1, 2), (1, 0, 3), (0, 1, 4), (2, 1, 5)]
        # Faces 0 and 3 meet at a regular interior edge while faces 0, 1 and 2 share a junction.
        for replaced in ([0, 1, 3], [0, 1, 2, 3]):
            with self.subTest(replaced=replaced):
                mesh = bpy.data.meshes.new("Junction")
                obj = bpy.data.objects.new("Junction", mesh)
                self.addCleanup(bpy.data.meshes.remove, mesh)
                self.addCleanup(bpy.data.objects.remove, obj)
                self.mesh, self.obj = mesh, obj
                mesh.from_pydata(positions, [], sheets)
                mesh.update()
                for edge in mesh.edges:
                    if set(edge.vertices) in ({0, 1}, {1, 2}):
                        edge.use_seam = edge.use_edge_sharp = True
                faces = [sheets[i] for i in replaced]
                self.build(bridge_file(
                    faces, remove=replaced, positions=[], sourceVertices=[], sourceWeights=[],
                    like=[0xffffffff] * len(faces),
                ), len(faces))
                for ends, expected in (({0, 1}, True), ({1, 2}, False)):
                    edge = next(e for e in mesh.edges if set(e.vertices) == ends)
                    self.assertEqual(edge.use_seam, expected)
                    self.assertEqual(edge.use_edge_sharp, expected)

    def test_refuses_invalid_data_and_discards_a_partly_built_bridge(self):
        for data, count, code in (
            (bridge_file([[1, 0, 5]]), 1, "op_invalid"),
            (bridge_file([[1, 1, 3]]), 1, "op_invalid"),
            (bridge_file([[1, 0, 3]]), 2, "op_invalid"),
            (bridge_file([[1, 0, 3]], split={"edge": 8, "vertex": 1}), 1, "op_invalid"),
            (bridge_file([[1, 0, 3], [0, 1, 2]]), 2, "op_failed"),
        ):
            with self.assertRaises(wp.RequestError) as caught:
                self.build(data, count)
            self.assertEqual(caught.exception.code, code)
            self.assertEqual(len(self.mesh.vertices), 3)
            self.assertEqual(len(self.mesh.edges), 3)
            self.assertEqual([tuple(f.vertices) for f in self.mesh.polygons], [(0, 1, 2)])
            self.assertEqual(len(self.mesh.shape_keys.key_blocks["Raised"].data), 3)

    def test_refuses_a_mesh_with_a_modifier_that_uses_vertex_indices(self):
        self.obj.modifiers.new("Hook", "HOOK")
        with self.assertRaises(wp.RequestError) as caught:
            self.build(bridge_file([[1, 0, 3]]), 1)
        self.assertEqual(caught.exception.code, "op_unsupported")
        self.assertEqual(str(caught.exception), "Hook")


@unittest.skipUnless(WITH_BLENDER, "requires Blender")
class ExtrudeAndHideTests(unittest.TestCase):
    def setUp(self):
        from addon import topology

        self.topology = topology
        self.mesh = bpy.data.meshes.new("Mesh edits")
        self.obj = bpy.data.objects.new("Mesh edits", self.mesh)
        self.addCleanup(bpy.data.meshes.remove, self.mesh)
        self.addCleanup(bpy.data.objects.remove, self.obj)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.file = Path(directory.name) / "components.bin"

    def op(self, kind, data, count):
        self.file.write_bytes(data)
        return dict(op=kind, object="a", count=count, data=meshfile.digest(data), file=self.file)

    def extrude(self, data, count):
        op = self.op("extrude", data, count)
        ready = self.topology.check(op, self.mesh, [self.obj], self.topology.Topology(self.mesh))
        return self.topology.apply(self.mesh, op, ready)

    def hide(self, hidden, *indices):
        op = self.op("hide_faces", face_file(*indices), len(indices))
        ready = self.topology.check_face_hide(op, self.mesh)
        self.topology.set_face_hide(self.mesh, ready, hidden)

    def test_offsets_follow_coincident_sources_in_the_basis_and_other_keys(self):
        self.mesh.from_pydata([(0, 0, 0), (0, 0, 0)], [], [])
        self.obj.shape_key_add(name="Basis")
        raised = self.obj.shape_key_add(name="Raised")
        raised.value = 1.0
        raised.data[0].co.z = 2
        raised.data[1].co.z = 4
        new = self.extrude(extrude_file("vertices", vertices=[0, 1], offsets=[1, 0, 0, 0, 1, 0]), 2)
        self.assertEqual(new["select"], {"component": "vertices", "indices": [2, 3]})
        basis = self.mesh.shape_keys.reference_key.data
        raised = self.mesh.shape_keys.key_blocks["Raised"].data
        edges = {frozenset(e.vertices) for e in self.mesh.edges}
        for source, rest, shape in ((0, (1, 0, 0), (1, 0, 2)), (1, (0, 1, 0), (0, 1, 4))):
            copy = next(v for v in new["select"]["indices"] if frozenset((source, v)) in edges)
            self.assertEqual(tuple(self.mesh.vertices[copy].co), rest)
            self.assertEqual(tuple(basis[copy].co), rest)
            self.assertEqual(tuple(raised[copy].co), shape)
        self.assertIsNone(self.mesh.attributes.get("extrude source"))

    def test_extrudes_standalone_components_along_with_a_region(self):
        self.mesh.from_pydata(
            [(0, 0, 0), (1, 0, 0), (0, 1, 0), (2, 0, 0), (3, 0, 0), (4, 0, 0)],
            [(3, 4)], [(0, 1, 2)],
        )
        report = self.extrude(extrude_file(
            "region", faces=[0], edges=range(4), vertices=range(6),
            offsets=[n for vertex in range(6) for n in (0, 0, vertex + 1)],
        ), 1)
        self.assertEqual(report["added"], {"vertices": 6, "edges": 10, "faces": 5})
        self.assertEqual(report["select"]["component"], "faces")
        cap = self.mesh.polygons[report["select"]["indices"][0]]
        self.assertEqual({tuple(self.mesh.vertices[v].co) for v in cap.vertices}, {(0, 0, 1), (1, 0, 2), (0, 1, 3)})
        copy_by_place = {tuple(v.co): v.index for v in self.mesh.vertices}
        a, b, alone = (copy_by_place[place] for place in ((2, 0, 4), (3, 0, 5), (4, 0, 6)))
        edges = {frozenset(e.vertices) for e in self.mesh.edges}
        self.assertIn(frozenset((a, b)), edges)
        self.assertIn(frozenset((5, alone)), edges)

    def test_edge_extrusion_also_moves_the_individual_vertex_but_selects_the_far_edge(self):
        self.mesh.from_pydata([(0, 0, 0), (1, 0, 0), (2, 0, 0)], [(0, 1)], [])
        report = self.extrude(extrude_file(
            "edges", edges=[0], vertices=[0, 1, 2], offsets=[0, 1, 0, 0, 2, 0, 0, 3, 0],
        ), 1)
        self.assertEqual(report["added"], {"vertices": 3, "edges": 4, "faces": 1})
        self.assertEqual(report["select"]["component"], "edges")
        far = self.mesh.edges[report["select"]["indices"][0]]
        self.assertEqual({tuple(self.mesh.vertices[v].co) for v in far.vertices}, {(0, 1, 0), (1, 2, 0)})
        self.assertIn((2, 3, 0), [tuple(v.co) for v in self.mesh.vertices])

    def test_refuses_invalid_extrude_lists_and_offsets_before_editing(self):
        self.mesh.from_pydata([(0, 0, 0), (1, 0, 0), (0, 1, 0)], [], [(0, 1, 2)])
        valid = dict(vertices=[0, 1, 2], offsets=[0, 0, 1] * 3, faces=[0], edges=[0, 1, 2])
        for change, message in (
            ({"edges": [0, 0, 1, 2]}, "edges must exist"),
            ({"vertices": [1, 0, 2]}, "vertices must exist"),
            ({"faces": [1]}, "faces must exist"),
            ({"vertices": [0, 1], "offsets": [0, 0, 1] * 2}, "both vertices"),
            ({"edges": [0, 1]}, "all the edges"),
            ({"offsets": [0, 0, 1]}, "not a file of an extrude"),
            ({"offsets": [float("nan"), 0, 1] * 3}, "offsets must be numbers"),
            ({"faces": []}, "both need faces"),
        ):
            with self.assertRaisesRegex(wp.RequestError, message) as caught:
                self.extrude(extrude_file("region", **{**valid, **change}), 1)
            self.assertEqual(caught.exception.code, "op_invalid")
            self.assertEqual(len(self.mesh.vertices), 3)
            self.assertEqual(len(self.mesh.polygons), 1)

    def test_hides_only_exclusively_used_components_and_clears_hidden_selection(self):
        self.mesh.from_pydata(
            [(0, 0, 0), (1, 0, 0), (0, 1, 0), (1, 1, 0), (2, 0, 0), (3, 0, 0), (4, 0, 0)],
            [(4, 5)], [(0, 1, 2), (1, 3, 2)],
        )
        collections = (self.mesh.vertices, self.mesh.edges, self.mesh.polygons)
        for collection in collections:
            for item in collection:
                item.select = True
        self.hide(True, 0)
        self.assertEqual([v.index for v in self.mesh.vertices if v.hide], [0])
        self.assertEqual({frozenset(e.vertices) for e in self.mesh.edges if e.hide}, {frozenset((0, 1)), frozenset((0, 2))})
        self.assertEqual([f.index for f in self.mesh.polygons if f.hide], [0])
        for collection in collections:
            self.assertTrue(all(item.select != item.hide for item in collection))
        # An edge of a hidden face can be extruded by a plan. The new side and its edges are shown.
        edge = next(e.index for e in self.mesh.edges if set(e.vertices) == {0, 1})
        self.extrude(extrude_file("edges", edges=[edge], vertices=[0, 1], offsets=[0, 0, 1] * 2), 1)
        self.assertEqual([f.index for f in self.mesh.polygons if f.hide], [0])
        self.assertFalse(self.mesh.vertices[0].hide)
        self.assertFalse(self.mesh.edges[edge].hide)
        self.hide(False, 0)
        for collection in collections:
            self.assertFalse(any(item.hide for item in collection))


@unittest.skipUnless(WITH_BLENDER, "requires Blender")
class ShadingTests(unittest.TestCase):
    def setUp(self):
        import math

        from addon import shading

        self.shading = shading
        # A strip of three quads: the first two meet at 20 degrees, the last two at 90.
        bend = math.radians(20)
        x1, z1 = 1 + math.cos(bend), math.sin(bend)
        x2, z2 = x1 - math.sin(bend), z1 + math.cos(bend)
        points = [(0, 0, 0), (1, 0, 0), (x1, 0, z1), (x2, 0, z2)]
        vertices = [(x, y, z) for x, _, z in points for y in (0, 1)]
        faces = [(0, 2, 3, 1), (2, 4, 5, 3), (4, 6, 7, 5)]
        self.mesh = bpy.data.meshes.new("Shading")
        self.obj = bpy.data.objects.new("Shading", self.mesh)
        self.addCleanup(bpy.data.meshes.remove, self.mesh)
        self.addCleanup(bpy.data.objects.remove, self.obj)
        self.mesh.from_pydata(vertices, [], faces)
        self.mesh.update()

    def edge(self, a, b):
        return next(e for e in self.mesh.edges if set(e.vertices) == {a, b})

    def sharp(self):
        return {tuple(sorted(e.vertices)) for e in self.mesh.edges if e.use_edge_sharp}

    def test_smooth_by_angle_marks_steep_edges_and_keeps_marked_ones(self):
        self.edge(0, 1).use_edge_sharp = True
        self.shading.apply(self.mesh, {"op": "set_shading", "object": "a", "smooth": True, "angle": 30})
        self.assertTrue(all(face.use_smooth for face in self.mesh.polygons))
        self.assertEqual(self.sharp(), {(0, 1), (4, 5)})
        self.assertEqual(self.shading.summary(self.mesh), "smooth")
        self.assertEqual(self.shading.angle(self.mesh), 30)
        # A larger angle marks nothing new and clears nothing.
        self.shading.apply(self.mesh, {"op": "set_shading", "object": "a", "smooth": True, "angle": 180})
        self.assertEqual(self.sharp(), {(0, 1), (4, 5)})
        self.assertEqual(self.shading.angle(self.mesh), 180)
        self.shading.apply(self.mesh, {"op": "set_shading", "object": "a", "smooth": True, "angle": 10})
        self.assertEqual(self.sharp(), {(0, 1), (2, 3), (4, 5)})

    def test_matches_blenders_smooth_by_angle_keeping_sharp_edges(self):
        self.edge(0, 1).use_edge_sharp = True
        twin = self.mesh.copy()
        self.addCleanup(bpy.data.meshes.remove, twin)
        other = bpy.data.objects.new("Twin", twin)
        self.addCleanup(bpy.data.objects.remove, other)
        bpy.context.scene.collection.objects.link(other)
        with bpy.context.temp_override(
            object=other, active_object=other, selected_objects=[other], selected_editable_objects=[other]
        ):
            bpy.ops.object.shade_smooth_by_angle(angle=0.4, keep_sharp_edges=True)
        self.shading.apply(
            self.mesh, {"op": "set_shading", "object": "a", "smooth": True, "angle": 0.4 * 180 / 3.141592653589793}
        )
        self.assertEqual(self.sharp(), {tuple(sorted(e.vertices)) for e in twin.edges if e.use_edge_sharp})
        self.assertEqual([f.use_smooth for f in self.mesh.polygons], [f.use_smooth for f in twin.polygons])

    def test_flat_sets_every_face_flat_and_leaves_marks_and_the_angle(self):
        self.shading.apply(self.mesh, {"op": "set_shading", "object": "a", "smooth": True, "angle": 30})
        self.mesh.polygons[0].use_smooth = False
        self.assertEqual(self.shading.summary(self.mesh), "mixed")
        self.shading.apply(self.mesh, {"op": "set_shading", "object": "a", "smooth": False})
        self.assertFalse(any(face.use_smooth for face in self.mesh.polygons))
        self.assertEqual(self.sharp(), {(4, 5)})
        self.assertEqual(self.shading.summary(self.mesh), "flat")
        self.assertEqual(self.shading.angle(self.mesh), 30)

    def test_reads_no_angle_when_none_was_kept_or_it_is_out_of_range(self):
        self.assertIsNone(self.shading.angle(self.mesh))
        for bad in (True, "30", 200, -1):
            self.mesh[self.shading.ANGLE_PROP] = bad
            self.assertIsNone(self.shading.angle(self.mesh))


class MeshFileTests(unittest.TestCase):
    def test_reads_extrude_arrays_and_the_offset_layout_for_each_face(self):
        mode, raw = meshfile.read_extrude(extrude_file(
            "faces", faces=[2, 5], edges=[1, 3], vertices=[1, 2, 3], offsets=[1, 2, 3, 4, 5, 6],
        ))
        self.assertEqual(mode, "faces")
        self.assertEqual(struct.unpack("<2I", raw["faces"]), (2, 5))
        self.assertEqual(struct.unpack("<6f", raw["offsets"]), (1, 2, 3, 4, 5, 6))
        for data in (
            extrude_file("faces", faces=[2, 5], vertices=[1, 2, 3], offsets=[0] * 9),
            extrude_file("other", vertices=[1], offsets=[0, 0, 1]),
            face_file(0),
        ):
            with self.assertRaisesRegex(ValueError, "not a file of an extrude"):
                meshfile.read_extrude(data)

    def test_packs_aligned_arrays_with_a_header(self):
        positions = array.array("f", [0, 0, 0, 1, 0, 0, 0, 1, 0])
        loops = array.array("I", [0, 1, 2])
        flags = array.array("B", [1, 0, 1])
        data = meshfile.pack(
            [("positions", "f32", positions), ("loopVertex", "u32", loops), ("seam", "u8", flags)],
            {"counts": {"vertices": 3}},
        )
        header = meshfile.read_header(data)
        self.assertEqual(header["counts"], {"vertices": 3})
        _magic, _version, length = struct.unpack_from("<4sII", data, 0)
        start = 12 + length + (16 - (12 + length) % 16) % 16
        for entry in header["arrays"]:
            self.assertEqual((start + entry["offset"]) % 16, 0)
        listed = {entry["name"]: entry for entry in header["arrays"]}
        self.assertEqual(listed["positions"]["length"], 9)
        offset = start + listed["loopVertex"]["offset"]
        self.assertEqual(list(struct.unpack_from("<3I", data, offset)), [0, 1, 2])
        offset = start + listed["seam"]["offset"]
        self.assertEqual(list(data[offset : offset + 3]), [1, 0, 1])

    def test_the_same_mesh_gives_the_same_bytes(self):
        arrays = [("positions", "f32", array.array("f", [1, 2, 3]))]
        first = meshfile.pack(arrays, {"counts": {"vertices": 1}})
        second = meshfile.pack(arrays, {"counts": {"vertices": 1}})
        self.assertEqual(meshfile.digest(first), meshfile.digest(second))

    def test_reads_vertex_files_as_the_host_writes_them(self):
        data = meshfile.pack(
            [
                ("indices", "u32", array.array("I", [2, 7])),
                ("positions", "f32", array.array("f", [1, 2, 3, 4, 5, 6])),
            ],
            {"kind": "vertices", "counts": {"vertices": 2}},
        )
        count, indices, positions = meshfile.read_vertex_positions(data)
        self.assertEqual(count, 2)
        self.assertEqual(list(struct.unpack("<2I", indices)), [2, 7])
        self.assertEqual(list(struct.unpack("<6f", positions)), [1, 2, 3, 4, 5, 6])
        for damaged in (
            data[:40],
            b"NOPE" + data[4:],
            meshfile.pack(
                [("indices", "u32", array.array("I", [2]))],
                {"kind": "vertices", "counts": {"vertices": 1}},
            ),
            meshfile.pack(
                [
                    ("indices", "u32", array.array("I", [2, 7])),
                    ("positions", "f32", array.array("f", [1, 2, 3])),
                ],
                {"kind": "vertices", "counts": {"vertices": 2}},
            ),
        ):
            with self.assertRaises(ValueError):
                meshfile.read_vertex_positions(damaged)

    def test_reads_component_files_as_the_host_writes_them(self):
        data = meshfile.pack(
            [("indices", "u32", array.array("I", [3, 8, 9]))],
            {"kind": "components", "component": "edges", "counts": {"items": 3}},
        )
        component, count, indices = meshfile.read_components(data)
        self.assertEqual((component, count), ("edges", 3))
        self.assertEqual(list(struct.unpack("<3I", indices)), [3, 8, 9])
        for header in (
            {"kind": "vertices", "component": "edges", "counts": {"items": 3}},
            {"kind": "components", "component": "loops", "counts": {"items": 3}},
            {"kind": "components", "component": "edges", "counts": {"items": 2}},
        ):
            damaged = meshfile.pack([("indices", "u32", array.array("I", [3, 8, 9]))], header)
            with self.assertRaises(ValueError):
                meshfile.read_components(damaged)

    def test_reads_corner_files_only_where_asked(self):
        data = meshfile.pack(
            [("indices", "u32", array.array("I", [0, 5]))],
            {"kind": "components", "component": "corners", "counts": {"items": 2}},
        )
        self.assertEqual(meshfile.read_components(data, ("corners",))[:2], ("corners", 2))
        with self.assertRaises(ValueError):
            meshfile.read_components(data)

    def test_reads_uv_files_as_the_host_writes_them(self):
        data = meshfile.pack(
            [
                ("corners", "u32", array.array("I", [2, 7])),
                ("uvs", "f32", array.array("f", [0.25, 0.5, 1, 0])),
            ],
            {"kind": "uvs", "counts": {"corners": 2}},
        )
        count, corners, uvs = meshfile.read_uvs(data)
        self.assertEqual(count, 2)
        self.assertEqual(list(struct.unpack("<2I", corners)), [2, 7])
        self.assertEqual(list(struct.unpack("<4f", uvs)), [0.25, 0.5, 1, 0])
        for damaged in (
            data.replace(b'"corners":2', b'"corners":3'),
            data.replace(b'"kind":"uvs"', b'"kind":"uvz"'),
            meshfile.pack(
                [("corners", "u32", array.array("I", [2])), ("uvs", "f32", array.array("f", [0]))],
                {"kind": "uvs", "counts": {"corners": 1}},
            ),
        ):
            with self.assertRaises(ValueError):
                meshfile.read_uvs(damaged)

    def test_reads_weight_files_as_the_host_writes_them(self):
        data = meshfile.pack(
            [
                ("vertices", "u32", array.array("I", [1, 1, 4])),
                ("groups", "u16", array.array("H", [0, 2, 1])),
                ("weights", "f32", array.array("f", [0.5, 0.25, 1])),
            ],
            {"kind": "weights", "counts": {"weights": 3}},
        )
        count, vertices, groups, weights = meshfile.read_weights(data)
        self.assertEqual(count, 3)
        self.assertEqual(list(struct.unpack("<3I", vertices)), [1, 1, 4])
        self.assertEqual(list(struct.unpack("<3H", groups)), [0, 2, 1])
        self.assertEqual(list(struct.unpack("<3f", weights)), [0.5, 0.25, 1])
        for damaged in (
            meshfile.pack(
                [("vertices", "u32", array.array("I", [1]))],
                {"kind": "weights", "counts": {"weights": 1}},
            ),
            meshfile.pack(
                [
                    ("vertices", "u32", array.array("I", [1])),
                    ("groups", "u32", array.array("I", [0])),
                    ("weights", "f32", array.array("f", [1])),
                ],
                {"kind": "weights", "counts": {"weights": 1}},
            ),
            data.replace(b'"weights":3', b'"weights":2'),
        ):
            with self.assertRaises(ValueError):
                meshfile.read_weights(damaged)

    def test_refuses_unknown_types(self):
        with self.assertRaises(ValueError):
            meshfile.pack([("x", "f64", array.array("d", [1.0]))])


class _Matrix:
    """A stand-in for mathutils.Matrix: only its determinant matters here."""

    def __init__(self, determinant=1.0):
        self.value = determinant

    def copy(self):
        return _Matrix(self.value)

    def determinant(self):
        return self.value

    @staticmethod
    def Identity(size):
        return _Matrix(1.0)


class _Mesh:
    def __init__(self):
        self.vertices = [object()]
        self.users = 1
        self.calls = []
        self.name = ""

    def transform(self, matrix, shape_keys=False):
        self.calls.append(("transform", matrix.determinant()))

    def flip_normals(self):
        self.calls.append(("flip",))

    def update(self):
        pass


class _Object:
    def __init__(self, determinant):
        self.type = "MESH"
        self.data = _Mesh()
        self.parent = None
        self.modifiers = []
        self.matrix_world = _Matrix(determinant)
        self.name = "part"


class AssembleTests(unittest.TestCase):
    def joined(self, determinant):
        from unittest import mock

        from addon import assemble

        obj = _Object(determinant)
        with mock.patch.object(assemble, "Matrix", _Matrix), mock.patch.object(
            assemble, "_centre", lambda mesh: None
        ), mock.patch.object(assemble, "_remove", lambda objects: None):
            assemble._joined([obj], "Arm")
        return obj.data.calls

    def test_a_mirroring_node_is_baked_with_its_faces_turned_out(self):
        # A GLB node with a scale of -1 along X: baking it reverses the faces, so they're turned back.
        calls = self.joined(-1.0)
        self.assertIn(("transform", -1.0), calls)
        self.assertEqual(calls.count(("flip",)), 1)
        self.assertGreater(calls.index(("flip",)), calls.index(("transform", -1.0)))

    def test_a_plain_node_is_baked_as_it_is(self):
        calls = self.joined(1.0)
        self.assertIn(("transform", 1.0), calls)
        self.assertNotIn(("flip",), calls)


if __name__ == "__main__":
    if WITH_BLENDER:
        suite = unittest.TestSuite(
            unittest.defaultTestLoader.loadTestsFromTestCase(case)
            for case in (BridgeFacesTests, ExtrudeAndHideTests, ShadingTests)
        )
        if not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful():
            raise RuntimeError("Bridge tests failed")
    else:
        unittest.main()
