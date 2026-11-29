# SPDX-License-Identifier: GPL-3.0-or-later
"""Edits that change a mesh's vertices, edges and faces rather than only where its vertices are:
loop cuts, subdividing, knife cuts, merging, deleting and dissolving.

Each is checked against the mesh before anything changes (`check`), then made with BMesh on a copy
of the mesh's rest state, written back only once it worked (`apply`). The answer says what the
editor should select afterwards, so a selection never points at components that moved on.

New data follows BMesh's own interpolation, which edit mode uses too:

- A vertex made on an edge takes its UVs, vertex group weights and shape key places in proportion
  along the edge, and the two halves of a split edge keep its seam and sharp marks.
- A vertex made inside a face (a knife cut) takes them from the face's corners.
- Edges made across a face are neither seams nor sharp.
- Merging keeps the vertex that stays, with its weights; every face corner keeps its UVs. Merged at
  the center or collapsed, it sits at the middle of the merged vertices in every shape key too. An
  edge merged onto another is a seam, or sharp, when either of them was.

Added, cut and subdivided meshes keep the indices of what they had; new components come after.
Merging, deleting and dissolving number what's left again, in the same order.
"""

from __future__ import annotations

import bmesh
import numpy as np
from mathutils import Vector, kdtree

from . import meshfile
from .worker_protocol import MAX_COORDINATE, RequestError

# Modifiers that keep data for each vertex by its index, which a change of topology breaks.
BOUND_MODIFIERS = {
    "MULTIRES": "Multires",
    "HOOK": "Hook",
    "SURFACE_DEFORM": "Surface Deform",
    "MESH_DEFORM": "Mesh Deform",
    "LAPLACIANDEFORM": "Laplacian Deform",
}
# Past this many, an answer doesn't list what to select; the editor selects nothing instead.
MAX_REPORTED = 2_000_000
# How close to an end of its edge a knife point may be before it should have been that vertex.
EDGE_END = 1e-6


def _get(collection, attribute: str, count: int, width: int = 1, dtype="int32") -> np.ndarray:
    data = np.empty(count * width, dtype=dtype)
    if count:
        collection.foreach_get(attribute, data)
    return data


class Topology:
    """A mesh's connectivity as Blender numbers it, read once for the checks."""

    def __init__(self, mesh):
        self.vertices = len(mesh.vertices)
        self.edges = len(mesh.edges)
        self.faces = len(mesh.polygons)
        loops = len(mesh.loops)
        self.edge_verts = _get(mesh.edges, "vertices", self.edges, 2).reshape(-1, 2)
        self.face_start = _get(mesh.polygons, "loop_start", self.faces)
        self.face_total = _get(mesh.polygons, "loop_total", self.faces)
        self.loop_vert = _get(mesh.loops, "vertex_index", loops)
        self.loop_edge = _get(mesh.loops, "edge_index", loops)
        # Faces hidden in edit mode: a ring stops at them, as Blender's loop cut does.
        self.face_hide = _get(mesh.polygons, "hide", self.faces, dtype=bool)
        self._edge_faces = None

    def corners(self, face: int) -> tuple[np.ndarray, np.ndarray]:
        start = self.face_start[face]
        end = start + self.face_total[face]
        return self.loop_vert[start:end], self.loop_edge[start:end]

    def faces_of_edge(self, edge: int) -> np.ndarray:
        if self._edge_faces is None:
            owner = np.repeat(np.arange(self.faces, dtype=np.int32), self.face_total)
            order = np.argsort(self.loop_edge, kind="stable")
            offsets = np.zeros(self.edges + 1, dtype=np.int64)
            np.cumsum(np.bincount(self.loop_edge, minlength=self.edges), out=offsets[1:])
            self._edge_faces = (offsets, owner[order])
        offsets, faces = self._edge_faces
        return faces[offsets[edge] : offsets[edge + 1]]

    def between(self, a: int, b: int) -> int | None:
        """The quad in which edges `a` and `b` are opposite sides, if there's one that isn't hidden."""
        for face in self.faces_of_edge(a):
            if self.face_total[face] != 4 or self.face_hide[face]:
                continue
            edges = list(self.corners(face)[1])
            if b in edges and abs(edges.index(a) - edges.index(b)) == 2:
                return int(face)
        return None


def _fail(message: str):
    raise RequestError(message, "op_invalid")


def _ring(topology: Topology, edges: list[int]) -> tuple[list[int], int | None]:
    """The quads between each pair of edges in a loop cut's ring, and the quad closing it, if the
    last edge and the first are opposite in a quad the ring hasn't used, both edges having two
    faces."""
    for edge in edges:
        if edge >= topology.edges:
            _fail("a ring edge is past the mesh")
    faces = []
    for a, b in zip(edges, edges[1:]):
        face = topology.between(a, b)
        if face is None or face in faces:
            _fail("the edges aren't a ring")
        faces.append(face)
    closing = None
    if len(edges) >= 2 and all(len(topology.faces_of_edge(e)) == 2 for e in (edges[0], edges[-1])):
        for face in topology.faces_of_edge(edges[-1]):
            if topology.face_total[face] != 4 or int(face) in faces or topology.face_hide[face]:
                continue
            edge_list = list(topology.corners(face)[1])
            if edges[0] in edge_list and abs(edge_list.index(edges[-1]) - edge_list.index(edges[0])) == 2:
                closing = int(face)
    return faces, closing


