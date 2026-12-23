# SPDX-License-Identifier: LGPL-2.1-or-later

"""MCP tools that link a picture of the 3D view to the geometry of the model.

``capture_section_view`` takes a picture with a clipping plane through the model.
``capture_annotated_view`` takes a picture and draws a labeled pin where a face,
edge or vertex lies in it. A pin is a *projected callout*: it marks where the
anchor point of the subelement falls in the picture, whether or not something
lies in front of it. No occlusion is detected.

A result is the PNG and then one text block of JSON facts about it, without
``structuredContent``.

The tools exist only with the graphical interface; in a headless FreeCAD nothing
is registered. The view handling and the limits are those of ``tools_view``; the
references are those of ``tools_inspect``.
"""

import contextlib

from mcpserver import guards, protocol, tools_inspect, tools_view
from mcpserver.guards import GuardError

_BACKGROUND = "White"
_PROJECTION_KIND = "projected_callout"
# Per call, over all targets.
_MAX_TARGETS = 20
_MAX_LABELS = 100

_PIN_RADIUS = 4
_LABEL_OFFSET = 12
_LABEL_PADDING = 2
# Largest first; a small picture takes a smaller one.
_LABEL_PIXEL_SIZES = (12, 10, 9)


def _orthographic_spec(view, name: str | None) -> tools_view.ViewSpec:
    """Return the camera of a picture that has a scale, which needs a parallel projection.

    The current view of an orthographic camera is taken as it is, without changing
    the view.
    """
    current = (name or "current") == "current" and view.getCameraType() == "Orthographic"
    return tools_view.view_spec({"camera_type": "current" if current else "Orthographic"}, name)


def _facts(target, spec, width: int, height: int, camera=None) -> dict:
    return {
        "document": target.document.Name,
        "view": spec.name,
        "width": width,
        "height": height,
        "background": _BACKGROUND,
        **tools_view.camera_metadata(target.view, width, height, camera),
    }


def _check_payload(image: bytes) -> bytes:
    tools_view._PayloadBudget().add(image)
    return image


# ---------------------------------------------------------------------------
# Section view


@contextlib.contextmanager
def _clipping_plane(view, point, normal):
    """Cut away what lies on the side of ``point`` that ``normal`` points to.

    The view must have no clipping plane yet: it holds only one, it ignores a
    second one, and removing it would remove the one of the user.
    """
    import FreeCAD

    if view.hasClippingPlane():
        raise GuardError(
            "CLIPPING_ACTIVE",
            "the view already has a clipping plane; it is left as it is. Switch clipping off "
            "to take a section view",
        )
    # The viewer keeps what the -Z axis of the placement points to.
    placement = FreeCAD.Placement(point, FreeCAD.Rotation(FreeCAD.Vector(0, 0, 1), normal))
    view.toggleClippingPlane(1, False, True, placement)
    try:
        yield
    finally:
        view.toggleClippingPlane(0)


def _capture_section(arguments: dict) -> list:
    import FreeCAD

    width = arguments.get("width", tools_view.DEFAULT_WIDTH)
    height = arguments.get("height", tools_view.DEFAULT_HEIGHT)
    tools_view.check_capture_budget(1, width, height)
    point = FreeCAD.Vector(*arguments["point"])
    normal = FreeCAD.Vector(*arguments["normal"])
    if normal.Length < 1e-9:
        raise GuardError("INVALID_ARGUMENT", "the normal must not be zero")
    normal.normalize()
    target = tools_view.resolve_document_3d_view(arguments.get("document"))
    tools_view.require_not_editing(target)
    view = target.view
    spec = _orthographic_spec(view, arguments.get("view"))

    # The plane is checked and installed first, so that a refusal changes nothing.
    with _clipping_plane(view, point, normal):
        with tools_view.preserved_view_state(target, passive=False):
            tools_view.apply_camera(view, spec)
            image = tools_view.render_png(view, width, height, _BACKGROUND)
            facts = _facts(target, spec, width, height)
    facts["point"] = tools_inspect._vector(point)
    facts["normal"] = tools_inspect._vector(normal)
    facts["removed_side"] = "the side of the plane that normal points to"
    return [(facts, _check_payload(image))]


# ---------------------------------------------------------------------------
# Annotated view


def _anchor(subshape, subelement: str):
    """Return the point that stands for a subelement: the ``center`` of its inspection."""
    if subelement.startswith("Vertex"):
        return subshape.Point
    if subelement.startswith("Edge") and subshape.Degenerated:
        return subshape.Vertexes[0].Point
    return subshape.CenterOfMass


