# SPDX-License-Identifier: LGPL-2.1-or-later

"""MCP tools for the Draft workbench: curves, text as geometry, arrays and notes.

Draft always works in the active document and selects what it makes. ``_drafting``
makes the wanted document active for that long and gives the user's selection back.
"""

import contextlib
import difflib
import functools
import math
from pathlib import Path

import Draft
import FreeCAD

from mcpserver import arabic, guards, protocol
from mcpserver.guards import GuardError
from mcpserver.tools_document import get_document, get_object
from mcpserver.tools_inspect import resolve_target_shape, validate_subelement_reference
from mcpserver.tools_part import (
    _ALLOW_CLEAR_REDO,
    _DOCUMENT,
    _LABEL,
    _LENGTH,
    _NAME,
    _OBJECT,
    _PLACEMENT,
    _UNITS,
    _choice,
    _container,
    _direction,
    _flag,
    _mutate,
    _names,
    _new_placement,
    _recompute,
    _schema,
    _shape_info,
    _shaped,
    _string,
    _token,
    _triple,
    _vector,
)

_MAX_COPIES = 2000
_MAX_SKETCH_EDGES = 1000
_FONT_FOLDERS = (
    "/System/Library/Fonts",
    "/System/Library/Fonts/Supplemental",
    "/Library/Fonts",
    "~/Library/Fonts",
)


@contextlib.contextmanager
def _drafting(document):
    active = FreeCAD.ActiveDocument
    selected = []
    if FreeCAD.GuiUp:
        import FreeCADGui

        selected = [
            (item.Object, item.SubElementNames or ("",))
            for item in FreeCADGui.Selection.getSelectionEx("*", 0)
        ]
    if active != document:
        FreeCAD.setActiveDocument(document.Name)
    try:
        yield
    finally:
        if FreeCAD.GuiUp:
            FreeCADGui.Selection.clearSelection()
            for obj, names in selected:
                for name in names:
                    FreeCADGui.Selection.addSelection(obj, name)
        if active is not None and active != document:
            FreeCAD.setActiveDocument(active.Name)


def _made(arguments: dict, document, tool: str, container, make) -> dict:
    """Add the object that ``make()`` returns as one undo step."""

    def change():
        invalid_before = guards.invalid_objects(document)
        with _drafting(document):
            feature = make()
        if feature is None:
            raise GuardError("DRAFT_FAILED", "Draft made nothing of these values")
        if "label" in arguments:
            feature.Label = arguments["label"]
        if container is not None and feature.getParentGeoFeatureGroup() is None:
            container.addObject(feature)
        count = _recompute(document, invalid_before, {feature.Name})
        shape = feature.Shape
        if shape.isNull() or not shape.Vertexes:
            raise GuardError("EMPTY_SHAPE", f"{feature.Name} has an empty result")
        if not shape.isValid():
            raise GuardError(
                "INVALID_SHAPE", f"{feature.Name} is not valid; its lines may cross each other"
            )
        return feature, count, _token(document, feature)

    (feature, count, token), summary = _mutate(arguments, document, tool, change)
    return {
        "document": document.Name,
        "object": feature.Name,
        "label": feature.Label,
        "type_id": feature.TypeId,
        **_shape_info(feature),
        "length": feature.Shape.Length,
        "area": feature.Shape.Area,
        "state_token": token,
        "units": _UNITS,
        **summary,
        "recompute_count": count,
    }


# ---------------------------------------------------------------------------
# Curves

# type: (needed, optional) arguments
_CURVES = {
    "line": (("points",), ()),
    "wire": (("points",), ("closed", "face", "fillet_radius")),
    "bspline": (("points",), ("closed", "face")),
    "bezier": (("points",), ("closed",)),
    "arc": ((), ("points", "radius", "start_angle", "end_angle", "placement")),
    "circle": (("radius",), ("face", "placement")),
    "ellipse": (("radius", "radius2"), ("face", "placement")),
    "rectangle": (("length", "width"), ("face", "fillet_radius", "placement")),
    "polygon": (("sides", "radius"), ("circumscribed", "face", "fillet_radius", "placement")),
}
_POINT_COUNTS = {"line": (2, 2), "wire": (2, None), "bspline": (2, None), "bezier": (2, None)}


