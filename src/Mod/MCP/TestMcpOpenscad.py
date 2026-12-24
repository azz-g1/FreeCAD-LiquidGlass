# SPDX-License-Identifier: LGPL-2.1-or-later

"""Tests of the OpenSCAD tools, and of what they need of the OpenSCAD workbench.

The program OpenSCAD is not needed. A small script stands in for it where a .scad file
has to be translated.
"""

import json
import math
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import FreeCAD
import Mesh
import Part

from mcpserver import guards, protocol, tools_openscad

ROUND = "$fn = 0, $fa = 12, $fs = 2"
CUBE = "cube(size = [10, 10, 10], center = false);"
TOWER = "cube(size = [5, 5, 20], center = false);"
STICK = "cube(size = [2, 2, 30], center = false);"
SQUARE = "square(size = [10, 10], center = false);"
SMALL = "square(size = [4, 4], center = false);"
CIRCLE = f"circle({ROUND}, r = 3);"


def vector(*values):
    return FreeCAD.Vector(*values)


def moved(text, x=0, y=0, z=0):
    return f"multmatrix([[1, 0, 0, {x}], [0, 1, 0, {y}], [0, 0, 1, {z}], [0, 0, 0, 1]]) {{{text}}}"


def raised(text, more=""):
    return (
        f"linear_extrude(height = 5, center = false, convexity = 1, scale = [1, 1]{more}, "
        f"{ROUND}) {{{text}}}"
    )


class _OpenscadTestCase(unittest.TestCase):
    def setUp(self):
        self.initial_documents = set(FreeCAD.listDocuments())
        self.addCleanup(self.close_documents)
        registries = (
            protocol.ToolRegistry(),
            protocol.ResourceRegistry(),
            protocol.PromptRegistry(),
        )
        tools_openscad.register(*registries)
        self.engine = protocol.McpProtocolEngine(*registries)
        self.document = FreeCAD.newDocument("McpOpenscad")
        self.document.UndoMode = 1
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name).resolve() / "work"
        self.folder.mkdir()
        workspace = mock.patch.object(guards, "workspace_root", return_value=self.folder)
        workspace.start()
        self.addCleanup(workspace.stop)

    def close_documents(self):
        for name in set(FreeCAD.listDocuments()) - self.initial_documents:
            FreeCAD.closeDocument(name)

    def call(self, name, /, **arguments):
        message = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
        return self.engine.handle(message)

    def ok(self, name, /, **arguments):
        response = self.call(name, **arguments)
        self.assertIn("result", response, response)
        self.assertFalse(response["result"].get("isError"), response)
        return json.loads(response["result"]["content"][0]["text"])

    def refused(self, code, name, /, **arguments):
        before = [obj.Name for obj in self.document.Objects], self.document.UndoCount
        files = sorted(self.folder.iterdir())
        response = self.call(name, **arguments)
        self.assertIn(code, json.dumps(response), response)
        after = [obj.Name for obj in self.document.Objects], self.document.UndoCount
        self.assertEqual(after, before)
        self.assertEqual(sorted(self.folder.iterdir()), files)
        return json.dumps(response)

    def write(self, text, name="model.csg"):
        (self.folder / name).write_text(text, encoding="utf-8")
        return name

    def read(self, text):
        """Import a text into an empty document and return the answer."""
        for obj in list(self.document.Objects):
            if self.document.getObject(obj.Name):
                self.document.removeObject(obj.Name)
        self.document.clearUndos()
        return self.ok("openscad_import", path=self.write(text))

    def solid(self, text, volume, corner=None, delta=0.01, notes=0):
        """Import a text that gives one body, and check it."""
        found = self.read(text)
        self.assertEqual(found["object_count"], 1, found)
        self.assertEqual(len(found["not_exact"]), notes, found["not_exact"])
        entry = found["objects"][0]
        self.assertTrue(entry["is_valid"])
        self.assertAlmostEqual(entry["volume"], volume, delta=delta)
        shape = self.document.getObject(entry["name"]).Shape
        if corner:
            box = shape.optimalBoundingBox(False)
            for value, wanted in zip((box.XMin, box.YMin, box.ZMin), corner):
                self.assertAlmostEqual(value, wanted, delta=0.02)
        return self.document.getObject(entry["name"])

    def part(self, shape, name="Work", placement=None):
        obj = self.document.addObject("Part::Feature", name)
        obj.Shape = shape
        if placement:
            obj.Placement = placement
        self.document.clearUndos()
        return obj

    def box(self, name="Box", size=10, x=0):
        obj = self.document.addObject("Part::Box", name)
        obj.Length = obj.Width = obj.Height = size
        obj.Placement.Base.x = x
        self.document.recompute()
        self.document.clearUndos()
        return obj


