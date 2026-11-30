# SPDX-License-Identifier: GPL-3.0-or-later
"""`blender --command nodelizer_bake_maps <job folder>`: one model, saved again with other maps.

The host runs this in the background, with no window and nothing to connect to. The job folder
holds job.json, the model and the images to put on it. The model comes into an empty scene, each
of its materials gets the same changes to its maps, and it goes out in its own format as
`result.<glb|fbx>`, or for an OBJ as `result.zip` with its .mtl and textures. `result.json` then
says which maps the format couldn't hold and which settings it couldn't keep. Nothing is read or
written outside the job folder.

Per map the job says one of:

- keep: as the file has it.
- adjust: the file's own map, its factor multiplied by `strength`.
- replace: the image `image` instead, read from one color `channel` for roughness, metallic and
  occlusion. Where the material had no map, the map drives the value fully before `strength`
  multiplies it (roughness and metallic 1, emission white at 1); otherwise the material's own
  factor times `strength`.
- remove: no map, the factor as the file has it.

`repeat` repeats every texture of every material, untouched ones too.

Exit codes: 0 done, 2 bad job, 4 import failed, 6 export or baking failed.
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import sys
import zipfile
from dataclasses import dataclass, field

import bpy

from . import convert, export
from . import session as sessions

COMMAND = "nodelizer_bake_maps"
SCHEMA = 1
RESULT_SCHEMA = 1
_FOLDER = re.compile(r"^bake-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
# One file, or the .obj of a bundle in the `input` folder, as the host wrote them. Only formats
# with materials.
_INPUT = re.compile(
    r"^(input\.(glb|fbx|obj)|input/([A-Za-z0-9 _.()-]{1,120}/){0,3}[A-Za-z0-9 _.()-]{1,120}\.obj)$",
    re.I,
)
_IMAGE = re.compile(r"^[A-Za-z0-9_-]{1,64}\.(png|jpe?g)$", re.I)
_MAX_JSON = 16 * 1024
_MAX_IMAGES = 64
_SIZE = re.compile(r"^([1-9][0-9]{0,4})x([1-9][0-9]{0,4})$")
# The map each packed map shares a GLB image with.
_PARTNERS = {"roughness": ("metalness", "Metallic"), "metalness": ("roughness", "Roughness")}
MAX_STRENGTH = 10.0
MAX_REPEAT = 64.0

# In the host's order.
CHANNELS = ("color", "normal", "roughness", "metalness", "emissive", "occlusion", "height")
OPERATIONS = ("keep", "adjust", "replace", "remove")
# Maps read from one color channel of their image, and where the host's viewer reads them.
_PACKED = {"occlusion": "r", "roughness": "g", "metalness": "b"}
_OUTPUTS = {"r": "Red", "g": "Green", "b": "Blue"}
DISPLAYS = ("bump", "displacement")

# What Blender's own exporters write, found on Blender 5.2.3. A GLB has no height map. The FBX
# exporter writes no occlusion, bump or displacement texture; the OBJ exporter none either.
_HOLDS = {
    "glb": {"color", "normal", "roughness", "metalness", "emissive", "occlusion"},
    "fbx": {"color", "normal", "roughness", "metalness", "emissive"},
    "obj": {"color", "normal", "roughness", "metalness", "emissive"},
}
# FBX and OBJ read a map from a whole image linked straight to its input: nothing between, so
# one gray image per map.
_ONE_FILE_PER_MAP = ("fbx", "obj")
# The maps whose factor each format keeps beside the map. FBX has no factor on a roughness or
# metallic map, and Blender writes a normal map's strength as BumpFactor, which readers take for a
# bump map's. Blender's OBJ exporter writes no Kd, Ke, Pr or Pm beside a map, only a normal map's
# -bm, so the bridge adds those lines to the .mtl itself.
_FACTOR_WITH_MAP = {
    "glb": {"color", "normal", "roughness", "metalness", "emissive", "occlusion"},
    "fbx": {"color", "emissive"},
    "obj": {"color", "normal", "roughness", "metalness", "emissive"},
}
# Formats that keep no Repeat a reader agrees on: Blender writes an FBX texture's Scaling as
# 1 / Repeat, and other readers take Scaling as the repeat itself. The file's own scale stays.
_NO_REPEAT = ("fbx",)
_MTL_FIELDS = {"color": "Kd", "roughness": "Pr", "metalness": "Pm", "emissive": "Ke"}
# What the FBX importer and exporter name a roughness and a metallic image when they come from
# Tripo and similar tools. Viewers tell those maps apart by name, since FBX has no slots for them.
_FBX_NAMES = {"roughness": "Roughness", "metalness": "Metallic"}
# Formats whose colors readers take as sRGB, though Blender writes its own values as they are: a
# strength multiplies the color as light, so the value written is that light encoded again.
_SRGB_FACTORS = ("fbx", "obj")


def _linear(value: float) -> float:
    if value <= 0.04045:
        return value / 12.92
    return ((value + 0.055) / 1.055) ** 2.4


def _srgb(value: float) -> float:
    """sRGB's encoding, carried on past 1 for a glow brighter than white."""
    if value <= 0.0031308:
        return value * 12.92
    return 1.055 * value ** (1 / 2.4) - 0.055


class JobError(Exception):
    pass


@dataclass(frozen=True)
class Map:
    op: str = "keep"
    strength: float = 1.0
    image: str | None = None
    channel: str | None = None
    display: str | None = None
    # Images by the size of the map a material keeps packed with this one, in place of `image`:
    # a GLB's packed map at each material's own size. ((width, height), image), ...
    sizes: tuple = ()


