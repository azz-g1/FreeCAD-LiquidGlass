# SPDX-License-Identifier: LGPL-2.1-or-later

"""MCP tools that move the 3D camera of a document and take pictures of it.

They exist only with the graphical interface; in a headless FreeCAD nothing is
registered. ``FreeCADGui`` and ``pivy`` are only imported inside a call.

A picture is always taken of the 3D view of the named document, never of another
one. ``view.saveImage`` renders it offscreen at exactly the requested size.

A capture of the current view without any other option is *passive*: it leaves the
camera, the objects, the selection and the display settings alone, and so it also
works while the user is editing. It is rendered through a copy of the camera, which
the view uses only while the picture is drawn.

Every other capture changes the view for the time of the call and puts back the
camera, the animation setting, display modes, visibility, the selection, the
active document and the modified flag, also when it fails.

A capture result holds one text block of JSON facts before each image and no
``structuredContent``, because some clients drop the images when it is present.
"""

import array
import base64
import contextlib
import json
import math
import os
import struct
import tempfile
from dataclasses import dataclass

from mcpserver import guards, protocol
from mcpserver.guards import GuardError
from mcpserver.tools_document import get_document, get_object

DEFAULT_WIDTH = 1024
DEFAULT_HEIGHT = 768
MIN_SIZE = 64
MAX_SIZE = 1568
MAX_VIEWS = 6
# Per call, over all of its images.
MAX_TOTAL_PIXELS = 12_000_000
MAX_TOTAL_ENCODED_BYTES = 8 * 1024 * 1024

_HALF_ROOT_2 = math.sqrt(2.0) / 2.0
# Preset name to the camera rotation, as a quaternion, of src/Gui/Camera.cpp.
PRESET_VIEWS = {
    "isometric": (0.424708, 0.17592, 0.339851, 0.820473),
    "dimetric": (0.567952, 0.103751, 0.146726, 0.803205),
    "trimetric": (0.446015, 0.119509, 0.229575, 0.856787),
    "front": (_HALF_ROOT_2, 0.0, 0.0, _HALF_ROOT_2),
    "back": (0.0, _HALF_ROOT_2, _HALF_ROOT_2, 0.0),
    "top": (0.0, 0.0, 0.0, 1.0),
    "bottom": (1.0, 0.0, 0.0, 0.0),
    "left": (-0.5, 0.5, 0.5, -0.5),
    "right": (0.5, 0.5, 0.5, 0.5),
}
VIEW_NAMES = ("current", *PRESET_VIEWS)
CAMERA_TYPES = ("current", "Orthographic", "Perspective")
DISPLAY_MODES = ("Flat Lines", "Shaded", "Wireframe", "Points")
BACKGROUNDS = ("White", "Current", "Black", "Transparent")
_DEFAULT_MULTIVIEW = ("isometric", "front", "top", "right")

_VIEW_PARAMETERS = "User parameter:BaseApp/Preferences/View"
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
# Datums and origins are never part of an isolated object.
_DATUM_TYPES = ("App::DatumElement", "App::LocalCoordinateSystem", "Part::Datum")
# Space left around a fitted model.
_FIT_MARGIN = 1.05


def _gui():
    import FreeCADGui

    return FreeCADGui


# ---------------------------------------------------------------------------
# The view that is meant


@dataclass(frozen=True)
class ViewTarget:
    """The document of a request and the 3D view that stands for it."""

    document: object
    gui_document: object
    view: object


def resolve_document_3d_view(document_name: str | None = None) -> ViewTarget:
    """Return the 3D view of the open document ``document_name``.

    Without a name it is the active document. The view is the document's active
    view if that is a 3D view, else its first 3D view. A view of another document
    is never returned.
    """
    document = get_document(document_name)
    gui_document = _gui().getDocument(document.Name)
    if gui_document is None:
        raise GuardError("DOCUMENT_NOT_FOUND", f"{document.Name} is not shown by the interface")
    views = gui_document.mdiViewsOfType("Gui::View3DInventor")
    if not views:
        raise GuardError("NO_3D_VIEW", f"{document.Name} has no 3D view")
    active = gui_document.activeView()
    view = active if active in views else views[0]
    return ViewTarget(document, gui_document, view)


