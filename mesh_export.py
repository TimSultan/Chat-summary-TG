"""Turns Tripo's GLB into a binary STL a slicer opens as it is.

/tripo generates geometry only (no texture, no PBR -- see tripo.submit_payload), so
nothing is lost by dropping glTF for STL, the format every resin and FDM slicer reads. A
slicer also wants three things a GLB does not give it:

- Z up. glTF is Y up, so a GLB loaded as-is lies on its back; the axes are turned the way
  Blender's importer turns them, (x, y, z) -> (x, -z, y).
- Millimetres at a size worth looking at. Tripo's models are normalised to about one
  unit, which a slicer reads as one millimetre. The model is scaled so its longest side
  is LONGEST_SIDE_MM -- a round number to scale from in percent.
- Standing on the plate: centred over the origin with its lowest point at Z = 0.

Pure Python on purpose: numpy would be a heavy dependency for one loop. A 2M-face model
converts in a few seconds, and the caller runs it in a worker thread. Memory stays near
the size of the vertex arrays (4 bytes a coordinate); the triangles are written out in
chunks, never built up whole.

Anything this reader does not understand (Draco or meshopt compression, quantised or
sparse positions, an external buffer) raises MeshExportError, and the caller sends the
GLB untouched rather than lose a model somebody paid for.
"""

import json
import math
import struct
import sys
from array import array
from pathlib import Path

LONGEST_SIDE_MM = 100.0

_GLB_MAGIC = 0x46546C67  # "glTF"
_CHUNK_JSON = 0x4E4F534A
_CHUNK_BIN = 0x004E4942
_TRIANGLES = 4
_COMPONENTS = {"SCALAR": 1, "VEC3": 3}
_INDEX_TYPES = {5121: "B", 5123: "H", 5125: "I"}
_FLOAT = 5126
# Extensions that change how vertex data is stored; a reader that ignores them reads garbage.
_UNREADABLE = ("KHR_draco_mesh_compression", "EXT_meshopt_compression", "KHR_mesh_quantization")
_STL_RECORD = struct.Struct("<12fH")
_CHUNK_TRIANGLES = 20_000
# array("I") is the 4-byte unsigned type on every platform this runs on; STL indices need it.
assert array("I").itemsize == 4, "array('I') must be 4 bytes"
_IDENTITY = (1.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 1.0)


class MeshExportError(Exception):
    pass


def _typed(typecode: str, data) -> array:
    values = array(typecode)
    values.frombytes(data)
    if sys.byteorder != "little":
        values.byteswap()
    return values


def _read_glb(data: bytes) -> tuple[dict, bytes]:
    if len(data) < 20:
        raise MeshExportError("not a GLB: too short")
    magic, version, _length = struct.unpack_from("<III", data, 0)
    if magic != _GLB_MAGIC or version != 2:
        raise MeshExportError("not a glTF 2 binary")
    offset, gltf, binary = 12, None, b""
    while offset + 8 <= len(data):
        size, kind = struct.unpack_from("<II", data, offset)
        body = data[offset + 8: offset + 8 + size]
        if kind == _CHUNK_JSON and gltf is None:
            gltf = json.loads(bytes(body).decode("utf-8"))
        elif kind == _CHUNK_BIN and not binary:
            binary = body
        offset += 8 + size + (-size % 4)
    if gltf is None:
        raise MeshExportError("GLB has no JSON chunk")
    for name in gltf.get("extensionsUsed") or []:
        if name in _UNREADABLE:
            raise MeshExportError(f"GLB uses {name}")
    return gltf, binary


def _accessor(gltf: dict, binary, index: int, allowed: dict) -> tuple[array, int]:
    """(values, components per element) of accessor `index`, its component type checked
    against `allowed` (componentType -> array typecode)."""
    accessor = gltf["accessors"][index]
    if accessor.get("sparse") or "bufferView" not in accessor:
        raise MeshExportError("sparse or empty accessors are not supported")
    typecode = allowed.get(accessor.get("componentType"))
    components = _COMPONENTS.get(accessor.get("type"))
    if typecode is None or components is None:
        raise MeshExportError(f"unsupported accessor {accessor.get('type')}/{accessor.get('componentType')}")
    view = gltf["bufferViews"][accessor["bufferView"]]
    buffer = gltf["buffers"][view.get("buffer", 0)]
    if view.get("buffer", 0) != 0 or buffer.get("uri"):
        raise MeshExportError("only the GLB's own buffer is supported")
    size = array(typecode).itemsize
    element = size * components
    stride = view.get("byteStride") or element
    start = view.get("byteOffset", 0) + accessor.get("byteOffset", 0)
    count = accessor["count"]
    if start + stride * (count - 1) + element > len(binary):
        raise MeshExportError("accessor runs past the end of the buffer")
    if stride == element:
        return _typed(typecode, binary[start: start + element * count]), components
    # Interleaved: copy each element's bytes out from between the others.
    view_bytes = memoryview(binary)
    packed = b"".join(view_bytes[start + i * stride: start + i * stride + element] for i in range(count))
    return _typed(typecode, packed), components


