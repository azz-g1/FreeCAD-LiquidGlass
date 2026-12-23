# SPDX-License-Identifier: LGPL-2.1-or-later

"""Tests of the drawing tools."""

import json
import math
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import FreeCAD
import Part

from mcpserver import config, protocol, tools_document, tools_techdraw


class _DrawingTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.workspace = Path(directory.name).resolve()
        settings = config.Settings(allowed_workspace=str(self.workspace))
        patch = mock.patch.object(config, "load_settings", lambda *args: settings)
        patch.start()
        self.addCleanup(patch.stop)
        self.initial_documents = set(FreeCAD.listDocuments())
        self.addCleanup(self.close_documents)
        registries = (
            protocol.ToolRegistry(),
            protocol.ResourceRegistry(),
            protocol.PromptRegistry(),
        )
        for provider in (tools_document, tools_techdraw):
            provider.register(*registries)
        self.engine = protocol.McpProtocolEngine(*registries)
        self.document = FreeCAD.newDocument("McpTechDraw")
        self.document.UndoMode = 1
        # A plate of 60 x 40 x 10 mm with a hole of 12 mm at x = 20, y = 20.
        self.plate = self.document.addObject("Part::Box", "Plate")
        self.plate.Length, self.plate.Width, self.plate.Height = 60, 40, 10
        self.hole = self.document.addObject("Part::Cylinder", "Hole")
        self.hole.Radius, self.hole.Height = 6, 10
        self.hole.Placement.Base = FreeCAD.Vector(20, 20, 0)
        self.part = self.document.addObject("Part::Cut", "Bracket")
        self.part.Base, self.part.Tool = self.plate, self.hole
        self.document.recompute()

    def close_documents(self):
        for name in set(FreeCAD.listDocuments()) - self.initial_documents:
            FreeCAD.closeDocument(name)

    def call(self, tool, **arguments):
        message = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        }
        return self.engine.handle(message)

    def ok(self, tool, **arguments):
        response = self.call(tool, **arguments)
        self.assertIn("result", response, response)
        self.assertFalse(response["result"].get("isError"), response)
        return json.loads(response["result"]["content"][0]["text"])

    def refused(self, code, tool, **arguments):
        response = self.call(tool, **arguments)
        self.assertIn(code, json.dumps(response), response)

    def page(self, **arguments):
        return self.ok("techdraw_create_page", **arguments)["page"]

    def top_view(self, page, **arguments):
        arguments = {"direction": [0, 0, 1], "scale": 1, "position": [150, 180], **arguments}
        result = self.ok("techdraw_add_views", page=page, objects=["Bracket"], **arguments)
        return result["views"][0]["view"]