def is_editing(target: ViewTarget) -> bool:
    """True while the target document is in edit mode or has a task dialog."""
    return bool(
        target.gui_document.getInEdit() is not None
        or _gui().Control.activeDialog(target.gui_document)
    )


def require_not_editing(target: ViewTarget) -> None:
    if is_editing(target):
        raise GuardError(
            "BUSY",
            f"{target.document.Name} is being edited; only a passive capture of the current "
            "view is possible",
        )


# ---------------------------------------------------------------------------
# Camera


@dataclass(frozen=True)
class CameraState:
    camera_type: str
    viewport_mapping: int
    position: tuple
    orientation: tuple
    aspect_ratio: float
    near_distance: float
    far_distance: float
    focal_distance: float
    height: float  # the height angle of a perspective camera


def _height_field(node, camera_type: str):
    return node.height if camera_type == "Orthographic" else node.heightAngle


def snapshot_camera(view) -> CameraState:
    from pivy import coin  # noqa: F401  (getCameraNode needs the bindings)

    camera_type = view.getCameraType()
    node = view.getCameraNode()
    return CameraState(
        camera_type,
        node.viewportMapping.getValue(),
        tuple(node.position.getValue().getValue()),
        tuple(node.orientation.getValue().getValue()),
        node.aspectRatio.getValue(),
        node.nearDistance.getValue(),
        node.farDistance.getValue(),
        node.focalDistance.getValue(),
        _height_field(node, camera_type).getValue(),
    )


def _write_camera(node, state: CameraState) -> None:
    """Set the fields of a camera node of the type of ``state``."""
    from pivy import coin

    node.viewportMapping.setValue(state.viewport_mapping)
    node.position.setValue(coin.SbVec3f(*state.position))
    node.orientation.setValue(coin.SbRotation(*state.orientation))
    node.aspectRatio.setValue(state.aspect_ratio)
    node.nearDistance.setValue(state.near_distance)
    node.farDistance.setValue(state.far_distance)
    node.focalDistance.setValue(state.focal_distance)
    _height_field(node, state.camera_type).setValue(state.height)


def restore_camera(view, state: CameraState) -> None:
    if view.getCameraType() != state.camera_type:
        view.setCameraType(state.camera_type)
    _write_camera(view.getCameraNode(), state)


def _camera_axes(node) -> tuple:
    """Return the viewing direction and the up direction of a camera node."""
    import FreeCAD

    rotation = FreeCAD.Rotation(*node.orientation.getValue().getValue())
    return rotation.multVec(FreeCAD.Vector(0, 0, -1)), rotation.multVec(FreeCAD.Vector(0, 1, 0))


def _scene_sphere(view) -> tuple | None:
    """Return ``(center, radius)`` around the objects of the view, or None without any.

    ``fitAll`` leaves room for panels that float over the view. A picture has none.
    """
    return _sphere_around(view.getViewer().getSceneGraph(), *view.getSize())


def _frame(view, sphere: tuple) -> None:
    """Center the camera on ``sphere`` so that it fits a picture of any aspect ratio.

    With the viewport mapping ADJUST_CAMERA the shorter side of the picture shows
    the camera height (or height angle), and the longer side shows more.
    """
    from pivy import coin

    center, radius = sphere
    node = view.getCameraNode()
    direction, _ = _camera_axes(node)
    if view.getCameraType() == "Orthographic":
        distance = 2 * radius
        node.height.setValue(2 * radius * _FIT_MARGIN)
    else:
        distance = radius * _FIT_MARGIN / math.sin(node.heightAngle.getValue() / 2)
    position = center - direction * distance
    node.position.setValue(coin.SbVec3f(position.x, position.y, position.z))
    node.focalDistance.setValue(distance)
    node.nearDistance.setValue(max(distance - 1.5 * radius, distance * 1e-3))
    node.farDistance.setValue(distance + 1.5 * radius)


def _enclose(node, camera_type: str, sphere: tuple) -> None:
    """Widen the clipping planes of a camera node to hold ``sphere``.

    Only a repaint on screen updates them, and the view may not have had one.
    """
    import FreeCAD

    center, radius = sphere
    direction, _ = _camera_axes(node)
    depth = (center - FreeCAD.Vector(*node.position.getValue().getValue())).dot(direction)
    near = min(node.nearDistance.getValue(), depth - 1.5 * radius)
    far = max(node.farDistance.getValue(), depth + 1.5 * radius)
    if camera_type != "Orthographic":
        near = max(near, far * 1e-4)
    node.nearDistance.setValue(near)
    node.farDistance.setValue(far)


