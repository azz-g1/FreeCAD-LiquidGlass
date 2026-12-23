# SPDX-License-Identifier: LGPL-2.1-or-later

"""MCP tools for the Assembly workbench: components, joints, solving and motion.

Lengths are in mm and angles in deg.

Joint coordinate systems
    A joint connects one coordinate system on each of two components and acts along
    or about their common Z axis. Each is taken from a face, an edge or a vertex, or
    both from one point and axis (``at``), which suits parts that are in place already.

What the solver does not tell
    ``solve()`` also returns 0 for joints that contradict each other, and
    ``generateSimulation()`` for a formula that it cannot read. So every solution is
    checked here against the joints, and one that does not fulfil them is refused.
"""

import contextlib
import math
import re
import time

import FreeCAD

# Without these modules the tools are not registered, see protocol.
import Assembly  # noqa: F401  -- registers the Assembly object types
import JointObject
import UtilsAssembly

from mcpserver import guards, live, protocol
from mcpserver.guards import GuardError
from mcpserver.tools_document import get_document, get_object
from mcpserver.tools_inspect import (
    _bound_box,
    _placement,
    resolve_target,
    resolve_target_shape,
    validate_subelement_reference,
)
from mcpserver.tools_part import (
    _ALLOW_CLEAR_REDO,
    _DOCUMENT,
    _LABEL,
    _NAME,
    _PLACEMENT,
    _choice,
    _direction,
    _flag,
    _mutate,
    _names,
    _new_placement,
    _schema,
    _string,
    _triple,
    _vector,
)

_UNITS = {"length": "mm", "angle": "deg"}
_SOLVER_ERRORS = {
    -1: "the solver found no solution",
    -2: "there are redundant joints",
    -3: "the joints contradict each other",
    -4: "the assembly is over-constrained",
    -5: "a joint is malformed",
    -6: "no component is grounded; use assembly_ground",
}
# How far a solution may be off a joint.
_LENGTH_TOLERANCE = 1e-3
_ANGLE_TOLERANCE = 0.01
_VOLUME_TOLERANCE = 1e-3

# The joints whose coordinate systems must coincide in the origin, or on the Z axis.
_SAME_POINT = ("Fixed", "Revolute", "Ball")
_SAME_AXIS = ("Cylindrical", "Slider")
_PARALLEL = ("Fixed", "Revolute", "Cylindrical", "Slider", "Parallel")
_NO_ROTATION = ("Fixed", "Slider")
_LIMITS = {
    "length_min": ("LengthMin", "EnableLengthMin", JointObject.JointUsingLimitLength),
    "length_max": ("LengthMax", "EnableLengthMax", JointObject.JointUsingLimitLength),
    "angle_min": ("AngleMin", "EnableAngleMin", JointObject.JointUsingLimitAngle),
    "angle_max": ("AngleMax", "EnableAngleMax", JointObject.JointUsingLimitAngle),
}
# The joints that a motion can drive, with the kinds of motion.
_DRIVABLE = {
    "Revolute": ("Angular",),
    "Slider": ("Linear",),
    "Cylindrical": ("Angular", "Linear"),
}
_FORMULA = re.compile(r"[0-9A-Za-z+\-*/^()., ]{1,200}")
_MAX_FRAMES = 720
_MAX_TRACK = 40
# Showing and checking the frames ends in time for the answer.
_CHECK_SECONDS = 25.0
_FRAME_SECONDS = 1 / 30


# ---------------------------------------------------------------------------
# What an assembly holds


def _assembly(document, name: str):
    obj = get_object(document, name)
    if not obj.isDerivedFrom("Assembly::AssemblyObject"):
        raise GuardError("NOT_AN_ASSEMBLY", f"{obj.Name} is not an assembly")
    return obj


def _group(assembly, type_id: str):
    return next((obj for obj in assembly.Group if obj.TypeId == type_id), None)


def _in_joint_group(assembly) -> list:
    group = _group(assembly, "Assembly::JointGroup")
    return list(group.Group) if group else []


def _joints(assembly) -> list:
    return [obj for obj in _in_joint_group(assembly) if hasattr(obj, "JointType")]


def _grounds(assembly) -> list:
    return [
        obj for obj in _in_joint_group(assembly) if getattr(obj, "ObjectToGround", None) is not None
    ]


def _rigid_groups(assembly) -> list:
    return [obj for obj in _in_joint_group(assembly) if hasattr(obj, "ObjectsToRigidGroup")]


def _components(assembly) -> list:
    return UtilsAssembly.getMovablePartsWithin(assembly, True)


def _component(document, assembly, name: str):
    obj = get_object(document, name)
    if obj not in _components(assembly):
        raise GuardError(
            "NOT_A_COMPONENT",
            f"{obj.Name} is not a component of {assembly.Name}; use assembly_add_components",
        )
    return obj


def _joint(document, assembly, name: str):
    joint = get_object(document, name)
    if joint not in _joints(assembly):
        raise GuardError("NOT_A_JOINT", f"{joint.Name} is not a joint of {assembly.Name}")
    return joint


