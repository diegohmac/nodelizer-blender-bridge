# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for animation clips: the clip file, names and ids without Blender, and with Blender the
clip layout after imports and loads, snapshots, the frame rate and both exports.

    python3 -m unittest tests/test_clips.py
    blender --background --factory-startup --python-exit-code 1 --python tests/test_clips.py
"""

import array
import json
import os
import struct
import sys
import tempfile
import unittest
from unittest import mock

try:
    import bpy
except ImportError:
    bpy = None
WITH_BLENDER = hasattr(bpy, "data")
if WITH_BLENDER:
    import numpy as np
    from mathutils import Matrix

sys.path.insert(0, os.path.dirname(__file__))
import blender_stubs  # noqa: E402, F401

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from addon import clips, meshfile  # noqa: E402
from addon import worker_protocol as wp  # noqa: E402

CODES = {"f32": "f", "u32": "I", "u16": "H", "u8": "B"}


def decode(data: bytes):
    """A clip file's header and its arrays as lists, and as raw bytes."""
    header, arrays = meshfile.read(data)
    values = {name: array.array(CODES[kind], bytes(raw)).tolist() for name, (kind, raw) in arrays.items()}
    raw = {name: bytes(raw) for name, (_kind, raw) in arrays.items()}
    types = {name: kind for name, (kind, _raw) in arrays.items()}
    return header, values, raw, types


def channel(target, path, index, frames, values=None, ease=None, extrapolation=0, flags=0):
    count = len(frames)
    handles = []
    for frame, value in zip(frames, values or [0.0] * count):
        handles += [frame - 1, value, frame + 1, value]
    return {
        "target": target,
        "path": path,
        "index": index,
        "extrapolation": extrapolation,
        "flags": flags,
        "frame": array.array("f", frames),
        "value": array.array("f", values or [0.0] * count),
        "interpolation": array.array("B", [2] * count),
        "easing": array.array("B", [0] * count),
        "handleTypes": array.array("B", [4, 3] * count),
        "handles": array.array("f", handles),
        "ease": array.array("f", ease if ease is not None else list(clips.EASE_DEFAULTS) * count),
    }


A = "aaaaaaaaaaaa"
B = "bbbbbbbbbbbb"


class CodeTests(unittest.TestCase):
    def test_codes_are_the_files_own_by_blenders_names(self):
        self.assertEqual(
            clips.PATHS,
            ("location", "rotation_quaternion", "rotation_euler", "rotation_axis_angle", "scale", "value"),
        )
        self.assertEqual(clips.PATH_WIDTH, (3, 4, 3, 4, 3, 1))
        self.assertEqual(clips.EXTRAPOLATIONS, ("CONSTANT", "LINEAR"))
        self.assertEqual(
            {name: code for code, name in enumerate(clips.INTERPOLATIONS)},
            {
                "CONSTANT": 0,
                "LINEAR": 1,
                "BEZIER": 2,
                "SINE": 3,
                "QUAD": 4,
                "CUBIC": 5,
                "QUART": 6,
                "QUINT": 7,
                "EXPO": 8,
                "CIRC": 9,
                "BACK": 10,
                "BOUNCE": 11,
                "ELASTIC": 12,
            },
        )
        self.assertEqual(clips.EASINGS, ("AUTO", "EASE_IN", "EASE_OUT", "EASE_IN_OUT"))
        self.assertEqual(clips.HANDLE_TYPES, ("FREE", "ALIGNED", "VECTOR", "AUTO", "AUTO_CLAMPED"))
        self.assertEqual((clips.FLAG_CONTINUOUS, clips.FLAG_MUTED, clips.FLAG_MODIFIERS), (1, 2, 4))
        self.assertEqual(clips.MAX_FRAME, 1_048_574)

    def test_the_paths_an_edit_names_are_the_files_first_five(self):
        self.assertEqual(tuple(name for name, _width in wp.CURVE_PATHS), clips.PATHS[:5])
        self.assertEqual(tuple(width for _name, width in wp.CURVE_PATHS), clips.PATH_WIDTH[:5])
        self.assertEqual((clips.MAX_FRAME, clips.MAX_NAME_BYTES), (wp.MAX_FRAME, wp.MAX_NAME_BYTES))
        self.assertEqual(clips.trim("\u3000 Walk\ufeff"), "Walk")

    def test_reads_data_paths_of_objects_bones_and_shape_keys(self):
        self.assertEqual(clips.parse_path("location"), ("object", None, "location"))
        self.assertEqual(clips.parse_path("rotation_axis_angle"), ("object", None, "rotation_axis_angle"))
        self.assertEqual(clips.parse_path('pose.bones["Hips"].rotation_quaternion'), ("bone", "Hips", "rotation_quaternion"))
        self.assertEqual(clips.parse_path('pose.bones["a\\"b\\\\c"].scale'), ("bone", 'a"b\\c', "scale"))
        self.assertEqual(clips.parse_path('key_blocks["Smile"].value'), ("shape", "Smile", "value"))
        for other in (
            "delta_location",
            "value",
            'pose.bones["Hips"].bbone_curveinx',
            'pose.bones["Hips"].value',
            'key_blocks["Smile"].slider_max',
            'nodes["Mix"].inputs[0].default_value',
            "diffuse_color",
        ):
            self.assertIsNone(clips.parse_path(other), other)


class ClipFileTests(unittest.TestCase):
    def test_lists_targets_once_sorted_and_channels_by_target_path_and_index(self):
        data, counts = clips.pack_clip(
            [
                channel({"object": B}, 0, 0, [0, 10]),
                channel({"object": A, "bone": "Spine"}, 1, 0, [5]),
                channel({"object": A}, 4, 2, [0, 1, 2]),
                channel({"object": A, "shape": "Smile"}, 5, 0, [3]),
                channel({"object": A, "bone": "Hips"}, 0, 1, [1, 2]),
                channel({"object": A}, 0, 0, [7], values=[2.5]),
                channel({"object": A, "bone": "Hips"}, 0, 0, [4]),
            ]
        )
        header, values, _raw, types = decode(data)
        self.assertEqual(counts, {"channels": 7, "keys": 11})
        self.assertEqual(header["kind"], "clip")
        self.assertEqual(header["counts"], counts)
        self.assertEqual(
            header["targets"],
            [
                {"object": A},
                {"object": A, "bone": "Hips"},
                {"object": A, "bone": "Spine"},
                {"object": A, "shape": "Smile"},
                {"object": B},
            ],
        )
        self.assertEqual(values["channelTarget"], [0, 0, 1, 1, 2, 3, 4])
        self.assertEqual(values["channelPath"], [0, 4, 0, 0, 1, 5, 0])
        self.assertEqual(values["channelIndex"], [0, 2, 0, 1, 0, 0, 0])
        self.assertEqual(values["channelKeyStart"], [0, 1, 4, 5, 7, 8, 9, 11])
        self.assertEqual(values["keyFrame"], [7, 0, 1, 2, 4, 1, 2, 5, 3, 0, 10])
        self.assertEqual(values["keyValue"][0], 2.5)
        self.assertEqual(
            types,
            {
                "channelTarget": "u32",
                "channelPath": "u8",
                "channelIndex": "u8",
                "channelExtrapolation": "u8",
                "channelFlags": "u8",
                "channelKeyStart": "u32",
                "keyFrame": "f32",
                "keyValue": "f32",
                "keyInterpolation": "u8",
                "keyEasing": "u8",
                "keyHandleTypes": "u8",
                "keyHandles": "f32",
            },
        )
        lengths = {name: len(value) for name, value in values.items()}
        self.assertEqual(
            lengths,
            {
                "channelTarget": 7,
                "channelPath": 7,
                "channelIndex": 7,
                "channelExtrapolation": 7,
                "channelFlags": 7,
                "channelKeyStart": 8,
                "keyFrame": 11,
                "keyValue": 11,
                "keyInterpolation": 11,
                "keyEasing": 11,
                "keyHandleTypes": 22,
                "keyHandles": 44,
            },
        )
        # Each key's handle types are left then right, its handles left frame, left value, right
        # frame, right value.
        self.assertEqual(values["keyHandleTypes"][:4], [4, 3, 4, 3])
        self.assertEqual(values["keyHandles"][:4], [6, 2.5, 8, 2.5])
        # Every array starts on a 16 byte boundary.
        for entry in header["arrays"]:
            self.assertEqual(entry["offset"] % 16, 0)

    def test_sorts_target_names_by_code_point_as_the_host_does(self):
        names = ["\u00c9lan", "arm", "Zed", "b", "Arm", "\u00e9"]
        data, _ = clips.pack_clip([channel({"object": A, "bone": name}, 0, 0, [0]) for name in names])
        header = decode(data)[0]
        self.assertEqual([target["bone"] for target in header["targets"]], sorted(names))
        self.assertEqual(sorted(names), ["Arm", "Zed", "arm", "b", "\u00c9lan", "\u00e9"])
        data, _ = clips.pack_clip([channel({"object": A, "shape": name}, 5, 0, [0]) for name in names])
        self.assertEqual([target["shape"] for target in decode(data)[0]["targets"]], sorted(names))

    def test_keeps_ease_only_when_a_key_has_other_than_blenders_defaults(self):
        plain, _ = clips.pack_clip([channel({"object": A}, 0, 0, [0, 1])])
        self.assertNotIn("keyEase", decode(plain)[1])
        eased, _ = clips.pack_clip(
            [
                channel({"object": B}, 0, 0, [0, 1]),
                channel({"object": A}, 0, 0, [2], ease=[0.0, 0.25, 2.0]),
            ]
        )
        _header, values, _raw, types = decode(eased)
        self.assertEqual(types["keyEase"], "f32")
        self.assertEqual(len(values["keyEase"]), 9)
        self.assertEqual(values["keyEase"][:3], [0.0, 0.25, 2.0])
        self.assertEqual(
            values["keyEase"][3:6], list(struct.unpack("<3f", struct.pack("<3f", *clips.EASE_DEFAULTS)))
        )

    def test_carries_extrapolation_and_flags_and_an_empty_clip(self):
        data, _ = clips.pack_clip(
            [channel({"object": A}, 2, 1, [0], extrapolation=1, flags=clips.FLAG_MUTED | clips.FLAG_CONTINUOUS)]
        )
        _header, values, _raw, _types = decode(data)
        self.assertEqual(values["channelExtrapolation"], [1])
        self.assertEqual(values["channelFlags"], [3])
        empty, counts = clips.pack_clip([])
        header, values, _raw, _types = decode(empty)
        self.assertEqual(counts, {"channels": 0, "keys": 0})
        self.assertEqual(header["targets"], [])
        self.assertEqual(values["channelKeyStart"], [0])
        self.assertEqual(values["keyFrame"], [])

    def test_the_same_channels_make_the_same_file(self):
        first, _ = clips.pack_clip([channel({"object": A}, 0, 0, [0, 1]), channel({"object": B}, 4, 0, [3])])
        second, _ = clips.pack_clip([channel({"object": B}, 4, 0, [3]), channel({"object": A}, 0, 0, [0, 1])])
        self.assertEqual(meshfile.digest(first), meshfile.digest(second))

    def test_refuses_a_channel_twice_or_one_with_no_keys(self):
        with self.assertRaises(ValueError):
            clips.pack_clip([channel({"object": A}, 0, 0, [0]), channel({"object": A}, 0, 0, [1])])
        with self.assertRaises(ValueError):
            clips.pack_clip([channel({"object": A}, 0, 0, [])])


C = "cccccccccccc"


class TieFileTests(unittest.TestCase):
    def tied_pair(self):
        return [
            channel({"object": A}, 0, 0, [0, 10], [1, 2]),
            channel({"object": B}, 0, 0, [0, 10], [1, 2]),
            channel({"object": A, "shape": "Smile"}, 5, 0, [3], [0.5]),
            channel({"object": B, "shape": "Smile"}, 5, 0, [3], [0.5]),
        ]

    def test_writes_ties_as_groups_of_places_in_the_targets(self):
        ties = [
            [{"object": B, "shape": "Smile"}, {"object": A, "shape": "Smile"}],
            [{"object": B}, {"object": A}],
        ]
        data, counts = clips.pack_clip(self.tied_pair(), ties)
        header, _values, _raw, _types = decode(data)
        self.assertEqual(
            header["targets"],
            [{"object": A}, {"object": A, "shape": "Smile"}, {"object": B}, {"object": B, "shape": "Smile"}],
        )
        self.assertEqual(header["ties"], [[0, 2], [1, 3]])
        self.assertEqual(counts, {"channels": 4, "keys": 6})
        self.assertNotIn("ties", decode(clips.pack_clip(self.tied_pair())[0])[0])

    def test_lists_a_tied_target_with_no_channel(self):
        data, counts = clips.pack_clip([], [[{"object": A}, {"object": B}, {"object": C}]])
        header, values, _raw, _types = decode(data)
        self.assertEqual(header["targets"], [{"object": A}, {"object": B}, {"object": C}])
        self.assertEqual(header["ties"], [[0, 1, 2]])
        self.assertEqual((counts, values["channelKeyStart"]), ({"channels": 0, "keys": 0}, [0]))
        # A target is listed without a channel only when it is tied.
        data, _counts = clips.pack_clip([channel({"object": B}, 0, 0, [1])])
        self.assertEqual(decode(data)[0]["targets"], [{"object": B}])

    def test_refuses_each_broken_rule_of_a_tie(self):
        pair = self.tied_pair()
        one_bit = channel({"object": B}, 0, 0, [0, 10], [1, 2])
        one_bit["value"] = array.array("f", struct.unpack("<2f", struct.pack("<2I", *(
            value + (1 if index == 1 else 0) for index, value in enumerate(struct.unpack("<2I", struct.pack("<2f", 1, 2)))
        ))))
        cases = {
            "a group of one": (pair, [[{"object": A}]]),
            "a target named twice in a group": (pair, [[{"object": A}, {"object": A}]]),
            "a target in two groups": (pair, [[{"object": A}, {"object": B}], [{"object": A}, {"object": C}]]),
            "kinds that differ": (pair, [[{"object": A}, {"object": B, "shape": "Smile"}]]),
            "names that differ": (
                pair + [channel({"object": C, "shape": "Frown"}, 5, 0, [3], [0.5])],
                [[{"object": A, "shape": "Smile"}, {"object": C, "shape": "Frown"}]],
            ),
            "channels that differ": (
                pair + [channel({"object": B}, 0, 1, [0, 10], [1, 2])],
                [[{"object": A}, {"object": B}]],
            ),
            "an extrapolation that differs": (
                [pair[0], channel({"object": B}, 0, 0, [0, 10], [1, 2], extrapolation=1)],
                [[{"object": A}, {"object": B}]],
            ),
            "keys that differ by one bit": ([pair[0], one_bit], [[{"object": A}, {"object": B}]]),
            "a target with a channel tied to one with none": ([pair[0]], [[{"object": A}, {"object": B}]]),
        }
        for name, (channels, ties) in cases.items():
            with self.assertRaises(ValueError, msg=name):
                clips.pack_clip(channels, ties)
        clips.pack_clip(pair, [[{"object": A}, {"object": B}]])


def curves_file(channels, header=None, drop=(), arrays=None):
    """A set_curves file for `channels` as the host writes one: the clip file's layout with kind
    `curves`. `header` adds to its header, `drop` leaves arrays out, and `arrays` maps a name to
    `(type, data)` to replace an array or add one."""
    data, _counts = clips.pack_clip(channels)
    found, held = meshfile.read(data)
    listed = {
        entry["name"]: (entry["type"], clips._Raw(bytes(held[entry["name"]][1])))
        for entry in found["arrays"]
        if entry["name"] not in drop
    }
    listed.update(arrays or {})
    meta = {"kind": "curves", "counts": found["counts"], "targets": found["targets"]}
    meta.update(header or {})
    return meshfile.pack([(name, kind, values) for name, (kind, values) in listed.items()], meta)


def raw(code, values):
    return clips._Raw(array.array(code, values).tobytes())


class CurvesFileTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = directory.name
        self.channels = [
            channel({"object": A}, 0, 0, [0, 10, 20], [1, 2, 3]),
            channel({"object": A, "bone": "Hips"}, 1, 3, [5.5], [0.25]),
        ]

    def op(self, data, channels=2, count=4):
        digest = meshfile.digest(data)
        path = os.path.join(self.folder, f"{digest}.bin")
        with open(path, "wb") as handle:
            handle.write(data)
        return {"op": "set_curves", "clip": A, "channels": channels, "count": count, "data": digest, "file": path}

    def refused(self, data, message, **counts):
        with self.assertRaises(wp.RequestError, msg=message) as caught:
            clips.read_curves(self.op(data, **counts))
        self.assertEqual(caught.exception.code, "op_invalid", message)

    def test_reads_a_file_the_host_writes(self):
        curves = clips.read_curves(self.op(curves_file(self.channels)))
        self.assertEqual(curves["targets"], [{"object": A}, {"object": A, "bone": "Hips"}])
        self.assertEqual((curves["channels"], curves["keys"]), (2, 4))
        self.assertEqual(list(curves["channelKeyStart"]), [0, 3, 4])
        self.assertEqual(list(curves["keyFrame"]), [0, 10, 20, 5.5])
        self.assertEqual((list(curves["channelPath"]), list(curves["channelIndex"])), ([0, 1], [0, 3]))
        self.assertIsNone(curves["keyEase"])
        eased = [channel({"object": A}, 0, 0, [0], [1], ease=[2.0, 0.5, 3.0])]
        curves = clips.read_curves(self.op(curves_file(eased), channels=1, count=1))
        self.assertEqual(list(curves["keyEase"]), [2.0, 0.5, 3.0])

    def test_refuses_each_broken_rule_once(self):
        good = curves_file(self.channels)
        op = self.op(good)
        op["data"] = "0" * 64
        with self.assertRaises(wp.RequestError):
            clips.read_curves(op)
        op = self.op(good)
        os.remove(op["file"])
        with self.assertRaises(wp.RequestError):
            clips.read_curves(op)
        self.refused(b"NLZM", "a damaged file")
        self.refused(curves_file(self.channels, {"kind": "clip"}), "a clip file")
        self.refused(curves_file(self.channels, {"ties": [[0, 1]]}), "ties")
        self.refused(good, "counts that differ from the edit's", channels=1)
        self.refused(good, "a key count that differs from the edit's", count=5)
        self.refused(curves_file(self.channels, {"counts": {"channels": 2, "keys": 4.0}}), "counts that aren't whole")
        targets = [{"object": A}, {"object": A, "bone": "Hips"}]
        for name, listed in {
            "targets that aren't a list": {"object": A},
            "a target that isn't an object id": [{"object": "Sword"}, targets[1]],
            "a target with a bone and a shape key": [targets[0], {"object": A, "bone": "Hips", "shape": "Smile"}],
            "a target with another field": [targets[0], {"object": A, "bone": "Hips", "slot": 1}],
            "a bone name of 256 characters": [targets[0], {"object": A, "bone": "b" * 256}],
            "an empty bone name": [targets[0], {"object": A, "bone": ""}],
            "targets out of order": [targets[1], targets[0]],
            "a shape key target": [targets[0], {"object": A, "shape": "Smile"}],
        }.items():
            self.refused(curves_file(self.channels, {"targets": listed}), name)
        self.refused(curves_file(self.channels, {"targets": targets + [{"object": B}]}), "a target no channel uses")
        self.refused(curves_file(self.channels, drop=("keyHandles",)), "a missing array")
        self.refused(curves_file(self.channels, arrays={"keyFrame": ("u32", raw("I", [0, 1, 2, 3]))}), "an array of the wrong type")
        self.refused(curves_file(self.channels, arrays={"keyValue": ("f32", raw("f", [1, 2, 3]))}), "an array of the wrong length")
        self.refused(curves_file(self.channels, arrays={"keyEase": ("f32", raw("f", [1, 2, 3]))}), "a keyEase of the wrong length")
        broken = {
            "key starts that don't start at 0": ("channelKeyStart", "u32", [1, 3, 4]),
            "key starts that don't end at K": ("channelKeyStart", "u32", [0, 3, 3]),
            "a channel with no keys": ("channelKeyStart", "u32", [0, 0, 4]),
            "key starts that go back": ("channelKeyStart", "u32", [0, 5, 4]),
            "a target past the list": ("channelTarget", "u32", [0, 2]),
            "a shape key's path": ("channelPath", "u8", [0, 5]),
            "an unknown path": ("channelPath", "u8", [0, 6]),
            "an index past its path": ("channelIndex", "u8", [3, 3]),
            "an unknown extrapolation": ("channelExtrapolation", "u8", [0, 2]),
            "unknown flags": ("channelFlags", "u8", [0, 8]),
            "a curve with modifiers": ("channelFlags", "u8", [0, 4]),
            "channels out of order": ("channelTarget", "u32", [1, 0]),
            "a frame that isn't a number": ("keyFrame", "f32", [0, float("nan"), 20, 5.5]),
            "a frame past Blender's limit": ("keyFrame", "f32", [0, 10, 2e6, 5.5]),
            "frames that go back": ("keyFrame", "f32", [0, 20, 10, 5.5]),
            "a frame twice": ("keyFrame", "f32", [0, 10, 10, 5.5]),
            "a value past 10 million": ("keyValue", "f32", [1, 2e7, 3, 0.25]),
            "a value that isn't a number": ("keyValue", "f32", [1, float("inf"), 3, 0.25]),
            "a handle that isn't a number": ("keyHandles", "f32", [float("nan")] + [0] * 15),
            "an unknown interpolation": ("keyInterpolation", "u8", [2, 2, 13, 2]),
            "an unknown easing": ("keyEasing", "u8", [0, 4, 0, 0]),
            "an unknown handle type": ("keyHandleTypes", "u8", [4, 3, 4, 3, 5, 3, 4, 3]),
            "an easing setting that isn't a number": ("keyEase", "f32", [1.0] * 11 + [float("nan")]),
        }
        codes = {"u32": "I", "u8": "B", "f32": "f"}
        for name, (array_name, kind, values) in broken.items():
            self.refused(curves_file(self.channels, arrays={array_name: (kind, raw(codes[kind], values))}), name)
        # The edit's own counts can't fix a file whose counts are wrong.
        self.refused(curves_file(self.channels, {"counts": {"channels": 0, "keys": 0}}), "no channels", channels=0, count=0)


class NameTests(unittest.TestCase):
    def test_cleans_names_as_the_viewer_does(self):
        # Only one leading `Armature|` goes. Tripo's FBX take loses the first as its owner's name.
        self.assertEqual(clips.clean_name("Armature|Armature|cast_a_spell"), "Armature|cast_a_spell")
        self.assertEqual(clips.clean_name("Armature|cast_a_spell"), "cast_a_spell")
        self.assertEqual(clips.clean_name("  Armature|Walk|baselayer "), "Walk")
        self.assertEqual(clips.clean_name("Walk|baselayer|baselayer"), "Walk|baselayer")
        self.assertEqual(clips.clean_name("Armature|"), "")
        self.assertEqual(clips.clean_name("\ufeff\u00a0Run\u3000"), "Run")
        names = {"human_000000": "Arm stretching", "cast_a_spell": "  Cast a spell "}
        self.assertEqual(clips.clean_name("human_000000", names), "Arm stretching")
        self.assertEqual(clips.clean_name("Armature|human_000000|baselayer", names), "Arm stretching")
        self.assertEqual(clips.clean_name("Armature|cast_a_spell", names), "Cast a spell")
        self.assertEqual(clips.clean_name("human_000001", names), "human_000001")

    def test_numbers_a_name_another_clip_has(self):
        self.assertEqual(clips.numbered("Lean", set()), "Lean")
        self.assertEqual(clips.numbered("Lean", {"Lean"}), "Lean 2")
        self.assertEqual(clips.numbered("Lean", {"Lean", "Lean 2"}), "Lean 3")
        long = "x" * 63
        self.assertEqual(clips.numbered(long, {long}), "x" * 61 + " 2")
        self.assertEqual(len(clips.numbered(long, {long, "x" * 61 + " 2"}).encode()), 63)

    def test_cuts_names_to_63_bytes_without_half_a_character(self):
        name = "ç" * 40
        self.assertEqual(clips.cut(name), "ç" * 31)
        self.assertEqual(clips.cut("a" * 62 + " b"), "a" * 62)
        self.assertEqual(clips.cut("Lean"), "Lean")

    def test_ids_come_from_names_and_are_hashed_again_while_taken(self):
        import hashlib

        first = hashlib.sha1(b"clip\0Lean").hexdigest()[:12]
        self.assertEqual(clips.clip_id("Lean", set()), first)
        self.assertEqual(clips.clip_id("Lean", {first}), hashlib.sha1(first.encode()).hexdigest()[:12])
        self.assertTrue(clips.valid_id(first))
        for bad in ("ABCDEF123456", "abc", 12, None, "g" * 12):
            self.assertFalse(clips.valid_id(bad))


class RangeAndRateTests(unittest.TestCase):
    def test_ranges_are_whole_frames_outward(self):
        self.assertEqual(clips.clip_range(0.8, 47.6), (0.0, 48.0))
        self.assertEqual(clips.clip_range(-1.5, 3.0), (-2.0, 3.0))
        self.assertEqual(clips.clip_range(5.0, 5.0), (5.0, 5.0))
        # Float error never adds a frame.
        self.assertEqual(clips.clip_range(0.0004, 47.9996), (0.0, 48.0))
        self.assertEqual(clips.clip_range(-0.0004, 48.0004), (0.0, 48.0))

    def test_a_glbs_rate_is_the_slowest_its_keys_sit_on(self):
        frames_at_30 = [k * 24 / 30 for k in range(31)]
        self.assertEqual(clips.glb_rate(frames_at_30, 24), 30)
        self.assertEqual(clips.glb_rate([0, 12, 24, 48], 24), 24)
        self.assertEqual(clips.glb_rate([k * 24 / 25 for k in range(26)], 24), 25)
        self.assertEqual(clips.glb_rate([k * 24 / 60 for k in range(61)], 24), 60)
        self.assertEqual(clips.glb_rate([0, 0.37 * 24], 24), 24)
        self.assertEqual(clips.glb_rate([], 24), 24)


@unittest.skipUnless(WITH_BLENDER, "requires Blender")
class _BlenderCase(unittest.TestCase):
    """A worker holding a scene, and a project folder for its files."""

    def setUp(self):
        from addon import worker

        self.worker = worker.Worker()
        self.worker.reset()
        self.addCleanup(self.worker.reset)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = os.path.join(os.path.realpath(directory.name), "blender")
        os.makedirs(self.root)
        self.folder = os.path.join(self.root, ".edits", "scene")
        self.count = 0

    # Building scenes.

    def link(self, obj):
        bpy.context.scene.collection.objects.link(obj)
        return obj

    def prop(self, name, location=(0.0, 0.0, 0.0)):
        mesh = bpy.data.meshes.new(name)
        mesh.from_pydata([(0, 0, 0), (0.2, 0, 0), (0, 0.2, 0)], [], [(0, 1, 2)])
        obj = self.link(bpy.data.objects.new(name, mesh))
        obj.location = location
        return obj

    def rig(self, name="Rig", bones=None):
        bones = bones or (
            ("Hips", (0, 0, 0), (0, 0, 1), None),
            ("Spine", (0, 0, 1), (0, 0, 2), "Hips"),
            ("Head", (0, 0, 2), (0, 0, 3), "Spine"),
        )
        data = bpy.data.armatures.new(name)
        obj = self.link(bpy.data.objects.new(name, data))
        bpy.context.view_layer.objects.active = obj
        bpy.ops.object.mode_set(mode="EDIT")
        for bone_name, head, tail, parent in bones:
            bone = data.edit_bones.new(bone_name)
            bone.head, bone.tail = head, tail
            if parent:
                bone.parent = data.edit_bones[parent]
        bpy.ops.object.mode_set(mode="OBJECT")
        return obj

    def clip(self, name, channels):
        """An action as glTF's importer leaves one: on a muted track of each owner named as the
        file names the clip, though Blender may have given the action a `.001`. `channels` is a
        list of `(owner, data path, index, [(frame, value), ...])`."""
        action = bpy.data.actions.new(name)
        strip = action.layers.new("Keys").strips.new(type="KEYFRAME")
        slots = {}
        for owner, path, index, keys in channels:
            slot = slots.get(owner.as_pointer())
            if slot is None:
                slot = slots[owner.as_pointer()] = action.slots.new(id_type=owner.id_type, name=owner.name)
                track, _strip = clips._attach(owner, action, slot)
                track.name = name
            curve = strip.channelbag(slot, ensure=True).fcurves.new(path, index=index)
            curve.keyframe_points.add(len(keys))
            curve.keyframe_points.foreach_set("co", [number for key in keys for number in key])
            for point in curve.keyframe_points:
                point.interpolation = "LINEAR"
        return action

    # Running the worker.

    def run_steps(self, *steps):
        answer = self.worker.run({"id": "t", "type": "run", "steps": [wp.check_step(step) for step in steps]})
        self.assertTrue(answer["ok"], answer)
        return answer["results"]

    def place(self, fmt) -> str:
        """Where the host would put a model to bring in."""
        self.count += 1
        folder = os.path.join(self.root, f"model{self.count}")
        os.makedirs(folder)
        return os.path.join(folder, f"input.{fmt}")

    def export(self, fmt, objects=None) -> str:
        from addon import export

        path = self.place(fmt)
        export.export(path, fmt, objects, clips=True)
        return path

    def bring_in(self, path, names=None, key="s:1"):
        step = {"type": "import", "key": key, "source": path}
        if names is not None:
            step["clipNames"] = names
        return self.run_steps(step)[0]

    def add(self, path, names=None):
        to = f"s:{self.count + 100}"
        step = {"type": "add", "from": self.worker.key, "to": to, "source": path}
        if names is not None:
            step["clipNames"] = names
        return self.run_steps(step)[0]

    def snapshot(self, name="r1"):
        answer = self.run_steps({"type": "snapshot", "folder": self.folder, "name": name, "appearance": None})[0]
        with open(os.path.join(self.folder, f"{name}.json"), encoding="utf-8") as handle:
            return json.load(handle), answer

    def clip_file(self, entry):
        with open(os.path.join(self.folder, "anim", f"{entry['data']}.bin"), "rb") as handle:
            return decode(handle.read())

    def by_name(self, snapshot):
        return {clip["name"]: clip for clip in snapshot["animation"]["clips"]}

    def object_id(self, snapshot, name):
        return next(obj["id"] for obj in snapshot["objects"] if obj["name"] == name)

    # Reading what's there.

    def layout(self):
        """Every action, owner and track, to see the layout holds and to compare two scenes."""
        actions = {}
        for action in bpy.data.actions:
            strip = clips.keyframe_strip(action)
            actions[action.name] = {
                "id": action.get(clips.ID_PROP),
                "fake": action.use_fake_user,
                "range": [action.frame_start, action.frame_end] if action.use_frame_range else None,
                "slots": sorted(slot.identifier for slot in action.slots),
                "curves": sum(len(bag.fcurves) for bag in strip.channelbags) if strip else 0,
            }
        owners = {}
        for owner in clips.owners():
            animation = getattr(owner, "animation_data", None)
            if animation is None:
                continue
            owners[f"{owner.id_type}:{owner.name}"] = {
                "active": animation.action.name if animation.action else None,
                "tracks": [
                    (track.name, track.mute, [(s.action.name, s.action_slot.identifier) for s in track.strips])
                    for track in animation.nla_tracks
                ],
            }
        return {"actions": actions, "owners": owners}

    def assert_in_layout(self, pipes=False):
        state = self.layout()
        for name, action in state["actions"].items():
            self.assertTrue(clips.valid_id(action["id"]), name)
            self.assertTrue(action["fake"], name)
            self.assertIsNotNone(action["range"], name)
            if not pipes:
                self.assertNotIn("|", name)
        for owner, animation in state["owners"].items():
            self.assertIsNone(animation["active"], owner)
            for track in animation["tracks"]:
                self.assertTrue(track[1], (owner, track))
                self.assertEqual(track[0], track[2][0][0], (owner, track))
        return state

    def transforms(self):
        found = {}
        for obj in bpy.context.scene.objects:
            found[obj.name] = [tuple(getattr(obj, path)) for path in clips._REST_PATHS]
            if obj.type == "ARMATURE":
                for bone in obj.pose.bones:
                    found[f"{obj.name}:{bone.name}"] = [tuple(getattr(bone, path)) for path in clips._REST_PATHS]
        return found

    def assert_identity(self, rig):
        for bone in rig.pose.bones:
            for path, identity in (("location", (0, 0, 0)), ("rotation_quaternion", (1, 0, 0, 0)), ("scale", (1, 1, 1))):
                for value, expected in zip(getattr(bone, path), identity):
                    self.assertAlmostEqual(value, expected, places=6, msg=(bone.name, path))

    def glb(self, path):
        with open(path, "rb") as handle:
            header = handle.read(20)
            document = json.loads(handle.read(struct.unpack_from("<I", header, 12)[0]))
        found = {}
        for animation in document.get("animations", []):
            moved = {}
            for item in animation["channels"]:
                node = document["nodes"][item["target"]["node"]]["name"]
                moved.setdefault(node, set()).add(item["target"]["path"])
            seconds = max(document["accessors"][s["input"]]["max"][0] for s in animation["samplers"])
            found[animation["name"]] = {"nodes": moved, "seconds": seconds}
        return found

    def fbx_takes(self, path):
        """The takes of an FBX as Blender's importer reads them: each action it makes is
        `<object>|<take>`, and the frame rate is the file's."""
        self.worker.reset()
        bpy.ops.import_scene.fbx(filepath=path)
        takes = {}
        for action in bpy.data.actions:
            owner, _, take = action.name.partition("|")
            takes.setdefault(take, {})[owner] = tuple(action.frame_range)
        return takes, bpy.context.scene.render.fps / bpy.context.scene.render.fps_base

    def value_at(self, action, path, index, frame, slot_type=None):
        strip = clips.keyframe_strip(action)
        for bag in strip.channelbags:
            if slot_type and bag.slot.target_id_type != slot_type:
                continue
            curve = bag.fcurves.find(path, index=index)
            if curve is not None:
                return curve.evaluate(frame)
        raise AssertionError(f"{action.name} has no {path}[{index}]")