@dataclass(frozen=True)
class Job:
    folder: str
    input: str
    format: str
    repeat: float
    maps: dict = field(default_factory=dict)
    # The look a mesh with no material gets, so the maps have somewhere to go:
    # {"color": (r, g, b), "roughness": n, "metalness": n}.
    plain: dict | None = None

    @property
    def input_path(self) -> str:
        return os.path.join(self.folder, *self.input.split("/"))

    @property
    def result_name(self) -> str:
        return "result.zip" if self.format == "obj" else f"result.{self.format}"

    @property
    def result_path(self) -> str:
        return os.path.join(self.folder, self.result_name)

    def map(self, channel: str) -> Map:
        return self.maps.get(channel, Map())


def _number(value, low: float, high: float, what: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise JobError(f"{what} isn't a number")
    if not low <= value <= high:
        raise JobError(f"{what} is out of range")
    return float(value)


def _map(channel: str, data, folder: str, fmt: str) -> Map:
    if not isinstance(data, dict):
        raise JobError(f"{channel} isn't an object")
    op = data.get("op")
    if op not in OPERATIONS:
        raise JobError(f"{channel}: unknown operation")
    allowed = {"op"}
    if op in ("adjust", "replace"):
        allowed |= {"strength"}
        if channel == "height":
            allowed |= {"display"}
    if op == "replace":
        allowed |= {"image"}
        if channel in _PACKED:
            allowed |= {"channel", "sizes"}
    if set(data) - allowed:
        raise JobError(f"{channel}: unknown fields")
    strength = _number(data.get("strength", 1), 0, MAX_STRENGTH, f"{channel} strength")
    display = data.get("display")
    if "display" in allowed and display not in DISPLAYS:
        raise JobError(f"{channel}: unknown display")
    image = None
    read = None
    sizes = ()

    def checked(name):
        if not isinstance(name, str) or not _IMAGE.match(name):
            raise JobError(f"{channel}: bad image name")
        path = os.path.join(folder, name)
        if os.path.islink(path) or not os.path.isfile(path) or not sessions.inside(path, folder):
            raise JobError(f"{channel}: the image is missing")
        return name

    if op == "replace":
        image = checked(data.get("image"))
        given = data.get("sizes", {})
        if not isinstance(given, dict) or len(given) > _MAX_IMAGES:
            raise JobError(f"{channel}: bad sizes")
        for size, name in given.items():
            match = _SIZE.match(size) if isinstance(size, str) else None
            if not match:
                raise JobError(f"{channel}: bad size")
            sizes += (((int(match[1]), int(match[2])), checked(name)),)
        if channel in _PACKED:
            read = data.get("channel")
            # FBX and OBJ hold one gray image per map; a GLB can read any channel of one.
            choices = ("gray",) if fmt in _ONE_FILE_PER_MAP else ("r", "g", "b", "gray")
            if read not in choices:
                raise JobError(f"{channel}: unknown channel")
    return Map(
        op=op, strength=strength, image=image, channel=read, display=display, sizes=sizes
    )


def _plain(data):
    if data is None:
        return None
    if not isinstance(data, dict) or set(data) != {"color", "roughness", "metalness"}:
        raise JobError("plain: unknown fields")
    color = data["color"]
    if not isinstance(color, list) or len(color) != 3:
        raise JobError("plain: bad color")
    return {
        "color": tuple(_number(value, 0, 1, "plain color") for value in color),
        "roughness": _number(data["roughness"], 0, 1, "plain roughness"),
        "metalness": _number(data["metalness"], 0, 1, "plain metalness"),
    }


def load(folder: str) -> Job:
    """The job in `folder`, once every part of it checks out."""
    if not os.path.isabs(folder):
        raise JobError("the job folder must be absolute")
    folder = os.path.realpath(folder)
    if not _FOLDER.match(os.path.basename(folder)) or not os.path.isdir(folder):
        raise JobError("not a job folder")
    path = os.path.join(folder, "job.json")
    if os.path.islink(path) or not os.path.isfile(path) or os.path.getsize(path) > _MAX_JSON:
        raise JobError("job.json is missing or too large")
    with open(path, encoding="utf-8") as handle:
        try:
            data = json.load(handle)
        except ValueError as error:
            raise JobError("job.json isn't JSON") from error
    if not isinstance(data, dict) or data.get("schema") != SCHEMA:
        raise JobError("unknown job schema")
    if set(data) - {"schema", "input", "repeat", "maps", "plain"}:
        raise JobError("unknown fields")
    source = data.get("input")
    if not isinstance(source, str) or not _INPUT.match(source) or ".." in source:
        raise JobError("bad input name")
    fmt = os.path.splitext(source)[1][1:].lower()
    repeat = _number(data.get("repeat", 1), 0, MAX_REPEAT, "repeat")
    if repeat == 0:
        raise JobError("repeat is out of range")
    maps = data.get("maps", {})
    if not isinstance(maps, dict) or set(maps) - set(CHANNELS):
        raise JobError("unknown maps")
    job = Job(
        folder=folder,
        input=source,
        format=fmt,
        repeat=repeat,
        maps={channel: _map(channel, value, folder, fmt) for channel, value in maps.items()},
        plain=_plain(data.get("plain")),
    )
    # A link pointing out of the folder isn't the host's file.
    if not sessions.inside(job.input_path, folder):
        raise JobError("the input leaves the job folder")
    return job


# Materials


def _give_materials(plain):
    """Gives each mesh with no material one, so the maps have somewhere to go, like an OBJ that
    came without an .mtl: a Principled BSDF in `plain`'s look, the one viewers drew it in."""
    meshes = [
        obj
        for obj in bpy.context.scene.objects
        if obj.type == "MESH" and not any(slot.material for slot in obj.material_slots)
    ]
    if not meshes:
        return
    material = bpy.data.materials.new("Material")
    if hasattr(material, "use_nodes") and not material.node_tree:
        material.use_nodes = True
    principled = _principled(material)
    if plain is not None and principled is not None:
        principled.inputs["Base Color"].default_value = (*plain["color"], 1.0)
        principled.inputs["Roughness"].default_value = plain["roughness"]
        principled.inputs["Metallic"].default_value = plain["metalness"]
    for obj in meshes:
        if obj.material_slots:
            for slot in obj.material_slots:
                slot.material = material
        else:
            obj.data.materials.append(material)


def _obj_normals(path: str) -> bool:
    """Whether an OBJ has normals of its own. Without, viewers smooth it, so it goes out without
    too, rather than with the flat ones Blender would make."""
    with open(path, encoding="utf-8", errors="replace") as handle:
        return any(line.startswith("vn ") for line in handle)


def _principled(material):
    """The material's Principled BSDF: the one its output draws, or else the first."""
    nodes = material.node_tree.nodes
    for node in nodes:
        if node.type == "OUTPUT_MATERIAL" and node.is_active_output:
            surface = node.inputs.get("Surface")
            if surface is not None and surface.is_linked:
                found = surface.links[0].from_node
                if found.type == "BSDF_PRINCIPLED":
                    return found
    return next((node for node in nodes if node.type == "BSDF_PRINCIPLED"), None)


def _settings(material, create: bool):
    """The `glTF Material Output` group node, whose Occlusion input is the glTF occlusion map."""
    for node in material.node_tree.nodes:
        if node.type == "GROUP" and node.node_tree is not None and node.inputs.get("Occlusion"):
            if node.node_tree.name in ("glTF Material Output", "glTF Settings"):
                return node
    if not create:
        return None
    group = bpy.data.node_groups.get("glTF Material Output")
    if group is None:
        group = bpy.data.node_groups.new("glTF Material Output", "ShaderNodeTree")
        group.interface.new_socket("Occlusion", in_out="INPUT", socket_type="NodeSocketFloat")
    node = material.node_tree.nodes.new("ShaderNodeGroup")
    node.node_tree = group
    return node


def _source(socket):
    """What feeds `socket`, past reroutes."""
    while socket is not None and socket.is_linked:
        link = socket.links[0]
        if link.from_node.type != "REROUTE":
            return link.from_node, link.from_socket
        socket = link.from_node.inputs[0]
    return None, None


def _constant_and_linked(node, sockets):
    """For a node combining a constant with what's linked: (the constant input, the linked one)."""
    first, second = sockets
    if first.is_linked and not second.is_linked:
        return second, first
    if second.is_linked and not first.is_linked:
        return first, second
    return None, None


@dataclass
class State:
    """One map of one material: its image node, the color channel read from it, and its factor."""

    image: object = None
    channel: str | None = None
    factor: object = 1.0
    # Every node between the image and the input, so a rewiring can take them away.
    chain: list = field(default_factory=list)
    # Nodes leading to nothing, like the Normal Map node the FBX importer adds for a bump factor
    # alone: no map, and nothing else driving the input either.
    empty: bool = False
    # A vertex color the map is multiplied by, as glTF's importer builds it: its output.
    vertex: object = None

    def driven(self, socket) -> bool:
        """Whether something other than a map drives the input, like vertex colors."""
        return socket.is_linked and self.image is None and not self.empty


def _walk(socket, kind: str, glb: bool) -> State:
    """Follows the nodes Blender's importers put between an image and a material input."""
    state = State()
    node, _ = _source(socket)
    while node is not None:
        if node.type == "TEX_IMAGE":
            state.image = node
            return state
        state.chain.append(node)
        if node.type == "MIX" and getattr(node, "data_type", "") == "RGBA":
            if node.blend_type == "MULTIPLY" and node.inputs[0].default_value == 1:
                constant, linked = _constant_and_linked(node, (node.inputs[6], node.inputs[7]))
                vertex = _vertex_side(node)
                if constant is None and vertex is not None and state.vertex is None:
                    # The map times a vertex color: the vertex color stays with whatever map.
                    state.vertex, linked = vertex
                    node, _ = _source(linked)
                    continue
                if constant is None:
                    return State(chain=state.chain)
                if glb:
                    state.factor = tuple(constant.default_value)
                node, _ = _source(linked)
                continue
            if node.blend_type == "MIX" and kind == "occlusion":
                # Occlusion strength: a mix from white towards the map.
                state.factor = float(node.inputs[0].default_value)
                node, _ = _source(node.inputs[7])
                continue
            return State(chain=state.chain)
        if node.type == "MATH" and node.operation == "MULTIPLY":
            constant, linked = _constant_and_linked(node, (node.inputs[0], node.inputs[1]))
            if constant is None:
                return State(chain=state.chain)
            if glb:
                state.factor = float(constant.default_value)
            node, _ = _source(linked)
            continue
        if node.type in ("SEPARATE_COLOR", "SEPRGB"):
            # The output linked onward names the channel.
            state.channel = _channel_of(node, socket, state.chain)
            node, _ = _source(node.inputs[0])
            continue
        if node.type == "NORMAL_MAP":
            state.factor = float(node.inputs["Strength"].default_value)
            node, _ = _source(node.inputs["Color"])
            continue
        return State(chain=state.chain)
    state.empty = bool(state.chain)
    return state


def _same_file(a, b) -> bool:
    """Whether two images are one, or one file loaded twice, as Blender's FBX importer does."""
    return a is not None and b is not None and (a == b or bool(a.filepath and a.filepath == b.filepath))


def _same_image(node, image) -> bool:
    """Whether an image node shows the image `image` shows: the same node, or, as importers make
    for a color image's alpha, another node with the same image or that image loaded again."""
    if node is None or image is None or node.type != "TEX_IMAGE":
        return False
    return node == image or _same_file(node.image, image.image)


def _alpha_from(principled, image):
    """Where a base color image cuts the material out: the inputs from the material's Alpha back to
    the one the image's alpha feeds, through whatever math importers put between, like glTF's
    factor, its mask (`1 - (alpha < cutoff)`, or a round) and a vertex color's alpha. None when the
    material's Alpha doesn't come from that image."""
    if image is None:
        return None

    def walk(socket, path, depth):
        node, output = _source(socket)
        if node is None or depth > 8:
            return None
        if _same_image(node, image):
            return [*path, socket] if output.name == "Alpha" else None
        if node.type not in ("MATH", "MIX"):
            return None
        for given in node.inputs:
            if given.is_linked:
                found = walk(given, [*path, socket], depth + 1)
                if found:
                    return found
        return None

    return walk(principled.inputs["Alpha"], [], 0)


def _alpha_without_map(chain):
    """What the Alpha chain gives with the image's alpha taken as 1: the factor it multiplies by,
    and, for a mask, 1 or 0 against its cutoff, as Blender's glTF importer sets a masked material
    with no image. glTF holds no mask without a map. (mask, value)"""
    value = 1.0
    cutoff = None
    # From the image out to the Alpha input.
    for socket in reversed(chain[1:]):
        node = socket.node
        if node.type != "MATH":
            continue
        others = [given for given in node.inputs[:2] if given != socket]
        constant = others[0].default_value if others and not others[0].is_linked else None
        if node.operation == "MULTIPLY" and constant is not None:
            value *= constant
        elif node.operation == "LESS_THAN" and constant is not None:
            cutoff = constant
        elif node.operation == "GREATER_THAN" and constant is not None:
            cutoff = constant
        elif node.operation == "ROUND":
            cutoff = 0.5
    if cutoff is not None:
        return True, 1.0 if value >= cutoff else 0.0
    return False, value


def _drop_diffuse_alpha(material, principled):
    """Blender's FBX importer cuts a material out with its color image's alpha whenever that image
    has an alpha channel, opaque or not, and its exporter then writes the image as a transparency
    map, which readers take from another channel. Viewers draw an FBX's color image opaque, so the
    link goes and the material stays as they drew it."""
    alpha = principled.inputs["Alpha"]
    if not alpha.is_linked:
        return
    link = alpha.links[0]
    color = _walk(principled.inputs["Base Color"], "color", False).image
    # The importer gives the alpha a node of its own, holding the same image loaded again.
    if _same_image(link.from_node, color) and link.from_socket.name == "Alpha":
        material.node_tree.links.remove(link)
        alpha.default_value = 1.0


def _unquoted(name: str) -> str:
    return name[1:-1] if len(name) > 2 and name[0] == name[-1] == '"' else name


def mtl_libraries(text: str, exists) -> list:
    """The .mtl files one `mtllib` line names, as Blender's OBJ importer reads them: the whole rest
    of the line as one name first, quotes taken off, as a name with spaces is written; when no
    such file exists, each word as a name of its own, so a line can name several."""
    whole = _unquoted(text.strip())
    if exists(whole):
        return [whole]
    return [_unquoted(word) for word in text.split()]


def _library_path(base: str, name: str, folder: str):
    """A library's file beside the OBJ or in a folder under it, only inside the job folder."""
    if not name:
        return None
    path = os.path.join(base, *name.replace("\\", "/").split("/"))
    if not os.path.isfile(path) or not sessions.inside(path, folder):
        return None
    return path


def _authored(job) -> dict:
    """The fields each material's .mtl gives, by material name, for an OBJ in the job folder."""
    fields = {}
    base = os.path.dirname(job.input_path)
    try:
        with open(job.input_path, encoding="utf-8", errors="replace") as handle:
            lines = [line.strip() for line in handle]
    except OSError:
        return fields
    libraries = []
    for line in lines:
        parts = line.split(None, 1)
        if len(parts) == 2 and parts[0] == "mtllib":
            libraries += mtl_libraries(parts[1], lambda name: _library_path(base, name, job.folder))
    for library in libraries:
        path = _library_path(base, library, job.folder)
        if path is None:
            continue
        current = None
        with open(path, encoding="utf-8", errors="replace") as handle:
            for line in handle:
                parts = line.split()
                if not parts:
                    continue
                if parts[0] == "newmtl":
                    current = " ".join(parts[1:])
                    fields.setdefault(current, set())
                elif current is not None:
                    fields[current].add(parts[0].lower())
    return fields


def _vertex_side(mix):
    """For a multiply of two linked colors, one a vertex color: (its output, the other input)."""
    a, b = mix.inputs[6], mix.inputs[7]
    if not (a.is_linked and b.is_linked):
        return None
    for vertex, other in ((a, b), (b, a)):
        node, output = _source(vertex)
        if node is not None and node.type in ("VERTEX_COLOR", "ATTRIBUTE"):
            return output, other
    return None


def _channel_of(separate, target, chain):
    """The output of a Separate Color node that leads on to `target`."""
    for output in separate.outputs:
        for link in output.links:
            onward = link.to_node
            if link.to_socket == target or onward in chain:
                return {"Red": "r", "Green": "g", "Blue": "b"}.get(output.name)
    return None


def _drop(material, state: State, keep=()):
    """Takes away a chain's nodes that nothing else uses once the input is unlinked."""
    tree = material.node_tree
    # From the input back to the image, so each node's onward links are gone before it's checked.
    for node in [*state.chain, state.image]:
        if node is None or node in keep:
            continue
        if any(output.links for output in node.outputs):
            continue
        tree.nodes.remove(node)


def _unlink(material, socket):
    for link in list(socket.links):
        material.node_tree.links.remove(link)


class Baker:
    def __init__(self, job: Job):
        self.job = job
        self.glb = job.format == "glb"
        self.images = {}
        self.changed = []
        self.materials = 0
        # Per material name, the .mtl lines to add beside its maps: {"Kd": "0.5 0.5 0.5"}.
        self.mtl = {}
        self.authored = _authored(job) if job.format == "obj" else {}

    def own_factor(self, material, field: str) -> bool:
        """Whether an OBJ's .mtl gives this material a factor beside its map (`Pr` beside
        `map_Pr`). Without one, readers take the map as it is, and Blender's importer puts a default
        of its own on the input, which isn't the file's."""
        return field in self.authored.get(material.name, ())

    def note(self, channel: str, setting: str):
        if {"channel": channel, "setting": setting} not in self.changed:
            self.changed.append({"channel": channel, "setting": setting})

    def mtl_line(self, material, channel: str, values):
        """A factor for the .mtl beside the map Blender writes alone."""
        if self.job.format == "obj":
            text = " ".join(f"{value:.6f}" for value in values)
            self.mtl.setdefault(material.name, {})[_MTL_FIELDS[channel]] = text

    def kept_factors(self, material, principled):
        """The .mtl's own factors beside the maps the bake keeps, which Blender's OBJ exporter
        leaves out like every factor beside a map: its importer put each on the input."""
        for channel, field, socket in (
            ("color", "kd", principled.inputs["Base Color"]),
            ("roughness", "pr", principled.inputs["Roughness"]),
            ("metalness", "pm", principled.inputs["Metallic"]),
            ("emissive", "ke", principled.inputs["Emission Color"]),
        ):
            if not self.own_factor(material, field) or _MTL_FIELDS[channel] in self.mtl.get(
                material.name, {}
            ):
                continue
            if _walk(socket, channel, False).image is None:
                continue
            value = socket.default_value
            self.mtl_line(material, channel, tuple(value)[:3] if channel in ("color", "emissive") else (value,))

    def factor_kept(self, channel: str, mapped: bool, driving: bool):
        """Notes a map's factor the format can't keep beside it. `driving` is a factor that
        leaves the map as it is."""
        if mapped and not driving and channel not in _FACTOR_WITH_MAP[self.job.format]:
            self.note(channel, "strength")

    def image(self, channel: str, name: str):
        """The job's image, loaded once. FBX viewers tell roughness and metallic maps apart by
        their file names, so those go out named for what they hold."""
        key = (channel, name)
        if key in self.images:
            return self.images[key]
        source = os.path.join(self.job.folder, name)
        extension = os.path.splitext(name)[1].lower()
        base = _FBX_NAMES.get(channel) or f"{channel.capitalize()}Map"
        # A folder of its own per image, so two images of a map keep the name viewers look for.
        folder = os.path.join(self.job.folder, "maps", channel, str(len(self.images)))
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, base + extension)
        shutil.copyfile(source, path)
        image = bpy.data.images.load(path, check_existing=False)
        image.name = base
        image.colorspace_settings.name = "sRGB" if channel in ("color", "emissive") else "Non-Color"
        self.images[key] = image
        return image

    def sized(self, principled, channel: str, wanted: Map) -> str:
        """The job's image for this material: the one at the size of the map it keeps packed with
        it, when the job gives one, so Blender never scales that map."""
        if not wanted.sizes or channel not in _PARTNERS or principled.type != "BSDF_PRINCIPLED":
            return wanted.image
        partner, socket = _PARTNERS[channel]
        kept = _walk(principled.inputs[socket], partner, self.glb).image
        if kept is None or kept.image is None:
            return wanted.image
        return dict(wanted.sizes).get(tuple(kept.image.size), wanted.image)

    def texture(self, material, image, location):
        node = material.node_tree.nodes.new("ShaderNodeTexImage")
        node.image = image
        node.location = location
        return node

    # Each map

    def bake(self, material):
        principled = _principled(material)
        if principled is None:
            return
        self.materials += 1
        for channel in CHANNELS:
            wanted = self.job.map(channel)
            if wanted.op == "keep" or channel not in _HOLDS[self.job.format]:
                continue
            getattr(self, f"_{channel}")(material, principled, wanted)
        if self.job.format == "fbx":
            _drop_diffuse_alpha(material, principled)
        if self.job.format == "obj":
            self.kept_factors(material, principled)
        if self.job.repeat == 1:
            return
        if self.job.format in _NO_REPEAT:
            for channel, socket in (
                ("color", principled.inputs["Base Color"]),
                ("normal", principled.inputs["Normal"]),
                ("roughness", principled.inputs["Roughness"]),
                ("metalness", principled.inputs["Metallic"]),
                ("emissive", principled.inputs["Emission Color"]),
            ):
                if _walk(socket, channel, self.glb).image is not None:
                    self.note(channel, "repeat")
            return
        self.repeat(material)

    def _rewire(self, material, socket, state: State, wanted: Map, channel: str, factor_node):
        """Puts the map the job wants on `socket`, or none, and returns the image node."""
        image_node = state.image
        if wanted.op == "remove":
            _unlink(material, socket)
            _drop(material, state)
            return None
        if wanted.op == "replace":
            _unlink(material, socket)
            _drop(material, state)
            name = self.sized(socket.node, channel, wanted)
            image_node = self.texture(material, self.image(channel, name), socket.node.location)
            image_node.location.x -= 600
            read = wanted.channel
        else:
            if image_node is None:
                return None
            _unlink(material, socket)
            _drop(material, state, keep=(image_node,))
            read = state.channel
        output = image_node.outputs["Color"]
        if read in _OUTPUTS:
            split = material.node_tree.nodes.new("ShaderNodeSeparateColor")
            split.location = image_node.location.x + 300, image_node.location.y
            material.node_tree.links.new(split.inputs[0], output)
            output = split.outputs[_OUTPUTS[read]]
        factor_node(output)
        return image_node

    def _color(self, material, principled, wanted: Map):
        socket = principled.inputs["Base Color"]
        state = _walk(socket, "color", self.glb)
        if state.image is None:
            factor = tuple(socket.default_value)
        elif state.image is not None and self.glb:
            factor = state.factor if isinstance(state.factor, tuple) else (1.0, 1.0, 1.0, 1.0)
        elif state.image is not None and self.job.format == "obj" and not self.own_factor(material, "kd"):
            # An .mtl with no Kd beside map_Kd: readers take white.
            factor = (1.0, 1.0, 1.0, socket.default_value[3])
        else:
            factor = tuple(socket.default_value)
        if state.driven(socket):
            # Something other than a texture drives it, like vertex colors: left as it is.
            return
        if self.job.format in _SRGB_FACTORS:
            factor = (*(_srgb(_linear(value) * wanted.strength) for value in factor[:3]), factor[3])
        else:
            factor = (*(value * wanted.strength for value in factor[:3]), factor[3])
        if max(factor[:3]) > 1:
            # Blender keeps a color at most 1, where the viewer brightens past it.
            factor = (*(min(value, 1.0) for value in factor[:3]), factor[3])
            self.note("color", "strength")
        mapped = wanted.op == "replace" or (wanted.op == "adjust" and state.image is not None)
        self.factor_kept("color", mapped, factor[:3] == (1.0, 1.0, 1.0))

        def multiply(output, by):
            mix = material.node_tree.nodes.new("ShaderNodeMix")
            mix.data_type = "RGBA"
            mix.blend_type = "MULTIPLY"
            mix.inputs[0].default_value = 1.0
            material.node_tree.links.new(mix.inputs[6], output)
            if isinstance(by, tuple):
                mix.inputs[7].default_value = by
            else:
                material.node_tree.links.new(mix.inputs[7], by)
            return mix.outputs[2]

        def link(output):
            # As glTF's importer builds it: the map times the vertex color, then the factor.
            if state.vertex is not None:
                output = multiply(output, state.vertex)
            if self.glb and factor[:3] != (1.0, 1.0, 1.0):
                output = multiply(output, factor)
            material.node_tree.links.new(socket, output)

        alpha = _alpha_from(principled, state.image)
        # Kept before the rewiring takes the old node away.
        old = state.image.image if state.image is not None else None
        image = self._rewire(material, socket, state, wanted, "color", link)
        if alpha is not None and wanted.op in ("replace", "remove"):
            self._alpha(material, principled, alpha, image, old)
        if image is not None:
            self.mtl_line(material, "color", factor[:3])
        if image is None and state.vertex is not None:
            # No map: the vertex color times the factor, as the viewer draws it.
            output = state.vertex
            if factor[:3] != (1.0, 1.0, 1.0):
                output = multiply(output, factor)
            material.node_tree.links.new(socket, output)
        elif image is None or not self.glb:
            # The input's own color is the factor: the whole color with no map, and what FBX and
            # OBJ multiply their map by.
            socket.default_value = factor

    def _alpha(self, material, principled, chain, image, old):
        """The cutout a base color image made, following that image: the new one's alpha for a
        replaced image, keeping the factor, mask and vertex alpha around it; none for a hidden one,
        leaving the factor and any vertex alpha."""
        tree = material.node_tree
        target = chain[-1]
        _unlink(material, target)
        if image is not None:
            tree.links.new(target, image.outputs["Alpha"])
        else:
            node = target.node
            other = [given for given in node.inputs[:2] if given != target and given.is_linked]
            if node.type == "MATH" and node.operation == "MULTIPLY" and other:
                # The image times something else, like a vertex color's alpha: that alone now.
                source = other[0].links[0].from_socket
                for link in list(node.outputs[0].links):
                    tree.links.new(link.to_socket, source)
                tree.nodes.remove(node)
            else:
                _, value = _alpha_without_map(chain)
                alpha = principled.inputs["Alpha"]
                _unlink(material, alpha)
                alpha.default_value = value
                # The chain's nodes that fed nothing else.
                for socket in chain[1:]:
                    if socket.node.name in tree.nodes and not any(
                        output.links for output in socket.node.outputs
                    ):
                        tree.nodes.remove(socket.node)
        for node in list(tree.nodes):
            # The old image's nodes, the one the importer made for its alpha among them.
            if (
                node != image
                and node.type == "TEX_IMAGE"
                and _same_file(node.image, old)
                and not any(output.links for output in node.outputs)
            ):
                tree.nodes.remove(node)

    def _normal(self, material, principled, wanted: Map):
        socket = principled.inputs["Normal"]
        state = _walk(socket, "normal", self.glb)
        if state.driven(socket):
            return
        strength = (state.factor if state.image is not None else 1.0) * wanted.strength
        mapped = wanted.op == "replace" or (wanted.op == "adjust" and state.image is not None)
        self.factor_kept("normal", mapped, strength == 1)

        def link(output):
            node = material.node_tree.nodes.new("ShaderNodeNormalMap")
            node.inputs["Strength"].default_value = strength
            material.node_tree.links.new(node.inputs["Color"], output)
            material.node_tree.links.new(socket, node.outputs["Normal"])

        self._rewire(material, socket, state, wanted, "normal", link)

    def _scalar(self, material, socket, channel: str, wanted: Map):
        state = _walk(socket, channel, self.glb)
        if state.driven(socket):
            return
        had = state.image is not None
        if not had:
            factor = float(socket.default_value)
        elif self.glb:
            factor = float(state.factor)
        elif self.own_factor(material, {"roughness": "pr", "metalness": "pm"}[channel]):
            # The .mtl's own factor beside its map, which Blender's importer puts on the input.
            factor = float(socket.default_value)
        else:
            # A map straight on the input drives it fully.
            factor = 1.0
        if wanted.op == "replace" and not had:
            factor = 1.0
        if wanted.op != "remove":
            factor *= wanted.strength
        mapped = wanted.op == "replace" or (wanted.op == "adjust" and had)
        if factor > 1 and mapped:
            # A map's factor stops at 1 in every format here; past it the viewer stops each pixel
            # at 1. With no map, the value stops at 1 in the viewer too.
            factor = 1.0
            self.note(channel, "strength")
        self.factor_kept(channel, mapped, factor == 1)

        def link(output):
            if self.glb and factor != 1:
                node = material.node_tree.nodes.new("ShaderNodeMath")
                node.operation = "MULTIPLY"
                node.inputs[1].default_value = factor
                material.node_tree.links.new(node.inputs[0], output)
                output = node.outputs[0]
            material.node_tree.links.new(socket, output)

        if self._rewire(material, socket, state, wanted, channel, link) is not None:
            self.mtl_line(material, channel, (min(factor, 1.0),))
        if not socket.is_linked or not self.glb:
            socket.default_value = min(factor, 1.0)

    def _roughness(self, material, principled, wanted: Map):
        self._scalar(material, principled.inputs["Roughness"], "roughness", wanted)

    def _metalness(self, material, principled, wanted: Map):
        self._scalar(material, principled.inputs["Metallic"], "metalness", wanted)

    def _emissive(self, material, principled, wanted: Map):
        socket = principled.inputs["Emission Color"]
        strength_socket = principled.inputs["Emission Strength"]
        state = _walk(socket, "emissive", self.glb)
        if state.driven(socket):
            return
        had = state.image is not None
        if had and self.glb:
            color = state.factor if isinstance(state.factor, tuple) else (1.0, 1.0, 1.0, 1.0)
        elif had and self.job.format == "obj" and not self.own_factor(material, "ke"):
            color = (1.0, 1.0, 1.0, 1.0)
        else:
            color = tuple(socket.default_value)
        strength = float(strength_socket.default_value)
        black = max(color[:3]) == 0 or strength == 0
        if wanted.op == "replace" and not had and black:
            # A map where the material had no glow drives it fully.
            color, strength = (1.0, 1.0, 1.0, 1.0), 1.0
        if wanted.op != "remove":
            strength *= wanted.strength
        mapped = wanted.op == "replace" or (wanted.op == "adjust" and had)
        self.factor_kept("emissive", mapped, strength == 1 and color[:3] == (1.0, 1.0, 1.0))

        def link(output):
            if self.glb and color[:3] != (1.0, 1.0, 1.0):
                mix = material.node_tree.nodes.new("ShaderNodeMix")
                mix.data_type = "RGBA"
                mix.blend_type = "MULTIPLY"
                mix.inputs[0].default_value = 1.0
                mix.inputs[7].default_value = color
                material.node_tree.links.new(mix.inputs[6], output)
                output = mix.outputs[2]
            material.node_tree.links.new(socket, output)

        image = self._rewire(material, socket, state, wanted, "emissive", link)
        if image is not None:
            # Ke is a color read as sRGB: the glow's light, encoded.
            self.mtl_line(
                material, "emissive", [_srgb(_linear(value) * strength) for value in color[:3]]
            )
        if image is None or not self.glb:
            socket.default_value = color
        strength_socket.default_value = strength

    def _occlusion(self, material, principled, wanted: Map):
        settings = _settings(material, create=wanted.op == "replace")
        if settings is None:
            return
        socket = settings.inputs["Occlusion"]
        state = _walk(socket, "occlusion", self.glb)
        if state.driven(socket):
            return
        strength = (state.factor if state.image is not None else 1.0) * wanted.strength
        if strength > 1:
            # glTF's occlusion strength stops at 1.
            strength = 1.0
            if wanted.op == "replace" or state.image is not None:
                self.note("occlusion", "strength")

        def link(output):
            if strength != 1:
                # glTF's occlusion strength: a mix from white towards the map.
                mix = material.node_tree.nodes.new("ShaderNodeMix")
                mix.data_type = "RGBA"
                mix.blend_type = "MIX"
                mix.inputs[0].default_value = strength
                mix.inputs[6].default_value = (1.0, 1.0, 1.0, 1.0)
                material.node_tree.links.new(mix.inputs[7], output)
                output = mix.outputs[2]
            material.node_tree.links.new(socket, output)

        self._rewire(material, socket, state, wanted, "occlusion", link)

    # Repeat

    def repeat(self, material):
        """Repeats every texture of the material `repeat` times, as the viewer does: the file's
        own scale is replaced, its offset kept."""
        tree = material.node_tree
        scale = self.job.repeat
        for node in list(tree.nodes):
            if node.type != "TEX_IMAGE" or not any(output.links for output in node.outputs):
                continue
            vector = node.inputs["Vector"]
            mapping, _ = _source(vector)
            if mapping is None or mapping.type != "MAPPING":
                previous = vector.links[0].from_socket if vector.is_linked else None
                mapping = tree.nodes.new("ShaderNodeMapping")
                mapping.vector_type = "POINT"
                mapping.location = node.location.x - 200, node.location.y
                if previous is None:
                    coordinates = tree.nodes.new("ShaderNodeTexCoord")
                    coordinates.location = node.location.x - 400, node.location.y
                    previous = coordinates.outputs["UV"]
                tree.links.new(mapping.inputs["Vector"], previous)
                tree.links.new(vector, mapping.outputs["Vector"])
            mapping.inputs["Scale"].default_value = (scale, scale, 1.0)

    def report(self) -> dict:
        left_out = [
            channel
            for channel in CHANNELS
            if self.job.map(channel).op in ("adjust", "replace")
            and channel not in _HOLDS[self.job.format]
        ]
        return {
            "schema": RESULT_SCHEMA,
            "file": self.job.result_name,
            "left_out": left_out,
            "changed": self.changed,
            "materials": self.materials,
        }


