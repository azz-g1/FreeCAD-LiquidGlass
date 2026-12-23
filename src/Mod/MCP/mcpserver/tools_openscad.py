# SPDX-License-Identifier: LGPL-2.1-or-later

"""Tools that exchange models with OpenSCAD (OpenSCAD workbench).

A ``.csg`` file, the flat form in which OpenSCAD exports a model, is read and written
without that program. Only a ``.scad`` file has to be translated by it, since it is a
program with variables, loops and modules.
"""

import contextlib
import io
import json
import re
import subprocess
import tempfile
from pathlib import Path

import FreeCAD

from mcpserver import guards, protocol
from mcpserver.guards import GuardError
from mcpserver.tools_document import get_document, get_object
from mcpserver.tools_io import _describe, _has_content, _module, _publish
from mcpserver.tools_part import (
    _ALLOW_CLEAR_REDO,
    _DOCUMENT,
    _LABEL,
    _LENGTH,
    _NAME,
    _UNITS,
    _choice,
    _container,
    _flag,
    _mutate,
    _names,
    _schema,
    _shape_info,
    _string,
)

_FORMATS = (".csg", ".scad")
_MAX_BYTES = 4_000_000
_MAX_FACETS = 200_000
_MOST_SECONDS = 60
_MOST_LISTED = 50
_LINKS = ("App::PropertyLink", "App::PropertyLinkList")
_PARAMETER = re.compile(r"^\s*(\$?[A-Za-z_]\w*)\s*=\s*([^;]+);[ \t]*(?://[ \t]*(.*))?$", re.M)
_REFERENCE = re.compile(r"\b(include|use)\s*<([^>\n]+)>")
_FILE = re.compile(r'\bfile\s*=\s*"((?:[^"\\]|\\.)*)"')
_COMMENT = re.compile(r'"(?:[^"\\]|\\.)*"|//[^\n]*|/\*.*?\*/', re.S)


# ---------------------------------------------------------------------------
# Files


def _program() -> str | None:
    """Return the path of the program OpenSCAD, or None."""
    return _module("OpenSCADUtils").getopenscadexe() or None


def _source(path: str) -> tuple[Path, str]:
    target = guards.resolve_workspace_path(path)
    if target.suffix.lower() not in _FORMATS:
        raise GuardError(
            "UNSUPPORTED_FORMAT", f"{target.name} does not end in one of: {', '.join(_FORMATS)}"
        )
    if not target.is_file():
        raise GuardError("FILE_NOT_FOUND", f"{target} does not exist or is not a file")
    if target.stat().st_size > _MAX_BYTES:
        raise GuardError("TOO_LARGE", f"{target} is larger than {_MAX_BYTES // 10**6} MB")
    try:
        return target, target.read_text(encoding="utf-8")
    except UnicodeDecodeError as error:
        raise GuardError("IMPORT_FAILED", f"{target} is not a text file") from error


def _without_comments(text: str) -> str:
    return _COMMENT.sub(lambda match: match[0] if match[0].startswith('"') else " ", text)


def _check_references(folder: Path, names, required: bool) -> None:
    """Raise if a file that the model reads is outside the workspace, or missing."""
    for name in names:
        target = guards.resolve_workspace_path(str(folder / name))
        if required and not target.is_file():
            raise GuardError("FILE_NOT_FOUND", f"the model needs the file {name}, which is missing")


def _literal(value) -> str:
    """Write a value in the language of OpenSCAD."""
    if isinstance(value, bool) or isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list):
        return "[" + ", ".join(map(_literal, value)) + "]"
    return repr(value)


