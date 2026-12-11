"""Small glTF binaries for the converter's tests, written the way Tripo's are laid out:
one JSON chunk, one BIN chunk, positions as float VEC3, indices as unsigned scalars."""

import json
import random
import struct
from array import array

# A box 2 wide (x), 4 tall (y, glTF's up) and 1 deep (z), centred on the origin, with its
# faces wound outwards.
BOX_POSITIONS = [
    (-1, -2, -0.5), (1, -2, -0.5), (1, 2, -0.5), (-1, 2, -0.5),
    (-1, -2, 0.5), (1, -2, 0.5), (1, 2, 0.5), (-1, 2, 0.5),
]
BOX_INDICES = [
    0, 2, 1, 0, 3, 2,  # back  (-z)
    4, 5, 6, 4, 6, 7,  # front (+z)
    0, 1, 5, 0, 5, 4,  # bottom (-y)
    3, 7, 6, 3, 6, 2,  # top   (+y)
    0, 4, 7, 0, 7, 3,  # left  (-x)
    1, 2, 6, 1, 6, 5,  # right (+x)
]
INDEX_TYPECODES = {5121: "B", 5123: "H", 5125: "I"}


def make_glb(positions=BOX_POSITIONS, indices=BOX_INDICES, index_type=5125, nodes=None,
             extensions_used=None, interleave=False, mode=None) -> bytes:
    flat = array("f", [c for p in positions for c in p])
    if interleave:
        # Each position followed by a dummy normal, as an exporter interleaving attributes would.
        mixed = array("f")
        for i in range(len(positions)):
            mixed.extend(flat[i * 3: i * 3 + 3])
            mixed.extend((0.0, 1.0, 0.0))
        position_bytes = mixed.tobytes()
    else:
        position_bytes = flat.tobytes()
    binary = position_bytes + b"\0" * (-len(position_bytes) % 4)
    position_view = {"buffer": 0, "byteOffset": 0, "byteLength": len(position_bytes)}
    if interleave:
        position_view["byteStride"] = 24
    views = [position_view]
    accessors = [{"bufferView": 0, "componentType": 5126, "count": len(positions), "type": "VEC3"}]
    primitive = {"attributes": {"POSITION": 0}}
    if mode is not None:
        primitive["mode"] = mode
    if indices is not None:
        index_bytes = array(INDEX_TYPECODES[index_type], indices).tobytes()
        views.append({"buffer": 0, "byteOffset": len(binary), "byteLength": len(index_bytes)})
        accessors.append({"bufferView": 1, "componentType": index_type, "count": len(indices),
                          "type": "SCALAR"})
        primitive["indices"] = 1
        binary += index_bytes + b"\0" * (-len(index_bytes) % 4)
    gltf = {
        "asset": {"version": "2.0"},
        "scene": 0,
        "scenes": [{"nodes": [0]}],
        "nodes": nodes or [{"mesh": 0}],
        "meshes": [{"primitives": [primitive]}],
        "accessors": accessors,
        "bufferViews": views,
        "buffers": [{"byteLength": len(binary)}],
    }
    if extensions_used:
        gltf["extensionsUsed"] = list(extensions_used)
    text = json.dumps(gltf).encode()
    text += b" " * (-len(text) % 4)
    total = 12 + 8 + len(text) + 8 + len(binary)
    return (
        struct.pack("<III", 0x46546C67, 2, total)
        + struct.pack("<II", len(text), 0x4E4F534A) + text
        + struct.pack("<II", len(binary), 0x004E4942) + binary
    )


def noisy_grid(n: int, seed: int = 1) -> bytes:
    """An n x n grid of random heights: float data that barely deflates, unlike its OBJ."""
    rng = random.Random(seed)
    positions = [(i / n, rng.random(), j / n) for i in range(n) for j in range(n)]
    indices = []
    for i in range(n - 1):
        for j in range(n - 1):
            a = i * n + j
            indices += [a, a + n, a + 1, a + 1, a + n, a + n + 1]
    return make_glb(positions, indices)


def read_stl(data: bytes) -> list[tuple]:
    """[(normal, a, b, c), ...] of a binary STL, checking its declared count."""
    (count,) = struct.unpack_from("<I", data, 80)
    assert len(data) == 84 + 50 * count, "STL size does not match its triangle count"
    out = []
    for i in range(count):
        values = struct.unpack_from("<12f", data, 84 + 50 * i)
        out.append((values[0:3], values[3:6], values[6:9], values[9:12]))
    return out