def _visible_sphere(view, width: int, height: int) -> tuple | None:
    """Return ``(center, radius)`` around all that is drawn now, or None."""
    graph = view.getViewer().getSoRenderManager().getSceneGraph()
    return _sphere_around(graph, width, height)


def _sphere_around(graph, width: int, height: int) -> tuple | None:
    import FreeCAD
    from pivy import coin

    action = coin.SoGetBoundingBoxAction(coin.SbViewportRegion(width, height))
    action.apply(graph)
    box = action.getBoundingBox()
    if box.isEmpty():
        return None
    low = FreeCAD.Vector(*box.getMin().getValue())
    high = FreeCAD.Vector(*box.getMax().getValue())
    return (low + high) * 0.5, max((high - low).Length / 2, 1e-6)


def offscreen_camera(view, width: int, height: int):
    """Return a copy of the camera for a passive picture of the current view.

    It has the position and zoom of the live camera, clipping planes for the scene
    as it is now, and the viewport mapping that ``camera_metadata`` describes.
    """
    from pivy import coin

    state = snapshot_camera(view)
    if state.camera_type == "Orthographic":
        node = coin.SoOrthographicCamera()
    else:
        node = coin.SoPerspectiveCamera()
    _write_camera(node, state)
    node.viewportMapping.setValue(coin.SoCamera.ADJUST_CAMERA)
    sphere = _visible_sphere(view, width, height)
    if sphere is not None:
        _enclose(node, state.camera_type, sphere)
    return node


@dataclass(frozen=True)
class ViewSpec:
    """The camera wanted for one picture."""

    name: str  # a preset, "current" or "custom"
    camera_type: str  # one of CAMERA_TYPES
    fit_all: bool
    direction: tuple | None = None
    up: tuple | None = None

    @property
    def passive(self) -> bool:
        return self.name == "current" and self.camera_type == "current" and not self.fit_all


def _custom_axes(direction: list, up: list | None) -> tuple:
    import FreeCAD

    forward = FreeCAD.Vector(*direction)
    if forward.Length < 1e-9:
        raise GuardError("INVALID_ARGUMENT", "view_direction must not be a null vector")
    forward.normalize()
    if up is None:
        upward = FreeCAD.Vector(0, 1, 0) if abs(forward.z) > 0.999 else FreeCAD.Vector(0, 0, 1)
    else:
        upward = FreeCAD.Vector(*up)
        if upward.Length < 1e-9:
            raise GuardError("INVALID_ARGUMENT", "up_direction must not be a null vector")
        upward.normalize()
    right = forward.cross(upward)
    if right.Length < 1e-6:
        raise GuardError("INVALID_ARGUMENT", "up_direction must not be parallel to view_direction")
    right.normalize()
    return tuple(forward), tuple(right.cross(forward))


def view_spec(arguments: dict, name: str | None, *, capture: bool = True) -> ViewSpec:
    """Return the wanted camera from the tool arguments.

    A capture of a named or custom view defaults to a fitted orthographic camera.
    Everything else keeps the camera as it is unless an argument says otherwise.
    """
    direction = up = None
    if "view_direction" in arguments:
        if name is not None:
            raise GuardError("INVALID_ARGUMENT", "give either view or view_direction")
        name = "custom"
        direction, up = _custom_axes(arguments["view_direction"], arguments.get("up_direction"))
    elif "up_direction" in arguments:
        raise GuardError("INVALID_ARGUMENT", "up_direction needs view_direction")
    name = name or "current"
    turned = capture and name != "current"
    return ViewSpec(
        name,
        arguments.get("camera_type", "Orthographic" if turned else "current"),
        arguments.get("fit_all", turned),
        direction,
        up,
    )


