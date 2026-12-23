# SPDX-License-Identifier: LGPL-2.1-or-later

"""Tests of the measuring tools."""

import json
import math
import unittest

import FreeCAD

from mcpserver import protocol, tools_inspect, tools_measure, tools_part


class TestMcpMeasure(unittest.TestCase):
    def setUp(self):
        self.initial_documents = set(FreeCAD.listDocuments())
        self.addCleanup(self.close_documents)
        registries = (
            protocol.ToolRegistry(),
            protocol.ResourceRegistry(),
            protocol.PromptRegistry(),
        )
        for provider in (tools_part, tools_inspect, tools_measure):
            provider.register(*registries)
        self.engine = protocol.McpProtocolEngine(*registries)
        self.document = FreeCAD.newDocument("McpMeasure")
        self.document.UndoMode = 1

    def close_documents(self):
        for name in set(FreeCAD.listDocuments()) - self.initial_documents:
            FreeCAD.closeDocument(name)

    def call(self, tool, **arguments):
        message = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        }
        return self.engine.handle(message)

    def ok(self, tool, **arguments):
        response = self.call(tool, **arguments)
        self.assertIn("result", response, response)
        self.assertFalse(response["result"].get("isError"), response)
        return json.loads(response["result"]["content"][0]["text"])
    def refused(self, code, tool, **arguments):
        before = [obj.Name for obj in self.document.Objects]
        response = self.call(tool, **arguments)
        self.assertIn(code, json.dumps(response), response)
        self.assertEqual([obj.Name for obj in self.document.Objects], before)

    def box(self, name="Box", position=(0, 0, 0), angle=0):
        box = self.document.addObject("Part::Box", name)
        box.Length, box.Width, box.Height = 30, 20, 10
        box.Placement = FreeCAD.Placement(
            FreeCAD.Vector(*position), FreeCAD.Rotation(FreeCAD.Vector(0, 1, 0), angle)
        )
        self.document.recompute()
        return box

    def sub(self, obj, subelement, **reference):
        token = self.ok("inspect_geometry", object=obj)["state_token"]
        return {"object": obj, "subelement": subelement, "state_token": token, **reference}

    def test_angles(self):
        self.box()
        self.box("Tilted", (100, 0, 0), 30)
        cylinder = self.document.addObject("Part::Cylinder", "Cylinder")
        cylinder.Placement.Base = FreeCAD.Vector(0, 100, 0)
        self.document.recompute()
        top, tilted = self.sub("Box", "Face6"), self.sub("Tilted", "Face6")
        result = self.ok("measure_angle", first=top, second=tilted)
        self.assertAlmostEqual(result["angle"], 30)
        self.assertAlmostEqual(result["angle_between_outward_normals"], 30)
        self.assertFalse(result["parallel"] or result["perpendicular"])
        bottom = self.ok("measure_angle", first=top, second=self.sub("Box", "Face5"))
        self.assertAlmostEqual(bottom["angle"], 0)
        self.assertAlmostEqual(bottom["angle_between_outward_normals"], 180)
        self.assertTrue(bottom["parallel"])
        # The axis of the cylinder stands on the top face.
        axis = self.ok("measure_angle", first=top, second=self.sub("Cylinder", "Face1"))
        self.assertAlmostEqual(axis["angle"], 90)
        self.assertTrue(axis["perpendicular"])
        edge = self.ok("measure_angle", first=top, second=self.sub("Tilted", "Edge9"))
        self.assertIn(round(edge["angle"], 6), (0, 30))

    def test_measurements_have_the_right_value(self):
        self.box()
        cylinder = self.document.addObject("Part::Cylinder", "Cylinder")
        cylinder.Radius = 4
        self.document.recompute()
        left, right = self.sub("Box", "Face1"), self.sub("Box", "Face2")
        round_face = self.sub("Cylinder", "Face1")
        cases = (
            ("distance", [left, right], 30),
            ("angle", [left, self.sub("Box", "Face3")], 90),
            ("length", [self.sub("Box", "Edge1"), self.sub("Box", "Edge2")], 30),
            ("area", [left], 200),
            ("radius", [round_face], 4),
            ("diameter", [round_face], 8),
            ("position", [self.sub("Box", "Vertex2")], None),
            ("geometric_center", [{"object": "Box"}], [15, 10, 5]),
        )
        for kind, references, wanted in cases:
            with self.subTest(kind=kind):
                undo = self.document.UndoCount
                result = self.ok("measure_add", type=kind, references=references)
                self.assertEqual(self.document.UndoCount, undo + 1)
                if isinstance(wanted, list):
                    for value, target in zip(result["value"], wanted):
                        self.assertAlmostEqual(value, target)
                elif wanted is not None:
                    self.assertAlmostEqual(result["value"], wanted)
        self.assertEqual(len(self.document.Measurements.Group), len(cases))

    def test_a_measurement_follows_the_model(self):
        box = self.box()
        faces = [self.sub("Box", "Face1"), self.sub("Box", "Face2")]
        name = self.ok("measure_add", type="distance", references=faces)["object"]
        box.Length = 45
        self.document.recompute()
        self.assertAlmostEqual(self.document.getObject(name).Distance.Value, 45)

    def test_a_copy_in_a_container_is_measured_at_its_place(self):
        part = self.document.addObject("App::Part", "Part")
        part.addObject(self.box())
        part.Placement.Base = FreeCAD.Vector(0, 0, 50)
        other = self.box("Other")
        self.document.recompute()
        path = {"object_path": "Part.Box"}
        token = self.ok("inspect_geometry", **path)["state_token"]
        path.update(subelement="Face5", state_token=token)
        result = self.ok(
            "measure_add", type="distance", references=[path, self.sub(other.Name, "Face6")]
        )
        self.assertAlmostEqual(result["value"], 40)

    def test_refusals_change_nothing(self):
        self.box()
        face = self.sub("Box", "Face1")
        sphere = self.document.addObject("Part::Sphere", "Sphere")
        self.document.recompute()
        ball = self.sub(sphere.Name, "Face1")
        self.refused("INVALID_ARGUMENT", "measure_add", type="distance", references=[face])
        self.refused("INVALID_ARGUMENT", "measure_add", type="radius", references=[face, face])
        self.refused("RECOMPUTE_FAILED", "measure_add", type="radius", references=[face])
        self.assertIsNone(self.document.getObject("Measurements"))
        stale = {**face, "state_token": "0" * 64}
        self.assertTrue(
            self.call("measure_add", type="area", references=[stale])["result"]["isError"]
        )
        self.assertIn(
            "NO_DIRECTION", str(self.call("measure_angle", first={"object": "Box"}, second=ball))
        )
        self.assertTrue(math.isclose(self.document.Box.Length.Value, 30))
