# SPDX-License-Identifier: LGPL-2.1-or-later

"""Show the work of an MCP client in the window while it happens.

Each agent has a pointer with its name and color, drawn inside the main window. It goes
to the tool that is used and then to the result, a sketch is open in its editor while it is drawn, and a new solid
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

from mcpserver import agents, config

MAX_SECONDS = 6.0
# What one frame may cost before the growing of a solid is left out.
_MAX_FRAME_SECONDS = 0.15
_GROW_FRAMES = 8
_HIDE_AFTER_MSEC = 1500
# With several agents the pointers stay, to show who is working where.
_REST_MSEC = 30000
# The camera of the isometric view, as a quaternion.
_ISOMETRIC = (0.424708, 0.17592, 0.339851, 0.820473)

# tool: (workbench or None to stay in the current one, command)
_PART_DESIGN = "PartDesignWorkbench"
_FEM = "FemWorkbench"
_ASSEMBLY = "AssemblyWorkbench"
_TECHDRAW = "TechDrawWorkbench"
_DRAFT = "DraftWorkbench"
_MESH = "MeshWorkbench"
_CAM = "CAMWorkbench"
_SURFACE = "SurfaceWorkbench"
_BIM = "BIMWorkbench"
_POINTS = "PointsWorkbench"
_REVERSE = "ReverseEngineeringWorkbench"
_INSPECTION = "InspectionWorkbench"
_ROBOT = "RobotWorkbench"
_OPENSCAD = "OpenSCADWorkbench"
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
    "partdesign_helix": (_PART_DESIGN, "PartDesign_AdditiveHelix"),
    "partdesign_fillet": (_PART_DESIGN, "PartDesign_Fillet"),
    "partdesign_chamfer": (_PART_DESIGN, "PartDesign_Chamfer"),
    "partdesign_thickness": (_PART_DESIGN, "PartDesign_Thickness"),
    "partdesign_loft": (_PART_DESIGN, "PartDesign_AdditiveLoft"),
    "partdesign_sweep": (_PART_DESIGN, "PartDesign_AdditivePipe"),
    "partdesign_pattern": (_PART_DESIGN, "PartDesign_LinearPattern"),
    "partdesign_boolean": (_PART_DESIGN, "PartDesign_Boolean"),
    "part_create_primitive": ("PartWorkbench", "Part_Primitives"),
    "part_boolean": ("PartWorkbench", "Part_Boolean"),
    "copy_object": (_PART_DESIGN, "Std_LinkMake"),
    "fem_create_analysis": (_FEM, "FEM_Analysis"),
    "fem_add_constraint": (_FEM, "FEM_ConstraintForce"),
    "fem_generate_mesh": (_FEM, "FEM_MeshGmshFromShape"),
    "fem_solve": (_FEM, "FEM_SolverRun"),
    "fem_show_result": (_FEM, "FEM_ResultShow"),
    "assembly_create": (_ASSEMBLY, "Assembly_CreateAssembly"),
    "assembly_add_components": (_ASSEMBLY, "Assembly_Insert"),
    "assembly_ground": (_ASSEMBLY, "Assembly_ToggleGrounded"),
    "assembly_add_joint": (_ASSEMBLY, "Assembly_CreateJointRevolute"),
    "assembly_rigid_group": (_ASSEMBLY, "Assembly_CreateJointRigidGroup"),
    "assembly_solve": (_ASSEMBLY, "Assembly_SolveAssembly"),
    "assembly_simulate": (_ASSEMBLY, "Assembly_CreateSimulation"),
    "techdraw_create_page": (_TECHDRAW, "TechDraw_PageTemplate"),
    "techdraw_add_views": (_TECHDRAW, "TechDraw_View"),
    "techdraw_add_section": (_TECHDRAW, "TechDraw_SectionView"),
    "techdraw_add_detail": (_TECHDRAW, "TechDraw_DetailView"),
    "techdraw_add_dimension": (_TECHDRAW, "TechDraw_Dimension"),
    "techdraw_add_text": (_TECHDRAW, "TechDraw_Annotation"),
    "draft_create_curve": (_DRAFT, "Draft_Wire"),
    "draft_create_text": (_DRAFT, "Draft_ShapeString"),
    "draft_array": (_DRAFT, "Draft_OrthoArray"),
    "draft_to_sketch": (_DRAFT, "Draft_Draft2Sketch"),
    "draft_annotate": (_DRAFT, "Draft_Dimension"),
    "mesh_from_object": (_MESH, "Mesh_FromPartShape"),
    "mesh_repair": (_MESH, "Mesh_HarmonizeNormals"),
    "mesh_modify": (_MESH, "Mesh_Smoothing"),
    "mesh_boolean": (_MESH, "Mesh_Union"),
    "mesh_to_solid": ("PartWorkbench", "Part_ShapeFromMesh"),
    "material_assign": ("PartWorkbench", "Std_SetMaterial"),
    "measure_add": ("PartWorkbench", "Std_Measure"),
    "cam_create_job": (_CAM, "CAM_Job"),
    "cam_add_tool": (_CAM, "CAM_ToolBitDock"),
    "cam_add_operation": (_CAM, "CAM_Profile"),
    "cam_simulate": (_CAM, "CAM_Simulator"),
    "cam_export_gcode": (_CAM, "CAM_Post"),
    "surface_fill": (_SURFACE, "Surface_Filling"),
    "surface_loft": (_SURFACE, "Surface_Sections"),
    "surface_extend": (_SURFACE, "Surface_ExtendFace"),
    "surface_blend_curve": (_SURFACE, "Surface_BlendCurve"),
    "surface_sew": ("PartWorkbench", "Part_Builder"),
    "bim_create_building": (_BIM, "Arch_Building"),
    "bim_add_wall": (_BIM, "Arch_Wall"),
    "bim_add_opening": (_BIM, "Arch_Window"),
    "bim_add_slab": (_BIM, "BIM_Slab"),
    "bim_add_columns": (_BIM, "BIM_Column"),
    "bim_add_beam": (_BIM, "BIM_Beam"),
    "bim_add_roof": (_BIM, "Arch_Roof"),
    "bim_add_stairs": (_BIM, "Arch_Stairs"),
    "bim_add_space": (_BIM, "Arch_Space"),
    "bim_make_plan": (_BIM, "Arch_SectionPlane"),
    "points_import": (_POINTS, "Points_Import"),
    "points_export": (_POINTS, "Points_Export"),
    "points_from_object": (_POINTS, "Points_Convert"),
    "points_edit": (_POINTS, "Points_PolyCut"),
    "points_merge": (_POINTS, "Points_Merge"),
    "reverse_mesh": (_REVERSE, "Reen_PoissonReconstruction"),
    "reverse_make_faces": (_REVERSE, "Reen_ApproxPlane"),
    "reverse_solid": (_REVERSE, "Reen_ApproxCylinder"),
    "reverse_fit_surface": (_REVERSE, "Reen_ApproxSurface"),
    "reverse_fit_curve": (_REVERSE, "Reen_ApproxCurve"),
    "inspection_compare": (_INSPECTION, "Inspection_VisualInspection"),
    "inspection_export": (_INSPECTION, "Inspection_VisualInspection"),
    "robot_create": (_ROBOT, "Robot_Create"),
    "robot_move": (_ROBOT, "Robot_RestoreHomePos"),
    "robot_create_path": (_ROBOT, "Robot_CreateTrajectory"),
    "robot_export_program": (_ROBOT, "Robot_ExportKukaCompact"),
    "openscad_import": (_OPENSCAD, "Std_Import"),
    "openscad_export": (_OPENSCAD, "Std_Export"),
    "openscad_combine": (_OPENSCAD, "OpenSCAD_Hull"),
    "openscad_edit_tree": (_OPENSCAD, "OpenSCAD_ReplaceObject"),
    "spreadsheet_write": ("SpreadsheetWorkbench", "Spreadsheet_CreateSheet"),
}

# When showing must end, as time.monotonic(), or None outside of a tool call.
_ends: float | None = None
_step_sec = 0.0
_pointers: dict[str | None, object] = {}  # by the id of the agent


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


def _shown(document):
    """Return the view that the user sees of ``document``, such as a drawing, or None."""
    if _seconds_left() <= 0:
        return None
    import FreeCADGui

    window = FreeCADGui.getMainWindow()
    active = FreeCADGui.activeDocument()
    if active is None or active.Document != document:
        return None
    if not window.isVisible() or window.isMinimized():
        return None
    return active.activeView()


def _view(document):
    """Return the 3D view that the user sees of ``document``, or None."""
    view = _shown(document)
    return view if hasattr(view, "getPointOnViewport") else None


def _leave_drawing(document) -> None:
    """Show the model again after a drawing page was in front."""
    import FreeCADGui

    views = FreeCADGui.getDocument(document.Name).mdiViewsOfType("Gui::View3DInventor")
    if views and _shown(document) is not None and _view(document) is None:
        FreeCADGui.getMainWindow().setActiveWindow(views[0])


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


def _create_pointer(window, agent):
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
            self.color = QtGui.QColor(agent.color)
            self._name = ""
            self._caption = ""
            self._row = 0
            self.hiding = QtCore.QTimer(self)
            self.hiding.setSingleShot(True)
            self.hiding.timeout.connect(self.hide)
            self.approaching = QtCore.QPropertyAnimation(self, b"pos", self)
            self.approaching.setEasingCurve(QtCore.QEasingCurve.InOutSine)
            self.approaching.finished.connect(self.make_room)
            self.hide()

        def caption(self) -> str:
            return self._caption

        def name(self) -> str:
            return self._name

        def _bold(self):
            font = self.font()
            font.setBold(True)
            return font

        def say(self, text: str, name: str = "") -> None:
            self._name = name
            self._caption = text
            self._fit()

        def _name_width(self) -> int:
            if not self._name:
                return 0
            return QtGui.QFontMetrics(self._bold()).horizontalAdvance(self._name) + 7

        def _fit(self) -> None:
            metrics = self.fontMetrics()
            width = metrics.horizontalAdvance(self._caption) + self._name_width()
            self.resize(width + 42, (self._row + 1) * (metrics.height() + 11) + 21)
            self.update()

        def bubble(self):
            """The place of the caption, in the coordinates of this widget."""
            height = self.fontMetrics().height() + 8
            top = 21 + self._row * (height + 3)
            return QtCore.QRectF(17, top, self.width() - 18, height)

        def make_room(self) -> None:
            """Put the caption below those of other pointers that are in its way."""
            others = [
                other.bubble().toRect().translated(other.pos())
                for other in _pointers.values()
                if other is not self and other.isVisible()
            ]
            row = self._row
            for self._row in range(len(others) + 1):
                place = self.bubble().toRect().translated(self.pos())
                if not any(place.intersects(other) for other in others):
                    break
            if self._row != row:
                self._fit()

        def paintEvent(self, event) -> None:
            painter = QtGui.QPainter(self)
            painter.setRenderHint(QtGui.QPainter.Antialiasing)
            if self._caption or self._name:
                bubble = self.bubble()
                painter.setPen(QtCore.Qt.NoPen)
                painter.setBrush(self.color)
                painter.drawRoundedRect(bubble, bubble.height() / 2, bubble.height() / 2)
                painter.setPen(QtCore.Qt.white)
                text = bubble.adjusted(12, 0, 0, 0)
                align = QtCore.Qt.AlignLeft | QtCore.Qt.AlignVCenter
                if self._name:
                    painter.setFont(self._bold())
                    painter.drawText(text, align, self._name)
                    painter.setFont(self.font())
                    text.adjust(self._name_width(), 0, 0, 0)
                painter.drawText(text, align, self._caption)
            painter.setPen(QtGui.QPen(QtCore.Qt.white, 1.4))
            painter.setBrush(self.color)
            painter.drawPolygon(QtGui.QPolygonF([QtCore.QPointF(*p) for p in self._arrow]))

    return Pointer()


def _pointer(agent=None):
    """Return the pointer of ``agent``, or of the one that is working."""
    agent = agent or agents.current()
    pointer = _pointers.get(agent.id)
    if pointer is None:
        import FreeCADGui

        window = FreeCADGui.getMainWindow()
        pointer = _pointers[agent.id] = _create_pointer(window, agent)
        pointer.move(window.rect().center())
        # A client that runs once per task has a new id each time.
        present = {other.id for other in agents.team.present()} | {agent.id}
        for gone in [other for other in _pointers if other not in present]:
            _pointers.pop(gone).deleteLater()
    return pointer


def _say(text: str) -> None:
    agent = agents.current()
    _pointer().say(text, "" if agent.id is None else agent.name)


@_harmless()
def approach(context) -> None:
    """Send the pointer of an agent, whose request waits for another one, to its tool.

    Returns at once: the pointer moves while the other tool shows its work.
    """
    import FreeCAD

    if not FreeCAD.GuiUp or context.tool_name not in _COMMANDS:
        return
    settings = config.load_settings()
    agent = agents.team.arrive(context.agent_id)
    if not settings.live_build or agent.id == agents.current().id:
        return
    document = context.target_doc_name
    if FreeCAD.ActiveDocument is None or document not in (None, FreeCAD.ActiveDocument.Name):
        return
    title, place = _command_place(_COMMANDS[context.tool_name][1])
    pointer = _pointer(agent)
    pointer.hiding.start(_REST_MSEC)  # the request could time out before its turn
    pointer.say(f"{title or context.tool_name} …", "" if agent.id is None else agent.name)
    pointer.show()
    pointer.raise_()
    if place is None:  # the button belongs to another workbench
        pointer.make_room()
        return
    pointer.approaching.stop()
    pointer.approaching.setDuration(settings.live_step_msec * 2)
    pointer.approaching.setStartValue(pointer.pos())
    pointer.approaching.setEndValue(place)
    pointer.approaching.start()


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
    pointer.approaching.stop()
    pointer.hiding.stop()
    pointer.show()
    pointer.raise_()
    start = pointer.pos()
    _animate(lambda part: pointer.move(start + (target - start) * part), seconds)
    pointer.move(target)
    for other in (pointer, *_pointers.values()):
        if other.isVisible():  # there can be room again where this one was
            other.make_room()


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


def _uncovered(view, point) -> bool:
    """Return whether ``point`` is in the view and no panel or ribbon lies over it."""
    import FreeCADGui

    place = _in_window(view, point)
    if place is None:
        return False
    area = view.graphicsView()
    top = FreeCADGui.getMainWindow().childAt(place)
    return top is None or top is area or area.isAncestorOf(top)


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


def _beside_others():
    """Return how far the working agent stays from a place that belongs to no tool."""
    from PySide6 import QtCore

    ids = [agent.id for agent in agents.team.present()]
    if agents.current().id not in ids:
        return QtCore.QPoint()
    return QtCore.QPoint(0, round((ids.index(agents.current().id) - (len(ids) - 1) / 2) * 60))


# ---------------------------------------------------------------------------
# Used by the tools


@contextlib.contextmanager
def _without_greeting():
    """Keep the greeting of the BIM workbench for the user's own first visit.

    It is a dialog that waits for an answer, so the call of the agent would not end.
    """
    import FreeCAD

    settings = FreeCAD.ParamGet("User parameter:BaseApp/Preferences/Mod/BIM")
    greets = settings.GetBool("FirstTime", True)
    if greets:
        settings.SetBool("FirstTime", False)
    try:
        yield
    finally:
        if greets:
            settings.SetBool("FirstTime", True)


@_harmless()
def announce(document, tool: str) -> None:
    """Go to the workbench and the button that a user would take for ``tool``."""
    if tool not in _COMMANDS or _shown(document) is None:
        return
    import FreeCADGui

    workbench, command = _COMMANDS[tool]
    if workbench != _TECHDRAW:
        _leave_drawing(document)
    if FreeCADGui.activeWorkbench().name() != workbench:
        with _without_greeting():
            FreeCADGui.activateWorkbench(workbench)
        _wait(0.05)
    title, place = _command_place(command)
    _say(title or tool)
    if place is None:
        # The button is in a menu or hidden: do not point at another one.
        window = FreeCADGui.getMainWindow()
        area = window.centralWidget()
        place = area.mapTo(window, area.rect().center())
        place += _beside_others()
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
    _say(sketch.Label)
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
    _say(kind.replace("_", " "))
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

    Nothing happens if all can be seen already and there is no ``turn``.
    """
    import FreeCAD

    camera = view.getCameraNode()
    if not points or not hasattr(camera, "height"):  # a perspective has none
        return
    if turn is None and all(_uncovered(view, point) for point in points):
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