class TestMcpTechDraw(_DrawingTest):
    def test_page_has_only_given_texts(self):
        result = self.ok(
            "techdraw_create_page", paper="A4", fields={"title": "Bracket"}, projection="third"
        )
        self.assertEqual(result["size"], [297, 210])
        self.assertEqual(result["projection"], "Third angle")
        self.assertEqual(len(result["notes"]), 1)  # its symbol is that of the first angle
        self.assertEqual(self.ok("techdraw_create_page")["notes"], [])
        self.assertEqual(result["fields"].pop("title"), "Bracket")
        self.assertEqual(set(result["fields"].values()), {""})
        count = len(self.document.Objects)
        self.refused("UNKNOWN_FIELD", "techdraw_create_page", fields={"nonsense": "x"})
        self.refused("INVALID_ARGUMENT", "techdraw_create_page", paper="ANSIE", blank=True)
        self.assertEqual(len(self.document.Objects), count)

    def test_every_paper_has_a_template(self):
        for paper in tools_techdraw._PAPERS:
            for landscape in (True, False):
                self.assertTrue(tools_techdraw._template(paper, landscape, False).is_file())
        for paper in tools_techdraw._BLANK:
            self.assertTrue(tools_techdraw._template(paper, True, True).is_file())

    def test_projections_are_aligned_and_fit(self):
        page = self.page()
        result = self.ok("techdraw_add_views", page=page, objects=["Bracket"])
        self.assertEqual(result["problems"], [])
        views = {view["projection"]: view for view in result["views"]}
        self.assertEqual(set(views), {"Front", "Top", "Right"})
        for kind, size in (("Front", (60, 10)), ("Top", (60, 40)), ("Right", (40, 10))):
            for found, expected in zip(views[kind]["size"], size):
                self.assertAlmostEqual(found, expected, 5)
        # First angle: the top view is below the front, the right view to the left of it.
        front, top, right = (views[kind]["origin_on_page"] for kind in ("Front", "Top", "Right"))
        self.assertAlmostEqual(top[0], front[0])
        self.assertLess(top[1], front[1])
        self.assertAlmostEqual(right[1], front[1])
        self.assertLess(right[0], front[0])
        scales = {view["scale"] for view in result["views"]}
        self.assertEqual(scales, {2.0})  # 5:1 is too large for A3

    def test_numbered_lines_and_dimensions(self):
        view = self.top_view(self.page())
        info = self.ok("techdraw_get_info", view=view)
        self.assertEqual(info["size"], [60, 40])
        circle = next(edge for edge in info["edges"] if edge["type"] == "Circle")
        self.assertEqual((circle["center"], circle["radius"]), ([-10, 0], 6))
        lines = [edge for edge in info["edges"] if edge["type"] == "Line"]
        self.assertEqual(len(lines), 4)
        long = next(e["edge"] for e in lines if e["points"][0][1] == e["points"][1][1])
        side = next(e["edge"] for e in lines if e["points"][0][0] == e["points"][1][0])

        def value(kind, *references, **arguments):
            return self.ok(
                "techdraw_add_dimension",
                view=view,
                type=kind,
                references=list(references),
                **arguments,
            )

        self.assertAlmostEqual(value("DistanceX", long)["value"], 60)
        self.assertAlmostEqual(value("DistanceY", side)["value"], 40)
        result = value("Diameter", circle["edge"], prefix="2x ", suffix=" H7")
        self.assertAlmostEqual(result["value"], 12)
        self.assertTrue(result["text"].startswith("2x "), result)
        self.assertTrue(result["text"].endswith(" H7"), result)
        self.assertAlmostEqual(value("Angle", long, side)["value"], 90)
        center = next(v["vertex"] for v in info["vertices"] if v["point"] == [-10, 0])
        self.assertAlmostEqual(value("Distance", center, side)["value"] % 20, 0, 5)
        # A dimension follows the model.
        dimension = self.document.getObject(result["dimension"])
        self.hole.Radius = 7
        self.document.recompute()
        dimensions = self.ok("techdraw_get_info", view=view)["dimensions"]
        self.assertAlmostEqual(dimension.getRawValue(), 14)
        self.assertEqual(len(dimensions), 5)

        refused = {"view": view, "tool": "techdraw_add_dimension"}
        for code, kind, references in (
            ("ZERO_DIMENSION", "DistanceX", [side]),
            ("SUBELEMENT_NOT_FOUND", "Distance", ["Edge99"]),
            ("INVALID_ARGUMENT", "Radius", [long]),
            ("INVALID_ARGUMENT", "Angle", [long]),
            ("INVALID_ARGUMENT", "Distance", ["Face1"]),
        ):
            count = len(self.document.Objects)
            self.refused(code, type=kind, references=references, **refused)
            self.assertEqual(len(self.document.Objects), count)

    def test_section_shows_the_hole(self):
        page = self.page()
        view = self.top_view(page)
        result = self.ok(
            "techdraw_add_section",
            view=view,
            origin=[20, 20, 5],
            normal=[0, -1, 0],
            position=[150, 100],
        )
        self.assertEqual(result["problems"], [])
        self.assertEqual([round(size, 5) for size in result["size"]], [60, 10])
        self.assertEqual([round(x, 5) for x in result["box_on_page"]], [120, 95, 180, 105])
        info = self.ok("techdraw_get_info", view=result["view"])
        places = {
            round(edge["points"][0][0], 5)
            for edge in info["edges"]
            if edge["points"][0][0] == edge["points"][1][0]
        }
        self.assertEqual(places, {-30, -16, -4, 30})
        self.refused(
            "INVALID_ARGUMENT",
            "techdraw_add_section",
            view=view,
            origin=[20, 20, 5],
            normal=[0, 0, 1],
        )
        self.refused(
            "NOTHING_CUT",
            "techdraw_add_section",
            view=view,
            origin=[20, 90, 5],
            normal=[0, -1, 0],
        )

    def test_detail_is_enlarged(self):
        view = self.top_view(self.page())
        result = self.ok(
            "techdraw_add_detail", view=view, center=[-10, 0], radius=8, position=[320, 180]
        )
        self.assertEqual(result["scale"], 2)
        self.assertEqual(result["problems"], [])
        info = self.ok("techdraw_get_info", view=result["view"])
        self.assertIn(6, [edge.get("radius") for edge in info["edges"]])

    def test_new_views_find_a_free_place(self):
        page = self.page()
        view = self.ok("techdraw_add_views", page=page, objects=["Bracket"], scale=1)["views"]
        top = next(entry for entry in view if entry["projection"] == "Top")
        cut = {"view": top["view"], "origin": [20, 20, 5], "normal": [0, -1, 0]}
        section = self.ok("techdraw_add_section", **cut)
        self.assertEqual(section["problems"], [])
        self.assertAlmostEqual(section["origin_on_page"][0], top["origin_on_page"][0], 5)
        detail = {"view": top["view"], "center": [-10, 0], "radius": 8}
        self.assertEqual(self.ok("techdraw_add_detail", **detail)["problems"], [])
        result = self.ok(
            "techdraw_add_views", page=page, objects=["Bracket"], direction=[1, -1, 1], scale=1
        )
        self.assertEqual(result["problems"], [])

    def test_layout_problems_are_named(self):
        page = self.page()
        self.top_view(page)
        result = self.ok(
            "techdraw_add_views",
            page=page,
            objects=["Bracket"],
            direction=[1, -1, 1],
            scale=1,
            position=[160, 180],
        )
        self.assertEqual(len(result["problems"]), 1)
        self.assertIn("overlap", result["problems"][0])
        self.assertAlmostEqual(result["views"][0]["size"][0], 100 / math.sqrt(2), 4)
        self.top_view(page, position=[5, 5])
        problems = self.ok("techdraw_get_info", page=page)["problems"]
        self.assertTrue(any("outside" in problem for problem in problems), problems)

    def test_text_and_undo(self):
        page = self.page()
        text = self.ok("techdraw_add_text", page=page, lines=["Break edges"], position=[60, 80])
        self.assertEqual(text["lines"], ["Break edges"])
        info = self.ok("techdraw_get_info", page=page)
        self.assertEqual([item["object"] for item in info["others"]], [text["text"]])
        self.ok("undo")
        self.assertEqual(self.ok("techdraw_get_info", page=page)["others"], [])

    def test_dxf_export(self):
        page = self.page()
        self.top_view(page)
        result = self.ok("techdraw_export", page=page, path="bracket.dxf")
        text = (self.workspace / "bracket.dxf").read_text()
        self.assertEqual(result["format"], "dxf")
        self.assertIn("CIRCLE", text)
        self.refused("FILE_EXISTS", "techdraw_export", page=page, path="bracket.dxf")
        self.refused("UNSUPPORTED_FORMAT", "techdraw_export", page=page, path="bracket.png")
        if not FreeCAD.GuiUp:
            self.refused("GUI_UNAVAILABLE", "techdraw_export", page=page, path="bracket.pdf")
            self.refused("GUI_UNAVAILABLE", "techdraw_capture", page=page)

    def test_wrong_objects(self):
        page = self.page()
        empty = self.document.addObject("Part::Feature", "Empty")
        empty.Shape = Part.Shape()
        self.refused("NULL_SHAPE", "techdraw_add_views", page=page, objects=["Empty"])
        self.refused("NOT_A_PAGE", "techdraw_add_views", page="Plate", objects=["Bracket"])
        self.refused("NOT_A_VIEW", "techdraw_get_info", view="Plate")
        self.refused("INVALID_ARGUMENT", "techdraw_get_info")
        self.refused(
            "INVALID_ARGUMENT",
            "techdraw_add_views",
            page=page,
            objects=["Bracket"],
            projections=["Top"],
        )


