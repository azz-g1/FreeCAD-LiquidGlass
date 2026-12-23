# SPDX-License-Identifier: LGPL-2.1-or-later

"""Show the work of an MCP client in the window while it happens.

A pointer drawn inside the main window goes to the tool that is used and then to
the result, a sketch is open in its editor while it is drawn, and a new solid
grows to its size. The pointer is a picture: the mouse of the user never moves,
and the buttons are not pressed. The model is made by the tool itself.

Rules
    * Nothing here decides whether a tool succeeds. A failure to show something is
      logged and ignored.
    * Showing takes part of the time of one request, see ``MAX_SECONDS``.
    * While it waits, the window is repainted but input of the user is held back
      until the tool is done, so nobody can change a half made model.
    * Without a visible 3D view of the document, or with the setting off, every
      function does nothing. That includes FreeCAD without its interface.

Main thread only.
"""

import contextlib
import functools
import math
import time

from mcpserver import config

MAX_SECONDS = 6.0
# What one frame may cost before the growing of a solid is left out.
_MAX_FRAME_SECONDS = 0.15
_GROW_FRAMES = 8
_HIDE_AFTER_MSEC = 1500
# The camera of the isometric view, as a quaternion.
_ISOMETRIC = (0.424708, 0.17592, 0.339851, 0.820473)

# tool: (workbench or None to stay in the current one, command)
_PART_DESIGN = "PartDesignWorkbench"
_FEM = "FemWorkbench"
_COMMANDS = {
    "create_body": (_PART_DESIGN, "PartDesign_Body"),
    "create_datum_plane": (_PART_DESIGN, "PartDesign_Plane"),
    "create_datum_line": (_PART_DESIGN, "PartDesign_Line"),
    "create_datum_point": (_PART_DESIGN, "PartDesign_Point"),
    "create_sketch": (_PART_DESIGN, "PartDesign_NewSketch"),
    "partdesign_pad": (_PART_DESIGN, "PartDesign_Pad"),
    "partdesign_pocket": (_PART_DESIGN, "PartDesign_Pocket"),
    "partdesign_hole": (_PART_DESIGN, "PartDesign_Hole"),
    "partdesign_revolve": (_PART_DESIGN, "PartDesign_Revolution"),
    "partdesign_groove": (_PART_DESIGN, "PartDesign_Groove"),
    "partdesign_fillet": (_PART_DESIGN, "PartDesign_Fillet"),
    "partdesign_chamfer": (_PART_DESIGN, "PartDesign_Chamfer"),
    "partdesign_thickness": (_PART_DESIGN, "PartDesign_Thickness"),
    "partdesign_loft": (_PART_DESIGN, "PartDesign_AdditiveLoft"),
    "partdesign_sweep": (_PART_DESIGN, "PartDesign_AdditivePipe"),
    "partdesign_pattern": (_PART_DESIGN, "PartDesign_LinearPattern"),
    "partdesign_boolean": (_PART_DESIGN, "PartDesign_Boolean"),
    "part_create_primitive": ("PartWorkbench", "Part_Primitives"),
    "part_boolean": ("PartWorkbench", "Part_Boolean"),
    "fem_create_analysis": (_FEM, "FEM_Analysis"),
    "fem_add_constraint": (_FEM, "FEM_ConstraintForce"),
    "fem_generate_mesh": (_FEM, "FEM_MeshGmshFromShape"),
    "fem_solve": (_FEM, "FEM_SolverRun"),
    "fem_show_result": (_FEM, "FEM_ResultShow"),
}

# When showing must end, as time.monotonic(), or None outside of a tool call.
_ends: float | None = None
_step_sec = 0.0
_pointer_widget = None


def _harmless(result=None):
    """Log a failure of the decorated function and return ``result`` instead."""

    def decorate(function):
        @functools.wraps(function)
        def run(*args, **kwargs):
            try:
                return function(*args, **kwargs)
            except Exception as error:
                import FreeCAD

                FreeCAD.Console.PrintLog(f"MCP: not shown: {type(error).__name__}: {error}\n")
                return result

        return run

    return decorate


@contextlib.contextmanager
def tool_call(context):
    """Allow showing during one tool call, within the time its request has left."""
    global _ends, _step_sec
    previous = _ends, _step_sec
    _ends = None
    _start_showing(context)
    try:
        yield
    finally:
        _ends, _step_sec = previous


@_harmless()
def _start_showing(context) -> None:
    global _ends, _step_sec
    import FreeCAD

    if context is None or not FreeCAD.GuiUp:
        return
    settings = config.load_settings()
    if not settings.live_build:
        return
    _step_sec = settings.live_step_msec / 1000
    now = time.monotonic()
    _ends = now + min(MAX_SECONDS, (context.deadline - now) / 2)


