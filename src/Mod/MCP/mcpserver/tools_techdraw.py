# SPDX-License-Identifier: LGPL-2.1-or-later

"""MCP tools for the TechDraw workbench: drawing pages, views, dimensions and export.

Places on a page are in mm from its lower left corner, and scales are such as 0.5 for
1:2. The edges and vertices of a view are numbered from 0 in view coordinates: mm of the
model, X to the right and Y up. The origin is the middle of the model.

Projection
    With its interface, FreeCAD computes the lines of a view in other threads. A tool
    waits for them, so its result has the lines and the next one can refer to them.
"""

import math
import os
import re
import tempfile
import time
from pathlib import Path

import FreeCAD
import TechDraw

from mcpserver import guards, protocol
from mcpserver.guards import GuardError
from mcpserver.tools_document import get_document, get_object
from mcpserver.tools_io import _publish, _resolved_shape
from mcpserver.tools_part import (
    _ALLOW_CLEAR_REDO,
    _DOCUMENT,
    _LABEL,
    _NAME,
    _choice,
    _direction,
    _flag,
    _mutate,
    _names,
    _schema,
    _shaped,
    _string,
    _triple,
    _vector,
)
from mcpserver.tools_view import capture_handler

_UNITS = {"length": "mm", "angle": "deg"}
_PAPERS = ("A4", "A3", "A2", "A1", "A0", "ANSIA", "ANSIB", "ANSIC", "ANSID", "ANSIE")
_BLANK = ("A4", "A3", "A2", "A1", "A0", "ANSIA", "ANSIB")
_ANGLES = {"first": "First angle", "third": "Third angle"}
_PROJECTIONS = (
    "Front",
    "Top",
    "Right",
    "Left",
    "Rear",
    "Bottom",
    "FrontTopLeft",
    "FrontTopRight",
    "FrontBottomLeft",
    "FrontBottomRight",
)
# The scales of ISO 5455, from the largest.
_SCALES = tuple(
    scale * power for power in (10, 1, 0.1, 0.01, 0.001) for scale in (5.0, 2.0, 1.0)
)
_MARGIN = 20.0  # of a page, for the frame
_TITLE_BLOCK = 45.0
_GAPS = (20.0, 5.0)  # between views, with and without place for dimensions
_STEP = 5.0
_CAPTION_LINE = 13.0
_MARK = 12.0  # arrows and letters of a cut
_TEXT = (18.0, 8.0)  # of a dimension
_WAIT_SECONDS = 25.0
_MAX_LINES = 600

# type: how many edges or vertices it refers to
_DIMENSIONS = {
    "Distance": ((1, 0), (2, 0), (0, 2), (1, 1)),
    "DistanceX": ((1, 0), (2, 0), (0, 2), (1, 1)),
    "DistanceY": ((1, 0), (2, 0), (0, 2), (1, 1)),
    "Radius": ((1, 0),),
    "Diameter": ((1, 0),),
    "Angle": ((2, 0),),
    "Angle3Pt": ((0, 3),),
}
_REFERENCE = re.compile(r"(Edge|Vertex)(\d+)")
_SECTION_LETTER = re.compile(r"[A-Z][A-Z0-9]?")


# ---------------------------------------------------------------------------
# Pages and views


def _page(document, name: str):
    obj = get_object(document, name)
    if not obj.isDerivedFrom("TechDraw::DrawPage"):
        raise GuardError("NOT_A_PAGE", f"{obj.Name} is not a drawing page")
    return obj


def _view(document, name: str):
    obj = get_object(document, name)
    if not obj.isDerivedFrom("TechDraw::DrawViewPart"):
        raise GuardError("NOT_A_VIEW", f"{obj.Name} is not a view of a part on a page")
    if obj.findParentPage() is None:
        raise GuardError("NOT_A_VIEW", f"{obj.Name} is not on a page")
    return obj


def _views(page) -> list:
    # getAllViews gives a dimension without the methods of a dimension.
    return [page.Document.getObject(view.Name) for view in page.getAllViews()]


def _part_views(page) -> list:
    return [view for view in _views(page) if view.isDerivedFrom("TechDraw::DrawViewPart")]


def _wait_for(views: list) -> None:
    """Let FreeCAD finish the lines of ``views``, or raise."""
    from PySide6 import QtCore

    pool = QtCore.QThreadPool.globalInstance()
    ends = time.monotonic() + _WAIT_SECONDS
    loop = QtCore.QEventLoop()
    idle = 0
    # One computation can start the next, so it must be quiet more than once.
    while idle < 3:
        busy = pool.activeThreadCount() > 0
        if busy:
            pool.waitForDone(200)
        loop.processEvents(QtCore.QEventLoop.ExcludeUserInputEvents)
        idle = 0 if busy else idle + 1
        if time.monotonic() > ends:
            raise GuardError("PROJECTION_TIMEOUT", "the lines of the view take too long")
    empty = [view.Name for view in views if not view.getVisibleEdges()]
    if empty:
        raise GuardError("EMPTY_VIEW", f"{', '.join(empty)} shows nothing")


