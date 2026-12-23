# SPDX-License-Identifier: LGPL-2.1-or-later

"""MCP tools that export and import CAD files inside the allowed workspace.

Lengths are in mm and angles in deg. The format follows from the file extension.
Shapes are exported where they are in the document, with every container and
link placement applied. A file is written as a whole or not at all, and without
``overwrite`` it never replaces one, also not one that appears during the export.

Import reads only the one file that was checked. STEP, IGES and BREP are read as
geometry by ``Part``, without the names, colors and assembly structure of the
file: the reader of ``Import`` that keeps them also opens the files a STEP file
refers to, wherever they are. The lines of DXF and SVG files are read in a hidden
document, so that their layers, blocks and texts do not fill the one of the user.

``Part``, ``Import``, ``Mesh`` and ``MeshPart`` are optional and only imported
inside a call.
"""

import importlib
import math
import os
import tempfile
from pathlib import Path

import FreeCAD

from mcpserver import guards, protocol
from mcpserver.guards import GuardError
from mcpserver.tools_document import get_document, get_object
from mcpserver.tools_inspect import _bound_box, resolve_target, resolve_target_shape

_UNITS = {"length": "mm", "angle": "deg", "volume": "mm3"}
_IMPORT_FORMATS = {
    ".step": "STEP",
    ".stp": "STEP",
    ".iges": "IGES",
    ".igs": "IGES",
    ".brep": "BREP",
    ".stl": "STL",
    ".obj": "OBJ",
    ".3mf": "3MF",
    ".ply": "PLY",
    ".dxf": "DXF",
    ".svg": "SVG",
    ".ifc": "IFC",
}
# Not SVG: techdraw_export draws one, with lines that a program can print.
_EXPORT_FORMATS = {name: kind for name, kind in _IMPORT_FORMATS.items() if kind != "SVG"}
_MESH_FORMATS = ("STL", "OBJ", "3MF", "PLY")
_DXF_OPTIONS = "BaseApp/Preferences/Mod/MCP/DxfImport"
# Reading takes about a second for each MB, and FreeCAD stands still for that long.
_MAX_IFC_BYTES = 20_000_000
_LINEAR_DEFLECTION = 0.1
_ANGULAR_DEFLECTION = 28.5


def _optional(name: str):
    """Return the module ``name``, or None if this build does not have it."""
    try:
        return importlib.import_module(name)
    except ImportError:
        return None


def _module(name: str):
    module = _optional(name)
    if module is None:
        raise GuardError("MODULE_UNAVAILABLE", f"the {name} module is not available")
    return module


def _format(target: Path, formats: dict) -> str:
    # The canonical path: a symbolic link can lead from a model name to another file.
    kind = formats.get(target.suffix.lower())
    if kind is None:
        raise GuardError(
            "UNSUPPORTED_FORMAT",
            f"{target.name} does not end in one of: {', '.join(formats)}",
        )
    return kind


# ---------------------------------------------------------------------------
# Export


def _resolved_shape(document, name: str):
    resolved = resolve_target_shape(document, object_name=name)
    if not resolved.has_shape:
        raise GuardError("NULL_SHAPE", f"{name} has no shape to export")
    return resolved


def _mesh_of(document, obj, linear: float, angular: float):
    """Return the mesh of ``obj`` where it is in the document."""
    if obj.isDerivedFrom("Mesh::Feature"):
        mesh = obj.Mesh.copy()
        target = resolve_target(document, object_name=obj.Name)
        if target.parts:
            mesh.Placement = FreeCAD.GeoFeature.getGlobalPlacementOf(
                obj, target.root, target.subname
            )
    else:
        shape = _resolved_shape(document, obj.Name).shape
        # A copy: meshing replaces the triangulation of the shape it is given.
        mesh = _module("MeshPart").meshFromShape(
            Shape=shape.copy(),
            LinearDeflection=linear,
            AngularDeflection=math.radians(angular),
            Relative=False,
        )
    if not mesh.CountFacets:
        raise GuardError("NULL_SHAPE", f"{obj.Name} has no facets to export")
    return mesh


def _write_mesh(meshes: list, temporary: str) -> None:
    if len(meshes) == 1:
        combined = meshes[0]
    else:
        combined = _module("Mesh").Mesh()
        for mesh in meshes:
            points, facets = mesh.Topology
            combined.addFacets([[points[index] for index in facet] for facet in facets])
    combined.write(temporary)