def _seconds_left() -> float:
    return 0.0 if _ends is None else _ends - time.monotonic()


def _view(document):
    """Return the 3D view that the user sees of ``document``, or None."""
    if _seconds_left() <= 0:
        return None
    import FreeCADGui

    window = FreeCADGui.getMainWindow()
    active = FreeCADGui.activeDocument()
    if active is None or active.Document != document:
        return None
    if not window.isVisible() or window.isMinimized():
        return None
    view = active.activeView()
    return view if hasattr(view, "getPointOnViewport") else None


# ---------------------------------------------------------------------------
# Time


def _wait(seconds: float) -> None:
    """Repaint for ``seconds`` without letting the user in between."""
    from PySide6 import QtCore

    seconds = min(seconds, _seconds_left())
    if seconds <= 0:
        return
    loop = QtCore.QEventLoop()
    QtCore.QTimer.singleShot(max(1, round(seconds * 1000)), loop.quit)
    loop.exec(QtCore.QEventLoop.ExcludeUserInputEvents)


# ---------------------------------------------------------------------------
# The pointer


def _create_pointer(window):
    from PySide6 import QtCore, QtGui, QtWidgets

    class Pointer(QtWidgets.QWidget):
        """An arrow whose tip is the top left corner, with a caption beside it."""

        _arrow = ((1, 1), (1, 19), (5.5, 15), (8.5, 21.5), (11.5, 20), (8.5, 14), (14.5, 14))

        def __init__(self) -> None:
            super().__init__(window)
            self.setObjectName("mcpPointer")
            self.setAttribute(QtCore.Qt.WA_TransparentForMouseEvents)
            self.setAttribute(QtCore.Qt.WA_NoSystemBackground)
            self.setFocusPolicy(QtCore.Qt.NoFocus)
            self._caption = ""
            self.hiding = QtCore.QTimer(self)
            self.hiding.setSingleShot(True)
            self.hiding.timeout.connect(self.hide)
            self.hide()

        def caption(self) -> str:
            return self._caption

        def say(self, text: str) -> None:
            self._caption = text
            metrics = self.fontMetrics()
            self.resize(metrics.horizontalAdvance(text) + 42, metrics.height() + 32)
            self.update()

        def paintEvent(self, event) -> None:
            painter = QtGui.QPainter(self)
            painter.setRenderHint(QtGui.QPainter.Antialiasing)
            if self._caption:
                height = self.fontMetrics().height() + 8
                bubble = QtCore.QRectF(17, 21, self.width() - 18, height)
                painter.setPen(QtCore.Qt.NoPen)
                painter.setBrush(QtGui.QColor(20, 110, 230, 235))
                painter.drawRoundedRect(bubble, height / 2, height / 2)
                painter.setPen(QtCore.Qt.white)
                painter.drawText(bubble, QtCore.Qt.AlignCenter, self._caption)
            painter.setPen(QtGui.QPen(QtCore.Qt.white, 1.4))
            painter.setBrush(QtGui.QColor(20, 110, 230))
            painter.drawPolygon(QtGui.QPolygonF([QtCore.QPointF(*p) for p in self._arrow]))

    return Pointer()


def _pointer():
    global _pointer_widget
    if _pointer_widget is None:
        import FreeCADGui

        window = FreeCADGui.getMainWindow()
        _pointer_widget = _create_pointer(window)
        _pointer_widget.move(window.rect().center())
    return _pointer_widget


def _animate(step, seconds: float) -> None:
    """Call ``step`` with a part that rises softly from 0 to 1 for ``seconds``."""
    begun = time.monotonic()
    seconds = min(seconds, _seconds_left())
    while (passed := time.monotonic() - begun) < seconds:
        step((1 - math.cos(math.pi * passed / seconds)) / 2)
        _wait(1 / 60)


def _glide(target, seconds: float) -> None:
    """Move the tip of the pointer to ``target``, a QPoint in the main window."""
    pointer = _pointer()
    pointer.hiding.stop()
    pointer.show()
    pointer.raise_()
    start = pointer.pos()
    _animate(lambda part: pointer.move(start + (target - start) * part), seconds)
    pointer.move(target)


def _in_window(view, point):
    """Return where ``point`` of the model is in the main window, or None if outside."""
    from PySide6 import QtCore
    import FreeCADGui

    area = view.graphicsView()
    width, height = view.getSize()
    x, y = view.getPointOnViewport(point)
    if not (0 <= x <= width and 0 <= y <= height):
        return None
    # The viewport counts device pixels from the bottom.
    local = QtCore.QPoint(
        round(x * area.width() / width), round((height - y) * area.height() / height)
    )
    return area.mapTo(FreeCADGui.getMainWindow(), local)