def _knife(topology: Topology, op: dict) -> list[tuple[int, int, int]]:
    """A knife cut's runs: the parts of it that cross a face from one side to another, as the face
    and the points they start and end at. Parts ending inside a face cut nothing."""
    points, faces = op["points"], op["faces"]
    for point in points:
        if "vertex" in point and point["vertex"] >= topology.vertices:
            _fail("a knife vertex is past the mesh")
        if "edge" in point:
            if point["edge"] >= topology.edges:
                _fail("a knife edge is past the mesh")
            if not EDGE_END < point["factor"] < 1 - EDGE_END:
                _fail("a knife point is at the end of its edge")
        if "face" in point and point["face"] >= topology.faces:
            _fail("a knife face is past the mesh")
    for face in faces:
        if face >= topology.faces:
            _fail("a knife face is past the mesh")

    def on(point: dict, face: int) -> bool:
        corners, sides = topology.corners(face)
        if "vertex" in point:
            return point["vertex"] in corners
        if "edge" in point:
            return point["edge"] in sides
        return point["face"] == face

    for index, face in enumerate(faces):
        a, b = points[index], points[index + 1]
        if not (on(a, face) and on(b, face)):
            _fail("a part of the knife cut leaves its face")
        if a == b:
            _fail("a knife cut has the same point twice in a row")
    for index, point in enumerate(points):
        if "face" in point:
            near = faces[max(index - 1, 0) : index + 1]
            if any(face != point["face"] for face in near):
                _fail("a knife point inside a face has to stay in that face")
    runs = []
    index = 0
    while index < len(points) - 1:
        if "face" in points[index]:
            index += 1
            continue
        end = index + 1
        while end < len(points) and "face" in points[end]:
            end += 1
        if end == len(points):
            break
        runs.append((faces[index], index, end))
        index = end
    if not runs:
        _fail("the knife cut doesn't cross a face")
    return runs


def _component_data(op: dict) -> bytes:
    try:
        with open(op["file"], "rb") as handle:
            data = handle.read()
    except OSError as error:
        raise RequestError("the component file is missing", "op_invalid") from error
    if meshfile.digest(data) != op["data"]:
        _fail("the component file doesn't match its hash")
    return data


def _components(op: dict, count: int) -> np.ndarray:
    """An edit's components, read from its file and checked against the mesh."""
    try:
        component, total, raw = meshfile.read_components(_component_data(op))
    except ValueError as error:
        raise RequestError(str(error), "op_invalid") from error
    except (AttributeError, TypeError) as error:
        raise RequestError("not a file of components", "op_invalid") from error
    if component != op["component"] or total != op["count"]:
        _fail("the component file doesn't match the edit")
    indices = np.frombuffer(raw, dtype="<u4").astype(np.int64)
    if np.any(np.diff(indices) <= 0):
        _fail("component indices must go up, each once")
    if not len(indices) or indices[-1] >= count:
        _fail("a component index is past the mesh")
    return indices


def _check_bridge_faces(op: dict, topology: Topology):
    data = _component_data(op)
    try:
        count, split, raw = meshfile.read_bridge(data)
    except (TypeError, ValueError) as error:
        raise RequestError("not a file of components", "op_invalid") from error
    positions = np.frombuffer(raw["positions"], dtype="<f4").reshape(-1, 3)
    start = np.frombuffer(raw["faceStart"], dtype="<u4").astype(np.int64)
    corners = np.frombuffer(raw["faceVertex"], dtype="<u4")
    sources = np.frombuffer(raw["sourceVertices"], dtype="<u4").reshape(-1, 4)
    weights = np.frombuffer(raw["sourceWeights"], dtype="<f4").reshape(-1, 4)
    like = np.frombuffer(raw["like"], dtype="<u4").view("<i4")
    if count != op["count"] or start[0] != 0 or start[-1] != len(corners) or np.any(np.diff(start) < 3):
        _fail("the component file doesn't match the edit")
    if (
        np.any(corners >= topology.vertices + len(positions))
        or np.any(sources >= topology.vertices)
        or np.any((like < -1) | (like >= topology.faces))
        or (split is not None and split[0] >= topology.edges)
    ):
        _fail("a component index is past the mesh")
    if not np.all(np.isfinite(positions)) or np.any(np.abs(positions) > MAX_COORDINATE):
        _fail("a vertex is out of range")
    if (
        not np.all(np.isfinite(weights))
        or np.any((weights < 0) | (weights > 1))
        or np.any(np.abs(weights.sum(axis=1, dtype=np.float64) - 1) > 1e-6)
    ):
        _fail("the component file doesn't match the edit")
    faces = [corners[a:b].tolist() for a, b in zip(start, start[1:])]
    if any(len(set(face)) != len(face) for face in faces):
        _fail("the component file doesn't match the edit")
    remove = np.frombuffer(raw["remove"], dtype="<u4")
    if np.any(remove >= topology.faces):
        _fail("a component index is past the mesh")
    if len(np.unique(remove)) != len(remove):
        _fail("the component file doesn't match the edit")
    area = len(remove) if raw["area"] is None else raw["area"]
    weld = np.frombuffer(raw["weld"], dtype="<u4").reshape(-1, 2)
    join = np.frombuffer(raw["join"], dtype="<u4").reshape(-1, 2)
    if np.any(weld >= topology.vertices) or np.any(join >= topology.vertices):
        _fail("a component index is past the mesh")
    if (
        np.any(weld[:, 0] == weld[:, 1])
        or len(np.unique(weld[:, 0])) != len(weld)
        or np.any(np.isin(weld[:, 1], weld[:, 0]))
        or np.any(join[:, 0] == join[:, 1])
        # A vertex merged away is gone: nothing after the weld may name it.
        or np.any(np.isin(join, weld[:, 0]))
        or np.any(np.isin(corners[corners < topology.vertices], weld[:, 0]))
        or np.any(np.isin(sources[weights > 0], weld[:, 0]))
    ):
        _fail("the component file doesn't match the edit")
    return positions, faces, sources, weights, like, split, (remove.tolist(), area, weld.tolist(), join.tolist())


