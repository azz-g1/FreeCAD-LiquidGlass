# SPDX-License-Identifier: LGPL-2.1-or-later

"""MCP tools for documents, objects, expressions, undo history and workbenches.

Lengths are in millimetres and angles in degrees. ``FreeCADGui`` is only imported
inside a call, after ``FreeCAD.GuiUp`` was checked, so that the module loads in
every build.
"""

import importlib.util
from pathlib import Path

from mcpserver import agents, config, guards, protocol
from mcpserver.guards import GuardError

_UNITS = {"length": "mm", "angle": "deg"}
# Reported by get_server_status. They are looked up, not imported.
_OPTIONAL_MODULES = (
    "FreeCADGui",
    "Part",
    "Sketcher",
    "PartDesign",
    "Spreadsheet",
    "Mesh",
    "Import",
    "Draft",
    "TechDraw",
    "Assembly",
)


def _gui_document(document):
    import FreeCAD

    if not FreeCAD.GuiUp:
        return None
    import FreeCADGui

    return FreeCADGui.getDocument(document.Name)


def get_document(name: str | None = None):
    """Return the open document ``name``, or the active one without a name.

    While several agents work, one without a name gets the document it used last:
    another agent can have activated a different one.
    """
    import FreeCAD

    if name is None:
        name = agents.own_document()
        if name not in FreeCAD.listDocuments():
            if FreeCAD.ActiveDocument is None:
                raise GuardError("NO_ACTIVE_DOCUMENT", "there is no active document")
            name = FreeCAD.ActiveDocument.Name
    if name not in FreeCAD.listDocuments():
        raise GuardError("DOCUMENT_NOT_FOUND", f"no open document is named {name}")
    agents.current().document = name
    return FreeCAD.getDocument(name)


def get_object(document, name: str):
    """Return the object with the internal name ``name``."""
    obj = document.getObject(name)
    if obj is None:
        raise GuardError("OBJECT_NOT_FOUND", f"{document.Name} has no object named {name}")
    return obj


def _active_name() -> str | None:
    import FreeCAD

    return FreeCAD.ActiveDocument.Name if FreeCAD.ActiveDocument else None


def _describe(document) -> dict:
    gui_document = _gui_document(document)
    return {
        "name": document.Name,
        "label": document.Label,
        "file_name": document.FileName or None,
        "object_count": len(document.Objects),
        "active": document.Name == _active_name(),
        "partial": document.Partial,
        # Only the GUI knows about unsaved changes.
        "modified": gui_document.Modified if gui_document else None,
        **guards.history_counts(document),
    }


def bind_expression(
    document,
    object_name: str,
    property_path: str,
    expression: str | None,
    *,
    tool_name: str = "set_expression",
    allow_clear_redo: bool = False,
) -> dict:
    """Bind ``expression`` to a property as one undo step; None or "" removes it.

    This is the only place that binds expressions. ``property_path`` starts with a
    property of the object, such as ``Length``, ``Placement.Base.x`` or
    ``Constraints.Width``.
    """
    obj = get_object(document, object_name)
    root = property_path.lstrip(".").split(".")[0].split("[")[0]
    if root not in obj.PropertiesList:
        raise GuardError("PROPERTY_NOT_FOUND", f"{object_name} has no property named {root!r}")

    def mutate() -> None:
        try:
            obj.setExpression(property_path, expression or None)
        except Exception as error:
            raise GuardError("INVALID_EXPRESSION", str(error)) from error

    _, summary = guards.transacted_mutation(
        document, tool_name, mutate, allow_clear_redo=allow_clear_redo
    )
    value = obj.getPropertyByName(root)
    return {
        "document": document.Name,
        "object": obj.Name,
        "property": property_path,
        "expression": expression or None,
        "value": str(value),
        "expressions": {path: text for path, text in obj.ExpressionEngine},
        "units": _UNITS,
        **summary,
    }


# ---------------------------------------------------------------------------
# Tool handlers


def _list_documents(arguments: dict) -> dict:
    import FreeCAD

    documents = [_describe(document) for document in FreeCAD.listDocuments().values()]
    return {"documents": documents, "active_document": _active_name()}


