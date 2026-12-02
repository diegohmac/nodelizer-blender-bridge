# Bridge protocol, version 2

How the add-on and the host app (Nodelizer) talk. Large data never goes over the socket: models
travel as files in the session folder, and the socket only says when to look.

## Session folder

The host creates a folder named `session-<uuid>` and starts Blender with:

| Variable | Value |
| --- | --- |
| `NODELIZER_BRIDGE_SESSION` | Absolute path of the session folder |
| `NODELIZER_BRIDGE_PORT` | TCP port the host listens on, on `127.0.0.1` |
| `NODELIZER_BRIDGE_TOKEN` | Random token for this session, 32 to 128 URL-safe characters |

The add-on removes the token from its environment once read. It's never written to a file.

### session.json (written by the host)

```json
{
  "schema": 2,
  "sessionId": "<uuid, same as the folder name>",
  "projectName": "Knight",
  "nodeName": "Hero scene",
  "format": "glb",
  "blend": "/absolute/path/to/project/blender/hero-scene.blend",
  "imports": [
    { "input": "<node id>", "name": "Hero", "file": "input-1.glb" },
    { "input": "<node id>", "name": "Sword", "file": "input-2.fbx" }
  ],
  "frame": true
}
```

- `format` is `glb` or `fbx`: what the bridge exports back.
- `blend` must be absolute, end in `.blend` and sit in a folder named `blender`.
- `imports` are the models to bring in this time, at most 16. `input` is the host's id for the
  model (letters, digits, `-` and `_`), `name` names its collection, and `file` is
  `input-<n>.<glb|fbx|obj>` inside the session folder. An OBJ that comes with its .mtl and
  textures is unpacked into a folder instead, and `file` names its OBJ, like `input-1/model.obj`,
  at most three folders further down (bridge 2.1.0 and later). Each model's collection carries a
  `nodelizer_input` property with its id, so a later session can replace just that one. An empty
  list opens the scene as it is.
- `frame` is true when the `.blend` was just made, so the view fits its models once.

The host may add fields the bridge ignores, such as `projectId`, `nodeId`, `status` and
timestamps. It never puts credentials in this file.

### Files the bridge writes

| File | When |
| --- | --- |
| `result.glb` or `result.fbx` | After each export. Written to a `.partial` name and moved into place. |
| `result.json` | After each export, atomically. |
| `blender.lock` | Every 15 seconds while Blender has the session open: `{"pid": 123, "at": <unix seconds>}`. Removed on exit. |

`result.json`:

```json
{
  "schema": 1,
  "sessionId": "<uuid>",
  "result": "result.glb",
  "format": "glb",
  "sha256": "<hex>",
  "kind": "return",
  "exportedAt": "2026-10-06T12:00:00Z"
}
```

`kind` is `return` for Send Back and `sync` for a save in Blender or a host `EXPORT`. The host checks the file
against `sha256` before using it, so a half-written result is never taken.

## Socket

One JSON object per line (`\n`), UTF-8, at most 64 KiB per line. The bridge connects to
`127.0.0.1:<port>` and speaks first.

### Bridge to host

| Message | Meaning |
| --- | --- |
| `{"type":"HELLO","protocol":2,"sessionId","token","bridgeVersion","blenderVersion"}` | First line on every connection. |
| `{"type":"SESSION_READY","sessionId"}` | The session's `.blend` is open. |
| `{"type":"ASSET_CHANGED","sessionId","result":"result.glb"}` | Saved in Blender: a new result is in the folder. |
| `{"type":"RETURN_TO_APP","sessionId","result":"result.glb"}` | Send Back: a new result, bring the host forward; Blender closes next. |
| `{"type":"OPEN_APP","sessionId"}` | Bring the host forward. |
| `{"type":"FAILED","sessionId","stage":"import" \| "export" \| "save"}` | Something the person asked for failed. No details or paths. |

`result` is only ever `result.glb` or `result.fbx`.

### Host to bridge

| Message | Meaning |
| --- | --- |
| `{"type":"WELCOME","protocol":2}` | The hello was accepted. |
| `{"type":"REJECTED","reason":"protocol"}` | The bridge speaks another protocol version and needs updating. |
| `{"type":"EXPORT","format":"GLB" \| "FBX"}` | Export now, as after a save. Ignored unless it's the session's format. |
| `{"type":"PING"}` | Nothing; checks the connection. |

A wrong token gets no answer: the host just closes the connection. Any other message, or any
other field, is dropped by both sides. There is no message that runs code.

## The prepare command

```sh
blender --background --addons bl_ext.user_default.nodelizer_bridge \
  --command nodelizer_prepare <session folder>
```

Opens `blend`, or starts an empty scene when there's none, then brings in each model under
`imports`: the collection tagged with its id is removed with its objects, and the model is
imported into a new collection named `name` and tagged. A texture or other file a model names
outside the session folder is left out, whatever path the model gives it, unless a file of the same
name, in any case, is among the model's own files (an OBJ's unpacked folder), which is used
instead. One it names but came without stays missing rather than failing the import. Then it drops data nothing uses any
more, packs textures into the file and saves `blend`. glTF files are imported with bones pointing at
their children and without bone shapes. The host keeps a copy of an existing `.blend` before
asking for an update.

| Exit code | Meaning |
| --- | --- |
| 0 | Done |
| 2 | The session folder or session.json is wrong |
| 4 | A model couldn't be imported |
| 5 | The `.blend` couldn't be saved |

## The convert command

```sh
blender --background --addons bl_ext.user_default.nodelizer_bridge \
  --command nodelizer_convert <job folder>
```

Saves one model in another format, with no window and no socket. The host makes a folder named
`convert-<uuid>` holding the model and `job.json`:

```json
{ "schema": 1, "input": "input.glb", "format": "obj" }
```

- `input` is `input.<glb|fbx|obj|stl|usdz>`, or the OBJ of a bundle unpacked into `input/`, like
  `input/model.obj`, at most three folders further down.
- `format` is `glb`, `fbx`, `obj`, `stl` or `usdz`.

The model comes into an empty scene and goes out as `result.<format>`. An OBJ goes out with its
.mtl and its textures, packed or not, zipped together into `result.zip`. Nothing is read or
written outside the job folder: a texture a model names outside it is left out, or comes from a
file of the same name among the model's own files when there is one. Added in bridge 2.1.0; the protocol didn't change.

| Exit code | Meaning |
| --- | --- |
| 0 | Done |
| 2 | The job folder or job.json is wrong |
| 4 | The model couldn't be imported |
| 6 | The model couldn't be exported |

## The bake maps command

```sh
blender --background --addons bl_ext.user_default.nodelizer_bridge \
  --command nodelizer_bake_maps <job folder>
```

Saves one model again in its own format with other maps on its materials, with no window and no
socket. The host makes a folder named `bake-<uuid>` holding the model, the images to put on it and
`job.json`:

```json
{
  "schema": 1,
  "input": "input.glb",
  "repeat": 4,
  "maps": {
    "color": { "op": "adjust", "strength": 0.5 },
    "normal": { "op": "remove" },
    "roughness": { "op": "replace", "image": "orm.png", "channel": "g", "strength": 1 },
    "height": { "op": "replace", "image": "height.png", "strength": 1, "display": "bump" }
  }
}
```

- `input` is `input.<glb|fbx|obj>`, or the OBJ of a bundle unpacked into `input/`, as for convert.
  The result is in the same format: `result.glb`, `result.fbx`, or for an OBJ `result.zip` with
  its .mtl and textures.
- `maps` has at most one entry for each of `color`, `normal`, `roughness`, `metalness`, `emissive`,
  `occlusion` and `height`. One left out is `keep`. Every material of the model gets the same:
  - `keep`: as the file has it.
  - `adjust`: the file's own map, with the material's factor multiplied by `strength`.
  - `replace`: the image `image` (a `.png`, `.jpg` or `.jpeg` in the job folder) instead. Where a
    material had no map there, the map drives the value fully before `strength` multiplies it:
    roughness and metallic 1, emission white at 1. Otherwise the material's own factor times
    `strength`.
  - `remove`: no map, with the factor as the file has it.
- `strength` is from 0 to 10, 1 when left out. `adjust` and `replace` take it.
- `channel` says which color of a roughness, metallic or occlusion image holds the map: `r`, `g`,
  `b` or `gray`. A GLB takes any of them; FBX and OBJ hold one gray image per map, so only `gray`.