def _check_extrude(op: dict, topology: Topology):
    data = _component_data(op)
    try:
        mode, raw = meshfile.read_extrude(data)
    except (TypeError, ValueError) as error:
        raise RequestError("not a file of an extrude", "op_invalid") from error
    lists = []
    for name in ("faces", "edges", "vertices"):
        indices = np.frombuffer(raw[name], dtype="<u4").astype(np.int64)
        if len(indices) and (indices[-1] >= getattr(topology, name) or np.any(np.diff(indices) <= 0)):
            _fail(f"{name} must exist and be listed once, in order")
        lists.append(indices)
    faces, edges, vertices = lists
    if not len(vertices):
        _fail("an extrude takes at least one vertex")
    if (mode in ("region", "faces")) != bool(len(faces)):
        _fail("only a region or each face takes faces, and both need faces")
    if (mode == "edges" and not len(edges)) or (mode == "vertices" and len(edges)):
        _fail("edges alone need edges and vertices alone take no edges")
    if (len(faces) or len(edges) or len(vertices)) != op["count"]:
        _fail("the component file doesn't match the edit")
    offsets = np.frombuffer(raw["offsets"], dtype="<f4").reshape(-1, 3)
    if not np.all(np.isfinite(offsets)):
        _fail("offsets must be numbers")
    listed_vertices = set(vertices)
    listed_edges = set(edges)
    if not listed_vertices.issuperset(topology.edge_verts[edges].flat):
        _fail("an extrude must list both vertices of each edge")
    for face in faces:
        corners, sides = topology.corners(face)
        if not listed_vertices.issuperset(corners) or not listed_edges.issuperset(sides):
            _fail("an extrude must list all the edges and vertices of each face")
    return mode, faces.tolist(), edges.tolist(), vertices.tolist(), offsets


def check_face_hide(op: dict, mesh) -> np.ndarray:
    return _components({**op, "component": "faces"}, len(mesh.polygons))


def _flush_face_hide(mesh, faces):
    """An edge or vertex is hidden only when every face using it is hidden."""
    loops = len(mesh.loops)
    shown = np.repeat(~faces, _get(mesh.polygons, "loop_total", len(faces)))
    for collection, attribute in ((mesh.vertices, "vertex_index"), (mesh.edges, "edge_index")):
        indices = _get(mesh.loops, attribute, loops)
        hidden = np.zeros(len(collection), dtype=bool)
        hidden[indices] = True
        hidden[indices[shown]] = False
        _write_hide(collection, hidden)


def _write_hide(collection, hidden):
    if len(hidden):
        collection.foreach_set("hide", hidden)
        if np.any(hidden):
            selected = _get(collection, "select", len(hidden), dtype=bool)
            collection.foreach_set("select", selected & ~hidden)


def set_face_hide(mesh, indices, hidden):
    """Edit the flags on the mesh directly so its component numbers stay fixed."""
    faces = _get(mesh.polygons, "hide", len(mesh.polygons), dtype=bool)
    faces[indices] = hidden
    _write_hide(mesh.polygons, faces)
    _flush_face_hide(mesh, faces)
    mesh.update()


def blocker(objects) -> str | None:
    """Why the topology of a mesh used by these objects can't change, if it can't."""
    for obj in objects:
        for modifier in obj.modifiers:
            if modifier.type in BOUND_MODIFIERS:
                return BOUND_MODIFIERS[modifier.type]
            if modifier.type == "CORRECTIVE_SMOOTH" and modifier.rest_source == "BIND":
                return "Corrective Smooth"
    return None


