# SPDX-License-Identifier: LGPL-2.1-or-later

"""MCP tools that create PartDesign bodies, datums and the core sketch based features.

Lengths are in mm and angles in deg.

References
    ``object:FaceN``, ``object:EdgeN`` and ``object:VertexN`` need the
    ``state_token`` of the inspected shape of that object. A name without a colon
    stands for a whole object (an origin element or a datum) and needs none. Every
    reference must be inside the Body that is changed; a face of the result is
    referenced on the feature that made it, not on the Body.

Direction
    A pad extrudes along the sketch normal. A pocket and a hole cut against it.
    ``reversed`` turns the direction around.

Results
    ``state_token`` is that of the shape of the Body, or null while it has none.
    A feature that fails, or that does not leave the Body with exactly one valid
    solid, is rolled back.

Importing this module fails without Part, Sketcher or PartDesign, so that the
provider is then skipped as a whole.
"""

import math
import re

import FreeCAD
import Part
import PartDesign  # noqa: F401  -- registers the PartDesign object types

from mcpserver import guards, live, protocol
from mcpserver.guards import GuardError
from mcpserver.tools_document import get_document, get_object
from mcpserver.tools_inspect import _bound_box, compute_shape_state_token, resolve_target_shape
from mcpserver.tools_sketcher import _body_of, _placement_info, _sketch, _subelement

_UNITS = {"length": "mm", "angle": "deg", "volume": "mm3"}
_ORIGIN_PLANES = ("XY_Plane", "XZ_Plane", "YZ_Plane")
_PLANE_TYPES = ("App::Plane", "PartDesign::Plane", "Part::DatumPlane")
_LINE_TYPES = ("App::Line", "PartDesign::Line", "Part::DatumLine")
_SKETCH_AXIS = r"H_Axis|V_Axis|Axis[0-9]+"
_PAD_TYPES = ("Length", "TwoDimensions", "UpToLast", "UpToFirst", "UpToFace")
_POCKET_TYPES = ("Length", "ThroughAll", "UpToFirst", "UpToFace")


# ---------------------------------------------------------------------------
# Objects and references


def _body(document, name: str):
    body = get_object(document, name)
    if not body.isDerivedFrom("PartDesign::Body"):
        raise GuardError("NOT_A_BODY", f"{body.Name} is not a PartDesign Body")
    return body


def _profile(arguments: dict) -> tuple:
    """Return ``(document, sketch, body of the sketch)``."""
    document = get_document(arguments.get("document"))
    sketch = _sketch(document, arguments["sketch"])
    body = _body_of(sketch)
    if body is None:
        raise GuardError("SKETCH_OUTSIDE_BODY", f"{sketch.Name} is not inside a PartDesign Body")
    return document, sketch, body


def _reference(document, body, reference: str, token: str | None, kinds: tuple[str, ...]):
    """Return ``(object, subelement)`` of a reference into ``body``.

    The subelement is empty for a whole object. ``XY_Plane``, ``Z_Axis`` and the
    like name the elements of the origin of ``body``.
    """
    if ":" in reference:
        obj, element = _subelement(document, reference, token, kinds)
    else:
        element = ""
        obj = next(
            (item for item in body.Origin.OriginFeatures if item.Role == reference), None
        ) or get_object(document, reference)
    if _body_of(obj) != body:
        raise GuardError(
            "REFERENCE_OUTSIDE_BODY",
            f"{obj.Name} does not belong to {body.Name}; reference a feature, datum or origin "
            "element of that Body, not the Body itself",
        )
    return obj, element


def _require_type(obj, types: tuple[str, ...], wanted: str) -> None:
    if not any(obj.isDerivedFrom(type_name) for type_name in types):
        raise GuardError("INVALID_REFERENCE", f"{obj.Name} is not {wanted}")


def _set_enum(obj, name: str, value: str) -> None:
    choices = obj.getEnumerationsOfProperty(name)
    if value not in choices:
        raise GuardError(
            "INVALID_ARGUMENT", f"{value!r} is not a {name}; one of: {', '.join(choices)}"
        )
    setattr(obj, name, value)


