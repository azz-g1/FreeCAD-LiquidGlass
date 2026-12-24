# SPDX-License-Identifier: LGPL-2.1-or-later

"""MCP tools for the BIM workbench: buildings of levels, walls, openings, slabs, roofs, rooms.

Everything lies on a level: points are [x, y] in the plan, and the height comes from the
level. What the tools make follows it, so a level can be moved or made higher later. The
workbench does not mind a window that hangs over the end of its wall or a roof that shoots
over the house, so the result of every tool is measured and taken back if it is wrong.
"""

import math

import Arch
import ArchWindowPresets
import Draft
import FreeCAD
import Part

from mcpserver import guards, protocol
from mcpserver.guards import GuardError
from mcpserver.tools_document import get_document, get_object
from mcpserver.tools_draft import _drafting
from mcpserver.tools_part import (
    _ALLOW_CLEAR_REDO,
    _DOCUMENT,
    _LABEL,
    _LENGTH,
    _choice,
    _flag,
    _mutate,
    _names,
    _recompute,
    _schema,
    _shape_info,
    _string,
    _token,
)

_UP = FreeCAD.Vector(0, 0, 1)
_BUILDING = "Building"
_LEVEL = "Building Storey"
_HEADROOM = 2000.0
_MAX_ELEMENTS = 200
_MAX_STEPS = 100
_WINDOWS = {
    "window_fixed": "Fixed",
    "window_casement": "Open 1-pane",
    "window_double": "Open 2-pane",
    "window_sash": "Sash 2-pane",
    "window_sliding": "Sliding 2-pane",
    "window_sliding_4": "Sliding 4-pane",
    "window_awning": "Awning",
    "door": "Simple door",
    "door_sliding": "Sliding door",
    "door_glass": "Glass door",
    "opening": "Opening only",
}
# Where the wall is, seen along its line: FreeCAD's Align names the other side.
_ALIGN = {"center": "Center", "left": "Right", "right": "Left"}
_SIDES = ("center", "inside", "outside", "left", "right")
_ROOFS = ("hip", "gable", "shed")


# ---------------------------------------------------------------------------
# Finding things


def _ifc(obj) -> str:
    return getattr(obj, "IfcType", "") if hasattr(obj, "IfcType") else ""


def _levels(document) -> list:
    levels = [obj for obj in document.Objects if _ifc(obj) == _LEVEL and hasattr(obj, "Group")]
    return sorted(levels, key=_elevation)


def _elevation(level) -> float:
    return level.Placement.Base.z


def _level(document, arguments: dict):
    levels = _levels(document)
    if "level" in arguments:
        level = get_object(document, arguments["level"])
        if level not in levels:
            raise GuardError("NOT_A_LEVEL", f"{level.Name} is no level of a building")
        return level
    if len(levels) != 1:
        names = ", ".join(f"{level.Name} ({level.Label})" for level in levels)
        raise GuardError(
            "LEVEL_REQUIRED",
            f"pass level, one of: {names}" if names else "make levels with bim_create_building",
        )
    return levels[0]


def _contents(level) -> list:
    """Return the building elements of a level, with those in groups."""
    found = []
    for obj in level.Group:
        if obj.isDerivedFrom("App::DocumentObjectGroup"):
            found.extend(_contents(obj))
        else:
            found.append(obj)
    return found


def _kind(obj) -> str:
    return Draft.get_type(obj)


def _wall(document, name: str):
    wall = get_object(document, name)
    if _kind(wall) != "Wall":
        raise GuardError("NOT_A_WALL", f"{wall.Name} is no wall")
    if wall.Shape.isNull() or not wall.Shape.Solids:
        raise GuardError("NULL_SHAPE", f"{wall.Name} has no shape")
    return wall


def _openings(wall) -> list:
    return [obj for obj in wall.InList if wall in getattr(obj, "Hosts", [])]


# ---------------------------------------------------------------------------
# Lines in the plan


def _corners(points: list, z: float, closed: bool, what: str = "the outline") -> list:
    corners = [FreeCAD.Vector(x, y, z) for x, y in points]
    if closed and len(corners) > 1 and corners[0].isEqual(corners[-1], 1e-6):
        corners.pop()
    if len(corners) < (3 if closed else 2):
        raise GuardError("INVALID_ARGUMENT", f"{what} needs more points")
    following = corners[1:] + (corners[:1] if closed else [])
    if any(a.isEqual(b, 1e-3) for a, b in zip(corners, following)):
        raise GuardError("INVALID_ARGUMENT", f"{what} has the same point twice in a row")
    lines = [Part.makeLine(a, b) for a, b in zip(corners, following)]
    for i, line in enumerate(lines):
        for j in range(i + 1, len(lines)):
            neighbours = j == i + 1 or (closed and i == 0 and j == len(lines) - 1)
            if neighbours:
                a, b = line.tangentAt(0), lines[j].tangentAt(0)
                if a.getAngle(b) > math.pi - 1e-6:
                    raise GuardError("INVALID_ARGUMENT", f"{what} runs back over itself")
            elif line.distToShape(lines[j])[0] < 1e-6:
                raise GuardError("INVALID_ARGUMENT", f"{what} crosses or touches itself")
    return corners


def _turns_left(corners: list) -> bool:
    """Whether a closed outline runs against the clock."""
    pairs = zip(corners, corners[1:] + corners[:1])
    return sum(a.x * b.y - b.x * a.y for a, b in pairs) > 0


def _face(corners: list):
    return Part.Face(Part.makePolygon([*corners, corners[0]]))


def _plan(vector) -> list[float]:
    return [round(vector.x, 3), round(vector.y, 3)]


def _line(corners: list, closed: bool):
    line = Draft.make_wire(corners, closed=closed, face=False)
    # The shape is wanted now, by what is built on it.
    line.recompute()
    return line


# ---------------------------------------------------------------------------
# Making things


