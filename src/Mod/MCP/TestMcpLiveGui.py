# SPDX-License-Identifier: LGPL-2.1-or-later

"""GUI tests of the status rectangle and of building a model in front of the user.

Run them in the desktop application with its own, empty user directory, as the
docstring of ``TestMcpIntegrationGui`` describes, and with the main window in view:
what is not visible is not shown step by step.
"""

import concurrent.futures
import contextlib
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import FreeCAD
import FreeCADGui
from pivy import coin
from PySide6 import QtCore, QtWidgets

import TestMcpIntegrationGui
from mcpserver import config, lifecycle, live, protocol, status_indicator

_TIMEOUT = 60
_PLATE = [
    {"type": "rectangle", "corner": [0, 0], "width": 40, "height": 20},
    {"type": "circle", "center": [20, 10], "radius": 5},
]


def _context(token="", version=0):
    return protocol.RequestContext(
        token=token,
        token_version=version,
        method="tools/call",
        tool_name=None,
        mutates=False,
        target_doc_name=None,
        deadline=time.monotonic() + _TIMEOUT,
        protocol_version="",
    )


def _pump(finished, timeout_sec=_TIMEOUT):
    deadline = time.monotonic() + timeout_sec
    while not finished():
        if time.monotonic() > deadline:
            raise AssertionError(f"not finished after {timeout_sec} seconds")
        QtCore.QCoreApplication.processEvents()
        time.sleep(0.002)


class TestMcpStatusIndicator(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.manager = lifecycle.MCPServerManager(
            config.AuthStore(temporary.name), log=lambda message: None
        )
        self.addCleanup(self.manager.stop)
        self.window = QtWidgets.QMainWindow()
        self.addCleanup(self.window.deleteLater)
        self.window.show()

    def color(self, indicator):
        # Beside the text.
        return indicator.grab().toImage().pixelColor(8, 8).name()

    def test_the_main_window_has_one_beside_undo(self):
        window = FreeCADGui.getMainWindow()
        (indicator,) = window.findChildren(QtWidgets.QWidget, status_indicator.OBJECT_NAME)
        self.assertTrue(indicator.isVisible())
        tools = window.findChild(QtWidgets.QWidget, "titleBarTools")
        if tools is None:
            self.assertIs(indicator.parentWidget(), window.statusBar())
            return
        self.assertIs(indicator.parentWidget(), tools)
        others = [
            button for button in tools.findChildren(QtWidgets.QToolButton) if button.isVisible()
        ]
        self.assertTrue(others)
        gap = min(button.x() for button in others) - indicator.geometry().right()
        self.assertGreaterEqual(gap, 20)

    def test_colors_follow_the_server(self):
        indicator = status_indicator.install(self.window, self.manager)
        colors = status_indicator.COLORS
        self.assertEqual(self.color(indicator), colors["off"])
        self.manager.start(0)
        self.assertEqual(self.color(indicator), colors["idle"])
        self.manager.pause()
        self.assertEqual(self.color(indicator), colors["paused"])
        self.manager.resume()
        self.assertEqual(self.color(indicator), colors["idle"])

        seen = []
        token = self.manager.auth_store.get_or_create_token()
        context = _context(token, self.manager.auth_store.verify_token(token)[1])
        done = concurrent.futures.Future()

        def call():
            try:
                done.set_result(
                    self.manager._dispatcher(context, lambda: seen.append(self.color(indicator)))
                )
            except BaseException as error:
                done.set_exception(error)

        threading.Thread(target=call, daemon=True).start()
        _pump(done.done)
        done.result()
        self.assertEqual(seen, [colors["working"]])
        # It stays green for a moment, so that a short call can be seen.
        self.assertEqual(self.color(indicator), colors["working"])
        _pump(lambda: indicator.activity() == "idle", status_indicator.LINGER_MSEC / 1000 + 2)
        self.manager.stop()
        self.assertEqual(self.color(indicator), colors["off"])

    def test_menu_controls_the_server(self):
        indicator = status_indicator.install(self.window, self.manager)

        def choose(index):
            actions = [a for a in indicator.create_menu().actions() if a.isEnabled() and a.text()]
            actions[index].trigger()

        self.manager.start(0)
        choose(0)
        self.assertEqual(indicator.activity(), "paused")
        choose(0)
        self.assertEqual(indicator.activity(), "idle")
        choose(1)
        self.assertEqual(indicator.activity(), "off")

    def test_a_deleted_indicator_is_forgotten(self):
        indicator = status_indicator.StatusIndicator(self.manager)
        self.assertEqual(len(self.manager._listeners), 1)
        indicator.deleteLater()
        QtCore.QCoreApplication.sendPostedEvents(indicator, QtCore.QEvent.DeferredDelete)
        self.assertEqual(self.manager._listeners, [])
        self.manager.start(0)


class _LiveTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        registries = (
            protocol.ToolRegistry(),
            protocol.ResourceRegistry(),
            protocol.PromptRegistry(),
        )
        protocol.load_registered_providers(*registries)
        cls.engine = protocol.McpProtocolEngine(*registries)

    def setUp(self):
        self.addCleanup(config.save_settings, config.load_settings())
        self.settings(live_build=True)
        self.document = FreeCAD.newDocument("McpLive")
        self.document.UndoMode = 1
        self.addCleanup(FreeCAD.closeDocument, self.document.Name)
        self.seen = []  # what the window showed at each repaint
        self.watch = QtCore.QTimer()
        self.watch.timeout.connect(self.look)
        self.watch.start(5)
        self.addCleanup(self.watch.stop)

    def settings(self, **changes):
        config.save_settings(config.Settings(live_step_msec=100, **changes))

    def look(self):
        pointer = live._pointers.get(None)
        editing = FreeCADGui.getDocument(self.document.Name).getInEdit()
        sketch = self.document.getObject("Plate")
        pad = self.document.getObject("Pad")
        self.seen.append(
            {
                "caption": pointer.caption() if pointer and pointer.isVisible() else None,
                "editing": editing is not None,
                "geometry": sketch.GeometryCount if sketch else 0,
                "length": round(pad.Length.Value, 3) if pad else None,
            }
        )

    def call(self, name, /, **arguments):
        response = self.engine.handle(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            },
            _context(),
        )
        self.assertIn("result", response, response)
        result = response["result"]
        self.assertFalse(result["isError"], json.dumps(result["structuredContent"]))
        return result["structuredContent"]