def _command_place(command: str):
    """Return ``(title, place in the main window or None)`` of a command."""
    from PySide6 import QtWidgets
    import FreeCADGui

    found = FreeCADGui.Command.get(command)
    if found is None:
        return "", None
    title = found.getInfo()["menuText"].replace("&", "")
    window = FreeCADGui.getMainWindow()
    for action in found.getAction():
        for widget in action.associatedObjects():
            if (
                isinstance(widget, QtWidgets.QToolButton)
                and widget.window() is window
                and not widget.visibleRegion().isEmpty()
            ):
                return title, widget.mapTo(window, widget.rect().center())
    return title, None


# ---------------------------------------------------------------------------
# Used by the tools


@_harmless()
def announce(document, tool: str) -> None:
    """Go to the workbench and the button that a user would take for ``tool``."""
    view = _view(document)
    if view is None or tool not in _COMMANDS:
        return
    import FreeCADGui

    workbench, command = _COMMANDS[tool]
    if FreeCADGui.activeWorkbench().name() != workbench:
        FreeCADGui.activateWorkbench(workbench)
        _wait(0.05)
    title, place = _command_place(command)
    _pointer().say(title or tool)
    if place is None:
        # The button is in a menu or hidden: do not point at another one.
        window = FreeCADGui.getMainWindow()
        place = view.graphicsView().mapTo(window, view.graphicsView().rect().center())
    _glide(place, _step_sec)
    _wait(_step_sec / 3)


@contextlib.contextmanager
def editing(sketch=None):
    """Keep ``sketch`` open in its editor, if it is shown and nothing else is open."""
    opened = _open_editor(sketch)
    try:
        yield
    finally:
        if opened:
            _close_editor(sketch)


@_harmless(result=False)
def _open_editor(sketch) -> bool:
    if sketch is None or _view(sketch.Document) is None or "Invalid" in sketch.State:
        return False
    import FreeCADGui

    gui_document = FreeCADGui.getDocument(sketch.Document.Name)
    if FreeCADGui.Control.activeDialog() or gui_document.getInEdit() is not None:
        return False
    _pointer().say(sketch.Label)
    gui_document.setEdit(sketch.Name)
    if gui_document.getInEdit() is None:
        return False
    _face(_view(sketch.Document), sketch)
    return True


@_harmless()
def _close_editor(sketch) -> None:
    import FreeCADGui

    if _seconds_left() > 0:
        _wait(_step_sec)
    FreeCADGui.getDocument(sketch.Document.Name).resetEdit()
    _hide_later()


@_harmless()
def drawn(sketch, kind: str, numbers: list) -> None:
    """Follow the geometry ``numbers`` that was just added to ``sketch``."""
    view = _view(sketch.Document)
    if view is None:
        return
    sketch.solve()  # the editor draws new geometry only then, as after its own tools
    _pointer().say(kind.replace("_", " "))
    placement = sketch.getGlobalPlacement()
    turn = None if _turned(view, placement.Rotation) else placement.Rotation
    _aim(view, [placement.multVec(point) for point in _extent(sketch)], turn)
    ends = []
    for number in numbers[:4]:
        if number < 0:
            continue
        geometry = sketch.Geometry[number]
        if hasattr(geometry, "EndPoint"):
            ends.append(geometry.EndPoint)
        elif hasattr(geometry, "Center"):
            ends.append(geometry.Center)
    places = [_in_window(view, placement.multVec(point)) for point in ends]
    places = [place for place in places if place is not None]
    for place in places:
        _glide(place, _step_sec / len(places))
    if not places:
        _wait(_step_sec)


def _extent(sketch) -> list:
    """Return the corners of the boxes around the geometry of ``sketch``, in its plane."""
    points = []
    for geometry in sketch.Geometry:
        if hasattr(geometry, "toShape"):
            points += _corners(geometry.toShape())
    return points


