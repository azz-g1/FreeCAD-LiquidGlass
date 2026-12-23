# SPDX-License-Identifier: LGPL-2.1-or-later

"""Tests of the tools that make parts from scans."""

import json
import math
import unittest

import FreeCAD
import Mesh
import MeshPart
import numpy
import Part

from mcpserver import protocol, tools_inspect, tools_points, tools_reverse


def vector(*values):
    return FreeCAD.Vector(*values)


class TestMcpReverse(unittest.TestCase):
    def setUp(self):
        self.initial_documents = set(FreeCAD.listDocuments())
        self.addCleanup(self.close_documents)
        registries = (
            protocol.ToolRegistry(),
            protocol.ResourceRegistry(),
            protocol.PromptRegistry(),
        )
        for provider in (tools_inspect, tools_points, tools_reverse):
            provider.register(*registries)
        self.engine = protocol.McpProtocolEngine(*registries)
        self.document = FreeCAD.newDocument("McpReverse")
        self.document.UndoMode = 1

    def close_documents(self):
        for name in set(FreeCAD.listDocuments()) - self.initial_documents:
            FreeCAD.closeDocument(name)

    def call(self, name, /, **arguments):
        message = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
        return self.engine.handle(message)

    def ok(self, name, /, **arguments):
        response = self.call(name, **arguments)
        self.assertIn("result", response, response)
        self.assertFalse(response["result"].get("isError"), response)
        return json.loads(response["result"]["content"][0]["text"])

    def refused(self, code, name, /, **arguments):
        before = [obj.Name for obj in self.document.Objects], self.document.UndoCount
        response = self.call(name, **arguments)
        self.assertIn(code, json.dumps(response), response)
        after = [obj.Name for obj in self.document.Objects], self.document.UndoCount
        self.assertEqual(after, before)

    def cloud(self, points, placement=None, **lists):
        cloud = tools_points._Cloud(numpy.array(points, dtype=float), **lists)
        obj = tools_points._new_object(self.document, {}, cloud, "Scan", placement)
        self.document.clearUndos()
        return obj

    def scan(self, shape, step=0.9, noise=0.03, keep=None, placement=None):
        """Measure a shape as a scanner does, without telling the directions."""
        source = self.document.addObject("Part::Feature", "Source")
        source.Shape = shape
        corners = tools_points._facets(self.document, source, 0.02)
        points, facet = tools_points._surface_points(corners, step, "Source")
        if keep is not None:
            points = points[keep(tools_points._normals(corners)[facet])]
        self.document.removeObject(source.Name)
        points = points + numpy.random.default_rng(4).normal(0, noise, points.shape)
        return self.cloud(points, placement)

    @staticmethod
    def block():
        """A block with a step, a hole and a boss."""
        shape = Part.makeBox(60, 40, 20).cut(Part.makeCylinder(6, 40, vector(15, 12, -5)))
        shape = shape.fuse(Part.makeBox(15, 40, 20, vector(45, 0, 20)))
        return shape.fuse(Part.makeCylinder(8, 30, vector(20, 28, 0))).removeSplitter()

    def differ(self, made, shape):
        found = self.document.getObject(made["object"]).Shape
        self.assertTrue(found.isValid())
        return found.cut(shape).Volume + shape.cut(found).Volume

    # -- shapes ----------------------------------------------------------------

    def test_shapes_are_found_and_measured(self):
        scan = self.scan(self.block())
        found = self.ok("reverse_find_shapes", object=scan.Name)
        self.assertEqual(self.document.UndoCount, 0)
        kinds = [shape["kind"] for shape in found["shapes"]]
        self.assertEqual((kinds.count("plane"), kinds.count("cylinder"), len(kinds)), (9, 2, 11))
        hole, boss = sorted(
            (shape for shape in found["shapes"] if shape["kind"] == "cylinder"),
            key=lambda shape: shape["radius"],
        )
        self.assertAlmostEqual(hole["radius"], 6, delta=0.03)
        self.assertAlmostEqual(boss["radius"], 8, delta=0.03)
        self.assertIn("hole", hole["side"])
        self.assertEqual(boss["side"], "outside")
        numpy.testing.assert_allclose(hole["from"][:2], (15, 12), atol=0.03)
        self.assertGreater(hole["around"], 340)
        top = next(s for s in found["shapes"] if s.get("offset", 0) > 39 and s["normal"][2] > 0.9)
        self.assertAlmostEqual(top["offset"], 40, delta=0.02)
        bottom = next(s for s in found["shapes"] if s.get("normal", [0, 0, 0])[2] < -0.9)
        self.assertAlmostEqual(bottom["offset"], 0, delta=0.02)
        again = self.ok("reverse_find_shapes", object=scan.Name)
        self.assertEqual(again["shapes"], found["shapes"])
        only = self.ok("reverse_find_shapes", object=scan.Name, kinds=["cylinder"], max_shapes=1)
        self.assertEqual([shape["kind"] for shape in only["shapes"]], ["cylinder"])

    def test_cone_and_sphere(self):
        shape = Part.makeCone(20, 8, 30).fuse(Part.makeSphere(8, vector(0, 0, 30)))
        shape = shape.fuse(Part.makeCylinder(20, 10, vector(0, 0, -10))).removeSplitter()
        scan = self.scan(shape)
        found = self.ok("reverse_find_shapes", object=scan.Name)["shapes"]
        by_kind = {shape["kind"]: shape for shape in found}
        self.assertEqual(sorted(by_kind), ["cone", "cylinder", "plane", "sphere"])
        self.assertEqual(len(found), 4)
        self.assertAlmostEqual(by_kind["sphere"]["radius"], 8, delta=0.06)
        angle = 2 * math.degrees(math.atan(0.4))
        self.assertAlmostEqual(by_kind["cone"]["angle"], angle, delta=0.3)
        ends = sorted((by_kind["cone"]["radius_from"], by_kind["cone"]["radius_to"]))
        numpy.testing.assert_allclose(ends, (8, 20), atol=0.6)
        made = self.ok("reverse_solid", object=scan.Name)
        self.assertEqual(made["faces"], 4)
        self.assertLess(self.differ(made, shape), 0.004 * shape.Volume)

    def test_faces_for_shapes(self):
        scan = self.scan(self.block())
        made = self.ok("reverse_make_faces", object=scan.Name, shapes=[1, 4, 6], label="Sides")
        self.assertEqual([face["shape"] for face in made["faces"]], [1, 4, 6])
        group = self.document.getObject(made["object"])
        self.assertEqual((group.Label, len(group.Group)), ("Sides", 3))
        for obj in group.Group:
            self.assertTrue(obj.Shape.isValid())
            self.assertEqual(len(obj.Shape.Faces), 1)
        bottom, side, hole = (obj.Shape for obj in group.Group)
        self.assertEqual(len(bottom.Wires), 2)  # the outline and that of the hole
        self.assertAlmostEqual(bottom.Area, 2287, delta=350)
        self.assertAlmostEqual(side.Area, 1500, delta=300)  # an L; the area around it is 2400
        self.assertIsInstance(hole.Faces[0].Surface, Part.Cylinder)
        self.assertEqual(self.document.UndoCount, 1)
        self.document.undo()
        self.assertEqual(len(self.document.Objects), 1)
        self.refused("INVALID_ARGUMENT", "reverse_make_faces", object=scan.Name, shapes=[50])

    # -- solids ----------------------------------------------------------------

    def test_solid_with_exact_sizes(self):
        shape = self.block()
        scan = self.scan(shape)
        measured = self.ok("reverse_solid", object=scan.Name)
        self.assertEqual((measured["faces"], measured["solids"]), (11, 1))
        self.assertLess(self.differ(measured, shape), 0.002 * shape.Volume)
        self.assertLess(measured["mean_distance"], 0.06)
        self.assertEqual(measured["notes"], [])
        self.assertFalse(scan.Visibility)
        exact = self.ok("reverse_solid", object=scan.Name, round_to=0.1)
        self.assertAlmostEqual(exact["volume"], shape.Volume, 1)
        self.assertLess(self.differ(exact, shape), 0.01)

    def test_side_that_was_not_scanned(self):
        shape = self.block()
        scan = self.scan(shape, keep=lambda normals: normals[:, 2] > -0.9)
        made = self.ok("reverse_solid", object=scan.Name)
        self.assertLess(self.differ(made, shape), 0.003 * shape.Volume)
        self.assertGreater(float(made["surface_without_points"][:-2]), 10)
        self.assertIn("no points", made["notes"][0])

    def test_rounded_edges(self):
        shape = Part.makeBox(60, 40, 12)
        upright = [edge for edge in shape.Edges if abs(edge.tangentAt(0).z) > 0.9]
        shape = shape.makeFillet(5, upright).cut(Part.makeCylinder(8, 30, vector(30, 20, -5)))
        scan = self.scan(shape, step=0.7, noise=0.02)
        found = self.ok("reverse_find_shapes", object=scan.Name)["shapes"]
        self.assertEqual(len([s for s in found if "rounds_edge_between" in s]), 4)
        made = self.ok("reverse_solid", object=scan.Name, round_to=0.5)
        self.assertEqual((made["rounded_edges"], made["faces"]), (4, 11))
        self.assertLess(self.differ(made, shape), 0.002 * shape.Volume)

    def test_turned_and_far_away(self):
        shape = self.block()
        place = FreeCAD.Placement(vector(3e5, -2e5, 40), FreeCAD.Rotation(vector(1, 2, 3), 37))
        scan = self.scan(shape, placement=place)
        made = self.ok("reverse_solid", object=scan.Name)
        self.assertEqual(made["faces"], 11)
        found = self.document.getObject(made["object"]).Shape.copy()
        found.transformShape(place.inverse().toMatrix())
        self.assertLess(found.cut(shape).Volume + shape.cut(found).Volume, 0.003 * shape.Volume)

    def test_mesh_as_source(self):
        shape = self.block()
        obj = self.document.addObject("Mesh::Feature", "Mesh")
        obj.Mesh = MeshPart.meshFromShape(Shape=shape, LinearDeflection=0.05, AngularDeflection=0.3)
        made = self.ok("reverse_solid", object="Mesh")
        self.assertEqual(made["faces"], 11)
        self.assertLess(self.differ(made, shape), 0.002 * shape.Volume)

    def test_free_form_is_no_machined_part(self):
        around, up = numpy.random.default_rng(2).random((2, 6000))
        around, up = around * 2 * math.pi, up * 60
        radius = 20 + 5 * numpy.sin(up / 9) + 4 * numpy.sin(3 * around)
        points = numpy.c_[radius * numpy.cos(around), radius * numpy.sin(around), up]
        scan = self.cloud(points)
        response = self.call("reverse_solid", object=scan.Name)
        text = json.dumps(response)
        self.assertTrue(any(word in text for word in ("NO_SHAPES", "NOT_CLOSED", "Many points")))

    # -- meshes ----------------------------------------------------------------

    def test_mesh_of_a_scan(self):
        shape = self.block()
        scan = self.scan(shape)
        made = self.ok("reverse_mesh", object=scan.Name, label="Print")
        self.assertTrue(made["is_closed"])
        self.assertEqual(made["separate_parts"], 1)
        self.assertLess(made["mean_distance"], 0.1)
        self.assertAlmostEqual(made["volume"], shape.Volume, delta=0.005 * shape.Volume)
        self.assertEqual(self.document.getObject(made["object"]).Label, "Print")
        standing = self.scan(shape, keep=lambda normals: normals[:, 2] > -0.9)
        guessed = self.ok("reverse_mesh", object=standing.Name)
        self.assertIn("flat_bottom", " ".join(guessed["notes"]))
        flat = self.ok("reverse_mesh", object=standing.Name, flat_bottom=True)
        self.assertTrue(flat["is_closed"])
        self.assertAlmostEqual(flat["volume"], shape.Volume, delta=0.01 * shape.Volume)
        self.assertAlmostEqual(flat["size"][2], 40, delta=0.8)
        mesh = self.document.getObject(flat["object"]).Mesh
        self.assertEqual(len(mesh.foraminate((15, 12, -9), (0, 0, 1))), 0)  # the hole goes through
        wrong = {"closed": False, "flat_bottom": True}
        self.refused("INVALID_ARGUMENT", "reverse_mesh", object=scan.Name, **wrong)
        rough = self.ok("reverse_mesh", object=scan.Name, detail=5)
        self.assertLess(rough["facets"], made["facets"])
        top = self.ok("reverse_mesh", object=scan.Name, closed=False, box_min=[-1, -1, 19])
        self.assertFalse(top["is_closed"])
        mesh = self.document.getObject(top["object"]).Mesh
        self.assertGreater(mesh.BoundBox.ZMin, 18.9)
        self.refused("INVALID_ARGUMENT", "reverse_mesh", object=made["object"])

    def test_gaps_in_a_mesh_are_closed(self):
        ball = MeshPart.meshFromShape(Shape=Part.makeSphere(10), LinearDeflection=0.1)
        points, facets = ball.Topology
        # A facet is missing beside an edge that has another point in its middle.
        first, second, third = facets[40]
        points = [*points, (points[first] + points[second]) / 2]
        middle = len(points) - 1
        facets = [facet for index, facet in enumerate(facets) if index not in (40, 90)]
        facets += [(first, middle, third), (middle, second, third)]
        mesh = Mesh.Mesh([[points[corner] for corner in facet] for facet in facets])
        self.assertFalse(mesh.isSolid())
        tools_reverse._close(mesh)
        self.assertTrue(mesh.isSolid())
        self.assertEqual(mesh.countNonUniformOrientedFacets(), 0)

    # -- surfaces and curves -----------------------------------------------------

    @staticmethod
    def wave(noise):
        random = numpy.random.default_rng(3)
        x, y = random.random((2, 5000)) * [[100], [60]]
        z = 10 * numpy.sin(x / 20) * numpy.cos(y / 25)
        return numpy.c_[x, y, z] + random.normal(0, noise, (5000, 3))

    def test_free_form_surface(self):
        scan = self.cloud(self.wave(0.02))
        made = self.ok("reverse_fit_surface", object=scan.Name)
        self.assertLess(made["mean_distance"], 0.03)
        self.assertGreater(float(made["points_within_tolerance"][:-2]), 98)
        face = self.document.getObject(made["object"]).Shape
        self.assertEqual((len(face.Faces), face.isValid()), (1, True))
        self.assertAlmostEqual(face.distToShape(Part.Vertex(31.4, 25, 8.49 * 0.636))[0], 0, delta=4)
        larger = self.ok("reverse_fit_surface", object=scan.Name, extend=10, poles=8)
        self.assertGreater(larger["area"], 1.2 * made["area"])
        self.assertEqual(larger["poles"], [8, 8])
        part = self.scan(self.block())
        self.refused("FOLDED", "reverse_fit_surface", object=part.Name)
        few = self.cloud(self.wave(0)[:40])
        self.refused("TOO_FEW_POINTS", "reverse_fit_surface", object=few.Name)

    def test_curves(self):
        turn = numpy.linspace(0, 2 * math.pi, 200)[:-1]
        ring = numpy.c_[50 * numpy.cos(turn), 30 * numpy.sin(turn), 5 * numpy.sin(3 * turn)]
        mixed = self.cloud(ring[numpy.random.default_rng(1).permutation(len(ring))])
        made = self.ok("reverse_fit_curve", object=mixed.Name, closed=True)
        self.assertTrue(made["is_closed"])
        self.assertLess(made["largest_distance"], 0.02)
        length = numpy.linalg.norm(numpy.diff(ring[[*range(199), 0]], axis=0), axis=1).sum()
        self.assertAlmostEqual(made["length"], length, delta=0.5)

        turn = numpy.linspace(1, 3, 30)
        arc = numpy.c_[10 + 7 * numpy.cos(turn), 0 * turn + 4, 7 * numpy.sin(turn)].tolist()
        made = self.ok("reverse_fit_curve", points=arc, kind="circle")
        self.assertAlmostEqual(made["radius"], 7, 4)
        numpy.testing.assert_allclose(made["center"], (10, 4, 0), atol=1e-3)
        self.assertAlmostEqual(made["around"], math.degrees(2), 1)
        edge = self.document.getObject(made["object"]).Shape
        self.assertAlmostEqual(edge.distToShape(Part.Vertex(*arc[7]))[0], 0, 4)
        full = self.ok("reverse_fit_curve", points=arc, kind="circle", closed=True)
        self.assertTrue(full["is_closed"])

        bent = [[0, 0, 0], [10, 0, 0.1], [20, 0, 0]]
        line = self.ok("reverse_fit_curve", points=bent, kind="line")
        self.assertAlmostEqual(line["length"], 20, 2)
        straight = [[0, 0, 0], [1, 1, 1], [2, 2, 2]]
        self.refused("NO_CURVE", "reverse_fit_curve", points=straight, kind="circle")
        self.refused("TOO_FEW_POINTS", "reverse_fit_curve", points=straight)
        self.refused("INVALID_ARGUMENT", "reverse_fit_curve")
        lines = numpy.r_[ring[:60], ring[:60] + [0, 0, 500]]
        self.refused("NOT_ONE_LINE", "reverse_fit_curve", object=self.cloud(lines).Name)

    def test_wrong_sources(self):
        box = self.document.addObject("Part::Box", "Box")
        self.document.recompute()
        self.document.clearUndos()
        for tool in ("reverse_find_shapes", "reverse_solid", "reverse_mesh", "reverse_fit_surface"):
            self.refused("INVALID_ARGUMENT", tool, object=box.Name)
            self.refused("OBJECT_NOT_FOUND", tool, object="Nothing")
        few = self.cloud(numpy.eye(3))
        self.refused("EMPTY_CLOUD", "reverse_find_shapes", object=few.Name)
        same = self.cloud(numpy.repeat(self.wave(0)[:50], 5, axis=0))
        self.refused("DUPLICATE_POINTS", "reverse_find_shapes", object=same.Name)


if __name__ == "__main__":
    unittest.main()