def _orient(view, spec: ViewSpec) -> None:
    """Set the camera type and orientation of ``spec``. The animation must be off."""
    import FreeCAD

    if spec.camera_type != "current" and view.getCameraType() != spec.camera_type:
        view.setCameraType(spec.camera_type)
    if spec.name in PRESET_VIEWS:
        rotation = FreeCAD.Rotation(*PRESET_VIEWS[spec.name])
    elif spec.direction is not None:
        forward = FreeCAD.Vector(*spec.direction)
        up = FreeCAD.Vector(*spec.up)
        rotation = FreeCAD.Rotation(forward.cross(up), up, forward * -1, "ZXY")
    else:
        return
    view.setCameraOrientation(rotation)
    # A view with a locked rotation ignores the request without an error.
    wanted = (
        rotation.multVec(FreeCAD.Vector(0, 0, -1)),
        rotation.multVec(FreeCAD.Vector(0, 1, 0)),
    )
    applied = _camera_axes(view.getCameraNode())
    if any((got - want).Length > 1e-3 for got, want in zip(applied, wanted)):
        raise GuardError(
            "CAMERA_LOCKED",
            f"the view did not take the {spec.name} orientation; its rotation is locked",
        )


def apply_camera(view, spec: ViewSpec) -> None:
    """Prepare the camera of an offscreen picture. Only inside ``preserved_view_state``."""
    from pivy import coin

    _orient(view, spec)
    # The mapping that mm_per_pixel and the fitting assume.
    view.getCameraNode().viewportMapping.setValue(coin.SoCamera.ADJUST_CAMERA)
    sphere = _scene_sphere(view)
    if sphere is not None:
        if spec.fit_all:
            _frame(view, sphere)
        else:
            _enclose(view.getCameraNode(), view.getCameraType(), sphere)


def camera_metadata(view, width: int | None = None, height: int | None = None, camera=None) -> dict:
    """Describe the camera; with a picture size also its scale if it is orthographic.

    ``camera`` is the node a picture was rendered through, if not the one of the view.
    """
    from pivy import coin

    camera_type = view.getCameraType()
    node = view.getCameraNode() if camera is None else camera
    direction, up = _camera_axes(node)
    facts = {
        "camera_type": camera_type,
        "view_direction": [round(value, 6) + 0.0 for value in direction],
        "up_direction": [round(value, 6) + 0.0 for value in up],
    }
    if (
        width
        and height
        and camera_type == "Orthographic"
        and node.viewportMapping.getValue() == coin.SoCamera.ADJUST_CAMERA
    ):
        # ADJUST_CAMERA keeps the camera height on the shorter side of the picture.
        facts["mm_per_pixel"] = node.height.getValue() / min(width, height)
    return facts


# ---------------------------------------------------------------------------
# State that a capture puts back


def _view_objects(document) -> dict:
    objects = {}
    for obj in document.Objects:
        view_object = getattr(obj, "ViewObject", None)
        if view_object is not None:
            objects[obj.Name] = view_object
    return objects


def _selection(document_name: str) -> list:
    return [
        (entry.ObjectName, tuple(entry.SubElementNames))
        for entry in _gui().Selection.getSelectionEx(document_name, 0)
    ]


@dataclass
class ViewState:
    target: ViewTarget
    animation: bool
    camera: CameraState
    display_modes: dict
    visibility: dict
    selection: list
    active_document: str | None
    modified: bool

    def reset_camera(self) -> None:
        restore_camera(self.target.view, self.camera)

    def restore(self) -> None:
        """Put everything back. Every step is tried; the first failure is raised."""
        failures = []
        steps = (
            self._restore_visibility,
            self._restore_display_modes,
            self.reset_camera,
            lambda: self.target.view.setAnimationEnabled(self.animation),
            self._restore_selection,
            self._restore_active_document,
            # Last: the other steps can mark the document as modified.
            lambda: setattr(self.target.gui_document, "Modified", self.modified),
        )
        for step in steps:
            try:
                step()
            except Exception as error:
                failures.append(error)
        if failures:
            raise failures[0]

    def _restore_visibility(self) -> None:
        objects = _view_objects(self.target.document)
        # Showing one object can hide another, so hide first and look twice.
        for _ in range(2):
            for wanted in (False, True):
                for name, visible in self.visibility.items():
                    if visible == wanted and objects[name].Visibility != visible:
                        objects[name].Visibility = visible

    def _restore_display_modes(self) -> None:
        objects = _view_objects(self.target.document)
        for _ in range(2):
            for name, mode in self.display_modes.items():
                if objects[name].DisplayMode != mode:
                    objects[name].DisplayMode = mode

    def _restore_selection(self) -> None:
        name = self.target.document.Name
        if _selection(name) == self.selection:
            return
        selection = _gui().Selection
        selection.clearSelection(name)
        for object_name, subelements in self.selection:
            for subelement in subelements or ("",):
                selection.addSelection(name, object_name, subelement)

    def _restore_active_document(self) -> None:
        import FreeCAD

        active = FreeCAD.ActiveDocument.Name if FreeCAD.ActiveDocument else None
        if self.active_document and active != self.active_document:
            FreeCAD.setActiveDocument(self.active_document)