def _aim(view, points: list, turn=None) -> None:
    """Move the camera until ``points`` are well in the view, and to the rotation ``turn``.

    Nothing happens if they are in the view already and there is no ``turn``.
    """
    import FreeCAD

    camera = view.getCameraNode()
    if not points or not hasattr(camera, "height"):  # a perspective has none
        return
    if turn is None and None not in [_in_window(view, point) for point in points]:
        return
    start = view.getCameraOrientation()
    end = turn or start
    across, up, back = (
        end.multVec(FreeCAD.Vector(*axis)) for axis in ((1, 0, 0), (0, 1, 0), (0, 0, 1))
    )
    spans = []
    center = FreeCAD.Vector()
    for axis in (across, up, back):
        values = [point.dot(axis) for point in points]
        spans.append(max(values) - min(values))
        center += axis * ((max(values) + min(values)) / 2)
    width, height = view.getSize()
    distance = camera.focalDistance.getValue()
    old_height = camera.height.getValue()
    old_center = FreeCAD.Vector(*camera.position.getValue().getValue()) - (
        start.multVec(FreeCAD.Vector(0, 0, 1)) * distance
    )
    # Panels can lie on the left and right of the view, and the ribbon on its top.
    new_height = max(spans[1] * 2.1, spans[0] * 2.2 * height / width, 1e-3)

    def place(part: float) -> None:
        turned = start.slerp(end, part)
        middle = old_center + (center - old_center) * part
        camera.orientation.setValue(*turned.Q)
        camera.height.setValue(old_height * (new_height / old_height) ** part)
        camera.position.setValue(*(middle + turned.multVec(FreeCAD.Vector(0, 0, distance))))

    try:
        _animate(place, _step_sec)
    finally:
        place(1.0)


def _turned(view, rotation) -> bool:
    return view.getCameraOrientation().isSame(rotation, 1e-3)


@_harmless()
def _face(view, sketch) -> None:
    """Wait until FreeCAD has turned the camera to ``sketch``, which it may do slowly."""
    rotation = sketch.getGlobalPlacement().Rotation
    ends = time.monotonic() + 1.0
    while time.monotonic() < ends and not _turned(view, rotation):
        _wait(0.05)


@_harmless()
def pause(document) -> None:
    """Let the user look at what has just changed."""
    if _view(document) is not None:
        _wait(_step_sec)


def grow(document, feature, name: str | None) -> None:
    """Let the new ``feature`` grow to the value that its property ``name`` has.

    The property has its value again afterwards. The caller recomputes and checks.
    """
    if name is None or _view(document) is None:
        return
    value = getattr(feature, name).Value
    try:
        _grow(document, feature, name, value)
    finally:
        setattr(feature, name, value)


@_harmless()
def _grow(document, feature, name: str, value: float) -> None:
    begun = time.monotonic()
    document.recompute()
    cost = time.monotonic() - begun
    shape = feature.Shape
    if "Invalid" in feature.State or shape.isNull():
        return
    if cost > _MAX_FRAME_SECONDS:
        _frame(document, shape)
        return
    # Look at the whole place first, with only the start of the solid in it.
    corners = _corners(shape)
    setattr(feature, name, value / _GROW_FRAMES)
    document.recompute()
    _frame(document, shape, corners)
    for frame in range(2, _GROW_FRAMES):
        if _view(document) is None:
            return
        setattr(feature, name, value * frame / _GROW_FRAMES)
        document.recompute()
        _wait(max(0.0, 2 * _step_sec / _GROW_FRAMES - cost))


def _corners(shape) -> list:
    import FreeCAD

    box = shape.BoundBox
    return [
        FreeCAD.Vector(x, y, z)
        for x in (box.XMin, box.XMax)
        for y in (box.YMin, box.YMax)
        for z in (box.ZMin, box.ZMax)
    ]


def _frame(document, shape, corners=None) -> None:
    """Show all of ``shape``, and the first solid of a document from an isometric side."""
    import FreeCAD

    view = _view(document)
    if view is None:
        return
    solids = [
        obj
        for obj in document.Objects
        if obj.isDerivedFrom("Part::Feature")
        and not obj.isDerivedFrom("PartDesign::Body")
        and not obj.Shape.isNull()
        and obj.Shape.Solids
    ]
    _aim(view, corners or _corners(shape), FreeCAD.Rotation(*_ISOMETRIC) if len(solids) <= 1 else None)


@_harmless()
def reveal(document, created: set) -> None:
    """Go to the last of the objects named in ``created`` and hide the pointer soon."""
    view = _view(document)
    if view is None:
        _hide_later()
        return
    shapes = [
        obj.Shape
        for obj in document.Objects
        if obj.Name in created and obj.isDerivedFrom("Part::Feature") and not obj.Shape.isNull()
    ]
    shapes = [shape for shape in shapes if shape.Solids]
    if shapes:
        _frame(document, shapes[-1])
        place = _in_window(view, shapes[-1].BoundBox.Center)
        if place is not None:
            _glide(place, _step_sec / 2)
    _hide_later()


@_harmless()
def _hide_later() -> None:
    if _pointer_widget is not None:
        _pointer_widget.hiding.start(_HIDE_AFTER_MSEC)