def _multiply(a, b):
    """Column-major 4x4 product a·b."""
    return tuple(
        sum(a[k * 4 + row] * b[col * 4 + k] for k in range(4))
        for col in range(4) for row in range(4)
    )


def _local_matrix(node: dict):
    if "matrix" in node:
        return tuple(float(v) for v in node["matrix"])
    tx, ty, tz = node.get("translation", (0.0, 0.0, 0.0))
    qx, qy, qz, qw = node.get("rotation", (0.0, 0.0, 0.0, 1.0))
    sx, sy, sz = node.get("scale", (1.0, 1.0, 1.0))
    rotation = (
        1 - 2 * (qy * qy + qz * qz), 2 * (qx * qy + qz * qw), 2 * (qx * qz - qy * qw),
        2 * (qx * qy - qz * qw), 1 - 2 * (qx * qx + qz * qz), 2 * (qy * qz + qx * qw),
        2 * (qx * qz + qy * qw), 2 * (qy * qz - qx * qw), 1 - 2 * (qx * qx + qy * qy),
    )
    return (
        rotation[0] * sx, rotation[1] * sx, rotation[2] * sx, 0.0,
        rotation[3] * sy, rotation[4] * sy, rotation[5] * sy, 0.0,
        rotation[6] * sz, rotation[7] * sz, rotation[8] * sz, 0.0,
        float(tx), float(ty), float(tz), 1.0,
    )


def _mesh_instances(gltf: dict):
    """(mesh index, world matrix) for every node that draws a mesh in the default scene."""
    nodes = gltf.get("nodes") or []
    scenes = gltf.get("scenes") or []
    if scenes:
        roots = scenes[gltf.get("scene", 0)].get("nodes") or []
    else:
        children = {c for node in nodes for c in node.get("children") or []}
        roots = [i for i in range(len(nodes)) if i not in children]
    stack = [(i, _IDENTITY, 0) for i in roots]
    while stack:
        index, parent, depth = stack.pop()
        if depth > 64:
            raise MeshExportError("node hierarchy is too deep")
        node = nodes[index]
        world = _multiply(parent, _local_matrix(node))
        if "mesh" in node:
            yield node["mesh"], world
        stack.extend((c, world, depth + 1) for c in node.get("children") or [])


def read_triangles(data: bytes) -> tuple[array, array, array, array]:
    """(xs, ys, zs, indices) of every triangle the GLB draws, in its own Y-up space with the
    node transforms applied; three consecutive indices make a triangle."""
    gltf, binary = _read_glb(data)
    xs, ys, zs, indices = array("f"), array("f"), array("f"), array("I")
    for mesh_index, world in _mesh_instances(gltf):
        for primitive in gltf["meshes"][mesh_index].get("primitives") or []:
            if primitive.get("mode", _TRIANGLES) != _TRIANGLES:
                continue
            if "POSITION" not in (primitive.get("attributes") or {}):
                continue
            if primitive.get("extensions"):
                raise MeshExportError("compressed primitives are not supported")
            positions, components = _accessor(gltf, binary, primitive["attributes"]["POSITION"], {_FLOAT: "f"})
            if components != 3:
                raise MeshExportError("positions are not VEC3")
            base = len(xs)
            px, py, pz = positions[0::3], positions[1::3], positions[2::3]
            if world != _IDENTITY:
                m = world
                px, py, pz = (
                    array("f", (m[0] * x + m[4] * y + m[8] * z + m[12] for x, y, z in zip(px, py, pz))),
                    array("f", (m[1] * x + m[5] * y + m[9] * z + m[13] for x, y, z in zip(px, py, pz))),
                    array("f", (m[2] * x + m[6] * y + m[10] * z + m[14] for x, y, z in zip(px, py, pz))),
                )
            xs.extend(px)
            ys.extend(py)
            zs.extend(pz)
            if "indices" in primitive:
                local, _ = _accessor(gltf, binary, primitive["indices"], _INDEX_TYPES)
                if len(local) % 3:
                    raise MeshExportError("index count is not a multiple of three")
                if local and max(local) >= len(px):
                    raise MeshExportError("an index points past the vertices")
                if base == 0 and local.typecode == "I":
                    indices.extend(local)
                else:
                    indices.extend(i + base for i in local)
            else:
                if len(px) % 3:
                    raise MeshExportError("vertex count is not a multiple of three")
                indices.extend(range(base, base + len(px)))
    if not indices:
        raise MeshExportError("GLB has no triangles")
    return xs, ys, zs, indices


