# SPDX-License-Identifier: LGPL-2.1-or-later

"""MCP tools for Part primitives and operations, placements, properties and VarSets.

Lengths are in mm and angles in deg.

References
    ``FaceN`` and ``EdgeN`` are positions in the current shape, so every call that
    names one needs the ``state_token`` of the inspected shape of that object.
    The objects of one operation are at the top level or in one App::Part, which
    then also holds the result.

Values
    A value that FreeCAD does not keep (clamped to a range, or overridden by an
    attachment) is refused, and a property with an expression is not set.

The Part tools are not registered without the Part module; the others are.
"""

import math
import re

import FreeCAD

from mcpserver import guards, protocol
from mcpserver.guards import GuardError
from mcpserver.tools_document import get_document, get_object
from mcpserver.tools_inspect import (
    _bound_box,
    _placement,
    _subshape,
    compute_shape_state_token,
    resolve_target_shape,
    validate_subelement_reference,
)

_UNITS = {"length": "mm", "angle": "deg", "volume": "mm3"}

# The dimensions of each primitive; the property is the capitalized name.
_PRIMITIVES = {
    "Box": ("length", "width", "height"),
    "Cylinder": ("radius", "height", "angle"),
    "Sphere": ("radius", "angle1", "angle2", "angle3"),
    "Cone": ("radius1", "radius2", "height", "angle"),
    "Torus": ("radius1", "radius2", "angle1", "angle2", "angle3"),
    "Wedge": (
        "xmin",
        "ymin",
        "zmin",
        "x2min",
        "z2min",
        "xmax",
        "ymax",
        "zmax",
        "x2max",
        "z2max",
    ),
}
_BOOLEANS = ("Fuse", "Cut", "Common", "Section", "Compound")

# The arguments that belong to each operation of part_modify: (required, optional).
_MODIFICATIONS = {
    "Fillet": (("subelements", "radius"), ()),
    "Chamfer": (("subelements", "size"), ("size2",)),
    "Mirror": ((), ("plane", "base_point", "reference")),
    "Extrude": (("length",), ("direction", "reference", "solid", "symmetric", "reversed")),
    "Revolve": ((), ("axis_point", "axis_direction", "reference", "angle", "solid", "symmetric")),
    "Offset3D": (("offset",), ("join", "fill")),
}
_MIRROR_NORMALS = {"XY": (0, 0, 1), "XZ": (0, 1, 0), "YZ": (1, 0, 0)}
_JOINS = ("Arc", "Tangent", "Intersection")

# The property types that set_object_properties changes, with the JSON type of the value.
# Links, files, paths, lists, shapes and Python objects are left out on purpose.
_PROPERTY_VALUES = {
    "App::PropertyBool": "boolean",
    "App::PropertyInteger": "integer",
    "App::PropertyIntegerConstraint": "integer",
    "App::PropertyPercent": "integer",
    "App::PropertyFloat": "number",
    "App::PropertyFloatConstraint": "number",
    "App::PropertyPrecision": "number",
    "App::PropertyQuantity": "number",
    "App::PropertyQuantityConstraint": "number",
    "App::PropertyLength": "number",
    "App::PropertyDistance": "number",
    "App::PropertyAngle": "number",
    "App::PropertyArea": "number",
    "App::PropertyVolume": "number",
    "App::PropertyString": "string",
    "App::PropertyEnumeration": "string",
    "App::PropertyPlacement": "object",
}
_VARIABLE_TYPES = (
    "App::PropertyLength",
    "App::PropertyAngle",
    "App::PropertyFloat",
    "App::PropertyInteger",
)


def _part_available() -> bool:
    try:
        import Part  # noqa: F401
    except ImportError:
        return False
    return True


# ---------------------------------------------------------------------------
# Placements and values


def _vector(values) -> object:
    return FreeCAD.Vector(*(float(value) for value in values))


def _direction(values, name: str) -> object:
    vector = _vector(values)
    if vector.Length < 1e-9:
        raise GuardError("INVALID_ARGUMENT", f"{name} must not be the zero vector")
    return vector


def _new_placement(spec: dict, current=None) -> object:
    """Return the placement of ``spec``. What it leaves out stays as in ``current``."""
    base = current.Base if current else FreeCAD.Vector()
    rotation = current.Rotation if current else FreeCAD.Rotation()
    if "position" in spec:
        base = _vector(spec["position"])
    if ("rotation_axis" in spec) != ("rotation_angle" in spec):
        raise GuardError("INVALID_ARGUMENT", "rotation_axis and rotation_angle go together")
    if "rotation_axis" in spec:
        if "yaw_pitch_roll" in spec:
            raise GuardError(
                "INVALID_ARGUMENT", "pass either rotation_axis and angle, or yaw_pitch_roll"
            )
        axis = _direction(spec["rotation_axis"], "rotation_axis")
        rotation = FreeCAD.Rotation(axis, float(spec["rotation_angle"]))
    elif "yaw_pitch_roll" in spec:
        rotation = FreeCAD.Rotation(*(float(value) for value in spec["yaw_pitch_roll"]))
    return FreeCAD.Placement(base, rotation)


