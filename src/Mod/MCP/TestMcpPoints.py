# SPDX-License-Identifier: LGPL-2.1-or-later

"""Tests of the tools for point clouds."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import FreeCAD
import numpy
import Part

from mcpserver import config, protocol, tools_inspect, tools_io, tools_points


def vector(*values):
    return FreeCAD.Vector(*values)


class TestMcpPoints(unittest.TestCase):
    def setUp(self):
        self.initial_documents = set(FreeCAD.listDocuments())
        self.addCleanup(self.close_documents)
        registries = (
            protocol.ToolRegistry(),
            protocol.ResourceRegistry(),
            protocol.PromptRegistry(),
        )
        for provider in (tools_inspect, tools_points, tools_io):
            provider.register(*registries)
        self.engine = protocol.McpProtocolEngine(*registries)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name).resolve()
        settings = config.Settings(allowed_workspace=str(self.directory))
        patch = mock.patch.object(config, "load_settings", lambda *_: settings)
        patch.start()
        self.addCleanup(patch.stop)
        self.document = FreeCAD.newDocument("McpPoints")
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
        self.assertEqual(FreeCAD.ActiveDocument, self.document)

    def file(self, name, text):
        (self.directory / name).write_text(text)
        return name

    def points(self, name):
        """Return the points where they are in the document."""
        obj = self.document.getObject(name)
        step = obj.getGlobalPlacement() * obj.Placement.inverse()
        return numpy.array([tuple(step.multVec(point)) for point in obj.Points.Points])

    def cloud(self, points, name="Cloud", **lists):
        """Add a cloud without a tool, and forget how."""
        obj = self.document.addObject("Points::Feature", name)
        points = numpy.array(points, dtype=float)
        lists = {key: numpy.array(values, dtype=float) for key, values in lists.items()}
        tools_points._write(obj, tools_points._Cloud(points, **lists), FreeCAD.Placement())
        self.document.clearUndos()
        return obj

    def part(self):
        """A part without any symmetry."""
        shape = Part.makeBox(60, 40, 20).cut(Part.makeCylinder(6, 40, vector(15, 12, -5)))
        shape = shape.fuse(Part.makeBox(15, 40, 20, vector(45, 0, 20)))
        obj = self.document.addObject("Part::Feature", "Part")
        obj.Shape = shape
        self.document.clearUndos()
        return obj

    # -- files ---------------------------------------------------------------

    def test_columns_of_text_files(self):
        for name, text, has, first in (
            ("a.csv", "X,Y,Z,R,G,B\n1,2,3,255,0,0\n4,5,6,0,255,0\n", ["color"], (1, 2, 3)),
            ("b.csv", "y;x;z;i\n1;2;3;0.5\n4;5;6;0.7\n", ["intensity"], (2, 1, 3)),
            ("c.xyz", "1 2 3 0 0 1\n4 5 6 0 1 0\n", ["normal"], (1, 2, 3)),
            ("d.pts", "2\n1 2 3 -5 255 0 9\n4 5 6 9 1 2 3\n", ["color", "intensity"], (1, 2, 3)),
            ("e.asc", "# made by hand\n1. .2e1 3\n4 5 6\n", [], (1, 2, 3)),
            ("f.txt", "1\t2\t3\t70\t80\n4\t5\t6\t1\t2\n", [], (1, 2, 3)),
        ):
            made = self.ok("points_import", path=self.file(name, text))
            self.assertEqual((made["has"], made["point_count"]), (has, 2), name)
            numpy.testing.assert_allclose(self.points(made["object"])[0], first)
        self.assertEqual(made["columns"], ["x", "y", "z", "not used", "not used"])
        color = self.document.getObject("a").Color
        self.assertEqual(color[1][:3], (0, 1, 0))
        self.assertEqual(color[1][3], 1)

    def test_lines_that_are_no_points(self):
        text = "1 2 3\n# next scan\n4 5 6\nbroken\n7 8\nnan nan nan\n9 9 9\n"
        made = self.ok("points_import", path=self.file("a.asc", text), label="Scan 1")
        self.assertEqual((made["point_count"], made["label"]), (3, "Scan 1"))
        self.assertEqual(made["skipped_lines"], 3)
        self.assertEqual(made["invalid_points_left_out"], 1)
        self.refused("NO_POINTS", "points_import", path=self.file("b.asc", "1,5 2,5 3,5\n"))
        self.refused("NO_POINTS", "points_import", path=self.file("c.ply", "ply\nrubbish"))
        self.refused("NO_POINTS", "points_import", path=self.file("d.asc", ""))
        self.refused("FILE_NOT_FOUND", "points_import", path="e.asc")
        self.refused("UNSUPPORTED_FORMAT", "points_import", path=self.file("f.step", "1 2 3"))

    def test_units_and_places_far_away(self):
        text = "512345.1234 4012345.5678 80.001\n512346.1234 4012346.5678 81.002\n"
        made = self.ok("points_import", path=self.file("survey.xyz", text), unit="m")
        self.assertEqual(made["bound_box"]["min"], [512345123.4, 4012345567.8, 80001])
        # Single precision alone would be wrong by up to 128 mm there.
        far = self.points(made["object"])[1]
        numpy.testing.assert_allclose(far, [512346123.4, 4012346567.8, 81002], atol=0.001, rtol=0)
        small = self.ok("points_import", path=self.file("small.xyz", "0 0 0\n1 1 1\n"))
        self.assertIn("unit", small["notes"][0])

    def test_written_and_read_again(self):
        points = numpy.random.default_rng(1).uniform(-900, 900, (500, 3))
        shades = numpy.linspace(0, 1, 500)
        color = numpy.stack([shades, shades[::-1], shades * 0, shades * 0 + 1], axis=1)
        obj = self.cloud(points, Color=color)
        obj.Placement = FreeCAD.Placement(vector(10, 20, 30), FreeCAD.Rotation(30, 20, 10))
        expected = self.points(obj.Name)
        for suffix, has in (("asc", []), ("ply", ["color"]), ("pcd", ["color"])):
            path = f"cloud.{suffix}"
            written = self.ok("points_export", object=obj.Name, path=path)
            self.assertEqual(written["without"], [] if has else ["color"])
            made = self.ok("points_import", path=path)
            self.assertEqual(made["has"], has, suffix)
            numpy.testing.assert_allclose(self.points(made["object"]), expected, atol=2e-4)
            if has:
                read = numpy.array(self.document.getObject(made["object"]).Color)
                numpy.testing.assert_allclose(read[:, :3], color[:, :3], atol=0.003)
        self.refused("FILE_EXISTS", "points_export", object=obj.Name, path="cloud.asc")
        self.refused("UNSUPPORTED_FORMAT", "points_export", object=obj.Name, path="cloud.e57")
        self.refused("points_import", "import_model", path="cloud.ply")

    # -- on objects ----------------------------------------------------------

    def test_points_on_a_part(self):
        part = self.part()
        part.Placement.Base = vector(100, 0, 0)
        made = self.ok("points_from_object", object="Part", distance=2)
        self.assertEqual(made["has"], ["normal"])
        self.assertAlmostEqual(made["spacing"], 2, delta=0.4)
        points = self.points(made["object"])
        normals = self.document.getObject(made["object"]).Normal
        for point, normal in list(zip(points, normals))[::40]:
            place = vector(*point)
            distance = part.Shape.distToShape(Part.Vertex(place))[0]
            self.assertLess(distance, 0.11)
            self.assertFalse(part.Shape.isInside(place + normal, 1e-6, False))
        # No place of the surface is left out.
        corners = numpy.array([tuple(vertex.Point) for vertex in part.Shape.Vertexes])
        gaps = tools_points._tree(points).query(corners)[0]
        self.assertLess(gaps.max(), 5)
        self.refused("TOO_LARGE", "points_from_object", object="Part", distance=0.05)
        self.refused("point cloud", "points_from_object", object=made["object"], distance=1)

    # -- check and clean -----------------------------------------------------

    def test_info_and_clean(self):
        random = numpy.random.default_rng(2)
        field = numpy.stack(numpy.meshgrid(range(60), range(60)), axis=-1).reshape(-1, 2)
        flat = numpy.c_[field, random.normal(0, 0.05, len(field))]
        alone = random.uniform((0, 0, 20), (60, 60, 60), (15, 3))
        clump = random.normal((30, 30, -20), 0.5, (12, 3))
        obj = self.cloud(
            numpy.r_[flat, alone, clump, flat[:3]], Intensity=range(len(flat) + 30)
        )
        info = self.ok("points_get_info", object=obj.Name)
        self.assertEqual(info["point_count"], 3630)
        self.assertEqual(info["duplicate_points"], 3)
        self.assertEqual(info["stray_points"], 27)
        self.assertAlmostEqual(info["spacing"], 1, 1)
        self.assertAlmostEqual(info["noise"], 0.05, delta=0.015)
        made = self.ok("points_edit", object=obj.Name, operation="clean")
        self.assertEqual((made["removed"], made["has"]), (27, ["intensity"]))
        self.assertEqual(obj.Intensity[-4:], [3599, 3627, 3628, 3629])
        self.refused("NOTHING_CHANGED", "points_edit", object=obj.Name, operation="clean")
        self.document.undo()
        self.assertEqual((obj.Points.CountPoints, len(obj.Intensity)), (3630, 3630))

    def test_crop_and_thin_follow_the_placement(self):
        obj = self.cloud([(x, y, 0) for x in range(20) for y in range(10)])
        obj.Placement = FreeCAD.Placement(vector(100, 0, 0), FreeCAD.Rotation(90, 0, 0))
        placement = obj.Placement.copy()
        # x of the cloud is y of the document now.
        made = self.ok("points_edit", object=obj.Name, operation="crop", box_max=[200, 4.5, 9])
        self.assertEqual(made["point_count"], 50)
        self.assertTrue(obj.Placement.isSame(placement, 1e-9))
        numpy.testing.assert_allclose(self.points(obj.Name).max(axis=0), [100, 4, 0], atol=1e-4)
        made = self.ok(
            "points_edit",
            object=obj.Name,
            operation="crop",
            box_min=[95.5, -1, -1],
            keep_outside=True,
            as_copy=True,
        )
        self.assertEqual((made["point_count"], obj.Points.CountPoints), (25, 50))
        self.assertFalse(obj.Visibility)
        made = self.ok("points_edit", object=obj.Name, operation="thin", distance=2.5)
        self.assertLess(made["point_count"], 13)
        self.assertGreaterEqual(made["spacing"], 1.9)
        for code, arguments in (
            ("NOTHING_LEFT", {"operation": "crop", "box_min": [500, 500, 500]}),
            ("not both", {"operation": "crop"}),
            ("needs within", {"operation": "crop", "near_object": "Cloud"}),
            ("takes no", {"operation": "clean", "distance": 1}),
            ("needs distance", {"operation": "thin"}),
        ):
            self.refused(code, "points_edit", object="Cloud", **arguments)

    def test_near_an_object_is_exact(self):
        part = self.part()
        points = numpy.random.default_rng(3).uniform((-8, -8, -8), (68, 48, 48), (400, 3))
        for limit in (1.0, 6.0):
            near = tools_points._is_near(self.document, "Part", points, limit)
            for point, found in zip(points, near):
                distance = part.Shape.distToShape(Part.Vertex(vector(*point)))[0]
                if abs(distance - limit) > 0.1:
                    self.assertEqual(found, distance < limit, distance)
        self.cloud(points)
        made = self.ok(
            "points_edit", object="Cloud", operation="crop", near_object="Part", within=1
        )
        self.assertEqual(made["point_count"], 400 - made["removed"])

    def test_merge_in_containers(self):
        first = self.cloud([(0, 0, 0), (1, 0, 0), (2, 0, 0)], Normal=[(0, 0, 1)] * 3)
        second = self.cloud(
            [(0, 0, 0), (0, 1, 0)], "Second", Normal=[(0, 0, 1)] * 2, Intensity=[1, 2]
        )
        holder = self.document.addObject("App::Part", "Holder")
        holder.addObject(second)
        holder.Placement = FreeCAD.Placement(vector(0, 0, 5), FreeCAD.Rotation(vector(1, 0, 0), 90))
        first.Placement.Base = vector(10, 0, 0)
        self.document.clearUndos()
        made = self.ok("points_merge", objects=["Cloud", "Second"])
        self.assertEqual((made["has"], made["not_kept"]), (["normal"], ["intensity"]))
        numpy.testing.assert_allclose(
            self.points(made["object"]),
            [(10, 0, 0), (11, 0, 0), (12, 0, 0), (0, 0, 5), (0, 0, 6)],
            atol=1e-5,
        )
        normal = self.document.getObject(made["object"]).Normal[-1]
        self.assertTrue(normal.isEqual(vector(0, -1, 0), 1e-6))
        self.assertFalse(first.Visibility or second.Visibility)
        made = self.ok("points_merge", objects=["Cloud", "Second"], distance=2.5)
        self.assertEqual(made["point_count"], 2)

    # -- align ---------------------------------------------------------------

    def scan(self, placement, keep=None, name="Scan"):
        """A noisy scan of the part, moved by ``placement``."""
        corners = tools_points._facets(self.document, self.document.Part, 0.1)
        points = tools_points._surface_points(corners, 0.8, "Part")[0]
        if keep is not None:
            points = points[keep(points)]
        points = points + numpy.random.default_rng(4).normal(0, 0.03, points.shape)
        return self.cloud(tools_points._moved(points, placement), name)

    def assert_back(self, obj, moved, distance=0.02):
        """The placement of ``obj`` undoes ``moved``."""
        rest = obj.getGlobalPlacement() * moved
        for corner in ((0, 0, 0), (60, 40, 0), (60, 0, 40)):
            self.assertLess((rest.multVec(vector(*corner)) - vector(*corner)).Length, distance)

    def test_align_to_a_part(self):
        self.part()
        for number, turn in enumerate(((70, 35, -110), (180, 0, 0), (0, 0, 179), (10, -80, 5))):
            moved = FreeCAD.Placement(vector(300, -120, 55), FreeCAD.Rotation(*turn))
            scan = self.scan(moved, name=f"Scan{number}")
            made = self.ok("points_align", object=scan.Name, to_object="Part")
            self.assert_back(scan, moved)
            self.assertLess(made["mean_distance"], 0.06)
            self.assertGreater(made["share_within_3_times_mean"], 0.98)
            self.assertEqual(made["notes"], [])
            self.assertLessEqual(made["turned_by"], 180)

    def test_align_a_piece_of_a_part(self):
        self.part()
        moved = FreeCAD.Placement(vector(2, -1, 1.5), FreeCAD.Rotation(4, 3, -3))
        scan = self.scan(moved, lambda points: (points[:, 0] < 40) & (points[:, 2] > 5))
        holder = self.document.addObject("App::Part", "Holder")
        holder.Placement = FreeCAD.Placement(vector(3, 0, 0), FreeCAD.Rotation(0, 0, 2))
        scan.Placement = holder.Placement.inverse()
        holder.addObject(scan)
        self.document.clearUndos()
        self.ok("points_align", object=scan.Name, to_object="Part", start="here", overlap=0.8)
        self.assert_back(scan, moved, 0.05)
        there = self.points(scan.Name)
        crop = {"operation": "crop", "box_max": [20, 100, 100], "as_copy": True}
        made = self.ok("points_edit", object=scan.Name, **crop)
        self.assertEqual(self.document.getObject(made["object"]).getParent(), holder)
        expected = there[there[:, 0] <= 20]
        numpy.testing.assert_allclose(self.points(made["object"]), expected, atol=1e-3)

    def test_align_two_scans_and_say_when_it_is_ambiguous(self):
        self.part()
        first = self.scan(FreeCAD.Placement())
        moved = FreeCAD.Placement(vector(5, 90, 1), FreeCAD.Rotation(50, 0, 0))
        second = self.scan(moved, name="Second")
        self.ok("points_align", object="Second", to_object=first.Name)
        self.assert_back(second, moved, 0.05)
        box = self.document.addObject("Part::Feature", "Box")
        box.Shape = Part.makeBox(30, 20, 10)
        self.document.clearUndos()
        cloud = self.ok("points_from_object", object="Box", distance=1)["object"]
        made = self.ok("points_align", object=cloud, to_object="Box")
        self.assertIn("turned by 180 deg", made["notes"][0])

    def test_no_fit(self):
        self.part()
        ball = self.document.addObject("Part::Feature", "Ball")
        ball.Shape = Part.makeSphere(300)
        self.document.clearUndos()
        cloud = self.ok("points_from_object", object="Ball", distance=20)["object"]
        self.refused("NO_FIT", "points_align", object=cloud, to_object="Part")
        self.refused("itself", "points_align", object=cloud, to_object=cloud)
        self.refused("pass one of", "points_align", object=cloud)
        self.refused(
            "belong to to_object", "points_align", object=cloud, to_ground=True, start="here"
        )

    def test_align_by_pairs(self):
        moved = FreeCAD.Placement(vector(3, 4, 5), FreeCAD.Rotation(20, 30, 40))
        random = numpy.random.default_rng(5).uniform(0, 50, (50, 3))
        cloud = self.cloud(tools_points._moved(random, moved))
        other = self.cloud(random, "Other")
        other.Placement = moved
        places = [vector(0, 0, 0), vector(50, 0, 0), vector(0, 40, 0)]
        pairs = [{"from": list(moved.multVec(place)), "to": list(place)} for place in places]
        made = self.ok("points_align", object="Cloud", pairs=pairs, move_along=["Other"])
        self.assertLess(max(made["gaps_of_pairs"]), 1e-3)
        numpy.testing.assert_allclose(self.points("Cloud"), random, atol=1e-3)
        numpy.testing.assert_allclose(self.points("Other"), random, atol=1e-3)
        self.document.undo()
        self.assertTrue(cloud.Placement.isIdentity())
        line = [{"from": [n, 0, 0], "to": [0, n, 0]} for n in range(3)]
        self.refused("one line", "points_align", object="Cloud", pairs=line)

    def test_align_to_the_ground(self):
        random = numpy.random.default_rng(6)
        table = numpy.c_[random.uniform(-50, 50, (4000, 2)), random.normal(0, 0.05, 4000)]
        thing = random.uniform((-10, -10, 0), (10, 10, 30), (1500, 3))
        moved = FreeCAD.Placement(vector(5, 6, 700), FreeCAD.Rotation(10, 150, 20))
        self.cloud(tools_points._moved(numpy.r_[table, thing], moved))
        made = self.ok("points_align", object="Cloud", to_ground=True)
        points = self.points("Cloud")
        self.assertLess(abs(points[:4000, 2]).max(), 0.4)
        self.assertAlmostEqual(points[4000:, 2].max(), 30, delta=0.3)
        self.assertAlmostEqual(made["flatness"], 0.05, delta=0.02)
        self.cloud(random.normal(0, 10, (3000, 3)), "Fog")
        self.refused("NO_FLAT_AREA", "points_align", object="Fog", to_ground=True)

    def test_other_objects_are_refused(self):
        self.part()
        self.refused("NOT_A_CLOUD", "points_get_info", object="Part")
        self.document.addObject("Points::Feature", "Empty")
        self.document.clearUndos()
        self.refused("EMPTY_CLOUD", "points_edit", object="Empty", operation="clean")


if __name__ == "__main__":
    unittest.main()
