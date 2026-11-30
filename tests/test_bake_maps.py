# SPDX-License-Identifier: GPL-3.0-or-later
"""The bake maps command's job checks, which run without Blender."""

import json
import os
import sys
import tempfile
import unittest
import uuid

sys.path.insert(0, os.path.dirname(__file__))
import blender_stubs  # noqa: E402, F401

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from addon import bake_maps  # noqa: E402


def make_job(root, images=("color.png", "orm.png", "gray.png"), **overrides):
    folder = os.path.join(root, f"bake-{uuid.uuid4()}")
    os.makedirs(folder)
    for name in images:
        with open(os.path.join(folder, name), "wb") as handle:
            handle.write(b"\x89PNG")
    data = {
        "schema": 1,
        "input": "input.glb",
        "repeat": 4,
        "maps": {
            "color": {"op": "adjust", "strength": 0.5},
            "normal": {"op": "remove"},
            "roughness": {"op": "replace", "image": "orm.png", "channel": "g", "strength": 1},
            "metalness": {"op": "keep"},
            "height": {"op": "replace", "image": "gray.png", "strength": 1.5, "display": "bump"},
        },
        **overrides,
    }
    with open(os.path.join(folder, "job.json"), "w", encoding="utf-8") as handle:
        json.dump(data, handle)
    return folder


def replace(**fields):
    return {"op": "replace", "image": "color.png", "strength": 1, **fields}


class BakeJobTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()

    def test_loads_a_job_with_a_map_per_channel(self):
        job = bake_maps.load(make_job(self.root))
        self.assertEqual(job.format, "glb")
        self.assertEqual(job.result_name, "result.glb")
        self.assertEqual(job.repeat, 4)
        self.assertEqual(job.map("color"), bake_maps.Map(op="adjust", strength=0.5))
        self.assertEqual(job.map("roughness").channel, "g")
        self.assertEqual(job.map("height").display, "bump")
        # A channel the job leaves out stays as the file has it.
        self.assertEqual(job.map("emissive").op, "keep")
        self.assertEqual(job.map("metalness").op, "keep")

    def test_bakes_an_fbx_or_an_obj_in_its_own_format(self):
        fbx = bake_maps.load(make_job(self.root, input="input.fbx", maps={}))
        self.assertEqual((fbx.format, fbx.result_name), ("fbx", "result.fbx"))
        obj = bake_maps.load(make_job(self.root, input="input/Box (1)/box.obj", maps={}))
        self.assertEqual((obj.format, obj.result_name), ("obj", "result.zip"))
        self.assertTrue(obj.input_path.endswith(os.path.join("input", "Box (1)", "box.obj")))

    def test_fbx_and_obj_take_one_gray_image_per_map(self):
        gray = {"roughness": replace(image="gray.png", channel="gray")}
        bake_maps.load(make_job(self.root, input="input.fbx", maps=gray))
        bake_maps.load(make_job(self.root, input="input/box.obj", maps=gray))
        for fmt in ("input.fbx", "input/box.obj"):
            with self.assertRaises(bake_maps.JobError, msg=fmt):
                bake_maps.load(make_job(self.root, input=fmt, maps={"roughness": replace(channel="g")}))

    def test_refuses_what_leaves_the_folder_or_isnt_known(self):
        for overrides in (
            {"schema": 2},
            {"input": "../input.glb"},
            {"input": "input/../../x.obj"},
            {"input": "/etc/input.glb"},
            {"input": "input.stl"},
            {"input": "input.usdz"},
            {"input": "input/model.mtl"},
            {"repeat": 0},
            {"repeat": -1},
            {"repeat": 65},
            {"repeat": "4"},
            {"repeat": True},
            {"extra": 1},
            {"maps": []},
            {"maps": {"albedo": {"op": "keep"}}},
            {"maps": {"color": "keep"}},
            {"maps": {"color": {"op": "tint"}}},
            {"maps": {"color": {"op": "keep", "strength": 1}}},
            {"maps": {"color": {"op": "remove", "image": "color.png"}}},
            {"maps": {"color": {"op": "adjust", "strength": -0.1}}},
            {"maps": {"color": {"op": "adjust", "strength": 11}}},
            {"maps": {"color": {"op": "adjust", "strength": float("nan")}}},
            {"maps": {"color": {"op": "adjust", "strength": None}}},
            {"maps": {"color": replace(image="../color.png")}},
            {"maps": {"color": replace(image="sub/color.png")}},
            {"maps": {"color": replace(image="color.webp")}},
            {"maps": {"color": replace(image="missing.png")}},
            {"maps": {"color": replace(image="job.json")}},
            {"maps": {"color": replace(channel="r")}},
            {"maps": {"roughness": replace()}},
            {"maps": {"roughness": replace(channel="a")}},
            {"maps": {"height": replace()}},
            {"maps": {"height": replace(display="parallax")}},
            {"maps": {"normal": replace(display="bump")}},
        ):
            with self.assertRaises(bake_maps.JobError, msg=str(overrides)):
                bake_maps.load(make_job(self.root, **overrides))

    def test_takes_an_image_per_packed_size_for_a_packed_map(self):
        sizes = {"8x8": "orm.png", "16x32": "gray.png"}
        job = bake_maps.load(
            make_job(self.root, maps={"roughness": replace(image="color.png", channel="g", sizes=sizes)})
        )
        self.assertEqual(job.map("roughness").sizes, (((8, 8), "orm.png"), ((16, 32), "gray.png")))
        for bad in (
            {"8x8": "missing.png"},
            {"8x8": "../orm.png"},
            {"8": "orm.png"},
            {"0x8": "orm.png"},
            {"8x8x8": "orm.png"},
            {f"{i + 1}x1": "orm.png" for i in range(65)},
            ["orm.png"],
        ):
            with self.assertRaises(bake_maps.JobError, msg=str(bad)[:60]):
                bake_maps.load(make_job(self.root, maps={"roughness": replace(channel="g", sizes=bad)}))
        # Only a map read from one color of a packed image takes them.
        with self.assertRaises(bake_maps.JobError):
            bake_maps.load(make_job(self.root, maps={"color": replace(sizes={"8x8": "orm.png"})}))

    def test_reads_mtllib_lines_as_blender_does(self):
        folder = os.path.join(self.root, "obj")
        os.makedirs(os.path.join(folder, "mats"))
        for name in ("box.mtl", "my box.mtl", "a.mtl", "b.mtl", os.path.join("mats", "c.mtl")):
            with open(os.path.join(folder, name), "w", encoding="utf-8") as handle:
                handle.write("newmtl M\n")
        exists = lambda name: bake_maps._library_path(folder, name, self.root) is not None  # noqa: E731
        for line, wanted in (
            ('"box.mtl"', ["box.mtl"]),
            ("my box.mtl", ["my box.mtl"]),
            ('"my box.mtl"', ["my box.mtl"]),
            ("a.mtl b.mtl", ["a.mtl", "b.mtl"]),
            ('"a.mtl" "b.mtl"', ["a.mtl", "b.mtl"]),
            ("mats/c.mtl", ["mats/c.mtl"]),
            ("mats\\c.mtl", ["mats\\c.mtl"]),
        ):
            names = bake_maps.mtl_libraries(line, exists)
            self.assertEqual(names, wanted, line)
            self.assertTrue(all(exists(name) for name in names), line)
        # Nothing outside the job folder, however it's named.
        outside = os.path.join(self.root, "..", "x.mtl")
        self.assertIsNone(bake_maps._library_path(folder, outside, folder))

    def test_finds_every_library_an_obj_names_for_its_factors(self):
        folder = make_job(self.root, input="input/box.obj", maps={})
        os.makedirs(os.path.join(folder, "input", "mats"))
        with open(os.path.join(folder, "input", "box.obj"), "w", encoding="utf-8") as handle:
            handle.write('mtllib "my box.mtl"\nmtllib a.mtl mats/b.mtl\nusemtl Box\n')
        for name, text in (
            ("my box.mtl", "newmtl Box\nPr 0.25\nmap_Pr r.png\n"),
            ("a.mtl", "newmtl Other\nPm 0.5\n"),
            (os.path.join("mats", "b.mtl"), "newmtl Third\nKd 1 1 1\n"),
        ):
            with open(os.path.join(folder, "input", name), "w", encoding="utf-8") as handle:
                handle.write(text)
        fields = bake_maps._authored(bake_maps.load(folder))
        self.assertEqual(fields, {"Box": {"pr", "map_pr"}, "Other": {"pm"}, "Third": {"kd"}})

    def test_takes_the_look_for_a_mesh_without_material(self):
        plain = {"color": [1, 1, 1], "roughness": 0.6, "metalness": 0}
        job = bake_maps.load(make_job(self.root, input="input.obj", maps={}, plain=plain))
        self.assertEqual(job.plain, {"color": (1.0, 1.0, 1.0), "roughness": 0.6, "metalness": 0.0})
        self.assertIsNone(bake_maps.load(make_job(self.root)).plain)
        for bad in (
            {"color": [1, 1], "roughness": 0.6, "metalness": 0},
            {"color": [1, 1, 2], "roughness": 0.6, "metalness": 0},
            {"color": [1, 1, 1], "roughness": 0.6},
            {"color": [1, 1, 1], "roughness": 0.6, "metalness": 0, "alpha": 1},
            "white",
        ):
            with self.assertRaises(bake_maps.JobError, msg=str(bad)):
                bake_maps.load(make_job(self.root, plain=bad))

    def test_refuses_a_linked_image_or_job_file(self):
        folder = make_job(self.root, maps={"color": replace()})
        elsewhere = os.path.join(self.root, "color.png")
        os.replace(os.path.join(folder, "color.png"), elsewhere)
        os.symlink(elsewhere, os.path.join(folder, "color.png"))
        with self.assertRaises(bake_maps.JobError):
            bake_maps.load(folder)
        folder = make_job(self.root)
        elsewhere = os.path.join(self.root, "job.json")
        os.replace(os.path.join(folder, "job.json"), elsewhere)
        os.symlink(elsewhere, os.path.join(folder, "job.json"))
        with self.assertRaises(bake_maps.JobError):
            bake_maps.load(folder)

    def test_refuses_relative_and_odd_folders(self):
        with self.assertRaises(bake_maps.JobError):
            bake_maps.load("bake-x")
        for name in ("somewhere", f"convert-{uuid.uuid4()}"):
            odd = os.path.join(self.root, name)
            os.makedirs(odd)
            with self.assertRaises(bake_maps.JobError, msg=name):
                bake_maps.load(odd)

    def test_names_what_a_format_leaves_out_in_the_hosts_order(self):
        for fmt, left_out in (
            ("glb", ["height"]),
            ("fbx", ["occlusion", "height"]),
            ("obj", ["occlusion", "height"]),
        ):
            maps = {
                channel: {"op": "adjust", "strength": 0.5} for channel in reversed(bake_maps.CHANNELS)
            }
            job = bake_maps.Job(folder=self.root, input=f"input.{fmt}", format=fmt, repeat=1, maps={
                channel: bake_maps.Map(op=value["op"], strength=value["strength"])
                for channel, value in maps.items()
            })
            report = bake_maps.Baker(job).report()
            self.assertEqual(report["left_out"], left_out, fmt)
            self.assertEqual(report["schema"], 1)
            self.assertEqual(report["changed"], [])
        # A map taken away, or kept, is nothing left out.
        job = bake_maps.Job(
            folder=self.root,
            input="input.fbx",
            format="fbx",
            repeat=1,
            maps={"occlusion": bake_maps.Map(op="remove"), "height": bake_maps.Map(op="keep")},
        )
        self.assertEqual(bake_maps.Baker(job).report()["left_out"], [])

    def test_adds_the_factors_blender_leaves_out_beside_maps(self):
        path = os.path.join(self.root, "model.mtl")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(
                "# Blender\nnewmtl Box_Top\nPr 0.2\nmap_Kd color.png\nmap_Pr Roughness.png\n\n"
                "newmtl Plain\nKd 0.8 0.8 0.8\n"
            )
        bake_maps._add_mtl_lines(
            path,
            {"Box Top": {"Kd": "0.5 0.5 0.5", "Pr": "1.000000"}, "Plain": {"Kd": "1 1 1"}},
        )
        with open(path, encoding="utf-8") as handle:
            lines = handle.read().split("\n")
        # Added at the end of each material's lines, never over one Blender wrote.
        self.assertEqual(
            lines,
            [
                "# Blender",
                "newmtl Box_Top",
                "Pr 0.2",
                "map_Kd color.png",
                "map_Pr Roughness.png",
                "",
                "Kd 0.5 0.5 0.5",
                "newmtl Plain",
                "Kd 0.8 0.8 0.8",
                "",
            ],
        )

    def test_strength_is_multiplied_as_light_in_formats_read_as_srgb(self):
        for value in (0.0, 0.002, 0.2, 0.5, 0.8, 1.0):
            self.assertAlmostEqual(bake_maps._srgb(bake_maps._linear(value)), value, places=6)
        self.assertAlmostEqual(bake_maps._linear(0.8), 0.6038, places=4)


if __name__ == "__main__":
    unittest.main()