def _plain(value):
    """Return a property value without its unit."""
    return value.Value if isinstance(value, FreeCAD.Units.Quantity) else value


def _require_kept(obj, name: str, wanted) -> None:
    actual = _plain(getattr(obj, name))
    if isinstance(wanted, FreeCAD.Placement):
        kept = actual.isSame(wanted, 1e-7)
    elif isinstance(wanted, float):
        kept = math.isclose(actual, wanted, rel_tol=1e-9, abs_tol=1e-9)
    else:
        kept = actual == wanted
    if not kept:
        raise GuardError(
            "VALUE_NOT_KEPT",
            f"{obj.Name}.{name} does not keep this value: it is out of range or set by the object",
        )


def _require_unbound(obj, name: str) -> None:
    for path, expression in obj.ExpressionEngine:
        if re.split(r"[.\[]", path.lstrip("."))[0] == name:
            raise GuardError(
                "EXPRESSION_BOUND",
                f"{obj.Name}.{name} is driven by the expression {expression!r}; change what it "
                "refers to, or remove it with set_expression",
            )


def _recompute(document, invalid_before: dict, created=frozenset()) -> int:
    """Recompute inside a change and raise on what fails; return the count."""
    if document.RecomputesFrozen:
        raise GuardError(
            "RECOMPUTES_FROZEN", "recomputes are frozen, so the result cannot be checked"
        )
    summary = guards.recompute_and_inspect(
        document, invalid_before=invalid_before, created=set(created)
    )
    if summary["errors"]:
        first = summary["errors"][0]
        raise GuardError(
            "RECOMPUTE_FAILED",
            f"{first.get('object', document.Name)}: {first['message']}",
            summary,
        )
    return summary["recompute_count"]


def _token(document, obj) -> str | None:
    """Return the state token of ``obj``, or None without a single shape."""
    try:
        resolved = resolve_target_shape(document, object_name=obj.Name)
    except GuardError:  # no Part module, or several instances
        return None
    return compute_shape_state_token(resolved) if resolved.has_shape else None


def _mutate(arguments: dict, document, tool: str, change) -> tuple[object, dict]:
    return guards.transacted_mutation(
        document, tool, change, allow_clear_redo=arguments.get("allow_clear_redo", False)
    )


# ---------------------------------------------------------------------------
# New Part features


def _container(objects: list):
    """Return the App::Part that holds all of ``objects``, or None for the top level."""
    containers = [obj.getParentGeoFeatureGroup() for obj in objects]
    if any(container != containers[0] for container in containers):
        raise GuardError("CONTAINER_MISMATCH", "the objects are in different containers")
    container = containers[0]
    if container is not None and not container.isDerivedFrom("App::Part"):
        raise GuardError(
            "INSIDE_BODY",
            f"{objects[0].Name} is inside {container.Name}; work on the whole {container.Name}",
        )
    return container


def _shaped(document, name: str):
    obj = get_object(document, name)
    shape = getattr(obj, "Shape", None)
    if not hasattr(shape, "isNull") or shape.isNull():
        raise GuardError("NULL_SHAPE", f"{obj.Name} has no shape")
    return obj


def _shape_info(obj) -> dict:
    shape = obj.Shape
    return {
        "is_valid": shape.isValid(),
        "solid_count": len(shape.Solids),
        "face_count": len(shape.Faces),
        "edge_count": len(shape.Edges),
        "volume": sum(solid.Volume for solid in shape.Solids),
        "bound_box": _bound_box(shape),
        "placement": _placement(obj.Placement),
    }