class ImportTests(_BlenderCase):
    def wave_scene(self):
        rig = self.rig()
        prop = self.prop("Prop", (1, -3, 2))
        self.clip(
            "Wave",
            [
                (rig, 'pose.bones["Hips"].location', 2, [(0, 0.0), (24, 1.0)]),
                (prop, "location", 0, [(0, 5.0), (24, 6.0)]),
                (prop, "location", 1, [(0, -5.0), (24, -5.0)]),
                (prop, "location", 2, [(0, 5.0), (24, 5.0)]),
            ],
        )
        clips.normalize()
        return self.export("glb")

    def test_a_glb_clip_moving_a_rig_and_a_prop_is_one_action_with_both_at_rest(self):
        path = self.wave_scene()
        self.bring_in(path)
        state = self.assert_in_layout()
        self.assertEqual(list(state["actions"]), ["Wave"])
        self.assertEqual(len(state["actions"]["Wave"]["slots"]), 2)
        rig, prop = bpy.data.objects["Rig"], bpy.data.objects["Prop"]
        self.assertEqual(state["owners"]["OBJECT:Rig"]["tracks"][0][0], "Wave")
        self.assertEqual(state["owners"]["OBJECT:Prop"]["tracks"][0][0], "Wave")
        for value, expected in zip(prop.location, (1, -3, 2)):
            self.assertAlmostEqual(value, expected, places=5)
        self.assert_identity(rig)
        # Still at rest once Blender evaluates the scene again.
        bpy.context.scene.frame_set(12)
        for value, expected in zip(prop.location, (1, -3, 2)):
            self.assertAlmostEqual(value, expected, places=5)
        snapshot, answer = self.snapshot()
        clip = self.by_name(snapshot)["Wave"]
        self.assertEqual(answer["clips"], [clip["data"]])
        self.assertEqual(clip["range"], [0.0, 24.0])
        header, values, _raw, _types = self.clip_file(clip)
        rig_id, prop_id = self.object_id(snapshot, "Rig"), self.object_id(snapshot, "Prop")
        kinds = {(t["object"], t.get("bone")) for t in header["targets"]}
        self.assertIn((prop_id, None), kinds)
        self.assertIn((rig_id, "Hips"), kinds)

    def test_an_fbx_with_two_takes_moving_two_objects_makes_two_clips(self):
        first, second = self.prop("First", (0, 0, 0)), self.prop("Second", (3, 0, 0))
        self.clip("Run", [(first, "location", 0, [(1, 0.0), (21, 4.0)]), (second, "location", 2, [(1, 0.0), (21, 1.0)])])
        self.clip("Jump", [(first, "location", 2, [(1, 0.0), (11, 2.0)]), (second, "location", 1, [(1, 0.0), (11, 3.0)])])
        clips.normalize()
        path = self.export("fbx")
        # Blender's importer makes four actions, one per object per take.
        takes, _rate = self.fbx_takes(path)
        self.assertEqual(sorted(takes), ["Jump", "Run"])
        self.assertEqual({owner for take in takes.values() for owner in take}, {"First", "Second"})
        self.bring_in(path)
        state = self.assert_in_layout()
        self.assertEqual(sorted(state["actions"]), ["Jump", "Run"])
        for name in ("Jump", "Run"):
            self.assertEqual(len(state["actions"][name]["slots"]), 2)
        self.assertEqual(len(bpy.data.actions), 2)
        for owner in ("OBJECT:First", "OBJECT:Second"):
            self.assertEqual(sorted(t[0] for t in state["owners"][owner]["tracks"]), ["Jump", "Run"])
        self.assertEqual({a[clips.SOURCE_PROP] for a in bpy.data.actions}, {"Run", "Jump"})
        # A take that starts at time zero starts at frame 0, as a GLB's clip does.
        run = bpy.data.actions["Run"]
        self.assertEqual((run.frame_start, run.frame_end), (0.0, 20.0))
        snapshot, _ = self.snapshot()
        for name in ("Jump", "Run"):
            header, _values, _raw, _types = self.clip_file(self.by_name(snapshot)[name])
            self.assertEqual(
                sorted(t["object"] for t in header["targets"]),
                sorted(self.object_id(snapshot, n) for n in ("First", "Second")),
            )
        # The take moves the first object along X by 4 over 20 frames, as written.
        moved = self.value_at(run, "location", 0, 20) - self.value_at(run, "location", 0, 0)
        self.assertAlmostEqual(abs(moved), 4.0, places=4)
        # Added again, its takes are numbered, each with the second copy's two objects.
        self.add(path)
        state = self.assert_in_layout()
        self.assertEqual(sorted(state["actions"]), ["Jump", "Jump 2", "Run", "Run 2"])
        self.assertEqual(len(bpy.data.actions), 4)
        for owner in ("OBJECT:First.001", "OBJECT:Second.001"):
            self.assertEqual(sorted(t[0] for t in state["owners"][owner]["tracks"]), ["Jump 2", "Run 2"])
        self.assertEqual(bpy.data.actions["Run 2"][clips.SOURCE_PROP], "Run")

    def walks(self):
        """Two GLB clips whose names look like FBX's `<object>|<take>`, each moving its own object
        for its own length."""
        character, other = self.prop("Character"), self.prop("Character.001", (2, 0, 0))
        self.clip("Character|Walk", [(character, "location", 0, [(0, 0.0), (24, 1.0)])])
        self.clip("Character.001|Walk", [(other, "location", 1, [(0, 0.0), (48, 1.0)])])
        clips.normalize()
        return self.export("glb")

    def assert_walks(self):
        state = self.assert_in_layout(pipes=True)
        self.assertEqual(sorted(state["actions"]), ["Character.001|Walk", "Character|Walk"])
        self.assertEqual(state["actions"]["Character|Walk"]["range"], [0.0, 24.0])
        self.assertEqual(state["actions"]["Character.001|Walk"]["range"], [0.0, 48.0])
        self.assertEqual([t[0] for t in state["owners"]["OBJECT:Character"]["tracks"]], ["Character|Walk"])
        self.assertEqual([t[0] for t in state["owners"]["OBJECT:Character.001"]["tracks"]], ["Character.001|Walk"])
        animations = self.glb(self.export("glb"))
        self.assertEqual(sorted(animations), ["Character.001|Walk", "Character|Walk"])
        self.assertAlmostEqual(animations["Character|Walk"]["seconds"], 1.0, places=5)
        self.assertAlmostEqual(animations["Character.001|Walk"]["seconds"], 2.0, places=5)
        self.assertEqual(set(animations["Character|Walk"]["nodes"]), {"Character"})
        self.assertEqual(set(animations["Character.001|Walk"]["nodes"]), {"Character.001"})

    def test_glb_clips_named_like_fbx_takes_stay_apart(self):
        self.bring_in(self.walks())
        self.assert_walks()

    def test_glb_clips_named_like_fbx_takes_stay_apart_when_loaded(self):
        from addon import convert, export

        path = self.walks()
        # Saved in the importer's own layout, as bridge 2.20.5 left it.
        self.worker.reset()
        convert._import(path, os.path.dirname(path))
        export.pack_files()
        blend = os.path.join(self.root, "old.blend")
        bpy.ops.wm.save_as_mainfile(filepath=blend, copy=True, check_existing=False)
        self.worker.reset()
        self.run_steps({"type": "load", "key": "s:1", "blend": blend})
        self.assert_walks()

    def test_the_same_model_added_twice_numbers_the_second_clips(self):
        path = self.wave_scene()
        self.bring_in(path)
        first = {a.name: a[clips.ID_PROP] for a in bpy.data.actions}
        self.add(path)
        state = self.assert_in_layout()
        self.assertEqual(sorted(state["actions"]), ["Wave", "Wave 2"])
        self.assertEqual(bpy.data.actions["Wave"][clips.ID_PROP], first["Wave"])
        self.assertNotEqual(bpy.data.actions["Wave 2"][clips.ID_PROP], first["Wave"])
        self.assertEqual(bpy.data.actions["Wave 2"][clips.SOURCE_PROP], "Wave")
        snapshot, _ = self.snapshot()
        clips_by_name = self.by_name(snapshot)
        second_ids = {obj["id"] for obj in snapshot["objects"] if obj["name"].endswith(".001")}
        header, _values, _raw, _types = self.clip_file(clips_by_name["Wave 2"])
        self.assertTrue(header["targets"])
        self.assertTrue(all(t["object"] in second_ids for t in header["targets"]))
        header, _values, _raw, _types = self.clip_file(clips_by_name["Wave"])
        self.assertFalse(any(t["object"] in second_ids for t in header["targets"]))

    def test_a_model_with_no_animation_has_no_clips_and_normalize_changes_nothing(self):
        from addon import convert

        rig = self.rig()
        body = self.prop("Body", (0, 1, 0))
        body.parent = rig
        rig.pose.bones["Spine"].rotation_quaternion = (0.9, 0.3, 0, 0)
        rig.location = (0, 0, 0.5)
        path = self.export("glb")
        self.worker.reset()
        with clips.rest_capture() as rest:
            convert._import(path, os.path.dirname(path))
        before = self.transforms(), self.layout(), bpy.context.scene.render.fps
        self.assertEqual(clips.normalize(rest), [])
        self.assertEqual((self.transforms(), self.layout(), bpy.context.scene.render.fps), before)
        self.assertEqual(clips.normalize(), [])
        self.assertEqual((self.transforms(), self.layout(), bpy.context.scene.render.fps), before)
        self.bring_in(path)
        snapshot, answer = self.snapshot()
        self.assertEqual(snapshot["animation"], {"frameRate": 24.0, "clips": []})
        self.assertEqual(answer["clips"], [])
        self.assertFalse(os.path.isdir(os.path.join(self.folder, "anim")))

    def test_names_from_tripo_and_the_catalog(self):
        rig = self.rig("Armature")
        prop = self.prop("Prop")
        # As FBX leaves a take: an active action with a fake user and no track.
        cast = bpy.data.actions.new("Armature|Armature|cast_a_spell")
        cast.use_fake_user = True
        slot = cast.slots.new(id_type="OBJECT", name="Slot")
        curve = cast.layers.new("L").strips.new(type="KEYFRAME").channelbag(slot, ensure=True).fcurves.new(
            'pose.bones["Hips"].location', index=0
        )
        curve.keyframe_points.add(2)
        curve.keyframe_points.foreach_set("co", [1, 0, 30, 1])
        rig.animation_data_create().action = cast
        rig.animation_data.action_slot = slot
        # As glTF leaves Hyper3D's clips: on a track named as the file names them.
        self.clip("human_000000", [(prop, "location", 0, [(0, 0.0), (10, 1.0)])])
        self.clip("Armature|", [(prop, "location", 1, [(0, 0.0), (10, 1.0)])])
        self.clip("|baselayer", [(prop, "location", 2, [(0, 0.0), (10, 1.0)])])
        made = clips.normalize(names={"human_000000": "Arm stretching"})
        # Numbered by the order of the names they arrived with: `Armature|` first, `|baselayer` last.
        self.assertEqual(sorted(made), ["Animation 1", "Animation 4", "Arm stretching", "cast_a_spell"])
        state = self.assert_in_layout()
        self.assertEqual(sorted(state["actions"]), sorted(made))
        self.assertEqual(state["owners"]["OBJECT:Armature"]["tracks"][0][0], "cast_a_spell")
        self.assertEqual(bpy.data.actions["Arm stretching"][clips.SOURCE_PROP], "human_000000")
        # The take's own name, as the file has it.
        self.assertEqual(bpy.data.actions["cast_a_spell"][clips.SOURCE_PROP], "Armature|cast_a_spell")
        # Detached, and back at rest.
        self.assert_identity(rig)
        self.assertEqual((bpy.data.actions["cast_a_spell"].frame_start, bpy.data.actions["cast_a_spell"].frame_end), (1.0, 30.0))

    def test_a_name_another_clip_has_is_numbered_and_names_and_ids_are_kept_after(self):
        prop = self.prop("Prop")
        self.clip("Lean", [(prop, "location", 0, [(0, 0.0), (10, 1.0)])])
        clips.normalize()
        kept = bpy.data.actions["Lean"][clips.ID_PROP]
        self.clip("Lean", [(prop, "location", 1, [(0, 0.0), (10, 1.0)])])
        self.clip("Lean", [(prop, "location", 2, [(0, 0.0), (10, 1.0)])])
        self.assertEqual(sorted(clips.normalize()), ["Lean 2", "Lean 3"])
        self.assertEqual(bpy.data.actions["Lean"][clips.ID_PROP], kept)
        ids = {action[clips.ID_PROP] for action in bpy.data.actions}
        self.assertEqual(len(ids), 3)
        self.assertEqual(bpy.data.actions["Lean 2"][clips.ID_PROP], clips.clip_id("Lean 2", {kept}))
        before = self.layout()
        self.assertEqual(clips.normalize(), [])
        self.assertEqual(self.layout(), before)

    def test_a_range_from_keys_between_frames_is_whole_frames_outward(self):
        prop = self.prop("Prop")
        self.clip("Drift", [(prop, "location", 0, [(0.8, 0.0), (47.6, 1.0)])])
        clips.normalize()
        drift = bpy.data.actions["Drift"]
        self.assertTrue(drift.use_frame_range)
        self.assertEqual((drift.frame_start, drift.frame_end), (0.0, 48.0))
        self.assertEqual(tuple(drift.frame_range), (0.0, 48.0))

    def test_a_clip_with_no_channels_is_kept_through_save_and_reopen(self):
        empty = bpy.data.actions.new("Empty")
        clips.normalize()
        self.assertEqual((empty.frame_start, empty.frame_end), (0.0, 0.0))
        blend = os.path.join(self.root, "scene.blend")
        self.run_steps({"type": "load", "key": "s:1", "blend": None}, {"type": "save", "blend": blend})
        self.run_steps({"type": "load", "key": "s:2", "blend": blend})
        self.assertNotIn("Empty", bpy.data.actions)
        self.worker.reset()
        empty = bpy.data.actions.new("Empty")
        clips.normalize()
        self.worker.key = "s:1"
        self.run_steps({"type": "save", "blend": blend})
        self.run_steps({"type": "load", "key": "s:2", "blend": blend})
        self.assertIn("Empty", bpy.data.actions)
        snapshot, _ = self.snapshot()
        self.assertEqual(self.by_name(snapshot)["Empty"]["channels"], 0)