def check(op: dict, mesh, users, topology: Topology):
    """What an edit needs, once it fits the mesh. `users` are the objects using the mesh."""
    named = blocker(users)
    if named:
        raise RequestError(named, "op_unsupported")
    kind = op["op"]
    if kind == "loop_cut":
        return _ring(topology, op["edges"])
    if kind == "knife":
        return _knife(topology, op)
    if kind in ("bridge_faces", "extrude"):
        basis = mesh.shape_keys.reference_key.name if mesh.shape_keys else None
        ready = _check_bridge_faces(op, topology) if kind == "bridge_faces" else _check_extrude(op, topology)
        return (*ready, basis)
    count = {
        "vertices": topology.vertices,
        "edges": topology.edges,
        "faces": topology.faces,
    }[op["component"]]
    indices = _components(op, count)
    if kind == "merge" and op["at"] == "vertex" and op["vertex"] not in set(indices.tolist()):
        _fail("the vertex to merge at isn't one of those merged")
    return indices


# Making the edits, on BMesh.


def _split_along(edge, start, end, factors: list[float]) -> list:
    """Splits an edge at each factor (increasing, measured from `start`); the new vertices in order."""
    made = []
    current, origin, done = edge, start, 0.0
    for factor in factors:
        _edge, vertex = bmesh.utils.edge_split(current, origin, (factor - done) / (1 - done))
        current = next(e for e in vertex.link_edges if e.other_vert(vertex) is end)
        origin, done = vertex, factor
        made.append(vertex)
    return made


def _across(face, start, edge):
    """In a quad with `edge` on one side, the corner next to `start` that isn't on `edge`."""
    other = edge.other_vert(start)
    for loop in face.loops:
        if loop.vert is start:
            after, before = loop.link_loop_next.vert, loop.link_loop_prev.vert
            return before if after is other else after
    raise RequestError("the ring lost its way", "op_failed")


class _Pieces:
    """What a face became as it was split: the faces it's made of now."""

    def __init__(self):
        self.of: dict = {}

    def split(self, face, a, b, coords=()):
        """Splits the piece of `face` holding `a` and `b` between them, through `coords`. Returns
        the edges of the new line, or none when `a` and `b` are already joined."""
        pieces = self.of.setdefault(face, {face})
        shared = [f for f in set(a.link_faces) & set(b.link_faces) if f in pieces]
        if not shared:
            raise RequestError("the cut crosses itself inside a face", "op_failed")
        piece = shared[0]
        if not coords and any(e.other_vert(a) is b for e in a.link_edges):
            return []
        new_face, _loop = bmesh.utils.face_split(piece, a, b, coords=[Vector(c) for c in coords])
        pieces.add(new_face)
        return [e for e in piece.edges if new_face in e.link_faces]


def _loop_cut(bm, op, prepared):
    faces, closing = prepared
    # Everything is looked up before the first split, which outdates BMesh's lookup tables.
    edges = [bm.edges[i] for i in op["edges"]]
    ring = [bm.faces[i] for i in faces]
    closer = None if closing is None else bm.faces[closing]
    # Each edge's start: the first runs from its first vertex, and the rest follow it across.
    starts = [edges[0].verts[0]]
    for face, edge in zip(ring, edges):
        starts.append(_across(face, starts[-1], edge))
    aligned = closer is None or _across(closer, starts[-1], edges[-1]) is starts[0]
    count, factor = op["cuts"], op["factor"]
    factors = [(k + 1 + factor) / (count + 1) for k in range(count)]
    cuts = [
        _split_along(edge, start, edge.other_vert(start), factors)
        for edge, start in zip(edges, starts)
    ]
    pieces = _Pieces()
    made = []
    pairs = [(ring[i], cuts[i], cuts[i + 1]) for i in range(len(ring))]
    if closer is not None:
        # A ring that comes back the other way round, like a Möbius strip, meets its far cut.
        last = cuts[0] if aligned else list(reversed(cuts[0]))
        pairs.append((closer, cuts[-1], last))
    for face, here, there in pairs:
        for a, b in zip(here, there):
            made += pieces.split(face, a, b)
    return {"component": "edges", "items": made}


def _subdivide(bm, op, indices):
    edges = [bm.edges[i] for i in indices.tolist()]
    result = bmesh.ops.subdivide_edges(
        bm,
        edges=edges,
        cuts=op["cuts"],
        use_grid_fill=True,
        quad_corner_type="STRAIGHT_CUT",
    )
    made = [
        e
        for e in [*result["geom_inner"], *result["geom_split"]]
        if isinstance(e, bmesh.types.BMEdge)
    ]
    return {"component": "edges", "items": list(dict.fromkeys(made))}


