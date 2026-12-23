# SPDX-License-Identifier: LGPL-2.1-or-later

"""GUI tests of the section view and the annotated view.

Run them in the desktop application with its own, empty user directory, with
``CI`` unset::

    FREECAD_USER_HOME="$(mktemp -d)" FreeCAD -t TestMcpViewOverlayGui

The pictures are decoded and their pixels are checked.
"""

import base64
import glob
import json
import math
import os
import subprocess
import tempfile
from unittest import mock

import FreeCAD
import FreeCADGui
import Part
from pivy import coin

import TestMcpViewAndPromptsGui as view_tests
from mcpserver import tools_view

_RED = view_tests._RED
_BLUE = view_tests._BLUE
_WHITE = (255, 255, 255)
_PIN = (255, 221, 0)  # the center of a callout pin
_LANDSCAPE = (520, 260)
_PORTRAIT = (260, 520)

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
    loaded = load_registered_providers(tools, resources, prompts)
    assert "mcpserver.tools_view_overlay" in loaded, loaded
    names = {spec.name for spec in tools.specs()}
    assert "list_documents" in names, names
    assert not names & {"capture_section_view", "capture_annotated_view"}, names
    print("HEADLESS_OVERLAY_OMIT_OK")
except Exception:
    traceback.print_exc()
    sys.exit(1)
