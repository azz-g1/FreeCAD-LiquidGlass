# SPDX-License-Identifier: LGPL-2.1-or-later

"""Tools for industrial robots with six axes (Robot workbench).

Paths are in global coordinates and end at the tool point. A path is followed with the
limits and speeds of the axes before a program is written; see ``robot_motion``.
"""

import csv
import math
import re
import tempfile
from pathlib import Path

import FreeCAD
import numpy

from mcpserver import guards, protocol, robot_motion
from mcpserver.guards import GuardError
from mcpserver.robot_motion import inverted
from mcpserver.tools_document import get_document, get_object
from mcpserver.tools_io import _module, _publish, _resolved_shape
from mcpserver.tools_part import (
    _ALLOW_CLEAR_REDO,
    _DOCUMENT,
    _LABEL,
    _LENGTH,
    _NUMBER,
    _PLACEMENT,
    _RADIUS,
    _flag,
    _mutate,
    _names,
    _new_placement,
    _recompute,
    _schema,
    _string,
    _triple,
)
from mcpserver.tools_points import _array, _facets, _moved, _surface_points, _tree

_UNITS = {"length": "mm", "angle": "deg", "speed": "mm/s", "axis_speed": "deg/s", "time": "s"}
_AXES = tuple(f"Axis{number}" for number in range(1, 7))
_HOME = (0, -90, 90, 0, 90, 0)  # the flange looks down in front of the robot
_DIMENSIONS = (
    "base_height",
    "shoulder_offset",
    "upper_arm",
    "elbow_offset",
    "forearm",
    "wrist",
)
_MOST_WAYPOINTS = 2000
_MOST_SAMPLES = 2000
_MOST_CHECKED = 4000  # points measured exactly for collisions
_TOUCH = 0.5  # mm, a tool that touches is no collision
_LINKS = ("shoulder", "upper arm", "forearm", "forearm", "wrist", "flange")


# ---------------------------------------------------------------------------
# Frames and robots


def _matrix(placement):
    """Return a placement of FreeCAD as a matrix."""
    return numpy.array(placement.toMatrix().A).reshape(4, 4)


def _placement(frame):
    return FreeCAD.Placement(FreeCAD.Matrix(*numpy.asarray(frame, float).ravel().tolist()))


def _rounded(values, digits: int = 3) -> list:
    return [round(float(value), digits) + 0.0 for value in values]


def _unit(vector, name: str):
    vector = numpy.array(vector, float)
    length = numpy.linalg.norm(vector)
    if not length > 1e-9:
        raise GuardError("INVALID_ARGUMENT", f"{name} must not be a zero vector")
    return vector / length


def _frame(position, direction, turn: float, side=None):
    """Return the frame of a tool that looks along ``direction``.

    ``side`` is wanted as its X axis and is laid square to the direction.
    """
    z_axis = _unit(direction, "direction")
    for hint in (side, (1, 0, 0), (0, 1, 0)):
        if hint is not None and numpy.linalg.norm(numpy.cross(z_axis, hint)) > 0.1:
            break
    x_axis = _unit(hint - numpy.dot(hint, z_axis) * z_axis, "side")
    y_axis = numpy.cross(z_axis, x_axis)
    angle = math.radians(turn)
    turned = math.cos(angle) * x_axis + math.sin(angle) * y_axis
    frame = numpy.eye(4)
    frame[:3, 0], frame[:3, 1], frame[:3, 2] = turned, numpy.cross(z_axis, turned), z_axis
    frame[:3, 3] = position
    return frame


def _turned(frames, angle: float):
    """Turn a tool about its own axis."""
    return frames @ _matrix(
        FreeCAD.Placement(FreeCAD.Vector(), FreeCAD.Rotation(FreeCAD.Vector(0, 0, 1), angle))
    )


class _Robot:
    """A robot in the document and its arm."""

    def __init__(self, document, name: str) -> None:
        self.obj = get_object(document, name)
        if not self.obj.isDerivedFrom("Robot::RobotObject"):
            raise GuardError("INVALID_ARGUMENT", f"{self.obj.Name} is not a robot")
        table = robot_motion.DEFAULT_TABLE
        if self.obj.RobotKinematicFile:
            try:
                text = Path(self.obj.RobotKinematicFile).read_text(encoding="utf-8")
                table = robot_motion.read_table(text)
            except (OSError, ValueError) as error:
                raise GuardError(
                    "INVALID_ROBOT", f"the kinematics of {self.obj.Name} cannot be read: {error}"
                ) from error
        self.arm = robot_motion.Arm(table)
        self.base = _matrix(self.obj.getGlobalPlacement())
        self.tool = _matrix(self.obj.Tool)

    @property
    def axes(self):
        return numpy.array([getattr(self.obj, axis) for axis in _AXES])

    def tool_point(self, axes):
        """Return where the tool point is in the document."""
        return self.base @ self.arm.flange(axes) @ self.tool

    def flanges(self, frames):
        """Return the frames of the flange, seen from the robot, that bring the tool there."""
        return inverted(self.base) @ frames @ inverted(self.tool)

    def move(self, axes) -> None:
        for name, value in zip(_AXES, axes):
            setattr(self.obj, name, float(value))

    def describe(self, axes=None) -> dict:
        axes = self.axes if axes is None else axes
        frame = self.tool_point(axes)
        margins = numpy.minimum(self.arm.upper - axes, axes - self.arm.lower)
        nearest = int(margins.argmin())
        return {
            "axes": _rounded(axes),
            "tool_position": _rounded(frame[:3, 3]),
            "tool_direction": _rounded(frame[:3, 2], 4),
            "nearest_limit": {"axis": nearest + 1, "margin": round(float(margins[nearest]), 2)},
        }

    def why_not(self, flange) -> dict:
        """Say why the flange cannot get to a frame."""
        ways, allowed = self.arm.ways(flange)
        if allowed.any():
            return {}
        if len(ways):
            excess = self.arm.excess(ways)
            best = int(excess.max(axis=1).argmin())
            return {
                "reason": "axis limits",
                "beyond_limit": {
                    f"axis {number + 1}": round(float(value), 1)
                    for number, value in enumerate(excess[best])
                    if value > 1e-6
                },
            }
        # The middle of the wrist is where axes 4 to 6 meet.
        wrist = flange[:3, 3] - flange[:3, 2] * abs(self.arm.offsets[5])
        distance = math.hypot(
            math.hypot(*wrist[:2]) - self.arm.lengths[0], wrist[2] - self.arm.offsets[0]
        )
        return {
            "reason": "too far" if distance > self.arm.arms / 2 else "too close",
            "distance_from_shoulder": round(distance, 1),
            "possible_distance": round(self.arm.arms, 1),
        }


