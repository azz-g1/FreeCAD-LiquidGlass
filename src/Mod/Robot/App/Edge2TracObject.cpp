// SPDX-License-Identifier: LGPL-2.1-or-later

/***************************************************************************
 *   Copyright (c) 2010 Jürgen Riegel <juergen.riegel@web.de>              *
 *                                                                         *
 *   This file is part of the FreeCAD CAx development system.              *
 *                                                                         *
 *   This library is free software; you can redistribute it and/or         *
 *   modify it under the terms of the GNU Library General Public           *
 *   License as published by the Free Software Foundation; either          *
 *   version 2 of the License, or (at your option) any later version.      *
 *                                                                         *
 *   This library  is distributed in the hope that it will be useful,      *
 *   but WITHOUT ANY WARRANTY; without even the implied warranty of        *
 *   MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the         *
 *   GNU Library General Public License for more details.                  *
 *                                                                         *
 *   You should have received a copy of the GNU Library General Public     *
 *   License along with this library; see the file COPYING.LIB. If not,    *
 *   write to the Free Software Foundation, Inc., 59 Temple Place,         *
 *   Suite 330, Boston, MA  02111-1307, USA                                *
 *                                                                         *
 ***************************************************************************/

#include <algorithm>
#include <cmath>
#include <vector>

#include <BRepAdaptor_Curve.hxx>
#include <CPnts_AbscissaPoint.hxx>
#include <GCPnts_UniformAbscissa.hxx>
#include <TopoDS.hxx>
#include <TopoDS_Edge.hxx>


#include <Mod/Part/App/PartFeature.h>
#include <Mod/Part/App/edgecluster.h>

#include "Edge2TracObject.h"
#include "Trajectory.h"
#include "Waypoint.h"


using namespace Robot;
using namespace App;

PROPERTY_SOURCE(Robot::Edge2TracObject, Robot::TrajectoryObject)

namespace
{
constexpr double maxSegments = 100000;
}


Edge2TracObject::Edge2TracObject()
{

    ADD_PROPERTY_TYPE(Source, (nullptr), "Edge2Trac", Prop_None, "Edges to generate the Trajectory");
    ADD_PROPERTY_TYPE(SegValue, (0.5), "Edge2Trac", Prop_None, "Distance of the waypoints on curved edges");
    ADD_PROPERTY_TYPE(UseRotation, (0), "Edge2Trac", Prop_None, "use orientation of the edge");
    NbrOfEdges = 0;
    NbrOfCluster = 0;
}

App::DocumentObjectExecReturn* Edge2TracObject::execute()
{
    App::DocumentObject* link = Source.getValue();
    if (!link) {
        return new App::DocumentObjectExecReturn("No object linked");
    }
    if (!link->isDerivedFrom<Part::Feature>()) {
        return new App::DocumentObjectExecReturn("Linked object is not a Part object");
    }
    Part::Feature* base = static_cast<Part::Feature*>(Source.getValue());
    const Part::TopoShape& TopShape = base->Shape.getShape();

    const std::vector<std::string>& SubVals = Source.getSubValuesStartsWith("Edge");
    if (SubVals.empty()) {
        return new App::DocumentObjectExecReturn("No Edges specified");
    }

    // container for all the edges
    std::vector<TopoDS_Edge> edges;

    // run through the edge name and get the real objects from the TopoShape
    for (const auto& SubVal : SubVals) {
        TopoDS_Edge edge = TopoDS::Edge(TopShape.getSubShape(SubVal.c_str()));
        edges.push_back(edge);
    }

    // instantiate an edge cluster sorter and get the result
    Part::Edgecluster acluster(edges);
    Part::tEdgeClusterVector aclusteroutput = acluster.GetClusters();

    if (aclusteroutput.empty()) {
        return new App::DocumentObjectExecReturn("No Edges specified");
    }

    // set the number of cluster and edges
    NbrOfCluster = aclusteroutput.size();
    NbrOfEdges = 0;
    for (const auto& it : aclusteroutput) {
        NbrOfEdges += it.size();
    }

    // trajectory to fill
    Robot::Trajectory trac;
    auto addPoint = [&trac](const gp_Pnt& point) {
        // the orientation of the edges (UseRotation) is not supported yet
        trac.addWaypoint(
            Waypoint("Pt", Base::Placement(Base::Vector3d(point.X(), point.Y(), point.Z()), {}))
        );
    };

    // cycle through the cluster
    for (const auto& cluster : aclusteroutput) {
        // Every cluster begins at its own start point, the robot moves there in a line
        bool first = true;
        for (const auto& edge : cluster) {
            BRepAdaptor_Curve adapt(edge);
            const double begin = adapt.FirstParameter();
            const double end = adapt.LastParameter();

            std::vector<double> parameters {begin, end};
            if (adapt.GetType() != GeomAbs_Line) {
                const double length = CPnts_AbscissaPoint::Length(adapt);
                const double segments = std::ceil(length / std::max(SegValue.getValue(), 1e-3));
                if (segments > maxSegments) {
                    return new App::DocumentObjectExecReturn("The segments are too short");
                }
                // A closed edge needs three points to be more than a line
                const int number = std::max(int(segments), adapt.IsClosed() ? 3 : 1);
                GCPnts_UniformAbscissa division(adapt, number + 1, begin, end);
                if (!division.IsDone()) {
                    return new App::DocumentObjectExecReturn("An edge cannot be divided");
                }
                parameters.clear();
                for (int i = 1; i <= division.NbPoints(); ++i) {
                    parameters.push_back(division.Parameter(i));
                }
            }
            if (edge.Orientation() == TopAbs_REVERSED) {
                std::reverse(parameters.begin(), parameters.end());
            }
            // The start is the end of the edge before
            for (std::size_t i = first ? 0 : 1; i < parameters.size(); ++i) {
                addPoint(adapt.Value(parameters[i]));
            }
            first = false;
        }
    }

    Trajectory.setValue(trac);

    return App::DocumentObject::StdReturn;
}


// short Edge2TracObject::mustExecute(void) const
//{
//     return 0;
// }

void Edge2TracObject::onChanged(const Property* prop)
{
    App::GeoFeature::onChanged(prop);
}