def _with_view(obj, view_provider) -> None:
    """Give a new Python object its icon and its behavior in the tree."""
    if FreeCAD.GuiUp:
        view_provider(obj.ViewObject)


# ---------------------------------------------------------------------------
# Checking a solution


def _line_angle(first, second) -> float:
    """Return the angle between two axes without their direction, in deg."""
    return math.degrees(math.atan2(first.cross(second).Length, abs(first.dot(second))))


def _deviation(joint) -> tuple[float, float] | None:
    """Return how far a joint is off, as ``(mm, deg)``, or None if that is not known here."""
    kind = joint.JointType
    if kind in ("Distance", "RackPinion", "Screw", "Gears", "Belt"):
        return None
    first = UtilsAssembly.getJcsGlobalPlc(joint.Placement1, joint.Reference1)
    second = UtilsAssembly.getJcsGlobalPlc(joint.Placement2, joint.Reference2)
    between = first.inverse() * second
    x_axis, z_axis = FreeCAD.Vector(1, 0, 0), FreeCAD.Vector(0, 0, 1)
    along = between.Rotation.multVec(z_axis)
    length = angle = 0.0
    if kind in _SAME_POINT:
        length = between.Base.Length
    elif kind in _SAME_AXIS:
        length = math.hypot(between.Base.x, between.Base.y)
    if kind in _PARALLEL:
        angle = _line_angle(along, z_axis)
    if kind in _NO_ROTATION:
        angle = max(angle, _line_angle(between.Rotation.multVec(x_axis), x_axis))
    elif kind == "Perpendicular":
        angle = 90.0 - _line_angle(along, z_axis)
    elif kind == "Angle":
        wanted = abs(joint.Angle.Value if hasattr(joint.Angle, "Value") else joint.Angle) % 180
        angle = abs(_line_angle(along, z_axis) - min(wanted, 180 - wanted))
    return length, angle


def _is_active(assembly, joint) -> bool:
    """Return whether the solver uses this joint."""
    if joint.Suppressed:
        return False
    references = joint.Reference1, joint.Reference2
    return all(
        reference is not None and assembly.isPartConnected(reference[0])
        for reference in references
    )


def _broken_joints(joints: list) -> list[dict]:
    broken = []
    for joint in joints:
        deviation = _deviation(joint)
        if deviation is None:
            continue
        length, angle = deviation
        if length > _LENGTH_TOLERANCE or angle > _ANGLE_TOLERANCE:
            broken.append({"joint": joint.Name, "off_by_mm": length, "off_by_deg": angle})
    return broken


def _solve(assembly) -> None:
    """Move the components so that the joints hold, or raise."""
    grounded = [joint.ObjectToGround for joint in _grounds(assembly)]
    if not grounded:
        raise GuardError("NOT_GROUNDED", _SOLVER_ERRORS[-6])
    before = _positions(grounded)
    code = assembly.solve()
    if code != 0:
        raise GuardError("SOLVER_FAILED", _SOLVER_ERRORS.get(code, f"solver error {code}"))
    broken = _broken_joints([joint for joint in _joints(assembly) if _is_active(assembly, joint)])
    if broken:
        raise GuardError(
            "JOINTS_NOT_FULFILLED",
            "the joints contradict each other or start too far from a solution: "
            + ", ".join(item["joint"] for item in broken),
            {"joints": broken},
        )
    if any(
        not component.Placement.isSame(before[component.Name], _LENGTH_TOLERANCE)
        for component in grounded
    ):
        raise GuardError(
            "GROUNDED_COMPONENT_MOVED", "the joints pull at a grounded component; check them"
        )


def _positions(components: list) -> dict:
    return {component.Name: component.Placement.copy() for component in components}


def _moved(before: dict, components: list) -> list[dict]:
    return [
        {"object": component.Name, "placement": _placement(component.Placement)}
        for component in components
        if component.Name in before
        and not component.Placement.isSame(before[component.Name], 1e-7)
    ]


# ---------------------------------------------------------------------------
# Changes


@contextlib.contextmanager
def _unlocked_on_failure(components: list):
    """Unlock what a failed change has grounded: the undo step does not do that.

    A lock that stays makes the solver ground the component again.
    """
    locked = [obj for obj in components if "ReadOnly" in obj.getPropertyStatus("Placement")]
    try:
        yield
    except BaseException:
        for obj in components:
            if obj not in locked:
                obj.setPropertyStatus("Placement", "-ReadOnly")
        raise


def _ground(assembly, component) -> object:
    joint = UtilsAssembly.getJointGroup(assembly).newObject("App::FeaturePython", "GroundedJoint")
    JointObject.GroundedJoint(joint, component)
    _with_view(joint, JointObject.ViewProviderGroundedJoint)
    joint.Label = f"Ground {component.Label}"
    return joint


