# SPDX-License-Identifier: LGPL-2.1-or-later

"""Tests of the tools that build houses."""

import json
import math
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import FreeCAD

from mcpserver import config, protocol, tools_bim, tools_inspect, tools_io, tools_part

FIELD = [[0, 0], [10000, 0], [10000, 8000], [0, 8000]]
ELL = [[0, 0], [8000, 0], [8000, 4000], [4000, 4000], [4000, 9000], [0, 9000]]


class TestMcpBim(unittest.TestCase):
    def setUp(self):
        self.initial_documents = set(FreeCAD.listDocuments())
        self.addCleanup(self.close_documents)
        registries = (
            protocol.ToolRegistry(),
            protocol.ResourceRegistry(),
            protocol.PromptRegistry(),
        )
        for provider in (tools_inspect, tools_part, tools_bim, tools_io):
            provider.register(*registries)
        self.engine = protocol.McpProtocolEngine(*registries)
        self.document = FreeCAD.newDocument("McpBim")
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

    def shape(self, name):
        return self.document.getObject(name).Shape

    def levels(self, *heights):
        levels = [
            {"label": f"Level {number}", "height": height, "floor_thickness": 200}
            for number, height in enumerate(heights)
        ]
        return [item["level"] for item in self.ok("bim_create_building", levels=levels)["levels"]]

    def outer(self, level, **more):
        arguments = {"points": FIELD, "closed": True, "side": "inside", "thickness": 200, **more}
        return self.ok("bim_add_wall", level=level, **arguments)["object"]

    def codes(self):
        return [finding["code"] for finding in self.ok("bim_get_info")["findings"]]

    # -- levels --------------------------------------------------------------

    def test_levels_stand_on_each_other(self):
        self.refused("LEVEL_REQUIRED", "bim_add_wall", points=FIELD, thickness=200)
        made = self.ok(
            "bim_create_building",
            label="Villa",
            elevation=100,
            levels=[
                {"label": "Ground", "height": 3000, "floor_thickness": 200},
                {"label": "First", "height": 2800, "floor_thickness": 250},
            ],
        )
        self.assertEqual([item["elevation"] for item in made["levels"]], [100, 3350])
        more = self.ok(
            "bim_create_building",
            building=made["building"],
            levels=[{"label": "Attic", "height": 2000, "floor_thickness": 250}],
        )
        self.assertEqual(more["levels"][0]["elevation"], 3350 + 2800 + 250)
        self.assertEqual(len(self.document.getObject(made["building"]).Group), 3)
        self.refused("LEVEL_REQUIRED", "bim_add_wall", points=FIELD, thickness=200)
        self.refused("NOT_A_LEVEL", "bim_add_space", level=made["building"], at=[0, 0])
        self.document.undo()
        self.assertEqual(len(self.document.getObject(made["building"]).Group), 2)

    # -- walls ---------------------------------------------------------------

    def test_sides_of_walls(self):
        (level,) = self.levels(3000)
        # Against the clock and with it, the same side is the same place.
        for points in (FIELD, FIELD[::-1]):
            for side, ground in (
                ("inside", 80 - 9.6 * 7.6),
                ("outside", 10.4 * 8.4 - 80),
                ("center", 10.2 * 8.2 - 9.8 * 7.8),
            ):
                name = self.outer(level, points=points, side=side)
                self.assertAlmostEqual(self.shape(name).Volume / 3e9, ground, 6)
                self.document.undo()
                self.document.clearUndos()
        for side, low in (("left", 0), ("right", -300), ("center", -150)):
            line = [[0, 0], [5000, 0]]
            made = self.ok("bim_add_wall", points=line, side=side, thickness=300, height=2000)
            self.assertAlmostEqual(made["bound_box"]["YMin"], low, 6)
            self.assertAlmostEqual(made["bound_box"]["ZMax"], 2000, 6)

    def test_walls_follow_their_level(self):
        ground, first = self.levels(3000, 2800)
        wall = self.outer(first)
        window = self.ok(
            "bim_add_opening", wall=wall, type="window_fixed", at=[5000, 0], width=1000, height=1200
        )["object"]
        level = self.document.getObject(first)
        level.Height = 3500
        level.Placement.Base.z += 100
        self.document.recompute()
        self.assertAlmostEqual(self.shape(wall).BoundBox.ZMin, 3300, 6)
        self.assertAlmostEqual(self.shape(wall).BoundBox.ZMax, 6800, 6)
        self.assertAlmostEqual(self.shape(window).BoundBox.ZMin, 4200, 6)
        # An opening made after the move finds its place too.
        late = self.ok(
            "bim_add_opening", wall=wall, type="window_fixed", at=[8000, 0], width=1000, height=1200
        )
        self.assertAlmostEqual(late["bound_box"]["ZMin"], 4200, 6)

    def test_wrong_walls_are_refused(self):
        self.levels(3000)
        self.refused("same point twice", "bim_add_wall", points=[[0, 0], [0, 0]], thickness=100)
        crossing = [[0, 0], [5000, 0], [5000, 5000], [2000, -3000]]
        self.refused("crosses", "bim_add_wall", points=crossing, thickness=100)
        back = [[0, 0], [5000, 0], [2000, 0]]
        self.refused("runs back", "bim_add_wall", points=back, thickness=100)
        self.refused(
            "closed=true", "bim_add_wall", points=FIELD[:3], thickness=100, side="inside"
        )
        self.refused(
            "shorter than", "bim_add_wall", points=[[0, 0], [5000, 0], [5000, 100]], thickness=200
        )

    def test_overlapping_walls_are_named(self):
        (level,) = self.levels(3000)
        outer = self.outer(level)
        good = self.ok("bim_add_wall", points=[[6000, 200], [6000, 7800]], thickness=120)
        self.assertEqual(good["overlaps"], [])
        self.assertEqual(self.codes(), [])
        bad = self.ok("bim_add_wall", points=[[3000, 0], [3000, 7800]], thickness=120)
        self.assertEqual([item["object"] for item in bad["overlaps"]], [outer])
        self.assertEqual(self.codes(), ["WALLS_OVERLAP"])

    # -- openings ------------------------------------------------------------

    def test_every_kind_of_opening(self):
        (level,) = self.levels(3000)
        wall = self.outer(level)
        whole = self.shape(wall).Volume
        places = [([5000, 0], 0), ([10000, 4000], 90), ([5000, 8000], 180), ([0, 4000], 270)]
        for number, kind in enumerate(tools_bim._WINDOWS):
            place = places[number % 4][0]
            made = self.ok(
                "bim_add_opening",
                wall=wall,
                type=kind,
                at=place,
                width=1200,
                height=1500,
                sill=300,
                flip=bool(number % 2),
                allow_clear_redo=True,
            )
            self.assertAlmostEqual(whole - self.shape(wall).Volume, 1200 * 1500 * 200, 0)
            if kind != "opening":
                # The frame is in the middle of the wall.
                box = self.shape(made["object"]).BoundBox
                around = self.shape(wall).BoundBox
                axis = "Y" if number % 2 == 0 else "X"
                low = getattr(box, f"{axis}Min") - getattr(around, f"{axis}Min")
                high = getattr(around, f"{axis}Max") - getattr(box, f"{axis}Max")
                # The leaves of some windows stand 20 mm in front of the frame.
                self.assertIn(round(min(low, high), 6), (30, 50), kind)
                self.assertAlmostEqual(box.ZMin, 300, 6)
            self.document.undo()
            self.assertAlmostEqual(self.shape(wall).Volume, whole, 0)

    def test_openings_that_do_not_fit(self):
        (level,) = self.levels(3000)
        wall = self.outer(level)
        door = {"wall": wall, "type": "door", "width": 1000, "height": 2100}
        self.ok("bim_add_opening", at=[2000, 0], **door)
        self.refused("DOES_NOT_FIT", "bim_add_opening", at=[2900, 0], **door)
        self.refused("NO_WALL_THERE", "bim_add_opening", at=[2100, 0], **door)
        self.refused("around the corner", "bim_add_opening", at=[9400, 0], **door)
        self.refused("DOES_NOT_FIT", "bim_add_opening", at=[9900, 0], **door)
        self.refused("DOES_NOT_FIT", "bim_add_opening", at=[5000, 0], **{**door, "height": 3100})
        self.refused("NOT_ON_WALL", "bim_add_opening", at=[5000, 4000], **door)
        self.assertEqual(self.codes(), [])
        # Changes by hand are found.
        opening = self.document.getObject("Window")
        opening.Base.Placement.Base.x = 9500
        self.document.recompute()
        self.assertIn("BEYOND_WALL", self.codes())

    def test_opening_in_a_wall_of_no_level(self):
        self.levels(3000)
        made = self.ok("bim_add_wall", points=[[0, 0], [4000, 0]], thickness=200)
        level, wall = (self.document.getObject(made[key]) for key in ("level", "object"))
        wall.Height = 3000
        level.removeObject(wall)
        self.document.recompute()
        made = self.ok(
            "bim_add_opening", wall=wall.Name, type="door", at=[2000, 0], width=900, height=2100
        )
        self.assertIsNone(made["level"])
        self.assertAlmostEqual(wall.Shape.Volume, (4000 * 3000 - 900 * 2100) * 200, 0)

    # -- slabs, columns, beams -----------------------------------------------

    def test_slab_with_holes(self):
        ground, first = self.levels(3000, 2800)
        hole = [[1000, 1000], [3000, 1000], [3000, 2000], [1000, 2000]]
        made = self.ok("bim_add_slab", level=first, points=FIELD, holes=[hole], thickness=200)
        self.assertEqual((made["area"], made["ifc_type"]), (78, "Slab"))
        self.assertAlmostEqual(made["bound_box"]["ZMin"], 3000, 6)
        self.assertAlmostEqual(made["bound_box"]["ZMax"], 3200, 6)
        self.outer(ground)
        self.assertEqual(self.codes(), [])
        self.ok("bim_add_slab", level=ground, points=FIELD, thickness=200, top=3000)
        self.assertIn("SLAB_IN_ELEMENT", self.codes())
        outside = [[9000, 1000], [11000, 1000], [11000, 2000]]
        arguments = {"level": ground, "points": FIELD, "thickness": 200}
        self.refused("beyond the slab", "bim_add_slab", holes=[outside], **arguments)
        self.refused("overlap", "bim_add_slab", holes=[hole, hole], **arguments)

    def test_columns_and_beams(self):
        (level,) = self.levels(3000)
        places = [[0, 0], [5000, 0], [5000, 4000]]
        made = self.ok("bim_add_columns", at=places, size=[300, 500], rotation=90, label="C")
        self.assertEqual(len(made["objects"]), 3)
        for name, (x, y) in zip(made["objects"], places):
            box = self.shape(name).BoundBox
            self.assertAlmostEqual(box.XLength, 500, 6)
            self.assertAlmostEqual(box.YLength, 300, 6)
            self.assertTrue(box.Center.isEqual(FreeCAD.Vector(x, y, 1500), 1e-6))
        self.assertEqual(self.document.getObject(made["objects"][2]).Label, "C 3")
        (round_one,) = [self.ok("bim_add_columns", at=[[2000, 2000]], diameter=400)["object"]]
        self.assertAlmostEqual(self.shape(round_one).Volume, math.pi * 200**2 * 3000, 0)
        self.document.getObject(level).Height = 2500
        self.document.recompute()
        for name in (round_one, *made["objects"]):
            self.assertAlmostEqual(self.shape(name).BoundBox.ZMax, 2500, 6)
        beam = self.ok("bim_add_beam", start=[0, 0], end=[3000, 4000], size=[200, 400])
        self.assertAlmostEqual(beam["length"], 5000)
        self.assertAlmostEqual(beam["volume"], 5000 * 200 * 400, 0)
        self.assertAlmostEqual(beam["bound_box"]["ZMax"], 2500, 6)
        self.assertAlmostEqual(beam["underside_above_level"], 2100)
        self.refused("either size or diameter", "bim_add_columns", at=[[0, 0]])
        self.refused("same place", "bim_add_columns", at=[[1, 1], [1, 1]], diameter=100)

    # -- roofs ---------------------------------------------------------------

    def test_roofs(self):
        (level,) = self.levels(3000)
        rise = math.tan(math.radians(30))
        cover = 200 / math.cos(math.radians(30))
        for points in (FIELD, FIELD[::-1], FIELD[1:] + FIELD[:1]):
            for kind, height, box in (
                ("hip", 4000 * rise, (10800, 8800)),
                ("gable", 4000 * rise, (10000, 8800)),
            ):
                made = self.ok("bim_add_roof", points=points, type=kind, allow_clear_redo=True)
                self.assertAlmostEqual(made["top_above_level"], 3000 + height + cover, 2)
                size = made["bound_box"]
                self.assertAlmostEqual(size["XLength"], box[0], 3)
                self.assertAlmostEqual(size["YLength"], box[1], 3)
                self.document.undo()
        redo = {"allow_clear_redo": True}
        for low, length in (([5000, 0], 8000), ([0, 4000], 10000)):
            made = self.ok(
                "bim_add_roof", points=FIELD, type="shed", low_side=low, angle=10, overhang=0, **redo
            )
            top = 3000 + length * math.tan(math.radians(10)) + 200 / math.cos(math.radians(10))
            self.assertAlmostEqual(made["top_above_level"], top, 2)

    def test_roof_over_an_ell(self):
        self.levels(3000)
        self.refused("4 sides", "bim_add_roof", points=ELL, type="gable")
        for angles in ([30] * 6, [30, 0, 30, 30, 0, 30]):
            made = self.ok("bim_add_roof", points=ELL, angles=angles)
            top = 3000 + 2000 * math.tan(math.radians(30)) + 200 / math.cos(math.radians(30))
            self.assertAlmostEqual(made["top_above_level"], top, 1)
        # The same sides when the corners go round the other way.
        other = self.ok("bim_add_roof", points=ELL[::-1], angles=[0, 30, 30, 0, 30, 30])
        self.assertAlmostEqual(other["volume"] / made["volume"], 1, 5)
        self.refused("needs 6 values", "bim_add_roof", points=ELL, angles=[30] * 5)
        self.refused("no side", "bim_add_roof", points=ELL, angles=[0] * 6)

    def test_walls_grow_up_to_the_roof(self):
        (level,) = self.levels(3000)
        wall = self.outer(level)
        low = self.shape(wall).Volume
        made = self.ok("bim_add_roof", points=FIELD, type="gable", walls=[wall])
        gables = 2 * 200 * (8000 * 4000 * math.tan(math.radians(30)) / 2)
        self.assertGreater(self.shape(wall).Volume, low + gables)
        roof = self.shape(made["object"])
        self.assertLess(self.shape(wall).common(roof).Volume, 1)
        # Roof and wall are both in the level; a move takes them along once.
        volume, bottom = self.shape(wall).Volume, roof.BoundBox.ZMin
        self.document.getObject(level).Placement.Base.z = 700
        self.document.recompute()
        self.assertAlmostEqual(self.shape(made["object"]).BoundBox.ZMin, bottom + 700, 3)
        self.assertAlmostEqual(self.shape(wall).Volume / volume, 1, 6)

    # -- stairs --------------------------------------------------------------

    def test_stairs(self):
        ground, first = self.levels(3000, 2800)
        made = self.ok("bim_add_stairs", level=ground, start=[1000, 1000], direction=90)
        self.assertEqual((made["steps"], made["rises_to"]), (19, 3200))
        self.assertAlmostEqual(made["riser"], 3200 / 19, 2)
        self.assertEqual(made["end"], [1000, 1000 + 18 * 280])
        self.assertEqual(made["warnings_for_use"], [])
        box = made["bound_box"]
        self.assertAlmostEqual(box["XMin"], 500, 3)
        self.assertAlmostEqual(box["XMax"], 1500, 3)
        self.assertAlmostEqual(box["YMin"], 1000, 3)
        # Without a hole the slab hits the head; with the one it asked for it does not.
        self.ok("bim_add_slab", level=first, points=FIELD, thickness=200)
        self.assertEqual(self.codes(), ["LOW_HEADROOM"])
        self.document.undo()
        holes = [made["hole_needed_in_slab_above"]]
        self.ok(
            "bim_add_slab",
            level=first,
            points=FIELD,
            thickness=200,
            holes=holes,
            allow_clear_redo=True,
        )
        self.assertEqual(self.codes(), [])
        self.ok("bim_add_wall", level=ground, points=[[200, 4000], [5000, 4000]], thickness=100)
        self.assertEqual(self.codes(), ["STAIRS_BLOCKED"])

    def test_stairs_with_landing_and_without_railing(self):
        (level,) = self.levels(3000)
        self.refused("pass height", "bim_add_stairs", start=[0, 0])
        count = len(self.document.Objects)
        made = self.ok(
            "bim_add_stairs", start=[0, 0], height=3000, steps=18, landing=True, railing=False
        )
        self.assertEqual(len(self.document.Objects), count + 1)
        self.assertAlmostEqual(made["bound_box"]["XMax"], 16 * 280 + 1000, 3)
        # As with a height that is not in mm. Thousands of steps would block the program.
        self.refused("at most 100", "bim_add_stairs", start=[0, 0], height=3000000)
        high = self.ok("bim_add_stairs", start=[0, 9000], height=17500)
        self.assertEqual(high["steps"], 100)
        steep = self.ok("bim_add_stairs", start=[0, 5000], height=3000, steps=12, tread=200)
        self.assertIn("steep", steep["warnings_for_use"][0])

    # -- rooms ---------------------------------------------------------------

    def test_rooms(self):
        (level,) = self.levels(3000)
        wall = self.outer(level)
        self.ok("bim_add_wall", points=[[6000, 200], [6000, 7800]], thickness=120)
        door = {"type": "door", "width": 900, "height": 2100}
        self.ok("bim_add_opening", wall=wall, at=[2000, 0], **door)
        self.ok("bim_add_opening", wall="Wall001", at=[6000, 2000], **door)
        left = self.ok("bim_add_space", at=[1000, 1000], label="Living")
        right = self.ok("bim_add_space", at=[9000, 1000])
        self.assertAlmostEqual(left["area"], 5.74 * 7.6, 4)
        self.assertAlmostEqual(right["area"], 3.74 * 7.6, 4)
        self.assertAlmostEqual(left["perimeter"], 2 * (5740 + 7600), 3)
        self.refused("ROOM_EXISTS", "bim_add_space", at=[3000, 3000])
        self.refused("INSIDE_WALL", "bim_add_space", at=[6000, 5000])
        self.refused("ROOM_OPEN", "bim_add_space", at=[20000, 0])
        self.assertEqual(self.codes(), [])
        info = self.ok("bim_get_info")
        self.assertAlmostEqual(info["totals"]["Space"]["area"], 9.48 * 7.6, 4)
        self.assertEqual(info["totals"]["Door"]["count"], 2)
        # A wall that is moved by hand leaves both rooms wrong, and its door behind.
        self.document.Wall001.Placement.Base.x = 500
        self.document.recompute()
        self.assertEqual(self.codes(), ["BEYOND_WALL", "SPACE_OUTDATED", "SPACE_OUTDATED"])

    def test_a_gap_leaves_the_room_open(self):
        self.levels(3000)
        gap = [[0, 0], [5000, 0], [5000, 4000], [0, 4000], [0, 300]]
        self.ok("bim_add_wall", points=gap, thickness=100, side="center")
        self.refused("ROOM_OPEN", "bim_add_space", at=[2000, 2000])

    # -- plans and files -----------------------------------------------------

    def house(self):
        (level,) = self.levels(3000)
        self.ok("bim_add_slab", points=FIELD, thickness=200)
        wall = self.outer(level)
        door = {"type": "door", "width": 1000, "height": 2100}
        self.ok("bim_add_opening", wall=wall, at=[2000, 0], **door)
        window = {"type": "window_double", "width": 1500, "height": 1400}
        self.ok("bim_add_opening", wall=wall, at=[6000, 0], **window)
        self.ok("bim_add_roof", points=FIELD, type="gable", walls=[wall])
        self.ok("bim_add_space", at=[5000, 4000], label="Hall")
        return wall

    def test_plan(self):
        wall = self.house()
        made = self.ok("bim_make_plan")
        cut, seen = self.shape(made["cut"]), self.shape(made["seen"])
        self.assertAlmostEqual(cut.BoundBox.XLength, 10000, 3)
        self.assertAlmostEqual(cut.BoundBox.ZLength, 0, 6)
        self.assertGreater(len(seen.Edges), 10)
        # The wall at 1.2 m has gaps for the door and the window.
        walls = [face for face in cut.Faces if face.Area > 1e5]
        area = sum(face.Area for face in walls)
        self.assertAlmostEqual(area / 1e6, 80 - 9.6 * 7.6 - 2.5 * 0.2, 6)
        # It follows the model.
        self.document.getObject(wall).Width = 300
        self.document.recompute()
        self.assertGreater(sum(f.Area for f in self.shape(made["cut"]).Faces), area + 1e6)
        self.refused("above the level", "bim_make_plan", cut_height=3000)

    def test_ifc_both_ways(self):
        self.house()
        with tempfile.TemporaryDirectory() as directory:
            settings = config.Settings(allowed_workspace=str(Path(directory).resolve()))
            with mock.patch.object(config, "load_settings", lambda *_: settings):
                made = self.ok("export_model", objects=["Site"], path="house.ifc")
                for name, count in (
                    ("IfcWall", 1),
                    ("IfcDoor", 1),
                    ("IfcWindow", 1),
                    ("IfcSlab", 1),
                    ("IfcRoof", 1),
                    ("IfcSpace", 1),
                    ("IfcBuildingStorey", 1),
                ):
                    self.assertEqual(made["ifc_elements"].get(name), count, name)
                other = FreeCAD.newDocument("McpBimBack")
                other.UndoMode = 1
                FreeCAD.setActiveDocument(self.document.Name)
                self.ok("import_model", path="house.ifc", document=other.Name)
                self.assertEqual(FreeCAD.ActiveDocument, self.document)
        for kind in ("Wall", "Slab", "Space"):
            (here,), (there,) = (
                [obj for obj in document.Objects if getattr(obj, "IfcType", "") == kind]
                for document in (self.document, other)
            )
            self.assertAlmostEqual(there.Shape.Volume / here.Shape.Volume, 1, 6)
        other.undo()
        self.assertEqual(len(other.Objects), 0)