def _trajectory(document, name: str):
    obj = get_object(document, name)
    if not obj.isDerivedFrom("Robot::TrajectoryObject"):
        raise GuardError("INVALID_ARGUMENT", f"{obj.Name} is not a path of a robot")
    if not obj.Trajectory.Duration > 0:
        raise GuardError("EMPTY_PATH", f"{obj.Name} has no movement")
    return obj


# ---------------------------------------------------------------------------
# Making and moving a robot


def _table_of(arguments: dict) -> list:
    table = [list(row) for row in robot_motion.DEFAULT_TABLE]
    size = arguments.get("dimensions")
    if (size is None) == ("reach" not in arguments):
        raise GuardError("INVALID_ARGUMENT", "give either dimensions or reach")
    if size is None:
        scale = arguments["reach"] / robot_motion.Arm(table).reach
        for row in table:
            row[0], row[2] = row[0] * scale, row[2] * scale
    else:
        table[0][0], table[0][2] = size["shoulder_offset"], size["base_height"]
        table[1][0], table[2][0] = size["upper_arm"], size["elbow_offset"]
        table[3][2], table[5][2] = -size["forearm"], -size["wrist"]
    for row, limits in zip(table, arguments.get("axis_limits", [])):
        row[6], row[5] = limits
        if not row[6] < row[5]:
            raise GuardError("INVALID_ARGUMENT", "axis_limits must be pairs of [lowest, highest]")
    for row, speed in zip(table, arguments.get("axis_speeds", [])):
        row[7] = speed
    return table


def _set_tool(document, obj, tool: dict) -> None:
    point = tool.get("point", (0, 0, 0))
    obj.Tool = _placement(_frame(point, tool.get("direction", (0, 0, 1)), tool.get("turn", 0)))
    if "shape" not in tool:
        return
    shape = get_object(document, tool["shape"])
    if not shape.isDerivedFrom("Part::Feature") or shape.Shape.isNull():
        raise GuardError("INVALID_ARGUMENT", f"{shape.Name} is not a part or body")
    if shape.getParentGeoFeatureGroup() is not None:
        raise GuardError(
            "INVALID_ARGUMENT", f"{shape.Name} is inside a container; give a part of its own"
        )
    obj.ToolShape = shape
    # FreeCAD draws the shape without its own placement.
    obj.ToolBase = shape.Placement.inverse()


def _robot_create(arguments: dict) -> dict:
    _module("Robot")
    document = get_document(arguments.get("document"))
    table = _table_of(arguments)
    arm = robot_motion.Arm(table)
    home = numpy.array(arguments.get("home", _HOME), float)
    if arm.excess(home).any():
        raise GuardError("AXIS_LIMIT", "the home position is beyond the limits of the axes")

    def change():
        invalid_before = guards.invalid_objects(document)
        obj = document.addObject("Robot::RobotObject", "Robot")
        obj.Label = arguments.get("label", "Robot")
        with tempfile.TemporaryDirectory(prefix="mcp-robot-") as directory:
            for name, property_name, text in (
                ("robot.wrl", "RobotVrmlFile", robot_motion.picture(arm)),
                ("robot.csv", "RobotKinematicFile", robot_motion.write_table(table)),
            ):
                path = Path(directory) / name
                path.write_text(text, encoding="utf-8")
                setattr(obj, property_name, str(path))  # FreeCAD keeps a copy in the document
        if "placement" in arguments:
            obj.Placement = _new_placement(arguments["placement"])
        _set_tool(document, obj, arguments.get("tool", {}))
        obj.Home = home.tolist()
        robot = _Robot(document, obj.Name)
        robot.move(home)
        _recompute(document, invalid_before, {obj.Name})
        return robot

    robot, summary = _mutate(arguments, document, "robot_create", change)
    return {
        "document": document.Name,
        "object": robot.obj.Name,
        "label": robot.obj.Label,
        "reach_of_wrist": round(arm.reach, 1),
        **robot.describe(),
        **_robot_data(robot),
        "units": _UNITS,
        **summary,
    }


def _robot_data(robot: _Robot) -> dict:
    return {
        "axis_limits": [
            _rounded(pair, 2) for pair in numpy.column_stack((robot.arm.lower, robot.arm.upper))
        ],
        "axis_speeds": _rounded(robot.arm.speeds, 2),
    }


