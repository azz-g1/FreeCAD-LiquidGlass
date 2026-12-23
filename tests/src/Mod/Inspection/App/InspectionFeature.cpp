// SPDX-License-Identifier: LGPL-2.1-or-later

#include <gtest/gtest.h>

#include <cmath>
#include <limits>
#include <random>
#include <sstream>
#include <vector>

#include <BRep_Builder.hxx>
#include <BRepAlgoAPI_Cut.hxx>
#include <BRepPrimAPI_MakeBox.hxx>
#include <TopExp_Explorer.hxx>
#include <TopoDS_Compound.hxx>
#include <gp_Pnt.hxx>

#include <App/Application.h>
#include <App/Document.h>
#include <App/Part.h>
#include <Base/Reader.h>
#include <Base/Writer.h>
#include <Mod/Inspection/App/InspectionFeature.h>
#include <Mod/Mesh/App/Core/Elements.h>
#include <Mod/Mesh/App/Mesh.h>
#include <Mod/Mesh/App/MeshFeature.h>
#include <Mod/Part/App/PartFeature.h>
#include <Mod/Points/App/PointsFeature.h>

#include <src/App/InitApplication.h>

// NOLINTBEGIN(cppcoreguidelines-*,readability-*)
class InspectionFeatureTest: public ::testing::Test
{
protected:
    static void SetUpTestSuite()
    {
        tests::initApplication();
    }

    void SetUp() override
    {
        name = App::GetApplication().getUniqueDocumentName("inspection");
        document = App::GetApplication().newDocument(name.c_str(), "test");
    }

    void TearDown() override
    {
        App::GetApplication().closeDocument(name.c_str());
    }

    Points::Feature* cloud(const std::vector<Base::Vector3d>& points)
    {
        Points::PointKernel kernel;
        for (const auto& point : points) {
            kernel.push_back(point);
        }
        auto* feature = document->addObject<Points::Feature>();
        feature->Points.setValue(kernel);
        return feature;
    }

    Part::Feature* part(const TopoDS_Shape& shape)
    {
        auto* feature = document->addObject<Part::Feature>();
        feature->Shape.setValue(shape);
        return feature;
    }

    std::vector<float> distances(App::DocumentObject* actual, App::DocumentObject* nominal, float radius)
    {
        auto* feature = document->addObject<Inspection::Feature>();
        feature->Actual.setValue(actual);
        feature->Nominals.setValues({nominal});
        feature->SearchRadius.setValue(radius);
        feature->recomputeFeature();
        return feature->Distances.getValues();
    }

    static TopoDS_Shape box(double x, double y, double z, double dx, double dy, double dz)
    {
        return BRepPrimAPI_MakeBox(gp_Pnt(x, y, z), dx, dy, dz).Solid();
    }

    static TopoDS_Shape solidOf(const TopoDS_Shape& shape)
    {
        return TopExp_Explorer(shape, TopAbs_SOLID).Current();
    }

    static TopoDS_Shape compoundOf(const TopoDS_Shape& shape)
    {
        TopoDS_Compound compound;
        BRep_Builder builder;
        builder.MakeCompound(compound);
        builder.Add(compound, shape);
        return compound;
    }

    std::string name;
    App::Document* document {};
};

TEST_F(InspectionFeatureTest, wallsOfHollow)
{
    auto hollow = solidOf(
        BRepAlgoAPI_Cut(box(0, 0, 0, 40, 40, 40), box(10, 10, 10, 20, 20, 20)).Shape()
    );
    auto* points = cloud(
        {Base::Vector3d(20, 20, 9),
         Base::Vector3d(20, 20, 11),
         Base::Vector3d(20, 20, -1),
         Base::Vector3d(20, 20, 1)}
    );
    auto found = distances(points, part(hollow), 3);
    ASSERT_EQ(found.size(), 4);
    EXPECT_NEAR(found[0], -1, 1e-5);
    EXPECT_NEAR(found[1], 1, 1e-5);
    EXPECT_NEAR(found[2], 1, 1e-5);
    EXPECT_NEAR(found[3], -1, 1e-5);
}

TEST_F(InspectionFeatureTest, sideAtInnerEdge)
{
    // From the point inside, the nearest place of the L is its inner edge
    auto shape = BRepAlgoAPI_Cut(box(0, 0, 0, 40, 40, 20), box(20, 20, -1, 40, 40, 40)).Shape();
    auto* points = cloud({Base::Vector3d(19, 19, 10), Base::Vector3d(21, 22, 10)});
    for (const auto& nominal : {solidOf(shape), compoundOf(solidOf(shape))}) {
        auto found = distances(points, part(nominal), 5);
        EXPECT_NEAR(found[0], -std::sqrt(2.0), 1e-5);
        EXPECT_NEAR(found[1], 1, 1e-5);
    }
}