def _create_feature(
    arguments: dict, document, tool: str, type_id: str, container, configure, check=None
) -> dict:
    """Add one Part feature as one undo step. ``configure(feature)`` sets it up.

    ``check(feature)`` can refuse the result; what it returns is added to the answer.
    """

    def change():
        invalid_before = guards.invalid_objects(document)
        feature = document.addObject(type_id, arguments.get("name", type_id.rpartition("::")[2]))
        if "label" in arguments:
            feature.Label = arguments["label"]
        if container is not None:
            container.addObject(feature)
        configure(feature)
        count = _recompute(document, invalid_before, {feature.Name})
        shape = feature.Shape
        if shape.isNull() or not shape.Vertexes:
            raise GuardError("EMPTY_SHAPE", f"{feature.Name} has an empty result")
        if not shape.isValid():
            raise GuardError("INVALID_SHAPE", f"{feature.Name} makes an invalid shape")
        found = check(feature) if check else {}
        return feature, count, _token(document, feature), found

    (feature, count, token, found), summary = _mutate(arguments, document, tool, change)
    return {
        "document": document.Name,
        "object": feature.Name,
        "label": feature.Label,
        "type_id": feature.TypeId,
        **_shape_info(feature),
        **found,
        "state_token": token,
        "units": _UNITS,
        **summary,
        # The recompute inside the change did the work; the one after it found none.
        "recompute_count": count,
    }


