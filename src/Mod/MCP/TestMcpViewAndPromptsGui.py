# SPDX-License-Identifier: LGPL-2.1-or-later

"""GUI tests of the view capture tools, the server instructions and the prompts.

Run them in the desktop application with its own, empty user directory, with
``CI`` unset::

    FREECAD_USER_HOME="$(mktemp -d)" FreeCAD -t TestMcpViewAndPromptsGui

The pictures are decoded and their pixels are checked.
"""

import base64
import json
import os
import subprocess
import tempfile
import time
import unittest
from unittest import mock

import FreeCAD
import FreeCADGui
import PartGui  # noqa: F401  (view providers of the test objects)
from pivy import coin
from PySide6 import QtCore, QtGui

from mcpserver import config, dispatcher, prompts, protocol, tools_view

_VIEW_PARAMETERS = "User parameter:BaseApp/Preferences/View"
_PROCESS_TIMEOUT = 180

_RED = (1.0, 0.0, 0.0)
_GREEN = (0.0, 1.0, 0.0)
_BLUE = (0.0, 0.0, 1.0)
_YELLOW = (1.0, 1.0, 0.0)
_MAGENTA = (1.0, 0.0, 1.0)
_CYAN = (0.0, 1.0, 1.0)
# (axis, positive side) of a cube face to its color.
_FACE_COLORS = {
    (1, False): _RED,
    (1, True): _GREEN,
    (2, True): _BLUE,
    (2, False): _YELLOW,
    (0, True): _MAGENTA,
    (0, False): _CYAN,
}
_PRESET_COLORS = {
    "front": _RED,
    "back": _GREEN,
    "top": _BLUE,
    "bottom": _YELLOW,
    "right": _MAGENTA,
    "left": _CYAN,
}

_HEADLESS_SCRIPT = """
import sys
import traceback

try:
    from mcpserver.protocol import (
        PromptRegistry,
        ResourceRegistry,
        ToolRegistry,
        load_registered_providers,
    )

    tools, resources, prompts = ToolRegistry(), ResourceRegistry(), PromptRegistry()
    load_registered_providers(tools, resources, prompts)
    names = {spec.name for spec in tools.specs()}
    assert not names & {"set_camera_view", "capture_viewport", "capture_multiview"}, names
    assert len(prompts.specs()) >= 4
    assert prompts.get_instructions()
    print("HEADLESS_OMIT_OK")
except Exception:
    traceback.print_exc()
    sys.exit(1)
"""


def _process_events():
    for _ in range(3):
        QtCore.QCoreApplication.processEvents()


def _matte(color):
    """A material without highlights: channels that are 0 in ``color`` stay dark.

    Only the diffuse color can differ from face to face.
    """
    material = FreeCAD.Material()
    material.DiffuseColor = color
    material.AmbientColor = (0.0, 0.0, 0.0)
    material.SpecularColor = (0.0, 0.0, 0.0)
    material.EmissiveColor = (0.0, 0.0, 0.0)
    material.Shininess = 0.0
    material.Transparency = 0.0
    return material


