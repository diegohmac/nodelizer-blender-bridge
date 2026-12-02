# SPDX-License-Identifier: GPL-3.0-or-later
"""The worker's requests and answers, checked without Blender.

The host writes one JSON request per line on the worker's stdin. The worker answers on stdout,
one JSON object per line after a marker, since Blender prints its own lines there too. Every
request is checked against a fixed list before anything runs; there is no request that runs code.
"""

from __future__ import annotations

import json
import math
import os
import re

PROTOCOL = 1
# Answers start a line with this, so Blender's own output on stdout is told apart.
MARK = "@nlz "
# A batch of edits can be long; models never travel this way, only file paths.
MAX_LINE_BYTES = 4 * 1024 * 1024
MAX_STEPS = 16
MAX_OPS = 10_000
MAX_REPLAY = 2_000
# Coordinates past this are a mistake, not a model.
MAX_COORDINATE = 1e7

_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_KEY = re.compile(r"^[A-Za-z0-9:_.-]{1,200}$")
_SNAPSHOT_NAME = re.compile(r"^r[0-9]{1,9}$")
_SHA = re.compile(r"^[a-f0-9]{64}$")
# The ids the host gives the objects it builds a scene of, as snapshots write them.
_OBJECT_ID = re.compile(r"^[a-f0-9]{12}$")
# Blender keeps an object's name to 63 bytes.
MAX_OBJECT_NAME = 63

STEPS = (
    "load",
    "import",
    "add",
    "assemble",
    "assemble_parts",
    "apply",
    "save",
    "snapshot",
    "export",
)
# The most objects an export names when it takes only some of the scene.
MAX_EXPORTED = 20_000
# Edits that change a mesh's vertices, edges and faces, not just where its vertices are.
TOPOLOGY = (
    "loop_cut",
    "subdivide",
    "knife",
    "merge",
    "merge_by_distance",
    "delete",
    "dissolve",
    "bridge",
    "bridge_faces",
    "extrude",
    "make_face",
    "fill",
)
# Edits that change which objects the scene has, or make an object's mesh anew: joining objects into
# one, separating part of a mesh into objects of its own, and Blender's voxel remesh.
OBJECTS = ("join", "separate", "remesh", "rebuild_quads", "delete_object")
# Edits of vertex groups: weights, new groups and locks.
WEIGHTS = ("set_weights", "add_vertex_group", "lock_vertex_groups")
# Edits that work a mesh's UV layout out in Blender: unwrapping and packing. Each writes the UVs it
# made to a file in the folder it names, so the host can keep them as a set_uvs and replay them
# exactly.
SOLVES = ("unwrap_uvs", "pack_uvs")
# Edits of UV layers: corners' UVs and pins, new layers, which layer is active or rendered, seams,
# and the layouts Blender works out.
UVS = ("set_uvs", "pin_uvs", "add_uv_layer", "set_uv_layer", "mark_seams", *SOLVES)
# Edits of animation clips. They name no components, and all but untie_curves name no object.
CLIPS = (
    "add_clip",
    "remove_clip",
    "rename_clip",
    "set_clip",
    "set_frame_rate",
    "set_curves",
    "remove_curves",
    "untie_curves",
)
OPS = (
    "set_transform",
    "apply_transform",
    "set_shading",
    "set_visible",
    "set_vertices",
    "hide_faces",
    *TOPOLOGY,
    *OBJECTS,
    *WEIGHTS,
    *UVS,
    *CLIPS,
)
# Edits that name no components, so they may follow a change of topology on the same mesh.
UNNUMBERED = (
    "set_transform",
    "apply_transform",
    "set_shading",
    "set_visible",
    "add_vertex_group",
    "lock_vertex_groups",
    "add_uv_layer",
    "set_uv_layer",
    "join",
    "remesh",
    "rebuild_quads",
    "delete_object",
    *CLIPS,
)
# The most objects one join takes in, and the most a separation makes.
MAX_JOINED = 1000
MAX_SEPARATED = 1000
SEPARATE_MODES = ("selection", "loose")
# A remesh's voxels along the mesh's longest side, at most: past this Blender runs out of memory.
MAX_REMESH_CELLS = 2000
# The most vertices one edit moves, and the most components one edit names in its file.
MAX_VERTICES = 16_000_000
# The most edges a loop cut's ring has, and the most points a knife cut has.
MAX_RING = 100_000
MAX_KNIFE_POINTS = 20_000
MAX_CUTS = 64
COMPONENTS = ("vertices", "edges", "faces")
# The most vertex groups one edit names; Blender's names are at most 63 bytes.
MAX_GROUPS = 1024
MAX_GROUP_NAME = 63
# Blender keeps a UV layer's name to 63 bytes too, and a mesh to 8 UV layers.
MAX_UV_NAME = 63
MAX_UV_LAYERS = 8
# Blender's ways to unwrap, to keep pinned islands while packing, to turn and to outline islands.
UNWRAP_METHODS = ("ANGLE_BASED", "CONFORMAL", "MINIMUM_STRETCH")
PIN_METHODS = ("LOCKED", "SCALE", "ROTATION", "ROTATION_SCALE")
ROTATE_METHODS = ("ANY", "CARDINAL", "AXIS_ALIGNED")
SHAPE_METHODS = ("CONCAVE", "CONVEX", "AABB")
# Room left between islands, as a share of the tile.
MAX_MARGIN = 0.5
# UDIM tiles: 10 across (U 0 to 9) and up to 100 up (V 0 to 99), 1001 the first.
MAX_TILE_U = 9
MAX_TILE_V = 99
# Which components each edit over a set takes; delete and dissolve take any of them.
_SET_OF = {
    "subdivide": ("edges",),
    "merge": ("vertices",),
    "merge_by_distance": ("vertices",),
    "bridge": ("edges",),
    "fill": ("edges",),
}
SOURCE_EXTENSIONS = (".glb", ".fbx", ".obj", ".stl", ".usdz")
# The names `import` and `add` give clips by the names they arrive with, like a catalog's.
MAX_CLIP_NAMES = 5000
MAX_CLIP_NAME_TEXT = 255
OUTPUT_FORMATS = ("glb", "fbx")
# Blender's own limit on frames.
MAX_FRAME = 1_048_574
# Blender keeps a clip's name, like any name, to 63 bytes.
MAX_NAME_BYTES = 63
# The characters JavaScript's trim() removes, so a name passes the host's own check.
TRIM = (
    "\t\n\v\f\r \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
    "\u2028\u2029\u202f\u205f\u3000\ufeff"
)
# The most channels one set_curves or remove_curves names, and the most keys one set_curves holds.
MAX_CURVE_CHANNELS = 10_000
MAX_CURVE_KEYS = 16_000_000
# The paths a clip edit may name, with how many numbers each has. Shape keys aren't edited here.
CURVE_PATHS = (
    ("location", 3),
    ("rotation_quaternion", 4),
    ("rotation_euler", 3),
    ("rotation_axis_angle", 4),
    ("scale", 3),
)
# A bone's name in a clip edit, as in a clip file.
MAX_BONE_NAME = 255
# The frame rates a scene may be given.
MIN_FRAME_RATE = 1
MAX_FRAME_RATE = 240


