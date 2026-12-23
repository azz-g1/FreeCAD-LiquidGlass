# SPDX-License-Identifier: LGPL-2.1-or-later

"""Tests of the Part, VarSet and file import/export tools.

The tools are called through the protocol engine; the results are then read from
the FreeCAD objects. Every file lives in a temporary directory.
"""

import contextlib
import json
import math
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import FreeCAD
import Part

import mcpserver
from mcpserver import (
    config,
    guards,
    protocol,
    tools_document,
    tools_inspect,
    tools_io,
    tools_part,
)

_PART_TOOLS = {"part_boolean", "part_create_primitive", "part_modify"}
_OBJECT_TOOLS = {
    "copy_object",
    "create_varset",
    "set_appearance",
    "set_object_properties",
    "set_placement",
    "set_varset_property",
}
_IO_TOOLS = {"export_model", "import_model"}
# 20 x 20 x 10 mm box with a centred hole of 6 mm diameter.
_DRILLED = 4000 - 90 * math.pi


def _registries():
    registries = (protocol.ToolRegistry(), protocol.ResourceRegistry())
    return registries + (protocol.PromptRegistry(),)


class TestMcpPartAndIO(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name).resolve()
        self.workspace = self.base / "ws"
        self.outside = self.base / "ws-sibling"
        self.workspace.mkdir()
        self.outside.mkdir()
        self.settings = config.Settings(allowed_workspace=str(self.workspace))
        patch = mock.patch.object(config, "load_settings", lambda *args: self.settings)
        patch.start()
        self.addCleanup(patch.stop)
        self.initial_documents = set(FreeCAD.listDocuments())
        self.addCleanup(self.close_documents)
        registries = _registries()
        for provider in (tools_document, tools_inspect, tools_part, tools_io):
            provider.register(*registries)
        self.engine = protocol.McpProtocolEngine(*registries)
        self.document = self.new_document("McpPartAndIO")

    def close_documents(self):
        for name in set(FreeCAD.listDocuments()) - self.initial_documents:
            FreeCAD.closeDocument(name)

    def new_document(self, name):
        document = FreeCAD.newDocument(name)
        document.UndoMode = 1
        return document

    def call(self, tool, **arguments):
        arguments.setdefault("document", self.document.Name)
        response = self.engine.handle(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": tool, "arguments": arguments},
            }
        )
        self.assertIn("result", response, response)
        result = response["result"]
        self.assertEqual(result["content"][0]["type"], "text")
        self.assertEqual(json.loads(result["content"][0]["text"]), result["structuredContent"])
        return result

    def ok(self, tool, **arguments):
        result = self.call(tool, **arguments)
        self.assertFalse(result["isError"], result["structuredContent"])
        return result["structuredContent"]

    def refused(self, code, tool, **arguments):
        """The call fails with ``code`` (or one of them) and changes no document or file."""
        before = self.state(), self.files()
        result = self.call(tool, **arguments)
        self.assertTrue(result["isError"], result["structuredContent"])
        error = result["structuredContent"]["error"]
        self.assertIn(error["code"], code.split("|"), error)
        self.assertEqual((self.state(), self.files()), before)
        return error

    # -- helpers ------------------------------------------------------------

    def object(self, name):
        return self.document.getObject(name)

    def state(self):
        objects = {}
        for obj in self.document.Objects:
            shape = getattr(obj, "Shape", None)
            objects[obj.Name] = (
                sorted(obj.PropertiesList),
                obj.Label,
                obj.Visibility,
                str(getattr(obj, "Placement", None)),
                None if shape is None or shape.isNull() else shape.Volume,
            )
        return (
            self.document.UndoCount,
            self.document.RedoCount,
            self.document.getBookedTransactionID(),
            self.document.HasPendingTransaction,
            objects,
        )

    def files(self):
        """Every entry below the temporary directory, with the content of the files."""
        found = {}
        for root, directories, names in os.walk(self.base):
            for name in directories + names:
                path = Path(root) / name
                content = None
                if path.is_symlink():
                    content = os.readlink(path)
                elif path.is_file():
                    content = path.read_bytes()
                found[str(path.relative_to(self.base))] = content
        return found

    def primitive(self, kind, **arguments):
        return self.ok("part_create_primitive", type=kind, **arguments)["object"]

    def box(self, length=20, width=20, height=10, **arguments):
        return self.primitive("Box", length=length, width=width, height=height, **arguments)

    def drilled(self):
        box = self.box()
        hole = self.primitive("Cylinder", radius=3, height=10, placement={"position": [10, 10, 0]})
        return self.ok("part_boolean", operation="Cut", objects=[box, hole])["object"]

    def volume(self, name):
        shape = self.object(name).Shape
        self.assertTrue(shape.isValid())
        return sum(solid.Volume for solid in shape.Solids)

    def assert_box(self, box, expected):
        """``box`` is a bound box of a result; ``expected`` is min and max per axis."""
        found = [box[axis + end] for axis in "XYZ" for end in ("Min", "Max")]
        for value, wanted in zip(found, expected, strict=True):
            self.assertAlmostEqual(value, wanted, delta=1e-4, msg=box)

    def token(self, name):
        return self.ok("inspect_geometry", object=name)["state_token"]

    def vertical_edge(self, name):
        """``(EdgeN, token)`` of the edge of a box along Z at x = y = 0."""
        found = self.ok("inspect_subelements", object=name, kind="edge", limit=200)
        for item in found["items"]:
            ends = item["endpoints"]
            if len(ends) == 2 and all(abs(end[0]) < 1e-6 and abs(end[1]) < 1e-6 for end in ends):
                return item["index_name"], found["state_token"]
        self.fail(f"{name} has no vertical edge at the origin")

    def face(self, name, normal):
        """``(FaceN, token)`` of the planar face with this normal."""
        found = self.ok("inspect_subelements", object=name, kind="face", limit=200)
        for item in found["items"]:
            if item["surface_type"] == "Plane" and math.dist(item["normal"], normal) < 1e-6:
                return item["index_name"], found["state_token"]
        self.fail(f"{name} has no face with normal {normal}")

    def profile(self, points):
        """A planar face, which no tool of this module creates."""
        vectors = [FreeCAD.Vector(*point) for point in points + points[:1]]
        obj = self.document.addObject("Part::Feature", "Profile")
        obj.Shape = Part.Face(Part.makePolygon(vectors))
        self.document.recompute()
        return obj.Name

    # -- tests --------------------------------------------------------------

    def test_registration(self):
        for module in ("mcpserver.tools_part", "mcpserver.tools_io"):
            self.assertIn(module, mcpserver.get_provider_modules())
        self.assertIn("TestMcpPartAndIO", FreeCAD.__unit_test__)
        for provider, names in (
            (tools_part, _PART_TOOLS | _OBJECT_TOOLS),
            (tools_io, _IO_TOOLS),
        ):
            registries = _registries()
            provider.register(*registries)
            specs = registries[0].specs()
            self.assertEqual({spec.name for spec in specs}, names)
            self.assertTrue(all(spec.mutates for spec in specs))
        with mock.patch.object(tools_part, "_part_available", lambda: False):
            registries = _registries()
            tools_part.register(*registries)
        self.assertEqual({spec.name for spec in registries[0].specs()}, _OBJECT_TOOLS)

    def test_primitive_boolean_cut_undo_redo(self):
        cut = self.drilled()
        self.assertAlmostEqual(self.volume(cut), _DRILLED, delta=1e-6)
        self.assertEqual(self.object(cut).TypeId, "Part::Cut")
        self.assertFalse(self.object("Box").Visibility)
        self.ok("undo")
        self.assertIsNone(self.object(cut))
        self.assertTrue(self.object("Box").Visibility)
        self.refused("REDO_HISTORY_PRESENT", "part_create_primitive", type="Box", length=1)
        self.ok("redo")
        self.assertAlmostEqual(self.volume(cut), _DRILLED, delta=1e-6)

    def test_primitives_and_placement(self):
        for kind, dimensions, volume in (
            ("Box", {"length": 2, "width": 3, "height": 4}, 24),
            ("Cylinder", {"radius": 2, "height": 5, "angle": 180}, 10 * math.pi),
            ("Sphere", {"radius": 3}, 36 * math.pi),
            ("Cone", {"radius1": 3, "radius2": 0, "height": 4}, 12 * math.pi),
            ("Torus", {"radius1": 10, "radius2": 2}, 80 * math.pi**2),
            (
                "Wedge",
                {
                    "xmin": 0,
                    "xmax": 10,
                    "ymin": 0,
                    "ymax": 10,
                    "zmin": 0,
                    "zmax": 10,
                    "x2min": 0,
                    "x2max": 10,
                    "z2min": 0,
                    "z2max": 10,
                },
                1000,
            ),
        ):
            result = self.ok("part_create_primitive", type=kind, **dimensions)
            self.assertAlmostEqual(result["volume"], volume, delta=1e-5, msg=kind)
            self.assertEqual(result["state_token"], self.token(result["object"]))

        placement = {"position": [5, 0, 0], "rotation_axis": [0, 0, 1], "rotation_angle": 90}
        box = self.box(placement=placement)
        bounds = self.ok("inspect_geometry", object=box)["BoundBox"]
        self.assert_box(bounds, (-15, 5, 0, 20, 0, 10))
        moved = self.ok("set_placement", object=box, placement={"position": [0, 0, 7]})
        # The rotation was left out, so it stays.
        self.assertAlmostEqual(moved["placement"]["rotation"]["angle_deg"], 90)
        self.assertAlmostEqual(self.object(box).Shape.BoundBox.ZMin, 7)
        self.ok("set_placement", object=box, placement={"yaw_pitch_roll": [0, 0, 0]})
        self.assertAlmostEqual(self.object(box).Shape.BoundBox.XMax, 20)

        self.refused("INVALID_ARGUMENT", "part_create_primitive", type="Box", radius=1)
        self.refused(
            "INVALID_ARGUMENT",
            "set_placement",
            object=box,
            placement={"rotation_axis": [0, 0, 0], "rotation_angle": 1},
        )
        result = self.call("part_create_primitive", type="Sphere", angle1=-200)
        self.assertTrue(result["isError"])
        self.assertIsNone(self.object("Sphere001"))

    def test_copies_follow_the_original(self):
        body = self.document.addObject("PartDesign::Body", "Piston")
        box = self.document.addObject("PartDesign::AdditiveBox", "Crown")
        body.addObject(box)
        box.Length = box.Width = box.Height = 10
        self.document.recompute()
        undo = self.document.UndoCount
        result = self.ok(
            "copy_object",
            object="Piston",
            placements=[
                {"position": [50, 0, 0]},
                {"position": [100, 0, -5], "yaw_pitch_roll": [0, 0, 180]},
            ],
        )
        self.assertEqual(self.document.UndoCount, undo + 1)
        names = [copy["object"] for copy in result["copies"]]
        self.assertEqual(len(set(names)), 2)
        for name, corner in zip(names, ((50, 0, 0), (100, -10, -15))):
            bounds = Part.getShape(self.document.getObject(name)).BoundBox
            for value, wanted in zip((bounds.XMin, bounds.YMin, bounds.ZMin), corner):
                self.assertAlmostEqual(value, wanted)
        box.Height = 20
        self.document.recompute()
        copied = Part.getShape(self.document.getObject(names[0]))
        self.assertAlmostEqual(copied.Volume, 2000)
        self.ok("inspect_geometry", object=names[0])

        self.refused("INVALID_ARGUMENT", "copy_object", object=names[0], placements=[{}])
        self.refused("INSIDE_BODY", "copy_object", object="Crown", placements=[{}])
        self.document.undo()
        self.document.undo()
        self.assertIsNone(self.document.getObject(names[0]))

    def test_other_booleans(self):
        first = self.box(10, 10, 10)
        second = self.box(10, 10, 10, placement={"position": [5, 0, 0]})
        far = self.box(1, 1, 1, placement={"position": [100, 0, 0]})
        for operation, objects, volume in (
            ("Fuse", [first, second], 1500),
            ("Common", [first, second], 500),
            ("Fuse", [first, second, far], 1501),
        ):
            result = self.ok("part_boolean", operation=operation, objects=objects, refine=True)
            self.assertAlmostEqual(result["volume"], volume, delta=1e-6, msg=operation)
        section = self.ok("part_boolean", operation="Section", objects=[first, second])
        self.assertEqual((section["solid_count"], section["face_count"]), (0, 0))
        self.assertGreater(section["edge_count"], 0)
        compound = self.ok("part_boolean", operation="Compound", objects=[first, far])
        self.assertEqual(compound["solid_count"], 2)

        # OpenCASCADE answers an empty result, which FreeCAD may also report as a failure.
        self.refused(
            "EMPTY_SHAPE|RECOMPUTE_FAILED",
            "part_boolean",
            operation="Common",
            objects=[first, far],
        )
        self.refused("INVALID_ARGUMENT", "part_boolean", operation="Cut", objects=[first])
        self.refused(
            "INVALID_ARGUMENT",
            "part_boolean",
            operation="Compound",
            objects=[first],
            refine=True,
        )

    def test_modify_needs_state_token(self):
        box = self.box()
        edge, token = self.vertical_edge(box)
        fillet = {"operation": "Fillet", "object": box, "subelements": [edge], "radius": 2}
        self.refused("STATE_TOKEN_REQUIRED", "part_modify", **fillet)
        self.ok("set_placement", object=box, placement={"position": [0, 0, 1]})
        self.refused("STALE_REFERENCE", "part_modify", state_token=token, **fillet)

        edge, token = self.vertical_edge(box)
        result = self.ok("part_modify", state_token=token, **{**fillet, "subelements": [edge]})
        self.assertAlmostEqual(result["volume"], 4000 - (4 - math.pi) * 10, delta=1e-6)
        self.assertEqual(result["state_token"], self.token(result["object"]))
        self.ok("undo")
        self.assertIsNone(self.object(result["object"]))
        self.ok("redo")
        self.assertIsNotNone(self.object(result["object"]))

        other = self.box()
        edge, token = self.vertical_edge(other)
        chamfer = self.ok(
            "part_modify",
            operation="Chamfer",
            object=other,
            subelements=[edge],
            size=2,
            state_token=token,
        )
        self.assertAlmostEqual(chamfer["volume"], 4000 - 20, delta=1e-6)

        last = self.box()
        for arguments in (
            {"operation": "Mirror", "reference": f"{last}:Face1"},
            {"operation": "Extrude", "length": 1, "reference": f"{last}:Edge1"},
            {"operation": "Revolve", "reference": f"{last}:Edge1"},
        ):
            self.refused("STATE_TOKEN_REQUIRED", "part_modify", object=last, **arguments)
        self.refused("INVALID_ARGUMENT", "part_modify", operation="Fillet", object=last, radius=1)

    def test_mirror_extrude_revolve_offset(self):
        box = self.box()
        mirrored = self.ok("part_modify", operation="Mirror", object=box, plane="YZ")
        self.assert_box(mirrored["bound_box"], (-20, 0, 0, 20, 0, 10))
        face, token = self.face(box, [1, 0, 0])
        mirrored = self.ok(
            "part_modify",
            operation="Mirror",
            object=box,
            reference=f"{box}:{face}",
            state_token=token,
        )
        self.assert_box(mirrored["bound_box"], (20, 40, 0, 20, 0, 10))

        flat = self.profile([(0, 0, 0), (10, 0, 0), (10, 5, 0), (0, 5, 0)])
        extruded = self.ok(
            "part_modify", operation="Extrude", object=flat, length=4, direction=[0, 0, 1]
        )
        self.assertAlmostEqual(extruded["volume"], 200, delta=1e-6)
        edge, token = self.vertical_edge(box)
        extruded = self.ok(
            "part_modify",
            operation="Extrude",
            object=flat,
            length=4,
            reference=f"{box}:{edge}",
            state_token=token,
        )
        self.assertAlmostEqual(extruded["volume"], 200, delta=1e-6)

        upright = self.profile([(5, 0, 0), (7, 0, 0), (7, 0, 3), (5, 0, 3)])
        revolved = self.ok(
            "part_modify", operation="Revolve", object=upright, axis_direction=[0, 0, 1]
        )
        self.assertAlmostEqual(revolved["volume"], 72 * math.pi, delta=1e-5)

        cube = self.box(10, 10, 10)
        offset = self.ok(
            "part_modify", operation="Offset3D", object=cube, offset=1, join="Intersection"
        )
        self.assertAlmostEqual(offset["volume"], 1728, delta=1e-5)

    def test_varset_drives_box_through_expression(self):
        varset = self.ok(
            "create_varset",
            variables=[{"name": "Width", "type": "App::PropertyLength", "value": 20}],
        )["object"]
        box = self.box(length=1)
        self.ok("set_expression", object=box, property="Length", expression=f"{varset}.Width")
        self.assertAlmostEqual(self.volume(box), 4000, delta=1e-6)
        result = self.ok("set_varset_property", varset=varset, name="Width", value=35)
        self.assertFalse(result["added"])
        self.assertAlmostEqual(self.volume(box), 7000, delta=1e-6)
        self.ok("undo")
        self.assertAlmostEqual(self.volume(box), 4000, delta=1e-6)
        self.ok("redo")
        self.assertAlmostEqual(self.volume(box), 7000, delta=1e-6)

        for name, type_id, value in (
            ("Turn", "App::PropertyAngle", 45),
            ("Ratio", "App::PropertyFloat", 1.5),
            ("Count", "App::PropertyInteger", 3),
        ):
            result = self.ok(
                "set_varset_property", varset=varset, name=name, type=type_id, value=value
            )
            self.assertTrue(result["added"])
            self.assertEqual(result["variables"][name], {"type": type_id, "value": value})

        self.refused(
            "EXPRESSION_BOUND", "set_object_properties", object=box, properties={"Length": 5}
        )
        self.refused(
            "TYPE_MISMATCH",
            "set_varset_property",
            varset=varset,
            name="Width",
            type="App::PropertyFloat",
            value=1,
        )
        self.refused("INVALID_ARGUMENT", "set_varset_property", varset=varset, name="No", value=1)
        self.refused(
            "INVALID_ARGUMENT", "set_varset_property", varset=varset, name="Count", value=1.5
        )
        result = self.call("set_varset_property", varset=varset, name="Width", value=-1)
        self.assertTrue(result["isError"], result["structuredContent"])
        self.assertAlmostEqual(self.volume(box), 7000, delta=1e-6)

    def test_object_properties_and_appearance(self):
        box = self.box()
        result = self.ok(
            "set_object_properties",
            object=box,
            properties={
                "Height": 5,
                "Label": "Plate",
                "Placement": {"position": [1, 2, 3]},
            },
        )
        self.assertEqual(result["properties"]["Height"], 5)
        self.assertEqual(self.object(box).Label, "Plate")
        self.assertAlmostEqual(self.volume(box), 2000, delta=1e-6)
        self.assertAlmostEqual(self.object(box).Placement.Base.z, 3)

        for code, properties in (
            ("PROPERTY_NOT_ALLOWED", {"Shape": "x"}),
            ("PROPERTY_NOT_ALLOWED", {"ExpressionEngine": []}),
            ("PROPERTY_NOT_FOUND", {"Proxy": 1}),
            ("INVALID_ARGUMENT", {"Height": "tall"}),
            # All or none: the first one is fine.
            ("INVALID_ARGUMENT", {"Width": 3, "Height": True}),
        ):
            self.refused(code, "set_object_properties", object=box, properties=properties)

        if FreeCAD.GuiUp:
            self.ok("set_appearance", object=box, transparency=50)
        else:
            self.refused("GUI_UNAVAILABLE", "set_appearance", object=box, transparency=50)

    def test_step_and_brep_round_trip(self):
        cut = self.drilled()
        for name in ("part.step", "part.brep", "part.iges"):
            result = self.ok("export_model", objects=[cut], path=name)
            self.assertEqual(result["path"], str(self.workspace / name))
            self.assertEqual(result["byte_size"], (self.workspace / name).stat().st_size)
            self.assertGreater(result["byte_size"], 0)

        for name in ("part.step", "part.brep"):
            target = self.new_document("Imported")
            # The reader of Import also opens what a STEP file refers to, anywhere.
            importer = tools_io._optional("Import")
            guard = contextlib.nullcontext()
            if importer:
                guard = mock.patch.object(importer, "insert", side_effect=AssertionError("used"))
            with guard:
                result = self.ok("import_model", document=target.Name, path=name)
            solids = [
                solid
                for entry in result["objects"]
                for solid in target.getObject(entry["name"]).Shape.Solids
            ]
            self.assertEqual(len(solids), 1, result)
            self.assertTrue(solids[0].isValid())
            self.assertAlmostEqual(solids[0].Volume, _DRILLED, delta=1e-3)
            bounds = solids[0].BoundBox
            self.assertAlmostEqual(bounds.XLength, 20, delta=1e-4)
            self.assertAlmostEqual(bounds.ZLength, 10, delta=1e-4)
            self.ok("undo", document=target.Name)
            self.assertEqual(target.Objects, [])
            FreeCAD.closeDocument(target.Name)

    def test_iges_round_trip(self):
        box = self.box()
        for name in ("box.iges", "box.igs"):
            self.ok("export_model", objects=[box], path=name)
            result = self.ok("import_model", path=name)
            self.assertEqual(len(result["objects"]), 1, result)
            imported = result["objects"][0]["name"]
            shape = self.object(imported).Shape
            self.assertTrue(shape.isValid())
            self.assertEqual(len(shape.Faces), 6)
            self.assertAlmostEqual(shape.Area, 1600, delta=1e-3)
            self.assert_box(result["objects"][0]["bound_box"], (0, 20, 0, 20, 0, 10))
            self.ok("undo")
            self.assertIsNone(self.object(imported))
            self.ok("redo")

    def test_default_export_never_replaces_or_shows_a_partial_file(self):
        box = self.box()
        folder = self.workspace / "sub"
        folder.mkdir()
        target = folder / "race.brep"
        writer = tools_io._write_shape
        link = os.link

        def export(**arguments):
            return self.call("export_model", objects=[box], path="sub/race.brep", **arguments)

        def assert_failed(result, code):
            self.assertTrue(result["isError"], result["structuredContent"])
            self.assertEqual(result["structuredContent"]["error"]["code"], code)

        # Until the one step that names it, a reader sees no destination.
        seen = []

        def observed_writer(*arguments):
            writer(*arguments)
            seen.append(target.exists())

        def observed_link(source, destination):
            seen.append(target.exists())
            link(source, destination)
            seen.append(target.stat().st_size == os.path.getsize(source))

        with mock.patch.object(tools_io, "_write_shape", observed_writer):
            with mock.patch.object(os, "link", observed_link):
                result = export()
        self.assertFalse(result["isError"], result["structuredContent"])
        self.assertEqual(seen, [False, False, True])
        self.assertEqual(os.listdir(folder), [target.name])
        target.unlink()

        # Another program takes the name while the export is written.
        def competing(*arguments):
            writer(*arguments)
            target.write_bytes(b"other writer")

        with mock.patch.object(tools_io, "_write_shape", competing):
            assert_failed(export(), "FILE_EXISTS")
        self.assertEqual(target.read_bytes(), b"other writer")
        self.assertEqual(os.listdir(folder), [target.name])
        target.unlink()

        # The directory is replaced, with a file of that name in the new one.
        def replaced_directory(*arguments):
            writer(*arguments)
            shutil.rmtree(folder)
            folder.mkdir()
            target.write_bytes(b"other writer")

        with mock.patch.object(tools_io, "_write_shape", replaced_directory):
            assert_failed(export(), "WRITE_FAILED")
        self.assertEqual(target.read_bytes(), b"other writer")
        self.assertEqual(os.listdir(folder), [target.name])
        target.unlink()

        # A missing directory never leads to the helper that replaces files.
        folder.rmdir()
        with mock.patch.object(guards, "publish_file", side_effect=AssertionError("replacing")):
            assert_failed(export(), "DIRECTORY_MISSING")
        folder.mkdir()

        # Without hard links there is no safe way, so nothing is written.
        with mock.patch.object(os, "link", side_effect=OSError("no hard links")):
            assert_failed(export(), "WRITE_FAILED")
            self.assertEqual(os.listdir(folder), [])
            result = export(overwrite=True)
        self.assertFalse(result["isError"], result["structuredContent"])
        self.assertEqual(os.listdir(folder), [target.name])

    def test_stl_round_trip(self):
        cut = self.drilled()
        result = self.ok(
            "export_model",
            objects=[cut],
            path="part.stl",
            linear_deflection=0.01,
            angular_deflection=5,
        )
        self.assertGreater(result["byte_size"], 0)

        result = self.ok("import_model", path="part.stl")
        entry = result["objects"][0]
        mesh_object = self.object(entry["name"])
        self.assertEqual(mesh_object.TypeId, "Mesh::Feature")
        mesh = mesh_object.Mesh
        self.assertGreater(mesh.CountFacets, 0)
        self.assertEqual(entry["facet_count"], mesh.CountFacets)
        self.assertTrue(mesh.isSolid())
        self.assert_box(entry["bound_box"], (0, 20, 0, 20, 0, 10))
        self.assertAlmostEqual(mesh.Volume, _DRILLED, delta=1.0)

        # Meshes can be exported again, together with shapes.
        result = self.ok("export_model", objects=[mesh_object.Name, cut], path="both.obj")
        self.assertGreater(result["byte_size"], 0)
        self.refused(
            "INVALID_ARGUMENT",
            "export_model",
            objects=[cut],
            path="part.step",
            linear_deflection=1,
        )

    def test_workspace_and_overwrite_rejections(self):
        box = self.box()
        self.ok("export_model", objects=[box], path="good.brep")
        secret = self.outside / "secret.brep"
        secret.write_bytes((self.workspace / "good.brep").read_bytes())
        (self.workspace / "link.brep").symlink_to(secret)
        (self.workspace / "away").symlink_to(self.outside, target_is_directory=True)
        (self.workspace / "taken.brep").write_bytes(b"keep")

        for path in (
            str(secret),
            str(self.outside / "new.brep"),
            "../ws-sibling/secret.brep",
            "../ws-sibling/new.brep",
            "link.brep",
            "away/secret.brep",
        ):
            self.refused("PATH_OUTSIDE_WORKSPACE", "export_model", objects=[box], path=path)
            self.refused(
                "PATH_OUTSIDE_WORKSPACE",
                "export_model",
                objects=[box],
                path=path,
                overwrite=True,
            )
            self.refused("PATH_OUTSIDE_WORKSPACE", "import_model", path=path)

        self.refused("FILE_EXISTS", "export_model", objects=[box], path="taken.brep")
        self.refused("UNSUPPORTED_FORMAT", "export_model", objects=[box], path="a.txt")
        self.refused("UNSUPPORTED_FORMAT", "import_model", path="a.obj")
        self.refused("FILE_NOT_FOUND", "import_model", path="none.brep")
        self.ok("export_model", objects=[box], path="taken.brep", overwrite=True)
        self.assertNotEqual((self.workspace / "taken.brep").read_bytes(), b"keep")

        for name in ("bad.step", "bad.brep", "bad.stl"):
            (self.workspace / name).write_bytes(b"this is not a model\n")
            self.refused("IMPORT_FAILED", "import_model", path=name)

        self.settings = config.Settings(allowed_workspace="")
        self.refused("WORKSPACE_NOT_CONFIGURED", "export_model", objects=[box], path="b.brep")
        self.refused("WORKSPACE_NOT_CONFIGURED", "import_model", path="good.brep")

    def test_failure_after_writing_leaves_no_file(self):
        box = self.box()
        (self.workspace / "old.step").write_bytes(b"keep")
        (self.workspace / "old.stl").write_bytes(b"keep")

        def failing(writer):
            def run(*arguments):
                writer(*arguments)
                # The temporary file is complete at this point.
                self.assertGreater(os.path.getsize(arguments[-1]), 0)
                raise OSError("forced failure after writing")

            return run

        for attribute, names in (
            ("_write_shape", ("old.step", "new.step", "new.brep")),
            ("_write_mesh", ("old.stl", "new.stl")),
        ):
            writer = getattr(tools_io, attribute)
            with mock.patch.object(tools_io, attribute, failing(writer)):
                for name in names:
                    error = self.refused(
                        "WRITE_FAILED",
                        "export_model",
                        objects=[box],
                        path=name,
                        overwrite=True,
                    )
                    self.assertIn("forced failure", error["message"])
                    if name.startswith("new"):
                        self.refused("WRITE_FAILED", "export_model", objects=[box], path=name)
        self.assertEqual(sorted(os.listdir(self.workspace)), ["old.step", "old.stl"])
