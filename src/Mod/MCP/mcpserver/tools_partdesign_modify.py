# SPDX-License-Identifier: LGPL-2.1-or-later

"""MCP tools that modify the solid of a PartDesign Body.

Fillet, chamfer, thickness, patterns, loft, sweep and boolean operations between
Bodies. Lengths are in mm and angles in deg.

References
    ``object:FaceN`` and ``object:EdgeN`` need the ``state_token`` of the
    inspected shape of that object. ``object`` is the Body or one of its
    features; the shape of the Body is that of its tip. Fillet, chamfer and
    thickness change the tip, so their references must be on the Body or the tip.
    A name without a colon stands for a whole object (a sketch, an origin element
    or a datum) and needs no token. A path through an App::Link is refused.

Results
    ``state_token`` is that of the new shape of the Body, under the path of the
    containers that hold it, not of a link to them. A feature that fails, or that
    does not leave the Body with exactly one valid solid, is rolled back.

Importing this module fails without Part, Sketcher or PartDesign, so that the
provider is then skipped as a whole.
"""

import math

import PartDesign  # noqa: F401  -- registers the PartDesign object types

from mcpserver import guards, protocol
from mcpserver.guards import GuardError
from mcpserver.tools_document import get_document, get_object
from mcpserver.tools_inspect import (
    _bound_box,
    _path_objects,
    compute_shape_state_token,
    resolve_target,
    resolve_target_shape,
)
from mcpserver.tools_partdesign_core import (
    _ALLOW_CLEAR_REDO,
    _DOCUMENT,
    _LINE_TYPES,
    _NAME,
    _PLANE_TYPES,
    _UNITS,
    _body,
    _choice,
    _flag,
    _length,
    _profile,
    _reference,
    _require_single_solid,
    _require_type,
    _schema,
    _string,
    _volume,
)
from mcpserver.tools_sketcher import _body_of, _sketch, _subelement

_CHAMFER_TYPES = ("Equal distance", "Two distances", "Distance and Angle")
_PATTERN_TYPES = ("LinearPattern", "PolarPattern", "Mirrored")
_BOOLEAN_TYPES = ("Fuse", "Cut", "Common")
_JOINS = ("Arc", "Intersection")
_TRANSITIONS = ("Transformed", "Right corner", "Round corner")
_MAX_OCCURRENCES = 1000
_VOLUME_TOL = 1e-6

# The arguments that belong to each pattern type: (required, optional).
_PATTERN_ARGUMENTS = {
    "LinearPattern": (("direction", "length", "occurrences"), ("reversed",)),
    "PolarPattern": (("axis", "occurrences"), ("angle", "reversed")),
    "Mirrored": (("plane",), ()),
}


# ---------------------------------------------------------------------------
# References


def _require_solid(body) -> None:
    if body.Tip is None or not body.Shape.Solids:
        raise GuardError("NO_BASE_SOLID", f"{body.Name} has no solid to work on")


def _require_no_link(document, name: str) -> None:
    """Refuse a path through an App::Link.

    The instance has a placement of its own, but the feature would be built on the
    source, where a referenced face or edge can be somewhere else.
    """
    key = "object_path" if "." in name else "object_name"
    target = resolve_target(document, **{key: name})
    for obj in _path_objects(target.root, target.parts):
        if obj.getLinkedObject(recursive=False) != obj:
            raise GuardError(
                "LINKED_REFERENCE",
                f"{target.path} goes through the link {obj.Name}; reference the Body or its "
                "feature itself",
            )


def _link(document, body, reference: str, token: str | None, kinds: tuple[str, ...]):
    """Return ``(object, subelement)`` of a reference into ``body``.

    Unlike the reference of a sketch based feature, a subelement may be named on
    the Body: it stands for the same subelement of the tip.
    """
    if ":" not in reference:
        return _reference(document, body, reference, token, kinds)
    obj, element = _subelement(document, reference, token, kinds)
    _require_no_link(document, reference.rpartition(":")[0])
    if obj == body:
        _require_solid(body)
        obj = body.Tip
    if _body_of(obj) != body:
        raise GuardError("REFERENCE_OUTSIDE_BODY", f"{obj.Name} does not belong to {body.Name}")
    return obj, element