def _movable(document, name: str):
    """Return an object that can become a component."""
    obj = get_object(document, name)
    parent = obj.getParentGeoFeatureGroup() or obj.getParentGroup()
    if parent is not None:
        raise GuardError("ALREADY_IN_A_GROUP", f"{obj.Name} is inside {parent.Name}")
    if not UtilsAssembly.getSubMovingParts(obj, True):
        raise GuardError(
            "NOT_A_COMPONENT", f"{obj.Name} is not a body, a part, a solid or a copy of one"
        )
    if obj.isDerivedFrom("Assembly::AssemblyObject"):
        raise GuardError("NOT_A_COMPONENT", f"{obj.Name} is an assembly itself")
    used_by = [
        other.Name
        for other in obj.InList
        if other.isDerivedFrom("Part::Feature") and not other.isDerivedFrom("App::Link")
    ]
    if used_by:
        raise GuardError(
            "IN_USE", f"{obj.Name} is a building block of {used_by[0]}; add that instead"
        )
    return obj


def _add_components(assembly, objects: list) -> None:
    """Put the objects in the assembly without moving them."""
    into = UtilsAssembly.getGlobalPlacement([assembly, ["", ""]]).inverse()
    for obj in objects:
        placement = into * obj.Placement
        assembly.addObject(obj)
        if not obj.Placement.isSame(placement, 1e-9):
            obj.Placement = placement