def _build(arguments: dict, document, tool: str, level, make, check) -> dict:
    """Add the elements that ``make()`` returns to a level, as one undo step.

    ``check(elements)`` can refuse the result; what it returns is added to the answer.
    """

    def change():
        invalid_before = guards.invalid_objects(document)
        before = set(document.Objects)
        with _drafting(document):
            elements = make()
            for number, element in enumerate(elements, 1):
                if "label" in arguments:
                    several = len(elements) > 1
                    element.Label = arguments["label"] + (f" {number}" if several else "")
        # In the window Draft puts its lines into the level that the user works in. They
        # belong to the element made of them and would be moved twice there.
        for obj in document.Objects:
            if obj not in before and obj not in elements:
                for group in obj.InList:
                    if _ifc(group) in (_LEVEL, _BUILDING) and obj in group.Group:
                        group.removeObject(obj)
        for element in elements:
            if not getattr(element, "Hosts", None) and element not in level.Group:
                level.addObject(element)
        created = {obj.Name for obj in document.Objects if obj not in before}
        count = _recompute(document, invalid_before, created)
        for obj in document.Objects:
            if obj.Name in created and obj not in elements and hasattr(obj, "Shape"):
                if obj.Shape.isNull() or not obj.Shape.Solids:
                    obj.Visibility = False
        for element in elements:
            shape = element.Shape
            if (shape.isNull() or not shape.Solids) and _ifc(element) != "Opening Element":
                raise GuardError("EMPTY_SHAPE", f"{element.Label} has no solid shape")
            if not shape.isNull() and not shape.isValid():
                raise GuardError("INVALID_SHAPE", f"{element.Label} is not valid")
        found = check(elements)
        document.recompute()
        return elements, count, found, _token(document, elements[0])

    (elements, count, found, token), summary = _mutate(arguments, document, tool, change)
    first = elements[0]
    return {
        "document": document.Name,
        "object": first.Name,
        **({"objects": [obj.Name for obj in elements]} if len(elements) > 1 else {}),
        "label": first.Label,
        "ifc_type": _ifc(first),
        "level": level.Name if level else None,
        **(_shape_info(first) if not first.Shape.isNull() else {}),
        **found,
        "state_token": token,
        "units": _UNITS,
        **summary,
        "recompute_count": count,
    }


_UNITS = {"length": "mm", "angle": "deg", "area": "m2", "volume": "mm3"}