"""


def _is_red(rgb):
    return rgb[0] > 110 and rgb[1] < 60 and rgb[2] < 60


def _region(picture, matches, left=0):
    """Return ``(count, center x, center y, width, height)`` of the matching pixels.

    Columns before ``left`` are not looked at. The center is that of the pixels'
    areas, in the coordinates of ``pixel_xy``.
    """
    xs = []
    ys = []
    for y in range(picture.height):
        for x in range(left, picture.width):
            if matches(picture.rgb(x, y)):
                xs.append(x)
                ys.append(y)
    if not xs:
        return 0, 0.0, 0.0, 0, 0
    return (
        len(xs),
        sum(xs) / len(xs) + 0.5,
        sum(ys) / len(ys) + 0.5,
        max(xs) - min(xs) + 1,
        max(ys) - min(ys) + 1,
    )


def _capture_directories():
    return set(glob.glob(os.path.join(tempfile.gettempdir(), "mcp-capture-*")))


class TestMcpViewOverlay(view_tests._ViewTestCase):
    # -- documents --

    def cavity_plate(self):
        """A 40 x 30 x 8 plate with a closed cavity of 10 mm diameter, painted red."""
        document = self.new_document("McpSection")
        plate = document.addObject("Part::Feature", "Plate")
        cavity = Part.makeCylinder(5, 4, FreeCAD.Vector(20, 15, 2))
        plate.Shape = Part.makeBox(40, 30, 8).cut(cavity)
        document.recompute()
        materials = []
        for face in plate.Shape.Faces:
            box = face.BoundBox
            inside = box.XMin > 1 and box.XMax < 39 and box.ZMin > 1 and box.ZMax < 7
            materials.append(view_tests._matte(_RED if inside else _BLUE))
        plate.ViewObject.ShapeAppearance = materials
        plate.ViewObject.DisplayMode = "Shaded"
        view = self.settle(document)
        return document, view

    def marker_boxes(self):
        """A red 10 mm cube far from the middle, and a blue one opposite to it."""
        document = self.new_document("McpOverlay")
        red = self.box(document, "Marker", (10, 10, 10), (30, 20, 0), color=_RED)
        blue = self.box(document, "Reference", (10, 10, 10), (-40, -30, 0), color=_BLUE)
        for obj in (red, blue):
            obj.ViewObject.DisplayMode = "Shaded"
        view = self.settle(document)
        return document, view, red

    def top_face(self, obj):
        top = obj.Shape.BoundBox.ZMax
        (name,) = [
            f"Face{index}"
            for index, face in enumerate(obj.Shape.Faces, 1)
            if abs(face.CenterOfMass.z - top) < 1e-6
        ]
        return name

    def user_plane(self, view):
        view.toggleClippingPlane(
            1, False, True, FreeCAD.Placement(FreeCAD.Vector(0, 0, 3), FreeCAD.Rotation())
        )
        self.addCleanup(view.toggleClippingPlane, 0)

    def structured(self, tool, **arguments):
        result = self.call(tool, **arguments)["result"]
        self.assertFalse(result["isError"], result["content"])
        return result["structuredContent"]

    def overlay_capture(self, tool, **arguments):
        """Return ``(facts, png bytes)``: an overlay tool sends the PNG, then the text."""
        result = self.call(tool, **arguments)["result"]
        self.assertFalse(result["isError"], result["content"])
        self.assertNotIn("structuredContent", result)
        content = result["content"]
        self.assertEqual([block["type"] for block in content], ["image", "text"])
        image, text = content
        self.assertEqual(image["mimeType"], "image/png")
        self.assertNotIn(image["data"][:64], text["text"])
        self.assertNotIn("iVBOR", text["text"])
        return json.loads(text["text"]), base64.b64decode(image["data"])

    def window_size(self, view, width, height):
        """Give the renderer of the view a known size, for the time of the test.

        The whole region is set: ``saveImage`` keeps a viewport that is only a
        part of the window.
        """
        manager = view.getViewer().getSoRenderManager()
        previous = coin.SbViewportRegion(manager.getViewportRegion())
        manager.setViewportRegion(coin.SbViewportRegion(width, height))
        self.addCleanup(manager.setViewportRegion, previous)
        self.assertEqual(tuple(view.getSize()), (width, height))

    def one_capture(self, tool, **arguments):
        if tool == "capture_viewport":
            ((facts, data),) = self.captures(tool, **arguments)
        else:
            facts, data = self.overlay_capture(tool, **arguments)
        picture = view_tests._Picture(data)
        self.assertEqual((picture.width, picture.height), (facts["width"], facts["height"]))
        return facts, picture

    # -- section view --

    def test_user_clipping_plane_is_preserved(self):
        document, view = self.cavity_plate()
        self.user_plane(view)
        self.assertTrue(view.hasClippingPlane())
        arguments = {"document": document.Name, "view": "top", "width": 200, "height": 160}
        _, clipped = self.one_capture("capture_viewport", **arguments)
        before = self.state(document)

        with mock.patch.object(tools_view, "_save_image", wraps=tools_view._save_image) as save:
            self.refused(
                "CLIPPING_ACTIVE",
                "capture_section_view",
                point=[0, 0, 4],
                normal=[0, 0, 1],
                **arguments,
            )
        self.assertEqual(save.call_count, 0)
        self.assertTrue(view.hasClippingPlane())
        self.assert_state(document, before)
        # Still the same plane, which keeps what is below z = 3: the same picture.
        _, again = self.one_capture("capture_viewport", **arguments)
        self.assertEqual(again._bytes, clipped._bytes)

        view.toggleClippingPlane(0)
        self.assertFalse(view.hasClippingPlane())

    def test_section_shows_the_cavity_of_the_slice(self):
        document, view = self.cavity_plate()
        before = self.state(document)
        size = {"document": document.Name, "view": "top", "width": 400, "height": 300}

        plain_facts, plain = self.one_capture("capture_viewport", **size)
        self.assertEqual(_region(plain, _is_red)[0], 0)
        self.assert_color(plain.center(), _BLUE)

        facts, section = self.one_capture(
            "capture_section_view", point=[7, 3, 4], normal=[0, 0, 5], **size
        )
        self.assertFalse(view.hasClippingPlane())
        self.assert_state(document, before)
        self.assertEqual(facts["document"], document.Name)
        self.assertEqual(facts["view"], "top")
        self.assertEqual(facts["point"], [7.0, 3.0, 4.0])
        self.assertEqual(facts["normal"], [0.0, 0.0, 1.0])
        self.assertEqual(facts["camera_type"], "Orthographic")
        scale = facts["mm_per_pixel"]
        self.assertAlmostEqual(scale, plain_facts["mm_per_pixel"], places=6)

        sliced = self.structured(
            "slice_geometry", document=document.Name, object="Plate", normal=[0, 0, 1], distance=4
        )
        loops = {loop["classification"]: loop for loop in sliced["loops"]}
        self.assertEqual(set(loops), {"outer", "inner"})
        inner = loops["inner"]["bbox_2d"]
        outer = loops["outer"]["bbox_2d"]

        # The cut opens the cavity: its red floor shows where the slice has its inner loop.
        count, x, y, width, height = _region(section, _is_red)
        self.assertGreater(count, 500)
        self.assertAlmostEqual(width * scale, inner["u_max"] - inner["u_min"], delta=2 * scale)
        self.assertAlmostEqual(height * scale, inner["v_max"] - inner["v_min"], delta=2 * scale)
        self.assertAlmostEqual(count / (width * height), math.pi / 4, delta=0.05)
        self.assertAlmostEqual(x, section.width / 2, delta=1.5)
        self.assertAlmostEqual(y, section.height / 2, delta=1.5)
        # And the plate around it is the outer loop.
        _, plate_width, plate_height = plain.silhouette()
        self.assertAlmostEqual(plate_width * scale, outer["u_max"] - outer["u_min"], delta=0.8)
        self.assertAlmostEqual(plate_height * scale, outer["v_max"] - outer["v_min"], delta=0.8)

        # With the normal turned, the other half is cut away and the top stays.
        _, other = self.one_capture(
            "capture_section_view", point=[0, 0, 4], normal=[0, 0, -1], **size
        )
        self.assert_color(other.center(), _BLUE)
        self.assertFalse(view.hasClippingPlane())

    def test_failed_section_removes_its_plane_and_files(self):
        document, view = self.cavity_plate()
        before = self.state(document)
        directories = _capture_directories()
        during = []

        def save(save_view, path, *arguments):
            during.append((save_view.hasClippingPlane(), path))
            with open(path, "wb") as stream:
                stream.write(b"partial")
            raise RuntimeError("forced failure")

        with mock.patch.object(tools_view, "_save_image", save):
            error = self.refused(
                "CAPTURE_FAILED",
                "capture_section_view",
                document=document.Name,
                view="front",
                point=[0, 15, 0],
                normal=[0, -1, 0],
            )
        self.assertIn("forced failure", error["message"])
        ((clipped, path),) = during
        self.assertTrue(clipped)
        self.assertFalse(view.hasClippingPlane())
        self.assertFalse(os.path.exists(os.path.dirname(path)), path)
        self.assertEqual(_capture_directories(), directories)
        self.assert_state(document, before)

        self.refused(
            "INVALID_ARGUMENT",
            "capture_section_view",
            document=document.Name,
            point=[0, 0, 0],
            normal=[0, 0, 0],
        )
        self.assertFalse(view.hasClippingPlane())

    # -- annotated view --

    def check_anchor_and_scale(self, width, height):
        document, view, red = self.marker_boxes()
        # 4:3, unlike both pictures, whatever size the window happens to have.
        self.window_size(view, 640, 480)
        before = self.state(document)
        size = {"document": document.Name, "view": "top", "width": width, "height": height}
        face = self.top_face(red)

        _, plain = self.one_capture("capture_viewport", **size)
        facts, annotated = self.one_capture(
            "capture_annotated_view",
            targets=[{"object_path": "Marker", "subelements": [face]}],
            camera_type="Orthographic",
            **size,
        )
        self.assert_state(document, before)
        self.assertEqual(facts["document"], document.Name)
        self.assertEqual(facts["view"], "top")
        self.assertEqual(facts["projection_kind"], "projected_callout")
        (label,) = facts["labels"]
        self.assertEqual(
            (label["label"], label["object_path"], label["subelement"]), (face, "Marker", face)
        )
        for value, wanted in zip(label["world_point_mm"], (35.0, 25.0, 10.0)):
            self.assertAlmostEqual(value, wanted, places=6)
        self.assertTrue(label["in_image"])

        # The reported pixel against the rendering without any pin.
        count, x, y, red_width, red_height = _region(plain, _is_red)
        self.assertGreater(count, 100)
        self.assertGreater(x, 0.55 * width)
        self.assertLess(y, 0.45 * height)
        pixel_x, pixel_y = label["pixel_xy"]
        self.assertAlmostEqual(pixel_x, x, delta=1.0)
        self.assertAlmostEqual(pixel_y, y, delta=1.0)
        scale = facts["mm_per_pixel"]
        self.assertAlmostEqual(red_width * scale, 10.0, delta=1.5 * scale)
        self.assertAlmostEqual(red_height * scale, 10.0, delta=1.5 * scale)

        # A pin is painted there, and the rest of the picture is the plain one.
        at_pin = (int(pixel_x), int(pixel_y))
        self.assertTrue(_is_red(plain.rgb(*at_pin)))
        self.assertFalse(_is_red(annotated.rgb(*at_pin)))
        self.assertNotEqual(annotated.rgb(*at_pin), _WHITE)
        for corner in ((0, 0), (width - 1, height - 1)):
            self.assertEqual(annotated.rgb(*corner), plain.rgb(*corner))

    def test_anchor_and_scale_in_a_landscape_picture(self):
        self.check_anchor_and_scale(*_LANDSCAPE)

    def test_anchor_and_scale_in_a_portrait_picture(self):
        self.check_anchor_and_scale(*_PORTRAIT)

    def test_labels_match_the_inspected_subelements(self):
        document, view, _ = self.marker_boxes()
        before = self.state(document)
        rows = {}
        tokens = {}
        for name, kind in (("Marker", "face"), ("Reference", "edge")):
            inspected = self.structured(
                "inspect_subelements", document=document.Name, object=name, kind=kind
            )
            tokens[name] = inspected["state_token"]
            rows[name] = {row["index_name"]: row for row in inspected["items"]}

        facts, picture = self.one_capture(
            "capture_annotated_view",
            document=document.Name,
            view="isometric",
            width=640,
            height=480,
            targets=[
                {
                    "object_path": "Marker",
                    "subelements": ["Face1", "Face6"],
                    "state_token": tokens["Marker"],
                },
                {"object_path": "Reference", "subelements": ["Edge1", "Vertex1"]},
            ],
        )
        self.assertEqual(
            [label["label"] for label in facts["labels"]],
            ["Marker.Face1", "Marker.Face6", "Reference.Edge1", "Reference.Vertex1"],
        )
        for label in facts["labels"]:
            name = label["object_path"]
            self.assertEqual(label["state_token"], tokens[name])
            if label["subelement"] in rows[name]:
                self.assertEqual(
                    label["world_point_mm"], rows[name][label["subelement"]]["center"]
                )
            self.assertTrue(label["in_image"])
        self.assert_state(document, before)

        self.refused(
            "SUBELEMENT_NOT_FOUND",
            "capture_annotated_view",
            document=document.Name,
            targets=[{"object_path": "Marker", "subelements": ["Face7"]}],
        )
        self.assert_state(document, before)

    def check_callouts(self, facts, picture):
        """Every label is written inside the picture, covering no pin and no other label."""
        labels = facts["labels"]
        boxes = [label["label_box_px"] for label in labels]
        for index, label in enumerate(labels):
            number = str(index + 1)
            self.assertIn(label["painted_text"].replace("\n", "."), (label["label"], number))
            left, top, width, height = boxes[index]
            self.assertGreaterEqual(min(left, top), 0)
            self.assertLessEqual(left + width, picture.width)
            self.assertLessEqual(top + height, picture.height)
            for other_left, other_top, other_width, other_height in boxes[index + 1 :]:
                self.assertTrue(
                    left + width <= other_left
                    or other_left + other_width <= left
                    or top + height <= other_top
                    or other_top + other_height <= top,
                    boxes,
                )
            # White text on black, as painted.
            inside = {
                picture.rgb(x, y)
                for x in range(left + 1, left + width - 1)
                for y in range(top + 1, top + height - 1)
            }
            self.assertEqual(picture.rgb(left + 1, top + 1), (0, 0, 0))
            self.assertTrue(any(min(rgb) > 128 for rgb in inside), boxes)

            x, y = label["pixel_xy"]
            self.assertEqual(picture.rgb(int(x), int(y)), _PIN, label["label"])
            for left, top, width, height in boxes:
                self.assertTrue(
                    left >= x + 4 or left + width <= x - 4 or top >= y + 4 or top + height <= y - 4,
                    f"{label['label']} at {x}, {y} is covered: {boxes}",
                )

    def test_labels_fit_the_smallest_picture(self):
        document, view, red = self.marker_boxes()
        size = {"document": document.Name, "view": "top", "width": 64, "height": 64}
        targets = [
            {"object_path": name, "subelements": [self.top_face(red)]}
            for name in ("Marker", "Reference")
        ]
        facts, picture = self.one_capture("capture_annotated_view", targets=targets, **size)
        self.assertEqual((picture.width, picture.height), (64, 64))
        self.check_callouts(facts, picture)

        # A name that no font size can hold: numbers instead.
        long_name = "ObjectWithANameFarWiderThanTheSmallestPicture"
        self.box(document, long_name, (10, 10, 10))
        targets[0] = {"object_path": long_name, "subelements": ["Face6"]}
        facts, picture = self.one_capture("capture_annotated_view", targets=targets, **size)
        self.assertEqual([label["painted_text"] for label in facts["labels"]], ["1", "2"])
        self.check_callouts(facts, picture)

    def test_many_labels_are_all_written_or_refused(self):
        document, view, red = self.marker_boxes()
        names = [f"Face{i}" for i in range(1, 7)] + [f"Edge{i}" for i in range(1, 13)]
        targets = [
            {"object_path": name, "subelements": names} for name in ("Marker", "Reference")
        ]
        size = {"document": document.Name, "view": "top", "targets": targets}
        before = self.state(document)
        error = self.refused(
            "LABELS_DO_NOT_FIT", "capture_annotated_view", width=64, height=64, **size
        )
        self.assertEqual(error["details"], {"labels": 36, "width": 64, "height": 64})
        self.assert_state(document, before)

        facts, picture = self.one_capture("capture_annotated_view", width=320, height=240, **size)
        self.assertEqual(len(facts["labels"]), 36)
        self.check_callouts(facts, picture)

        # With room to spare the names are written in full.
        size["targets"] = [
            {"object_path": name, "subelements": ["Face6"]} for name in ("Marker", "Reference")
        ]
        facts, picture = self.one_capture("capture_annotated_view", width=320, height=240, **size)
        for label in facts["labels"]:
            self.assertEqual(label["painted_text"], label["label"])
        self.check_callouts(facts, picture)

    def test_stale_token_changes_nothing(self):
        document, view, red = self.marker_boxes()
        token = self.structured("inspect_geometry", document=document.Name, object="Marker")[
            "state_token"
        ]
        red.Length = 12
        document.recompute()
        FreeCADGui.getDocument(document.Name).Modified = False
        before = self.state(document)
        directories = _capture_directories()
        with mock.patch.object(tools_view, "_save_image", wraps=tools_view._save_image) as save:
            self.refused(
                "STALE_REFERENCE",
                "capture_annotated_view",
                document=document.Name,
                view="top",
                targets=[
                    {"object_path": "Marker", "subelements": ["Face1"], "state_token": token}
                ],
            )
        self.assertEqual(save.call_count, 0)
        self.assertEqual(_capture_directories(), directories)
        self.assert_state(document, before)

    def test_edit_mode_allows_only_the_passive_annotation(self):
        document, view, red = self.marker_boxes()
        view.setAnimationEnabled(False)
        view.setCameraType("Orthographic")
        view.viewTop()
        view.fitAll()
        gui_document = FreeCADGui.getDocument(document.Name)
        # The other box: what its editing draws must not cover the measured one.
        gui_document.setEdit("Reference", 0)

        def leave_edit():
            gui_document.resetEdit()
            FreeCADGui.Control.closeDialog()
            view_tests._process_events()

        self.addCleanup(leave_edit)
        view_tests._process_events()
        self.assertIsNotNone(gui_document.getInEdit())
        before = self.state(document)
        targets = [{"object_path": "Marker", "subelements": [self.top_face(red)]}]
        size = {"document": document.Name, "width": 400, "height": 300}

        facts, _ = self.one_capture("capture_annotated_view", targets=targets, **size)
        _, plain = self.one_capture("capture_viewport", **size)
        self.assertEqual(facts["view"], "current")
        # Right of the middle there is only the marker.
        count, x, y, red_width, _ = _region(plain, _is_red, plain.width // 2)
        self.assertGreater(count, 100)
        (label,) = facts["labels"]
        self.assertAlmostEqual(label["pixel_xy"][0], x, delta=1.0)
        self.assertAlmostEqual(label["pixel_xy"][1], y, delta=1.0)
        scale = facts["mm_per_pixel"]
        self.assertAlmostEqual(red_width * scale, 10.0, delta=1.5 * scale)
        self.assert_state(document, before)

        self.refused("BUSY", "capture_annotated_view", view="top", targets=targets, **size)
        self.refused("BUSY", "capture_section_view", point=[0, 0, 5], normal=[0, 0, 1], **size)
        self.assertFalse(view.hasClippingPlane())
        self.assert_state(document, before)

    def test_headless_omits_overlay_tools(self):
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
                timeout=view_tests._PROCESS_TIMEOUT,
            )
        output = process.stdout + process.stderr
        self.assertEqual(process.returncode, 0, output[-2000:])
        self.assertIn("HEADLESS_OVERLAY_OMIT_OK", output.splitlines(), output[-2000:])