def _create_document(arguments: dict) -> dict:
    import FreeCAD

    options = {"label": arguments["label"]} if "label" in arguments else {}
    document = FreeCAD.newDocument(arguments.get("name", "Unnamed"), **options)
    FreeCAD.setActiveDocument(document.Name)
    agents.current().document = document.Name
    agents.team.record(agents.current(), document.Name, "create_document")
    return _describe(document)


def _open_document(arguments: dict) -> dict:
    import FreeCAD

    target = guards.resolve_workspace_path(arguments["path"])
    if not target.is_file():
        raise GuardError("FILE_NOT_FOUND", f"{target} does not exist or is not a file")
    for document in FreeCAD.listDocuments().values():
        if (
            document.FileName
            and not document.Partial
            and Path(document.FileName).resolve() == target
        ):
            FreeCAD.setActiveDocument(document.Name)
            agents.current().document = document.Name
            return {**_describe(document), "already_open": True, "opened_documents": []}

    guards.check_document_archive(target)
    before = set(FreeCAD.listDocuments())
    try:
        document = FreeCAD.openDocument(str(target))
    except Exception as error:
        for name in set(FreeCAD.listDocuments()) - before:
            FreeCAD.closeDocument(name)
        raise GuardError("OPEN_FAILED", f"{target} could not be opened: {error}") from error
    agents.current().document = document.Name
    agents.team.record(agents.current(), document.Name, "open_document")
    return {
        **_describe(document),
        "already_open": False,
        # Linked documents are opened with it.
        "opened_documents": sorted(set(FreeCAD.listDocuments()) - before),
        "invalid_objects": guards.invalid_objects(document),
    }


