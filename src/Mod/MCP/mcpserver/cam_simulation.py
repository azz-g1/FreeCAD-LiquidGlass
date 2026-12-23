# SPDX-License-Identifier: LGPL-2.1-or-later

"""Cutting simulation for three axis milling, seen from above.

The stock is a grid of heights. Every move lowers the cells below the cutter to the
lowest height the cutter has over them on its way. Comparing the grid with the heights of
the finished part finds cuts into the part, rapid moves through material and what is left.

Limits
    * Only what can be seen from above is known: no undercuts and no side holes.
    * Details smaller than a cell are not found. For the findings the cutter is thinner by
      the tolerance, so that touching a wall exactly is no cut into it.
    * Clamps, the vise, the holder and the bending of the tool are not known.

This module needs numpy only. Lengths are in mm.
"""

import copy
import math
import re
import time

import numpy as np

# Less than this on the floor is no material: paths end a little above it.
_FOIL = 0.01
_ARC_ERROR = 0.01
_ARC_STEP = math.radians(20)
_SLOPE_SAMPLES = 17
_MOVE = re.compile(r"G0?([0-3])$")
_DRILL_CYCLES = ("G73", "G74", "G81", "G82", "G83", "G84", "G85", "G88", "G89")
# Commands that move nothing in a way the simulation would miss.
_WITHOUT_MOTION = re.compile(r"\(.*|M\d+|G0?4|G17|G21|G40|G43|G49|G5[4-9]|G80|G90|G9[4789]|[ST].*")


