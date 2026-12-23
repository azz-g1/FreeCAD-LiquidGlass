# SPDX-License-Identifier: LGPL-2.1-or-later

"""MCP tools that make milling programs for three axis machines with the CAM workbench.

A job has a copy of the part, the stock, the zero point of the program, the tools and the
operations in the order they run. The tool is always above, along -Z of the document. Paths
and depths of operations are measured from the zero point, as in the program; boxes and
positions in the results are in the document.

Speeds are never guessed: a tool needs its spindle speed and feeds. ``cam_export_gcode``
simulates the job first and writes nothing if that finds a cut into the part or a rapid
move through material, and it reads the finished program again before it is written.
"""

import contextlib
import importlib
import math
import re

import FreeCAD

from mcpserver import cam_simulation, guards, live, protocol
from mcpserver.guards import GuardError
from mcpserver.tools_document import get_document, get_object
from mcpserver.tools_draft import _drafting
from mcpserver.tools_inspect import _bound_box, validate_subelement_reference
from mcpserver.tools_io import _publish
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
    _string,
    _triple,
)

_UNITS = {"length": "mm", "feed": "mm/min", "speed": "rpm", "angle": "deg", "volume": "mm3"}
_ORIGINS = (
    "stock_top_corner",
    "stock_top_center",
    "part_top_corner",
    "part_top_center",
    "part_bottom_corner",
)
# Which way of the part points up to the spindle: (axis, angle) of the rotation.
_UP = {
    "+Z": ((0, 0, 1), 0),
    "-Z": ((1, 0, 0), 180),
    "+X": ((0, 1, 0), -90),
    "-X": ((0, 1, 0), 90),
    "+Y": ((1, 0, 0), 90),
    "-Y": ((1, 0, 0), -90),
}

# argument: property of the tool bit
_TOOL_SIZES = {
    "flutes": "Flutes",
    "cutting_length": "CuttingEdgeHeight",
    "length": "Length",
    "shank_diameter": "ShankDiameter",
    "corner_radius": "CornerRadius",
    "tip_angle": "TipAngle",
    "tip_diameter": "TipDiameter",
}
_MILL_SIZES = ("flutes", "cutting_length", "length", "shank_diameter")
_TOOL_TYPES = {
    "endmill": _MILL_SIZES,
    "ballend": _MILL_SIZES,
    "bullnose": (*_MILL_SIZES, "corner_radius"),
    "drill": ("flutes", "length", "tip_angle"),
    "chamfer": ("flutes", "length", "shank_diameter", "tip_angle", "tip_diameter"),
}
_ROUTERS = ("Endmill", "Ballend", "Bullnose", "FaceMill")

# type: (module in Path.Op, tools that can do it, needed arguments, {argument: property})
_CUT = {
    "step_down": "StepDown",
    "start_z": "StartDepth",
    "final_z": "FinalDepth",
}
_OPERATIONS = {
    "facing": (
        "MillFacing",
        _ROUTERS,
        ("step_down",),
        {**_CUT, "step_over": "StepOver", "stock_to_leave": "AxialStockToLeave"},
    ),
    "profile": (
        "Profile",
        _ROUTERS,
        ("step_down",),
        {**_CUT, "side": "Side", "stock_to_leave": "OffsetExtra"},
    ),
    "pocket": (
        "PocketShape",
        _ROUTERS,
        ("subelements", "step_down"),
        {**_CUT, "step_over": "StepOver", "stock_to_leave": "ExtraOffset"},
    ),
    "adaptive": (
        "Adaptive",
        _ROUTERS,
        ("subelements", "step_down"),
        {
            **_CUT,
            "step_over": "StepOverPercent",
            "stock_to_leave": "StockToLeave",
            "side": "Side",
        },
    ),
    "drilling": (
        "Drilling",
        ("Drill", "Reamer"),
        ("subelements",),
        {"start_z": "StartDepth", "final_z": "FinalDepth", "peck_depth": "PeckDepth"},
    ),
    "helix": (
        "Helix",
        _ROUTERS,
        ("subelements", "step_down"),
        {**_CUT, "step_over": "StepOver", "side": "Side"},
    ),
    "deburr": (
        "Deburr",
        ("Chamfer", "VBit"),
        ("subelements", "width"),
        {"width": "Width", "extra_depth": "ExtraDepth"},
    ),
    "engrave": (
        "Engrave",
        (*_ROUTERS, "Chamfer", "VBit"),
        ("final_z", "step_down"),
        _CUT,
    ),
    "roughing": (
        "PlanarSurface",
        ("Ballend", "Bullnose", "Endmill"),
        ("step_down", "step_over"),
        {**_CUT, "step_over": "StepOver", "stock_to_leave": "StockToLeave"},
    ),
    "surface": (
        "PlanarSurface",
        ("Ballend", "Bullnose", "Endmill"),
        ("step_over",),
        {**_CUT, "step_over": "StepOver", "stock_to_leave": "StockToLeave"},
    ),
}
_SETTINGS = sorted({name for entry in _OPERATIONS.values() for name in entry[3]})
_CUT_MODES = ("climb", "conventional")

_GRBL_BLOCKS = {"preamble": "G17 G90", "postamble": "M5\nG17 G90\nM2"}
# name: what the machine cannot do, see _processor
_CONTROLLERS = {
    "linuxcnc": {},
    "mach3_mach4": {},
    "fanuc": {},
    "haas": {},
    # No tool changer, no tool lengths and no drilling cycles; one file for each tool.
    "grbl": {
        "simple": True,
        "properties": {**_GRBL_BLOCKS, "ignored_commands": "M6\nM06"},
    },
}
_EXTENSIONS = (".nc", ".ngc", ".gcode", ".tap", ".cnc")

_RESULT = "SimulationResult"
_SIMULATION_SECONDS = 40.0
_CELLS = 250_000
_SMALLEST_CELL = 0.05
_TOLERANCE = 0.1
_MESH_SIDE = 220


# ---------------------------------------------------------------------------
# The job


def _module(name: str):
    """Import a module of the CAM workbench."""
    try:
        importlib.import_module("Path")
        return importlib.import_module(name)
    except ImportError as error:
        raise GuardError("CAM_UNAVAILABLE", f"the CAM workbench cannot be used: {error}") from error


@contextlib.contextmanager
def _working(document):
    """The CAM workbench works on the active document and asks which tool to take."""
    utilities = _module("PathScripts.PathUtils")
    if FreeCAD.GuiUp:
        _module("PathScripts.PathUtilsGui")  # sets UserInput when it is imported
    asks = utilities.UserInput
    utilities.UserInput = None
    try:
        with _drafting(document):
            yield
    finally:
        utilities.UserInput = asks


def _is_job(obj) -> bool:
    return type(getattr(obj, "Proxy", None)).__name__ == "ObjectJob"