class TestMcpOpenscad(_OpenscadTestCase):
    def test_import_is_a_tree(self):
        self.box("Mine")
        hole = f"cylinder({ROUND}, h = 30, r1 = 2, r2 = 2, center = true);"
        path = self.write(f"// a part\ndifference() {{\n\t{CUBE}\n\t{moved(hole, 5, 5, 5)}\n}}\n")
        found = self.ok("openscad_import", path=path, label="Block")
        self.assertEqual(found["not_exact"], [])
        self.assertEqual(found["tree"], {"Cut": 1, "Box": 1, "Cylinder": 1})
        entry = found["objects"][0]
        self.assertAlmostEqual(entry["volume"], 1000 - 40 * math.pi, places=5)
        cut = self.document.getObject(entry["name"])
        self.assertEqual(cut.Label, "Block")
        # It stays editable.
        cut.Tool.Radius = 3
        self.document.recompute()
        self.assertAlmostEqual(cut.Shape.Volume, 1000 - 90 * math.pi, places=5)
        while self.document.UndoCount:
            self.document.undo()
        self.assertEqual([obj.Name for obj in self.document.Objects], ["Mine"])

    def test_import_refusals(self):
        wrong = {
            "line 2: unexpected ';'": f"{CUBE}\ncube(size = [10, 10;\n",
            "roof is not known": f"roof() {{{SQUARE}}}",
            "unexpected character": f"{CUBE} & ",
            "ends too early": f"union() {{{CUBE}",
            "gives no geometry": "group();",
        }
        for message, text in wrong.items():
            with self.subTest(message=message):
                self.assertIn(
                    message, self.refused("IMPORT_FAILED", "openscad_import", path=self.write(text))
                )
        outside = self.folder.parent / "secret.stl"
        Mesh.createBox(1, 1, 1).write(str(outside))
        for name in ("../secret.stl", str(outside)):
            path = self.write(f'import(file = "{name}", layer = "", origin = [0, 0]);')
            self.refused("PATH_OUTSIDE_WORKSPACE", "openscad_import", path=path)
        path = self.write('import(file = "none.stl", layer = "", origin = [0, 0]);')
        self.refused("FILE_NOT_FOUND", "openscad_import", path=path)
        self.refused("FILE_NOT_FOUND", "openscad_import", path="none.csg")
        self.refused("UNSUPPORTED_FORMAT", "openscad_import", path="none.stl")
        path = self.write(CUBE)
        self.refused("INVALID_ARGUMENT", "openscad_import", path=path, parameters={"a": 1})

    def test_import_scad(self):
        program = self.folder.parent / "openscad"
        script = self.folder.parent / "openscad.py"
        # The path of Python can hold spaces, which the first line of a script cannot.
        program.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
        # Writes a cube of the wanted size, as the program would for this model.
        script.write_text(
            "import sys\n"
            "arguments = sys.argv[1:]\n"
            "source = open(arguments[-1]).read()\n"
            "if 'broken' in source:\n"
            "    sys.exit('ERROR: Parser error in line 1')\n"
            "size = dict(a.split('=', 1) for a in arguments if '=' in a).get('size', '10')\n"
            "print('WARNING: just a test', file=sys.stderr)\n"
            "out = open(arguments[arguments.index('-o') + 1], 'w')\n"
            "out.write(f'cube(size = [{size}, {size}, {size}], center = false);')\n"
        )
        program.chmod(0o755)
        model = 'size = 10; // [5:20]\nname = "x"; // Text\nhalf = size / 2;\n'
        path = self.write(model + "module m() { inner = 3; }\ncube(size);", "model.scad")
        with mock.patch.object(tools_openscad, "_program", return_value=None):
            self.refused("OPENSCAD_MISSING", "openscad_import", path=path)
            info = self.ok("openscad_get_info", path=path)
            self.assertEqual((info["openscad_installed"], info["can_import"]), (False, False))
        with mock.patch.object(tools_openscad, "_program", return_value=str(program)):
            info = self.ok("openscad_get_info", path=path)
            wanted = [
                {"name": "size", "value": "10", "comment": "[5:20]"},
                {"name": "name", "value": '"x"', "comment": "Text"},
            ]
            self.assertEqual(info["parameters"], wanted)
            found = self.ok("openscad_import", path=path, parameters={"size": 12})
            self.assertAlmostEqual(found["objects"][0]["volume"], 1728)
            self.assertEqual(found["openscad_messages"], ["WARNING: just a test"])
            self.assertEqual([file.name for file in self.folder.iterdir()], ["model.scad"])
            self.refused(
                "UNKNOWN_PARAMETER", "openscad_import", path=path, parameters={"seize": 1}
            )
            path = self.write("broken", "broken.scad")
            text = self.refused("IMPORT_FAILED", "openscad_import", path=path)
            self.assertIn("Parser error in line 1", text)
            path = self.write("include <../secret.scad>\ncube(1);", "outside.scad")
            self.refused("PATH_OUTSIDE_WORKSPACE", "openscad_import", path=path)
        self.assertEqual(tools_openscad._literal([1, 2.5, True, 'a"b']), '[1, 2.5, true, "a\\"b"]')

    def test_info_of_csg(self):
        path = self.write(f'// cube()\nunion() {{{CUBE}{TOWER}}}\nimport(file = "a.stl");')
        info = self.ok("openscad_get_info", path=path)
        self.assertEqual(info["operations"], {"union": 1, "cube": 2, "import": 1})
        self.assertEqual((info["files"], info["can_import"]), (["a.stl"], True))

    def round_trip(self, obj, polyhedra=0, delta=0.01, **more):
        """Export an object, read the file again and compare."""
        self.document.recompute()
        source = obj.Shape.copy()
        source.Placement = obj.getGlobalPlacement()
        found = self.ok(
            "openscad_export", objects=[obj.Name], path="out.scad", overwrite=True, **more
        )
        self.assertEqual(len(found["as_polyhedron"]), polyhedra, found)
        text = (self.folder / "out.scad").read_text()
        other = FreeCAD.newDocument("McpOpenscadAgain")
        self.write(text, "again.csg")
        found = self.ok("openscad_import", path="again.csg", document=other.Name)
        self.assertEqual(found["object_count"], 1)
        copy = other.getObject(found["objects"][0]["name"]).Shape
        self.assertTrue(copy.isValid())
        self.assertAlmostEqual(copy.Volume / source.Volume, 1, delta=delta)
        first, second = copy.optimalBoundingBox(False), source.optimalBoundingBox(False)
        for name in ("XMin", "YMin", "ZMin", "XMax", "YMax", "ZMax"):
            self.assertAlmostEqual(getattr(first, name), getattr(second, name), delta=0.05)
        FreeCAD.closeDocument(other.Name)
        FreeCAD.setActiveDocument(self.document.Name)
        return text

    def test_export(self):
        place = FreeCAD.Placement(vector(5, 6, 7), FreeCAD.Rotation(vector(1, 2, 3), 40))
        primitives = {
            "Box": {},
            "Sphere": {"Radius": 6},
            "Cylinder": {},
            "Cone": {},
            "Prism": {"Polygon": 5},
            "Torus": {},
        }
        for kind, values in primitives.items():
            with self.subTest(kind=kind):
                obj = self.document.addObject(f"Part::{kind}", kind)
                for name, value in values.items():
                    setattr(obj, name, value)
                obj.Placement = place
                self.round_trip(obj, delta=1e-6)
        self.document.Sphere.Angle3 = 120
        self.document.Cylinder.Angle = 90
        self.round_trip(self.document.Sphere, 1)
        self.round_trip(self.document.Cylinder, 1)

    def test_export_of_trees(self):
        place = FreeCAD.Placement(vector(5, 6, 7), FreeCAD.Rotation(vector(0, 0, 1), 90))
        box = self.box()
        ball = self.document.addObject("Part::Sphere", "Ball")
        rod = self.document.addObject("Part::Cylinder", "Rod")
        ball.Radius = 6
        for kind, values in {
            "Cut": {"Base": box, "Tool": ball},
            "Fuse": {"Base": box, "Tool": ball},
            "Common": {"Base": box, "Tool": ball},
            "MultiFuse": {"Shapes": [box, ball, rod]},
            "MultiCommon": {"Shapes": [box, ball, rod]},
            "Mirroring": {"Source": box, "Normal": vector(1, 1, 0), "Base": vector(3, 0, 0)},
        }.items():
            with self.subTest(kind=kind):
                obj = self.document.addObject(f"Part::{kind}", kind)
                for name, value in values.items():
                    setattr(obj, name, value)
                obj.Placement = place
                self.round_trip(obj, delta=1e-6)
        wires = [
            Part.makePolygon([vector(a, a), vector(b, a), vector(b, b), vector(a, b), vector(a, a)])
            for a, b in ((0, 10), (3, 6))
        ]
        face = self.part(Part.makeFace(wires, "Part::FaceMakerBullseye").Faces[0], "Area")
        pad = self.document.addObject("Part::Extrusion", "Pad")
        pad.Base, pad.DirMode, pad.LengthFwd, pad.Solid = face, "Normal", 5, True
        pad.Symmetric, pad.Placement = True, place
        text = self.round_trip(pad, delta=1e-6)
        self.assertIn("paths = [[0, 1, 2, 3], [4, 5, 6, 7]]", text)
        face.Placement = FreeCAD.Placement(vector(), FreeCAD.Rotation(vector(1, 0, 0), 90))
        self.round_trip(pad, 1, delta=1e-6)

    def exported_volume(self, group):
        self.document.recompute()
        self.ok("openscad_export", objects=[group.Name], path="group.csg", overwrite=True)
        other = FreeCAD.newDocument("McpOpenscadGroup")
        found = self.ok("openscad_import", path="group.csg", document=other.Name)
        volume = sum(entry["volume"] for entry in found["objects"])
        FreeCAD.closeDocument(other.Name)
        FreeCAD.setActiveDocument(self.document.Name)
        return volume

    def test_export_of_a_group_leaves_out_operands(self):
        for kind in ("App::Part", "App::DocumentObjectGroup"):
            with self.subTest(kind=kind):
                group = self.document.addObject(kind, "Group")
                inner = self.document.addObject("App::DocumentObjectGroup", "Inner")
                base, tool, other = self.box(), self.box("Tool", 4, 8), self.box("Other", 2, 1)
                first = self.document.addObject("Part::Cut", "First")
                first.Base, first.Tool = base, tool
                second = self.document.addObject("Part::Cut", "Second")
                second.Base, second.Tool = first, other
                for obj in (base, inner, first, second):
                    group.addObject(obj)
                inner.addObject(tool)
                inner.addObject(other)
                self.assertAlmostEqual(self.exported_volume(group), 1000 - 32 - 8, places=3)

    def test_export_of_a_group_without_a_common_volume(self):
        group = self.document.addObject("App::Part", "Group")
        common = self.document.addObject("Part::Common", "Common")
        common.Base, common.Tool = self.box(), self.box("Tool", 10, 50)
        rest = self.box("Rest", 3, 100)
        for obj in (common.Base, common.Tool, common, rest):
            group.addObject(obj)
        self.assertAlmostEqual(self.exported_volume(group), 27, places=3)

    def test_export_of_an_empty_group_is_refused(self):
        group = self.document.addObject("App::Part", "Group")
        group.addObject(self.document.addObject("App::DocumentObjectGroup", "Inner"))
        self.document.recompute()
        self.refused("EXPORT_FAILED", "openscad_export", objects=["Group"], path="empty.csg")

    def test_export_of_a_group_keeps_what_stands_beside(self):
        group = self.document.addObject("App::Part", "Group")
        half, near = self.box(), self.box("Near", 5, 20)
        near.setExpression("Height", "Box.Height")
        near.AttachmentSupport = [(half, "")]
        mirror = self.document.addObject("Part::Mirroring", "Mirror")
        mirror.Source, mirror.Normal = half, vector(1, 0, 0)
        for obj in (half, near, mirror):
            group.addObject(obj)
        self.assertAlmostEqual(self.exported_volume(group), 1000 + 250 + 1000, places=3)
        # Only the mirrored half is meant now.
        half.Visibility = False
        self.assertAlmostEqual(self.exported_volume(group), 250 + 1000, places=3)

    def test_export_of_other_objects(self):
        place = FreeCAD.Placement(vector(5, 6, 7), FreeCAD.Rotation(vector(0, 0, 1), 90))
        hollow = Part.makeBox(10, 10, 10).cut(Part.makeBox(4, 4, 4, vector(3, 3, 3)))
        self.round_trip(self.part(hollow, "Hollow", place), 1, delta=1e-6)
        cell = self.document.addObject("App::Part", "Cell")
        cell.Placement = place
        box = self.box("Inside")
        cell.addObject(box)
        box.Placement = place
        self.round_trip(box, delta=1e-6)
        mesh = self.document.addObject("Mesh::Feature", "Mesh")
        mesh.Mesh = Mesh.createBox(10, 10, 10)
        mesh.Placement = place
        self.ok("openscad_export", objects=["Mesh"], path="mesh.csg")
        self.write((self.folder / "mesh.csg").read_text())
        found = self.ok("openscad_import", path="model.csg")["objects"][0]
        self.assertAlmostEqual(found["volume"], 1000, places=3)
        self.assertAlmostEqual(found["bound_box"]["XMin"], mesh.Mesh.BoundBox.XMin, places=3)
        # The corners of each face are clockwise seen from outside, as OpenSCAD wants them.
        points, facets = json.loads(
            "["
            + (self.folder / "mesh.csg").read_text().split("points = ")[1].split(", convexity")[0]
            .replace(", faces =", ",")
            + "]"
        )
        volume = sum(
            vector(*points[a]).dot(vector(*points[b]).cross(vector(*points[c])))
            for a, b, c in facets
        )
        self.assertAlmostEqual(volume / 6, -1000, places=3)

        self.refused("FILE_EXISTS", "openscad_export", objects=["Mesh"], path="mesh.csg")
        self.part(Part.makePlane(5, 5), "Flat")
        self.refused("EXPORT_FAILED", "openscad_export", objects=["Flat"], path="flat.csg")
        self.refused("UNSUPPORTED_FORMAT", "openscad_export", objects=["Mesh"], path="mesh.stl")

    def test_combine(self):
        self.box("Left", 10)
        self.box("Right", 4, 30)
        found = self.ok("openscad_combine", operation="hull", objects=["Left", "Right"])
        # The first box, and a frustum from its side at x = 10 to the far side at x = 34.
        self.assertEqual((found["is_valid"], found["solid_count"]), (True, 1))
        self.assertAlmostEqual(found["volume"], 1000 + 24 / 3 * (100 + 16 + 40), places=3)
        hull = self.document.getObject(found["object"])
        self.document.Right.Placement.Base.x = 10
        self.document.recompute()
        self.assertLess(hull.Shape.Volume, 1400)
        self.document.clearUndos()

        ball = self.document.addObject("Part::Sphere", "Ball")
        ball.Radius = 2
        self.document.recompute()
        self.document.clearUndos()
        found = self.ok("openscad_combine", operation="minkowski", objects=["Left", "Ball"])
        exact = 1000 + 600 * 2 + 30 * math.pi * 4 + 4 / 3 * math.pi * 8
        self.assertAlmostEqual(found["volume"] / exact, 1, delta=0.005)

        self.refused("INVALID_ARGUMENT", "openscad_combine", operation="minkowski",
                     objects=["Left"])  # fmt: skip
        self.part(Part.makePlane(5, 5), "Flat")
        self.refused("NOT_POSSIBLE", "openscad_combine", operation="hull", objects=["Left", "Flat"])
        ring = self.part(Part.makeTorus(10, 2), "Ring")
        other = self.part(Part.makeTorus(5, 1), "Other")
        with mock.patch.object(tools_openscad, "_program", return_value=None):
            self.refused("TOO_COMPLEX", "openscad_combine", operation="minkowski",
                         objects=[ring.Name, other.Name])  # fmt: skip

    def test_edit_tree(self):
        self.read(f"difference() {{{CUBE}union() {{{TOWER}{STICK}}}}}")
        cut = self.document.getObject("difference")
        ball = self.document.addObject("Part::Sphere", "Ball")
        ball.Radius = 3
        self.document.recompute()
        self.document.clearUndos()
        edit = {"operation": "replace", "object": "union", "new_object": "Ball"}
        self.refused("NOT_USED", "openscad_edit_tree", **{**edit, "object": "difference"})
        self.refused("CIRCULAR", "openscad_edit_tree", **{**edit, "new_object": "difference"})
        found = self.ok("openscad_edit_tree", **edit)
        self.assertEqual((found["changed"], found["unused"]), (["difference"], True))
        self.assertAlmostEqual(cut.Shape.Volume, 1000 - 4 / 3 * math.pi * 27 / 8, places=5)

        union = self.document.getObject("union")
        union.Placement.Base = vector(100, 0, 0)
        self.document.recompute()
        self.document.clearUndos()
        found = self.ok("openscad_edit_tree", operation="dissolve", object="union")
        self.assertEqual(len(found["parts"]), 2)
        for name in found["parts"]:
            self.assertEqual(self.document.getObject(name).Placement.Base.x, 100)
        self.refused("IN_USE", "openscad_edit_tree", operation="remove", object="Ball")
        # The ball is also used by another object, so it stays.
        other = self.document.addObject("Part::Mirroring", "Other")
        other.Source = ball
        self.document.recompute()
        self.document.clearUndos()
        found = self.ok("openscad_edit_tree", operation="remove", object="difference")
        self.assertEqual(sorted(found["removed"]), ["cube", "difference"])
        self.document.undo()
        self.assertAlmostEqual(self.document.difference.Shape.Volume, cut.Shape.Volume)

        fillet = self.document.addObject("Part::Fillet", "Fillet")
        fillet.Base = self.box("Edge")
        fillet.Edges = [(1, 1, 1)]
        self.document.addObject("Part::Chamfer", "Chamfer")
        sweep = self.document.addObject("Part::Sweep", "Sweep")
        sweep.Spine = (fillet, ["Edge1"])
        self.document.clearUndos()
        self.refused("SUBELEMENT_REFERENCE", "openscad_edit_tree", operation="replace",
                     object="Fillet", new_object="Ball")  # fmt: skip