def _callouts(document, targets: list) -> list:
    """Return ``(label facts, anchor point)`` of every requested subelement."""
    total = sum(len(item["subelements"]) for item in targets)
    if total > _MAX_LABELS:
        raise GuardError("PAYLOAD_LIMIT_EXCEEDED", f"at most {_MAX_LABELS} labels per picture")
    shapes = []
    for item in targets:
        token = item.get("state_token")
        if token is None:
            resolved = tools_inspect.resolve_target_shape(
                document, object_path=item["object_path"]
            )
            tools_inspect._require_shape(resolved)
            token = tools_inspect.compute_shape_state_token(resolved)
        else:
            resolved, _ = tools_inspect.validate_subelement_reference(
                document, item["object_path"], None, token
            )
        shapes.append((resolved, token, item["subelements"]))

    # With several objects a name like Face1 alone would not say which one is meant.
    several = len({resolved.target.path for resolved, _, _ in shapes}) > 1
    callouts = []
    for resolved, token, subelements in shapes:
        path = resolved.target.path
        for subelement in subelements:
            point = _anchor(tools_inspect._subshape(resolved, subelement), subelement)
            label = f"{path.removesuffix('.')}.{subelement}" if several else subelement
            facts = {
                "label": label,
                "object_path": path,
                "subelement": subelement,
                "state_token": token,
                "world_point_mm": tools_inspect._vector(point),
            }
            callouts.append((facts, point))
    return callouts


def _project(camera, width: int, height: int, points: list) -> tuple[list, float]:
    """Return the pixels of ``points`` and the mm per pixel of a rendered picture.

    The pixels are ``(x, y)`` from the top left corner of a picture of ``width`` x
    ``height`` rendered through ``camera``. The view volume is the one Coin sets up
    for that size, which depends on the viewport mapping of the camera, and not the
    one of the window on screen.
    """
    from pivy import coin

    projected = []

    def sample(_data, action, _node):
        # The view volume belongs to the traversal: use it before returning.
        volume = action.getViewVolume()
        pixels = []
        for point in points:
            screen = volume.projectToScreen(coin.SbVec3f(point.x, point.y, point.z))
            x, y = screen[0], screen[1]
            pixels.append((x * width, (1.0 - y) * height))
        projected.append((pixels, volume.getWidth() / width))
        return coin.SoCallbackAction.CONTINUE

    action = coin.SoCallbackAction(coin.SbViewportRegion(width, height))
    action.addPostCallback(coin.SoCamera.getClassTypeId(), sample, None)
    action.apply(camera)
    if not projected:
        raise GuardError("RENDER_FAILED", "the view volume of the camera could not be read")
    return projected[0]


def _label_font(painter, pixel_size: int):
    font = painter.font()
    font.setPixelSize(pixel_size)
    font.setBold(True)
    painter.setFont(font)
    return painter.fontMetrics()


def _box_size(metrics, text: str) -> tuple[int, int]:
    lines = text.split("\n")
    return (
        max(metrics.horizontalAdvance(line) for line in lines) + 2 * _LABEL_PADDING,
        len(lines) * metrics.lineSpacing() + 2 * _LABEL_PADDING,
    )


def _fitting_text(metrics, label: str, width: int, height: int) -> str | None:
    """Return ``label``, on one line or one per path name, if that fits the picture."""
    for text in (label, label.replace(".", "\n")):
        box_width, box_height = _box_size(metrics, text)
        if box_width <= width and box_height <= height:
            return text
    return None


