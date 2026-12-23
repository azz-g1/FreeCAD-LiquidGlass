# SPDX-License-Identifier: LGPL-2.1-or-later

"""Tests of the Geometric Sight tools, state tokens and ``freecad://`` resources.

Tools are called through the protocol engine, so that the argument schemas and the
shape of the results are checked too.
"""

import importlib.util
import json
import math
import sys
import types
import unittest
from unittest import mock

import FreeCAD
import Part

import mcpserver
from mcpserver import guards, protocol, tools_inspect

_MUTATING = {"clear_selection", "set_selection"}
_READING = {
    "check_geometry",
    "check_interference",
    "get_document_tree",
    "get_object_info",
    "get_selection",
    "inspect_geometry",
    "inspect_subelements",
    "inspect_topology",
    "measure_distance",
    "slice_geometry",
}
_BOUNDS = ("XMin", "XMax", "YMin", "YMax", "ZMin", "ZMax")


def _registries():
    registries = (protocol.ToolRegistry(), protocol.ResourceRegistry())
    return registries + (protocol.PromptRegistry(),)


class _FakeSelection:
    """The part of ``FreeCADGui.Selection`` that the tools use."""

    def __init__(self):
        self.picks = []

    def getSelectionEx(self, document, resolve):
        entries = {}
        for name, sub in self.picks:
            entries.setdefault(name, []).append(sub)
        return [
            types.SimpleNamespace(ObjectName=name, SubElementNames=tuple(s for s in subs if s))
            for name, subs in entries.items()
        ]

    def addSelection(self, document, name, sub):
        self.picks.append((name, sub))

    def clearSelection(self, document):
        self.picks.clear()


class _SightTestCase(unittest.TestCase):
    def setUp(self):
        self.initial_documents = set(FreeCAD.listDocuments())
        self.addCleanup(self.close_documents)
        registries = _registries()
        tools_inspect.register(*registries)
        self.engine = protocol.McpProtocolEngine(*registries)
        self.document = FreeCAD.newDocument("McpSight")

    def close_documents(self):
        for name in set(FreeCAD.listDocuments()) - self.initial_documents:
            FreeCAD.closeDocument(name)

    def request(self, method, **params):
        return self.engine.handle({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})

    def call(self, tool, **arguments):
        arguments.setdefault("document", self.document.Name)
        response = self.request("tools/call", name=tool, arguments=arguments)
        self.assertIn("result", response, response)
        result = response["result"]
        self.assertEqual(result["content"][0]["type"], "text")
        self.assertEqual(json.loads(result["content"][0]["text"]), result["structuredContent"])
        return result

    def ok(self, tool, **arguments):
        result = self.call(tool, **arguments)
        self.assertFalse(result["isError"], result["structuredContent"])
        return result["structuredContent"]

    def refused(self, code, tool, **arguments):
        result = self.call(tool, **arguments)
        self.assertTrue(result["isError"], result["structuredContent"])
        error = result["structuredContent"]["error"]
        self.assertEqual(error["code"], code, error)
        return error

    def read(self, uri):
        response = self.request("resources/read", uri=uri)
        self.assertIn("result", response, response)
        return json.loads(response["result"]["contents"][0]["text"])

    def assert_bounds(self, expected, **reference):
        box = self.ok("inspect_geometry", **reference)["BoundBox"]
        for name, value in zip(_BOUNDS, expected):
            self.assertAlmostEqual(box[name], value, places=6, msg=f"{name} of {reference}: {box}")

    def assert_point(self, point, expected):
        for value, wanted in zip(point, expected, strict=True):
            self.assertAlmostEqual(value, wanted, places=6, msg=f"{point} != {expected}")

    def box(self, name="Box", size=(4, 2, 3), position=(0, 0, 0)):
        box = self.document.addObject("Part::Box", name)
        box.Length, box.Width, box.Height = size
        box.Placement.Base = FreeCAD.Vector(*position)
        self.document.recompute()
        return box

    def feature(self, shape, name="Shape"):
        feature = self.document.addObject("Part::Feature", name)
        feature.Shape = shape
        self.document.recompute()
        return feature

    def link(self, name, target, position):
        link = self.document.addObject("App::Link", name)
        link.LinkedObject = target
        link.Placement = FreeCAD.Placement(FreeCAD.Vector(*position), FreeCAD.Rotation())
        self.document.recompute()
        return link

    def fixture(self):
        """A 4 x 2 x 3 box inside a rotated and moved App::Part."""
        fixture = self.document.addObject("App::Part", "Fixture")
        box = self.box()
        fixture.addObject(box)
        fixture.Placement = FreeCAD.Placement(
            FreeCAD.Vector(10, 20, 30), FreeCAD.Rotation(FreeCAD.Vector(0, 0, 1), 90)
        )
        self.document.recompute()
        return fixture, box

    def history(self):
        document = self.document
        return (
            document.UndoCount,
            document.RedoCount,
            document.getBookedTransactionID(),
            document.HasPendingTransaction,
            [(obj.Name, obj.Label, list(obj.State)) for obj in document.Objects],
        )