def _knife_cut(bm, op, runs):
    points = op["points"]
    verts = [bm.verts[p["vertex"]] if "vertex" in p else None for p in points]
    faces = {face: bm.faces[face] for face, _start, _end in runs}
    by_edge: dict[int, list[tuple[float, int]]] = {}
    for index, point in enumerate(points):
        if "edge" in point:
            by_edge.setdefault(point["edge"], []).append((point["factor"], index))
    edges = {i: bm.edges[i] for i in by_edge}
    for edge_index, entries in by_edge.items():
        edge = edges[edge_index]
        start, end = edge.verts[0], edge.verts[1]
        factors = sorted({factor for factor, _ in entries})
        made = dict(zip(factors, _split_along(edge, start, end, factors)))
        for factor, index in entries:
            verts[index] = made[factor]
    pieces = _Pieces()
    cut = []
    for face, start, end in runs:
        a, b = verts[start], verts[end]
        if a is b:
            continue
        coords = [points[i]["at"] for i in range(start + 1, end)]
        cut += pieces.split(faces[face], a, b, coords)
    return {"component": "edges", "items": cut}


def _weld(bm, targets: dict):
    """Welds each vertex onto its target. An edge merged onto another is a seam, or sharp, when
    either of them was."""
    marks: dict = {}
    for vertex in {*targets, *targets.values()}:
        for edge in vertex.link_edges:
            a, b = (targets.get(v, v) for v in edge.verts)
            if a is b:
                continue
            key = frozenset((a, b))
            seam, sharp = marks.get(key, (False, False))
            marks[key] = (seam or edge.seam, sharp or not edge.smooth)
    bmesh.ops.weld_verts(bm, targetmap=targets)
    for vertex in set(targets.values()):
        for edge in vertex.link_edges:
            mark = marks.get(frozenset(edge.verts))
            if mark:
                edge.seam = mark[0]
                edge.smooth = not mark[1]


def _gather(bm, groups: list[list], centre: bool) -> dict:
    """Each group merged onto its first vertex; at the middle of the group when `centre`, in its
    place and in every shape key."""
    layers = list(bm.verts.layers.shape.values())
    targets = {}
    for group in groups:
        target = group[0]
        if centre:
            size = len(group)
            target.co = sum((v.co for v in group), Vector()) / size
            for layer in layers:
                target[layer] = sum((v[layer] for v in group), Vector()) / size
        for vertex in group[1:]:
            targets[vertex] = target
    return targets


def _merge(bm, op, indices):
    order = indices.tolist()
    verts = [bm.verts[i] for i in order]
    if op["at"] == "vertex":
        target = bm.verts[op["vertex"]]
        groups = [[target, *[v for v in verts if v is not target]]]
    elif op["at"] == "center":
        groups = [verts]
    else:
        # Each connected part of what's merged collapses on its own.
        chosen = set(verts)
        seen = set()
        groups = []
        for vertex in verts:
            if vertex in seen:
                continue
            group, stack = [], [vertex]
            seen.add(vertex)
            while stack:
                v = stack.pop()
                group.append(v)
                for edge in v.link_edges:
                    other = edge.other_vert(v)
                    if other in chosen and other not in seen:
                        seen.add(other)
                        stack.append(other)
            group.sort(key=lambda v: v.index)
            groups.append(group)
    targets = _gather(bm, [g for g in groups if len(g) > 1], op["at"] != "vertex")
    return _welded(bm, verts, order, targets)


def _welded(bm, verts, order, targets):
    survivors = list(dict.fromkeys(targets.get(v, v) for v in verts))
    pairs = [(old, targets[v]) for old, v in zip(order, verts) if v in targets]
    if targets:
        _weld(bm, targets)
    return {
        "component": "vertices",
        "items": survivors,
        "merged": len(targets),
        "pairs": pairs,
    }


def _merge_by_distance(bm, op, indices):
    """Merges vertices of the set closer than the distance, each onto the lowest numbered vertex
    near it that isn't merged yet, in its place. Only vertices of the set merge."""
    order = indices.tolist()
    verts = [bm.verts[i] for i in order]
    places = [tuple(v.co) for v in verts]
    distance = op["distance"]
    limit = distance * distance
    tree = kdtree.KDTree(len(verts))
    for at, place in enumerate(places):
        tree.insert(place, at)
    tree.balance()
    # The tree works in single precision; the exact test that decides is in double.
    reach = distance * (1 + 1e-5) + 1e-9
    taken = [False] * len(verts)
    groups = []
    for at, (x, y, z) in enumerate(places):
        if taken[at]:
            continue
        taken[at] = True
        group = [verts[at]]
        for _co, other, _d in sorted(tree.find_range((x, y, z), reach), key=lambda f: f[1]):
            if taken[other]:
                continue
            ox, oy, oz = places[other]
            dx, dy, dz = ox - x, oy - y, oz - z
            if dx * dx + dy * dy + dz * dz <= limit:
                taken[other] = True
                group.append(verts[other])
        if len(group) > 1:
            groups.append(group)
    targets = _gather(bm, groups, False)
    return _welded(bm, verts, order, targets)


_CONTEXT = {"vertices": "VERTS", "edges": "EDGES", "faces": "FACES"}


def _sequence(bm, component: str):
    return {"vertices": bm.verts, "edges": bm.edges, "faces": bm.faces}[component]