def _bounds(view) -> tuple[float, float, float, float]:
    """Return left, bottom, right and top of the lines in view coordinates."""
    box = FreeCAD.BoundBox()
    for edge in view.getVisibleEdges(True):
        box.add(edge.BoundBox)
    scale = view.getScale()
    return box.XMin / scale, box.YMin / scale, box.XMax / scale, box.YMax / scale


def _place(view) -> tuple[float, float]:
    """Return where the origin of a view is on its page."""
    x, y = view.X.Value, view.Y.Value
    for parent in view.InList:
        if parent.isDerivedFrom("TechDraw::DrawProjGroup") and view in parent.Views:
            return x + parent.X.Value, y + parent.Y.Value
    return x, y


def _box_on_page(view) -> list[float]:
    x, y = _place(view)
    scale = view.getScale()
    left, bottom, right, top = _bounds(view)
    return [x + left * scale, y + bottom * scale, x + right * scale, y + top * scale]


def _union(boxes: list) -> list[float]:
    return [
        min(box[0] for box in boxes),
        min(box[1] for box in boxes),
        max(box[2] for box in boxes),
        max(box[3] for box in boxes),
    ]


def _dimensions_of(others: list, view) -> list:
    return [
        obj
        for obj in others
        if obj.isDerivedFrom("TechDraw::DrawViewDimension")
        and any(reference[0] == view for reference in obj.References2D)
    ]


def _room_on_page(view) -> list[float]:
    """Return what a view needs: its lines, caption, dimensions and marks of cuts."""
    boxes = [_box_on_page(view)]
    left, bottom, right, top = boxes[0]
    # A detail always has its letter and scale below it.
    lines = 2 if view.isDerivedFrom("TechDraw::DrawViewDetail") else 0
    lines = max(lines, len(view.Caption.splitlines()))
    boxes.append([left, bottom - _CAPTION_LINE * lines, right, top])
    others = _views(view.findParentPage())
    if any(
        other.isDerivedFrom("TechDraw::DrawViewSection") and other.BaseView == view
        for other in others
    ):
        boxes.append([left - _MARK, bottom - _MARK, right + _MARK, top + _MARK])
    x, y = _place(view)
    for dimension in _dimensions_of(others, view):
        middle_x, middle_y = x + dimension.X.Value, y + dimension.Y.Value
        half = _TEXT[0] / 2, _TEXT[1] / 2
        boxes.append(
            [middle_x - half[0], middle_y - half[1], middle_x + half[0], middle_y + half[1]]
        )
    return _union(boxes)


def _describe_view(view) -> dict:
    left, bottom, right, top = _bounds(view)
    info = {
        "view": view.Name,
        "label": view.Label,
        "kind": view.TypeId.rpartition("::")[2],
        "scale": view.getScale(),
        "origin_on_page": list(_place(view)),
        "box_on_page": _box_on_page(view),
        "size": [right - left, top - bottom],
        "direction": list(view.Direction),
    }
    if view.isDerivedFrom("TechDraw::DrawProjGroupItem"):
        info["projection"] = view.Type
    return info


def _layout_problems(page, views: list) -> list[str]:
    """Name what a reader of the drawing would see at once."""
    problems = []
    boxes = {view.Name: _room_on_page(view) for view in views}
    for name, (left, bottom, right, top) in boxes.items():
        if left < 0 or bottom < 0 or right > page.PageWidth or top > page.PageHeight:
            problems.append(f"{name} is partly outside of the page")
    names = list(boxes)
    for index, first in enumerate(names):
        for second in names[index + 1 :]:
            a, b = boxes[first], boxes[second]
            if a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]:
                problems.append(f"{first} and {second} overlap")
    return problems


def _line_info(index: int, edge, hidden: bool) -> dict:
    curve = edge.Curve
    kind = curve.TypeId.rpartition("Geom")[2]
    info = {"edge": f"Edge{index}", "type": kind}
    if hidden:
        info["hidden"] = True
    if kind == "Circle":
        info["center"] = [round(curve.Center.x, 6), round(curve.Center.y, 6)]
        info["radius"] = round(curve.Radius, 6)
        info["closed"] = edge.isClosed()
    if kind != "Circle" or not edge.isClosed():
        info["points"] = [[round(v.X, 6), round(v.Y, 6)] for v in edge.Vertexes]
    return info


def _lines(view) -> tuple[list, list]:
    """Return the numbered edges and vertices of a view."""
    visible, total = len(view.getVisibleEdges()), 0
    total = visible + len(view.getHiddenEdges())
    edges = [
        _line_info(index, view.getEdgeByIndex(index), index >= visible)
        for index in range(min(total, _MAX_LINES))
    ]
    vertices = []
    for index in range(_MAX_LINES):
        try:
            vertex = view.getVertexByIndex(index)
        except ValueError:
            break
        vertices.append(
            {"vertex": f"Vertex{index}", "point": [round(vertex.X, 6), round(vertex.Y, 6)]}
        )
    return edges, vertices


# ---------------------------------------------------------------------------
# Making pages and views


