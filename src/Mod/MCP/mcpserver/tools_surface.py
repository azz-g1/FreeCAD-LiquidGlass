# SPDX-License-Identifier: LGPL-2.1-or-later

"""MCP tools for the Surface workbench: faces between curves, and shells of them.

The workbench builds a valid face also when it does not follow its curves: over a gap, from
curves that run against each other, or past the pole of a sphere. So every tool measures what
it made against what it was made from, and takes it back if that does not fit.
"""

import math
import re
from typing import NamedTuple

import FreeCAD
import Part
import Surface  # noqa: F401  -- registers the surface objects

from mcpserver import guards, protocol
from mcpserver.guards import GuardError
from mcpserver.tools_document import get_document
from mcpserver.tools_inspect import (
    compute_shape_state_token,
    resolve_target_shape,
    validate_subelement_reference,
)
from mcpserver.tools_part import (
    _ALLOW_CLEAR_REDO,
    _DOCUMENT,
    _LABEL,
    _LENGTH,
    _NAME,
    _OBJECT,
    _UNITS,
    _choice,
    _container,
    _create_feature,
    _flag,
    _recompute,
    _schema,
    _shaped,
    _string,
)

# Two ends that are to meet; the kernel joins no edges that are further apart.
_TOUCHING = 1e-6
_FIT = 0.01
_SMOOTH = 1.0
_SAMPLES = 24
_MAX_LISTED = 20
_MAX_FACES = 500
_CONTINUITIES = {"position": 0, "tangent": 1, "curvature": 2}
_STYLES = {"filled": None, "stretched": "Stretched", "curved": "Curved"}
_ENDS = ("start", "end")


class Element(NamedTuple):
    """An edge, face or vertex that a surface is made from."""

    obj: object
    name: str
    shape: object

    def __str__(self) -> str:
        return f"{self.obj.Name}:{self.name}"


# ---------------------------------------------------------------------------
# References


def _source(document, name: str):
    obj = _shaped(document, name)
    if not obj.isDerivedFrom("Part::Feature"):
        raise GuardError(
            "UNSUPPORTED_OBJECT",
            f"{obj.Name} is a copy or a group; surfaces need the original object with the shape",
        )
    return obj


def _elements(document, references: list, kinds: tuple[str, ...]) -> list[Element]:
    """Return what the references stand for; an object alone stands for all it has."""
    found = []
    for reference in references:
        obj = _source(document, reference["object"])
        name = reference.get("subelement")
        if name is None:
            for kind in kinds:
                shapes = getattr(obj.Shape, "Vertexes" if kind == "Vertex" else f"{kind}s")
                if shapes:
                    names = (f"{kind}{number}" for number in range(1, len(shapes) + 1))
                    found.extend(map(Element, [obj] * len(shapes), names, shapes))
                    break
            else:
                raise GuardError("INVALID_REFERENCE", f"{obj.Name} has no {' or '.join(kinds)}")
            continue
        if not re.fullmatch(f"({'|'.join(kinds)})[1-9][0-9]*", name):
            raise GuardError("INVALID_REFERENCE", f"{name!r} is not {' or '.join(kinds)}N")
        validate_subelement_reference(document, obj.Name, name, reference.get("state_token"))
        # As the surface sees it: in the container of the object.
        found.append(Element(obj, name, obj.Shape.getElement(name)))
    return found


def _links(elements: list) -> list:
    return [(element.obj, element.name) for element in elements]


def _ends(edge) -> tuple:
    return edge.valueAt(edge.FirstParameter), edge.valueAt(edge.LastParameter)


def _frame(obj):
    """Return where the container of an object lies; its shape is relative to that."""
    container = obj.getParentGeoFeatureGroup()
    return container.getGlobalPlacement() if container else FreeCAD.Placement()


def _point(vector, frame=None) -> list[float]:
    return [round(value, 4) for value in (frame.multVec(vector) if frame else vector)]


def _in_a_loop(elements: list[Element]) -> list[Element]:
    """Sort edges to a closed loop, or say where it is open."""
    first, *rest = elements
    ordered, frame = [first], _frame(first.obj)
    begin, at = _ends(first.shape)
    while rest:
        distance, element, end = min(
            (
                (point.distanceToPoint(at), element, index)
                for element in rest
                for index, point in enumerate(_ends(element.shape))
            ),
            key=lambda item: item[0],
        )
        if distance > _TOUCHING:
            raise GuardError(
                "BOUNDARY_OPEN",
                f"after {ordered[-1]} the next edge is {distance:.6g} mm away",
                {"at": _point(at, frame), "nearest": str(element), "gap": distance},
            )
        rest.remove(element)
        ordered.append(element)
        at = _ends(element.shape)[1 - end]
    if at.distanceToPoint(begin) > _TOUCHING:
        gap = at.distanceToPoint(begin)
        raise GuardError(
            "BOUNDARY_OPEN",
            f"the edges make no closed loop: {gap:.6g} mm are missing",
            {"from": _point(at, frame), "to": _point(begin, frame), "gap": gap},
        )
    return ordered


