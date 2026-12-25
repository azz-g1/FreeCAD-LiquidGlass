# SPDX-License-Identifier: LGPL-2.1-or-later

# tests that missing objects and arguments are reported instead of being used


import FreeCAD
import Part
import TechDraw
import unittest

from .TechDrawTestUtilities import createPageWithSVGTemplate


class InvalidInputTest(unittest.TestCase):
    def setUp(self):
        self.doc = FreeCAD.newDocument("TDInvalid")
        self.box = self.doc.addObject("Part::Box", "Box")
        self.page = createPageWithSVGTemplate(self.doc)
        self.view = self.doc.addObject("TechDraw::DrawViewPart", "View")
        self.page.addView(self.view)
        self.view.Source = [self.box]
        self.doc.recompute()

    def tearDown(self):
        FreeCAD.closeDocument(self.doc.Name)

    def testGeomHatchWithDefaults(self):
        face = Part.makePlane(10, 10)
        self.assertGreater(len(TechDraw.makeGeomHatch(face).Edges), 0)
        with self.assertRaises(ValueError):
            TechDraw.makeGeomHatch(Part.Face())

    def testNullEdges(self):
        for function in (TechDraw.edgeWalker, TechDraw.scrubEdges, TechDraw.findOuterWire):
            with self.subTest(function.__name__), self.assertRaises(Part.OCCError):
                function([Part.Edge()])

    def testNearestFraction(self):
        self.assertEqual(TechDraw.nearestFraction(0.5), (1, 2))
        # this did not end
        self.assertEqual(TechDraw.nearestFraction(1e30), (2**31 - 1, 1))
        for value in (float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                TechDraw.nearestFraction(value)

    def testLeader(self):
        points = [FreeCAD.Vector(0, 0, 0), FreeCAD.Vector(10, 10, 0)]
        with self.assertRaises(TypeError):
            TechDraw.makeLeader(None, points)
        with self.assertRaises(ValueError):
            TechDraw.makeLeader(self.view, points[:1])
        lonely = self.doc.addObject("TechDraw::DrawViewPart", "Lonely")
        with self.assertRaises(RuntimeError):
            TechDraw.makeLeader(lonely, points)

    def testLandmarkDimensionWithoutView(self):
        dimension = self.doc.addObject("TechDraw::LandmarkDimension", "Landmark")
        self.doc.recompute()
        self.doc.removeObject(dimension.Name)
        self.assertIsNone(self.doc.getObject("Landmark"))

    def testSectionWithoutBaseView(self):
        section = self.doc.addObject("TechDraw::DrawViewSection", "Section")
        section.SectionLineStretch = 1.1
        self.assertAlmostEqual(section.SectionLineStretch, 1.1)

    def testDetail(self):
        detail = self.doc.addObject("TechDraw::DrawViewDetail", "Detail")
        self.page.addView(detail)
        detail.BaseView = self.view
        detail.Radius = 100
        self.doc.recompute()
        self.assertEqual(len(detail.getVisibleEdges()), 4)
        # a second recompute works only if the first one does not wait for a thread
        self.box.Length = 20
        detail.touch()
        self.doc.recompute()
        self.assertAlmostEqual(max(edge.Length for edge in detail.getVisibleEdges()), 20, places=4)


if __name__ == "__main__":
    unittest.main()
