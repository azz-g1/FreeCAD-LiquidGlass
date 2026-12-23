# SPDX-License-Identifier: LGPL-2.1-or-later

"""MCP tools for the Spreadsheet workbench.

A cell holds what a user would type: a number, a quantity such as ``60 mm``, text, or
a formula that starts with ``=``. A name (alias) makes a cell usable in expressions
as ``Sheet.name``, see ``set_expression``.
"""

import re

import Spreadsheet  # noqa: F401  -- registers Spreadsheet::Sheet

from mcpserver import guards, protocol
from mcpserver.guards import GuardError
from mcpserver.tools_document import get_document, get_object
from mcpserver.tools_inspect import _json_value
from mcpserver.tools_part import (
    _ALLOW_CLEAR_REDO,
    _DOCUMENT,
    _LABEL,
    _NAME,
    _choice,
    _mutate,
    _schema,
    _string,
)

_CELL = re.compile(r"([A-Z]{1,2})([1-9][0-9]{0,4})")
_STYLES = ("bold", "italic", "underline")
_ALIGNMENTS = ("left", "center", "right")
_MAX_CELLS = 2000


def _sheet(document, name: str):
    obj = get_object(document, name)
    if not obj.isDerivedFrom("Spreadsheet::Sheet"):
        raise GuardError("NOT_A_SPREADSHEET", f"{obj.Name} is not a spreadsheet")
    return obj


def _position(address: str) -> tuple[int, int]:
    """Return ``(column, row)`` of a cell address, both counted from 1."""
    match = _CELL.fullmatch(address)
    if not match:
        raise GuardError("INVALID_ARGUMENT", f"{address!r} is not a cell such as B3")
    column = 0
    for letter in match.group(1):
        column = 26 * column + ord(letter) - 64
    return column, int(match.group(2))


def _address(column: int, row: int) -> str:
    letters = ""
    while column:
        column, rest = divmod(column - 1, 26)
        letters = chr(65 + rest) + letters
    return f"{letters}{row}"


def _error_of(sheet, address: str) -> str | None:
    """Return why the formula of a cell failed. Text can start with ERR as well."""
    if not sheet.getContents(address).startswith("="):
        return None
    try:
        value = sheet.get(address)
    except ValueError:
        return "the formula was not understood"
    return value if isinstance(value, str) and value.startswith("ERR:") else None


def _cell_info(sheet, address: str) -> dict:
    error = _error_of(sheet, address)
    info = {"cell": address, "content": sheet.getContents(address), "value": None}
    if error is None:
        try:
            info["value"] = _json_value(sheet.get(address))
        except ValueError:
            pass  # a cell with only a style
    else:
        info["error"] = error
    alias = sheet.getAlias(address)
    if alias:
        info["alias"] = alias
    return info


def _wanted_cells(arguments: dict) -> list[dict]:
    """Return one description for each cell that is written."""
    cells = [dict(cell) for cell in arguments.get("cells", [])]
    table = arguments.get("table")
    if table is not None:
        left, top = _position(table.get("start", "A1"))
        cells += [
            {"cell": _address(left + column, top + row), "value": value}
            for row, values in enumerate(table["rows"])
            for column, value in enumerate(values)
        ]
    if len(cells) > _MAX_CELLS:
        raise GuardError("INVALID_ARGUMENT", f"at most {_MAX_CELLS} cells can be written at once")
    addresses = [cell["cell"] for cell in cells]
    for address in addresses:
        _position(address)
    if len(set(addresses)) != len(addresses):
        raise GuardError("INVALID_ARGUMENT", "a cell is given twice")
    return cells


def _write(sheet, cell: dict) -> None:
    address = cell["cell"]
    try:
        if "value" in cell:
            value = cell["value"]
            text = "" if value is None else str(value)
            sheet.set(address, text)
            # A formula that FreeCAD cannot read becomes text without a word.
            if text.startswith("=") and not sheet.getContents(address).startswith("="):
                raise ValueError(f"the formula {text!r} cannot be read")
        if "alias" in cell:
            sheet.setAlias(address, cell["alias"] or None)
        if "unit" in cell:
            sheet.setDisplayUnit(address, cell["unit"])
        if "style" in cell:
            sheet.setStyle(address, set(cell["style"]))
        if "alignment" in cell:
            sheet.setAlignment(address, cell["alignment"])
        if "background" in cell:
            sheet.setBackground(address, tuple(float(part) for part in cell["background"]))
    except Exception as error:
        raise GuardError("INVALID_CELL", f"{address}: {error}") from error