# ---------------------------------------------------------------------------
# Measuring


def _distance(shape, points) -> float:
    return max(shape.distToShape(Part.Vertex(point))[0] for point in points)


def _normal_angle(first, second, point) -> float | None:
    """Return the angle in deg between two faces at a point, whichever way they look."""
    try:
        normals = [face.normalAt(*face.Surface.parameter(point)) for face in (first, second)]
        return math.degrees(normals[0].getAngle(normals[1]))
    except Part.OCCError:  # no normal there, as at the tip of a cone
        return None


def _bend(face, point, across) -> float | None:
    """Return the curvature of a face in the direction ``across``, seen from its normal."""
    surface = face.Surface
    u, v = surface.parameter(point)
    try:
        largest, smallest = surface.curvature(u, v, "Max"), surface.curvature(u, v, "Min")
        if abs(largest - smallest) < 1e-9:
            bend = largest
        else:
            direction = surface.curvatureDirections(u, v)[0]
            share = direction.normalize().dot(across) ** 2
            bend = largest * share + smallest * (1 - share)
    except Part.OCCError:
        return None
    return bend if face.Orientation == "Forward" else -bend


def _joint(edge, first, second) -> dict:
    """Say how smooth two faces meet along an edge."""
    angles, bends = [], []
    for part in range(1, 12):
        at = edge.FirstParameter + (edge.LastParameter - edge.FirstParameter) * part / 12
        point = edge.valueAt(at)
        angle = _normal_angle(first, second, point)
        if angle is None:
            continue
        angles.append(angle)
        try:
            normal = first.normalAt(*first.Surface.parameter(point))
            across = normal.cross(edge.tangentAt(at)).normalize()
        except (Part.OCCError, FreeCAD.Base.FreeCADError):
            continue
        pair = [_bend(face, point, across) for face in (first, second)]
        if None not in pair:
            bends.append((abs(pair[0] - pair[1]), max(map(abs, pair))))
    if not angles:
        return {"angle": None, "joint": "unknown"}
    angle = max(angles)
    joint = "sharp"
    if angle <= _SMOOTH:
        # Less than a radius of 10 m is no difference that anybody can see.
        same = all(step <= max(1e-4, 0.05 * most) for step, most in bends)
        joint = "curvature" if bends and same else "tangent"
    return {"angle": round(angle, 4), "joint": joint}


def _into(face, edge, at):
    """Return the direction from an edge into the face it ends, or None if that is unclear."""
    point = edge.valueAt(at)
    step = 0.01 * min(edge.Length, math.sqrt(face.Area))
    try:
        normal = face.normalAt(*face.Surface.parameter(point))
        side = normal.cross(edge.tangentAt(at)).normalize()
        ways = [
            way
            for way in (side, -side)
            if face.isPartOfDomain(*face.Surface.parameter(point + way * step))
        ]
    except (Part.OCCError, FreeCAD.Base.FreeCADError):
        return None
    return ways[0] if len(ways) == 1 else None


def _folds_back(edge, first, second) -> bool:
    """Whether two faces lie on the same side of the edge, as a sheet that is folded over."""
    for part in (0.3, 0.5, 0.7):
        at = edge.FirstParameter + (edge.LastParameter - edge.FirstParameter) * part
        ways = _into(first, edge, at), _into(second, edge, at)
        if None not in ways and ways[0].dot(ways[1]) > 0:
            return True
    return False


def _tolerance(arguments: dict) -> float:
    return float(arguments.get("tolerance", _FIT))


def _require_fit(shape, elements: list[Element], tolerance: float) -> float:
    """Refuse a surface that does not touch its curves; return the largest distance."""
    worst = 0.0
    for element in elements:
        edge = element.shape
        points = edge.discretize(_SAMPLES) if edge.ShapeType == "Edge" else [edge.Point]
        distance = _distance(shape, points)
        if distance > tolerance:
            raise GuardError(
                "SURFACE_DOES_NOT_FIT",
                f"the surface is {distance:.4g} mm away from {element}",
                {"distance": distance, "tolerance": tolerance},
            )
        worst = max(worst, distance)
    return round(worst, 6)


# ---------------------------------------------------------------------------
# Making surfaces


def _create(arguments: dict, document, tool: str, type_id: str, sources, configure, check):
    if FreeCAD.GuiUp:
        import SurfaceGui  # noqa: F401  -- registers how surfaces are drawn

    container = _container(list(dict.fromkeys(sources)))
    return _create_feature(
        arguments, document, tool, type_id, container, configure, check=check
    )


def _support(element: Element, wanted: str | None):
    """Return (name, face) that a surface continues at this edge."""
    neighbours = [
        (f"Face{number}", face)
        for number, face in enumerate(element.obj.Shape.Faces, 1)
        if any(edge.isSame(element.shape) for edge in face.Edges)
    ]
    if wanted is not None:
        neighbours = [entry for entry in neighbours if entry[0] == wanted]
        if not neighbours:
            raise GuardError("INVALID_ARGUMENT", f"{wanted} does not end at {element}")
    if len(neighbours) != 1:
        names = ", ".join(name for name, _ in neighbours)
        raise GuardError(
            "FACE_REQUIRED",
            f"{element} ends {len(neighbours)} faces; "
            + (f"pass face, one of: {names}" if names else "there is nothing to continue"),
        )
    return neighbours[0]