@unittest.skipUnless(FreeCAD.GuiUp, "needs the graphical interface")
class TestMcpTechDrawGui(_DrawingTest):
    def keep(self, image):
        """Leave the picture where a developer asks for it."""
        directory = os.environ.get("FREECAD_MCP_TEST_PICTURES")
        if directory:
            image.save(os.path.join(directory, f"{self.id().rpartition('.')[2]}.png"))

    def test_export_and_picture(self):
        import base64

        from PySide6 import QtGui

        page = self.page(fields={"title": "Bracket"})
        views = self.ok("techdraw_add_views", page=page, objects=["Bracket"], hidden_lines=True)
        for kind, start in (("pdf", b"%PDF"), ("svg", b"<?xml")):
            self.ok("techdraw_export", page=page, path=f"page.{kind}")
            data = (self.workspace / f"page.{kind}").read_bytes()
            self.assertTrue(data.startswith(start), data[:20])
        response = self.call("techdraw_capture", page=page, width=1000)
        self.assertFalse(response["result"].get("isError"), response)
        facts, picture = response["result"]["content"]
        self.assertEqual(json.loads(facts["text"])["problems"], [])
        image = QtGui.QImage.fromData(base64.b64decode(picture["data"]))
        self.assertEqual((image.width(), image.height()), (1000, 707))
        self.keep(image)
        # Every view is drawn where the tool says: its left and right edges are there.
        scale = 1000 / 420
        for view in views["views"]:
            left, bottom, right, top = view["box_on_page"]
            y = round((297 - (bottom + top) / 2) * scale)
            for place in (left, right):
                x = round(place * scale)
                shades = [image.pixelColor(x + step, y).lightness() for step in range(-2, 3)]
                self.assertLess(min(shades), 100, view)


if __name__ == "__main__":
    unittest.main()