class TestMcpGeoSightPaths(_SightTestCase):
    def test_registration(self):
        self.assertIn("mcpserver.tools_inspect", mcpserver.get_provider_modules())
        self.assertIn("TestMcpGeoSight", FreeCAD.__unit_test__)
        registries = _registries()
        tools_inspect.register(*registries)
        specs = {spec.name: spec.mutates for spec in registries[0].specs()}
        self.assertEqual(set(specs), _MUTATING | _READING)
        self.assertEqual({name for name, mutates in specs.items() if mutates}, _MUTATING)

    def test_global_and_local_frame_and_direct_link(self):
        _, box = self.fixture()
        self.assert_bounds((0, 4, 0, 2, 0, 3), object="Box", frame="local")
        self.assert_bounds((8, 10, 20, 24, 30, 33), object="Box")
        reply = self.ok("inspect_geometry", object="Box")
        self.assertEqual(
            (reply["document"], reply["object"], reply["object_path"], reply["frame"]),
            (self.document.Name, "Box", "Fixture.Box.", "global"),
        )
        self.assertEqual(reply["units"]["volume"], "mm3")
        self.assertAlmostEqual(reply["Volume"], 24)
        self.assertAlmostEqual(reply["Area"], 52)
        self.assert_point(reply["CenterOfMass"], (9, 22, 31.5))
        self.assertEqual(reply["counts"]["Faces"], 6)
        self.assertEqual(len(reply["MatrixOfInertia"]), 3)

        self.link("BoxLink", box, (100, 0, 0))
        self.assert_bounds((8, 10, 20, 24, 30, 33), object="Box")
        self.assert_bounds((100, 104, 0, 2, 0, 3), object="BoxLink")
        self.assert_bounds((100, 104, 0, 2, 0, 3), object_path="BoxLink")
        info = self.ok("get_object_info", object="Box")
        self.assertIn("BoxLink", info["InList"])
        self.assertIn("Fixture", info["InList"])
        self.assert_point(info["Placement"]["global"]["position"], (10, 20, 30))
        self.assert_point(info["Placement"]["local"]["position"], (0, 0, 0))
        self.assertAlmostEqual(info["Placement"]["global"]["rotation"]["angle_deg"], 90)
        self.assertEqual(info["Properties"]["Length"]["value"]["value"], 4)

        # A link inside a container takes the container's placement as well.
        shelf = self.document.addObject("App::Part", "Shelf")
        shelf.addObject(self.document.getObject("BoxLink"))
        shelf.Placement.Base = FreeCAD.Vector(0, 0, 7)
        self.document.recompute()
        self.assert_bounds((100, 104, 0, 2, 7, 10), object="BoxLink")
        self.assert_bounds((8, 10, 20, 24, 30, 33), object="Box")

    def test_container_link_is_ambiguous(self):
        fixture, box = self.fixture()
        link = self.link("FixtureLink", fixture, (50, 0, 0))
        error = self.refused("AMBIGUOUS_PATH", "inspect_geometry", object="Box")
        self.assertEqual(error["details"]["candidates"], ["Fixture.Box.", "FixtureLink.Box."])
        self.refused("AMBIGUOUS_PATH", "get_object_info", object="Box")
        self.assert_bounds((8, 10, 20, 24, 30, 33), object_path="Fixture.Box.")
        self.assert_bounds((50, 54, 0, 2, 0, 3), object_path="FixtureLink.Box.")
        # The container itself stays one object, whatever links to it.
        self.assert_bounds((8, 10, 20, 24, 30, 33), object="Fixture")

        info = self.ok("get_object_info", object_path="FixtureLink.Box.")
        expected = FreeCAD.GeoFeature.getGlobalPlacementOf(box, link, "Box.")
        self.assert_point(info["Placement"]["global"]["position"], tuple(expected.Base))
        self.assert_point(info["Placement"]["global"]["position"], (50, 0, 0))

        box.Length = 6
        self.document.recompute()
        self.assert_bounds((8, 10, 20, 26, 30, 33), object_path="Fixture.Box.")
        self.assert_bounds((50, 56, 0, 2, 0, 3), object_path="FixtureLink.Box.")

    def test_duplicate_parent_entries_are_one_instance(self):
        top = self.document.addObject("App::Part", "Top")
        body = self.document.addObject("PartDesign::Body", "Body")
        top.addObject(body)
        primitive = body.newObject("PartDesign::AdditiveBox", "Prim")
        primitive.Length, primitive.Width, primitive.Height = 4, 2, 3
        top.Placement.Base = FreeCAD.Vector(10, 0, 0)
        body.Placement.Base = FreeCAD.Vector(0, 5, 0)
        self.document.recompute()
        entries = [(root.Name, sub) for root, sub in primitive.Parents]
        self.assertGreater(len(entries), len(set(entries)), entries)

        self.assert_bounds((10, 14, 5, 7, 0, 3), object="Prim")
        self.assert_bounds((10, 14, 5, 7, 0, 3), object_path="Top.Body.Prim.")
        # A path that starts below the top level is completed.
        self.assert_bounds((10, 14, 5, 7, 0, 3), object_path="Body.Prim.")
        reply = self.ok("inspect_geometry", object="Prim")
        self.assertEqual(reply["object_path"], "Top.Body.Prim.")

    def test_missing_references_and_shapes(self):
        self.fixture()
        self.refused("OBJECT_NOT_FOUND", "inspect_geometry", object="Absent")
        self.refused("PATH_NOT_FOUND", "inspect_geometry", object_path="Fixture.Absent.")
        self.refused("INVALID_REFERENCE", "inspect_geometry")
        self.refused("INVALID_REFERENCE", "inspect_geometry", object="Box", object_path="Box")
        self.refused(
            "SUBELEMENT_NOT_FOUND",
            "measure_distance",
            first={"object": "Box", "subelement": "Face99"},
            second={"object": "Box"},
        )
        self.document.addObject("App::VarSet", "VarSet")
        self.assertFalse(self.ok("inspect_geometry", object="VarSet")["has_shape"])
        self.refused("NULL_SHAPE", "inspect_subelements", object="VarSet")
        self.refused("NULL_SHAPE", "inspect_topology", object="VarSet")


