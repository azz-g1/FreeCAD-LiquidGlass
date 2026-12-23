# SPDX-License-Identifier: LGPL-2.1-or-later

"""Tests of the PartDesign modify tools: dressups, patterns, boolean, loft and sweep.

The models are built through the protocol engine only; the results are then read
from the FreeCAD objects, not from what the tools report.
"""

import json
import math
import unittest

import FreeCAD
import PartDesign  # noqa: F401  -- registers the PartDesign object types

import mcpserver
from mcpserver import (
    protocol,
    tools_document,
    tools_inspect,
    tools_partdesign_core,
    tools_partdesign_modify,
    tools_sketcher,
)

_TOOLS = {
    "partdesign_boolean",
    "partdesign_chamfer",
    "partdesign_fillet",
    "partdesign_loft",
    "partdesign_pattern",
    "partdesign_sweep",
    "partdesign_thickness",
}


def _registries():
    registries = (protocol.ToolRegistry(), protocol.ResourceRegistry())
    return registries + (protocol.PromptRegistry(),)


class TestMcpPartDesignModify(unittest.TestCase):
    def setUp(self):
        self.initial_documents = set(FreeCAD.listDocuments())
        self.addCleanup(self.close_documents)
        registries = _registries()
        for provider in (
            tools_document,
            tools_inspect,
            tools_sketcher,
            tools_partdesign_core,
            tools_partdesign_modify,
        ):
            provider.register(*registries)
        self.engine = protocol.McpProtocolEngine(*registries)
        self.document = FreeCAD.newDocument("McpPartDesignModify")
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
                getattr(obj, "AllowCompound", None),
            )
        return (
            self.document.UndoCount,
            self.document.RedoCount,
            self.document.getBookedTransactionID(),
            self.document.HasPendingTransaction,
            objects,
        )

    def subelements(self, name, kind):
        return self.ok("inspect_subelements", object=name, kind=kind, limit=200)

    def face(self, name, normal, offset):
        """``(FaceN, token)`` of the planar face with this normal at this height along it."""
        found = self.subelements(name, "face")
        for item in found["items"]:
            height = sum(a * b for a, b in zip(item["center"], normal, strict=True))
            if (
                item["surface_type"] == "Plane"
                and math.dist(item["normal"], normal) < 1e-6
                and abs(height - offset) < 1e-6
            ):
                return item["index_name"], found["state_token"]
        self.fail(f"{name} has no face with normal {normal} at {offset}")

    def edge(self, name, **fixed):
        """``(name:EdgeN, token)`` of the edge whose ends have these coordinates."""
        found = self.subelements(name, "edge")
        for item in found["items"]:
            ends = item["endpoints"]
            if len(ends) == 2 and all(
                abs(end["xyz".index(axis)] - value) < 1e-6
                for end in ends
                for axis, value in fixed.items()
            ):
                return f"{name}:{item['index_name']}", found["state_token"]
        self.fail(f"{name} has no edge at {fixed}")

    def sketch(self, body, geometry, support="XY_Plane"):
        sketch = self.ok("create_sketch", body=body, support=support)["sketch"]
        self.ok("sketch_add_geometry", sketch=sketch, geometry=[geometry])
        return sketch

    def rectangle(self, body, width, height, support="XY_Plane", **position):
        geometry = {"type": "rectangle", "width": width, "height": height, **position}
        return self.sketch(body, geometry, support)

    def circle(self, body, radius, support="XY_Plane", center=(0, 0)):
        geometry = {"type": "circle", "radius": radius, "center": list(center)}
        return self.sketch(body, geometry, support)

    def plane(self, body, height):
        offset = {"z": height}
        return self.ok("create_datum_plane", body=body, attachment_offset=offset)["datum"]

    def block(self, width, depth, height, **position):
        """A new Body with a padded rectangle; return the names of Body and pad."""
        body = self.ok("create_body")["body"]
        sketch = self.rectangle(body, width, depth, **position)
        pad = self.ok("partdesign_pad", sketch=sketch, length=height)["feature"]
        return body, pad

    def plate(self):
        """40 x 30 x 8, centred on the Z axis."""
        return self.block(40, 30, 8)

    def volume(self, body):
        return self.object(body).Shape.Volume

    def assert_solid(self, body, volume):
        shape = self.object(body).Shape
        self.assertTrue(shape.isValid())
        self.assertEqual(len(shape.Solids), 1)
        self.assertAlmostEqual(shape.Volume, volume, delta=1e-2)

    def assert_result(self, result, body, type_id, volume):
        self.assert_solid(body, volume)
        self.assertEqual(self.object(result["feature"]).TypeId, type_id)
        self.assertEqual(self.object(body).Tip.Name, result["feature"])
        self.assertEqual((result["solid_count"], result["is_valid"]), (1, True))
        self.assertAlmostEqual(result["volume"], volume, delta=1e-2)
        self.assertEqual(result["state_token"], self.token(body))

    # -- tests --------------------------------------------------------------

    def test_registration(self):
        self.assertIn("mcpserver.tools_partdesign_modify", mcpserver.get_provider_modules())
        self.assertIn("TestMcpPartDesignModify", FreeCAD.__unit_test__)
        registries = _registries()
        tools_partdesign_modify.register(*registries)
        specs = {spec.name: spec.mutates for spec in registries[0].specs()}
        self.assertEqual(specs, dict.fromkeys(_TOOLS, True))

    def test_fillet_and_chamfer_with_undo_and_redo(self):
        body, pad = self.plate()
        edge, token = self.edge(body, x=20, y=15)
        self.refused("STALE_REFERENCE", "partdesign_fillet", body=body, references=[edge], radius=2)
        self.refused("INVALID_ARGUMENT", "partdesign_fillet", body=body, radius=2)

        filleted_volume = 9600.0 - (4.0 - math.pi) * 8.0
        result = self.ok(
            "partdesign_fillet", body=body, references=[edge], state_token=token, radius=2
        )
        self.assert_result(result, body, "PartDesign::Fillet", filleted_volume)
        self.assertAlmostEqual(result["volume_change"], filleted_volume - 9600.0, delta=1e-2)
        self.ok("undo")
        self.assert_solid(body, 9600.0)
        self.ok("redo")
        self.assert_solid(body, filleted_volume)

        # The pad is no longer the tip: dressing it up would drop the fillet.
        old_edge, old_token = self.edge(pad, x=-20, y=-15)
        self.refused(
            "REFERENCE_NOT_TIP",
            "partdesign_chamfer",
            body=body,
            references=[old_edge],
            state_token=old_token,
            size=1,
        )

        edge, token = self.edge(body, x=-20, y=-15)
        arguments = {"body": body, "references": [edge], "state_token": token, "size": 1}
        self.refused("INVALID_ARGUMENT", "partdesign_chamfer", size2=2, **arguments)
        result = self.ok("partdesign_chamfer", **arguments)
        volume = filleted_volume - 4.0
        self.assert_result(result, body, "PartDesign::Chamfer", volume)
        self.assertAlmostEqual(result["volume_change"], -4.0, delta=1e-2)
        self.ok("undo")
        self.assert_solid(body, filleted_volume)
        self.ok("redo")
        self.assert_solid(body, volume)

        edge, token = self.edge(body, x=-20, y=15)
        self.ok(
            "partdesign_chamfer",
            body=body,
            references=[edge],
            state_token=token,
            size=1,
            chamfer_type="Two distances",
            size2=2,
        )
        self.assert_solid(body, volume - 8.0)
        edge, token = self.edge(body, x=20, y=-15)
        self.ok(
            "partdesign_chamfer",
            body=body,
            references=[edge],
            state_token=token,
            size=1,
            chamfer_type="Distance and Angle",
            angle=45,
        )
        self.assert_solid(body, volume - 12.0)

    def test_old_token_is_stale_after_a_hole_renumbers_the_faces(self):
        body, _pad = self.plate()
        old_top, old_token = self.face(body, (0, 0, 1), 8)
        self.ok("inspect_geometry", object=body, state_token=old_token)

        circle = self.circle(body, 3)
        self.ok(
            "partdesign_hole",
            sketch=circle,
            diameter=6,
            depth_type="ThroughAll",
            reversed=True,
        )
        top, token = self.face(body, (0, 0, 1), 8)
        self.assertNotEqual(top, old_top)

        stale = {"body": body, "state_token": old_token}
        reference = f"{body}:{old_top}"
        self.refused(
            "STALE_REFERENCE", "partdesign_fillet", references=[reference], radius=1, **stale
        )
        self.refused(
            "STALE_REFERENCE", "partdesign_thickness", faces=[reference], thickness=1, **stale
        )

        result = self.ok(
            "partdesign_fillet",
            body=body,
            references=[f"{body}:{top}"],
            state_token=token,
            radius=1,
        )
        self.assertEqual(result["subelements"], [top])
        self.assertLess(result["volume_change"], 0)
        shape = self.object(body).Shape
        self.assertTrue(shape.isValid())
        self.assertEqual(len(shape.Solids), 1)
        # Only the edges of the top face are rounded: it shrinks, the bottom does not.
        for normal, offset, area in (
            ((0, 0, 1), 8, 38 * 28 - 16 * math.pi),
            ((0, 0, -1), 0, 1200 - 9 * math.pi),
        ):
            name, _token = self.face(body, normal, offset)
            face = self.object(body).Shape.Faces[int(name.removeprefix("Face")) - 1]
            self.assertAlmostEqual(face.Area, area, delta=1e-2)

    def test_polar_pattern_of_a_bolt_circle(self):
        body, _pad = self.plate()
        circle = self.circle(body, 2, center=(10, 0))
        pocket = self.ok("partdesign_pocket", sketch=circle, type="ThroughAll", reversed=True)
        arguments = {
            "features": [pocket["feature"]],
            "pattern_type": "PolarPattern",
            "axis": "Z_Axis",
            "occurrences": 4,
        }
        self.refused("INVALID_ARGUMENT", "partdesign_pattern", length=10, **arguments)
        result = self.ok("partdesign_pattern", **arguments)
        self.assert_result(result, body, "PartDesign::PolarPattern", 9600.0 - 128.0 * math.pi)

    def test_linear_pattern_of_pockets(self):
        body, _pad = self.plate()
        square = self.rectangle(body, 4, 4, corner=[-15, -2])
        pocket = self.ok("partdesign_pocket", sketch=square, length=3, reversed=True)["feature"]
        result = self.ok(
            "partdesign_pattern",
            features=[pocket],
            pattern_type="LinearPattern",
            direction="X_Axis",
            length=24,
            occurrences=4,
        )
        self.assert_result(result, body, "PartDesign::LinearPattern", 9600.0 - 4 * 48.0)

        # Along an edge of the solid, which needs the token of the inspected shape. The
        # pocket is in the middle, so that the copy fits whichever way the edge runs.
        body, _pad = self.plate()
        square = self.rectangle(body, 4, 4)
        pocket = self.ok("partdesign_pocket", sketch=square, length=3, reversed=True)["feature"]
        edge, token = self.edge(body, y=-15, z=0)
        arguments = {
            "features": [pocket],
            "pattern_type": "LinearPattern",
            "direction": edge,
            "length": 12,
            "occurrences": 2,
        }
        self.refused("STALE_REFERENCE", "partdesign_pattern", **arguments)
        self.refused("STALE_REFERENCE", "partdesign_pattern", state_token="st1-old", **arguments)
        result = self.ok("partdesign_pattern", state_token=token, **arguments)
        self.assertEqual(self.object(result["feature"]).Direction[0].Name, pocket)
        self.assert_solid(body, 9600.0 - 2 * 48.0)

    def test_mirrored_boss(self):
        body, _pad = self.plate()
        boss_sketch = self.rectangle(body, 6, 6, support=self.plane(body, 8), corner=[8, -3])
        boss = self.ok("partdesign_pad", sketch=boss_sketch, length=5)["feature"]
        result = self.ok(
            "partdesign_pattern", features=[boss], pattern_type="Mirrored", plane="YZ_Plane"
        )
        self.assert_result(result, body, "PartDesign::Mirrored", 9600.0 + 2 * 180.0)
        self.assertAlmostEqual(self.object(body).Shape.Solids[0].CenterOfMass.x, 0, delta=1e-4)

        # Mirrored in its own side face instead.
        self.ok("undo")
        side, token = self.face(body, (-1, 0, 0), -8)
        arguments = {
            "features": [boss],
            "pattern_type": "Mirrored",
            "plane": f"{body}:{side}",
            "allow_clear_redo": True,
        }
        self.refused("STALE_REFERENCE", "partdesign_pattern", **arguments)
        self.ok("partdesign_pattern", state_token=token, **arguments)
        self.assert_solid(body, 9600.0 + 2 * 180.0)

    def test_pattern_that_leaves_a_separate_solid_is_rolled_back(self):
        body, _pad = self.plate()
        boss_sketch = self.rectangle(body, 6, 6, support=self.plane(body, 8), corner=[8, -3])
        boss = self.ok("partdesign_pad", sketch=boss_sketch, length=5)["feature"]
        arguments = {
            "features": [boss],
            "pattern_type": "LinearPattern",
            "direction": "X_Axis",
            "length": 60,
            "occurrences": 2,
        }
        for allow_compound in (True, False):
            # Without compounds FreeCAD itself would silently drop the copy.
            self.object(body).AllowCompound = allow_compound
            self.document.recompute()
            error = self.refused("MULTIPLE_SOLIDS", "partdesign_pattern", **arguments)
            self.assertTrue(error["details"]["rolled_back"], error)
            self.assertEqual(self.object(body).Tip.Name, boss)
            self.assert_solid(body, 9780.0)

    def test_boolean_between_bodies(self):
        target, _pad = self.block(20, 20, 10, corner=[0, 0])
        other, _other_pad = self.block(20, 10, 10, corner=[10, 5])
        self.refused(
            "CYCLIC_REFERENCE", "partdesign_boolean", body=target, tools=[target], operation="Cut"
        )

        for operation, volume in (("Cut", 3000.0), ("Fuse", 5000.0), ("Common", 1000.0)):
            result = self.ok(
                "partdesign_boolean",
                body=target,
                tools=[other],
                operation=operation,
                allow_clear_redo=True,
            )
            self.assert_result(result, target, "PartDesign::Boolean", volume)
            self.assert_solid(other, 2000.0)
            self.ok("undo")
            self.assert_solid(target, 4000.0)
        self.ok("redo")
        self.assert_solid(target, 1000.0)
        self.refused(
            "CYCLIC_REFERENCE", "partdesign_boolean", body=other, tools=[target], operation="Fuse"
        )

    def test_loft_additive_and_subtractive(self):
        body = self.ok("create_body")["body"]
        bottom = self.circle(body, 10)
        top = self.circle(body, 5, support=self.plane(body, 12))
        result = self.ok("partdesign_loft", sketch=bottom, sections=[top])
        self.assert_result(result, body, "PartDesign::AdditiveLoft", 700.0 * math.pi)

        body, _pad = self.plate()
        bottom = self.circle(body, 6)
        top = self.circle(body, 3, support=self.plane(body, 8))
        result = self.ok("partdesign_loft", sketch=bottom, sections=[top], subtractive=True)
        volume = 9600.0 - 168.0 * math.pi
        self.assert_result(result, body, "PartDesign::SubtractiveLoft", volume)

    def test_sweep_additive_and_subtractive(self):
        body = self.ok("create_body")["body"]
        profile = self.circle(body, 2)
        line = {"type": "line", "start": [0, 0], "end": [0, 20]}
        spine = self.sketch(body, line, support="XZ_Plane")
        result = self.ok("partdesign_sweep", sketch=profile, spine=[spine])
        self.assert_result(result, body, "PartDesign::AdditivePipe", 80.0 * math.pi)

        body, _pad = self.plate()
        profile = self.circle(body, 2)
        line = {"type": "line", "start": [0, 0], "end": [0, 8]}
        spine = self.sketch(body, line, support="XZ_Plane")
        arguments = {"sketch": profile, "spine": [f"{spine}:Edge1"], "subtractive": True}
        self.refused("STALE_REFERENCE", "partdesign_sweep", **arguments)
        result = self.ok("partdesign_sweep", state_token=self.token(spine), **arguments)
        volume = 9600.0 - 32.0 * math.pi
        self.assert_result(result, body, "PartDesign::SubtractivePipe", volume)

    def test_thickness_hollows_a_box(self):
        body, _pad = self.plate()
        # An App::Part is a container, not a link: references into it are accepted.
        self.document.addObject("App::Part", "Part").addObject(self.object(body))
        self.document.recompute()
        top, token = self.face(body, (0, 0, 1), 8)
        arguments = {"body": body, "faces": [f"{body}:{top}"], "thickness": 2}
        self.refused("STALE_REFERENCE", "partdesign_thickness", **arguments)
        result = self.ok("partdesign_thickness", state_token=token, **arguments)
        volume = 9600.0 - 36 * 26 * 6
        self.assert_result(result, body, "PartDesign::Thickness", volume)
        self.ok("undo")
        self.assert_solid(body, 9600.0)
        self.ok("redo")
        self.assert_solid(body, volume)

    def test_thickness_that_changes_nothing_is_rolled_back(self):
        body, pad = self.plate()
        top, token = self.face(body, (0, 0, 1), 8)
        for outward in (True, False):
            # Below its tolerance the kernel returns the solid as it was, without an error.
            error = self.refused(
                "NO_EFFECT",
                "partdesign_thickness",
                body=body,
                faces=[f"{body}:{top}"],
                state_token=token,
                thickness=1e-8,
                outward=outward,
            )
            self.assertTrue(error["details"]["rolled_back"], error)
            self.assertEqual(self.object(body).Tip.Name, pad)
            self.assertEqual(len(self.object(body).Shape.Faces), 6)
            self.assert_solid(body, 9600.0)

    def test_reference_through_a_link_is_refused(self):
        body, _pad = self.plate()
        boss_sketch = self.rectangle(body, 6, 6, support=self.plane(body, 8), corner=[8, -3])
        boss = self.ok("partdesign_pad", sketch=boss_sketch, length=5)["feature"]
        link = self.document.addObject("App::Link", "Instance")
        link.LinkedObject = self.object(body)
        link.Placement.Base = FreeCAD.Vector(-8, 0, 0)
        self.document.recompute()

        side, token = self.face(body, (-1, 0, 0), -8)
        arguments = {"features": [boss], "pattern_type": "Mirrored"}
        # The instance shows that face at x = 0; the source has it at x = 8.
        for path in (f"{link.Name}.{body}.", link.Name):
            key = "object_path" if "." in path else "object"
            found = self.ok("inspect_geometry", **{key: path})
            self.refused(
                "LINKED_REFERENCE",
                "partdesign_pattern",
                plane=f"{path}:{side}",
                state_token=found["state_token"],
                **arguments,
            )

        # The Body itself is still accepted while a link to it exists.
        self.ok("partdesign_pattern", plane=f"{body}:{side}", state_token=token, **arguments)
        self.assert_solid(body, 9960.0)
        centre = self.object(body).Shape.Solids[0].CenterOfMass
        self.assertAlmostEqual(centre.x, 8 * 360 / 9960, delta=1e-4)

    def test_tokens_of_a_body_whose_part_is_linked(self):
        body, _pad = self.plate()
        assembly = self.document.addObject("App::Part", "Assembly")
        assembly.addObject(self.object(body))
        assembly.Placement.Base = FreeCAD.Vector(5, 0, 0)
        link = self.document.addObject("App::Link", "Instance")
        link.LinkedObject = assembly
        link.Placement.Base = FreeCAD.Vector(-8, 0, 0)
        self.document.recompute()

        # The name of the Body now stands for two instances; this is the source one.
        path = f"{assembly.Name}.{body}."
        found = self.ok("inspect_subelements", object_path=path, kind="face")
        top = next(
            item["index_name"]
            for item in found["items"]
            if abs(item["center"][2] - 8) < 1e-6 and item["normal"][2] > 0.5
        )
        result = self.ok(
            "partdesign_thickness",
            body=body,
            faces=[f"{path}:{top}"],
            state_token=found["state_token"],
            thickness=2,
        )
        self.assert_solid(body, 9600.0 - 36 * 26 * 6)
        for key, object_path in (
            ("state_token", path),
            ("feature_state_token", f"{path}{result['feature']}."),
        ):
            current = self.ok("inspect_geometry", object_path=object_path)["state_token"]
            self.assertEqual(result[key], current, key)

    def test_oversized_fillet_is_rolled_back(self):
        body, pad = self.block(10, 10, 10)
        before = self.state()
        result = self.call("partdesign_fillet", body=body, use_all_edges=True, radius=100)
        self.assertTrue(result["isError"], result["structuredContent"])
        error = result["structuredContent"]["error"]
        self.assertIn(error["code"], ("RECOMPUTE_FAILED", "INVALID_SHAPE", "EMPTY_SHAPE"), error)
        self.assertTrue(error["details"]["rolled_back"], error)
        self.assertEqual(self.state(), before)
        self.assertEqual(self.object(body).Tip.Name, pad)
        self.assert_solid(body, 1000.0)

        edge, token = self.edge(body, x=5, y=5)
        result = self.ok(
            "partdesign_chamfer", body=body, references=[edge], state_token=token, size=1
        )
        self.assert_result(result, body, "PartDesign::Chamfer", 995.0)


if __name__ == "__main__":
    unittest.main()