def _template(paper: str, landscape: bool, blank: bool) -> Path:
    way = "landscape" if landscape else "portrait"
    if blank:
        if paper not in _BLANK:
            raise GuardError("INVALID_ARGUMENT", f"there is no blank page of size {paper}")
        folder = Path("Blank", paper.replace("ANSI", "AINSI"))
    elif paper.startswith("ANSI"):
        folder = Path("ASME Y14.1", paper[-1])
    else:
        folder = Path("ISO5457", paper)
    directory = Path(FreeCAD.getResourceDir(), "Mod", "TechDraw", "Templates", folder, way)
    found = sorted(directory.glob("*.svg"))
    if not found:
        raise GuardError("TEMPLATE_MISSING", f"FreeCAD has no page {folder}/{way}")
    return found[0]


def _show(page) -> None:
    """Open the page in the window, as a double click on it does."""
    if FreeCAD.GuiUp:
        page.ViewObject.doubleClicked()


def _techdraw_create_page(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    template_file = _template(
        arguments.get("paper", "A3"),
        arguments.get("orientation", "landscape") == "landscape",
        arguments.get("blank", False),
    )
    fields = arguments.get("fields", {})

    def change():
        page = document.addObject("TechDraw::DrawPage", arguments.get("name", "Page"))
        template = document.addObject("TechDraw::DrawSVGTemplate", "Template")
        template.Template = str(template_file)
        page.Template = template
        page.ProjectionType = _ANGLES[arguments.get("projection", "first")]
        if "label" in arguments:
            page.Label = arguments["label"]
        known = dict(template.EditableTexts)
        unknown = sorted(set(fields) - set(known))
        if unknown:
            raise GuardError(
                "UNKNOWN_FIELD",
                f"the page has no field {unknown[0]!r}; it has: {', '.join(sorted(known))}",
            )
        # The template comes with examples, such as a material. They are not true here.
        template.EditableTexts = {name: fields.get(name, "") for name in known}
        return page

    page, summary = _mutate(arguments, document, "techdraw_create_page", change)
    _show(page)
    notes = []
    if page.ProjectionType == _ANGLES["third"] and template_file.parts[-4] == "ISO5457":
        notes.append("the title block of this page shows the symbol of the first angle projection")
    return {
        "document": document.Name,
        "page": page.Name,
        "size": [page.PageWidth, page.PageHeight],
        "projection": page.ProjectionType,
        "fields": dict(page.Template.EditableTexts),
        "notes": notes,
        "units": _UNITS,
        **summary,
    }


def _x_direction(direction) -> object:
    """Return what is to the right in a view from ``direction``, with Z or Y up."""
    up = FreeCAD.Vector(0, 0, 1)
    if up.cross(direction).Length < 1e-6 * direction.Length:
        up = FreeCAD.Vector(0, 1, 0)
    return up.cross(direction).normalize()


def _free_area(page) -> tuple[float, float, float, float]:
    """Return left, bottom, width and height of the page inside frame and title block."""
    bottom = _MARGIN + (_TITLE_BLOCK if page.Template.EditableTexts else 0.0)
    width, height = page.PageWidth, page.PageHeight
    return _MARGIN, bottom, width - 2 * _MARGIN, height - bottom - _MARGIN


def _fitting_scale(page, width: float, height: float, space: float, taken: list) -> float:
    """Return the largest standard scale with which the views fit the page beside others."""
    _left, _bottom, free_width, free_height = _free_area(page)
    fitting = [
        scale
        for scale in _SCALES
        if width * scale + space <= free_width and height * scale + space <= free_height
    ]
    for scale in fitting if taken else ():
        size = width * scale + space, height * scale + space
        if _free_place(page, size, taken, (0, 0), _GAPS[0]):
            return scale
    return fitting[0] if fitting else _SCALES[-1]


def _set_scale(view, scale: float) -> None:
    view.ScaleType = "Custom"
    view.Scale = scale


def _places(first: float, last: float, wish: float) -> list[float]:
    places = [first + index * _STEP for index in range(int((last - first) // _STEP) + 1)]
    return [*places, wish] if first <= wish <= last else places


def _free_place(page, size: tuple, taken: list, wish: tuple, gap: float) -> tuple | None:
    """Return the middle of a free place near ``wish``, best straight beside it."""
    left, bottom, width, height = _free_area(page)
    if size[0] > width or size[1] > height:
        return None
    half_x, half_y = size[0] / 2, size[1] / 2
    best = None
    columns = _places(left + half_x, left + width - half_x, wish[0])
    rows = _places(bottom + half_y, bottom + height - half_y, wish[1])
    for x in columns:
        for y in rows:
            if any(
                x - half_x < box[2] + gap
                and box[0] - gap < x + half_x
                and y - half_y < box[3] + gap
                and box[1] - gap < y + half_y
                for box in taken
            ):
                continue
            aside, above = abs(x - wish[0]), abs(y - wish[1])
            cost = math.hypot(aside, above) + 2 * min(aside, above)
            if best is None or cost < best[0]:
                best = cost, (x, y)
    return best[1] if best else None


def _arrange(page, movable, views: list, others: list, arguments: dict, beside=None) -> None:
    """Move new views to the wanted place, or to a free one, by the middle of their lines."""
    box = _union([_box_on_page(view) for view in views])
    middle = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
    if "position" in arguments:
        goal = arguments["position"]
    else:
        left, bottom, width, height = _free_area(page)
        goal = left + width / 2, bottom + height / 2
        if others:
            # A caption takes room, but it is the lines that are put straight beside others.
            room = _union([_room_on_page(view) for view in views])
            size, lower = (room[2] - room[0], room[3] - room[1]), (box[1] - room[1]) / 2
            taken = [_room_on_page(view) for view in others]
            if beside is not None:
                base = _box_on_page(beside)
                goal = (base[0] + base[2]) / 2, (base[1] + base[3]) / 2
            wish = goal[0], goal[1] - lower
            places = (_free_place(page, size, taken, wish, gap) for gap in _GAPS)
            x, y = next(filter(None, places), wish)
            goal = x, y + lower
    movable.X = movable.X.Value + float(goal[0]) - middle[0]
    movable.Y = movable.Y.Value + float(goal[1]) - middle[1]
    page.Document.recompute()
    _wait_for(views)


def _grid_size(kinds: list, size, spacing: float) -> tuple[float, float, float]:
    """Return width and height of a projection group at scale 1, and its fixed space."""
    x, y, z = size
    columns = {"Left": y, "Right": y, "Rear": x}
    width = x + sum(columns.get(kind, 0.0) for kind in kinds)
    height = z + sum(y for kind in kinds if kind in ("Top", "Bottom"))
    if any(kind.startswith("Front") and kind != "Front" for kind in kinds):
        width, height = max(width, x + 2 * (x + y) * 0.71), height + 2 * (x + y + z) * 0.6
    return width, height, spacing * (len(kinds) + 1)


def _techdraw_add_views(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    page = _page(document, arguments["page"])
    sources = [_shaped(document, name) for name in arguments["objects"]]
    kinds = arguments.get("projections")
    if kinds and "direction" in arguments:
        raise GuardError("INVALID_ARGUMENT", "pass either projections or direction")
    if kinds and "Front" not in kinds:
        raise GuardError("INVALID_ARGUMENT", "projections must include Front")
    kinds = kinds or (None if "direction" in arguments else ["Front", "Top", "Right"])
    direction = _direction(arguments.get("direction", (0, -1, 0)), "direction")
    front = _direction(arguments.get("front", (0, -1, 0)), "front")
    spacing = float(arguments.get("spacing", 15.0))
    hidden = arguments.get("hidden_lines", False)
    others = _part_views(page)

    def change():
        if kinds is None:
            view = document.addObject("TechDraw::DrawViewPart", arguments.get("name", "View"))
            page.addView(view)
            view.Source = sources
            view.Direction = direction
            view.XDirection = _x_direction(direction)
            top, views = view, [view]
        else:
            top = document.addObject("TechDraw::DrawProjGroup", arguments.get("name", "Views"))
            page.addView(top)
            top.Source = sources
            top.ProjectionType = "Default"
            top.addProjection("Front")
            top.Anchor.Direction = front
            top.Anchor.XDirection = _x_direction(front)
            for kind in kinds:
                if kind != "Front":
                    top.addProjection(kind)
            top.AutoDistribute = True
            top.spacingX = top.spacingY = spacing
            views = list(top.Views)
        for view in views:
            view.HardHidden = hidden
        if "label" in arguments:
            top.Label = arguments["label"]
        scale = arguments.get("scale")
        _set_scale(top, float(scale) if scale else 1.0)
        document.recompute()
        _wait_for(views)
        if not scale:
            if kinds is None:
                left, bottom, right, upper = _bounds(top)
                size = right - left, upper - bottom, 0.0
            else:
                anchor = _bounds(top.Anchor)
                x, z = anchor[2] - anchor[0], anchor[3] - anchor[1]
                box = FreeCAD.BoundBox()
                for source in sources:
                    box.add(_resolved_shape(document, source.Name).shape.BoundBox)
                depth = sum(
                    abs(part) * length
                    for part, length in zip(
                        FreeCAD.Vector(front).normalize(),
                        (box.XLength, box.YLength, box.ZLength),
                    )
                )
                size = _grid_size(kinds, (x, depth, z), spacing)
            taken = [_room_on_page(view) for view in others]
            _set_scale(top, _fitting_scale(page, *size, taken))
            document.recompute()
            _wait_for(views)
        _arrange(page, top, views, others, arguments)
        return top, views

    (top, views), summary = _mutate(arguments, document, "techdraw_add_views", change)
    return {
        "document": document.Name,
        "page": page.Name,
        "group": top.Name if kinds else None,
        "views": [_describe_view(view) for view in views],
        "problems": _layout_problems(page, others + views),
        "units": _UNITS,
        **summary,
    }


def _add_dependent_view(arguments: dict, tool: str, type_id: str, name: str, configure) -> dict:
    """Add a view that is made from another one, such as a section."""
    document = get_document(arguments.get("document"))
    base = _view(document, arguments["view"])
    page = base.findParentPage()
    others = _part_views(page)

    def change():
        view = document.addObject(type_id, arguments.get("name", name))
        page.addView(view)
        view.BaseView = base
        view.Source = base.Source
        _set_scale(view, float(arguments.get("scale", base.getScale())))
        configure(view, base)
        if "label" in arguments:
            view.Label = arguments["label"]
        document.recompute()
        _wait_for([view])
        _arrange(page, view, [view], others, arguments, base)
        return view

    view, summary = _mutate(arguments, document, tool, change)
    return {
        "document": document.Name,
        "page": page.Name,
        **_describe_view(view),
        "problems": _layout_problems(page, [*others, view]),
        "units": _UNITS,
        **summary,
    }


def _cut_center(sources: list, origin, normal) -> object:
    """Return the middle of the parts, moved into the plane of the cut.

    FreeCAD centers the mark of the cut there. Raise if the plane misses the parts: they
    would be shown whole.
    """
    shapes = [_resolved_shape(source.Document, source.Name).shape for source in sources]
    box = FreeCAD.BoundBox()
    for shape in shapes:
        box.add(shape.BoundBox)
    box.enlarge(1e-6)
    if not box.isInside(origin):
        raise GuardError("NOTHING_CUT", "origin is outside of the parts of the view")
    distance = normal.dot(origin)
    if not any(shape.slice(normal, distance) for shape in shapes):
        raise GuardError("NOTHING_CUT", "the cut does not go through a part of the view")
    return box.Center + normal * normal.dot(origin - box.Center)


def _techdraw_add_section(arguments: dict) -> dict:
    normal = _direction(arguments["normal"], "normal").normalize()
    symbol = arguments.get("symbol", "A")
    if not _SECTION_LETTER.fullmatch(symbol):
        raise GuardError("INVALID_ARGUMENT", "symbol must be a letter such as A")

    def configure(view, base) -> None:
        if FreeCAD.Vector(base.Direction).normalize().cross(normal).Length < 1e-6:
            raise GuardError(
                "INVALID_ARGUMENT", "the cut must not be parallel to the view it is marked in"
            )
        view.SectionSymbol = symbol
        view.SectionNormal = normal
        view.Direction = normal
        view.XDirection = _x_direction(normal)
        view.SectionOrigin = _cut_center(base.Source, _vector(arguments["origin"]), normal)
        view.Caption = "SECTION <REF> - <REF>"

    return _add_dependent_view(
        arguments, "techdraw_add_section", "TechDraw::DrawViewSection", "Section", configure
    )


def _techdraw_add_detail(arguments: dict) -> dict:
    def configure(view, base) -> None:
        view.Direction = base.Direction
        view.XDirection = base.XDirection
        view.AnchorPoint = FreeCAD.Vector(*(float(value) for value in arguments["center"]), 0)
        view.Radius = float(arguments["radius"])
        view.Reference = arguments.get("symbol", "B")
        if "scale" not in arguments:
            view.Scale = 2 * base.getScale()

    return _add_dependent_view(
        arguments, "techdraw_add_detail", "TechDraw::DrawViewDetail", "Detail", configure
    )


# ---------------------------------------------------------------------------
# Dimensions and text


def _checked_references(view, kind: str, references: list) -> None:
    counts = {"Edge": 0, "Vertex": 0}
    for reference in references:
        match = _REFERENCE.fullmatch(reference)
        if not match:
            raise GuardError("INVALID_ARGUMENT", f"{reference!r} is not such as Edge0 or Vertex3")
        counts[match.group(1)] += 1
        find = view.getEdgeByIndex if match.group(1) == "Edge" else view.getVertexByIndex
        total = len(view.getVisibleEdges()) + len(view.getHiddenEdges())
        try:
            if match.group(1) == "Edge" and int(match.group(2)) >= total:
                raise ValueError
            shape = find(int(match.group(2)))
        except ValueError:
            raise GuardError(
                "SUBELEMENT_NOT_FOUND", f"{view.Name} has no {reference}; see techdraw_get_info"
            ) from None
        if kind in ("Radius", "Diameter") and shape.Curve.TypeId != "Part::GeomCircle":
            raise GuardError("INVALID_ARGUMENT", f"{reference} is not a circle or an arc")
    if (counts["Edge"], counts["Vertex"]) not in _DIMENSIONS[kind]:
        wanted = " or ".join(
            " and ".join(
                f"{count} {what}"
                for count, what in ((edges, "edge(s)"), (vertices, "vertices"))
                if count
            )
            for edges, vertices in _DIMENSIONS[kind]
        )
        raise GuardError("INVALID_ARGUMENT", f"{kind} needs {wanted}")


def _beside(view, kind: str, references: list, count: int) -> tuple[float, float]:
    """Return a place outside of the lines, in mm on the page from the view's origin."""
    scale = view.getScale()
    left, bottom, right, top = (scale * value for value in _bounds(view))
    points = []
    for reference in references:
        index = int(_REFERENCE.fullmatch(reference).group(2))
        if reference.startswith("Edge"):
            box = view.getEdgeByIndex(index).BoundBox
            points.append((box.Center.x * scale, box.Center.y * scale))
        else:
            vertex = view.getVertexByIndex(index)
            points.append((vertex.X * scale, vertex.Y * scale))
    x = sum(point[0] for point in points) / len(points)
    y = sum(point[1] for point in points) / len(points)
    gap = 10.0 + 8.0 * count
    if kind == "DistanceY":
        return left - gap, y
    if kind in ("Radius", "Diameter"):
        return right + gap, y + 8.0 + 0.2 * (top - bottom)
    if kind == "Distance" and len(points) == 1:
        box = view.getEdgeByIndex(int(_REFERENCE.fullmatch(references[0]).group(2))).BoundBox
        if box.YLength > box.XLength:
            return left - gap, y
    return x, bottom - gap


def _techdraw_add_dimension(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    view = _view(document, arguments["view"])
    page = view.findParentPage()
    kind, references = arguments["type"], arguments["references"]
    _wait_for([view])
    _checked_references(view, kind, references)
    over, under = arguments.get("tolerance_over"), arguments.get("tolerance_under")
    if over is not None and under is not None and under > over:
        raise GuardError("INVALID_ARGUMENT", "tolerance_under is larger than tolerance_over")
    place = arguments.get("position")
    if place is None:
        place = _beside(view, kind, references, len(_dimensions_of(_views(page), view)))

    def change():
        dimension = document.addObject(
            "TechDraw::DrawViewDimension", arguments.get("name", "Dimension")
        )
        page.addView(dimension)
        dimension.Type = kind
        dimension.MeasureType = "Projected"
        dimension.References2D = [(view, reference) for reference in references]
        dimension.X, dimension.Y = (float(value) for value in place)
        if over is not None or under is not None:
            dimension.EqualTolerance = False
            dimension.OverTolerance = float(over or 0.0)
            dimension.UnderTolerance = float(under or 0.0)
        for name, pattern in (("prefix", "{text}{old}"), ("suffix", "{old}{text}")):
            if name in arguments:
                # In a format, % starts a number.
                text = arguments[name].replace("%", "%%")
                dimension.FormatSpec = pattern.format(text=text, old=dimension.FormatSpec)
        document.recompute()
        value = dimension.getRawValue()
        if not math.isfinite(value) or abs(value) < 1e-7:
            raise GuardError("ZERO_DIMENSION", f"{kind} of {', '.join(references)} is zero")
        return dimension

    dimension, summary = _mutate(arguments, document, "techdraw_add_dimension", change)
    return {
        "document": document.Name,
        "page": page.Name,
        "view": view.Name,
        "dimension": dimension.Name,
        "type": kind,
        "value": dimension.getRawValue(),
        "text": dimension.getText(),
        "position": [dimension.X.Value, dimension.Y.Value],
        "units": _UNITS,
        **summary,
    }


def _techdraw_add_text(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    page = _page(document, arguments["page"])

    def change():
        text = document.addObject("TechDraw::DrawViewAnnotation", arguments.get("name", "Text"))
        page.addView(text)
        text.Text = arguments["lines"]
        text.TextSize = float(arguments.get("size", 5.0))
        text.X, text.Y = (float(value) for value in arguments["position"])
        return text

    text, summary = _mutate(arguments, document, "techdraw_add_text", change)
    return {
        "document": document.Name,
        "page": page.Name,
        "text": text.Name,
        "lines": list(text.Text),
        **summary,
    }


# ---------------------------------------------------------------------------
# Reading and export


def _techdraw_get_info(arguments: dict) -> dict:
    document = get_document(arguments.get("document"))
    if ("page" in arguments) == ("view" in arguments):
        raise GuardError("INVALID_ARGUMENT", "pass either page or view")
    if "view" in arguments:
        view = _view(document, arguments["view"])
        _wait_for([view])
        edges, vertices = _lines(view)
        return {
            "document": document.Name,
            "page": view.findParentPage().Name,
            **_describe_view(view),
            "edges": edges,
            "vertices": vertices,
            "truncated": len(edges) == _MAX_LINES or len(vertices) == _MAX_LINES,
            "dimensions": [
                {"dimension": item.Name, "type": item.Type, "text": item.getText()}
                for item in _dimensions_of(_views(view.findParentPage()), view)
            ],
            "units": _UNITS,
        }
    page = _page(document, arguments["page"])
    views = _part_views(page)
    _wait_for(views)
    return {
        "document": document.Name,
        "page": page.Name,
        "size": [page.PageWidth, page.PageHeight],
        "projection": page.ProjectionType,
        "fields": dict(page.Template.EditableTexts) if page.Template else {},
        "views": [_describe_view(view) for view in views],
        "others": [
            {"object": obj.Name, "kind": obj.TypeId.rpartition("::")[2], "label": obj.Label}
            for obj in _views(page)
            if obj not in views
        ],
        "problems": _layout_problems(page, views),
        "units": _UNITS,
    }


def _drawing_module():
    if not FreeCAD.GuiUp:
        raise GuardError("GUI_UNAVAILABLE", "this needs the FreeCAD graphical interface")
    import TechDrawGui

    return TechDrawGui


def _techdraw_export(arguments: dict) -> dict:
    target = guards.resolve_workspace_path(arguments["path"])
    kind = target.suffix.lower()
    if kind not in (".pdf", ".svg", ".dxf"):
        raise GuardError("UNSUPPORTED_FORMAT", "the file must end in .pdf, .svg or .dxf")
    document = get_document(arguments.get("document"))
    page = _page(document, arguments["page"])
    if kind != ".dxf":
        module = _drawing_module()
    _wait_for(_part_views(page))

    def write(temporary: str) -> None:
        if kind == ".dxf":
            TechDraw.writeDXFPage(page, temporary)
        elif kind == ".pdf":
            module.exportPageAsPdf(page, temporary)
        else:
            module.exportPageAsSvg(page, temporary)

    _publish(target, write, arguments.get("overwrite", False))
    return {
        "document": document.Name,
        "page": page.Name,
        "path": str(target),
        "format": kind[1:],
        "byte_size": target.stat().st_size,
    }


def _techdraw_capture(arguments: dict) -> list:
    """Return a picture of the page, made from the SVG that an export would write."""
    module = _drawing_module()
    from PySide6 import QtCore, QtGui, QtSvg

    document = get_document(arguments.get("document"))
    page = _page(document, arguments["page"])
    _wait_for(_part_views(page))
    width = arguments.get("width", 1400)
    height = round(width * page.PageHeight / page.PageWidth)
    with tempfile.TemporaryDirectory(prefix="mcp-page-") as directory:
        path = os.path.join(directory, "page.svg")
        module.exportPageAsSvg(page, path)
        drawing = QtSvg.QSvgRenderer(path)
        if not drawing.isValid():
            raise GuardError("RENDER_FAILED", "the page could not be drawn")
    image = QtGui.QImage(width, height, QtGui.QImage.Format.Format_RGB32)
    image.fill(QtCore.Qt.white)
    painter = QtGui.QPainter(image)
    painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
    drawing.render(painter)
    painter.end()
    data = QtCore.QByteArray()
    buffer = QtCore.QBuffer(data)
    buffer.open(QtCore.QIODevice.OpenModeFlag.WriteOnly)
    if not image.save(buffer, "PNG"):
        raise GuardError("RENDER_FAILED", "the image could not be written")
    facts = {
        "document": document.Name,
        "page": page.Name,
        "width": width,
        "height": height,
        "mm_per_pixel": page.PageWidth / width,
        "problems": _layout_problems(page, _part_views(page)),
    }
    return [(facts, bytes(data))]


# ---------------------------------------------------------------------------
# Registration

_PAGE = _string("Internal name of the page.")
_VIEW = _string("Internal name of the view.")


def _pair(description: str) -> dict:
    return {
        "type": "array",
        "items": {"type": "number"},
        "minItems": 2,
        "maxItems": 2,
        "description": description,
    }


_POSITION = _pair("[x, y] of the middle of what is drawn. Free space if not given.")
_SCALE = {
    "type": "number",
    "exclusiveMinimum": 0,
    "description": "Scale such as 0.5 for 1:2.",
}
_NEW = {"name": _NAME, "label": _LABEL, "allow_clear_redo": _ALLOW_CLEAR_REDO}

# (name, handler, changes the document, description, input schema)
_TOOLS = (
    (
        "techdraw_create_page",
        _techdraw_create_page,
        True,
        "Make a drawing page with a frame and title block. The fields of the title block are empty "
        "unless given; the result names them. Write only what is known to be true.",
        _schema(
            {
                "document": _DOCUMENT,
                "paper": {**_choice(_PAPERS, "Size of the page."), "default": "A3"},
                "orientation": {
                    **_choice(("landscape", "portrait"), "How the page lies."),
                    "default": "landscape",
                },
                "blank": _flag("No frame and title block."),
                "projection": {
                    **_choice(_ANGLES, "First angle (ISO, Europe) or third angle (USA)."),
                    "default": "first",
                },
                "fields": {
                    "type": "object",
                    "additionalProperties": {"type": "string"},
                    "description": "Texts of the title block, such as title or drawing_number.",
                },
                **_NEW,
            }
        ),
    ),
    (
        "techdraw_add_views",
        _techdraw_add_views,
        True,
        "Add views of parts or of an assembly to a page: aligned projections, or one view from any "
        "direction, such as [1, -1, 1] for an isometric one. The scale is the largest standard one "
        "that fits if not given. Reports views that overlap or leave the page.",
        _schema(
            {
                "document": _DOCUMENT,
                "page": _PAGE,
                "objects": _names("Internal names of bodies, parts, solids or an assembly."),
                "projections": {
                    "type": "array",
                    "items": _choice(_PROJECTIONS, "Which projection."),
                    "minItems": 1,
                    "uniqueItems": True,
                    "description": "Projections with Front. Front, Top and Right if not given.",
                },
                "front": _triple("From where the front is seen. [0, -1, 0] if not given."),
                "direction": _triple("One view as seen from this direction instead."),
                "scale": _SCALE,
                "position": _POSITION,
                "spacing": {
                    "type": "number",
                    "minimum": 0,
                    "default": 15,
                    "description": "Space between projections in mm.",
                },
                "hidden_lines": _flag("Draw hidden edges dashed."),
                **_NEW,
            },
            ("page", "objects"),
        ),
    ),
    (
        "techdraw_add_section",
        _techdraw_add_section,
        True,
        "Add a section view: what is on the side of the normal is cut away and one looks against "
        "the normal at the cut. The cut is marked in the view.",
        _schema(
            {
                "document": _DOCUMENT,
                "view": _string("View in which the cut is marked."),
                "origin": _triple("Point of the cut in the model, such as the axis of a hole."),
                "normal": _triple("Direction of the normal of the cut in the model."),
                "symbol": _string("Letter of the section; A if not given."),
                "scale": _SCALE,
                "position": _POSITION,
                **_NEW,
            },
            ("view", "origin", "normal"),
        ),
    ),
    (
        "techdraw_add_detail",
        _techdraw_add_detail,
        True,
        "Add an enlarged detail of a view, twice as large if no scale is given.",
        _schema(
            {
                "document": _DOCUMENT,
                "view": _VIEW,
                "center": _pair("[x, y] in the coordinates of the view, see techdraw_get_info."),
                "radius": {
                    "type": "number",
                    "exclusiveMinimum": 0,
                    "description": "Radius of the detail in mm of the model.",
                },
                "symbol": _string("Letter of the detail; B if not given."),
                "scale": _SCALE,
                "position": _POSITION,
                **_NEW,
            },
            ("view", "center", "radius"),
        ),
    ),
    (
        "techdraw_add_dimension",
        _techdraw_add_dimension,
        True,
        "Add a dimension to edges or vertices of a view, see techdraw_get_info. The value is "
        "measured in the model and follows it. Distance, DistanceX and DistanceY take one or two "
        "references, Radius and Diameter a circle, Angle two edges, Angle3Pt three vertices.",
        _schema(
            {
                "document": _DOCUMENT,
                "view": _VIEW,
                "type": _choice(_DIMENSIONS, "Kind of the dimension."),
                "references": {
                    "type": "array",
                    "items": _string("EdgeN or VertexN of the view, counted from 0."),
                    "minItems": 1,
                    "maxItems": 3,
                    "uniqueItems": True,
                },
                "position": _pair(
                    "[x, y] of the text in mm on the page from the origin of the view. Beside the "
                    "view if not given."
                ),
                "tolerance_over": {"type": "number", "description": "Upper deviation in mm."},
                "tolerance_under": {"type": "number", "description": "Lower deviation in mm."},
                "prefix": _string("Text before the value, such as '4x '."),
                "suffix": _string("Text after the value, such as ' H7'."),
                **{key: value for key, value in _NEW.items() if key != "label"},
            },
            ("view", "type", "references"),
        ),
    ),
    (
        "techdraw_add_text",
        _techdraw_add_text,
        True,
        "Add lines of text to a page, such as notes.",
        _schema(
            {
                "document": _DOCUMENT,
                "page": _PAGE,
                "lines": {"type": "array", "items": {"type": "string"}, "minItems": 1},
                "position": _pair("[x, y] on the page."),
                "size": {
                    "type": "number",
                    "exclusiveMinimum": 0,
                    "default": 5,
                    "description": "Height of the text in mm.",
                },
                **{key: value for key, value in _NEW.items() if key != "label"},
            },
            ("page", "lines", "position"),
        ),
    ),
    (
        "techdraw_get_info",
        _techdraw_get_info,
        False,
        "Read a page with its views and layout problems, or a view with its numbered edges and "
        "vertices for dimensions.",
        _schema({"document": _DOCUMENT, "page": _PAGE, "view": _VIEW}),
    ),
    (
        "techdraw_export",
        _techdraw_export,
        False,
        "Write a page to a PDF, SVG or DXF file inside the allowed workspace.",
        _schema(
            {
                "document": _DOCUMENT,
                "page": _PAGE,
                "path": _string("File ending in .pdf, .svg or .dxf."),
                "overwrite": _flag("Replace a file that already has this name."),
            },
            ("page", "path"),
        ),
    ),
    (
        "techdraw_capture",
        _techdraw_capture,
        False,
        "Return a picture of a drawing page as it would be printed. Look at it before the drawing "
        "is called finished: texts and dimensions can cover each other.",
        _schema(
            {
                "document": _DOCUMENT,
                "page": _PAGE,
                "width": {"type": "integer", "minimum": 400, "maximum": 3000, "default": 1400},
            },
            ("page",),
        ),
    ),
)


def register(tools, resources, prompts) -> None:
    """Register the tools of this module."""
    for name, handler, mutates, description, input_schema in _TOOLS:
        wrap = capture_handler if handler is _techdraw_capture else guards.tool_handler
        tools.register(
            protocol.ToolSpec(
                name,
                description,
                input_schema,
                wrap(handler),
                mutates=mutates,
                annotations={"readOnlyHint": not mutates and name != "techdraw_export"},
            )
        )