def _part_create_primitive(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    kind = arguments["type"]
    allowed = _PRIMITIVES[kind]
    for dimensions in _PRIMITIVES.values():
        for name in dimensions:
            if name in arguments and name not in allowed:
                raise GuardError("INVALID_ARGUMENT", f"{kind} does not take {name}")
    placement = _new_placement(arguments.get("placement", {}))

    def configure(feature) -> None:
        given = [name for name in allowed if name in arguments]
        values = {name.capitalize(): float(arguments[name]) for name in given}
        for name, value in values.items():
            setattr(feature, name, value)
        feature.Placement = placement
        for name, value in values.items():
            _require_kept(feature, name, value)

    return _create_feature(
        arguments, document, "part_create_primitive", f"Part::{kind}", None, configure
    )


def _part_boolean(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    operation = arguments["operation"]
    refine = arguments.get("refine", False)
    objects = [_shaped(document, name) for name in arguments["objects"]]
    if operation in ("Cut", "Section") and len(objects) != 2:
        raise GuardError("INVALID_ARGUMENT", f"{operation} takes two objects: base and tool")
    if operation in ("Fuse", "Common") and len(objects) < 2:
        raise GuardError("INVALID_ARGUMENT", f"{operation} takes at least two objects")
    if operation == "Compound" and refine:
        raise GuardError("INVALID_ARGUMENT", "Compound does not take refine")
    container = _container(objects)

    if operation == "Compound":
        type_id = "Part::Compound"
    elif len(objects) > 2:
        type_id = f"Part::Multi{operation}"
    else:
        type_id = f"Part::{operation}"

    def configure(feature) -> None:
        if operation == "Compound":
            feature.Links = objects
        else:
            if len(objects) > 2:
                feature.Shapes = objects
            else:
                feature.Base, feature.Tool = objects
            # Set always: the default is a user preference.
            feature.Refine = refine
        for obj in objects:
            obj.Visibility = False

    result = _create_feature(arguments, document, "part_boolean", type_id, container, configure)
    return {**result, "operation": operation, "objects": [obj.Name for obj in objects]}


def _reference(document, source, reference: str, token: str | None, kind: str) -> tuple:
    """Return ``(object, subelement)`` of a current ``object:SubN`` reference."""
    name, _, element = reference.rpartition(":")
    if not name or "." in name or not re.fullmatch(f"{kind}[1-9][0-9]*", element):
        raise GuardError("INVALID_REFERENCE", f"{reference!r} is not of the form object:{kind}N")
    resolved, _shape = validate_subelement_reference(document, name, element, token)
    obj = resolved.target.obj
    if obj.getParentGeoFeatureGroup() != source.getParentGeoFeatureGroup():
        raise GuardError(
            "CONTAINER_MISMATCH", f"{obj.Name} is not in the same container as {source.Name}"
        )
    return obj, element


def _edge_numbers(document, source, subelements: list[str], token: str | None) -> list[int]:
    """Return the edge numbers that ``EdgeN`` and ``FaceN`` of ``source`` stand for."""
    for element in subelements:
        if not re.fullmatch(r"(Edge|Face)[1-9][0-9]*", element):
            raise GuardError("INVALID_REFERENCE", f"{element!r} is not EdgeN or FaceN")
    resolved, _shape = validate_subelement_reference(document, source.Name, None, token)
    edges = resolved.shape.Edges
    numbers = []
    for element in subelements:
        subshape = _subshape(resolved, element)
        if element.startswith("Edge"):
            numbers.append(int(element[4:]))
        else:
            numbers.extend(
                number
                for number, edge in enumerate(edges, 1)
                if not edge.Degenerated and any(edge.isSame(other) for other in subshape.Edges)
            )
    return list(dict.fromkeys(numbers))


def _modification(arguments: dict, document, source) -> tuple[str, object]:
    """Check the arguments of part_modify; return the type and ``configure(feature)``."""
    operation = arguments["operation"]
    token = arguments.get("state_token")
    reference = arguments.get("reference")

    if operation in ("Fillet", "Chamfer"):
        numbers = _edge_numbers(document, source, arguments["subelements"], token)
        if operation == "Fillet":
            first = second = float(arguments["radius"])
        else:
            first = float(arguments["size"])
            second = float(arguments.get("size2", first))

        def configure(feature) -> None:
            feature.Base = source
            feature.Edges = [(number, first, second) for number in numbers]

        return f"Part::{operation}", configure

    link = None
    if reference is not None:
        kind = "Face" if operation == "Mirror" else "Edge"
        obj, element = _reference(document, source, reference, token, kind)
        link = (obj, [element])
    elif token is not None:
        validate_subelement_reference(document, source.Name, None, token)

    if operation == "Mirror":
        if ("plane" in arguments) == (reference is not None):
            raise GuardError("INVALID_ARGUMENT", "Mirror takes either plane or reference")
        if reference is not None and "base_point" in arguments:
            raise GuardError("INVALID_ARGUMENT", "base_point belongs to plane, not to reference")

        def configure(feature) -> None:
            feature.Source = source
            if link:
                feature.MirrorPlane = link
            else:
                feature.Normal = _vector(_MIRROR_NORMALS[arguments["plane"]])
                feature.Base = _vector(arguments.get("base_point", (0, 0, 0)))

        return "Part::Mirroring", configure

    if operation == "Extrude":
        if reference is not None and "direction" in arguments:
            raise GuardError("INVALID_ARGUMENT", "Extrude takes direction or reference, not both")
        direction = None
        if "direction" in arguments:
            direction = _direction(arguments["direction"], "direction")

        def configure(feature) -> None:
            feature.Base = source
            if link:
                feature.DirMode = "Edge"
                feature.DirLink = link
            elif direction:
                feature.DirMode = "Custom"
                feature.Dir = direction
            else:
                feature.DirMode = "Normal"
            feature.LengthFwd = float(arguments["length"])
            feature.Solid = arguments.get("solid", True)
            feature.Symmetric = arguments.get("symmetric", False)
            feature.Reversed = arguments.get("reversed", False)

        return "Part::Extrusion", configure

    if operation == "Revolve":
        if ("axis_direction" in arguments) == (reference is not None):
            raise GuardError("INVALID_ARGUMENT", "Revolve takes either axis_direction or reference")
        if reference is not None and "axis_point" in arguments:
            raise GuardError("INVALID_ARGUMENT", "axis_point belongs to axis_direction")
        axis = None
        if "axis_direction" in arguments:
            axis = _direction(arguments["axis_direction"], "axis_direction")

        def configure(feature) -> None:
            feature.Source = source
            if link:
                feature.AxisLink = link
            else:
                feature.Axis = axis
                feature.Base = _vector(arguments.get("axis_point", (0, 0, 0)))
            feature.Angle = float(arguments.get("angle", 360))
            feature.Solid = arguments.get("solid", True)
            feature.Symmetric = arguments.get("symmetric", False)

        return "Part::Revolution", configure

    offset = float(arguments["offset"])
    if offset == 0:
        raise GuardError("INVALID_ARGUMENT", "offset must not be 0")

    def configure(feature) -> None:
        feature.Source = source
        feature.Value = offset
        feature.Join = arguments.get("join", "Arc")
        feature.Fill = arguments.get("fill", False)

    return "Part::Offset", configure


def _part_modify(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    operation = arguments["operation"]
    required, optional = _MODIFICATIONS[operation]
    for name in required:
        if name not in arguments:
            raise GuardError("INVALID_ARGUMENT", f"{operation} needs {name}")
    for names in _MODIFICATIONS.values():
        for name in names[0] + names[1]:
            if name in arguments and name not in required + optional:
                raise GuardError("INVALID_ARGUMENT", f"{operation} does not take {name}")
    source = _shaped(document, arguments["object"])
    container = _container([source])
    # Right before the transaction: this checks the state token.
    type_id, configure = _modification(arguments, document, source)

    def build(feature) -> None:
        configure(feature)
        source.Visibility = False

    result = _create_feature(arguments, document, "part_modify", type_id, container, build)
    return {**result, "operation": operation, "source": source.Name}


# ---------------------------------------------------------------------------
# Placement, properties and appearance


def _require_writable(obj, name: str) -> str:
    """Return the type of a property that a client may set."""
    if name not in obj.PropertiesList:
        raise GuardError("PROPERTY_NOT_FOUND", f"{obj.Name} has no property named {name!r}")
    type_id = obj.getTypeIdOfProperty(name)
    if type_id not in _PROPERTY_VALUES:
        raise GuardError(
            "PROPERTY_NOT_ALLOWED", f"{obj.Name}.{name} is a {type_id}, which cannot be set here"
        )
    flags = {*obj.getEditorMode(name), *obj.getTypeOfProperty(name), *obj.getPropertyStatus(name)}
    if flags & {"ReadOnly", "Hidden", "Immutable"}:
        raise GuardError("PROPERTY_READ_ONLY", f"{obj.Name}.{name} is read only or internal")
    _require_unbound(obj, name)
    return type_id


def _property_value(obj, name: str, value):
    """Return ``value`` as it is assigned to the property ``name``."""
    type_id = _require_writable(obj, name)
    kind = _PROPERTY_VALUES[type_id]
    schema = _PLACEMENT if kind == "object" else {"type": kind}
    violation = protocol._schema_violation(value, schema, name)
    if violation:
        raise GuardError("INVALID_ARGUMENT", violation)
    if kind == "object":
        return _new_placement(value, getattr(obj, name))
    if type_id == "App::PropertyEnumeration":
        choices = obj.getEnumerationsOfProperty(name)
        if value not in choices:
            raise GuardError(
                "INVALID_ARGUMENT", f"{value!r} is not a {name}; one of: {', '.join(choices)}"
            )
    if kind == "number":
        return float(value)
    return int(value) if kind == "integer" else value


def _set_values(arguments: dict, document, obj, tool: str, values: dict) -> dict:
    """Assign checked ``values`` as one undo step."""

    def change():
        invalid_before = guards.invalid_objects(document)
        for name, value in values.items():
            setattr(obj, name, value)
        count = _recompute(document, invalid_before)
        for name, value in values.items():
            _require_kept(obj, name, value)
        return count, _token(document, obj)

    (count, token), summary = _mutate(arguments, document, tool, change)
    return {
        "document": document.Name,
        "object": obj.Name,
        "label": obj.Label,
        "state_token": token,
        "units": _UNITS,
        **summary,
        "recompute_count": count,
    }


def _set_placement(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    obj = get_object(document, arguments["object"])
    if not arguments["placement"]:
        raise GuardError("INVALID_ARGUMENT", "the placement is empty")
    value = _property_value(obj, "Placement", arguments["placement"])
    result = _set_values(arguments, document, obj, "set_placement", {"Placement": value})
    return {**result, "placement": _placement(obj.Placement)}


def _copy_object(arguments: dict) -> dict:
    """Add links to an object, all as one undo step."""
    document = get_document(arguments.get("document"))
    source = get_object(document, arguments["object"])
    if source.isDerivedFrom("App::Link"):
        raise GuardError("INVALID_ARGUMENT", f"{source.Name} is a copy; copy its original")
    if not source.hasExtension("App::GeoFeatureGroupExtension"):
        _shaped(document, source.Name)
    container = _container([source])
    placements = [_new_placement(spec, source.Placement) for spec in arguments["placements"]]

    def change():
        invalid_before = guards.invalid_objects(document)
        copies = []
        for placement in placements:
            link = document.addObject("App::Link", arguments.get("name", f"{source.Name}Copy"))
            if container is not None:
                container.addObject(link)
            link.LinkedObject = source
            link.Placement = placement
            copies.append(link)
        count = _recompute(document, invalid_before, {link.Name for link in copies})
        return copies, count

    (copies, count), summary = _mutate(arguments, document, "copy_object", change)
    return {
        "document": document.Name,
        "source": source.Name,
        "copies": [
            {"object": link.Name, "label": link.Label, "placement": _placement(link.Placement)}
            for link in copies
        ],
        "units": _UNITS,
        **summary,
        "recompute_count": count,
    }


def _set_object_properties(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    obj = get_object(document, arguments["object"])
    if not arguments["properties"]:
        raise GuardError("INVALID_ARGUMENT", "no property was given")
    # All are checked before any is set.
    values = {
        name: _property_value(obj, name, value) for name, value in arguments["properties"].items()
    }
    result = _set_values(arguments, document, obj, "set_object_properties", values)
    properties = {}
    for name in values:
        value = _plain(getattr(obj, name))
        properties[name] = _placement(value) if isinstance(value, FreeCAD.Placement) else value
    return {**result, "properties": properties}


def _set_appearance(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    obj = get_object(document, arguments["object"])
    if not FreeCAD.GuiUp:
        raise GuardError("GUI_UNAVAILABLE", "appearance needs the FreeCAD graphical interface")
    view = obj.ViewObject
    wanted = [name for name in ("color", "transparency", "display_mode") if name in arguments]
    if not wanted:
        raise GuardError("INVALID_ARGUMENT", "pass color, transparency or display_mode")
    # All are checked first: aborting a transaction does not restore every view property.
    for name, attribute in (("color", "ShapeColor"), ("transparency", "Transparency")):
        if name in arguments and not hasattr(view, attribute):
            raise GuardError("PROPERTY_NOT_FOUND", f"{obj.Name} has no {name}")
    mode = arguments.get("display_mode")
    if mode is not None and mode not in view.listDisplayModes():
        raise GuardError(
            "INVALID_ARGUMENT",
            f"{mode!r} is not a display mode; one of: {', '.join(view.listDisplayModes())}",
        )

    def change() -> None:
        if "color" in arguments:
            view.ShapeColor = tuple(float(value) for value in arguments["color"])
        if "transparency" in arguments:
            view.Transparency = int(arguments["transparency"])
        if mode is not None:
            view.DisplayMode = mode

    _, summary = _mutate(arguments, document, "set_appearance", change)
    result = {"document": document.Name, "object": obj.Name, **summary}
    if hasattr(view, "ShapeColor"):
        result["color"] = list(view.ShapeColor[:3])
    if hasattr(view, "Transparency"):
        result["transparency"] = view.Transparency
    result["display_mode"] = view.DisplayMode
    return result


# ---------------------------------------------------------------------------
# VarSet


def _variables(varset) -> dict:
    return {
        name: {
            "type": varset.getTypeIdOfProperty(name),
            "value": _plain(getattr(varset, name)),
        }
        for name in varset.PropertiesList
        if varset.getTypeIdOfProperty(name) in _VARIABLE_TYPES
    }


def _check_variable(varset, variable: dict) -> tuple:
    """Return ``(name, type to add or None, value)``. ``varset`` is None while it is new."""
    name = variable["name"]
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
        raise GuardError("INVALID_ARGUMENT", f"{name!r} is not a variable name")
    type_id = variable.get("type")
    exists = varset is not None and name in varset.PropertiesList
    if exists:
        current = varset.getTypeIdOfProperty(name)
        if current not in _VARIABLE_TYPES:
            raise GuardError("PROPERTY_NOT_ALLOWED", f"{varset.Name}.{name} is not a variable")
        if type_id not in (None, current):
            raise GuardError("TYPE_MISMATCH", f"{varset.Name}.{name} is a {current}")
        _require_unbound(varset, name)
        type_id = current
    elif type_id is None:
        raise GuardError("INVALID_ARGUMENT", f"a new variable needs a type: {name}")
    elif varset is not None and hasattr(varset, name):
        raise GuardError("INVALID_ARGUMENT", f"{name!r} is taken by the object itself")
    value = variable["value"]
    if type_id == "App::PropertyInteger":
        violation = protocol._schema_violation(value, {"type": "integer"}, name)
        if violation:
            raise GuardError("INVALID_ARGUMENT", violation)
        value = int(value)
    else:
        value = float(value)
    return name, None if exists else type_id, value


def _write_variable(varset, name: str, type_id: str | None, value) -> None:
    if type_id is not None:
        if hasattr(varset, name):
            raise GuardError("INVALID_ARGUMENT", f"{name!r} is taken by the object itself")
        varset.addProperty(type_id, name, "Variables")
    setattr(varset, name, value)
    _require_kept(varset, name, value)


def _create_varset(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    variables = [_check_variable(None, item) for item in arguments.get("variables", [])]
    if len({name for name, _type, _value in variables}) != len(variables):
        raise GuardError("INVALID_ARGUMENT", "a variable name is given twice")

    def change():
        invalid_before = guards.invalid_objects(document)
        varset = document.addObject("App::VarSet", arguments.get("name", "VarSet"))
        if "label" in arguments:
            varset.Label = arguments["label"]
        for variable in variables:
            _write_variable(varset, *variable)
        return varset, _recompute(document, invalid_before, {varset.Name})

    (varset, count), summary = _mutate(arguments, document, "create_varset", change)
    return {
        "document": document.Name,
        "object": varset.Name,
        "label": varset.Label,
        "variables": _variables(varset),
        "units": _UNITS,
        **summary,
        "recompute_count": count,
    }


def _set_varset_property(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    varset = get_object(document, arguments["varset"])
    if not varset.isDerivedFrom("App::VarSet"):
        raise GuardError("NOT_A_VARSET", f"{varset.Name} is not an App::VarSet")
    variable = _check_variable(
        varset, {key: arguments[key] for key in ("name", "type", "value") if key in arguments}
    )

    def change():
        invalid_before = guards.invalid_objects(document)
        _write_variable(varset, *variable)
        return _recompute(document, invalid_before)

    count, summary = _mutate(arguments, document, "set_varset_property", change)
    name = variable[0]
    return {
        "document": document.Name,
        "object": varset.Name,
        "name": name,
        "added": variable[1] is not None,
        "expression": f"{varset.Name}.{name}",
        "variables": _variables(varset),
        "units": _UNITS,
        **summary,
        "recompute_count": count,
    }


# ---------------------------------------------------------------------------
# Registration


def _string(description: str) -> dict:
    return {"type": "string", "minLength": 1, "description": description}


def _flag(description: str, default: bool = False) -> dict:
    return {"type": "boolean", "default": default, "description": description}


def _choice(values, description: str) -> dict:
    return {"type": "string", "enum": list(values), "description": description}


def _schema(properties: dict, required: tuple[str, ...] = ()) -> dict:
    return {
        "type": "object",
        "properties": properties,
        "required": list(required),
        "additionalProperties": False,
    }


def _triple(description: str) -> dict:
    return {
        "type": "array",
        "items": {"type": "number"},
        "minItems": 3,
        "maxItems": 3,
        "description": description,
    }


def _names(description: str) -> dict:
    return {
        "type": "array",
        "items": {"type": "string", "minLength": 1},
        "minItems": 1,
        "uniqueItems": True,
        "description": description,
    }


_LENGTH = {"type": "number", "exclusiveMinimum": 0}
_NUMBER = {"type": "number"}
_RADIUS = {"type": "number", "minimum": 0}
_DOCUMENT = _string("Internal name of the document. Defaults to the active document.")
_OBJECT = _string("Internal name of the object.")
_NAME = _string("Wanted internal name; FreeCAD may change it to keep it unique.")
_LABEL = _string("Display name.")
_ALLOW_CLEAR_REDO = _flag(
    "Allow the change although it discards the redo history. The history is lost even if the "
    "change then fails and is rolled back."
)
_PLACEMENT = _schema(
    {
        "position": _triple("[x, y, z] in mm."),
        "rotation_axis": _triple("Axis of the rotation; needs rotation_angle."),
        "rotation_angle": {"type": "number", "description": "Angle in deg about rotation_axis."},
        "yaw_pitch_roll": _triple("Rotation as [yaw, pitch, roll] in deg instead of an axis."),
    }
)
_PRIMITIVE_DIMENSIONS = {
    **dict.fromkeys(("length", "width", "height", "radius"), _LENGTH),
    **dict.fromkeys(("radius1", "radius2"), _RADIUS),
    **dict.fromkeys(("angle", "angle1", "angle2", "angle3"), _NUMBER),
    **dict.fromkeys(_PRIMITIVES["Wedge"], _NUMBER),
}
_VARIABLE = {
    "name": _string("Name of the variable: letters, digits and underscores."),
    "type": _choice(_VARIABLE_TYPES, "Needed for a new variable."),
    "value": {"type": "number", "description": "Length in mm, angle in deg, or a plain number."},
}


def _tool_schema(properties: dict, required: tuple[str, ...]) -> dict:
    return _schema(
        {"document": _DOCUMENT, **properties, "allow_clear_redo": _ALLOW_CLEAR_REDO}, required
    )


# (name, handler, description, input schema); all of them change the document.
_PART_TOOLS = (
    (
        "part_create_primitive",
        _part_create_primitive,
        "Create a Part solid. Box takes length, width, height; Cylinder radius, height, angle; "
        "Sphere radius, angle1, angle2, angle3; Cone radius1, radius2, height, angle; Torus "
        "radius1, radius2, angle1, angle2, angle3; Wedge xmin ... z2max. Lengths in mm, angles "
        "in deg; what is left out keeps the FreeCAD default.",
        _tool_schema(
            {
                "type": _choice(_PRIMITIVES, "Kind of solid."),
                **_PRIMITIVE_DIMENSIONS,
                "placement": _PLACEMENT,
                "name": _NAME,
                "label": _LABEL,
            },
            ("type",),
        ),
    ),
    (
        "part_boolean",
        _part_boolean,
        "Combine Part objects: Fuse, Cut, Common, Section or Compound. Cut and Section take two "
        "objects, the base first. The operands are hidden.",
        _tool_schema(
            {
                "operation": _choice(_BOOLEANS, "Boolean operation."),
                "objects": _names("Internal names of the operands."),
                "refine": _flag("Merge faces that lie on the same surface."),
                "name": _NAME,
                "label": _LABEL,
            },
            ("operation", "objects"),
        ),
    ),
    (
        "part_modify",
        _part_modify,
        "Make a new Part feature from an object. Fillet needs subelements and radius; Chamfer "
        "subelements and size; Mirror plane or reference (object:FaceN); Extrude length, with "
        "direction or reference (object:EdgeN) or along the normal of the profile; Revolve "
        "axis_direction or reference (object:EdgeN); Offset3D offset. Every FaceN or EdgeN "
        "needs the state_token of its object.",
        _tool_schema(
            {
                "operation": _choice(_MODIFICATIONS, "What to do."),
                "object": _string("Internal name of the source object."),
                "subelements": _names("EdgeN or FaceN (all its edges) of the source object."),
                "state_token": _string("state_token of the inspected object with the FaceN/EdgeN."),
                "radius": _LENGTH,
                "size": _LENGTH,
                "size2": _LENGTH,
                "plane": _choice(_MIRROR_NORMALS, "Mirror plane through base_point."),
                "base_point": _triple("A point of the mirror plane. Defaults to the origin."),
                "reference": _string("object:FaceN (Mirror) or object:EdgeN (Extrude, Revolve)."),
                "length": _LENGTH,
                "direction": _triple("Direction of the extrusion."),
                "reversed": _flag("Extrude the other way."),
                "axis_point": _triple("A point of the axis. Defaults to the origin."),
                "axis_direction": _triple("Direction of the axis of revolution."),
                "angle": {"type": "number", "exclusiveMinimum": 0, "maximum": 360},
                "solid": _flag("Make a solid from a closed profile.", True),
                "symmetric": _flag("Both ways from the profile."),
                "offset": {"type": "number", "description": "Distance in mm; negative is inward."},
                "join": _choice(_JOINS, "How offset faces meet. Defaults to Arc."),
                "fill": _flag("Fill the space between the shape and its offset."),
                "name": _NAME,
                "label": _LABEL,
            },
            ("operation", "object"),
        ),
    ),
)
_OBJECT_TOOLS = (
    (
        "set_placement",
        _set_placement,
        "Move an object. Position or rotation that is left out stays as it is.",
        _tool_schema({"object": _OBJECT, "placement": _PLACEMENT}, ("object", "placement")),
    ),
    (
        "copy_object",
        _copy_object,
        "Repeat a Body, App::Part or Part object at other places, as one undo step: one copy "
        "for each placement. The copies are links, so they follow every change of the original. "
        "Use it for equal parts such as pistons, valves or bolts.",
        _tool_schema(
            {
                "object": _OBJECT,
                "placements": {
                    "type": "array",
                    "items": _PLACEMENT,
                    "minItems": 1,
                    "maxItems": 100,
                    "description": "Placement of each copy. What one leaves out is as in the "
                    "original.",
                },
                "name": _string("Wanted internal name of the copies; FreeCAD numbers them."),
            },
            ("object", "placements"),
        ),
    ),
    (
        "set_object_properties",
        _set_object_properties,
        "Set number, quantity (mm, deg), boolean, string, enumeration or placement properties "
        "of one object, all or none. Read only and internal properties are refused.",
        _tool_schema(
            {
                "object": _OBJECT,
                "properties": {"type": "object", "description": "Property name to new value."},
            },
            ("object", "properties"),
        ),
    ),
    (
        "set_appearance",
        _set_appearance,
        "Set color, transparency or display mode. Needs the graphical interface.",
        _tool_schema(
            {
                "object": _OBJECT,
                "color": {
                    **_triple("[red, green, blue], each from 0 to 1."),
                    "items": {"type": "number", "minimum": 0, "maximum": 1},
                },
                "transparency": {"type": "integer", "minimum": 0, "maximum": 100},
                "display_mode": _string("Display mode, such as Flat Lines or Wireframe."),
            },
            ("object",),
        ),
    ),
    (
        "create_varset",
        _create_varset,
        "Create an App::VarSet of parametric variables. Bind a property to one with "
        "set_expression, such as VarSet.Width.",
        _tool_schema(
            {
                "name": _NAME,
                "label": _LABEL,
                "variables": {
                    "type": "array",
                    "items": _schema(_VARIABLE, ("name", "type", "value")),
                },
            },
            (),
        ),
    ),
    (
        "set_varset_property",
        _set_varset_property,
        "Add a variable to a VarSet or change its value; what is bound to it follows.",
        _tool_schema(
            {"varset": _string("Internal name of the VarSet."), **_VARIABLE},
            ("varset", "name", "value"),
        ),
    ),
)


def register(tools, resources, prompts) -> None:
    """Register the tools of this module."""
    entries = (_PART_TOOLS if _part_available() else ()) + _OBJECT_TOOLS
    for name, handler, description, input_schema in entries:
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