# ---------------------------------------------------------------------------
# Results


def _state_token(document, obj) -> str | None:
    """Return the token of the shape of ``obj``, or None without a single shape."""
    try:
        resolved = resolve_target_shape(document, object_name=obj.Name)
    except GuardError:  # several instances; the client has to name one by its path
        return None
    return compute_shape_state_token(resolved) if resolved.has_shape else None


def _volume(body) -> float:
    return sum(solid.Volume for solid in body.Shape.Solids)


# ---------------------------------------------------------------------------
# create_body and datums


def _create_body(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    part = None
    if "part" in arguments:
        part = get_object(document, arguments["part"])
        if not part.isDerivedFrom("App::Part"):
            raise GuardError("NOT_A_PART", f"{part.Name} is not an App::Part")

    def mutate():
        body = document.addObject("PartDesign::Body", arguments.get("name", "Body"))
        if "label" in arguments:
            body.Label = arguments["label"]
        if part is not None:
            part.addObject(body)
        return body

    body, summary = guards.transacted_mutation(
        document, "create_body", mutate, allow_clear_redo=arguments.get("allow_clear_redo", False)
    )
    origin = {item.Role: item.Name for item in body.Origin.OriginFeatures}
    return {
        "document": document.Name,
        "body": body.Name,
        "label": body.Label,
        "part": part.Name if part else None,
        "origin_planes": {role: origin[role] for role in _ORIGIN_PLANES},
        "state_token": _state_token(document, body),
        "units": _UNITS,
        **summary,
    }


def _create_datum(arguments: dict, tool: str, type_name: str, map_modes: dict) -> dict:
    """``map_modes`` holds the default map mode per kind of subelement; "" is any other."""
    document = get_document(arguments.get("document"))
    body = _body(document, arguments["body"])
    support, element = _reference(
        document,
        body,
        arguments.get("support", "XY_Plane"),
        arguments.get("state_token"),
        ("Face", "Edge", "Vertex"),
    )
    kind = element.rstrip("0123456789")
    map_mode = arguments.get("map_mode") or map_modes.get(kind, map_modes[""])
    offset = arguments.get("attachment_offset", {})

    def mutate():
        default_name = "Datum" + type_name.rpartition("::")[2]
        datum = document.addObject(type_name, arguments.get("name", default_name))
        body.addObject(datum)
        datum.AttachmentSupport = [(support, element)]
        _set_enum(datum, "MapMode", map_mode)
        datum.AttachmentOffset = FreeCAD.Placement(
            FreeCAD.Vector(offset.get("x", 0), offset.get("y", 0), offset.get("z", 0)),
            FreeCAD.Rotation(offset.get("yaw", 0), offset.get("pitch", 0), offset.get("roll", 0)),
        )
        return datum

    datum, summary = guards.transacted_mutation(
        document, tool, mutate, allow_clear_redo=arguments.get("allow_clear_redo", False)
    )
    return {
        "document": document.Name,
        "body": body.Name,
        "datum": datum.Name,
        "label": datum.Label,
        "type_id": datum.TypeId,
        "support": {"object": support.Name, "subelement": element or None},
        "map_mode": datum.MapMode,
        "placement": _placement_info(datum.Placement),
        "state_token": _state_token(document, body),
        "units": _UNITS,
        **summary,
    }


def _create_datum_plane(arguments: dict) -> dict:
    return _create_datum(
        arguments, "create_datum_plane", "PartDesign::Plane", {"": "FlatFace"}
    )


def _create_datum_line(arguments: dict) -> dict:
    return _create_datum(
        arguments, "create_datum_line", "PartDesign::Line", {"": "ObjectX", "Edge": "Tangent"}
    )


def _create_datum_point(arguments: dict) -> dict:
    return _create_datum(
        arguments,
        "create_datum_point",
        "PartDesign::Point",
        {"": "ObjectOrigin", "Vertex": "Vertex"},
    )


# ---------------------------------------------------------------------------
# Solid features


def _require_single_solid(document, body, feature) -> int:
    """Recompute and refuse a feature that does not leave one valid solid.

    Return the number of recomputed objects.
    """
    if document.RecomputesFrozen:
        raise GuardError(
            "RECOMPUTES_FROZEN", "recomputes are frozen, so the feature cannot be checked"
        )
    count = document.recompute()
    if count < 0:
        raise GuardError("RECOMPUTE_FAILED", "the recompute failed")
    for obj in (feature, body):
        if "Invalid" in obj.State:
            raise GuardError("RECOMPUTE_FAILED", f"{obj.Name}: {obj.getStatusString()}")
    shape = body.Shape
    if shape.isNull() or not shape.Solids:
        raise GuardError("EMPTY_SHAPE", f"{feature.Name} leaves {body.Name} without a solid")
    if len(shape.Solids) != 1:
        raise GuardError(
            "MULTIPLE_SOLIDS",
            f"{feature.Name} leaves {body.Name} with {len(shape.Solids)} separate solids",
        )
    if not shape.isValid():
        raise GuardError("INVALID_SHAPE", f"{feature.Name} makes an invalid shape")
    return count


def _solid_feature(
    arguments: dict,
    profile: tuple,
    tool: str,
    type_name: str,
    configure,
    *,
    subtractive: bool = False,
    extent: str | None = None,
) -> tuple[object, dict]:
    """Add one feature on the sketch as one undo step; return it and the result.

    ``extent`` names the property that a live build lets grow to its value.
    """
    document, sketch, body = profile
    if subtractive and not body.Shape.Solids:
        raise GuardError("NO_BASE_SOLID", f"{body.Name} has no solid to cut from")
    volume_before = _volume(body)

    def mutate():
        feature = document.addObject(
            type_name, arguments.get("name", type_name.rpartition("::")[2])
        )
        body.addObject(feature)
        feature.Profile = sketch
        configure(feature)
        sketch.Visibility = False
        live.grow(document, feature, extent)
        return feature, _require_single_solid(document, body, feature)

    (feature, recompute_count), summary = guards.transacted_mutation(
        document, tool, mutate, allow_clear_redo=arguments.get("allow_clear_redo", False)
    )
    volume = _volume(body)
    return feature, {
        "document": document.Name,
        "body": body.Name,
        "feature": feature.Name,
        "label": feature.Label,
        "type_id": feature.TypeId,
        "sketch": sketch.Name,
        "tip": body.Tip.Name,
        "is_valid": body.Shape.isValid(),
        "solid_count": len(body.Shape.Solids),
        "bound_box": _bound_box(body.Shape),
        "volume": volume,
        "volume_change": volume - volume_before,
        "state_token": _state_token(document, body),
        "feature_state_token": _state_token(document, feature),
        "units": _UNITS,
        **summary,
        # The recompute inside the change did the work; the one after it found none.
        "recompute_count": recompute_count,
    }


def _extrude(arguments: dict, tool: str, type_name: str, *, subtractive: bool) -> dict:
    """Pad or pocket."""
    profile = _profile(arguments)
    document, _sketch_object, body = profile
    kind = arguments.get("type", "Length")
    midplane = arguments.get("midplane", False)
    # Each value belongs to some types only; a value that would be ignored is refused.
    for name, types in (
        ("length", ("Length", "TwoDimensions")),
        ("length2", ("TwoDimensions",)),
        ("up_to_face", ("UpToFace",)),
    ):
        if name == "length2" and subtractive:
            continue
        if (name in arguments) != (kind in types):
            verb = "needs" if kind in types else "does not take"
            raise GuardError("INVALID_ARGUMENT", f"type {kind} {verb} {name}")
    if midplane and kind not in ("Length", "ThroughAll"):
        raise GuardError("INVALID_ARGUMENT", f"midplane cannot be used with type {kind}")

    up_to = None
    if kind == "UpToFace":
        up_to = _reference(
            document, body, arguments["up_to_face"], arguments.get("state_token"), ("Face",)
        )
        if not up_to[1]:
            _require_type(up_to[0], _PLANE_TYPES, "a plane; pass object:FaceN or a datum plane")

    def configure(feature) -> None:
        two_sides = kind == "TwoDimensions"
        feature.SideType = "Two sides" if two_sides else "Symmetric" if midplane else "One side"
        feature.Type = "Length" if two_sides else kind
        feature.Reversed = arguments.get("reversed", False)
        if "length" in arguments:
            feature.Length = float(arguments["length"])
        if two_sides:
            feature.Type2 = "Length"
            feature.Length2 = float(arguments["length2"])
        if up_to:
            feature.UpToFace = (up_to[0], [up_to[1]])

    feature, result = _solid_feature(
        arguments,
        profile,
        tool,
        type_name,
        configure,
        subtractive=subtractive,
        extent="Length" if "length" in arguments else None,
    )
    return {**result, "extent_type": kind, "midplane": midplane, "reversed": feature.Reversed}


def _partdesign_pad(arguments: dict) -> dict:
    return _extrude(arguments, "partdesign_pad", "PartDesign::Pad", subtractive=False)


def _partdesign_pocket(arguments: dict) -> dict:
    return _extrude(arguments, "partdesign_pocket", "PartDesign::Pocket", subtractive=True)


def _axis_reference(arguments: dict, profile: tuple) -> tuple:
    """Return ``(object, subelement)`` of the axis that a sketch is turned around."""
    document, sketch, body = profile
    axis = arguments.get("axis", "V_Axis")
    if re.fullmatch(_SKETCH_AXIS, axis):
        return sketch, axis
    reference = _reference(document, body, axis, arguments.get("state_token"), ("Edge",))
    if not reference[1]:
        _require_type(reference[0], _LINE_TYPES, "an axis; pass object:EdgeN or a datum line")
    return reference


def _revolved(arguments: dict, tool: str, type_name: str, *, subtractive: bool) -> dict:
    """Revolution or groove."""
    profile = _profile(arguments)
    reference = _axis_reference(arguments, profile)
    angle = float(arguments.get("angle", 360))
    midplane = arguments.get("midplane", False)

    def configure(feature) -> None:
        feature.SideType = "Symmetric" if midplane else "One side"
        feature.Type = "Angle"
        feature.Angle = angle
        feature.Reversed = arguments.get("reversed", False)
        feature.ReferenceAxis = (reference[0], [reference[1]])

    feature, result = _solid_feature(
        arguments,
        profile,
        tool,
        type_name,
        configure,
        subtractive=subtractive,
        extent="Angle",
    )
    return {
        **result,
        "angle": angle,
        "axis": {"object": reference[0].Name, "subelement": reference[1] or None},
        "midplane": midplane,
        "reversed": feature.Reversed,
    }


def _partdesign_revolve(arguments: dict) -> dict:
    return _revolved(arguments, "partdesign_revolve", "PartDesign::Revolution", subtractive=False)


def _partdesign_groove(arguments: dict) -> dict:
    return _revolved(arguments, "partdesign_groove", "PartDesign::Groove", subtractive=True)


def _refuse_overlapping_turns(feature) -> None:
    """Refuse a helix whose neighboring turns run through each other.

    FreeCAD makes such a body all the same, and counts what overlaps twice in its volume.
    """
    wanted = {name: getattr(feature, name) for name in ("Mode", "Pitch", "Height", "Turns")}
    if wanted["Mode"] == "pitch-height-angle":
        pitch = feature.Pitch.Value
        turns = feature.Height.Value / pitch
    elif wanted["Mode"] == "pitch-turns-angle":
        pitch, turns = feature.Pitch.Value, feature.Turns
    else:
        turns = feature.Turns
        pitch = feature.Height.Value / turns
    if turns <= 1:
        return
    # A small piece of the helix is made quickly and tells the direction of the axis.
    feature.Mode, feature.Pitch, feature.Turns = "pitch-turns-angle", 1, 0.1
    feature.recompute()
    axis = feature.Axis
    profile = feature.Profile[0].Shape
    try:
        face = Part.makeFace(profile, "Part::FaceMakerBullseye")
    except Part.OCCError:
        face = None  # the feature itself reports what is wrong with the sketch
    if face and feature.isValid():
        out = face.CenterOfMass - feature.Base
        out -= axis * out.dot(axis)
        if out.Length:
            out.normalize()
        step = axis * pitch + out * (pitch * math.tan(math.radians(feature.Angle.Value)))
        shared = sum(part.Area for part in face.common(face.translated(step)).Faces)
        if shared > 1e-6 * face.Area:
            heights = [
                (vertex - feature.Base).dot(axis) for vertex in face.tessellate(0.01)[0]
            ]
            raise GuardError(
                "INVALID_ARGUMENT",
                f"the turns run through each other: the pitch is {pitch:g} mm and the profile is "
                f"{max(heights) - min(heights):.4g} mm along the axis; use a larger pitch or a "
                "smaller profile",
            )
    for name in ("Mode", "Pitch", "Turns", "Height"):
        setattr(feature, name, wanted[name])


def _partdesign_helix(arguments: dict) -> dict:
    profile = _profile(arguments)
    given = tuple(name for name in ("pitch", "height", "turns") if name in arguments)
    if len(given) != 2:
        raise GuardError("INVALID_ARGUMENT", "a helix needs two of pitch, height and turns")
    reference = _axis_reference(arguments, profile)
    subtractive = arguments.get("subtractive", False)

    def configure(feature) -> None:
        feature.ReferenceAxis = (reference[0], [reference[1]])
        feature.Mode = f"{given[0]}-{given[1]}-angle"
        for name in given:
            setattr(feature, name.capitalize(), float(arguments[name]))
        feature.Angle = float(arguments.get("angle", 0))
        feature.LeftHanded = arguments.get("left_handed", False)
        feature.Reversed = arguments.get("reversed", False)
        if not subtractive:
            _refuse_overlapping_turns(feature)

    feature, result = _solid_feature(
        arguments,
        profile,
        "partdesign_helix",
        f"PartDesign::{'Subtractive' if subtractive else 'Additive'}Helix",
        configure,
        subtractive=subtractive,
    )
    return {
        **result,
        "axis": {"object": reference[0].Name, "subelement": reference[1] or None},
        "pitch": feature.Pitch.Value,
        "height": feature.Height.Value,
        "turns": feature.Turns,
        "angle": feature.Angle.Value,
        "left_handed": feature.LeftHanded,
        "reversed": feature.Reversed,
        "subtractive": subtractive,
    }


def _partdesign_hole(arguments: dict) -> dict:
    profile = _profile(arguments)
    depth_type = arguments.get("depth_type", "Dimension")
    if ("depth" in arguments) != (depth_type == "Dimension"):
        verb = "needs" if depth_type == "Dimension" else "does not take"
        raise GuardError("INVALID_ARGUMENT", f"depth_type {depth_type} {verb} depth")
    threaded = arguments.get("threaded", False)
    thread_type = arguments.get("thread_type", "None")
    if threaded and thread_type == "None":
        raise GuardError("INVALID_ARGUMENT", "a threaded hole needs a thread_type")

    def configure(feature) -> None:
        # Before the thread type: it picks the thread size that is nearest to this.
        feature.Diameter = float(arguments["diameter"])
        _set_enum(feature, "ThreadType", thread_type)
        feature.Threaded = threaded
        # The head cuts that exist depend on the thread type.
        _set_enum(feature, "HoleCutType", arguments.get("hole_cut_type", "None"))
        feature.DepthType = depth_type
        if "depth" in arguments:
            feature.Depth = float(arguments["depth"])
        feature.Reversed = arguments.get("reversed", False)

    feature, result = _solid_feature(
        arguments,
        profile,
        "partdesign_hole",
        "PartDesign::Hole",
        configure,
        subtractive=True,
        extent="Depth" if "depth" in arguments else None,
    )
    return {
        **result,
        "diameter": feature.Diameter.Value,
        "depth_type": feature.DepthType,
        "depth": feature.Depth.Value if depth_type == "Dimension" else None,
        "hole_cut_type": feature.HoleCutType,
        "threaded": feature.Threaded,
        "thread_type": feature.ThreadType,
        "thread_size": feature.ThreadSize if thread_type != "None" else None,
        "reversed": feature.Reversed,
    }


# ---------------------------------------------------------------------------
# Registration


def _string(description: str) -> dict:
    return {"type": "string", "minLength": 1, "description": description}


def _flag(description: str) -> dict:
    return {"type": "boolean", "default": False, "description": description}


def _length(description: str) -> dict:
    return {"type": "number", "exclusiveMinimum": 0, "description": description}


def _choice(values: tuple[str, ...], description: str) -> dict:
    return {"type": "string", "enum": list(values), "description": description}


def _schema(properties: dict, required: tuple[str, ...] = ()) -> dict:
    return {
        "type": "object",
        "properties": properties,
        "required": list(required),
        "additionalProperties": False,
    }


_DOCUMENT = _string("Internal name of the document. Defaults to the active document.")
_NAME = _string("Wanted internal name; FreeCAD may change it to keep it unique.")
_TOKEN = _string("state_token of the referenced object; needed with object:FaceN, EdgeN, VertexN.")
_ALLOW_CLEAR_REDO = _flag(
    "Allow the change although it discards the redo history. The history is lost even if the "
    "change then fails and is rolled back."
)
_REVERSED = _flag("Turn the direction around.")
_MIDPLANE = _flag("Symmetric to the sketch plane.")
_UP_TO_FACE = _string("For UpToFace: object:FaceN, a datum plane or XY_Plane, XZ_Plane, YZ_Plane.")

_DATUM_SCHEMA = _schema(
    {
        "document": _DOCUMENT,
        "body": _string("Internal name of the Body."),
        "name": _NAME,
        "support": _string(
            "XY_Plane (default) or another origin element of the Body, a datum of the Body, or "
            "object:FaceN, object:EdgeN or object:VertexN."
        ),
        "state_token": _TOKEN,
        "map_mode": _string("Attachment mode. Defaults to one that suits the support."),
        "attachment_offset": _schema(
            {name: {"type": "number"} for name in ("x", "y", "z", "yaw", "pitch", "roll")}
        ),
        "allow_clear_redo": _ALLOW_CLEAR_REDO,
    },
    ("body",),
)


def _feature_schema(properties: dict, required: tuple[str, ...] = ()) -> dict:
    return _schema(
        {
            "document": _DOCUMENT,
            "sketch": _string("Internal name of a sketch that is inside a Body."),
            "name": _NAME,
            **properties,
            "reversed": _REVERSED,
            "allow_clear_redo": _ALLOW_CLEAR_REDO,
        },
        ("sketch", *required),
    )


_AXIS = _string(
    "V_Axis (default), H_Axis or AxisN (construction line N) of the sketch, X_Axis, "
    "Y_Axis or Z_Axis of the Body, a datum line, or object:EdgeN."
)
_REVOLVED_SCHEMA = _feature_schema(
    {
        "angle": {"type": "number", "exclusiveMinimum": 0, "maximum": 360, "default": 360},
        "axis": _AXIS,
        "state_token": _TOKEN,
        "midplane": _MIDPLANE,
    }
)

# (name, handler, description, input schema); all of them change the document.
_TOOLS = (
    (
        "create_body",
        _create_body,
        "Create a PartDesign Body, optionally inside an App::Part. Returns its origin planes.",
        _schema(
            {
                "document": _DOCUMENT,
                "name": _NAME,
                "label": _string("Label shown in the tree."),
                "part": _string("Internal name of an App::Part that gets the Body."),
                "allow_clear_redo": _ALLOW_CLEAR_REDO,
            }
        ),
    ),
    (
        "create_datum_plane",
        _create_datum_plane,
        "Create a datum plane in a Body, attached to an origin element, datum or subelement.",
        _DATUM_SCHEMA,
    ),
    (
        "create_datum_line",
        _create_datum_line,
        "Create a datum line in a Body, attached to an origin element, datum or subelement.",
        _DATUM_SCHEMA,
    ),
    (
        "create_datum_point",
        _create_datum_point,
        "Create a datum point in a Body, attached to an origin element, datum or subelement.",
        _DATUM_SCHEMA,
    ),
    (
        "partdesign_pad",
        _partdesign_pad,
        "Extrude a sketch of a Body along its normal and add the material. type Length (default) "
        "needs length, TwoDimensions needs length and length2, UpToFace needs up_to_face.",
        _feature_schema(
            {
                "type": _choice(_PAD_TYPES, "How far to extrude. Defaults to Length."),
                "length": _length("Length in mm."),
                "length2": _length("Length of the second side in mm."),
                "up_to_face": _UP_TO_FACE,
                "state_token": _TOKEN,
                "midplane": _MIDPLANE,
            }
        ),
    ),
    (
        "partdesign_pocket",
        _partdesign_pocket,
        "Cut a sketch of a Body into its solid, against the sketch normal; pass reversed=true if "
        "the material is on the normal side. type Length (default) needs length, UpToFace needs "
        "up_to_face. A volume_change of 0 means that the pocket cut nothing.",
        _feature_schema(
            {
                "type": _choice(_POCKET_TYPES, "How far to cut. Defaults to Length."),
                "length": _length("Depth in mm."),
                "up_to_face": _UP_TO_FACE,
                "state_token": _TOKEN,
                "midplane": _MIDPLANE,
            }
        ),
    ),
    (
        "partdesign_revolve",
        _partdesign_revolve,
        "Revolve a sketch of a Body around an axis and add the material.",
        _REVOLVED_SCHEMA,
    ),
    (
        "partdesign_groove",
        _partdesign_groove,
        "Revolve a sketch of a Body around an axis and cut it from the solid.",
        _REVOLVED_SCHEMA,
    ),
    (
        "partdesign_helix",
        _partdesign_helix,
        "Sweep a sketch of a Body along a helix around an axis in its plane, such as the wire of "
        "a coil spring or a thread. Give two of pitch, height and turns; the pitch must be larger "
        "than the profile. The profile lies beside the axis.",
        _feature_schema(
            {
                "axis": _AXIS,
                "state_token": _TOKEN,
                "pitch": _length("Distance between two turns in mm."),
                "height": _length("Height of the path in mm, without the size of the profile."),
                "turns": {"type": "number", "exclusiveMinimum": 0, "maximum": 1000},
                "angle": {
                    "type": "number",
                    "exclusiveMinimum": -89,
                    "exclusiveMaximum": 89,
                    "description": "Cone angle in deg; positive widens. Defaults to 0.",
                },
                "left_handed": _flag("Turn the other way."),
                "subtractive": _flag("Cut instead of add."),
            }
        ),
    ),
    (
        "partdesign_hole",
        _partdesign_hole,
        "Drill a hole at every circle of a sketch of a Body, against the sketch normal; pass "
        "reversed=true if the material is on the normal side. With a thread_type the diameter "
        "selects the nearest thread size, and the drilled diameter follows from that size.",
        _feature_schema(
            {
                "diameter": _length("Diameter in mm."),
                "depth_type": _choice(
                    ("Dimension", "ThroughAll"), "Defaults to Dimension, which needs depth."
                ),
                "depth": _length("Depth in mm."),
                "hole_cut_type": _string(
                    "None (default), Counterbore, Countersink, Counterdrill or a screw standard "
                    "of the thread type."
                ),
                "threaded": _flag("A threaded hole; needs thread_type."),
                "thread_type": _string(
                    "None (default), ISOMetricProfile, ISOMetricFineProfile, UNC, UNF and others."
                ),
            },
            ("diameter",),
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