class RequestError(Exception):
    """A request the worker won't run. `code` is for the host, the message for its log."""

    def __init__(self, message: str, code: str = "bad_request", index: int | None = None):
        super().__init__(message)
        self.code = code
        self.index = index


def encode(message: dict) -> bytes:
    """One answer line. The leading newline ends whatever Blender left half-written."""
    return ("\n" + MARK + json.dumps(message, separators=(",", ":")) + "\n").encode("utf-8")


def _path(value, extensions: tuple[str, ...], what: str) -> str:
    """An absolute path inside a project's `blender` folder, with one of `extensions`."""
    if not isinstance(value, str) or not value or len(value) > 4096 or "\0" in value:
        raise RequestError(f"{what} isn't a path")
    if not os.path.isabs(value):
        raise RequestError(f"{what} must be absolute")
    normal = os.path.normpath(value)
    if normal != value:
        raise RequestError(f"{what} isn't a plain path")
    parts = re.split(r"[\\/]+", normal)
    if ".." in parts or "blender" not in parts[:-1]:
        raise RequestError(f"{what} must be in a project's blender folder")
    if extensions and not normal.lower().endswith(extensions):
        raise RequestError(f"{what} has the wrong extension")
    return normal


def _folder(value, what: str) -> str:
    return _path(value, (), what)


# A model to bring in, as the host places it: `input.<ext>`, or an OBJ unpacked with its .mtl and
# textures into `input/`, at most three folders down.
_PLACED = re.compile(
    r"^(input\.(glb|fbx|obj|stl|usdz)|input/([A-Za-z0-9 _.()-]{1,120}/){0,3}[A-Za-z0-9 _.()-]{1,120}\.obj)$",
    re.IGNORECASE,
)


def _source(value) -> tuple[str, str]:
    """A model to bring in, and the folder the host put it in, the only place its textures may
    come from."""
    source = _path(value, SOURCE_EXTENSIONS, "source")
    parts = re.split(r"[\\/]+", source)
    # The outermost match: an unpacked OBJ's own folders may be named `input` too.
    for depth in range(5, 0, -1):
        if len(parts) > depth + 1 and _PLACED.match("/".join(parts[-depth:])):
            root = source
            for _ in range(depth):
                root = os.path.dirname(root)
            if "blender" in re.split(r"[\\/]+", root)[:-1]:
                return source, root
    raise RequestError("source isn't a model the host placed")


def _vector(value, size: int, what: str) -> list[float]:
    if not isinstance(value, list) or len(value) != size:
        raise RequestError(f"{what} needs {size} numbers", "op_invalid")
    out = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            raise RequestError(f"{what} needs numbers", "op_invalid")
        number = float(item)
        if not math.isfinite(number) or abs(number) > MAX_COORDINATE:
            raise RequestError(f"{what} is out of range", "op_invalid")
        out.append(number)
    return out