@_harmless()
def show_frame(document, seconds: float) -> None:
    """Show one frame of a motion for ``seconds``."""
    if _view(document) is not None:
        _wait(seconds)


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


def _visible_geometry(obj):
    """Return the shape or mesh to look at; None for sketches and what has no geometry."""
    if obj.isDerivedFrom("Mesh::Feature"):
        return obj.Mesh if obj.Mesh.CountFacets else None
    if not (obj.isDerivedFrom("Part::Feature") or obj.isDerivedFrom("App::Link")):
        return None
    shape = getattr(obj, "Shape", None)
    if shape is None or shape.isNull():
        return None
    # Curves and texts of Draft are Part objects, a sketch is not.
    return shape if shape.Solids or obj.TypeId.startswith("Part::") else None


def _frame(document, shape, corners=None) -> None:
    """Show all of ``shape``, and the first body of a document from an isometric side."""
    import FreeCAD

    view = _view(document)
    if view is None:
        return
    solids = [
        obj
        for obj in document.Objects
        if not obj.isDerivedFrom("App::Link")
        and not obj.isDerivedFrom("PartDesign::Body")
        and _visible_geometry(obj) is not None
    ]
    first = FreeCAD.Rotation(*_ISOMETRIC) if len(solids) <= 1 else None
    _aim(view, corners or _corners(shape), first)


@_harmless()
def reveal(document, created: set) -> None:
    """Go to the last of the objects named in ``created`` and hide the pointer soon."""
    view = _view(document)
    if view is None:
        _hide_later()
        return
    shapes = [_visible_geometry(obj) for obj in document.Objects if obj.Name in created]
    shapes = [shape for shape in shapes if shape is not None]
    if shapes:
        _frame(document, shapes[-1])
        place = _in_window(view, shapes[-1].BoundBox.Center)
        if place is not None:
            _glide(place, _step_sec / 2)
    _hide_later()


@_harmless()
def _hide_later() -> None:
    pointer = _pointers.get(agents.current().id)
    if pointer is not None:
        alone = len(agents.team.present()) < 2
        pointer.hiding.start(_HIDE_AFTER_MSEC if alone else _REST_MSEC)