def _materials():
    """Every material a mesh in the scene uses, once."""
    seen = []
    for obj in bpy.context.scene.objects:
        if obj.type != "MESH":
            continue
        for slot in obj.material_slots:
            material = slot.material
            if material is not None and material.node_tree is not None and material not in seen:
                seen.append(material)
    return seen


# Export


def _export_glb(path: str):
    """As the bridge exports a GLB elsewhere, but with every bone influence a vertex has: glTF
    holds more than four, and Blender's exporter keeps four unless asked."""
    temporary = path[: -len(".glb")] + ".partial.glb"
    with export.object_mode(), export.outward():
        result = bpy.ops.export_scene.gltf(
            filepath=temporary,
            **export._options(
                bpy.ops.export_scene.gltf,
                export_format="GLB",
                export_apply=True,
                export_yup=True,
                export_animations=True,
                export_cameras=False,
                export_lights=False,
                export_all_influences=True,
            ),
        )
    if "FINISHED" not in result:
        raise RuntimeError("the exporter didn't finish")
    export._replace(temporary, path)


def _export_fbx(path: str):
    """As the bridge exports an FBX elsewhere, but each clip as its own take named as it came in.

    Blender's FBX importer names each take's action `<object>|<take>`, and its exporter would name
    the take `<object>|<action>` in turn, so every bake would add the object's name. Each action
    goes on its object as an NLA strip named for its take instead, and strips export as takes of
    their own name."""
    for obj in bpy.context.scene.objects:
        prefix = obj.name + "|"
        actions = [
            action
            for action in bpy.data.actions
            if action.name.startswith(prefix)
            and any(slot.target_id_type == "OBJECT" for slot in action.slots)
        ]
        if not actions:
            continue
        data = obj.animation_data or obj.animation_data_create()
        data.action = None
        for action in sorted(actions, key=lambda a: a.name):
            track = data.nla_tracks.new()
            track.name = action.name[len(prefix):]
            strip = track.strips.new(track.name, int(action.frame_range[0]), action)
            strip.name = track.name
    temporary = path[: -len(".fbx")] + ".partial.fbx"
    with export.object_mode(), export.outward():
        result = bpy.ops.export_scene.fbx(
            filepath=temporary,
            **export._options(
                bpy.ops.export_scene.fbx,
                object_types={"ARMATURE", "EMPTY", "MESH", "OTHER"},
                use_mesh_modifiers=True,
                add_leaf_bones=False,
                bake_anim=True,
                bake_anim_use_nla_strips=True,
                bake_anim_use_all_actions=False,
                path_mode="COPY",
                embed_textures=True,
                axis_forward="-Z",
                axis_up="Y",
            ),
        )
    if "FINISHED" not in result:
        raise RuntimeError("the exporter didn't finish")
    export._replace(temporary, path)


