# SPDX-License-Identifier: LGPL-2.1-or-later

"""Tests of the Draft tools and of the flat file formats."""

import json
import math
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import FreeCAD

from mcpserver import (
    arabic,
    config,
    protocol,
    tools_document,
    tools_draft,
    tools_inspect,
    tools_io,
    tools_part,
)

_BLOCK_DXF = """0
SECTION
2
BLOCKS
0
BLOCK
8
0
2
HOLE
70
0
10
0
20
0
30
0
0
CIRCLE
8
0
10
0
20
0
30
0
40
2
0
ENDBLK
8
0
0
ENDSEC
0
SECTION
2
ENTITIES
0
INSERT
8
0
2
HOLE
10
10
20
0
30
0
0
INSERT
8
0
2
HOLE
10
30
20
0
30
0
0
ENDSEC
0
EOF
"""
_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="40mm" height="20mm" viewBox="0 0 40 20">'
    '<path d="M 5 5 L 35 5 L 35 15 L 5 15 Z" fill="none" stroke="black"/></svg>'
)


class TestMcpDraft(unittest.TestCase):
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
        for provider in (tools_document, tools_inspect, tools_part, tools_io, tools_draft):
            provider.register(*registries)
        self.engine = protocol.McpProtocolEngine(*registries)
        self.document = FreeCAD.newDocument("McpDraft")
        self.document.UndoMode = 1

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
        before = [obj.Name for obj in self.document.Objects]
        response = self.call(tool, **arguments)
        self.assertIn(code, json.dumps(response), response)
        self.assertEqual([obj.Name for obj in self.document.Objects], before)

    def box(self, *size, at=(0, 0, 0)):
        box = self.document.addObject("Part::Box", "Box")
        box.Length, box.Width, box.Height = size
        box.Placement.Base = FreeCAD.Vector(*at)
        self.document.recompute()
        return box

    def token(self, name):
        return tools_part._token(self.document, self.document.getObject(name))

    # Curves

    def test_every_curve_has_its_size(self):
        square = [[0, 0, 0], [10, 0, 0], [10, 10, 0], [0, 10, 0]]
        cases = (
            ({"type": "line", "points": square[:2]}, 10, 0),
            ({"type": "wire", "points": square}, 30, 0),
            ({"type": "wire", "points": square, "closed": True, "face": True}, 40, 100),
            ({"type": "arc", "radius": 10, "start_angle": 0, "end_angle": 180}, 10 * math.pi, 0),
            ({"type": "arc", "points": [[10, 0, 0], [0, 10, 0], [-10, 0, 0]]}, 10 * math.pi, 0),
            ({"type": "circle", "radius": 5, "face": True}, 10 * math.pi, 25 * math.pi),
            ({"type": "rectangle", "length": 30, "width": 20, "face": True}, 100, 600),
            ({"type": "polygon", "sides": 6, "radius": 10}, 60, 0),
            (
                {"type": "polygon", "sides": 4, "radius": 5, "circumscribed": True, "face": True},
                40,
                100,
            ),
        )
        for arguments, length, area in cases:
            with self.subTest(arguments["type"], area=area):
                result = self.ok("draft_create_curve", **arguments)
                self.assertAlmostEqual(result["length"], length, 5)
                self.assertAlmostEqual(result["area"], area, 5)

    def test_ellipse_spline_and_rounded_corners(self):
        ellipse = self.ok("draft_create_curve", type="ellipse", radius=20, radius2=10, face=True)
        self.assertAlmostEqual(ellipse["area"], 200 * math.pi, 5)
        points = [[0, 0, 0], [10, 10, 5], [20, 0, 10]]
        spline = self.ok("draft_create_curve", type="bspline", points=points)
        shape = self.document.getObject(spline["object"]).Shape
        for point in points:
            distance = shape.distToShape(_vertex(point))[0]
            self.assertLess(distance, 1e-6)
        rounded = self.ok(
            "draft_create_curve", type="rectangle", length=30, width=20, fillet_radius=5, face=True
        )
        self.assertAlmostEqual(rounded["area"], 600 - (4 - math.pi) * 25, 5)

    def test_curves_that_cannot_be_made_are_refused(self):
        space = [[0, 0, 0], [10, 0, 0], [10, 10, 5], [0, 10, 0]]
        crossed = [[0, 0, 0], [40, 20, 0], [40, 0, 0], [0, 20, 0]]
        for code, arguments in (
            ("NOT_PLANAR", {"type": "wire", "points": space, "closed": True, "face": True}),
            ("RECOMPUTE_FAILED", {"type": "wire", "points": crossed, "closed": True, "face": True}),
            ("INVALID_ARGUMENT", {"type": "wire", "points": [[0, 0, 0], [0, 0, 0]]}),
            ("INVALID_ARGUMENT", {"type": "wire", "points": space, "face": True}),
            ("INVALID_ARGUMENT", {"type": "line", "points": space}),
            ("INVALID_ARGUMENT", {"type": "circle", "radius": 5, "sides": 4}),
            ("INVALID_ARGUMENT", {"type": "circle"}),
            ("INVALID_ARGUMENT", {"type": "arc", "radius": 5, "start_angle": 0, "end_angle": 360}),
            ("INVALID_ARGUMENT", {"type": "ellipse", "radius": 5, "radius2": 8}),
            (
                "FILLET_FAILED",
                {"type": "rectangle", "length": 10, "width": 10, "fillet_radius": 50},
            ),
        ):
            with self.subTest(code, **arguments):
                self.refused(code, "draft_create_curve", **arguments)

    def test_the_active_document_stays(self):
        other = FreeCAD.newDocument("McpOther")
        self.ok("draft_create_curve", document="McpDraft", type="circle", radius=5)
        self.assertEqual(FreeCAD.ActiveDocument.Name, other.Name)
        self.assertEqual(len(other.Objects), 0)
        self.assertEqual(self.document.UndoCount, 1)

    # Text

    def test_text_engraves_a_plate(self):
        plate = self.box(100, 30, 5)
        text = self.ok(
            "draft_create_text",
            text="V4 80",
            size=10,
            depth=2,
            placement={"position": [10, 10, 4]},
        )
        self.assertEqual(text["solid_count"], 4)
        self.assertAlmostEqual(text["bound_box"]["ZLength"], 2, 5)
        cut = self.ok("part_boolean", operation="Cut", objects=[plate.Name, text["object"]])
        self.assertAlmostEqual(cut["volume"], 15000 - text["volume"] / 2, 3)

    def test_text_follows_its_placement(self):
        turned = {"position": [0, 0, 0], "rotation_axis": [1, 0, 0], "rotation_angle": 90}
        text = self.ok("draft_create_text", text="B8", size=10, depth=3, placement=turned)
        self.assertAlmostEqual(text["bound_box"]["YLength"], 3, 5)
        self.assertAlmostEqual(text["bound_box"]["ZLength"], 10, 0)

    def test_text_that_cannot_be_drawn(self):
        self.refused("FONT_NOT_FOUND", "draft_create_text", text="A", size=5, font="Ariel")
        self.assertIn(
            "Arial", json.dumps(self.call("draft_create_text", text="A", size=5, font="Ariel"))
        )
        self.refused("INVALID_ARGUMENT", "draft_create_text", text="A\nB", size=5)
        self.refused("size", "draft_create_text", text="B8", size=1e-9)

    def test_arabic_letters_are_joined(self):
        # Kaf stands alone after reh, which does not reach for the next letter.
        self.assertEqual(arabic.visual("محرك"), "\ufed9\ufeae\ufea4\ufee3")
        self.assertEqual(arabic.visual("سلام"), "\ufee1\ufefc\ufeb3")
        self.assertEqual(arabic.visual("V4 80"), "V4 80")
        mixed = arabic.visual("محرك 80 mm جديد")
        self.assertTrue(mixed.startswith(arabic.visual("جديد")))
        self.assertIn("80 mm", mixed)
        self.assertEqual(arabic.visual("(باب)"), "(" + arabic.visual("باب") + ")")
        text = self.ok("draft_create_text", text="محرك", size=10, depth=1)
        self.assertEqual(text["label"], "محرك")
        # Meem, hah and reh are one piece without walls between them, kaf has a mark in it.
        self.assertEqual(text["solid_count"], 3)

    def test_joined_letters_are_engraved_completely(self):
        plate = self.box(120, 50, 5)
        place = {"position": [10, 20, 4]}
        text = self.ok(
            "draft_create_text", text="كورولا", size=14, depth=2, placement=place
        )
        self.assertEqual(text["solid_count"], 4)
        cut = self.ok("part_boolean", operation="Cut", objects=[plate.Name, text["object"]])
        self.assertAlmostEqual(cut["volume"], 30000 - text["volume"] / 2, 2)

    # Arrays

    def test_arrays(self):
        path = self.ok(
            "draft_create_curve", type="line", points=[[0, 0, 0], [0, 100, 0]], label="Path"
        )["object"]
        for arguments, count in (
            ({"type": "grid", "counts": [3, 2, 2], "spacing": [10, 10, 10]}, 12),
            ({"type": "polar", "count": 5, "center": [30, 0, 0]}, 5),
            (
                {
                    "type": "circular",
                    "circles": 2,
                    "radial_distance": 20,
                    "tangential_distance": 20,
                },
                7,
            ),
            ({"type": "path", "path": path, "count": 6}, 6),
            ({"type": "points", "points_object": path}, 2),
        ):
            for fuse in (False, True):
                with self.subTest(arguments["type"], fuse=fuse):
                    box = self.box(5, 5, 5)
                    result = self.ok("draft_array", object=box.Name, fuse=fuse, **arguments)
                    self.assertEqual(result["count"], count)
                    self.assertAlmostEqual(result["volume"], count * 125, 4)
                    self.assertFalse(box.Visibility)
                    box.Height = 10
                    self.document.recompute()
                    array = self.document.getObject(result["object"])
                    self.assertAlmostEqual(array.Shape.Volume, count * 250, 4)

    def test_array_joins_what_touches(self):
        box = self.box(10, 10, 10)
        result = self.ok(
            "draft_array",
            type="grid",
            object=box.Name,
            counts=[4, 1, 1],
            spacing=[8, 0, 0],
            fuse=True,
        )
        self.assertEqual(result["solid_count"], 1)
        self.assertAlmostEqual(result["volume"], 3400, 4)

    def test_wrong_arrays_are_refused(self):
        box = self.box(5, 5, 5).Name
        for code, arguments in (
            ("INVALID_ARGUMENT", {"type": "grid", "counts": [2, 2, 1], "spacing": [10, 0, 0]}),
            ("INVALID_ARGUMENT", {"type": "grid", "counts": [1, 1, 1], "spacing": [10, 0, 0]}),
            ("INVALID_ARGUMENT", {"type": "grid", "counts": [99, 99, 9], "spacing": [9, 9, 9]}),
            ("INVALID_ARGUMENT", {"type": "polar"}),
            ("INVALID_ARGUMENT", {"type": "polar", "count": 3, "circles": 2}),
            ("OBJECT_NOT_FOUND", {"type": "path", "count": 3, "path": "Nothing"}),
        ):
            with self.subTest(code, **arguments):
                self.refused(code, "draft_array", object=box, **arguments)

    # Sketches, flat faces and files

    def test_curves_become_a_sketch(self):
        frame = self.ok("draft_create_curve", type="rectangle", length=30, width=20)["object"]
        hole = self.ok(
            "draft_create_curve", type="circle", radius=5, placement={"position": [15, 10, 0]}
        )["object"]
        sketch = self.ok("draft_to_sketch", objects=[frame, hole])
        self.assertEqual(sketch["geometry_count"], 5)
        self.assertEqual((sketch["closed_wires"], sketch["open_wires"]), (2, 0))
        self.assertGreater(sketch["constraint_count"], 4)
        plate = self.ok("part_modify", operation="Extrude", object=sketch["sketch"], length=10)
        self.assertAlmostEqual(plate["volume"], 6000 - 250 * math.pi, 4)

    def test_objects_in_two_planes_give_no_sketch(self):
        names = [
            self.ok(
                "draft_create_curve", type="circle", radius=5, placement={"position": [0, 0, z]}
            )["object"]
            for z in (0, 10)
        ]
        self.refused("NOT_PLANAR", "draft_to_sketch", objects=names)

    def test_face_goes_to_a_dxf_file_and_back(self):
        box = self.box(30, 20, 10, at=(50, 60, 70))
        number = next(
            index
            for index, face in enumerate(box.Shape.Faces, 1)
            if face.normalAt(0, 0).isEqual(FreeCAD.Vector(1, 0, 0), 1e-6)
        )
        flat = self.ok(
            "draft_lay_flat",
            object=box.Name,
            face=f"Face{number}",
            state_token=self.token(box.Name),
        )
        self.assertAlmostEqual(flat["area"], 200, 5)
        limits = flat["bound_box"]
        for name in ("XMin", "YMin", "ZMin", "ZMax"):
            self.assertAlmostEqual(limits[name], 0, 6)
        self.ok("export_model", objects=[flat["object"]], path="side.dxf")
        back = self.ok("import_model", path="side.dxf")["objects"][0]
        self.assertAlmostEqual(self.document.getObject(back["name"]).Shape.Length, 60, 4)
        self.refused("NOT_FLAT", "export_model", objects=[box.Name], path="box.dxf")
        sketch = self.ok("draft_to_sketch", objects=[back["name"]])
        self.assertEqual(sketch["closed_wires"], 1)

    def test_blocks_of_a_dxf_file_are_read_once(self):
        (self.workspace / "blocks.dxf").write_text(_BLOCK_DXF)
        documents = set(FreeCAD.listDocuments())
        entry = self.ok("import_model", path="blocks.dxf")["objects"][0]
        shape = self.document.getObject(entry["name"]).Shape
        self.assertEqual(len(shape.Edges), 2)
        self.assertAlmostEqual(shape.BoundBox.XMin, 8, 4)
        self.assertAlmostEqual(shape.BoundBox.XMax, 32, 4)
        self.assertEqual(set(FreeCAD.listDocuments()), documents)
        self.assertEqual(FreeCAD.ActiveDocument.Name, self.document.Name)

    def test_svg_file_keeps_its_size(self):
        (self.workspace / "frame.svg").write_text(_SVG)
        entry = self.ok("import_model", path="frame.svg")["objects"][0]
        box = self.document.getObject(entry["name"]).Shape.BoundBox
        self.assertAlmostEqual(box.XLength, 30, 3)
        self.assertAlmostEqual(box.YLength, 10, 3)
        for name in ("empty.svg", "empty.dxf"):
            (self.workspace / name).write_text("nothing")
            self.refused("IMPORT_FAILED", "import_model", path=name)

    # Notes

    def test_dimension_follows_the_object(self):
        box = self.box(30, 20, 10)
        ends = [
            f"Vertex{index}"
            for index, vertex in enumerate(box.Shape.Vertexes, 1)
            if vertex.Point.y == 0 and vertex.Point.z == 0
        ]
        note = self.ok(
            "draft_annotate",
            object=box.Name,
            vertices=ends,
            state_token=self.token(box.Name),
            line_through=[0, -10, 0],
        )
        self.assertAlmostEqual(note["distance"], 30, 5)
        box.Length = 45
        self.document.recompute()
        self.assertAlmostEqual(self.document.getObject(note["object"]).Distance.Value, 45, 5)
        free = self.ok("draft_annotate", points=[[0, 0, 0], [3, 4, 0]])
        self.assertAlmostEqual(free["distance"], 5, 5)
        text = self.ok("draft_annotate", text="Inlet\nside", position=[5, 5, 5])
        self.assertEqual(self.document.getObject(text["object"]).Text, ["Inlet", "side"])
        self.refused("INVALID_ARGUMENT", "draft_annotate", text="A", points=[[0, 0, 0], [1, 0, 0]])
        self.refused("INVALID_ARGUMENT", "draft_annotate")


def _vertex(point):
    import Part

    return Part.Vertex(FreeCAD.Vector(*point))
