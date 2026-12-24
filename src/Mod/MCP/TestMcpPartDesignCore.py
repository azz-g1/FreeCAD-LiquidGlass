# SPDX-License-Identifier: LGPL-2.1-or-later

"""Tests of the PartDesign tools: bodies, datums, pad, pocket, revolve, groove and hole.

The models are built through the protocol engine only; the results are then read
from the FreeCAD objects, not from what the tools report.
"""

import json
import math
import unittest

import FreeCAD
import Part
import PartDesign  # noqa: F401  -- registers the PartDesign object types

import mcpserver
from mcpserver import (
    protocol,
    tools_document,
    tools_inspect,
    tools_partdesign_core,
    tools_sketcher,
)

_TOOLS = {
    "create_body",
    "create_datum_line",
    "create_datum_plane",
    "create_datum_point",
    "partdesign_groove",
    "partdesign_helix",
    "partdesign_hole",
    "partdesign_pad",
    "partdesign_pocket",
    "partdesign_revolve",
}

_PLATE_VOLUME = 9600.0 - 72.0 * math.pi
_REVISED_VOLUME = 17500.0 - 160.0 * math.pi


def _registries():
    registries = (protocol.ToolRegistry(), protocol.ResourceRegistry())
    return registries + (protocol.PromptRegistry(),)


