# SPDX-License-Identifier: LGPL-2.1-or-later

"""The movement of a robot arm with six axes: where it reaches, and how it follows a path.

FreeCAD solves one position at a time from the last one. That finds only one of the up to
eight ways to stand at a position, and it cannot tell whether that way lasts for a path. Here
all ways are found and each is followed along the whole path. The arms are those of FreeCAD:
``frame = product of RotZ(direction * angle) * DH(a, alpha, d, theta)``.

Lengths are in mm, angles of the axes in degrees, frames are 4 x 4 matrices.
"""

import math
from dataclasses import dataclass

import numpy
from scipy.spatial.transform import Rotation

# The arm that FreeCAD gives a robot without a file: a, alpha, d, theta, direction, max, min, speed
DEFAULT_TABLE = (
    (500, -90, 1045, 0, -1, 185, -185, 156),
    (1300, 0, 0, 0, 1, 35, -155, 156),
    (55, 90, 0, -90, 1, 154, -130, 156),
    (0, -90, -1025, 0, 1, 350, -350, 330),
    (0, 90, 0, 0, 1, 130, -130, 330),
    (0, 180, -300, 0, 1, 350, -350, 615),
)
# Radius of each link, as a part of the length of both arms
THICKNESS = (0.085, 0.065, 0.055, 0.045, 0.035, 0.028)
_SEEDS = 160
_WAYS = 12  # to stand at the start of a path


def read_table(text: str) -> list[list[float]]:
    """Return the rows of a kinematic file of FreeCAD."""
    rows = [line.split(",")[:8] for line in text.splitlines()[1:7]]
    table = [[float(value) for value in row] for row in rows]
    if len(table) != 6 or any(len(row) != 8 for row in table):
        raise ValueError("a kinematic file needs a header and six lines with eight numbers")
    return table


def write_table(table) -> str:
    """Return the text of a kinematic file of FreeCAD."""
    lines = ["a,alpha,d,theta,direction,max angle,min angle,axis speed"]
    lines += [",".join(f"{value:.12g}" for value in row) for row in table]
    return "\n".join(lines) + "\n"


def _transforms(rotation, position):
    frames = numpy.zeros((*numpy.shape(position)[:-1], 4, 4))
    frames[..., :3, :3] = rotation
    frames[..., :3, 3] = position
    frames[..., 3, 3] = 1
    return frames


def inverted(frames):
    """Return the inverse of rigid frames."""
    rotation = numpy.swapaxes(frames[..., :3, :3], -1, -2)
    return _transforms(rotation, -numpy.einsum("...ij,...j", rotation, frames[..., :3, 3]))


@dataclass
class Motion:
    """How the arm follows a path in one of its ways."""

    times: object  # (n,)
    axes: object  # (n, 6), only the first ``reached`` are right
    reached: int
    excess: object  # (6,), how far each axis goes beyond its limits
    load: object  # (n - 1, 6), speed of the axes as a part of the possible one

    @property
    def complete(self) -> bool:
        return self.reached == len(self.times)

    @property
    def highest_load(self) -> float:
        return float(self.load.max(initial=0))

    def is_good(self) -> bool:
        return self.complete and self.excess.max() <= 1e-6 and self.highest_load <= 1