def _write_shape(kind: str, objects: list, shapes: list, temporary: str) -> None:
    if kind == "STEP":
        exporter = _optional("Import")
        # Import keeps names and colors, but places an object as its container sees it.
        if exporter and not any(resolved.target.parts for resolved in shapes):
            exporter.export(objects, temporary, legacy=False, keepPlacement=True)
            return
    part = _module("Part")
    if kind == "DXF":
        _module("Import").writeDXFShape([resolved.shape for resolved in shapes], temporary)
        return
    shape = shapes[0].shape if len(shapes) == 1 else part.makeCompound([s.shape for s in shapes])
    writer = {"STEP": shape.exportStep, "IGES": shape.exportIges, "BREP": shape.exportBrep}
    writer[kind](temporary)


def _write_building(document, objects: list, temporary: str) -> None:
    """Write an IFC file. The exporter works in the active document."""
    exporter = _module("importers.exportIFC")
    active = FreeCAD.ActiveDocument
    FreeCAD.setActiveDocument(document.Name)
    try:
        exporter.export(objects, temporary)
    finally:
        if active is not None:
            FreeCAD.setActiveDocument(active.Name)


def _ifc_elements(target: Path) -> dict:
    """Read a written IFC file again and count what it holds."""
    counts: dict = {}
    for item in _module("ifcopenshell").open(str(target)).by_type("IfcProduct"):
        counts[item.is_a()] = counts.get(item.is_a(), 0) + 1
    return counts


def _publish(target: Path, write, overwrite: bool) -> None:
    """``guards.publish_file``, which only replaces a file if ``overwrite`` is true.

    Without it the finished file gets its name through a hard link, which fails if
    the name is taken. There is no other way to publish: on a volume without hard
    links the export fails.
    """
    if overwrite:
        guards.publish_file(target, write, overwrite=True)
        return
    exists = GuardError("FILE_EXISTS", f"{target} exists; pass overwrite=true to replace it")
    if target.is_dir():
        raise GuardError("INVALID_PATH", f"{target} is a directory")
    if target.exists():
        raise exists
    if not target.parent.is_dir():
        raise GuardError("DIRECTORY_MISSING", f"the directory {target.parent} does not exist")
    try:
        # publish_file replaces what has the name, so it only ever gets a private one.
        with tempfile.TemporaryDirectory(
            prefix=".mcp-export-", dir=target.parent, ignore_cleanup_errors=True
        ) as directory:
            staged = Path(directory) / target.name
            guards.publish_file(staged, write)
            os.link(staged, target)
    except FileExistsError as error:
        raise exists from error
    except OSError as error:
        raise GuardError(
            "WRITE_FAILED",
            f"{target} could not be created without replacing a file: {error}. "
            "A volume without hard links, such as exFAT, needs overwrite=true.",
        ) from error


def _export_model(arguments: dict) -> dict:
    target = guards.resolve_workspace_path(arguments["path"])
    kind = _format(target, _EXPORT_FORMATS)
    document = get_document(arguments.get("document"))
    objects = [get_object(document, name) for name in arguments["objects"]]
    for obj in objects:
        if "Invalid" in obj.State:
            raise GuardError("OBJECT_INVALID", f"{obj.Name}: {obj.getStatusString()}")

    deflections = {}
    if kind in _MESH_FORMATS:
        _module("Mesh")
        linear = float(arguments.get("linear_deflection", _LINEAR_DEFLECTION))
        angular = float(arguments.get("angular_deflection", _ANGULAR_DEFLECTION))
        deflections = {"linear_deflection": linear, "angular_deflection": angular}

        def write(temporary: str) -> None:
            _write_mesh([_mesh_of(document, obj, linear, angular) for obj in objects], temporary)

    else:
        if "linear_deflection" in arguments or "angular_deflection" in arguments:
            raise GuardError("INVALID_ARGUMENT", f"{kind} is exact and takes no deflection")
    if kind == "IFC":

        def write(temporary: str) -> None:
            _write_building(document, objects, temporary)

    elif kind not in _MESH_FORMATS:
        shapes = [_resolved_shape(document, obj.Name) for obj in objects]
        if kind == "DXF" and any(
            max(abs(resolved.shape.BoundBox.ZMin), abs(resolved.shape.BoundBox.ZMax)) > 1e-6
            for resolved in shapes
        ):
            raise GuardError(
                "NOT_FLAT",
                "a DXF file takes flat shapes in the XY plane; draft_lay_flat makes one from a "
                "face, techdraw_export writes a drawing of a solid",
            )

        def write(temporary: str) -> None:
            _write_shape(kind, objects, shapes, temporary)

    _publish(target, write, arguments.get("overwrite", False))
    return {
        "document": document.Name,
        "path": str(target),
        "format": kind,
        "byte_size": target.stat().st_size,
        "objects": [obj.Name for obj in objects],
        **({"ifc_elements": _ifc_elements(target)} if kind == "IFC" else {}),
        **deflections,
        "units": _UNITS,
    }