def _save_document(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    target = guards.publish_document(
        document, arguments.get("path"), overwrite=arguments.get("overwrite", False)
    )
    return {**_describe(document), "saved_to": str(target)}


def _close_document(arguments: dict) -> dict:
    import FreeCAD

    document = get_document(arguments.get("document"))
    gui_document = _gui_document(document)
    if gui_document and gui_document.Modified and not arguments.get("discard_changes", False):
        raise GuardError(
            "UNSAVED_CHANGES",
            f"{document.Name} has unsaved changes; save it or pass discard_changes=true",
        )
    name = document.Name
    FreeCAD.closeDocument(name)
    agents.team.record(agents.current(), name, "close_document")
    return {"closed": name, "active_document": _active_name()}


def _set_active_document(arguments: dict) -> dict:
    import FreeCAD

    document = get_document(arguments["document"])
    FreeCAD.setActiveDocument(document.Name)
    return _describe(document)


def _recompute_document(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    guards.require_no_transaction(document)
    summary = guards.recompute_and_inspect(
        document, invalid_before=guards.invalid_objects(document)
    )
    return {"document": document.Name, **summary, **guards.history_counts(document)}


def _step_history(arguments: dict, redo: bool) -> dict:
    document = get_document(arguments.get("document"))
    guards.require_no_transaction(document)
    verb = "redo" if redo else "undo"
    # FreeCAD must not be asked to redo with an empty history.
    if not (document.RedoCount if redo else document.UndoCount):
        raise GuardError(f"NOTHING_TO_{verb.upper()}", f"there is nothing to {verb}")
    step = (document.RedoNames if redo else document.UndoNames)[0]
    owner = agents.step_owner(step)
    if owner not in (None, agents.current().name) and not arguments.get("of_others", False):
        raise GuardError(
            "STEP_OF_ANOTHER_AGENT",
            f"the step to {verb} was made by {owner}; ask them, or pass of_others=true if the "
            "user wants it",
            {"agent": owner, "transaction": step},
        )
    if redo:
        document.redo()
    else:
        document.undo()
    agents.team.record(agents.current(), document.Name, f"{verb} of {step}")
    return {
        "document": document.Name,
        "operation": verb,
        "transaction": step,
        "object_count": len(document.Objects),
        **guards.history_counts(document),
    }


def _undo(arguments: dict) -> dict:
    return _step_history(arguments, redo=False)


def _redo(arguments: dict) -> dict:
    return _step_history(arguments, redo=True)


def _get_server_status(arguments: dict) -> dict:
    import FreeCAD

    from mcpserver import dispatcher, lifecycle

    modules = {}
    for name in _OPTIONAL_MODULES:
        try:
            modules[name] = importlib.util.find_spec(name) is not None
        except (ImportError, ValueError):
            modules[name] = False
    try:
        workspace = config.load_settings().allowed_workspace or None
    except config.ConfigError:
        workspace = None
    you = agents.current().name
    present = [
        {"name": agent.name, "you": agent.name == you, "doing": agent.tool}
        for agent in agents.team.present()
    ]
    return {
        "agents": present,
        "server": lifecycle.MCPServerManager.instance().status(),
        "gui": bool(FreeCAD.GuiUp),
        # True while a task dialog or edit mode keeps changes from running.
        "busy": dispatcher._gui_is_busy(None),
        "active_document": _active_name(),
        "document_count": len(FreeCAD.listDocuments()),
        "workspace": workspace,
        "modules": modules,
        "units": _UNITS,
    }


def _dependents(obj) -> list:
    """Return the objects that link to ``obj``, in this or another document."""
    found = {(other.Document.Name, other.Name): other for other in obj.InList if other != obj}
    return [found[key] for key in sorted(found)]


def _delete_object(arguments: dict) -> dict:
    import FreeCAD

    document = get_document(arguments.get("document"))
    obj = get_object(document, arguments["name"])
    name = obj.Name
    dependents = _dependents(obj)
    before = [
        {"document": other.Document.Name, "name": other.Name, "type": other.TypeId}
        for other in dependents
    ]
    if before and not arguments.get("force", False):
        raise GuardError(
            "HAS_DEPENDENTS",
            f"other objects depend on {name}; pass force=true to delete it anyway",
            {"dependents": before},
        )
    # Forced deletion may break what depends on the object, directly or not.
    tolerated = {other.Name for other in obj.InListRecursive if other.Document == document}
    names_before = {other.Name for other in document.Objects}

    def mutate() -> None:
        document.removeObject(name)
        if document.getObject(name) is not None:
            raise GuardError("DELETE_REFUSED", f"FreeCAD did not delete {name}")

    _, summary = guards.transacted_mutation(
        document,
        "delete_object",
        mutate,
        allow_clear_redo=arguments.get("allow_clear_redo", False),
        tolerated=tolerated,
    )

    after = []
    for entry in before:
        owner = FreeCAD.listDocuments().get(entry["document"])
        other = owner.getObject(entry["name"]) if owner else None
        if other is not None:
            invalid = "Invalid" in other.State
            status = other.getStatusString() if invalid else None
            after.append({**entry, "invalid": invalid, "status": status})
    return {
        "document": document.Name,
        "deleted": name,
        "removed_objects": sorted(names_before - {other.Name for other in document.Objects}),
        "dependents_before": before,
        "dependents_after": after,
        **summary,
    }


def _set_expression(arguments: dict) -> dict:
    return bind_expression(
        get_document(arguments.get("document")),
        arguments["object"],
        arguments["property"],
        arguments["expression"],
        allow_clear_redo=arguments.get("allow_clear_redo", False),
    )


def _require_gui():
    import FreeCAD

    if not FreeCAD.GuiUp:
        raise GuardError("GUI_UNAVAILABLE", "workbenches need the FreeCAD graphical interface")
    import FreeCADGui

    return FreeCADGui


def _list_workbenches(arguments: dict) -> dict:
    gui = _require_gui()
    workbenches = [
        {"name": name, "title": str(getattr(workbench, "MenuText", name))}
        for name, workbench in sorted(gui.listWorkbenches().items())
    ]
    return {"workbenches": workbenches, "active_workbench": gui.activeWorkbench().name()}


def _activate_workbench(arguments: dict) -> dict:
    gui = _require_gui()
    name = arguments["name"]
    if name not in gui.listWorkbenches():
        raise GuardError("WORKBENCH_NOT_FOUND", f"there is no workbench named {name}")
    try:
        gui.activateWorkbench(name)
    except Exception as error:
        raise GuardError("ACTIVATION_FAILED", f"{name} could not be activated: {error}") from error
    return {"active_workbench": gui.activeWorkbench().name()}


# ---------------------------------------------------------------------------
# Registration


def _string(description: str) -> dict:
    return {"type": "string", "minLength": 1, "description": description}


def _flag(description: str) -> dict:
    return {"type": "boolean", "default": False, "description": description}


_DOCUMENT = _string("Internal name of the document. Defaults to the active document.")
_ALLOW_CLEAR_REDO = _flag(
    "Allow the change although it discards the redo history. The history is lost even if the "
    "change then fails and is rolled back."
)
_OF_OTHERS = _flag("Allow it although another agent made that step.")


def _schema(properties: dict | None = None, required: tuple[str, ...] = ()) -> dict:
    return {
        "type": "object",
        "properties": properties or {},
        "required": list(required),
        "additionalProperties": False,
    }


# (name, handler, mutates, description, input schema)
_TOOLS = (
    ("list_documents", _list_documents, False, "List the open documents.", _schema()),
    (
        "create_document",
        _create_document,
        True,
        "Create an empty document and make it active.",
        _schema(
            {
                "name": _string("Wanted internal name; FreeCAD may change it to keep it unique."),
                "label": _string("Display name."),
            }
        ),
    ),
    (
        "open_document",
        _open_document,
        True,
        "Open a .FCStd file of the allowed workspace. Files with Python objects, or with links "
        "that leave the workspace, are refused.",
        _schema({"path": _string("Absolute, or relative to the workspace.")}, ("path",)),
    ),
    (
        "save_document",
        _save_document,
        True,
        "Save a document inside the allowed workspace. Without a path it is saved to its own file.",
        _schema(
            {
                "document": _DOCUMENT,
                "path": _string(
                    "Save under this name, absolute or relative to the workspace. The .FCStd "
                    "extension is added if missing."
                ),
                "overwrite": _flag("Replace another file that already has this name."),
            }
        ),
    ),
    (
        "close_document",
        _close_document,
        True,
        "Close a document. Its undo history is lost.",
        _schema(
            {
                "document": _DOCUMENT,
                "discard_changes": _flag("Close although there are unsaved changes."),
            }
        ),
    ),
    (
        "set_active_document",
        _set_active_document,
        True,
        "Make an open document the active one.",
        _schema({"document": _string("Internal name of the document.")}, ("document",)),
    ),
    (
        "recompute_document",
        _recompute_document,
        True,
        "Recompute a document and report the objects that fail.",
        _schema({"document": _DOCUMENT}),
    ),
    (
        "undo",
        _undo,
        True,
        "Undo the last transaction.",
        _schema({"document": _DOCUMENT, "of_others": _OF_OTHERS}),
    ),
    (
        "redo",
        _redo,
        True,
        "Redo the last undone transaction.",
        _schema({"document": _DOCUMENT, "of_others": _OF_OTHERS}),
    ),
    (
        "get_server_status",
        _get_server_status,
        False,
        "State of the server and of FreeCAD: the agents at work, active document, whether the "
        "user is busy editing, and the available modules.",
        _schema(),
    ),
    (
        "delete_object",
        _delete_object,
        True,
        "Delete one object. Refused if other objects depend on it, unless forced.",
        _schema(
            {
                "document": _DOCUMENT,
                "name": _string("Internal name of the object."),
                "force": _flag(
                    "Delete although other objects depend on it. They stay, possibly broken. "
                    "Undo may not restore links held by other documents."
                ),
                "allow_clear_redo": _ALLOW_CLEAR_REDO,
            },
            ("name",),
        ),
    ),
    (
        "set_expression",
        _set_expression,
        True,
        "Drive a property by an expression, or remove the expression. Lengths are in mm, angles "
        "in deg.",
        _schema(
            {
                "document": _DOCUMENT,
                "object": _string("Internal name of the object."),
                "property": _string("Property path, such as Length or Placement.Base.x."),
                "expression": {
                    "type": ["string", "null"],
                    "description": "The expression, such as VarSet.Width / 2. Null removes it.",
                },
                "allow_clear_redo": _ALLOW_CLEAR_REDO,
            },
            ("object", "property", "expression"),
        ),
    ),
    (
        "list_workbenches",
        _list_workbenches,
        False,
        "List the workbenches. Needs the graphical interface.",
        _schema(),
    ),
    (
        "activate_workbench",
        _activate_workbench,
        True,
        "Switch to a workbench. Needs the graphical interface.",
        _schema({"name": _string("Workbench name, as list_workbenches returns it.")}, ("name",)),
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