class TestMcpGeoSightTokens(_SightTestCase):
    def token(self, **reference):
        return self.ok("inspect_geometry", **reference)["state_token"]

    def test_token_follows_the_shape_only(self):
        box = self.box()
        sibling = self.box("Sibling", position=(20, 0, 0))
        token = self.token(object="Box")
        self.assertEqual(self.token(object="Box"), token)
        self.assertEqual(self.token(object="Box", frame="local"), token)
        self.ok("inspect_subelements", object="Box", state_token=token)

        sibling.Length = 9
        self.document.recompute()
        self.assertEqual(self.token(object="Box"), token)

        self.document.openTransaction("resize")
        box.Length = 7
        self.document.recompute()
        self.document.commitTransaction()
        self.refused("STALE_REFERENCE", "inspect_geometry", object="Box", state_token=token)
        self.document.undo()
        self.document.recompute()
        self.assertEqual(self.token(object="Box"), token)

        box.Placement.Base = FreeCAD.Vector(1, 0, 0)
        self.document.recompute()
        self.assertNotEqual(self.token(object="Box"), token)

    def test_foreign_object_and_reopened_document(self):
        box = self.box()
        token = self.token(object="Box")
        self.link("BoxLink", box, (0, 0, 0))
        self.box("Twin")
        for name in ("BoxLink", "Twin"):
            self.refused("STALE_REFERENCE", "inspect_geometry", object=name, state_token=token)

        name = self.document.Name
        FreeCAD.closeDocument(name)
        self.document = FreeCAD.newDocument(name)
        self.assertEqual(self.document.Name, name)
        self.box()
        self.refused("STALE_REFERENCE", "inspect_geometry", object="Box", state_token=token)

    def top_face(self):
        items = self.ok("inspect_subelements", object="Body", limit=100)["items"]
        tops = [
            item
            for item in items
            if item["surface_type"] == "Plane" and abs(item["center"][2] - 8) < 1e-6
        ]
        self.assertEqual(len(tops), 1, items)
        return tops[0]

    def test_hole_in_body_makes_the_reference_stale(self):
        body = self.document.addObject("PartDesign::Body", "Body")
        plate = body.newObject("PartDesign::AdditiveBox", "Plate")
        plate.Length, plate.Width, plate.Height = 40, 30, 8
        self.document.recompute()
        old_token = self.token(object="Body")
        old_top = self.top_face()
        reference = (self.document, "Body", old_top["index_name"])
        _, face = tools_inspect.validate_subelement_reference(*reference, old_token)
        self.assertAlmostEqual(face.Area, 1200)

        self.document.openTransaction("hole")
        hole = body.newObject("PartDesign::SubtractiveCylinder", "Hole")
        hole.Radius, hole.Height = 3, 8
        hole.Placement.Base = FreeCAD.Vector(20, 15, 0)
        self.document.recompute()
        self.document.commitTransaction()
        top = self.top_face()
        self.assertEqual(len(body.Shape.Faces), 7)
        self.assertNotEqual(
            (top["index_name"], top["area"]), (old_top["index_name"], old_top["area"])
        )

        state = self.history()
        selection = _FakeSelection()
        gui = types.SimpleNamespace(Selection=selection)
        with (
            mock.patch.dict(sys.modules, {"FreeCADGui": gui}),
            mock.patch.object(FreeCAD, "GuiUp", 1),
        ):
            selection.picks = [("Body", "")]
            stale = {
                "object": "Body",
                "subelement": old_top["index_name"],
                "state_token": old_token,
            }
            self.refused("STALE_REFERENCE", "set_selection", items=[stale])
            self.refused(
                "STATE_TOKEN_REQUIRED",
                "set_selection",
                items=[{"object": "Body", "subelement": top["index_name"]}],
            )
            self.assertEqual(selection.picks, [("Body", "")])

            token = self.token(object="Body")
            current = {"object": "Body", "subelement": top["index_name"], "state_token": token}
            picked = self.ok("set_selection", items=[current])["selection"]
            self.assertEqual(picked, [{"object_path": "Body", "subelement": top["index_name"]}])
            self.assertEqual(self.ok("get_selection")["selection"], picked)
            self.assertEqual(self.ok("clear_selection")["selection"], [])
        with self.assertRaises(guards.GuardError) as caught:
            tools_inspect.validate_subelement_reference(*reference, old_token)
        self.assertEqual(caught.exception.code, "STALE_REFERENCE")
        _, face = tools_inspect.validate_subelement_reference(
            self.document, "Body", top["index_name"], token
        )
        self.assertAlmostEqual(face.Area, 1200 - 9 * math.pi, places=6)
        self.assertEqual(self.history(), state)

    def test_selection_needs_the_gui(self):
        self.box()
        with mock.patch.object(FreeCAD, "GuiUp", 0):
            self.refused("GUI_UNAVAILABLE", "get_selection")
            self.refused("GUI_UNAVAILABLE", "set_selection", items=[{"object": "Box"}])
            self.refused("GUI_UNAVAILABLE", "clear_selection")