- `display` is `bump` or `displacement`, for `height` only.
- `sizes`, for a roughness, metallic or occlusion `replace` only, names an image per size,
  `{ "8x8": "roughness-1.png" }`, in place of `image` for each material whose map packed with this
  one is that size: a GLB's packed map at each material's own size, so Blender never scales a map
  the material keeps. Sizes, not material names, since names can be missing or shared. At most 64.
- `repeat` repeats every texture of every material that many times, from more than 0 to 64. The
  file's own texture scale is replaced and its offset kept.
- `plain`, optional, is the look a mesh with no material gets, so the maps have somewhere to go:
  `{ "color": [1, 1, 1], "roughness": 0.6, "metalness": 0 }`, each from 0 to 1. Such a mesh, like an
  OBJ that came without an .mtl, gets one Principled BSDF named `Material` in that look, and an OBJ
  goes out as `result.zip` with the .mtl it now has. An OBJ that came without normals goes out
  without them too.

The cutout a base color image makes follows the image through whatever glTF's importer puts
between it and Alpha (its factor, its mask, a vertex color's alpha): a replaced image's alpha takes
its place, and a hidden image leaves the factor and any vertex alpha. glTF holds no mask without a
map, so a hidden masked image leaves the material opaque or clear against its cutoff, as Blender's
importer makes such a material. An FBX keeps the link Blender's importer makes from a color image's
alpha to Alpha, whether the image's alpha cuts it out or is opaque, and its exporter writes it back
as a transparency texture of that image. An OBJ's `mtllib` is read as Blender reads it, and every
factor its .mtl gives beside a map stays, the kept maps' too.

Colors multiply as light. A GLB holds its factors as they are; FBX and OBJ readers take colors as
sRGB, so their factor is decoded, multiplied and encoded again. An OBJ's `Ke` carries the glow's
strength in its color, past 1 for a glow brighter than white.

What Blender 5.2.3's exporters hold:

| | GLB | FBX | OBJ |
| --- | --- | --- | --- |
| Maps | color, normal, roughness and metallic packed in one image, emissive, occlusion | color, normal, roughness and metallic (named `Roughness.*` and `Metallic.*`), emissive | color (`map_Kd`), normal (`map_Bump`), roughness (`map_Pr`), metallic (`map_Pm`), emissive (`map_Ke`) |
| Factors beside a map | all, each at most 1 except normal and emission strength | color, emission (`EmissiveFactor`); no roughness or metallic factor, and Blender writes a normal map's strength as `BumpFactor`, which readers take for a bump map's | all: Blender writes only `-bm`, so the bridge adds `Kd`, `Ke`, `Pr` and `Pm` beside the maps itself |
| Repeat | `KHR_texture_transform` | not written: Blender writes Scaling as 1 / repeat and other readers take it as the repeat, so the file keeps its own and `changed` names Repeat | `-s` on every map |
| Rig | bones, every influence a vertex has, every clip | bones, every influence, every clip, each take under the name it came in with | none |

When done, the bridge writes `result.json`:

```json
{
  "schema": 1,
  "file": "result.glb",
  "left_out": ["height"],
  "changed": [{ "channel": "metalness", "setting": "strength" }],
  "materials": 2
}
```

- `left_out`: maps the job asked to `adjust` or `replace` that the format can't hold, in the order
  above. The rest is baked without them.
- `changed`: a map written without a setting it asked for, as `strength` (a factor past what the
  format holds, or none beside a map) or `repeat`. The map is written at the closest setting the
  format holds.
- `materials`: how many materials got the maps. Materials without a Principled BSDF are left as
  they are.

Nothing is read or written outside the job folder, as for convert. Added in bridge 2.20.0; the
protocol didn't change.

| Exit code | Meaning |
| --- | --- |
| 0 | Done |
| 2 | The job folder or job.json is wrong |
| 4 | The model couldn't be imported |
| 6 | The maps couldn't be applied, or the model couldn't be exported |

## The worker

```sh
blender --background --addons bl_ext.user_default.nodelizer_bridge --command nodelizer_worker
```

A Blender that stays open with no window, holding one scene at a time for the host's own 3D
editor (Nodelizer's Model Edit node). It talks over its own stdin and stdout, so there's no port
or token: only the process that started it can reach it. It stops when its stdin closes. Added in
bridge 2.2.0; the socket protocol didn't change.

### Lines

The host writes one JSON object per line on stdin, at most 4 MiB. The worker answers on stdout,
one JSON object per line starting with `@nlz ` (and preceded by a newline), since Blender prints
its own lines there too. Anything else on stdout is Blender's.

Its first line is `{"type":"ready","protocol":1,"bridgeVersion","blenderVersion","features"}`, where
`features` lists what this bridge can do beyond its version's steps, such as `"clips"` and
`"clip_edits"`. Then:

| Host | Worker |
| --- | --- |
| `{"id","type":"run","steps":[...]}` | `{"id","ok":true,"results":[...],"key","seconds"}` or `{"id","ok":false,"step","code","message","key","index"?}` |
| `{"id","type":"ping"}` | `{"id","ok":true,"key"}` |
| `{"id","type":"quit"}` | `{"id","ok":true}`, then it exits |

`id` is 1 to 64 letters, digits, `-` and `_`. While a long step runs the worker may send
`{"type":"progress","id","stage":"import"|"load"}` (`import` for `assemble` and `assemble_parts`
too). `key` is the host's name for the scene the
worker holds after the request, or null when it holds none.

### Steps

A `run` request is 1 to 16 steps, run in order until one fails. Every path must be absolute,
plain (no `..`) and inside a folder named `blender`. Object ids the host gives are 12 lowercase
hex characters, each given once in a step, and names 1 to 63 bytes. Parts and copies have no
limit in number beyond the line's 4 MiB.

| Step | Fields | What it does |
| --- | --- | --- |
| `load` | `key`, `blend` (a .blend, or null for an empty scene), `replay` (lists of edits) | Opens the .blend, puts its clips in the clip layout (see Clips) and applies each list of edits in turn. |
| `import` | `key`, `source`: `input.<glb\|fbx\|obj\|stl\|usdz>`, or the OBJ of a bundle unpacked into `input/`, at most three folders further down, in a folder inside a project's `blender` folder, `clipNames` (optional) | Brings a model into an empty scene at 24 frames a second, puts its clips in the clip layout (see Clips), packs its textures and gives every object a new id. Textures may only come from the folder holding `input`; any other file the model names is left out, or, for a texture, taken from a file of the same name in `input/` when there is one. |
| `add` | `from`, `to`, `source` (placed as for `import`), `clipNames` (optional) | Brings a model into the scene held as `from`, beside what's there: its objects and clips come in as `import` brings them, where its file puts them, each with a new id, and nothing already in the scene changes. Names Blender has taken get its usual suffix (`Body.001`). Refused unless `from` is the one held. Answers `{"key", "objects"}`, the ids made. |
| `assemble` | `key`, `parts` (`{"id","name","source"}`, `source` placed as for `import`), `copies` (`{"id","name","of"}`, optional) | Empties the scene and builds it from parts, for the host's Assemble node: each part's model comes in as `import` brings one in, with its textures kept to its own folder, and its meshes are joined into one mesh object with their transforms applied into the mesh, the origin moved to the middle of its bounds, at the origin with no rotation (quaternion mode) and a scale of 1, named `name` (and its mesh too) with the id `id`. Each copy is a linked duplicate of the part `of` names, sharing its mesh, at rest, with its own name and id. Answers `{"key", "objects"}`, the ids made. |
| `assemble_parts` | `from`, `to`, `parts`, `copies` (at least one part or copy) | Adds parts and copies to the scene held as `from`, as `assemble` makes them, and leaves every other object as it is. A part whose id the scene has keeps its object and transform, and it and every object sharing its mesh take the new mesh; a copy whose id the scene has takes its source's mesh and keeps its transform. A copy may name any mesh object in the scene. Refused unless `from` is the one held. |
| `apply` | `from`, `to`, `ops` | Applies edits to the scene held as `from`; refused unless that's the one held. |
| `save` | `blend` | Saves a copy of the scene there, the file written under another name first, with no `.blend1` backup. |
| `snapshot` | `folder`, `name` (`r<n>`), `appearance` (`"export"`, a SHA-256 to keep, or null) | Writes `<name>.json`, the mesh files it names that aren't there yet, and with `"export"`, the appearance GLB. |
| `export` | `path`, `format` (`glb` or `fbx`), `objects` (optional: 1 to 20,000 ids, each once) | Exports the scene with one animation (GLB) or take (FBX) per clip, as Clips describes, and otherwise as the bridge's own exports do, or with `objects` only those, with everything under them and the objects their modifiers work with (a mesh's armature, a Shrinkwrap's target), though not what else hangs under those. The selection is as it was afterwards. An object whose scale turns it inside out (a negative determinant, like a mirrored copy) goes out as real geometry: a copy of its mesh with the mirroring applied and its faces turned to face out again, made for the export only, so the file holds no negative scale and the scene keeps its links. |

`clipNames` is an object of at most 5,000 entries, each key and value a string of 1 to 255 characters
with no NUL. A clip that arrives with a name it has as a key is called by that key's value, like a
catalog's name for its clip ids. Anything else in it refuses the step.

When a step fails after the scene changed, the worker drops the scene (`key` null), so a half made
edit is never saved by a later request. Edits refused before anything changed (`not_loaded`,
`op_invalid`, `op_unsupported`) leave it as it was.

`apply` answers `{"key", "changed", "reports"}`: the ids of the objects the edits changed, and for
each edit, null or, for a change of topology, an unwrap or a pack, what it did (see below).

| Code | Meaning |
| --- | --- |
| `bad_request` | The line or a step didn't check out. |
| `not_loaded` | `apply` named a scene the worker doesn't hold. |
| `op_invalid` | An edit is malformed or names an object the scene doesn't have; `index` says which. |
| `op_unsupported` | A change of topology on a mesh with a modifier that keeps data per vertex; `message` is the modifier's name as Blender shows it. |
| `op_failed` | A change of topology that checked out couldn't be made, like a knife cut crossing itself inside a face. The scene is dropped. |
| `load_failed`, `replay_failed` | The .blend couldn't be opened, or its edits replayed. |
| `import_failed` | The model couldn't be brought in, or for `assemble` and `assemble_parts` a part, a part with no mesh, or a copy of an object the scene doesn't have; `index` says which, counting the parts and then the copies. |
| `save_failed`, `snapshot_failed`, `export_failed` | Writing failed. |
| `internal` | Anything else. |

### Edits

There's no edit that runs code. Two move things:

```json
{"op": "set_transform", "object": "1b8208f6608e", "location": [0, 0, 1], "rotation": [1, 0, 0, 0], "scale": [1, 1, 1]}
```

`object` is the object's id. `location`, `rotation` (a quaternion, w first, normalized by the
worker) and `scale` are its own values, relative to its parent and without its delta transform;
each is optional, but one is needed. The rotation is written in the object's own rotation mode,
taking the Euler angles nearest the current ones. Numbers must be finite and within 10⁷.

```json
{"op": "set_visible", "object": "1b8208f6608e", "visible": false}
```

Hides an object in the scene, as Blender's eye does, or shows it again. A hidden object is still
part of the scene: it's edited like any other, and exports take it, whole scene or by `objects`.
Snapshots say `"visible": false` for it.

```json
{"op": "set_vertices", "object": "2a520b2b8f0b", "count": 2, "data": "<sha256>", "file": "/…/blender/.edits/<scene>/ops/<sha256>.bin"}
```

Moves some of a mesh object's vertices to new places in its own space, in the mesh's rest state.
`file` is in the mesh file's layout (below) with header `{"kind": "vertices", "counts":
{"vertices": count}}` and two arrays: `indices` (u32, strictly increasing) and `positions` (f32, 3
per vertex). `data` is the file's SHA-256, which the worker checks, as it checks that every index is
a vertex of the mesh and every number is finite and within 10⁷. With shape keys, Blender evaluates
the basis key rather than the vertices, so the basis moves too and keys relative to it move by the
same amount, as leaving edit mode does in Blender. Every object using the mesh changes with it, and
`changed` lists them all. UVs, materials, vertex groups, seams and sharp edges stay as they were; a
moved mesh gets a new mesh file in the next snapshot.

The rest change a mesh's topology: which vertices, edges and faces it has. They work on the mesh
in its rest state with BMesh, as edit mode does, and write it back only once the edit worked. Each
has to be the last edit of its mesh in a list (anything after it would name components of a mesh
it can't know yet), and none is made on a mesh whose objects have a Multires, Hook, Surface
Deform, Mesh Deform or Laplacian Deform modifier, or a bound Corrective Smooth (`op_unsupported`).
Edits over a set of components name a file in the mesh file's layout with header `{"kind":
"components", "component": "vertices" | "edges" | "faces", "counts": {"items": count}}` and one
array, `indices` (u32, strictly increasing), checked like a vertex file: `count`, `data` (its
SHA-256) and `file`.

```json
{"op": "loop_cut", "object": "…", "edges": [12, 9, 4, 1], "cuts": 2, "factor": 0.25}
```

`edges` is a ring, in order: each two are opposite sides of the quad between them, and when the
last and the first are too, through a quad the ring hasn't used, it closes. The first edge runs from
its first vertex, each next one from the corner next to the previous one's start across their quad.
Cut k of `cuts` (1 to 64) sits at `(k + factor) / (cuts + 1)` along each edge, `factor` strictly
between -1 and 1; the cuts are joined across each quad. A ring that closes the other way round, like
a Möbius strip, joins its last cuts to the first in reverse.

```json
{"op": "knife", "object": "…", "points": [{"vertex": 3}, {"face": 7, "at": [0.1, 0.2, 0]}, {"edge": 9, "factor": 0.5}], "faces": [7, 7]}
```

A cut along `points`: a vertex, a place along an edge (from its first vertex, strictly inside), or a
place inside a face in the object's own space. `faces[i]` is the face the part from point i to i+1
crosses, which has to hold both. Parts from a vertex or edge to a vertex or edge, through any face
points between them, split their face; parts ending inside a face cut nothing.

```json
{"op": "subdivide", "object": "…", "count": 4, "data": "<sha256>", "file": "…", "cuts": 1}
{"op": "merge", "object": "…", "count": 3, "data": "<sha256>", "file": "…", "at": "vertex", "vertex": 7}
{"op": "merge_by_distance", "object": "…", "count": 8, "data": "<sha256>", "file": "…", "distance": 0.0001}
{"op": "delete", "object": "…", "component": "faces", "count": 2, "data": "<sha256>", "file": "…"}
{"op": "dissolve", "object": "…", "component": "edges", "count": 2, "data": "<sha256>", "file": "…"}
```

- `subdivide` splits the edges into `cuts + 1` equal parts and fills between them as Blender's
  Subdivide does (grid fill, straight cuts).
- `merge` welds the vertices into one: at their `center`, each connected group at its own center
  (`collapse`), or onto `vertex`, one of them. The vertex that stays is the lowest numbered, or
  `vertex`.
- `merge_by_distance` goes through the vertices in order: each one not merged yet takes every other
  one not merged yet within `distance` of it (in the object's space, at most that far) and stays
  where it is. Only vertices of the set merge.
- `delete` removes the components and what's built on them; `dissolve` removes them and joins what
  was around them (Blender's defaults: vertices without splitting faces, edges taking their
  vertices along, faces keeping theirs).

New data follows BMesh's interpolation, as in edit mode: a vertex made on an edge takes UVs, vertex
group weights and shape key places in proportion along it, and the halves of a split edge keep its
seam and sharp marks; a vertex made inside a face takes them from the face's corners; new edges
across faces are neither seams nor sharp. A merged vertex keeps its own weights, every face corner
keeps its UVs, and at a center it sits at the middle of the merged vertices in every shape key too;
an edge merged onto another is a seam, or sharp, when either was. Loop cuts, knife cuts and
subdivisions keep the numbers of what was there and add new components after; the others number
what's left again, in order.

Each change of topology reports:

```json
{"object": "…", "counts": {"vertices": 46, "edges": 85, "faces": 40}, "added": {"vertices": 10, "edges": 25, "faces": 15},
 "select": {"component": "edges", "indices": [60, 61]}, "merged": 2, "merged_into": [[1, 0], [7, 0]]}