class TestMcpLiveBuild(_LiveTestCase):
    def build(self):
        body = self.call("create_body")["body"]
        sketch = self.call("create_sketch", body=body, support="XY_Plane", name="Plate")["sketch"]
        undo = self.document.UndoCount
        self.call("sketch_add_geometry", sketch=sketch, geometry=_PLATE)
        self.assertEqual(self.document.UndoCount, undo + 1)
        self.call("partdesign_pad", sketch=sketch, length=10, name="Pad")
        self.assertEqual(self.document.UndoCount, undo + 2)
        return self.document.getObject(body)

    def assert_right(self, body):
        self.assertAlmostEqual(body.Shape.Volume, 10 * (800 - 25 * 3.141592653589793), places=4)
        self.assertEqual(self.document.Pad.Length.Value, 10)
        self.assertIsNone(FreeCADGui.getDocument(self.document.Name).getInEdit())
        self.assertFalse(self.document.HasPendingTransaction)

    def test_a_sketch_is_seen_from_the_front(self):
        body = self.call("create_body")["body"]
        self.call("create_sketch", body=body, support="XZ_Plane", name="Plate")
        view = FreeCADGui.getDocument(self.document.Name).activeView()
        rotation = self.document.Plate.Placement.Rotation
        window = FreeCADGui.getMainWindow()
        facing, drawn = [], []

        def look():
            if self.document.Plate.GeometryCount == 5 and self.document.HasPendingTransaction:
                points = [FreeCAD.Vector(x, 0, z) for x in (0, 40) for z in (0, 20)]
                inside = all(live._in_window(view, point) for point in points)
                solver = [label.text() for label in window.findChildren(QtWidgets.QLabel)]
                drawn.append("Empty sketch" not in " ".join(solver))
                facing.append(inside and view.getCameraOrientation().isSame(rotation, 1e-3))

        self.watch.timeout.connect(look)
        self.call("sketch_add_geometry", sketch="Plate", geometry=_PLATE)
        self.assertTrue(facing and facing[-1], facing)
        self.assertTrue(drawn[-1], "the editor did not show the new geometry")

    def test_a_part_under_the_ribbon_is_brought_out(self):
        body = self.build()
        view = FreeCADGui.getDocument(self.document.Name).activeView()
        camera = view.getCameraNode()
        corners = live._corners(body.Shape)
        up = view.getCameraOrientation().multVec(FreeCAD.Vector(0, 1, 0))
        top = max(corners, key=lambda point: point.dot(up))
        # Move the part up in the view until its top is almost at the edge.
        for _ in range(200):
            position = FreeCAD.Vector(*camera.position.getValue().getValue())
            camera.position.setValue(*(position - up * camera.height.getValue() * 0.01))
            if view.getPointOnViewport(top)[1] > view.getSize()[1] * 0.96:
                break
        self.assertTrue(all(live._in_window(view, point) for point in corners))
        if all(live._uncovered(view, point) for point in corners):
            self.skipTest("nothing lies over the view here")
        with live.tool_call(_context()):
            live._aim(view, corners)
            self.assertTrue(all(live._uncovered(view, point) for point in corners))

            # What can be seen already stays where it is.
            before = camera.position.getValue().getValue()
            live._aim(view, corners)
            self.assertEqual(camera.position.getValue().getValue(), before)

    def test_a_copy_is_brought_into_view(self):
        body = self.build()
        view = FreeCADGui.getDocument(self.document.Name).activeView()
        place = FreeCAD.Vector(5000, 0, 0)
        self.assertIsNone(live._in_window(view, place))
        self.seen.clear()
        self.call("copy_object", object=body.Name, placements=[{"position": list(place)}])
        self.assertIsNotNone(live._in_window(view, place))
        self.assertTrue(any(step["caption"] for step in self.seen))

    def test_the_user_sees_every_step(self):
        self.assert_right(self.build())
        self.assertEqual(FreeCADGui.activeWorkbench().name(), "PartDesignWorkbench")
        # The rectangle was there before the circle, with the sketch open.
        drawn = {step["geometry"] for step in self.seen if step["editing"]}
        self.assertTrue({4, 5} <= drawn, drawn)
        lengths = [step["length"] for step in self.seen if step["length"] is not None]
        self.assertGreater(len(set(lengths)), 4, lengths)
        self.assertTrue(all(0 < length <= 10 for length in lengths), lengths)
        captions = {step["caption"] for step in self.seen} - {None}
        self.assertIn("rectangle", captions)
        self.assertGreater(len(captions), 3, captions)
        _pump(lambda: not live._pointers[None].isVisible(), 5)

    def test_undo_takes_back_one_whole_step(self):
        self.build()
        self.document.undo()
        self.assertIsNone(self.document.getObject("Pad"))
        self.assertEqual(self.document.Plate.GeometryCount, 5)
        self.document.undo()
        self.assertEqual(self.document.Plate.GeometryCount, 0)

    def test_off_shows_nothing_and_builds_the_same(self):
        self.settings(live_build=False)
        self.assert_right(self.build())
        self.assertFalse(any(step["editing"] for step in self.seen))
        self.assertEqual(
            {step["length"] for step in self.seen} - {None, 10}, set(), "no steps in between"
        )

    def test_a_refused_change_leaves_nothing_open(self):
        body = self.call("create_body")["body"]
        self.call("create_sketch", body=body, support="XY_Plane", name="Plate")
        self.call("sketch_add_geometry", sketch="Plate", geometry=[_PLATE[0]])
        # Opposite sides do not meet.
        corner = {"type": "fillet", "first": 0, "second": 2, "radius": 1}
        # The circle is drawn before the fillet fails.
        history = self.document.UndoCount
        with self.assertRaises(AssertionError):
            self.call("sketch_add_geometry", sketch="Plate", geometry=[_PLATE[1], corner])
        self.assertIn(5, {step["geometry"] for step in self.seen if step["editing"]})
        self.assertEqual(self.document.Plate.GeometryCount, 4)
        self.assertEqual(self.document.UndoCount, history)

        # Refused before it starts, so the editor must not even open.
        self.document.undo()
        self.seen.clear()
        with self.assertRaises(AssertionError):
            self.call("sketch_add_geometry", sketch="Plate", geometry=[_PLATE[1]])
        self.assertEqual(self.document.RedoCount, 1)
        self.assertFalse(any(step["editing"] for step in self.seen))
        self.assertIsNone(FreeCADGui.getDocument(self.document.Name).getInEdit())