TEST_F(InspectionFeatureTest, sideAtSharpEdgeOfMesh)
{
    // A wedge: seen from the point, both of its faces end at the edge x = 40
    auto corner = [](float x, float y, float z) { return Base::Vector3f(x, y, z); };
    std::vector<MeshCore::MeshGeomFacet> facets;
    auto add = [&](Base::Vector3f a, Base::Vector3f b, Base::Vector3f c) {
        facets.emplace_back(a, b, c);
        facets.back().CalcNormal();
    };
    for (float z : {0.0F, 20.0F}) {
        if (z == 0) {
            add(corner(0, 0, z), corner(0, 10, z), corner(40, 0, z));
        }
        else {
            add(corner(0, 0, z), corner(40, 0, z), corner(0, 10, z));
        }
    }
    auto side = [&](Base::Vector3f a, Base::Vector3f b) {
        const Base::Vector3f up(0, 0, 20);
        add(a, b, b + up);
        add(a, b + up, a + up);
    };
    side(corner(0, 0, 0), corner(40, 0, 0));
    side(corner(40, 0, 0), corner(0, 10, 0));
    side(corner(0, 10, 0), corner(0, 0, 0));
    Mesh::MeshObject mesh;
    mesh.setFacets(facets);
    ASSERT_GT(mesh.getVolume(), 0);
    auto* nominal = document->addObject<Mesh::Feature>();
    nominal->Mesh.setValue(mesh);

    std::vector<Base::Vector3d> points;
    for (int i = 1; i < 20; i++) {
        points.emplace_back(41, -0.1, i);
        points.emplace_back(41, 0.5, i);
    }
    for (float distance : distances(cloud(points), nominal, 5)) {
        EXPECT_GT(distance, 0.9);
        EXPECT_LT(distance, 1.2);
    }
}

TEST_F(InspectionFeatureTest, nearestPointOfCloud)
{
    std::mt19937 random(1);  // NOLINT
    std::uniform_real_distribution<double> place(0, 50);
    std::vector<Base::Vector3d> first;
    std::vector<Base::Vector3d> second;
    for (int i = 0; i < 500; i++) {
        first.emplace_back(place(random), place(random), place(random));
        second.emplace_back(place(random), place(random), place(random) / 5);
    }
    auto found = distances(cloud(first), cloud(second), 100);
    ASSERT_EQ(found.size(), first.size());
    for (std::size_t i = 0; i < first.size(); i++) {
        double nearest = std::numeric_limits<double>::max();
        for (const auto& point : second) {
            nearest = std::min(nearest, Base::Distance(first[i], point));
        }
        EXPECT_NEAR(found[i], nearest, 1e-4);
    }
}

TEST_F(InspectionFeatureTest, nominalInMovedContainer)
{
    auto* container = document->addObject<App::Part>();
    container->Placement.setValue(Base::Placement(Base::Vector3d(3.0e5, 0, 0), Base::Rotation()));
    auto* nominal = part(box(0, 0, 0, 10, 10, 10));
    container->addObject(nominal);

    auto* points = cloud({Base::Vector3d(5, 5, 10.25)});
    points->Placement.setValue(Base::Placement(Base::Vector3d(3.0e5, 0, 0), Base::Rotation()));
    auto found = distances(points, nominal, 1);
    EXPECT_NEAR(found[0], 0.25, 1e-5);

    auto* away = cloud({Base::Vector3d(5, 5, 10.25)});
    found = distances(away, nominal, 1);
    EXPECT_EQ(found[0], std::numeric_limits<float>::max());
}

TEST_F(InspectionFeatureTest, distancesInGlobalCoordinates)
{
    auto* container = document->addObject<App::Part>();
    container->Placement.setValue(Base::Placement(Base::Vector3d(100, 0, 0), Base::Rotation()));
    auto* nominal = part(box(0, 0, 0, 10, 10, 10));
    container->addObject(nominal);

    auto found = Inspection::distances(
        {Base::Vector3d(105, 5, 12),
         Base::Vector3d(105, 5, 9),
         Base::Vector3d(5, 5, 12),
         Base::Vector3d(std::nan(""), 0, 0)},
        {nominal}
    );
    ASSERT_EQ(found.size(), 4);
    EXPECT_NEAR(found[0], 2, 1e-5);
    EXPECT_NEAR(found[1], -1, 1e-5);
    EXPECT_NEAR(found[2], std::hypot(95, 2), 1e-4);
    EXPECT_EQ(found[3], std::numeric_limits<float>::max());
}

TEST_F(InspectionFeatureTest, distancesInXml)
{
    const std::vector<float> values {0.5F, -0.25F, std::numeric_limits<float>::max()};
    Inspection::PropertyDistanceList list;
    list.setValues(values);
    Base::StringWriter writer;
    writer.setForceXML(true);
    writer.Stream() << "<Document>\n";
    list.Save(writer);
    writer.Stream() << "</Document>\n";
    std::istringstream stream(writer.getString());
    Base::XMLReader reader("test.xml", stream);
    Inspection::PropertyDistanceList restored;
    restored.Restore(reader);
    ASSERT_EQ(restored.getSize(), 3);
    EXPECT_FLOAT_EQ(restored[0], values[0]);
    EXPECT_FLOAT_EQ(restored[1], values[1]);
    EXPECT_GT(restored[2], 1e38F);
}

TEST_F(InspectionFeatureTest, emptyNominal)
{
    auto* feature = document->addObject<Inspection::Feature>();
    feature->Actual.setValue(cloud({Base::Vector3d(0, 0, 0)}));
    feature->Nominals.setValues({document->addObject<Part::Feature>()});
    feature->recomputeFeature();
    EXPECT_TRUE(feature->isError());
}
// NOLINTEND(cppcoreguidelines-*,readability-*)