def _box_near(pin: tuple, size: tuple, width: int, height: int, taken: list):
    """Return a box of ``size`` near ``pin``, inside the picture and clear of ``taken``."""
    from PySide6 import QtCore

    (x, y), (box_width, box_height) = pin, size
    if box_width > width or box_height > height:
        return None
    last_left, last_top = width - box_width, height - box_height

    def places(first: int, other: int, last: int, step: int) -> list:
        """Candidates along one side: the two preferred ones, then outwards from them."""
        first, other = (max(0, min(value, last)) for value in (first, other))
        grid = sorted({*range(0, last, max(1, step)), last}, key=lambda v: abs(v - first))
        return list(dict.fromkeys((first, other, *grid)))

    # Up and to the right of the pin first.
    columns = places(x + _LABEL_OFFSET, x - _LABEL_OFFSET - box_width, last_left, box_width // 4)
    rows = places(y - _LABEL_OFFSET - box_height, y + _LABEL_OFFSET, last_top, box_height // 4)
    for top in rows:
        for left in columns:
            box = QtCore.QRect(left, top, box_width, box_height)
            if not any(box.intersects(other) for other in taken):
                return box
    return None


def _boxes_near(pins: list, sizes: list, width: int, height: int, covered: list) -> list | None:
    """Return a box for every pin, clear of ``covered`` and of each other, or None."""
    boxes = []
    for pin, size in zip(pins, sizes):
        box = _box_near(pin, size, width, height, covered + boxes)
        if box is None:
            return None
        boxes.append(box)
    return boxes


def _layout(painter, labels: list, points: list, width: int, height: int) -> tuple[int, list]:
    """Return the font size and, for every pin, the ``(text, box)`` of its label.

    A box stays inside the picture and covers no pin and no other box. ``labels``
    holds ``(number, label)``: the labels are written in full if some font size has
    room for all of them, else all as their numbers. Raises
    ``LABELS_DO_NOT_FIT`` if there is no room for the numbers either.
    """
    from PySide6 import QtCore

    reach = _PIN_RADIUS + 1
    covered = [
        QtCore.QRectF(p.x() - reach, p.y() - reach, 2 * reach, 2 * reach).toAlignedRect()
        for p in points
    ]
    pins = [(int(p.x()), int(p.y())) for p in points]
    for numbered in (False, True):
        for pixel_size in _LABEL_PIXEL_SIZES:
            metrics = _label_font(painter, pixel_size)
            texts = [
                str(number) if numbered else _fitting_text(metrics, label, width, height)
                for number, label in labels
            ]
            if None in texts:
                continue
            sizes = [_box_size(metrics, text) for text in texts]
            boxes = _boxes_near(pins, sizes, width, height, covered)
            if boxes is not None:
                return pixel_size, list(zip(texts, boxes))
    raise GuardError(
        "LABELS_DO_NOT_FIT",
        f"{len(labels)} labels do not fit a picture of {width} x {height} without covering "
        "pins or each other; ask for a larger picture or fewer subelements",
        {"labels": len(labels), "width": width, "height": height},
    )


def _paint_callouts(png: bytes, labels: list) -> bytes:
    """Draw a pin at each ``pixel_xy`` inside the picture, with its label beside it.

    Every entry of ``labels`` gets the ``painted_text`` and the ``label_box_px``
    that were drawn for it, both None for an anchor outside the picture.
    """
    from PySide6 import QtCore, QtGui

    image = QtGui.QImage.fromData(png, "PNG").convertToFormat(QtGui.QImage.Format.Format_RGB32)
    width, height = image.width(), image.height()
    dark, light = QtGui.QColor(0, 0, 0), QtGui.QColor(255, 255, 255)
    accent = QtGui.QColor(255, 221, 0)
    shown = []
    for number, entry in enumerate(labels, 1):
        entry["painted_text"] = entry["label_box_px"] = None
        if entry["in_image"]:
            shown.append((number, entry))
    painter = QtGui.QPainter(image)
    try:
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        points = [QtCore.QPointF(*entry["pixel_xy"]) for _, entry in shown]
        pixel_size, placed = _layout(
            painter,
            [(number, entry["label"]) for number, entry in shown],
            points,
            width,
            height,
        )
        for point, (_, box) in zip(points, placed):
            box = QtCore.QRectF(box)
            near = QtCore.QPointF(
                min(max(point.x(), box.left()), box.right()),
                min(max(point.y(), box.top()), box.bottom()),
            )
            for color, thickness in ((light, 3.0), (dark, 1.0)):
                painter.setPen(QtGui.QPen(color, thickness))
                painter.drawLine(point, near)
        # All rings before all centers: close pins do not paint over each other's center.
        painter.setPen(QtCore.Qt.PenStyle.NoPen)
        for color, radius in ((dark, _PIN_RADIUS + 1), (accent, _PIN_RADIUS - 1)):
            painter.setBrush(color)
            for point in points:
                painter.drawEllipse(point, radius, radius)
        _label_font(painter, pixel_size)
        painter.setPen(QtGui.QPen(light, 1.0))
        painter.setBrush(QtCore.Qt.BrushStyle.NoBrush)
        for (_, entry), (text, box) in zip(shown, placed):
            painter.fillRect(box, dark)
            painter.drawRect(QtCore.QRectF(box).adjusted(0.5, 0.5, -0.5, -0.5))
            painter.drawText(QtCore.QRectF(box), QtCore.Qt.AlignmentFlag.AlignCenter, text)
            entry["painted_text"] = text
            entry["label_box_px"] = [box.x(), box.y(), box.width(), box.height()]
    finally:
        painter.end()
    buffer = QtCore.QBuffer()
    buffer.open(QtCore.QIODevice.OpenModeFlag.WriteOnly)
    if not image.save(buffer, "PNG"):
        raise GuardError("RENDER_FAILED", "the annotated image could not be written")
    return buffer.data().data()


def _capture_annotated(arguments: dict) -> list:
    width = arguments.get("width", tools_view.DEFAULT_WIDTH)
    height = arguments.get("height", tools_view.DEFAULT_HEIGHT)
    tools_view.check_capture_budget(1, width, height)
    target = tools_view.resolve_document_3d_view(arguments.get("document"))
    view = target.view
    spec = _orthographic_spec(view, arguments.get("view"))
    if not spec.passive:
        tools_view.require_not_editing(target)
    # Every reference is checked before the view changes.
    callouts = _callouts(target.document, arguments["targets"])

    with tools_view.preserved_view_state(target, passive=spec.passive) as state:
        camera = None
        if state is None:
            camera = tools_view.offscreen_camera(view, width, height)
        else:
            tools_view.apply_camera(view, spec)
        image = tools_view.render_png(view, width, height, _BACKGROUND, camera)
        facts = _facts(target, spec, width, height, camera)
        pixels, mm_per_pixel = _project(
            view.getCameraNode() if camera is None else camera,
            width,
            height,
            [point for _, point in callouts],
        )

    labels = [
        {
            **entry,
            "pixel_xy": [round(x, 2), round(y, 2)],
            "in_image": 0 <= x < width and 0 <= y < height,
        }
        for (entry, _), (x, y) in zip(callouts, pixels)
    ]
    facts["mm_per_pixel"] = mm_per_pixel
    facts["projection_kind"] = _PROJECTION_KIND
    facts["labels"] = labels
    image = _paint_callouts(image, labels)  # completes the entries of ``labels``
    return [(facts, _check_payload(image))]


# ---------------------------------------------------------------------------
# Registration

_PICTURE_PROPERTIES = {
    "document": tools_view._DOCUMENT,
    "view": tools_view._choice(
        tools_view.VIEW_NAMES,
        "Preset view, fitted to the model; 'current' is the camera as it is.",
    ),
    "width": tools_view._size(tools_view.DEFAULT_WIDTH),
    "height": tools_view._size(tools_view.DEFAULT_HEIGHT),
}
_TARGET = {
    "type": "object",
    "properties": {
        "object_path": {
            "type": "string",
            "minLength": 1,
            "description": "Internal name of the object, or the dot separated path of an instance.",
        },
        "subelements": {
            "type": "array",
            "items": {"type": "string", "minLength": 1},
            "minItems": 1,
            "maxItems": _MAX_LABELS,
            "description": "FaceN, EdgeN or VertexN of the current shape.",
        },
        "state_token": {
            "type": "string",
            "minLength": 1,
            "description": "state_token of an earlier inspection. A changed shape is refused.",
        },
    },
    "required": ["object_path", "subelements"],
    "additionalProperties": False,
}


def _schema(properties: dict, required: tuple) -> dict:
    return {
        "type": "object",
        "properties": properties,
        "required": list(required),
        "additionalProperties": False,
    }


def _image_then_facts(handler):
    """Turn ``handler(arguments) -> [(facts, png)]`` into a tool that sends the PNG first."""
    capture = tools_view.capture_handler(handler)

    def run(arguments: dict, context) -> protocol.ToolResult:
        result = capture(arguments, context)
        if result.is_error:
            return result
        (facts,) = result.data["captures"]
        # The plain result sends the image, then the data as text.
        return protocol.ToolResult(facts, result.images)

    return run


def register(tools, resources, prompts) -> None:
    """Register the overlay tools, if FreeCAD runs with its graphical interface."""
    import FreeCAD

    if not getattr(FreeCAD, "GuiUp", 0):
        return
    tools.register(
        protocol.ToolSpec(
            "capture_section_view",
            "Take a picture of a document with a section cut: everything on the side of the "
            "plane (point, normal) that normal points to is not drawn. The cut is not capped, "
            "so the inside of the model shows. The picture is orthographic, with mm_per_pixel. "
            "The view is put back afterwards; a view that already has a clipping plane is "
            "refused. slice_geometry gives the exact outline of the same plane.",
            _schema(
                {
                    **_PICTURE_PROPERTIES,
                    "point": tools_view._vector("A point of the section plane, in mm."),
                    "normal": tools_view._vector("Normal of the plane, towards the part cut away."),
                },
                ("point", "normal"),
            ),
            _image_then_facts(_capture_section),
            annotations={"readOnlyHint": True},
        )
    )
    tools.register(
        protocol.ToolSpec(
            "capture_annotated_view",
            "Take an orthographic picture of a document with labeled pins at faces, edges or "
            "vertices, and report the pixel and the 3D point of each. A pin is a projected "
            "callout: it also appears for a subelement that is hidden behind something. If the "
            "names do not all fit beside the pins, each is written as its number in labels "
            "(see painted_text); if the numbers do not fit either, the call is refused.",
            _schema(
                {
                    **_PICTURE_PROPERTIES,
                    "camera_type": tools_view._choice(
                        ("Orthographic",), "Only a parallel projection has one scale."
                    ),
                    "targets": {
                        "type": "array",
                        "items": _TARGET,
                        "minItems": 1,
                        "maxItems": _MAX_TARGETS,
                    },
                },
                ("targets",),
            ),
            _image_then_facts(_capture_annotated),
            annotations={"readOnlyHint": True},
        )
    )