class TestMcpPartDesignCore(unittest.TestCase):
    def setUp(self):
        self.initial_documents = set(FreeCAD.listDocuments())
        self.addCleanup(self.close_documents)
        registries = _registries()
        for provider in (tools_document, tools_inspect, tools_sketcher, tools_partdesign_core):
            provider.register(*registries)
        self.engine = protocol.McpProtocolEngine(*registries)
        self.document = FreeCAD.newDocument("McpPartDesign")
        self.document.UndoMode = 1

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
        """The call fails with ``code`` and changes nothing."""
        before = self.state()
        result = self.call(tool, **arguments)
        self.assertTrue(result["isError"], result["structuredContent"])
        error = result["structuredContent"]["error"]
        self.assertEqual(error["code"], code, error)
        self.assertEqual(self.state(), before)
        return error

    # -- helpers ------------------------------------------------------------

    def object(self, name):
        return self.document.getObject(name)

    def token(self, name):
        return self.ok("inspect_geometry", object=name)["state_token"]

    def state(self):
        objects = {}
        for obj in self.document.Objects:
            tip = getattr(obj, "Tip", None)
            objects[obj.Name] = (
                sorted(obj.PropertiesList),
                obj.Visibility,
                tip.Name if tip else None,
                [item.Name for item in getattr(obj, "Group", [])],
            )
        return (
            self.document.UndoCount,
            self.document.RedoCount,
            self.document.getBookedTransactionID(),
            self.document.HasPendingTransaction,
            objects,
        )

    def face(self, name, normal, offset):
        """``name:FaceN`` of the planar face with this normal at this height along it."""
        direction = FreeCAD.Vector(*normal)
        for number, face in enumerate(self.object(name).Shape.Faces, 1):
            if (
                isinstance(face.Surface, Part.Plane)
                and (face.normalAt(0, 0) - direction).Length < 1e-7
                and abs(face.CenterOfMass.dot(direction) - offset) < 1e-7
            ):
                return f"{name}:Face{number}"
        self.fail(f"{name} has no face with normal {normal} at {offset}")

    def sketch(self, body, geometry, constraints=(), support="XY_Plane"):
        sketch = self.ok("create_sketch", body=body, support=support)["sketch"]
        self.ok("sketch_add_geometry", sketch=sketch, geometry=geometry)
        if constraints:
            solved = self.ok("sketch_add_constraints", sketch=sketch, constraints=list(constraints))
            self.assertEqual(solved["solver"]["dof"], 0, solved["solver"])
        return sketch

    def rectangle_sketch(self, body):
        center = {"type": "Symmetric", "first": 0, "first_pos": "start"}
        center.update({"second": 2, "second_pos": "start", "third": -1, "third_pos": "start"})
        return self.sketch(
            body,
            [{"type": "rectangle", "width": 40, "height": 30}],
            (
                center,
                {"type": "DistanceX", "first": 0, "value": 40, "name": "Width"},
                {"type": "DistanceY", "first": 1, "value": 30, "name": "Height"},
            ),
        )

    def circle_sketch(self, body):
        center = {"type": "Coincident", "first": 0, "first_pos": "center"}
        center.update({"second": -1, "second_pos": "start"})
        return self.sketch(
            body,
            [{"type": "circle", "diameter": 6}],
            (center, {"type": "Diameter", "first": 0, "value": 6, "name": "HoleDiameter"}),
        )

    def padded_plate(self):
        """A Body with a 40 x 30 x 8 pad; return the names of body, sketch and pad."""
        body = self.ok("create_body")["body"]
        sketch = self.rectangle_sketch(body)
        pad = self.ok("partdesign_pad", sketch=sketch, length=8)["feature"]
        return body, sketch, pad

    def assert_solid(self, body, size, volume):
        shape = self.object(body).Shape
        self.assertTrue(shape.isValid())
        self.assertEqual(len(shape.Solids), 1)
        box = shape.optimalBoundingBox(False, False)
        for value, wanted in zip((box.XLength, box.YLength, box.ZLength), size, strict=True):
            self.assertAlmostEqual(value, wanted, delta=1e-4)
        self.assertAlmostEqual(shape.Volume, volume, delta=1e-2)

    def assert_centered_hole(self, body, radius):
        cylinders = [
            face.Surface
            for face in self.object(body).Shape.Faces
            if isinstance(face.Surface, Part.Cylinder)
        ]
        self.assertTrue(cylinders)
        for cylinder in cylinders:
            self.assertAlmostEqual(cylinder.Center.x, 0, delta=1e-4)
            self.assertAlmostEqual(cylinder.Center.y, 0, delta=1e-4)
            self.assertAlmostEqual(cylinder.Radius, radius, delta=1e-4)

    def pocket_plate(self):
        body, base, pad = self.padded_plate()
        circle = self.circle_sketch(body)
        result = self.ok("partdesign_pocket", sketch=circle, type="ThroughAll", reversed=True)
        return body, base, pad, circle, result

    # -- tests --------------------------------------------------------------

    def test_registration(self):
        self.assertIn("mcpserver.tools_partdesign_core", mcpserver.get_provider_modules())
        self.assertIn("TestMcpPartDesignCore", FreeCAD.__unit_test__)
        registries = _registries()
        tools_partdesign_core.register(*registries)
        specs = {spec.name: spec.mutates for spec in registries[0].specs()}
        self.assertEqual(specs, dict.fromkeys(_TOOLS, True))

    def test_plate_with_pocket(self):
        body, base, pad, circle, result = self.pocket_plate()
        pocket = result["feature"]

        self.assertEqual(self.object(body).TypeId, "PartDesign::Body")
        self.assertEqual(self.object(pad).TypeId, "PartDesign::Pad")
        self.assertEqual(self.object(pocket).TypeId, "PartDesign::Pocket")
        self.assertEqual(self.object(pad).Profile[0].Name, base)
        self.assertEqual(self.object(pocket).Profile[0].Name, circle)
        self.assertEqual(self.object(pocket).BaseFeature.Name, pad)
        self.assertEqual(self.object(pocket).Type, "ThroughAll")
        self.assertEqual(self.object(body).Tip.Name, pocket)
        self.assert_solid(body, (40, 30, 8), _PLATE_VOLUME)
        self.assert_centered_hole(body, 3)

        self.assertEqual((result["solid_count"], result["is_valid"]), (1, True))
        self.assertAlmostEqual(result["volume"], _PLATE_VOLUME, delta=1e-2)
        self.assertAlmostEqual(result["volume_change"], -72.0 * math.pi, delta=1e-2)
        self.assertAlmostEqual(result["bound_box"]["ZLength"], 8, delta=1e-4)
        self.assertEqual(result["state_token"], self.token(body))
        self.assertEqual(result["feature_state_token"], self.token(pocket))

    def test_plate_with_hole(self):
        body, _base, pad = self.padded_plate()
        circle = self.circle_sketch(body)
        arguments = {"sketch": circle, "diameter": 6, "depth_type": "ThroughAll", "reversed": True}
        self.refused("INVALID_ARGUMENT", "partdesign_hole", hole_cut_type="Nonsense", **arguments)
        self.refused("INVALID_ARGUMENT", "partdesign_hole", threaded=True, **arguments)
        result = self.ok("partdesign_hole", **arguments)

        hole = self.object(result["feature"])
        self.assertEqual(hole.TypeId, "PartDesign::Hole")
        self.assertEqual(hole.Profile[0].Name, circle)
        self.assertEqual(hole.BaseFeature.Name, pad)
        self.assertEqual(self.object(body).Tip.Name, hole.Name)
        self.assert_solid(body, (40, 30, 8), _PLATE_VOLUME)
        self.assert_centered_hole(body, 3)
        self.assertEqual(result["diameter"], 6)
        self.assertEqual(result["state_token"], self.token(body))

    def test_revision_undo_and_redo(self):
        body, base, pad, circle, _result = self.pocket_plate()
        self.ok("sketch_modify_constraint", sketch=base, name="Width", value=50)
        self.ok("sketch_modify_constraint", sketch=base, name="Height", value=35)
        self.ok("set_expression", object=pad, property="Length", expression="10 mm")
        self.ok("sketch_modify_constraint", sketch=circle, name="HoleDiameter", value=8)
        self.assert_solid(body, (50, 35, 10), _REVISED_VOLUME)
        self.assert_centered_hole(body, 4)

        for _ in range(4):
            self.ok("undo")
        self.assert_solid(body, (40, 30, 8), _PLATE_VOLUME)
        for _ in range(4):
            self.ok("redo")
        self.assert_solid(body, (50, 35, 10), _REVISED_VOLUME)

    def test_revolve_and_groove_on_datums(self):
        body = self.ok("create_body")["body"]
        profile = self.sketch(
            body,
            [{"type": "rectangle", "corner": [0, 0], "width": 10, "height": 20}],
            support="XZ_Plane",
        )
        left = next(
            number
            for number, edge in enumerate(self.object(profile).Shape.Edges, 1)
            if all(abs(vertex.Point.x) < 1e-7 for vertex in edge.Vertexes)
        )
        edge = f"{profile}:Edge{left}"
        self.refused("STALE_REFERENCE", "partdesign_revolve", sketch=profile, axis=edge)
        self.refused(
            "STALE_REFERENCE",
            "partdesign_revolve",
            sketch=profile,
            axis=edge,
            state_token="st1-stale",
        )
        revolved = self.ok(
            "partdesign_revolve", sketch=profile, axis=edge, state_token=self.token(profile)
        )
        self.assert_solid(body, (20, 20, 20), 2000.0 * math.pi)
        self.assertEqual(self.object(revolved["feature"]).TypeId, "PartDesign::Revolution")

        plane = self.ok("create_datum_plane", body=body, support="XZ_Plane")
        line = self.ok("create_datum_line", body=body, support="XZ_Plane", map_mode="ObjectY")
        direction = self.object(line["datum"]).Placement.Rotation.multVec(FreeCAD.Vector(0, 0, 1))
        self.assertAlmostEqual(abs(direction.z), 1)
        cut = self.sketch(
            body,
            [{"type": "rectangle", "corner": [8, 8], "width": 4, "height": 4}],
            support=plane["datum"],
        )
        groove = self.ok("partdesign_groove", sketch=cut, axis=line["datum"])
        self.assertEqual(self.object(groove["feature"]).TypeId, "PartDesign::Groove")
        self.assertEqual(self.object(body).Tip.Name, groove["feature"])
        # The ring between the radii 8 and 10, 4 high, is gone.
        self.assert_solid(body, (20, 20, 20), 1856.0 * math.pi)

    def test_helix_makes_a_spring_and_cuts_a_thread(self):
        # The wire of a coil spring: a circle beside the vertical axis of its sketch.
        body = self.ok("create_body")["body"]
        wire = {"type": "circle", "center": [8.5, 1.5], "radius": 1.5}
        sketch = self.sketch(body, [wire], support="XZ_Plane")
        for arguments in ({}, {"pitch": 8}, {"pitch": 8, "height": 48, "turns": 6}):
            self.refused("INVALID_ARGUMENT", "partdesign_helix", sketch=sketch, **arguments)
        self.refused(
            "NO_BASE_SOLID", "partdesign_helix", sketch=sketch, height=48, turns=6, subtractive=True
        )
        volume = 2.25 * math.pi * 2 * math.pi * 8.5 * 6
        for given in ({"height": 48, "turns": 6}, {"pitch": 8, "height": 48}):
            result = self.ok("partdesign_helix", sketch=sketch, **given)
            self.assertEqual(self.object(result["feature"]).TypeId, "PartDesign::AdditiveHelix")
            self.assertAlmostEqual(result["pitch"], 8, places=6)
            self.assertAlmostEqual(result["turns"], 6, places=6)
            self.assertAlmostEqual(result["height"], 48, places=6)
            self.assertEqual(result["solid_count"], 1)
            self.assertAlmostEqual(result["volume"], volume, delta=volume * 0.005)
            box = self.object(body).Shape.optimalBoundingBox(False)
            self.assertAlmostEqual(box.ZMin, 0, places=2)
            self.assertAlmostEqual(box.ZMax, 51, places=2)
            self.assertAlmostEqual(box.XMax, 10, places=2)
            body = self.ok("create_body")["body"]
            sketch = self.sketch(body, [wire], support="XZ_Plane")

        body = self.ok("create_body")["body"]
        circle = {"type": "circle", "center": [0, 0], "radius": 10}
        self.ok("partdesign_pad", sketch=self.sketch(body, [circle]), length=30)
        corners = ([9, 5], [11, 4], [11, 6])
        notch = [{"type": "line", "start": corners[i - 1], "end": corners[i]} for i in range(3)]
        sketch = self.sketch(body, notch, support="XZ_Plane")
        result = self.ok(
            "partdesign_helix", sketch=sketch, pitch=4, turns=4, left_handed=True, subtractive=True
        )
        feature = self.object(result["feature"])
        self.assertEqual(feature.TypeId, "PartDesign::SubtractiveHelix")
        self.assertTrue(feature.LeftHanded)
        self.assertEqual(result["solid_count"], 1)
        # Half of the notch height is in the cylinder: a triangle 1 deep and 1 high.
        self.assertAlmostEqual(result["volume_change"], -0.5 * 2 * math.pi * 29 / 3 * 4, delta=2)

    def test_helix_with_overlapping_turns_is_refused(self):
        body = self.ok("create_body")["body"]
        wire = {"type": "circle", "center": [8.5, 1.5], "radius": 1.5}
        sketch = self.sketch(body, [wire], support="XZ_Plane")
        # The volume of such a spring was wrong, and thirty turns in 1 mm took 14 seconds.
        for given in ({"pitch": 2.9, "turns": 5}, {"height": 1, "turns": 30, "angle": 2}):
            for more in ({}, {"reversed": True}):
                arguments = {**given, **more, "sketch": sketch}
                self.refused("INVALID_ARGUMENT", "partdesign_helix", **arguments)
                self.assertIn(
                    "run through each other",
                    json.dumps(self.call("partdesign_helix", **arguments)),
                )
        # Turns that only touch, or lie beside each other as in a flat spiral, are fine.
        for given in ({"pitch": 3, "turns": 5}, {"pitch": 1, "turns": 3, "angle": 75}):
            result = self.ok("partdesign_helix", sketch=sketch, **given)
            self.assertAlmostEqual(result["turns"], given["turns"], places=6)
            self.assertAlmostEqual(result["pitch"], given["pitch"], places=6)
            self.assertEqual(result["solid_count"], 1)
            body = self.ok("create_body")["body"]
            sketch = self.sketch(body, [wire], support="XZ_Plane")

    def test_face_references_need_the_current_state_token(self):
        body, _base, pad = self.padded_plate()
        old = self.token(pad)
        self.ok("set_expression", object=pad, property="Length", expression="9 mm")
        top = self.face(pad, (0, 0, 1), 9)
        for stale in ({}, {"state_token": old}):
            self.refused(
                "STALE_REFERENCE", "create_datum_plane", body=body, support=top, **stale
            )
        datum = self.ok(
            "create_datum_plane",
            body=body,
            support=top,
            state_token=self.token(pad),
            attachment_offset={"z": 2},
        )
        self.assertAlmostEqual(datum["placement"]["z"], 11)
        self.assertEqual(datum["support"]["object"], pad)

        old = self.token(pad)  # of the 9 mm pad
        self.ok("set_expression", object=pad, property="Length", expression="8 mm")
        circle = self.circle_sketch(body)
        top = self.face(pad, (0, 0, 1), 8)
        arguments = {"sketch": circle, "type": "UpToFace", "up_to_face": top, "reversed": True}
        for stale in ({}, {"state_token": old}):
            self.refused("STALE_REFERENCE", "partdesign_pocket", **arguments, **stale)
        self.refused(
            "STALE_REFERENCE", "partdesign_pad", sketch=circle, type="UpToFace", up_to_face=top
        )
        self.ok("partdesign_pocket", state_token=self.token(pad), **arguments)
        self.assert_solid(body, (40, 30, 8), _PLATE_VOLUME)

    def test_body_in_a_part_and_datum_point(self):
        part = self.document.addObject("App::Part", "Part")
        self.document.recompute()
        created = self.ok("create_body", part=part.Name, label="Housing")
        body = created["body"]
        self.assertEqual(created["label"], "Housing")
        self.assertEqual(set(created["origin_planes"]), {"XY_Plane", "XZ_Plane", "YZ_Plane"})
        self.assertIsNone(created["state_token"])
        self.assertIn(self.object(body), part.Group)

        point = self.ok("create_datum_point", body=body, attachment_offset={"z": 5})
        self.assertAlmostEqual(self.object(point["datum"]).Placement.Base.z, 5)
        other = self.ok("create_body")["body"]
        self.refused(
            "REFERENCE_OUTSIDE_BODY", "create_datum_plane", body=other, support=point["datum"]
        )

        sketch = self.rectangle_sketch(body)
        self.refused("NO_BASE_SOLID", "partdesign_pocket", sketch=sketch, length=1)
        pad = self.ok("partdesign_pad", sketch=sketch, type="TwoDimensions", length=5, length2=3)
        self.assert_solid(body, (40, 30, 8), 9600.0)
        self.assertEqual(pad["state_token"], self.token(body))

    def test_failed_feature_is_rolled_back(self):
        body, _base, pad = self.padded_plate()
        open_wire = self.sketch(
            body,
            [
                {"type": "line", "start": [0, 0], "end": [5, 0]},
                {"type": "line", "start": [5, 0], "end": [5, 5]},
            ],
        )
        error = self.refused("RECOMPUTE_FAILED", "partdesign_pad", sketch=open_wire, length=5)
        self.assertTrue(error["details"]["rolled_back"], error)
        self.assertEqual(self.object(body).Tip.Name, pad)
        self.assert_solid(body, (40, 30, 8), 9600.0)

        # A pad that would leave a second, separate solid.
        apart = self.sketch(body, [{"type": "circle", "center": [100, 0], "radius": 2}])
        before = self.state()
        result = self.call("partdesign_pad", sketch=apart, length=5)
        self.assertTrue(result["isError"], result["structuredContent"])
        self.assertTrue(result["structuredContent"]["error"]["details"]["rolled_back"])
        self.assertEqual(self.state(), before)

        circle = self.circle_sketch(body)
        self.ok("partdesign_pocket", sketch=circle, type="ThroughAll", reversed=True)
        self.assert_solid(body, (40, 30, 8), _PLATE_VOLUME)
