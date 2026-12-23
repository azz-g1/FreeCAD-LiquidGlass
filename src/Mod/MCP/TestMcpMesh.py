# SPDX-License-Identifier: LGPL-2.1-or-later

"""Tests of the mesh tools."""

import json
import math
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import FreeCAD
import Mesh

from mcpserver import (
    config,
    protocol,
    tools_document,
    tools_draft,
    tools_io,
    tools_mesh,
    tools_part,
)


def _refusal(position, operation):
    if operation == "difference" and position != "the same":
        return "NOTHING_CUT"
    return "EMPTY_RESULT"


class TestMcpMesh(unittest.TestCase):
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
        for provider in (tools_document, tools_part, tools_io, tools_draft, tools_mesh):
            provider.register(*registries)
        self.engine = protocol.McpProtocolEngine(*registries)
        self.document = FreeCAD.newDocument("McpMesh")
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

    def mesh(self, mesh, placement=None):
        feature = self.document.addObject("Mesh::Feature", "Mesh")
        feature.Mesh = mesh
        if placement:
            feature.Placement = placement
        return feature

    def box(self, size=10, at=(0, 0, 0)):
        """A cube around ``at``, moved by its placement."""
        return self.mesh(
            Mesh.createBox(size, size, size),
            FreeCAD.Placement(FreeCAD.Vector(*at), FreeCAD.Rotation()),
        )

    def test_mesh_of_a_solid(self):
        ball = self.document.addObject("Part::Sphere", "Ball")
        ball.Radius = 10
        self.document.recompute()
        rough = self.ok("mesh_from_object", object="Ball", linear_deflection=0.5)
        fine = self.ok(
            "mesh_from_object", object="Ball", linear_deflection=0.01, angular_deflection=5
        )
        exact = 4 / 3 * math.pi * 1000
        self.assertLess(rough["facet_count"], fine["facet_count"])
        self.assertAlmostEqual(fine["volume"] / exact, 1, 2)
        self.assertEqual((fine["is_closed"], fine["defects"]), (True, {}))
        self.assertFalse(ball.Visibility)
        self.assertEqual(self.ok("mesh_inspect", object=fine["object"])["defects"], {})
        self.refused("NOT_A_MESH", "mesh_inspect", object="Ball")

    def test_every_defect_is_found_and_repaired(self):
        points, facets = Mesh.createBox(10, 10, 10).Topology
        turned = [*facets]
        turned[3] = turned[3][::-1]
        cases = (
            ("open_edges", facets[1:]),
            ("facets_turned_wrong", turned),
            ("inside_out", [facet[::-1] for facet in facets]),
        )
        place = FreeCAD.Placement(FreeCAD.Vector(50, 0, 0), FreeCAD.Rotation(30, 0, 0))
        for defect, broken in cases:
            with self.subTest(defect):
                feature = self.mesh(Mesh.Mesh((points, broken)), place)
                self.assertIn(defect, self.ok("mesh_inspect", object=feature.Name)["defects"])
                result = self.ok("mesh_repair", object=feature.Name, allow_clear_redo=True)
                self.assertIn(defect, result["before"]["defects"])
                self.assertEqual(result["defects"], {})
                self.assertAlmostEqual(result["volume"], 1000, 1)
                self.assertTrue(feature.Placement.isSame(place, 1e-6))
                self.assertAlmostEqual(feature.Mesh.BoundBox.Center.x, 50, 3)
                self.document.undo()
                self.assertIn(defect, self.ok("mesh_inspect", object=feature.Name)["defects"])

    def test_open_edges_are_counted(self):
        points, facets = Mesh.createBox(10, 10, 10).Topology
        feature = self.mesh(Mesh.Mesh((points, facets[1:])))
        result = self.ok("mesh_inspect", object=feature.Name)
        self.assertEqual(result["defects"], {"open_edges": 3})
        self.assertIsNone(result["volume"])

    def test_large_holes_and_loose_parts(self):
        ball = Mesh.createSphere(10, 50)
        ball.removeFacets([facet.Index for facet in ball.Facets if facet.Points[0][2] > 5])
        dust = Mesh.createBox(1, 1, 1)
        dust.translate(30, 0, 0)
        ball.addMesh(dust)
        feature = self.mesh(ball)
        self.assertEqual(self.ok("mesh_inspect", object=feature.Name)["part_count"], 2)
        half = self.ok("mesh_repair", object=feature.Name, max_hole_edges=10)
        self.assertIn("open_edges", half["defects"])
        self.assertIn("max_hole_edges", half["hint"])
        whole = self.ok(
            "mesh_repair", object=feature.Name, max_hole_edges=500, remove_parts_below=20
        )
        self.assertEqual((whole["part_count"], whole["defects"]), (1, {}))

    def test_overlapping_parts_stay_closed(self):
        both = Mesh.createBox(10, 10, 10)
        other = Mesh.createBox(10, 10, 10)
        other.translate(5, 4, 3)
        both.addMesh(other)
        feature = self.mesh(both)
        result = self.ok("mesh_repair", object=feature.Name)
        self.assertTrue(result["is_closed"])
        self.assertIn("mesh_boolean", result["hint"])
        parts = self.ok("mesh_modify", operation="separate", object=feature.Name)["objects"]
        joined = self.ok(
            "mesh_boolean", operation="union", objects=[part["object"] for part in parts]
        )
        self.assertEqual(joined["defects"], {})
        self.assertAlmostEqual(joined["volume"], 2000 - 5 * 6 * 7, 1)

    def test_changes(self):
        feature = self.mesh(
            Mesh.createSphere(10, 100),
            FreeCAD.Placement(FreeCAD.Vector(20, 0, 0), FreeCAD.Rotation(0, 90, 0)),
        )
        volume = feature.Mesh.Volume
        fewer = self.ok(
            "mesh_modify", operation="decimate", object=feature.Name, target_facets=2000
        )
        self.assertLessEqual(fewer["facet_count"], 2000)
        self.assertAlmostEqual(fewer["volume"] / volume, 1, 1)
        smooth = self.ok("mesh_modify", operation="smooth", object=feature.Name)
        self.assertAlmostEqual(smooth["volume"] / fewer["volume"], 1, 1)
        half = self.ok(
            "mesh_modify",
            operation="cut",
            object=feature.Name,
            plane_point=[20, 0, 0],
            plane_normal=[1, 0, 0],
        )
        self.assertEqual(half["defects"], {})
        self.assertAlmostEqual(half["volume"] / smooth["volume"], 0.5, 1)
        self.assertAlmostEqual(half["bound_box"]["max"][0], 20, 3)
        inches = self.ok("mesh_modify", operation="scale", object=feature.Name, factor=25.4)
        self.assertAlmostEqual(inches["bound_box"]["max"][0], 508, 1)
        self.refused(
            "INVALID_ARGUMENT", "mesh_modify", operation="scale", object=feature.Name, iterations=2
        )
        self.refused(
            "EMPTY_RESULT",
            "mesh_modify",
            operation="cut",
            object=feature.Name,
            plane_point=[-9999, 0, 0],
            plane_normal=[1, 0, 0],
        )

    def test_a_mesh_inside_a_moved_container(self):
        container = self.document.addObject("App::Part", "Part")
        container.Placement.Base = FreeCAD.Vector(100, 0, 0)
        feature = self.box()
        container.addObject(feature)
        self.document.recompute()
        self.ok(
            "mesh_modify",
            operation="cut",
            object=feature.Name,
            plane_point=[102, 0, 0],
            plane_normal=[1, 0, 0],
        )
        self.assertAlmostEqual(feature.Mesh.Volume, 700, 1)
        solid = self.ok("mesh_to_solid", object=feature.Name)
        self.assertAlmostEqual(solid["bound_box"]["XMax"], 102, 3)

    def test_cut_through_a_bore_and_along_a_face(self):
        tube = self.ok(
            "mesh_boolean", operation="difference", objects=[self.box().Name, self.box(4).Name]
        )["object"]
        for point, volume in (([0, 0, 0], 468), ([0, 0, -2], 300)):
            half = self.ok(
                "mesh_modify",
                operation="cut",
                object=tube,
                plane_point=point,
                plane_normal=[0, 0, 1],
            )
            self.assertEqual(half["defects"], {})
            self.assertAlmostEqual(half["volume"], volume, 1)
        self.refused(
            "NOTHING_CUT",
            "mesh_modify",
            operation="cut",
            object=tube,
            plane_point=[0, 0, 5],
            plane_normal=[0, 0, 1],
        )

    def test_booleans_in_every_position(self):
        # Two cubes of 1000 mm3: volume of union, difference and intersection.
        cases = (
            ("crossing", 10, (5, 4, 3), (1790, 790, 210)),
            ("two faces in one plane", 10, (5, 0, 0), (1500, 500, 500)),
            ("one face on the other", 10, (10, 0, 0), (2000, None, None)),
            ("the same", 10, (0, 0, 0), (1000, None, 1000)),
            ("inside", 4, (0, 0, 0), (1000, 936, 64)),
            ("inside with one common face", 4, (3, 0, 0), (1000, 936, 64)),
            ("apart", 4, (50, 0, 0), (1064, None, None)),
        )
        for name, size, at, volumes in cases:
            for operation, volume in zip(("union", "difference", "intersect"), volumes):
                with self.subTest(name, operation=operation):
                    objects = [self.box().Name, self.box(size, at).Name]
                    arguments = {"operation": operation, "objects": objects}
                    if volume is None:
                        self.refused(_refusal(name, operation), "mesh_boolean", **arguments)
                        continue
                    result = self.ok("mesh_boolean", **arguments)
                    self.assertAlmostEqual(result["volume"], volume, 1)
                    self.assertTrue(result["is_closed"])

    def test_round_bodies_stay_closed(self):
        # The mesh kernel leaves holes in each of these.
        ball = self.mesh(Mesh.createSphere(10, 50))
        rod = Mesh.createCylinder(3, 60, True, 1, 40)
        rod.translate(-30, 0.3, 0.2)
        drilled = self.ok(
            "mesh_boolean", operation="difference", objects=[ball.Name, self.mesh(rod).Name]
        )
        self.assertEqual(drilled["defects"], {})
        self.assertLess(drilled["volume"], ball.Mesh.Volume - 500)
        for normal in ([1, 2, 3], [0, 1, 0]):
            half = self.ok(
                "mesh_modify",
                operation="cut",
                object=drilled["object"],
                plane_point=[0.1, 0.2, 0.3],
                plane_normal=normal,
            )
            self.assertEqual(half["defects"], {})

    def test_large_meshes_are_right_or_refused(self):
        ball = self.mesh(Mesh.createSphere(10, 100))
        other = Mesh.createSphere(10, 100)
        other.translate(7, 0.3, 0.2)
        objects = [ball.Name, self.mesh(other).Name]
        # Two balls of radius 10 at a distance of 7.0068 mm share this lens.
        distance = math.sqrt(7**2 + 0.3**2 + 0.2**2)
        lens = math.pi * (40 + distance) * (20 - distance) ** 2 / 12
        with mock.patch.object(tools_mesh, "_MAX_EXACT_FACETS", 100):
            for operation in ("union", "difference", "intersect"):
                response = self.call("mesh_boolean", operation=operation, objects=objects)
                answer = json.loads(response["result"]["content"][0]["text"])
                if "error" in answer:
                    self.assertEqual(answer["error"]["code"], "BOOLEAN_FAILED")
                    continue
                ball_volume = ball.Mesh.Volume
                expected = {
                    "union": 2 * ball_volume - lens,
                    "difference": ball_volume - lens,
                    "intersect": lens,
                }[operation]
                self.assertTrue(answer["is_closed"])
                self.assertAlmostEqual(answer["volume"] / expected, 1, 2)
            self.refused(
                "BOOLEAN_FAILED",
                "mesh_boolean",
                operation="union",
                objects=[self.box(size).Name for size in (10, 4)] + [ball.Name],
            )

    def test_open_mesh_is_refused(self):
        points, facets = Mesh.createBox(10, 10, 10).Topology
        broken = self.mesh(Mesh.Mesh((points, facets[1:]))).Name
        self.refused(
            "NOT_CLOSED", "mesh_boolean", operation="union", objects=[broken, self.box().Name]
        )
        self.refused("NOT_CLOSED", "mesh_to_solid", object=broken)

    def test_mesh_becomes_a_solid(self):
        cube = self.ok("mesh_to_solid", object=self.box().Name)
        self.assertEqual((cube["face_count"], cube["solid_count"]), (6, 1))
        self.assertAlmostEqual(cube["volume"], 1000, 3)
        hollow = self.ok(
            "mesh_boolean", operation="difference", objects=[self.box().Name, self.box(4).Name]
        )
        solid = self.ok("mesh_to_solid", object=hollow["object"])
        self.assertAlmostEqual(solid["volume"], 936, 3)
        self.assertTrue(solid["is_valid"])

    def test_section_becomes_a_part(self):
        feature = self.box(10, (100, 0, 0))
        section = self.ok(
            "mesh_section", object=feature.Name, plane_point=[0, 0, 2], plane_normal=[0, 0, 1]
        )
        self.assertEqual(section["wire_count"], 1)
        wire = section["wires"][0]
        self.assertTrue(wire["closed"])
        self.assertLessEqual(wire["corner_count"], 5)
        self.assertAlmostEqual(wire["length"], 40, 3)
        sketch = self.ok("draft_to_sketch", objects=[section["object"]])
        self.assertEqual(sketch["closed_wires"], 1)
        self.refused(
            "NOTHING_CUT",
            "mesh_section",
            object=feature.Name,
            plane_point=[0, 0, 50],
            plane_normal=[0, 0, 1],
        )

    def test_mesh_files(self):
        feature = self.box(10, (20, 0, 0))
        for ending in ("stl", "obj", "3mf", "ply"):
            with self.subTest(ending):
                self.ok("export_model", objects=[feature.Name], path=f"cube.{ending}")
                entry = self.ok("import_model", path=f"cube.{ending}")["objects"][0]
                self.assertAlmostEqual(entry["volume"], 1000, 2)
                self.assertAlmostEqual(entry["bound_box"]["XMin"], 15, 3)