class LoadTests(_BlenderCase):
    def test_a_scene_saved_by_bridge_2_20_5_reads_the_same_on_every_load(self):
        from addon import convert, export

        rig = self.rig()
        prop = self.prop("Prop", (1, -3, 2))
        self.clip("Lean", [(rig, 'pose.bones["Spine"].rotation_quaternion', 1, [(0, 0.0), (24, 0.4)])])
        self.clip("Bob", [(prop, "location", 2, [(0, 2.0), (12, 3.0)])])
        clips.normalize()
        path = self.export("glb")
        # Bridge 2.20.5 imported with no clip layout: active actions, unmuted state as glTF left it.
        self.worker.reset()
        convert._import(path, os.path.dirname(path))
        export.pack_files()
        self.assertTrue(any(owner.animation_data and owner.animation_data.action for owner in clips.owners()))
        blend = os.path.join(self.root, "old.blend")
        bpy.ops.wm.save_as_mainfile(filepath=blend, copy=True, check_existing=False)
        with open(blend, "rb") as handle:
            saved = handle.read()
        results = []
        for number in (1, 2):
            self.worker.reset()
            self.run_steps({"type": "load", "key": f"s:{number}", "blend": blend})
            self.assert_in_layout()
            self.assert_identity(bpy.data.objects["Rig"])
            snapshot, answer = self.snapshot(f"r{number}")
            results.append((snapshot["animation"], answer["clips"]))
        self.assertEqual(results[0], results[1])
        self.assertEqual(sorted(clip["name"] for clip in results[0][0]["clips"]), ["Bob", "Lean"])
        for clip in results[0][0]["clips"]:
            self.assertEqual(clip["id"], clips.clip_id(clip["name"], set()))
            self.assertTrue(os.path.isfile(os.path.join(self.folder, "anim", f"{clip['data']}.bin")))
        with open(blend, "rb") as handle:
            self.assertEqual(handle.read(), saved)

    def test_load_puts_the_scene_in_the_layout_before_replaying_edits(self):
        prop = self.prop("Prop")
        action = bpy.data.actions.new("Prop|Take 001")
        slot = action.slots.new(id_type="OBJECT", name="Prop")
        curve = action.layers.new("L").strips.new(type="KEYFRAME").channelbag(slot, ensure=True).fcurves.new("location", index=0)
        curve.keyframe_points.add(2)
        curve.keyframe_points.foreach_set("co", [1, 0, 10, 2])
        prop.animation_data_create().action = action
        prop.animation_data.action_slot = slot
        prop["nodelizer_id"] = "0123456789ab"
        blend = os.path.join(self.root, "old.blend")
        bpy.ops.wm.save_as_mainfile(filepath=blend, copy=True, check_existing=False)
        self.worker.reset()
        replay = [[{"op": "set_transform", "object": "0123456789ab", "location": [7, 8, 9]}]]
        self.run_steps({"type": "load", "key": "s:1", "blend": blend, "replay": replay})
        self.assert_in_layout()
        self.assertEqual(list(bpy.data.actions.keys()), ["Take 001"])
        self.assertEqual(tuple(bpy.data.objects["Prop"].location), (7, 8, 9))
        bpy.context.scene.frame_set(5)
        self.assertEqual(tuple(bpy.data.objects["Prop"].location), (7, 8, 9))


class SnapshotTests(_BlenderCase):
    def test_a_clip_whose_owner_was_deleted_lists_and_exports_without_it(self):
        rig = self.rig()
        prop = self.prop("Prop")
        self.clip(
            "Both",
            [(rig, 'pose.bones["Hips"].location', 0, [(0, 0.0), (10, 1.0)]), (prop, "location", 0, [(0, 0.0), (10, 1.0)])],
        )
        self.clip("Prop only", [(prop, "location", 1, [(0, 0.0), (10, 1.0)])])
        clips.normalize()
        bpy.data.objects.remove(prop, do_unlink=True)
        snapshot, _ = self.snapshot()
        found = self.by_name(snapshot)
        self.assertEqual(sorted(found), ["Both", "Prop only"])
        header, _values, _raw, _types = self.clip_file(found["Both"])
        self.assertEqual(header["targets"], [{"object": self.object_id(snapshot, "Rig"), "bone": "Hips"}])
        self.assertEqual((found["Prop only"]["channels"], found["Prop only"]["keys"]), (0, 0))
        self.assertNotIn("other", found["Prop only"])
        animations = self.glb(self.export("glb"))
        self.assertEqual(sorted(animations), ["Both"])
        self.assertNotIn("Prop", animations["Both"]["nodes"])
        self.worker.reset()
        rig = self.rig()
        prop = self.prop("Prop")
        self.clip(
            "Both",
            [(rig, 'pose.bones["Hips"].location', 0, [(0, 0.0), (10, 1.0)]), (prop, "location", 0, [(0, 0.0), (10, 1.0)])],
        )
        self.clip("Prop only", [(prop, "location", 1, [(0, 0.0), (10, 1.0)])])
        clips.normalize()
        bpy.data.objects.remove(prop, do_unlink=True)
        takes, _rate = self.fbx_takes(self.export("fbx"))
        self.assertEqual(sorted(takes), ["Both"])

    def test_a_separated_object_sharing_a_slot_lists_its_channels_once_per_owner(self):
        prop = self.prop("Prop")
        self.clip("Spin", [(prop, "rotation_euler", 2, [(0, 0.0), (24, 3.0)])])
        clips.normalize()
        copy = self.link(prop.copy())
        copy.name = "Prop.001"
        snapshot, _ = self.snapshot()
        spin = self.by_name(snapshot)["Spin"]
        self.assertEqual((spin["channels"], spin["keys"]), (2, 4))
        header, values, _raw, _types = self.clip_file(spin)
        self.assertEqual(
            header["targets"], sorted(({"object": self.object_id(snapshot, n)} for n in ("Prop", "Prop.001")), key=lambda t: t["object"])
        )
        self.assertEqual(values["channelTarget"], [0, 1])
        self.assertEqual(values["channelPath"], [2, 2])

    def test_a_curve_on_a_material_is_counted_in_other_and_kept(self):
        prop = self.prop("Prop")
        material = bpy.data.materials.new("Paint")
        prop.data.materials.append(material)
        self.clip(
            "Fade",
            [(prop, "location", 0, [(0, 0.0), (10, 1.0)]), (material, "diffuse_color", 3, [(0, 1.0), (10, 0.0)])],
        )
        clips.normalize()
        self.assert_in_layout()
        snapshot, _ = self.snapshot()
        fade = self.by_name(snapshot)["Fade"]
        self.assertEqual((fade["channels"], fade["other"]), (1, 1))
        blend = os.path.join(self.root, "scene.blend")
        self.worker.key = "s:1"
        self.run_steps({"type": "save", "blend": blend})
        self.run_steps({"type": "load", "key": "s:2", "blend": blend})
        snapshot, _ = self.snapshot("r2")
        self.assertEqual(self.by_name(snapshot)["Fade"], fade)
        self.assertEqual(self.value_at(bpy.data.actions["Fade"], "diffuse_color", 3, 5, "MATERIAL"), 0.5)

    def test_lists_flags_and_leaves_out_curves_the_canvas_doesnt_list(self):
        rig = self.rig()
        action = self.clip(
            "Mixed",
            [
                (rig, "location", 0, [(0, 0.0), (10, 1.0)]),
                (rig, "delta_location", 0, [(0, 0.0), (10, 1.0)]),
                (rig, 'pose.bones["Gone"].location', 0, [(0, 0.0), (10, 1.0)]),
                (rig, 'pose.bones["Hips"].location', 3, [(0, 0.0), (10, 1.0)]),
                (rig, 'pose.bones["Hips"].rotation_euler', 1, [(0, 0.0), (10, 1.0)]),
                (rig, "scale", 1, [(0, 1.0), (10, 2.0)]),
                (rig, "rotation_axis_angle", 0, [(0, 1.0), (10, 2.0)]),
            ],
        )
        bag = clips.keyframe_strip(action).channelbags[0]
        bag.fcurves.find("scale", index=1).mute = True
        bag.fcurves.find("rotation_axis_angle", index=0).modifiers.new("NOISE")
        location = bag.fcurves.find("location", index=0)
        location.auto_smoothing = "NONE"
        clips.normalize()
        snapshot, _ = self.snapshot()
        mixed = self.by_name(snapshot)["Mixed"]
        self.assertEqual((mixed["channels"], mixed["other"]), (4, 3))
        header, values, _raw, _types = self.clip_file(mixed)
        rig_id = self.object_id(snapshot, "Rig")
        self.assertEqual(header["targets"], [{"object": rig_id}, {"object": rig_id, "bone": "Hips"}])
        self.assertEqual(list(zip(values["channelTarget"], values["channelPath"], values["channelIndex"])), [(0, 0, 0), (0, 3, 0), (0, 4, 1), (1, 2, 1)])
        self.assertEqual(values["channelFlags"], [0, 1 | 4, 1 | 2, 1])

    def test_a_snapshot_carries_frame_rate_and_bone_flags(self):
        rig = self.rig()
        bones = rig.data.bones
        bones["Spine"].use_relative_parent = True
        bones["Spine"].inherit_scale = "ALIGNED"
        bones["Head"].use_inherit_rotation = False
        bones["Head"].use_local_location = False
        bpy.context.view_layer.objects.active = rig
        bpy.ops.object.mode_set(mode="EDIT")
        rig.data.edit_bones["Spine"].use_connect = True
        bpy.ops.object.mode_set(mode="OBJECT")
        rig.pose.bones["Head"].rotation_mode = "XYZ"
        child = self.prop("Hat")
        child.parent = rig
        child.parent_type = "BONE"
        child.parent_bone = "Head"
        child.parent_bone_head_tail_factor = 0.25
        plain = self.prop("Plain")
        bpy.context.scene.render.fps = 30
        bpy.context.scene.render.fps_base = 1.001
        snapshot, _ = self.snapshot()
        self.assertEqual(snapshot["schema"], 2)
        self.assertAlmostEqual(snapshot["animation"]["frameRate"], 30 / 1.001, places=4)
        self.assertEqual(snapshot["animation"]["clips"], [])
        entries = {obj["name"]: obj for obj in snapshot["objects"]}
        listed = {bone["name"]: bone for bone in entries["Rig"]["bones"]}
        self.assertEqual(listed["Hips"]["rotationMode"], "QUATERNION")
        for flag in ("connected", "relativeParent", "inheritScale", "inheritRotation", "localLocation"):
            self.assertNotIn(flag, listed["Hips"])
        self.assertIs(listed["Spine"]["connected"], True)
        self.assertNotIn("connected", listed["Head"])
        self.assertEqual((listed["Spine"]["relativeParent"], listed["Spine"]["inheritScale"]), (True, "ALIGNED"))
        self.assertEqual((listed["Head"]["inheritRotation"], listed["Head"]["localLocation"]), (False, False))
        self.assertEqual(listed["Head"]["rotationMode"], "XYZ")
        self.assertEqual(entries["Hat"]["parentBoneFactor"], 0.25)
        self.assertNotIn("parentBoneFactor", entries["Plain"])
        self.assertIsNotNone(plain)

    def test_keys_go_through_the_file_and_save_and_reopen_bit_for_bit(self):
        prop = self.prop("Prop")
        action = bpy.data.actions.new("Exact")
        slot = action.slots.new(id_type="OBJECT", name="Prop")
        clips._attach(prop, action, slot)
        bag = action.layers.new("Keys").strips.new(type="KEYFRAME").channelbag(slot, ensure=True)
        curve = bag.fcurves.new("location", index=1)
        curve.extrapolation = "LINEAR"
        curve.auto_smoothing = "CONT_ACCEL"
        count = 5
        co = np.array([0, 1 / 3, 7.25, -2, 12.5, 1e-6, 30.000002, 4.4, 61.75, -1e5], dtype=np.float32)
        left = np.array([-3, 9, 5.5, -1e3, 11, 2 / 3, 29, 4.4, 60, -1e5 + 1], dtype=np.float32)
        right = np.array([2, -9, 9.5, 1e3, 14, 1 / 7, 31, 4.4, 63, -1e5 - 1], dtype=np.float32)
        kinds = bpy.types.Keyframe.bl_rna.properties
        enum = lambda prop, names: np.array([kinds[prop].enum_items[n].value for n in names], dtype=np.int32)  # noqa: E731
        interpolation = ["BEZIER", "ELASTIC", "BACK", "CONSTANT", "LINEAR"]
        easing = ["AUTO", "EASE_IN", "EASE_OUT", "EASE_IN_OUT", "AUTO"]
        left_types = ["FREE", "ALIGNED", "VECTOR", "AUTO", "AUTO_CLAMPED"]
        right_types = ["AUTO_CLAMPED", "AUTO", "VECTOR", "ALIGNED", "FREE"]
        back = np.array([0.5, 1.70158, 3, 0, 9], dtype=np.float32)
        amplitude = np.array([0.1, 0.8, 2, 0, 9], dtype=np.float32)
        period = np.array([1.5, 4.1, 0.25, 0, 9], dtype=np.float32)
        points = curve.keyframe_points
        points.add(count)
        points.foreach_set("co", co)
        points.foreach_set("handle_left", left)
        points.foreach_set("handle_right", right)
        points.foreach_set("handle_left_type", enum("handle_left_type", left_types))
        points.foreach_set("handle_right_type", enum("handle_right_type", right_types))
        points.foreach_set("interpolation", enum("interpolation", interpolation))
        points.foreach_set("easing", enum("easing", easing))
        points.foreach_set("back", back)
        points.foreach_set("amplitude", amplitude)
        points.foreach_set("period", period)

        def held():
            found = {}
            for name, dtype, width in (("co", np.float32, 2), ("handle_left", np.float32, 2), ("handle_right", np.float32, 2)):
                data = np.empty(count * width, dtype=dtype)
                bpy.data.actions["Exact"].layers[0].strips[0].channelbags[0].fcurves[0].keyframe_points.foreach_get(name, data)
                found[name] = data.tobytes()
            return found

        written = held()
        clips.normalize()
        self.assertEqual(held(), written)
        snapshot, _ = self.snapshot()
        exact = self.by_name(snapshot)["Exact"]
        self.assertEqual(held(), written)
        _header, values, raw, _types = self.clip_file(exact)
        self.assertEqual(raw["keyFrame"], co[0::2].tobytes())
        self.assertEqual(raw["keyValue"], co[1::2].tobytes())
        handles = np.stack([left[0::2], left[1::2], right[0::2], right[1::2]], axis=1)
        self.assertEqual(raw["keyHandles"], handles.tobytes())
        self.assertEqual(raw["keyEase"], np.stack([back, amplitude, period], axis=1).tobytes())
        self.assertEqual(values["keyInterpolation"], [clips.INTERPOLATIONS.index(n) for n in interpolation])
        self.assertEqual(values["keyEasing"], [clips.EASINGS.index(n) for n in easing])
        self.assertEqual(
            values["keyHandleTypes"],
            [clips.HANDLE_TYPES.index(n) for pair in zip(left_types, right_types) for n in pair],
        )
        self.assertEqual(values["channelExtrapolation"], [1])
        self.assertEqual(values["channelFlags"], [clips.FLAG_CONTINUOUS])
        self.assertEqual(exact["range"], [0.0, 62.0])
        blend = os.path.join(self.root, "exact.blend")
        self.worker.key = "s:1"
        self.run_steps({"type": "save", "blend": blend})
        self.run_steps({"type": "load", "key": "s:2", "blend": blend})
        self.assertEqual(held(), written)
        snapshot, _ = self.snapshot("r2")
        self.assertEqual(self.by_name(snapshot)["Exact"], exact)
        self.assertEqual(held(), written)

    def test_the_clip_cache_is_forgotten_by_edits_that_change_owners(self):
        prop = self.prop("Prop")
        other = self.prop("Other")
        self.clip("Bob", [(prop, "location", 2, [(0, 0.0), (10, 1.0)]), (other, "location", 2, [(0, 0.0), (10, 1.0)])])
        clips.normalize()
        self.worker.key = "s:1"
        snapshot, _ = self.snapshot()
        bob_id = bpy.data.actions["Bob"][clips.ID_PROP]
        self.assertIn(bob_id, self.worker.snapshots.clips)
        prop_id, other_id = self.object_id(snapshot, "Prop"), self.object_id(snapshot, "Other")
        self.run_steps({"type": "apply", "from": "s:1", "to": "s:2", "ops": [{"op": "set_transform", "object": prop_id, "location": [1, 2, 3]}]})
        self.assertIn(bob_id, self.worker.snapshots.clips)
        # A remembered clip whose file went is written again.
        bob = self.by_name(snapshot)["Bob"]
        os.remove(os.path.join(self.folder, "anim", f"{bob['data']}.bin"))
        self.snapshot("r2")
        self.assertTrue(os.path.isfile(os.path.join(self.folder, "anim", f"{bob['data']}.bin")))
        self.run_steps({"type": "apply", "from": "s:2", "to": "s:3", "ops": [{"op": "delete_object", "object": other_id}]})
        self.assertEqual(self.worker.snapshots.clips, {})
        snapshot, _ = self.snapshot("r3")
        self.assertEqual(self.by_name(snapshot)["Bob"]["channels"], 1)

    def test_scaling_curves_by_an_applied_transform_keeps_their_handles(self):
        from addon import apply_transform

        prop = self.prop("Prop")
        action = self.clip("Bob", [(prop, "location", 0, [(0, 1.0), (10, 3.0), (20, 2.0)])])
        curve = clips.keyframe_strip(action).channelbags[0].fcurves[0]
        handles = [(0, 4), (2, -4), (9, 7), (11, 1), (19, 5), (21, -2)]
        for key, (left, right) in zip(curve.keyframe_points, zip(handles[0::2], handles[1::2])):
            key.interpolation = "BEZIER"
            key.handle_left_type = key.handle_right_type = "AUTO_CLAMPED"
            key.handle_left, key.handle_right = left, right
        apply_transform._multiply_curve(curve, 2)
        found = [(tuple(k.handle_left), tuple(k.handle_right)) for k in curve.keyframe_points]
        self.assertEqual(found, [((x1, y1 * 2), (x2, y2 * 2)) for (x1, y1), (x2, y2) in zip(handles[0::2], handles[1::2])])
        self.assertEqual([tuple(k.co) for k in curve.keyframe_points], [(0, 2), (10, 6), (20, 4)])