class TestMcpGeoSightShapes(_SightTestCase):
    def plate(self):
        """A 40 x 30 x 8 plate with a 6 mm hole through its middle."""
        shape = Part.makeBox(40, 30, 8)
        return shape.cut(Part.makeCylinder(3, 8, FreeCAD.Vector(20, 15, 0)))

    def test_topology_and_cylinder_classification(self):
        shape = Part.makeBox(40, 30, 8)
        shape = shape.fuse(Part.makeCylinder(4, 5, FreeCAD.Vector(10, 15, 8)))
        shape = shape.cut(Part.makeCylinder(3, 8, FreeCAD.Vector(30, 15, 0)))
        # A cylinder on the corner leaves only a quarter of a cylindrical face.
        shape = shape.cut(Part.makeCylinder(2, 8))
        feature = self.feature(shape)
        reply = self.ok("inspect_topology", object=feature.Name)
        cylinders = {round(f["radius"]): f for f in reply["cylindrical_features"]}
        self.assertEqual(len(reply["cylindrical_features"]), 3, reply["cylindrical_features"])
        self.assertEqual(
            {radius: f["classification"] for radius, f in cylinders.items()},
            {2: "unclassified", 3: "hole", 4: "boss"},
        )
        self.assert_point(cylinders[3]["center"], (30, 15, 4))
        self.assert_point(cylinders[4]["center"], (10, 15, 10.5))
        self.assertAlmostEqual(cylinders[4]["extent"]["length"], 5)
        planes = [f for f in reply["faces"] if f["surface_type"] == "Plane"]
        self.assertTrue(all(f["classification"] == "unclassified" for f in planes))

        faces = {f["name"]: f for f in reply["faces"]}
        edges = {e["name"]: e["faces"] for e in reply["edges"]}
        for name, face in faces.items():
            self.assertEqual(
                set(face["edges"]), {edge for edge, owners in edges.items() if name in owners}
            )
        self.assertTrue(reply["adjacency"])
        for pair in reply["adjacency"]:
            first, second = pair["faces"]
            common = set(faces[first]["edges"]) & set(faces[second]["edges"])
            self.assertEqual(set(pair["shared_edges"]), common)
            self.assertIn(second, faces[first]["adjacent_faces"])
        # Checked against the shape itself, not only against the reply.
        actual = feature.Shape
        for name, face in faces.items():
            subshape = actual.Faces[int(name[4:]) - 1]
            for edge in face["edges"]:
                other = actual.Edges[int(edge[4:]) - 1]
                self.assertTrue(any(other.isSame(own) for own in subshape.Edges), (name, edge))

    def test_slice_loops_and_plane_basis(self):
        feature = self.feature(self.plate())
        reply = self.ok("slice_geometry", object=feature.Name, distance=4)
        plane = reply["plane"]
        self.assert_point(plane["origin"], (0, 0, 4))
        self.assert_point(plane["normal"], (0, 0, 1))
        self.assert_point(plane["u_axis"], (1, 0, 0))
        self.assert_point(plane["v_axis"], (0, 1, 0))
        loops = {loop["classification"]: loop for loop in reply["loops"]}
        self.assertEqual(len(reply["loops"]), 2, reply["loops"])
        self.assertEqual(set(loops), {"outer", "inner"})
        outer, inner = loops["outer"], loops["inner"]
        self.assertTrue(outer["closed"] and inner["closed"])
        self.assertAlmostEqual(outer["area"], 1200, places=6)
        self.assertAlmostEqual(outer["perimeter"], 140, places=6)
        self.assert_point(list(outer["bbox_2d"].values()), (0, 40, 0, 30))
        self.assertAlmostEqual(inner["area"], 9 * math.pi, places=6)
        self.assert_point(list(inner["bbox_2d"].values()), (17, 23, 12, 18))
        for u, v in inner["points_2d"]:
            self.assertAlmostEqual(math.hypot(u - 20, v - 15), 3, places=6)
        corners = {(round(u), round(v)) for u, v in outer["points_2d"]}
        self.assertEqual(corners, {(0, 0), (40, 0), (40, 30), (0, 30)})

    def interference(self, x):
        self.box("Other", size=(10, 10, 10), position=(x, 0, 0))
        reply = self.ok("check_interference", first={"object": "Box"}, second={"object": "Other"})
        self.document.removeObject("Other")
        return reply

    def test_distance_and_interference(self):
        self.box(size=(10, 10, 10))
        apart = self.interference(15)
        self.assertEqual(apart["status"], "separated")
        self.assertAlmostEqual(apart["distance"], 5)
        self.assertEqual(apart["overlap_volume"], 0)
        self.assertIsNone(apart["intersection_bbox"])
        self.assertEqual((apart["linear_tol"], apart["volume_tol"]), (1e-6, 1e-6))
        for pair in apart["nearest_points"]:
            self.assertAlmostEqual(pair["first"][0], 10)
            self.assertAlmostEqual(pair["second"][0], 15)

        touching = self.interference(10)
        self.assertEqual(touching["status"], "touching")
        self.assertAlmostEqual(touching["distance"], 0)
        self.assertAlmostEqual(touching["overlap_volume"], 0)

        overlapping = self.interference(5)
        self.assertEqual(overlapping["status"], "overlapping")
        self.assertAlmostEqual(overlapping["overlap_volume"], 500, places=6)
        box = overlapping["intersection_bbox"]
        self.assert_point([box[name] for name in _BOUNDS], (5, 10, 0, 10, 0, 10))

    def test_measure_distance_checks_each_token(self):
        self.fixture()
        self.box("Other", size=(1, 1, 1), position=(15, 20, 30))
        tokens = [
            self.ok("inspect_geometry", object=name)["state_token"] for name in ("Box", "Other")
        ]
        operands = {
            "first": {"object": "Box", "state_token": tokens[0]},
            "second": {"object": "Other", "state_token": tokens[1]},
        }
        reply = self.ok("measure_distance", **operands)
        self.assertAlmostEqual(reply["distance"], 5)
        self.assertAlmostEqual(reply["nearest_points"][0]["first"][0], 10)
        self.assertAlmostEqual(reply["nearest_points"][0]["second"][0], 15)
        for side in ("first", "second"):
            wrong = {**operands, side: {**operands[side], "state_token": "st1-wrong"}}
            error = self.refused("STALE_REFERENCE", "measure_distance", **wrong)
            self.assertEqual(
                error["details"]["object_path"],
                "Fixture.Box." if side == "first" else "Other",
            )
        self.feature(Part.makePlane(1, 1), "Face")
        self.refused(
            "NOT_A_SOLID",
            "check_interference",
            first={"object": "Box"},
            second={"object": "Face"},
        )

    def test_check_geometry(self):
        self.box()
        valid = self.ok("check_geometry", object="Box")
        self.assertTrue(valid["valid"])
        self.assertEqual(valid["diagnostics"], [])
        self.document.addObject("Part::Feature", "Empty")
        self.refused("NULL_SHAPE", "check_geometry", object="Empty")
        corners = [(0, 0, 0), (10, 10, 0), (10, 0, 0), (0, 10, 0), (0, 0, 0)]
        bowtie = Part.Face(Part.makePolygon([FreeCAD.Vector(*c) for c in corners]))
        self.feature(bowtie, "Bowtie")
        invalid = self.ok("check_geometry", object="Bowtie")
        self.assertFalse(invalid["valid"])
        self.assertTrue(invalid["diagnostics"])