def _mtl_name(name: str) -> str:
    """A material's name as Blender's OBJ exporter writes it after `newmtl`."""
    return re.sub(r"\s", "_", name)


def _add_mtl_lines(path: str, lines: dict):
    """Adds the factors Blender leaves out beside each material's maps, at the end of that
    material's lines, where it has none of its own."""
    wanted = {_mtl_name(name): fields for name, fields in lines.items()}
    with open(path, encoding="utf-8") as handle:
        text = handle.read().rstrip("\n").split("\n")
    out = []
    current = None
    have = set()

    def finish():
        for key, value in wanted.get(current, {}).items():
            if key not in have:
                out.append(f"{key} {value}")

    for line in text:
        parts = line.split()
        if parts and parts[0] == "newmtl":
            finish()
            current = " ".join(parts[1:])
            have = set()
        elif parts:
            have.add(parts[0])
        out.append(line)
    finish()
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("\n".join(out) + "\n")


def _export_obj(job: Job, lines: dict):
    """An OBJ with its .mtl and its textures beside it, zipped into one file, with the physically
    based lines (Pr, Pm, map_Pr, map_Pm) the plain .mtl leaves out."""
    folder = os.path.join(job.folder, "result")
    shutil.rmtree(folder, ignore_errors=True)
    os.makedirs(folder)
    convert._write_textures(folder)
    options = export._options(
        bpy.ops.wm.obj_export,
        export_materials=True,
        export_pbr_extensions=True,
        path_mode="STRIP",
        export_uv=True,
        export_normals=_obj_normals(job.input_path),
        export_selected_objects=False,
    )
    with export.object_mode():
        result = bpy.ops.wm.obj_export(filepath=os.path.join(folder, "model.obj"), **options)
    if "FINISHED" not in result:
        raise RuntimeError("the exporter didn't finish")
    for name in os.listdir(folder):
        if name.lower().endswith(".mtl"):
            _add_mtl_lines(os.path.join(folder, name), lines)
    temporary = job.result_path[: -len(".zip")] + ".partial.zip"
    with zipfile.ZipFile(temporary, "w", zipfile.ZIP_DEFLATED) as archive:
        for root, _dirs, names in os.walk(folder):
            for name in sorted(names):
                full = os.path.join(root, name)
                archive.write(full, os.path.relpath(full, folder).replace(os.sep, "/"))
    shutil.rmtree(folder, ignore_errors=True)
    export._replace(temporary, job.result_path)