def _delete(bm, op, indices):
    seq = _sequence(bm, op["component"])
    items = [seq[i] for i in indices.tolist()]
    bmesh.ops.delete(bm, geom=items, context=_CONTEXT[op["component"]])
    return {"component": op["component"], "items": []}


def _dissolve(bm, op, indices):
    """Blender's dissolves with their defaults: vertices without splitting faces, edges taking
    their vertices along, faces keeping theirs."""
    component = op["component"]
    items = [_sequence(bm, component)[i] for i in indices.tolist()]
    if component == "vertices":
        bmesh.ops.dissolve_verts(bm, verts=items, use_face_split=False, use_boundary_tear=False)
        return {"component": "faces", "items": []}
    if component == "edges":
        result = bmesh.ops.dissolve_edges(bm, edges=items, use_verts=True, use_face_split=False)
    else:
        result = bmesh.ops.dissolve_faces(bm, faces=items, use_verts=False)
    return {"component": "faces", "items": list(result.get("region", []))}


def _faces_of(geometry) -> list:
    return [item for item in geometry if isinstance(item, bmesh.types.BMFace)]


def _chains(edges) -> int:
    """How many runs of edges joined end to end there are among `edges`."""
    chosen = set(edges)
    seen = set()
    count = 0
    for edge in edges:
        if edge in seen:
            continue
        count += 1
        seen.add(edge)
        stack = [edge]
        while stack:
            for vertex in stack.pop().verts:
                for other in vertex.link_edges:
                    if other in chosen and other not in seen:
                        seen.add(other)
                        stack.append(other)
    return count


def _bridge(bm, op, indices):
    """Blender's Bridge Edge Loops with its defaults: faces between two or more loops of edges,
    each loop joined to the next."""
    edges = [bm.edges[i] for i in indices.tolist()]
    loops = _chains(edges)
    try:
        result = bmesh.ops.bridge_loops(bm, edges=edges)
    except Exception as error:  # BMesh says what's wrong with the loops as a RuntimeError.
        raise RequestError("the edges aren't two or more loops", "op_failed") from error
    faces = list(result.get("faces", []))
    if not faces:
        raise RequestError("the edges aren't two or more loops", "op_failed")
    return {"component": "faces", "items": faces, "loops": loops}


def _bridge_faces(bm, op, prepared):
    positions, faces, sources, weights, like, split, (remove, area, weld, join), basis_name = prepared
    vertices = list(bm.verts)
    references = list(bm.faces)
    # The faces the new ones replace go first, leaving their edges and vertices, so a new face can
    # have the vertices an old one had and new vertices can still take after old ones. What the new
    # faces don't use of them goes at the end.
    looks = [(face.material_index, face.smooth) for face in references]
    if weld:
        # Doubled vertices become one first, so what follows finds one surface. The host names
        # only the vertices that stay from here on.
        _weld(bm, {vertices[drop]: vertices[keep] for drop, keep in weld})
    replaced = [references[index] for index in remove if references[index].is_valid]
    old_edges = list({edge for face in replaced for edge in face.edges})
    old_verts = list({vert for face in replaced for vert in face.verts})
    # An edge that only faces of the rebuilt area met was inside it: its marks go with them. One
    # beside a face that's only cut again is still the area's border and keeps them.
    gone = set(replaced[:area])
    inner = {edge for edge in old_edges if len(edge.link_faces) > 1 and gone.issuperset(edge.link_faces)}
    if replaced:
        bmesh.ops.delete(bm, geom=replaced, context="FACES_ONLY")
    deform = bm.verts.layers.deform.active
    shape_layers = bm.verts.layers.shape
    shapes = shape_layers.values()
    basis = shape_layers.get(basis_name) if basis_name is not None else None
    split_edge = bm.edges[split[0]] if split is not None else None
    # A new vertex that takes after only the two ends of an edge outside the area sits on that
    # edge and cuts it: the pieces keep its marks, as a loop cut's do.
    halves = {}
    for i, (position, indices, fractions) in enumerate(zip(positions, sources, weights)):
        if split_edge is not None and i == split[1]:
            seam, smooth = split_edge.seam, split_edge.smooth
            other, vertex = bmesh.utils.edge_split(split_edge, split_edge.verts[0], 0.5)
            other.seam = split_edge.seam = seam
            other.smooth = split_edge.smooth = smooth
            delta = Vector(position) - (vertex[basis] if basis is not None else vertex.co)
            vertex.co = position
            for shape in shapes:
                vertex[shape] += delta
        else:
            vertex = bm.verts.new(position)
            source = [(vertices[v], float(weight)) for v, weight in zip(indices, fractions) if weight]
            if deform is not None:
                blended = {}
                for origin, fraction in source:
                    for group, weight in origin[deform].items():
                        blended[group] = blended.get(group, 0.0) + fraction * weight
                for group, weight in blended.items():
                    if weight > 0:
                        vertex[deform][group] = weight
            for shape in shapes:
                at = vertex.co.copy()
                for origin, fraction in source:
                    rest = origin[basis] if basis is not None else origin.co
                    at += (origin[shape] - rest) * fraction
                vertex[shape] = at
            ends = list({origin for origin, _ in source})
            if len(ends) == 2:
                cut = bm.edges.get(ends)
                if cut is not None and cut not in inner:
                    halves[vertex] = (cut, set(ends), cut.seam, cut.smooth)
        vertices.append(vertex)
    made = []
    for indices, reference in zip(faces, like):
        corners = [vertices[index] for index in indices]
        new_edges = [
            (edge := bm.edges.get((a, b))) is None or edge in inner
            for a, b in zip(corners, corners[1:] + corners[:1])
        ]
        try:
            face = bm.faces.new(corners)
        except ValueError as error:
            raise RequestError("nothing could be made of those", "op_failed") from error
        if reference != -1:
            face.material_index, face.smooth = looks[reference]
        for i, is_new in enumerate(new_edges):
            if is_new:
                a, b = corners[i], corners[(i + 1) % len(corners)]
                edge = bm.edges.get((a, b))
                edge.seam, edge.smooth = False, True
                for middle, end in ((a, b), (b, a)):
                    half = halves.get(middle)
                    other = halves.get(end)
                    if half is not None and (end in half[1] or (other is not None and other[0] is half[0])):
                        edge.seam, edge.smooth = half[2], half[3]
        made.append(face)
    loose_edges = [edge for edge in old_edges if edge.is_valid and not edge.link_faces]
    if loose_edges:
        bmesh.ops.delete(bm, geom=loose_edges, context="EDGES")
    loose_verts = [vert for vert in old_verts if vert.is_valid and not vert.link_edges]
    if loose_verts:
        bmesh.ops.delete(bm, geom=loose_verts, context="VERTS")
    if join:
        # Each named edge goes and its two faces become one, keeping their UVs and other data.
        between = [bm.edges.get((vertices[a], vertices[b])) for a, b in join]
        between = [edge for edge in dict.fromkeys(between) if edge is not None and len(edge.link_faces) == 2]
        if between:
            joined = bmesh.ops.dissolve_edges(bm, edges=between, use_verts=False, use_face_split=False)
            made.extend(joined.get("region", []))
    return {"component": "faces", "items": made, "loops": 2}