class RateTests(_BlenderCase):
    def keyed(self, rate, frames, name="Step", fps_base=1.0):
        """A prop keyed on `frames` at `rate`, in the layout."""
        self.worker.reset()
        bpy.context.scene.render.fps = rate
        bpy.context.scene.render.fps_base = fps_base
        prop = self.prop(f"{name}Prop")
        self.clip(name, [(prop, "location", 0, [(frame, frame / 10) for frame in frames])])
        clips.normalize()

    def frames(self, name):
        curve = clips.keyframe_strip(bpy.data.actions[name]).channelbags[0].fcurves.find("location", index=0)
        return [key.co.x for key in curve.keyframe_points]

    def assert_whole(self, frames, first, last):
        """Exports bake a key on every frame: each on a whole frame, from `first` to `last`."""
        self.assertAlmostEqual(frames[0], first, places=4)
        self.assertAlmostEqual(frames[-1], last, places=4)
        self.assertTrue(all(abs(frame - round(frame)) < 1e-4 for frame in frames), frames)

    def rate(self):
        return bpy.context.scene.render.fps / bpy.context.scene.render.fps_base

    def test_the_first_model_with_clips_sets_the_rate_and_later_ones_fit_in(self):
        self.keyed(30, [0, 1, 2, 30], "Thirty")
        thirty = self.export("glb")
        self.keyed(25, [0, 5, 25], "Quarter")
        quarter = self.export("fbx")
        self.keyed(24, [0, 6, 24], "Day")
        day = self.export("glb")
        # A GLB has times, read at 24; its keys sit on 30, so the scene takes 30.
        self.bring_in(thirty)
        self.assertEqual((bpy.context.scene.render.fps, bpy.context.scene.render.fps_base), (30, 1.0))
        self.assertEqual(self.frames("Thirty"), [float(k) for k in range(31)])
        self.assertEqual(tuple(bpy.data.actions["Thirty"].frame_range), (0.0, 30.0))
        # An FBX at 25 fits in at 30: same speed, so its frames are 30/25 as far.
        self.add(quarter)
        self.assertEqual(self.rate(), 30)
        self.assertEqual(self.frames("Thirty"), [float(k) for k in range(31)])
        quarter_frames = self.frames("Quarter")
        self.assertEqual((quarter_frames[0], quarter_frames[-1]), (0.0, 30.0))
        self.assertEqual(tuple(bpy.data.actions["Quarter"].frame_range), (0.0, 30.0))
        # A GLB at 24 fits in too, with keys between frames, its range whole frames outward.
        self.add(day)
        self.assertEqual(self.rate(), 30)
        day_frames = self.frames("Day")
        self.assertAlmostEqual(day_frames[-1], 30.0, places=4)
        self.assertTrue(any(abs(f - round(f)) > 0.01 for f in day_frames))
        self.assertEqual(tuple(bpy.data.actions["Day"].frame_range), (0.0, 30.0))
        snapshot, _ = self.snapshot()
        self.assertEqual(snapshot["animation"]["frameRate"], 30.0)

    def test_clips_keep_their_seconds_through_both_formats_at_29_97_and_30(self):
        for fps, base in ((30, 1.001), (30, 1.0)):
            with self.subTest(fps=fps, base=base):
                rate = fps / base
                self.keyed(fps, [0, 7, 31], "Step", fps_base=base)
                glb = self.export("glb")
                # Out: the GLB lasts as many seconds as the range.
                self.assertAlmostEqual(self.glb(glb)["Step"]["seconds"], 31 / rate, places=5)
                fbx = self.export("fbx")
                # In: the FBX sets the scene's rate, its keys on the frames they left.
                self.bring_in(fbx)
                # FBX keeps NTSC as 29.97, a millionth from 30 / 1.001.
                self.assertAlmostEqual(self.rate(), rate, places=4)
                self.assert_whole(self.frames("Step"), 0.0, 31.0)
                self.assertEqual(tuple(bpy.data.actions["Step"].frame_range), (0.0, 31.0))
                # The GLB fits into that scene at the same speed, back on the same frames.
                self.add(glb)
                self.assert_whole(self.frames("Step 2"), 0.0, 31.0)
                self.assertEqual(tuple(bpy.data.actions["Step 2"].frame_range), (0.0, 31.0))

    def test_a_one_second_glb_lasts_one_second_in_a_scene_at_29_97(self):
        self.keyed(24, [0, 12, 24], "Second")
        second = self.export("glb")
        self.keyed(30, [0, 30], "Ntsc", fps_base=1.001)
        ntsc = self.export("fbx")
        self.bring_in(ntsc)
        self.add(second)
        rate = self.rate()
        self.assertAlmostEqual(rate, 30 / 1.001, places=4)
        self.assertAlmostEqual(self.frames("Second")[-1] / rate, 1.0, places=5)
        self.assertAlmostEqual(self.frames("Ntsc")[-1] / rate, 30 / rate, places=5)

    def test_an_fbx_sets_its_own_rate_in_an_empty_scene(self):
        self.keyed(25, [0, 5, 25], "Quarter")
        quarter = self.export("fbx")
        self.bring_in(quarter)
        self.assertEqual(self.rate(), 25)
        self.assert_whole(self.frames("Quarter"), 0.0, 25.0)
        self.assertEqual(tuple(bpy.data.actions["Quarter"].frame_range), (0.0, 25.0))

    def test_a_model_without_clips_leaves_the_rate(self):
        self.worker.reset()
        bpy.context.scene.render.fps = 30
        self.prop("Still")
        still = self.export("fbx")
        self.bring_in(still)
        self.assertEqual((bpy.context.scene.render.fps, bpy.context.scene.render.fps_base), (24, 1.0))

    def test_a_glb_whose_keys_sit_on_no_known_rate_stays_at_24(self):
        self.keyed(24, [0, 6, 24], "Day")
        day = self.export("glb")
        self.bring_in(day)
        self.assertEqual(self.rate(), 24)
        self.assertEqual(self.frames("Day")[-1], 24.0)

    def test_clearing_puts_back_24_frames_a_second_frame_1_and_no_actions(self):
        from addon import worker

        bpy.context.scene.render.fps = 30
        bpy.context.scene.render.fps_base = 1.001
        bpy.context.scene.frame_set(17)
        action = bpy.data.actions.new("Left over")
        action.use_fake_user = True
        worker._clear()
        scene = bpy.context.scene
        self.assertEqual((scene.render.fps, scene.render.fps_base, scene.frame_current), (24, 1.0, 1))
        self.assertEqual(len(bpy.data.actions), 0)


class ExportTests(_BlenderCase):
    def baseline(self):
        """Phase 0's animated rig: Lean and Reach, 2 seconds each at 24 frames a second."""
        rig = self.rig()
        self.clip(
            "Lean",
            [
                (rig, 'pose.bones["Hips"].location', 0, [(0, 0.0), (24, 0.2), (48, 0.0)]),
                (rig, 'pose.bones["Spine"].rotation_quaternion', 1, [(0, 0.0), (24, 0.3), (48, 0.0)]),
            ],
        )
        self.clip(
            "Reach",
            [
                (rig, 'pose.bones["Hips"].location', 2, [(0, 0.0), (24, -0.1), (48, 0.0)]),
                (rig, 'pose.bones["Head"].rotation_quaternion', 2, [(0, 0.0), (24, 0.3), (48, 0.0)]),
            ],
        )
        clips.normalize()
        return rig

    def test_the_animated_rig_keeps_lean_and_reach_at_2_seconds_in_both_formats(self):
        self.baseline()
        animations = self.glb(self.export("glb"))
        self.assertEqual(sorted(animations), ["Lean", "Reach"])
        for name in ("Lean", "Reach"):
            self.assertAlmostEqual(animations[name]["seconds"], 2.0, places=5)
        self.assertIn("Hips", animations["Lean"]["nodes"])
        self.assertIn("Spine", animations["Lean"]["nodes"])
        self.assertIn("Head", animations["Reach"]["nodes"])
        # The scene is at rest after both exports.
        self.baseline_is_at_rest()
        self.worker.reset()
        self.baseline()
        path = self.export("fbx")
        self.baseline_is_at_rest()
        takes, rate = self.fbx_takes(path)
        self.assertEqual(sorted(takes), ["Lean", "Reach"])
        for name in ("Lean", "Reach"):
            start, end = takes[name]["Rig"]
            self.assertAlmostEqual((end - start) / rate, 2.0, places=5)
        # Read back through the worker, they are the same two clips.
        self.bring_in(path)
        self.assert_in_layout()
        self.assertEqual(sorted(a.name for a in bpy.data.actions), ["Lean", "Reach"])
        self.assertEqual(tuple(bpy.data.actions["Lean"].frame_range), (0.0, 48.0))
        lean = bpy.data.actions["Lean"]
        self.assertAlmostEqual(self.value_at(lean, 'pose.bones["Hips"].location', 0, 24), 0.2, places=4)

    def baseline_is_at_rest(self):
        rig = bpy.data.objects["Rig"]
        self.assert_identity(rig)
        for owner in clips.owners():
            animation = getattr(owner, "animation_data", None)
            if animation is not None:
                self.assertIsNone(animation.action)
                self.assertTrue(all(track.mute for track in animation.nla_tracks))

    def prop_beside_rig(self):
        rig = self.rig()
        prop = self.prop("Prop", (2, 0, 0))
        self.clip("Bob", [(prop, "location", 2, [(0, 0.0), (12, 1.0), (24, 0.0)])])
        self.clip("Lean", [(rig, 'pose.bones["Hips"].location', 0, [(0, 0.0), (24, 0.5)])])
        clips.normalize()
        return rig, prop

    def test_a_clip_moving_only_a_prop_beside_one_armature_moves_only_the_prop(self):
        self.prop_beside_rig()
        animations = self.glb(self.export("glb"))
        self.assertEqual(sorted(animations), ["Bob", "Lean"])
        self.assertEqual(set(animations["Bob"]["nodes"]), {"Prop"})
        self.assertNotIn("Prop", animations["Lean"]["nodes"])
        self.assertIn("Hips", animations["Lean"]["nodes"])
        self.assertAlmostEqual(animations["Bob"]["seconds"], 1.0, places=5)
        # Read back with Blender's importer, Bob moves the prop and Lean the rig.
        self.worker.reset()
        self.prop_beside_rig()
        self.bring_in(self.export("glb"))
        state = self.assert_in_layout()
        self.assertEqual(sorted(t[0] for t in state["owners"]["OBJECT:Prop"]["tracks"]), ["Bob"])
        self.assertEqual(sorted(t[0] for t in state["owners"]["OBJECT:Rig"]["tracks"]), ["Lean"])

    def test_an_export_of_the_prop_alone_has_only_the_clips_that_move_it(self):
        _rig, prop = self.prop_beside_rig()
        animations = self.glb(self.export("glb", [prop]))
        self.assertEqual(sorted(animations), ["Bob"])
        self.worker.reset()
        _rig, prop = self.prop_beside_rig()
        takes, _rate = self.fbx_takes(self.export("fbx", [prop]))
        self.assertEqual(sorted(takes), ["Bob"])
        self.assertEqual(set(takes["Bob"]), {"Prop"})

    def test_a_lone_armature_isnt_given_another_rigs_clips(self):
        # With export_anim_single_armature on, glTF gives a lone armature every action that moves a
        # bone. Another rig's clip, its rig deleted or left out of the export, would play on it.
        for leave in ("deleted", "left out"):
            with self.subTest(leave):
                self.worker.reset()
                rig = self.rig()
                other = self.rig("Other")
                self.clip("Lean", [(rig, 'pose.bones["Hips"].location', 0, [(0, 0.0), (24, 0.5)])])
                self.clip("Wag", [(other, 'pose.bones["Hips"].location', 1, [(0, 0.0), (12, 0.5)])])
                clips.normalize()
                if leave == "deleted":
                    bpy.data.objects.remove(other, do_unlink=True)
                    path = self.export("glb")
                else:
                    path = self.export("glb", [rig])
                animations = self.glb(path)
                self.assertEqual(sorted(animations), ["Lean"])
                self.assertAlmostEqual(animations["Lean"]["seconds"], 1.0, places=5)

    def face(self):
        face = self.prop("Face")
        face.shape_key_add(name="Basis")
        smile = face.shape_key_add(name="Smile")
        smile.data[1].co.z = 0.3
        smile.value = 0.0
        self.clip(
            "Smile",
            [
                (face.data.shape_keys, 'key_blocks["Smile"].value', 0, [(0, 0.0), (12, 1.0), (24, 0.25)]),
                (face, "location", 2, [(0, 0.0), (24, 1.0)]),
            ],
        )
        clips.normalize()
        return face

    def test_shape_key_clips_survive_both_exporters(self):
        for fmt in ("glb", "fbx"):
            with self.subTest(fmt):
                self.worker.reset()
                face = self.face()
                self.assertEqual(face.data.shape_keys.key_blocks["Smile"].value, 0.0)
                path = self.export(fmt)
                self.assertEqual(face.data.shape_keys.key_blocks["Smile"].value, 0.0)
                self.bring_in(path)
                state = self.assert_in_layout()
                self.assertEqual(list(state["actions"]), ["Smile"])
                smile = bpy.data.actions["Smile"]
                start = 0
                self.assertEqual(tuple(smile.frame_range), (start, start + 24))
                for frame, value in ((0, 0.0), (12, 1.0), (24, 0.25)):
                    found = self.value_at(smile, 'key_blocks["Smile"].value', 0, start + frame, "KEY")
                    self.assertAlmostEqual(found, value, places=4)
                self.assertAlmostEqual(self.value_at(smile, "location", 2, start + 24, "OBJECT"), 1.0, places=4)
                face = next(obj for obj in bpy.context.scene.objects if obj.type == "MESH")
                self.assertEqual(face.data.shape_keys.key_blocks["Smile"].value, 0.0)
                snapshot, _ = self.snapshot({"glb": "r1", "fbx": "r2"}[fmt])
                clip = self.by_name(snapshot)["Smile"]
                header, values, _raw, _types = self.clip_file(clip)
                face_id = self.object_id(snapshot, face.name)
                self.assertIn({"object": face_id, "shape": "Smile"}, header["targets"])
                shape = header["targets"].index({"object": face_id, "shape": "Smile"})
                self.assertIn(shape, values["channelTarget"])
                at = values["channelTarget"].index(shape)
                self.assertEqual(values["channelPath"][at], clips.SHAPE_PATH)

    def test_the_fbx_take_hook_applies_on_this_blender(self):
        from io_scene_fbx import export_fbx_bin

        from addon import fbx_takes

        stock = export_fbx_bin.fbx_animations
        with fbx_takes.takes() as hooked:
            self.assertTrue(hooked)
            self.assertIsNot(export_fbx_bin.fbx_animations, stock)
        self.assertIs(export_fbx_bin.fbx_animations, stock)

    def test_without_the_hook_the_stock_exporter_still_writes_the_file(self):
        from io_scene_fbx import export_fbx_bin

        from addon import fbx_takes

        self.baseline()
        with mock.patch.object(fbx_takes, "HOOKS", ("fbx_animations", "fbx_animations_gone")):
            with fbx_takes.takes() as hooked:
                self.assertFalse(hooked)
                self.assertTrue(callable(export_fbx_bin.fbx_animations))
            path = self.export("fbx")
        self.assertGreater(os.path.getsize(path), 0)

    def test_the_blender_nodes_own_exports_keep_their_options(self):
        from addon import export

        self.baseline()
        with mock.patch.object(export, "_options", wraps=export._options) as options:
            export.export(os.path.join(self.root, "x.glb"), "glb")
            options.assert_not_called()
            export.export(os.path.join(self.root, "y.glb"), "glb", clips=True)
            self.assertEqual(options.call_args.kwargs["export_animation_mode"], "ACTIONS")
            self.assertIs(options.call_args.kwargs["export_anim_single_armature"], False)
        with mock.patch("addon.fbx_takes.takes", wraps=__import__("addon.fbx_takes").fbx_takes.takes) as takes:
            export.export(os.path.join(self.root, "x.fbx"), "fbx")
            takes.assert_not_called()
            export.export(os.path.join(self.root, "y.fbx"), "fbx", clips=True)
            takes.assert_called_once()