def _bim_create_building(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    building = None
    if "building" in arguments:
        building = get_object(document, arguments["building"])
        if _ifc(building) != _BUILDING:
            raise GuardError("NOT_A_BUILDING", f"{building.Name} is no building")
    elevation = arguments.get("elevation")
    if elevation is None:
        elevation = 0.0
        if building:
            tops = [_elevation(obj) + obj.Height.Value for obj in building.Group if _is_level(obj)]
            elevation = max(tops, default=0.0)
            if tops:
                elevation += arguments["levels"][0].get("floor_thickness", 0)

    def change():
        nonlocal building
        invalid_before = guards.invalid_objects(document)
        made = []
        with _drafting(document):
            if building is None:
                building = Arch.makeBuilding(name=arguments.get("label", "Building"))
                site = Arch.makeSite(name=arguments.get("site", "Site"))
                site.addObject(building)
                made += [building, site]
            z = float(elevation)
            levels = []
            for number, wanted in enumerate(arguments["levels"]):
                if number:
                    z += wanted.get("floor_thickness", 0)
                level = Arch.makeFloor(name=wanted["label"])
                building.addObject(level)
                level.Height = float(wanted["height"])
                level.Placement.Base.z = z
                z += wanted["height"]
                levels.append(level)
        _recompute(document, invalid_before, {obj.Name for obj in made + levels})
        return levels

    levels, summary = _mutate(arguments, document, "bim_create_building", change)
    return {
        "document": document.Name,
        "building": building.Name,
        "levels": [_level_entry(level) for level in levels],
        "units": _UNITS,
        **summary,
    }


def _is_level(obj) -> bool:
    return _ifc(obj) == _LEVEL


def _level_entry(level) -> dict:
    return {
        "level": level.Name,
        "label": level.Label,
        "elevation": round(_elevation(level), 3),
        "height": level.Height.Value,
    }


def _height(arguments: dict, level) -> float:
    """Return the height of an element, 0 to follow that of the level."""
    if "height" in arguments:
        return float(arguments["height"])
    if not level.Height.Value:
        raise GuardError("INVALID_ARGUMENT", f"{level.Label} has no height; pass height")
    return 0.0


def _bim_add_wall(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    level = _level(document, arguments)
    closed, side = arguments.get("closed", False), arguments.get("side", "center")
    corners = _corners(arguments["points"], _elevation(level), closed, "the wall")
    if side in ("inside", "outside"):
        if not closed:
            raise GuardError("INVALID_ARGUMENT", f"side {side} needs closed=true")
        side = "left" if (side == "inside") == _turns_left(corners) else "right"
    height, thickness = _height(arguments, level), float(arguments["thickness"])
    shortest = min(a.distanceToPoint(b) for a, b in zip(corners, corners[1:]))
    if thickness >= shortest:
        raise GuardError("INVALID_ARGUMENT", "a part of the wall is shorter than it is thick")

    def make():
        line = _line(corners, closed)
        wall = Arch.makeWall(line, width=thickness, height=1000, align=_ALIGN[side])
        wall.Height = height
        return [wall]

    def check(elements) -> dict:
        (wall,) = elements
        if len(wall.Shape.Solids) != 1:
            raise GuardError("INVALID_SHAPE", "the wall falls into pieces")
        return {
            "length": sum(edge.Length for edge in wall.Base.Shape.Edges),
            "follows_level_height": not height,
            "overlaps": _overlaps(wall, _walls(level)),
        }

    return _build(arguments, document, "bim_add_wall", level, make, check)


def _walls(level) -> list:
    return [obj for obj in _contents(level) if _kind(obj) == "Wall" and obj.Shape.Solids]


def _overlaps(wall, others: list) -> list:
    found = []
    for other in others:
        if other != wall and wall.Shape.BoundBox.intersect(other.Shape.BoundBox):
            volume = wall.Shape.common(other.Shape).Volume
            if volume > 1e-4 * min(wall.Shape.Volume, other.Shape.Volume):
                found.append({"object": other.Name, "volume": volume})
    return found


def _bim_add_opening(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    wall = _wall(document, arguments["wall"])
    kind = arguments["type"]
    width, height = float(arguments["width"]), float(arguments["height"])
    sill = float(arguments.get("sill", 900 if kind.startswith("window") else 0))
    if wall.Base is None or not hasattr(wall.Base, "Shape"):
        raise GuardError("UNSUPPORTED_OBJECT", f"{wall.Name} has no line that it stands on")
    line = wall.Base.Shape.copy()
    line.Placement = wall.Placement * line.Placement
    edges = [edge for edge in line.Edges if isinstance(edge.Curve, Part.Line)]
    if not edges:
        raise GuardError("UNSUPPORTED_OBJECT", f"{wall.Name} has no straight part")
    bottom = min(vertex.Z for vertex in line.Vertexes)
    at = FreeCAD.Vector(*arguments["at"], bottom)
    edge = min(edges, key=lambda edge: edge.distToShape(Part.Vertex(at))[0])
    first, last = (vertex.Point for vertex in edge.Vertexes)
    along = (last - first).normalize()
    left = _UP.cross(along)
    middle = first + along * (at - first).dot(along)
    limit = 1.5 * wall.Width.Value + 1
    if edge.distToShape(Part.Vertex(at))[0] > limit:
        raise GuardError(
            "NOT_ON_WALL",
            f"at is far from {wall.Name}; its nearest place is {_plan(middle)}",
            {"nearest": _plan(middle)},
        )
    before = wall.Shape.copy()
    probe = middle + _UP * (sill + height / 2)
    reach = left * (2 * limit)
    pieces = Part.makeLine(probe - reach, probe + reach).common(before).Edges
    pieces = [piece for piece in pieces if piece.distToShape(Part.Vertex(probe))[0] < 1e-3]
    if len(pieces) != 1:
        raise GuardError("NO_WALL_THERE", "there is no wall at this place, or an opening already")
    offsets = sorted((vertex.Point - probe).dot(left) for vertex in pieces[0].Vertexes)
    thickness = offsets[1] - offsets[0]
    depth = min(100.0, thickness)

    # The hole must lie in the wall with some of it left at both sides.
    def block(more: float):
        origin = middle - along * (width / 2) + left * (offsets[0] - more) + _UP * sill
        box = Part.makeBox(width, thickness + 2 * more, height)
        turn = FreeCAD.Rotation(along, left, _UP, "XYZ")
        box.Placement = FreeCAD.Placement(origin, turn)
        return box

    size = width * height * thickness
    if abs(block(0).common(before).Volume - size) > 1e-5 * size:
        raise GuardError(
            "DOES_NOT_FIT",
            "the opening goes beyond the wall, a corner of it, or into another opening",
            _room_for(before, probe, along, wall, height),
        )
    if block(20).common(before).Volume - size > 1e-5 * size:
        raise GuardError(
            "DOES_NOT_FIT",
            "the opening cuts into the wall around the corner",
            _room_for(before, probe, along, wall, height),
        )
    flip = arguments.get("flip", False)
    way = -along if flip else along
    inset = offsets[0] + (thickness + depth if flip else thickness - depth) / 2
    origin = middle - way * (width / 2) + left * inset + _UP * sill
    turn = FreeCAD.Rotation(way, _UP, way.cross(_UP), "XYZ")

    def make():
        opening = ArchWindowPresets.makeWindowPreset(
            _WINDOWS[kind],
            *(width, height, 50, 50, 50, depth, 0.6 * depth, 0, 0),
            FreeCAD.Placement(origin, turn),
        )
        if opening is None:
            raise GuardError("INVALID_ARGUMENT", "the opening is too small for its frame")
        opening.Hosts = [wall]
        return [opening]

    def check(elements) -> dict:
        cut = before.Volume - wall.Shape.Volume
        if abs(cut - size) > 1e-4 * size or not wall.Shape.isValid():
            raise GuardError(
                "DOES_NOT_FIT", f"the wall lost {cut:.4g} mm3 instead of {size:.4g} mm3"
            )
        return {
            "wall": wall.Name,
            "center": _plan(middle),
            "from_ends": [
                round((middle - first).Length - width / 2, 3),
                round((last - middle).Length - width / 2, 3),
            ],
            "sill": sill,
        }

    hosts = [level for level in _levels(document) if wall in _contents(level)]
    level = hosts[0] if hosts else None
    return _build(arguments, document, "bim_add_opening", level, make, check)


def _room_for(shape, probe, along, wall, height: float) -> dict:
    """Say how much free wall there is around a place."""
    reach = along * shape.BoundBox.DiagonalLength
    pieces = Part.makeLine(probe - reach, probe + reach).common(shape).Edges
    pieces = [piece for piece in pieces if piece.distToShape(Part.Vertex(probe))[0] < 1e-3]
    details = {"wall_top_above_its_foot": round(shape.BoundBox.ZLength, 3)}
    if pieces:
        ends = sorted((v.Point for v in pieces[0].Vertexes), key=lambda point: point.dot(along))
        details["wall_there_from"], details["to"] = map(_plan, ends)
    return details


def _bim_add_slab(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    level = _level(document, arguments)
    thickness = float(arguments["thickness"])
    z = _elevation(level) + float(arguments.get("top", 0))
    outline = _corners(arguments["points"], z, True)
    holes = [_corners(hole, z, True, "a hole") for hole in arguments.get("holes", [])]
    area = _face(outline).Area
    for index, hole in enumerate(holes):
        face = _face(hole)
        if abs(_face(outline).common(face).Area - face.Area) > 1e-6 * face.Area:
            raise GuardError("INVALID_ARGUMENT", "a hole goes beyond the slab")
        if any(_face(other).common(face).Area > 1e-3 for other in holes[:index]):
            raise GuardError("INVALID_ARGUMENT", "two holes overlap")
        area -= face.Area

    def make():
        base = _line(outline, True)
        if holes:
            face = document.addObject("Part::Face", "SlabOutline")
            face.Sources = [base, *(_line(hole, True) for hole in holes)]
            face.FaceMakerClass = "Part::FaceMakerBullseye"
            face.Visibility = False
            face.recompute()
            base = face
        slab = Arch.makeStructure(base, height=thickness, name="Slab")
        slab.IfcType = "Slab"
        slab.Label = "Slab"
        slab.Normal = -_UP
        return [slab]

    def check(elements) -> dict:
        volume = elements[0].Shape.Volume
        if abs(volume - area * thickness) > 1e-5 * volume:
            raise GuardError("INVALID_SHAPE", "the slab has not the size of its outline")
        return {"area": round(area / 1e6, 4)}

    return _build(arguments, document, "bim_add_slab", level, make, check)


def _bim_add_columns(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    level = _level(document, arguments)
    height, z = _height(arguments, level), _elevation(level)
    if ("size" in arguments) == ("diameter" in arguments):
        raise GuardError("INVALID_ARGUMENT", "pass either size or diameter")
    turn = FreeCAD.Rotation(_UP, float(arguments.get("rotation", 0)))
    places = [FreeCAD.Vector(x, y, z) for x, y in arguments["at"]]
    if any(a.isEqual(b, 1) for i, a in enumerate(places) for b in places[:i]):
        raise GuardError("INVALID_ARGUMENT", "two columns are at the same place")

    def make():
        columns = []
        for place in places:
            if "diameter" in arguments:
                radius = float(arguments["diameter"]) / 2
                circle = Draft.make_circle(radius, FreeCAD.Placement(place, turn), True)
                circle.recompute()
                column = Arch.makeStructure(circle, height=1000)
            else:
                length, width = map(float, arguments["size"])
                column = Arch.makeStructure(length=length, width=width, height=1000)
                column.Placement = FreeCAD.Placement(place, turn)
            column.IfcType = "Column"
            column.Label = "Column"
            column.Height = height
            columns.append(column)
        return columns

    def check(elements) -> dict:
        return {"count": len(elements), "follows_level_height": not height}

    return _build(arguments, document, "bim_add_columns", level, make, check)


def _bim_add_beam(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    level = _level(document, arguments)
    width, height = map(float, arguments["size"])
    top = _elevation(level) + float(arguments.get("top", level.Height.Value))
    start, end = _corners([arguments["start"], arguments["end"]], top - height / 2, False)
    along = end - start

    def make():
        beam = Arch.makeStructure(length=along.Length, width=width, height=height)
        turn = FreeCAD.Rotation(FreeCAD.Vector(1, 0, 0), along)
        beam.Placement = FreeCAD.Placement(start, turn)
        beam.IfcType = "Beam"
        beam.Label = "Beam"
        return [beam]

    def check(elements) -> dict:
        return {"length": along.Length, "underside_above_level": top - height - _elevation(level)}

    return _build(arguments, document, "bim_add_beam", level, make, check)


# ---------------------------------------------------------------------------
# Roofs and stairs


def _slopes(kind: str, corners: list, angle: float, arguments: dict) -> list:
    """Return the slope of the roof at each side of the outline, 90 for a gable."""
    if kind == "hip":
        return [angle] * len(corners)
    if len(corners) != 4:
        raise GuardError(
            "INVALID_ARGUMENT", f"{kind} needs an outline of 4 sides; pass angles for this one"
        )
    sides = [b - a for a, b in zip(corners, corners[1:] + corners[:1])]
    if kind == "gable":
        long = 0 if sides[0].Length + sides[2].Length >= sides[1].Length + sides[3].Length else 1
        return [angle if number % 2 == long else 90.0 for number in range(4)]
    if "low_side" not in arguments:
        raise GuardError("INVALID_ARGUMENT", "shed needs low_side, a point near its lowest side")
    low = FreeCAD.Vector(*arguments["low_side"], corners[0].z)
    middles = [a + side / 2 for a, side in zip(corners, sides)]
    nearest = min(range(4), key=lambda number: middles[number].distanceToPoint(low))
    return [angle if number == nearest else 90.0 for number in range(4)]


def _bim_add_roof(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    level = _level(document, arguments)
    z = _elevation(level) + float(arguments.get("height", level.Height.Value))
    corners = _corners(arguments["points"], z, True)
    angle = float(arguments.get("angle", 30))
    if "angles" in arguments:
        if "type" in arguments or "angle" in arguments:
            raise GuardError("INVALID_ARGUMENT", "pass either angles or type and angle")
        if len(arguments["angles"]) != len(corners):
            raise GuardError("INVALID_ARGUMENT", f"angles needs {len(corners)} values")
        slopes = [float(value) or 90.0 for value in arguments["angles"]]
    else:
        slopes = _slopes(arguments.get("type", "hip"), corners, angle, arguments)
    if not _turns_left(corners):
        corners, slopes = [corners[0], *corners[:0:-1]], slopes[::-1]
    sloped = [number for number, value in enumerate(slopes) if value < 90]
    if not sloped:
        raise GuardError("INVALID_ARGUMENT", "no side of the roof has a slope")
    following = corners[1:] + corners[:1]
    # How far a side of the roof may go up; the others cut it off, unless there are none.
    run = 2 * max(a.distanceToPoint(b) for a in corners for b in corners)
    if len(sloped) == 1:
        side = (following[sloped[0]] - corners[sloped[0]]).normalize()
        run = max((corner - corners[sloped[0]]).dot(_UP.cross(side)) for corner in corners)
    overhang = float(arguments.get("overhang", 400))
    gable_overhang = float(arguments.get("gable_overhang", 0))
    overhangs = [overhang if value < 90 else gable_overhang for value in slopes]
    thickness = float(arguments.get("thickness", 200))
    walls = [_wall(document, name) for name in arguments.get("walls", [])]

    def make():
        roof = Arch.makeRoof(
            _line(corners, True),
            angles=slopes,
            run=[run if value < 90 else 0.0 for value in slopes],
            idrel=[-1] * len(slopes),
            thickness=[thickness] * len(slopes),
            overhang=overhangs,
        )
        return [roof]

    def check(elements) -> dict:
        (roof,) = elements
        shape, face = roof.Shape, _face(corners)
        limits = face.BoundBox
        limits.enlarge(max(overhangs) + 1)
        box = shape.BoundBox
        inside = (
            box.XMin >= limits.XMin
            and box.XMax <= limits.XMax
            and box.YMin >= limits.YMin
            and box.YMax <= limits.YMax
        )
        if not inside or not _covers(shape, face):
            raise GuardError(
                "ROOF_FAILED",
                "these slopes make no closed roof over the outline; give more sides a slope or "
                "split the roof",
            )
        trimmed = []
        for wall in walls:
            wall.Height = max(box.ZMax - wall.Shape.BoundBox.ZMin, wall.Height.Value)
            Arch.removeComponents([roof], host=wall)
        document.recompute()
        for wall in walls:
            solid = wall.Shape
            rest = solid.common(shape).Volume
            if len(solid.Solids) != 1 or not solid.isValid() or rest > 1e-5 * solid.Volume:
                raise GuardError("ROOF_FAILED", f"{wall.Name} cannot be fitted under the roof")
            top = solid.BoundBox.ZMax - _elevation(level)
            trimmed.append({"object": wall.Name, "highest_above_level": round(top, 3)})
        return {
            "top_above_level": round(box.ZMax - _elevation(level), 3),
            "surface_area": round(
                sum(f.Area for f in shape.Faces if _looks(f) > 1e-6) / 1e6, 4
            ),
            "walls": trimmed,
        }

    return _build(arguments, document, "bim_add_roof", level, make, check)


def _looks(face) -> float:
    """Return how much a flat face looks up, from -1 to 1."""
    u1, u2, v1, v2 = face.ParameterRange
    return face.normalAt((u1 + u2) / 2, (v1 + v2) / 2).z


def _covers(shape, face) -> bool:
    """Whether the roof lies once over every place of the outline."""
    box, height = face.BoundBox, shape.BoundBox
    for i in range(1, 12):
        for j in range(1, 12):
            # Not on the ridges, which run through round places.
            x = box.XMin + box.XLength * (i / 12 + 0.00137)
            y = box.YMin + box.YLength * (j / 12 + 0.00211)
            foot = FreeCAD.Vector(x, y, box.ZMin)
            if face.isInside(foot, 1e-3, True):
                ends = [FreeCAD.Vector(x, y, z) for z in (height.ZMin - 1, height.ZMax + 1)]
                if len(Part.makeLine(*ends).common(shape).Edges) != 1:
                    return False
    return True


def _bim_add_stairs(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    level = _level(document, arguments)
    z = _elevation(level)
    above = [other for other in _levels(document) if _elevation(other) > z + 1]
    if "height" in arguments:
        height = float(arguments["height"])
    elif above:
        height = _elevation(above[0]) - z
    else:
        raise GuardError("INVALID_ARGUMENT", "there is no level above; pass height")
    width = float(arguments.get("width", 1000))
    steps = arguments.get("steps") or math.ceil(height / 175)
    if steps > _MAX_STEPS:
        raise GuardError(
            "INVALID_ARGUMENT",
            f"a height of {height:.0f} mm needs {steps} steps, but one flight has at most "
            f"{_MAX_STEPS}; heights are in mm",
        )
    tread = float(arguments.get("tread", 280))
    landing = arguments.get("landing", False)
    if landing and steps < 4:
        raise GuardError("INVALID_ARGUMENT", "a landing needs at least 4 steps")
    # The last riser ends on the floor above, which is the last tread.
    length = (steps - 2) * tread + width if landing else (steps - 1) * tread
    turn = FreeCAD.Rotation(_UP, float(arguments.get("direction", 0)))
    along, left = (turn.multVec(FreeCAD.Vector(*axis)) for axis in ((1, 0, 0), (0, 1, 0)))
    start = FreeCAD.Vector(*arguments["start"], z)

    def make():
        stairs = Arch.makeStairs(length=length, width=width, height=height, steps=steps)
        if landing:
            stairs.Landings = "At center"
        if not arguments.get("railing", True):
            rails = [stairs.RailingLeft, stairs.RailingRight]
            stairs.RailingLeft = stairs.RailingRight = None
            for rail in filter(None, rails):
                base = rail.Base
                document.removeObject(rail.Name)
                if base is not None:
                    document.removeObject(base.Name)
        # It lies at the right of its line.
        stairs.Placement = FreeCAD.Placement(start + left * (width / 2), turn)
        return [stairs]

    def check(elements) -> dict:
        (stairs,) = elements
        riser, depth = stairs.RiserHeight.Value, stairs.TreadDepth.Value
        if abs(riser - height / steps) > 0.01 or abs(depth - tread) > 0.01:
            raise GuardError("STAIRS_FAILED", "FreeCAD made stairs of another size")
        warnings = []
        if riser > 190:
            warnings.append(f"steep: every step is {riser:.0f} mm high")
        if not 590 <= 2 * riser + depth <= 660:
            warnings.append(
                f"uncomfortable: 2 x riser + tread is {2 * riser + depth:.0f} mm, not 600 to 650"
            )
        end = start + along * length
        result = {
            "steps": steps,
            "riser": round(riser, 3),
            "tread": round(depth, 3),
            "length": length,
            "end": _plan(end),
            "rises_to": round(height, 3),
            "warnings_for_use": warnings,
        }
        if above:
            slab = max(0.0, _elevation(above[0]) - z - level.Height.Value)
            low = height - slab - _HEADROOM
            free = max(0.0, min(length, math.floor(low / riser) * length / (steps - 1)))
            across = left * (width / 2)
            hole = [
                start + along * free + across,
                start + along * free - across,
                end - across,
                end + across,
            ]
            result["hole_needed_in_slab_above"] = [_plan(point) for point in hole]
        return result

    return _build(arguments, document, "bim_add_stairs", level, make, check)


# ---------------------------------------------------------------------------
# Rooms


def _footprint(level, top: float):
    """Return the ground that the walls of a level cover, without doors and windows."""
    faces = []
    for wall in _walls(level):
        box = wall.Shape.BoundBox
        z = min(box.ZMax, _elevation(level) + top) - 1
        wires = wall.Shape.slice(_UP, z)
        if wires:
            face = Part.makeFace(wires, "Part::FaceMakerBullseye")
            face.translate(_UP * (_elevation(level) - z))
            faces.extend(face.Faces)
    if not faces:
        raise GuardError("NO_WALLS", f"{level.Label} has no walls")
    return faces[0].multiFuse(faces[1:]) if len(faces) > 1 else faces[0]


def _room_at(level, place, top: float):
    ground = _footprint(level, top)
    box = ground.BoundBox
    corner = FreeCAD.Vector(box.XMin - 1000, box.YMin - 1000, box.ZMin)
    outside = place.x < box.XMin or place.x > box.XMax or place.y < box.YMin or place.y > box.YMax
    around = Part.makePlane(box.XLength + 2000, box.YLength + 2000, corner)
    for face in around.cut(ground).Faces:
        if face.isInside(place, 1e-3, True):
            if face.BoundBox.XMin < box.XMin - 1:
                raise GuardError(
                    "ROOM_OPEN",
                    "the walls do not close a room around this place; look for a gap between them",
                )
            return face
    if outside:
        raise GuardError("ROOM_OPEN", "at is outside of the building")
    raise GuardError("INSIDE_WALL", "at is inside a wall")


def _bim_add_space(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    level = _level(document, arguments)
    height = _height(arguments, level) or level.Height.Value
    place = FreeCAD.Vector(*arguments["at"], _elevation(level))
    room = _room_at(level, place, height)
    for other in _contents(level):
        if _kind(other) == "Space" and other.Shape.isInside(place + _UP * height / 2, 1, True):
            raise GuardError("ROOM_EXISTS", f"{other.Label} ({other.Name}) is this room already")

    def make():
        shape = document.addObject("Part::Feature", "RoomShape")
        shape.Shape = room.removeSplitter().extrude(_UP * height)
        shape.Visibility = False
        return [Arch.makeSpace(shape)]

    def check(elements) -> dict:
        (space,) = elements
        area = space.Shape.Volume / height
        if abs(area - room.Area) > 1e-5 * area:
            raise GuardError("INVALID_SHAPE", "the space has not the size of the room")
        return {
            "area": round(area / 1e6, 4),
            "perimeter": round(room.OuterWire.Length, 3),
            "note": "It keeps its size when walls move; bim_get_info tells if it is outdated.",
        }

    arguments = {"label": "Room", **arguments}
    return _build(arguments, document, "bim_add_space", level, make, check)


# ---------------------------------------------------------------------------
# Plans


def _bim_make_plan(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    level = _level(document, arguments)
    cut = float(arguments.get("cut_height", 1200))
    if level.Height.Value and cut >= level.Height.Value:
        raise GuardError("INVALID_ARGUMENT", "cut_height is above the level")
    box = level.Shape.BoundBox
    if not box.isValid():
        raise GuardError("EMPTY_LEVEL", f"{level.Label} has nothing to draw")

    def change():
        invalid_before = guards.invalid_objects(document)
        before = set(document.Objects)
        with _drafting(document):
            for wall in _walls(level):
                for opening in _openings(wall):
                    if _ifc(opening) == "Door" and hasattr(opening, "SymbolPlan"):
                        opening.SymbolPlan = True
                        opening.Opening = 100 if not opening.Opening else opening.Opening
            plane = Arch.makeSectionPlane([level], name=f"{level.Label} section")
            center = FreeCAD.Vector(box.Center.x, box.Center.y, _elevation(level) + cut)
            plane.Placement = FreeCAD.Placement(center, FreeCAD.Rotation())
            views = []
            for mode, label in (("Cutfaces", "cut"), ("Solid", "seen")):
                view = Draft.make_shape2dview(plane, _UP)
                view.ProjectionMode = mode
                view.InPlace = False
                view.Label = f"{level.Label} {label}"
                views.append(view)
            group = document.addObject("App::DocumentObjectGroup", "Plan")
            group.Label = arguments.get("label", f"{level.Label} plan")
            for obj in document.Objects:
                if obj not in before and obj is not group:
                    for parent in obj.InListRecursive:
                        if _ifc(parent) in (_LEVEL, _BUILDING) and obj in parent.Group:
                            parent.removeObject(obj)
            group.addObjects([plane, *views])
        created = {obj.Name for obj in document.Objects if obj not in before}
        _recompute(document, invalid_before, created)
        if not views[0].Shape.Edges:
            raise GuardError("NOTHING_CUT", "nothing of the level is at cut_height")
        return group, plane, views

    (group, plane, views), summary = _mutate(arguments, document, "bim_make_plan", change)
    return {
        "document": document.Name,
        "group": group.Name,
        "section_plane": plane.Name,
        "cut": views[0].Name,
        "seen": views[1].Name,
        "edge_counts": [len(view.Shape.Edges) for view in views],
        "note": "Draw both together with techdraw_add_views, looking from the top. The doors of "
        "the level now stand open, also in the model, to show their swing.",
        "units": _UNITS,
        **summary,
    }


# ---------------------------------------------------------------------------
# Quantities and checks


def _square(value: float) -> float:
    return round(value / 1e6, 4)


def _cubic(value: float) -> float:
    return round(value / 1e9, 5)


def _element(obj) -> dict:
    shape = obj.Shape
    entry = {"object": obj.Name, "label": obj.Label, "type": _ifc(obj) or _kind(obj)}
    if shape.isNull():
        return entry
    kind = _kind(obj)
    if kind == "Space":
        height = shape.BoundBox.ZLength
        return {**entry, "area": _square(shape.Volume / height), "height": round(height, 3)}
    entry["volume"] = _cubic(shape.Volume)
    if kind == "Wall":
        length = obj.Length.Value
        holes = [item for item in _openings(obj) if hasattr(item, "Width")]
        entry.update(
            length=round(length, 3),
            thickness=obj.Width.Value,
            openings=[
                {
                    "object": item.Name,
                    "label": item.Label,
                    "type": _ifc(item),
                    "width": item.Width.Value,
                    "height": item.Height.Value,
                }
                for item in holes
            ],
            openings_area=_square(sum(item.Width.Value * item.Height.Value for item in holes)),
        )
    elif _ifc(obj) == "Slab":
        entry["area"] = _square(sum(f.Area for f in shape.Faces if _looks(f) > 0.999))
    elif kind == "Stairs":
        entry.update(steps=obj.NumberOfSteps, riser=round(obj.RiserHeight.Value, 3))
    return entry


def _finding(code: str, message: str, *objects) -> dict:
    return {"code": code, "message": message, "objects": [obj.Name for obj in objects]}


def _check_level(level, slabs: list) -> list:
    """Return what is wrong with the elements of a level."""
    findings, elements = [], _contents(level)
    walls = _walls(level)
    for index, wall in enumerate(walls):
        for other in walls[:index]:
            for overlap in _overlaps(wall, [other]):
                findings.append(
                    _finding(
                        "WALLS_OVERLAP",
                        f"{wall.Label} and {other.Label} share {_cubic(overlap['volume'])} m3, "
                        "which counts twice; let one end at the face of the other",
                        wall,
                        other,
                    )
                )
        if not wall.Shape.isValid():
            findings.append(_finding("INVALID_SHAPE", f"{wall.Label} is not valid", wall))
        for opening in _openings(wall):
            holes = opening.Proxy.getSubVolume(opening, host=wall)
            if holes and holes.common(wall.Shape).Volume > 1:
                findings.append(
                    _finding("NOT_CUT", f"{opening.Label} is not cut into {wall.Label}", opening)
                )
            box = opening.Base.Shape.BoundBox if opening.Base else opening.Shape.BoundBox
            whole = wall.Shape.BoundBox
            if box.ZMin < whole.ZMin - 1 or box.ZMax > whole.ZMax + 1 or not _between(box, whole):
                findings.append(
                    _finding("BEYOND_WALL", f"{opening.Label} goes beyond its wall", opening, wall)
                )
    solids = [obj for obj in elements if _is_in_the_way(obj) and _ifc(obj) != "Beam"]
    for obj in elements:
        if _kind(obj) == "Space" and not obj.Shape.isNull():
            taken = sum(obj.Shape.common(wall.Shape).Volume for wall in walls)
            loose = _is_loose(obj, level)
            if taken > 1e-4 * obj.Shape.Volume or loose:
                findings.append(
                    _finding(
                        "SPACE_OUTDATED",
                        f"{obj.Label} no longer fills its room; delete it and add it again",
                        obj,
                    )
                )
        elif _kind(obj) == "Stairs" and not obj.Shape.isNull():
            for other in elements:
                if other != obj and _is_in_the_way(other):
                    if obj.Shape.common(other.Shape).Volume > 1e5:
                        findings.append(
                            _finding(
                                "STAIRS_BLOCKED",
                                f"{obj.Label} run into {other.Label}",
                                obj,
                                other,
                            )
                        )
            for slab in slabs:
                low = 0.0
                for step in (0.5, 0.75, 1.0):
                    head = obj.Shape.copy()
                    head.translate(_UP * (_HEADROOM * step))
                    low = max(low, head.common(slab.Shape).Volume)
                if low > 1e6 or obj.Shape.common(slab.Shape).Volume > 1e6:
                    findings.append(
                        _finding(
                            "LOW_HEADROOM",
                            f"{slab.Label} is less than {_HEADROOM:.0f} mm above {obj.Label}; it "
                            "needs a hole over the stairs",
                            obj,
                            slab,
                        )
                    )
    for obj in solids:
        for slab in slabs:
            shared = obj.Shape.common(slab.Shape).Volume
            if shared > 1e-4 * obj.Shape.Volume:
                findings.append(
                    _finding(
                        "SLAB_IN_ELEMENT",
                        f"{slab.Label} and {obj.Label} share {_cubic(shared)} m3, which counts "
                        "twice",
                        slab,
                        obj,
                    )
                )
    return findings


def _is_in_the_way(obj) -> bool:
    return (_kind(obj) == "Wall" or _ifc(obj) in ("Column", "Beam")) and bool(obj.Shape.Solids)


def _between(box, whole) -> bool:
    return (
        box.XMin >= whole.XMin - 1
        and box.XMax <= whole.XMax + 1
        and box.YMin >= whole.YMin - 1
        and box.YMax <= whole.YMax + 1
    )


def _is_loose(space, level) -> bool:
    """Whether the walls of a level now close another room than the space."""
    box = space.Shape.BoundBox
    foot = space.Shape.slice(_UP, box.ZMin + 1)
    if not foot:
        return False
    face = Part.makeFace(foot, "Part::FaceMakerBullseye").Faces[0]
    u1, u2, v1, v2 = face.ParameterRange
    spots = [
        face.valueAt(u1 + (u2 - u1) * i / 8, v1 + (v2 - v1) * j / 8)
        for i in range(1, 8)
        for j in range(1, 8)
    ]
    spot = next((point for point in spots if face.isInside(point, 1e-3, False)), None)
    if spot is None:
        return False
    try:
        spot.z = _elevation(level)
        room = _room_at(level, spot, box.ZLength)
    except GuardError:
        return True
    return abs(room.Area - face.Area) > 1e-4 * face.Area


def _bim_get_info(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    levels = [_level(document, arguments)] if "level" in arguments else _levels(document)
    if not levels:
        raise GuardError("LEVEL_REQUIRED", "make levels with bim_create_building first")
    slabs = [
        obj
        for level in _levels(document)
        for obj in _contents(level)
        if _ifc(obj) == "Slab" and obj.Shape.Solids
    ]
    result, findings, totals = [], [], {}
    count = 0
    for level in levels:
        elements = [_element(obj) for obj in _contents(level) if hasattr(obj, "Shape")]
        count += len(elements)
        findings += _check_level(level, slabs)
        for entry in elements:
            total = totals.setdefault(entry["type"], {"count": 0})
            total["count"] += 1
            for name in ("volume", "area", "length", "openings_area"):
                if name in entry:
                    total[name] = round(total.get(name, 0) + entry[name], 5)
            for opening in entry.get("openings", ()):
                total = totals.setdefault(opening["type"], {"count": 0, "area": 0})
                total["count"] += 1
                area = _square(opening["width"] * opening["height"])
                total["area"] = round(total["area"] + area, 5)
        result.append({**_level_entry(level), "elements": elements[:_MAX_ELEMENTS]})
    return {
        "document": document.Name,
        "levels": result,
        "truncated": any(len(_contents(level)) > _MAX_ELEMENTS for level in levels),
        "totals": totals,
        "findings": findings,
        "units": {"length": "mm", "area": "m2", "volume": "m3"},
    }


# ---------------------------------------------------------------------------
# Registration

_PLACE = {
    "type": "array",
    "items": {"type": "number"},
    "minItems": 2,
    "maxItems": 2,
}
_POINTS = {
    "type": "array",
    "items": _PLACE,
    "minItems": 2,
    "maxItems": 500,
    "description": "[x, y] corners in the plan in mm.",
}
_SIZE = {**_PLACE, "items": _LENGTH}
_IN_LEVEL = _string("Internal name of the level. Not needed if there is only one.")
_OWN_HEIGHT = {**_LENGTH, "description": "Height in mm. Left out, it follows that of the level."}
_ABOVE = {"type": "number"}
_ANGLE = {"type": "number", "exclusiveMinimum": 0, "maximum": 80}


def _place(description: str) -> dict:
    return {**_PLACE, "description": description}


def _tool_schema(properties: dict, required: tuple[str, ...]) -> dict:
    return _schema(
        {
            "document": _DOCUMENT,
            **properties,
            "label": _LABEL,
            "allow_clear_redo": _ALLOW_CLEAR_REDO,
        },
        required,
    )


_TOOLS = (
    (
        "bim_create_building",
        _bim_create_building,
        True,
        "Make a building with its levels, from the lowest one up, or add levels on top of a "
        "building. height is the clear height from the floor to the slab or roof above; "
        "floor_thickness is the slab that the level stands on, which lifts it by that much.",
        _tool_schema(
            {
                "building": _string("Internal name of a building that gets more levels."),
                "site": _string("Name of the site."),
                "elevation": {
                    "type": "number",
                    "description": "Height of the lowest new floor in mm. Defaults to 0, or to "
                    "the top of the building.",
                },
                "levels": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 100,
                    "items": _schema(
                        {
                            "label": _string("Name, such as Ground floor."),
                            "height": _LENGTH,
                            "floor_thickness": {"type": "number", "minimum": 0},
                        },
                        ("label", "height"),
                    ),
                },
            },
            ("levels",),
        ),
    ),
    (
        "bim_add_wall",
        _bim_add_wall,
        True,
        "Add a wall along a line of the plan. Make the outer walls as one closed wall. Let an "
        "inner wall start and end at the faces of the others, not at their middle; overlaps "
        "names walls that it runs into.",
        _tool_schema(
            {
                "level": _IN_LEVEL,
                "points": _POINTS,
                "closed": _flag("Join the last point to the first."),
                "thickness": _LENGTH,
                "side": _choice(
                    _SIDES,
                    "Where the wall lies from its line: center if left out, inside or outside of "
                    "a closed one, left or right when going along it.",
                ),
                "height": _OWN_HEIGHT,
            },
            ("points", "thickness"),
        ),
    ),
    (
        "bim_add_opening",
        _bim_add_opening,
        True,
        "Put a door, a window or an empty opening into a wall and cut the wall for it. It must "
        "fit between the ends, corners and other openings of the wall.",
        _tool_schema(
            {
                "wall": _string("Internal name of the wall."),
                "type": _choice(_WINDOWS, "Kind of opening."),
                "at": _place("[x, y] in the plan where its middle is, on or near the wall."),
                "width": {**_LENGTH, "minimum": 250},
                "height": {**_LENGTH, "minimum": 250},
                "sill": {
                    "type": "number",
                    "minimum": 0,
                    "description": "Its lower edge above the foot of the wall. 900 for a window, "
                    "0 for the others if left out.",
                },
                "flip": _flag("Turn it round, so that it opens to the other side."),
            },
            ("wall", "type", "at", "width", "height"),
        ),
    ),
    (
        "bim_add_slab",
        _bim_add_slab,
        True,
        "Add a floor slab, ceiling or flat roof. Its top is at the floor of the level, or top mm "
        "above it. Stairs from below need a hole: bim_add_stairs tells which.",
        _tool_schema(
            {
                "level": _IN_LEVEL,
                "points": {**_POINTS, "minItems": 3},
                "holes": {
                    "type": "array",
                    "items": {**_POINTS, "minItems": 3},
                    "maxItems": 100,
                    "description": "Outlines of the holes.",
                },
                "thickness": _LENGTH,
                "top": {**_ABOVE, "description": "Top above the floor of the level. Default 0."},
            },
            ("points", "thickness"),
        ),
    ),
    (
        "bim_add_columns",
        _bim_add_columns,
        True,
        "Add equal columns at one or many places of a level.",
        _tool_schema(
            {
                "level": _IN_LEVEL,
                "at": {**_POINTS, "minItems": 1, "description": "[x, y] of the middle of each."},
                "size": {**_SIZE, "description": "[x, y] size of a rectangular column in mm."},
                "diameter": {**_LENGTH, "description": "Of a round column, instead of size."},
                "rotation": {"type": "number", "description": "In deg about the vertical."},
                "height": _OWN_HEIGHT,
            },
            ("at",),
        ),
    ),
    (
        "bim_add_beam",
        _bim_add_beam,
        True,
        "Add a level beam between two places. Its top is at the top of the level if top is left "
        "out.",
        _tool_schema(
            {
                "level": _IN_LEVEL,
                "start": _place("[x, y] of one end."),
                "end": _place("[x, y] of the other end."),
                "size": {**_SIZE, "description": "[width, height] of the beam in mm."},
                "top": {**_ABOVE, "description": "Top above the floor of the level."},
            },
            ("start", "end", "size"),
        ),
    ),
    (
        "bim_add_roof",
        _bim_add_roof,
        True,
        "Add a sloped roof over an outline, which is where the slope passes the top of the walls. "
        "hip slopes at all sides, gable at the two long ones, shed at one. For other outlines "
        "than four sides give angles, one for each side from its corner to the next, 0 for a "
        "gable. walls lets walls grow up to the roof, to close gables.",
        _tool_schema(
            {
                "level": _IN_LEVEL,
                "points": {**_POINTS, "minItems": 3},
                "type": _choice(_ROOFS, "hip if left out."),
                "angle": {**_ANGLE, "description": "Slope in deg. 30 if left out."},
                "angles": {
                    "type": "array",
                    "items": {"type": "number", "minimum": 0, "maximum": 80},
                    "minItems": 3,
                },
                "low_side": _place("[x, y] near the lowest side of a shed roof."),
                "thickness": {**_LENGTH, "description": "200 if left out."},
                "overhang": {
                    "type": "number",
                    "minimum": 0,
                    "description": "Beyond the outline at sloped sides. 400 if left out.",
                },
                "gable_overhang": {"type": "number", "minimum": 0},
                "height": {
                    **_LENGTH,
                    "description": "Of the outline above the floor. The top of the level if left "
                    "out.",
                },
                "walls": _names("Internal names of walls that are to end at the roof."),
            },
            ("points",),
        ),
    ),
    (
        "bim_add_stairs",
        _bim_add_stairs,
        True,
        "Add straight stairs up to the next level. The answer names the riser and tread, where "
        "the stairs end, and the hole that the slab above needs.",
        _tool_schema(
            {
                "level": _IN_LEVEL,
                "start": _place("[x, y] of the middle of the lowest step's front edge."),
                "direction": {
                    "type": "number",
                    "description": "Way up in the plan, in deg against the clock from the x axis.",
                },
                "width": {**_LENGTH, "description": "1000 if left out."},
                "height": {**_LENGTH, "description": "Up to the next level if left out."},
                "steps": {"type": "integer", "minimum": 2, "maximum": _MAX_STEPS},
                "tread": {**_LENGTH, "description": "Depth of a step. 280 if left out."},
                "landing": _flag("A landing in the middle."),
                "railing": _flag("Railings at both sides.", True),
            },
            ("start",),
        ),
    ),
    (
        "bim_add_space",
        _bim_add_space,
        True,
        "Make a room of the space between the walls around a place, for its area and its name.",
        _tool_schema(
            {
                "level": _IN_LEVEL,
                "at": _place("[x, y] anywhere in the room."),
                "height": _OWN_HEIGHT,
            },
            ("at",),
        ),
    ),
    (
        "bim_make_plan",
        _bim_make_plan,
        True,
        "Draw the floor plan of a level as flat lines, which follow the model: what is cut and "
        "what is seen below. Put them on a page with techdraw_add_views and add dimensions.",
        _tool_schema(
            {
                "level": _IN_LEVEL,
                "cut_height": {**_LENGTH, "description": "Above the floor. 1200 if left out."},
            },
            (),
        ),
    ),
    (
        "bim_get_info",
        _bim_get_info,
        False,
        "List the levels of a building with their elements, areas, volumes and totals, and check "
        "it: overlapping walls, openings that do not fit, low headroom and outdated rooms.",
        _schema({"document": _DOCUMENT, "level": _string("Only this level.")}),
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