def _translate(target: Path, text: str, parameters: dict, write_to: Path) -> list[str]:
    """Let OpenSCAD write the CSG form of a .scad file. Returns its warnings."""
    program = _program()
    if program is None:
        raise GuardError(
            "OPENSCAD_MISSING",
            "a .scad file needs the program OpenSCAD, which is not installed on this Mac. "
            "A .csg file does not: OpenSCAD writes one with File, Export, Export as CSG",
        )
    code = _without_comments(text)
    # Names that are not next to the file belong to the libraries of OpenSCAD.
    _check_references(target.parent, [name for _, name in _REFERENCE.findall(code)], False)
    known = {name for name, _, _ in _PARAMETER.findall(code)}
    command = [program, "-o", str(write_to)]
    for name, value in parameters.items():
        if name not in known:
            raise GuardError(
                "UNKNOWN_PARAMETER",
                f"{target.name} has no parameter {name}; openscad_get_info lists them",
            )
        command += ["-D", f"{name}={_literal(value)}"]
    try:
        done = subprocess.run(
            [*command, str(target)],
            cwd=target.parent,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=_MOST_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        raise GuardError(
            "TIMEOUT", f"OpenSCAD was stopped after {_MOST_SECONDS} s without a result"
        ) from error
    except OSError as error:
        raise GuardError("IMPORT_FAILED", f"OpenSCAD could not be started: {error}") from error
    messages = done.stderr.decode("utf-8", "replace").splitlines()
    problems = [line for line in messages if line.startswith(("ERROR", "WARNING", "TRACE"))]
    if done.returncode or not write_to.is_file():
        reason = "; ".join((problems or messages)[:5]) or f"exit status {done.returncode}"
        raise GuardError("IMPORT_FAILED", f"OpenSCAD refused {target.name}: {reason}")
    return problems[:20]


# ---------------------------------------------------------------------------
# Tools


def _kind(obj) -> str:
    proxy = getattr(obj, "Proxy", None)
    return type(proxy).__name__ if proxy else obj.TypeId.rpartition("::")[2]


def _openscad_import(arguments: dict) -> dict:
    target, text = _source(arguments["path"])
    document = get_document(arguments.get("document"))
    parameters = arguments.get("parameters", {})
    importer = _module("importCSG")
    if target.suffix.lower() == ".csg" and parameters:
        raise GuardError("INVALID_ARGUMENT", "a .csg file has no parameters, only a .scad file")

    # Next to the source: OpenSCAD names other files relative to one of the two.
    try:
        private = tempfile.TemporaryDirectory(
            prefix=".mcp-openscad-", dir=target.parent, ignore_cleanup_errors=True
        )
    except OSError as error:
        raise GuardError("WRITE_FAILED", f"{target.parent} cannot be written: {error}") from error
    with private as directory:
        messages = []
        source = target
        if target.suffix.lower() == ".scad":
            translated = Path(directory) / "model.csg"
            messages = _translate(target, text, parameters, translated)
            text = translated.read_text(encoding="utf-8")
            # Names in it may be relative to where it was written.
            text = _FILE.sub(lambda match: _file_from(match, directory, target.parent), text)
            source = target.parent / f"{Path(directory).name}.csg"
        _check_references(target.parent, _FILE.findall(_without_comments(text)), True)

        def change():
            before = {obj.Name for obj in document.Objects}
            try:
                if source is not target:
                    source.write_text(text, encoding="utf-8")
                with contextlib.redirect_stdout(io.StringIO()):
                    importer.insert(str(source), document.Name)
            except Exception as error:
                raise GuardError("IMPORT_FAILED", f"{target.name}: {error}") from error
            finally:
                if source is not target:
                    source.unlink(missing_ok=True)
            created = [obj for obj in document.Objects if obj.Name not in before]
            roots = [obj for obj in created if not obj.InList]
            if not any(_has_content(obj) for obj in roots):
                raise GuardError(
                    "IMPORT_FAILED",
                    f"{target.name} gives no geometry" + "".join(f"; {n}" for n in importer.notes),
                )
            if "label" in arguments and len(roots) == 1:
                roots[0].Label = arguments["label"]
            return [obj.Name for obj in created], [obj.Name for obj in roots]

        (created, roots), summary = _mutate(arguments, document, "openscad_import", change)
    objects = [document.getObject(name) for name in roots]
    kinds: dict = {}
    for name in created:
        kind = _kind(document.getObject(name))
        kinds[kind] = kinds.get(kind, 0) + 1
    notes = list(importer.notes)
    if len(objects) > 1:
        notes.append("OpenSCAD would unite the separate objects; part_boolean does it here")
    return {
        "document": document.Name,
        "path": str(target),
        "objects": [_describe(obj) for obj in objects[:_MOST_LISTED]],
        "object_count": len(objects),
        "tree": kinds,
        "not_exact": notes,
        **({"openscad_messages": messages} if messages else {}),
        "units": _UNITS,
        **summary,
    }


def _file_from(match, directory: str, folder: Path) -> str:
    """Make a name in a translated file relative to the folder of the model."""
    name = match[1]
    if name and not (folder / name).is_file():
        moved = (Path(directory) / name).resolve()
        if moved.is_file():
            return f"file = {json.dumps(str(moved), ensure_ascii=False)}"
    return match[0]


def _openscad_export(arguments: dict) -> dict:
    target = guards.resolve_workspace_path(arguments["path"])
    if target.suffix.lower() not in _FORMATS:
        raise GuardError(
            "UNSUPPORTED_FORMAT", f"{target.name} does not end in one of: {', '.join(_FORMATS)}"
        )
    document = get_document(arguments.get("document"))
    objects = [get_object(document, name) for name in arguments["objects"]]
    exporter = _module("exportCSG")
    for obj in objects:
        if "Invalid" in obj.State:
            raise GuardError("OBJECT_INVALID", f"{obj.Name}: {obj.getStatusString()}")
    segments = (arguments.get("segment_angle", 6.0), arguments.get("segment_length", 0.5))
    written = []

    def write(temporary: str) -> None:
        try:
            written.extend(
                exporter.export(objects, temporary, arguments.get("deflection"), segments)
            )
        except ValueError as error:
            raise GuardError("EXPORT_FAILED", str(error)) from error
        facets = sum(count for _, count in written)
        if facets > _MAX_FACETS:
            raise GuardError(
                "TOO_LARGE", f"{facets} facets; {_MAX_FACETS} are allowed. Give a larger deflection"
            )

    _publish(target, write, arguments.get("overwrite", False))
    meshes: dict = {}
    for obj, count in written:
        meshes[obj.Name] = meshes.get(obj.Name, 0) + count
    return {
        "document": document.Name,
        "path": str(target),
        "byte_size": target.stat().st_size,
        "objects": [obj.Name for obj in objects],
        "as_polyhedron": [
            {"name": name, "facets": count} for name, count in list(meshes.items())[:_MOST_LISTED]
        ],
        "hint": "What is not in as_polyhedron can be edited by its sizes in OpenSCAD."
        if meshes
        else "All sizes can be edited in OpenSCAD.",
        "units": _UNITS,
    }


def _openscad_combine(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    operation = arguments["operation"]
    objects = [get_object(document, name) for name in arguments["objects"]]
    if operation == "minkowski" and len(objects) < 2:
        raise GuardError("INVALID_ARGUMENT", "minkowski needs at least 2 objects")
    for obj in objects:
        if not _has_content(obj):
            raise GuardError("NULL_SHAPE", f"{obj.Name} has no shape")
    container = _container(objects)
    utils = _module("OpenSCADUtils")
    features = _module("OpenSCADFeatures")
    try:
        shape = utils.hullorminkowski(operation, objects)
    except Exception as error:
        raise GuardError("NOT_POSSIBLE", f"{operation} failed: {error}") from error
    if shape is None and _program() is None:
        raise GuardError(
            "TOO_COMPLEX",
            "minkowski works if one of the shapes is convex and the other has at most about 300 "
            "flat pieces, not with meshes. For rounding edges use part_modify",
        )

    def change():
        feature = document.addObject(
            "Part::FeaturePython", arguments.get("name", operation.capitalize())
        )
        features.CGALFeature(feature, operation, objects)
        if FreeCAD.GuiUp:
            features.ViewProviderTree(feature.ViewObject)
        if container is not None:
            container.addObject(feature)
        if "label" in arguments:
            feature.Label = arguments["label"]
        for obj in objects:
            obj.Visibility = False
        return feature

    feature, summary = _mutate(arguments, document, "openscad_combine", change)
    if FreeCAD.GuiUp:
        _module("importCSG").hidemanyedges(feature)
    info = _shape_info(feature)
    if not info["solid_count"]:
        info["area"] = feature.Shape.Area
    return {
        "document": document.Name,
        "object": feature.Name,
        "label": feature.Label,
        "operation": operation,
        "objects": [obj.Name for obj in objects],
        **info,
        "hint": "Follows its objects. Curves are divided into flat pieces, at most 0.3 % of "
        "the radius inside the true ones.",
        "units": _UNITS,
        **summary,
    }


def _is_group(obj) -> bool:
    return obj.hasExtension("App::GroupExtension")


def _users(obj) -> list:
    return [user for user in dict.fromkeys(obj.InList) if not _is_group(user)]


def _replace(document, obj, arguments: dict):
    if "new_object" not in arguments:
        raise GuardError("INVALID_ARGUMENT", "replace needs new_object")
    new = get_object(document, arguments["new_object"])
    users = _users(obj)
    if "parent" in arguments:
        parent = get_object(document, arguments["parent"])
        if parent not in users:
            raise GuardError("NOT_USED", f"{parent.Name} does not use {obj.Name}")
        users = [parent]
    if not users:
        raise GuardError("NOT_USED", f"nothing uses {obj.Name}")
    if new == obj:
        raise GuardError("INVALID_ARGUMENT", "new_object is the same object")
    _container([obj, new])
    if not _has_content(new):
        raise GuardError("NULL_SHAPE", f"{new.Name} has no shape")
    changes = []
    for user in users:
        if new == user or user in new.OutListRecursive:
            raise GuardError("CIRCULAR", f"{new.Name} is made from {user.Name}")
        found = False
        for name in user.PropertiesList:
            if user.getTypeIdOfProperty(name) not in _LINKS:
                continue
            value = getattr(user, name)
            if value == obj:
                changes.append((user, name, new))
                found = True
            elif isinstance(value, (list, tuple)) and obj in value:
                if new in value:
                    raise GuardError("INVALID_ARGUMENT", f"{user.Name} uses {new.Name} already")
                changes.append((user, name, [new if item == obj else item for item in value]))
                found = True
        if not found:
            raise GuardError(
                "SUBELEMENT_REFERENCE",
                f"{user.Name} uses single edges or faces of {obj.Name}, or its numbers; those of "
                "another object have other names",
            )

    def change():
        for user, name, value in changes:
            setattr(user, name, value)
        new.Visibility = False
        if not _users(obj):
            obj.Visibility = True
        return {"changed": [user.Name for user in users], "unused": not _users(obj)}

    return change


def _dissolve(document, obj):
    kinds = {"Part::Fuse": None, "Part::MultiFuse": "Shapes", "Part::Compound": "Links"}
    if obj.TypeId not in kinds:
        raise GuardError(
            "INVALID_ARGUMENT", f"{obj.Name} is no union or compound, but {obj.TypeId}"
        )
    if _users(obj):
        raise GuardError("IN_USE", f"{_users(obj)[0].Name} uses {obj.Name}")
    parts = [obj.Base, obj.Tool] if kinds[obj.TypeId] is None else getattr(obj, kinds[obj.TypeId])
    moved = not obj.Placement.isIdentity()
    for part in parts:
        if moved and len(_users(part)) > 1:
            raise GuardError("IN_USE", f"{part.Name} is also used elsewhere, so it cannot be moved")

    def change():
        placement = obj.Placement
        document.removeObject(obj.Name)
        for part in parts:
            if moved:
                part.Placement = placement.multiply(part.Placement)
            part.Visibility = True
        return {"parts": [part.Name for part in parts]}

    return change


def _remove(document, obj):
    if _users(obj):
        raise GuardError("IN_USE", f"{_users(obj)[0].Name} uses {obj.Name}")
    if _is_group(obj):
        raise GuardError("INVALID_ARGUMENT", f"{obj.Name} is a container; use delete_object")
    # From the top down: an input goes if nothing that stays uses it
    going = [obj]
    grown = True
    while grown:
        grown = False
        for item in list(going):
            for source in item.OutList:
                if (
                    source not in going
                    and source.Document == document
                    and not _is_group(source)
                    and source.getParentGeoFeatureGroup() == obj.getParentGeoFeatureGroup()
                    and all(user in going for user in _users(source))
                ):
                    going.append(source)
                    grown = True
    names = [item.Name for item in going]

    def change():
        for name in names:
            if document.getObject(name) is not None:
                document.removeObject(name)
        return {"removed": names[:_MOST_LISTED], "removed_count": len(names)}

    return change


def _openscad_edit_tree(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    operation = arguments["operation"]
    obj = get_object(document, arguments["object"])
    name = obj.Name
    if operation == "replace":
        change = _replace(document, obj, arguments)
    elif "new_object" in arguments or "parent" in arguments:
        raise GuardError("INVALID_ARGUMENT", "new_object and parent are only for replace")
    else:
        change = (_dissolve if operation == "dissolve" else _remove)(document, obj)
    result, summary = _mutate(arguments, document, "openscad_edit_tree", change)
    return {
        "document": document.Name,
        "operation": operation,
        "object": name,
        **result,
        "units": _UNITS,
        **summary,
    }


def _openscad_get_info(arguments: dict) -> dict:
    program = _program()
    info = {
        "openscad_installed": program is not None,
        "without_openscad": "Only .scad files need it. Reading and writing .csg files, hull, "
        "minkowski, text and projection work without.",
    }
    if program:
        info["openscad"] = program
    if "path" not in arguments:
        return info
    target, text = _source(arguments["path"])
    code = _without_comments(text)
    info["path"] = str(target)
    if target.suffix.lower() == ".scad":
        # Parameters stand before the first module; what comes later is computed.
        end = re.search(r"^\s*(module|function)\b|[{]", code, re.M)
        parameters = []
        # The comments hold the allowed values, so the names come from the full text.
        names = {name for name, _, _ in _PARAMETER.findall(code[: end.start() if end else None])}
        for name, value, comment in _PARAMETER.findall(text):
            if name in names and re.fullmatch(r'[-+\d.eE\s\[\],]+|true|false|"[^"]*"', value):
                names.discard(name)
                parameters.append({"name": name, "value": value.strip()})
                if comment.strip():
                    parameters[-1]["comment"] = comment.strip()[:200]
        info["parameters"] = parameters[:100]
        info["includes"] = sorted({name for _, name in _REFERENCE.findall(code)})
        info["can_import"] = program is not None
    else:
        counts: dict = {}
        for name in re.findall(r"\b([a-z_]+)\s*\(", re.sub(r'"(?:[^"\\]|\\.)*"', '""', code)):
            counts[name] = counts.get(name, 0) + 1
        info["operations"] = counts
        info["files"] = sorted(set(_FILE.findall(code)))
        info["can_import"] = True
    return info


# ---------------------------------------------------------------------------
# Registration

_COMMON = {"document": _DOCUMENT, "allow_clear_redo": _ALLOW_CLEAR_REDO}

# (name, handler, changes the model, description, input schema)
_TOOLS = (
    (
        "openscad_import",
        _openscad_import,
        True,
        "Import a .csg or .scad file of OpenSCAD from the allowed workspace as a tree of editable "
        "objects with true curves instead of facets. Only .scad needs the program OpenSCAD. Says "
        "what is not exactly the same.",
        _schema(
            {
                "path": _string("File, absolute or relative to the workspace."),
                "parameters": {
                    "type": "object",
                    "additionalProperties": {"type": ["number", "string", "boolean", "array"]},
                    "description": "New values for parameters of a .scad file, by name.",
                },
                "label": _LABEL,
                **_COMMON,
            },
            ("path",),
        ),
    ),
    (
        "openscad_export",
        _openscad_export,
        True,
        "Write objects to a .scad or .csg file in the allowed workspace. Primitives, booleans, "
        "extrusions and mirrored parts stay editable by their sizes; everything else becomes a "
        "polyhedron, and the answer names it.",
        _schema(
            {
                "objects": _names("Internal names of the solids, bodies, parts or meshes."),
                "path": _string("File, absolute or relative to the workspace."),
                "segment_angle": {
                    "type": "number",
                    "minimum": 0.5,
                    "maximum": 45,
                    "description": "$fa: largest angle of the segments of circles. Default 6.",
                },
                "segment_length": {
                    "type": "number",
                    "minimum": 0.01,
                    "description": "$fs: least length of the segments. Default 0.5.",
                },
                "deflection": {
                    **_LENGTH,
                    "description": "Largest distance of a polyhedron from the true surface.",
                },
                "overwrite": _flag("Replace an existing file."),
                "document": _DOCUMENT,
            },
            ("objects", "path"),
        ),
    ),
    (
        "openscad_combine",
        _openscad_combine,
        True,
        "Make the hull of objects (as a stretched skin around them) or their Minkowski sum (the "
        "first grown by the shape of the second). Takes solids, or flat faces in the XY plane.",
        _schema(
            {
                "operation": _choice(("hull", "minkowski"), "What to make."),
                "objects": _names("Internal names of the objects. They are hidden."),
                "name": _NAME,
                "label": _LABEL,
                **_COMMON,
            },
            ("operation", "objects"),
        ),
    ),
    (
        "openscad_edit_tree",
        _openscad_edit_tree,
        True,
        "Change how objects are made from others: replace an input of a boolean or extrusion by "
        "another object, dissolve a union or compound into its parts, or remove an object with "
        "all inputs that nothing else uses.",
        _schema(
            {
                "operation": _choice(("replace", "dissolve", "remove"), "What to do."),
                "object": _string("The input to replace, the union, or the object to remove."),
                "new_object": _string("For replace: the object that takes its place."),
                "parent": _string("For replace: only change this user. Default: all of them."),
                **_COMMON,
            },
            ("operation", "object"),
        ),
    ),
    (
        "openscad_get_info",
        _openscad_get_info,
        False,
        "Say if the program OpenSCAD is installed, and list the parameters of a .scad file or the "
        "operations of a .csg file.",
        _schema({"path": _string("File, absolute or relative to the workspace.")}),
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