class TestMcpShowMotion(_LiveTestCase):
    def look(self):
        super().look()
        arm = self.document.getObject("Arm")
        if arm is not None:
            self.seen[-1]["angle"] = round(arm.Placement.Rotation.Angle, 3)

    def test_motion_is_shown_and_ends_where_it_began(self):
        for name, size in (("Base", (40, 40, 5)), ("Arm", (60, 10, 5))):
            box = self.document.addObject("Part::Box", name)
            box.Length, box.Width, box.Height = size
        self.document.Arm.Placement.Base.z = 5
        self.document.recompute()
        assembly = self.call("assembly_create", components=["Base", "Arm"], ground="Base")
        joint = self.call(
            "assembly_add_joint",
            assembly=assembly["assembly"],
            type="Revolute",
            first={"object": "Base"},
            second={"object": "Arm"},
            at={"point": [5, 5, 5], "axis": [0, 0, 1]},
        )["joint"]
        # The tree shows them like joints that the user makes.
        for obj in self.document.Joints.Group:
            self.assertIn("Assembly_", obj.ViewObject.Proxy.getIcon())
        gui_document = FreeCADGui.getDocument(self.document.Name)
        gui_document.Modified = False
        undo = self.document.UndoCount
        self.seen.clear()
        self.call(
            "assembly_simulate",
            assembly=assembly["assembly"],
            motions=[{"joint": joint, "speed": 90}],
            steps=20,
        )
        angles = {step["angle"] for step in self.seen}
        self.assertGreater(len(angles), 10)
        self.assertAlmostEqual(max(angles), 1.571, 2)
        self.assertEqual(self.document.Arm.Placement.Rotation.Angle, 0)
        self.assertFalse(gui_document.Modified)
        self.assertEqual(self.document.UndoCount, undo)
        self.assertIsNone(self.document.getObject("McpSimulation"))