def _spreadsheet_write(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    name = arguments.get("spreadsheet")
    sheet = _sheet(document, name) if name else None
    if sheet is not None and "name" in arguments:
        raise GuardError("INVALID_ARGUMENT", "name is only for a new spreadsheet")
    cells = _wanted_cells(arguments)
    widths = arguments.get("column_widths", {})
    for column in widths:
        _position(f"{column}1")

    def change():
        target = sheet or document.addObject(
            "Spreadsheet::Sheet", arguments.get("name", "Spreadsheet")
        )
        if "label" in arguments:
            target.Label = arguments["label"]
        for cell in cells:
            _write(target, cell)
        for column, width in widths.items():
            target.setColumnWidth(column, width)
        document.recompute()
        failed = {
            address: error
            for address in target.getNonEmptyCells()
            if (error := _error_of(target, address)) is not None
        }
        # One that was wrong before and is not written here does not matter.
        written = {cell["cell"] for cell in cells}
        failed = {key: text for key, text in failed.items() if key in written}
        if failed:
            address, error = next(iter(failed.items()))
            raise GuardError("CELL_ERROR", f"{address}: {error}", {"cells": failed})
        return target

    target, summary = _mutate(arguments, document, "spreadsheet_write", change)
    return {
        "document": document.Name,
        "spreadsheet": target.Name,
        "label": target.Label,
        "cells": [_cell_info(target, cell["cell"]) for cell in cells],
        **summary,
    }


def _spreadsheet_read(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    sheet = _sheet(document, arguments["spreadsheet"])
    addresses = sheet.getNonEmptyCells()
    if "range" in arguments:
        first, _, last = arguments["range"].partition(":")
        (left, top), (right, bottom) = _position(first), _position(last or first)
        places = {address: _position(address) for address in addresses}
        addresses = [
            address
            for address, (column, row) in places.items()
            if left <= column <= right and top <= row <= bottom
        ]
    addresses.sort(key=lambda address: _position(address)[::-1])
    return {
        "document": document.Name,
        "spreadsheet": sheet.Name,
        "label": sheet.Label,
        "cell_count": len(addresses),
        "truncated": len(addresses) > _MAX_CELLS,
        "cells": [_cell_info(sheet, address) for address in addresses[:_MAX_CELLS]],
    }


# ---------------------------------------------------------------------------
# Registration

_VALUE = {
    "type": ["string", "number", "null"],
    "description": "Number, quantity such as '60 mm', text, or a formula such as '=B1*2'. A "
    "leading ' keeps it text. Null empties the cell.",
}
_CELL_SCHEMA = _schema(
    {
        "cell": _string("Address such as B3."),
        "value": _VALUE,
        "alias": {
            "type": "string",
            "description": "Name for expressions, such as Bore; empty removes it. Names of units "
            "and cells are not allowed.",
        },
        "unit": _string("Unit in which the value is shown, such as mm."),
        "style": {
            "type": "array",
            "items": _choice(_STYLES, "Style of the text."),
            "uniqueItems": True,
        },
        "alignment": _choice(_ALIGNMENTS, "Horizontal place of the text."),
        "background": {
            "type": "array",
            "items": {"type": "number", "minimum": 0, "maximum": 1},
            "minItems": 3,
            "maxItems": 3,
            "description": "[red, green, blue], each from 0 to 1.",
        },
    },
    ("cell",),
)

_TOOLS = (
    (
        "spreadsheet_write",
        _spreadsheet_write,
        True,
        "Write cells of a spreadsheet, or of a new one if none is named. Give a cell that drives "
        "the model an alias and bind dimensions to it with set_expression, such as Sheet.Bore. A "
        "formula with an error is refused and nothing is written.",
        _schema(
            {
                "document": _DOCUMENT,
                "spreadsheet": _string("Internal name of an existing spreadsheet."),
                "name": _NAME,
                "label": _LABEL,
                "cells": {"type": "array", "items": _CELL_SCHEMA, "minItems": 1},
                "table": {
                    **_schema(
                        {
                            "start": _string("Upper left cell; A1 if not given."),
                            "rows": {
                                "type": "array",
                                "items": {"type": "array", "items": _VALUE},
                                "minItems": 1,
                            },
                        },
                        ("rows",),
                    ),
                    "description": "Many values at once, row by row.",
                },
                "column_widths": {
                    "type": "object",
                    "additionalProperties": {"type": "integer", "minimum": 10, "maximum": 2000},
                    "description": 'Widths in pixels, such as {"A": 150}.',
                },
                "allow_clear_redo": _ALLOW_CLEAR_REDO,
            }
        ),
    ),
    (
        "spreadsheet_read",
        _spreadsheet_read,
        False,
        "Read the cells of a spreadsheet that are not empty: what was typed, the value, the alias "
        "and errors.",
        _schema(
            {
                "document": _DOCUMENT,
                "spreadsheet": _string("Internal name of the spreadsheet."),
                "range": _string("Only these cells, such as A1:C20."),
            },
            ("spreadsheet",),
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