def _checked_points(kind: str, arguments: dict) -> list:
    points = [_vector(point) for point in arguments["points"]]
    least, most = _POINT_COUNTS.get(kind, (3, 3))
    if arguments.get("closed"):
        least = 3
    if len(points) < least or (most and len(points) > most):
        wanted = f"{least}" if most == least else f"at least {least}"
        raise GuardError("INVALID_ARGUMENT", f"{kind} needs {wanted} points")
    following = points[1:] + (points[:1] if arguments.get("closed") else [])
    if any(a.isEqual(b, 1e-7) for a, b in zip(points, following)):
        raise GuardError(
            "INVALID_ARGUMENT",
            "two points in a row are equal; closed joins the last one to the first",
        )
    return points


def _require_arguments(kind: str, arguments: dict, table: dict) -> None:
    needed, optional = table[kind]
    for name in needed:
        if name not in arguments:
            raise GuardError("INVALID_ARGUMENT", f"{kind} needs {name}")
    for names in table.values():
        for name in names[0] + names[1]:
            if name in arguments and name not in needed + optional:
                raise GuardError("INVALID_ARGUMENT", f"{kind} does not take {name}")


def _draft_create_curve(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    kind = arguments["type"]
    _require_arguments(kind, arguments, _CURVES)
    points = _checked_points(kind, arguments) if "points" in arguments else None
    closed, face = arguments.get("closed", False), arguments.get("face", False)
    if kind == "arc" and (points is None) == ("radius" not in arguments):
        raise GuardError("INVALID_ARGUMENT", "arc needs either points or radius")
    if kind == "arc" and points and set(arguments) & {"start_angle", "end_angle", "placement"}:
        raise GuardError("INVALID_ARGUMENT", "an arc through points takes no angles or placement")
    if face and points and not closed:
        raise GuardError("INVALID_ARGUMENT", "a face needs closed=true")
    if kind == "ellipse" and arguments["radius2"] > arguments["radius"]:
        raise GuardError("INVALID_ARGUMENT", "radius must be the larger one of an ellipse")
    placement = _new_placement(arguments.get("placement", {}))

    def make():
        if kind in ("line", "wire"):
            feature = Draft.make_wire(points, closed=closed, face=face)
        elif kind == "bspline":
            feature = Draft.make_bspline(points, closed=closed, face=face)
        elif kind == "bezier":
            feature = Draft.make_bezcurve(points, closed=closed)
        elif kind == "arc" and points:
            feature = Draft.make_arc_3points(points)
        elif kind == "arc":
            start = float(arguments.get("start_angle", 0))
            end = float(arguments.get("end_angle", 90))
            if (end - start) % 360 == 0:
                raise GuardError("INVALID_ARGUMENT", "start_angle and end_angle are the same")
            feature = Draft.make_circle(
                float(arguments["radius"]), placement, False, startangle=start, endangle=end
            )
        elif kind == "circle":
            feature = Draft.make_circle(float(arguments["radius"]), placement, face)
        elif kind == "ellipse":
            radii = float(arguments["radius"]), float(arguments["radius2"])
            feature = Draft.make_ellipse(*radii, placement, face)
        elif kind == "rectangle":
            size = float(arguments["length"]), float(arguments["width"])
            feature = Draft.make_rectangle(*size, placement, face)
        else:
            feature = Draft.make_polygon(
                arguments["sides"],
                float(arguments["radius"]),
                # Draft calls it inscribed when the corners are on the circle.
                inscribed=not arguments.get("circumscribed", False),
                placement=placement,
                face=face,
            )
        if arguments.get("fillet_radius"):
            feature.recompute()
            sharp = feature.Shape.Length
            feature.FilletRadius = float(arguments["fillet_radius"])
            feature.recompute()
            if abs(feature.Shape.Length - sharp) < 1e-9:
                raise GuardError("FILLET_FAILED", "fillet_radius is too large for these lines")
        if face:
            feature.recompute()
            if not feature.Shape.Faces:
                raise GuardError("NOT_PLANAR", "the points are not in one plane, so no face fits")
        return feature

    return {**_made(arguments, document, "draft_create_curve", None, make), "type": kind}


# ---------------------------------------------------------------------------
# Text as geometry


@functools.cache
def _fonts() -> dict[str, str]:
    """Return the fonts of this Mac: lower case file name without ending to path."""
    result = {}
    for folder in _FONT_FOLDERS:
        path = Path(folder).expanduser()
        for file in sorted(path.iterdir()) if path.is_dir() else ():
            if file.suffix.lower() in (".ttf", ".otf", ".ttc"):
                result.setdefault(file.stem.lower(), str(file))
    return result


def _font(name: str) -> str:
    fonts = _fonts()
    path = fonts.get(name.lower())
    if path is None:
        close = difflib.get_close_matches(name.lower(), fonts, 5, 0.4)
        names = ", ".join(Path(fonts[item]).stem for item in close or list(fonts)[:5])
        raise GuardError("FONT_NOT_FOUND", f"there is no font {name!r}; there are: {names}")
    return path


def _require_glyphs(path: str, text: str) -> None:
    """Raise if the font would draw empty boxes. This can only be told with the interface."""
    if not FreeCAD.GuiUp:
        return
    from PySide6 import QtGui

    font = QtGui.QRawFont(path, 10)
    missing = [c for c in text if font.isValid() and not font.supportsCharacter(ord(c))]
    if missing:
        raise GuardError(
            "GLYPH_MISSING", f"{Path(path).stem} has no {missing[0]!r}; use a font such as Arial"
        )


def _draft_create_text(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    text = arguments["text"].strip()
    if not text or "\n" in text:
        raise GuardError("INVALID_ARGUMENT", "text must be one line; make one object for each")
    drawn = arabic.visual(text)
    path = _font(arguments.get("font", "Arial"))
    _require_glyphs(path, drawn.replace(" ", ""))
    placement = _new_placement(arguments.get("placement", {}))
    depth = arguments.get("depth")

    def make():
        flat = Draft.make_shape_string(
            drawn, path, float(arguments["size"]), float(arguments.get("spacing", 0))
        )
        # Joined letters overlap, and a boolean operation then loses some of them.
        flat.Fuse = True
        flat.Justification = arguments.get("align", "Bottom-Left")
        flat.Placement = placement
        flat.Label = f"{text} (outline)" if depth else text
        flat.recompute()
        if flat.Shape.isNull():
            raise GuardError("EMPTY_SHAPE", f"{Path(path).stem} cannot draw this text")
        if not depth:
            return flat
        solid = document.addObject("Part::Extrusion", "Text")
        solid.Label = text
        solid.Base = flat
        # Not from the first face: the holes of letters look the other way.
        solid.DirMode = "Custom"
        solid.Dir = placement.Rotation.multVec(FreeCAD.Vector(0, 0, 1))
        solid.LengthFwd = float(depth)
        solid.Solid = True
        flat.Visibility = False
        return solid

    result = _made(arguments, document, "draft_create_text", None, make)
    return {**result, "font": Path(path).stem, "text": text}


# ---------------------------------------------------------------------------
# Arrays

_ARRAYS = {
    "grid": (("counts", "spacing"), ()),
    "polar": (("count",), ("angle", "axis", "center")),
    "circular": (
        ("circles", "radial_distance", "tangential_distance"),
        ("symmetry", "axis", "center"),
    ),
    "path": (("path", "count"), ("align", "path_edges", "state_token")),
    "points": (("points_object",), ()),
}


def _draft_array(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    kind = arguments["type"]
    _require_arguments(kind, arguments, _ARRAYS)
    base = _shaped(document, arguments["object"])
    container = _container([base])
    fuse = arguments.get("fuse", False)
    axis = _direction(arguments.get("axis", (0, 0, 1)), "axis")
    center = _vector(arguments.get("center", (0, 0, 0)))

    expected = arguments.get("count")
    if kind == "grid":
        counts, spacing = arguments["counts"], [float(value) for value in arguments["spacing"]]
        if any(count > 1 and step == 0 for count, step in zip(counts, spacing)):
            raise GuardError("INVALID_ARGUMENT", "spacing is 0 where counts asks for copies")
        expected = math.prod(counts)
    if expected is not None and not 2 <= expected <= _MAX_COPIES:
        raise GuardError("INVALID_ARGUMENT", f"an array has from 2 to {_MAX_COPIES} copies")
    if kind == "path":
        path = _shaped(document, arguments["path"])
        edges = arguments.get("path_edges")
        for name in edges or ():
            validate_subelement_reference(
                document, path.Name, name, arguments.get("state_token", "")
            )
    if kind == "points":
        points = _shaped(document, arguments["points_object"])
        expected = len(points.Shape.Vertexes)

    def make():
        if kind == "grid":
            steps = [FreeCAD.Vector(), FreeCAD.Vector(), FreeCAD.Vector()]
            for index, step in enumerate(spacing):
                steps[index][index] = step
            feature = Draft.make_ortho_array(base, *steps, *counts, use_link=not fuse)
        elif kind == "polar":
            angle = float(arguments.get("angle", 360))
            feature = Draft.make_polar_array(
                base, expected, angle, center=center, axis=axis, use_link=not fuse
            )
        elif kind == "circular":
            feature = Draft.make_circular_array(
                base,
                float(arguments["radial_distance"]),
                float(arguments["tangential_distance"]),
                arguments["circles"],
                arguments.get("symmetry", 1),
                axis=axis,
                center=center,
                use_link=not fuse,
            )
        elif kind == "path":
            feature = Draft.make_path_array(
                base,
                path,
                expected,
                subelements=edges,
                align=arguments.get("align", False),
                use_link=not fuse,
            )
        else:
            feature = Draft.make_point_array(base, points, use_link=not fuse)
        if feature is not None and fuse and hasattr(feature, "Fuse"):
            feature.Fuse = True
        if feature is not None:
            base.Visibility = False
        return feature

    result = _made(arguments, document, "draft_array", container, make)
    count = getattr(document.getObject(result["object"]), "Count", expected)
    return {**result, "type": kind, "count": count}


# ---------------------------------------------------------------------------
# From and to other workbenches


def _draft_to_sketch(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    sources = [_shaped(document, name) for name in arguments["objects"]]
    edges = sum(len(source.Shape.Edges) for source in sources)
    if edges > _MAX_SKETCH_EDGES:
        raise GuardError("TOO_LARGE", f"{edges} edges; a sketch takes {_MAX_SKETCH_EDGES} here")
    body = None
    if "body" in arguments:
        body = get_object(document, arguments["body"])
        if not body.isDerivedFrom("PartDesign::Body"):
            raise GuardError("NOT_A_BODY", f"{body.Name} is not a PartDesign body")
    length = sum(edge.Length for source in sources for edge in source.Shape.Edges)

    def change():
        invalid_before = guards.invalid_objects(document)
        with _drafting(document):
            sketch = Draft.make_sketch(
                sources,
                autoconstraints=arguments.get("constraints", True),
                name=arguments.get("name", "Sketch"),
            )
        if sketch is None:
            raise GuardError("NOT_PLANAR", "the objects are not flat or not in one plane")
        if "label" in arguments:
            sketch.Label = arguments["label"]
        if body is not None:
            body.addObject(sketch)
        for source in sources:
            source.Visibility = False
        _recompute(document, invalid_before, {sketch.Name})
        if sketch.solve() != 0:
            raise GuardError("SKETCH_NOT_SOLVED", "the constraints of the sketch contradict")
        if abs(sketch.Shape.Length - length) > 1e-3 * length:
            raise GuardError(
                "GEOMETRY_LOST",
                f"the sketch is {sketch.Shape.Length:.3f} mm long, the objects {length:.3f} mm",
            )
        return sketch, _token(document, sketch)

    (sketch, token), summary = _mutate(arguments, document, "draft_to_sketch", change)
    wires = sketch.Shape.Wires
    return {
        "document": document.Name,
        "sketch": sketch.Name,
        "label": sketch.Label,
        "geometry_count": sketch.GeometryCount,
        "constraint_count": sketch.ConstraintCount,
        "fully_constrained": sketch.FullyConstrained,
        "closed_wires": sum(wire.isClosed() for wire in wires),
        "open_wires": sum(not wire.isClosed() for wire in wires),
        "state_token": token,
        "units": _UNITS,
        **summary,
    }


def _draft_lay_flat(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    source = _shaped(document, arguments["object"])
    name = arguments["face"]
    if not name.startswith("Face"):
        raise GuardError("INVALID_ARGUMENT", "face must be such as Face3")
    validate_subelement_reference(document, source.Name, name, arguments["state_token"])
    face = resolve_target_shape(document, object_name=source.Name).shape.getElement(name)
    surface = face.Surface
    if surface.TypeId != "Part::GeomPlane":
        raise GuardError("NOT_PLANAR", f"{name} is not flat")

    def make():
        flat = face.copy()
        first, _last, low, _high = face.ParameterRange
        turn = FreeCAD.Rotation(face.normalAt(first, low), FreeCAD.Vector(0, 0, 1))
        flat.transformShape(FreeCAD.Placement(FreeCAD.Vector(), turn).toMatrix())
        box = flat.BoundBox
        flat.transformShape(
            FreeCAD.Placement(
                FreeCAD.Vector(-box.XMin, -box.YMin, -box.ZMin), FreeCAD.Rotation()
            ).toMatrix()
        )
        feature = document.addObject("Part::Feature", arguments.get("name", "Flat"))
        feature.Shape = flat
        return feature

    return _made(arguments, document, "draft_lay_flat", None, make)


def _draft_annotate(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    ways = [name for name in ("text", "points", "vertices") if name in arguments]
    if len(ways) != 1:
        raise GuardError("INVALID_ARGUMENT", "pass one of text, points and vertices")
    way = ways[0]
    if way == "text":
        if not {"object", "state_token", "line_through"}.isdisjoint(arguments):
            raise GuardError("INVALID_ARGUMENT", "a text only takes position and size")
    elif "position" in arguments or "size" in arguments:
        raise GuardError("INVALID_ARGUMENT", "position and size belong to text")
    elif way == "points" and _vector(arguments["points"][0]).isEqual(
        _vector(arguments["points"][1]), 1e-7
    ):
        raise GuardError("INVALID_ARGUMENT", "both points are the same")
    line = _vector(arguments["line_through"]) if "line_through" in arguments else None
    if way == "vertices":
        source = _shaped(document, arguments.get("object", ""))
        for name in arguments["vertices"]:
            if not name.startswith("Vertex"):
                raise GuardError("INVALID_ARGUMENT", "vertices must be such as Vertex3")
            validate_subelement_reference(
                document, source.Name, name, arguments.get("state_token", "")
            )
        numbers = [int(name[len("Vertex") :]) for name in arguments["vertices"]]

    def change():
        with _drafting(document):
            if way == "text":
                note = Draft.make_text(
                    arguments["text"].split("\n"),
                    FreeCAD.Placement(
                        _vector(arguments.get("position", (0, 0, 0))), FreeCAD.Rotation()
                    ),
                    height=float(arguments.get("size", 5)),
                )
            elif way == "points":
                ends = [_vector(point) for point in arguments["points"]]
                note = Draft.make_linear_dimension(*ends, line)
            else:
                note = Draft.make_linear_dimension_obj(source, *numbers, line)
        if note is None:
            raise GuardError("DRAFT_FAILED", "Draft made nothing of these values")
        if "label" in arguments:
            note.Label = arguments["label"]
        return note

    note, summary = _mutate(arguments, document, "draft_annotate", change)
    result = {"document": document.Name, "object": note.Name, "label": note.Label}
    if way != "text":
        result["distance"] = note.Distance.Value
    return {**result, "units": _UNITS, **summary}


# ---------------------------------------------------------------------------
# Registration

_COMMON = {"document": _DOCUMENT, "label": _LABEL, "allow_clear_redo": _ALLOW_CLEAR_REDO}
_STATE = _string("state_token of the inspected object with the subelements.")


def _count(least: int, most: int, description: str) -> dict:
    return {"type": "integer", "minimum": least, "maximum": most, "description": description}


_TOOLS = (
    (
        "draft_create_curve",
        _draft_create_curve,
        "Make a line, wire, spline, arc, circle, ellipse, rectangle or polygon anywhere in space, "
        "such as a path to sweep or repeat along. bspline goes through its points, bezier only "
        "through the first and last. For PartDesign profiles prefer create_sketch.",
        _schema(
            {
                "type": _choice(_CURVES, "Kind of curve."),
                "points": {
                    "type": "array",
                    "items": _triple("[x, y, z]"),
                    "minItems": 2,
                    "maxItems": 5000,
                    "description": "Points in mm; three for an arc.",
                },
                "closed": _flag("Join the last point to the first."),
                "face": _flag("Fill a closed flat curve."),
                "fillet_radius": {**_LENGTH, "description": "Round every corner."},
                "radius": {**_LENGTH, "description": "The larger radius of an ellipse."},
                "radius2": _LENGTH,
                "start_angle": {"type": "number", "description": "Degrees; 0 if not given."},
                "end_angle": {"type": "number", "description": "Degrees; 90 if not given."},
                "length": _LENGTH,
                "width": _LENGTH,
                "sides": _count(3, 500, "Number of sides of a polygon."),
                "circumscribed": _flag("The radius reaches the sides, not the corners."),
                "placement": _PLACEMENT,
                **_COMMON,
            },
            ("type",),
        ),
    ),
    (
        "draft_create_text",
        _draft_create_text,
        "Make one line of text as geometry, flat or with depth as a solid, to engrave with a Cut "
        "of part_boolean or to emboss. Arabic letters are joined and run from right to left.",
        _schema(
            {
                "text": _string("The text."),
                "size": {
                    "type": "number",
                    "minimum": 0.01,
                    "description": "Height of a capital letter in mm.",
                },
                "depth": {**_LENGTH, "description": "Make a solid this high in mm."},
                "font": _string("File name of a font of this Mac without ending; Arial if absent."),
                "spacing": {"type": "number", "description": "More space between letters in mm."},
                "align": _choice(
                    (
                        "Bottom-Left",
                        "Bottom-Center",
                        "Bottom-Right",
                        "Middle-Left",
                        "Middle-Center",
                        "Middle-Right",
                        "Top-Left",
                        "Top-Center",
                        "Top-Right",
                    ),
                    "Which point of the text is at the placement.",
                ),
                "placement": _PLACEMENT,
                **_COMMON,
            },
            ("text", "size"),
        ),
    ),
    (
        "draft_array",
        _draft_array,
        "Repeat any object in a grid, around an axis, in rings, along a path or at the vertices of "
        "another object. The array follows its original, which is hidden. Inside a Body use "
        "partdesign_pattern.",
        _schema(
            {
                "type": _choice(_ARRAYS, "Kind of array."),
                "object": _string("Internal name of the object to repeat."),
                "counts": {
                    "type": "array",
                    "items": _count(1, _MAX_COPIES, "Copies in one direction."),
                    "minItems": 3,
                    "maxItems": 3,
                    "description": "grid: copies in [x, y, z].",
                },
                "spacing": _triple("grid: distance of the copies in [x, y, z]."),
                "count": _count(2, _MAX_COPIES, "polar, path: how many with the original."),
                "angle": {"type": "number", "description": "polar: degrees to fill; 360."},
                "axis": _triple("polar, circular: direction of the axis; Z if not given."),
                "center": _triple("polar, circular: point of the axis; the origin if not given."),
                "circles": _count(2, 100, "circular: rings with the middle one."),
                "radial_distance": _LENGTH,
                "tangential_distance": _LENGTH,
                "symmetry": _count(1, 100, "circular: lines of symmetry."),
                "path": _string("path: internal name of the object with the path."),
                "path_edges": _names("path: only these edges, such as Edge2."),
                "state_token": _STATE,
                "align": _flag("path: turn the copies along the path."),
                "points_object": _string("points: internal name of the object with vertices."),
                "fuse": _flag("Join copies that touch into one shape."),
                **_COMMON,
            },
            ("type", "object"),
        ),
    ),
    (
        "draft_to_sketch",
        _draft_to_sketch,
        "Make one sketch from flat curves or imported DXF and SVG lines that lie in one plane, "
        "for a pad or pocket. The originals are hidden.",
        _schema(
            {
                "objects": _names("Internal names of the objects."),
                "body": _string("Put the sketch into this PartDesign body."),
                "constraints": _flag("Add coincident, horizontal and vertical ones.", True),
                "name": _NAME,
                **_COMMON,
            },
            ("objects",),
        ),
    ),
    (
        "draft_lay_flat",
        _draft_lay_flat,
        "Copy a flat face into the XY plane with its corner at the origin, as seen from outside, "
        "such as for a DXF file for laser cutting with export_model.",
        _schema(
            {
                "object": _OBJECT,
                "face": _string("FaceN of the object."),
                "state_token": _STATE,
                "name": _NAME,
                **_COMMON,
            },
            ("object", "face", "state_token"),
        ),
    ),
    (
        "draft_annotate",
        _draft_annotate,
        "Put a text or a dimension into the 3D view. A dimension between two vertices of an object "
        "follows it. For drawings use techdraw_add_dimension.",
        _schema(
            {
                "text": _string("The text; it can have several lines."),
                "position": _triple("Place of the text."),
                "size": {**_LENGTH, "description": "Height of the text in mm; 5 if not given."},
                "points": {
                    "type": "array",
                    "items": _triple("[x, y, z]"),
                    "minItems": 2,
                    "maxItems": 2,
                    "description": "Measure between two points.",
                },
                "object": _string("Object with the vertices."),
                "vertices": {
                    "type": "array",
                    "items": _string("VertexN"),
                    "minItems": 2,
                    "maxItems": 2,
                    "uniqueItems": True,
                },
                "state_token": _STATE,
                "line_through": _triple("A point on the dimension line."),
                **_COMMON,
            }
        ),
    ),
)


def register(tools, resources, prompts) -> None:
    """Register the tools of this module."""
    for name, handler, description, input_schema in _TOOLS:
        tools.register(
            protocol.ToolSpec(
                name,
                description,
                input_schema,
                guards.tool_handler(handler),
                mutates=True,
                annotations={"readOnlyHint": False},
            )
        )
