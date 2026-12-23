# SPDX-License-Identifier: LGPL-2.1-or-later

"""MCP tools that measure angles and put measurements into the 3D view.

Distances, areas and volumes are read with the inspection tools. A measurement in the
view belongs to the document and follows the model.
"""

import math

import FreeCAD
import Measure  # noqa: F401  -- registers the measurement objects

from mcpserver import guards, protocol
from mcpserver.guards import GuardError
from mcpserver.tools_document import get_document
from mcpserver.tools_inspect import _OPERAND, _operand, resolve_target
from mcpserver.tools_part import (
    _ALLOW_CLEAR_REDO,
    _DOCUMENT,
    _choice,
    _mutate,
    _recompute,
    _schema,
)

# type: (object type, property with the result, least and most references, link property)
_TYPES = {
    "distance": ("Measure::MeasureDistance", "Distance", 2, 2, None),
    "angle": ("Measure::MeasureAngle", "Angle", 2, 2, None),
    "length": ("Measure::MeasureLength", "Length", 1, 50, "Elements"),
    "area": ("Measure::MeasureArea", "Area", 1, 50, "Elements"),
    "radius": ("Measure::MeasureRadius", "Radius", 1, 1, "Element"),
    "diameter": ("Measure::MeasureDiameter", "Diameter", 1, 1, "Element"),
    "position": ("Measure::MeasurePosition", "Position", 1, 1, "Element"),
    "geometric_center": ("Measure::MeasureCOM", "CenterOfMass", 1, 1, "Element"),
}
_RESULT_UNITS = {"angle": "deg", "area": "mm2"}
_GROUP = "Measurements"


def _line_of(shape, description: dict) -> tuple[str, object]:
    """Return "normal" or "direction" with the unit vector of a flat face, axis or line."""
    kind = shape.ShapeType
    if kind == "Face":
        surface = shape.Surface
        if surface.TypeId == "Part::GeomPlane":
            first, _, low, _ = shape.ParameterRange
            return "normal", shape.normalAt(first, low)
        if hasattr(surface, "Axis"):
            return "direction", FreeCAD.Vector(surface.Axis).normalize()
    elif kind == "Edge" and shape.Curve.TypeId in ("Part::GeomLine", "Part::GeomLineSegment"):
        return "direction", shape.tangentAt(shape.FirstParameter).normalize()
    elif kind == "Edge" and hasattr(shape.Curve, "Axis"):
        return "direction", FreeCAD.Vector(shape.Curve.Axis).normalize()
    raise GuardError(
        "NO_DIRECTION",
        f"{description['object']} {description['subelement'] or ''} is no flat or round face and "
        "no straight or round edge",
    )


def _measure_angle(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    sides = []
    for key in ("first", "second"):
        shape, description = _operand(document, arguments[key])
        kind, vector = _line_of(shape, description)
        sides.append((kind, vector, {**description, kind: list(vector)}))
    (kind, a, first), (other, b, second) = sides
    between = math.degrees(math.atan2(a.cross(b).Length, a.dot(b)))
    sharp = min(between, 180 - between)
    result = {
        "document": document.Name,
        "first": first,
        "second": second,
        # A plane is described by its normal, which is across it.
        "angle": sharp if kind == other else 90 - sharp,
        "parallel": sharp < 1e-4 if kind == other else abs(90 - sharp) < 1e-4,
        "perpendicular": abs(90 - sharp) < 1e-4 if kind == other else sharp < 1e-4,
    }
    if kind == other == "normal":
        result["angle_between_outward_normals"] = between
    return {**result, "units": {"angle": "deg"}}


def _measure_add(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    kind = arguments["type"]
    type_id, result_name, least, most, link = _TYPES[kind]
    references = arguments["references"]
    if not least <= len(references) <= most:
        wanted = f"{least}" if least == most else f"{least} to {most}"
        raise GuardError("INVALID_ARGUMENT", f"{kind} takes {wanted} references")
    links = []
    for reference in references:
        _operand(document, reference)  # checks the state token
        target = resolve_target(document, reference.get("object"), reference.get("object_path"))
        links.append((target.root, target.subname + reference.get("subelement", "")))

    if FreeCAD.GuiUp:
        import MeasureGui  # noqa: F401  -- registers how measurements are drawn

    def change():
        invalid_before = guards.invalid_objects(document)
        group = document.getObject(_GROUP)
        if group is None or not group.isDerivedFrom("App::DocumentObjectGroup"):
            group = document.addObject(
                type="App::DocumentObjectGroup",
                name=_GROUP,
                viewType="MeasureGui::ViewProviderMeasureGroup",
            )
        measurement = document.addObject(type_id, kind.replace("_", " ").title().replace(" ", ""))
        group.addObject(measurement)
        if link == "Elements":
            measurement.Elements = [(root, [subname]) for root, subname in links]
        elif link:
            measurement.Element = (links[0][0], [links[0][1]])
        else:
            measurement.Element1 = (links[0][0], [links[0][1]])
            measurement.Element2 = (links[1][0], [links[1][1]])
        _recompute(document, invalid_before, {measurement.Name})
        return measurement

    measurement, summary = _mutate(arguments, document, "measure_add", change)
    value = getattr(measurement, result_name)
    return {
        "document": document.Name,
        "object": measurement.Name,
        "type": kind,
        "value": list(value) if isinstance(value, FreeCAD.Vector) else value.Value,
        "unit": _RESULT_UNITS.get(kind, "mm"),
        **summary,
    }


# ---------------------------------------------------------------------------
# Registration

# (name, handler, changes the document, description, input schema)
_TOOLS = (
    (
        "measure_angle",
        _measure_angle,
        False,
        "Angle between two flat faces, axes of round faces or edges, or straight edges, and "
        "whether they are parallel or perpendicular. Changes nothing.",
        _schema(
            {"document": _DOCUMENT, "first": _OPERAND, "second": _OPERAND}, ("first", "second")
        ),
    ),
    (
        "measure_add",
        _measure_add,
        True,
        "Put a measurement into the 3D view for the user; it follows the model. To only read a "
        "value use measure_distance, measure_angle or inspect_geometry.",
        _schema(
            {
                "type": _choice(_TYPES, "What to measure."),
                "references": {
                    "type": "array",
                    "items": _OPERAND,
                    "minItems": 1,
                    "maxItems": 50,
                    "description": "Two for distance and angle, else what is measured.",
                },
                "document": _DOCUMENT,
                "allow_clear_redo": _ALLOW_CLEAR_REDO,
            },
            ("type", "references"),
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