class TestMcpShowDrawing(_LiveTestCase):
    def test_page_is_in_front_until_the_model_goes_on(self):
        def shown():
            return hasattr(FreeCADGui.activeDocument().activeView(), "getPointOnViewport")

        self.document.addObject("Part::Box", "Box")
        self.document.recompute()
        page = self.call("techdraw_create_page")["page"]
        self.assertFalse(shown())
        self.seen.clear()
        view = self.call("techdraw_add_views", page=page, objects=["Box"], direction=[0, 0, 1])
        self.assertFalse(shown())
        self.assertEqual(FreeCADGui.activeWorkbench().name(), "TechDrawWorkbench")
        self.assertTrue(live._pointers[None].isVisible())
        self.assertEqual(len(view["views"]), 1)
        self.call("create_body")
        self.assertTrue(shown())


class TestMcpShowDraftAndMesh(_LiveTestCase):
    def test_new_curves_arrays_and_meshes_are_in_view(self):
        def in_view(name):
            obj = self.document.getObject(name)
            box = (obj.Mesh if hasattr(obj, "Mesh") else obj.Shape).BoundBox
            view = FreeCADGui.activeDocument().activeView()
            x, y = view.getPointOnViewport(box.Center)
            width, height = view.getSize()
            return 0 < x < width and 0 < y < height

        FreeCADGui.Selection.clearSelection()
        text = self.call(
            "draft_create_text",
            text="V4",
            size=10,
            depth=2,
            placement={"position": [900, 0, 0]},
        )["object"]
        self.assertTrue(in_view(text))
        self.assertEqual(FreeCADGui.activeWorkbench().name(), "DraftWorkbench")
        array = self.call(
            "draft_array", type="grid", object=text, counts=[1, 3, 1], spacing=[0, 20, 0]
        )["object"]
        self.assertTrue(in_view(array))
        # Draft selects what it makes; the selection belongs to the user.
        self.assertEqual(FreeCADGui.Selection.getSelection(), [])
        mesh = self.call("mesh_from_object", object=array)["object"]
        self.assertTrue(in_view(mesh))
        self.assertEqual(FreeCADGui.activeWorkbench().name(), "MeshWorkbench")

    def test_letters_that_a_font_lacks_are_refused(self):
        with self.assertRaisesRegex(AssertionError, "GLYPH_MISSING"):
            self.call("draft_create_text", text="\u4e2d", size=10, font="Arial")


class TestMcpShowMaterialAndMeasure(_LiveTestCase):
    def box(self):
        box = self.document.addObject("Part::Box", "Box")
        box.Length = 30
        self.document.recompute()
        return box

    def test_the_color_changes_only_if_wanted(self):
        view = self.box().ViewObject
        red = (1.0, 0.0, 0.0)
        view.ShapeColor = red
        self.call("material_assign", objects=["Box"], material="Aluminum-6061-T6")
        self.assertEqual(view.ShapeColor[:3], red)
        self.call(
            "material_assign", objects=["Box"], material="Steel-S235JR", change_color=True
        )
        self.assertNotEqual(view.ShapeColor[:3], red)
        self.document.undo()
        self.assertEqual(view.ShapeColor[:3], red)
        self.assertEqual(self.document.Box.ShapeMaterial.Name, "Aluminum-6061-T6")

    def test_a_body_and_its_features_have_one_color(self):
        body = self.document.addObject("PartDesign::Body", "Body")
        block = body.newObject("PartDesign::AdditiveBox", "Block")
        self.document.recompute()
        block.ViewObject.ShapeColor = body.ViewObject.ShapeColor = (0.0, 1.0, 0.0)
        for change_color, wanted in ((False, (0.0, 1.0, 0.0)), (True, (0.3, 0.3, 0.3))):
            self.call(
                "material_assign",
                objects=["Body"],
                material="Aluminum-6061-T6",
                change_color=change_color,
            )
            for obj in (body, block):
                for value, target in zip(obj.ViewObject.ShapeColor, wanted):
                    self.assertAlmostEqual(value, target, 2)

    def test_measurements_are_drawn_like_those_of_the_user(self):
        self.box()
        token = self.call("inspect_geometry", object="Box")["state_token"]
        references = [
            {"object": "Box", "subelement": face, "state_token": token}
            for face in ("Face1", "Face2")
        ]
        name = self.call("measure_add", type="distance", references=references)["object"]
        measurement = self.document.getObject(name)
        self.assertTrue(measurement.ViewObject.Visibility)
        self.assertIn("MeasureDistance", measurement.ViewObject.TypeId)
        group = self.document.Measurements
        self.assertEqual(group.ViewObject.TypeId, "MeasureGui::ViewProviderMeasureGroup")
        self.assertEqual(group.Group, [measurement])
        self.document.undo()
        self.assertIsNone(self.document.getObject("Measurements"))