def _snapshot(target: ViewTarget) -> ViewState:
    import FreeCAD

    objects = _view_objects(target.document)
    return ViewState(
        target,
        target.view.isAnimationEnabled(),
        snapshot_camera(target.view),
        {
            name: view_object.DisplayMode
            for name, view_object in objects.items()
            if getattr(view_object, "DisplayMode", None)
        },
        {name: view_object.Visibility for name, view_object in objects.items()},
        _selection(target.document.Name),
        FreeCAD.ActiveDocument.Name if FreeCAD.ActiveDocument else None,
        target.gui_document.Modified,
    )


@contextlib.contextmanager
def preserved_view_state(target: ViewTarget, *, passive: bool):
    """Prepare the view for offscreen pictures and put it back afterwards.

    With ``passive`` nothing is touched and None is yielded; render then through an
    ``offscreen_camera``. Otherwise the animation is off inside the block and a
    ``ViewState`` of what will be restored is yielded.
    """
    if passive:
        yield None
        return
    state = _snapshot(target)
    try:
        target.view.setAnimationEnabled(False)
        yield state
    finally:
        state.restore()


def _isolate(document, names: list) -> None:
    """Show only the objects ``names``, with the containers they are in."""
    targets = [get_object(document, name) for name in names]
    keep = {}  # containers first, so that a target is shown after what holds it
    inside = set()
    for target in targets:
        chain = [target]
        while True:
            obj = chain[-1]
            parent = obj.getParentGeoFeatureGroup() or obj.getParentGroup()
            if parent is None or parent in chain or parent.Document != document:
                break
            chain.append(parent)
        for obj in reversed(chain):
            keep[obj.Name] = obj
        pending = list(getattr(target, "Group", []))
        while pending:
            child = pending.pop()
            if child.Name not in inside:
                inside.add(child.Name)
                pending.extend(getattr(child, "Group", []))

    objects = _view_objects(document)
    for name, view_object in objects.items():
        if name in keep:
            continue
        obj = document.getObject(name)
        datum = any(obj.isDerivedFrom(type_id) for type_id in _DATUM_TYPES)
        if view_object.Visibility and (datum or name not in inside):
            view_object.Visibility = False
    for name in keep:
        if name in objects:
            objects[name].Visibility = True


def _set_display_mode(document, mode: str) -> None:
    for view_object in _view_objects(document).values():
        if (
            view_object.Visibility
            and getattr(view_object, "DisplayMode", None) not in (None, mode)
            and mode in view_object.listDisplayModes()
        ):
            view_object.DisplayMode = mode


# ---------------------------------------------------------------------------
# Rendering


def check_capture_budget(count: int, width: int, height: int) -> None:
    """Refuse a request that is too large before anything is rendered."""
    if not 1 <= count <= MAX_VIEWS:
        raise GuardError("PAYLOAD_LIMIT_EXCEEDED", f"between 1 and {MAX_VIEWS} views per call")
    if not (MIN_SIZE <= width <= MAX_SIZE and MIN_SIZE <= height <= MAX_SIZE):
        raise GuardError(
            "PAYLOAD_LIMIT_EXCEEDED",
            f"width and height must be between {MIN_SIZE} and {MAX_SIZE} pixels",
        )
    if count * width * height > MAX_TOTAL_PIXELS:
        raise GuardError(
            "PAYLOAD_LIMIT_EXCEEDED",
            f"{count} images of {width} x {height} exceed {MAX_TOTAL_PIXELS} pixels per call; "
            "ask for smaller or fewer images",
        )


