# SPDX-License-Identifier: LGPL-2.1-or-later

"""Tests of the tools that compare a made part with its design."""

import csv
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import FreeCAD
import MeshPart
import numpy
import Part

from mcpserver import protocol, tools_inspect, tools_inspection, tools_points


def vector(*values):
    return FreeCAD.Vector(*values)


def stepped(height=20.0, radius=6.0):
    """A block with a step 20 higher than ``height`` in the design, and a hole through it."""
    block = Part.makeBox(60, 40, 20).fuse(Part.makeBox(15, 40, height + 20, vector(45, 0, 0)))
    return block.cut(Part.makeCylinder(radius, 60, vector(15, 12, -5))).removeSplitter()


class TestMcpInspection(unittest.TestCase):
    def setUp(self):
        self.initial_documents = set(FreeCAD.listDocuments())
        self.addCleanup(self.close_documents)
        registries = (
            protocol.ToolRegistry(),
            protocol.ResourceRegistry(),
            protocol.PromptRegistry(),
        )
        for provider in (tools_inspect, tools_points, tools_inspection):
            provider.register(*registries)
        self.engine = protocol.McpProtocolEngine(*registries)
        self.document = FreeCAD.newDocument("McpInspection")
        self.document.UndoMode = 1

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
        response = self.call(name, **arguments)
        self.assertIn(code, json.dumps(response), response)
        after = [obj.Name for obj in self.document.Objects], self.document.UndoCount
        self.assertEqual(after, before)

    def part(self, shape, name="Design"):
        obj = self.document.addObject("Part::Feature", name)
        obj.Shape = shape
        self.document.clearUndos()
        return obj

    def cloud(self, points, name="Scan"):
        cloud = tools_points._Cloud(numpy.array(points, dtype=float))
        obj = tools_points._new_object(self.document, {}, cloud, name)
        self.document.clearUndos()
        return obj

    def scan(self, shape, step=1.0, noise=0.02, move=(0, 0, 0), keep=None, name="Scan"):
        source = self.part(shape, "Source")
        corners = tools_points._facets(self.document, source, 0.01)
        self.document.removeObject(source.Name)
        points, _ = tools_points._surface_points(corners, step, "Source")
        if keep is not None:
            points = points[keep(points)]
        points = points + numpy.random.default_rng(1).normal(0, noise, points.shape) + move
        return self.cloud(points, name)

    def percent(self, text):
        self.assertTrue(text.endswith(" %"), text)
        return float(text[:-2])

    def face(self, report, shape, center):
        """Return what the report says of the face whose middle is nearest to a place."""
        faces = shape.Faces
        number = min(
            range(len(faces)), key=lambda i: (faces[i].CenterOfMass - vector(*center)).Length
        )
        return next(face for face in report["faces"] if face["face"] == f"Face{number + 1}")

    def test_scan_of_a_part_with_two_faults(self):
        design = stepped()
        self.part(design)
        self.scan(stepped(20.4, 6.2))
        report = self.ok("inspection_compare", actual="Scan", nominal="Design", tolerance=0.1)
        self.assertEqual(report["tolerance"], [-0.1, 0.1])
        places = report["places_out_of_tolerance"]
        kinds = [(place["kind"], round(place["mean"], 1)) for place in places]
        self.assertEqual(kinds, [("over", 0.4), ("under", -0.2)])
        top = self.face(report, design, (52.5, 20, 40))
        self.assertAlmostEqual(top["mean"], 0.4, delta=0.03)
        hole = self.face(report, design, (15, 12, 10))
        self.assertAlmostEqual(hole["mean"], -0.2, delta=0.01)
        self.assertAlmostEqual(hole["spread"], 0.02, delta=0.005)
        worst = {face["face"] for face in report["faces"][:2]}
        self.assertEqual(worst, {top["face"], hole["face"]})
        for face in report["faces"][2:]:
            self.assertLess(self.percent(face["out_of_tolerance"]), 1.5)
            self.assertAlmostEqual(face["mean"], 0, delta=0.01)
        self.assertEqual(report["findings"], [])
        self.assertEqual(report["not_measured"]["faces"], [])
        # One step to undo, also of the group.
        self.assertEqual(self.document.UndoCount, 1)
        self.document.undo()
        self.assertEqual(len(self.document.Objects), 2)

    def test_part_and_mesh_against_the_design(self):
        self.part(stepped())
        made = self.part(stepped(20.4), "Made")
        report = self.ok("inspection_compare", actual="Made", nominal="Design", tolerance=0.1)
        share = (made.Shape.Area - stepped().Area + 15 * 40) / made.Shape.Area
        self.assertAlmostEqual(self.percent(report["over"]), 100 * share, delta=0.6)
        self.assertEqual(self.percent(report["under"]), 0)
        self.assertAlmostEqual(report["deviation"]["highest"]["value"], 0.4, places=4)
        coarse = self.document.addObject("Mesh::Feature", "Coarse")
        coarse.Mesh = MeshPart.meshFromShape(Shape=made.Shape, LinearDeflection=0.01)
        self.document.clearUndos()
        found = self.ok("inspection_compare", actual="Coarse", nominal="Design", tolerance=0.1)
        self.assertNotEqual(found["actual"], "Coarse")
        self.assertAlmostEqual(self.percent(found["over"]), 100 * share, delta=0.6)
        # The other way round it is too little, also against a mesh.
        turned = self.ok("inspection_compare", actual="Design", nominal="Coarse", tolerance=0.1)
        self.assertAlmostEqual(turned["deviation"]["lowest"]["value"], -0.4, delta=0.001)
        self.assertNotIn("faces", turned)

    def test_other_tolerances_of_a_comparison(self):
        self.part(stepped())
        self.scan(stepped(20.4), noise=0)
        first = self.ok(
            "inspection_compare", actual="Scan", nominal="Design", tolerance=0.1, search_radius=1
        )
        again = self.ok("inspection_get_report", object=first["object"])
        for key in ("tolerance", "within_tolerance", "places_out_of_tolerance", "faces"):
            self.assertEqual(again[key], first[key])
        wide = self.ok("inspection_get_report", object=first["object"], tolerance=0.5)
        self.assertEqual(wide["within_tolerance"], "100.00 %")
        self.assertEqual(wide["places_out_of_tolerance"], [])
        shifted = self.ok(
            "inspection_get_report", object=first["object"], tolerance=0.5, lower_tolerance=0.2
        )
        self.assertGreater(self.percent(shifted["under"]), 80)
        self.refused("INVALID_ARGUMENT", "inspection_get_report", object="Design")

    def test_side_that_was_not_scanned(self):
        design = stepped()
        self.part(design)
        self.scan(design, keep=lambda points: points[:, 2] > 0.5)
        report = self.ok("inspection_compare", actual="Scan", nominal="Design", tolerance=0.1)
        missing = report["not_measured"]
        self.assertEqual(len(missing["faces"]), 1)
        # Points of the sides are near to the border of the bottom.
        share = self.percent(missing["faces"][0]["share"])
        self.assertGreater(share, 60)
        bottom = (60 * 40 - numpy.pi * 36) / design.Area
        self.assertAlmostEqual(self.percent(missing["surface"]), share * bottom, delta=1)

    def test_poor_alignment_is_named(self):
        self.part(stepped())
        self.scan(stepped(), move=(0.3, 0, -0.2))
        report = self.ok("inspection_compare", actual="Scan", nominal="Design", tolerance=0.1)
        better = report["better_place"]
        for value, wanted in zip(better["move"], (-0.3, 0, 0.2)):
            self.assertAlmostEqual(value, wanted, delta=0.02)
        self.assertLess(better["rms_then"], 0.04)
        self.assertIn("points_align", " ".join(report["findings"]))

    def test_points_far_away_are_counted_apart(self):
        self.part(stepped())
        points = numpy.array(self.scan(stepped(), noise=0).Points.Points)
        stray = numpy.array([[30, 20, 60 + z] for z in range(200)])
        invalid = [[numpy.nan] * 3] * 5
        self.cloud(numpy.concatenate([points, stray, invalid]), "Dirty")
        report = self.ok("inspection_compare", actual="Dirty", nominal="Design", tolerance=0.1)
        self.assertEqual(report["points"], len(points) + 200)
        share = 100 * 200 / (len(points) + 200)
        self.assertAlmostEqual(self.percent(report["further_than_search_radius"]), share, 1)
        self.assertLess(report["deviation"]["highest"]["value"], 0.011)
        self.assertEqual(report["places_out_of_tolerance"][0]["worst"], "more than 0.5")
        self.assertIn("search_radius", " ".join(report["findings"]))

    def test_design_in_a_moved_container(self):
        container = self.document.addObject("App::Part", "Assembly")
        container.Placement = FreeCAD.Placement(
            vector(500, 20, 0), FreeCAD.Rotation(vector(0, 0, 1), 90)
        )
        design = self.part(stepped())
        container.addObject(design)
        self.document.recompute()
        moved = stepped()
        moved.Placement = container.Placement
        self.scan(moved)
        report = self.ok("inspection_compare", actual="Scan", nominal="Design", tolerance=0.1)
        self.assertGreater(self.percent(report["within_tolerance"]), 99.9)
        self.assertEqual(self.percent(report["not_measured"]["surface"]), 0)
        self.refused(
            "INVALID_ARGUMENT", "inspection_compare", actual="Scan", nominal="Assembly", tolerance=1
        )

    def test_several_parts_and_a_cloud_as_design(self):
        self.part(Part.makeBox(20, 20, 20), "Left")
        self.part(Part.makeBox(20, 20, 20, vector(40, 0, 0)), "Right")
        both = Part.makeCompound(
            [Part.makeBox(20, 20, 20), Part.makeBox(20, 20, 20.3, vector(40, 0, 0))]
        )
        self.scan(both)
        report = self.ok(
            "inspection_compare", actual="Scan", nominal=["Left", "Right"], tolerance=0.1
        )
        self.assertTrue(report["faces"][0]["face"].startswith("Right:Face"))
        self.assertAlmostEqual(report["faces"][0]["mean"], 0.3, delta=0.03)
        self.scan(both, step=0.5, noise=0, name="Other")
        report = self.ok("inspection_compare", actual="Scan", nominal="Other", tolerance=1)
        self.assertGreaterEqual(report["deviation"]["lowest"]["value"], 0)
        self.assertIn("no sign", report["findings"][0])

    def test_refusals(self):
        self.part(stepped())
        self.scan(stepped())
        compare = {"actual": "Scan", "nominal": "Design", "tolerance": 0.1}
        tool = "inspection_compare"
        self.refused("INVALID_ARGUMENT", tool, **{**compare, "nominal": "Scan"})
        self.refused("INVALID_ARGUMENT", tool, **compare, lower_tolerance=0.2)
        self.refused("INVALID_ARGUMENT", tool, **compare, search_radius=0.05)
        self.refused("INVALID_ARGUMENT", tool, **compare, spacing=1)
        self.refused("TOO_LARGE", tool, actual="Design", nominal="Scan", tolerance=1, spacing=0.01)
        with mock.patch.object(tools_inspection, "_MOST_SECONDS", 1e-6):
            self.refused("TOO_LARGE", tool, **compare)

    def test_probed_points(self):
        self.part(stepped())
        found = self.ok(
            "inspection_measure_points",
            nominal="Design",
            points=[[30, 5, 20.3], [30, 5, 19.8], [21.05, 12, 10]],
            tolerance=0.25,
            lower_tolerance=-0.1,
        )
        self.assertEqual(
            [(point["deviation"], point["state"]) for point in found["points"]],
            [(0.3, "over"), (-0.2, "under"), (-0.05, "ok")],
        )
        self.assertEqual(found["out_of_tolerance"], 2)
        self.assertEqual(found["points"][0]["face"], found["points"][1]["face"])
        self.assertEqual(self.document.UndoCount, 0)

    def test_thin_walls(self):
        case = Part.makeBox(60, 40, 20).cut(Part.makeBox(57, 37, 18.5, vector(2, 1.5, 1.5)))
        self.part(case, "Case")
        found = self.ok("inspection_wall_thickness", object="Case", minimum=1.2)
        self.assertAlmostEqual(found["thinnest"]["value"], 1, 4)
        self.assertEqual(found["usual_thickness"], 1.5)
        self.assertEqual(len(found["thin_places"]), 1)
        self.assertGreaterEqual(found["thin_places"][0]["from"][0], 59 - 1e-6)
        self.assertEqual(len(found["thin_places"][0]["faces"]), 2)
        mesh = self.document.addObject("Mesh::Feature", "Mesh")
        mesh.Mesh = MeshPart.meshFromShape(Shape=case, LinearDeflection=0.1)
        self.assertAlmostEqual(
            self.ok("inspection_wall_thickness", object="Mesh", minimum=0.5)["thinnest"]["value"],
            1,
            4,
        )
        self.part(case.Shells[0].Faces[0], "Skin")
        self.refused("NOT_SOLID", "inspection_wall_thickness", object="Skin", minimum=1)

    def test_rays_meet_the_first_triangle(self):
        random = numpy.random.default_rng(3)
        corners = random.uniform(0, 50, (700, 1, 3)) + random.normal(0, 3, (700, 3, 3))
        origins, ways = random.uniform(0, 50, (150, 3)), random.normal(size=(150, 3))
        ways[:30] = numpy.eye(3)[random.integers(0, 3, 30)]
        ways /= numpy.linalg.norm(ways, axis=1)[:, None]
        found, facet = tools_inspection._first_hits(origins, ways, corners)
        for origin, way, distance, number in zip(origins, ways, found, facet):
            sides = corners[:, 1:] - corners[:, :1]
            back = numpy.broadcast_to(-way, (len(corners), 1, 3))
            matrix = numpy.concatenate([sides, back], axis=1).transpose(0, 2, 1)
            u, v, far = numpy.linalg.solve(matrix, (origin - corners[:, 0])[:, :, None])[:, :, 0].T
            far = numpy.where((u >= 0) & (v >= 0) & (u + v <= 1) & (far > 0), far, numpy.inf)
            if numpy.isfinite(far.min()):
                self.assertAlmostEqual(distance, far.min(), 6)
                self.assertEqual(number, far.argmin())
            else:
                self.assertEqual(distance, numpy.inf)

    def test_table_of_the_points(self):
        self.part(stepped())
        self.cloud([[30, 5, 20.05], [30, 6, 20.3], [30, 7, 19.8], [30, 8, 29]])
        report = self.ok("inspection_compare", actual="Scan", nominal="Design", tolerance=0.1)
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "report.csv"
            with mock.patch.object(
                tools_inspection.guards, "resolve_workspace_path", return_value=target
            ):
                self.ok("inspection_export", object=report["object"], path="report.csv")
                self.refused(
                    "FILE_EXISTS", "inspection_export", object=report["object"], path="report.csv"
                )
            with open(target, encoding="utf-8", newline="") as file:
                rows = list(csv.DictReader(file))
        self.assertEqual(
            [row["state"] for row in rows], ["ok", "over", "under", "beyond search radius"]
        )
        self.assertEqual(
            [row["deviation_mm"] for row in rows], ["0.05000", "0.30000", "-0.20000", ""]
        )
        self.assertEqual(len({row["face"] for row in rows}), 1)

    def test_changed_design(self):
        design = self.part(stepped())
        self.scan(stepped(20.4))
        report = self.ok("inspection_compare", actual="Scan", nominal="Design", tolerance=0.1)
        design.Shape = stepped(20.4)
        stale = self.ok("inspection_get_report", object=report["object"])
        self.assertIn("Outdated", " ".join(stale["findings"]))
        self.document.recompute()
        fresh = self.ok("inspection_get_report", object=report["object"])
        self.assertGreater(self.percent(fresh["within_tolerance"]), 99.9)
        self.assertEqual(fresh["findings"], [])

    def test_moved_container(self):
        container = self.document.addObject("App::Part", "Assembly")
        container.addObject(self.part(stepped()))
        self.scan(stepped())
        report = self.ok("inspection_compare", actual="Scan", nominal="Design", tolerance=0.1)
        self.assertEqual(report["findings"], [])
        # The place of a container does not touch what is in it.
        container.Placement = FreeCAD.Placement(vector(0, 0, 3), FreeCAD.Rotation())
        self.document.recompute()
        moved = self.ok("inspection_get_report", object=report["object"])
        self.assertIn("Outdated", " ".join(moved["findings"]))