def _tip_subelements(
    document, body, references: list[str], token: str | None, kinds: tuple[str, ...]
) -> list[str]:
    """Return the subelement names of the tip that ``references`` stand for."""
    wanted = " or ".join(f"object:{kind}N" for kind in kinds)
    elements = []
    for reference in references:
        if ":" not in reference:
            raise GuardError("INVALID_REFERENCE", f"{reference!r} is not of the form {wanted}")
        obj, element = _link(document, body, reference, token, kinds)
        if obj != body.Tip:
            raise GuardError(
                "REFERENCE_NOT_TIP",
                f"{obj.Name} is not the tip of {body.Name}; reference the Body or {body.Tip.Name}",
            )
        elements.append(element)
    return list(dict.fromkeys(elements))


# ---------------------------------------------------------------------------
# Adding a feature


def _source_token(document, obj) -> str:
    """Return the token of the shape of ``obj`` where it is, not where a link shows it.

    A bare name does not say that: with a link to a container of ``obj`` it stands
    for several instances.
    """
    names = []
    while obj is not None:
        names.insert(0, obj.Name)
        obj = obj.getParentGeoFeatureGroup()
    resolved = resolve_target_shape(document, object_path=".".join(names))
    if not resolved.has_shape:
        raise GuardError("NULL_SHAPE", f"{resolved.target.path} has no shape")
    return compute_shape_state_token(resolved)


def _apply(
    arguments: dict,
    document,
    body,
    tool: str,
    type_name: str,
    build,
    *,
    check=None,
    keep_all_solids: bool = False,
) -> tuple[object, dict]:
    """Add one feature to ``body`` as one undo step; return it and the result.

    ``build(feature)`` puts the new feature into the Body and sets it up.
    ``check(volume before, volume after)`` may refuse the result.
    """
    volume_before = _volume(body)

    def mutate():
        # A pattern in a Body that does not allow compounds drops every solid but
        # the first without an error, so look at the result while it may keep all.
        restore = keep_all_solids and not body.AllowCompound
        if restore:
            body.AllowCompound = True
        feature = document.addObject(
            type_name, arguments.get("name", type_name.rpartition("::")[2])
        )
        build(feature)
        count = _require_single_solid(document, body, feature)
        if restore:
            body.AllowCompound = False
            count += _require_single_solid(document, body, feature)
        volume = _volume(body)
        if volume <= _VOLUME_TOL:
            raise GuardError("INVALID_SHAPE", f"{feature.Name} leaves no positive volume")
        if check:
            check(volume_before, volume)
        # Before the commit: a result without its tokens is rolled back.
        tokens = {
            "state_token": _source_token(document, body),
            "feature_state_token": _source_token(document, feature),
        }
        return feature, count, tokens

    (feature, recompute_count, tokens), summary = guards.transacted_mutation(
        document, tool, mutate, allow_clear_redo=arguments.get("allow_clear_redo", False)
    )
    volume = _volume(body)
    return feature, {
        "document": document.Name,
        "body": body.Name,
        "feature": feature.Name,
        "label": feature.Label,
        "type_id": feature.TypeId,
        "tip": body.Tip.Name,
        "is_valid": body.Shape.isValid(),
        "solid_count": len(body.Shape.Solids),
        "bound_box": _bound_box(body.Shape),
        "volume": volume,
        "volume_change": volume - volume_before,
        **tokens,
        "units": _UNITS,
        **summary,
        # The recompute inside the change did the work; the one after it found none.
        "recompute_count": recompute_count,
    }


# ---------------------------------------------------------------------------
# Fillet, chamfer and thickness