class _EditCase(_BlenderCase):
    """A scene the worker holds as `s:1`, edited by `apply` steps as the host sends them."""

    def begin(self):
        from addon import scene_data

        clips.normalize()
        scene_data.ensure_ids()
        self.worker.key = "s:1"
        self.steps = 1

    def ids(self):
        from addon import scene_data

        return {obj.name: obj[scene_data.ID_PROP] for obj in bpy.context.scene.objects}

    def apply(self, *ops):
        self.steps += 1
        step = {"type": "apply", "from": self.worker.key, "to": f"s:{self.steps}", "ops": list(ops)}
        return self.run_steps(step)[0]

    def refused(self, *ops, index=None):
        """Sends a list the worker must refuse with op_invalid at `index`, changing nothing."""
        before = self.state()
        step = wp.check_step({"type": "apply", "from": self.worker.key, "to": "s:refused", "ops": list(ops)})
        answer = self.worker.run({"id": "t", "type": "run", "steps": [step]})
        self.assertFalse(answer["ok"], answer)
        self.assertEqual((answer["code"], answer.get("index")), ("op_invalid", len(ops) - 1 if index is None else index), answer)
        self.assertEqual(self.state(), before)
        return answer

    def curves(self, clip, channels):
        """A set_curves edit for `channels`, its file written where the host writes them."""
        data = curves_file(channels)
        digest = meshfile.digest(data)
        folder = os.path.join(self.folder, "ops")
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, f"{digest}.bin")
        with open(path, "wb") as handle:
            handle.write(data)
        counts = clips.read_curves({"file": path, "data": digest, "channels": len(channels), "count": sum(len(c["frame"]) for c in channels)})
        return {"op": "set_curves", "clip": clip, "channels": counts["channels"], "count": counts["keys"], "data": digest, "file": path}

    # Reading what's there.

    def key_bytes(self, curve):
        """Everything a curve holds, as bytes, to compare bit for bit."""
        points = curve.keyframe_points
        count = len(points)
        held = [curve.extrapolation, curve.auto_smoothing, curve.mute, curve.group.name if curve.group else None]
        for name, dtype, width in (
            ("co", np.float32, 2),
            ("handle_left", np.float32, 2),
            ("handle_right", np.float32, 2),
            ("handle_left_type", np.int32, 1),
            ("handle_right_type", np.int32, 1),
            ("interpolation", np.int32, 1),
            ("easing", np.int32, 1),
            ("back", np.float32, 1),
            ("amplitude", np.float32, 1),
            ("period", np.float32, 1),
        ):
            data = np.empty(count * width, dtype=dtype)
            points.foreach_get(name, data)
            held.append(data.tobytes())
        return tuple(held)

    def bags(self, action):
        """Each slot's curves, by slot identifier and `path[index]`."""
        strip = clips.keyframe_strip(action)
        found = {}
        for slot in action.slots:
            bag = strip.channelbag(slot) if strip else None
            found[slot.identifier] = {
                f"{curve.data_path}[{curve.array_index}]": self.key_bytes(curve) for curve in (bag.fcurves if bag else ())
            }
        return found

    def state(self):
        render = bpy.context.scene.render
        return {
            "layout": self.layout(),
            "curves": {action.name: self.bags(action) for action in bpy.data.actions},
            "rate": (render.fps, render.fps_base),
            "objects": sorted(obj.name for obj in bpy.context.scene.objects),
        }

    def slot_of(self, owner, action):
        return clips._slot_of(owner, action)

    def curve(self, owner, action, path, index):
        bag = clips.keyframe_strip(action).channelbag(self.slot_of(owner, action))
        return bag.fcurves.find(path, index=index)

    def action(self, name):
        return bpy.data.actions[name]

    def clip_id(self, name):
        return self.action(name)[clips.ID_PROP]

    def entry(self, name="r1"):
        snapshot, _ = self.snapshot(name)
        return snapshot, self.by_name(snapshot)

    def face_mesh(self, name, islands=1):
        """A mesh object of `islands` loose triangles with shape keys Basis and Smile."""
        mesh = bpy.data.meshes.new(name)
        points, faces = [], []
        for island in range(islands):
            start = len(points)
            points += [(island * 3.0, 0, 0), (island * 3.0 + 1, 0, 0), (island * 3.0, 1, 0)]
            faces.append((start, start + 1, start + 2))
        mesh.from_pydata(points, [], faces)
        obj = self.link(bpy.data.objects.new(name, mesh))
        obj.shape_key_add(name="Basis")
        obj.shape_key_add(name="Smile")
        return obj

    def tracks(self, owner):
        animation = owner.animation_data
        if animation is None:
            return []
        return [
            (track.name, track.mute, [(s.action.name, s.action_slot.identifier if s.action_slot else None) for s in track.strips])
            for track in animation.nla_tracks
        ]


def keyed(target, path, index, keys, interpolation=1):
    """A channel of `(frame, value)` keys, Straight, with handles on the keys."""
    spec = channel(target, path, index, [k[0] for k in keys], [k[1] for k in keys])
    spec["interpolation"] = array.array("B", [interpolation] * len(keys))
    return spec


class ClipEditTests(_EditCase):
    def test_set_curves_on_a_clip_with_no_channels_makes_slot_track_strip_and_group(self):
        rig = self.rig()
        prop = self.prop("Prop")
        self.begin()
        ids = self.ids()
        wave = "0123456789ab"
        self.apply(
            {"op": "add_clip", "clip": wave, "name": "Wave", "range": [0, 10]},
        )
        self.assertEqual(self.bags(self.action("Wave")), {})
        self.apply(
            self.curves(
                wave,
                [
                    keyed({"object": ids["Prop"]}, 0, 2, [(0, 0.0), (10, 1.0)]),
                    keyed({"object": ids["Rig"], "bone": "Hips"}, 1, 1, [(0, 0.0), (10, 0.5)]),
                ],
            )
        )
        action = self.action("Wave")
        self.assertEqual(action[clips.ID_PROP], wave)
        self.assertEqual(self.tracks(prop), [("Wave", True, [("Wave", "OBProp")])])
        self.assertEqual(self.tracks(rig), [("Wave", True, [("Wave", "OBRig")])])
        self.assertEqual(self.curve(prop, action, "location", 2).group.name, "Object Transforms")
        self.assertEqual(self.curve(rig, action, 'pose.bones["Hips"].rotation_quaternion', 1).group.name, "Hips")
        before = self.assert_in_layout()
        self.assertEqual(clips.normalize(), [])
        self.assertEqual(self.layout(), before)
        animations = self.glb(self.export("glb"))
        self.assertEqual(sorted(animations), ["Wave"])
        self.assertIn("Prop", animations["Wave"]["nodes"])
        self.assertIn("Hips", animations["Wave"]["nodes"])
        takes, _rate = self.fbx_takes(self.export("fbx"))
        self.assertEqual(sorted(takes), ["Wave"])
        self.assertEqual(sorted(takes["Wave"]), ["Prop", "Rig"])

    def test_set_curves_replaces_every_key_of_its_channel_and_no_other_channel_changes(self):
        prop = self.prop("Prop")
        self.clip("Bob", [(prop, "location", i, [(0, 0.0), (5, 1.0 + i), (10, 0.0)]) for i in range(3)])
        self.begin()
        action = self.action("Bob")
        others = [self.key_bytes(self.curve(prop, action, "location", i)) for i in (1, 2)]
        self.apply(self.curves(self.clip_id("Bob"), [keyed({"object": self.ids()["Prop"]}, 0, 0, [(2, 7.0), (4, 8.0)])]))
        curve = self.curve(prop, action, "location", 0)
        self.assertEqual([tuple(k.co) for k in curve.keyframe_points], [(2, 7), (4, 8)])
        self.assertEqual([self.key_bytes(self.curve(prop, action, "location", i)) for i in (1, 2)], others)

    def every_field(self, target):
        """A channel with every interpolation, easing and handle kind, keys between frames and
        easing settings other than Blender's."""
        count = 13
        frames = [i * 2.5 + (0.25 if i % 3 else 0) for i in range(count)]
        values = [((i * 7) % 5) * 0.37 - 0.5 for i in range(count)]
        spec = channel(target, 2, 1, frames, values, extrapolation=1, flags=clips.FLAG_CONTINUOUS)
        spec["interpolation"] = array.array("B", range(count))
        spec["easing"] = array.array("B", [i % 4 for i in range(count)])
        spec["handleTypes"] = array.array("B", [value for i in range(count) for value in (i % 5, (i + 2) % 5)])
        handles = []
        for frame, value in zip(frames, values):
            handles += [frame - 0.7, value + 0.3, frame + 1.1, value - 0.2]
        spec["handles"] = array.array("f", handles)
        spec["ease"] = array.array("f", [v for i in range(count) for v in (1.5 + i * 0.1, 0.3 + i * 0.01, 2.0 + i)])
        return spec

    def test_every_key_field_goes_through_bit_for_bit_and_through_save_and_reopen(self):
        prop = self.prop("Prop")
        prop.rotation_mode = "XYZ"
        self.begin()
        clip = "0123456789ab"
        sent = [self.every_field({"object": self.ids()["Prop"]})]
        self.apply({"op": "add_clip", "clip": clip, "name": "All", "range": [0, 30]}, self.curves(clip, sent))
        expected, _counts = clips.pack_clip(sent)
        _snapshot, found = self.entry()
        self.assertEqual(found["All"]["data"], meshfile.digest(expected))
        self.assertIn("keyEase", {entry["name"] for entry in decode(expected)[0]["arrays"]})
        blend = os.path.join(self.root, "scene.blend")
        self.run_steps({"type": "save", "blend": blend})
        self.run_steps({"type": "load", "key": "s:9", "blend": blend})
        _snapshot, found = self.entry("r2")
        self.assertEqual(found["All"]["data"], meshfile.digest(expected))

    def test_a_file_with_no_ease_gives_blenders_defaults(self):
        prop = self.prop("Prop")
        self.begin()
        clip = "0123456789ab"
        sent = [keyed({"object": self.ids()["Prop"]}, 0, 0, [(0, 1.0), (3, 2.0)])]
        data = curves_file(sent)
        self.assertNotIn("keyEase", {entry["name"] for entry in meshfile.read(data)[0]["arrays"]})
        self.apply({"op": "add_clip", "clip": clip, "name": "Plain", "range": [0, 3]}, self.curves(clip, sent))
        curve = self.curve(prop, self.action("Plain"), "location", 0)
        defaults = struct.unpack("<3f", struct.pack("<3f", *clips.EASE_DEFAULTS))
        for key in curve.keyframe_points:
            self.assertEqual((key.back, key.amplitude, key.period), defaults)
        _snapshot, found = self.entry()
        header, _values, _raw, _types = self.clip_file(found["Plain"])
        self.assertNotIn("keyEase", {entry["name"] for entry in header["arrays"]})

    def test_each_refusal_leaves_the_scene_as_it_was_and_names_its_edit(self):
        rig = self.rig()
        prop = self.prop("Prop")
        face = self.face_mesh("Face")
        self.clip("Walk", [(prop, "location", 0, [(0, 0.0), (10, 1.0)])])
        self.clip("Run", [(rig, 'pose.bones["Hips"].location', 0, [(0, 0.0), (10, 1.0)])])
        self.begin()
        curve = self.curve(prop, self.action("Walk"), "location", 0)
        curve.modifiers.new("NOISE")
        ids = self.ids()
        walk, run, missing = self.clip_id("Walk"), self.clip_id("Run"), "ffffffffffff"
        harmless = {"op": "set_clip", "clip": walk, "range": [0, 12]}
        prop_x = keyed({"object": ids["Prop"]}, 0, 1, [(0, 1.0)])
        cases = [
            {"op": "remove_clip", "clip": missing},
            {"op": "rename_clip", "clip": missing, "name": "Jog"},
            {"op": "set_clip", "clip": missing, "range": [0, 1]},
            self.curves(missing, [prop_x]),
            {"op": "remove_curves", "clip": missing, "channels": [{"object": ids["Prop"], "path": "location", "index": 0}]},
            {"op": "untie_curves", "clip": missing, "object": ids["Prop"]},
            {"op": "add_clip", "clip": walk, "name": "Jog", "range": [0, 1]},
            {"op": "add_clip", "clip": missing, "name": "Run", "range": [0, 1]},
            {"op": "add_clip", "clip": missing, "name": "Jog", "range": [0, 1], "copy": "eeeeeeeeeeee"},
            {"op": "rename_clip", "clip": walk, "name": "Run"},
            self.curves(walk, [keyed({"object": "eeeeeeeeeeee"}, 0, 0, [(0, 1.0)])]),
            self.curves(walk, [keyed({"object": ids["Rig"], "bone": "Tail"}, 0, 0, [(0, 1.0)])]),
            self.curves(walk, [keyed({"object": ids["Prop"], "bone": "Hips"}, 0, 0, [(0, 1.0)])]),
            self.curves(walk, [keyed({"object": ids["Prop"]}, 1, 0, [(0, 1.0)])]),
            self.curves(walk, [keyed({"object": ids["Rig"], "bone": "Hips"}, 2, 0, [(0, 1.0)])]),
            self.curves(walk, [keyed({"object": ids["Prop"]}, 0, 0, [(0, 1.0)])]),
            {"op": "remove_curves", "clip": walk, "channels": [{"object": ids["Prop"], "path": "location", "index": 2}]},
            {"op": "remove_curves", "clip": run, "channels": [{"object": ids["Prop"], "path": "location", "index": 0}]},
            {"op": "remove_curves", "clip": walk, "channels": [{"object": "eeeeeeeeeeee", "path": "location", "index": 0}]},
            {"op": "untie_curves", "clip": walk, "object": ids["Prop"]},
            {"op": "untie_curves", "clip": walk, "object": "eeeeeeeeeeee"},
        ]
        for op in cases:
            with self.subTest(op=op):
                self.refused(harmless, op)
        # A shape key's channel never reaches the scene: the file itself is refused.
        data = curves_file([keyed({"object": ids["Face"], "shape": "Smile"}, 5, 0, [(0, 1.0)])])
        path = os.path.join(self.folder, "ops", f"{meshfile.digest(data)}.bin")
        with open(path, "wb") as handle:
            handle.write(data)
        self.refused(harmless, {"op": "set_curves", "clip": walk, "channels": 1, "count": 1, "data": meshfile.digest(data), "file": path})
        self.assertIsNotNone(face)

    def test_edits_after_others_in_one_list_see_what_those_leave(self):
        prop = self.prop("Prop")
        other = self.prop("Other")
        self.clip("Walk", [(prop, "location", 0, [(0, 0.0), (10, 1.0)])])
        self.begin()
        ids = self.ids()
        walk, new = self.clip_id("Walk"), "0123456789ab"
        self.apply(
            {"op": "add_clip", "clip": new, "name": "Fresh", "range": [0, 5]},
            self.curves(new, [keyed({"object": ids["Other"]}, 4, 2, [(0, 1.0), (5, 2.0)])]),
        )
        self.assertEqual([tuple(k.co) for k in self.curve(other, self.action("Fresh"), "scale", 2).keyframe_points], [(0, 1), (5, 2)])
        x = [keyed({"object": ids["Prop"]}, 0, 1, [(0, 1.0)])]
        self.refused({"op": "remove_clip", "clip": walk}, self.curves(walk, x))
        self.refused({"op": "delete_object", "object": ids["Prop"]}, self.curves(walk, x))
        self.refused({"op": "join", "object": ids["Other"], "objects": [ids["Prop"]]}, self.curves(walk, x))
        self.refused({"op": "remove_clip", "clip": walk}, {"op": "rename_clip", "clip": walk, "name": "Again"})
        # A name freed earlier in the list may be taken, and a removed id given again.
        self.apply(
            {"op": "rename_clip", "clip": walk, "name": "Stroll"},
            {"op": "add_clip", "clip": "aaaaaaaaaaaa", "name": "Walk", "range": [0, 1]},
            {"op": "remove_clip", "clip": new},
            {"op": "add_clip", "clip": new, "name": "Fresh", "range": [0, 2]},
        )
        self.assertEqual(sorted(a.name for a in bpy.data.actions), ["Fresh", "Stroll", "Walk"])
        self.assertEqual(self.tracks(other), [])
        self.assert_in_layout()
        self.assertIsNotNone(prop)

    def test_a_rotation_curve_the_mode_no_longer_reads_can_still_be_removed(self):
        prop = self.prop("Prop")
        self.clip("Spin", [(prop, "rotation_euler", 2, [(0, 0.0), (10, 3.0)]), (prop, "location", 0, [(0, 0.0), (10, 1.0)])])
        self.begin()
        prop.rotation_mode = "QUATERNION"
        prop_id, spin = self.ids()["Prop"], self.clip_id("Spin")
        # Writing still goes by the rotation mode.
        self.refused(self.curves(spin, [keyed({"object": prop_id}, 2, 2, [(0, 1.0)])]))
        self.apply({"op": "remove_curves", "clip": spin, "channels": [{"object": prop_id, "path": "rotation_euler", "index": 2}]})
        self.assertIsNone(self.curve(prop, self.action("Spin"), "rotation_euler", 2))
        self.refused({"op": "remove_curves", "clip": spin, "channels": [{"object": prop_id, "path": "rotation_euler", "index": 2}]})

    def test_a_set_curves_on_an_object_a_rebuild_earlier_in_the_list_replaces_is_refused(self):
        import bmesh

        mesh = bpy.data.meshes.new("Body")
        bm = bmesh.new()
        bmesh.ops.create_icosphere(bm, subdivisions=3, radius=1)
        bm.to_mesh(mesh)
        bm.free()
        self.link(bpy.data.objects.new("Body", mesh))
        self.begin()
        rebuild = {"op": "rebuild_quads", "object": self.ids()["Body"], "mode": "faces", "faces": 160, "tolerance": 0.01, "sharp": True, "symmetric": False}
        self.apply(rebuild)
        made = self.ids()["Body quads"]
        clip = "0123456789ab"
        self.apply({"op": "add_clip", "clip": clip, "name": "Bob", "range": [0, 10]}, self.curves(clip, [keyed({"object": made}, 0, 2, [(0, 0.0), (10, 1.0)])]))
        key = self.worker.key
        answer = self.refused(rebuild, self.curves(clip, [keyed({"object": made}, 0, 2, [(0, 2.0)])]))
        self.assertEqual(answer["key"], key)
        self.assertEqual(self.worker.key, key)
        # Other edits naming the object the rebuild replaces are refused the same way.
        self.refused(rebuild, {"op": "set_visible", "object": made, "visible": False})
        # A rebuild alone still replaces it, and takes its slot out of the clip.
        self.apply(rebuild)
        self.assertNotIn(made, self.ids().values())
        self.assertEqual(self.bags(self.action("Bob")), {})

    def test_a_copy_of_a_clip_moving_a_rig_a_prop_and_a_shape_key(self):
        rig = self.rig()
        prop = self.prop("Prop")
        face = self.face_mesh("Face")
        keys = face.data.shape_keys
        self.clip(
            "Walk",
            [
                (rig, 'pose.bones["Hips"].location', 1, [(0, 0.0), (10, 1.0)]),
                (prop, "location", 0, [(0, 0.0), (10, 2.0)]),
                (keys, 'key_blocks["Smile"].value', 0, [(0, 0.0), (10, 1.0)]),
            ],
        )
        self.begin()
        source = self.action("Walk")
        source[clips.SOURCE_PROP] = "Walk"
        copy = "0123456789ab"
        self.apply({"op": "add_clip", "clip": copy, "name": "Walk 2", "range": [2, 8], "copy": self.clip_id("Walk")})
        made = self.action("Walk 2")
        self.assertEqual(made[clips.ID_PROP], copy)
        self.assertNotIn(clips.SOURCE_PROP, made)
        self.assertTrue(made.use_fake_user)
        self.assertEqual((made.frame_start, made.frame_end), (2, 8))
        self.assertEqual(self.bags(made), self.bags(source))
        for owner in (rig, prop, keys):
            self.assertEqual(self.slot_of(owner, made).handle, self.slot_of(owner, source).handle)
            names = [track[0] for track in self.tracks(owner)]
            self.assertEqual(sorted(names), ["Walk", "Walk 2"])
        self.assert_in_layout()
        held = self.bags(source)
        self.apply(self.curves(copy, [keyed({"object": self.ids()["Prop"]}, 0, 0, [(1, 5.0)])]))
        self.assertEqual(self.bags(source), held)
        self.assertEqual([tuple(k.co) for k in self.curve(prop, made, "location", 0).keyframe_points], [(1, 5)])

    def test_a_rename_keeps_the_clips_file_and_renames_its_tracks(self):
        prop = self.prop("Prop")
        self.clip("Walk", [(prop, "location", 0, [(0, 0.0), (10, 1.0)])])
        self.clip("Run", [(prop, "location", 1, [(0, 0.0), (10, 1.0)])])
        self.begin()
        _snapshot, before = self.entry()
        self.refused({"op": "rename_clip", "clip": self.clip_id("Walk"), "name": "Run"})
        self.apply({"op": "rename_clip", "clip": self.clip_id("Walk"), "name": "Stroll"})
        _snapshot, after = self.entry("r2")
        self.assertEqual(sorted(after), ["Run", "Stroll"])
        self.assertEqual(after["Stroll"]["data"], before["Walk"]["data"])
        self.assertEqual(after["Stroll"]["id"], before["Walk"]["id"])
        self.assertIn(("Stroll", True, [("Stroll", "OBProp")]), self.tracks(prop))
        self.assert_in_layout()

    def test_a_range_shorter_than_the_keys_keeps_them_and_exports_stop_at_it(self):
        prop = self.prop("Prop")
        self.clip("Walk", [(prop, "location", 0, [(0, 0.0), (24, 1.0), (48, 0.0)])])
        self.begin()
        self.apply({"op": "set_clip", "clip": self.clip_id("Walk"), "range": [0, 24]})
        action = self.action("Walk")
        self.assertEqual((action.frame_start, action.frame_end), (0, 24))
        self.assertEqual([k.co.x for k in self.curve(prop, action, "location", 0).keyframe_points], [0, 24, 48])
        self.assertAlmostEqual(self.glb(self.export("glb"))["Walk"]["seconds"], 1.0, places=4)
        takes, _rate = self.fbx_takes(self.export("fbx"))
        # Blender's own importer puts a take one frame later; the take is the range's 24 frames.
        start, end = takes["Walk"]["Prop"]
        self.assertEqual(end - start, 24.0)

    def test_a_frame_rate_keeps_keys_on_their_frames(self):
        prop = self.prop("Prop")
        self.clip("Walk", [(prop, "location", 0, [(0, 0.0), (7, 1.0)])])
        self.begin()
        for rate in (29.97, 12.5):
            self.apply({"op": "set_frame_rate", "rate": rate})
            render = bpy.context.scene.render
            self.assertEqual(render.fps, round(rate))
            self.assertAlmostEqual(render.fps / render.fps_base, rate, delta=rate * 1e-6)
            self.assertEqual([k.co.x for k in self.curve(prop, self.action("Walk"), "location", 0).keyframe_points], [0, 7])
            snapshot, _ = self.snapshot(f"r{round(rate)}")
            self.assertAlmostEqual(snapshot["animation"]["frameRate"], rate, delta=rate * 1e-6)

    def test_deleting_an_object_takes_its_slots_out_of_every_clip(self):
        prop = self.prop("Prop")
        other = self.prop("Other")
        face = self.face_mesh("Face")
        self.clip("Walk", [(prop, "location", 0, [(0, 0.0), (10, 1.0)]), (other, "location", 0, [(0, 0.0), (10, 1.0)])])
        self.clip("Run", [(prop, "scale", 1, [(0, 1.0), (10, 2.0)])])
        self.clip("Smile", [(face.data.shape_keys, 'key_blocks["Smile"].value', 0, [(0, 0.0), (10, 1.0)])])
        self.begin()
        _snapshot, before = self.entry()
        ids = self.ids()
        self.apply({"op": "delete_object", "object": ids["Prop"]}, {"op": "delete_object", "object": ids["Face"]})
        self.assertEqual(sorted(self.bags(self.action("Walk"))), ["OBOther"])
        self.assertEqual(self.bags(self.action("Run")), {})
        self.assertEqual(self.bags(self.action("Smile")), {})
        _snapshot, after = self.entry("r2")
        self.assertEqual((before["Walk"]["channels"], after["Walk"]["channels"]), (2, 1))
        self.assertEqual((before["Walk"]["keys"], after["Walk"]["keys"]), (4, 2))
        self.assertEqual((after["Run"]["channels"], after["Smile"]["keys"]), (0, 0))
        self.assert_in_layout()

    def test_joining_keyed_objects_leaves_the_one_joined_into_its_curves(self):
        prop = self.prop("Prop")
        other = self.prop("Other", (1, 0, 0))
        self.clip("Walk", [(prop, "location", 0, [(0, 0.0), (10, 1.0)]), (other, "location", 2, [(0, 0.0), (5, 3.0)])])
        self.begin()
        held = self.bags(self.action("Walk"))["OBProp"]
        ids = self.ids()
        self.apply({"op": "join", "object": ids["Prop"], "objects": [ids["Other"]]})
        self.assertEqual(self.bags(self.action("Walk")), {"OBProp": held})
        self.assert_in_layout()

    def test_a_clip_edit_reads_only_the_clip_it_names_again(self):
        prop = self.prop("Prop")
        self.clip("Walk", [(prop, "location", 0, [(0, 0.0), (10, 1.0)])])
        self.clip("Run", [(prop, "location", 1, [(0, 0.0), (10, 1.0)])])
        self.begin()
        _snapshot, before = self.entry()
        walk, run = self.clip_id("Walk"), self.clip_id("Run")
        self.assertEqual(sorted(self.worker.snapshots.clips), sorted([walk, run]))
        self.apply(self.curves(walk, [keyed({"object": self.ids()["Prop"]}, 0, 0, [(0, 4.0)])]))
        self.assertEqual(sorted(self.worker.snapshots.clips), [run])
        with mock.patch.object(clips, "read_clip", wraps=clips.read_clip) as read:
            _snapshot, after = self.entry("r2")
        self.assertEqual([call.args[0].name for call in read.call_args_list], ["Walk"])
        self.assertEqual(after["Run"], before["Run"])
        self.assertNotEqual(after["Walk"]["data"], before["Walk"]["data"])
        # A frame rate changes no clip's file.
        self.apply({"op": "set_frame_rate", "rate": 30})
        self.assertEqual(sorted(self.worker.snapshots.clips), sorted([walk, run]))

    def test_a_rebuild_as_quads_gives_its_new_object_no_tracks(self):
        import bmesh

        from addon import edits

        mesh = bpy.data.meshes.new("Body")
        bm = bmesh.new()
        bmesh.ops.create_icosphere(bm, subdivisions=3, radius=1)
        bm.to_mesh(mesh)
        bm.free()
        body = self.link(bpy.data.objects.new("Body", mesh))
        self.clip("Spin", [(body, "rotation_euler", 2, [(0, 0.0), (10, 3.0)])])
        self.begin()
        op = {"op": "rebuild_quads", "object": self.ids()["Body"], "mode": "faces", "faces": 160, "tolerance": 0.01, "sharp": True, "symmetric": False}
        _changed, _meshes, reports = edits.apply([op])
        made = next(obj for obj in bpy.context.scene.objects if obj.name != "Body")
        self.assertEqual(report_id := reports[0]["created"][0]["id"], made["nodelizer_id"])
        self.assertTrue(report_id)
        self.assertEqual(self.tracks(made), [])
        self.assertEqual(self.tracks(body), [("Spin", True, [("Spin", "OBBody")])])