def _export(job: Job, baker: Baker):
    if job.format == "glb":
        _export_glb(job.result_path)
    elif job.format == "fbx":
        _export_fbx(job.result_path)
    else:
        _export_obj(job, baker.mtl)


def _write_report(job: Job, report: dict):
    path = os.path.join(job.folder, "result.json")
    temporary = path + ".partial"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(report, handle)
    os.replace(temporary, path)


def execute(argv) -> int:
    if len(argv) != 1:
        print("usage: blender --command nodelizer_bake_maps <job folder>", file=sys.stderr)
        return 2
    try:
        job = load(argv[0])
    except JobError as error:
        print(f"nodelizer_bake_maps: {error}", file=sys.stderr)
        return 2
    try:
        convert._clear()
        if not os.path.isfile(job.input_path):
            raise RuntimeError(f"{job.input} is missing")
        convert._import(job.input_path, job.folder)
    except Exception as error:  # Importers raise all kinds of errors on broken files.
        print(f"nodelizer_bake_maps: import failed: {error}", file=sys.stderr)
        return 4
    try:
        _give_materials(job.plain)
        baker = Baker(job)
        for material in _materials():
            baker.bake(material)
        _export(job, baker)
        _write_report(job, baker.report())
    except Exception as error:
        print(f"nodelizer_bake_maps: baking failed: {error}", file=sys.stderr)
        return 6
    finally:
        shutil.rmtree(os.path.join(job.folder, "maps"), ignore_errors=True)
    return 0