def _edge_dressup(arguments: dict, tool: str, type_name: str, configure) -> tuple[object, dict]:
    """Fillet or chamfer."""
    document = get_document(arguments.get("document"))
    body = _body(document, arguments["body"])
    use_all_edges = arguments.get("use_all_edges", False)
    references = arguments.get("references", [])
    if use_all_edges == bool(references):
        raise GuardError("INVALID_ARGUMENT", "pass either references or use_all_edges=true")
    _require_solid(body)
    elements = _tip_subelements(
        document, body, references, arguments.get("state_token"), ("Edge", "Face")
    )
    base = body.Tip

    def build(feature) -> None:
        body.addObject(feature)
        feature.Base = (base, elements)
        feature.UseAllEdges = use_all_edges
        configure(feature)
        base.Visibility = False

    feature, result = _apply(arguments, document, body, tool, type_name, build)
    return feature, {
        **result,
        "base": base.Name,
        "subelements": elements,
        "use_all_edges": use_all_edges,
    }


def _partdesign_fillet(arguments: dict) -> dict:
    def configure(feature) -> None:
        feature.Radius = float(arguments["radius"])

    feature, result = _edge_dressup(
        arguments, "partdesign_fillet", "PartDesign::Fillet", configure
    )
    return {**result, "radius": feature.Radius.Value}


def _partdesign_chamfer(arguments: dict) -> dict:
    chamfer_type = arguments.get("chamfer_type", "Equal distance")
    # Each value belongs to one type only; a value that would be ignored is refused.
    for name, owner in (("size2", "Two distances"), ("angle", "Distance and Angle")):
        if (name in arguments) != (chamfer_type == owner):
            verb = "needs" if chamfer_type == owner else "does not take"
            raise GuardError("INVALID_ARGUMENT", f"chamfer_type {chamfer_type} {verb} {name}")

    def configure(feature) -> None:
        feature.ChamferType = chamfer_type
        feature.Size = float(arguments["size"])
        if "size2" in arguments:
            feature.Size2 = float(arguments["size2"])
        if "angle" in arguments:
            feature.Angle = float(arguments["angle"])
        feature.FlipDirection = arguments.get("flip_direction", False)

    feature, result = _edge_dressup(
        arguments, "partdesign_chamfer", "PartDesign::Chamfer", configure
    )
    return {**result, "chamfer_type": feature.ChamferType, "size": feature.Size.Value}