class TestMcpShowCam(_LiveTestCase):
    def test_a_job_looks_and_works_like_one_of_the_user(self):
        plate = self.document.addObject("Part::Box", "Plate")
        plate.Length, plate.Width, plate.Height = 60, 40, 10
        self.document.recompute()
        objects = len(self.document.Objects)
        asked = []
        from PathScripts import PathUtils, PathUtilsGui  # noqa: F401

        interface = PathUtils.UserInput
        names = ("chooseToolController", "chooseJob", "createJob")
        with contextlib.ExitStack() as patches:
            for name in names:
                patches.enter_context(
                    mock.patch.object(interface, name, lambda *_, name=name: asked.append(name))
                )
            job = self.document.getObject(self.call("cam_create_job", objects=["Plate"])["job"])
            speeds = {"spindle_speed": 9000, "feed": 600, "plunge_feed": 200}
            tools = [
                self.call("cam_add_tool", type="endmill", diameter=size, **speeds)["tool"]
                for size in (6, 8)
            ]
            facing = self.call("cam_add_operation", type="facing", tool=tools[1], step_down=1)
            profile = self.call(
                "cam_add_operation",
                type="profile",
                tool=tools[0],
                step_down=4,
                tabs={"count": 2, "width": 6, "height": 3},
            )
        self.assertEqual(asked, [])
        self.assertIs(PathUtils.UserInput, interface)
        self.assertEqual(FreeCADGui.activeWorkbench().name(), "CAMWorkbench")
        self.assertFalse(FreeCADGui.Control.activeDialog())

        group = job.Operations.Group
        self.assertEqual([op.Name for op in group], [facing["operation"], profile["operation"]])
        for obj in (job, *group):
            self.assertEqual(type(obj.ViewObject.Proxy).__module__.split(".")[0], "Path")
        self.assertTrue(all(op.ViewObject.Visibility for op in group))
        # The user can open what the agent made.
        view = FreeCADGui.getDocument(self.document.Name)
        view.setEdit(group[0].ViewObject, 0)
        self.assertTrue(FreeCADGui.Control.activeDialog())
        view.resetEdit()
        FreeCADGui.Control.closeDialog()

        report = self.call("cam_simulate", show_result=True)
        self.assertEqual(report["findings"], [])
        self.assertTrue(self.document.getObject(report["object"]).ViewObject.Visibility)
        while self.document.UndoCount:
            self.document.undo()
        self.assertLessEqual(len(self.document.Objects), objects)


class TestMcpShowSurface(_LiveTestCase):
    def test_a_skin_is_made_in_the_open_workbench(self):
        ribs = []
        for number, height in enumerate((8, 14, 6)):
            y = 20 * number
            points = [[0, y, 0], [15, y, height], [30, y, 0]]
            ribs.append(self.call("draft_create_curve", type="bspline", points=points)["object"])
        skin = self.call("surface_loft", curves=[{"object": rib} for rib in ribs])
        token = skin["state_token"]
        self.assertEqual(FreeCADGui.activeWorkbench().name(), "SurfaceWorkbench")
        shape = self.document.getObject(skin["object"]).Shape
        rim = max(range(4), key=lambda i: shape.Edges[i].BoundBox.YMin)
        end = {"object": skin["object"], "subelement": f"Edge{rim + 1}", "state_token": token}
        base = [[30, 40, 0], [0, 40, 0]]
        line = self.call("draft_create_curve", type="line", points=base)["object"]
        cap = self.call("surface_fill", boundary=[end, {"object": line}])
        shell = self.call(
            "surface_sew", faces=[{"object": skin["object"]}, {"object": cap["object"]}]
        )
        self.assertFalse(FreeCADGui.Control.activeDialog())
        view = FreeCADGui.getDocument(self.document.Name)
        for made in (skin, cap, shell):
            obj = self.document.getObject(made["object"])
            self.assertNotEqual(obj.ViewObject.TypeId, "Gui::ViewProviderDocumentObject")
        # The user can open what the agent made.
        view.setEdit(self.document.getObject(cap["object"]).ViewObject, 0)
        self.assertTrue(FreeCADGui.Control.activeDialog())
        view.resetEdit()
        FreeCADGui.Control.closeDialog()
        report = self.call("surface_inspect", object=shell["object"])
        self.assertEqual(report["joint_counts"]["sharp"], 1)
        while self.document.UndoCount:
            self.document.undo()
        self.assertEqual(len(self.document.Objects), 0)