class TestMcpOpenscadWorkbench(_OpenscadTestCase):
    """What the importer of the workbench makes of each operation of OpenSCAD."""

    def test_booleans(self):
        self.solid(f"intersection() {{{CUBE}}}", 1000)
        self.solid(f"intersection() {{{CUBE}{TOWER}}}", 250)
        self.solid(f"intersection() {{{CUBE}{TOWER}{STICK}}}", 40)
        self.solid(f"difference() {{{CUBE}{TOWER}{STICK}}}", 750)
        self.solid(f"difference() {{{CUBE}group();}}", 1000)
        # Both objects of the color are the base.
        both = f"color([1, 0, 0, 1]) {{{CUBE}{moved(CUBE, 20)}}}"
        self.solid(f"difference() {{{both}{TOWER}}}", 1750)
        self.solid(f"difference() {{render(convexity = 2) {{{both}}}{TOWER}}}", 1750)
        # Nothing minus something is nothing.
        self.solid(f"difference() {{group();{CUBE}}}{TOWER}", 500, notes=1)
        self.solid(f"intersection() {{{CUBE}group();}}{TOWER}", 500, notes=1)
        self.solid(f"difference();hull();{CUBE}", 1000)
        found = self.read(f"difference() {{{CUBE}%{TOWER}}}")
        for entry, volume in zip(found["objects"], (1000, 500), strict=True):
            self.assertAlmostEqual(entry["volume"], volume)
        self.assertIn("%", found["not_exact"][0])

    def test_transformations(self):
        long = "cube(size = [10, 20, 30], center = false);"
        turned = f"multmatrix([[0, -1, 0, 1], [1, 0, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]]) {{{long}}}"
        wide = f"multmatrix([[2, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]]) {{{turned}}}"
        obj = self.solid(moved(wide, 5), 12000, (-33, 0, 0))
        obj.Base.Height = 10
        self.document.recompute()
        self.assertAlmostEqual(obj.Shape.Volume, 4000)
        mirrored = "multmatrix([[-1, 0, 0, 3], [0, 1, 0, 4], [0, 0, 1, 5], [0, 0, 0, 1]])"
        self.solid(f"{mirrored} {{{long}}}", 6000, (-7, 4, 5))
        flat = "multmatrix([[0, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]])"
        self.solid(f"{flat} {{{CUBE}}}{TOWER}", 500, notes=1)

        def resize(size, auto, text):
            return f"resize(newsize = {size}, auto = {auto}) {{{text}}}"

        self.solid(resize("[20, 10, 10]", "[0, 0, 0]", moved(CUBE, 5)), 2000, (10, 0, 0))
        self.solid(resize("[20, 0, 5]", "[0, 0, 0]", CUBE), 1000)
        self.solid(resize("[20, 0, 0]", "[1, 1, 1]", long), 48000)
        self.solid(raised(resize("[20, 0, 0]", "[0, 0, 0]", SQUARE)), 1000)

    def test_flat_shapes(self):
        points = "[[0, 0], [10, 0], [10, 10], [0, 10], [2, 2], [4, 2], [4, 4], [2, 4]]"
        for paths, volume in (("undef", None), ("[[0, 1, 2, 3], [4, 5, 6, 7]]", 480)):
            if volume:
                text = f"polygon(points = {points}, paths = {paths}, convexity = 1);"
                self.solid(raised(text), volume)
        text = "polygon(points = [[0, 0], [10, 0], [10, 0], [0, 10], [0, 0]], paths = undef, "
        self.solid(raised(text + "convexity = 1);"), 250)
        self.solid(raised(f"difference() {{{SQUARE}{SMALL}}}"), 420)
        self.solid(raised(SQUARE + moved(CIRCLE, 20)), 500 + 45 * math.pi)
        self.solid(raised(f"offset(r = 1, {ROUND}) {{{SQUARE}}}"), 5 * (140 + math.pi))
        self.solid(raised(f"offset(delta = -1, {ROUND}) {{{SQUARE}}}"), 320)
        text = (
            'text(text = "A\\"b", size = 10, spacing = 1, font = "Arial", direction = "ltr", '
            f'language = "en", script = "Latn", halign = "center", valign = "center", {ROUND});'
        )
        found = self.read(raised(text))["objects"][0]["bound_box"]
        self.assertAlmostEqual(found["XMin"], -found["XMax"], delta=0.1)
        self.assertAlmostEqual(found["YLength"], 10, delta=0.5)
        self.assertEqual(self.document.text.String, 'A"b')

    def test_extrusions(self):
        self.solid(raised(SQUARE).replace("center = false", "center = true", 1), 500, (0, 0, -2.5))
        self.solid(raised(SQUARE, ", v = [0, 0, 1]"), 500)
        self.solid(raised(SQUARE, ", twist = 90"), 500, delta=1)
        self.solid(raised(SQUARE).replace("scale = [1, 1]", "scale = [0, 0]"), 500 / 3)
        ring = moved(CIRCLE, 10)
        full = 2 * math.pi * 10 * 9 * math.pi
        turn = "rotate_extrude(angle = %s, convexity = 2, $fn = %d, $fa = 12, $fs = 2) {%s}"
        self.solid(turn % (360, 0, ring), full)
        self.solid(turn % (90, 0, ring), full / 4, (0, 0, -3))
        self.solid(turn % ("90, start = 90", 0, ring), full / 4, (-13, 0, -3))
        self.solid(turn % (360, 8, ring), 1599.44, delta=0.1)

    def test_bodies_with_few_sides(self):
        def cylinder(sides, first, second):
            return (
                f"cylinder($fn = {sides}, $fa = 12, $fs = 2, h = 10, r1 = {first}, r2 = {second}, "
                "center = false);"
            )

        self.solid(cylinder(6, 5, 5), 10 * 37.5 * math.sqrt(3), delta=0.01)
        self.solid(cylinder(4, 5, 0), 500 / 3)
        self.solid(cylinder(4, 0, 5), 500 / 3)
        self.solid(cylinder(4, 5, 2), 10 / 3 * (50 + 8 + 20))
        # Rings at 22.5 and 67.5 deg from the axis, with 8 corners each
        self.solid("sphere($fn = 8, $fa = 12, $fs = 2, r = 10);", 3229.05, delta=0.01)
        self.solid("cube(size = [0, 1, 1], center = false);" + CUBE, 1000)

    def test_hull_minkowski_projection(self):
        ends = CIRCLE + moved(CIRCLE, 20)
        self.solid(raised(f"hull() {{{ends}}}"), 5 * (120 + 9 * math.pi), delta=0.5)
        angle = (
            "union() {cube(size = [20, 20, 5], center = false);"
            "cube(size = [5, 20, 20], center = false);}"
        )
        grown = f"minkowski(convexity = 0) {{{angle}cube(size = [2, 2, 2], center = true);}}"
        self.solid(grown, 22 * 22 * 7 + 7 * 22 * 15, (-1, -1, -1))
        self.solid(f"minkowski() {{{CUBE}{TOWER}{STICK}}}", 17 * 17 * 60)
        frame = f"difference() {{{SQUARE}{moved(SMALL, 3, 3)}}}"
        grown = f"minkowski(convexity = 0) {{{frame}square(size = [1, 1], center = true);}}"
        self.solid(raised(grown), 5 * (121 - 9))
        cone = f"cylinder({ROUND}, h = 5, r1 = 10, r2 = 5, center = false);"
        hole = f"cylinder({ROUND}, h = 15, r1 = 3, r2 = 3, center = true);"
        ring = f"difference() {{{cone}{hole}}}"
        shadow = f"projection(cut = false, convexity = 0) {{{ring}}}"
        self.solid(raised(shadow), 5 * math.pi * 91, delta=2)
        cut = f"projection(cut = true, convexity = 0) {{{moved(CUBE, 0, 0, -5)}}}"
        self.solid(raised(cut), 500)

    def test_files(self):
        Mesh.createBox(10, 10, 10).write(str(self.folder / "box.stl"))
        text = 'import(file = "box.stl", layer = "", origin = [0, 0], convexity = 1);'
        self.solid(text, 1000, (-5, -5, -5))

        def lines(layer, x, y, size):
            corners = [(x, y), (x + size, y), (x + size, y + size), (x, y + size), (x, y)]
            return "".join(
                f"0\nLINE\n8\n{layer}\n10\n{a}\n20\n{b}\n30\n0\n11\n{c}\n21\n{d}\n31\n0\n"
                for (a, b), (c, d) in zip(corners, corners[1:])
            )

        drawing = lines("frame", 0, 0, 10) + lines("frame", 3, 3, 4) + lines("other", 20, 0, 5)
        self.write(f"0\nSECTION\n2\nENTITIES\n{drawing}0\nENDSEC\n0\nEOF\n", "two.dxf")
        for layer, area in (("frame", 84), ("other", 25), ("", 109)):
            text = f'import(file = "two.dxf", layer = "{layer}", origin = [0, 0], {ROUND});'
            self.solid(raised(text), 5 * area)
            self.assertEqual(FreeCAD.ActiveDocument.Name, self.document.Name)
            self.assertEqual(self.document.UndoCount, 1)
        self.write(
            '<svg xmlns="http://www.w3.org/2000/svg" width="20mm" height="10mm" '
            'viewBox="0 0 20 10"><path d="M0 0 L20 0 L20 10 L0 10 Z"/></svg>',
            "sign.svg",
        )
        text = f'import(file = "sign.svg", layer = "", origin = [0, 0], {ROUND});'
        self.solid(raised(text), 1000, notes=1)
        self.assertEqual(self.document.UndoCount, 1)
        self.write("1 2 1\n2 3 2\n1 2 1\n", "hill.dat")
        found = self.read('surface(file = "hill.dat", center = true, convexity = 5);')
        self.assertAlmostEqual(found["objects"][0]["bound_box"]["XMin"], -1)
        self.assertEqual(found["objects"][0]["bound_box"]["ZLength"], 3)


if __name__ == "__main__":
    unittest.main()