def _partdesign_thickness(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    body = _body(document, arguments["body"])
    _require_solid(body)
    elements = _tip_subelements(
        document, body, arguments["faces"], arguments.get("state_token"), ("Face",)
    )
    base = body.Tip
    outward = arguments.get("outward", False)
    area_before = body.Shape.Area

    def build(feature) -> None:
        body.addObject(feature)
        feature.Base = (base, elements)
        feature.Value = float(arguments["thickness"])
        feature.Reversed = not outward
        feature.Join = arguments.get("join", "Arc")
        base.Visibility = False

    def check(before: float, after: float) -> None:
        # A wall below the modelling tolerance, or one that does not fit, can come
        # back as the unchanged solid without an error.
        if all(
            math.isclose(new, old, abs_tol=_VOLUME_TOL)
            for new, old in ((after, before), (body.Shape.Area, area_before))
        ):
            raise GuardError("NO_EFFECT", "the thickness left the solid unchanged")
        if not outward and after >= before - _VOLUME_TOL:
            raise GuardError("INVALID_SHAPE", "the wall does not fit: nothing was hollowed out")

    feature, result = _apply(
        arguments,
        document,
        body,
        "partdesign_thickness",
        "PartDesign::Thickness",
        build,
        check=check,
    )
    return {
        **result,
        "base": base.Name,
        "subelements": elements,
        "thickness": feature.Value.Value,
        "outward": outward,
        "join": feature.Join,
    }


# ---------------------------------------------------------------------------
# Patterns


def _originals(document, names: list[str]) -> tuple[object, list]:
    """Return ``(Body, features)`` of the features that are to be repeated."""
    features = [get_object(document, name) for name in names]
    body = _body_of(features[0])
    for feature in features:
        if not feature.isDerivedFrom("PartDesign::FeatureAddSub"):
            raise GuardError(
                "INVALID_REFERENCE",
                f"{feature.Name} is not an additive or subtractive PartDesign feature",
            )
        if body is None or _body_of(feature) != body:
            raise GuardError("REFERENCE_OUTSIDE_BODY", "the features must be inside one Body")
    return body, features


def _partdesign_pattern(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    pattern_type = arguments["pattern_type"]
    required, optional = _PATTERN_ARGUMENTS[pattern_type]
    for name in required:
        if name not in arguments:
            raise GuardError("INVALID_ARGUMENT", f"{pattern_type} needs {name}")
    for name in ("direction", "length", "occurrences", "axis", "angle", "plane", "reversed"):
        if name in arguments and name not in required + optional:
            raise GuardError("INVALID_ARGUMENT", f"{pattern_type} does not take {name}")
    body, features = _originals(document, arguments["features"])
    _require_solid(body)

    key, kinds, types, wanted = {
        "LinearPattern": (
            "direction",
            ("Edge", "Face"),
            _LINE_TYPES + _PLANE_TYPES,
            "a direction; pass an axis, a datum, object:EdgeN or object:FaceN",
        ),
        "PolarPattern": ("axis", ("Edge",), _LINE_TYPES, "an axis; pass object:EdgeN or a line"),
        "Mirrored": ("plane", ("Face",), _PLANE_TYPES, "a plane; pass object:FaceN or a plane"),
    }[pattern_type]
    support, element = _link(
        document, body, arguments[key], arguments.get("state_token"), kinds
    )
    if not element:
        _require_type(support, types, wanted)

    def build(feature) -> None:
        # Before the Body gets it: without originals it is not taken for a solid feature.
        feature.Originals = features
        body.addObject(feature)
        reference = (support, [element])
        if pattern_type == "Mirrored":
            feature.MirrorPlane = reference
            return
        if pattern_type == "LinearPattern":
            feature.Direction = reference
        else:
            feature.Axis = reference
        feature.Mode = "Extent"
        feature.Occurrences = arguments["occurrences"]
        if pattern_type == "LinearPattern":
            feature.Length = float(arguments["length"])
        else:
            feature.Angle = float(arguments.get("angle", 360))
        feature.Reversed = arguments.get("reversed", False)

    _feature, result = _apply(
        arguments,
        document,
        body,
        "partdesign_pattern",
        f"PartDesign::{pattern_type}",
        build,
        keep_all_solids=True,
    )
    return {
        **result,
        "features": [feature.Name for feature in features],
        "reference": {"object": support.Name, "subelement": element or None},
    }


# ---------------------------------------------------------------------------
# Boolean


def _partdesign_boolean(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    body = _body(document, arguments["body"])
    operation = arguments["operation"]
    _require_solid(body)
    tool_bodies = [_body(document, name) for name in arguments["tools"]]
    for tool in tool_bodies:
        if tool == body or body in tool.OutListRecursive:
            raise GuardError(
                "CYCLIC_REFERENCE", f"{tool.Name} is {body.Name} or already depends on it"
            )
        _require_solid(tool)

    def build(feature) -> None:
        body.addObject(feature)
        feature.setObjects(tool_bodies)
        feature.Type = operation
        for tool in tool_bodies:
            tool.Visibility = False

    _feature, result = _apply(
        arguments, document, body, "partdesign_boolean", "PartDesign::Boolean", build
    )
    return {**result, "operation": operation, "tools": [tool.Name for tool in tool_bodies]}


# ---------------------------------------------------------------------------
# Loft and sweep


def _profile_feature(
    arguments: dict, profile: tuple, tool: str, kind: str, configure
) -> tuple[object, dict]:
    """Additive or subtractive loft or pipe on the profile sketch."""
    document, sketch, body = profile
    subtractive = arguments.get("subtractive", False)
    if subtractive:
        _require_solid(body)

    def build(feature) -> None:
        body.addObject(feature)
        feature.Profile = sketch
        configure(feature)
        sketch.Visibility = False

    prefix = "Subtractive" if subtractive else "Additive"
    feature, result = _apply(
        arguments, document, body, tool, f"PartDesign::{prefix}{kind}", build
    )
    return feature, {**result, "sketch": sketch.Name, "subtractive": subtractive}


def _partdesign_loft(arguments: dict) -> dict:
    profile = _profile(arguments)
    document, sketch, body = profile
    sections = [_sketch(document, name) for name in arguments["sections"]]
    for section in sections:
        if section == sketch:
            raise GuardError("INVALID_ARGUMENT", "the profile sketch is not a further section")
        if _body_of(section) != body:
            raise GuardError(
                "REFERENCE_OUTSIDE_BODY", f"{section.Name} does not belong to {body.Name}"
            )

    def configure(feature) -> None:
        feature.Sections = sections
        feature.Ruled = arguments.get("ruled", False)
        feature.Closed = arguments.get("closed", False)
        for section in sections:
            section.Visibility = False

    _feature, result = _profile_feature(arguments, profile, "partdesign_loft", "Loft", configure)
    return {**result, "sections": [section.Name for section in sections]}


def _spine(document, body, references: list[str], token: str | None) -> tuple:
    """Return ``(object, edge names)``; no edge names stand for a whole sketch."""
    if len(references) == 1 and ":" not in references[0]:
        spine = _sketch(document, references[0])
        if _body_of(spine) != body:
            raise GuardError(
                "REFERENCE_OUTSIDE_BODY", f"{spine.Name} does not belong to {body.Name}"
            )
        return spine, []
    if any(":" not in reference for reference in references):
        raise GuardError("INVALID_REFERENCE", "a spine is one sketch name or object:EdgeN values")
    links = [_link(document, body, reference, token, ("Edge",)) for reference in references]
    if any(obj != links[0][0] for obj, _element in links):
        raise GuardError("INVALID_REFERENCE", "the spine edges must be on one object")
    return links[0][0], list(dict.fromkeys(element for _obj, element in links))


def _partdesign_sweep(arguments: dict) -> dict:
    profile = _profile(arguments)
    document, sketch, body = profile
    spine, edges = _spine(document, body, arguments["spine"], arguments.get("state_token"))
    if spine == sketch:
        raise GuardError("INVALID_ARGUMENT", "the profile sketch cannot be its own spine")

    def configure(feature) -> None:
        feature.Spine = (spine, edges)
        feature.Transition = arguments.get("transition", "Transformed")
        spine.Visibility = False

    feature, result = _profile_feature(arguments, profile, "partdesign_sweep", "Pipe", configure)
    return {
        **result,
        "spine": {"object": spine.Name, "subelements": edges},
        "transition": feature.Transition,
    }


# ---------------------------------------------------------------------------
# Registration


def _names(description: str) -> dict:
    return {
        "type": "array",
        "items": {"type": "string", "minLength": 1},
        "minItems": 1,
        "uniqueItems": True,
        "description": description,
    }


_BODY = _string("Internal name of the Body.")
_SKETCH = _string("Internal name of the profile sketch; it is inside a Body.")
_TOKEN = _string(
    "state_token of the referenced object; needed with object:FaceN or EdgeN. All such "
    "references of one call are on that object."
)
_EDGE_REFERENCES = _names(
    "object:EdgeN or object:FaceN (all edges of the face), on the Body or its tip."
)


def _tool_schema(properties: dict, required: tuple[str, ...]) -> dict:
    return _schema(
        {
            "document": _DOCUMENT,
            **properties,
            "name": _NAME,
            "allow_clear_redo": _ALLOW_CLEAR_REDO,
        },
        required,
    )


# (name, handler, description, input schema); all of them change the document.
_TOOLS = (
    (
        "partdesign_fillet",
        _partdesign_fillet,
        "Round edges of the solid of a Body. Pass references with state_token, or "
        "use_all_edges=true.",
        _tool_schema(
            {
                "body": _BODY,
                "references": _EDGE_REFERENCES,
                "state_token": _TOKEN,
                "radius": _length("Radius in mm."),
                "use_all_edges": _flag("Every edge of the solid instead of references."),
            },
            ("body", "radius"),
        ),
    ),
    (
        "partdesign_chamfer",
        _partdesign_chamfer,
        "Chamfer edges of the solid of a Body. Pass references with state_token, or "
        "use_all_edges=true.",
        _tool_schema(
            {
                "body": _BODY,
                "references": _EDGE_REFERENCES,
                "state_token": _TOKEN,
                "size": _length("Size in mm."),
                "chamfer_type": _choice(_CHAMFER_TYPES, "Defaults to Equal distance."),
                "size2": _length("For Two distances: the second size in mm."),
                "angle": {
                    "type": "number",
                    "exclusiveMinimum": 0,
                    "exclusiveMaximum": 180,
                    "description": "For Distance and Angle: the angle in deg.",
                },
                "flip_direction": _flag("Swap the two sides."),
                "use_all_edges": _flag("Every edge of the solid instead of references."),
            },
            ("body", "size"),
        ),
    ),
    (
        "partdesign_thickness",
        _partdesign_thickness,
        "Hollow the solid of a Body into a shell with a wall, open at the given faces.",
        _tool_schema(
            {
                "body": _BODY,
                "faces": _names("Opening faces as object:FaceN, on the Body or its tip."),
                "state_token": _TOKEN,
                "thickness": _length("Wall thickness in mm."),
                "outward": _flag("Add the wall outside the solid instead of inside."),
                "join": _choice(_JOINS, "How wall faces meet. Defaults to Arc."),
            },
            ("body", "faces", "thickness"),
        ),
    ),
    (
        "partdesign_pattern",
        _partdesign_pattern,
        "Repeat additive or subtractive features of a Body. LinearPattern needs direction, "
        "length (from the first to the last instance) and occurrences; PolarPattern needs axis "
        "and occurrences; Mirrored needs plane. occurrences counts the original.",
        _tool_schema(
            {
                "features": _names("Internal names of the features to repeat, of one Body."),
                "pattern_type": _choice(_PATTERN_TYPES, "Kind of pattern."),
                "direction": _string(
                    "X_Axis, Y_Axis, Z_Axis, a datum line or plane, object:EdgeN or object:FaceN."
                ),
                "length": _length("Total length in mm."),
                "occurrences": {"type": "integer", "minimum": 2, "maximum": _MAX_OCCURRENCES},
                "axis": _string("X_Axis, Y_Axis, Z_Axis, a datum line or object:EdgeN."),
                "angle": {
                    "type": "number",
                    "exclusiveMinimum": 0,
                    "maximum": 360,
                    "description": "Total angle in deg. Defaults to 360.",
                },
                "plane": _string(
                    "XY_Plane, XZ_Plane, YZ_Plane, a datum plane or a planar object:FaceN."
                ),
                "reversed": _flag("Turn the direction around."),
                "state_token": _TOKEN,
            },
            ("features", "pattern_type"),
        ),
    ),
    (
        "partdesign_boolean",
        _partdesign_boolean,
        "Combine other Bodies with the solid of a Body: Fuse, Cut or Common.",
        _tool_schema(
            {
                "body": _BODY,
                "tools": _names("Internal names of the Bodies that are combined with it."),
                "operation": _choice(_BOOLEAN_TYPES, "Boolean operation."),
            },
            ("body", "tools", "operation"),
        ),
    ),
    (
        "partdesign_loft",
        _partdesign_loft,
        "Loft from a sketch of a Body through further sketches of it, adding or cutting material.",
        _tool_schema(
            {
                "sketch": _SKETCH,
                "sections": _names("Further section sketches of the same Body, in order."),
                "subtractive": _flag("Cut instead of add."),
                "ruled": _flag("Straight surfaces between the sections."),
                "closed": _flag("Connect the last section to the first."),
            },
            ("sketch", "sections"),
        ),
    ),
    (
        "partdesign_sweep",
        _partdesign_sweep,
        "Sweep a sketch of a Body along a path, adding or cutting material.",
        _tool_schema(
            {
                "sketch": _SKETCH,
                "spine": _names(
                    "The path: one sketch name of the Body, or object:EdgeN values of one object."
                ),
                "state_token": _TOKEN,
                "subtractive": _flag("Cut instead of add."),
                "transition": _choice(
                    _TRANSITIONS, "How corners of the path are built. Defaults to Transformed."
                ),
            },
            ("sketch", "spine"),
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