class _Picture:
    """A decoded PNG with fast access to its pixels."""

    def __init__(self, data):
        image = QtGui.QImage.fromData(data, "PNG")
        if image.isNull():
            raise AssertionError("not a PNG")
        image = image.convertToFormat(QtGui.QImage.Format.Format_RGB32)
        self.width = image.width()
        self.height = image.height()
        self._stride = image.bytesPerLine()
        self._bytes = bytes(image.constBits())

    def rgb(self, x, y):
        offset = y * self._stride + 4 * x
        blue, green, red = self._bytes[offset : offset + 3]
        return red, green, blue

    def center(self):
        return self.rgb(self.width // 2, self.height // 2)

    def border(self):
        for x in range(self.width):
            yield self.rgb(x, 0)
            yield self.rgb(x, self.height - 1)
        for y in range(self.height):
            yield self.rgb(0, y)
            yield self.rgb(self.width - 1, y)

    def silhouette(self):
        """Return ``(pixels, box width, box height)`` of what is not white."""
        count = 0
        xs = []
        ys = []
        for y in range(self.height):
            for x in range(self.width):
                if self.rgb(x, y) != (255, 255, 255):
                    count += 1
                    xs.append(x)
                    ys.append(y)
        if not count:
            return 0, 0, 0
        return count, max(xs) - min(xs) + 1, max(ys) - min(ys) + 1


class _ViewTestCase(unittest.TestCase):
    def setUp(self):
        self.tools = protocol.ToolRegistry()
        self.resources = protocol.ResourceRegistry()
        self.prompts = protocol.PromptRegistry()
        protocol.load_registered_providers(self.tools, self.resources, self.prompts)
        self.engine = protocol.McpProtocolEngine(self.tools, self.resources, self.prompts)

        parameters = FreeCAD.ParamGet(_VIEW_PARAMETERS)
        previous = parameters.GetString("SavePicture")

        def restore_preference():
            if previous:
                parameters.SetString("SavePicture", previous)
            else:
                parameters.RemString("SavePicture")

        self.addCleanup(restore_preference)
        existing = set(FreeCAD.listDocuments())

        def close_documents():
            FreeCADGui.Selection.clearSelection()
            for name in set(FreeCAD.listDocuments()) - existing:
                FreeCAD.closeDocument(name)
            _process_events()

        self.addCleanup(close_documents)

    # -- documents --

    def new_document(self, name):
        document = FreeCAD.newDocument(name)
        _process_events()
        return document

    def box(self, document, name, size, position=(0, 0, 0), color=None):
        obj = document.addObject("Part::Box", name)
        obj.Length, obj.Width, obj.Height = size
        obj.Placement.Base = FreeCAD.Vector(*position)
        document.recompute()
        if color:
            obj.ViewObject.ShapeAppearance = (_matte(color),)
        return obj

    def view_of(self, document):
        return tools_view.resolve_document_3d_view(document.Name).view

    def settle(self, document, preset="viewIsometric"):
        """Give the view a known camera and an unmodified document."""
        _process_events()
        view = self.view_of(document)
        view.setAnimationEnabled(False)
        getattr(view, preset)()
        view.fitAll()
        view.setAnimationEnabled(True)
        _process_events()
        FreeCADGui.getDocument(document.Name).Modified = False
        return view

    def state(self, document):
        view = self.view_of(document)
        return {
            "camera": tools_view.snapshot_camera(view),
            "animation": view.isAnimationEnabled(),
            "display": {o.Name: o.ViewObject.DisplayMode for o in document.Objects},
            "visibility": {o.Name: o.ViewObject.Visibility for o in document.Objects},
            "modified": FreeCADGui.getDocument(document.Name).Modified,
            "save_picture": FreeCAD.ParamGet(_VIEW_PARAMETERS).GetString("SavePicture"),
            "navicube": view.getViewer().isEnabledNaviCube(),
            "cross": view.isCornerCrossVisible(),
            "selection": [
                (entry.ObjectName, tuple(entry.SubElementNames))
                for entry in FreeCADGui.Selection.getSelectionEx(document.Name, 0)
            ],
        }

    def assert_camera(self, actual, expected):
        self.assertEqual(actual.camera_type, expected.camera_type)
        self.assertEqual(actual.viewport_mapping, expected.viewport_mapping)
        for name in ("position", "orientation"):
            for left, right in zip(getattr(actual, name), getattr(expected, name)):
                self.assertAlmostEqual(left, right, places=4, msg=name)
        for name in (
            "aspect_ratio",
            "near_distance",
            "far_distance",
            "focal_distance",
            "height",
        ):
            self.assertAlmostEqual(
                getattr(actual, name), getattr(expected, name), places=4, msg=name
            )

    def assert_state(self, document, expected):
        actual = self.state(document)
        self.assert_camera(actual.pop("camera"), expected["camera"])
        self.assertEqual(actual, {k: v for k, v in expected.items() if k != "camera"})

    # -- requests --

    def request(self, method, params=None):
        message = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
        return self.engine.handle(message)

    def call(self, tool, **arguments):
        return self.request("tools/call", {"name": tool, "arguments": arguments})

    def captures(self, tool, **arguments):
        """Return ``[(facts, png bytes)]`` of a successful capture."""
        result = self.call(tool, **arguments)["result"]
        self.assertFalse(result["isError"], result["content"])
        self.assertNotIn("structuredContent", result)
        content = result["content"]
        kinds = [block["type"] for block in content]
        self.assertEqual(kinds, ["text", "image"] * (len(content) // 2))
        pairs = []
        for text, image in zip(content[::2], content[1::2]):
            self.assertEqual(image["mimeType"], "image/png")
            self.assertNotIn(image["data"][:64], text["text"])
            self.assertNotIn("iVBOR", text["text"])
            pairs.append((json.loads(text["text"]), base64.b64decode(image["data"])))
        return pairs

    def capture(self, **arguments):
        (pair,) = self.captures("capture_viewport", **arguments)
        return pair[0], _Picture(pair[1])

    def refused(self, code, tool, **arguments):
        result = self.call(tool, **arguments)["result"]
        self.assertTrue(result["isError"], tool)
        self.assertEqual([block["type"] for block in result["content"]], ["text"])
        if tool.startswith("capture_"):
            self.assertNotIn("structuredContent", result)
        error = json.loads(result["content"][0]["text"])["error"]
        self.assertEqual(error["code"], code, error)
        return error

    def assert_color(self, rgb, color):
        for value, wanted in zip(rgb, color):
            if wanted:
                self.assertGreater(value, 110, f"{rgb} is not {color}")
            else:
                self.assertLess(value, 60, f"{rgb} is not {color}")


class TestMcpPrompts(_ViewTestCase):
    def test_prompts_and_instructions(self):
        meta = {
            protocol.META_PROTOCOL_VERSION: protocol.STATELESS_PROTOCOL_VERSION,
            protocol.META_CLIENT_CAPABILITIES: {},
        }
        discovered = self.request("server/discover", {"_meta": meta})["result"]
        initialized = self.request(
            "initialize",
            {
                "protocolVersion": protocol.PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "1"},
            },
        )["result"]
        for result in (discovered, initialized):
            self.assertEqual(result["instructions"], prompts.INSTRUCTIONS)
        for words in ("mm", "deg", "sight loop", "state_token", "allow_clear_redo", "orkspace"):
            self.assertIn(words, prompts.INSTRUCTIONS)

        listed = self.request("prompts/list")["result"]["prompts"]
        names = {entry["name"] for entry in listed}
        expected = {
            "parametric_part_workflow",
            "sketch_and_pad_workflow",
            "inspect_and_fix_model",
            "prepare_for_manufacturing_export",
        }
        self.assertLessEqual(expected, names)
        for entry in listed:
            arguments = {argument["name"]: "MARKER" for argument in entry.get("arguments", [])}
            reply = self.request("prompts/get", {"name": entry["name"], "arguments": arguments})
            self.assertIn("MARKER", reply["result"]["messages"][0]["content"]["text"])
            self.assertIn("result", self.request("prompts/get", {"name": entry["name"]}))

    def test_headless_omits_view_tools(self):
        executable = os.path.join(FreeCAD.getHomePath(), "bin", "FreeCADCmd")
        with tempfile.TemporaryDirectory() as raw:
            directory = os.path.realpath(raw)
            script = os.path.join(directory, "probe.FCMacro")
            with open(script, "w", encoding="utf-8") as stream:
                stream.write(_HEADLESS_SCRIPT)
            process = subprocess.run(
                [
                    executable,
                    "--user-cfg",
                    os.path.join(directory, "user.cfg"),
                    "--system-cfg",
                    os.path.join(directory, "system.cfg"),
                    script,
                ],
                env={**os.environ, "FREECAD_USER_HOME": directory},
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=_PROCESS_TIMEOUT,
            )
        output = process.stdout + process.stderr
        self.assertEqual(process.returncode, 0, output[-2000:])
        self.assertIn("HEADLESS_OMIT_OK", output.splitlines(), output[-2000:])


class TestMcpViewCapture(_ViewTestCase):
    def colored_cube(self):
        document = self.new_document("McpCube")
        cube = self.box(document, "Cube", (10, 10, 10))
        middle = FreeCAD.Vector(5, 5, 5)
        materials = []
        for face in cube.Shape.Faces:
            offset = face.CenterOfMass - middle
            axis = max(range(3), key=lambda i: abs(offset[i]))
            materials.append(_matte(_FACE_COLORS[(axis, offset[axis] > 0)]))
        cube.ViewObject.ShapeAppearance = materials
        return document

    def test_colored_cube_exact_size_with_grab_framebuffer(self):
        FreeCAD.ParamGet(_VIEW_PARAMETERS).SetString("SavePicture", "GrabFramebuffer")
        document = self.colored_cube()
        view = self.settle(document, "viewTrimetric")
        self.assertTrue(view.isAnimationEnabled())
        before = self.state(document)
        self.assertEqual(before["save_picture"], "GrabFramebuffer")

        for width, height in ((480, 240), (240, 480)):
            for preset in (*_PRESET_COLORS, "isometric"):
                with self.subTest(preset=preset, width=width):
                    facts, picture = self.capture(
                        document=document.Name, view=preset, width=width, height=height
                    )
                    self.assertEqual((picture.width, picture.height), (width, height))
                    self.assertEqual((facts["width"], facts["height"]), (width, height))
                    self.assertEqual(facts["document"], document.Name)
                    self.assertEqual(facts["view"], preset)
                    self.assertEqual(facts["background"], "White")
                    self.assertEqual(facts["camera_type"], "Orthographic")
                    self.assertEqual(len(facts["view_direction"]), 3)
                    self.assertEqual(len(facts["up_direction"]), 3)
                    pixels, box_width, box_height = picture.silhouette()
                    self.assertGreater(pixels, 1000)
                    self.assertEqual(set(picture.border()), {(255, 255, 255)})
                    if preset in _PRESET_COLORS:
                        self.assert_color(picture.center(), _PRESET_COLORS[preset])
                        # A 10 mm face seen head on gives the scale of the picture.
                        for extent in (box_width, box_height):
                            self.assertAlmostEqual(extent * facts["mm_per_pixel"], 10.0, delta=0.4)
                    self.assert_state(document, before)

    def test_multiview_default_order(self):
        document = self.colored_cube()
        self.settle(document)
        before = self.state(document)
        pairs = self.captures("capture_multiview", document=document.Name, width=160, height=120)
        self.assertEqual(
            [facts["view"] for facts, _ in pairs], ["isometric", "front", "top", "right"]
        )
        self.assert_color(_Picture(pairs[1][1]).center(), _RED)
        self.assert_color(_Picture(pairs[2][1]).center(), _BLUE)
        self.assert_color(_Picture(pairs[3][1]).center(), _MAGENTA)
        self.assert_state(document, before)

    def test_non_active_document_is_the_one_captured(self):
        first = self.new_document("DocA")
        self.box(first, "Pillar", (6, 6, 60))
        self.settle(first, "viewFront")
        second = self.new_document("DocB")
        self.box(second, "LongLeg", (60, 10, 3))
        self.box(second, "ShortLeg", (10, 30, 3), (0, 10, 0))
        self.settle(second, "viewRight")
        FreeCAD.setActiveDocument(second.Name)
        FreeCADGui.Selection.addSelection(second.Name, "LongLeg")
        _process_events()
        FreeCADGui.getDocument(second.Name).Modified = False
        before = {document.Name: self.state(document) for document in (first, second)}

        shapes = {}
        for name in (first.Name, second.Name):
            for view in ("top", "isometric"):
                facts, picture = self.capture(document=name, view=view, width=320, height=320)
                self.assertEqual(facts["document"], name)
                shapes[name, view] = picture.silhouette()
                self.assertEqual(FreeCAD.ActiveDocument.Name, second.Name)

        pixels, width, height = shapes["DocA", "top"]
        self.assertAlmostEqual(width / height, 1.0, delta=0.15)
        self.assertGreater(pixels / (width * height), 0.9)
        pixels, width, height = shapes["DocB", "top"]
        self.assertAlmostEqual(width / height, 1.5, delta=0.15)
        self.assertLess(pixels / (width * height), 0.6)
        _, width, height = shapes["DocA", "isometric"]
        self.assertGreater(height / width, 3)
        _, width, height = shapes["DocB", "isometric"]
        self.assertGreater(width / height, 1)
        for document in (first, second):
            self.assert_state(document, before[document.Name])

    def test_missing_document_no_view_and_limits(self):
        document = self.new_document("McpLimits")
        self.box(document, "Box", (10, 10, 10))
        self.settle(document)
        hidden = FreeCAD.newDocument("McpHidden", hidden=True)
        FreeCAD.setActiveDocument(document.Name)

        with mock.patch.object(tools_view, "_save_image", wraps=tools_view._save_image) as save:
            for tool in ("capture_viewport", "capture_multiview", "set_camera_view"):
                self.refused("DOCUMENT_NOT_FOUND", tool, document="McpNoSuchDocument")
                self.refused("NO_3D_VIEW", tool, document=hidden.Name)
            for arguments in ({"width": 1569}, {"height": 1569}, {"width": 63}):
                reply = self.call("capture_viewport", **arguments)
                self.assertEqual(reply["error"]["code"], protocol.INVALID_PARAMS)
            reply = self.call("capture_multiview", views=["top"] * 7)
            self.assertEqual(reply["error"]["code"], protocol.INVALID_PARAMS)
            self.refused(
                "PAYLOAD_LIMIT_EXCEEDED",
                "capture_multiview",
                views=["top"] * 6,
                width=1568,
                height=1568,
            )
            self.refused("OBJECT_NOT_FOUND", "capture_viewport", isolate_objects=["Nothing"])
            self.refused("INVALID_ARGUMENT", "capture_viewport", up_direction=[0, 0, 1])
            self.assertEqual(save.call_count, 0)

            # The byte limit is only known after rendering: nothing partial is sent.
            before = self.state(document)
            with mock.patch.object(tools_view, "MAX_TOTAL_ENCODED_BYTES", 100):
                self.refused("PAYLOAD_LIMIT_EXCEEDED", "capture_multiview")
            self.assertEqual(save.call_count, 1)
            self.assert_state(document, before)

    def test_isolation_hides_others_and_restores(self):
        document = self.new_document("McpIsolate")
        self.box(document, "Target", (10, 10, 10), color=_RED)
        self.box(document, "Other", (30, 30, 30), (100, 0, 0), color=_BLUE)
        datum = document.addObject("Part::DatumPlane", "Datum")
        document.recompute()
        datum.ViewObject.Visibility = True
        self.settle(document, "viewFront")
        FreeCADGui.Selection.addSelection(document.Name, "Other")
        _process_events()
        FreeCADGui.getDocument(document.Name).Modified = False
        before = self.state(document)
        during = []
        real_save = tools_view._save_image

        def save(*arguments):
            during.append({o.Name: o.ViewObject.Visibility for o in document.Objects})
            real_save(*arguments)

        with mock.patch.object(tools_view, "_save_image", save):
            _, picture = self.capture(
                document=document.Name,
                view="front",
                isolate_objects=["Target"],
                width=200,
                height=200,
            )
        self.assertEqual(during, [{"Target": True, "Other": False, "Datum": False}])
        self.assert_color(picture.center(), _RED)
        _, width, _ = picture.silhouette()
        self.assertGreater(width, 90)  # fitted to the target alone
        self.assert_state(document, before)

    def test_edit_mode_allows_only_the_passive_capture(self):
        document = self.new_document("McpEdit")
        self.box(document, "Box", (10, 10, 10))
        view = self.settle(document)
        view.setAnimationEnabled(False)
        view.setCameraType("Perspective")
        view.viewIsometric()
        view.fitAll()
        view.zoomIn()
        view.zoomIn()
        gui_document = FreeCADGui.getDocument(document.Name)
        gui_document.setEdit("Box", 0)

        def leave_edit():
            gui_document.resetEdit()
            FreeCADGui.Control.closeDialog()
            _process_events()

        self.addCleanup(leave_edit)
        _process_events()
        self.assertIsNotNone(gui_document.getInEdit())
        before = self.state(document)

        facts, picture = self.capture(document=document.Name, width=300, height=200)
        self.assertEqual((picture.width, picture.height), (300, 200))
        self.assertEqual(facts["view"], "current")
        self.assertEqual(facts["camera_type"], "Perspective")
        self.assertNotIn("mm_per_pixel", facts)
        self.assertGreater(picture.silhouette()[0], 100)
        self.assert_state(document, before)

        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        store = config.AuthStore(temporary.name)
        token = store.get_or_create_token()
        executor = dispatcher.DirectExecutor(store)
        requests = (
            ("set_camera_view", {"view": "top"}),
            ("set_selection", {"items": [{"object": "Box"}]}),
            ("clear_selection", {}),
        )
        for tool, arguments in requests:
            context = protocol.RequestContext(
                token=token,
                token_version=store.verify_token(token)[1],
                method="tools/call",
                tool_name=tool,
                mutates=self.tools.get(tool).mutates,
                target_doc_name=document.Name,
                deadline=time.monotonic() + 30,
                protocol_version=protocol.PROTOCOL_VERSION,
            )
            with self.assertRaises(protocol.McpError) as caught:
                executor(context, lambda: self.call(tool, document=document.Name, **arguments))
            self.assertEqual(caught.exception.data["error"], "BUSY", tool)

        self.refused("BUSY", "set_camera_view", document=document.Name, view="top")
        for options in (
            {"view": "top"},
            {"fit_all": True},
            {"isolate_objects": ["Box"]},
            {"camera_type": "Orthographic"},
            {"display_mode": "Wireframe"},
        ):
            self.refused("BUSY", "capture_viewport", document=document.Name, **options)
        self.refused("BUSY", "capture_multiview", document=document.Name)
        self.assert_state(document, before)

    def test_failure_on_second_capture_restores_everything(self):
        FreeCAD.ParamGet(_VIEW_PARAMETERS).SetString("SavePicture", "GrabFramebuffer")
        document = self.new_document("McpFailure")
        box = self.box(document, "Box", (10, 10, 10))
        other = self.box(document, "Other", (10, 10, 10), (30, 0, 0))
        self.settle(document)
        before = self.state(document)
        paths = []
        during = []
        real_save = tools_view._save_image

        def save(view, path, *arguments):
            paths.append(path)
            during.append(
                (
                    tools_view.snapshot_camera(view).orientation,
                    box.ViewObject.DisplayMode,
                    other.ViewObject.Visibility,
                    view.isAnimationEnabled(),
                    FreeCAD.ParamGet(_VIEW_PARAMETERS).GetString("SavePicture", "NO_KEY"),
                )
            )
            if len(paths) == 2:
                raise RuntimeError("forced failure")
            real_save(view, path, *arguments)

        with mock.patch.object(tools_view, "_save_image", save):
            error = self.refused(
                "CAPTURE_FAILED",
                "capture_multiview",
                document=document.Name,
                views=["top", "front"],
                isolate_objects=["Box"],
                display_mode="Shaded",
                width=200,
                height=150,
            )
        self.assertIn("forced failure", error["message"])
        self.assertEqual(len(paths), 2)
        orientation, display_mode, visible, animation, preference = during[0]
        self.assertNotEqual(orientation, before["camera"].orientation)
        self.assertEqual(display_mode, "Shaded")
        self.assertFalse(visible)
        self.assertFalse(animation)
        self.assertEqual(preference, "NO_KEY")
        for path in paths:
            self.assertFalse(os.path.exists(os.path.dirname(path)), path)
        self.assert_state(document, before)

    def test_set_camera_view_persists_and_custom_direction(self):
        document = self.new_document("McpCamera")
        self.box(document, "Box", (10, 20, 30))
        view = self.settle(document)

        result = self.call("set_camera_view", view="top", camera_type="Orthographic", fit_all=True)
        result = result["result"]
        self.assertFalse(result["isError"], result)
        facts = result["structuredContent"]
        self.assertEqual(facts["view_direction"], [0.0, 0.0, -1.0])
        self.assertEqual(facts["up_direction"], [0.0, 1.0, 0.0])
        self.assertEqual(view.getCameraType(), "Orthographic")
        self.assertAlmostEqual(view.getViewDirection().z, -1.0, places=5)
        self.assertTrue(view.isAnimationEnabled())

        before = self.state(document)
        facts, picture = self.capture(
            view_direction=[1, 0, 0], up_direction=[0, 0, 1], width=200, height=200
        )
        self.assertEqual(facts["view"], "custom")
        self.assertEqual(facts["view_direction"], [1.0, 0.0, 0.0])
        self.assertEqual(facts["up_direction"], [0.0, 0.0, 1.0])
        _, width, height = picture.silhouette()
        self.assertAlmostEqual(height / width, 1.5, delta=0.1)
        self.assert_state(document, before)

        # The passive capture keeps the camera, here the one just set.
        facts, _ = self.capture(width=128, height=128)
        self.assertEqual(facts["view"], "current")
        self.assertEqual(facts["view_direction"], [0.0, 0.0, -1.0])
        self.assert_state(document, before)

    def test_every_save_picture_preference_is_bypassed_and_restored(self):
        parameters = FreeCAD.ParamGet(_VIEW_PARAMETERS)
        document = self.new_document("McpBackends")
        self.box(document, "Box", (10, 10, 10), color=_RED)
        self.settle(document, "viewFront")
        real_save = tools_view._save_image
        during = []

        def save(*arguments):
            during.append(parameters.GetString("SavePicture", "NO_KEY"))
            real_save(*arguments)

        preferences = (
            "CoinOffscreenRenderer",
            "GrabFramebuffer",
            "FramebufferObject",
            "<absent>",
            "a",
            "",
            None,
        )
        for preference in preferences:
            with self.subTest(preference=preference):
                if preference is None:
                    parameters.RemString("SavePicture")
                else:
                    parameters.SetString("SavePicture", preference)
                with mock.patch.object(tools_view, "_save_image", save):
                    _, picture = self.capture(
                        document=document.Name, view="front", width=256, height=128
                    )
                self.assertEqual(during.pop(), "NO_KEY")
                self.assertEqual((picture.width, picture.height), (256, 128))
                self.assert_color(picture.center(), _RED)
                _, picture = self.capture(document=document.Name, width=256, height=128)
                self.assert_color(picture.center(), _RED)
                self.assertEqual(
                    parameters.GetString("SavePicture", "NO_KEY"),
                    "NO_KEY" if preference is None else preference,
                )

    def test_passive_capture_shows_the_scene_as_it_is_now(self):
        document = self.new_document("McpClipping")
        self.box(document, "Box", (10, 10, 10), color=_RED)
        view = self.settle(document, "viewFront")
        camera = tools_view.snapshot_camera(view)
        # Added in front of the near clipping plane, and not painted on screen yet.
        self.box(document, "Slab", (10, 1, 10), (0, -15, 0), color=_BLUE)
        _, picture = self.capture(document=document.Name, width=240, height=240)
        self.assert_color(picture.center(), _BLUE)
        self.assertEqual(tools_view.snapshot_camera(view).position, camera.position)
        self.assertEqual(tools_view.snapshot_camera(view).height, camera.height)

    def test_passive_capture_touches_no_display_setting(self):
        document = self.new_document("McpPassive")
        self.box(document, "Box", (10, 10, 10), color=_RED)
        view = self.settle(document, "viewFront")
        view.setCornerCrossVisible(True)
        view.getViewer().setEnabledNaviCube(True)
        _process_events()
        before = self.state(document)
        scene = view.getViewer().getSoRenderManager().getSceneGraph()
        camera = view.getCameraNode()
        index = scene.findChild(camera)

        def cube_nodes():
            holders = coin.SoNodeList()
            coin.SoNode.getByName(coin.SbName("naviCubeAnnotation"), holders)
            return sum(holders[i].getNumChildren() for i in range(holders.getLength()))

        cubes = cube_nodes()
        self.assertGreater(cubes, 0)
        real_save = tools_view._save_image
        during = []

        def save(*arguments):
            during.append(
                (
                    view.isCornerCrossVisible(),
                    view.getViewer().isEnabledNaviCube(),
                    scene.findChild(camera),
                )
            )
            real_save(*arguments)

        with mock.patch.object(tools_view, "_save_image", save):
            # Small enough that a navigation cube would cover the model.
            for background, empty in (("White", 255), ("Black", 0)):
                _, picture = self.capture(
                    document=document.Name, width=128, height=128, background=background
                )
                self.assert_color(picture.center(), _RED)
                self.assertEqual(set(picture.border()), {(empty, empty, empty)})
        self.assertEqual(during, [(True, True, index)] * 2)
        self.assertEqual(cube_nodes(), cubes)
        self.assert_state(document, before)

        failure = RuntimeError("forced failure")
        with mock.patch.object(tools_view, "_save_image", side_effect=failure):
            self.refused("CAPTURE_FAILED", "capture_viewport", document=document.Name)
        self.assertEqual(cube_nodes(), cubes)
        self.assertEqual(scene.findChild(view.getCameraNode()), index)
        self.assert_state(document, before)

    def test_transparent_background_keeps_white_parts_of_the_model(self):
        document = self.new_document("McpWhite")
        box = self.box(document, "Box", (10, 10, 10))
        material = _matte((0.0, 0.0, 0.0))
        material.EmissiveColor = (1.0, 1.0, 1.0)
        box.ViewObject.ShapeAppearance = (material,)
        self.settle(document, "viewTop")
        before = self.state(document)
        for view in ("current", "top"):
            with self.subTest(view=view):
                ((_, data),) = self.captures(
                    "capture_viewport",
                    document=document.Name,
                    view=view,
                    width=256,
                    height=128,
                    background="Transparent",
                )
                image = QtGui.QImage.fromData(data, "PNG")
                self.assertEqual((image.width(), image.height()), (256, 128))
                self.assertEqual(image.pixelColor(0, 0).alpha(), 0)
                self.assertEqual(image.pixelColor(128, 64).getRgb(), (255, 255, 255, 255))
                self.assert_state(document, before)

    def test_scale_is_right_with_another_viewport_mapping(self):
        document = self.new_document("McpMapping")
        self.box(document, "Box", (10, 10, 10))
        view = self.settle(document, "viewTop")
        view.getCameraNode().viewportMapping.setValue(coin.SoCamera.LEAVE_ALONE)
        FreeCADGui.getDocument(document.Name).Modified = False
        before = self.state(document)
        for width, height in ((512, 256), (256, 512)):
            for options in ({}, {"view": "current", "fit_all": True}):
                with self.subTest(width=width, options=options):
                    facts, picture = self.capture(
                        document=document.Name, width=width, height=height, **options
                    )
                    # The lines of the edges add up to 3 pixels, whatever the scale is.
                    for extent in picture.silhouette()[1:]:
                        self.assertAlmostEqual(extent, 10.0 / facts["mm_per_pixel"], delta=3)
                    self.assert_state(document, before)

    def test_locked_rotation_is_reported(self):
        document = self.new_document("McpLocked")
        self.box(document, "Box", (10, 20, 30))
        view = self.settle(document, "viewFront")
        navigation = view.getViewer().getNavigationStyle()
        navigation.setOrientationLocked(True)
        self.addCleanup(navigation.setOrientationLocked, False)
        before = self.state(document)
        for tool in ("set_camera_view", "capture_viewport"):
            for options in ({"view": "top"}, {"view_direction": [1, 0, 0]}):
                self.refused("CAMERA_LOCKED", tool, document=document.Name, **options)
                self.assert_state(document, before)

    def test_camera_update_keeps_the_redo_history(self):
        document = self.new_document("McpHistory")
        self.box(document, "Box", (10, 10, 10))
        self.settle(document, "viewFront")
        document.UndoMode = 1
        document.openTransaction("marker")
        document.addObject("App::FeaturePython", "Marker")
        document.commitTransaction()
        document.undo()
        _process_events()
        counts = (document.UndoCount, document.RedoCount)
        self.assertGreater(counts[1], 0)
        result = self.call("set_camera_view", document=document.Name, view="top")["result"]
        self.assertFalse(result["isError"], result)
        self.assertEqual((document.UndoCount, document.RedoCount), counts)
        self.assertIn("set_camera_view", prompts.INSTRUCTIONS)
