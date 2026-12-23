# SPDX-License-Identifier: LGPL-2.1-or-later

"""Tests of the robot tools, and of what they need of the Robot workbench."""

import csv
import json
import math
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import FreeCAD
import numpy
import Part
import Robot

from mcpserver import protocol, robot_motion, tools_robot

SIZE = {
    "base_height": 500,
    "shoulder_offset": 150,
    "upper_arm": 700,
    "elbow_offset": 40,
    "forearm": 750,
    "wrist": 100,
}
HOME = [0, -90, 90, 0, 90, 0]


def vector(*values):
    return FreeCAD.Vector(*values)


def placement(x, y, z, *rotation):
    return FreeCAD.Placement(vector(x, y, z), FreeCAD.Rotation(*rotation))


def waypoint(x, y, z, kind="LIN", **more):
    return Robot.Waypoint(placement(x, y, z), type=kind, name="Pt", **more)


class _RobotTestCase(unittest.TestCase):
    def setUp(self):
        self.initial_documents = set(FreeCAD.listDocuments())
        self.addCleanup(self.close_documents)
        registries = (
            protocol.ToolRegistry(),
            protocol.ResourceRegistry(),
            protocol.PromptRegistry(),
        )
        tools_robot.register(*registries)
        self.engine = protocol.McpProtocolEngine(*registries)
        self.document = FreeCAD.newDocument("McpRobot")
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

    def near(self, first, second, delta=0.01):
        self.assertEqual(len(first), len(second))
        for one, other in zip(first, second):
            self.assertAlmostEqual(one, other, delta=delta, msg=f"{first} {second}")

    def part(self, shape, name="Work"):
        obj = self.document.addObject("Part::Feature", name)
        obj.Shape = shape
        self.document.clearUndos()
        return obj

    def robot(self, **more):
        self.document.clearUndos()
        arguments = {"dimensions": SIZE, **more}
        if arguments["dimensions"] is None:
            del arguments["dimensions"]
        return self.ok("robot_create", **arguments)