def _surface_fill(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    style = arguments.get("style", "filled")
    tolerance = _tolerance(arguments)
    boundary = []
    for reference in arguments["boundary"]:
        order = _CONTINUITIES[reference.get("continuity", "position")]
        if "face" in reference and not order:
            raise GuardError("INVALID_ARGUMENT", "face needs continuity tangent or curvature")
        for element in _elements(document, [reference], ("Edge",)):
            face = _support(element, reference.get("face")) if order else ("", None)
            boundary.append((element, order, *face))
    if len({str(entry[0]) for entry in boundary}) != len(boundary):
        raise GuardError("INVALID_ARGUMENT", "an edge is given twice")
    through = _elements(document, arguments.get("through", []), ("Edge", "Vertex"))
    into = _frame(boundary[0][0].obj).inverse()
    points = [into.multVec(FreeCAD.Vector(*point)) for point in arguments.get("points", [])]
    settings = {id(entry[0]): entry[1:] for entry in boundary}
    edges = _in_a_loop([entry[0] for entry in boundary])
    if style != "filled":
        if through or points or any(entry[1] for entry in boundary):
            raise GuardError(
                "INVALID_ARGUMENT", f"{style} takes no continuity, through or points; use filled"
            )
        if not 2 <= len(edges) <= 4:
            raise GuardError("INVALID_ARGUMENT", f"{style} takes 2 to 4 edges")
    sources = [element.obj for element in (*edges, *through)]

    def configure(feature) -> None:
        if style != "filled":
            feature.FillType = _STYLES[style]
            feature.BoundaryList = _links(edges)
            return
        feature.BoundaryEdges = _links(edges)
        feature.BoundaryFaces = [settings[id(element)][1] for element in edges]
        feature.BoundaryOrder = [settings[id(element)][0] for element in edges]
        inner = [element for element in through if element.shape.ShapeType == "Edge"]
        if inner:
            feature.UnboundEdges = _links(inner)
            feature.UnboundFaces = [""] * len(inner)
            feature.UnboundOrder = [0] * len(inner)
        corners = _links([element for element in through if element not in inner])
        if points:
            marks = document.addObject("Part::Feature", f"{feature.Name}Points")
            marks.Shape = Part.makeCompound([Part.Vertex(point) for point in points])
            marks.Visibility = False
            container = feature.getParentGeoFeatureGroup()
            if container is not None:
                container.addObject(marks)
            corners += [(marks, f"Vertex{number}") for number in range(1, len(points) + 1)]
        if corners:
            feature.Points = corners

    def check(feature) -> dict:
        (face,) = feature.Shape.Faces
        found = {"largest_distance": _require_fit(feature.Shape, edges + through, tolerance)}
        if points:
            distance = _distance(feature.Shape, points)
            if distance > tolerance:
                raise GuardError(
                    "SURFACE_DOES_NOT_FIT", f"the surface misses a point by {distance:.4g} mm"
                )
        worst = 0.0
        for element in edges:
            order, _, support = settings[id(element)]
            if order:
                spots = element.shape.discretize(_SAMPLES)[1:-1]
                angles = [_normal_angle(face, support, spot) for spot in spots]
                # A face can look either way; what counts is the bend between them.
                bends = [min(angle, 180 - angle) for angle in angles if angle is not None]
                bend = max(bends, default=0.0)
                if bend > arguments.get("max_angle", _SMOOTH):
                    raise GuardError(
                        "NOT_TANGENT",
                        f"the surface meets its neighbour at {element} with a bend of "
                        f"{bend:.3g} deg; other edges may demand another direction there",
                        {"angle": bend},
                    )
                if _folds_back(element.shape, face, support):
                    raise GuardError(
                        "FOLDED",
                        f"the surface turns back over its neighbour at {element}; use continuity "
                        "position there or move the other edges to the far side of it",
                    )
                worst = max(worst, bend)
        if any(entry[1] for entry in boundary):
            found["largest_bend"] = round(worst, 4)
        return {**found, "boundary": [str(element) for element in edges]}

    type_id = "Surface::Filling" if style == "filled" else "Surface::GeomFillSurface"
    return _create(arguments, document, "surface_fill", type_id, sources, configure, check)


def _runs_against(first, second) -> bool:
    """Whether a surface between two curves would be twisted."""
    a, b = (edge.discretize(33) for edge in (first, second))
    middles = [sum(points, FreeCAD.Vector()) / len(points) for points in (a, b)]

    def effort(points) -> float:
        # Without the distance of the curves, which is the same for all pairs.
        shift = middles[1] - middles[0]
        return sum((q - p - shift).Length for p, q in zip(a, points))

    straight = effort(b)
    others = [b[::-1]]
    if first.isClosed() and second.isClosed():
        ring = b[:-1]
        for turn in range(4, len(ring), 4):
            turned = ring[turn:] + ring[: turn + 1]
            others += [turned, turned[::-1]]
    return min(map(effort, others)) < 0.9 * straight - 1e-6


def _surface_loft(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    references = arguments["curves"]
    curves = [_elements(document, [reference], ("Edge",)) for reference in references]
    elements = [element for curve in curves for element in curve]
    whole = all("subelement" not in reference for reference in references)
    if not whole:
        for name in ("solid", "closed", "ruled"):
            if arguments.get(name):
                raise GuardError(
                    "INVALID_ARGUMENT", f"{name} needs whole objects as curves, not single edges"
                )
        if any(len(curve) != 1 for curve in curves):
            raise GuardError(
                "INVALID_ARGUMENT", "pass whole objects or single edges as curves, not both"
            )
        for before, after in zip(elements, elements[1:]):
            if before.shape.isClosed() != after.shape.isClosed():
                raise GuardError("INVALID_ARGUMENT", f"only one of {before} and {after} is closed")
            if _runs_against(before.shape, after.shape):
                raise GuardError(
                    "CURVES_TWISTED",
                    f"{after} runs the other way than {before}; the surface would cross itself. "
                    "Whole objects as curves are turned as needed",
                )
    else:
        for reference, curve in zip(references, curves):
            wires = curve[0].obj.Shape.Wires or [curve[0].shape]
            if len(wires) != 1 or len(wires[0].Edges) != len(curve):
                raise GuardError(
                    "NOT_ONE_CURVE", f"{reference['object']} is not one line of joined edges"
                )
            if arguments.get("solid") and not wires[0].isClosed():
                raise GuardError("NOT_SOLID", f"{reference['object']} is open; a solid needs loops")
    sources = [element.obj for element in elements]
    if whole and len(set(sources)) != len(curves):
        raise GuardError("INVALID_ARGUMENT", "a curve is given twice")

    def configure(feature) -> None:
        if not whole:
            feature.NSections = _links(elements)
            return
        feature.Sections = list(dict.fromkeys(sources))
        feature.Solid = arguments.get("solid", False)
        feature.Closed = arguments.get("closed", False)
        feature.Ruled = arguments.get("ruled", False)

    def check(feature) -> dict:
        return {"largest_distance": _require_fit(feature.Shape, elements, _tolerance(arguments))}

    type_id = "Part::Loft" if whole else "Surface::Sections"
    return _create(arguments, document, "surface_loft", type_id, sources, configure, check)


# side: (parameter that grows across it, its end, name of the property)
_SIDES = {
    "ExtendUNeg": (0, 0),
    "ExtendUPos": (0, 1),
    "ExtendVNeg": (1, 0),
    "ExtendVPos": (1, 1),
}


def _side_of(face, edge, name: str) -> str:
    """Return the side of the face that an edge is."""
    surface = face.Surface
    ranges = face.ParameterRange[:2], face.ParameterRange[2:]
    periods = [
        surface.UPeriod() if surface.isUPeriodic() else None,
        surface.VPeriod() if surface.isVPeriodic() else None,
    ]
    spots = [surface.parameter(point) for point in edge.discretize(5)]
    for side, (axis, end) in _SIDES.items():
        low, high = ranges[axis]
        wanted = ranges[axis][end]
        off = [abs(spot[axis] - wanted) for spot in spots]
        if periods[axis]:
            off = [min(value % periods[axis], -value % periods[axis]) for value in off]
        if max(off) < 1e-4 * (high - low):
            return side
    raise GuardError(
        "NOT_A_SIDE", f"{name} is no natural side of the surface; leave edges out to extend all"
    )


def _reach(face, side: str, distance: float) -> float:
    """Return how far to go beyond a side, as a share of the face, for so many mm."""
    surface = face.Surface
    u1, u2, v1, v2 = face.ParameterRange
    axis, end = _SIDES[side]
    size = (u2 - u1, v2 - v1)[axis]
    across = ((v1 + v2) / 2, (u1 + u2) / 2)[axis]
    begin = ((u1, u2), (v1, v2))[axis][end]

    def length(share: float) -> float:
        steps = [begin + (1 if end else -1) * share * size * step / 40 for step in range(41)]
        spots = [surface.value(*((at, across) if axis == 0 else (across, at))) for at in steps]
        return sum(p.distanceToPoint(q) for p, q in zip(spots, spots[1:]))

    low, high = 0.0, 1e-3
    while length(high) < distance:
        low, high = high, high * 2
        if high > 10:
            raise GuardError("TOO_FAR", "the face cannot be extended that far")
    for _ in range(40):
        middle = (low + high) / 2
        low, high = (middle, high) if length(middle) < distance else (low, middle)
    return high


def _surface_extend(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    reference = {**arguments, "subelement": arguments["face"]}
    (source,) = _elements(document, [reference], ("Face",))
    face, surface = source.shape, source.shape.Surface
    distance = float(arguments["distance"])
    if "edges" in arguments:
        sides = set()
        for name in arguments["edges"]:
            if not re.fullmatch(r"Edge[1-9][0-9]*", name):
                raise GuardError("INVALID_REFERENCE", f"{name!r} is not EdgeN")
            validate_subelement_reference(
                document, source.obj.Name, name, arguments.get("state_token")
            )
            edge = source.obj.Shape.getElement(name)
            if not any(edge.isSame(other) for other in face.Edges):
                raise GuardError("INVALID_REFERENCE", f"{name} does not belong to {source}")
            sides.add(_side_of(face, edge, name))
    else:
        sides = set(_SIDES)
        # What is closed has no sides to extend there.
        if face.ParameterRange[1] - face.ParameterRange[0] > _period(surface, 0) - 1e-6:
            sides -= {"ExtendUNeg", "ExtendUPos"}
        if face.ParameterRange[3] - face.ParameterRange[2] > _period(surface, 1) - 1e-6:
            sides -= {"ExtendVNeg", "ExtendVPos"}
    shares = {side: _reach(face, side, distance) if side in sides else 0.0 for side in _SIDES}
    for axis, sides_of_axis in enumerate((("ExtendUNeg", "ExtendUPos"), _V_SIDES)):
        low, high = face.ParameterRange[2 * axis : 2 * axis + 2]
        size = high - low
        low, high = low - shares[sides_of_axis[0]] * size, high + shares[sides_of_axis[1]] * size
        if high - low > _period(surface, axis) + 1e-6:
            raise GuardError("OVERLAPS_ITSELF", "the extended face would run over itself")
        if axis == 1 and isinstance(surface, Part.Sphere) and max(-low, high) > math.pi / 2 + 1e-6:
            raise GuardError("OVERLAPS_ITSELF", "the extended face would run past the pole")
        if axis == 1 and isinstance(surface, Part.Cone):
            start, stop = (surface.value(0, at) - surface.Apex for at in (low, high))
            if start.dot(stop) < 0:
                raise GuardError("OVERLAPS_ITSELF", "the extended face would run past the tip")
    u1, u2, v1, v2 = face.ParameterRange
    whole = surface.toShape(u1, u2, v1, v2).Area

    def configure(feature) -> None:
        feature.Face = (source.obj, [source.name])
        feature.Tolerance = _tolerance(arguments) / 10
        feature.ExtendUSymetric = feature.ExtendVSymetric = False
        for side, share in shares.items():
            setattr(feature, side, share)

    def check(feature) -> dict:
        away = _distance(feature.Shape, face.tessellate(0.1)[0][:500])
        if away > _tolerance(arguments):
            raise GuardError(
                "SURFACE_DOES_NOT_FIT", f"the surface is {away:.4g} mm away from {source}"
            )
        return {
            "largest_distance": round(away, 6),
            "added_area": round(feature.Shape.Area - face.Area, 4),
            # Holes and slanted sides are gone: the surface has only its natural sides.
            "covers_trimmed_parts": whole - face.Area > 1e-4 * whole,
        }

    return _create(
        arguments, document, "surface_extend", "Surface::Extend", [source.obj], configure, check
    )


_V_SIDES = ("ExtendVNeg", "ExtendVPos")


def _period(surface, axis: int) -> float:
    if axis == 0:
        return surface.UPeriod() if surface.isUPeriodic() else math.inf
    return surface.VPeriod() if surface.isVPeriodic() else math.inf


def _surface_blend_curve(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    sides = []
    for key in _ENDS:
        found = _elements(document, [arguments[key]], ("Edge",))
        if len(found) != 1:
            raise GuardError("INVALID_ARGUMENT", f"{key} needs a subelement: it has several edges")
        if found[0].shape.isClosed():
            raise GuardError("INVALID_ARGUMENT", f"{found[0]} is closed and has no end")
        sides.append(found[0])
    # The ends that are next to each other, unless they are given.
    choices = [
        (_ends(sides[0].shape)[i].distanceToPoint(_ends(sides[1].shape)[j]), i, j)
        for i in range(2)
        for j in range(2)
        if arguments["start"].get("at", _ENDS[i]) == _ENDS[i]
        and arguments["end"].get("at", _ENDS[j]) == _ENDS[j]
        and (str(sides[0]) != str(sides[1]) or i != j)
    ]
    if not choices:
        raise GuardError("INVALID_ARGUMENT", "start and end are the same place")
    distance, *at = min(choices)
    if distance < _TOUCHING:
        raise GuardError("INVALID_ARGUMENT", "the curves already meet there")
    orders = [_CONTINUITIES[arguments[key].get("continuity", "curvature")] for key in _ENDS]
    sizes = [float(arguments[key].get("tension", 1.0)) for key in _ENDS]
    # Away from the first edge, and into the second one.
    signs = 1 if at[0] else -1, -1 if at[1] else 1

    def configure(feature) -> None:
        # Both first: the other properties already compute with them.
        feature.StartEdge, feature.EndEdge = ((side.obj, [side.name]) for side in sides)
        for name, end, order, size, sign in zip(
            ("Start", "End"), at, orders, sizes, signs
        ):
            setattr(feature, f"{name}Continuity", order)
            setattr(feature, f"{name}Parameter", float(end))
            setattr(feature, f"{name}Size", sign * size)

    def check(feature) -> dict:
        (curve,) = feature.Shape.Edges
        found = {}
        for key, element, end, order, sign, own in zip(
            _ENDS, sides, at, orders, signs, (curve.FirstParameter, curve.LastParameter)
        ):
            edge = element.shape
            there = (edge.FirstParameter, edge.LastParameter)[end]
            gap = curve.valueAt(own).distanceToPoint(edge.valueAt(there))
            angle = math.degrees(
                curve.tangentAt(own).getAngle(edge.Curve.tangent(there)[0] * sign)
            )
            bends = curve.curvatureAt(own), edge.curvatureAt(there)
            if (
                gap > _tolerance(arguments)
                or (order and angle > _SMOOTH)
                or (order > 1 and abs(bends[0] - bends[1]) > max(1e-4, 0.05 * max(bends)))
            ):
                raise GuardError(
                    "SURFACE_DOES_NOT_FIT", f"the curve does not continue {element} smoothly"
                )
            found[key] = {"edge": str(element), "at": _ENDS[end], "bend": round(angle, 4)}
        return {**found, "length": curve.Length}

    return _create(
        arguments,
        document,
        "surface_blend_curve",
        "Surface::FeatureBlendCurve",
        [side.obj for side in sides],
        configure,
        check,
    )


# ---------------------------------------------------------------------------
# Shells


def _edges_with_faces(shape) -> list:
    """Return (number, edge, faces it belongs to) without seams and points."""
    owners: dict = {}
    for face in shape.Faces:
        for edge in face.Edges:
            entry = owners.setdefault(edge.hashCode(), [])
            for other, faces in entry:
                if other.isSame(edge):
                    faces.append(face)
                    break
            else:
                entry.append((edge, [face]))
    result = []
    for number, edge in enumerate(shape.Edges, 1):
        if edge.Degenerated:
            continue
        for other, faces in owners.get(edge.hashCode(), ()):
            if other.isSame(edge):
                seam = len(faces) == 1 and edge.isSeam(faces[0])
                twice = len(faces) == 2 and faces[0].isSame(faces[1])
                if not seam and not twice:
                    result.append((number, edge, faces))
                break
    return result


def _open_edges(joints: list, frame=None) -> dict:
    free = [(number, edge) for number, edge, faces in joints if len(faces) == 1]
    listed = []
    for number, edge in free[:_MAX_LISTED]:
        spots = edge.discretize(5)
        gaps = []
        for other_number, other in free:
            if other_number != number and edge.distToShape(other)[0] < edge.Length / 2:
                gap = _distance(other, spots)
                gaps.append((gap, other_number))
        entry = {"edge": f"Edge{number}", "length": round(edge.Length, 4)}
        entry["middle"] = _point(spots[2], frame)
        # Two free edges side by side are a gap, not the rim of the surface.
        if gaps and min(gaps)[0] < 0.05 * edge.Length:
            entry["gap"] = round(min(gaps)[0], 6)
            entry["nearest"] = f"Edge{min(gaps)[1]}"
        listed.append(entry)
    result = {"open_edge_count": len(free), "open_edges": listed}
    gaps = [entry["gap"] for entry in listed if "gap" in entry]
    if gaps:
        result["largest_gap"] = max(gaps)
    return result


def _surface_sew(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    groups = [
        (reference, _elements(document, [reference], ("Face",)))
        for reference in arguments["faces"]
    ]
    elements = [element for _, group in groups for element in group]
    names = [str(element) for element in elements]
    if len(set(names)) != len(names):
        raise GuardError("INVALID_ARGUMENT", "a face is given twice")
    if len(elements) < 2:
        raise GuardError("INVALID_ARGUMENT", "sewing needs at least two faces")
    if len(elements) > _MAX_FACES:
        raise GuardError("TOO_LARGE", f"more than {_MAX_FACES} faces")
    solid = arguments.get("solid", False)
    whole = [group[0].obj for reference, group in groups if "subelement" not in reference]

    def configure(feature) -> None:
        feature.ShapeList = _links(elements)
        feature.Tolerance = float(arguments.get("tolerance", _TOUCHING))
        for obj in whole:
            obj.Visibility = False

    def check(feature) -> dict:
        shape = feature.Shape
        joints = _edges_with_faces(shape)
        rim = _open_edges(joints, _frame(elements[0].obj))
        if shape.ShapeType != "Shell" or len(shape.Shells) != 1:
            pieces = len(shape.Shells) + sum(face.ShapeType == "Face" for face in shape.SubShapes)
            raise GuardError(
                "NOT_JOINED",
                f"the faces stay {pieces} separate pieces; close the gaps or raise tolerance",
                rim,
            )
        found = {**rim, "closed": shape.isClosed(), "faces_used": len(elements)}
        if len(shape.Faces) != len(elements):
            raise GuardError("NOT_JOINED", "a face was lost while sewing", rim)
        if any(len(faces) > 2 for _, _, faces in joints):
            raise GuardError("NOT_A_SHELL", "more than two faces meet at one edge")
        if not solid:
            return found
        if not shape.isClosed():
            raise GuardError("NOT_CLOSED", "a solid needs a closed shell", rim)
        body = Part.makeSolid(shape)
        if body.Volume < 0:
            body.reverse()
        if not body.isValid() or body.Volume <= 0:
            raise GuardError("INVALID_SHAPE", "the closed shell makes no valid solid")
        invalid_before = guards.invalid_objects(document)
        made = document.addObject("Part::Feature", f"{feature.Name}Solid")
        container = feature.getParentGeoFeatureGroup()
        if container is not None:
            container.addObject(made)
        made.Shape = body
        feature.Visibility = False
        _recompute(document, invalid_before, {made.Name})
        found["solid"] = {
            "object": made.Name,
            "volume": body.Volume,
            "note": "a copy as it is now; it does not follow later changes of the faces",
        }
        return found

    sources = [element.obj for element in elements]
    return _create(
        arguments, document, "surface_sew", "Surface::Sewing", sources, configure, check
    )


def _smallest_radius(face):
    """Return (radius, point) where a face is bent the most, or None if it is flat."""
    surface = face.Surface
    u1, u2, v1, v2 = face.ParameterRange
    worst = None
    for i in range(1, 12):
        for j in range(1, 12):
            u, v = u1 + (u2 - u1) * i / 12, v1 + (v2 - v1) * j / 12
            try:
                if not face.isPartOfDomain(u, v):
                    continue
                bend = max(abs(surface.curvature(u, v, kind)) for kind in ("Max", "Min"))
            except Part.OCCError:
                continue
            if bend > 1e-7 and (worst is None or 1 / bend < worst[0]):
                worst = 1 / bend, surface.value(u, v)
    return worst


def _surface_inspect(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    obj = _source(document, arguments["object"])
    resolved = resolve_target_shape(document, object_name=obj.Name)
    shape = resolved.shape
    if not shape.Faces:
        raise GuardError("NO_FACES", f"{obj.Name} has no faces")
    if len(shape.Faces) > _MAX_FACES:
        raise GuardError("TOO_LARGE", f"{obj.Name} has more than {_MAX_FACES} faces")
    joints = _edges_with_faces(shape)
    counts = dict.fromkeys(("sharp", "tangent", "curvature", "unknown"), 0)
    seams = []
    names = {face.hashCode(): f"Face{number}" for number, face in enumerate(shape.Faces, 1)}
    for number, edge, faces in joints:
        if len(faces) != 2:
            continue
        joint = _joint(edge, *faces)
        counts[joint["joint"]] += 1
        sides = [names.get(face.hashCode()) for face in faces]
        seams.append({"edge": f"Edge{number}", "faces": sides, **joint})
    order = ("unknown", "sharp", "tangent", "curvature")
    seams.sort(key=lambda entry: (order.index(entry["joint"]), -(entry["angle"] or 0)))
    radii = []
    for number, face in enumerate(shape.Faces, 1):
        found = _smallest_radius(face)
        if found:
            radius, at = found
            radii.append({"face": f"Face{number}", "radius": round(radius, 4), "at": _point(at)})
    radii.sort(key=lambda entry: entry["radius"])
    return {
        "document": document.Name,
        "object": obj.Name,
        "is_valid": shape.isValid(),
        "face_count": len(shape.Faces),
        "area": shape.Area,
        "closed": bool(shape.isClosed()),
        **_open_edges(joints),
        "overloaded_edges": [f"Edge{number}" for number, _, faces in joints if len(faces) > 2],
        "joint_counts": counts,
        "joints": seams[:_MAX_LISTED],
        "smallest_radii": radii[:5],
        "state_token": compute_shape_state_token(resolved),
        "note": "A joint is sharp, tangent (same direction) or curvature (same bend too). A "
        "surface can be thickened to its inner side by less than its smallest radius.",
        "units": _UNITS,
    }


# ---------------------------------------------------------------------------
# Registration

_STATE_TOKEN = _string("state_token of the inspected object; needed with a subelement.")
_FIT_TOLERANCE = {
    **_LENGTH,
    "maximum": 10,
    "description": f"Largest distance in mm to what it is made from. {_FIT} if left out.",
}


def _reference(kinds: str, **more) -> dict:
    return _schema(
        {
            "object": _OBJECT,
            "subelement": _string(f"{kinds} of the object. Without it all of them count."),
            "state_token": _STATE_TOKEN,
            **more,
        },
        ("object",),
    )


def _list(item: dict, least: int, description: str) -> dict:
    return {
        "type": "array",
        "items": item,
        "minItems": least,
        "maxItems": 100,
        "description": description,
    }


def _tool_schema(properties: dict, required: tuple[str, ...]) -> dict:
    return _schema(
        {
            "document": _DOCUMENT,
            **properties,
            "name": _NAME,
            "label": _LABEL,
            "allow_clear_redo": _ALLOW_CLEAR_REDO,
        },
        required,
    )


_CONTINUITY = _choice(
    _CONTINUITIES, "position only touches, tangent has no crease, curvature bends alike too."
)
_BLEND_END = _reference(
    "EdgeN",
    at=_choice(_ENDS, "End of the edge. The one next to the other edge if left out."),
    continuity=_choice(_CONTINUITIES, "curvature if left out."),
    tension={
        "type": "number",
        "exclusiveMinimum": 0,
        "maximum": 10,
        "description": "How far the curve keeps the direction of the edge. 1 if left out.",
    },
)

_TOOLS = (
    (
        "surface_fill",
        _surface_fill,
        True,
        "Make a face inside a closed loop of edges, in any order and of any objects. With "
        "continuity tangent or curvature it continues the face that ends at that edge without a "
        "crease. through and points pull the face through more curves and places, as for a dome. "
        "The answer says how exactly it fits; what does not fit is not made.",
        _tool_schema(
            {
                "boundary": _list(
                    _reference(
                        "EdgeN",
                        continuity=_CONTINUITY,
                        face=_string("FaceN to continue, if several faces end at the edge."),
                    ),
                    1,
                    "Edges of the loop.",
                ),
                "through": _list(_reference("EdgeN or VertexN"), 1, "Curves inside the face."),
                "points": _list(
                    {
                        "type": "array",
                        "items": {"type": "number"},
                        "minItems": 3,
                        "maxItems": 3,
                    },
                    1,
                    "[x, y, z] places inside the face.",
                ),
                "style": _choice(
                    _STYLES,
                    "filled if left out. stretched and curved make a simple face of 2 to 4 edges; "
                    "curved is the rounder one.",
                ),
                "max_angle": {
                    "type": "number",
                    "exclusiveMinimum": 0,
                    "maximum": 90,
                    "description": f"Largest crease in deg that counts as tangent. {_SMOOTH:g} if "
                    "left out.",
                },
                "tolerance": _FIT_TOLERANCE,
            },
            ("boundary",),
        ),
    ),
    (
        "surface_loft",
        _surface_loft,
        True,
        "Lay a smooth surface over curves in the given order, as ribs under a skin. Whole objects "
        "are turned to run alike and can make a solid; single edges must run the same way.",
        _tool_schema(
            {
                "curves": _list(_reference("EdgeN"), 2, "Curves in their order."),
                "solid": _flag("Close the ends and make a solid. Needs closed curves."),
                "closed": _flag("Go on from the last curve to the first."),
                "ruled": _flag("Straight between the curves."),
                "tolerance": _FIT_TOLERANCE,
            },
            ("curves",),
        ),
    ),
    (
        "surface_extend",
        _surface_extend,
        True,
        "Make a larger copy of a face that goes on beyond its sides, to cut with it or to trim it "
        "later. Holes and slanted sides of the face are filled; the answer says if there were any.",
        _tool_schema(
            {
                "object": _OBJECT,
                "state_token": _STATE_TOKEN,
                "face": _string("FaceN to extend."),
                "distance": {**_LENGTH, "description": "How far in mm, along the surface."},
                "edges": {
                    "type": "array",
                    "items": _string("EdgeN of the face."),
                    "minItems": 1,
                    "maxItems": 4,
                    "description": "Only beyond these sides. All sides if left out.",
                },
                "tolerance": _FIT_TOLERANCE,
            },
            ("object", "state_token", "face", "distance"),
        ),
    ),
    (
        "surface_blend_curve",
        _surface_blend_curve,
        True,
        "Join the ends of two edges with a curve that continues both of them smoothly.",
        _tool_schema(
            {"start": _BLEND_END, "end": _BLEND_END, "tolerance": _FIT_TOLERANCE},
            ("start", "end"),
        ),
    ),
    (
        "surface_sew",
        _surface_sew,
        True,
        "Join faces that touch into one shell and report its open edges and gaps. With solid a "
        "closed shell also becomes a solid. For a wall of some thickness use part_modify with "
        "Offset3D and fill on the shell instead.",
        _tool_schema(
            {
                "faces": _list(_reference("FaceN"), 1, "Faces, or objects with all their faces."),
                "solid": _flag("Make a solid of the closed shell."),
                "tolerance": {
                    **_LENGTH,
                    "maximum": 1,
                    "description": "Largest gap in mm that is closed. Gaps are not filled but "
                    f"tolerated, so keep it small. {_TOUCHING} if left out.",
                },
            },
            ("faces",),
        ),
    ),
    (
        "surface_inspect",
        _surface_inspect,
        False,
        "Check the quality of a surface or shell: open edges and gaps, how smooth its faces meet, "
        "and where it is bent the most.",
        _schema({"document": _DOCUMENT, "object": _OBJECT}, ("object",)),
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