```

`select` is what the editor selects afterwards: a loop cut's new loops, a knife cut's new edges,
subdivided edges with what's between them, merged vertices, a dissolve's joined faces, nothing after
a delete. It's left out past 2,000,000. Merges say how many vertices went and, for the first 1,000,
which vertex each became.

Three more are changes of topology over a set of edges or vertices:

```json
{"op": "bridge", "object": "…", "count": 16, "data": "<sha256>", "file": "…"}
{"op": "fill", "object": "…", "count": 8, "data": "<sha256>", "file": "…"}
{"op": "make_face", "object": "…", "count": 4, "data": "<sha256>", "file": "…", "component": "vertices"}
```

- `bridge` is Blender's Bridge Edge Loops with its defaults: faces between two or more loops of
  edges, each loop joined to the next. Its report adds `loops`, how many runs of edges it was given.
- `fill` is Blender's Fill with Beauty on: triangles across the holes the edges outline.
- `make_face` is Blender's New Edge/Face from Vertices, over `vertices` (which bring the edges
  between them along, as selecting them does) or `edges`: an edge between two vertices, a face from
  three or more, or from edges that outline one.

New faces take the material and shading of a face beside them, and each reports the faces (or the
edge) it made in `select`. One that makes nothing, like a bridge of edges that aren't two loops,
fails with `op_failed`.

`bridge_faces` builds a bridge from faces the host has already worked out:

```json
{"op": "bridge_faces", "object": "…", "count": 16, "data": "<sha256>", "file": "…"}
```

`count` is the number of new faces. The file uses the mesh layout with `kind: "bridge"` and
`counts: { vertices, faces }`. `vertices` counts only the new vertices.

| Name | Type | Length | What |
| --- | --- | --- | --- |
| `positions` | f32 | 3 × vertices | New vertex positions in the object's own space |
| `faceStart` | u32 | faces + 1 | Where each face's corners start, with the total at the end |
| `faceVertex` | u32 | Corner count | Vertices in face order, numbering new ones after the mesh's existing vertices |
| `sourceVertices` | u32 | 4 × vertices | Which existing vertices each new vertex takes after |
| `sourceWeights` | f32 | 4 × vertices | How much each source contributes, summing to 1 |
| `like` | u32 | faces | An existing face to copy material and shading from, or `0xffffffff` |
| `remove` | u32 | Any, optional | Existing faces the new ones take the place of |
| `weld` | u32 | 2 × pairs, optional | Pairs of existing vertices: the first merges into the second before anything else |
| `join` | u32 | 2 × pairs, optional | Edges by their two ends: each goes and its two faces become one, last of all |

Source weights blend vertex group weights and shape key offsets from the basis. An optional
`split: { edge, vertex }` in the header makes the given new vertex by splitting an existing edge
at its middle. Blender blends the split vertex's data and keeps the seam and sharp marks on both
halves. New faces keep their given winding and have default UVs. The report has `loops: 2` and
selects the faces it made. An invalid or duplicate face leaves the mesh unchanged.

`extrude` takes a selection and offsets in the object's own space.

```json
{"op": "extrude", "object": "…", "count": 1, "data": "<sha256>", "file": "…"}
```

`count` is the number of faces, or edges if there are no faces, or vertices if there are neither.
The file uses the mesh layout with `kind: "extrude"`, a `mode`, and `counts: { faces, edges,
vertices }`. The `faces`, `edges` and `vertices` arrays are u32 indices, each in increasing order
and listed once. A face takes all its edges and vertices along, and an edge takes both its ends.
The `offsets` array is f32, three finite values per listed vertex, or per listed face in `faces`
mode.

- `region` extrudes selected face regions with sides on their boundaries. Any other listed edges
  and vertices extrude along with them. Its report selects the moved faces.
- `edges` extrudes edges into faces and trails an edge from any listed vertex beyond those edges.
  Its report selects the far edges.
- `vertices` trails an edge from each vertex. Its report selects the moved vertices.
- `faces` extrudes each face independently and offsets all its corners by the same amount.
  Its report selects the moved faces.

Blender extrudes the mesh in its rest state, carrying weights, UVs, materials and shading with it.
Each new vertex moves by the same amount in every shape key. Existing faces that remain keep
their hide flags, and the faces made by extrusion are shown.

`apply_transform` bakes scale, and optionally rotation, into a mesh or armature. Location and child world transforms stay in place. It writes changed mesh data without renumbering vertices, edges or faces.

```json
{"op": "apply_transform", "object": "…", "rotation": false}
```

Objects sharing data are refused with `apply_shared_data`. An evenly scaled armature keeps its animated movement. An unevenly scaled armature is refused with `apply_uneven_rig` unless `uneven: true` is included. The rest pose is preserved in that case, and poses and animations can change. Replay uses the same operation, including `uneven` if supplied.

`set_shading` shades a mesh smooth by angle or flat, as Blender's Shade Smooth by Angle and Shade Flat do.

```json
{"op": "set_shading", "object": "…", "smooth": true, "angle": 30}
{"op": "set_shading", "object": "…", "smooth": false}
```

With `smooth: true`, every face is set smooth and every edge whose faces meet at more than `angle`
(degrees, 0 to 180) is marked sharp. Edges already marked sharp stay sharp, as with Blender's
`keep_sharp_edges`, so a larger angle never clears a mark. The angle is kept on the mesh as the
custom property `nodelizer_smooth_angle`. With `smooth: false`, which takes no angle, every face is
set flat; sharp marks and the kept angle stay. The edit acts on the mesh, so every object using it
changes and `changed` lists them all. It names no components, so it may follow a change of topology
on the same mesh. The mesh gets a new mesh file, since its shading normals change.

`hide_faces` sets or clears the visibility flags of selected faces.

```json
{"op": "hide_faces", "object": "…", "hidden": true, "count": 2, "data": "<sha256>", "file": "…"}
```

The file is a components file whose `component` is `faces`. The edit sets or clears those face
flags without renumbering anything. An edge or vertex is hidden when a face uses it and every face
using it is hidden. Hidden components are deselected. The snapshot's `faceHide` array records the
result.

Three change which objects the scene has, or make an object's mesh anew:

```json
{"op": "join", "object": "…", "objects": ["…", "…"]}
{"op": "separate", "object": "…", "mode": "selection", "seed": "0123456789ab", "component": "faces", "count": 12, "data": "<sha256>", "file": "…"}
{"op": "separate", "object": "…", "mode": "loose", "seed": "0123456789ab"}
{"op": "remesh", "object": "…", "voxel_size": 0.02}
{"op": "rebuild_quads", "object": "…", "mode": "faces", "faces": 20000, "tolerance": 0.01, "sharp": true, "symmetric": false}
```

- `join` is Blender's Join: the mesh objects in `objects` (1 to 1,000, each once, never `object`
  itself) become part of `object`, which keeps its name, id, transform and modifiers. No vertices
  are merged; materials, UV layers and vertex groups are matched by name. The objects joined in
  leave the scene, and their children are parented to `object`, staying where they are. A mesh
  `object` shares with other objects is copied first, so they keep theirs. Its report adds
  `removed`, the ids that left.
- `separate` is Blender's Separate. With `mode: "selection"` the components in the file, with what
  they wholly hold (vertices take the edges and faces between them, edges their vertices and the
  faces they outline, faces their edges and vertices), leave for one new object; edges and vertices
  still used by what stays are in both. With `mode: "loose"` every piece joined by no edge to the
  rest becomes an object, in the order of its lowest vertex, except the piece holding the first
  vertex, which stays. A new object is a copy of the object (transform, collections, materials,
  vertex groups, modifiers) named by Blender, like `Body.001`. Its id is the first 12 hex digits of
  SHA-1 of `<seed>:<n>`, n from 0, hashed again while taken, so replaying the edit makes the same
  ids. The whole mesh (`op_invalid`), a mesh of one piece (`op_invalid`) and more than 1,000 new
  objects (`op_invalid`) are refused. Its report adds `created`: each new object's `id`, `name` and
  `counts`.
- `rebuild_quads` (since Bridge 2.19.0) creates a separate object and hides the source. `mode` is `shape` or `faces`.
  Only `faces` takes a positive integer `faces`. Both take `tolerance` (one of 0.005, 0.01, 0.02
  and 0.05), and the booleans `sharp` and `symmetric`. The edit is last on its source object. The
  host saves its revision as a full copy. The ready reply advertises this edit in `features`, and
  a progress message uses `stage: "rebuild"` and the current target `faces`. The report gives the
  new object in `created` and the source, mode, tolerance, source face count, quad count, miss as
  a fraction and distance, limit result, wrap flag and attempt timings in `rebuild`.
  `distance` and `fraction` measure the furthest result sample from the source either before
  or after projection. The separate `lost` object gives the `p99` and `max` distances from the
  source to the finished surface, in scene units. `welded` and `discardedPieces` record repairs
  on the working copy when used. `closedOpenings` and `addedTriangles` count small openings
  that were filled and triangles added to close them. `openingsLeft` counts small new
  openings still present after repair. The source outline is excluded.
  `sharpFallback` is true when the kept result needed a retry without sharp edges. Each attempt
  records whether it used `sharp`. In Shape mode, `searchEnd` is `fit`, `face_cap` or `time`.
  When time governs the choice, `budgetSeconds` gives the search budget.
  `wrapCause` is `pieces`, `edges` or `result` when a wrap is used. For `pieces`, `pieces`
  gives the number of separate surface pieces in the source. The `wrap` report records the
  chosen voxel resolution in `cells`, its sampled `miss` in scene units, and elapsed `seconds`.
  The new object snapshot also carries the result as `rebuiltQuads`. Its mesh file has `rebuildMiss`, an
  optional f32 array with the maximum sampled miss assigned to each vertex.

- `remesh` is Blender's voxel remesh with voxels of `voxel_size` in the object's own space, keeping
  volume, without adaptivity or fixed poles. The new mesh has no UV layers, materials, vertex groups
  or shape keys and is shaded smooth. A mesh with no faces, or one more than 2,000 voxels long, is
  refused (`op_invalid`, or `op_failed` when a join earlier in the list made it so).

```json
{"op": "delete_object", "object": "…"}
```

`delete_object` takes an object out of the scene, of any type. Its children stay where they are,
under its own parent, and a mesh no other object uses goes with it. Nothing after it in the list
may name the object (`op_invalid`). Its report is `removed`, with counts of nothing.

These number their meshes' components anew, like a change of topology: nothing naming components
may follow one on the same mesh in a list, and a `separate` of a selection is its mesh's last edit
to name any. `join` and `remesh` name no components, so a `remesh` may follow a `join`. Nothing
after a `join` may name an object it took in (`op_invalid`). None is made on a mesh with a modifier
that keeps data per vertex (`op_unsupported`). `changed` lists the object edited and any made.

Three edit vertex groups. Groups belong to the object, by name; their weights belong to the mesh.

```json
{"op": "add_vertex_group", "object": "…", "name": "Arm.L"}
{"op": "set_weights", "object": "…", "groups": ["Arm.L", "Spine"], "count": 3, "data": "<sha256>", "file": "…"}
{"op": "lock_vertex_groups", "object": "…", "groups": ["Spine"], "locked": true}
```

- `add_vertex_group` adds an empty group at the end of the object's list. A name is 1 to 63 bytes
  of UTF-8 and mustn't be taken.
- `set_weights` sets weights: each listed weight is set, putting its vertex in the group when it
  wasn't, and every other weight stays as it was. `groups` names the object's groups (1 to 1,024,
  each once; a group added earlier in the same list counts). The file is in the mesh file's layout
  with header `{"kind": "weights", "counts": {"weights": count}}` and three arrays: `vertices`
  (u32), `groups` (u16, a place in `groups`) and `weights` (f32, 0 to 1), ordered by vertex and
  then group, each pair once. The worker checks its SHA-256, every vertex and every value. The mesh
  gets a new mesh file, and every object using it is in `changed`.
- `lock_vertex_groups` locks or unlocks groups (Blender's lock, kept in the .blend). Nothing stops a
  weight edit from changing a locked group: the host keeps them as they are.

Neither `add_vertex_group` nor `lock_vertex_groups` names components, so they may follow a change
of topology on the same mesh.

Four edit UV layers. Layers belong to the mesh, by name (1 to 63 bytes of UTF-8), so every object
using it changes with it and is in `changed`. UVs are kept per face corner, so a vertex on a seam
can have different UVs in each face around it without the mesh changing.

```json
{"op": "set_uvs", "object": "…", "layer": "UVMap", "count": 3, "data": "<sha256>", "file": "…"}
{"op": "pin_uvs", "object": "…", "layer": "UVMap", "pinned": true, "count": 3, "data": "<sha256>", "file": "…"}
{"op": "add_uv_layer", "object": "…", "name": "Lightmap", "copy": "UVMap"}
{"op": "set_uv_layer", "object": "…", "layer": "Lightmap", "active": true, "render": true}
```

- `set_uvs` puts some corners' UVs in a layer at new places. The file is in the mesh file's layout
  with header `{"kind": "uvs", "counts": {"corners": count}}` and two arrays: `corners` (u32,
  strictly increasing, each a corner of the mesh) and `uvs` (f32, two per corner, finite and within
  10⁷). Every other corner keeps its UVs.
- `pin_uvs` pins or unpins some corners in a layer (Blender's UV pins, which unwrapping keeps in
  place). The file is a components file (above) whose `component` is `corners`. Blender keeps a
  layer's pins as a boolean corner attribute named `.pn.<layer>`, made the first time something is
  pinned.
- `add_uv_layer` adds a layer at the end of the mesh's list, every corner at (0, 0), or with `copy`,
  a copy of that layer's UVs (not its pins). Refused when the name is taken by a layer or any other
  attribute of the mesh, or when the mesh has 8 layers already (Blender's most). The mesh's first
  layer becomes its active and rendered one, as in Blender.
- `set_uv_layer` makes a layer the active one (`active`, the one Blender's UV editor shows) or the
  rendered one (`render`, the one textures use and the glTF export points them at), or both. Each
  flag is only ever `true`; one of them is needed.

`add_uv_layer` and `set_uv_layer` name no components, so they may follow a change of topology on
the same mesh. `set_uvs` and `pin_uvs` name corners, which a change of topology numbers anew, like
any edit naming components.

One marks seams, and two work a layout out with Blender's own operators. Seams belong to the mesh's
edges, so every object using it changes with it.

```json
{"op": "mark_seams", "object": "…", "seam": true, "count": 3, "data": "<sha256>", "file": "…"}
{"op": "unwrap_uvs", "object": "…", "layer": "UVMap", "method": "ANGLE_BASED", "fill_holes": true,
 "correct_aspect": true, "margin": 0.01, "keep_bounds": false, "count": 3, "data": "<sha256>",
 "file": "…", "out": "<project>/blender/.edits/<scene>/ops"}
{"op": "pack_uvs", "object": "…", "layer": "UVMap", "rotate": true, "rotate_method": "ANY",
 "scale": true, "margin": 0.01, "pin": true, "pin_method": "LOCKED", "shape": "CONCAVE",
 "merge_overlap": false, "tile": [0, 0], "count": 3, "data": "<sha256>", "file": "…", "out": "…"}
