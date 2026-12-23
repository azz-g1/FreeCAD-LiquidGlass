# SPDX-License-Identifier: LGPL-2.1-or-later

"""MCP tools that create sketches, add geometry and constraints, and report the solver.

Coordinates are ``[x, y]`` in the plane of the sketch, in mm. Angles are in deg,
counter-clockwise from the x axis.

Numbering
    Geometry and constraints are numbered from 0. Geometry ``-1`` is the x axis
    (its ``start`` point is the origin), ``-2`` the y axis and ``-3`` and below
    are external geometry. The constraint numbers in solver reports are 0-based
    too; FreeCAD's own ``ConflictingConstraints`` and its messages count from 1.

References
    ``object:FaceN``, ``object:EdgeN`` and ``object:VertexN`` need the
    ``state_token`` of the inspected shape.

Importing this module fails without Part or Sketcher, so that the provider is
then skipped as a whole.
"""

import contextlib
import math
import re

import FreeCAD
import Part
import Sketcher

from mcpserver import guards, live, protocol
from mcpserver.guards import GuardError
from mcpserver.tools_document import get_document, get_object
from mcpserver.tools_inspect import validate_subelement_reference

_UNITS = {"length": "mm", "angle": "deg"}
_PLANES = ("XY_Plane", "XZ_Plane", "YZ_Plane")
_DATUM_PLANES = ("PartDesign::Plane", "Part::DatumPlane", "App::Plane")
_POSITIONS = {"start": 1, "end": 2, "center": 3}
_NO_GEOMETRY = -2000
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_RESERVED_NAME = re.compile(r"Constraint[0-9]+")
_STATUS_TEXT = {
    0: "solved",
    -1: "solver_error",
    -2: "redundant_constraints",
    -3: "conflicting_constraints",
    -4: "over_constrained",
    -5: "malformed_constraints",
    -6: "invalid_geometry",
}
_DIMENSIONAL = ("Distance", "DistanceX", "DistanceY", "Radius", "Diameter", "Angle")

_ONE = ("first",)
_TWO = ("first", "second")
_POINT = ("first", "first_pos")
_POINT_OBJECT = (*_POINT, "second")
_POINTS = (*_POINT_OBJECT, "second_pos")
_LINE_OR_POINTS = (_ONE, _POINTS)
_RELATION = (_TWO, _POINT_OBJECT, _POINTS)
_AXIS_DISTANCE = (_ONE, _POINT, _POINTS)

# The accepted fields of each constraint type, in the order of Sketcher.Constraint().
_FORMS = {
    "Coincident": (_POINTS,),
    "Horizontal": _LINE_OR_POINTS,
    "Vertical": _LINE_OR_POINTS,
    "Parallel": (_TWO,),
    "Perpendicular": _RELATION,
    "Tangent": _RELATION,
    "Equal": (_TWO,),
    "Symmetric": ((*_POINTS, "third"), (*_POINTS, "third", "third_pos")),
    "PointOnObject": (_POINT_OBJECT,),
    "Distance": (_ONE, _TWO, _POINT_OBJECT, _POINTS),
    "DistanceX": _AXIS_DISTANCE,
    "DistanceY": _AXIS_DISTANCE,
    "Radius": (_ONE,),
    "Diameter": (_ONE,),
    "Angle": (_ONE, _TWO, _POINTS),
    "Block": (_ONE,),
}

# type: (required fields, optional fields). Every type also takes the common fields.
_COMMON_FIELDS = ("construction", "auto_constraints")
_GEOMETRY_FIELDS = {
    "line": (("start", "end"), ()),
    "rectangle": (("width", "height"), ("center", "corner")),
    "circle": ((), ("center", "radius", "diameter")),
    "arc": (("radius", "start_angle", "end_angle"), ("center",)),
    "slot": (("start", "end", "radius"), ()),
    "regular_polygon": (("sides", "radius"), ("center", "rotation")),
    "point": (("point",), ()),
    "fillet": (("first", "second", "radius"), ()),
    "external_geometry": (("reference",), ("state_token", "defining")),
}


# ---------------------------------------------------------------------------
# References


def _sketch(document, name: str):
    sketch = get_object(document, name)
    if not sketch.isDerivedFrom("Sketcher::SketchObject"):
        raise GuardError("NOT_A_SKETCH", f"{name} is not a sketch")
    return sketch