class SimulationError(Exception):
    """What cannot be simulated; ``code`` names the reason."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------------------
# Cutters


class Cutter:
    """The outline of a turning cutter: its height above the tip at each radius."""

    def __init__(self, kind: str, radius: float, **sizes):
        """``kind`` is flat, ball, bull (corner) or cone (tip, slope as dz/dr)."""
        self.kind = kind
        self.radius = radius
        self.corner = sizes.get("corner", 0.0)
        self.tip = sizes.get("tip", 0.0)
        self.slope = sizes.get("slope", 0.0)
        # Above this the tool does not cut; None if that does not matter.
        self.cutting_height = sizes.get("cutting_height")
        self.shank_radius = sizes.get("shank_radius", 0.0)
        self.reach = radius

    def thinner(self, by: float):
        """Return the same cutter with ``by`` taken off its side."""
        cutter = copy.copy(self)
        cutter.reach = max(self.radius - by, self.radius / 2)
        return cutter

    def height(self, distance):
        """Return the height above the tip at ``distance`` from the axis."""
        # Where the side of a thinner cutter is, the real one is further out.
        r = np.minimum(distance + (self.radius - self.reach), self.radius)
        if self.kind == "ball":
            return self.radius - np.sqrt(np.maximum(self.radius**2 - r**2, 0.0))
        if self.kind == "bull":
            out = np.maximum(r - (self.radius - self.corner), 0.0)
            return self.corner - np.sqrt(np.maximum(self.corner**2 - out**2, 0.0))
        if self.kind == "cone":
            return np.maximum(r - self.tip, 0.0) * self.slope
        return np.zeros_like(r)


# ---------------------------------------------------------------------------
# The grid


class Grid:
    """Square cells of the size ``cell`` over a rectangle."""

    def __init__(self, x_min, y_min, x_max, y_max, cell):
        self.cell = cell
        self.nx = max(1, math.ceil((x_max - x_min) / cell - 1e-9))
        self.ny = max(1, math.ceil((y_max - y_min) / cell - 1e-9))
        # The cells cover the rectangle evenly, also if it is no multiple of the cell.
        self.x = x_min + (x_max - x_min - self.nx * cell) / 2 + (np.arange(self.nx) + 0.5) * cell
        self.y = y_min + (y_max - y_min - self.ny * cell) / 2 + (np.arange(self.ny) + 0.5) * cell

    def window(self, x_low, x_high, y_low, y_high) -> tuple[slice, slice] | None:
        """Return the rows and columns with their centers in the rectangle."""
        left, right = np.searchsorted(self.x, (x_low, x_high + 1e-12))
        bottom, top = np.searchsorted(self.y, (y_low, y_high + 1e-12))
        if left >= right or bottom >= top:
            return None
        return slice(bottom, top), slice(left, right)

    def heights(self, points, facets):
        """Return the top of a triangle mesh in each cell, -inf where there is none."""
        result = np.full((self.ny, self.nx), -np.inf)
        points = np.asarray(points, dtype=float)
        facets = np.asarray(facets, dtype=int)
        if not len(facets):
            return result
        for a, b, c in points[facets]:
            area = (b[0] - a[0]) * (c[1] - a[1]) - (c[0] - a[0]) * (b[1] - a[1])
            if abs(area) < 1e-12:
                continue
            low, high = np.minimum(np.minimum(a, b), c), np.maximum(np.maximum(a, b), c)
            window = self.window(low[0], high[0], low[1], high[1])
            if window is None:
                continue
            x, y = self.x[window[1]] - a[0], self.y[window[0], None] - a[1]
            u = (x * (c[1] - a[1]) - y * (c[0] - a[0])) / area
            v = (y * (b[0] - a[0]) - x * (b[1] - a[1])) / area
            inside = (u >= -1e-9) & (v >= -1e-9) & (u + v <= 1 + 1e-9)
            z = np.where(inside, a[2] + u * (b[2] - a[2]) + v * (c[2] - a[2]), -np.inf)
            np.maximum(result[window], z, out=result[window])
        return result

    def place(self, index) -> list[float]:
        row, column = index
        return [round(float(self.x[column]), 3), round(float(self.y[row]), 3)]


def spread(start, allowed):
    """Return the cells of ``allowed`` that are connected with those of ``start``."""
    reached = start & allowed
    while True:
        grown = reached.copy()
        grown[1:] |= reached[:-1]
        grown[:-1] |= reached[1:]
        grown[:, 1:] |= reached[:, :-1]
        grown[:, :-1] |= reached[:, 1:]
        grown &= allowed
        if np.array_equal(grown, reached):
            return reached
        reached = grown


def without_thin(cells):
    """Return ``cells`` without lines of one or two cells and without single cells."""
    padded = np.pad(cells, 1)
    core = padded[1:-1, 1:-1].copy()
    for rows, columns in ((0, 1), (2, 1), (1, 0), (1, 2)):
        core &= padded[
            rows : rows + cells.shape[0],
            columns : columns + cells.shape[1],
        ]
    return core


# ---------------------------------------------------------------------------
# Paths


def _arc_points(start, end, center, clockwise: bool) -> list:
    """Return points on an arc in the XY plane, without its start. Helixes rise evenly."""
    radius = math.hypot(start[0] - center[0], start[1] - center[1])
    first = math.atan2(start[1] - center[1], start[0] - center[0])
    last = math.atan2(end[1] - center[1], end[0] - center[0])
    angle = (first - last if clockwise else last - first) % (2 * math.pi)
    if angle < 1e-7 or 2 * math.pi - angle < 1e-7:
        angle = 2 * math.pi
    step = _ARC_STEP
    if radius > _ARC_ERROR:
        step = min(step, 2 * math.acos(1 - _ARC_ERROR / radius))
    count = max(1, math.ceil(angle / step))
    points = []
    for number in range(1, count):
        part = number / count
        turned = first + (-angle if clockwise else angle) * part
        points.append(
            (
                center[0] + radius * math.cos(turned),
                center[1] + radius * math.sin(turned),
                start[2] + (end[2] - start[2]) * part,
            )
        )
    return [*points, end]


def moves(commands, position=(None, None, None)):
    """Yield ``(number, rapid, start, end)`` for each straight piece of a path.

    ``commands`` are ``(name, parameters, retract to R)``. The coordinates are None until
    the path says where the tool is.
    """
    x, y, z = position
    for number, (name, parameters, to_r) in enumerate(commands):
        if any(axis in parameters for axis in "ABCUVW"):
            raise SimulationError("NOT_THREE_AXIS", f"command {number} ({name}) turns the tool")
        target = (parameters.get("X", x), parameters.get("Y", y), parameters.get("Z", z))
        move = _MOVE.match(name)
        if move and move[1] in "01":
            yield number, move[1] == "0", (x, y, z), target
        elif move:
            if parameters.get("K") and abs(parameters["K"]) > 1e-9:
                raise SimulationError("UNSUPPORTED_COMMAND", f"command {number} is no arc in XY")
            if None in (x, y, z):
                raise SimulationError("NO_POSITION", f"command {number} is an arc from nowhere")
            center = (x + parameters.get("I", 0.0), y + parameters.get("J", 0.0))
            start = (x, y, z)
            for point in _arc_points(start, target, center, move[1] == "2"):
                yield number, False, start, point
                start = point
        elif name in _DRILL_CYCLES:
            if z is None:
                raise SimulationError("NO_POSITION", f"command {number} drills from nowhere")
            above = max(z, parameters["R"])
            back = parameters["R"] if to_r else above
            hole = target[:2]
            yield number, True, (x, y, z), (*hole, above)
            yield number, True, (*hole, above), (*hole, parameters["R"])
            yield number, False, (*hole, parameters["R"]), (*hole, target[2])
            target = (*hole, back)
        elif not _WITHOUT_MOTION.fullmatch(name):
            raise SimulationError(
                "UNSUPPORTED_COMMAND", f"command {number} ({name}) cannot be simulated"
            )
        else:
            continue
        x, y, z = target


# ---------------------------------------------------------------------------
# Cutting


class Simulation:
    """Stock that is cut by one operation after the other."""

    def __init__(self, grid: Grid, stock, part, floors: tuple, tolerance: float, seconds: float):
        """``stock`` and ``part`` are heights on ``grid``, ``floors`` the lowest z of both."""
        self.grid = grid
        self.floor, self.part_floor = floors
        self.part = part
        self.stock = stock
        self.height = stock.copy()
        # The same, cut with thinner cutters: what is missing here was cut for certain.
        self.certain = stock.copy()
        self.tolerance = tolerance
        self.damaged = np.zeros(stock.shape, dtype=bool)
        self.position = (None, None, None)
        self._cutter = None
        self._taken = 0.0
        self._ends = time.monotonic() + seconds

    def run(self, commands, cutter: Cutter, wanted_depth: float = 0.0) -> dict:
        """Cut with one operation and return what happened.

        Down to ``wanted_depth`` a cut into the part is no finding, as when engraving.
        """
        if cutter is not self._cutter:
            self.position = (None, None, None)  # it was changed somewhere else
            self._cutter = cutter
        grid = self.grid
        before = self.height.copy()
        depth = 0.0
        lowest = math.inf
        lengths = {True: 0.0, False: 0.0}
        rapid_hits = {}
        too_deep = {}
        shank_hits = {}
        heavy = {}
        taken = travelled = reached = 0.0
        thin = cutter.thinner(self.tolerance)
        shank = None
        if cutter.cutting_height is not None and cutter.shank_radius > cutter.radius + 1e-6:
            shank = Cutter("flat", cutter.shank_radius).thinner(self.tolerance)
        for count, (number, rapid, start, end) in enumerate(moves(commands, self.position)):
            if count % 64 == 0 and time.monotonic() > self._ends:
                raise SimulationError(
                    "TOO_SLOW", "the simulation takes too long; use a larger resolution"
                )
            self.position = end
            if end[2] is None:
                raise SimulationError(
                    "NO_POSITION", f"command {number} moves before the height is known"
                )
            if None in end:
                continue  # only up or down, and nobody knows where yet
            if None in start:
                start = end
            lowest = min(lowest, end[2])
            lengths[rapid] += math.dist(start, end)
            deepest, place, above_tip = self._sweep(start, end, thin, self.height, self.certain)
            self._taken = 0.0
            self._sweep(start, end, cutter, self.height, self.height)
            if not rapid and math.dist(start[:2], end[:2]) > 0.05 * abs(end[2] - start[2]):
                taken, travelled = taken + self._taken, travelled + math.dist(start, end)
                reached = max(reached, deepest)
            if rapid or travelled >= cutter.radius:
                # Too much is a full slot as deep as the diameter, or half as much if deeper.
                square = 4 * cutter.radius**2
                limit = square / 2 if reached > 2 * cutter.radius else square
                if travelled and taken / travelled > limit:
                    _worst(heavy, number, taken / travelled, place)
                taken = travelled = reached = 0.0
            if rapid and deepest > self.tolerance:
                _worst(rapid_hits, number, deepest, place)
            elif not rapid:
                depth = max(depth, deepest)
                limit = cutter.cutting_height
                if limit is not None and above_tip > limit + self.tolerance:
                    _worst(too_deep, number, above_tip, place)
            if shank is not None:
                raised = [(*p[:2], p[2] + cutter.cutting_height) for p in (start, end)]
                hit, place, _ = self._sweep(*raised, shank, self.height)
                if hit > self.tolerance:
                    _worst(shank_hits, number, hit, place)
        removed = before - self.height
        removed[~np.isfinite(removed)] = 0.0
        result = {
            "removed_volume": float(removed.sum()) * grid.cell**2,
            "deepest_cut": depth,
            "lowest_z": lowest if math.isfinite(lowest) else None,
            "cutting_length": lengths[False],
            "rapid_length": lengths[True],
        }
        findings = []
        gouge = self._gouge()
        if gouge and gouge["depth"] > wanted_depth + self.tolerance:
            findings.append(gouge)
        elif gouge:
            result["cut_into_part_on_purpose"] = gouge["depth"]
        for kind, hits in (
            ("rapid_through_material", rapid_hits),
            ("deeper_than_cutting_edge", too_deep),
            ("shank_hits_material", shank_hits),
            ("too_much_at_once", heavy),
        ):
            if hits:
                number, (amount, place) = max(hits.items(), key=lambda item: item[1][0])
                findings.append(
                    {
                        "type": kind,
                        "section" if hits is heavy else "depth": round(amount, 3),
                        "position": self.grid.place(place) if place else None,
                        "command": number,
                        "count": len(hits),
                    }
                )
        return {**result, "findings": findings}

    def _sweep(self, start, end, cutter: Cutter, heights, cut=None):
        """Move the cutter; return the deepest cut, its cell and the material above the tip.

        They are measured in ``heights``; what the cutter takes away is taken from ``cut``.
        """
        across, along = end[0] - start[0], end[1] - start[1]
        reach = cutter.reach
        # The box around a slanted move is mostly empty: go in short pieces.
        pieces = math.ceil(min(abs(across), abs(along)) / (4 * reach + 20 * self.grid.cell))
        if pieces > 1:
            result = (0.0, None, 0.0)
            points = [
                tuple(a + (b - a) * part / pieces for a, b in zip(start, end))
                for part in range(pieces + 1)
            ]
            for first, second in zip(points, points[1:]):
                deepest, place, above = self._sweep_piece(first, second, cutter, heights, cut)
                worst = max((deepest, place), result[:2], key=lambda item: item[0])
                result = (*worst, max(above, result[2]))
            return result
        return self._sweep_piece(start, end, cutter, heights, cut)

    def _sweep_piece(self, start, end, cutter: Cutter, heights, cut):
        nothing = (0.0, None, 0.0)
        reach = cutter.reach
        window = self.grid.window(
            min(start[0], end[0]) - reach,
            max(start[0], end[0]) + reach,
            min(start[1], end[1]) - reach,
            max(start[1], end[1]) + reach,
        )
        if window is None:
            return nothing
        height = heights[window]
        low = min(start[2], end[2])
        target = None if cut is None else cut[window]
        # The material that is there for certain is never lower than the other.
        if (height if target is None else target).max() <= low:
            return nothing
        x = self.grid.x[window[1]] - start[0]
        y = self.grid.y[window[0], None] - start[1]
        across, along = end[0] - start[0], end[1] - start[1]
        length = math.hypot(across, along)
        if length < 1e-9:
            distance = np.sqrt(x * x + y * y)
            z = low + cutter.height(distance)
            inside = distance <= reach
        else:
            on_line = (x * across + y * along) / length
            aside = np.abs(x * along - y * across) / length
            rise = (end[2] - start[2]) / length
            if abs(rise) < 1e-9:
                distance = np.hypot(aside, on_line - np.clip(on_line, 0.0, length))
                z = low + cutter.height(distance)
                inside = distance <= reach
            else:
                samples = min(_SLOPE_SAMPLES, 2 + math.ceil(2 * length / self.grid.cell))
                z, inside = self._slope(on_line, aside, length, start[2], rise, cutter, samples)
        # Below the stock there is nothing to cut.
        z = np.maximum(z, self.floor)
        if cut is heights:
            lower = inside & (target > z)
            self._taken += float((target - z)[lower].sum()) * self.grid.cell**2
            np.copyto(target, z, where=lower)
            return nothing
        if target is not None:
            np.copyto(target, z, where=inside & (target > z))
        cuts = np.where(inside, height - z, 0.0)
        deepest = float(cuts.max())
        if deepest <= 1e-9:
            return nothing
        index = np.unravel_index(int(cuts.argmax()), cuts.shape)
        place = (index[0] + window[0].start, index[1] + window[1].start)
        above = float(np.where(cuts > self.tolerance, height, -np.inf).max()) - low
        return deepest, place, max(above, 0.0)

    @staticmethod
    def _slope(on_line, aside, length: float, z_start, rise, cutter: Cutter, samples: int):
        """Return the lowest height over each cell of a move that rises or falls."""
        reach = cutter.reach
        half = np.sqrt(np.maximum(reach**2 - aside**2, 0.0))
        first = np.clip(on_line - half, 0.0, length)
        last = np.clip(on_line + half, 0.0, length)
        inside = (aside <= reach) & (on_line + half >= 0) & (on_line - half <= length)
        if cutter.kind == "flat":
            return z_start + rise * (first if rise > 0 else last), inside
        z = np.full(np.broadcast(on_line, aside).shape, np.inf)
        places = [first + (last - first) * part for part in np.linspace(0.0, 1.0, samples)]
        # Where the flat middle ends, and where the slope of a cone touches.
        middle = cutter.radius - cutter.corner if cutter.kind == "bull" else cutter.tip
        edge = np.sqrt(np.maximum((middle - cutter.radius + reach) ** 2 - aside**2, 0.0))
        offsets = [edge, -edge]
        if cutter.slope > abs(rise):
            offsets.append(-rise * aside / math.sqrt(cutter.slope**2 - rise**2))
        places.extend(np.clip(on_line + offset, first, last) for offset in offsets)
        for at in places:
            distance = np.hypot(aside, on_line - at)
            np.minimum(z, z_start + rise * at + cutter.height(distance), out=z)
        return z, inside

    def _gouge(self) -> dict | None:
        """Return the new cuts into the part, if there are any."""
        into = np.where(np.isfinite(self.part), self.part - self.certain, 0.0)
        cells = (into > self.tolerance) & ~self.damaged
        if not cells.any():
            return None
        self.damaged |= cells
        into[~cells] = 0.0
        place = np.unravel_index(int(into.argmax()), into.shape)
        return {
            "type": "cut_into_part",
            "depth": round(float(into.max()), 3),
            "area": round(float(cells.sum()) * self.grid.cell**2, 3),
            "position": self.grid.place(place),
        }

    def remaining(self) -> dict:
        """Return what is left on the part and in its through openings."""
        cell_area = self.grid.cell**2
        is_part = np.isfinite(self.part)
        left = np.where(is_part, self.height - self.part, 0.0)
        thick = without_thin(is_part & (left > self.tolerance))
        result = {"on_part": None, "uncut_openings": None}
        if thick.any():
            left[~thick] = 0.0
            place = np.unravel_index(int(left.argmax()), left.shape)
            result["on_part"] = {
                "highest": round(float(left.max()), 3),
                "position": self.grid.place(place),
                "area": round(float(thick.sum()) * cell_area, 3),
                "volume": round(float(left.sum()) * cell_area, 3),
            }
        border = np.zeros(is_part.shape, dtype=bool)
        border[[0, -1]] = border[:, [0, -1]] = True
        outside = spread(border, ~is_part)
        filled = self.height > self.part_floor + self.tolerance
        closed = without_thin(~is_part & ~outside & filled)
        if closed.any():
            highest = np.where(closed, self.height, -np.inf)
            place = np.unravel_index(int(highest.argmax()), closed.shape)
            result["uncut_openings"] = {
                "area": round(float(closed.sum()) * cell_area, 3),
                "position": self.grid.place(place),
            }
        material = self.height > self.floor + _FOIL
        around = outside & (self.stock > self.floor)
        result["stock_around_part"] = bool((around & material).any())
        # Nothing connects the part with the edge of the stock.
        result["part_cut_free"] = bool(
            around.any() and not (spread(border, material) & is_part).any()
        )
        return result

    def surface(self, largest: int) -> tuple:
        """Return points and triangles of the cut stock, with at most ``largest`` cells a side."""
        step = max(1, math.ceil(max(self.height.shape) / largest))
        height = np.pad(self.height[::step, ::step], 1, constant_values=-np.inf)
        size = self.grid.cell * step
        x = self.grid.x[0] + (np.arange(height.shape[1]) - 1) * size
        y = self.grid.y[0] + (np.arange(height.shape[0]) - 1) * size
        z = np.maximum(height, self.floor)
        points = np.stack([*np.meshgrid(x, y), z], axis=-1).reshape(-1, 3)
        above = z > self.floor + _FOIL
        used = above[:-1, :-1] | above[1:, :-1] | above[:-1, 1:] | above[1:, 1:]
        number = np.arange(height.size).reshape(height.shape)
        a, b = number[:-1, :-1][used], number[:-1, 1:][used]
        c, d = number[1:, 1:][used], number[1:, :-1][used]
        facets = np.concatenate([np.stack([a, b, c], 1), np.stack([a, c, d], 1)])
        kept, facets = np.unique(facets, return_inverse=True)
        return points[kept], facets.reshape(-1, 3)


def _worst(hits: dict, number: int, amount: float, place) -> None:
    """Keep the worst value for each command."""
    if number not in hits or hits[number][0] < amount:
        hits[number] = (amount, place)