class Arm:
    """The geometry, the limits and the speeds of a robot."""

    def __init__(self, table=DEFAULT_TABLE) -> None:
        self.table = numpy.array(table, float)
        a, alpha, d, theta, self.signs, self.upper, self.lower, self.speeds = self.table.T
        self.offsets, self.lengths = d, a
        turn = Rotation.from_euler("z", theta[:, None], degrees=True)
        tilt = Rotation.from_euler("x", alpha[:, None], degrees=True)
        position = turn.apply(numpy.outer(a, (1, 0, 0))) + numpy.outer(d, (0, 0, 1))
        self.links = _transforms((turn * tilt).as_matrix(), position)
        self.reach = float(a[0] + a[1] + math.hypot(a[2], d[3]))  # of the wrist, from axis 1
        self.arms = float(a[1] + math.hypot(a[2], d[3]))

    def frames(self, axes):
        """Return the frames before every axis and that of the flange, (n, 7, 4, 4)."""
        angles = numpy.radians(numpy.atleast_2d(axes)) * self.signs
        frames = numpy.empty((len(angles), 7, 4, 4))
        frames[:, 0] = numpy.eye(4)
        for number, (cosine, sine) in enumerate(zip(numpy.cos(angles).T, numpy.sin(angles).T)):
            turn = numpy.zeros((len(angles), 4, 4))
            turn[:, 0, 0] = turn[:, 1, 1] = cosine
            turn[:, 1, 0], turn[:, 0, 1] = sine, -sine
            turn[:, 2, 2] = turn[:, 3, 3] = 1
            frames[:, number + 1] = frames[:, number] @ turn @ self.links[number]
        return frames

    def flange(self, axes):
        """Return the frame of the flange for one position of the axes."""
        return self.frames(axes)[0, 6]

    def solve(self, targets, start, rounds: int = 60):
        """Move from ``start`` to the target frames of the flange, each by itself."""
        axes = numpy.array(start, float)
        reached = numpy.zeros(len(axes), bool)
        size = max(self.arms, 1.0)
        for _ in range(rounds):
            frames = self.frames(axes)
            flange = frames[:, 6]
            away = targets[:, :3, 3] - flange[:, :3, 3]
            turned = targets[:, :3, :3] @ numpy.swapaxes(flange[:, :3, :3], 1, 2)
            turned = Rotation.from_matrix(turned).as_rotvec()
            distance, angle = numpy.linalg.norm(away, axis=1), numpy.linalg.norm(turned, axis=1)
            reached = (distance < 1e-4) & (angle < 1e-7)
            if reached.all():
                break
            error = numpy.concatenate((away / size, turned), axis=1)
            directions = frames[:, :6, :3, 2] * self.signs[:, None]
            arms = flange[:, None, :3, 3] - frames[:, :6, :3, 3]
            jacobian = numpy.concatenate(
                (numpy.cross(directions, arms) / size, directions), axis=2
            )  # (n, 6 axes, 6)
            damping = 1e-9 + 0.05 * (error**2).sum(axis=1)
            normal = numpy.swapaxes(jacobian, 1, 2) @ jacobian
            normal += damping[:, None, None] * numpy.eye(6)
            step = (jacobian @ numpy.linalg.solve(normal, error[:, :, None]))[:, :, 0]
            longest = numpy.abs(step).max(axis=1, keepdims=True)
            step *= numpy.minimum(1, 0.6 / numpy.maximum(longest, 1e-12))
            step[reached] = 0
            axes += numpy.degrees(step)
        return axes, reached

    def _into_limits(self, axes):
        """Turn axes by whole turns so that they are within the limits, if possible."""
        middle = (self.upper + self.lower) / 2
        return axes - 360 * numpy.round((axes - middle) / 360)

    def excess(self, axes):
        """Return how far each axis is beyond its limits."""
        return numpy.maximum(0, numpy.maximum(axes - self.upper, self.lower - axes))

    def ways(self, target, near=None):
        """Return all found ways to stand at a frame, and which of them are within the limits.

        The way next to the axes ``near`` comes first.
        """
        random = numpy.random.default_rng(1)  # always the same
        starts = random.uniform(self.lower, self.upper, (_SEEDS, 6))
        if near is not None:
            starts[0] = near
        axes, reached = self.solve(numpy.broadcast_to(target, (len(starts), 4, 4)), starts)
        axes = self._into_limits(axes[reached])
        if near is not None and reached[0]:
            direct, _ = self.solve(target[None], numpy.array([near], float))
            axes[0] = direct[0] if not self.excess(direct[0]).any() else axes[0]
        found = []
        for way in axes:
            if not any(numpy.abs((way - old + 180) % 360 - 180).max() < 0.5 for old in found):
                found.append(way)
        axes = numpy.array(found).reshape(-1, 6)
        allowed = self.excess(axes).max(axis=1, initial=0) <= 1e-6
        distance = numpy.abs(axes - (near if near is not None else 0)).max(axis=1, initial=0)
        order = numpy.lexsort((distance, ~allowed))
        return axes[order], allowed[order]

    def follow(self, times, targets, near=None) -> Motion | None:
        """Follow frames of the flange in the best way; None if the first is out of reach."""
        ways, allowed = self.ways(targets[0], near)
        if allowed.any():
            ways = ways[allowed]
        ways = ways[:_WAYS]
        if not len(ways):
            return None
        axes = numpy.empty((len(targets), len(ways), 6))
        axes[0] = ways
        reached = numpy.ones(len(ways), int)
        alive = numpy.ones(len(ways), bool)
        for number in range(1, len(targets)):
            axes[number] = axes[number - 1]
            frames = numpy.broadcast_to(targets[number], (int(alive.sum()), 4, 4))
            moved, there = self.solve(frames, axes[number - 1][alive], 25)
            axes[number][alive] = moved
            alive[alive] = there
            reached += alive
            if not alive.any():
                break
        motions = [
            self._motion(times, axes[:, way], int(count)) for way, count in enumerate(reached)
        ]
        near = motions[0].axes[0] if near is None else near

        def rank(motion):
            return (
                -motion.reached,
                round(float(motion.excess.max()), 3),
                max(1.0, motion.highest_load),
                float(numpy.abs(motion.axes[0] - near).max()),
            )

        return min(motions, key=rank)

    def _motion(self, times, axes, reached: int) -> Motion:
        part = axes[:reached]
        lowest, highest = part.min(axis=0), part.max(axis=0)
        # An axis that can turn more than once may start one turn earlier or later.
        turns = numpy.array([0, 360, -360])[:, None]
        excess = numpy.maximum(self.lower - lowest - turns, highest + turns - self.upper)
        excess = numpy.maximum(excess, 0)
        best = excess.argmin(axis=0)
        axes = axes + turns[best, 0]
        steps = numpy.abs(numpy.diff(axes[:reached], axis=0))
        load = steps / numpy.maximum(numpy.diff(times[:reached]), 1e-9)[:, None] / self.speeds
        return Motion(times, axes, reached, excess.min(axis=0), load)

    def beams(self, axes):
        """Return the middle lines of the moving links, (n, 11, 2, 3), and their radii.

        Each link goes along its axis and then across to the next axis.
        """
        frames = self.frames(axes)
        starts, ends = frames[:, :6, :3, 3], frames[:, 1:, :3, 3]
        corners = starts + frames[:, :6, :3, 2] * self.offsets[:, None]
        lines = numpy.stack((starts, corners, corners, ends), axis=2).reshape(-1, 12, 2, 3)
        radii = numpy.repeat(THICKNESS, 2) * self.arms
        return lines[:, 1:], radii[1:]  # without the column, which stands still


