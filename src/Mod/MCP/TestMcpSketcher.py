# SPDX-License-Identifier: LGPL-2.1-or-later

"""Tests of the sketch tools: attachment, geometry, constraints and solver reports.

Tools are called through the protocol engine, so that the argument schemas and the
shape of the results are checked too.
"""

import json
import os
import tempfile
import unittest

import FreeCAD
import Part  # noqa: F401  -- registers the Part object types
import Sketcher  # noqa: F401  -- registers the sketch object type

import mcpserver
from mcpserver import protocol, tools_document, tools_inspect, tools_sketcher

_MUTATING = {
    "create_sketch",
    "sketch_add_constraints",
    "sketch_add_geometry",
    "sketch_modify_constraint",
}
_READING = {"get_sketch_info"}


def _registries():
    registries = (protocol.ToolRegistry(), protocol.ResourceRegistry())
    return registries + (protocol.PromptRegistry(),)


class TestMcpSketcher(unittest.TestCase):
    def setUp(self):
        self.initial_documents = set(FreeCAD.listDocuments())
        self.addCleanup(self.close_documents)
        registries = _registries()
        for provider in (tools_document, tools_inspect, tools_sketcher):
            provider.register(*registries)
        self.engine = protocol.McpProtocolEngine(*registries)
        self.document = FreeCAD.newDocument("McpSketch")

    def close_documents(self):
        for name in set(FreeCAD.listDocuments()) - self.initial_documents:
            FreeCAD.closeDocument(name)

    def call(self, tool, **arguments):
        arguments.setdefault("document", self.document.Name)
        response = self.engine.handle(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": tool, "arguments": arguments},
            }
        )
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

    # -- helpers ------------------------------------------------------------

    def info(self, sketch):
        return self.ok("get_sketch_info", sketch=sketch)

    def token(self, name):
        return self.ok("inspect_geometry", object=name)["state_token"]

    def state(self):
        return (
            self.document.UndoCount,
            self.document.RedoCount,
            sorted(obj.Name for obj in self.document.Objects),
        )

    def assert_point(self, point, expected):
        for value, wanted in zip(point, expected, strict=True):
            self.assertAlmostEqual(value, wanted, places=6, msg=f"{point} != {expected}")

    def assert_fully_constrained(self, report):
        self.assertEqual(report["solve_status"], 0, report)
        self.assertEqual(report["dof"], 0, report)
        self.assertTrue(report["fully_constrained"], report)
        self.assertEqual(report["conflicting_constraints"], [])
        self.assertEqual(report["redundant_constraints"], [])
        self.assertEqual(report["partially_redundant_constraints"], [])

    def assert_rectangle(self, sketch, width, height):
        x, y = width / 2, height / 2
        corners = [(-x, -y), (x, -y), (x, y), (-x, y)]
        geometry = self.info(sketch)["geometry"]
        for index in range(4):
            self.assert_point(geometry[index]["start"], corners[index])
            self.assert_point(geometry[index]["end"], corners[(index + 1) % 4])

    def rectangle_sketch(self):
        """A centred 40 x 30 rectangle with the named constraints Width and Height."""
        sketch = self.ok("create_sketch")["sketch"]
        added = self.ok(
            "sketch_add_geometry",
            sketch=sketch,
            geometry=[{"type": "rectangle", "width": 40, "height": 30}],
        )
        self.assertEqual(added["added"][0]["geometry"], [0, 1, 2, 3])
        self.assertEqual(added["solver"]["dof"], 4)
        center = {"type": "Symmetric", "first": 0, "first_pos": "start"}
        center.update({"second": 2, "second_pos": "start", "third": -1, "third_pos": "start"})
        solved = self.ok(
            "sketch_add_constraints",
            sketch=sketch,
            constraints=[
                center,
                {"type": "DistanceX", "first": 0, "value": 40, "name": "Width"},
                {"type": "DistanceY", "first": 1, "value": 30, "name": "Height"},
            ],
        )
        self.assert_fully_constrained(solved["solver"])
        return sketch

    # -- tests --------------------------------------------------------------

    def test_registration(self):
        self.assertIn("mcpserver.tools_sketcher", mcpserver.get_provider_modules())
        self.assertIn("TestMcpSketcher", FreeCAD.__unit_test__)
        registries = _registries()
        tools_sketcher.register(*registries)
        specs = {spec.name: spec.mutates for spec in registries[0].specs()}
        self.assertEqual(set(specs), _MUTATING | _READING)
        self.assertEqual({name for name, mutates in specs.items() if mutates}, _MUTATING)

    def test_centered_rectangle_is_fully_constrained(self):
        sketch = self.rectangle_sketch()
        report = self.info(sketch)
        self.assert_fully_constrained(report)
        self.assertEqual(report["body"], "Body")
        self.assertEqual(report["map_mode"], "FlatFace")
        self.assertEqual(report["geometry_count"], 4)
        names = [item["name"] for item in report["constraints"]]
        self.assertEqual(names[-2:], ["Width", "Height"])
        self.assert_rectangle(sketch, 40, 30)
        self.refused(
            "DUPLICATE_NAME",
            "sketch_add_constraints",
            sketch=sketch,
            constraints=[{"type": "DistanceX", "first": 2, "value": -40, "name": "Width"}],
        )

    def test_centered_circle_is_fully_constrained(self):
        created = self.ok("create_sketch", support="XZ_Plane", attachment_offset={"z": 5})
        self.assertTrue(created["body_created"])
        self.assertAlmostEqual(abs(created["placement"]["y"]), 5)
        sketch = created["sketch"]
        self.ok(
            "sketch_add_geometry",
            sketch=sketch,
            geometry=[{"type": "circle", "diameter": 6}],
        )
        center = {"type": "Coincident", "first": 0, "first_pos": "center"}
        center.update({"second": -1, "second_pos": "start"})
        solved = self.ok(
            "sketch_add_constraints",
            sketch=sketch,
            constraints=[center, {"type": "Diameter", "first": 0, "value": 6}],
        )
        self.assert_fully_constrained(solved["solver"])
        circle = self.info(sketch)["geometry"][0]
        self.assert_point(circle["center"], (0, 0))
        self.assertAlmostEqual(circle["radius"], 3)

    def test_face_attachment_and_external_geometry_need_state_token(self):
        box = self.document.addObject("Part::Box", "Box")
        self.document.recompute()
        old = self.token("Box")
        before = self.state()
        self.refused("STALE_REFERENCE", "create_sketch", support="Box:Face6")
        box.Length = 12
        self.document.recompute()
        self.refused("STALE_REFERENCE", "create_sketch", support="Box:Face6", state_token=old)
        self.assertEqual(self.state(), before)

        token = self.token("Box")
        created = self.ok("create_sketch", support="Box:Face6", state_token=token)
        self.assertIsNone(created["body"])
        self.assertAlmostEqual(created["placement"]["z"], 10)
        sketch = created["sketch"]

        top = next(
            number
            for number, edge in enumerate(box.Shape.Edges, 1)
            if all(abs(vertex.Point.z - 10) < 1e-7 for vertex in edge.Vertexes)
        )
        item = {"type": "external_geometry", "reference": f"Box:Edge{top}"}
        before = self.state()
        for stale in ({}, {"state_token": old}):
            self.refused(
                "STALE_REFERENCE",
                "sketch_add_geometry",
                sketch=sketch,
                geometry=[{"type": "point", "point": [1, 1]}, {**item, **stale}],
            )
        self.assertEqual(self.state(), before)
        self.assertEqual(self.info(sketch)["geometry_count"], 0)

        added = self.ok(
            "sketch_add_geometry", sketch=sketch, geometry=[{**item, "state_token": token}]
        )
        self.assertEqual(added["added"][0]["geometry"], [-3])
        report = self.info(sketch)
        self.assertEqual(report["external_geometry"][0]["index"], -3)
        self.assertEqual(report["external_references"][0]["object"], "Box")

    def test_face_of_a_body_feature_keeps_the_sketch_in_the_body(self):
        body = self.document.addObject("PartDesign::Body", "Body")
        body.newObject("PartDesign::AdditiveBox", "Pillar")
        self.document.recompute()
        created = self.ok(
            "create_sketch", support="Pillar:Face6", state_token=self.token("Pillar")
        )
        self.assertEqual(created["body"], "Body")
        self.assertFalse(created["body_created"])
        self.assertAlmostEqual(created["placement"]["z"], 10)

    def test_named_constraints_are_driven_by_value_and_expression(self):
        sketch = self.rectangle_sketch()
        changed = self.ok("sketch_modify_constraint", sketch=sketch, name="Width", value=50)
        self.assert_fully_constrained(changed["solver"])
        self.assert_rectangle(sketch, 50, 30)

        self.ok("set_expression", object=sketch, property="Constraints.Width", expression="60 mm")
        self.assert_rectangle(sketch, 60, 30)
        self.refused(
            "CONSTRAINT_HAS_EXPRESSION",
            "sketch_modify_constraint",
            sketch=sketch,
            name="Width",
            value=70,
        )
        self.ok("set_expression", object=sketch, property="Constraints.Width", expression=None)
        self.ok("sketch_modify_constraint", sketch=sketch, name="Width", value=20)
        self.assert_rectangle(sketch, 20, 30)

        index = self.info(sketch)["constraint_count"] - 1
        removed = self.ok("sketch_modify_constraint", sketch=sketch, index=index, delete=True)
        self.assertEqual(removed["solver"]["dof"], 1)
        self.assertFalse(removed["solver"]["fully_constrained"])

    def test_conflict_is_rolled_back(self):
        sketch = self.rectangle_sketch()
        before = self.info(sketch)
        state = self.state()
        conflict = {"type": "DistanceX", "first": 0, "value": 50}
        error = self.refused(
            "SKETCH_CONFLICT", "sketch_add_constraints", sketch=sketch, constraints=[conflict]
        )
        self.assertTrue(error["details"]["conflicting_constraints"], error)
        self.assertTrue(error["details"]["rolled_back"], error)
        self.assertEqual(self.state(), state)
        after = self.info(sketch)
        self.assertEqual(after["constraints"], before["constraints"])
        self.assertEqual(after["geometry"], before["geometry"])
        self.assert_fully_constrained(after)

        self.refused(
            "SKETCH_REDUNDANT",
            "sketch_add_constraints",
            sketch=sketch,
            constraints=[{**conflict, "value": 40}],
        )
        self.assert_fully_constrained(self.info(sketch))

        self.ok("sketch_modify_constraint", sketch=sketch, name="Width", value=44)
        self.assert_rectangle(sketch, 44, 30)

    def test_rollback_restores_the_block_state(self):
        sketch = self.ok("create_sketch")["sketch"]
        self.ok(
            "sketch_add_geometry",
            sketch=sketch,
            geometry=[{"type": "rectangle", "width": 20, "height": 10}],
        )
        obj = self.document.getObject(sketch)

        def blocked():
            return [item.testGeometryMode("Blocked") for item in obj.GeometryFacadeList]

        block = {"type": "Block", "first": 0}
        bad = {"type": "Radius", "first": 1, "value": 2}  # a line has no radius
        self.refused(
            "SKETCH_MALFORMED", "sketch_add_constraints", sketch=sketch, constraints=[block, bad]
        )
        self.assertEqual(blocked(), [False] * 4)

        # The other direction: a refused deletion keeps the line blocked.
        kept = self.ok(
            "sketch_add_constraints",
            sketch=sketch,
            constraints=[block, bad],
            allow_conflicts=True,
        )
        self.assertEqual(blocked(), [True, False, False, False])
        self.refused(
            "SKETCH_MALFORMED",
            "sketch_modify_constraint",
            sketch=sketch,
            index=kept["added"][0],
            delete=True,
        )
        self.assertEqual(blocked(), [True, False, False, False])
        self.ok("undo")
        self.assertEqual(blocked(), [False] * 4)

        # A blocked line would not be trimmed.
        self.ok(
            "sketch_add_geometry",
            sketch=sketch,
            geometry=[{"type": "fillet", "first": 0, "second": 1, "radius": 2}],
            allow_clear_redo=True,
        )
        self.assert_point(self.info(sketch)["geometry"][0]["end"], (8, -5))

    def test_conflicts_can_be_kept_for_inspection(self):
        sketch = self.rectangle_sketch()
        kept = self.ok(
            "sketch_add_constraints",
            sketch=sketch,
            constraints=[{"type": "DistanceX", "first": 0, "value": 50}],
            allow_conflicts=True,
        )
        self.assertTrue(kept["solver"]["conflicting_constraints"])
        report = self.info(sketch)
        self.assertNotEqual(report["solve_status"], 0)
        self.assertFalse(report["fully_constrained"])
        self.assertEqual(
            report["conflicting_constraints"], kept["solver"]["conflicting_constraints"]
        )
        removed = self.ok(
            "sketch_modify_constraint", sketch=sketch, index=kept["added"][0], delete=True
        )
        self.assert_fully_constrained(removed["solver"])

    def test_undo_and_redo(self):
        sketch = self.rectangle_sketch()
        self.ok("sketch_modify_constraint", sketch=sketch, name="Width", value=50)
        self.ok("undo")
        self.assert_rectangle(sketch, 40, 30)
        self.assert_fully_constrained(self.info(sketch))
        self.ok("undo")
        report = self.info(sketch)
        self.assertEqual((report["constraint_count"], report["dof"]), (8, 4))
        self.refused(
            "REDO_HISTORY_PRESENT",
            "sketch_add_geometry",
            sketch=sketch,
            geometry=[{"type": "point", "point": [1, 1]}],
        )
        self.ok("redo")
        self.ok("redo")
        self.assert_rectangle(sketch, 50, 30)
        self.assert_fully_constrained(self.info(sketch))

    def test_shapes_keep_their_constraints(self):
        shapes = (
            ({"type": "slot", "start": [0, 0], "end": [20, 10], "radius": 4}, 4, 5),
            ({"type": "regular_polygon", "sides": 6, "radius": 8}, 7, 4),
            ({"type": "line", "start": [0, 0], "end": [5, 5]}, 1, 4),
            ({"type": "arc", "radius": 5, "start_angle": 0, "end_angle": 90}, 1, 5),
            ({"type": "point", "point": [2, 3]}, 1, 2),
        )
        for item, count, dof in shapes:
            with self.subTest(item["type"]):
                sketch = self.ok("create_sketch")["sketch"]
                added = self.ok("sketch_add_geometry", sketch=sketch, geometry=[item])
                self.assertEqual(added["added"][0]["geometry"], list(range(count)))
                self.assertEqual(added["solver"]["dof"], dof, added["solver"])
                self.assertEqual(added["solver"]["redundant_constraints"], [])

        sketch = self.ok("create_sketch")["sketch"]
        added = self.ok(
            "sketch_add_geometry",
            sketch=sketch,
            geometry=[
                {"type": "rectangle", "width": 20, "height": 10},
                {"type": "fillet", "first": 0, "second": 1, "radius": 2},
            ],
        )
        arc = added["added"][1]["geometry"][0]
        self.assertEqual(self.info(sketch)["geometry"][arc]["type"], "ArcOfCircle")

    def test_every_shape_takes_auto_constraints(self):
        box = self.document.addObject("Part::Box", "Box")
        self.document.recompute()
        token = {"state_token": self.token(box.Name)}
        shapes = (
            {"type": "line", "start": [0, 0], "end": [10, 5]},
            {"type": "circle", "radius": 5},
            {"type": "arc", "radius": 5, "start_angle": 0, "end_angle": 90},
            {"type": "point", "point": [1, 2]},
            {"type": "external_geometry", "reference": f"{box.Name}:Edge1", **token},
        )
        for item in shapes:
            for wanted in (True, False):
                with self.subTest(item["type"], auto_constraints=wanted):
                    sketch = self.ok("create_sketch", support=f"{box.Name}:Face6", **token)[
                        "sketch"
                    ]
                    added = self.ok(
                        "sketch_add_geometry",
                        sketch=sketch,
                        geometry=[{**item, "auto_constraints": wanted}],
                    )
                    self.assertEqual(len(added["added"][0]["geometry"]), 1)
                    self.assertEqual(added["added"][0]["constraints"], [])

        rectangle = {"type": "rectangle", "width": 20, "height": 10}
        fillet = {"type": "fillet", "first": 0, "second": 1, "radius": 2}
        sketch = self.ok("create_sketch")["sketch"]
        self.ok("sketch_add_geometry", sketch=sketch, geometry=[rectangle])
        before = self.state()
        # FreeCAD always constrains a fillet, so leaving that out is not possible.
        self.refused(
            "INVALID_GEOMETRY",
            "sketch_add_geometry",
            sketch=sketch,
            geometry=[{**fillet, "auto_constraints": False}],
        )
        self.assertEqual(self.state(), before)
        self.ok(
            "sketch_add_geometry", sketch=sketch, geometry=[{**fillet, "auto_constraints": True}]
        )

    def test_report_of_a_reopened_document(self):
        sketch = self.ok("create_sketch")["sketch"]
        self.ok(
            "sketch_add_geometry",
            sketch=sketch,
            geometry=[{"type": "rectangle", "width": 20, "height": 10}],
        )
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "sketch.FCStd")
            self.document.saveAs(path)
            FreeCAD.closeDocument(self.document.Name)
            self.document = FreeCAD.openDocument(path)
            report = self.info(sketch)
            self.assertEqual((report["solve_status"], report["dof"]), (0, 4), report)
            self.assertEqual(self.document.UndoCount, 0)
            FreeCAD.closeDocument(self.document.Name)