def _wanted_axes(arguments: dict, document, robot: _Robot) -> tuple:
    """Return the axes that robot_move asks for, and more about them."""
    asked = [name for name in ("axes", "target", "path", "home") if arguments.get(name)]
    if len(asked) != 1:
        raise GuardError("INVALID_ARGUMENT", "give one of axes, target, path or home=true")
    if asked[0] in ("axes", "home"):
        axes = numpy.array(arguments["axes"] if asked[0] == "axes" else robot.obj.Home, float)
        if len(axes) != 6:
            raise GuardError("INVALID_ARGUMENT", f"{robot.obj.Name} has no home position")
        excess = robot.arm.excess(axes)
        if excess.max() > 1e-6:
            number = int(excess.argmax())
            raise GuardError(
                "AXIS_LIMIT",
                f"axis {number + 1} would be {excess[number]:.1f} deg beyond its limit",
                _robot_data(robot),
            )
        return axes, {}
    if asked[0] == "path":
        path = _trajectory(document, arguments["path"])
        motion, _ = _followed(robot, path)
        if motion is None or not motion.reached:
            raise GuardError("OUT_OF_REACH", "the robot cannot get to the start of the path")
        time = arguments.get("time", 0)
        number = int(numpy.abs(motion.times - time).argmin())
        if number >= motion.reached:
            raise GuardError(
                "OUT_OF_REACH",
                f"the robot only follows the path until {motion.times[motion.reached - 1]:.2f} s",
            )
        return motion.axes[number], {"time": round(float(motion.times[number]), 3)}
    target = arguments["target"]
    direction = target.get("direction", (0, 0, -1))
    turns = [target["turn"]] if "turn" in target else [30 * step for step in range(12)]
    best = None
    for turn in turns:
        frame = _frame(target["position"], direction, turn)
        ways, allowed = robot.arm.ways(robot.flanges(frame), robot.axes)
        for way in ways[allowed]:
            distance = float(numpy.abs(way - robot.axes).max())
            if best is None or distance < best[0]:
                best = (distance, way, turn)
    if best is None:
        frame = _frame(target["position"], direction, turns[0])
        raise GuardError(
            "OUT_OF_REACH",
            f"{robot.obj.Name} cannot bring the tool to this position in this direction",
            robot.why_not(robot.flanges(frame)),
        )
    return best[1], {"turn": best[2]}