class TestMcpRobot(_RobotTestCase):
    def test_create(self):
        self.part(Part.makeCylinder(10, 200), "Torch")
        found = self.robot(tool={"shape": "Torch", "point": [0, 0, 200]}, label="Welder")
        # At home the upper arm stands up and the forearm lies level: 150 + 750 in front.
        self.near(found["tool_position"], [900, 0, 500 + 700 + 40 - 100 - 200])
        self.near(found["tool_direction"], [0, 0, -1])
        self.near(found["axes"], HOME)
        robot = self.document.getObject(found["object"])
        self.assertEqual((robot.Label, robot.ToolShape.Name), ("Welder", "Torch"))
        self.assertIn("FREECAD_AXIS6", Path(robot.RobotVrmlFile).read_text())
        info = self.ok("robot_get_info", object=robot.Name)
        self.assertEqual(info["tool_point"], [0, 0, 200])
        self.document.undo()
        self.assertEqual([obj.Name for obj in self.document.Objects], ["Torch"])

        self.refused("either dimensions or reach", "robot_create")
        self.refused("either dimensions or reach", "robot_create", dimensions=SIZE, reach=900)
        limits = [[-10, 10]] * 6
        self.refused("AXIS_LIMIT", "robot_create", reach=900, axis_limits=limits)
        limits[0] = [10, -10]
        self.refused("lowest, highest", "robot_create", reach=900, axis_limits=limits)
        self.assertAlmostEqual(self.robot(dimensions=None, reach=900)["reach_of_wrist"], 900)

    def test_arm_is_that_of_freecad(self):
        robot = self.document.getObject(self.robot()["object"])
        arm = tools_robot._Robot(self.document, robot.Name).arm
        random = numpy.random.default_rng(4)
        for axes in random.uniform(arm.lower, arm.upper, (30, 6)):
            copy = robot.getRobot()
            for number, value in enumerate(axes, 1):
                setattr(copy, f"Axis{number}", float(value))
            wanted = numpy.array(copy.Tcp.toMatrix().A).reshape(4, 4)
            self.assertLess(numpy.abs(arm.flange(axes) - wanted).max(), 1e-2)
            # Every way to stand is right, and the known one is among them.
            ways, allowed = arm.ways(arm.flange(axes))
            for way in ways:
                self.assertLess(numpy.abs(arm.flange(way) - arm.flange(axes)).max(), 1e-3)
            away = numpy.abs((ways[allowed] - axes + 180) % 360 - 180).max(axis=1)
            self.assertLess(away.min(), 0.5)

    def test_move(self):
        name = self.robot(tool={"point": [0, 0, 150]})["object"]
        robot = self.document.getObject(name)
        before = [getattr(robot, axis) for axis in tools_robot._AXES]
        target = {"position": [800, 300, 400], "direction": [0, 1, -1]}
        found = self.ok("robot_move", robot=name, target=target)
        self.near(found["tool_position"], target["position"])
        self.near(found["tool_direction"], [0, math.sqrt(0.5), -math.sqrt(0.5)])
        # The tool point is 150 in front of the flange.
        point = robot.Tcp.multVec(vector(0, 0, 150))
        self.near(tuple(point), target["position"])
        self.document.undo()
        self.near([getattr(robot, axis) for axis in tools_robot._AXES], before, 1e-6)
        self.document.clearUndos()

        text = self.refused(
            "OUT_OF_REACH", "robot_move", robot=name, target={"position": [3000, 0, 400]}
        )
        self.assertIn("too far", text)
        self.refused("AXIS_LIMIT", "robot_move", robot=name, axes=[0, 90, 0, 0, 0, 0])
        self.refused("give one of", "robot_move", robot=name)
        self.refused("give one of", "robot_move", robot=name, home=True, axes=HOME)
        self.ok("robot_move", robot=name, axes=[30, -80, 80, 10, 40, 5])
        self.near(self.ok("robot_move", robot=name, home=True)["axes"], HOME)

    def test_moved_robot(self):
        container = self.document.addObject("App::Part", "Cell")
        container.Placement = placement(0, 1000, 0, vector(0, 0, 1), 90)
        name = self.robot(placement={"position": [0, 0, 300]})["object"]
        container.addObject(self.document.getObject(name))
        target = {"position": [0, 1900, 700]}
        found = self.ok("robot_move", robot=name, target=target)
        self.near(found["tool_position"], target["position"])
        # Seen from its foot the robot reaches straight ahead.
        self.near(tuple(self.document.getObject(name).Tcp.Base), (900, 0, 400))

    def test_path_along_edges(self):
        disc = self.part(Part.makeCylinder(100, 20, vector(800, 0, 300)))
        edge = next(
            f"Edge{number}"
            for number, edge in enumerate(disc.Shape.Edges, 1)
            if edge.isClosed() and edge.CenterOfMass.z > 310
        )
        name = self.robot(tool={"point": [0, 0, 150]})["object"]
        path = {"robot": name, "object": "Work", "edges": [edge], "speed": 40}
        found = self.ok("robot_create_path", **path)
        self.assertEqual((found["possible"], found["findings"]), (True, []), found)
        around = 2 * math.pi * 100
        self.assertAlmostEqual(found["length"], around + 100, delta=1.5)
        self.assertAlmostEqual(found["duration"], around / 40 + 2, delta=0.5)
        points = self.document.getObject(found["object"]).Trajectory.Waypoints
        for point in points[1:-1]:
            self.assertAlmostEqual(math.hypot(point.Pos.Base.x - 800, point.Pos.Base.y), 100)
            self.assertAlmostEqual(point.Pos.Base.z, 320)
        self.near(tuple(points[1].Pos.Base), tuple(points[-2].Pos.Base))
        self.assertAlmostEqual(points[0].Pos.Base.z, 370)

        back = self.ok("robot_create_path", **path, reverse=True, offset=30, retract=0)
        first = self.document.getObject(back["object"]).Trajectory.Waypoints
        self.assertAlmostEqual(first[0].Pos.Base.z, 350)
        self.assertLess(points[2].Pos.Base.y * first[1].Pos.Base.y, 0)

        moved = self.ok("robot_move", robot=name, path=found["object"], time=5)
        x, y, z = moved["tool_position"]
        self.assertAlmostEqual(math.hypot(x - 800, y), 100, delta=0.1)
        self.assertAlmostEqual(z, 320, delta=0.1)
        info = self.ok("robot_get_info", object=found["object"], first=2)
        self.assertEqual((info["waypoints"][0]["number"], info["waypoints"][0]["speed"]), (2, 40))
        self.assertTrue(info["waypoints"][1]["without_stop"])

        self.refused("INVALID_REFERENCE", "robot_create_path", **{**path, "edges": ["Edge99"]})
        self.refused("INVALID_REFERENCE", "robot_create_path", **{**path, "edges": ["Face1"]})
        self.refused("TOO_LARGE", "robot_create_path", **path, spacing=0.1)

    def test_corner_between_faces(self):
        post = Part.makeBox(300, 300, 20, vector(700, -150, 200))
        post = post.fuse(Part.makeBox(100, 100, 80, vector(800, -50, 220))).removeSplitter()
        self.part(post)
        edges, faces = [], []
        for number, edge in enumerate(post.Edges, 1):
            middle = edge.CenterOfMass
            if abs(middle.x - 800) < 1 and abs(middle.z - 220) < 1:
                edges.append(f"Edge{number}")
        for number, face in enumerate(post.Faces, 1):
            middle = face.CenterOfMass
            if abs(middle.x - 800) < 1 or (abs(middle.z - 220) < 1 and face.Area > 1e4 + 1):
                faces.append(f"Face{number}")
        self.assertEqual((len(edges), len(faces)), (1, 2))
        name = self.robot(tool={"point": [0, 0, 150]})["object"]
        path = {"robot": name, "object": "Work", "edges": edges, "speed": 10}
        found = self.ok("robot_create_path", **path, square_to=faces, spacing=25)
        point = self.ok("robot_get_info", object=found["object"], first=3)["waypoints"][0]
        self.near(point["direction"], [math.sqrt(0.5), 0, -math.sqrt(0.5)], 1e-3)
        self.assertEqual(found["waypoints"], 2 + 5)

    def test_handling(self):
        name = self.robot()["object"]
        points = [
            {"position": [700, -300, 400], "wait": 1.5},
            {"position": [800, 0, 700]},
            {"position": [700, 300, 400], "wait": 0.5},
        ]
        found = self.ok("robot_create_path", robot=name, speed=100, points=points, retract=80)
        self.assertEqual((found["possible"], found["chains"]), (True, 3), found)
        names = [
            entry.get("seconds") or entry["position"][2]
            for entry in self.ok("robot_get_info", object=found["object"])["waypoints"]
        ]
        self.assertEqual(names, [480, 400, 1.5, 480, 780, 700, 780, 480, 400, 0.5, 480])
        path = self.document.getObject(found["object"]).Trajectory
        still = [t / 10 for t in range(int(path.Duration * 10)) if path.velocity(t / 10) == 0]
        self.assertGreaterEqual(len(still), 18)

    def test_what_is_not_possible(self):
        slow = [2, 156, 156, 330, 330, 615]
        name = self.robot(axis_speeds=slow)["object"]
        ends = [{"position": [900, -200, 500]}, {"position": [900, 200, 500]}]
        path = {"robot": name, "points": ends, "retract": 0, "travel_speed": 100, "turn": 0}
        found = self.ok("robot_create_path", **path, speed=100)
        self.assertFalse(found["possible"])
        self.assertIn("Axis 1 would need", found["findings"][0])
        # In the middle axis 1 has to turn by 100 / 900 rad in every second.
        self.assertAlmostEqual(
            found["fastest_axis"]["part_of_its_speed"], math.degrees(100 / 900) / 2, delta=0.05
        )
        self.assertTrue(self.ok("robot_create_path", **path, speed=30)["possible"])

        ends[1]["position"] = [2500, 200, 500]
        found = self.ok("robot_create_path", **path, speed=30)
        self.assertEqual(found["stops_at"]["reason"], "too far")
        reached = math.hypot(*found["stops_at"]["position"][:2])
        self.assertLess(abs(reached - 1500), 120)
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "never.csv"
            with mock.patch.object(
                tools_robot.guards, "resolve_workspace_path", return_value=target
            ):
                self.refused(
                    "PATH_NOT_POSSIBLE",
                    "robot_export_program",
                    robot=name,
                    path=found["object"],
                    path_to_file="never.csv",
                )
            self.assertFalse(target.exists())

    def test_turn_is_chosen(self):
        limits = [[-185, 185], [-155, 35], [-130, 154], [-90, 90], [-130, 130], [100, 200]]
        name = self.robot(axis_limits=limits, home=[0, -90, 90, 0, 90, 150])["object"]
        ends = [{"position": [900, -100, 500]}, {"position": [900, 100, 500]}]
        path = {"robot": name, "points": ends, "speed": 100}
        found = self.ok("robot_create_path", **path)
        self.assertTrue(found["possible"], found)
        self.assertNotEqual(found["turn"], 0)
        forced = self.ok("robot_create_path", **path, turn=0)
        self.assertFalse(forced["possible"])
        self.assertIn("possible_with_turn", forced)

    def test_collisions(self):
        self.part(Part.makeCylinder(10, 200), "Torch")
        name = self.robot(tool={"shape": "Torch", "point": [0, 0, 200]})["object"]
        ends = [{"position": [900, -100, 940]}, {"position": [900, 100, 940]}]
        path = self.ok("robot_create_path", robot=name, points=ends, speed=100, retract=0)
        check = {"robot": name, "path": path["object"]}
        self.assertIn("not_checked", self.ok("robot_check_path", **check))
        # A wall across the way of the torch, and a roof 30 above the forearm.
        self.part(Part.makeBox(200, 10, 100, vector(800, 40, 900)), "Wall")
        arm = tools_robot._Robot(self.document, name).arm
        top = 1240 + robot_motion.THICKNESS[3] * arm.arms
        self.part(Part.makeBox(300, 100, 20, vector(400, -50, top + 30)), "Roof")
        self.part(Part.makeBox(2000, 2000, 20, vector(-1000, -1000, -20)), "Floor")
        found = self.ok("robot_check_path", **check, obstacles=["Wall", "Roof", "Floor"])
        self.assertEqual([entry["obstacle"] for entry in found["collisions"]], ["Wall"])
        self.assertEqual(found["collisions"][0]["robot_part"], "tool")
        duration = found["duration"]
        for key, y in (("from_time", 30), ("to_time", 60)):  # 10 is the radius of the torch
            expected = (y + 100) / 200 * duration
            self.assertAlmostEqual(found["collisions"][0][key], expected, delta=0.15)
        found = self.ok("robot_check_path", **check, obstacles=["Roof"], clearance=20)
        self.assertEqual(found["collisions"], [])
        found = self.ok("robot_check_path", **check, obstacles=["Roof"], clearance=40)
        self.assertEqual(found["collisions"][0]["robot_part"], "forearm")
        self.assertAlmostEqual(found["collisions"][0]["gap"], 30, delta=1.5)

    def test_export(self):
        place = {"position": [100, 0, 200]}
        name = self.robot(tool={"point": [0, 0, 150]}, placement=place)["object"]
        ends = [{"position": [900, -100, 500], "wait": 2}, {"position": [900, 100, 500]}]
        path = self.ok("robot_create_path", robot=name, points=ends, speed=50)["object"]
        with tempfile.TemporaryDirectory() as directory:
            workspace = mock.patch.object(
                tools_robot.guards,
                "resolve_workspace_path",
                side_effect=lambda value: Path(directory) / value,
            )
            with workspace:
                export = {"robot": name, "path": path}
                self.ok("robot_export_program", **export, path_to_file="weld_1.src")
                program = (Path(directory) / "weld_1.src").read_text()
                self.refused(
                    "FILE_EXISTS", "robot_export_program", **export, path_to_file="weld_1.src"
                )
                self.refused(
                    "INVALID_PATH", "robot_export_program", **export, path_to_file="1 weld.src"
                )
                self.refused(
                    "UNSUPPORTED_FORMAT", "robot_export_program", **export, path_to_file="a.txt"
                )
                self.ok("robot_export_program", **export, path_to_file="axes.csv")
                with open(Path(directory) / "axes.csv", encoding="ascii") as file:
                    rows = [list(map(float, row)) for row in list(csv.reader(file))[1:]]
        self.assertIn("DEF weld_1( )", program)
        self.assertIn("$TOOL = {X 0.000,Y 0.000,Z 150.000,A 0.000,B 0.000,C 0.000}", program)
        self.assertIn("WAIT SEC 2.000", program)
        self.assertIn("$VEL.CP = 0.05000", program)
        self.assertTrue(program.rstrip().endswith("END"))
        # Positions are seen from the foot of the robot, which stands at 100, 0, 200.
        lines = re.findall(r"LIN \{X ([-\d.]+),Y ([-\d.]+),Z ([-\d.]+)", program)
        self.assertEqual(tuple(map(float, lines[0])), (800, -100, 300))
        robot = tools_robot._Robot(self.document, name)
        start = re.search(r"PTP \{(.+?)\}", program)[1]
        axes = [float(entry.split()[1]) for entry in start.split(",")]
        self.near(robot.tool_point(axes)[:3, 3], (900, -100, 550), 0.1)
        self.near(robot.tool_point(rows[0][1:])[:3, 3], (900, -100, 550), 0.1)
        self.near(robot.tool_point(rows[-1][1:])[:3, 3], (900, 100, 550), 0.1)


