# SPDX-License-Identifier: LGPL-2.1-or-later

"""Tests of the boundaries that Surface::Filling takes."""

import math
import unittest

import FreeCAD
import Part
import Surface  # noqa: F401  -- registers the surface objects

vec = FreeCAD.Vector


class TestFilling(unittest.TestCase):
    def setUp(self):
        self.document = FreeCAD.newDocument("SurfaceFilling")

    def tearDown(self):
        FreeCAD.closeDocument(self.document.Name)

    def fill(self, *shapes):
        edges = []
        for shape in shapes:
            source = self.document.addObject("Part::Feature", "Source")
            source.Shape = shape
            edges += [(source, f"Edge{number}") for number in range(1, len(shape.Edges) + 1)]
        filling = self.document.addObject("Surface::Filling", "Filling")
        filling.BoundaryEdges = edges
        filling.BoundaryFaces = [""] * len(edges)
        filling.BoundaryOrder = [0] * len(edges)
        self.document.recompute()
        return filling

    def test_one_closed_edge(self):
        filling = self.fill(Part.makeCircle(10))
        self.assertTrue(filling.isValid())
        self.assertTrue(filling.Shape.isValid())
        self.assertAlmostEqual(filling.Shape.Area, 100 * math.pi, 3)

    def test_one_open_edge_makes_no_face(self):
        filling = self.fill(Part.makeLine(vec(), vec(10, 0, 0)))
        self.assertFalse(filling.isValid())

    def test_edges_that_share_only_some_vertices(self):
        corners = vec(0, 0, 0), vec(0, 20, 0), vec(20, 20, 0), vec(20, 0, 0)
        three = Part.makePolygon(corners)
        for line in (corners[0], corners[3]), (corners[3], corners[0]):
            for shapes in (Part.makeLine(*line), three), (three, Part.makeLine(*line)):
                filling = self.fill(*shapes)
                self.assertTrue(filling.isValid())
                self.assertTrue(filling.Shape.isValid())
                self.assertAlmostEqual(filling.Shape.Area, 400, 3)

    def test_tangent_to_faces_of_two_objects(self):
        """A gap between two halves of a cylinder is filled with a cylinder again."""
        half = Part.makeCylinder(10, 30, vec(), vec(0, 0, 1), 150).Faces[0]
        source = self.document.addObject("Part::Feature", "Half")
        source.Shape = half
        first = [i for i, e in enumerate(half.Edges, 1) if isinstance(e.Curve, Part.Line)]
        points = [half.Edges[i - 1].Vertexes for i in first]
        low, high = ([min(v, key=f).Point for v in points] for f in (lambda v: v.Z, lambda v: -v.Z))
        rims = self.document.addObject("Part::Feature", "Rims")
        rims.Shape = Part.Compound(
            [
                Part.Arc(a, vec(10 * math.cos(m), 10 * math.sin(m), a.z), b).toShape()
                for (a, b), m in ((low, math.radians(255)), (high, math.radians(255)))
            ]
        )
        filling = self.document.addObject("Surface::Filling", "Filling")
        filling.BoundaryEdges = [
            (source, f"Edge{first[0]}"),
            (rims, "Edge1"),
            (source, f"Edge{first[1]}"),
            (rims, "Edge2"),
        ]
        filling.BoundaryFaces = ["Face1", "", "Face1", ""]
        filling.BoundaryOrder = [1, 0, 1, 0]
        self.document.recompute()
        self.assertTrue(filling.isValid())
        self.assertTrue(filling.Shape.isValid())
        face = filling.Shape.Faces[0]
        for number in first:
            edge = half.Edges[number - 1]
            for point in edge.discretize(7)[1:-1]:
                normals = [f.normalAt(*f.Surface.parameter(point)) for f in (face, half)]
                angle = math.degrees(normals[0].getAngle(normals[1]))
                self.assertLess(min(angle, 180 - angle), 0.5)


if __name__ == "__main__":
    unittest.main()