```

- `mark_seams` marks (`seam: true`) or clears the seam on some edges. The file is a components file
  whose `component` is `edges`.
- `unwrap_uvs` is Blender's Unwrap (`uv.unwrap`) on some faces of a layer: their file is a
  components file whose `component` is `faces`. `method` is `ANGLE_BASED`, `CONFORMAL` or
  `MINIMUM_STRETCH`; `margin` (0 to 0.5) is room between islands as a share of the tile
  (`margin_method` `FRACTION`); `keep_bounds` (optional, false) keeps the result in the box the
  faces' UVs had (`use_original_bounds`). Seams and the edge of the faces given cut islands apart,
  pinned corners stay exactly where they are, and other faces keep their UVs.
- `pack_uvs` is Blender's Pack Islands (`uv.pack_islands`) on the islands of some faces, into the
  UDIM tile `tile`, `[u, v]` with u from 0 to 9 and v from 0 to 99 (`[0, 0]` is 1001): `rotate` and
  `rotate_method` (`ANY`, `CARDINAL`, `AXIS_ALIGNED`), `scale` (scale islands to fill the tile),
  `margin` as for unwrapping, `merge_overlap`, `shape` (`CONCAVE`, `CONVEX`, `AABB`) and, with
  `pin`, `pin_method` (`LOCKED`, `SCALE`, `ROTATION`, `ROTATION_SCALE`) for islands holding a pinned
  corner. Blender packs into the first tile when no image editor says which, so for another tile
  the worker moves the faces' UVs by `-tile` first and back after; corners packing left alone keep
  their UVs exactly. Blender packs around a locked island wherever it is, so the host should leave
  out locked islands outside the target tile, which stay where they are anyway.

Both run on a copy of the object and its mesh made for the purpose, with only the faces given
selected, and removed after: the scene's own mesh never goes through edit mode, and the scene's
selection, active object and tool settings stay as they were. The corners whose UVs came out
different are set on the mesh and written, in a `set_uvs` file (above), to `<out>/<sha256>.bin`,
named by its SHA-256. `out` is a folder in a project's `blender` folder. Each reports
`{"object", "uvs": {"layer", "count", "data"}}`: how many corners changed and the file's SHA-256,
left out when none did. The host keeps the file and logs a `set_uvs` in place of the unwrap or
pack, so replaying history makes exactly these UVs whatever Blender does later. An operator that
doesn't finish fails with `op_failed`.

Every edit in a list is checked against the scene before any is made.

Eight edit animation clips (see Clips for the layout they keep). None names components, so each
may follow a change of topology, and only `untie_curves` names an object. A clip edit reports null
and lists no object in `changed`.

```json
{"op": "add_clip", "clip": "9c1f0a2b77de", "name": "Walk", "range": [0, 48], "copy": "3e0b5a19c2d4"}
{"op": "remove_clip", "clip": "9c1f0a2b77de"}
{"op": "rename_clip", "clip": "9c1f0a2b77de", "name": "Stroll"}
{"op": "set_clip", "clip": "9c1f0a2b77de", "range": [0, 24]}
{"op": "set_frame_rate", "rate": 29.97}
{"op": "set_curves", "clip": "9c1f0a2b77de", "channels": 10, "count": 30, "data": "<sha256>", "file": "…"}
{"op": "remove_curves", "clip": "9c1f0a2b77de", "channels": [{"object": "1b8208f6608e", "bone": "Hips", "path": "location", "index": 2}]}
{"op": "untie_curves", "clip": "9c1f0a2b77de", "object": "1b8208f6608e"}
```

`clip`, `copy` and `object` are 12 lowercase hex characters. A name is 1 to 63 bytes of UTF-8, with
no NUL and nothing JavaScript's `trim()` removes at either end. A range is two frames within
1,048,574 either way, the start no later than the end. Fields an edit doesn't take refuse it.

- `add_clip` makes an action in the clip layout with that id, name and manual range, a fake user
  and one layer with one keyframe strip, and no curves. With `copy`, the new action is a copy of
  that clip with every curve and slot, attached to every owner the source is: each gets a muted
  track named after the new clip whose strip names the copy's slot of the same handle, so objects
  tied in the source are tied in the copy. The copy has no `nodelizer_source_name`. Refused when
  the id or the name is another clip's, or `copy` isn't a clip.
- `remove_clip` removes every owner's track holding the clip, then the action.
- `rename_clip` renames the action and every track and strip holding it. Refused when another clip
  has the name. The clip keeps its id, and its clip file is the same file.
- `set_clip` sets the manual range. Keys outside it stay; exports stop at it.
- `set_frame_rate` takes a rate from 1 to 240 and sets `fps = round(rate)`, `fps_base = fps / rate`.
  Keys stay on their frames, so clips play faster or slower.
- `set_curves` replaces the whole key list of every channel in its file (The curves file, below)
  and touches no other channel. A channel's curve is found through its owner's track, or made: a
  new slot named after the object with a muted track and strip on it when the clip didn't move the
  object yet, and a new curve in the group Blender's own keying uses, `Object Transforms` for an
  object's and the bone's name for a bone's. The curve's extrapolation and smoothing are set first,
  then its keys are cleared, added and written with every field the file holds, `back`,
  `amplitude` and `period` getting Blender's defaults (1.70158, 0.8 and 4.1) when the file has no
  `keyEase`. Blender recalculates nothing: what the file says is what Blender holds, handles
  included. A curve's mute isn't touched.
- `remove_curves` removes 1 to 10,000 curves, each named once by object, optional bone, path (one
  of `location`, `rotation_quaternion`, `rotation_euler`, `rotation_axis_angle` and `scale`) and an
  index that fits the path. A slot left with no curve goes, with its owner's track for the clip,
  unless more than one owner's track names it: tied objects stay tied (see Clips).
- `untie_curves` gives the object a slot of its own in the clip, named after it, holding a copy of
  every curve of the slot it shared, key for key and handle for handle, with its modifiers and their
settings, and points its track at it.
  Its shape keys get the same when their slot is shared. Every owner keeps the keys it had, the
  others on the old slot stay tied when there are two or more, and no other clip changes. On a
  shared slot with no curve no slot is made: the object's track for the clip goes, and a slot left
  with one owner and no curve goes with that owner's track. Refused when the object shares no slot
  of the clip, counting its shape keys.

Edits of a list are checked in order against the clips as the edits before them leave them, all
before any is made. So `add_clip` then `set_curves` on the new clip works in one list, a
`rename_clip` may take a name an earlier edit freed, and each of these is refused (`op_invalid`,
`index` naming it): a clip the scene doesn't have or an earlier edit removed; an object the scene
doesn't have, one a `delete_object` or `join` earlier in the list took out, or one a separation in
the list makes; a bone the armature doesn't have, or a bone on an object that isn't an armature; a
`set_curves` writing a rotation path other than the one the target's rotation mode reads
(`rotation_quaternion` for `QUATERNION`, `rotation_axis_angle` for `AXIS_ANGLE`, `rotation_euler`
for the six Euler orders) or a curve that has modifiers; for `remove_curves`, a curve the clip
doesn't have, whatever the rotation mode, so a curve left from another mode can still go; an object
a `rebuild_quads` earlier in the list replaces; and two channels of
one edit that are one curve through two tied objects. Edits after an `untie_curves` see the ties
as it leaves them. A bone joined to its parent may take location curves, since models arrive with
them, though Blender ignores them.

### The curves file

A `set_curves` names its file as other edits with data do: `file`, in a project's `blender` folder,
and `data`, its SHA-256, which the worker checks. It is laid out as a clip file (below) with
`"kind": "curves"` and no `ties`, its `counts` equal to the edit's `channels` (1 to 10,000) and
`count` (at most 16,000,000 keys). Besides every rule of the clip file, the worker refuses a shape
key target, a channel whose flags say it has modifiers, and a target no channel uses. Each channel
is a whole curve, at least one key; a curve left with none is removed with `remove_curves`.

### Objects and snapshots

Each object carries a custom property `nodelizer_id`, 12 hex characters, which outlives renames.
An imported scene gets random ids; an assembled one, the ids the host gave. A copied object carries its original's id; the later of the
two by name gets one made from its own name, the same way on every computer.

`<name>.json` describes the scene in Blender's coordinates (metres, Z up, matrices column by
column):

```json
{
  "schema": 2,
  "units": {"system": "METRIC", "scaleLength": 1.0, "length": "METERS"},
  "up": "Z",
  "objects": [{
    "id": "2a520b2b8f0b", "name": "Body", "type": "MESH",
    "parent": "1b8208f6608e", "parentType": "OBJECT", "parentBone": null,
    "location": [0, 0, 0], "rotationMode": "QUATERNION", "rotation": [1, 0, 0, 0], "scale": [1, 1, 1],
    "matrixBasis": [16 numbers], "matrixParentInverse": [16 numbers], "matrixWorld": [16 numbers],
    "dimensions": [0.4, 0.4, 1.7], "visible": true,
    "modifiers": [{"name": "Armature", "type": "ARMATURE", "object": "1b8208f6608e"}],
    "mesh": "<sha256>", "materials": ["Skin"], "vertexGroups": ["Hips", "Spine", "Head"],
    "lockedVertexGroups": ["Hips"], "shading": "smooth", "smoothAngle": 30
  }],
  "meshes": {"<sha256>": {"vertices": 12, "edges": 30, "faces": 20, "loops": 60, "triangles": 20,
             "uvLayers": [], "shapeKeys": [], "bounds": {"min": [...], "max": [...]}, "bytes": 3216}},
  "appearance": "<sha256>",
  "animation": {"frameRate": 24, "clips": [{"id": "9c1f0a2b77de", "name": "Lean", "range": [0, 48],
                "data": "<sha256>", "channels": 10, "keys": 30, "other": 2}]}
}
```

`rotation` is always a quaternion; `euler` (radians) is added for Euler modes and `delta` when the
delta transform isn't nothing. A modifier working with another object, like an Armature with its
armature, names it in `object`. Mesh objects list their vertex groups in order, and which of them
are locked. `shading` says whether every face of the mesh is smooth (`smooth`), every face flat
(`flat`, also for a mesh with no faces), or some of each (`mixed`); `smoothAngle` is the angle the
mesh was last smoothed at by `set_shading`, or null. Armatures list their `bones`: `name`, `parent`, `head` and `tail` in armature space,
`matrix`, the bone's rest matrix in armature space (Blender's `matrix_local`, roll included), and
`deform`, whether it deforms meshes, `rotationMode`, the rotation mode of its pose bone, and only when
they aren't Blender's defaults, `connected` (true: Blender ignores its location keys),
`relativeParent` (true), `inheritScale` (Blender's mode, when it isn't `FULL`), `inheritRotation`
(false) and `localLocation` (false). An object parented to a bone has `parentBoneFactor`, Blender's
`parent_bone_head_tail_factor`.

`animation` is always there. `frameRate` is the scene's frames a second (`fps / fps_base`), and
`clips` lists every clip by name, then id: its id, its name, `range`, the clip's frame range
(start no later than end), `data`, the SHA-256 of its clip file, how many `channels` and `keys`
the file holds, and `other`, how many curves the clip keeps that the file doesn't list, left out
when none. The `snapshot` step answers `{"objects", "meshes", "clips", "appearance"}`, with
`clips` the sorted hashes of the clip files the snapshot names.
`appearance/<sha256>.glb` holds every material the scene's objects use, one triangle each, so
materials and textures travel without the geometry.

### Clips

A clip is one animation, one Blender action. A scene in the clip layout holds:

- One action per clip, named as the clip (1 to 63 bytes, no NUL, no space at either end, no other
  clip's name), with `nodelizer_id`, 12 hex characters that outlive renames, a fake user, and a
  manual frame range (`use_frame_range`, `frame_start`, `frame_end`), which both exporters read.
  A clip a model brought in also has `nodelizer_source_name`, the name it arrived with.
- One layer with one keyframe strip, whose channel bags hold its curves, one slot for each
  datablock it moves. Object and bone curves are on their object's slot, bones as
  `pose.bones["<name>"].<path>`; shape key curves are on a slot of the mesh's shape keys, as
  `key_blocks["<name>"].value`.
- On each datablock a clip moves, one muted NLA track named after the clip, holding one strip of
  it with that datablock's slot. No datablock has an active action, so every object stays at its
  own transform and every bone of an animated rig at rest (no location, no rotation, a scale of 1).

The datablocks that can hold animation are every object of the scene, its data, its data's shape
keys, and each material in its slots with that material's node tree. A slot's owners are the
datablocks whose tracks name it.

A slot with more than one owner ties them: they play the same curves, and an edit through one
changes them all. `separate` makes ties, as Blender's Separate does: each piece is a copy of the
object, so it is on the object's slot in every clip that moves the object, and its shape keys are
on the slot of the object's shape keys. Separating a piece again makes a third owner. Nothing else
ties objects. A clip made later, or one that comes to move the objects after the separation, gives
each its own slot. `add_clip` with `copy` keeps the source's ties. `untie_curves` is the one edit
that changes who owns a slot. A shared slot whose curves are all removed stays, and its owners
stay tied, as in Blender; the next key on either keys both.

What other edits do to clips:

- `delete_object`, and `join` for the objects joined in, take the object, its data and its shape
  keys out of every clip: each slot they owned goes, unless another owner's track still names it,
  which then keeps it with every curve. The object joined into keeps its own curves.
- `remesh` clears an object's shape keys, and their slot goes the same way.
- `rebuild_quads` gives its new object no tracks, so it is in no clip and tied to nothing. The
  earlier rebuild it replaces leaves every clip as a deleted object does.
- `apply_transform` on a rig scales its bones' location curves. When the rig's slot has another
  owner, the rig first gets a slot of its own in the same action, with copies of the curves and
  their modifiers, and
  its tracks are pointed at it, so the other owner keeps its keys. The action and its id stay.

`import` and `add` put what a model brings in into the layout:

- Every new object and shape key a clip moves gets back the values it had the moment before the
  importer made its animations, and the bones of every new rig a clip moves go to rest.
- FBX makes an action for each object each take moves, named `<object>|<take>`, and gives only the
  first take's to its object. Each take becomes one clip, its objects' curves in slots of one
  action, and arrives with the take's name. Only FBX's actions are grouped this way, the ones no
  track holds: glTF puts every clip on tracks, so each GLB animation stays a clip of its own,
  whatever its name. A take that starts at time zero starts at frame 0, as a GLB's clip does,
  not at the frame after as Blender's importer would put it.
- Each new clip is named as Nodelizer's viewer names it: trimmed, without one leading `Armature|`
  or a trailing `|baselayer`, then by `clipNames` when it has the name. One left with no name is
  `Animation N`, N counting the model's clips from 1 in the order of the names they arrived with.
  A name another clip has is numbered: `Lean`, `Lean 2`, `Lean 3`. Its id is the first 12 hex
  characters of the SHA-1 of `clip`, a NUL byte and the name, hashed again while another clip has
  it, so the same file gives the same ids on every computer.
- A clip with no manual range gets one from its keys in whole frames: the first key rounded down
  and the last rounded up, a key within a thousandth of a whole frame counting as on it. A clip
  with no keys gets 0 to 0.
- The frame rate: a scene with no clips takes the rate of the first model that brings some, an
  FBX's own or, for a GLB, the slowest of 24, 25, 30, 50 and 60 that puts every key on a whole
  frame, else 24. A model brought in later never changes the rate: its keys and handles are moved
  to play at the same speed (frames times the scene's rate over the rate they were read at, put on
  a whole frame when within a thousandth of one) and may sit between frames. A model with no clips
  leaves the rate as it was. Blender's importers read times at another rate than the scene plays
  where `fps_base` isn't 1, as at 29.97 (glTF's at `fps * fps_base`, FBX's at `fps`), so keys are
  moved by the same rule from the rate they were read at, and a clip keeps its length in seconds.

`load` puts a scene saved before bridge 2.21.0 into the layout in memory, the same way every time,
with the ids its clips' names give: active actions go onto muted tracks, the bones of rigs that had
one go to rest, and objects keep their values. A scene already in the layout doesn't change.

`export` gives GLB one animation per clip, named after it and starting at zero, moving every object
and bone it has curves for and nothing else, sampled on the whole frames of its range, each at its
time at the scene's own rate. FBX gets one
take per clip, named after it and starting at zero. A clip that moves nothing exported writes no
animation or take, so an export of some objects has only the clips that move them. Shape key curves
go out in both. The scene is at rest again after either.

The bridge never asks Blender to recalculate a curve's handles. A curve's extrapolation and
smoothing are set before its keys are written, since setting them recalculates the handles.

### The clip file

`anim/<sha256>.bin`, named after its own SHA-256, one per clip of a snapshot. It is a mesh file
(below) whose header is:

```json
{
  "kind": "clip",
  "counts": {"channels": 10, "keys": 30},
  "targets": [
    {"object": "1b8208f6608e"},
    {"object": "1b8208f6608e", "bone": "Hips"},
    {"object": "2a520b2b8f0b", "shape": "Smile"}
  ],
  "arrays": [...]
}
```

A target is an object's own transform, a bone of an armature object, or a shape key of a mesh
object, whose `object` is the first object by name that uses the mesh. Targets are listed once
each, sorted by object id, then the object before its bones before its shape keys, then by name
compared by code point. A target is listed only when the scene has that object and, for a bone,
that bone. A slot with several owners gives its channels once for each, so `channels` and `keys`
count a tied key once for each owner.

`ties`, left out when there is none, lists the groups of tied targets by place in `targets`, such
as `[[0, 2], [1, 3]]`: each group at least two, increasing, no target in two groups, groups in the
order of their first target, whose first target is its lead. For each slot with several owners, a
group holds the owners' own transforms (for an object's slot), and one group for each bone or shape
key name the slot's curves move, of the owners that have it. The targets of a group are of one
kind and one name, and have the same channels holding the same keys, bit for bit, or none at all.
A target is listed with no channel only when it is tied, which is how a tie whose curves were all
removed is still told.

With C channels and K keys:

| Name | Type | Length | What |
| --- | --- | --- | --- |
| `channelTarget` | u32 | C | The channel's target, by place in `targets` |
| `channelPath` | u8 | C | 0 `location`, 1 `rotation_quaternion`, 2 `rotation_euler`, 3 `rotation_axis_angle`, 4 `scale`, 5 a shape key's `value` |
| `channelIndex` | u8 | C | The curve's index: 0 to 2 for location, Euler and scale, 0 to 3 for quaternion (w first) and axis angle (angle first), 0 for a shape key |
| `channelExtrapolation` | u8 | C | 0 constant, 1 linear |
| `channelFlags` | u8 | C | Bit 0: auto handle smoothing is Continuous Acceleration. Bit 1: the curve is muted. Bit 2: the curve has modifiers. No other bit is set |
| `channelKeyStart` | u32 | C + 1 | Where each channel's keys start; the first is 0 and the last is K |
| `keyFrame`, `keyValue` | f32 | K | Each key's frame and value, exactly as Blender holds them |
| `keyInterpolation` | u8 | K | From this key to the next: 0 constant, 1 linear, 2 Bezier, 3 sine, 4 quad, 5 cubic, 6 quart, 7 quint, 8 expo, 9 circ, 10 back, 11 bounce, 12 elastic |
| `keyEasing` | u8 | K | 0 auto, 1 ease in, 2 ease out, 3 ease in and out |
| `keyHandleTypes` | u8 | 2 × K | For each key, left then right: 0 free, 1 aligned, 2 vector, 3 auto, 4 auto clamped |
| `keyHandles` | f32 | 4 × K | For each key, left frame, left value, right frame, right value |
| `keyEase` | f32 | 3 × K | For each key, `back`, `amplitude` and `period`. Left out when every key has Blender's defaults (1.70158, 0.8, 4.1) |

Channels are sorted by target, path and index, each combination once, and a channel's keys by
frame, each frame once. The codes are the file's own, mapped by Blender's names. Angles are
radians. A curve isn't listed, and counts in the snapshot's `other`, when its path is any other,
when it is on a datablock that is neither an object nor shape keys, when it names a bone the
armature doesn't have, when it has no keys, or when a key holds what the file can't (a number that
isn't finite, a frame past 1,048,574 either way, a value or handle past 10,000,000 either way). A
key's type (keyframe, breakdown and so on) isn't kept. Nothing in the file changes from one
snapshot to the next unless the clip does, so an untouched clip keeps its file.

### The mesh file

`mesh/<sha256>.bin`, named after its own SHA-256:

```text
"NLZM"            4 bytes
version           uint32 little-endian, 1
header length     uint32 little-endian
header            UTF-8 JSON: {"counts", "uvLayers", "arrays": [{"name", "type", "offset", "length"}]}
                  each uvLayers entry is {"name", "active", "activeRender", "pins"?}