def _subelement(document, reference: str, token: str | None, kinds: tuple[str, ...]):
    """Return ``(object, subelement name)`` of a current ``object:SubN`` reference."""
    name, _, element = reference.rpartition(":")
    if not name or not re.fullmatch(f"(?:{'|'.join(kinds)})[1-9][0-9]*", element):
        wanted = " or ".join(f"object:{kind}N" for kind in kinds)
        raise GuardError("INVALID_REFERENCE", f"{reference!r} is not of the form {wanted}")
    if not token:
        raise GuardError(
            "STALE_REFERENCE",
            f"{reference} is a position in the current shape; pass the state_token of the "
            "inspected shape",
        )
    resolved, _shape = validate_subelement_reference(document, name, element, token)
    obj = resolved.target.obj
    if obj.Document != document:
        raise GuardError("INVALID_REFERENCE", f"{reference} is in another document")
    return obj, element


def _body_of(obj):
    """Return the Body that holds ``obj``, or None."""
    for body in obj.Document.Objects:
        if not body.isDerivedFrom("PartDesign::Body"):
            continue
        if obj in body.Group or (body.Origin and obj in body.Origin.OriginFeatures):
            return body
    return None


# ---------------------------------------------------------------------------
# Solver reports


def _numbers(tags) -> list[int]:
    return sorted({tag - 1 for tag in tags if tag > 0})


def _diagnostics(sketch, status: int) -> dict:
    return {
        "solve_status": status,
        "solve_status_text": _STATUS_TEXT.get(status, "unknown"),
        "dof": sketch.DoF,
        # FreeCAD only updates the property after a successful solve.
        "fully_constrained": status == 0 and bool(sketch.FullyConstrained),
        "conflicting_constraints": _numbers(sketch.ConflictingConstraints),
        "redundant_constraints": _numbers(sketch.RedundantConstraints),
        "partially_redundant_constraints": _numbers(sketch.PartiallyRedundantConstraints),
        "malformed_constraints": _numbers(sketch.MalformedConstraints),
    }


def _require_solution(diagnostics: dict) -> None:
    """Refuse a sketch that FreeCAD cannot use."""
    for key, code, text in (
        ("conflicting_constraints", "SKETCH_CONFLICT", "conflicting"),
        ("redundant_constraints", "SKETCH_REDUNDANT", "redundant"),
        ("malformed_constraints", "SKETCH_MALFORMED", "malformed"),
    ):
        if diagnostics[key]:
            raise GuardError(
                code, f"the sketch would have {text} constraints: {diagnostics[key]}", diagnostics
            )
    if diagnostics["solve_status"] != 0:
        raise GuardError(
            "SKETCH_SOLVE_FAILED",
            f"the sketch cannot be solved: {diagnostics['solve_status_text']}",
            diagnostics,
        )


def _change(document, sketch, tool: str, arguments: dict, mutate) -> tuple[object, dict]:
    """Run ``mutate`` on ``sketch`` as one undo step."""
    tolerated = ()
    if arguments.get("allow_conflicts", False):
        # A conflicting sketch fails to recompute, and so does what is built on it.
        tolerated = {sketch.Name} | {obj.Name for obj in sketch.InListRecursive}

    def run():
        # Adding or deleting a Block constraint changes the geometry in place, which
        # abort does not undo. A first write records the geometry as it is now.
        if sketch.GeometryCount:
            sketch.setConstruction(0, sketch.getConstruction(0))
        return mutate()

    try:
        return guards.transacted_mutation(
            document,
            tool,
            run,
            allow_clear_redo=arguments.get("allow_clear_redo", False),
            tolerated=tolerated,
            edited=sketch,
        )
    except GuardError as error:
        if (error.details or {}).get("rolled_back"):
            # Unlike undo, abort leaves the sketch to its next execution to accept
            # the restored geometry and constraints.
            with contextlib.suppress(Exception):
                sketch.recompute()
        raise


def _solved(sketch, arguments: dict) -> dict:
    """Solve inside a transaction and apply the conflict policy."""
    diagnostics = _diagnostics(sketch, sketch.solve())
    if not arguments.get("allow_conflicts", False):
        _require_solution(diagnostics)
    return diagnostics


def _result(document, sketch, **values) -> dict:
    return {
        "document": document.Name,
        "sketch": sketch.Name,
        "geometry_count": sketch.GeometryCount,
        "constraint_count": sketch.ConstraintCount,
        "units": _UNITS,
        **values,
    }


# ---------------------------------------------------------------------------
# create_sketch


def _placement_info(placement) -> dict:
    yaw, pitch, roll = placement.Rotation.toEuler()
    base = placement.Base
    return {
        "x": base.x + 0.0,
        "y": base.y + 0.0,
        "z": base.z + 0.0,
        "yaw": yaw + 0.0,
        "pitch": pitch + 0.0,
        "roll": roll + 0.0,
    }