class TestMcpShowBuilding(_LiveTestCase):
    def test_a_house_is_built_beside_the_active_level_of_the_user(self):
        made = self.call(
            "bim_create_building",
            levels=[
                {"label": "Ground", "height": 3000},
                {"label": "First", "height": 2800, "floor_thickness": 200},
            ],
        )
        ground, first = (self.document.getObject(level["level"]) for level in made["levels"])
        self.assertEqual(FreeCADGui.activeWorkbench().name(), "BIMWorkbench")
        # Its greeting waits for an answer; it stays for the user's own first visit.
        settings = FreeCAD.ParamGet("User parameter:BaseApp/Preferences/Mod/BIM")
        self.assertTrue(settings.GetBool("FirstTime", True))
        view = FreeCADGui.getDocument(self.document.Name).ActiveView
        view.setActiveObject("Arch", ground)
        field = [[0, 0], [8000, 0], [8000, 6000], [0, 6000]]
        stairs = self.call("bim_add_stairs", level=ground.Name, start=[500, 5000])
        hole = stairs["hole_needed_in_slab_above"]
        self.call("bim_add_slab", level=first.Name, points=field, holes=[hole], thickness=200)
        around = {"points": field, "closed": True, "side": "inside", "thickness": 200}
        wall = self.call("bim_add_wall", level=first.Name, **around)["object"]
        size = {"type": "window_double", "width": 1500, "height": 1200}
        window = self.call("bim_add_opening", wall=wall, at=[4000, 0], **size)["object"]
        self.call("bim_add_roof", level=first.Name, points=field, type="gable", walls=[wall])
        self.call("bim_add_space", level=first.Name, at=[4000, 3000], label="Hall")
        # Nothing went to the level that the user works in, and no line lies about.
        self.assertEqual([obj.IfcType for obj in ground.Group], ["Stair"])
        self.assertEqual(len(first.Group), 4)
        for obj in self.document.Objects:
            shape = getattr(obj, "Shape", None)
            if shape and not shape.isNull() and not shape.Solids:
                self.assertFalse(obj.Visibility, obj.Name)
        self.assertFalse(FreeCADGui.Control.activeDialog())
        plan = self.call("bim_make_plan", level=first.Name)
        self.assertGreater(plan["edge_counts"][0], 20)
        self.assertEqual(self.call("bim_get_info")["findings"], [])
        self.assertTrue(self.document.getObject(window).ViewObject.Visibility)
        while self.document.UndoCount:
            self.document.undo()
        self.assertEqual(len(self.document.Objects), 0)


class TestMcpShowPoints(_LiveTestCase):
    def test_a_scan_is_read_and_shown_in_its_colors(self):
        rows = [f"{x} {y} {x * y / 50} 200 {4 * y} 0" for x in range(50) for y in range(50)]
        with tempfile.TemporaryDirectory() as directory:
            settings = config.Settings(allowed_workspace=str(Path(directory).resolve()))
            Path(directory, "scan.xyz").write_text("\n".join(rows))
            with mock.patch.object(config, "load_settings", lambda *_: settings):
                name = self.call("points_import", path="scan.xyz")["object"]
        self.assertEqual(FreeCADGui.activeWorkbench().name(), "PointsWorkbench")
        cloud = self.document.getObject(name)
        self.assertEqual(cloud.ViewObject.DisplayMode, "Color")
        self.call("points_edit", object=name, operation="crop", box_max=[20, 100, 100])
        self.assertEqual(cloud.Points.CountPoints, 21 * 50)
        self.assertEqual(len(cloud.Color), 21 * 50)
        copy = self.call("points_edit", object=name, operation="thin", distance=5, as_copy=True)
        self.assertFalse(cloud.Visibility)
        self.assertEqual(self.document.getObject(copy["object"]).ViewObject.DisplayMode, "Color")
        self.call("points_align", object=copy["object"], to_ground=True)
        self.assertFalse(FreeCADGui.Control.activeDialog())
        while self.document.UndoCount:
            self.document.undo()
        self.assertEqual(len(self.document.Objects), 0)