def _whole(value, low: int, high: int, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise RequestError(f"bad {what}", "op_invalid")
    return value


def _fraction(value, what: str, low: float, high: float) -> float:
    """A number strictly between `low` and `high`."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RequestError(f"{what} needs a number", "op_invalid")
    number = float(value)
    if not math.isfinite(number) or not low < number < high:
        raise RequestError(f"{what} is out of range", "op_invalid")
    return number


def _object(op) -> str:
    if not isinstance(op.get("object"), str) or not _ID.match(op["object"]):
        raise RequestError("bad object id", "op_invalid")
    return op["object"]


def _fields(op, needed: set, optional: set = frozenset()):
    keys = set(op)
    if not needed <= keys or keys - needed - optional:
        fields = ", ".join(sorted(needed - {"op"}))
        raise RequestError(f"{op['op']} takes {fields}", "op_invalid")


def _component_file(op) -> dict:
    """The file an edit over a set of components names: how many, its hash and where it is."""
    count = op["count"]
    whole = isinstance(count, int) and not isinstance(count, bool)
    # Bridge faces that only weld or join carry no new face.
    least = 0 if op["op"] == "bridge_faces" else 1
    if not whole or not least <= count <= MAX_VERTICES:
        raise RequestError("bad component count", "op_invalid")
    if not isinstance(op["data"], str) or not _SHA.match(op["data"]):
        raise RequestError("bad component file hash", "op_invalid")
    try:
        file = _path(op["file"], (".bin",), "file")
    except RequestError as error:
        raise RequestError(str(error), "op_invalid") from error
    return {"count": count, "data": op["data"], "file": file}


def _knife_point(point) -> dict:
    if not isinstance(point, dict):
        raise RequestError("a knife point isn't an object", "op_invalid")
    keys = set(point)
    if keys == {"vertex"}:
        return {"vertex": _whole(point["vertex"], 0, MAX_VERTICES, "knife vertex")}
    if keys == {"edge", "factor"}:
        return {
            "edge": _whole(point["edge"], 0, MAX_VERTICES, "knife edge"),
            "factor": _fraction(point["factor"], "knife factor", 0.0, 1.0),
        }
    if keys == {"face", "at"}:
        return {
            "face": _whole(point["face"], 0, MAX_VERTICES, "knife face"),
            "at": _vector(point["at"], 3, "knife point"),
        }
    raise RequestError("a knife point is a vertex, an edge and factor, or a face and place", "op_invalid")


def _group_name(value) -> str:
    if (
        not isinstance(value, str)
        or not value
        or "\0" in value
        or len(value.encode("utf-8")) > MAX_GROUP_NAME
    ):
        raise RequestError("a vertex group name is 1 to 63 bytes", "op_invalid")
    return value


def _group_names(value) -> list[str]:
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_GROUPS:
        raise RequestError(f"groups needs 1 to {MAX_GROUPS} names", "op_invalid")
    names = [_group_name(name) for name in value]
    if len(set(names)) != len(names):
        raise RequestError("groups names a group twice", "op_invalid")
    return names


def _check_weights(op) -> dict:
    kind = op["op"]
    out = {"op": kind, "object": _object(op)}
    if kind == "set_weights":
        _fields(op, {"op", "object", "groups", "count", "data", "file"})
        out["groups"] = _group_names(op["groups"])
        out.update(_component_file(op))
        return out
    if kind == "add_vertex_group":
        _fields(op, {"op", "object", "name"})
        out["name"] = _group_name(op["name"])
        return out
    _fields(op, {"op", "object", "groups", "locked"})
    out["groups"] = _group_names(op["groups"])
    if not isinstance(op["locked"], bool):
        raise RequestError("locked is true or false", "op_invalid")
    out["locked"] = op["locked"]
    return out


def _uv_name(value, what: str = "a UV layer name") -> str:
    if (
        not isinstance(value, str)
        or not value
        or "\0" in value
        or len(value.encode("utf-8")) > MAX_UV_NAME
    ):
        raise RequestError(f"{what} is 1 to 63 bytes", "op_invalid")
    return value


def _flag(op, name: str) -> bool:
    if not isinstance(op[name], bool):
        raise RequestError(f"{name} is true or false", "op_invalid")
    return op[name]


def _choice(op, name: str, choices: tuple[str, ...]) -> str:
    if op[name] not in choices:
        raise RequestError(f"{name} is one of {', '.join(choices)}", "op_invalid")
    return op[name]


def _check_solve(op) -> dict:
    """An unwrap or a pack: the layer, the faces it works on, its settings, and the folder its
    result goes to."""
    kind = op["op"]
    out = {"op": kind, "object": _object(op)}
    shared = {"op", "object", "layer", "margin", "count", "data", "file", "out"}
    if kind == "unwrap_uvs":
        _fields(op, shared | {"method", "fill_holes", "correct_aspect"}, {"keep_bounds"})
        out["method"] = _choice(op, "method", UNWRAP_METHODS)
        out["fill_holes"] = _flag(op, "fill_holes")
        out["correct_aspect"] = _flag(op, "correct_aspect")
        if "keep_bounds" in op:
            out["keep_bounds"] = _flag(op, "keep_bounds")
    else:
        extra = {"rotate", "rotate_method", "scale", "pin", "pin_method", "shape", "merge_overlap", "tile"}
        _fields(op, shared | extra)
        out["rotate"] = _flag(op, "rotate")
        out["rotate_method"] = _choice(op, "rotate_method", ROTATE_METHODS)
        out["scale"] = _flag(op, "scale")
        out["pin"] = _flag(op, "pin")
        out["pin_method"] = _choice(op, "pin_method", PIN_METHODS)
        out["shape"] = _choice(op, "shape", SHAPE_METHODS)
        out["merge_overlap"] = _flag(op, "merge_overlap")
        tile = op["tile"]
        if not isinstance(tile, list) or len(tile) != 2:
            raise RequestError("tile is [u, v]", "op_invalid")
        out["tile"] = [_whole(tile[0], 0, MAX_TILE_U, "tile u"), _whole(tile[1], 0, MAX_TILE_V, "tile v")]
    out["layer"] = _uv_name(op["layer"])
    margin = op["margin"]
    if isinstance(margin, bool) or not isinstance(margin, (int, float)):
        raise RequestError("margin needs a number", "op_invalid")
    if not math.isfinite(margin) or not 0 <= margin <= MAX_MARGIN:
        raise RequestError("margin is out of range", "op_invalid")
    out["margin"] = float(margin)
    out.update(_component_file(op))
    try:
        out["out"] = _folder(op["out"], "out")
    except RequestError as error:
        raise RequestError(str(error), "op_invalid") from error
    return out


def _check_uvs(op) -> dict:
    kind = op["op"]
    if kind in SOLVES:
        return _check_solve(op)
    out = {"op": kind, "object": _object(op)}
    if kind == "mark_seams":
        _fields(op, {"op", "object", "seam", "count", "data", "file"})
        out["seam"] = _flag(op, "seam")
        out.update(_component_file(op))
        return out
    if kind == "set_uvs":
        _fields(op, {"op", "object", "layer", "count", "data", "file"})
        out["layer"] = _uv_name(op["layer"])
        out.update(_component_file(op))
        return out
    if kind == "pin_uvs":
        _fields(op, {"op", "object", "layer", "pinned", "count", "data", "file"})
        out["layer"] = _uv_name(op["layer"])
        if not isinstance(op["pinned"], bool):
            raise RequestError("pinned is true or false", "op_invalid")
        out["pinned"] = op["pinned"]
        out.update(_component_file(op))
        return out
    if kind == "add_uv_layer":
        _fields(op, {"op", "object", "name"}, {"copy"})
        out["name"] = _uv_name(op["name"])
        if "copy" in op:
            out["copy"] = _uv_name(op["copy"], "the layer to copy")
        return out
    _fields(op, {"op", "object", "layer"}, {"active", "render"})
    out["layer"] = _uv_name(op["layer"])
    for flag in ("active", "render"):
        if flag in op:
            if op[flag] is not True:
                raise RequestError(f"{flag} is only ever true", "op_invalid")
            out[flag] = True
    if len(out) == 3:
        raise RequestError("set_uv_layer makes a layer active, rendered or both", "op_invalid")
    return out


def _check_topology(op) -> dict:
    kind = op["op"]
    out = {"op": kind, "object": _object(op)}
    if kind == "loop_cut":
        _fields(op, {"op", "object", "edges", "cuts", "factor"})
        edges = op["edges"]
        if not isinstance(edges, list) or not 1 <= len(edges) <= MAX_RING:
            raise RequestError("a loop cut needs its ring of edges", "op_invalid")
        out["edges"] = [_whole(edge, 0, MAX_VERTICES, "ring edge") for edge in edges]
        if len(set(out["edges"])) != len(out["edges"]):
            raise RequestError("a ring names an edge twice", "op_invalid")
        out["cuts"] = _whole(op["cuts"], 1, MAX_CUTS, "cut count")
        out["factor"] = _fraction(op["factor"], "factor", -1.0, 1.0)
        return out
    if kind == "knife":
        _fields(op, {"op", "object", "points", "faces"})
        points, faces = op["points"], op["faces"]
        if not isinstance(points, list) or not 2 <= len(points) <= MAX_KNIFE_POINTS:
            raise RequestError("a knife cut needs 2 or more points", "op_invalid")
        if not isinstance(faces, list) or len(faces) != len(points) - 1:
            raise RequestError("a knife cut names the face of each of its parts", "op_invalid")
        out["points"] = [_knife_point(point) for point in points]
        out["faces"] = [_whole(face, 0, MAX_VERTICES, "knife face") for face in faces]
        return out
    needed = {"op", "object", "count", "data", "file"}
    if kind in ("bridge_faces", "extrude"):
        _fields(op, needed)
        return {**out, **_component_file(op)}
    if kind in ("delete", "dissolve", "make_face"):
        needed.add("component")
        # A new edge or face is made of vertices or of edges.
        allowed = COMPONENTS[:2] if kind == "make_face" else COMPONENTS
        if op.get("component") not in allowed:
            raise RequestError("bad component", "op_invalid")
        out["component"] = op["component"]
    else:
        out["component"] = _SET_OF[kind][0]
    if kind == "subdivide":
        needed.add("cuts")
    if kind == "merge":
        needed.add("at")
    if kind == "merge_by_distance":
        needed.add("distance")
    _fields(op, needed, {"vertex"} if kind == "merge" else set())
    out.update(_component_file(op))
    if kind == "subdivide":
        out["cuts"] = _whole(op["cuts"], 1, MAX_CUTS, "cut count")
    if kind == "merge":
        if op["at"] not in ("center", "collapse", "vertex"):
            raise RequestError("merge goes to the center, collapses or goes to a vertex", "op_invalid")
        out["at"] = op["at"]
        if (op["at"] == "vertex") != ("vertex" in op):
            raise RequestError("a merge at a vertex names the vertex, and only then", "op_invalid")
        if "vertex" in op:
            out["vertex"] = _whole(op["vertex"], 0, MAX_VERTICES, "vertex")
    if kind == "merge_by_distance":
        distance = op["distance"]
        if isinstance(distance, bool) or not isinstance(distance, (int, float)):
            raise RequestError("distance needs a number", "op_invalid")
        if not math.isfinite(distance) or not 0 <= distance <= MAX_COORDINATE:
            raise RequestError("distance is out of range", "op_invalid")
        out["distance"] = float(distance)
    return out


def _check_objects(op) -> dict:
    kind = op["op"]
    out = {"op": kind, "object": _object(op)}
    if kind == "join":
        _fields(op, {"op", "object", "objects"})
        objects = op["objects"]
        if not isinstance(objects, list) or not 1 <= len(objects) <= MAX_JOINED:
            raise RequestError("a join names the objects to take in", "op_invalid")
        for each in objects:
            if not isinstance(each, str) or not _ID.match(each):
                raise RequestError("bad object id", "op_invalid")
        if len(set(objects)) != len(objects) or out["object"] in objects:
            raise RequestError("a join names each object once", "op_invalid")
        out["objects"] = list(objects)
        return out
    if kind == "delete_object":
        _fields(op, {"op", "object"})
        return out
    if kind == "remesh":
        _fields(op, {"op", "object", "voxel_size"})
        size = op["voxel_size"]
        if isinstance(size, bool) or not isinstance(size, (int, float)):
            raise RequestError("voxel_size needs a number", "op_invalid")
        if not math.isfinite(size) or not 0 < size <= MAX_COORDINATE:
            raise RequestError("voxel_size is out of range", "op_invalid")
        out["voxel_size"] = float(size)
        return out
    if kind == "rebuild_quads":
        mode = op.get("mode")
        if mode not in ("shape", "faces"):
            raise RequestError("a rebuild needs shape or faces mode", "op_invalid")
        needed = {"op", "object", "mode", "tolerance", "sharp", "symmetric"}
        _fields(op, needed | ({"faces"} if mode == "faces" else set()))
        tolerance = op["tolerance"]
        if type(tolerance) not in (float, int) or tolerance not in (0.005, 0.01, 0.02, 0.05):
            raise RequestError("bad shape tolerance", "op_invalid")
        out.update(mode=mode, tolerance=tolerance)
        for key in ("sharp", "symmetric"):
            if not isinstance(op[key], bool):
                raise RequestError(f"{key} needs a boolean", "op_invalid")
            out[key] = op[key]
        if mode == "faces":
            out["faces"] = _whole(op["faces"], 1, 2**53 - 1, "faces")
        return out
    if op.get("mode") not in SEPARATE_MODES:
        raise RequestError("a separation is of a selection or of loose pieces", "op_invalid")
    out["mode"] = op["mode"]
    # The new objects' ids are made from this one, so a replay makes the same.
    if not isinstance(op.get("seed"), str) or not _OBJECT_ID.match(op["seed"]):
        raise RequestError("bad seed", "op_invalid")
    out["seed"] = op["seed"]
    if out["mode"] == "loose":
        _fields(op, {"op", "object", "mode", "seed"})
        return out
    _fields(op, {"op", "object", "mode", "seed", "component", "count", "data", "file"})
    if op["component"] not in COMPONENTS:
        raise RequestError("bad component", "op_invalid")
    out["component"] = op["component"]
    out.update(_component_file(op))
    return out


def clip_name_problem(value) -> str | None:
    """Why `value` can't be a clip's name, or None: 1 to 63 bytes of UTF-8, no NUL, and nothing
    for trim() to remove at either end."""
    if not isinstance(value, str) or not value:
        return "a clip name is 1 to 63 bytes"
    if "\0" in value or len(value.encode("utf-8")) > MAX_NAME_BYTES:
        return "a clip name is 1 to 63 bytes"
    if value.strip(TRIM) != value:
        return "a clip name has no space at either end"
    return None


def _clip_id(value, what: str) -> str:
    if not isinstance(value, str) or not _OBJECT_ID.match(value):
        raise RequestError(f"{what} isn't a clip id", "op_invalid")
    return value


def _frame_range(value) -> list[float]:
    """A clip's range: two frames within Blender's limit, the start no later than the end."""
    if not isinstance(value, list) or len(value) != 2:
        raise RequestError("range is [start, end]", "op_invalid")
    frames = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            raise RequestError("range needs numbers", "op_invalid")
        number = float(item)
        if not math.isfinite(number) or abs(number) > MAX_FRAME:
            raise RequestError("range is out of range", "op_invalid")
        frames.append(number)
    if frames[0] > frames[1]:
        raise RequestError("range starts after it ends", "op_invalid")
    return frames


def _clip_name(value) -> str:
    problem = clip_name_problem(value)
    if problem:
        raise RequestError(problem, "op_invalid")
    return value


def _curve_channel(value) -> dict:
    """One channel a remove_curves names: an object, maybe a bone, a path and an index."""
    if not isinstance(value, dict):
        raise RequestError("a channel is an object", "op_invalid")
    keys = set(value)
    if not {"object", "path", "index"} <= keys or keys - {"object", "bone", "path", "index"}:
        raise RequestError("a channel takes object, bone, path and index", "op_invalid")
    out = {"object": _object_id_of(value["object"])}
    if "bone" in value:
        bone = value["bone"]
        if not isinstance(bone, str) or not 1 <= len(bone) <= MAX_BONE_NAME or "\0" in bone:
            raise RequestError("a bone name is 1 to 255 characters", "op_invalid")
        out["bone"] = bone
    widths = dict(CURVE_PATHS)
    if value["path"] not in widths:
        raise RequestError("a channel's path is one of " + ", ".join(widths), "op_invalid")
    out["path"] = value["path"]
    out["index"] = _whole(value["index"], 0, widths[value["path"]] - 1, "channel index")
    return out


def _object_id_of(value) -> str:
    if not isinstance(value, str) or not _OBJECT_ID.match(value):
        raise RequestError("bad object id", "op_invalid")
    return value


def _check_clips(op) -> dict:
    """An edit of a clip, with only the fields it may have. Only untie_curves names an object."""
    kind = op["op"]
    if kind == "set_frame_rate":
        _fields(op, {"op", "rate"})
        rate = op["rate"]
        if isinstance(rate, bool) or not isinstance(rate, (int, float)):
            raise RequestError("rate needs a number", "op_invalid")
        if not math.isfinite(rate) or not MIN_FRAME_RATE <= rate <= MAX_FRAME_RATE:
            raise RequestError("rate is 1 to 240 frames a second", "op_invalid")
        return {"op": kind, "rate": float(rate)}
    if kind == "add_clip":
        _fields(op, {"op", "clip", "name", "range"}, {"copy"})
    elif kind == "remove_clip":
        _fields(op, {"op", "clip"})
    elif kind == "rename_clip":
        _fields(op, {"op", "clip", "name"})
    elif kind == "set_clip":
        _fields(op, {"op", "clip", "range"})
    elif kind == "set_curves":
        _fields(op, {"op", "clip", "channels", "count", "data", "file"})
    elif kind == "remove_curves":
        _fields(op, {"op", "clip", "channels"})
    else:
        _fields(op, {"op", "clip", "object"})
    out = {"op": kind, "clip": _clip_id(op["clip"], "clip")}
    if "name" in op:
        out["name"] = _clip_name(op["name"])
    if "range" in op:
        out["range"] = _frame_range(op["range"])
    if "copy" in op:
        out["copy"] = _clip_id(op["copy"], "copy")
    if kind == "untie_curves":
        out["object"] = _object_id_of(op["object"])
    if kind == "set_curves":
        channels, count = op["channels"], op["count"]
        out["channels"] = _whole(channels, 1, MAX_CURVE_CHANNELS, "channel count")
        out["count"] = _whole(count, channels, MAX_CURVE_KEYS, "key count")
        if not isinstance(op["data"], str) or not _SHA.match(op["data"]):
            raise RequestError("bad curves file hash", "op_invalid")
        out["data"] = op["data"]
        try:
            out["file"] = _path(op["file"], (".bin",), "file")
        except RequestError as error:
            raise RequestError(str(error), "op_invalid") from error
    if kind == "remove_curves":
        channels = op["channels"]
        if not isinstance(channels, list) or not 1 <= len(channels) <= MAX_CURVE_CHANNELS:
            raise RequestError(f"channels lists 1 to {MAX_CURVE_CHANNELS} channels", "op_invalid")
        out["channels"] = [_curve_channel(each) for each in channels]
        named = {(c["object"], c.get("bone"), c["path"], c["index"]) for c in out["channels"]}
        if len(named) != len(channels):
            raise RequestError("channels names a channel twice", "op_invalid")
    return out


def _check_shading(op) -> dict:
    """Smooth by angle, the angle in degrees from 0 to 180, or flat, which takes no angle."""
    out = {"op": "set_shading", "object": _object(op)}
    if op.get("smooth") is False:
        _fields(op, {"op", "object", "smooth"})
        return {**out, "smooth": False}
    _fields(op, {"op", "object", "smooth", "angle"})
    out["smooth"] = _flag(op, "smooth")
    angle = op["angle"]
    if isinstance(angle, bool) or not isinstance(angle, (int, float)):
        raise RequestError("angle needs a number", "op_invalid")
    if not math.isfinite(angle) or not 0 <= angle <= 180:
        raise RequestError("angle is 0 to 180 degrees", "op_invalid")
    out["angle"] = float(angle)
    return out


def check_op(op, index: int) -> dict:
    """One edit, with only the fields it may have."""
    if not isinstance(op, dict) or op.get("op") not in OPS:
        raise RequestError("unknown operation", "op_invalid", index)
    try:
        # Clip edits first: seven of them have no object to read.
        if op["op"] in CLIPS:
            return _check_clips(op)
        if op["op"] in TOPOLOGY:
            return _check_topology(op)
        if op["op"] in OBJECTS:
            return _check_objects(op)
        if op["op"] in WEIGHTS:
            return _check_weights(op)
        if op["op"] in UVS:
            return _check_uvs(op)
        if op["op"] == "hide_faces":
            _fields(op, {"op", "object", "hidden", "count", "data", "file"})
            return {
                "op": "hide_faces",
                "object": _object(op),
                "hidden": _flag(op, "hidden"),
                **_component_file(op),
            }
        if op["op"] == "apply_transform":
            _fields(op, {"op", "object", "rotation"}, {"uneven"})
            out = {"op": "apply_transform", "object": _object(op), "rotation": _flag(op, "rotation")}
            if "uneven" in op:
                out["uneven"] = _flag(op, "uneven")
            return out
        if op["op"] == "set_shading":
            return _check_shading(op)
        if op["op"] == "set_visible":
            _fields(op, {"op", "object", "visible"})
            if not isinstance(op.get("object"), str) or not _ID.match(op["object"]):
                raise RequestError("bad object id", "op_invalid")
            if not isinstance(op.get("visible"), bool):
                raise RequestError("visible is true or false", "op_invalid")
            return {"op": "set_visible", "object": op["object"], "visible": op["visible"]}
        if op["op"] == "set_transform":
            allowed = {"op", "object", "location", "rotation", "scale"}
            if set(op) - allowed:
                raise RequestError("unknown field", "op_invalid")
            if not isinstance(op.get("object"), str) or not _ID.match(op["object"]):
                raise RequestError("bad object id", "op_invalid")
            out = {"op": "set_transform", "object": op["object"]}
            if "location" in op:
                out["location"] = _vector(op["location"], 3, "location")
            if "rotation" in op:
                rotation = _vector(op["rotation"], 4, "rotation")
                length = math.sqrt(sum(c * c for c in rotation))
                if length < 1e-6:
                    raise RequestError("rotation isn't a rotation", "op_invalid")
                out["rotation"] = [c / length for c in rotation]
            if "scale" in op:
                out["scale"] = _vector(op["scale"], 3, "scale")
            if len(out) == 2:
                raise RequestError("nothing to change", "op_invalid")
            return out
        if op["op"] == "set_vertices":
            if set(op) != {"op", "object", "count", "data", "file"}:
                raise RequestError("set_vertices takes object, count, data and file", "op_invalid")
            if not isinstance(op["object"], str) or not _ID.match(op["object"]):
                raise RequestError("bad object id", "op_invalid")
            count = op["count"]
            whole = isinstance(count, int) and not isinstance(count, bool)
            if not whole or not 1 <= count <= MAX_VERTICES:
                raise RequestError("bad vertex count", "op_invalid")
            if not isinstance(op["data"], str) or not _SHA.match(op["data"]):
                raise RequestError("bad vertex file hash", "op_invalid")
            try:
                file = _path(op["file"], (".bin",), "file")
            except RequestError as error:
                raise RequestError(str(error), "op_invalid") from error
            return {
                "op": "set_vertices",
                "object": op["object"],
                "count": count,
                "data": op["data"],
                "file": file,
            }
    except RequestError as error:
        error.index = index
        raise
    raise RequestError("unknown operation", "op_invalid", index)


def check_ops(ops) -> list[dict]:
    if not isinstance(ops, list) or len(ops) > MAX_OPS:
        raise RequestError("ops must be a list", "op_invalid")
    return [check_op(op, index) for index, op in enumerate(ops)]


def _key(value, what: str) -> str:
    if not isinstance(value, str) or not _KEY.match(value):
        raise RequestError(f"{what} isn't a key")
    return value


def _object_name(value) -> str:
    if (
        not isinstance(value, str)
        or not value
        or "\0" in value
        or len(value.encode("utf-8")) > MAX_OBJECT_NAME
    ):
        raise RequestError("an object name is 1 to 63 bytes")
    return value


def _object_id(value, what: str) -> str:
    if not isinstance(value, str) or not _OBJECT_ID.match(value):
        raise RequestError(f"{what} isn't an object id")
    return value


def _clip_names(step, out: dict) -> dict:
    """`clipNames`, when the step has it: at most 5,000 names, each key and value 1 to 255
    characters with no NUL."""
    if "clipNames" not in step:
        return out
    names = step["clipNames"]
    if not isinstance(names, dict) or len(names) > MAX_CLIP_NAMES:
        raise RequestError("clipNames is an object of at most 5,000 names")
    for key, value in names.items():
        for text in (key, value):
            if not isinstance(text, str) or not 1 <= len(text) <= MAX_CLIP_NAME_TEXT or "\0" in text:
                raise RequestError("a clip name is 1 to 255 characters")
    out["clipNames"] = dict(names)
    return out


def _parts(step, at_least: int) -> tuple[list[dict], list[dict]]:
    """The parts a scene is built from, each a model the host placed, and the copies of them.

    There is no cap on how many: the line's size is the only limit. Every id is new to the step,
    and a copy names a part of the same step, or for `assemble_parts`, any object."""
    parts, copies = step.get("parts"), step.get("copies", [])
    if not isinstance(parts, list) or not isinstance(copies, list):
        raise RequestError("parts and copies must be lists")
    if len(parts) + len(copies) < at_least:
        raise RequestError("nothing to bring in")
    seen = set()
    checked_parts = []
    for part in parts:
        if not isinstance(part, dict) or set(part) != {"id", "name", "source"}:
            raise RequestError("a part takes id, name and source")
        source, root = _source(part["source"])
        checked_parts.append(
            {
                "id": _object_id(part["id"], "a part's id"),
                "name": _object_name(part["name"]),
                "source": source,
                "root": root,
            }
        )
    checked_copies = []
    for copy in copies:
        if not isinstance(copy, dict) or set(copy) != {"id", "name", "of"}:
            raise RequestError("a copy takes id, name and of")
        checked_copies.append(
            {
                "id": _object_id(copy["id"], "a copy's id"),
                "name": _object_name(copy["name"]),
                "of": _object_id(copy["of"], "a copy's source"),
            }
        )
    for item in checked_parts + checked_copies:
        if item["id"] in seen:
            raise RequestError("an id is given twice")
        seen.add(item["id"])
    return checked_parts, checked_copies


def check_step(step) -> dict:
    """One step of a request, with its paths and edits checked."""
    if not isinstance(step, dict) or step.get("type") not in STEPS:
        raise RequestError("unknown step")
    kind = step["type"]
    if kind == "load":
        replay = step.get("replay", [])
        if not isinstance(replay, list) or len(replay) > MAX_REPLAY:
            raise RequestError("replay must be a list")
        blend = step.get("blend")
        return {
            "type": "load",
            "key": _key(step.get("key"), "key"),
            "blend": None if blend is None else _path(blend, (".blend",), "blend"),
            "replay": [check_ops(ops) for ops in replay],
        }
    if kind == "import":
        source, root = _source(step.get("source"))
        return _clip_names(
            step,
            {"type": "import", "key": _key(step.get("key"), "key"), "source": source, "root": root},
        )
    if kind == "add":
        source, root = _source(step.get("source"))
        return _clip_names(
            step,
            {
                "type": "add",
                "from": _key(step.get("from"), "from"),
                "to": _key(step.get("to"), "to"),
                "source": source,
                "root": root,
            },
        )
    if kind == "assemble":
        parts, copies = _parts(step, 0)
        named = {part["id"] for part in parts}
        if any(copy["of"] not in named for copy in copies):
            raise RequestError("a copy names a part that isn't brought in")
        return {
            "type": "assemble",
            "key": _key(step.get("key"), "key"),
            "parts": parts,
            "copies": copies,
        }
    if kind == "assemble_parts":
        parts, copies = _parts(step, 1)
        return {
            "type": "assemble_parts",
            "from": _key(step.get("from"), "from"),
            "to": _key(step.get("to"), "to"),
            "parts": parts,
            "copies": copies,
        }
    if kind == "apply":
        return {
            "type": "apply",
            "from": _key(step.get("from"), "from"),
            "to": _key(step.get("to"), "to"),
            "ops": check_ops(step.get("ops")),
        }
    if kind == "save":
        return {"type": "save", "blend": _path(step.get("blend"), (".blend",), "blend")}
    if kind == "snapshot":
        name = step.get("name")
        if not isinstance(name, str) or not _SNAPSHOT_NAME.match(name):
            raise RequestError("bad snapshot name")
        appearance = step.get("appearance")
        if appearance not in (None, "export") and not (
            isinstance(appearance, str) and _SHA.match(appearance)
        ):
            raise RequestError("bad appearance")
        return {
            "type": "snapshot",
            "folder": _folder(step.get("folder"), "folder"),
            "name": name,
            "appearance": appearance,
        }
    fmt = step.get("format")
    if fmt not in OUTPUT_FORMATS:
        raise RequestError("unknown format")
    out = {
        "type": "export",
        "path": _path(step.get("path"), (f".{fmt}",), "path"),
        "format": fmt,
    }
    if "objects" in step:
        objects = step["objects"]
        if not isinstance(objects, list) or not 1 <= len(objects) <= MAX_EXPORTED:
            raise RequestError("an export of some objects names them")
        for each in objects:
            if not isinstance(each, str) or not _ID.match(each):
                raise RequestError("bad object id")
        if len(set(objects)) != len(objects):
            raise RequestError("an export names each object once")
        out["objects"] = list(objects)
    return out


def decode(line: bytes) -> dict:
    """A request line, checked: `{"id", "type": "run", "steps": [...]}`, `ping` or `quit`."""
    if len(line) > MAX_LINE_BYTES:
        raise RequestError("line too long")
    try:
        data = json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as error:
        raise RequestError("not JSON") from error
    if not isinstance(data, dict):
        raise RequestError("not an object")
    request_id = data.get("id")
    if not isinstance(request_id, str) or not _ID.match(request_id):
        raise RequestError("bad id")
    kind = data.get("type")
    if kind in ("ping", "quit"):
        return {"id": request_id, "type": kind}
    if kind != "run":
        raise RequestError("unknown request")
    steps = data.get("steps")
    if not isinstance(steps, list) or not 1 <= len(steps) <= MAX_STEPS:
        raise RequestError("steps must be a list")
    return {"id": request_id, "type": "run", "steps": [check_step(step) for step in steps]}


def request_id(line: bytes) -> str | None:
    """The id of a request that didn't check out, so its answer still reaches the host."""
    try:
        value = json.loads(line.decode("utf-8")).get("id")
    except (UnicodeDecodeError, ValueError, AttributeError):
        return None
    return value if isinstance(value, str) and _ID.match(value) else None
