"""mesh_export: Tripo's GLB as an STL (or OBJ) a slicer opens standing up, in millimetres."""

import math
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import mesh_export
from tests.glb_fixture import BOX_INDICES, BOX_POSITIONS, make_glb, read_stl


def _bounds(points):
    return [(round(min(p[i] for p in points), 4), round(max(p[i] for p in points), 4)) for i in range(3)]


class StlTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def convert(self, glb: bytes, kind="stl"):
        source = self.folder / "model.glb"
        source.write_bytes(glb)
        target = self.folder / f"model.{kind}"
        convert = mesh_export.glb_to_stl if kind == "stl" else mesh_export.glb_to_obj
        count = convert(source, target)
        return count, target

    def stl_points(self, glb: bytes):
        count, target = self.convert(glb)
        triangles = read_stl(target.read_bytes())
        self.assertEqual(count, len(triangles))
        return triangles, [p for t in triangles for p in t[1:]]

    def test_the_box_stands_up_100_mm_tall_centred_on_the_plate(self):
        triangles, points = self.stl_points(make_glb())
        self.assertEqual(len(triangles), 12)
        # glTF's 4-tall y is the slicer's z, scaled to 100 mm; x 2 wide -> 50; depth 1 -> 25.
        self.assertEqual(_bounds(points), [(-25.0, 25.0), (-12.5, 12.5), (0.0, 100.0)])

    def test_faces_keep_pointing_outwards_with_unit_normals(self):
        triangles, _ = self.stl_points(make_glb())
        for normal, *_ in triangles:
            self.assertAlmostEqual(math.sqrt(sum(c * c for c in normal)), 1.0, places=5)
        # glTF top (+y) is the slicer's +z, glTF front (+z) the slicer's -y.
        top = [n for n, a, b, c in triangles if min(a[2], b[2], c[2]) > 99.9]
        front = [n for n, a, b, c in triangles if max(a[1], b[1], c[1]) < -12.4]
        self.assertEqual([tuple(round(v) for v in n) for n in top], [(0, 0, 1)] * 2)
        self.assertEqual([tuple(round(v) for v in n) for n in front], [(0, -1, 0)] * 2)
        # The header says what the file is.
        _, target = self.convert(make_glb())
        self.assertTrue(target.read_bytes()[:80].startswith(b"Tripo 3D, Z up, millimetres"))

    def test_node_transforms_are_applied_down_the_hierarchy(self):
        # A parent turned 90 degrees about y (glTF up) and scaled, its child moved: the box
        # now runs 1 wide and 2 deep, still 4 tall. Moving and scaling change nothing once
        # it is centred and sized.
        half = math.sqrt(0.5)
        nodes = [
            {"children": [1], "rotation": [0, half, 0, half], "scale": [3, 3, 3]},
            {"mesh": 0, "translation": [10, 20, 30]},
        ]
        _, points = self.stl_points(make_glb(nodes=nodes))
        self.assertEqual(_bounds(points), [(-12.5, 12.5), (-25.0, 25.0), (0.0, 100.0)])

    def test_a_matrix_node_works_like_its_trs(self):
        matrix = [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 5, 5, 5, 1]
        _, points = self.stl_points(make_glb(nodes=[{"mesh": 0, "matrix": matrix}]))
        self.assertEqual(_bounds(points), [(-25.0, 25.0), (-12.5, 12.5), (0.0, 100.0)])

    def test_small_index_types_unindexed_and_interleaved_positions_all_read(self):
        expected = [(-25.0, 25.0), (-12.5, 12.5), (0.0, 100.0)]
        for glb in (make_glb(index_type=5123), make_glb(index_type=5121),
                    make_glb(interleave=True)):
            triangles, points = self.stl_points(glb)
            self.assertEqual((len(triangles), _bounds(points)), (12, expected))
        unrolled = [BOX_POSITIONS[i] for i in BOX_INDICES]
        triangles, points = self.stl_points(make_glb(positions=unrolled, indices=None))
        self.assertEqual((len(triangles), _bounds(points)), (12, expected))

    def test_what_it_cannot_read_raises_rather_than_writing_garbage(self):
        for glb in (
            b"glTF" + bytes(4000),
            b"not a model at all",
            make_glb(extensions_used=["KHR_draco_mesh_compression"]),
            make_glb(extensions_used=["EXT_meshopt_compression"]),
            make_glb(mode=0),  # points, no triangles
            make_glb(indices=[0, 1, 99]),
        ):
            with self.subTest(glb=glb[:24]):
                with self.assertRaises(mesh_export.MeshExportError):
                    self.convert(glb)

    def test_obj_shares_vertices_and_matches_the_stl(self):
        count, target = self.convert(make_glb(), kind="obj")
        lines = target.read_text().splitlines()
        vertices = [tuple(float(v) for v in line.split()[1:]) for line in lines if line.startswith("v ")]
        faces = [tuple(int(v) for v in line.split()[1:]) for line in lines if line.startswith("f ")]
        self.assertEqual((count, len(vertices), len(faces)), (12, 8, 12))
        self.assertEqual(faces[0], tuple(i + 1 for i in BOX_INDICES[:3]))  # 1-based
        _, stl_points = self.stl_points(make_glb())
        self.assertEqual(
            {tuple(round(c, 3) for c in p) for p in stl_points},
            {tuple(round(c, 3) for c in p) for p in vertices},
        )


if __name__ == "__main__":
    unittest.main()