def _extrude(bm, op, prepared):
    mode, face_ids, edge_ids, vertex_ids, offsets, basis_name = prepared
    shapes = bm.verts.layers.shape
    basis = shapes.get(basis_name) if basis_name is not None else None
    shape_layers = shapes.values()

    def move(vertex, offset):
        delta = Vector(offset)
        vertex.co = (vertex[basis] if basis is not None else vertex.co) + delta
        for shape in shape_layers:
            vertex[shape] += delta

    # BMesh copies the slot along with the element's other data. Its position may be shared by
    # several sources, so it can't tell us which one supplied the offset.
    sequence = bm.faces if mode == "faces" else bm.verts
    layers = sequence.layers.int
    origin = layers.new("extrude source")
    sequence.ensure_lookup_table()
    for slot, index in enumerate(face_ids if mode == "faces" else vertex_ids, start=1):
        sequence[index][origin] = slot
    hidden = {face for face in bm.faces if face.hide}

    if mode == "faces":
        faces = [bm.faces[i] for i in face_ids]
        result = bmesh.ops.extrude_discrete_faces(bm, faces=faces)["faces"]
        for face in result:
            offset = offsets[face[origin] - 1]
            for vertex in face.verts:
                move(vertex, offset)
        selected = {"component": "faces", "items": result}
    else:
        vertices = [bm.verts[i] for i in vertex_ids]
        edges = [bm.edges[i] for i in edge_ids]
        if mode == "region":
            faces = [bm.faces[i] for i in face_ids]
            # With the region's edges in its input, Blender removes interior originals where it
            # joins the sides to the rest of the surface. Standalone edges and vertices come too.
            result = bmesh.ops.extrude_face_region(bm, geom=[*faces, *edges, *vertices])["geom"]
            made = [item for item in result if isinstance(item, bmesh.types.BMVert)]
            selected = {"component": "faces", "items": _faces_of(result)}
        elif mode == "edges":
            ends = {vertex for edge in edges for vertex in edge.verts}
            alone = [vertex for vertex in vertices if vertex not in ends]
            result = bmesh.ops.extrude_edge_only(bm, edges=edges)["geom"]
            made = [item for item in result if isinstance(item, bmesh.types.BMVert)]
            if alone:
                made.extend(bmesh.ops.extrude_vert_indiv(bm, verts=alone)["verts"])
            selected = {
                "component": "edges",
                "items": [item for item in result if isinstance(item, bmesh.types.BMEdge)],
            }
        else:
            made = bmesh.ops.extrude_vert_indiv(bm, verts=vertices)["verts"]
            selected = {"component": "vertices", "items": made}
        slots = {vertex[origin] for vertex in made}
        if len(made) != len(vertices) or len(slots) != len(vertices) or 0 in slots:
            raise RequestError("each new vertex needs its own offset", "op_failed")
        for vertex in made:
            move(vertex, offsets[vertex[origin] - 1])
    if hidden:
        for face in bm.faces:
            if face.hide and face not in hidden:
                face.hide = False
    # Removing the layer invalidates Python handles on its domain but leaves the indices alone.
    items = selected["items"]
    selected_seq = {"vertices": bm.verts, "edges": bm.edges, "faces": bm.faces}[selected["component"]]
    selected_seq.index_update()
    indices = [item.index for item in items]
    layers.remove(origin)
    selected_seq.ensure_lookup_table()
    selected["items"] = [selected_seq[index] for index in indices]
    return selected


