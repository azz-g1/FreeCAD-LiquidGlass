# SPDX-License-Identifier: LGPL-2.1-or-later

"""Tests of the milling tools and of their cutting simulation."""

import json
import math
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import FreeCAD
import Part

from mcpserver import cam_simulation, config, protocol, tools_cam, tools_inspect
from mcpserver.cam_simulation import Cutter, Grid, Simulation

V = FreeCAD.Vector


class TestMcpCamSimulation(unittest.TestCase):
    """The simulation on its own, against volumes that can be worked out by hand."""

    def simulation(self, part=None, size=(40, 30, 10), cell=0.1, tolerance=0.1):
        grid = Grid(0, 0, size[0], size[1], cell)
        stock = grid.heights(*self.box(0, 0, size[0], size[1], size[2]))
        heights = grid.heights(*(part or ([], [])))
        return Simulation(grid, stock, heights, (0.0, 0.0), tolerance, 60)

    @staticmethod
    def box(x0, y0, x1, y1, top):
        return [(x0, y0, top), (x1, y0, top), (x1, y1, top), (x0, y1, top)], [(0, 1, 2), (0, 2, 3)]

    @staticmethod
    def path(*points):
        """Commands from [rapid, x, y, z]."""
        return [
            (f"G{0 if rapid else 1}", dict(zip("XYZ", point)), False) for rapid, *point in points
        ]

    def test_volumes(self):
        radius = 3
        slot = self.path((1, 10, 15, 20), (0, 10, 15, 6), (0, 30, 15, 6))
        flat = self.simulation().run(slot, Cutter("flat", 3))
        wanted = (20 * 2 * radius + math.pi * radius**2) * 4
        self.assertAlmostEqual(flat["removed_volume"], wanted, delta=wanted * 0.02)
        self.assertAlmostEqual(flat["deepest_cut"], 4)
        self.assertAlmostEqual(flat["cutting_length"], 34)
        self.assertAlmostEqual(flat["lowest_z"], 6)
        self.assertEqual(flat["findings"], [])
        # A drill of 90 deg leaves a cone.
        hole = self.path((1, 20, 15, 20), (0, 20, 15, 2))
        drill = self.simulation(cell=0.05).run(hole, Cutter("cone", 3, slope=1.0))
        wanted = math.pi * 9 * (8 - 3) + math.pi * 9 * 3 / 3
        self.assertAlmostEqual(drill["removed_volume"], wanted, delta=wanted * 0.02)

    def test_slopes_are_cut_exactly(self):
        # Cutting down a slope is the same as many small steps.
        for cutter in (
            Cutter("flat", 3),
            Cutter("ball", 3),
            Cutter("bull", 3, corner=1),
            Cutter("cone", 3, tip=0.5, slope=1.0),
        ):
            for direction in (1, -1):
                ends = [(10, 10, 9), (30, 20, 3)][::direction]
                move = self.simulation(cell=0.2)
                move.run(self.path((1, *ends[0][:2], 20), (0, *ends[0]), (0, *ends[1])), cutter)
                steps = self.simulation(cell=0.2)
                points = [
                    [a + (b - a) * part / 2000 for a, b in zip(*ends)] for part in range(2001)
                ]
                for point in points:
                    steps._sweep(point, point, cutter, steps.height, steps.height)
                difference = abs(move.height - steps.height).max()
                self.assertLess(difference, 0.03, (cutter.kind, direction))
                # Cut in short pieces it is the same too.
                short = self.simulation(cell=0.2)
                places = [(False, *point) for point in points[::8]]
                short.run(self.path((1, *ends[0][:2], 20), *places), cutter)
                difference = abs(short.height - steps.height).max()
                self.assertLess(difference, 0.03, (cutter.kind, direction))

    def test_arcs(self):
        points = cam_simulation._arc_points((5, 0, 0), (0, 5, -2), (0, 0), False)
        for x, y, z in points:
            angle = math.atan2(y, x)
            self.assertAlmostEqual(math.hypot(x, y), 5)
            self.assertAlmostEqual(z, -2 * angle / (math.pi / 2))
        # The other way around is three quarters, and back to the start is a whole circle.
        length = lambda way: sum(map(math.dist, way, way[1:]))
        other = cam_simulation._arc_points((5, 0, 0), (0, 5, 0), (0, 0), True)
        self.assertAlmostEqual(length([(5, 0, 0), *other]), 7.5 * math.pi, delta=0.05)
        circle = cam_simulation._arc_points((5, 0, 0), (5, 0, 0), (0, 0), True)
        self.assertAlmostEqual(length([(5, 0, 0), *circle]), 10 * math.pi, delta=0.05)

    def test_findings(self):
        part = self.box(10, 0, 40, 30, 8)
        cutter = Cutter("flat", 3, cutting_height=3, shank_radius=5)
        # Exactly along the wall is no cut into the part, a little further is.
        for x, wanted in ((7, []), (7.3, ["cut_into_part"])):
            simulation = self.simulation(part)
            path = self.path((1, x, -5, 20), (1, x, -5, 7.5), (0, x, 35, 7.5))
            found = simulation.run(path, cutter)["findings"]
            self.assertEqual([entry["type"] for entry in found], wanted)
        self.assertAlmostEqual(found[0]["depth"], 0.5)
        # A slot of 6 x 5 mm is fine for a cutter of 6 mm, one of 6 x 8 mm is not.
        for z, wanted in ((5, []), (2, ["too_much_at_once"])):
            path = self.path((1, -5, 15, 20), (1, -5, 15, z), (0, 45, 15, z))
            found = self.simulation().run(path, Cutter("flat", 3))["findings"]
            self.assertEqual([entry["type"] for entry in found], wanted)
        self.assertAlmostEqual(found[0]["section"], 6 * 8 * 40 / 50, delta=1)
        # Down into the block in one go, and with a rapid.
        path = self.path((1, 5, 15, 20), (1, 5, 15, 9), (0, 5, 15, 5))
        found = {f["type"]: f for f in self.simulation(part).run(path, cutter)["findings"]}
        self.assertEqual(
            set(found),
            {"rapid_through_material", "deeper_than_cutting_edge", "shank_hits_material"},
        )
        self.assertAlmostEqual(found["rapid_through_material"]["depth"], 1)
        self.assertEqual(found["rapid_through_material"]["command"], 1)
        self.assertAlmostEqual(found["shank_hits_material"]["depth"], 2)
        self.assertAlmostEqual(found["deeper_than_cutting_edge"]["depth"], 4)

    def test_what_is_left(self):
        # A part with a square opening: four boxes around it.
        points, facets = [], []
        for box in ((5, 5, 35, 10), (5, 20, 35, 25), (5, 10, 15, 20), (25, 10, 35, 20)):
            corners, triangles = self.box(*box, 10)
            facets += [tuple(i + len(points) for i in triangle) for triangle in triangles]
            points += corners
        simulation = self.simulation((points, facets))
        cutter = Cutter("flat", 1)
        left = simulation.remaining()
        self.assertIsNone(left["on_part"])
        self.assertAlmostEqual(left["uncut_openings"]["area"], 100, delta=5)
        self.assertTrue(left["stock_around_part"])
        self.assertFalse(left["part_cut_free"])
        around = [(4, 4), (36, 4), (36, 26), (4, 26), (4, 4)]
        simulation.run(self.path((1, 4, 4, 20), *[(0, x, y, 0) for x, y in around]), cutter)
        self.assertTrue(simulation.remaining()["part_cut_free"])

    def test_refuses_what_it_does_not_know(self):
        for commands, code in (
            ([("G1", {"X": 1, "A": 5}, False)], "NOT_THREE_AXIS"),
            ([("G91", {}, False)], "UNSUPPORTED_COMMAND"),
            ([("G1", {"X": 1, "Y": 1}, False)], "NO_POSITION"),
            ([("G38.2", {"Z": 1}, False)], "UNSUPPORTED_COMMAND"),
        ):
            with self.assertRaises(cam_simulation.SimulationError) as raised:
                self.simulation().run(commands, Cutter("flat", 3))
            self.assertEqual(raised.exception.code, code)


