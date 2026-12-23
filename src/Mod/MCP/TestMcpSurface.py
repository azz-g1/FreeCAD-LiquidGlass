# SPDX-License-Identifier: LGPL-2.1-or-later

"""Tests of the tools that make faces between curves and shells of them."""

import json
import math
import unittest

import FreeCAD
import Part

from mcpserver import protocol, tools_draft, tools_inspect, tools_part, tools_surface

V = FreeCAD.Vector


def spline(*points, closed=False):
    curve = Part.BSplineCurve()
    curve.interpolate([V(*point) for point in points], PeriodicFlag=closed)
    return curve.toShape()


class TestMcpSurface(unittest.TestCase):
    def setUp(self):
        self.initial_documents = set(FreeCAD.listDocuments())
        self.addCleanup(self.close_documents)
        registries = (
            protocol.ToolRegistry(),
            protocol.ResourceRegistry(),
            protocol.PromptRegistry(),
        )
        for provider in (tools_inspect, tools_part, tools_draft, tools_surface):
            provider.register(*registries)
        self.engine = protocol.McpProtocolEngine(*registries)
        self.document = FreeCAD.newDocument("McpSurface")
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
        return json.dumps(response)

    def add(self, name, shape):
        feature = self.document.addObject("Part::Feature", name)
        feature.Shape = shape
        self.document.recompute()
        return feature

    def ref(self, name, subelement, **more):
        token = self.ok("inspect_geometry", object=name)["state_token"]
        return {"object": name, "subelement": subelement, "state_token": token, **more}

    def shape(self, result):
        return self.document.getObject(result["object"]).Shape

    def away(self, shape, *points):
        return max(shape.distToShape(Part.Vertex(V(*point)))[0] for point in points)

    def frame(self):
        """Four curves around a field of 40 x 30, not in their order."""
        for name, curve in (
            ("Front", spline((0, 0, 0), (20, 0, 8), (40, 0, 0))),
            ("Back", spline((40, 30, 0), (20, 30, -3), (0, 30, 0))),
            ("Right", spline((40, 30, 0), (40, 15, 5), (40, 0, 0))),
            ("Left", spline((0, 30, 0), (0, 15, 2), (0, 0, 0))),
        ):
            self.add(name, curve)
        return [{"object": name} for name in ("Front", "Back", "Right", "Left")]

    def tube(self):
        """A tube with a window of 20 x 16 in its side; its edges and the round face."""
        window = Part.makeBox(80, 20, 16, V(0, 20, -8))
        shape = Part.makeCylinder(30, 60, V(), V(0, 1, 0)).cut(window)
        self.add("Tube", shape)
        number, face = max(
            (
                (number, face)
                for number, face in enumerate(shape.Faces, 1)
                if isinstance(face.Surface, Part.Cylinder)
            ),
            key=lambda entry: entry[1].Area,
        )
        rim = min(face.Wires, key=lambda wire: wire.BoundBox.YLength)
        edges = [
            f"Edge{index}"
            for index, edge in enumerate(shape.Edges, 1)
            if any(edge.isSame(other) for other in rim.Edges)
        ]
        self.assertEqual(len(edges), 4)
        return edges, f"Face{number}"

    # -- faces between curves ------------------------------------------------

    def test_fill(self):
        boundary = self.frame()
        result = self.ok("surface_fill", boundary=boundary, label="Skin")
        shape = self.shape(result)
        self.assertEqual((shape.ShapeType, result["label"]), ("Face", "Skin"))
        self.assertLess(result["largest_distance"], 0.001)
        self.assertLess(self.away(shape, (20, 0, 8), (40, 15, 5), (20, 30, -3), (0, 15, 2)), 0.001)
        self.assertEqual(
            result["boundary"], ["Front:Edge1", "Right:Edge1", "Back:Edge1", "Left:Edge1"]
        )
        # It follows its curves.
        self.document.Front.Shape = spline((0, 0, 0), (20, 0, 14), (40, 0, 0))
        self.document.recompute()
        self.assertLess(self.away(self.shape(result), (20, 0, 14)), 0.001)
        for style in ("stretched", "curved"):
            other = self.ok("surface_fill", boundary=boundary, style=style)
            self.assertEqual(other["type_id"], "Surface::GeomFillSurface")
            self.assertLess(self.away(self.shape(other), (20, 0, 14), (40, 15, 5)), 0.001)
        count = len(self.document.Objects)
        self.document.undo()
        self.assertEqual(len(self.document.Objects), count - 1)

    def test_fill_through_points_and_curves(self):
        boundary = self.frame()
        self.add("Rib", spline((20, 0, 8), (20, 15, 12), (20, 30, -3)))
        result = self.ok(
            "surface_fill",
            boundary=boundary,
            through=[{"object": "Rib"}],
            points=[[10, 15, 7]],
            tolerance=0.05,
        )
        self.assertLess(self.away(self.shape(result), (20, 15, 12), (10, 15, 7)), 0.05)
        # Undo takes the points away too.
        self.document.undo()
        self.assertEqual(len(self.document.Objects), 5)

    def test_one_closed_edge_is_enough(self):
        self.ok("draft_create_curve", type="circle", radius=10)
        (circle,) = self.document.Objects
        circle.MakeFace = False
        self.document.recompute()
        flat = self.ok("surface_fill", boundary=[{"object": circle.Name}])
        self.assertAlmostEqual(self.shape(flat).Area, 314.159, 2)
        dome = self.ok("surface_fill", boundary=[{"object": circle.Name}], points=[[0, 0, 4]])
        heights = [point.z for point in self.shape(dome).tessellate(0.01)[0]]
        self.assertAlmostEqual(max(heights), 4, delta=0.1)
        self.assertLess(self.away(self.shape(dome), (0, 0, 4), (10, 0, 0)), 0.001)

    def test_fill_continues_its_neighbours(self):
        edges, face = self.tube()
        bends = {}
        for continuity in ("position", "tangent", "curvature"):
            boundary = [
                self.ref("Tube", edge, continuity=continuity)
                | ({"face": face} if continuity != "position" else {})
                for edge in edges
            ]
            result = self.ok("surface_fill", boundary=boundary)
            bends[continuity] = result.get("largest_bend")
            # The window was cut out of a cylinder; the patch is nearly that again.
            for x, y in ((0, 30), (4, 25), (-5, 35)):
                point = (math.sqrt(900 - x * x), y, x)
                self.assertLess(self.away(self.shape(result), point), 0.05)
        self.assertIsNone(bends["position"])
        self.assertLess(bends["tangent"], 0.05)
        # Two faces end at each edge of the window: the round one and that of the wall.
        self.refused(
            "FACE_REQUIRED",
            "surface_fill",
            boundary=[self.ref("Tube", edge, continuity="tangent") for edge in edges],
        )

    def test_impossible_tangents_are_refused(self):
        """A flat field cannot also leave an upright wall upwards at one of its sides."""
        self.add("Wall", Part.makePlane(20, 10, V(0, 0, -10), V(0, -1, 0), V(1, 0, 0)))
        (top,) = (
            f"Edge{number}"
            for number, edge in enumerate(self.document.Wall.Shape.Edges, 1)
            if edge.BoundBox.ZMin == edge.BoundBox.ZMax == max(self.wall_heights())
        )
        level = max(self.wall_heights())
        corners = [V(0, 0, level), V(0, 20, level), V(20, 20, level), V(20, 0, level)]
        self.add("Rest", Part.makePolygon(corners))
        rest = {"object": "Rest"}
        self.ok("surface_fill", boundary=[self.ref("Wall", top), rest])
        bent = [self.ref("Wall", top, continuity="tangent"), rest]
        self.refused("NOT_TANGENT", "surface_fill", boundary=bent, allow_clear_redo=True)

    def test_a_face_that_turns_back_is_refused(self):
        """The tangent is right, but the face goes down again where the wall came up."""
        self.add("Wall", Part.makePlane(20, 10, V(0, 0, -10), V(0, -1, 0), V(1, 0, 0)))
        top = max(range(4), key=lambda i: self.document.Wall.Shape.Edges[i].BoundBox.ZMin) + 1
        for name, z in (("Up", 15), ("Down", -15)):
            corners = [V(0, 0, 0), V(0, 0.5, z), V(20, 0.5, z), V(20, 0, 0)]
            self.add(name, Part.makePolygon(corners))
        wall = self.ref("Wall", f"Edge{top}", continuity="tangent")
        settings = {"max_angle": 20}
        self.ok("surface_fill", boundary=[wall, {"object": "Up"}], **settings)
        self.refused("FOLDED", "surface_fill", boundary=[wall, {"object": "Down"}], **settings)

    def wall_heights(self):
        return [vertex.Z for vertex in self.document.Wall.Shape.Vertexes]

    def test_wrong_boundaries_are_refused(self):
        boundary = self.frame()
        self.add("Short", spline((0, 33, 0), (0, 15, 2), (0, 0, 0)))
        gap = [*boundary[:3], {"object": "Short"}]
        for style in ("filled", "stretched"):
            text = self.refused("BOUNDARY_OPEN", "surface_fill", boundary=gap, style=style)
            self.assertIn("3 mm", text)
        self.refused("BOUNDARY_OPEN", "surface_fill", boundary=boundary[:3])
        self.refused("given twice", "surface_fill", boundary=[*boundary, boundary[0]])
        tangent = [{**entry, "continuity": "tangent"} for entry in boundary]
        self.refused("FACE_REQUIRED", "surface_fill", boundary=tangent)
        self.refused(
            "INVALID_ARGUMENT",
            "surface_fill",
            boundary=boundary,
            style="curved",
            points=[[20, 15, 5]],
        )
        without_token = {"object": "Front", "subelement": "Edge1"}
        self.refused("STATE_TOKEN_REQUIRED", "surface_fill", boundary=[without_token])
        link = self.document.addObject("App::Link", "Copy")
        link.LinkedObject = self.document.Front
        self.document.recompute()
        self.refused("UNSUPPORTED_OBJECT", "surface_fill", boundary=[{"object": "Copy"}])

    def test_a_moved_container(self):
        """Places are those of the document, also if the part with the curves was moved."""
        boundary = self.frame()
        part = self.document.addObject("App::Part", "Part")
        part.addObjects([self.document.getObject(item["object"]) for item in boundary])
        part.Placement.Base = V(100, 0, 0)
        self.document.recompute()
        result = self.ok("surface_fill", boundary=boundary, points=[[120, 15, 9]])
        made = self.document.getObject(result["object"])
        self.assertIs(made.getParentGeoFeatureGroup(), part)
        self.assertLess(self.away(made.Shape, (20, 15, 9), (20, 0, 8)), 0.01)
        report = self.ok("surface_inspect", object=made.Name)
        self.assertTrue(all(edge["middle"][0] > 99.9 for edge in report["open_edges"]))
        self.add("Outside", Part.makeCircle(5))
        mixed = [boundary[0], {"object": "Outside"}]
        self.refused("CONTAINER_MISMATCH", "surface_loft", curves=mixed)

    # -- lofts ---------------------------------------------------------------

    def ribs(self):
        self.add("A", spline((0, 0, 0), (20, 0, 8), (40, 0, 0)))
        self.add("B", spline((0, 20, 5), (20, 20, 18), (40, 20, 5)))
        self.add("C", spline((40, 40, 0), (20, 40, 8), (0, 40, 0)))  # the other way

    def test_loft(self):
        self.ribs()
        result = self.ok("surface_loft", curves=[{"object": name} for name in "ABC"])
        self.assertEqual(result["type_id"], "Part::Loft")
        self.assertAlmostEqual(self.shape(result).Area, 2057.6, delta=1)
        self.assertLess(result["largest_distance"], 0.001)
        # Single edges cannot be turned, so a twisted surface is refused.
        edges = [self.ref(name, "Edge1") for name in "ABC"]
        self.refused("CURVES_TWISTED", "surface_loft", curves=edges)
        two = self.ok("surface_loft", curves=edges[:2])
        self.assertEqual(two["type_id"], "Surface::Sections")
        self.assertLess(self.away(self.shape(two), (20, 0, 8), (20, 20, 18)), 0.001)
        self.refused("INVALID_ARGUMENT", "surface_loft", curves=edges[:2], ruled=True)

    def test_loft_of_closed_curves(self):
        self.add("Low", Part.makeCircle(10))
        self.add("Middle", Part.makeCircle(6, V(0, 0, 10)))
        self.add("High", Part.makeCircle(8, V(0, 0, 20), V(0, 0, -1)))
        turned = Part.makeCircle(8, V(0, 0, 20))
        turned.rotate(V(), V(0, 0, 1), 90)
        self.add("Turned", turned)
        names = [{"object": name} for name in ("Low", "Middle", "High")]
        solid = self.ok("surface_loft", curves=names, solid=True)
        self.assertEqual(solid["solid_count"], 1)
        self.assertGreater(solid["volume"], math.pi * 36 * 20)
        for last in ("High", "Turned"):
            edges = [self.ref(name, "Edge1") for name in ("Low", "Middle", last)]
            self.refused("CURVES_TWISTED", "surface_loft", curves=edges)
        self.ribs()
        self.refused(
            "NOT_SOLID", "surface_loft", curves=[{"object": "A"}, {"object": "B"}], solid=True
        )

    # -- extending and joining -----------------------------------------------

    def test_extend(self):
        self.add("Block", Part.makeBox(20, 10, 5).cut(Part.makeCylinder(2, 9, V(10, 5, -1))))
        shape = self.document.Block.Shape
        (top,) = (n for n, f in enumerate(shape.Faces, 1) if f.BoundBox.ZMin > 4.9)
        arguments = {
            "object": "Block",
            "face": f"Face{top}",
            "state_token": self.ref("Block", "")["state_token"],
        }
        result = self.ok("surface_extend", distance=3, **arguments)
        box = self.shape(result).BoundBox
        self.assertAlmostEqual(box.XMin, -3, 3)
        self.assertAlmostEqual(box.XMax, 23, 3)
        self.assertAlmostEqual(box.YLength, 16, 3)
        self.assertTrue(result["covers_trimmed_parts"])  # the hole is gone
        (side,) = (
            f"Edge{n}"
            for n, e in enumerate(shape.Edges, 1)
            if e.BoundBox.ZMin > 4.9 and e.BoundBox.XMin > 19.9
        )
        one = self.shape(self.ok("surface_extend", distance=7, edges=[side], **arguments)).BoundBox
        self.assertAlmostEqual(one.XMax, 27, 3)
        self.assertAlmostEqual(one.XMin, 0, 3)
        (rim,) = (
            f"Edge{n}"
            for n, e in enumerate(shape.Edges, 1)
            if e.BoundBox.ZMin > 4.9 and isinstance(e.Curve, Part.Circle)
        )
        self.refused("NOT_A_SIDE", "surface_extend", distance=7, edges=[rim], **arguments)

    def test_extend_round_faces(self):
        self.add("Arch", Part.makeCylinder(10, 20, V(), V(0, 0, 1), 120).Faces[0])
        arguments = {**self.ref("Arch", "Face1"), "face": "Face1"}
        del arguments["subelement"]
        result = self.ok("surface_extend", distance=5, **arguments)
        # 5 mm more on each side, along the arc and along the axis.
        wanted = (10 * math.radians(120) + 10) * 30
        self.assertAlmostEqual(self.shape(result).Area, wanted, delta=wanted * 0.001)
        self.refused("OVERLAPS_ITSELF", "surface_extend", distance=30, **arguments)
        self.add("Pipe", Part.makeCylinder(10, 20).Faces[0])
        arguments = {**self.ref("Pipe", "Face1"), "face": "Face1"}
        del arguments["subelement"]
        result = self.ok("surface_extend", distance=5, **arguments)
        self.assertAlmostEqual(self.shape(result).BoundBox.ZLength, 30, 2)
        self.assertAlmostEqual(self.shape(result).Area, 2 * math.pi * 10 * 30, delta=2)
        cap = Part.makeSphere(10, V(), V(0, 0, 1), 0, 60, 90).Faces
        self.add("Cap", max(cap, key=lambda face: isinstance(face.Surface, Part.Sphere)))
        arguments = {**self.ref("Cap", "Face1"), "face": "Face1"}
        del arguments["subelement"]
        self.ok("surface_extend", distance=2, **arguments)
        self.refused("OVERLAPS_ITSELF", "surface_extend", distance=8, **arguments)

    def test_blend_curve(self):
        arc = Part.Arc(V(0, 0, 0), V(7, 3, 0), V(10, 10, 0)).toShape()
        self.add("Arc", arc)
        self.add("Line", Part.makeLine(V(40, 30, 5), V(20, 30, 5)))
        result = self.ok("surface_blend_curve", start={"object": "Arc"}, end={"object": "Line"})
        self.assertEqual((result["start"]["at"], result["end"]["at"]), ("end", "end"))
        (curve,) = self.shape(result).Edges
        ends = curve.valueAt(curve.FirstParameter), curve.valueAt(curve.LastParameter)
        self.assertTrue(ends[0].isEqual(V(10, 10, 0), 1e-6))
        self.assertTrue(ends[1].isEqual(V(20, 30, 5), 1e-6))
        self.assertAlmostEqual(
            curve.curvatureAt(curve.FirstParameter), arc.curvatureAt(arc.LastParameter), 5
        )
        # On from the arc, and into the line without turning back.
        self.assertTrue(curve.tangentAt(curve.LastParameter).isEqual(V(1, 0, 0), 1e-6))
        other = self.ok(
            "surface_blend_curve",
            start={"object": "Arc", "at": "start", "continuity": "tangent"},
            end={"object": "Line", "at": "start", "continuity": "position", "tension": 0.5},
        )
        (curve,) = self.shape(other).Edges
        leaving = curve.tangentAt(curve.FirstParameter)
        self.assertLess(leaving.dot(arc.tangentAt(arc.FirstParameter)), -0.9999)
        self.add("Circle", Part.makeCircle(5))
        self.refused(
            "INVALID_ARGUMENT",
            "surface_blend_curve",
            start={"object": "Circle"},
            end={"object": "Line"},
        )

    # -- shells --------------------------------------------------------------

    def walls(self, lift=0.0):
        for number, face in enumerate(Part.makeBox(10, 10, 10).Faces):
            if number % 2:
                face.reverse()
            if face.CenterOfMass.z > 9.9:
                face.translate(V(0, 0, lift))
            self.add(f"Wall{number}", face)
        return [{"object": f"Wall{number}"} for number in range(6)]

    def test_sew(self):
        walls = self.walls()
        result = self.ok("surface_sew", faces=walls, solid=True)
        self.assertTrue(result["closed"])
        self.assertEqual(result["open_edge_count"], 0)
        self.assertAlmostEqual(result["solid"]["volume"], 1000)
        solid = self.document.getObject(result["solid"]["object"])
        self.assertTrue(solid.Shape.Faces[0].isValid())
        self.assertFalse(self.document.Wall0.Visibility)
        self.document.undo()
        self.assertEqual(len(self.document.Objects), 6)
        self.assertTrue(self.document.Wall0.Visibility)
        lid_off = [wall for wall in walls if self.zmin(wall) < 9.9]
        shell = self.ok("surface_sew", faces=lid_off, allow_clear_redo=True)
        self.assertFalse(shell["closed"])
        self.assertEqual(shell["open_edge_count"], 4)
        self.assertNotIn("largest_gap", shell)
        self.refused("NOT_CLOSED", "surface_sew", faces=lid_off, solid=True)

    def zmin(self, reference):
        return self.document.getObject(reference["object"]).Shape.BoundBox.ZMin

    def test_sew_with_gaps(self):
        walls = self.walls(lift=0.05)
        text = self.refused("NOT_JOINED", "surface_sew", faces=walls, solid=True)
        self.assertIn('largest_gap\\":0.05', text.replace(" ", ""))
        result = self.ok("surface_sew", faces=walls, tolerance=0.1)
        self.assertTrue(result["closed"])
        self.refused("two faces", "surface_sew", faces=walls[:1])

    def test_thicken_a_sewn_skin(self):
        skin = self.ok("surface_fill", boundary=self.frame())
        solid = self.ok(
            "part_modify", operation="Offset3D", object=skin["object"], offset=2, fill=True
        )
        self.assertEqual(solid["solid_count"], 1)
        self.assertAlmostEqual(solid["volume"], 2 * self.shape(skin).Area, delta=150)

    def test_inspect(self):
        box = Part.makeBox(20, 20, 10)
        upright = [edge for edge in box.Edges if edge.BoundBox.ZLength > 9]
        self.add("Block", box.makeFillet(3, upright))
        report = self.ok("surface_inspect", object="Block")
        self.assertTrue(report["closed"])
        self.assertEqual(report["open_edge_count"], 0)
        # Eight upright seams are smooth, the rims of top and bottom are not.
        self.assertEqual(
            report["joint_counts"], {"sharp": 16, "tangent": 8, "curvature": 0, "unknown": 0}
        )
        self.assertAlmostEqual(report["joints"][0]["angle"], 90)
        self.assertAlmostEqual(report["smallest_radii"][0]["radius"], 3)
        self.assertEqual(len(report["smallest_radii"]), 4)
        # Two halves of one cylinder have the same bend at their seam.
        halves = [Part.makeCylinder(5, 9, V(), V(0, 0, 1), 180).Faces[0] for _ in range(2)]
        halves[1].rotate(V(), V(0, 0, 1), 180)
        self.add("One", halves[0])
        self.add("Two", halves[1])
        pipe = self.ok("surface_sew", faces=[{"object": "One"}, {"object": "Two"}])
        report = self.ok("surface_inspect", object=pipe["object"])
        self.assertEqual(report["joint_counts"]["curvature"], 2)
        self.assertEqual(report["open_edge_count"], 4)
        self.refused("NO_FACES", "surface_inspect", object=self.line())

    def line(self):
        return self.add("Line", Part.makeLine(V(), V(1, 0, 0))).Name