padding           zeros to a multiple of 16 bytes
data              the arrays, each starting on a multiple of 16 bytes
```

`offset` is in bytes from the start of the data, `length` in elements; types are `f32`, `u32`,
`u16` and `u8`, little-endian. The arrays:

| Name | Type | Length | What |
| --- | --- | --- | --- |
| `positions` | f32 | 3 × vertices | Each vertex, in the object's own space |
| `edges` | u32 | 2 × edges | Each edge's two vertices |
| `faceLoopStart` | u32 | faces + 1 | Where each face's corners start; the last is the corner count |
| `faceMaterial` | u16 | faces | Each face's material slot |
| `faceHide` | u8 | faces | Each face's hide flag. A file without the array has no hidden faces. |
| `loopVertex`, `loopEdge` | u32 | loops | Each corner's vertex and the edge after it |
| `loopNormal` | f32 | 3 × loops | Each corner's shading normal |
| `uv0`, `uv1`, ... | f32 | 2 × loops | Each UV layer, per corner, named in `uvLayers` |
| `uvPin0`, `uvPin1`, ... | u8 | loops | 1 for a pinned corner, only for layers whose `uvLayers` entry has `"pins": true` |
| `triangleLoops` | u32 | 3 × triangles | The corners of the triangles Blender draws |
| `triangleFace` | u32 | triangles | The face each triangle belongs to |
| `edgeSeam`, `edgeSharp` | u8 | edges | 1 for a UV seam, 1 for a sharp edge |
| `groupOffset` | u32 | vertices + 1 | Where each vertex's weights start |
| `groupIndex`, `groupWeight` | u16, f32 | weights | Each weight's vertex group (by the object's list) and value |

## Versions

Bridge 2.22.0 added the eight clip edits (`add_clip`, `remove_clip`, `rename_clip`, `set_clip`,
`set_frame_rate`, `set_curves`, `remove_curves`, `untie_curves`), the curves file, `ties` in the
clip file, and `"clip_edits"` in the ready line's `features`. `delete_object`, `join` and `remesh`
take the slots of what leaves out of every clip, and `apply_transform` on a rig that shares a slot
gives it a slot of its own instead of copying the action. Clip files are remembered by clip id, and
an edit makes the worker read again only the clips it names. The protocol number didn't change.

Bridge 2.21.0 added animation clips: the clip layout that `import`, `add` and `load` put a scene
in, `clipNames` on `import` and `add`, schema 2 snapshots with `animation`, bones' rotation modes
and parenting flags and objects' `parentBoneFactor`, the clip files in `anim/`, `clips` in the
`snapshot` answer, one animation or take per clip in `export`, and `"clips"` in the ready line's
`features`. A scene starts at 24 frames a second and frame 1. Snapshots of schema 1 are no longer
written. The protocol number didn't change.

Bridge 2.20.1 keeps an FBX's color image alpha as Blender's importer links it when baking maps, so
a cutout survives a bake; 2.20.0 dropped that link. The host asks for 2.20.1 or later to bake. The
protocol didn't change.

Bridge 2.20.0 added the bake maps command. The host asks for 2.20.0 or later only for it, so older
bridges keep working for everything else.

Bridge 2.8.0 added `assemble` and `assemble_parts`, which build a scene out of parts for the
host's Assemble node, and exports write an object with a negative determinant as real geometry
with its faces turned outward. The host asks for 2.8.0 or later for Model Edit; the worker
protocol number didn't change.

Bridge 2.7.1 keeps a model's textures, and any other file it names, to the folder the host put the
model in, taking a texture of the same name from an OBJ's own files in place of one outside, and
lets a model import when a texture it names is missing. The protocol didn't change.

Bridge 2.7.0 added `mark_seams`, `unwrap_uvs` and `pack_uvs`, whose reports carry the UVs they made
in a `set_uvs` file. The host asks for 2.7.0 or later for Model Edit.

Bridge 2.17.0 added `weld` and `join` to `bridge_faces`, and lets it carry no new faces when it has
either. A vertex merged away isn't named anywhere else in the file. Joined faces keep their UVs.

Bridge 2.16.0 added `set_shading`, and `shading` and `smoothAngle` for mesh objects in snapshots.

Bridge 2.15.0 added `remove` to `bridge_faces`: the faces named go, with the edges and vertices
only they used, in the same edit that makes the new ones. A new face may have the vertices a removed
one had, and new vertices may take after vertices that go. `area` in the header says how many of the
removed faces, from the first, are the area rebuilt; the rest are faces beside it cut again. Seam
and sharp marks go from edges inside the area, stay on its border, and carry over to the pieces
of an outside edge cut by new vertices that take after only its two ends.
Since Bridge 2.18.0 an interior edge has exactly two faces, both in the rebuilt area. An edge
shared by three or more faces stays a border even when the same edit rebuilds all those faces.

Bridge 2.14.0 added apply_transform, and loop cut rings stop at hidden faces.

Bridge 2.13.0 added `extrude`, `hide_faces` and the `faceHide` mesh array. The host asks for 2.13.0
or later for Model Edit.

Bridge 2.12.0 added `bridge_faces`.

Bridge 2.11.0 added the `set_visible` edit.

Bridge 2.10.0 added the `add` step, `objects` on `export` and the `delete_object` edit. The host
asks for 2.10.0 or later for Model Edit.

Bridge 2.9.0 added `join`, `separate` and `remesh`, and the changes of topology `bridge`, `fill` and
`make_face`, with `loops`, `removed` and `created` in their reports. The host asks for 2.9.0 or
later for Model Edit.

Bridge 2.6.0 added UV layer edits (`set_uvs`, `pin_uvs`, `add_uv_layer`, `set_uv_layer`) and, in
mesh files, each layer's pins (`uvPin<n>`, and `"pins": true` in its `uvLayers` entry) once it has
any. The host asks for 2.6.0 or later for Model Edit.

Bridge 2.5.0 added vertex group edits (`set_weights`, `add_vertex_group`, `lock_vertex_groups`)
and, in snapshots, bones' rest matrices and deform flags, locked groups and the object a modifier
works with. The host asks for 2.5.0 or later for Model Edit.

Bridge 2.4.0 added changes of topology: `loop_cut`, `knife`, `subdivide`, `merge`,
`merge_by_distance`, `delete` and `dissolve`, `reports` in `apply`'s answer, and the codes
`op_unsupported` and `op_failed`. The host asks for 2.4.0 or later for Model Edit.

Bridge 2.3.1 turns off Blender's save versions in the worker, so `save` over an existing file
leaves no `.blend1` beside it. Only the worker's own process changes; preferences aren't saved.

Bridge 2.3.0 added the `set_vertices` edit. The host asks for 2.3.0 or later for Model Edit; the
worker protocol number didn't change.

Bridge 2.2.0 added the worker. The host asks for 2.2.0 or later only for Model Edit, so older
bridges keep working for everything else.

Bridge 2.1.0 added the convert command and OBJ files that bring their .mtl and textures. The
host asks for 2.1.0 or later only for those, so older bridges keep working for everything else.

Version 2 (bridge 2.0.0) made a session a scene of several models (`imports`, `nodeName`) instead
of one (`source`, `assetName`), and saving in Blender now sends results.

`protocol` changes only when an older host or bridge couldn't work with the new one. The host
reads its release list from a URL that includes the protocol version, so each host version only
ever installs bridges it can talk to.