class TestMcpShowReverse(_LiveTestCase):
    def test_a_scan_becomes_a_solid(self):
        self.document.addObject("Part::Box", "Box")
        self.document.recompute()
        scan = self.call("points_from_object", object="Box", distance=0.4)["object"]
        made = self.call("reverse_solid", object=scan)
        self.assertEqual(FreeCADGui.activeWorkbench().name(), "ReverseEngineeringWorkbench")
        self.assertAlmostEqual(made["volume"], 1000, 1)
        self.assertFalse(self.document.getObject(scan).Visibility)
        self.call("reverse_mesh", object=scan)
        self.call("reverse_make_faces", object=scan, shapes=[1])
        self.assertFalse(FreeCADGui.Control.activeDialog())
        while self.document.UndoCount:
            self.document.undo()


class TestMcpShowInspection(_LiveTestCase):
    def test_a_comparison_shows_its_colors(self):
        design = self.document.addObject("Part::Box", "Design")
        made = self.document.addObject("Part::Box", "Made")
        made.Height = 10.3
        self.document.recompute()
        found = self.call("inspection_compare", actual="Made", nominal="Design", tolerance=0.1)
        self.assertEqual(FreeCADGui.activeWorkbench().name(), "InspectionWorkbench")
        self.assertFalse(FreeCADGui.Control.activeDialog())
        shown = [obj.Name for obj in self.document.Objects if obj.ViewObject.Visibility]
        self.assertIn(found["object"], shown)
        self.assertFalse({design.Name, made.Name, found["actual"]} & set(shown))
        colors = set()
        root = self.document.getObject(found["object"]).ViewObject.RootNode
        search = coin.SoSearchAction()
        search.setType(coin.SoMaterial.getClassTypeId())
        search.setInterest(coin.SoSearchAction.ALL)
        search.setSearchingAll(True)
        search.apply(root)
        for path in search.getPaths():
            for color in path.getTail().diffuseColor.getValues():
                colors.add(tuple(round(value, 1) for value in color.getValue()))
        self.assertGreater(len(colors), 2)
        while self.document.UndoCount:
            self.document.undo()
        self.assertEqual({obj.Name for obj in self.document.Objects}, {"Design", "Made"})


class TestMcpShowRobot(_LiveTestCase):
    def test_the_tool_stays_on_the_robot(self):
        torch = self.document.addObject("Part::Cylinder", "Torch")
        torch.Radius, torch.Height = 10, 200
        self.document.recompute()
        name = self.call(
            "robot_create",
            reach=1500,
            tool={"shape": "Torch", "point": [0, 0, 200]},
            placement={"position": [0, 0, 300]},
        )["object"]
        self.assertEqual(FreeCADGui.activeWorkbench().name(), "RobotWorkbench")

        def tip():
            action = coin.SoGetMatrixAction(coin.SbViewportRegion(100, 100))
            search = coin.SoSearchAction()
            search.setType(coin.SoTransform.getClassTypeId())
            search.apply(torch.ViewObject.RootNode)
            action.apply(search.getPath().getTail())
            return action.getMatrix().multVecMatrix(coin.SbVec3f(0, 0, 200)).getValue()

        def near(place):
            for value, wanted in zip(tip(), place):
                self.assertAlmostEqual(value, wanted, delta=0.1)

        near(self.call("robot_get_info", object=name)["tool_position"])
        ends = [{"position": [900, -100, 700]}, {"position": [900, 100, 700]}]
        path = self.call("robot_create_path", robot=name, points=ends, speed=100, retract=0)
        near(self.call("robot_move", robot=name, path=path["object"], time=1)["tool_position"])
        near(self.call("robot_move", robot=name, home=True)["tool_position"])
        # The simulation of the workbench moves the drawing to the start of the path.
        FreeCADGui.Selection.clearSelection()
        FreeCADGui.Selection.addSelection(self.document.getObject(name))
        FreeCADGui.Selection.addSelection(self.document.getObject(path["object"]))
        FreeCADGui.runCommand("Robot_Simulate")
        self.addCleanup(FreeCADGui.Control.closeDialog)
        near(ends[0]["position"])