class TestMcpGeoSightDocument(_SightTestCase):
    def test_tree_pagination(self):
        self.fixture()
        body = self.document.addObject("PartDesign::Body", "Body")
        body.newObject("PartDesign::AdditiveBox", "Prim")
        self.document.addObject("App::VarSet", "VarSet")
        self.link("BoxLink", self.document.getObject("Box"), (100, 0, 0))
        tree = self.ok("get_document_tree")
        entries = {entry["name"]: entry for entry in tree["objects"]}
        self.assertEqual(set(entries), {"Fixture", "Box", "Body", "Prim", "VarSet", "BoxLink"})
        self.assertEqual(entries["Box"]["parent"], "Fixture")
        self.assertEqual(entries["Box"]["depth"], 1)
        self.assertEqual(entries["Body"]["tip"], "Prim")
        self.assertEqual(entries["BoxLink"]["linked_object"]["object"], "Box")
        kinds = {name: entry["kind"] for name, entry in entries.items()}
        self.assertEqual((kinds["Fixture"], kinds["VarSet"]), ("part", "varset"))
        self.assertEqual((tree["total"], tree["has_more"]), (6, False))

        names = []
        for offset in (0, 4):
            page = self.ok("get_document_tree", offset=offset, limit=4)
            self.assertEqual((page["total"], page["has_more"]), (6, offset == 0))
            names += [entry["name"] for entry in page["objects"]]
        self.assertEqual(names, [entry["name"] for entry in tree["objects"]])

        faces = self.ok("inspect_subelements", object="Box", offset=4, limit=4)
        self.assertEqual([item["index_name"] for item in faces["items"]], ["Face5", "Face6"])
        self.assertEqual((faces["total"], faces["has_more"]), (6, False))
        edges = self.ok("inspect_subelements", object="Box", kind="edge", limit=5)
        self.assertEqual((edges["total"], edges["has_more"]), (12, True))
        self.assertEqual(len(edges["items"][0]["endpoints"]), 2)

    def test_resources(self):
        self.fixture()
        listed = self.request("resources/list")["result"]["resources"]
        self.assertEqual(
            {r["uri"] for r in listed}, {"freecad://documents", "freecad://environment"}
        )
        templates = self.request("resources/templates/list")["result"]["resourceTemplates"]
        self.assertEqual(
            {t["uriTemplate"] for t in templates},
            {"freecad://document/{doc}/tree", "freecad://document/{doc}/object/{obj}"},
        )
        names = [d["name"] for d in self.read("freecad://documents")["documents"]]
        self.assertIn(self.document.Name, names)
        self.assertTrue(self.read("freecad://environment")["modules"]["Part"])
        base = f"freecad://document/{self.document.Name}"
        self.assertEqual(self.read(f"{base}/tree")["total"], 2)
        self.assertEqual(self.read(f"{base}/object/Box")["object_path"], "Fixture.Box.")
        response = self.request("resources/read", uri=f"{base}/object/Absent")
        self.assertEqual(response["error"]["data"]["error"], "OBJECT_NOT_FOUND")

    def test_missing_part_is_tolerated(self):
        self.box()
        with mock.patch.dict(sys.modules, {"Part": None}):
            spec = importlib.util.spec_from_file_location("sight_copy", tools_inspect.__file__)
            module = importlib.util.module_from_spec(spec)
            sys.modules["sight_copy"] = module  # dataclasses look their module up
            spec.loader.exec_module(module)
            registries = _registries()
            module.register(*registries)
            self.engine = protocol.McpProtocolEngine(*registries)
            self.refused("PART_UNAVAILABLE", "inspect_geometry", object="Box")
            self.assertEqual(self.ok("get_document_tree")["total"], 1)
            self.assertEqual(self.ok("get_object_info", object="Box")["name"], "Box")

    def test_reading_changes_nothing(self):
        fixture, box = self.fixture()
        self.link("FixtureLink", fixture, (50, 0, 0))
        self.document.openTransaction("first")
        box.Height = 4
        self.document.commitTransaction()
        self.document.openTransaction("second")
        box.Height = 5
        self.document.commitTransaction()
        self.document.undo()
        self.document.recompute()
        state = self.history()
        self.assertEqual(state[:2], (1, 1))

        path = {"object_path": "Fixture.Box."}
        other = {"object_path": "FixtureLink.Box."}
        self.ok("get_document_tree")
        self.ok("get_object_info", **path)
        self.ok("inspect_geometry", **path)
        self.ok("inspect_geometry", object="Fixture", frame="local")
        self.ok("inspect_subelements", **path)
        self.ok("inspect_topology", **path)
        self.ok("slice_geometry", distance=31, **path)
        self.ok("measure_distance", first=path, second=other)
        self.ok("check_interference", first=path, second=other)
        self.ok("check_geometry", **path)
        self.read(f"freecad://document/{self.document.Name}/tree")
        self.assertEqual(self.history(), state)
        self.assertEqual(box.Height.Value, 4)


if __name__ == "__main__":
    unittest.main()