class _TieCase(_EditCase):
    """Objects that share their keys: an object and the pieces separated from it."""

    SEED = "0123456789ab"

    def sword(self, islands=2):
        sword = self.face_mesh("Sword", islands)
        self.clip(
            "Walk",
            [(sword, "location", i, [(0, 0.0), (5, 1.0 + i), (10, 0.0)]) for i in range(3)]
            + [(sword.data.shape_keys, 'key_blocks["Smile"].value', 0, [(0, 0.0), (10, 1.0)])],
        )
        self.begin()
        return sword

    def separate(self, name="Sword"):
        self.apply({"op": "separate", "object": self.ids()[name], "mode": "loose", "seed": self.SEED})

    def separate_face(self, name, face):
        data = meshfile.pack([("indices", "u32", raw("I", [face]))], {"kind": "components", "component": "faces", "counts": {"items": 1}})
        digest = meshfile.digest(data)
        folder = os.path.join(self.folder, "ops")
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, f"{digest}.bin")
        with open(path, "wb") as handle:
            handle.write(data)
        op = {"op": "separate", "object": self.ids()[name], "mode": "selection", "seed": "ba9876543210",
              "component": "faces", "count": 1, "data": digest, "file": path}
        self.apply(op)

    def objects(self):
        return {obj.name: obj for obj in bpy.context.scene.objects}

    def ties(self, entry):
        """A clip file's ties as names: each group as `(object name, kind)` pairs."""
        header, _values, _raw, _types = self.clip_file(entry)
        names = {value: name for name, value in self.ids().items()}

        def label(target):
            return (names[target["object"]], target.get("bone") or target.get("shape"))

        return header, [sorted(label(header["targets"][place]) for place in group) for group in header.get("ties", [])]

    def location(self, owner, action, index=0):
        return [tuple(k.co) for k in self.curve(owner, action, "location", index).keyframe_points]