@contextlib.contextmanager
def _exact_size_backend():
    """Make ``saveImage`` use its default renderer, which draws at the requested size.

    That is the one it takes without a "SavePicture" preference. Of the others the
    user can choose, "GrabFramebuffer" scales the picture on screen,
    "CoinOffscreenRenderer" ends the process on macOS and "FramebufferObject" draws
    the corner axes for the size of the window.
    """
    import FreeCAD

    parameters = FreeCAD.ParamGet(_VIEW_PARAMETERS)
    # A missing key gives back each default; a stored value, whatever it is, does not.
    stored = parameters.GetString("SavePicture", "a") == parameters.GetString("SavePicture", "b")
    previous = parameters.GetString("SavePicture")
    try:
        parameters.RemString("SavePicture")
        yield
    finally:
        if stored:
            parameters.SetString("SavePicture", previous)
        else:
            parameters.RemString("SavePicture")


@contextlib.contextmanager
def _without_navicube():
    """Keep the navigation cube out of what ``saveImage`` draws, without switching it off.

    ``saveImage`` has no option for that, and the cube would cover a small picture.
    Its node is taken out of the viewers' decorations for the render only.
    """
    from pivy import coin

    holders = coin.SoNodeList()
    coin.SoNode.getByName(coin.SbName("naviCubeAnnotation"), holders)
    removed = []
    try:
        for index in range(holders.getLength()):
            holder = holders[index]
            children = [holder.getChild(i) for i in range(holder.getNumChildren())]
            for child in children:
                child.ref()
            removed.append((holder, children))
            holder.removeAllChildren()
        yield
    finally:
        for holder, children in removed:
            for child in children:
                holder.addChild(child)
                child.unref()


@contextlib.contextmanager
def _through_camera(view, camera):
    """Let ``saveImage`` render through ``camera``; the view's own node is not written."""
    if camera is None:
        yield
        return
    manager = view.getViewer().getSoRenderManager()
    live = view.getCameraNode()
    manager.setCamera(camera)
    try:
        yield
    finally:
        manager.setCamera(live)


def _save_image(view, path: str, width: int, height: int, background: str) -> None:
    view.saveImage(path, width, height, background)


def _matte_out(on_black, on_white):
    """Return the picture with a transparent background from two renders of it.

    What differs between the black and the white background is what showed through.
    """
    from PySide6 import QtGui

    pixels = array.array("I", bytes(on_black.constBits()))
    light_pixels = array.array("I", bytes(on_white.constBits()))
    for index, (dark, light) in enumerate(zip(pixels, light_pixels)):
        if dark != light:
            red, green, blue = (dark >> 16) & 255, (dark >> 8) & 255, dark & 255
            alpha = min(255, max(255 - (((light >> 8) & 255) - green), red, green, blue))
            pixels[index] = (alpha << 24) | (dark & 0x00FFFFFF)
    data = pixels.tobytes()
    width, height = on_black.width(), on_black.height()
    image = QtGui.QImage(
        data, width, height, 4 * width, QtGui.QImage.Format.Format_ARGB32_Premultiplied
    )
    return image.copy()  # detached from ``data``


def _save_transparent(view, path: str, width: int, height: int) -> None:
    """Write a picture whose background is transparent.

    ``saveImage`` makes "Transparent" by removing every pure white pixel, also those
    of the model.
    """
    from PySide6 import QtGui

    renders = []
    for color in ("Black", "White"):
        render_path = f"{path}.{color}.png"
        _save_image(view, render_path, width, height, color)
        image = QtGui.QImage(render_path)
        if (image.width(), image.height()) != (width, height):
            raise GuardError("RENDER_FAILED", f"the image is not a PNG of {width} x {height}")
        renders.append(image.convertToFormat(QtGui.QImage.Format.Format_RGB32))
    if not _matte_out(*renders).save(path, "PNG"):
        raise GuardError("RENDER_FAILED", "the image could not be written")


def render_png(view, width: int, height: int, background: str, camera=None) -> bytes:
    """Return the PNG of the view at exactly ``width`` x ``height``.

    With ``camera``, one from ``offscreen_camera``, the view is not changed.
    Without it, call this inside a ``preserved_view_state`` that is not passive.
    """
    with tempfile.TemporaryDirectory(prefix="mcp-capture-") as directory:
        path = os.path.join(directory, "capture.png")
        with _exact_size_backend(), _without_navicube(), _through_camera(view, camera):
            if background == "Transparent":
                _save_transparent(view, path, width, height)
            else:
                _save_image(view, path, width, height, background)
        try:
            with open(path, "rb") as stream:
                data = stream.read()
        except OSError as error:
            raise GuardError("RENDER_FAILED", "no image was written") from error
    if (
        len(data) < 24
        or not data.startswith(_PNG_SIGNATURE)
        or data[12:16] != b"IHDR"
        or struct.unpack(">II", data[16:24]) != (width, height)
    ):
        raise GuardError("RENDER_FAILED", f"the image is not a PNG of {width} x {height}")
    return data