class TestMcpRobotWorkbench(_RobotTestCase):
    """Faults of the workbench that the tools met."""

    def test_reopened_robot_keeps_its_limits(self):
        robot = self.document.addObject("Robot::RobotObject", "Arm")
        robot.Axis2, robot.Axis3, robot.Axis5 = -80, 80, 30
        with tempfile.TemporaryDirectory() as directory:
            self.document.saveAs(str(Path(directory) / "robot.FCStd"))
            FreeCAD.closeDocument(self.document.Name)
            self.document = FreeCAD.openDocument(str(Path(directory) / "robot.FCStd"))
        robot = self.document.Arm
        self.near([robot.Axis2, robot.Axis3, robot.Axis5], [-80, 80, 30], 1e-3)
        wanted = placement(1500, 200, 1500, vector(0, 1, 0), 180)
        robot.Tcp = wanted
        self.assertEqual(robot.Error, "")
        self.near(tuple(robot.Tcp.Base), tuple(wanted.Base))

        axes = [robot.Axis1, robot.Axis2, robot.Axis3]
        robot.Tcp = placement(9000, 0, 1500)
        self.assertIn("cannot reach", robot.Error)
        self.near(tuple(robot.Tcp.Base), tuple(wanted.Base))
        self.near([robot.Axis1, robot.Axis2, robot.Axis3], axes, 1e-3)

    def test_edges_to_trajectory(self):
        def follow(shape, *edges, distance=10):
            source = self.part(shape, "Source")
            path = self.document.addObject("Robot::Edge2TracObject", "Edges")
            path.Source, path.SegValue = (source, list(edges)), distance
            self.document.recompute()
            return path.Trajectory

        circle = follow(Part.makeCylinder(30, 20), "Edge1")
        self.near(tuple(circle.Waypoints[0].Pos.Base), tuple(circle.Waypoints[-1].Pos.Base))
        self.assertAlmostEqual(circle.Length, 60 * math.pi, delta=1.5)
        ellipse = Part.Ellipse(vector(0, 0, 0), 50, 30).toShape()
        self.assertAlmostEqual(follow(ellipse, "Edge1").Length, ellipse.Length, delta=1.5)
        box = Part.makeBox(100, 60, 20)
        apart = follow(box, "Edge1", "Edge11").Waypoints
        ends = {tuple(map(round, point.Pos.Base)) for point in apart}
        wanted = [vertex.Point for number in (0, 10) for vertex in box.Edges[number].Vertexes]
        self.assertEqual(ends, {tuple(map(round, point)) for point in wanted})

    def test_trajectory(self):
        path = Robot.Trajectory([waypoint(x, 0, 0) for x in (0, 10, 20, 30)])
        self.assertEqual(len(path.deleteLast(1).Waypoints), 3)
        self.assertAlmostEqual(path.Length, 20)
        self.assertEqual(len(path.deleteLast(9).Waypoints), 0)
        path.Waypoints = [waypoint(0, 0, 0), waypoint(5, 0, 0)]
        self.assertAlmostEqual(path.Length, 5)
        with self.assertRaises(TypeError):
            path.Waypoints = [1]
        self.assertEqual(tuple(Robot.Trajectory([waypoint(1, 2, 3)]).position(0).Base), (1, 2, 3))

        there = waypoint(100, 0, 0, vel=100, acc=100)
        self.assertEqual((there.Velocity, there.Acceleration), (100, 100))
        moving = Robot.Trajectory([waypoint(0, 0, 0), there]).Duration
        waiting = Robot.Trajectory([waypoint(0, 0, 0), there, waypoint(0, 0, 0, "WAIT", vel=2)])
        self.assertAlmostEqual(waiting.Duration, moving + 2)
        self.near(tuple(waiting.position(moving + 1).Base), (100, 0, 0))

    def test_short_lines_without_stop(self):
        # Lines shorter than the rounding, straight on, back and only turning
        corners = [(0, 0), (4, 0), (4, 1), (8, 1), (12, 1), (12, 1), (6, 1), (6, 5)]
        points = [waypoint(x, y, 0, vel=100, acc=1000, cont=1) for x, y in corners]
        path = Robot.Trajectory(points)
        self.assertGreater(path.Length, 19)
        self.assertLess(path.Length, 25)
        self.near(tuple(path.position(path.Duration).Base), (6, 5, 0))


if __name__ == "__main__":
    unittest.main()