def slicer_space(xs: array, ys: array, zs: array,
                 longest_side_mm: float = LONGEST_SIDE_MM) -> tuple[array, array, array]:
    """The vertices turned Z up, scaled to `longest_side_mm` and stood on the plate."""
    # Y up -> Z up: the slicer's (x, y, z) is the GLB's (x, -z, y).
    lo_x, hi_x = min(xs), max(xs)
    lo_y, hi_y = min(-z for z in zs), max(-z for z in zs)
    lo_z, hi_z = min(ys), max(ys)
    longest = max(hi_x - lo_x, hi_y - lo_y, hi_z - lo_z)
    scale = longest_side_mm / longest if longest > 0 else 1.0
    cx, cy = (lo_x + hi_x) / 2, (lo_y + hi_y) / 2
    sx = array("f", ((x - cx) * scale for x in xs))
    sy = array("f", ((-z - cy) * scale for z in zs))
    sz = array("f", ((y - lo_z) * scale for y in ys))
    return sx, sy, sz


def write_stl(sx: array, sy: array, sz: array, indices: array, path: Path) -> int:
    """Writes the triangles as a binary STL. Returns the number of triangles."""
    count = len(indices) // 3
    pack = _STL_RECORD.pack
    sqrt = math.sqrt
    with open(path, "wb") as out:
        out.write(b"Tripo 3D, Z up, millimetres".ljust(80, b" "))
        out.write(struct.pack("<I", count))
        for first in range(0, count, _CHUNK_TRIANGLES):
            chunk = []
            for t in range(first * 3, min(count, first + _CHUNK_TRIANGLES) * 3, 3):
                a, b, c = indices[t], indices[t + 1], indices[t + 2]
                ax, ay, az = sx[a], sy[a], sz[a]
                bx, by, bz = sx[b], sy[b], sz[b]
                cx_, cy_, cz_ = sx[c], sy[c], sz[c]
                ux, uy, uz = bx - ax, by - ay, bz - az
                vx, vy, vz = cx_ - ax, cy_ - ay, cz_ - az
                nx, ny, nz = uy * vz - uz * vy, uz * vx - ux * vz, ux * vy - uy * vx
                length = sqrt(nx * nx + ny * ny + nz * nz)
                if length:
                    nx, ny, nz = nx / length, ny / length, nz / length
                chunk.append(pack(nx, ny, nz, ax, ay, az, bx, by, bz, cx_, cy_, cz_, 0))
            out.write(b"".join(chunk))
    return count


def write_obj(sx: array, sy: array, sz: array, indices: array, path: Path) -> int:
    """Writes the triangles as a Wavefront OBJ: vertices shared rather than repeated per
    triangle, so roughly a third the size of the STL, and text, which zips far better.
    Coordinates to a micrometre. Returns the number of triangles."""
    with open(path, "w", encoding="ascii", newline="\n") as out:
        out.write("# Tripo 3D, Z up, millimetres\n")
        for first in range(0, len(sx), _CHUNK_TRIANGLES * 3):
            last = min(len(sx), first + _CHUNK_TRIANGLES * 3)
            out.write("".join(
                f"v {x:.3f} {y:.3f} {z:.3f}\n"
                for x, y, z in zip(sx[first:last], sy[first:last], sz[first:last])
            ))
        for first in range(0, len(indices), _CHUNK_TRIANGLES * 3):
            part = indices[first: first + _CHUNK_TRIANGLES * 3]
            out.write("".join(
                f"f {part[t] + 1} {part[t + 1] + 1} {part[t + 2] + 1}\n" for t in range(0, len(part), 3)
            ))
    return len(indices) // 3


def glb_to_stl(source: Path, target: Path, longest_side_mm: float = LONGEST_SIDE_MM) -> int:
    """Converts the GLB at `source` into a binary STL at `target`. Returns its triangle
    count; raises MeshExportError for a GLB it cannot read."""
    xs, ys, zs, indices = read_triangles(Path(source).read_bytes())
    sx, sy, sz = slicer_space(xs, ys, zs, longest_side_mm)
    return write_stl(sx, sy, sz, indices, Path(target))


def glb_to_obj(source: Path, target: Path, longest_side_mm: float = LONGEST_SIDE_MM) -> int:
    """glb_to_stl's OBJ twin, for a model whose STL is too big to send."""
    xs, ys, zs, indices = read_triangles(Path(source).read_bytes())
    sx, sy, sz = slicer_space(xs, ys, zs, longest_side_mm)
    return write_obj(sx, sy, sz, indices, Path(target))