# ---------------------------------------------------------------------------
# A simple picture of the arm

_ORANGE, _DARK, _LIGHT = "0.95 0.42 0.05", "0.16 0.17 0.19", "0.75 0.76 0.78"


def _cylinder(radius: float, height: float, color: str) -> str:
    return (
        f"Shape {{ appearance Appearance {{ material Material {{ diffuseColor {color} "
        f"specularColor 0.2 0.2 0.2 shininess 0.4 }} }} "
        f"geometry Cylinder {{ radius {radius:.6g} height {height:.6g} }} }}\n"
    )


def _placed(position, rotation: Rotation, children: str, name: str = "") -> str:
    vector = rotation.as_rotvec()
    angle = float(numpy.linalg.norm(vector))
    axis = vector / angle if angle > 1e-12 else numpy.array([0.0, 0.0, 1.0])
    numbers = " ".join(f"{value:.9g}" for value in (*axis, angle))
    place = " ".join(f"{value:.9g}" for value in position)
    return (
        f"{name}Transform {{ translation {place} rotation {numbers} children [\n{children}] }}\n"
    )


def _bar(start, end, radius: float, color: str) -> str:
    """A cylinder between two points; those of VRML stand along Y."""
    start, end = numpy.array(start, float), numpy.array(end, float)
    length = float(numpy.linalg.norm(end - start))
    if length < 1e-6:
        return ""
    turn, _ = Rotation.align_vectors([(end - start) / length], [[0, 1, 0]])
    return _placed((start + end) / 2, turn, _cylinder(radius, length, color))


def picture(arm: Arm) -> str:
    """Return a VRML model whose FREECAD_AXIS nodes FreeCAD turns with the axes."""
    inner = ""
    for number in range(5, -1, -1):
        radius = THICKNESS[number] * arm.arms
        corner = numpy.array([0, 0, arm.offsets[number]])
        end = arm.links[number][:3, 3]
        shapes = ""
        if number == 0:
            foot = 1.5 * radius
            shapes += _bar((0, 0, 0), (0, 0, 0.35 * radius), foot, _DARK)
        elif number < 5:
            shapes += _bar((0, 0, -1.25 * radius), (0, 0, 1.25 * radius), 1.2 * radius, _DARK)
        if number == 5:
            flange = 0.25 * radius * (1 if corner[2] > 0 else -1)
            shapes += _bar((0, 0, 0), corner - (0, 0, flange), 0.8 * radius, _ORANGE)
            shapes += _bar(corner - (0, 0, flange), corner, 1.2 * radius, _LIGHT)
        else:
            shapes += _bar((0, 0, 0), corner, radius, _ORANGE)
            shapes += _bar(corner, end, radius, _ORANGE)
        if inner:
            turn = Rotation.from_matrix(arm.links[number][:3, :3])
            shapes += _placed(end, turn, inner)
        # FreeCAD turns the nodes about their Y axis, which has to be the axis of the robot.
        upright = Rotation.from_euler("x", 90 * arm.signs[number], degrees=True)
        zero = numpy.zeros(3)
        shapes = _placed(zero, upright.inv(), shapes)
        shapes = _placed(zero, Rotation.identity(), shapes, f"DEF FREECAD_AXIS{number + 1} ")
        inner = _placed(zero, upright, shapes)
    return "#VRML V2.0 utf8\n" + inner