class _PayloadBudget:
    def __init__(self) -> None:
        self.encoded_bytes = 0

    def add(self, image: bytes) -> None:
        self.encoded_bytes += 4 * ((len(image) + 2) // 3)  # as base64
        if self.encoded_bytes > MAX_TOTAL_ENCODED_BYTES:
            raise GuardError(
                "PAYLOAD_LIMIT_EXCEEDED",
                f"the images exceed {MAX_TOTAL_ENCODED_BYTES} encoded bytes per call; ask for "
                "smaller or fewer images",
            )


# ---------------------------------------------------------------------------
# Results


class CaptureResult(protocol.ToolResult):
    """Images, each after the JSON facts about it, and no ``structuredContent``."""

    def __init__(self, captures: list) -> None:
        """``captures`` is a list of ``(facts, png bytes)``."""
        super().__init__(
            {"captures": [facts for facts, _ in captures]},
            tuple(protocol.ImageContent(image) for _, image in captures),
        )

    def to_mcp(self) -> dict:
        result = super().to_mcp()  # checks the images and the facts
        content = []
        # The base class puts the images first, then one text block.
        for facts, image in zip(self.data["captures"], result["content"]):
            text = json.dumps(facts, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
            content += [{"type": "text", "text": text}, image]
        return {"content": content, "isError": self.is_error}


class _CaptureError(protocol.ToolResult):
    """A failed capture, also without ``structuredContent``."""

    def to_mcp(self) -> dict:
        result = super().to_mcp()
        result.pop("structuredContent", None)
        return result


def capture_handler(handler):
    """Turn ``handler(arguments) -> [(facts, png)]`` into an MCP tool handler."""

    def run(arguments: dict, context) -> protocol.ToolResult:
        try:
            return CaptureResult(handler(arguments))
        except GuardError as error:
            return _CaptureError.error(error.message, error.code, error.details)
        except Exception as error:
            return _CaptureError.error(f"{type(error).__name__}: {error}", "CAPTURE_FAILED")

    return run


# ---------------------------------------------------------------------------
# Tool handlers


def _capture(arguments: dict, names: list) -> list:
    width = arguments.get("width", DEFAULT_WIDTH)
    height = arguments.get("height", DEFAULT_HEIGHT)
    background = arguments.get("background", "White")
    isolate = arguments.get("isolate_objects")
    display_mode = arguments.get("display_mode")
    check_capture_budget(len(names), width, height)
    target = resolve_document_3d_view(arguments.get("document"))
    specs = [view_spec(arguments, name) for name in names]
    passive = not isolate and not display_mode and all(spec.passive for spec in specs)

    # Everything is checked before the view changes.
    if not passive:
        require_not_editing(target)
    if isolate or display_mode:
        guards.require_no_transaction(target.document)
    for name in isolate or ():
        get_object(target.document, name)

    captures = []
    budget = _PayloadBudget()
    with preserved_view_state(target, passive=passive) as state:
        if isolate:
            _isolate(target.document, isolate)
        if display_mode:
            _set_display_mode(target.document, display_mode)
        for spec in specs:
            camera = None
            if state is None:
                camera = offscreen_camera(target.view, width, height)
            else:
                state.reset_camera()
                apply_camera(target.view, spec)
            image = render_png(target.view, width, height, background, camera)
            budget.add(image)
            facts = {
                "document": target.document.Name,
                "view": spec.name,
                "width": width,
                "height": height,
                "background": background,
                **camera_metadata(target.view, width, height, camera),
            }
            captures.append((facts, image))
    return captures


def _capture_viewport(arguments: dict) -> list:
    return _capture(arguments, [arguments.get("view")])


def _capture_multiview(arguments: dict) -> list:
    return _capture(arguments, list(arguments.get("views", _DEFAULT_MULTIVIEW)))


def _set_camera_view(arguments: dict) -> dict:
    target = resolve_document_3d_view(arguments.get("document"))
    require_not_editing(target)
    spec = view_spec(arguments, arguments.get("view"), capture=False)
    view = target.view
    animation = view.isAnimationEnabled()
    saved = snapshot_camera(view)
    try:
        # Without animation the camera is in place when the call returns.
        view.setAnimationEnabled(False)
        _orient(view, spec)
        if spec.fit_all:
            view.fitAll()
    except BaseException:
        restore_camera(view, saved)
        raise
    finally:
        view.setAnimationEnabled(animation)
    return {
        "document": target.document.Name,
        "view": spec.name,
        "fit_all": spec.fit_all,
        **camera_metadata(view),
    }


# ---------------------------------------------------------------------------
# Registration


def _schema(properties: dict) -> dict:
    return {"type": "object", "properties": properties, "additionalProperties": False}


def _choice(values: tuple, description: str) -> dict:
    return {"type": "string", "enum": list(values), "description": description}


def _vector(description: str) -> dict:
    return {
        "type": "array",
        "items": {"type": "number"},
        "minItems": 3,
        "maxItems": 3,
        "description": description,
    }


def _size(default: int) -> dict:
    return {"type": "integer", "minimum": MIN_SIZE, "maximum": MAX_SIZE, "default": default}


_DOCUMENT = {
    "type": "string",
    "minLength": 1,
    "description": "Internal name of the document. Defaults to the active document.",
}
_CAMERA_PROPERTIES = {
    "document": _DOCUMENT,
    "camera_type": _choice(CAMERA_TYPES, "Camera projection."),
    "fit_all": {"type": "boolean", "description": "Zoom to show everything that is visible."},
}
_DIRECTION_PROPERTIES = {
    "view": _choice(VIEW_NAMES, "Preset view; 'current' is the camera as it is."),
    "view_direction": _vector("Direction the camera looks in, instead of view."),
    "up_direction": _vector("Up direction on screen, together with view_direction."),
}
_PICTURE_PROPERTIES = {
    "isolate_objects": {
        "type": "array",
        "items": {"type": "string", "minLength": 1},
        "minItems": 1,
        "maxItems": 100,
        "description": "Show only these objects (internal names), for this capture.",
    },
    "display_mode": _choice(DISPLAY_MODES, "Display mode of the shown objects, for this capture."),
    "width": _size(DEFAULT_WIDTH),
    "height": _size(DEFAULT_HEIGHT),
    "background": {**_choice(BACKGROUNDS, "Background of the image."), "default": "White"},
}


def register(tools, resources, prompts) -> None:
    """Register the view tools, if FreeCAD runs with its graphical interface."""
    import FreeCAD

    if not getattr(FreeCAD, "GuiUp", 0):
        return
    tools.register(
        protocol.ToolSpec(
            "set_camera_view",
            "Turn, zoom or change the camera of a document's 3D view and leave it that way. "
            "Without arguments it only reports the camera.",
            _schema({**_CAMERA_PROPERTIES, **_DIRECTION_PROPERTIES}),
            guards.tool_handler(_set_camera_view),
            mutates=True,
            annotations={"readOnlyHint": False},
        )
    )
    tools.register(
        protocol.ToolSpec(
            "capture_viewport",
            "Take a picture of a document's 3D view; the view is put back afterwards. With only "
            "size and background it shows the current view and also works during editing. A "
            "preset or view_direction defaults to a fitted orthographic camera. mm_per_pixel is "
            "reported for orthographic pictures.",
            _schema({**_CAMERA_PROPERTIES, **_DIRECTION_PROPERTIES, **_PICTURE_PROPERTIES}),
            capture_handler(_capture_viewport),
            annotations={"readOnlyHint": True},
        )
    )
    tools.register(
        protocol.ToolSpec(
            "capture_multiview",
            f"Take up to {MAX_VIEWS} labeled pictures of a document from different sides in one "
            "call; by default isometric, front, top and right.",
            _schema(
                {
                    **_CAMERA_PROPERTIES,
                    "views": {
                        "type": "array",
                        "items": {"type": "string", "enum": list(VIEW_NAMES)},
                        "minItems": 1,
                        "maxItems": MAX_VIEWS,
                        "default": list(_DEFAULT_MULTIVIEW),
                    },
                    **_PICTURE_PROPERTIES,
                }
            ),
            capture_handler(_capture_multiview),
            annotations={"readOnlyHint": True},
        )
    )