def _job(document, name: str | None):
    if name is not None:
        obj = get_object(document, name)
        if not _is_job(obj):
            raise GuardError("WRONG_TYPE", f"{obj.Name} is no CAM job")
        return obj
    jobs = [obj for obj in document.Objects if _is_job(obj)]
    if len(jobs) != 1:
        raise GuardError(
            "JOB_REQUIRED" if jobs else "NO_JOB",
            "name the job: " + ", ".join(job.Name for job in jobs)
            if jobs
            else "there is no CAM job; make one with cam_create_job",
        )
    return jobs[0]


def _operations(job) -> list:
    """Return the operations in the order they run, without inactive ones."""
    active = _module("Path.Base.Util").activeForOp
    return [op for op in _module("Path.Main.Job").getOperations(job) if active(op)]


def _controller(op):
    return _module("Path.Dressup.Utils").toolController(op)


def _find_operation(job, name: str):
    for op in _module("Path.Main.Job").getOperations(job):
        if op.Name == name:
            return op
    raise GuardError("OPERATION_NOT_FOUND", f"{name} is no operation of {job.Name}")


def _assign(obj, name: str, value) -> None:
    """Set a property that the setup sheet of the job may drive with an expression."""
    obj.setExpression(name, None)
    if obj.getTypeIdOfProperty(name) in ("App::PropertyPercent", "App::PropertyIntegerConstraint"):
        value = round(value)
    setattr(obj, name, value)


def _joined_box(shapes):
    box = FreeCAD.BoundBox()
    for shape in shapes:
        box.add(shape.BoundBox)
    return box


def _origin_point(origin: str, part, stock):
    box = stock if origin.startswith("stock") else part
    z = box.ZMin if "bottom" in origin else box.ZMax
    if origin.endswith("center"):
        return FreeCAD.Vector(box.Center.x, box.Center.y, z)
    return FreeCAD.Vector(box.XMin, box.YMin, z)


def _margins(arguments: dict, part) -> dict:
    """Return the material around the part as {property of the stock: mm}."""
    sides = float(arguments.get("margin_sides", 1.0))
    top = float(arguments.get("margin_top", 1.0))
    bottom = float(arguments.get("margin_bottom", 1.0))
    x = y = sides
    if "stock_size" in arguments:
        if "margin_sides" in arguments or "margin_bottom" in arguments:
            raise GuardError(
                "INVALID_ARGUMENT",
                "stock_size goes with margin_top only; the part is in the middle of it",
            )
        size = arguments["stock_size"]
        x, y = (size[0] - part.XLength) / 2, (size[1] - part.YLength) / 2
        bottom = size[2] - part.ZLength - top
        if min(x, y, bottom) < -1e-6:
            wanted = [part.XLength, part.YLength, part.ZLength + top]
            raise GuardError(
                "STOCK_TOO_SMALL",
                "the stock must be at least " + " x ".join(f"{side:g}" for side in wanted) + " mm",
            )
    values = {"Xneg": x, "Xpos": x, "Yneg": y, "Ypos": y, "Zneg": bottom, "Zpos": top}
    return {f"Ext{side}": max(value, 0.0) for side, value in values.items()}