def _assembly_create(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    objects = [_movable(document, name) for name in arguments.get("components", [])]
    grounded = arguments.get("ground")
    if grounded is not None and grounded not in [obj.Name for obj in objects]:
        raise GuardError("INVALID_ARGUMENT", "ground must be one of components")

    def change():
        with _unlocked_on_failure(objects):
            assembly = document.addObject(
                "Assembly::AssemblyObject", arguments.get("name", "Assembly")
            )
            assembly.Type = "Assembly"
            if "label" in arguments:
                assembly.Label = arguments["label"]
            assembly.newObject("Assembly::JointGroup", "Joints")
            _add_components(assembly, objects)
            if grounded is not None:
                _ground(assembly, get_object(document, grounded))
        return assembly

    assembly, summary = _mutate(arguments, document, "assembly_create", change)
    return {**_describe(document, assembly), **summary}


def _assembly_add_components(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    assembly = _assembly(document, arguments["assembly"])
    objects = [_movable(document, name) for name in arguments["objects"]]
    _, summary = _mutate(
        arguments,
        document,
        "assembly_add_components",
        lambda: _add_components(assembly, objects),
    )
    return {
        "document": document.Name,
        "assembly": assembly.Name,
        "added": [obj.Name for obj in objects],
        "component_count": len(_components(assembly)),
        **summary,
    }


def _assembly_ground(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    assembly = _assembly(document, arguments["assembly"])
    component = _component(document, assembly, arguments["object"])
    grounded = arguments.get("grounded", True)
    present = [joint for joint in _grounds(assembly) if joint.ObjectToGround == component]
    if grounded == bool(present):
        state = "already" if grounded else "not"
        raise GuardError("NOTHING_TO_CHANGE", f"{component.Name} is {state} grounded")

    def change():
        with _unlocked_on_failure([component]):
            if grounded:
                return _ground(assembly, component).Name
        for joint in present:
            component.setPropertyStatus("Placement", "-ReadOnly")
            document.removeObject(joint.Name)
        return None

    joint, summary = _mutate(arguments, document, "assembly_ground", change)
    return {
        "document": document.Name,
        "assembly": assembly.Name,
        "object": component.Name,
        "joint": joint,
        "grounded": [item.ObjectToGround.Name for item in _grounds(assembly)],
        **summary,
    }


def _side(document, assembly, spec: dict, at) -> dict:
    """Return the component, the reference and the offset of one side of a joint."""
    path = spec["object"]
    subelement = spec.get("subelement")
    if at is not None and (subelement or "vertex" in spec):
        raise GuardError("INVALID_ARGUMENT", "pass either at, or a subelement of each side")
    if at is None and not subelement:
        raise GuardError("INVALID_ARGUMENT", f"{path}: pass a subelement, or at for both sides")
    if subelement:
        resolved, _shape = validate_subelement_reference(
            document, path, subelement, spec.get("state_token")
        )
        target = resolved.target
        if "vertex" in spec:
            validate_subelement_reference(document, path, spec["vertex"], spec["state_token"])
    else:
        target = resolve_target(document, **{"object_path" if "." in path else "object_name": path})
    root, below = target.root, ".".join(target.parts)
    component, inside = UtilsAssembly.getComponentReference(
        assembly, root, f"{below}.{subelement or ''}"
    )
    if component is None:
        raise GuardError("NOT_A_COMPONENT", f"{path} is not in {assembly.Name}")
    names = [inside, inside]
    if "vertex" in spec:
        names[1] = inside[: len(inside) - len(subelement)] + spec["vertex"]
    return {
        "component": component,
        "reference": [component, names],
        "offset": _new_placement(spec.get("placement", {})),
    }


def _joint_values(kind: str, arguments: dict) -> dict:
    """Return the properties of a joint, after checking that ``kind`` has them."""
    values = {}
    for name, attribute, kinds in (
        ("angle", "Angle", JointObject.JointUsingAngle),
        ("distance", "Distance", JointObject.JointUsingDistance),
        ("distance2", "Distance2", JointObject.JointUsingDistance2),
    ):
        if name in arguments:
            if kind not in kinds:
                raise GuardError("INVALID_ARGUMENT", f"a {kind} joint does not take {name}")
            values[attribute] = float(arguments[name])
        elif kind in kinds and kind != "Distance":
            raise GuardError("INVALID_ARGUMENT", f"a {kind} joint needs {name}")
    if kind in JointObject.JointNoNegativeDistance:
        if min(values["Distance"], values["Distance2"]) <= 0:
            raise GuardError("INVALID_ARGUMENT", "distance and distance2 must be positive")
    for name, (attribute, switch, kinds) in _LIMITS.items():
        if name in arguments:
            if kind not in kinds:
                raise GuardError("INVALID_ARGUMENT", f"a {kind} joint does not take {name}")
            values[attribute] = float(arguments[name])
            values[switch] = True
    for what in ("length", "angle"):
        low, high = arguments.get(f"{what}_min"), arguments.get(f"{what}_max")
        if low is not None and high is not None and low > high:
            raise GuardError("INVALID_ARGUMENT", f"{what}_min is larger than {what}_max")
    return values


def _axis_placement(at: dict) -> object:
    axis = _direction(at["axis"], "axis")
    return FreeCAD.Placement(
        _vector(at["point"]), FreeCAD.Rotation(FreeCAD.Vector(0, 0, 1), axis)
    )


def _assembly_add_joint(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    assembly = _assembly(document, arguments["assembly"])
    kind = arguments["type"]
    at = arguments.get("at")
    place = _axis_placement(at) if at is not None else None
    sides = [_side(document, assembly, arguments[key], at) for key in ("first", "second")]
    if sides[0]["component"] == sides[1]["component"]:
        raise GuardError("SAME_COMPONENT", "a joint connects two different components")
    reverse = arguments.get("reversed", False)
    if reverse and kind not in JointObject.JointUsingReverse:
        raise GuardError("INVALID_ARGUMENT", f"a {kind} joint cannot be reversed")
    values = _joint_values(kind, arguments)
    if not _grounds(assembly):
        raise GuardError("NOT_GROUNDED", _SOLVER_ERRORS[-6])
    components = _components(assembly)
    before = _positions(components)

    def change():
        group = UtilsAssembly.getJointGroup(assembly)
        joint = group.newObject("App::FeaturePython", arguments.get("name", "Joint"))
        JointObject.Joint(joint, JointObject.JointTypes.index(kind))
        _with_view(joint, JointObject.ViewProviderJoint)
        joint.Label = arguments.get(
            "label",
            f"{kind} {sides[0]['component'].Label} - {sides[1]['component'].Label}",
        )
        for name, value in values.items():
            setattr(joint, name, value)
        for number, side in enumerate(sides, 1):
            setattr(joint, f"Offset{number}", side["offset"])
            if place is not None:
                # A detached coordinate system stays where it is put on its component.
                here = UtilsAssembly.getGlobalPlacement(side["reference"])
                setattr(joint, f"Detach{number}", True)
                setattr(joint, f"Placement{number}", here.inverse() * place * side["offset"])
        joint.Proxy.setJointConnectors(joint, [side["reference"] for side in sides])
        if reverse:
            joint.Proxy.flipOnePart(joint)
        if not all(assembly.isPartConnected(side["component"]) for side in sides):
            raise GuardError(
                "NOT_CONNECTED",
                "neither component is connected to the ground yet; start at the grounded one",
            )
        _solve(assembly)
        return joint

    joint, summary = _mutate(arguments, document, "assembly_add_joint", change)
    return {
        "document": document.Name,
        "assembly": assembly.Name,
        **_describe_joint(assembly, joint),
        "moved": _moved(before, components),
        "units": _UNITS,
        **summary,
    }


def _assembly_rigid_group(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    assembly = _assembly(document, arguments["assembly"])
    members = [_component(document, assembly, name) for name in arguments["objects"]]
    for group in _rigid_groups(assembly):
        shared = [obj.Name for obj in group.ObjectsToRigidGroup if obj in members]
        if shared:
            raise GuardError("ALREADY_IN_A_GROUP", f"{shared[0]} is in {group.Name}")

    def change():
        group = UtilsAssembly.getJointGroup(assembly).newObject(
            "App::FeaturePython", arguments.get("name", "RigidGroup")
        )
        JointObject.RigidGroupJoint(group, members)
        _with_view(group, JointObject.ViewProviderRigidGroupJoint)
        if "label" in arguments:
            group.Label = arguments["label"]
        return group

    group, summary = _mutate(arguments, document, "assembly_rigid_group", change)
    return {
        "document": document.Name,
        "assembly": assembly.Name,
        "group": group.Name,
        "objects": [obj.Name for obj in group.ObjectsToRigidGroup],
        **summary,
    }


def _assembly_solve(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    assembly = _assembly(document, arguments["assembly"])
    components = _components(assembly)
    before = _positions(components)
    _, summary = _mutate(arguments, document, "assembly_solve", lambda: _solve(assembly))
    return {
        **_describe(document, assembly),
        "moved": _moved(before, components),
        **summary,
    }


# ---------------------------------------------------------------------------
# Reading


def _describe_joint(assembly, joint) -> dict:
    connected = []
    for reference in (joint.Reference1, joint.Reference2):
        if reference is None:
            connected.append(None)
        else:
            connected.append({"object": reference[0].Name, "subelement": reference[1][0] or None})
    info = {
        "joint": joint.Name,
        "label": joint.Label,
        "type": joint.JointType,
        "first": connected[0],
        "second": connected[1],
        "suppressed": joint.Suppressed,
    }
    if None in connected:
        return {**info, "active": False}
    place = UtilsAssembly.getJcsGlobalPlc(joint.Placement1, joint.Reference1)
    axis = place.Rotation.multVec(FreeCAD.Vector(0, 0, 1))
    deviation = _deviation(joint)
    info.update(
        active=_is_active(assembly, joint),
        point=[place.Base.x, place.Base.y, place.Base.z],
        axis=[axis.x, axis.y, axis.z],
        off_by_mm=deviation[0] if deviation else None,
        off_by_deg=deviation[1] if deviation else None,
    )
    if joint.JointType in ("Revolute", "Cylindrical"):
        info["angle"] = math.degrees(UtilsAssembly.getJointXYAngle(joint))
    return info


def _describe(document, assembly) -> dict:
    components = _components(assembly)
    grounded = [joint.ObjectToGround for joint in _grounds(assembly)]
    in_groups = {
        obj.Name: group.Name
        for group in _rigid_groups(assembly)
        for obj in group.ObjectsToRigidGroup
    }
    return {
        "document": document.Name,
        "assembly": assembly.Name,
        "label": assembly.Label,
        "components": [
            {
                "object": component.Name,
                "label": component.Label,
                "grounded": component in grounded,
                "connected": bool(grounded) and assembly.isPartConnected(component),
                "rigid_group": in_groups.get(component.Name),
                "placement": _placement(component.Placement),
            }
            for component in components
        ],
        "joints": [_describe_joint(assembly, joint) for joint in _joints(assembly)],
        "units": _UNITS,
    }


def _assembly_get_info(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    return _describe(document, _assembly(document, arguments["assembly"]))


# ---------------------------------------------------------------------------
# Motion


class _Plain:
    """The proxy of an object that exists only during one simulation."""

    def dumps(self):
        return None

    def loads(self, state):
        return None


def _motion(document, assembly, spec: dict) -> tuple:
    """Return ``(joint, kind, formula)`` of one motion."""
    joint = _joint(document, assembly, spec["joint"])
    kinds = _DRIVABLE.get(joint.JointType)
    if kinds is None:
        raise GuardError(
            "INVALID_ARGUMENT",
            f"{joint.Name} is a {joint.JointType} joint; a motion drives one of: "
            + ", ".join(_DRIVABLE),
        )
    if not _is_active(assembly, joint):
        raise GuardError("NOT_CONNECTED", f"{joint.Name} is suppressed or not grounded")
    kind = spec.get("type", kinds[0])
    if kind not in kinds:
        raise GuardError("INVALID_ARGUMENT", f"{joint.Name} has no {kind} motion")
    if ("speed" in spec) == ("formula" in spec):
        raise GuardError("INVALID_ARGUMENT", "pass either speed or formula")
    if "formula" in spec:
        formula = spec["formula"]
        if not _FORMULA.fullmatch(formula):
            raise GuardError("INVALID_ARGUMENT", "the formula has characters that are not allowed")
        return joint, kind, formula
    speed = float(spec["speed"])
    if kind == "Angular":
        speed = math.radians(speed)
    return joint, kind, f"initialValue + ({speed:.12f})*time"


def _temporary(document, name: str, properties: tuple):
    obj = document.addObject("App::FeaturePython", name)
    obj.Proxy = _Plain()
    for type_id, attribute, value in properties:
        obj.addProperty(type_id, attribute)
        setattr(obj, attribute, value)
    return obj


@contextlib.contextmanager
def _frames(document, assembly, motions: list, duration: float, steps: int):
    """Compute the motion and yield the number of frames; leave the document as it was.

    The solver reads the motion from objects of the document, so they exist meanwhile.
    No transaction is open: nothing of this is an undo step or drops the redo history.
    """
    guards.require_no_transaction(document)
    components = UtilsAssembly.getMovablePartsWithin(assembly)
    before = _positions(components)
    touched = {obj.Name for obj in document.Objects if "Touched" in obj.State}
    gui_document = None
    if FreeCAD.GuiUp:
        import FreeCADGui

        gui_document = FreeCADGui.getDocument(document.Name)
        modified = gui_document.Modified
    made = []
    try:
        for joint, kind, formula in motions:
            motion = _temporary(
                document,
                "McpMotion",
                (
                    ("App::PropertyXLinkSubHidden", "Joint", [joint, [""]]),
                    ("App::PropertyString", "Formula", formula),
                    ("App::PropertyString", "Kind", kind),
                ),
            )
            motion.addProperty("App::PropertyEnumeration", "MotionType")
            motion.MotionType = ["Angular", "Linear"]
            motion.MotionType = kind
            made.append(motion)
        simulation = _temporary(
            document,
            "McpSimulation",
            (
                ("App::PropertyLinkList", "Group", list(made)),
                ("App::PropertyFloat", "aTimeStart", 0.0),
                ("App::PropertyFloat", "bTimeEnd", duration),
                ("App::PropertyFloat", "cTimeStepOutput", duration / steps),
                ("App::PropertyFloat", "fGlobalErrorTolerance", 1e-6),
            ),
        )
        made.insert(0, simulation)
        code = assembly.generateSimulation(simulation)
        if code != 0:
            raise GuardError("SOLVER_FAILED", _SOLVER_ERRORS.get(code, f"solver error {code}"))
        # The first two frames are both the start.
        count = assembly.numberOfFrames() - 1
        if count < steps:
            raise GuardError(
                "SIMULATION_STOPPED",
                f"the motion ends after {max(count, 0)} of {steps} steps: a formula cannot be "
                "read, or the joints block the motion",
            )
        yield
    finally:
        for component in components:
            if not component.Placement.isSame(before[component.Name], 0.0):
                component.Placement = before[component.Name]
        for obj in made:
            document.removeObject(obj.Name)
        for obj in document.Objects:
            if obj.Name not in touched:
                obj.purgeTouched()
        if gui_document is not None:
            gui_document.Modified = modified


def _pair_state(document, pair: dict) -> tuple[float, float]:
    """Return the ``(distance, overlap volume)`` of two objects where they are now."""
    shapes = []
    for key in ("first", "second"):
        path = pair[key]
        name = "object_path" if "." in path else "object_name"
        shape = resolve_target_shape(document, **{name: path}).shape
        if shape.isNull() or not shape.Solids:
            raise GuardError("NOT_A_SOLID", f"{path} holds no solid")
        shapes.append(shape)
    first, second = shapes
    distance = first.distToShape(second)[0]
    if distance > _LENGTH_TOLERANCE:
        return distance, 0.0
    return distance, sum(solid.Volume for solid in first.common(second).Solids)


def _assembly_simulate(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    assembly = _assembly(document, arguments["assembly"])
    motions = [_motion(document, assembly, spec) for spec in arguments["motions"]]
    if len({(joint.Name, kind) for joint, kind, _formula in motions}) != len(motions):
        raise GuardError("INVALID_ARGUMENT", "a joint is driven twice in the same way")
    track = [_component(document, assembly, name) for name in arguments.get("track", [])]
    pairs = arguments.get("check_pairs", [])
    for pair in pairs:
        _pair_state(document, pair)
    duration = float(arguments.get("duration", 1.0))
    steps = arguments.get("steps", 36)
    leave_at = arguments.get("leave_at_step")
    if leave_at is not None:
        if leave_at > steps:
            raise GuardError("INVALID_ARGUMENT", "leave_at_step is after the last step")
        if document.RedoCount and not arguments.get("allow_clear_redo", False):
            raise GuardError(
                "REDO_HISTORY_PRESENT",
                "leaving the assembly moved would discard the redo history; pass "
                "allow_clear_redo=true to accept that",
            )
    components = _components(assembly)
    checked = [joint for joint in _joints(assembly) if _is_active(assembly, joint)]
    start = _positions(components)
    ends = time.monotonic() + _CHECK_SECONDS

    paths = {component.Name: [] for component in track}
    states = [{"least": math.inf, "least_step": None, "overlaps": []} for _ in pairs]
    travel = dict.fromkeys(start, 0.0)
    wanted = {}
    pairs_checked = 0
    live.announce(document, "assembly_simulate")
    with _frames(document, assembly, motions, duration, steps):
        for step in range(steps + 1):
            assembly.updateForFrame(step + 1)
            broken = _broken_joints(checked)
            if broken:
                raise GuardError(
                    "JOINTS_NOT_FULFILLED",
                    f"the joints do not hold at step {step}",
                    {"step": step, "joints": broken},
                )
            for component in track:
                paths[component.Name].append(_placement(component.Placement))
            for component in components:
                way = component.Placement.Base - start[component.Name].Base
                travel[component.Name] = max(travel[component.Name], way.Length)
            if step == leave_at:
                wanted = _positions(components)
            if time.monotonic() < ends:
                for pair, state in zip(pairs, states):
                    distance, volume = _pair_state(document, pair)
                    if distance < state["least"]:
                        state["least"], state["least_step"] = distance, step
                    if volume > _VOLUME_TOLERANCE:
                        state["overlaps"].append({"step": step, "volume": volume})
                pairs_checked = step + 1
            live.show_frame(document, _FRAME_SECONDS)

    result = {
        "document": document.Name,
        "assembly": assembly.Name,
        "duration": duration,
        "steps": steps,
        "motions": [
            {"joint": joint.Name, "type": kind, "formula": formula}
            for joint, kind, formula in motions
        ],
        "joints_hold": True,
        # Their deviation is not known here; the solver reported no error for them.
        "unchecked_joints": [joint.Name for joint in checked if _deviation(joint) is None],
        "largest_travel": {name: way for name, way in travel.items() if way > 1e-6},
        "paths": paths,
        "units": {**_UNITS, "volume": "mm3", "time": "s"},
    }
    if pairs:
        result["pairs"] = [
            {
                **pair,
                "status": "overlapping" if state["overlaps"] else "clear",
                "least_distance": state["least"],
                "least_distance_step": state["least_step"],
                "overlap_step_count": len(state["overlaps"]),
                "largest_overlap": max(
                    state["overlaps"], key=lambda item: item["volume"], default=None
                ),
            }
            for pair, state in zip(pairs, states)
        ]
        result["pairs_checked_steps"] = pairs_checked
        result["pairs_complete"] = pairs_checked == steps + 1
    if leave_at is not None:

        def change() -> None:
            for component in components:
                if not component.Placement.isSame(wanted[component.Name], 1e-9):
                    component.Placement = wanted[component.Name]

        _, summary = _mutate(arguments, document, "assembly_simulate", change)
        result.update(left_at_step=leave_at, moved=_moved(start, components), **summary)
    return result


def _assembly_bill_of_materials(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    assembly = _assembly(document, arguments["assembly"])
    rows = {}
    for component in _components(assembly):
        original = component.getLinkedObject(True)
        row = rows.setdefault(
            (original.Document.Name, original.Name),
            {"object": original.Name, "label": original.Label, "quantity": 0, "components": []},
        )
        row["quantity"] += 1
        row["components"].append(component.Name)
        shape = getattr(original, "Shape", None)
        if "volume" not in row and hasattr(shape, "isNull") and not shape.isNull():
            row["volume"] = sum(solid.Volume for solid in shape.Solids)
            box = _bound_box(shape)
            row["size"] = [box["XLength"], box["YLength"], box["ZLength"]]
    return {
        "document": document.Name,
        "assembly": assembly.Name,
        "rows": sorted(rows.values(), key=lambda row: row["label"]),
        "component_count": sum(row["quantity"] for row in rows.values()),
        "units": {**_UNITS, "volume": "mm3"},
    }


# ---------------------------------------------------------------------------
# Registration

_ASSEMBLY = _string("Internal name of the assembly.")
_PATH = _string("Name of a component, or the path of an object in it, such as Part.Box.")
_SIDE = _schema(
    {
        "object": _PATH,
        "subelement": _string(
            "FaceN, EdgeN or VertexN. The Z axis of the joint is the axis of a cylinder or "
            "circle, the normal of a plane or the direction of a line."
        ),
        "vertex": _string("Put the origin at this vertex instead of the middle or center."),
        "state_token": _string("Token of the inspected shape; needed with a subelement."),
        "placement": {
            **_PLACEMENT,
            "description": "Shift or turn the coordinate system in itself, such as position "
            "[0, 0, 5] for an offset of 5 mm along the axis.",
        },
    },
    ("object",),
)
_MOTION = _schema(
    {
        "joint": _string("A Revolute, Slider or Cylindrical joint."),
        "type": _choice(("Angular", "Linear"), "Needed only for a Cylindrical joint."),
        "speed": {"type": "number", "description": "Constant speed in deg/s or mm/s."},
        "formula": _string(
            "Position over time instead of a speed, in rad or mm, such as "
            "initialValue + 0.5*sin(6.2832*time)."
        ),
    },
    ("joint",),
)
_PAIR = _schema({"first": _PATH, "second": _PATH}, ("first", "second"))
_NUMBER = {"type": "number"}
_CHANGE = {"document": _DOCUMENT, "allow_clear_redo": _ALLOW_CLEAR_REDO}

# (name, handler, changes the document, description, input schema)
_TOOLS = (
    (
        "assembly_create",
        _assembly_create,
        True,
        "Make an assembly and move finished bodies, parts, solids or copies of them into it. "
        "They keep their place. Ground the one that stands still, such as the housing.",
        _schema(
            {
                "name": _NAME,
                "label": _LABEL,
                "components": _names("Objects at the top level of the document."),
                "ground": _string("The one of components that does not move."),
                **_CHANGE,
            }
        ),
    ),
    (
        "assembly_add_components",
        _assembly_add_components,
        True,
        "Move more finished objects into an assembly. They keep their place.",
        _schema(
            {
                "assembly": _ASSEMBLY,
                "objects": _names("Objects at the top level of the document."),
                **_CHANGE,
            },
            ("assembly", "objects"),
        ),
    ),
    (
        "assembly_ground",
        _assembly_ground,
        True,
        "Fix a component in space, or release it. An assembly needs one that is grounded.",
        _schema(
            {
                "assembly": _ASSEMBLY,
                "object": _string("Internal name of the component."),
                "grounded": _flag("False releases the component.", True),
                **_CHANGE,
            },
            ("assembly", "object"),
        ),
    ),
    (
        "assembly_add_joint",
        _assembly_add_joint,
        True,
        "Connect two components with a joint and solve the assembly. Revolute turns, Slider "
        "shifts, Cylindrical does both, Ball turns in all directions, Fixed does nothing. Start "
        "at the grounded component: the side that is not connected yet moves into place. For "
        "parts that are in place already, pass at instead of subelements, and nothing moves. A "
        "joint that contradicts the others is refused. Give a closed chain only the freedom that "
        "is left, such as Cylindrical for a piston in its bore. Gears, Belt, RackPinion and Screw "
        "couple two joints that exist already.",
        _schema(
            {
                "assembly": _ASSEMBLY,
                "type": _choice(JointObject.JointTypes, "Kind of the joint."),
                "first": _SIDE,
                "second": _SIDE,
                "at": {
                    **_schema(
                        {
                            "point": _triple("[x, y, z] in mm in the document."),
                            "axis": _triple("Direction of the axis of the joint."),
                        },
                        ("point", "axis"),
                    ),
                    "description": "One coordinate system for both sides.",
                },
                "reversed": _flag("Turn the moved component over."),
                "angle": {**_NUMBER, "description": "Angle in deg of an Angle joint."},
                "distance": {
                    **_NUMBER,
                    "description": "Distance in mm; pitch radius of the pinion or the first gear "
                    "or pulley; pitch of the screw.",
                },
                "distance2": {
                    **_NUMBER,
                    "description": "Pitch radius in mm of the second gear or pulley.",
                },
                "length_min": {**_NUMBER, "description": "Limit in mm; Slider, Cylindrical."},
                "length_max": {**_NUMBER, "description": "Limit in mm; Slider, Cylindrical."},
                "angle_min": {**_NUMBER, "description": "Limit in deg; Revolute, Cylindrical."},
                "angle_max": {**_NUMBER, "description": "Limit in deg; Revolute, Cylindrical."},
                "name": _NAME,
                "label": _LABEL,
                **_CHANGE,
            },
            ("assembly", "type", "first", "second"),
        ),
    ),
    (
        "assembly_rigid_group",
        _assembly_rigid_group,
        True,
        "Let components move as one, such as a piston with its pin and rings, or a housing with "
        "its bolts. One joint then carries them all.",
        _schema(
            {
                "assembly": _ASSEMBLY,
                "objects": {**_names("Internal names of the components."), "minItems": 2},
                "name": _NAME,
                "label": _LABEL,
                **_CHANGE,
            },
            ("assembly", "objects"),
        ),
    ),
    (
        "assembly_solve",
        _assembly_solve,
        True,
        "Move the components so that all joints hold, for example after a dimension changed. "
        "Fails without a change if they cannot.",
        _schema({"assembly": _ASSEMBLY, **_CHANGE}, ("assembly",)),
    ),
    (
        "assembly_get_info",
        _assembly_get_info,
        False,
        "Read the components, what is grounded or connected, and the joints with their place, "
        "axis and how far each is off.",
        _schema({"document": _DOCUMENT, "assembly": _ASSEMBLY}, ("assembly",)),
    ),
    (
        "assembly_simulate",
        _assembly_simulate,
        True,
        "Drive joints over time, show the motion and check it: whether every joint holds at each "
        "step, how far the components go, and whether pairs of parts collide on the way. The "
        "components return to the start and nothing is changed, unless leave_at_step is given.",
        _schema(
            {
                "assembly": _ASSEMBLY,
                "motions": {"type": "array", "items": _MOTION, "minItems": 1, "maxItems": 20},
                "duration": {
                    "type": "number",
                    "exclusiveMinimum": 0,
                    "default": 1.0,
                    "description": "Time in s.",
                },
                "steps": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": _MAX_FRAMES,
                    "default": 36,
                    "description": "Number of equal time steps.",
                },
                "track": {
                    **_names("Components whose placement at every step is returned."),
                    "maxItems": _MAX_TRACK,
                },
                "check_pairs": {
                    "type": "array",
                    "items": _PAIR,
                    "minItems": 1,
                    "maxItems": 40,
                    "description": "Pairs that must not overlap at any step.",
                },
                "leave_at_step": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "Leave the assembly as it is at this step, as one undo step.",
                },
                **_CHANGE,
            },
            ("assembly", "motions"),
        ),
    ),
    (
        "assembly_bill_of_materials",
        _assembly_bill_of_materials,
        False,
        "Count the parts of an assembly: copies of one part are one row with their quantity, "
        "size and volume.",
        _schema({"document": _DOCUMENT, "assembly": _ASSEMBLY}, ("assembly",)),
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