def _make_face(bm, op, indices):
    """Blender's New Edge/Face from Vertices: an edge between two vertices, a face from three or
    more, or from edges that outline one. Vertices bring the edges between them along, as selecting
    them does."""
    if op["component"] == "edges":
        edges = [bm.edges[i] for i in indices.tolist()]
        verts = list(dict.fromkeys(v for e in edges for v in e.verts))
    else:
        verts = [bm.verts[i] for i in indices.tolist()]
        chosen = set(verts)
        edges = list(
            dict.fromkeys(
                e for v in verts for e in v.link_edges if e.other_vert(v) in chosen
            )
        )
    try:
        result = bmesh.ops.contextual_create(bm, geom=[*verts, *edges], mat_nr=0, use_smooth=False)
    except Exception as error:
        raise RequestError("nothing could be made of those", "op_failed") from error
    faces = list(result.get("faces", []))
    made = list(result.get("edges", []))
    if not faces and not made:
        raise RequestError("nothing could be made of those", "op_failed")
    for face in faces:
        # A new face takes the material and shading of a face beside it, as in edit mode.
        beside = next((f for e in face.edges for f in e.link_faces if f is not face), None)
        if beside is not None:
            face.material_index = beside.material_index
            face.smooth = beside.smooth
    if faces:
        return {"component": "faces", "items": faces}
    return {"component": "edges", "items": made}


def _fill(bm, op, indices):
    """Blender's Fill with Beauty on: triangles across the holes the edges outline."""
    edges = [bm.edges[i] for i in indices.tolist()]
    beside = next((f for e in edges for f in e.link_faces), None)
    try:
        result = bmesh.ops.triangle_fill(bm, use_beauty=True, use_dissolve=False, edges=edges)
    except Exception as error:
        raise RequestError("the edges don't outline a hole", "op_failed") from error
    faces = _faces_of(result.get("geom", []))
    if not faces:
        raise RequestError("the edges don't outline a hole", "op_failed")
    if beside is not None:
        for face in faces:
            face.material_index = beside.material_index
            face.smooth = beside.smooth
    return {"component": "faces", "items": faces}


_MAKE = {
    "bridge": _bridge,
    "bridge_faces": _bridge_faces,
    "extrude": _extrude,
    "make_face": _make_face,
    "fill": _fill,
    "loop_cut": _loop_cut,
    "subdivide": _subdivide,
    "knife": _knife_cut,
    "merge": _merge,
    "merge_by_distance": _merge_by_distance,
    "delete": _delete,
    "dissolve": _dissolve,
}
# How many merged vertices an answer says the place of, so an agent can follow them.
MAX_PAIRS = 1000


def apply(mesh, op: dict, prepared) -> dict:
    """Makes one edit on a mesh. Nothing changes unless it all worked. Returns what to report."""
    bm = bmesh.new()
    try:
        bm.from_mesh(mesh)
        for seq in (bm.verts, bm.edges, bm.faces):
            seq.ensure_lookup_table()
        before = (len(bm.verts), len(bm.edges), len(bm.faces))
        had_hidden_faces = mesh.attributes.get(".hide_poly") is not None
        made = _MAKE[op["op"]](bm, op, prepared)
        for seq in (bm.verts, bm.edges, bm.faces):
            seq.index_update()
        items = [item.index for item in made["items"] if item.is_valid]
        report = {
            "object": op["object"],
            "counts": {"vertices": len(bm.verts), "edges": len(bm.edges), "faces": len(bm.faces)},
            "added": {
                "vertices": len(bm.verts) - before[0],
                "edges": len(bm.edges) - before[1],
                "faces": len(bm.faces) - before[2],
            },
        }
        if len(items) <= MAX_REPORTED:
            report["select"] = {"component": made["component"], "indices": sorted(set(items))}
        if "loops" in made:
            report["loops"] = made["loops"]
        if "merged" in made:
            # Each merged vertex, by its old index, and the vertex it's part of now.
            report["merged"] = made["merged"]
            report["merged_into"] = [[old, v.index] for old, v in made["pairs"][:MAX_PAIRS]]
        bm.to_mesh(mesh)
    finally:
        bm.free()
    if had_hidden_faces:
        faces = _get(mesh.polygons, "hide", len(mesh.polygons), dtype=bool)
        _write_hide(mesh.polygons, faces)
        _flush_face_hide(mesh, faces)
    mesh.update()
    return report