def _cam_create_job(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    models = [get_object(document, name) for name in arguments["objects"]]
    for obj in models:
        shape = getattr(obj, "Shape", None)
        if not obj.isDerivedFrom("Part::Feature") or shape.isNull() or not shape.Solids:
            raise GuardError("NOT_A_SOLID", f"{obj.Name} is no Body or Part object with a solid")
        if "Invalid" in obj.State or not shape.isValid():
            raise GuardError("OBJECT_INVALID", f"{obj.Name} has errors")
        container = obj.getParentGeoFeatureGroup()
        if container is not None and not container.getGlobalPlacement().isIdentity(1e-9):
            raise GuardError(
                "INSIDE_CONTAINER", f"{obj.Name} is inside {container.Name}, which was moved"
            )
    axis, angle = _UP[arguments.get("up", "+Z")]
    origin = arguments.get("origin", _ORIGINS[0])
    jobs = _module("Path.Main.Job")

    def change():
        invalid_before = guards.invalid_objects(document)
        with _working(document):
            job = jobs.Create("Job", models)
            if FreeCAD.GuiUp:
                view = _module("Path.Main.Gui.Job").ViewProvider(job.ViewObject)
                job.ViewObject.Proxy = view
                job.ViewObject.addExtension("Gui::ViewProviderGroupExtensionPython")
                view.deleteOnReject = False
            document.recompute()
            # The tool that every new job gets has no speeds.
            for controller in job.Tools.Group:
                tool = controller.Tool
                job.Tools.removeObject(controller)
                controller.Tool = None
                document.removeObject(controller.Name)
                tool.Proxy.onDelete(tool)
        if "label" in arguments:
            job.Label = arguments["label"]
        clones = job.Model.Group
        if angle:
            center = _joined_box(clone.Shape for clone in clones).Center
            turn = FreeCAD.Placement(
                FreeCAD.Vector(), FreeCAD.Rotation(FreeCAD.Vector(*axis), angle), center
            )
            for clone in clones:
                clone.Placement = turn * clone.Placement
            document.recompute()
        part = _joined_box(clone.Shape for clone in clones)
        for name, value in _margins(arguments, part).items():
            setattr(job.Stock, name, value)
        if "rapid_feed" in arguments:
            for name in ("HorizRapid", "VertRapid"):
                setattr(job.SetupSheet, name, f"{arguments['rapid_feed']} mm/min")
        document.recompute()
        point = _origin_point(origin, part, job.Stock.Shape.BoundBox)
        job.Zero.Placement = FreeCAD.Placement(point, FreeCAD.Rotation())
        _recompute(document, invalid_before, {job.Name, job.Stock.Name})
        return job

    job, summary = _mutate(arguments, document, "cam_create_job", change)
    return {
        "document": document.Name,
        "job": job.Name,
        "label": job.Label,
        "origin": origin,
        **_job_boxes(job),
        "units": _UNITS,
        **summary,
    }


def _job_boxes(job) -> dict:
    sheet = job.SetupSheet
    return {
        "zero_point": list(job.Zero.Placement.Base),
        "part_box": _box(_joined_box(clone.Shape for clone in job.Model.Group)),
        "stock_box": _box(job.Stock.Shape.BoundBox),
        "safe_height_above_stock": sheet.SafeHeightOffset.Value,
        "clearance_height_above_stock": sheet.ClearanceHeightOffset.Value,
    }


def _box(box) -> dict:
    return {
        "min": [round(value, 6) for value in (box.XMin, box.YMin, box.ZMin)],
        "max": [round(value, 6) for value in (box.XMax, box.YMax, box.ZMax)],
    }


# ---------------------------------------------------------------------------
# Tools


def _tool_values(arguments: dict) -> tuple[dict, list]:
    """Return the parameters of the tool bit, and the names of those that were assumed."""
    kind = arguments["type"]
    for name in _TOOL_SIZES:
        if name in arguments and name not in _TOOL_TYPES[kind]:
            raise GuardError("INVALID_ARGUMENT", f"a {kind} does not take {name}")
    diameter = float(arguments["diameter"])
    given = {name: arguments[name] for name in _TOOL_TYPES[kind] if name in arguments}
    assumed = {"flutes": 2, "shank_diameter": diameter}
    if kind == "drill":
        assumed["tip_angle"] = 118.0
    elif kind == "chamfer":
        assumed.update(tip_angle=90.0, tip_diameter=min(0.2, diameter / 10))
    else:
        assumed["cutting_length"] = 3 * diameter
    if kind == "bullnose":
        assumed["corner_radius"] = diameter / 8
    sizes = {name: value for name, value in assumed.items() if name in _TOOL_TYPES[kind]} | given
    values = {"Diameter": f"{diameter} mm"}
    if kind == "chamfer":
        if sizes["tip_diameter"] >= diameter:
            raise GuardError("INVALID_ARGUMENT", "tip_diameter must be smaller than diameter")
        # The diameter of this tool bit follows from its angle and the height of the edge.
        half = math.radians(sizes["tip_angle"] / 2)
        sizes["cutting_length"] = (diameter - sizes["tip_diameter"]) / 2 / math.tan(half)
        values = {"CuttingEdgeAngle": f"{sizes.pop('tip_angle')} deg"}
    if "corner_radius" in sizes and not 0 < sizes["corner_radius"] < diameter / 2:
        raise GuardError("INVALID_ARGUMENT", "corner_radius must be smaller than the radius")
    cutting = sizes.get("cutting_length", 3 * diameter)
    sizes.setdefault("length", max(50.0, cutting + 20.0))
    if sizes["length"] <= cutting:
        raise GuardError("INVALID_ARGUMENT", "length must be larger than cutting_length")
    for name, value in sizes.items():
        unit = {"flutes": None, "tip_angle": "deg"}.get(name, "mm")
        values[_TOOL_SIZES[name]] = f"{value} {unit}" if unit else int(value)
    missing = (set(assumed) | {"length"}) & set(_TOOL_TYPES[kind]) - set(given)
    return values, sorted(missing)


def _cam_add_tool(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    job = _job(document, arguments.get("job"))
    kind = arguments["type"]
    values, assumed = _tool_values(arguments)
    taken = {controller.ToolNumber for controller in job.Tools.Group}
    number = arguments.get("number", max(taken, default=0) + 1)
    if number in taken:
        raise GuardError("NUMBER_TAKEN", f"{job.Name} already has a tool {number}")
    label = arguments.get("label", f"T{number} {kind} {arguments['diameter']:g} mm")
    bits = _module("Path.Tool.toolbit")
    controllers = _module("Path.Tool.Controller")

    def change():
        invalid_before = guards.invalid_objects(document)
        with _working(document):
            bit = bits.ToolBit.from_dict(
                {"shape": f"{kind}.fcstd", "name": label, "parameter": values}
            )
            tool = bit.attach_to_doc(doc=document)
            controller = controllers.Create(f"TC {label}", tool, number)
            if tool.ViewObject:
                tool.ViewObject.Visibility = False
            job.Proxy.addToolController(controller)
        controller.SpindleSpeed = float(arguments["spindle_speed"])
        controller.HorizFeed = f"{arguments['feed']} mm/min"
        controller.VertFeed = f"{arguments['plunge_feed']} mm/min"
        _assign(controller, "RampFeed", f"{arguments['plunge_feed']} mm/min")
        document.recompute()
        failed = [obj for obj in document.Objects if "Invalid" in obj.State]
        if any(obj.Name not in invalid_before for obj in failed):
            raise GuardError("TOOL_NOT_MADE", "these sizes make no such tool")
        _recompute(document, invalid_before, {controller.Name, tool.Name})
        if abs(tool.Diameter.Value - arguments["diameter"]) > 1e-3 or tool.Shape.isNull():
            raise GuardError("TOOL_NOT_MADE", "these sizes make no such tool")
        return controller

    controller, summary = _mutate(arguments, document, "cam_add_tool", change)
    return {
        "document": document.Name,
        "job": job.Name,
        "tool": controller.Name,
        **_tool_info(controller),
        "assumed": assumed,
        "units": {**_UNITS, "surface_speed": "m/min", "chip_load": "mm per tooth"},
        **summary,
    }


def _tool_info(controller) -> dict:
    tool = controller.Tool
    feed = controller.HorizFeed.getValueAs("mm/min").Value
    speed = controller.SpindleSpeed
    diameter = tool.Diameter.Value
    flutes = getattr(tool, "Flutes", 0)
    info = {
        "number": controller.ToolNumber,
        "label": controller.Label,
        "type": tool.ShapeType,
        "diameter": diameter,
        "spindle_speed": speed,
        "feed": round(feed, 3),
        "plunge_feed": round(controller.VertFeed.getValueAs("mm/min").Value, 3),
        "surface_speed": round(math.pi * diameter * speed / 1000, 1),
    }
    if speed and flutes:
        per_turn = info["plunge_feed"] if tool.ShapeType == "Drill" else feed
        info["chip_load"] = round(per_turn / speed / flutes, 4)
    for name in ("CuttingEdgeHeight", "Flutes", "CornerRadius", "TipAngle", "CuttingEdgeAngle"):
        if hasattr(tool, name) and not (name == "CuttingEdgeHeight" and tool.ShapeType == "Drill"):
            value = getattr(tool, name)
            info[name] = value if isinstance(value, int) else round(value.Value, 4)
    return info


# ---------------------------------------------------------------------------
# Operations


def _clone_of(job, name: str | None):
    """Return (original, its copy in the job)."""
    pairs = {clone.Objects[0].Name: (clone.Objects[0], clone) for clone in job.Model.Group}
    if name is None and len(pairs) == 1:
        return next(iter(pairs.values()))
    if name not in pairs:
        raise GuardError("NOT_IN_JOB", f"object must be one of: {', '.join(pairs)}")
    return pairs[name]


def _references(document, job, arguments: dict):
    """Return (copy in the job, names) for the wanted faces and edges."""
    names = arguments.get("subelements")
    if not names:
        return None
    original, clone = _clone_of(job, arguments.get("object"))
    for name in names:
        if not re.fullmatch(r"(Face|Edge)[1-9]\d*", name):
            raise GuardError("INVALID_ARGUMENT", f"{name} is no FaceN or EdgeN")
        _, wanted = validate_subelement_reference(
            document, original.Name, name, arguments.get("state_token")
        )
        copied = clone.Shape.getElement(name)
        size = "Area" if name.startswith("Face") else "Length"
        if not math.isclose(getattr(wanted, size), getattr(copied, size), rel_tol=1e-6):
            raise GuardError(
                "COPY_OUTDATED", f"{clone.Name} in the job is not up to date with {original.Name}"
            )
    return clone, names


def _holes(clone, names, tool) -> bool:
    """Check that all holes are alike; return whether they go through the part."""
    bottoms = []
    for name in names:
        element = clone.Shape.getElement(name)
        if name.startswith("Edge"):
            curve = element.Curve
            radius, axis = getattr(curve, "Radius", None), getattr(curve, "Axis", None)
        else:
            surface = element.Surface
            radius, axis = getattr(surface, "Radius", None), getattr(surface, "Axis", None)
        if radius is None or axis is None or abs(abs(axis.z) - 1) > 1e-6:
            raise GuardError("NOT_A_HOLE", f"{name} is no round hole along Z")
        if tool.Diameter.Value > 2 * radius + 0.01:
            raise GuardError(
                "TOOL_TOO_LARGE",
                f"{name} has a diameter of {2 * radius:g} mm, the tool {tool.Diameter.Value:g} mm",
            )
        bottoms.append(element.BoundBox.ZMin)
    faces = [name for name in names if name.startswith("Face")]
    if faces and max(bottoms) - min(bottoms) > 0.01:
        raise GuardError(
            "DIFFERENT_DEPTHS",
            "all holes of an operation are made to one depth; use one operation for each",
        )
    return bool(faces) and abs(min(bottoms) - clone.Shape.BoundBox.ZMin) < 0.01


def _check_flat(clone, names) -> None:
    """Refuse faces that a pocket would cut straight through."""
    for name in names:
        if name.startswith("Face"):
            face = clone.Shape.getElement(name)
            axis = getattr(face.Surface, "Axis", None)
            upright = axis is not None and abs(abs(axis.z) - 1) < 1e-6
            if type(face.Surface).__name__ == "Plane":
                upright = upright or abs(axis.z) < 1e-6
            elif type(face.Surface).__name__ != "Cylinder":
                upright = False
            if not upright:
                raise GuardError(
                    "NOT_FLAT", f"{name} is not flat; use roughing and then surface for such faces"
                )


def _check_arguments(arguments: dict, kind: str) -> None:
    _, _, needed, settings = _OPERATIONS[kind]
    allowed = {*settings, *needed}
    if kind in ("facing", "pocket", "profile", "helix", "roughing", "surface"):
        allowed.add("cut_mode")
    if kind in ("profile", "engrave", "roughing", "surface"):
        allowed.add("subelements")
    if kind == "profile":
        allowed.add("tabs")
    if kind == "engrave":
        allowed.add("shapes")
    for name in needed:
        if name not in arguments:
            raise GuardError("INVALID_ARGUMENT", f"{kind} needs {name}")
    for name in (*_SETTINGS, "subelements", "cut_mode", "tabs", "shapes"):
        if name in arguments and name not in allowed:
            raise GuardError("INVALID_ARGUMENT", f"{kind} does not take {name}")
    if kind == "engrave" and ("shapes" in arguments) == ("subelements" in arguments):
        raise GuardError("INVALID_ARGUMENT", "engrave takes either shapes or subelements")


def _set_cut_mode(op, kind: str, mode: str) -> None:
    if kind == "profile":
        # Clockwise around the outside has the part on the right of the tool: climb.
        clockwise = (op.Side == "Outside") == (mode == "climb")
        op.Direction = "CW" if clockwise else "CCW"
    elif hasattr(op, "CutMode"):
        op.CutMode = mode.capitalize()


def _add_tabs(document, job, op, tabs: dict):
    dressup = _module("Path.Dressup.Tags").Create(op, f"{op.Name}Tabs")
    if FreeCAD.GuiUp:
        views = _module("Path.Dressup.Gui.Tags")
        dressup.ViewObject.Proxy = views.PathDressupTagViewProvider(dressup.ViewObject)
        op.ViewObject.Visibility = False
    dressup.Width, dressup.Height = tabs["width"], tabs["height"]
    dressup.Proxy.minCount = dressup.Proxy.maxCount = tabs["count"]
    document.recompute()
    dressup.Proxy.generateTags(dressup)
    # Else the program would cut the same path a second time, without the tabs.
    job.Operations.Group = [entry for entry in job.Operations.Group if entry != op]
    return dressup


def _cam_add_operation(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    job = _job(document, arguments.get("job"))
    kind = arguments["type"]
    module, cutters, _, settings = _OPERATIONS[kind]
    _check_arguments(arguments, kind)
    controller = get_object(document, arguments["tool"])
    if controller not in job.Tools.Group:
        known = ", ".join(entry.Name for entry in job.Tools.Group) or "none yet, see cam_add_tool"
        raise GuardError("NOT_IN_JOB", f"tool must be one of: {known}")
    tool = controller.Tool
    if tool.ShapeType not in cutters:
        raise GuardError(
            "WRONG_TOOL", f"{kind} needs one of {', '.join(cutters)}, not a {tool.ShapeType}"
        )
    base = _references(document, job, arguments)
    through = kind == "drilling" and _holes(*base, tool)
    if kind == "helix":
        _holes(*base, tool)
    if kind in ("pocket", "adaptive"):
        _check_flat(*base)
    shapes = [get_object(document, name) for name in arguments.get("shapes", [])]
    before = _find_operation(job, arguments["before"]) if "before" in arguments else None
    if before is not None and before not in job.Operations.Group:
        raise GuardError("INVALID_ARGUMENT", f"{before.Name} is inside a group")
    maker = _module(f"Path.Op.{module}")

    def change():
        invalid_before = guards.invalid_objects(document)
        with _working(document):
            op = maker.Create(kind.capitalize(), parentJob=job)
            op.ToolController = controller
            if FreeCAD.GuiUp:
                resources = _module(f"Path.Op.Gui.{module}").Command.res
                views = _module("Path.Op.Gui.Base")
                op.ViewObject.Proxy = views.ViewProvider(op.ViewObject, resources)
            if "label" in arguments:
                op.Label = arguments["label"]
            if base is not None:
                op.Base = [base]
            if shapes:
                op.BaseShapes = shapes
            for name, prop in settings.items():
                if name in arguments:
                    value = arguments[name]
                    _assign(op, prop, value.capitalize() if name == "side" else value)
            if "peck_depth" in arguments:
                op.PeckEnabled = True
            if through and "final_z" not in arguments and tool.ShapeType == "Drill":
                op.ExtraOffset = "Tool Tip"  # else the tip alone leaves the hole
            if kind == "roughing":
                op.Strategy, op.CutPatternZLevel = "ZLevelHybrid", "Offset"
            _set_cut_mode(op, kind, arguments.get("cut_mode", "climb"))
            if "coolant" in arguments:
                op.CoolantMode = arguments["coolant"].capitalize()
            document.recompute()
            made = op
            if kind == "surface":
                # Between two samples the path is straight, also across the edge of a wall.
                op.SampleInterval = min(op.SampleInterval.Value, _TOLERANCE)
                # Else a ball stops where its side touches the end of the face.
                op.BoundaryAdjustment = float(controller.Tool.Diameter) / 2
                document.recompute()
            if "tabs" in arguments and op.isValid() and op.Path.Length:
                made = _add_tabs(document, job, op, arguments["tabs"])
            if before is not None:
                group = [entry for entry in job.Operations.Group if entry != made]
                group.insert(group.index(before), made)
                job.Operations.Group = group
            _recompute(document, invalid_before, {op.Name, made.Name})
        if not any(_cuts(command) for command in made.Path.Commands):
            raise GuardError(
                "EMPTY_PATH",
                "the operation cuts nothing: the tool may be too large, or the depths leave "
                "nothing to do",
            )
        if made is not op and len(made.Positions) - len(made.Disabled) < arguments["tabs"]["count"]:
            raise GuardError("TABS_NOT_PLACED", "there is not enough room for these tabs")
        return op, made

    (op, made), summary = _mutate(arguments, document, "cam_add_operation", change)
    result = {
        "document": document.Name,
        "job": job.Name,
        "operation": made.Name,
        **_operation_info(made),
    }
    if made is not op:
        result["tabs"] = {
            "count": len(made.Positions) - len(made.Disabled),
            "positions": [list(point) for point in made.Positions],
            "height_above_final_z": made.Height.Value,
        }
    return {**result, "units": _UNITS, **summary}


def _cuts(command) -> bool:
    name = command.Name
    return bool(re.fullmatch(r"G0?[123]", name)) or name in cam_simulation._DRILL_CYCLES


def _operation_info(op) -> dict:
    """Describe an operation or a dressup such as tabs."""
    source = _module("Path.Dressup.Utils").baseOp(op)
    controller = _controller(op)
    info = {
        "type": type(source.Proxy).__name__.removeprefix("Object"),
        "label": op.Label,
        "tool": controller.Name if controller else None,
        "active": bool(getattr(source, "Active", True)),
        "commands": len(op.Path.Commands),
        "cycle_time": getattr(source, "CycleTime", None),
    }
    for name, prop in (
        ("start_z", "StartDepth"),
        ("final_z", "FinalDepth"),
        ("step_down", "StepDown"),
        ("safe_z", "SafeHeight"),
        ("clearance_z", "ClearanceHeight"),
    ):
        if hasattr(source, prop):
            info[name] = round(getattr(source, prop).Value, 6)
    if not op.isValid():
        info["error"] = op.getStatusString()
    return info


def _cam_get_info(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    job = _job(document, arguments.get("job"))
    operations = _module("Path.Main.Job").getOperations(job)
    return {
        "document": document.Name,
        "job": job.Name,
        "label": job.Label,
        "objects": [clone.Objects[0].Name for clone in job.Model.Group],
        **_job_boxes(job),
        "tools": [{"tool": entry.Name, **_tool_info(entry)} for entry in job.Tools.Group],
        "operations": [{"operation": op.Name, **_operation_info(op)} for op in operations],
        "cycle_time": job.CycleTime,
        "cycle_time_includes_rapids": bool(job.SetupSheet.HorizRapid.Value),
        "problems": _problems(job),
        "controllers": list(_CONTROLLERS),
        "units": _UNITS,
    }


def _problems(job) -> list[str]:
    """Return what makes a program of the job wrong before anything is simulated."""
    problems = []
    operations = _operations(job)
    if not operations:
        problems.append("the job has no active operation")
    numbers = {}
    for op in operations:
        controller = _controller(op)
        if not op.isValid():
            problems.append(f"{op.Name}: {op.getStatusString()}")
        if not any(_cuts(command) for command in op.Path.Commands):
            problems.append(f"{op.Name} cuts nothing")
        if not op.Placement.Rotation.isIdentity(1e-9):
            problems.append(f"{op.Name} uses a turned work plane")
        if controller is None:
            problems.append(f"{op.Name} has no tool")
            continue
        if numbers.setdefault(controller.ToolNumber, controller) != controller:
            problems.append(f"tool number {controller.ToolNumber} is used twice")
    for controller in numbers.values():
        for name in ("SpindleSpeed", "HorizFeed", "VertFeed"):
            if not float(getattr(controller, name)) > 0:
                problems.append(f"{controller.Name} has no {name}")
    if not job.Zero.Placement.Rotation.isIdentity(1e-9):
        problems.append("the zero point is turned")
    return problems


# ---------------------------------------------------------------------------
# Simulation


def _cutter(tool) -> cam_simulation.Cutter:
    kind = tool.ShapeType
    radius = tool.Diameter.Value / 2
    sizes = {}
    if hasattr(tool, "CuttingEdgeHeight") and kind != "Drill":
        sizes["cutting_height"] = tool.CuttingEdgeHeight.Value or None
    if hasattr(tool, "ShankDiameter"):
        sizes["shank_radius"] = tool.ShankDiameter.Value / 2
    if kind == "Endmill":
        return cam_simulation.Cutter("flat", radius, **sizes)
    if kind == "Ballend":
        return cam_simulation.Cutter("ball", radius, **sizes)
    if kind == "Bullnose":
        return cam_simulation.Cutter("bull", radius, corner=tool.CornerRadius.Value, **sizes)
    if kind == "FaceMill" and 0 < tool.TaperAngle.Value < 89:
        # The diameter is the one at the bottom; it gets wider upwards.
        wider = math.tan(math.radians(tool.TaperAngle.Value))
        top = radius + tool.CuttingEdgeHeight.Value * wider
        return cam_simulation.Cutter("cone", top, tip=radius, slope=1 / wider, **sizes)
    if kind in ("Drill", "Chamfer", "VBit"):
        angle = tool.TipAngle.Value if kind == "Drill" else tool.CuttingEdgeAngle.Value
        tip = 0.0 if kind == "Drill" else tool.TipDiameter.Value / 2
        slope = 1 / math.tan(math.radians(angle / 2))
        return cam_simulation.Cutter("cone", radius, tip=tip, slope=slope, **sizes)
    raise GuardError("UNSUPPORTED_TOOL", f"a {kind} cannot be simulated")


def _commands(op) -> list[tuple]:
    """Return the path in the document as ``cam_simulation.moves`` takes it."""
    commands = []
    place = op.Placement.Base  # paths are measured from here
    offsets = {"X": place.x, "Y": place.y, "Z": place.z, "R": place.z}
    to_r = False
    for command in op.Path.Commands:
        if command.Name in ("G98", "G99"):
            to_r = command.Name == "G99"
        mode = command.Annotations.get("RetractMode")
        back = mode == "G99" if mode else to_r
        parameters = {
            name: value + offsets.get(name, 0.0) for name, value in command.Parameters.items()
        }
        commands.append((command.Name, parameters, back))
    return commands


def _simulate(job, operations: list, arguments: dict) -> tuple[object, dict]:
    """Return the simulation after all ``operations``, and what it found."""
    stock_shape = job.Stock.Shape.copy()
    part_shapes = [clone.Shape.copy() for clone in job.Model.Group]
    stock, part = stock_shape.BoundBox, _joined_box(part_shapes)
    cutters = {}
    for op in operations:
        controller = _controller(op)
        cutters[controller.Name] = _cutter(controller.Tool)
    if not cutters:
        raise GuardError("NO_OPERATIONS", f"{job.Name} has no active operation")
    smallest = 2 * min(cutter.radius for cutter in cutters.values())
    cell = max(math.sqrt(stock.XLength * stock.YLength / _CELLS), _SMALLEST_CELL)
    cell = float(arguments.get("resolution", max(cell, smallest / 60)))
    if stock.XLength * stock.YLength / cell**2 > 16 * _CELLS:
        raise GuardError("INVALID_ARGUMENT", "resolution is too fine for this stock")
    if cell > smallest / 4:
        raise GuardError(
            "RESOLUTION_TOO_COARSE",
            f"a cell of {cell:.3g} mm says nothing about a tool of {smallest:g} mm",
        )
    tolerance = float(arguments.get("tolerance", _TOLERANCE))
    grid = cam_simulation.Grid(stock.XMin, stock.YMin, stock.XMax, stock.YMax, cell)
    part_heights = grid.heights([], [])
    for shape in part_shapes:
        part_heights = cam_simulation.np.maximum(part_heights, _heights(grid, shape, tolerance))
    simulation = cam_simulation.Simulation(
        grid,
        _heights(grid, stock_shape, tolerance),
        part_heights,
        (stock.ZMin, part.ZMin),
        tolerance,
        _SIMULATION_SECONDS,
    )
    rows = []
    findings = []
    for op in operations:
        controller = _controller(op)
        try:
            result = simulation.run(
                _commands(op), cutters[controller.Name], _wanted_depth(op, part.ZMax)
            )
        except cam_simulation.SimulationError as error:
            raise GuardError(error.code, f"{op.Name}: {error}") from error
        for finding in result.pop("findings"):
            findings.append({"operation": op.Name, **finding})
        lowest = result["lowest_z"]
        row = {"operation": op.Name, "tool": controller.Name}
        row.update((name, round(v, 3) if v is not None else None) for name, v in result.items())
        if lowest is not None:
            row["below_stock"] = round(max(0.0, stock.ZMin - lowest), 3)
            row["lowest_z"] = round(lowest - job.Zero.Placement.Base.z, 3)
        if not result["removed_volume"]:
            row["note"] = "cuts only air"
        rows.append(row)
    return simulation, {
        "safe": not findings,
        "findings": findings,
        "operations": rows,
        "remaining": simulation.remaining(),
        "resolution": round(cell, 4),
        "tolerance": tolerance,
    }


def _wanted_depth(op, top: float) -> float:
    """Return how deep an operation goes into the finished part on purpose."""
    source = _module("Path.Dressup.Utils").baseOp(op)
    kind = type(source.Proxy).__name__
    if kind in ("ObjectEngrave", "ObjectVcarve"):
        return max(0.0, top - op.Placement.Base.z - source.FinalDepth.Value)
    if kind == "ObjectDeburr":
        angle = getattr(_controller(op).Tool, "CuttingEdgeAngle", None)
        slope = 1 / math.tan(math.radians(angle.Value / 2)) if angle else 1.0
        return source.Width.Value * slope + source.ExtraDepth.Value
    return 0.0


def _heights(grid, shape, tolerance: float):
    points, facets = shape.tessellate(max(0.005, tolerance / 4))
    return grid.heights([tuple(point) for point in points], facets)


def _require_ready(job) -> None:
    problems = _problems(job)
    if problems:
        raise GuardError("JOB_NOT_READY", "; ".join(problems), {"problems": problems})


def _cam_simulate(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    job = _job(document, arguments.get("job"))
    operations = _operations(job)
    if "until" in arguments:
        last = _find_operation(job, arguments["until"])
        if last not in operations:
            raise GuardError("INVALID_ARGUMENT", f"{last.Name} is not active")
        operations = operations[: operations.index(last) + 1]
    _require_ready(job)
    show = arguments.get("show_result", False)
    if not show:
        live.announce(document, "cam_simulate")
    simulation, report = _simulate(job, operations, arguments)
    result = {"document": document.Name, "job": job.Name, **report}
    if show:
        import Mesh

        points, facets = simulation.surface(_MESH_SIDE)
        corners = points[facets].reshape(-1, 3).tolist()
        mesh = Mesh.Mesh([FreeCAD.Vector(*corner) for corner in corners])

        def change():
            invalid_before = guards.invalid_objects(document)
            shown = document.getObject(_RESULT)
            if shown is None or not shown.isDerivedFrom("Mesh::Feature"):
                shown = document.addObject("Mesh::Feature", _RESULT)
                shown.Label = f"{job.Label} after cutting"
            shown.Mesh = mesh
            if shown.ViewObject:
                shown.ViewObject.ShapeColor = (0.72, 0.75, 0.80)
                shown.ViewObject.Visibility = True
            _recompute(document, invalid_before)
            return shown

        shown, summary = _mutate(arguments, document, "cam_simulate", change)
        result.update(object=shown.Name, **summary)
    return {
        **result,
        "note": "Seen from above on a grid. Clamps, vise and tool holder are not checked. "
        "Positions are in the document, lowest_z is measured from the zero point.",
        "units": _UNITS,
    }


# ---------------------------------------------------------------------------
# G-code


def _runs(operations: list) -> list[list]:
    """Split the operations wherever another tool is needed."""
    runs = []
    for op in operations:
        if runs and _controller(runs[-1][-1]) == _controller(op):
            runs[-1].append(op)
        else:
            runs.append([op])
    return runs


def _processor(job, name: str, operations: list):
    """Return the post processor of a plain machine that exists only here."""
    machines = _module("Machine.models.machine")
    processors = _module("Path.Post.Processor")
    settings = _CONTROLLERS[name]
    machine = machines.Machine.create_3axis_config()
    machine.name = name
    machine.postprocessor_file_name = name
    fastest = max(_controller(op).SpindleSpeed for op in operations)
    machine.toolheads = [
        machines.Toolhead(
            name="Spindle",
            toolhead_type=machines.ToolheadType.ROTARY,
            min_rpm=0,
            max_rpm=fastest,
        )
    ]
    machine.output.remote_post = False
    machine.output.header.include_project_file = False
    if settings.get("simple"):
        machine.output.output_tool_length_offset = False
        machine.processing.translate_drill_cycles = True
    machine.postprocessor_properties.update(settings.get("properties", {}))
    processor = processors.PostProcessorFactory.get_post_processor(job, name)
    if processor is None:
        raise GuardError("CONTROLLER_MISSING", f"FreeCAD has no post processor {name}")
    processor._machine = machine
    processor._operations = operations
    return processor


def _program(job, name: str, operations: list) -> str:
    sections = _processor(job, name, operations).export2()
    text = "\n".join(part.strip("\r\n") for _, part in sections or [] if part)
    if not text:
        raise GuardError("POST_FAILED", f"the post processor {name} wrote nothing")
    return text + "\n"


def _path_box(job, operations: list) -> list[tuple[float, float]]:
    """Return the ends of X, Y and Z in the commands, measured from the zero point."""
    values = {axis: [] for axis in "XYZ"}
    for op in operations:
        for name, parameters, _ in _commands(op):
            if re.fullmatch(r"G0?[0-3]", name) or name in cam_simulation._DRILL_CYCLES:
                for axis in "XYZ":
                    if axis in parameters:
                        values[axis].append(parameters[axis])
    zero = job.Zero.Placement.Base
    return [(min(values[a]) - o, max(values[a]) - o) for a, o in zip("XYZ", zero)]


def _read_program(text: str) -> tuple[list, list[str]]:
    """Read a program again; return its ends of X, Y, Z and what is missing or wrong."""
    values = {axis: [] for axis in "XYZ"}
    seen = set()
    missing = []
    ended = False
    for line in text.splitlines():
        line = re.sub(r"\([^)]*\)|;.*", "", line).upper()
        words = re.findall(r"([A-Z])\s*([-+]?(?:\d+\.?\d*|\.\d+))", line)
        codes = {f"{letter}{float(value):g}" for letter, value in words if letter in "GM"}
        if codes & {"G20", "G91.1"}:
            missing.append("the program is not in mm")
        if codes & {"G53", "G28", "G30", "G91"}:
            continue  # goes to a place of the machine, not of the part
        coordinates = [(letter, float(value)) for letter, value in words if letter in "XYZ"]
        if coordinates:
            for code, meaning in (("G90", "absolute coordinates (G90)"), ("G21", "mm (G21)")):
                if code not in seen:
                    missing.append(f"{meaning} before the first move")
                    seen.add(code)
            ended = False
        cutting = codes & {"G1", "G2", "G3"}
        if cutting and "spindle" not in seen:
            missing.append("the spindle is not on before the first cut")
            seen.add("spindle")
        if any(letter == "F" and float(value) == 0 for letter, value in words):
            missing.append("a feed of 0")
        for letter, value in coordinates:
            values[letter].append(value)
        if codes & {"M3", "M4"}:
            seen.add("spindle")
        if "M5" in codes:
            ended = True
        if codes & {"M2", "M30"}:
            seen.add("end")
        seen |= codes & {"G90", "G21"}
    if not ended:
        missing.append("the spindle is not stopped at the end")
    if "end" not in seen:
        missing.append("the program has no end (M2 or M30)")
    if not all(values.values()):
        return [], [*missing, "there are no moves"]
    return [(min(v), max(v)) for v in values.values()], list(dict.fromkeys(missing))


def _checked_program(job, name: str, operations: list) -> tuple[str, dict]:
    text = _program(job, name, operations)
    ends, missing = _read_program(text)
    for axis, found, wanted in zip("XYZ", ends, _path_box(job, operations)):
        if max(abs(a - b) for a, b in zip(found, wanted)) > 0.002:
            missing.append(f"{axis} goes from {found} but the path from {wanted}")
    if missing:
        raise GuardError("PROGRAM_INCOMPLETE", "; ".join(missing), {"missing": missing})
    return text, {axis: [round(end, 3) for end in pair] for axis, pair in zip("xyz", ends)}


def _cam_export_gcode(arguments: dict) -> dict:
    target = guards.resolve_workspace_path(arguments["path"])
    if target.suffix.lower() not in _EXTENSIONS:
        raise GuardError("UNSUPPORTED_FORMAT", f"the file must end in {', '.join(_EXTENSIONS)}")
    document = get_document(arguments.get("document"))
    job = _job(document, arguments.get("job"))
    name = arguments["controller"]
    overwrite = arguments.get("overwrite", False)
    _require_ready(job)
    operations = _operations(job)
    if job.OrderOutputBy == "Tool" or len(job.Fixtures) != 1:
        raise GuardError(
            "UNSUPPORTED_ORDER", "the job sorts its output by tool or has several fixtures"
        )
    runs = _runs(operations)
    split = arguments.get("file_per_tool", False) or bool(_CONTROLLERS[name].get("simple"))
    if not split:
        runs = [operations]
    targets = [target]
    if len(runs) > 1:
        targets = [
            target.with_name(
                f"{target.stem}_{number}_T{_controller(run[0]).ToolNumber}{target.suffix}"
            )
            for number, run in enumerate(runs, 1)
        ]
    if not overwrite:
        for entry in targets:
            if entry.exists():
                raise GuardError(
                    "FILE_EXISTS", f"{entry} exists; pass overwrite=true to replace it"
                )

    live.announce(document, "cam_export_gcode")
    _, report = _simulate(job, operations, arguments)
    if report["findings"] and not arguments.get("accept_findings", False):
        raise GuardError(
            "SIMULATION_FOUND_ERRORS",
            "the simulation found " + ", ".join(sorted({f["type"] for f in report["findings"]})),
            {"findings": report["findings"]},
        )
    with _working(document):
        programs = [_checked_program(job, name, run) for run in runs]
    files = []
    for entry, run, (text, ends) in zip(targets, runs, programs):

        def write(temporary: str, text=text) -> None:
            with open(temporary, "w", encoding="ascii", errors="replace", newline="\n") as stream:
                stream.write(text)

        _publish(entry, write, overwrite)
        tools = list(dict.fromkeys(_controller(op).ToolNumber for op in run))
        files.append(
            {
                "path": str(entry),
                "tools": tools,
                "operations": [op.Name for op in run],
                "lines": text.count("\n"),
                "program_range": ends,
                "start": text.splitlines()[:16],
            }
        )
    result = {
        "document": document.Name,
        "job": job.Name,
        "controller": name,
        "files": files,
        "zero_point": list(job.Zero.Placement.Base),
        "findings": report["findings"],
        "remaining": report["remaining"],
        "note": "Compare the zero point, tool numbers and tool lengths with the machine and run "
        "the program in the air first.",
        "units": _UNITS,
    }
    if len(files) > 1:
        result["between_files"] = "Change the tool and set its Z zero again before each file."
    return result


# ---------------------------------------------------------------------------
# Registration

_JOB = _string("Internal name of the job. May be left out if there is only one.")
_POSITIVE = {"type": "number", "exclusiveMinimum": 0}
_MARGIN = {"type": "number", "minimum": 0, "default": 1}
_CHECK = {
    "resolution": {
        "type": "number",
        "minimum": 0.02,
        "description": "Cell size in mm. Chosen by the size of the stock if left out.",
    },
    "tolerance": {
        "type": "number",
        "minimum": 0.02,
        "maximum": 2,
        "default": _TOLERANCE,
        "description": "Depth in mm from which a cut into the part counts.",
    },
}

# (name, handler, changes the document, description, input schema)
_TOOLS = (
    (
        "cam_create_job",
        _cam_create_job,
        True,
        "Start a job for a three axis mill: the part, the stock around it and the zero point of "
        "the program. The tool comes from above; to mill another side make another job with up.",
        _schema(
            {
                "document": _DOCUMENT,
                "objects": _names("Bodies or Part solids to machine."),
                "up": _choice(_UP, "Side of the part that faces the spindle. +Z if left out."),
                "stock_size": _triple(
                    "Size of the real block in mm, [x, y, z], with the part in the middle."
                ),
                "margin_sides": {**_MARGIN, "description": "Stock around the sides in mm."},
                "margin_top": {**_MARGIN, "description": "Stock above the part in mm."},
                "margin_bottom": {**_MARGIN, "description": "Stock below the part in mm."},
                "origin": _choice(
                    _ORIGINS,
                    "Zero point of the program, where the user sets the machine to zero. A corner "
                    "is the one at the least X and Y. stock_top_corner if left out.",
                ),
                "rapid_feed": {
                    **_POSITIVE,
                    "description": "Rapid speed of the machine in mm/min, for the cycle times.",
                },
                "label": _LABEL,
                "allow_clear_redo": _ALLOW_CLEAR_REDO,
            },
            ("objects",),
        ),
    ),
    (
        "cam_add_tool",
        _cam_add_tool,
        True,
        "Add a cutter with its speeds to a job. The speeds depend on the material, cutter and "
        "machine: ask the user or say that yours are only a starting point. chip_load and "
        "surface_speed in the result help to judge them.",
        _schema(
            {
                "document": _DOCUMENT,
                "job": _JOB,
                "type": _choice(
                    _TOOL_TYPES, "endmill is also for square face mills, chamfer for V cutters."
                ),
                "diameter": _LENGTH,
                "spindle_speed": {**_POSITIVE, "description": "In rpm."},
                "feed": {**_POSITIVE, "description": "Sideways, in mm/min."},
                "plunge_feed": {**_POSITIVE, "description": "Down, in mm/min; also for drills."},
                "number": {"type": "integer", "minimum": 1, "maximum": 999},
                "flutes": {"type": "integer", "minimum": 1, "maximum": 20},
                "cutting_length": {**_LENGTH, "description": "Length of the cutting edge in mm."},
                "length": {**_LENGTH, "description": "Whole length in mm."},
                "shank_diameter": _LENGTH,
                "corner_radius": _LENGTH,
                "tip_angle": {
                    "type": "number",
                    "minimum": 10,
                    "maximum": 170,
                    "description": "Whole angle of a drill (118) or chamfer cutter (90) in deg.",
                },
                "tip_diameter": {**_LENGTH, "description": "Flat end of a chamfer cutter in mm."},
                "label": _LABEL,
                "allow_clear_redo": _ALLOW_CLEAR_REDO,
            },
            ("type", "diameter", "spindle_speed", "feed", "plunge_feed"),
        ),
    ),
    (
        "cam_add_operation",
        _cam_add_operation,
        True,
        "Add an operation at the end of a job. facing planes the top; profile goes around the "
        "outside, or around the given faces or edges; pocket and adaptive clear a pocket given "
        "by its bottom face; drilling and helix make the holes given by their round faces, all "
        "of one depth; deburr chamfers edges; engrave follows edges or shapes such as text from "
        "draft_create_text; roughing clears the whole part or curved faces in steps of step_down, "
        "surface finishes them with a ball. start_z and final_z are "
        "measured from the zero point of the job, so usually negative; they follow from the "
        "geometry if left out.",
        _schema(
            {
                "document": _DOCUMENT,
                "job": _JOB,
                "type": _choice(_OPERATIONS, "Kind of operation."),
                "tool": _string("tool from cam_add_tool."),
                "object": _string("Part with the subelements, if the job has several."),
                "subelements": _names("FaceN or EdgeN of the original part, not of its copy."),
                "state_token": _string("state_token of the inspected part."),
                "shapes": _names("Objects to engrave, such as a text or a sketch."),
                "step_down": {**_LENGTH, "description": "Depth of each pass in mm."},
                "step_over": {
                    "type": "number",
                    "minimum": 1,
                    "maximum": 100,
                    "description": "Distance of the passes in percent of the diameter.",
                },
                "start_z": {"type": "number"},
                "final_z": {"type": "number"},
                "stock_to_leave": {
                    "type": "number",
                    "minimum": 0,
                    "description": "Material in mm to leave for a finishing pass.",
                },
                "side": _choice(("outside", "inside"), "For profile, adaptive and helix."),
                "cut_mode": _choice(_CUT_MODES, "climb if left out."),
                "peck_depth": {
                    **_LENGTH,
                    "description": "Drill in steps of this depth. Use it for deep holes.",
                },
                "width": {**_LENGTH, "description": "Width of the chamfer in mm."},
                "extra_depth": {
                    "type": "number",
                    "minimum": 0,
                    "description": "How far the tip of a deburr cutter goes below the chamfer.",
                },
                "tabs": _schema(
                    {
                        "count": {"type": "integer", "minimum": 2, "maximum": 50},
                        "width": _LENGTH,
                        "height": {**_LENGTH, "description": "Measured from the final depth."},
                    },
                    ("count", "width", "height"),
                ),
                "coolant": _choice(("none", "flood", "mist"), "Coolant."),
                "before": _string("Operation to run after this one. Else it runs last."),
                "label": _LABEL,
                "allow_clear_redo": _ALLOW_CLEAR_REDO,
            },
            ("type", "tool"),
        ),
    ),
    (
        "cam_get_info",
        _cam_get_info,
        False,
        "Part, stock, zero point, tools, operations, times and problems of a job. Z values of "
        "operations are measured from the zero point.",
        _schema({"document": _DOCUMENT, "job": _JOB}),
    ),
    (
        "cam_simulate",
        _cam_simulate,
        True,
        "Cut the stock in a simulation and report cuts into the part, rapid moves through "
        "material, cuts deeper than the cutting edge or too heavy for the cutter, what is left, "
        "and whether the part comes loose. show_result puts the cut stock into the document as a "
        "mesh to look at; else nothing is changed.",
        _schema(
            {
                "document": _DOCUMENT,
                "job": _JOB,
                "until": _string("Stop after this operation."),
                "show_result": _flag("Add or update the mesh of the cut stock."),
                **_CHECK,
                "allow_clear_redo": _ALLOW_CLEAR_REDO,
            }
        ),
    ),
    (
        "cam_export_gcode",
        _cam_export_gcode,
        False,
        "Simulate the job and write its program into the workspace. Nothing is written if the "
        "simulation finds an error. grbl gets one file for each tool. The user must check the "
        "program at the machine.",
        _schema(
            {
                "document": _DOCUMENT,
                "job": _JOB,
                "path": _string("File ending in " + ", ".join(_EXTENSIONS) + "."),
                "controller": _choice(_CONTROLLERS, "Control of the machine. Ask the user."),
                "file_per_tool": _flag("Write one file for each tool."),
                "accept_findings": _flag(
                    "Write the program although the simulation found errors. Only if the user "
                    "has seen them and wants that."
                ),
                "overwrite": _flag("Replace existing files."),
                **_CHECK,
            },
            ("path", "controller"),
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
                annotations={"readOnlyHint": not mutates and name != "cam_export_gcode"},
            )
        )