class TestMcpCam(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.workspace = Path(directory.name).resolve()
        settings = config.Settings(allowed_workspace=str(self.workspace))
        patch = mock.patch.object(config, "load_settings", lambda *args: settings)
        patch.start()
        self.addCleanup(patch.stop)
        self.initial_documents = set(FreeCAD.listDocuments())
        self.addCleanup(self.close_documents)
        registries = (
            protocol.ToolRegistry(),
            protocol.ResourceRegistry(),
            protocol.PromptRegistry(),
        )
        for provider in (tools_inspect, tools_cam):
            provider.register(*registries)
        self.engine = protocol.McpProtocolEngine(*registries)
        self.document = FreeCAD.newDocument("McpCam")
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
        before = [obj.Name for obj in self.document.Objects]
        response = self.call(name, **arguments)
        self.assertIn(code, json.dumps(response), response)
        self.assertEqual([obj.Name for obj in self.document.Objects], before)
        return json.dumps(response)

    def plate(self):
        """80 x 50 x 20 with a pocket of 10 mm, two holes through and a blind one."""
        shape = Part.makeBox(80, 50, 20)
        pocket = Part.makeBox(40, 25, 10, V(10, 12, 10))
        upright = [edge for edge in pocket.Edges if abs(edge.tangentAt(0).z) > 0.9]
        shape = shape.cut(pocket.makeFillet(4, upright))
        for x, y, bottom in ((65, 10, -5), (65, 40, -5), (65, 25, 12)):
            shape = shape.cut(Part.makeCylinder(3, 30, V(x, y, bottom)))
        plate = self.document.addObject("Part::Feature", "Plate")
        plate.Shape = shape
        self.document.recompute()
        self.token = self.ok("inspect_geometry", object="Plate")["state_token"]
        return plate

    def faces(self, test):
        return [
            f"Face{number}"
            for number, face in enumerate(self.document.Plate.Shape.Faces, 1)
            if test(face)
        ]

    def holes(self, bottom=0):
        return self.faces(
            lambda face: isinstance(face.Surface, Part.Cylinder)
            and abs(face.Surface.Radius - 3) < 1e-6
            and abs(face.BoundBox.ZMin - bottom) < 1e-6
        )

    def pocket(self):
        return self.faces(
            lambda face: isinstance(face.Surface, Part.Plane)
            and abs(face.BoundBox.ZMax - 10) < 1e-6
        )

    def tool(self, kind="endmill", diameter=6, **arguments):
        speeds = {"spindle_speed": 12000, "feed": 900, "plunge_feed": 300}
        return self.ok(
            "cam_add_tool", type=kind, diameter=diameter, **{**speeds, **arguments}
        )["tool"]

    def add(self, kind, tool, **arguments):
        if "subelements" in arguments:
            arguments["state_token"] = self.token
        return self.ok("cam_add_operation", type=kind, tool=tool, **arguments)

    def job(self, **arguments):
        self.plate()
        return self.ok("cam_create_job", objects=["Plate"], **arguments)

    def whole_job(self, **arguments):
        self.job(**arguments)
        mill, drill = self.tool(), self.tool("drill")
        self.add("facing", mill, step_down=1)
        self.add("pocket", mill, subelements=self.pocket(), step_down=2.5, step_over=45)
        self.add("drilling", drill, subelements=self.holes(), peck_depth=5)
        self.add("drilling", drill, subelements=self.holes(12))
        self.add("profile", mill, step_down=3)

    # -- the job -------------------------------------------------------------

    def test_job(self):
        result = self.job(margin_sides=2, margin_top=1.5, margin_bottom=0)
        self.assertEqual(result["stock_box"], {"min": [-2, -2, 0], "max": [82, 52, 21.5]})
        self.assertEqual(result["part_box"], {"min": [0, 0, 0], "max": [80, 50, 20]})
        self.assertEqual(result["zero_point"], [-2, -2, 21.5])
        info = self.ok("cam_get_info")
        self.assertEqual(info["job"], result["job"])
        self.assertEqual((info["tools"], info["operations"]), ([], []))
        self.assertEqual(info["problems"], ["the job has no active operation"])
        # The default tool without speeds is gone, with everything it was made of.
        self.assertFalse(self.document.findObjects("PartDesign::Body"))
        self.assertTrue(all(obj.isValid() for obj in self.document.Objects))
        self.document.undo()
        self.assertEqual([obj.Name for obj in self.document.Objects], ["Plate"])

    def test_origins_sides_and_blocks(self):
        self.plate()
        for origin, point in (
            ("stock_top_center", [40, 25, 21]),
            ("part_top_corner", [0, 0, 20]),
            ("part_top_center", [40, 25, 20]),
            ("part_bottom_corner", [0, 0, 0]),
        ):
            result = self.ok("cam_create_job", objects=["Plate"], origin=origin)
            self.assertEqual(result["zero_point"], point)
        block = self.ok(
            "cam_create_job", objects=["Plate"], stock_size=[100, 60, 30], margin_top=2
        )
        self.assertEqual(block["stock_box"], {"min": [-10, -5, -8], "max": [90, 55, 22]})
        self.refused(
            "STOCK_TOO_SMALL", "cam_create_job", objects=["Plate"], stock_size=[100, 40, 30]
        )
        sizes = {"-Z": (80, 50, 20), "+X": (20, 50, 80), "-Y": (80, 20, 50)}
        for up, size in sizes.items():
            box = self.ok("cam_create_job", objects=["Plate"], up=up)["part_box"]
            for low, high, length in zip(box["min"], box["max"], size):
                self.assertAlmostEqual(high - low, length, 4)
            clone = self.document.Objects[-1].Document.getObject("Plate")
            self.assertTrue(clone.Placement.isIdentity())
        self.refused("JOB_REQUIRED", "cam_get_info")
        self.refused("WRONG_TYPE", "cam_get_info", job="Plate")

    def test_up_points_that_side_to_the_spindle(self):
        for up in tools_cam._UP:
            cube = self.document.addObject("Part::Feature", "Cube")
            cube.Shape = Part.makeBox(30, 30, 30)
            self.document.recompute()
            name = self.ok("cam_create_job", objects=[cube.Name], up=up)["job"]
            job = self.document.getObject(name)
            clone = job.Model.Group[0]
            wanted = V(*(("XYZ".index(up[1]) == i) * (1 if up[0] == "+" else -1) for i in range(3)))
            number = next(
                n for n, f in enumerate(cube.Shape.Faces) if f.normalAt(0, 0).isEqual(wanted, 1e-6)
            )
            normal = clone.Shape.Faces[number].normalAt(0, 0)
            self.assertTrue(normal.isEqual(V(0, 0, 1), 1e-6), (up, normal))

    # -- tools ---------------------------------------------------------------

    def test_tools(self):
        self.job()
        speeds = {"spindle_speed": 10000, "feed": 800, "plunge_feed": 200}
        for number, (kind, sizes) in enumerate(
            (
                ("endmill", {"flutes": 3, "cutting_length": 15}),
                ("ballend", {}),
                ("bullnose", {"corner_radius": 1}),
                ("drill", {"tip_angle": 135}),
                ("chamfer", {"tip_angle": 90}),
            ),
            1,
        ):
            result = self.ok("cam_add_tool", type=kind, diameter=8, **sizes, **speeds)
            self.assertEqual(result["number"], number)
            self.assertAlmostEqual(result["diameter"], 8)
            self.assertAlmostEqual(result["surface_speed"], 251.3)
            tool = self.document.getObject(result["tool"]).Tool
            self.assertTrue(tool.Shape.isValid())
            points = tool.Shape.tessellate(0.01)[0]
            self.assertAlmostEqual(max(math.hypot(p.x, p.y) for p in points), 4, 2)
        self.assertAlmostEqual(tool.CuttingEdgeAngle.Value, 90)
        first = self.ok("cam_get_info")["tools"][0]
        self.assertAlmostEqual(first["chip_load"], 800 / 10000 / 3, 4)
        self.assertEqual((first["feed"], first["plunge_feed"]), (800, 200))
        self.assertEqual(first["CuttingEdgeHeight"], 15)
        self.refused("NUMBER_TAKEN", "cam_add_tool", type="drill", diameter=3, number=2, **speeds)
        self.refused(
            "INVALID_ARGUMENT", "cam_add_tool", type="drill", diameter=3, corner_radius=1, **speeds
        )
        self.refused(
            "INVALID_ARGUMENT", "cam_add_tool", type="endmill", diameter=3, length=5, **speeds
        )
        self.refused("spindle_speed is required", "cam_add_tool", type="drill", diameter=3)

    # -- operations ----------------------------------------------------------

    def test_a_whole_job(self):
        self.whole_job()
        info = self.ok("cam_get_info")
        self.assertEqual(info["problems"], [])
        kinds = [entry["type"] for entry in info["operations"]]
        self.assertEqual(kinds, ["MillFacing", "Pocket", "Drilling", "Drilling", "Profile"])
        depths = [entry["final_z"] for entry in info["operations"]]
        self.assertEqual(depths, [-1, -11, -21, -9, -22])
        self.assertEqual(info["operations"][1]["step_down"], 2.5)
        pecks = self.document.getObject(info["operations"][2]["operation"])
        self.assertTrue(pecks.PeckEnabled)
        self.assertAlmostEqual(pecks.PeckDepth.Value, 5)
        # The tip of the drill leaves the holes through the part, not the blind one.
        self.assertEqual(pecks.ExtraOffset, "Tool Tip")
        blind = self.document.getObject(info["operations"][3]["operation"])
        self.assertEqual(blind.ExtraOffset, "None")

        count = len(self.document.Objects)
        report = self.ok("cam_simulate")
        self.assertEqual(len(self.document.Objects), count)
        self.assertEqual(report["findings"], [])
        self.assertTrue(report["safe"])
        self.assertIsNone(report["remaining"]["uncut_openings"])
        self.assertTrue(report["remaining"]["part_cut_free"])
        volumes = [entry["removed_volume"] for entry in report["operations"]]
        self.assertAlmostEqual(volumes[0], 82 * 52 * 1, delta=30)
        pocket = (40 * 25 - (4 - math.pi) * 16) * 10
        self.assertAlmostEqual(volumes[1], pocket, delta=pocket * 0.02)
        self.assertEqual(report["operations"][1]["deepest_cut"], 2.5)

        shown = self.ok("cam_simulate", show_result=True)["object"]
        mesh = self.document.getObject(shown).Mesh
        self.assertGreater(mesh.CountFacets, 1000)
        self.assertAlmostEqual(mesh.BoundBox.ZMax, 20)
        # Asking again changes the same object.
        first = info["operations"][0]["operation"]
        again = self.ok("cam_simulate", show_result=True, until=first)["object"]
        self.assertEqual(again, shown)
        self.assertEqual(len(self.document.Objects), count + 1)

    def test_all_operations(self):
        plate = self.plate()
        self.ok("cam_create_job", objects=["Plate"])
        mill, ball = self.tool(), self.tool("ballend")
        chamfer, small = self.tool("chamfer", 6), self.tool(diameter=4)
        top = [
            f"Edge{number}"
            for number, edge in enumerate(plate.Shape.Edges, 1)
            if edge.BoundBox.ZMin > 19.9
            and any(
                abs(value - end) < 1e-6 and size < 1e-6
                for value, end, size in (
                    (edge.BoundBox.XMin, 0, edge.BoundBox.XLength),
                    (edge.BoundBox.XMin, 80, edge.BoundBox.XLength),
                    (edge.BoundBox.YMin, 0, edge.BoundBox.YLength),
                    (edge.BoundBox.YMin, 50, edge.BoundBox.YLength),
                )
            )
        ]
        self.assertEqual(len(top), 4)
        self.add("facing", mill, step_down=1, step_over=50)
        self.add(
            "adaptive", mill, subelements=self.pocket(), step_down=5, step_over=20,
            stock_to_leave=0.3,
        )
        self.add("profile", mill, subelements=self.pocket(), step_down=10, side="inside")
        self.add("helix", small, subelements=self.holes(), step_down=1, final_z=-22)
        self.add("deburr", chamfer, subelements=top, width=0.5)
        self.add("engrave", chamfer, subelements=top, final_z=-1.2, step_down=1)
        self.add("surface", ball, step_over=30)
        report = self.ok("cam_simulate")
        self.assertEqual(report["findings"], [])
        rows = {entry["operation"]: entry for entry in report["operations"]}
        # Breaking an edge does cut into a part that has no chamfer there.
        self.assertGreater(rows["Deburr"]["cut_into_part_on_purpose"], 0.3)
        self.assertNotIn("cut_into_part_on_purpose", rows["Adaptive"])

    def test_engraving_deeper_than_wanted_is_found(self):
        self.job()
        mark = self.document.addObject("Part::Feature", "Mark")
        mark.Shape = Part.makeLine(V(5, 5, 20), V(60, 5, 20))
        self.document.recompute()
        cutter = self.tool("chamfer", 4)
        name = self.add("engrave", cutter, shapes=["Mark"], final_z=-1.5, step_down=1)["operation"]
        report = self.ok("cam_simulate")
        self.assertEqual(report["findings"], [])
        self.assertAlmostEqual(
            report["operations"][0]["cut_into_part_on_purpose"], 0.5, delta=0.1
        )
        # The tip is not to go down in the middle of nowhere either.
        self.assertEqual(self.document.getObject(name).BaseShapes, [mark])
        self.refused(
            "INVALID_ARGUMENT", "cam_add_operation", type="engrave", tool=cutter, final_z=-2,
            step_down=1,
        )

    def test_curved_faces(self):
        """Half of a bore, open at the top and at both ends, as in a bearing cap."""
        cap = self.document.addObject("Part::Feature", "Cap")
        bore = Part.makeCylinder(24, 40, V(-5, 50, 40), V(1, 0, 0))
        cap.Shape = Part.makeBox(25, 100, 40).cut(bore)
        self.document.recompute()
        self.token = self.ok("inspect_geometry", object="Cap")["state_token"]
        bore = [
            f"Face{number}"
            for number, face in enumerate(cap.Shape.Faces, 1)
            if isinstance(face.Surface, Part.Cylinder)
        ]
        self.ok("cam_create_job", objects=["Cap"])
        mill, ball = self.tool(diameter=10, cutting_length=40), self.tool("ballend", 10)
        # A pocket down to the lowest point would cut the part in two.
        for kind in ("pocket", "adaptive"):
            self.refused(
                "NOT_FLAT",
                "cam_add_operation",
                type=kind,
                tool=mill,
                step_down=5,
                subelements=bore,
                state_token=self.token,
            )
        self.add("facing", mill, step_down=1)
        # Finishing with wide steps before roughing is too much for the ball.
        self.add("surface", ball, step_over=80, subelements=bore)
        found = self.ok("cam_simulate")["findings"]
        self.assertEqual({entry["type"] for entry in found}, {"too_much_at_once"})
        self.document.undo()
        surface = self.add(
            "surface", ball, step_over=10, subelements=bore, allow_clear_redo=True
        )["operation"]
        self.add(
            "roughing",
            mill,
            step_down=4,
            step_over=40,
            stock_to_leave=0.4,
            subelements=bore,
            before=surface,
        )
        report = self.ok("cam_simulate")
        self.assertEqual(report["findings"], [])
        kinds = [entry["operation"] for entry in report["operations"]]
        self.assertEqual(kinds, ["Facing", "Roughing", "Surface"])
        left = report["remaining"]["on_part"]
        # Only the ridges between the passes on the steep sides.
        self.assertLess(left["area"], 0.1 * 25 * 48)
        # The bore is as deep as it should be, also at its ends.
        until = self.ok("cam_simulate", show_result=True)["object"]
        mesh = self.document.getObject(until).Mesh
        for x in (0.5, 12.5, 24.5):
            (point,) = mesh.nearestFacetOnRay((x, 50, 60), (0, 0, -1)).values()
            self.assertAlmostEqual(point[2], 16, delta=0.1)

    def test_tabs_hold_the_part(self):
        self.job()
        mill = self.tool()
        result = self.add(
            "profile", mill, step_down=3, tabs={"count": 4, "width": 5, "height": 3}
        )
        self.assertGreaterEqual(result["tabs"]["count"], 4)
        info = self.ok("cam_get_info")
        names = [entry["operation"] for entry in info["operations"]]
        self.assertEqual(names, [result["operation"]])
        report = self.ok("cam_simulate")
        self.assertEqual(report["findings"], [])
        self.assertFalse(report["remaining"]["part_cut_free"])

    def test_order_and_climb(self):
        self.job()
        mill = self.tool()
        self.add("profile", mill, step_down=5)
        inside = self.add("profile", mill, step_down=5, side="inside", subelements=self.pocket())
        first = self.add("facing", mill, step_down=1, before="Profile")
        names = [entry["operation"] for entry in self.ok("cam_get_info")["operations"]]
        self.assertEqual(names, [first["operation"], "Profile", inside["operation"]])
        # Climb milling: around the part clockwise, inside of a pocket the other way.
        for name, turn in (("Profile", "G2"), (inside["operation"], "G3")):
            commands = [c.Name for c in self.document.getObject(name).Path.Commands]
            self.assertIn(turn, commands)
            self.assertNotIn({"G2": "G3", "G3": "G2"}[turn], commands)

    def test_wrong_operations_are_refused(self):
        self.job()
        mill, drill = self.tool(), self.tool("drill")
        big = self.tool(diameter=30)
        token = {"state_token": self.token}

        def refused(code, kind, tool, **arguments):
            self.refused(code, "cam_add_operation", type=kind, tool=tool, **arguments)

        refused("WRONG_TOOL", "pocket", drill, subelements=self.pocket(), step_down=2, **token)
        refused("WRONG_TOOL", "drilling", mill, subelements=self.holes(), **token)
        refused("INVALID_ARGUMENT", "pocket", mill, subelements=self.pocket(), **token)
        refused("INVALID_ARGUMENT", "facing", mill, step_down=1, peck_depth=2)
        refused("STATE_TOKEN_REQUIRED", "pocket", mill, subelements=self.pocket(), step_down=2)
        refused(
            "STALE_REFERENCE", "pocket", mill, subelements=self.pocket(), step_down=2,
            state_token="0" * 64,
        )
        refused("EMPTY_PATH", "pocket", big, subelements=self.pocket(), step_down=2, **token)
        both = self.holes() + self.holes(12)
        refused("DIFFERENT_DEPTHS", "drilling", drill, subelements=both, **token)
        refused("NOT_A_HOLE", "drilling", drill, subelements=self.pocket(), **token)
        refused("NOT_IN_JOB", "facing", "Plate", step_down=1)
        large = self.tool("drill", 7)
        refused("TOOL_TOO_LARGE", "drilling", large, subelements=self.holes(), **token)

    # -- what goes wrong -----------------------------------------------------

    def test_a_cut_into_the_part_stops_the_export(self):
        self.job()
        mill = self.tool(cutting_length=4, length=40)
        self.add("facing", mill, step_down=8, final_z=-4)
        report = self.ok("cam_simulate")
        found = {entry["type"]: entry for entry in report["findings"]}
        self.assertAlmostEqual(found["cut_into_part"]["depth"], 3)
        self.assertFalse(report["safe"])
        arguments = {"path": "bad.nc", "controller": "linuxcnc"}
        self.refused("SIMULATION_FOUND_ERRORS", "cam_export_gcode", **arguments)
        self.assertEqual(list(self.workspace.iterdir()), [])
        self.ok("cam_export_gcode", accept_findings=True, **arguments)
        self.assertTrue((self.workspace / "bad.nc").is_file())

    def test_a_job_without_speeds_is_not_exported(self):
        self.job()
        mill = self.tool()
        self.add("facing", mill, step_down=1)
        self.document.getObject(mill).HorizFeed = 0
        self.document.recompute()
        self.assertIn("HorizFeed", " ".join(self.ok("cam_get_info")["problems"]))
        for tool, arguments in (
            ("cam_simulate", {}),
            ("cam_export_gcode", {"path": "a.nc", "controller": "fanuc"}),
        ):
            self.refused("JOB_NOT_READY", tool, **arguments)

    # -- programs ------------------------------------------------------------

    def test_programs(self):
        self.whole_job()
        states = [obj.State for obj in self.document.Objects], self.document.UndoCount
        for controller in ("linuxcnc", "mach3_mach4", "fanuc", "haas"):
            result = self.ok("cam_export_gcode", path=f"{controller}.nc", controller=controller)
            (entry,) = result["files"]
            text = Path(entry["path"]).read_text()
            self.assertEqual(entry["tools"], [1, 2])
            self.assertEqual(len(re.findall(r"M0?6", text)), 3)
            self.assertIn("S12000", text)
            self.assertNotIn(str(self.workspace), text)
            # Measured from the corner of the stock on its top.
            self.assertAlmostEqual(entry["program_range"]["z"][0], -22.803, 2)
        after = [obj.State for obj in self.document.Objects], self.document.UndoCount
        self.assertEqual(after, states)
        self.refused("FILE_EXISTS", "cam_export_gcode", path="haas.nc", controller="haas")
        self.ok("cam_export_gcode", path="haas.nc", controller="haas", overwrite=True)
        self.refused("UNSUPPORTED_FORMAT", "cam_export_gcode", path="a.py", controller="haas")
        self.refused("PATH_OUTSIDE", "cam_export_gcode", path="/tmp/a.nc", controller="haas")

    def test_grbl_gets_only_what_it_knows(self):
        self.whole_job()
        result = self.ok("cam_export_gcode", path="plate.nc", controller="grbl")
        names = [Path(entry["path"]).name for entry in result["files"]]
        self.assertEqual(names, ["plate_1_T1.nc", "plate_2_T2.nc", "plate_3_T1.nc"])
        self.assertIn("between_files", result)
        known = {"G0", "G1", "G2", "G3", "G17", "G21", "G54", "G90", "M2", "M3", "M5", "G4"}
        for entry in result["files"]:
            text = re.sub(r"\([^)]*\)", "", Path(entry["path"]).read_text())
            self.assertLessEqual(set(re.findall(r"[GM]\d+(?:\.\d+)?", text)), known)
            self.assertTrue(text.rstrip().endswith("M2"))

    def test_a_program_is_read_again(self):
        good = "G21 G90\nM3 S100\nG0 X0 Y0 Z5\nG1 Z-1 F100\nG53 G0 Z0\nM5\nM30\n"
        ends, missing = tools_cam._read_program(good)
        self.assertEqual((ends, missing), ([(0, 0), (0, 0), (-1, 5)], []))
        for change, words in (
            (("G90", ""), "absolute"),
            (("G21", ""), "mm"),
            (("G21", "G20"), "mm"),
            (("M3", ""), "spindle is not on"),
            (("M5", ""), "not stopped"),
            (("M30", ""), "no end"),
            (("F100", "F0.000"), "feed of 0"),
        ):
            _, missing = tools_cam._read_program(good.replace(*change))
            self.assertIn(words, " ".join(missing), change)