def _create_sketch(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    support = arguments.get("support", "XY_Plane")
    body = None
    if "body" in arguments:
        body = get_object(document, arguments["body"])
        if not body.isDerivedFrom("PartDesign::Body"):
            raise GuardError("NOT_A_BODY", f"{body.Name} is not a PartDesign Body")

    target = None  # the support object; None for an origin plane of the Body
    element = ""
    if ":" in support:
        target, element = _subelement(
            document, support, arguments.get("state_token"), ("Face",)
        )
    elif support not in _PLANES:
        target = get_object(document, support)
        if not any(target.isDerivedFrom(type_name) for type_name in _DATUM_PLANES):
            raise GuardError(
                "INVALID_REFERENCE",
                f"{support} is not a plane; pass {', '.join(_PLANES)}, a datum plane or "
                "object:FaceN",
            )

    container = body
    if target is not None:
        owner = _body_of(target)
        if body is None:
            container = owner if owner is not None else target.getParentGeoFeatureGroup()
        elif owner != body:
            raise GuardError(
                "SUPPORT_OUTSIDE_BODY", f"{target.Name} does not belong to {body.Name}"
            )

    def mutate():
        parent = container
        if target is None and parent is None:
            parent = document.addObject("PartDesign::Body", "Body")
        sketch = document.addObject("Sketcher::SketchObject", arguments.get("name", "Sketch"))
        if parent is not None:
            parent.addObject(sketch)
        plane = target
        if plane is None:
            plane = next(f for f in parent.Origin.OriginFeatures if f.Role == support)
        sketch.AttachmentSupport = [(plane, element)]
        map_mode = arguments.get("map_mode", "FlatFace")
        if map_mode not in sketch.getEnumerationsOfProperty("MapMode"):
            raise GuardError("INVALID_MAP_MODE", f"there is no map mode named {map_mode}")
        sketch.MapMode = map_mode
        offset = arguments.get("attachment_offset")
        if offset:
            sketch.AttachmentOffset = FreeCAD.Placement(
                FreeCAD.Vector(offset.get("x", 0), offset.get("y", 0), offset.get("z", 0)),
                FreeCAD.Rotation(
                    offset.get("yaw", 0), offset.get("pitch", 0), offset.get("roll", 0)
                ),
            )
        return sketch, parent, plane

    names_before = {obj.Name for obj in document.Objects}
    (sketch, parent, plane), summary = guards.transacted_mutation(
        document, "create_sketch", mutate, allow_clear_redo=arguments.get("allow_clear_redo", False)
    )
    is_body = parent is not None and parent.isDerivedFrom("PartDesign::Body")
    return _result(
        document,
        sketch,
        body=parent.Name if is_body else None,
        body_created=is_body and parent.Name not in names_before,
        support={"object": plane.Name, "subelement": element or None},
        map_mode=sketch.MapMode,
        placement=_placement_info(sketch.Placement),
        **summary,
    )


# ---------------------------------------------------------------------------
# sketch_add_geometry


def _check_fields(item: dict) -> None:
    kind = item["type"]
    required, optional = _GEOMETRY_FIELDS[kind]
    missing = [name for name in required if name not in item]
    unknown = sorted(set(item) - {"type", *_COMMON_FIELDS, *required, *optional})
    if missing or unknown:
        raise GuardError(
            "INVALID_GEOMETRY",
            f"{kind} needs {list(required)} and accepts {[*optional, *_COMMON_FIELDS]}; "
            f"missing {missing}, not accepted {unknown}",
        )
    if kind == "fillet" and not item.get("auto_constraints", True):
        raise GuardError("INVALID_GEOMETRY", "FreeCAD always adds the constraints of a fillet")
    if kind == "circle" and ("radius" in item) == ("diameter" in item):
        raise GuardError("INVALID_GEOMETRY", "a circle needs either radius or diameter")
    if kind == "rectangle" and "center" in item and "corner" in item:
        raise GuardError("INVALID_GEOMETRY", "a rectangle takes center or corner, not both")


def _vector(point) -> object:
    return FreeCAD.Vector(point[0], point[1], 0)


def _polar(center, radius: float, angle: float) -> object:
    return center + FreeCAD.Vector(radius * math.cos(angle), radius * math.sin(angle), 0)


def _circle(center, radius: float) -> object:
    return Part.Circle(center, FreeCAD.Vector(0, 0, 1), radius)


def _add(sketch, geometry: list, construction: bool) -> list[int]:
    return list(sketch.addGeometry(geometry, construction))


def _constrain(sketch, item: dict, constraints: list) -> list[int]:
    if not item.get("auto_constraints", True):
        return []
    return list(sketch.addConstraint(constraints))


def _rectangle(sketch, item: dict, construction: bool) -> tuple[list, list]:
    width, height = item["width"], item["height"]
    if "corner" in item:
        low = _vector(item["corner"])
    else:
        low = _vector(item.get("center", (0, 0))) - FreeCAD.Vector(width / 2, height / 2, 0)
    corners = [
        low,
        low + FreeCAD.Vector(width, 0, 0),
        low + FreeCAD.Vector(width, height, 0),
        low + FreeCAD.Vector(0, height, 0),
    ]
    # bottom, right, top, left
    lines = _add(
        sketch,
        [Part.LineSegment(corners[i], corners[(i + 1) % 4]) for i in range(4)],
        construction,
    )
    constraints = [
        Sketcher.Constraint("Coincident", lines[i], 2, lines[(i + 1) % 4], 1) for i in range(4)
    ]
    constraints += [
        Sketcher.Constraint("Horizontal" if i % 2 == 0 else "Vertical", lines[i])
        for i in range(4)
    ]
    return lines, _constrain(sketch, item, constraints)


def _slot(sketch, item: dict, construction: bool) -> tuple[list, list]:
    start, end, radius = _vector(item["start"]), _vector(item["end"]), item["radius"]
    axis = end - start
    if axis.Length < 1e-7:
        raise GuardError("INVALID_GEOMETRY", "the ends of a slot must differ")
    angle = math.atan2(axis.y, axis.x)
    quarter = math.pi / 2
    first, bottom, second, top = _add(
        sketch,
        [
            Part.ArcOfCircle(_circle(start, radius), angle + quarter, angle + 3 * quarter),
            Part.LineSegment(
                _polar(start, radius, angle - quarter), _polar(end, radius, angle - quarter)
            ),
            Part.ArcOfCircle(_circle(end, radius), angle - quarter, angle + quarter),
            Part.LineSegment(
                _polar(end, radius, angle + quarter), _polar(start, radius, angle + quarter)
            ),
        ],
        construction,
    )
    chain = (first, bottom, second, top)
    constraints = [
        Sketcher.Constraint("Tangent", chain[i], 2, chain[(i + 1) % 4], 1) for i in range(4)
    ]
    constraints.append(Sketcher.Constraint("Equal", first, second))
    return list(chain), _constrain(sketch, item, constraints)


def _regular_polygon(sketch, item: dict, construction: bool) -> tuple[list, list]:
    sides, radius = item["sides"], item["radius"]
    center = _vector(item.get("center", (0, 0)))
    rotation = math.radians(item.get("rotation", 0))
    points = [_polar(center, radius, rotation + 2 * math.pi * i / sides) for i in range(sides)]
    lines = _add(
        sketch,
        [Part.LineSegment(points[i], points[(i + 1) % sides]) for i in range(sides)],
        construction,
    )
    circle = _add(sketch, [_circle(center, radius)], True)[0]
    constraints = [
        Sketcher.Constraint("Coincident", lines[i], 2, lines[(i + 1) % sides], 1)
        for i in range(sides)
    ]
    constraints += [Sketcher.Constraint("Equal", lines[0], line) for line in lines[1:]]
    constraints += [Sketcher.Constraint("PointOnObject", line, 2, circle) for line in lines]
    return [*lines, circle], _constrain(sketch, item, constraints)


def _fillet(sketch, item: dict, construction: bool) -> tuple[list, list]:
    midpoints = []
    for number in (item["first"], item["second"]):
        geometry = sketch.Geometry[number] if 0 <= number < sketch.GeometryCount else None
        if not isinstance(geometry, Part.LineSegment):
            raise GuardError("INVALID_GEOMETRY", f"geometry {number} is not a line of the sketch")
        midpoints.append((geometry.StartPoint + geometry.EndPoint) * 0.5)
    geometry_before = sketch.GeometryCount
    try:
        sketch.fillet(item["first"], item["second"], *midpoints, float(item["radius"]))
    except Exception as error:
        raise GuardError("INVALID_GEOMETRY", f"the fillet failed: {error}") from error
    added = list(range(geometry_before, sketch.GeometryCount))
    if construction:
        for number in added:
            sketch.setConstruction(number, True)
    # FreeCAD replaces and renumbers constraints here, so none are reported as added.
    return added, []


def _add_item(sketch, item: dict, external) -> tuple[list, list]:
    """Add one item and return the numbers of its geometry and constraints."""
    kind = item["type"]
    construction = item.get("construction", False)
    if kind == "rectangle":
        return _rectangle(sketch, item, construction)
    if kind == "slot":
        return _slot(sketch, item, construction)
    if kind == "regular_polygon":
        return _regular_polygon(sketch, item, construction)
    if kind == "fillet":
        return _fillet(sketch, item, construction)
    if kind == "external_geometry":
        obj, element = external
        before = len(sketch.ExternalGeo)
        try:
            sketch.addExternal(obj.Name, element, item.get("defining", False))
        except Exception as error:
            raise GuardError("INVALID_REFERENCE", str(error)) from error
        return [-(i + 1) for i in range(before, len(sketch.ExternalGeo))], []
    if kind == "line":
        geometry = Part.LineSegment(_vector(item["start"]), _vector(item["end"]))
    elif kind == "circle":
        radius = item["radius"] if "radius" in item else item["diameter"] / 2
        geometry = _circle(_vector(item.get("center", (0, 0))), radius)
    elif kind == "arc":
        if (item["end_angle"] - item["start_angle"]) % 360 == 0:
            raise GuardError("INVALID_GEOMETRY", "an arc needs two different angles")
        geometry = Part.ArcOfCircle(
            _circle(_vector(item.get("center", (0, 0))), item["radius"]),
            math.radians(item["start_angle"]),
            math.radians(item["end_angle"]),
        )
    else:
        geometry = Part.Point(_vector(item["point"]))
    return _add(sketch, [geometry], construction), []


def _sketch_add_geometry(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    sketch = _sketch(document, arguments["sketch"])
    items = arguments["geometry"]
    for item in items:
        _check_fields(item)
    # Every reference is checked while the document is still unchanged.
    external = {
        index: _subelement(
            document, item["reference"], item.get("state_token"), ("Face", "Edge", "Vertex")
        )
        for index, item in enumerate(items)
        if item["type"] == "external_geometry"
    }

    def mutate():
        added = []
        for index, item in enumerate(items):
            geometry, constraints = _add_item(sketch, item, external.get(index))
            live.drawn(sketch, item["type"], geometry)
            added.append(
                {"type": item["type"], "geometry": geometry, "constraints": constraints}
            )
        return added, _solved(sketch, arguments)

    (added, diagnostics), summary = _change(
        document, sketch, "sketch_add_geometry", arguments, mutate
    )
    return _result(document, sketch, added=added, solver=diagnostics, **summary)


# ---------------------------------------------------------------------------
# Constraints


def _build_constraint(item: dict) -> object:
    kind = item["type"]
    dimensional = kind in _DIMENSIONAL
    present = set(item) - {"type", "name", "value"}
    form = next((form for form in _FORMS[kind] if set(form) == present), None)
    if form is None or dimensional != ("value" in item):
        needed = " or ".join(str(list(form)) for form in _FORMS[kind])
        value = " and value" if dimensional else " and no value"
        raise GuardError("INVALID_CONSTRAINT", f"{kind} takes {needed}{value}")
    arguments = [_POSITIONS[item[key]] if key.endswith("_pos") else item[key] for key in form]
    if dimensional:
        value = float(item["value"])
        if (kind in ("Radius", "Diameter") and value <= 0) or (kind == "Distance" and not value):
            raise GuardError("INVALID_CONSTRAINT", f"{value} is not a valid {kind}")
        arguments.append(math.radians(value) if kind == "Angle" else value)
    # FreeCAD stores the Block state on the geometry, which the axes do not allow.
    if kind == "Block" and item["first"] < 0:
        raise GuardError("INVALID_CONSTRAINT", "only geometry of the sketch can be blocked")
    constraint = Sketcher.Constraint(kind, *arguments)
    if "name" in item:
        constraint.Name = item["name"]
    return constraint


def _check_names(sketch, items: list) -> None:
    used = {constraint.Name for constraint in sketch.Constraints if constraint.Name}
    for item in items:
        name = item.get("name")
        if name is None:
            continue
        if not _NAME.fullmatch(name) or _RESERVED_NAME.fullmatch(name):
            raise GuardError("INVALID_NAME", f"{name!r} cannot be used as a constraint name")
        if name in used:
            raise GuardError("DUPLICATE_NAME", f"a constraint is already named {name}")
        used.add(name)


def _sketch_add_constraints(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    sketch = _sketch(document, arguments["sketch"])
    items = arguments["constraints"]
    _check_names(sketch, items)
    constraints = [_build_constraint(item) for item in items]

    def mutate():
        try:
            added = list(sketch.addConstraint(constraints))
        except IndexError as error:
            raise GuardError(
                "INVALID_CONSTRAINT", f"a constraint names geometry that does not exist: {error}"
            ) from error
        diagnostics = _solved(sketch, arguments)
        live.pause(document)
        return added, diagnostics

    (added, diagnostics), summary = _change(
        document, sketch, "sketch_add_constraints", arguments, mutate
    )
    return _result(document, sketch, added=added, solver=diagnostics, **summary)


def _find_constraint(sketch, arguments: dict) -> int:
    if ("index" in arguments) == ("name" in arguments):
        raise GuardError("INVALID_ARGUMENT", "pass either index or name")
    constraints = sketch.Constraints
    if "index" in arguments:
        if arguments["index"] < len(constraints):
            return arguments["index"]
        wanted = arguments["index"]
    else:
        wanted = arguments["name"]
        for index, constraint in enumerate(constraints):
            if constraint.Name == wanted:
                return index
    raise GuardError("CONSTRAINT_NOT_FOUND", f"{sketch.Name} has no constraint {wanted}")


def _expression_of(sketch, index: int, name: str) -> str | None:
    paths = {f"Constraints[{index}]"} | ({f"Constraints.{name}"} if name else set())
    return next(
        (text for path, text in sketch.ExpressionEngine if path.lstrip(".") in paths), None
    )


def _sketch_modify_constraint(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    sketch = _sketch(document, arguments["sketch"])
    delete = arguments.get("delete", False)
    if delete == ("value" in arguments):
        raise GuardError("INVALID_ARGUMENT", "pass either value or delete=true")
    index = _find_constraint(sketch, arguments)
    constraint = sketch.Constraints[index]
    kind, name = constraint.Type, constraint.Name

    if not delete:
        if kind not in _DIMENSIONAL:
            raise GuardError("NOT_DIMENSIONAL", f"a {kind} constraint has no value")
        if not constraint.Driving:
            raise GuardError(
                "NOT_DRIVING", "a reference constraint only measures; its value cannot be set"
            )
        expression = _expression_of(sketch, index, name)
        if expression is not None:
            raise GuardError(
                "CONSTRAINT_HAS_EXPRESSION",
                f"the value is driven by {expression!r}; change it with set_expression",
            )
        value = float(arguments["value"])
        if (kind in ("Radius", "Diameter") and value <= 0) or (kind == "Distance" and not value):
            raise GuardError("INVALID_CONSTRAINT", f"{value} is not a valid {kind}")
        datum = math.radians(value) if kind == "Angle" else value

    def mutate():
        if delete:
            sketch.delConstraint(index)
            return _solved(sketch, arguments)
        refusal = None
        try:
            sketch.setDatum(index, datum)
        except ValueError as error:
            refusal = str(error)
        # setDatum restores the old value of what it cannot solve, and raises for only
        # some of the reasons. The report is that of the refused value until the next solve.
        if refusal or abs(sketch.Constraints[index].Value - datum) > 1e-9:
            _require_solution(_diagnostics(sketch, _stored_status(sketch)))
            raise GuardError("SKETCH_SOLVE_FAILED", refusal or "the value cannot be solved")
        return _solved(sketch, arguments)

    diagnostics, summary = _change(
        document, sketch, "sketch_modify_constraint", arguments, mutate
    )
    return _result(
        document,
        sketch,
        operation="delete" if delete else "set_value",
        index=index,
        name=name or None,
        type=kind,
        value=None if delete else value,
        solver=diagnostics,
        **summary,
    )


# ---------------------------------------------------------------------------
# get_sketch_info


def _xy(vector) -> list[float]:
    return [vector.x + 0.0, vector.y + 0.0]


def _geometry_info(geometry, number: int, construction: bool) -> dict:
    kind = type(geometry).__name__
    entry = {"index": number, "type": kind, "construction": construction}
    if isinstance(geometry, Part.Point):
        entry["point"] = [geometry.X + 0.0, geometry.Y + 0.0]
        return entry
    if hasattr(geometry, "Center"):
        entry["center"] = _xy(geometry.Center)
    if hasattr(geometry, "Radius"):
        entry["radius"] = geometry.Radius
    if kind != "Circle" and hasattr(geometry, "FirstParameter"):
        start = geometry.value(geometry.FirstParameter)
        end = geometry.value(geometry.LastParameter)
        # An arc with a reversed axis runs clockwise; the sketch counts it the other way.
        if hasattr(geometry, "Center") and geometry.Axis.z < 0:
            start, end = end, start
        entry["start"], entry["end"] = _xy(start), _xy(end)
    return entry


def _constraint_info(constraint, index: int) -> dict:
    entry = {"index": index, "name": constraint.Name or None, "type": constraint.Type}
    positions = {number: name for name, number in _POSITIONS.items()}
    for key, attribute in (("first", "First"), ("second", "Second"), ("third", "Third")):
        number = getattr(constraint, attribute)
        if number != _NO_GEOMETRY:
            entry[key] = number
            position = getattr(constraint, f"{attribute}Pos")
            if position:
                entry[f"{key}_pos"] = positions.get(position, position)
    if constraint.Type in _DIMENSIONAL:
        value = constraint.Value
        entry["value"] = math.degrees(value) if constraint.Type == "Angle" else value
        entry["driving"] = constraint.Driving
    entry["active"] = constraint.IsActive
    return entry


def _stored_status(sketch) -> int:
    """Return the status of the last solve, which FreeCAD does not keep as such."""
    if sketch.DoF < 0:
        return -4
    if sketch.ConflictingConstraints:
        return -3
    if sketch.MalformedConstraints:
        return -5
    if sketch.RedundantConstraints:
        return -2
    return -1 if "Invalid" in sketch.State else 0


def _solve_restored(document, sketch) -> bool:
    """Run the solver of a sketch that was loaded and not solved since.

    Return False if its report stays unknown. No undo step is made.
    """
    never_solved = (
        sketch.GeometryCount > 0
        and sketch.DoF == 0
        and not sketch.FullyConstrained
        and "Invalid" not in sketch.State
        and not sketch.ConflictingConstraints
        and not sketch.RedundantConstraints
        and not sketch.MalformedConstraints
    )
    if not never_solved:
        return True
    try:
        guards.require_no_transaction(document)
    except GuardError:
        return False  # solving would add to somebody else's undo step
    touched = "Touched" in sketch.State
    sketch.solve()
    if not touched:
        sketch.purgeTouched()
    return True


def _get_sketch_info(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    sketch = _sketch(document, arguments["sketch"])
    if _solve_restored(document, sketch):
        solver = _diagnostics(sketch, _stored_status(sketch))
    else:
        solver = dict.fromkeys(_diagnostics(sketch, 0))
    constraints = sketch.Constraints
    body = _body_of(sketch)
    external = sketch.ExternalGeo
    return _result(
        document,
        sketch,
        body=body.Name if body else None,
        map_mode=sketch.MapMode,
        support=[
            {"object": obj.Name, "subelements": [sub for sub in subs if sub]}
            for obj, subs in sketch.AttachmentSupport
        ],
        attachment_offset=_placement_info(sketch.AttachmentOffset),
        placement=_placement_info(sketch.Placement),
        error=sketch.getStatusString() if "Invalid" in sketch.State else None,
        **solver,
        geometry=[
            _geometry_info(geometry, number, sketch.getConstruction(number))
            for number, geometry in enumerate(sketch.Geometry)
        ],
        # The first two are the axes.
        external_geometry=[
            _geometry_info(external[i], -(i + 1), True) for i in range(2, len(external))
        ],
        external_references=[
            {"object": obj.Name, "subelements": list(subs)}
            for obj, subs in sketch.ExternalGeometry
        ],
        constraints=[_constraint_info(item, index) for index, item in enumerate(constraints)],
        expressions={path: text for path, text in sketch.ExpressionEngine},
    )


# ---------------------------------------------------------------------------
# Registration


def _string(description: str) -> dict:
    return {"type": "string", "minLength": 1, "description": description}


def _flag(description: str, default: bool = False) -> dict:
    return {"type": "boolean", "default": default, "description": description}


def _schema(properties: dict, required: tuple[str, ...] = ()) -> dict:
    return {
        "type": "object",
        "properties": properties,
        "required": list(required),
        "additionalProperties": False,
    }


def _batch(item: dict) -> dict:
    return {"type": "array", "items": item, "minItems": 1, "maxItems": 200}


_DOCUMENT = _string("Internal name of the document. Defaults to the active document.")
_SKETCH = _string("Internal name of the sketch.")
_TOKEN = _string("state_token of the inspected shape; required with object:FaceN, EdgeN, VertexN.")
_ALLOW_CLEAR_REDO = _flag(
    "Allow the change although it discards the redo history. The history is lost even if the "
    "change then fails and is rolled back."
)
_ALLOW_CONFLICTS = _flag(
    "Keep a sketch that has conflicting, redundant or malformed constraints, to inspect it. "
    "Such a sketch fails to recompute."
)
_XY = {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 2}
_LENGTH = {"type": "number", "exclusiveMinimum": 0}
_NUMBER = {"type": "number"}
_GEOMETRY_NUMBER = {"type": "integer", "minimum": -1000}
_POSITION = {"type": "string", "enum": list(_POSITIONS)}

_GEOMETRY_ITEM = _schema(
    {
        "type": {"type": "string", "enum": list(_GEOMETRY_FIELDS)},
        "construction": _flag("Construction geometry, which is no part of the profile."),
        "start": _XY,
        "end": _XY,
        "center": _XY,
        "corner": {**_XY, "description": "Lower left corner of a rectangle that is not centred."},
        "point": _XY,
        "width": _LENGTH,
        "height": _LENGTH,
        "radius": _LENGTH,
        "diameter": _LENGTH,
        "start_angle": _NUMBER,
        "end_angle": _NUMBER,
        "rotation": {**_NUMBER, "description": "Angle of the first corner of a polygon."},
        "sides": {"type": "integer", "minimum": 3, "maximum": 100},
        "first": {"type": "integer", "minimum": 0, "description": "First line of a fillet."},
        "second": {"type": "integer", "minimum": 0, "description": "Second line of a fillet."},
        "auto_constraints": _flag(
            "Add the constraints that keep the shape of a rectangle, slot or regular polygon. "
            "Lines, circles, arcs and points have none.",
            True,
        ),
        "reference": _string("External geometry: object:FaceN, object:EdgeN or object:VertexN."),
        "state_token": _TOKEN,
        "defining": _flag("External geometry that is part of the profile."),
    },
    ("type",),
)

_CONSTRAINT_ITEM = _schema(
    {
        "type": {"type": "string", "enum": list(_FORMS)},
        "name": _string("Name, so that set_expression can address it as Constraints.name."),
        "first": _GEOMETRY_NUMBER,
        "first_pos": _POSITION,
        "second": _GEOMETRY_NUMBER,
        "second_pos": _POSITION,
        "third": _GEOMETRY_NUMBER,
        "third_pos": _POSITION,
        "value": {**_NUMBER, "description": "Dimension in mm, or in deg for Angle."},
    },
    ("type",),
)

_CONSTRAINT_HELP = (
    "Fields per type: " + "; ".join(
        f"{kind} {' | '.join(','.join(form) for form in forms)}" for kind, forms in _FORMS.items()
    )
    + ". Distance, DistanceX, DistanceY, Radius, Diameter and Angle also need value. Geometry "
    "-1 is the x axis (its start is the origin), -2 the y axis, -3 and below external geometry."
)

# (name, handler, mutates, description, input schema)
_TOOLS = (
    (
        "create_sketch",
        _create_sketch,
        True,
        "Create a sketch on an origin plane of a Body, on a datum plane or on a planar face.",
        _schema(
            {
                "document": _DOCUMENT,
                "name": _string("Wanted internal name; FreeCAD may change it to keep it unique."),
                "body": _string(
                    "Body that gets the sketch. Without it, a face or datum plane decides, and "
                    "an origin plane gets a new Body."
                ),
                "support": _string(
                    "XY_Plane (default), XZ_Plane, YZ_Plane, the name of a datum plane, or "
                    "object:FaceN."
                ),
                "state_token": _TOKEN,
                "map_mode": _string("Attachment mode. Defaults to FlatFace."),
                "attachment_offset": _schema(
                    {name: _NUMBER for name in ("x", "y", "z", "yaw", "pitch", "roll")}
                ),
                "allow_clear_redo": _ALLOW_CLEAR_REDO,
            }
        ),
    ),
    (
        "sketch_add_geometry",
        _sketch_add_geometry,
        True,
        "Add lines, rectangles, circles, arcs, slots, regular polygons, points, fillets and "
        "external geometry, as one undo step. Returns the numbers of what was added.",
        _schema(
            {
                "document": _DOCUMENT,
                "sketch": _SKETCH,
                "geometry": _batch(_GEOMETRY_ITEM),
                "allow_clear_redo": _ALLOW_CLEAR_REDO,
            },
            ("sketch", "geometry"),
        ),
    ),
    (
        "sketch_add_constraints",
        _sketch_add_constraints,
        True,
        "Add constraints as one undo step and solve. A conflict leaves the sketch unchanged. "
        + _CONSTRAINT_HELP,
        _schema(
            {
                "document": _DOCUMENT,
                "sketch": _SKETCH,
                "constraints": _batch(_CONSTRAINT_ITEM),
                "allow_conflicts": _ALLOW_CONFLICTS,
                "allow_clear_redo": _ALLOW_CLEAR_REDO,
            },
            ("sketch", "constraints"),
        ),
    ),
    (
        "sketch_modify_constraint",
        _sketch_modify_constraint,
        True,
        "Change the value of a dimensional constraint, or delete a constraint. A value that "
        "cannot be solved is always refused.",
        _schema(
            {
                "document": _DOCUMENT,
                "sketch": _SKETCH,
                "index": {"type": "integer", "minimum": 0},
                "name": _string("Constraint name. Pass this or index."),
                "value": {**_NUMBER, "description": "New value in mm, or in deg for Angle."},
                "delete": _flag("Delete the constraint."),
                "allow_conflicts": _ALLOW_CONFLICTS,
                "allow_clear_redo": _ALLOW_CLEAR_REDO,
            },
            ("sketch",),
        ),
    ),
    (
        "get_sketch_info",
        _get_sketch_info,
        False,
        "Solver status, degrees of freedom, conflicting and redundant constraints, geometry and "
        "constraints of a sketch. Constraint numbers are 0-based.",
        _schema({"document": _DOCUMENT, "sketch": _SKETCH}, ("sketch",)),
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