class TestMcpShowOpenscad(_LiveTestCase):
    def test_only_the_result_of_an_import_shows(self):
        self.document.addObject("Part::Box", "Before")
        self.document.recompute()
        text = """
difference() {
    color([1, 0, 0, 1]) { cube(size = [30, 20, 10], center = false); }
    multmatrix([[2, 0, 0, 10], [0, 1, 0, 10], [0, 0, 1, -1], [0, 0, 0, 1]]) {
        cylinder($fn = 0, $fa = 12, $fs = 2, h = 20, r1 = 3, r2 = 3, center = false);
    }
}
multmatrix([[1, 0, 0, 50], [0, 1, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]]) {
    hull() {
        cube(size = [5, 5, 5], center = false);
        sphere($fn = 0, $fa = 12, $fs = 2, r = 4);
    }
}
"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "part.csg"
            path.write_text(text)
            with mock.patch(
                "mcpserver.tools_openscad.guards.resolve_workspace_path",
                side_effect=lambda value: Path(directory) / value,
            ):
                found = self.call("openscad_import", path="part.csg")
        self.assertEqual(FreeCADGui.activeWorkbench().name(), "OpenSCADWorkbench")
        roots = {entry["name"] for entry in found["objects"]}
        self.assertEqual(len(roots), 2)
        shown = {obj.Name for obj in self.document.Objects if obj.ViewObject.Visibility}
        self.assertEqual(shown, roots | {"Before"})
        cube = self.document.getObject("cube")
        self.assertEqual(cube.ViewObject.ShapeColor[:3], (1.0, 0.0, 0.0))
        cut = self.document.getObject("difference")
        self.assertEqual(cut.ViewObject.ShapeColor[:3], (1.0, 0.0, 0.0))
        hull = self.document.getObject("hull")
        self.assertEqual(hull.ViewObject.claimChildren(), hull.Children)
        self.assertEqual(hull.ViewObject.DisplayMode, "Shaded")
        commands = FreeCADGui.activeWorkbench().listToolbars()
        self.assertTrue(any("OpenSCAD" in name for name in commands))
        self.assertIn("OpenSCAD_Hull", FreeCADGui.listCommands())


class TestMcpShowResult(_LiveTestCase):
    """``fem_show_result`` after real jobs. The other FEM tests need no window."""

    def solve(self, **arguments):
        self.settings(live_build=False)
        beam = self.document.addObject("Part::Box", "Beam")
        beam.Length, beam.Width, beam.Height = 100, 14, 10
        self.document.recompute()
        analysis = self.call("fem_create_analysis", object="Beam", **arguments)["analysis"]
        token = self.call("inspect_geometry", object="Beam")["state_token"]
        faces = {round(f.CenterOfMass.x): n for n, f in enumerate(beam.Shape.Faces, 1)}
        load = {"analysis": analysis, "state_token": token}
        self.call("fem_add_constraint", type="fixed", references=[f"Beam:Face{faces[0]}"], **load)
        if not arguments:
            self.call(
                "fem_add_constraint",
                type="force",
                references=[f"Beam:Face{faces[100]}"],
                force=100,
                direction=[0, 0, -1],
                **load,
            )
        for tool in ("fem_generate_mesh", "fem_solve"):
            self.call(tool, analysis=analysis)
            _pump(lambda: self.call("fem_get_status", analysis=analysis)["state"] == "done")
        return analysis

    def visible(self):
        kinds = ("Part::Feature", "Fem::FemMeshObject", "Fem::FemPostObject")
        shapes = [o for o in self.document.Objects if any(map(o.isDerivedFrom, kinds))]
        return [o.Name for o in shapes if o.Visibility]

    def test_static_result(self):
        analysis = self.solve()
        shown = self.call("fem_show_result", analysis=analysis)
        self.assertEqual(self.visible(), [shown["shown"]])
        pipeline = self.document.getObject(shown["shown"])
        self.assertTrue(pipeline.isDerivedFrom("Fem::FemPostPipeline"))
        self.assertEqual(pipeline.ViewObject.Field, "von Mises Stress")
        for _ in range(2):  # the filter is made once and used again
            shown = self.call(
                "fem_show_result", analysis=analysis, field="displacement", deformation_scale=20
            )
        self.assertEqual(self.visible(), [shown["shown"]])
        warp = self.document.getObject(shown["shown"])
        self.assertEqual((warp.Factor, warp.Vector), (20, "Displacement"))
        self.assertEqual(warp.ViewObject.Field, "Displacement Magnitude")
        self.assertEqual(len(pipeline.Group), 1)
        shown = self.call("fem_show_result", analysis=analysis)
        self.assertEqual(self.visible(), [pipeline.Name])

    def test_second_eigenmode(self):
        analysis = self.solve(analysis_type="frequency", eigenmodes=2)
        results = self.call("fem_get_status", analysis=analysis)["results"]
        shown = self.call(
            "fem_show_result", analysis=analysis, field="displacement", eigenmode=2
        )
        self.assertEqual(shown["result"], results[1]["object"])
        pipeline = self.document.getObject(shown["shown"])
        first, second = (result["frequency"] for result in results)
        # The beam is 1.4 times as wide as it is high.
        self.assertLess(abs(second / first / 1.4 - 1), 0.05)
        frame = FreeCAD.Units.Quantity(pipeline.Frame).getValueAs("Hz").Value
        self.assertLess(abs(frame / second - 1), 0.01)


def run_and_exit(report_path: str | None = None) -> None:
    """Run these tests, write the report and quit, as ``TestMcpIntegrationGui`` does."""
    TestMcpIntegrationGui.run_and_exit(report_path, __name__)