def _robot_move(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    robot = _Robot(document, arguments["robot"])
    axes, more = _wanted_axes(arguments, document, robot)

    def change():
        invalid_before = guards.invalid_objects(document)
        robot.move(axes)
        _recompute(document, invalid_before)

    _, summary = _mutate(arguments, document, "robot_move", change)
    return {
        "document": document.Name,
        "object": robot.obj.Name,
        **robot.describe(),
        **more,
        "units": _UNITS,
        **summary,
    }


# ---------------------------------------------------------------------------
# Following a path


def _frames_of(path, count: int):
    """Return times and global frames along a path, also at both ends."""
    trajectory = path.Trajectory
    times = numpy.linspace(0, trajectory.Duration, count)
    base = _matrix(path.getGlobalPlacement())
    frames = numpy.array([_matrix(trajectory.position(float(time))) for time in times])
    return times, base @ frames


def _samples(path) -> int:
    return int(numpy.clip(path.Trajectory.Duration / 0.02, 60, _MOST_SAMPLES))


def _followed(robot: _Robot, path, count: int | None = None) -> tuple:
    """Return the best motion of the robot along the path, and the frames of the tool."""
    times, frames = _frames_of(path, count or _samples(path))
    return robot.arm.follow(times, robot.flanges(frames), robot.axes), frames


def _collisions(robot: _Robot, motion, obstacles: list, clearance: float, document) -> list:
    """Return where the arm or its tool comes too close to parts."""
    axes = motion.axes[: motion.reached]
    beams, radii = robot.arm.beams(axes)
    probes, sizes, names = [], [], []
    for number, radius in enumerate(radii):
        start, end = beams[:, number, 0], beams[:, number, 1]
        length = float(numpy.linalg.norm(end[0] - start[0]))
        if length < 1e-6:
            continue
        for share in numpy.linspace(0, 1, max(2, math.ceil(length / (0.7 * radius)))):
            probes.append(start + share * (end - start))
            sizes.append(radius)
            names.append(_LINKS[(number + 1) // 2])
    shape = robot.obj.ToolShape
    if shape is not None:
        corners = _facets(document, shape, 0.5)
        extent = float(numpy.linalg.norm(numpy.ptp(corners.reshape(-1, 3), axis=0)))
        points = _surface_points(corners, max(extent / 25, 0.5), shape.Name)[0]
        points = numpy.concatenate((points, numpy.unique(corners.reshape(-1, 3), axis=0)[:600]))
        local = _moved(points, robot.obj.ToolBase.inverse() * shape.Placement.inverse())
        flanges = robot.arm.frames(axes)[:, 6]
        moved = numpy.einsum("nij,pj->pni", flanges[:, :3, :3], local) + flanges[:, :3, 3]
        probes.extend(moved)
        sizes.extend([0.0] * len(moved))
        names.extend(["tool"] * len(moved))
    probes, sizes = numpy.array(probes), numpy.array(sizes)  # (probes, times, 3)
    probes = probes @ robot.base[:3, :3].T + robot.base[:3, 3]

    found = []
    for obstacle in obstacles:
        corners = _facets(document, obstacle, 0.5)
        extent = float(numpy.linalg.norm(numpy.ptp(corners.reshape(-1, 3), axis=0)))
        spacing = max(extent / 120, 1.0)
        cloud = _surface_points(corners, spacing, obstacle.Name)[0]
        limit = float(sizes.max()) + clearance + 2 * spacing
        rough = _tree(cloud).query(
            probes.reshape(-1, 3), distance_upper_bound=limit, workers=-1
        )[0]
        gaps = rough.reshape(probes.shape[:2]) - sizes[:, None]
        close = numpy.flatnonzero(gaps.ravel() < clearance + 2 * spacing)
        if not len(close):
            continue
        close = close[numpy.argsort(gaps.ravel()[close])][:_MOST_CHECKED]
        probe, moment = numpy.unravel_index(close, gaps.shape)
        exact = _module("Inspection").distances(
            [tuple(point) for point in probes[probe, moment].tolist()], [obstacle]
        )
        exact = numpy.array(exact) - sizes[probe]
        for name in dict.fromkeys(names):
            of_part = numpy.array([names[number] == name for number in probe])
            if not of_part.any() or exact[of_part].min() >= clearance - _TOUCH:
                continue
            bad = of_part & (exact < clearance - _TOUCH)
            worst = int(numpy.flatnonzero(of_part)[exact[of_part].argmin()])
            found.append(
                {
                    "robot_part": name,
                    "obstacle": obstacle.Name,
                    "gap": round(float(exact[worst]), 2),
                    "position": _rounded(probes[probe[worst], moment[worst]], 1),
                    "time": round(float(motion.times[moment[worst]]), 3),
                    "from_time": round(float(motion.times[moment[bad].min()]), 3),
                    "to_time": round(float(motion.times[moment[bad].max()]), 3),
                }
            )
    return sorted(found, key=lambda entry: entry["gap"])


def _better_turn(robot: _Robot, path) -> float | None:
    """Return by how much the tool should turn about itself so that the path is possible."""
    times, frames = _frames_of(path, 120)
    for turn in sorted(range(-150, 181, 30), key=abs)[1:]:
        motion = robot.arm.follow(times, robot.flanges(_turned(frames, turn)), robot.axes)
        if motion is not None and motion.is_good():
            return turn
    return None


def _obstacles(document, names: list) -> list:
    found = []
    for name in names:
        obj = get_object(document, name)
        if not any(map(obj.isDerivedFrom, ("Part::Feature", "Mesh::Feature"))):
            raise GuardError(
                "INVALID_ARGUMENT", f"{obj.Name} is not a part or mesh; name the parts in it"
            )
        found.append(obj)
    return found


def _checked(robot: _Robot, path, arguments: dict, document) -> tuple[object, dict]:
    """Follow the path and report on it."""
    obstacles = _obstacles(document, arguments.get("obstacles", []))
    motion, frames = _followed(robot, path)
    trajectory = path.Trajectory
    report = {
        "possible": False,
        "duration": round(trajectory.Duration, 3),
        "length": round(trajectory.Length, 2),
        "waypoints": len(trajectory.Waypoints),
    }
    findings = []
    if motion is None or not motion.complete:
        number = 0 if motion is None else motion.reached
        report["stops_at"] = {
            "time": round(float(numpy.linspace(0, trajectory.Duration, len(frames))[number]), 3),
            "position": _rounded(frames[number][:3, 3]),
            **robot.why_not(robot.flanges(frames[number])),
        }
        findings.append("The robot cannot reach the whole path")
    if motion is not None:
        axes, load = motion.axes[: motion.reached], motion.load
        report["start_axes"] = _rounded(axes[0])
        report["axis_ranges"] = [
            _rounded(pair, 1) for pair in numpy.column_stack((axes.min(axis=0), axes.max(axis=0)))
        ]
        for number, excess in enumerate(motion.excess):
            if excess > 1e-6:
                findings.append(f"Axis {number + 1} goes {excess:.1f} deg beyond its limit")
        if len(load):
            moment, number = numpy.unravel_index(load.argmax(), load.shape)
            share = float(load[moment, number])
            report["fastest_axis"] = {
                "axis": int(number) + 1,
                "part_of_its_speed": round(share, 3),
                "time": round(float(motion.times[moment]), 3),
            }
            if share > 1:
                text = (
                    f"Axis {number + 1} would need {share:.1f} times its highest speed at "
                    f"{motion.times[moment]:.2f} s; go {share:.1f} times slower there"
                )
                if number in (3, 5) and abs(axes[moment][4]) < 10:
                    text += ", or tilt or turn the tool: axes 4 and 6 are almost in one line"
                findings.append(text)
        if obstacles:
            clearance = arguments.get("clearance", 0.0)
            report["collisions"] = _collisions(robot, motion, obstacles, clearance, document)
            for entry in report["collisions"][:5]:
                gap = entry["gap"]
                way = f"{-gap:.1f} mm into" if gap < 0 else f"only {gap:.1f} mm from"
                findings.append(
                    f"The {entry['robot_part']} gets {way} {entry['obstacle']} "
                    f"at {entry['time']:.2f} s"
                )
    if motion is None or not motion.is_good():
        turn = _better_turn(robot, path)
        if turn is not None:
            report["possible_with_turn"] = turn
            findings.append(
                f"It is possible if the tool is turned by {turn} deg about its own axis"
            )
    if any(waypoint.Type in ("PTP", "CIRC") for waypoint in trajectory.Waypoints[1:]):
        findings.append("PTP moves are followed as straight lines, and CIRC moves are left out")
    report["possible"] = not findings
    report["findings"] = findings
    if not obstacles:
        report["not_checked"] = "Collisions: name the parts around the robot as obstacles"
    return motion, report


def _robot_check_path(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    robot = _Robot(document, arguments["robot"])
    path = _trajectory(document, arguments["path"])
    _, report = _checked(robot, path, arguments, document)
    return {
        "document": document.Name,
        "robot": robot.obj.Name,
        "path": path.Name,
        **report,
        "units": _UNITS,
    }


# ---------------------------------------------------------------------------
# Making a path


def _chains(document, name: str, numbers: list, spacing: float, straight: bool) -> list:
    """Return the points along chosen edges, one array for each chain of joined edges."""
    shape = _resolved_shape(document, name).shape
    if max(numbers) > len(shape.Edges):
        raise GuardError("INVALID_REFERENCE", f"{name} has {len(shape.Edges)} edges")
    chains = []
    for group in _module("Part").sortEdges([shape.Edges[number - 1] for number in numbers]):
        lines = []
        for edge in group:
            is_line = edge.Curve.TypeId == "Part::GeomLine"
            count = 2 if is_line and straight else max(2, math.ceil(edge.Length / spacing) + 1)
            if not is_line and edge.isClosed():
                count = max(count, 5)
            if count > _MOST_WAYPOINTS:
                raise GuardError("TOO_LARGE", f"spacing gives more than {_MOST_WAYPOINTS} points")
            lines.append(_array(edge.discretize(Number=count)))
        # Turn each line so that it goes on from the one before.
        for number, line in enumerate(lines):
            if number:
                before = lines[number - 1][-1]
                turn = numpy.linalg.norm(line[-1] - before) < numpy.linalg.norm(line[0] - before)
            elif len(lines) > 1:
                ends = lines[1][[0, -1]]
                turn = (
                    numpy.linalg.norm(ends - line[0], axis=1).min()
                    < numpy.linalg.norm(ends - line[-1], axis=1).min() - 1e-9
                )
            else:
                turn = False
            if turn:
                lines[number] = line[::-1]
        chains.append(numpy.concatenate([lines[0]] + [line[1:] for line in lines[1:]]))
    return chains


def _face_directions(document, name: str, faces: list, points):
    """Return the directions square into the nearest of the faces, for each point.

    Where faces meet, the tool looks into the corner, in the middle between them.
    """
    shape = _resolved_shape(document, name).shape
    if max(faces) > len(shape.Faces):
        raise GuardError("INVALID_REFERENCE", f"{name} has {len(shape.Faces)} faces")
    chosen = [shape.Faces[number - 1] for number in faces]
    directions = []
    for point in points:
        vertex = _module("Part").Vertex(*point)
        distances = [face.distToShape(vertex)[0] for face in chosen]
        into = numpy.zeros(3)
        for face, distance in zip(chosen, distances):
            if distance <= min(distances) + 1e-3:
                normal = face.normalAt(*face.Surface.parameter(FreeCAD.Vector(*point)))
                into -= (normal.x, normal.y, normal.z)
        directions.append(_unit(into, "the direction between the faces"))
    return numpy.array(directions)


def _numbered(names: list, kind: str) -> list[int]:
    for name in names:
        if not re.fullmatch(f"{kind}[1-9][0-9]*", name):
            raise GuardError("INVALID_REFERENCE", f"{name!r} is not {kind}N")
    return [int(name[len(kind) :]) for name in names]


def _work(arguments: dict, document) -> list[dict]:
    """Return the chains of points that the tool works along, with its directions."""
    direction = _unit(arguments.get("direction", (0, 0, -1)), "direction")
    if ("points" in arguments) == ("edges" in arguments):
        raise GuardError("INVALID_ARGUMENT", "give either points, or object and edges")
    if "points" in arguments:
        if "square_to" in arguments or "spacing" in arguments:
            raise GuardError("INVALID_ARGUMENT", "square_to and spacing are for edges only")
        # Where the tool waits, to grip or let go, it comes and leaves along itself.
        groups = [[]]
        for point in arguments["points"]:
            if "wait" in point:
                groups += [[point], []]
            else:
                groups[-1].append(point)
        smooth = arguments.get("smooth", False)
        return [
            {
                "points": numpy.array([point["position"] for point in group], float),
                "directions": [
                    _unit(point["direction"], "direction") if "direction" in point else direction
                    for point in group
                ],
                "waits": [point.get("wait", 0) for point in group],
                "through": [smooth] * len(group),
            }
            for group in groups
            if group
        ]
    if "object" not in arguments:
        raise GuardError("INVALID_ARGUMENT", "edges need the object that they belong to")
    faces = _numbered(arguments.get("square_to", []), "Face")
    chains = _chains(
        document,
        arguments["object"],
        _numbered(arguments["edges"], "Edge"),
        arguments.get("spacing", 5.0),
        not faces,
    )
    if arguments.get("reverse", False):
        chains = [chain[::-1] for chain in chains[::-1]]
    work = []
    for chain in chains:
        directions = [direction] * len(chain)
        if faces:
            directions = _face_directions(document, arguments["object"], faces, chain)
        work.append(
            {
                "points": chain,
                "directions": directions,
                "waits": [0] * len(chain),
                "through": [arguments.get("smooth", True)] * len(chain),
            }
        )
    return work


def _waypoints(work: list[dict], arguments: dict, turn: float) -> list:
    """Return the waypoints with the ways in and out of each chain."""
    waypoint_type = _module("Robot").Waypoint
    speed, travel = arguments["speed"], arguments.get("travel_speed", 250.0)
    settings = {"type": "LIN", "acc": f"{arguments.get('acceleration', 500.0)} mm/s^2"}
    retract, offset = arguments.get("retract", 50.0), arguments.get("offset", 0.0)
    waypoints = []

    def add(frame, name: str, pace: float, through: bool = False) -> None:
        waypoints.append(
            waypoint_type(
                _placement(frame), name=name, vel=f"{pace} mm/s", cont=int(through), **settings
            )
        )

    side = None
    for chain in work:
        frames = []
        for point, direction in zip(chain["points"], chain["directions"]):
            # Every position keeps the side of the one before, so that the wrist stays calm.
            frame = _frame(point - offset * direction, direction, 0, side)
            side = frame[:3, 0]
            frames.append(_turned(frame, turn))
        away = numpy.eye(4)
        away[2, 3] = -retract
        if retract:
            add(frames[0] @ away, "Above", travel)
        last = len(frames) - 1
        for number, (frame, wait) in enumerate(zip(frames, chain["waits"])):
            through = chain["through"][number] and 0 < number < last
            pace = speed if number or retract else travel
            add(frame, "Start" if number == 0 else "Pt", pace, through)
            if wait:
                waypoints.append(waypoint_type(_placement(frame), "WAIT", "Wait", float(wait)))
        if retract:
            add(frames[-1] @ away, "Away", travel)
    if len(waypoints) > _MOST_WAYPOINTS:
        raise GuardError(
            "TOO_LARGE",
            f"the path has {len(waypoints)} points, {_MOST_WAYPOINTS} are possible; "
            "give a larger spacing",
        )
    return waypoints


def _robot_create_path(arguments: dict) -> dict:
    trajectory_type = _module("Robot").Trajectory
    document = get_document(arguments.get("document"))
    robot = _Robot(document, arguments["robot"])
    work = _work(arguments, document)

    def change():
        invalid_before = guards.invalid_objects(document)
        path = document.addObject("Robot::TrajectoryObject", "Path")
        path.Label = arguments.get("label", "Path")
        turns = [arguments["turn"]] if "turn" in arguments else [0]
        turns += [] if "turn" in arguments else sorted(range(-150, 181, 30), key=abs)[1:]
        best = None
        for turn in turns:
            path.Trajectory = trajectory_type(_waypoints(work, arguments, turn))
            if not path.Trajectory.Duration > 0:
                raise GuardError("EMPTY_PATH", "the points are all at one place")
            motion, _ = _followed(robot, path, min(150, _samples(path)))
            good = motion is not None and motion.is_good()
            rank = (
                not good,
                -motion.reached if motion else 0,
                float(motion.excess.max()) if motion else 0,
                max(0.7, motion.highest_load) if motion else 0,
            )
            if best is None or rank < best[0]:
                best = (rank, turn)
            if good and motion.highest_load < 0.7:
                break
        path.Trajectory = trajectory_type(_waypoints(work, arguments, best[1]))
        _recompute(document, invalid_before, {path.Name})
        return path, best[1]

    (path, turn), summary = _mutate(arguments, document, "robot_create_path", change)
    _, report = _checked(robot, path, arguments, document)
    return {
        "document": document.Name,
        "object": path.Name,
        "label": path.Label,
        "robot": robot.obj.Name,
        "chains": len(work),
        "turn": turn,
        **report,
        "units": _UNITS,
        **summary,
    }


# ---------------------------------------------------------------------------
# Reading and exporting


def _robot_get_info(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    obj = get_object(document, arguments["object"])
    result = {"document": document.Name, "object": obj.Name, "label": obj.Label}
    if obj.isDerivedFrom("Robot::TrajectoryObject"):
        waypoints = obj.Trajectory.Waypoints
        first = arguments.get("first", 1)
        base = _matrix(obj.getGlobalPlacement())
        shown = []
        for number, waypoint in enumerate(waypoints[first - 1 : first + 49], first):
            entry = {"number": number, "name": waypoint.Name, "type": waypoint.Type}
            if waypoint.Type == "WAIT":
                entry["seconds"] = round(waypoint.Velocity, 3)
            else:
                frame = base @ _matrix(waypoint.Pos)
                entry["position"] = _rounded(frame[:3, 3])
                entry["direction"] = _rounded(frame[:3, 2], 4)
                entry["speed"] = round(waypoint.Velocity, 3)
                entry["without_stop"] = waypoint.Cont
            shown.append(entry)
        return {
            **result,
            "kind": "path",
            "duration": round(obj.Trajectory.Duration, 3),
            "length": round(obj.Trajectory.Length, 2),
            "waypoint_count": len(waypoints),
            "waypoints": shown,
            "units": _UNITS,
        }
    robot = _Robot(document, obj.Name)
    return {
        **result,
        "kind": "robot",
        "reach_of_wrist": round(robot.arm.reach, 1),
        "base_position": _rounded(robot.base[:3, 3]),
        **robot.describe(),
        **_robot_data(robot),
        "home": _rounded(obj.Home),
        "tool_point": _rounded(robot.tool[:3, 3]),
        "tool_shape": obj.ToolShape.Name if obj.ToolShape else None,
        "paths": [
            other.Name
            for other in document.Objects
            if other.isDerivedFrom("Robot::TrajectoryObject")
        ],
        "units": _UNITS,
    }


def _angles(frame) -> tuple:
    """Return the angles A, B and C of a frame as KUKA writes them."""
    return _placement(frame).Rotation.toEuler()


def _krl_frame(frame) -> str:
    values = (*frame[:3, 3], *_angles(frame))
    return ",".join(f"{name} {value + 0.0:.3f}" for name, value in zip("XYZABC", values))


def _krl(name: str, robot: _Robot, path, motion) -> str:
    """Return the path as a program for controls of KUKA."""
    base = inverted(robot.base) @ _matrix(path.getGlobalPlacement())
    axes = ",".join(f"A{number} {value:.3f}" for number, value in enumerate(motion.axes[0], 1))
    lines = [
        "&ACCESS RVP",
        "&REL 1",
        f"DEF {name}( )",
        "; Made by FreeCAD. Positions are seen from the foot of the robot.",
        "; Try it first in T1 with reduced speed.",
        "EXT BAS (BAS_COMMAND :IN,REAL :IN )",
        "BAS (#INITMOV,0 )",
        "$BASE = $WORLD",
        f"$TOOL = {{{_krl_frame(robot.tool)}}}",
        "$IPO_MODE = #BASE",
        "$APO.CDIS = 3",
        *(f"$VEL_AXIS[{number}] = 20" for number in range(1, 7)),
        f"PTP {{{axes}}} ; {path.Trajectory.Waypoints[0].Name}",
    ]
    before = None
    for waypoint in path.Trajectory.Waypoints[1:]:
        if waypoint.Type == "WAIT":
            lines.append(f"WAIT SEC {waypoint.Velocity:.3f}")
            continue
        pace = (waypoint.Velocity, waypoint.Acceleration)
        if pace != before:
            lines.append(f"$VEL.CP = {pace[0] / 1000:.5f} ; m/s")
            lines.append(f"$ACC.CP = {pace[1] / 1000:.5f} ; m/s2")
            before = pace
        end = " C_DIS" if waypoint.Cont else ""
        lines.append(f"LIN {{{_krl_frame(base @ _matrix(waypoint.Pos))}}}{end} ; {waypoint.Name}")
    return "\r\n".join([*lines, "END", ""])


def _robot_export_program(arguments: dict) -> dict:
    target = guards.resolve_workspace_path(arguments["path_to_file"])
    kind = target.suffix.lower()
    if kind not in (".src", ".csv"):
        raise GuardError("UNSUPPORTED_FORMAT", f"{target.name} does not end in .src or .csv")
    if kind == ".src" and not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,23}", target.stem):
        raise GuardError(
            "INVALID_PATH",
            "the name of a KUKA program has at most 24 letters, digits and underscores and "
            "begins with a letter",
        )
    document = get_document(arguments.get("document"))
    robot = _Robot(document, arguments["robot"])
    path = _trajectory(document, arguments["path"])
    motion, report = _checked(robot, path, arguments, document)
    if not report["possible"]:
        raise GuardError("PATH_NOT_POSSIBLE", "; ".join(report["findings"]), report)

    def write(temporary: str) -> None:
        with open(temporary, "w", newline="", encoding="ascii") as file:
            if kind == ".src":
                file.write(_krl(target.stem, robot, path, motion))
                return
            table = csv.writer(file)
            table.writerow(["time_s", *(f"axis{number}_deg" for number in range(1, 7))])
            for time, axes in zip(motion.times, motion.axes):
                table.writerow([f"{time:.4f}", *(f"{value:.4f}" for value in axes)])

    _publish(target, write, arguments.get("overwrite", False))
    return {
        "document": document.Name,
        "robot": robot.obj.Name,
        "path": path.Name,
        "file": str(target),
        "byte_size": target.stat().st_size,
        **report,
        "units": _UNITS,
    }


# ---------------------------------------------------------------------------
# Schemas

_ROBOT = _string("Internal name of the robot.")
_PATH = _string("Internal name of the path.")
_DIRECTION = _triple("Where the tool looks, in global coordinates. Default: down.")
_SIX = {"type": "array", "items": _NUMBER, "minItems": 6, "maxItems": 6}
_SPEED = {"type": "number", "exclusiveMinimum": 0, "maximum": 10000}
_OBSTACLES = _names(
    "Internal names of parts or meshes that the arm and its tool must not run into. A tool that "
    "only touches them is no collision."
)
_CLEARANCE = {**_RADIUS, "description": "Distance to keep from the obstacles. Default: 0."}
_TURN = {
    "type": "number",
    "description": "Turn of the tool about its own axis, in deg. Default: one that suits the "
    "robot.",
}

_TOOLS = (
    (
        "robot_create",
        _robot_create,
        True,
        "Add an industrial robot with six axes, whose last three meet in one point, as most have. "
        "It is drawn as a simple arm. Axes count as on KUKA robots: at 0, -90, 90, 0, 90, 0 the "
        "upper arm stands up, the forearm lies level and the flange looks down. Take dimensions, "
        "limits and speeds from the data sheet; with reach alone they are only typical.",
        _schema(
            {
                "dimensions": _schema(
                    {
                        "base_height": {**_LENGTH, "description": "Floor to axis 2."},
                        "shoulder_offset": {
                            **_RADIUS,
                            "description": "Axis 1 to axis 2, sideways.",
                        },
                        "upper_arm": {**_LENGTH, "description": "Axis 2 to axis 3."},
                        "elbow_offset": {
                            **_NUMBER,
                            "description": "Axis 3 to the middle of the forearm; positive if "
                            "the level forearm lies above axis 3.",
                        },
                        "forearm": {**_LENGTH, "description": "Axis 3 to axis 5, along it."},
                        "wrist": {**_LENGTH, "description": "Axis 5 to the flange."},
                    },
                    _DIMENSIONS,
                ),
                "reach": {
                    **_LENGTH,
                    "description": "Instead of dimensions: axis 1 to the wrist, stretched out.",
                },
                "axis_limits": {
                    "type": "array",
                    "items": {
                        "type": "array",
                        "items": _NUMBER,
                        "minItems": 2,
                        "maxItems": 2,
                    },
                    "minItems": 6,
                    "maxItems": 6,
                    "description": "[lowest, highest] angle of each axis.",
                },
                "axis_speeds": {
                    "type": "array",
                    "items": _LENGTH,
                    "minItems": 6,
                    "maxItems": 6,
                    "description": "Highest speed of each axis in deg/s.",
                },
                "tool": _schema(
                    {
                        "shape": _string(
                            "Internal name of a part or body. Draw it at the origin: the flange "
                            "is the XY plane and the tool goes up along +Z."
                        ),
                        "point": _triple("The working point of the tool in that drawing."),
                        "direction": _triple("Where the tool looks there. Default: +Z."),
                        "turn": {**_NUMBER, "description": "Turn about this direction."},
                    }
                ),
                "home": {**_SIX, "description": "Angles of the axes at rest."},
                "placement": _PLACEMENT,
                "label": _LABEL,
                "document": _DOCUMENT,
                "allow_clear_redo": _ALLOW_CLEAR_REDO,
            }
        ),
    ),
    (
        "robot_move",
        _robot_move,
        True,
        "Move a robot: to angles of its axes, to a position of the tool, to a moment of a path, "
        "or home. Refuses what is out of reach or beyond a limit and says why.",
        _schema(
            {
                "robot": _ROBOT,
                "axes": {**_SIX, "description": "Angle of each axis."},
                "target": _schema(
                    {
                        "position": _triple("Where the tool point goes, in global coordinates."),
                        "direction": _DIRECTION,
                        "turn": _TURN,
                    },
                    ("position",),
                ),
                "path": _PATH,
                "time": {**_RADIUS, "description": "Moment of the path in s. Default: 0."},
                "home": _flag("Move to the home position."),
                "document": _DOCUMENT,
                "allow_clear_redo": _ALLOW_CLEAR_REDO,
            },
            ("robot",),
        ),
    ),
    (
        "robot_create_path",
        _robot_create_path,
        True,
        "Make a path for the tool point, along edges of a part (welding, gluing, trimming) or "
        "through points (handling), with ways in and out, and check it like robot_check_path. A "
        "path that is not possible is made all the same, so that you can see it; read findings.",
        _schema(
            {
                "robot": _ROBOT,
                "object": _string("Internal name of the part with the edges."),
                "edges": _names("EdgeN names. Joined edges are done in one go."),
                "square_to": _names(
                    "FaceN names of the same part. The tool looks square onto the nearest one "
                    "instead of along direction; at an edge between two of them it looks into "
                    "the corner, as for a fillet weld."
                ),
                "spacing": {
                    **_LENGTH,
                    "description": "Distance of the waypoints on curves. Default: 5.",
                },
                "reverse": _flag("Go along the edges the other way."),
                "points": {
                    "type": "array",
                    "items": _schema(
                        {
                            "position": _triple("Position of the tool point."),
                            "direction": _DIRECTION,
                            "wait": {
                                **_LENGTH,
                                "description": "Seconds to wait there, to grip or let go. The tool "
                                "then has a way in and out of its own at this point.",
                            },
                        },
                        ("position",),
                    ),
                    "minItems": 1,
                    "maxItems": 500,
                    "description": "Points in global coordinates, instead of edges.",
                },
                "direction": _DIRECTION,
                "turn": _TURN,
                "offset": {
                    **_RADIUS,
                    "description": "Distance of the tool point from the work, as for spraying.",
                },
                "speed": {**_SPEED, "description": "Speed along the work in mm/s."},
                "travel_speed": {
                    **_SPEED,
                    "description": "Speed of the ways in, out and between. Default: 250.",
                },
                "acceleration": {**_LENGTH, "description": "In mm/s2. Default: 500."},
                "retract": {
                    **_RADIUS,
                    "description": "Length of the ways in and out along the tool. Default: 50.",
                },
                "smooth": {
                    "type": "boolean",
                    "description": "Go through the points without stopping, with corners rounded "
                    "by up to 3 mm. Default: true for edges, false for points.",
                },
                "obstacles": _OBSTACLES,
                "clearance": _CLEARANCE,
                "label": _LABEL,
                "document": _DOCUMENT,
                "allow_clear_redo": _ALLOW_CLEAR_REDO,
            },
            ("robot", "speed"),
        ),
    ),
    (
        "robot_check_path",
        _robot_check_path,
        False,
        "Follow a path with the whole robot: reach, limits and speeds of the axes, and "
        "collisions of the arm and the tool with obstacles. Tries all ways to stand and says "
        "what to change.",
        _schema(
            {
                "robot": _ROBOT,
                "path": _PATH,
                "obstacles": _OBSTACLES,
                "clearance": _CLEARANCE,
                "document": _DOCUMENT,
            },
            ("robot", "path"),
        ),
    ),
    (
        "robot_get_info",
        _robot_get_info,
        False,
        "Read a robot (position, limits, speeds, tool, paths of the document) or the waypoints of "
        "a path.",
        _schema(
            {
                "object": _string("Internal name of a robot or path."),
                "first": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "First waypoint to list; 50 are listed. Default: 1.",
                },
                "document": _DOCUMENT,
            },
            ("object",),
        ),
    ),
    (
        "robot_export_program",
        _robot_export_program,
        True,
        "Write a path to a file in the allowed workspace: .src, a program for KUKA controls, or "
        ".csv, the angles of the axes over time for other robots. Checks the path first and "
        "writes nothing if it is not possible.",
        _schema(
            {
                "robot": _ROBOT,
                "path": _PATH,
                "path_to_file": _string("File, absolute or relative to the workspace."),
                "obstacles": _OBSTACLES,
                "clearance": _CLEARANCE,
                "overwrite": _flag("Replace an existing file."),
                "document": _DOCUMENT,
            },
            ("robot", "path", "path_to_file"),
        ),
    ),
)


def register(tools, resources, prompts) -> None:
    """Register the tools of this module."""
    for name, handler, mutates, description, input_schema in _TOOLS:
        tools.register(
            protocol.ToolSpec(
                name,
                description,
                input_schema,
                guards.tool_handler(handler),
                mutates=mutates,
                annotations={"readOnlyHint": not mutates},
            )
        )
