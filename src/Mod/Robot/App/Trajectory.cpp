// SPDX-License-Identifier: LGPL-2.1-or-later

/***************************************************************************
 *   Copyright (c) 2002 Jürgen Riegel <juergen.riegel@web.de>              *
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


#include <memory>

#include <algorithm>
#include <cmath>
#include <memory>

#include "kdl_cp/path_line.hpp"
#include "kdl_cp/path_roundedcomposite.hpp"
#include "kdl_cp/rotational_interpolation_sa.hpp"
#include "kdl_cp/trajectory_composite.hpp"
#include "kdl_cp/trajectory_segment.hpp"
#include "kdl_cp/trajectory_stationary.hpp"
#include "kdl_cp/utilities/error.h"
#include "kdl_cp/velocityprofile_trap.hpp"

#include <Base/Exception.h>
#include <Base/Reader.h>
#include <Base/Writer.h>

#include "RobotAlgos.h"
#include "Trajectory.h"


using namespace Robot;
using namespace Base;


TYPESYSTEM_SOURCE(Robot::Trajectory, Base::Persistence)

Trajectory::Trajectory() = default;

Trajectory::Trajectory(const Trajectory& Trac)
    : vpcWaypoints(Trac.vpcWaypoints.size())
    , pcTrajectory(nullptr)
{
    operator=(Trac);
}

Trajectory::~Trajectory()
{
    for (auto it : vpcWaypoints) {
        delete it;
    }
    delete pcTrajectory;
}

Trajectory& Trajectory::operator=(const Trajectory& Trac)
{
    if (this == &Trac) {
        return *this;
    }

    for (auto it : vpcWaypoints) {
        delete it;
    }
    vpcWaypoints.clear();
    vpcWaypoints.resize(Trac.vpcWaypoints.size());

    int i = 0;
    for (std::vector<Waypoint*>::const_iterator it = Trac.vpcWaypoints.begin();
         it != Trac.vpcWaypoints.end();
         ++it, i++) {
        vpcWaypoints[i] = new Waypoint(**it);
    }

    generateTrajectory();
    return *this;
}

double Trajectory::getLength(int n) const
{
    if (pcTrajectory) {
        if (n < 0) {
            return pcTrajectory->GetPath()->PathLength();
        }
        else {
            KDL::Path* path = pcTrajectory->Get(n)->GetPath();
            return path ? path->PathLength() : 0;
        }
    }
    else {
        return 0;
    }
}

double Trajectory::getDuration(int n) const
{
    if (pcTrajectory) {
        if (n < 0) {
            return pcTrajectory->Duration();
        }
        else {
            return pcTrajectory->Get(n)->Duration();
        }
    }
    else {
        return 0;
    }
}

Placement Trajectory::getPosition(double time) const
{
    if (pcTrajectory) {
        return Placement(toPlacement(pcTrajectory->Pos(time)));
    }
    if (!vpcWaypoints.empty()) {
        return vpcWaypoints.front()->EndPos;
    }
    return {};
}

double Trajectory::getVelocity(double time) const
{
    if (pcTrajectory) {
        KDL::Vector vec = pcTrajectory->Vel(time).vel;
        Base::Vector3d vec2(vec[0], vec[1], vec[2]);
        return vec2.Length();
    }
    else {
        return 0;
    }
}

void Trajectory::deleteLast(unsigned int n)
{
    for (; n > 0 && !vpcWaypoints.empty(); --n) {
        delete vpcWaypoints.back();
        vpcWaypoints.pop_back();
    }
    generateTrajectory();
}

void Trajectory::setWaypoints(const std::vector<Waypoint>& waypoints)
{
    for (auto it : vpcWaypoints) {
        delete it;
    }
    vpcWaypoints.clear();
    for (const auto& it : waypoints) {
        addWaypoint(it);
    }
    generateTrajectory();
}

namespace
{

/// Makes the path through frames that is done in one go, with rounded corners
KDL::Path* makePath(const std::vector<KDL::Frame>& frames)
{
    if (frames.size() == 2) {
        return new KDL::Path_Line(
            frames[0],
            frames[1],
            new KDL::RotationalInterpolation_SingleAxis(),
            1.0,
            true
        );
    }

    // The roundings at both ends of a line must fit on it.
    double radius = 3.0;
    for (std::size_t i = 1; i + 1 < frames.size(); ++i) {
        KDL::Vector in = frames[i].p - frames[i - 1].p;
        KDL::Vector out = frames[i + 1].p - frames[i].p;
        const double shorter = std::min(in.Norm(), out.Norm());
        const double cosine = KDL::dot(in, out) / in.Norm() / out.Norm();
        const double angle = std::acos(std::clamp(cosine, -1.0, 1.0));
        radius = std::min(radius, 0.45 * shorter / std::max(std::tan(angle / 2), 1e-9));
    }
    auto path = std::make_unique<KDL::Path_RoundedComposite>(
        radius,
        3,
        new KDL::RotationalInterpolation_SingleAxis()
    );
    for (const auto& frame : frames) {
        path->Add(frame);
    }
    path->Finish();
    return path.release();
}

/// Whether the robot can go through \a frames.back() to \a next without a stop
bool canGoOn(const std::vector<KDL::Frame>& frames, const KDL::Frame& next)
{
    if (frames.size() < 2) {
        return true;
    }
    constexpr double shortest = 1e-6;
    KDL::Vector in = frames.back().p - frames[frames.size() - 2].p;
    KDL::Vector out = next.p - frames.back().p;
    if (in.Norm() < shortest || out.Norm() < shortest) {
        return false;  // it only turns
    }
    return KDL::dot(in, out) / in.Norm() / out.Norm() > -0.999;  // not straight back
}

}  // namespace

void Trajectory::generateTrajectory()
{
    delete pcTrajectory;
    pcTrajectory = nullptr;
    if (vpcWaypoints.empty()) {
        return;
    }

    auto trajectory = std::make_unique<KDL::Trajectory_Composite>();
    bool empty = true;
    std::vector<KDL::Frame> frames {toFrame(vpcWaypoints.front()->EndPos)};
    const Waypoint* leading = nullptr;  // its velocity is used until the next stop

    auto finish = [&]() {
        if (frames.size() < 2) {
            return;
        }
        std::unique_ptr<KDL::Path> path(makePath(frames));
        if (path->PathLength() > 0) {
            auto profile = std::make_unique<KDL::VelocityProfile_Trap>(
                leading->Velocity,
                leading->Acceleration
            );
            profile->SetProfile(0, path->PathLength());
            trajectory->Add(new KDL::Trajectory_Segment(path.release(), profile.release()));
            empty = false;
        }
        frames = {frames.back()};
    };

    try {
        for (std::size_t i = 1; i < vpcWaypoints.size(); ++i) {
            const Waypoint* waypoint = vpcWaypoints[i];
            if (waypoint->Type == Waypoint::WAIT) {
                finish();
                if (waypoint->Velocity > 0) {
                    trajectory->Add(new KDL::Trajectory_Stationary(waypoint->Velocity, frames.back()));
                    empty = false;
                }
                continue;
            }
            if (waypoint->Type != Waypoint::LINE && waypoint->Type != Waypoint::PTP) {
                continue;
            }
            const KDL::Frame next = toFrame(waypoint->EndPos);
            if (!canGoOn(frames, next)) {
                finish();
            }
            if (frames.size() == 1) {
                leading = waypoint;
            }
            frames.push_back(next);
            if (!waypoint->Cont) {
                finish();
            }
        }
        finish();
    }
    catch (KDL::Error& e) {
        throw Base::RuntimeError(e.Description());
    }

    if (!empty) {
        pcTrajectory = trajectory.release();
    }
}

std::string Trajectory::getUniqueWaypointName(const char* Name) const
{
    if (!Name || *Name == '\0') {
        return {};
    }

    // check for first character whether it's a digit
    std::string CleanName = Name;
    if (!CleanName.empty() && CleanName[0] >= 48 && CleanName[0] <= 57) {
        CleanName[0] = '_';
    }
    // strip illegal chars
    for (char& it : CleanName) {
        if (!((it >= 48 && it <= 57) ||    // number
              (it >= 65 && it <= 90) ||    // uppercase letter
              (it >= 97 && it <= 122))) {  // lowercase letter
            it = '_';                      // it's neither number nor letter
        }
    }

    // name in use?
    std::vector<Robot::Waypoint*>::const_iterator it;
    for (it = vpcWaypoints.begin(); it != vpcWaypoints.end(); ++it) {
        if ((*it)->Name == CleanName) {
            break;
        }
    }

    if (it == vpcWaypoints.end()) {
        // if not, name is OK
        return CleanName;
    }
    else {
        // find highest suffix
        int nSuff = 0;
        for (it = vpcWaypoints.begin(); it != vpcWaypoints.end(); ++it) {
            const std::string& ObjName = (*it)->Name;
            if (ObjName.substr(0, CleanName.length()) == CleanName) {  // same prefix
                std::string clSuffix(ObjName.substr(CleanName.length()));
                if (!clSuffix.empty()) {
                    std::string::size_type nPos = clSuffix.find_first_not_of("0123456789");
                    if (nPos == std::string::npos) {
                        nSuff = std::max<int>(nSuff, std::atol(clSuffix.c_str()));
                    }
                }
            }
        }

        std::stringstream str;
        str << CleanName << (nSuff + 1);
        return str.str();
    }
}

void Trajectory::addWaypoint(const Waypoint& WPnt)
{
    std::string UniqueName = getUniqueWaypointName(WPnt.Name.c_str());
    Waypoint* tmp = new Waypoint(WPnt);
    tmp->Name = UniqueName;
    vpcWaypoints.push_back(tmp);
}


unsigned int Trajectory::getMemSize() const
{
    return 0;
}

void Trajectory::Save(Writer& writer) const
{
    writer.Stream() << writer.ind() << "<Trajectory count=\"" << getSize() << "\">" << std::endl;
    writer.incInd();
    for (unsigned int i = 0; i < getSize(); i++) {
        vpcWaypoints[i]->Save(writer);
    }
    writer.decInd();
    writer.Stream() << writer.ind() << "</Trajectory>" << std::endl;
}

void Trajectory::Restore(XMLReader& reader)
{
    for (auto it : vpcWaypoints) {
        delete it;
    }
    vpcWaypoints.clear();
    // read my element
    reader.readElement("Trajectory");
    // get the value of my Attribute
    int count = reader.getAttribute<long>("count");
    vpcWaypoints.resize(count);

    for (int i = 0; i < count; i++) {
        Waypoint* tmp = new Waypoint();
        tmp->Restore(reader);
        vpcWaypoints[i] = tmp;
    }
    generateTrajectory();
}