# ---------------------------------------------------------------------------
# Import


def _has_content(obj) -> bool:
    if obj.isDerivedFrom("Mesh::Feature"):
        return obj.Mesh.CountFacets > 0
    shape = getattr(obj, "Shape", None)
    return hasattr(shape, "isNull") and not shape.isNull() and bool(shape.Vertexes)


def _describe(obj) -> dict:
    entry = {"name": obj.Name, "label": obj.Label, "type_id": obj.TypeId}
    if obj.isDerivedFrom("Mesh::Feature"):
        mesh = obj.Mesh
        box = mesh.BoundBox
        names = ("XMin", "XMax", "YMin", "YMax", "ZMin", "ZMax", "XLength", "YLength", "ZLength")
        entry.update(
            facet_count=mesh.CountFacets,
            is_solid=mesh.isSolid(),
            volume=mesh.Volume,
            bound_box={name: getattr(box, name) for name in names},
        )
    elif _has_content(obj):
        shape = obj.Shape
        entry.update(
            shape_type=shape.ShapeType,
            is_valid=shape.isValid(),
            solid_count=len(shape.Solids),
            volume=sum(solid.Volume for solid in shape.Solids),
            bound_box=_bound_box(shape),
        )
    return entry


def _lines_of(target: Path, kind: str):
    """Return all lines of a DXF or SVG file as one shape."""
    part = _module("Part")
    active = FreeCAD.ActiveDocument
    hidden = FreeCAD.newDocument("McpImport", hidden=True, temp=True)
    try:
        FreeCAD.setActiveDocument(hidden.Name)
        if kind == "DXF":
            options = FreeCAD.ParamGet(f"User parameter:{_DXF_OPTIONS}")
            options.SetInt("DxfImportMode", 3)  # one shape instead of blocks and copies of them
            options.SetBool("dxfUseDraftVisGroups", False)
            _module("Import").readDXF(
                str(target), hidden.Name, True, f"User parameter:{_DXF_OPTIONS}"
            )
        else:
            _module("importSVG").insert(str(target), hidden.Name)
        # Blocks are kept in these groups apart from the places where they are used.
        shapes = [
            obj.Shape.copy()
            for obj in hidden.Objects
            if _has_content(obj)
            and not any(
                user.Name in ("_BlockDefinitions", "_UnreferencedBlocks") for user in obj.InList
            )
        ]
    except Exception as error:
        raise GuardError("IMPORT_FAILED", f"{target} could not be imported: {error}") from error
    finally:
        FreeCAD.closeDocument(hidden.Name)
        if active is not None:
            FreeCAD.setActiveDocument(active.Name)
    if not shapes:
        raise GuardError("IMPORT_FAILED", f"{target} holds no lines that can be imported")
    return shapes[0] if len(shapes) == 1 else part.makeCompound(shapes)


def _reader(document, target: Path, kind: str, name: str | None):
    """Return ``read()``, which adds the content of ``target`` to ``document``."""
    if kind in ("DXF", "SVG"):
        lines = _lines_of(target, kind)

        def read() -> None:
            document.addObject("Part::Feature", name or target.stem).Shape = lines

        return read

    if kind in _MESH_FORMATS:
        mesh_module = _module("Mesh")

        def read() -> None:
            mesh = mesh_module.Mesh(str(target))
            if not mesh.CountFacets:
                hint = "; points_import reads a point cloud" if kind == "PLY" else ""
                raise GuardError("IMPORT_FAILED", f"{target} holds no facets{hint}")
            document.addObject("Mesh::Feature", name or target.stem).Mesh = mesh

        return read

    if kind == "IFC":
        importer = _module("importers.importIFC")
        if target.stat().st_size > _MAX_IFC_BYTES:
            raise GuardError("TOO_LARGE", f"{target} is larger than {_MAX_IFC_BYTES // 10**6} MB")

        def read() -> None:
            active = FreeCAD.ActiveDocument
            # It names a document but builds in the active one.
            FreeCAD.setActiveDocument(document.Name)
            try:
                importer.insert(str(target), document.Name)
                document.recompute()
            finally:
                FreeCAD.setActiveDocument(active.Name if active else document.Name)

        return read

    # Not Import.insert: it follows external STEP references, and finds nothing in IGES.
    part = _module("Part")

    def read() -> None:
        shape = part.Shape()
        shape.read(str(target))
        if shape.isNull():
            raise GuardError("IMPORT_FAILED", f"{target} holds no shape")
        document.addObject("Part::Feature", name or target.stem).Shape = shape

    return read


