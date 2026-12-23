# SPDX-License-Identifier: LGPL-2.1-or-later

"""Tests of the assembly tools with a crank, a rod and a piston.

The way of the piston is compared with the formula of the slider-crank mechanism.
"""

import json
import math
import unittest

import FreeCAD
import Part

from mcpserver import (
    protocol,
    tools_assembly,
    tools_document,
    tools_inspect,
    tools_part,
)

_CRANK = 20.0
_ROD = 75.0
_X = FreeCAD.Vector(1, 0, 0)


def _cylinder(radius, length, base, axis=_X):
    return Part.makeCylinder(radius, length, FreeCAD.Vector(*base), axis)


def _box(size, base):
    return Part.makeBox(*size, FreeCAD.Vector(*base))


class TestMcpAssembly(unittest.TestCase):
    def setUp(self):
        self.initial_documents = set(FreeCAD.listDocuments())
        self.addCleanup(self.close_documents)
        registries = (
            protocol.ToolRegistry(),
            protocol.ResourceRegistry(),
            protocol.PromptRegistry(),
        )
        for provider in (tools_document, tools_inspect, tools_part, tools_assembly):
            provider.register(*registries)
        self.engine = protocol.McpProtocolEngine(*registries)
        self.document = FreeCAD.newDocument("McpAssembly")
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
        response = self.call(tool, **arguments)
        self.assertIn(code, json.dumps(response), response)
        return response

    def add(self, name, shape):
        feature = self.document.addObject("Part::Feature", name)
        feature.Shape = shape
        return feature

    def engine_parts(self):
        """Make the parts in place, with the piston at the top."""
        up = FreeCAD.Vector(0, 0, 1)
        bearing = _box((10, 60, 20), (-30, -30, -10)).cut(_cylinder(5, 30, (-40, 0, 0)))
        bore = _box((40, 40, 60), (-20, -20, 60)).cut(_cylinder(10, 80, (0, 0, 50), up))
        self.add("Frame", Part.makeCompound([bearing, bore]))
        self.add(
            "Crank",
            _cylinder(5, 30, (-30, 0, 0))
            .fuse(_box((5, 12, 32), (-9, -6, -6)))
            .fuse(_cylinder(4, 14, (-9, 0, _CRANK))),
        )
        rod = _box((6, 10, 85), (-3, -5, 15))
        rod = rod.cut(_cylinder(4, 20, (-10, 0, _CRANK)))
        self.add("Rod", rod.cut(_cylinder(3, 20, (-10, 0, _CRANK + _ROD))))
        piston = _cylinder(10, 25, (0, 0, 85), up).cut(_box((8, 30, 20), (-4, -15, 84)))
        self.add("Piston", piston.fuse(_cylinder(3, 14, (-7, 0, _CRANK + _ROD))))
        self.document.recompute()

    def assemble(self):
        self.engine_parts()
        self.ok(
            "assembly_create",
            name="Engine",
            components=["Frame", "Crank", "Rod", "Piston"],
            ground="Frame",
        )
        top = _CRANK + _ROD
        joints = []
        for kind, first, second, height, axis in (
            ("Revolute", "Frame", "Crank", 0, [1, 0, 0]),
            ("Revolute", "Crank", "Rod", _CRANK, [1, 0, 0]),
            ("Cylindrical", "Rod", "Piston", top, [1, 0, 0]),
            ("Cylindrical", "Frame", "Piston", top, [0, 0, 1]),
        ):
            result = self.ok(
                "assembly_add_joint",
                assembly="Engine",
                type=kind,
                first={"object": first},
                second={"object": second},
                at={"point": [0, 0, height], "axis": axis},
            )
            # The parts are in place, so a joint moves nothing.
            self.assertEqual(result["moved"], [])
            self.assertTrue(result["active"])
            joints.append(result["joint"])
        return joints

    def touched(self):
        return {obj.Name for obj in self.document.Objects if "Touched" in obj.State}

    def names(self):
        return {obj.Name for obj in self.document.Objects}

    def places(self):
        return {
            name: self.document.getObject(name).Placement.toMatrix().A
            for name in ("Frame", "Crank", "Rod", "Piston")
        }

    # ------------------------------------------------------------------

    def test_motion_follows_the_formula_and_leaves_no_trace(self):
        joints = self.assemble()
        # The redo history of a last step that was undone stays, too.
        self.ok("create_varset", name="Values")
        self.ok("undo")
        self.document.recompute()
        names, places = self.names(), self.places()
        history = self.document.UndoCount, self.document.RedoCount
        self.assertEqual(history[1], 1)
        touched = self.touched()
        result = self.ok(
            "assembly_simulate",
            assembly="Engine",
            motions=[{"joint": joints[0], "speed": 360}],
            steps=24,
            track=["Piston", "Crank"],
            check_pairs=[
                {"first": "Crank", "second": "Piston"},
                {"first": "Rod", "second": "Frame"},
            ],
        )
        heights = [place["position"][2] for place in result["paths"]["Piston"]]
        self.assertEqual(len(heights), 25)
        for step, height in enumerate(heights):
            angle = math.radians(15 * step)
            way = _CRANK * math.cos(angle)
            way += math.sqrt(_ROD**2 - (_CRANK * math.sin(angle)) ** 2)
            self.assertAlmostEqual(height, way - _CRANK - _ROD, 4)
        self.assertAlmostEqual(result["largest_travel"]["Piston"], 2 * _CRANK, 4)
        self.assertTrue(result["pairs_complete"])
        self.assertEqual([pair["status"] for pair in result["pairs"]], ["clear", "overlapping"])
        self.assertEqual(self.names(), names)
        self.assertEqual(self.places(), places)
        self.assertEqual((self.document.UndoCount, self.document.RedoCount), history)
        self.assertEqual(self.touched(), touched)

    def test_motion_can_stay_as_one_undo_step(self):
        joints = self.assemble()
        places, count = self.places(), self.document.UndoCount
        result = self.ok(
            "assembly_simulate",
            assembly="Engine",
            motions=[{"joint": joints[0], "formula": "initialValue + 3.14159265358979*time"}],
            steps=4,
            leave_at_step=4,
        )
        self.assertEqual({item["object"] for item in result["moved"]}, {"Crank", "Rod", "Piston"})
        self.assertAlmostEqual(
            self.document.getObject("Piston").Placement.Base.z, -2 * _CRANK, 4
        )
        self.assertEqual(self.document.UndoCount, count + 1)
        info = self.ok("assembly_get_info", assembly="Engine")
        for joint in info["joints"]:
            self.assertLess(joint["off_by_mm"], 1e-4)
        self.ok("undo")
        self.assertEqual(self.places(), places)

    def test_motion_that_cannot_run_is_refused(self):
        joints = self.assemble()
        names, places = self.names(), self.places()

        def simulate(code, joint=joints[0], **motion):
            self.refused(
                code,
                "assembly_simulate",
                assembly="Engine",
                motions=[{"joint": joint, **motion}],
                steps=8,
            )
            self.assertEqual(self.names(), names)
            self.assertEqual(self.places(), places)

        simulate("SIMULATION_STOPPED", formula="nonsense((")
        simulate("INVALID_ARGUMENT", formula="time; import os")
        simulate("INVALID_ARGUMENT")
        simulate("INVALID_ARGUMENT", speed=1, type="Linear")
        simulate("NOT_A_JOINT", joint="Crank", speed=1)
        # Farther than the crank lets the piston go.
        simulate("isError", joint=joints[3], type="Linear", speed=-100)

    def test_a_joint_brings_a_part_into_place(self):
        hole = _cylinder(5, 10, (20, 20, 0), FreeCAD.Vector(0, 0, 1))
        self.add("Base", _box((40, 40, 10), (0, 0, 0)).cut(hole))
        pin = self.add("Pin", _cylinder(5, 30, (0, 0, 0)))
        pin.Placement.Base = FreeCAD.Vector(100, 50, 25)
        self.document.recompute()
        self.ok("assembly_create", components=["Base", "Pin"], ground="Base")

        def side(name, kind):
            shape = self.document.getObject(name).Shape
            number = next(
                index
                for index, face in enumerate(shape.Faces, 1)
                if face.Surface.TypeId == kind
            )
            token = self.ok("inspect_geometry", object=name)["state_token"]
            return {"object": name, "subelement": f"Face{number}", "state_token": token}

        cylinder = "Part::GeomCylinder"
        arguments = {
            "assembly": "Assembly",
            "type": "Cylindrical",
            "first": side("Base", cylinder),
            "second": side("Pin", cylinder),
        }
        stale = {**arguments["second"], "state_token": "old"}
        self.refused("STALE_REFERENCE", "assembly_add_joint", **{**arguments, "second": stale})
        result = self.ok("assembly_add_joint", **arguments)
        self.assertEqual([item["object"] for item in result["moved"]], ["Pin"])
        axis = pin.Placement.Rotation.multVec(_X)
        self.assertAlmostEqual(abs(axis.z), 1, 6)
        self.assertAlmostEqual(pin.Placement.Base.x, 20, 5)
        self.assertAlmostEqual(pin.Placement.Base.y, 20, 5)
        self.ok("undo")
        self.assertAlmostEqual(pin.Placement.Base.x, 100, 6)

    def test_a_contradicting_joint_is_refused_and_rolled_back(self):
        self.assemble()
        names, places = self.names(), self.places()
        self.refused(
            "JOINTS_NOT_FULFILLED",
            "assembly_add_joint",
            assembly="Engine",
            type="Ball",
            first={"object": "Frame", "subelement": "Vertex1", "state_token": self.token("Frame")},
            second={
                "object": "Piston",
                "subelement": "Vertex1",
                "state_token": self.token("Piston"),
            },
        )
        self.assertEqual(self.names(), names)
        for name, place in self.places().items():
            for value, before in zip(place, places[name]):
                self.assertAlmostEqual(value, before, 6)
        self.ok("assembly_solve", assembly="Engine")

    def token(self, name):
        return self.ok("inspect_geometry", object=name)["state_token"]

    def test_ground_can_be_released(self):
        self.engine_parts()
        self.ok("assembly_create", name="Engine", components=["Frame", "Crank"], ground="Frame")
        self.refused("NOTHING_TO_CHANGE", "assembly_ground", assembly="Engine", object="Frame")
        result = self.ok("assembly_ground", assembly="Engine", object="Frame", grounded=False)
        self.assertEqual(result["grounded"], [])
        self.refused("NOT_GROUNDED", "assembly_solve", assembly="Engine")
        self.refused(
            "NOT_GROUNDED",
            "assembly_add_joint",
            assembly="Engine",
            type="Revolute",
            first={"object": "Frame"},
            second={"object": "Crank"},
            at={"point": [0, 0, 0], "axis": [1, 0, 0]},
        )
        result = self.ok("assembly_ground", assembly="Engine", object="Crank")
        self.assertEqual(result["grounded"], ["Crank"])

    def test_a_rigid_group_moves_as_one(self):
        joints = self.assemble()
        ring = self.add("Ring", _cylinder(10, 2, (0, 0, 104), FreeCAD.Vector(0, 0, 1)))
        self.document.recompute()
        self.ok("assembly_add_components", assembly="Engine", objects=["Ring"])
        group = self.ok(
            "assembly_rigid_group", assembly="Engine", objects=["Piston", "Ring"], name="Set"
        )
        self.refused(
            "ALREADY_IN_A_GROUP",
            "assembly_rigid_group",
            assembly="Engine",
            objects=["Ring", "Rod"],
        )
        result = self.ok(
            "assembly_simulate",
            assembly="Engine",
            motions=[{"joint": joints[0], "speed": 180}],
            steps=6,
            track=["Ring", "Piston"],
        )
        for of_ring, of_piston in zip(result["paths"]["Ring"], result["paths"]["Piston"]):
            self.assertAlmostEqual(of_ring["position"][2], of_piston["position"][2], 5)
        self.assertAlmostEqual(result["largest_travel"]["Ring"], 2 * _CRANK, 4)
        info = self.ok("assembly_get_info", assembly="Engine")
        members = {
            item["object"] for item in info["components"] if item["rigid_group"] == group["group"]
        }
        self.assertEqual(members, {"Piston", "Ring"})
        self.assertTrue(all(item["connected"] for item in info["components"]))
        self.assertAlmostEqual(ring.Placement.Base.z, 0, 9)

    def test_a_housing_of_several_parts_stands_still(self):
        self.engine_parts()
        self.add("Cover", _box((40, 40, 5), (-20, -20, 120)))
        self.document.recompute()
        # Not at the origin, and not the first of the group by its name.
        self.document.Cover.Placement.Base.z = 3
        self.document.recompute()
        self.ok(
            "assembly_create", name="Engine", components=["Frame", "Cover", "Crank"], ground="Frame"
        )
        self.ok("assembly_rigid_group", assembly="Engine", objects=["Frame", "Cover"])
        for _ in range(2):
            result = self.ok(
                "assembly_add_joint",
                assembly="Engine",
                type="Revolute",
                first={"object": "Cover"},
                second={"object": "Crank"},
                at={"point": [0, 0, 0], "axis": [1, 0, 0]},
            )
            self.assertEqual(result["moved"], [])
            self.ok("undo")
            self.document.recompute()
            self.ok("create_varset", name="Values", allow_clear_redo=True)
        self.assertEqual(self.document.Cover.Placement.Base.z, 3)

    def test_gears_turn_against_each_other(self):
        up = FreeCAD.Vector(0, 0, 1)
        self.add("Plate", _box((80, 40, 5), (-20, -20, -5)))
        self.add("Small", _cylinder(10, 5, (0, 0, 0), up))
        self.add("Large", _cylinder(20, 5, (30, 0, 0), up))
        self.document.recompute()
        self.ok("assembly_create", components=["Plate", "Small", "Large"], ground="Plate")
        joint = {}
        for name, x in (("Small", 0), ("Large", 30)):
            joint[name] = self.ok(
                "assembly_add_joint",
                assembly="Assembly",
                type="Revolute",
                first={"object": "Plate"},
                second={"object": name},
                at={"point": [x, 0, 0], "axis": [0, 0, 1]},
            )["joint"]
        sides = [
            {"object": name, "subelement": "Face1", "state_token": self.token(name)}
            for name in ("Small", "Large")
        ]
        gears = {"assembly": "Assembly", "type": "Gears", "first": sides[0], "second": sides[1]}
        self.refused("INVALID_ARGUMENT", "assembly_add_joint", **gears, distance=10)
        self.ok("assembly_add_joint", **gears, distance=10, distance2=20)
        result = self.ok(
            "assembly_simulate",
            assembly="Assembly",
            motions=[{"joint": joint["Small"], "speed": 90}],
            steps=4,
            leave_at_step=4,
        )
        self.assertTrue(result["joints_hold"])
        turned = {
            name: self.document.getObject(name).Placement.Rotation.toEuler()[0]
            for name in ("Small", "Large")
        }
        self.assertAlmostEqual(turned["Small"], 90, 3)
        self.assertAlmostEqual(turned["Large"], -45, 3)

    def test_parts_list_counts_copies(self):
        self.add("Bolt", _cylinder(3, 20, (0, 0, 0)))
        self.add("Plate", _box((50, 50, 5), (0, 0, 0)))
        self.document.recompute()
        copies = self.ok(
            "copy_object", object="Bolt", placements=[{"position": [0, y, 0]} for y in (10, 20)]
        )
        names = [copy["object"] for copy in copies["copies"]]
        self.ok("assembly_create", components=["Plate", "Bolt", *names], ground="Plate")
        result = self.ok("assembly_bill_of_materials", assembly="Assembly")
        rows = {row["object"]: row for row in result["rows"]}
        quantities = {name: row["quantity"] for name, row in rows.items()}
        self.assertEqual(quantities, {"Bolt": 3, "Plate": 1})
        self.assertAlmostEqual(rows["Bolt"]["volume"], math.pi * 9 * 20, 3)
        self.assertEqual([round(value, 6) for value in rows["Plate"]["size"]], [50, 50, 5])

    def test_wrong_components_are_refused(self):
        self.engine_parts()
        self.refused("INVALID_ARGUMENT", "assembly_create", components=["Rod"], ground="Frame")
        self.ok("create_varset", name="Values")
        self.refused("NOT_A_COMPONENT", "assembly_create", components=["Values"])
        self.ok("assembly_create", name="Engine", components=["Frame"], ground="Frame")
        self.refused("ALREADY_IN_A_GROUP", "assembly_create", components=["Frame"])
        self.refused("NOT_A_COMPONENT", "assembly_ground", assembly="Engine", object="Rod")
        self.refused("NOT_AN_ASSEMBLY", "assembly_get_info", assembly="Rod")


if __name__ == "__main__":
    unittest.main()