class TieTests(_TieCase):
    def test_a_separation_ties_the_piece_to_its_original_and_another_makes_groups_of_three(self):
        sword = self.sword(islands=3)
        self.separate_face("Sword", 2)
        objects = self.objects()
        piece = objects["Sword.001"]
        walk = self.action("Walk")
        for original, made in ((sword, piece), (sword.data.shape_keys, piece.data.shape_keys)):
            self.assertEqual(self.slot_of(made, walk).handle, self.slot_of(original, walk).handle)
        _snapshot, found = self.entry()
        header, ties = self.ties(found["Walk"])
        self.assertEqual(len(header["targets"]), 4)
        self.assertEqual(ties, [[("Sword", None), ("Sword.001", None)], [("Sword", "Smile"), ("Sword.001", "Smile")]])
        self.assertEqual((found["Walk"]["channels"], found["Walk"]["keys"]), (8, 22))
        self.separate()
        _snapshot, found = self.entry("r2")
        header, ties = self.ties(found["Walk"])
        self.assertEqual(len(header["targets"]), 6)
        self.assertEqual(
            ties,
            [
                [("Sword", None), ("Sword.001", None), ("Sword.002", None)],
                [("Sword", "Smile"), ("Sword.001", "Smile"), ("Sword.002", "Smile")],
            ],
        )

    def test_a_key_written_through_either_tied_object_changes_both(self):
        sword = self.sword()
        self.separate()
        piece = self.objects()["Sword.001"]
        walk = self.action("Walk")
        ids, clip = self.ids(), self.clip_id("Walk")
        self.apply(self.curves(clip, [keyed({"object": ids["Sword.001"]}, 0, 0, [(1, 9.0), (3, 8.0)])]))
        self.assertEqual(self.location(sword, walk), [(1, 9), (3, 8)])
        self.assertEqual(self.key_bytes(self.curve(sword, walk, "location", 0)), self.key_bytes(self.curve(piece, walk, "location", 0)))
        self.apply(self.curves(clip, [keyed({"object": ids["Sword"]}, 0, 1, [(2, 4.0)])]))
        self.assertEqual(self.location(piece, walk, 1), [(2, 4)])
        _snapshot, found = self.entry()
        header, _values, raw_arrays, _types = self.clip_file(found["Walk"])
        self.assertEqual(len(header["ties"]), 2)
        # One curve named through both of its owners is refused.
        both = [keyed({"object": ids["Sword"]}, 0, 2, [(0, 1.0)]), keyed({"object": ids["Sword.001"]}, 0, 2, [(0, 2.0)])]
        self.refused(self.curves(clip, both))
        self.refused(
            {
                "op": "remove_curves",
                "clip": clip,
                "channels": [{"object": ids[name], "path": "location", "index": 0} for name in ("Sword", "Sword.001")],
            }
        )

    def test_removing_every_channel_keeps_the_tie_and_the_next_key_reaches_both(self):
        sword = self.sword()
        self.separate()
        piece = self.objects()["Sword.001"]
        walk = self.action("Walk")
        ids, clip = self.ids(), self.clip_id("Walk")
        handle = self.slot_of(sword, walk).handle
        self.apply(
            {"op": "remove_curves", "clip": clip, "channels": [{"object": ids["Sword"], "path": "location", "index": i} for i in range(3)]}
        )
        self.assertEqual(self.bags(walk)["OBSword"], {})
        self.assertEqual((self.slot_of(sword, walk).handle, self.slot_of(piece, walk).handle), (handle, handle))
        _snapshot, found = self.entry()
        header, ties = self.ties(found["Walk"])
        self.assertEqual(ties, [[("Sword", None), ("Sword.001", None)], [("Sword", "Smile"), ("Sword.001", "Smile")]])
        _header, values, _raw, _types = self.clip_file(found["Walk"])
        self.assertEqual([header["targets"][t].get("shape") for t in values["channelTarget"]], ["Smile", "Smile"])
        self.assert_in_layout()
        self.apply(self.curves(clip, [keyed({"object": ids["Sword.001"]}, 0, 0, [(4, 2.0)])]))
        self.assertEqual(self.location(sword, walk), [(4, 2)])
        self.assertEqual(self.location(piece, walk), [(4, 2)])

    def test_deleting_either_tied_object_leaves_the_other_its_keys(self):
        for gone, kept in (("Sword.001", "Sword"), ("Sword", "Sword.001")):
            with self.subTest(gone=gone):
                self.worker.reset()
                for action in list(bpy.data.actions):
                    bpy.data.actions.remove(action)
                self.sword()
                self.separate()
                walk = self.action("Walk")
                held = self.bags(walk)
                self.apply({"op": "delete_object", "object": self.ids()[gone]})
                self.assertEqual(self.bags(walk), held)
                self.assertEqual(self.tracks(self.objects()[kept])[0][0], "Walk")
                _snapshot, found = self.entry(f"r{len(gone)}")
                header, ties = self.ties(found["Walk"])
                self.assertEqual(ties, [])
                self.assertEqual((found["Walk"]["channels"], found["Walk"]["keys"]), (4, 11))

    def test_joining_a_piece_back_into_its_original_or_the_other_way_leaves_the_keys(self):
        for into, joined in (("Sword", "Sword.001"), ("Sword.001", "Sword")):
            with self.subTest(into=into):
                self.worker.reset()
                self.sword()
                self.separate()
                walk = self.action("Walk")
                held = self.bags(walk)
                ids = self.ids()
                self.apply({"op": "join", "object": ids[into], "objects": [ids[joined]]})
                self.assertEqual(self.bags(walk), held)
                _snapshot, found = self.entry(f"r{len(into)}")
                _header, ties = self.ties(found["Walk"])
                self.assertEqual(ties, [])
                self.assertEqual(found["Walk"]["channels"], 4)
                self.assert_in_layout()

    def test_a_remesh_of_one_tied_object_leaves_the_shape_key_curves_to_the_other(self):
        import bmesh

        mesh = bpy.data.meshes.new("Sword")
        bm = bmesh.new()
        bmesh.ops.create_cube(bm, size=1.0)
        bmesh.ops.create_cube(bm, size=1.0, matrix=Matrix.Translation((3, 0, 0)))
        bm.to_mesh(mesh)
        bm.free()
        sword = self.link(bpy.data.objects.new("Sword", mesh))
        sword.shape_key_add(name="Basis")
        sword.shape_key_add(name="Smile")
        self.clip(
            "Walk",
            [(sword, "location", 0, [(0, 0.0), (10, 1.0)]), (sword.data.shape_keys, 'key_blocks["Smile"].value', 0, [(0, 0.0), (10, 1.0)])],
        )
        self.begin()
        self.separate()
        walk = self.action("Walk")
        held = self.bags(walk)
        self.apply({"op": "remesh", "object": self.ids()["Sword.001"], "voxel_size": 0.1})
        self.assertIsNone(self.objects()["Sword.001"].data.shape_keys)
        self.assertEqual(self.bags(walk), held)
        _snapshot, found = self.entry()
        self.assertEqual(self.ties(found["Walk"])[1], [[("Sword", None), ("Sword.001", None)]])
        # With no other owner, the shape keys' slot goes with them.
        self.apply({"op": "remesh", "object": self.ids()["Sword"], "voxel_size": 0.1})
        self.assertEqual(sorted(self.bags(walk)), ["OBSword"])
        self.assert_in_layout()

    def test_a_copy_of_a_tied_clip_is_tied_the_same_and_edited_apart_from_it(self):
        sword = self.sword()
        self.separate()
        piece = self.objects()["Sword.001"]
        ids, clip, copy = self.ids(), self.clip_id("Walk"), "0123456789ab"
        self.apply({"op": "add_clip", "clip": copy, "name": "Walk 2", "range": [0, 10], "copy": clip})
        made, walk = self.action("Walk 2"), self.action("Walk")
        self.assertEqual(self.slot_of(piece, made).handle, self.slot_of(sword, made).handle)
        _snapshot, found = self.entry()
        self.assertEqual(self.ties(found["Walk 2"])[1], self.ties(found["Walk"])[1])
        held = self.bags(walk)
        self.apply(self.curves(copy, [keyed({"object": ids["Sword.001"]}, 0, 0, [(1, 6.0)])]))
        self.assertEqual(self.bags(walk), held)
        self.assertEqual(self.location(sword, made), [(1, 6)])

    def test_both_exporters_move_both_tied_objects(self):
        self.sword()
        self.separate()
        animations = self.glb(self.export("glb"))
        self.assertEqual(sorted(animations["Walk"]["nodes"]), ["Sword", "Sword.001"])
        self.assertEqual(animations["Walk"]["nodes"]["Sword.001"], {"translation", "weights"})
        takes, _rate = self.fbx_takes(self.export("fbx"))
        self.assertEqual(sorted(owner for owner in takes["Walk"] if owner.startswith("Sword")), ["Sword", "Sword.001"])

    def test_apply_scale_on_one_of_two_rigs_sharing_a_slot_gives_it_its_own(self):
        rig = self.rig()
        self.clip("Run", [(rig, 'pose.bones["Hips"].location', i, [(0, 0.0), (10, 1.0 + i)]) for i in range(3)])
        clips.normalize()
        other = self.link(rig.copy())
        other.data = rig.data.copy()
        other.name = "Rig.001"
        self.begin()
        run = self.action("Run")
        held = self.bags(run)["OBRig"]
        rig.scale = (2, 2, 2)
        self.apply({"op": "apply_transform", "object": self.ids()["Rig"], "rotation": False})
        self.assertEqual([action.name for action in bpy.data.actions], ["Run"])
        self.assertEqual(run[clips.ID_PROP], self.clip_id("Run"))
        self.assertNotEqual(self.slot_of(rig, run).handle, self.slot_of(other, run).handle)
        self.assertEqual(self.bags(run)["OBRig"], held)
        path = 'pose.bones["Hips"].location'
        self.assertEqual([tuple(k.co) for k in self.curve(rig, run, path, 2).keyframe_points], [(0, 0), (10, 6)])
        self.assertEqual([tuple(k.co) for k in self.curve(other, run, path, 2).keyframe_points], [(0, 0), (10, 3)])
        _snapshot, found = self.entry()
        self.assertEqual(self.ties(found["Run"])[1], [])
        self.assert_in_layout()

    def test_apply_scale_keeps_curve_modifiers_on_the_rigs_own_slot(self):
        rig = self.rig()
        self.clip("Run", [(rig, 'pose.bones["Hips"].location', 2, [(0, 0.0), (5, 1.0), (10, 3.0)])])
        clips.normalize()
        run = self.action("Run")
        path = 'pose.bones["Hips"].location'
        shared = self.curve(rig, run, path, 2)
        shared.modifiers.new("CYCLES")
        stepped = shared.modifiers.new("STEPPED")
        stepped.frame_step, stepped.frame_offset = 2.5, 0.5
        other = self.link(rig.copy())
        other.data = rig.data.copy()
        other.name = "Rig.001"
        self.begin()
        rig.scale = (2, 2, 2)
        self.apply({"op": "apply_transform", "object": self.ids()["Rig"], "rotation": False})
        mine, theirs = self.curve(rig, run, path, 2), self.curve(other, run, path, 2)
        self.assertNotEqual(self.slot_of(rig, run).handle, self.slot_of(other, run).handle)
        self.assertEqual(modifier_settings(mine), modifier_settings(theirs))
        for frame in [f * 0.5 for f in range(-10, 80)]:
            self.assertAlmostEqual(mine.evaluate(frame), 2 * theirs.evaluate(frame), places=5, msg=frame)


def modifier_settings(curve):
    """Each modifier of a curve with every setting it has, to compare two curves'."""
    found = []
    for modifier in curve.modifiers:
        settings = {}
        for prop in modifier.bl_rna.properties:
            if prop.identifier in ("rna_type", "is_valid", "active", "show_expanded"):
                continue
            value = getattr(modifier, prop.identifier)
            if prop.type == "COLLECTION":
                value = [tuple(getattr(item, p.identifier) for p in item.bl_rna.properties if p.identifier != "rna_type") for item in value]
            elif hasattr(value, "__len__") and not isinstance(value, str):
                value = tuple(value)
            settings[prop.identifier] = value
        found.append(settings)
    return found


class UntieTests(_TieCase):
    def three(self):
        """Sword with two pieces on its slots in Walk, and Run, a copy of Walk, tying all three."""
        sword = self.sword(islands=3)
        self.separate()
        objects = self.objects()
        self.apply({"op": "add_clip", "clip": "0123456789ab", "name": "Run", "range": [0, 10], "copy": self.clip_id("Walk")})
        return sword, objects["Sword.001"], objects["Sword.002"]

    def untie(self, clip, name):
        return {"op": "untie_curves", "clip": self.clip_id(clip), "object": self.ids()[name]}

    def test_untying_one_of_three_gives_it_its_own_copy_of_the_keys(self):
        sword, piece, third = self.three()
        walk, run = self.action("Walk"), self.action("Run")
        keys = {obj.name: obj.data.shape_keys for obj in (sword, piece, third)}
        before = self.bags(walk)
        self.apply(self.untie("Walk", "Sword.001"))
        self.assertNotEqual(self.slot_of(piece, walk).handle, self.slot_of(sword, walk).handle)
        self.assertNotEqual(self.slot_of(keys["Sword.001"], walk).handle, self.slot_of(keys["Sword"], walk).handle)
        self.assertEqual(self.slot_of(third, walk).handle, self.slot_of(sword, walk).handle)
        after = self.bags(walk)
        for name in ("OBSword", "KEKey"):
            self.assertEqual(after[name], before[name])
        own = [ident for ident in after if ident not in before]
        self.assertCountEqual([after[ident] for ident in own], [before["OBSword"], before["KEKey"]])
        for owner in (piece, third, keys["Sword.001"]):
            self.assertEqual(self.slot_of(owner, run).handle, self.slot_of(sword if owner.id_type == "OBJECT" else keys["Sword"], run).handle)
        _snapshot, found = self.entry()
        self.assertEqual(
            self.ties(found["Walk"])[1],
            [[("Sword", None), ("Sword.002", None)], [("Sword", "Smile"), ("Sword.002", "Smile")]],
        )
        self.assertEqual(len(self.ties(found["Run"])[1][0]), 3)
        # A write to the untied piece leaves the others alone.
        held = self.bags(walk)
        self.apply(self.curves(self.clip_id("Walk"), [keyed({"object": self.ids()["Sword.001"]}, 0, 0, [(1, 7.0)])]))
        self.assertEqual(self.bags(walk)["OBSword"], held["OBSword"])
        self.assertEqual(self.location(piece, walk), [(1, 7)])
        self.assertEqual(clips.normalize(), [])
        self.assert_in_layout()
        slots = sorted(slot.identifier for slot in walk.slots)
        blend = os.path.join(self.root, "untied.blend")
        self.run_steps({"type": "save", "blend": blend})
        self.run_steps({"type": "load", "key": "s:20", "blend": blend})
        self.assertEqual(sorted(slot.identifier for slot in self.action("Walk").slots), slots)
        animations = self.glb(self.export("glb"))
        for name in ("Walk", "Run"):
            self.assertEqual(sorted(animations[name]["nodes"]), ["Sword", "Sword.001", "Sword.002"])
        takes, _rate = self.fbx_takes(self.export("fbx"))
        for name in ("Walk", "Run"):
            self.assertEqual(sorted(owner for owner in takes[name] if owner.startswith("Sword")), ["Sword", "Sword.001", "Sword.002"])

    def test_untying_keeps_curve_modifiers_so_both_move_the_same(self):
        sword = self.sword()
        self.separate()
        piece = self.objects()["Sword.001"]
        walk = self.action("Walk")
        shared = self.curve(sword, walk, "location", 0)
        shared.modifiers.new("CYCLES")
        noise = shared.modifiers.new("NOISE")
        noise.scale, noise.strength, noise.phase, noise.offset, noise.depth = 3.5, 0.75, 2.0, 1.25, 2
        noise.use_restricted_range, noise.frame_start, noise.frame_end = True, 2.0, 40.0
        frames = [f * 0.5 for f in range(-10, 80)]
        expected = [shared.evaluate(f) for f in frames]
        self.apply(self.untie("Walk", "Sword.001"))
        own = self.curve(piece, walk, "location", 0)
        self.assertNotEqual(self.slot_of(piece, walk).handle, self.slot_of(sword, walk).handle)
        self.assertEqual([own.evaluate(f) for f in frames], expected)
        self.assertEqual([self.curve(sword, walk, "location", 0).evaluate(f) for f in frames], expected)
        self.assertEqual(modifier_settings(own), modifier_settings(shared))

    def test_untying_one_of_a_pair_leaves_no_tie(self):
        sword = self.sword()
        self.separate()
        piece = self.objects()["Sword.001"]
        self.apply(self.untie("Walk", "Sword"))
        walk = self.action("Walk")
        self.assertNotEqual(self.slot_of(piece, walk).handle, self.slot_of(sword, walk).handle)
        _snapshot, found = self.entry()
        header, ties = self.ties(found["Walk"])
        self.assertEqual(ties, [])
        self.assertNotIn("ties", header)
        self.assertEqual(found["Walk"]["channels"], 8)
        self.assert_in_layout()

    def test_untying_on_an_emptied_shared_slot_leaves_neither_track_nor_slot(self):
        sword = self.sword()
        self.separate()
        piece = self.objects()["Sword.001"]
        ids, clip = self.ids(), self.clip_id("Walk")
        self.apply(
            {"op": "remove_curves", "clip": clip, "channels": [{"object": ids["Sword"], "path": "location", "index": i} for i in range(3)]}
        )
        walk = self.action("Walk")
        self.apply(self.untie("Walk", "Sword.001"))
        self.assertIsNone(self.slot_of(sword, walk))
        self.assertIsNone(self.slot_of(piece, walk))
        self.assertNotIn("OBSword", self.bags(walk))
        # The shape keys still had their curve, so they got slots of their own.
        self.assertNotEqual(self.slot_of(piece.data.shape_keys, walk).handle, self.slot_of(sword.data.shape_keys, walk).handle)
        self.assert_in_layout()

    def test_each_refusal_of_untying(self):
        self.sword()
        self.separate()
        lone = self.prop("Lone")
        self.clip("Lone", [(lone, "location", 0, [(0, 0.0), (1, 1.0)])])
        self.begin()
        ids, walk = self.ids(), self.clip_id("Walk")
        harmless = {"op": "set_clip", "clip": walk, "range": [0, 12]}
        self.refused(harmless, {"op": "untie_curves", "clip": "ffffffffffff", "object": ids["Sword"]})
        self.refused(harmless, {"op": "untie_curves", "clip": walk, "object": "eeeeeeeeeeee"})
        self.refused(harmless, {"op": "delete_object", "object": ids["Sword.001"]}, {"op": "untie_curves", "clip": walk, "object": ids["Sword"]})
        self.refused(harmless, {"op": "delete_object", "object": ids["Sword.001"]}, {"op": "untie_curves", "clip": walk, "object": ids["Sword.001"]})
        self.refused(harmless, {"op": "untie_curves", "clip": walk, "object": ids["Lone"]})
        self.refused(harmless, {"op": "untie_curves", "clip": self.clip_id("Lone"), "object": ids["Lone"]})
        self.refused(harmless, self.untie("Walk", "Sword"), self.untie("Walk", "Sword.001"))

    def test_untying_then_writing_both_objects_in_one_list(self):
        sword = self.sword()
        self.separate()
        piece = self.objects()["Sword.001"]
        ids, clip = self.ids(), self.clip_id("Walk")
        both = [keyed({"object": ids["Sword"]}, 0, 0, [(0, 1.0)]), keyed({"object": ids["Sword.001"]}, 0, 0, [(0, 2.0)])]
        self.apply(self.untie("Walk", "Sword.001"), self.curves(clip, both))
        walk = self.action("Walk")
        self.assertEqual(self.location(sword, walk), [(0, 1)])
        self.assertEqual(self.location(piece, walk), [(0, 2)])


BLENDER_CASES = (ImportTests, LoadTests, SnapshotTests, RateTests, ExportTests, ClipEditTests, TieTests, UntieTests)

if __name__ == "__main__":
    if WITH_BLENDER:
        cases = (CodeTests, ClipFileTests, TieFileTests, CurvesFileTests, NameTests, RangeAndRateTests, *BLENDER_CASES)
        suite = unittest.TestSuite(unittest.defaultTestLoader.loadTestsFromTestCase(case) for case in cases)
        if not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful():
            raise RuntimeError("Clip tests failed")
    else:
        unittest.main()