def _import_model(arguments: dict) -> dict:
    target = guards.resolve_workspace_path(arguments["path"])
    kind = _format(target, _IMPORT_FORMATS)
    if not target.is_file():
        raise GuardError("FILE_NOT_FOUND", f"{target} does not exist or is not a file")
    document = get_document(arguments.get("document"))
    read = _reader(document, target, kind, arguments.get("name"))

    def change() -> list[str]:
        before = {obj.Name for obj in document.Objects}
        try:
            read()
        except GuardError:
            raise
        except Exception as error:
            raise GuardError("IMPORT_FAILED", f"{target} could not be imported: {error}") from error
        created = [obj for obj in document.Objects if obj.Name not in before]
        # A damaged file can be read without an error and give nothing.
        if not any(_has_content(obj) for obj in created):
            raise GuardError("IMPORT_FAILED", f"{target} holds nothing that can be imported")
        return [obj.Name for obj in created]

    names, summary = guards.transacted_mutation(
        document,
        "import_model",
        change,
        allow_clear_redo=arguments.get("allow_clear_redo", False),
    )
    return {
        "document": document.Name,
        "path": str(target),
        "format": kind,
        "objects": [_describe(document.getObject(item)) for item in names],
        "units": _UNITS,
        **summary,
    }


# ---------------------------------------------------------------------------
# Registration


def _string(description: str) -> dict:
    return {"type": "string", "minLength": 1, "description": description}


def _flag(description: str) -> dict:
    return {"type": "boolean", "default": False, "description": description}


def _schema(properties: dict, required: tuple[str, ...]) -> dict:
    return {
        "type": "object",
        "properties": properties,
        "required": list(required),
        "additionalProperties": False,
    }


_DOCUMENT = _string("Internal name of the document. Defaults to the active document.")

# (name, handler, description, input schema); both change a file or a document.
_TOOLS = (
    (
        "export_model",
        _export_model,
        "Export objects to a STEP, IGES, BREP, STL, OBJ, 3MF, PLY, DXF or IFC file inside the "
        "allowed workspace. DXF takes flat shapes in the XY plane. For IFC pass the site or the "
        "building; the answer counts what the file holds. The directory must exist.",
        _schema(
            {
                "document": _DOCUMENT,
                "objects": {
                    "type": "array",
                    "items": {"type": "string", "minLength": 1},
                    "minItems": 1,
                    "uniqueItems": True,
                    "description": "Internal names of the objects.",
                },
                "path": _string(
                    "File ending in .step, .stp, .iges, .igs, .brep, .stl, .obj, .3mf, .ply or "
                    ".dxf, absolute or relative to the workspace."
                ),
                "overwrite": _flag(
                    "Replace a file that already has this name. Also needed on a volume without "
                    "hard links, such as exFAT."
                ),
                "linear_deflection": {
                    "type": "number",
                    "exclusiveMinimum": 0,
                    "description": f"Mesh files only, in mm. Defaults to {_LINEAR_DEFLECTION}.",
                },
                "angular_deflection": {
                    "type": "number",
                    "exclusiveMinimum": 0,
                    "maximum": 90,
                    "description": f"Mesh files only, in deg. Defaults to {_ANGULAR_DEFLECTION}.",
                },
            },
            ("objects", "path"),
        ),
    ),
    (
        "import_model",
        _import_model,
        "Import a STEP, IGES, BREP, STL, OBJ, 3MF, PLY, DXF, SVG or IFC file of the allowed "
        "workspace into a document, as one undo step. IFC gives the building with its levels and "
        "elements, the others one object: names, colors, assembly structure and external "
        "references are not read, nor the texts of a DXF file. "
        "draft_to_sketch makes a sketch from DXF and SVG lines.",
        _schema(
            {
                "document": _DOCUMENT,
                "path": _string(
                    "File ending in .step, .stp, .iges, .igs, .brep, .stl, .obj, .3mf, .ply, "
                    ".dxf, .svg or .ifc, absolute or relative to the workspace."
                ),
                "name": _string("Wanted object name. Defaults to the file name."),
                "allow_clear_redo": _flag(
                    "Allow the change although it discards the redo history. The history is lost "
                    "even if the change then fails and is rolled back."
                ),
            },
            ("path",),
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
