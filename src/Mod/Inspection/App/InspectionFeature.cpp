// SPDX-License-Identifier: LGPL-2.1-or-later
// SPDX-FileCopyrightText: 2011 Werner Mayer
// SPDX-FileNotice: Part of the FreeCAD project.

/******************************************************************************
 *                                                                            *
 *   FreeCAD is free software: you can redistribute it and/or modify          *
 *   it under the terms of the GNU Lesser General Public License as           *
 *   published by the Free Software Foundation, either version 2.1            *
 *   of the License, or (at your option) any later version.                   *
 *                                                                            *
 *   FreeCAD is distributed in the hope that it will be useful,               *
 *   but WITHOUT ANY WARRANTY; without even the implied warranty              *
 *   of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.                  *
 *   See the GNU Lesser General Public License for more details.              *
 *                                                                            *
 *   You should have received a copy of the GNU Lesser General Public         *
 *   License along with FreeCAD. If not, see https://www.gnu.org/licenses     *
 *                                                                            *
 ******************************************************************************/

#include <boost/core/ignore_unused.hpp>
#include <numeric>
#include <algorithm>
#include <array>
#include <cmath>
#include <limits>
#include <memory>
#include <mutex>

#include <BRep_Builder.hxx>
#include <BRepBuilderAPI_MakeVertex.hxx>
#include <BRepClass3d_SolidClassifier.hxx>
#include <BRepExtrema_DistShapeShape.hxx>
#include <BRepGProp_Face.hxx>
#include <Precision.hxx>
#include <TopExp.hxx>
#include <TopExp_Explorer.hxx>
#include <TopoDS.hxx>
#include <TopoDS_Compound.hxx>
#include <TopTools_IndexedMapOfShape.hxx>
#include <gp_Pnt.hxx>

#include <QCoreApplication>
#include <QEventLoop>
#include <QFuture>
#include <QFutureWatcher>
#include <QThread>
#include <QThreadPool>
#include <QtConcurrentMap>

#include <App/GeoFeature.h>
#include <Base/CountedRead.h>
#include <Base/Console.h>
#include <Base/Exception.h>
#include <Base/Placement.h>
#include <Base/Sequencer.h>
#include <Base/Stream.h>

#include <Mod/Mesh/App/Core/MeshKernel.h>
#include <Mod/Mesh/App/MeshFeature.h>
#include <Mod/Part/App/PartFeature.h>
#include <Mod/Points/App/PointsFeature.h>

#include "InspectionFeature.h"


using namespace Inspection;

InspectActualMesh::InspectActualMesh(const Mesh::MeshObject& rMesh)
    : _mesh(rMesh.getKernel())
{
    Base::Matrix4D tmp;
    _clTrf = rMesh.getTransform();
    _bApply = _clTrf != tmp;
}

InspectActualMesh::~InspectActualMesh() = default;

unsigned long InspectActualMesh::countPoints() const
{
    return _mesh.CountPoints();
}

Base::Vector3d InspectActualMesh::getPoint(unsigned long index) const
{
    auto point = Base::toVector<double>(Base::Vector3f(_mesh.GetPoint(index)));
    if (_bApply) {
        _clTrf.multVec(point, point);
    }
    return point;
}

// ----------------------------------------------------------------

InspectActualPoints::InspectActualPoints(const Points::PointKernel& rPoints)
    : _rKernel(rPoints)
{}

unsigned long InspectActualPoints::countPoints() const
{
    return _rKernel.size();
}

Base::Vector3d InspectActualPoints::getPoint(unsigned long index) const
{
    return _rKernel.getPoint(index);
}

// ----------------------------------------------------------------

InspectActualShape::InspectActualShape(const Part::TopoShape& shape)
    : _rShape(shape)
{
    Standard_Real deflection = _rShape.getAccuracy();
    fetchPoints(deflection);
}

void InspectActualShape::fetchPoints(double deflection)
{
    // get points from faces or sub-sampled edges
    TopTools_IndexedMapOfShape mapOfShapes;
    TopExp::MapShapes(_rShape.getShape(), TopAbs_FACE, mapOfShapes);
    if (!mapOfShapes.IsEmpty()) {
        std::vector<Data::ComplexGeoData::Facet> faces;
        _rShape.getFaces(points, faces, deflection);
    }
    else {
        TopExp::MapShapes(_rShape.getShape(), TopAbs_EDGE, mapOfShapes);
        if (!mapOfShapes.IsEmpty()) {
            std::vector<Data::ComplexGeoData::Line> lines;
            _rShape.getLines(points, lines, deflection);
        }
        else {
            std::vector<Base::Vector3d> normals;
            _rShape.getPoints(points, normals, deflection);
        }
    }
}

unsigned long InspectActualShape::countPoints() const
{
    return points.size();
}

Base::Vector3d InspectActualShape::getPoint(unsigned long index) const
{
    return points[index];
}

// ----------------------------------------------------------------

namespace
{

/** Finds the nearest of many items with a tree of bounding boxes.
 * An item has \a box() and \a distance(point), a value that can be compared with operator <.
 */
template<typename Item>
class NearestSearch
{
public:
    explicit NearestSearch(std::vector<Item>&& list)
        : items(std::move(list))
    {
        if (!items.empty()) {
            nodes.reserve(2 * items.size() / leafSize + 2);
            build(0, items.size());
        }
    }

    typename Item::Distance search(const Base::Vector3d& point) const
    {
        typename Item::Distance best;
        if (!nodes.empty()) {
            search(0, point, best);
        }
        return best;
    }

private:
    struct Node
    {
        Base::BoundBox3d box;
        std::size_t first;
        std::size_t last;
        std::size_t right;  // the left child follows its parent; 0 for a leaf
    };

    static double squareDistance(const Base::BoundBox3d& box, const Base::Vector3d& point)
    {
        const double x = std::max({box.MinX - point.x, 0.0, point.x - box.MaxX});
        const double y = std::max({box.MinY - point.y, 0.0, point.y - box.MaxY});
        const double z = std::max({box.MinZ - point.z, 0.0, point.z - box.MaxZ});
        return x * x + y * y + z * z;
    }

    std::size_t build(std::size_t first, std::size_t last)
    {
        Base::BoundBox3d box;
        for (std::size_t i = first; i < last; i++) {
            box.Add(items[i].box());
        }
        const std::size_t index = nodes.size();
        nodes.push_back({box, first, last, 0});
        if (last - first > leafSize) {
            const double x = box.LengthX();
            const double y = box.LengthY();
            const double z = box.LengthZ();
            const unsigned short axis = (x >= y && x >= z) ? 0 : (y >= z ? 1 : 2);
            const std::size_t middle = first + (last - first) / 2;
            std::nth_element(
                items.begin() + first,
                items.begin() + middle,
                items.begin() + last,
                [axis](const Item& a, const Item& b) {
                    return a.box().GetCenter()[axis] < b.box().GetCenter()[axis];
                }
            );
            build(first, middle);
            const std::size_t right = build(middle, last);
            nodes[index].right = right;
        }
        return index;
    }

    void search(std::size_t index, const Base::Vector3d& point, typename Item::Distance& best) const
    {
        const Node& node = nodes[index];
        if (squareDistance(node.box, point) > best.limit()) {
            return;
        }
        if (node.right == 0) {
            for (std::size_t i = node.first; i < node.last; i++) {
                best = std::min(best, items[i].distance(point));
            }
            return;
        }
        std::size_t near = index + 1;
        std::size_t far = node.right;
        if (squareDistance(nodes[far].box, point) < squareDistance(nodes[near].box, point)) {
            std::swap(near, far);
        }
        search(near, point, best);
        search(far, point, best);
    }

    static constexpr std::size_t leafSize = 8;
    std::vector<Item> items;
    std::vector<Node> nodes;
};

struct PointItem
{
    struct Distance
    {
        double square {std::numeric_limits<double>::max()};

        double limit() const
        {
            return square;
        }
        bool operator<(const Distance& other) const
        {
            return square < other.square;
        }
    };

    Base::BoundBox3d box() const
    {
        return Base::BoundBox3d(point.x, point.y, point.z, point.x, point.y, point.z);
    }
    Distance distance(const Base::Vector3d& other) const
    {
        return {Base::DistanceP2(Base::toVector<double>(point), other)};
    }

    Base::Vector3f point;
};

struct FacetItem
{
    struct Distance
    {
        double square {std::numeric_limits<double>::max()};
        double height {0.0};  // above the plane of the facet, negative below it

        // At an edge or a corner several facets are equally near, but not all of them tell on
        // which side the point is. The one that the point is highest above does.
        static constexpr double equal = 1.0e-9;

        double limit() const
        {
            return square * (1.0 + equal);
        }
        bool operator<(const Distance& other) const
        {
            if (std::fabs(square - other.square) <= equal * std::min(square, other.square)) {
                return std::fabs(height) > std::fabs(other.height);
            }
            return square < other.square;
        }
    };

    Base::BoundBox3d box() const
    {
        Base::BoundBox3d result;
        for (const auto& corner : corners) {
            result.Add(Base::toVector<double>(corner));
        }
        return result;
    }

    Distance distance(const Base::Vector3d& point) const
    {
        const auto a = Base::toVector<double>(corners[0]);
        const auto ab = Base::toVector<double>(corners[1]) - a;
        const auto ac = Base::toVector<double>(corners[2]) - a;
        const Base::Vector3d ap = point - a;
        const Base::Vector3d normal = ab % ac;
        const double area = normal.Length();
        if (area > 0.0) {
            const double height = (normal * ap) / area;
            const double v = ((ap % ac) * normal) / (area * area);
            const double w = ((ab % ap) * normal) / (area * area);
            if (v >= 0.0 && w >= 0.0 && v + w <= 1.0) {
                return {height * height, height};
            }
            return {borderDistance(ap, ab, ac), height};
        }
        return {borderDistance(ap, ab, ac), 0.0};
    }

    std::array<Base::Vector3f, 3> corners;

private:
    static double edgeDistance(const Base::Vector3d& point, const Base::Vector3d& edge)
    {
        const double length = edge.Sqr();
        const double share = length > 0.0 ? std::clamp((point * edge) / length, 0.0, 1.0) : 0.0;
        return (point - edge * share).Sqr();
    }
    static double borderDistance(
        const Base::Vector3d& ap,
        const Base::Vector3d& ab,
        const Base::Vector3d& ac
    )
    {
        return std::min({edgeDistance(ap, ab), edgeDistance(ap, ac), edgeDistance(ap - ab, ac - ab)});
    }
};

std::vector<FacetItem> facetsOf(const MeshCore::MeshKernel& kernel)
{
    std::vector<FacetItem> facets;
    facets.reserve(kernel.CountFacets());
    for (MeshCore::FacetIndex index = 0; index < kernel.CountFacets(); index++) {
        const MeshCore::MeshGeomFacet facet = kernel.GetFacet(index);
        facets.push_back({{facet._aclPoints[0], facet._aclPoints[1], facet._aclPoints[2]}});
    }
    return facets;
}

std::vector<PointItem> pointsOf(const Points::PointKernel& kernel)
{
    std::vector<PointItem> points;
    points.reserve(kernel.size());
    for (const auto& point : kernel.getBasicPoints()) {
        if (std::isfinite(point.x) && std::isfinite(point.y) && std::isfinite(point.z)) {
            points.push_back({point});
        }
    }
    return points;
}

/// The search takes place in the coordinates of the geometry itself, where float is exact enough.
Base::Matrix4D inverseOf(Base::Matrix4D matrix)
{
    matrix.inverseGauss();
    return matrix;
}

}  // namespace

class InspectNominalMesh::Private
{
public:
    explicit Private(const Mesh::MeshObject& mesh)
        : facets(facetsOf(mesh.getKernel()))
        , toLocal(inverseOf(mesh.getTransform()))
    {}
    NearestSearch<FacetItem> facets;
    Base::Matrix4D toLocal;
};

InspectNominalMesh::InspectNominalMesh(const Mesh::MeshObject& rMesh, float /*offset*/)
    : d(std::make_unique<Private>(rMesh))
{}

InspectNominalMesh::~InspectNominalMesh() = default;

float InspectNominalMesh::getDistance(const Base::Vector3d& point) const
{
    const FacetItem::Distance nearest = d->facets.search(d->toLocal * point);
    if (nearest.square == std::numeric_limits<double>::max()) {
        return std::numeric_limits<float>::max();
    }
    return static_cast<float>(std::copysign(std::sqrt(nearest.square), nearest.height));
}

// ----------------------------------------------------------------

class InspectNominalPoints::Private
{
public:
    explicit Private(const Points::PointKernel& kernel)
        : points(pointsOf(kernel))
        , toLocal(inverseOf(kernel.getTransform()))
    {}
    NearestSearch<PointItem> points;
    Base::Matrix4D toLocal;
};

InspectNominalPoints::InspectNominalPoints(const Points::PointKernel& Kernel, float /*offset*/)
    : d(std::make_unique<Private>(Kernel))
{}

InspectNominalPoints::~InspectNominalPoints() = default;

float InspectNominalPoints::getDistance(const Base::Vector3d& point) const
{
    const PointItem::Distance nearest = d->points.search(d->toLocal * point);
    if (nearest.square == std::numeric_limits<double>::max()) {
        return std::numeric_limits<float>::max();
    }
    return static_cast<float>(std::sqrt(nearest.square));
}

// ----------------------------------------------------------------

class InspectNominalShape::Private
{
public:
    /// Measures one point after the other. Each thread needs its own.
    class Gauge
    {
    public:
        Gauge(const TopoDS_Shape& surface, const std::vector<TopoDS_Shape>& solids)
        {
            distss.LoadS1(surface);
            for (const auto& solid : solids) {
                classifiers.push_back(std::make_unique<BRepClass3d_SolidClassifier>(solid));
            }
        }

        float measure(const gp_Pnt& point)
        {
            distss.LoadS2(BRepBuilderAPI_MakeVertex(point).Vertex());
            if (!distss.Perform() || distss.NbSolution() < 1) {
                return std::numeric_limits<float>::max();
            }
            const auto distance = static_cast<float>(distss.Value());
            // check if the vertex is inside a solid, or else below the face that the distance
            // was computed from
            const bool isInside = distance > 0
                && (classifiers.empty() ? isBelowFace(point) : isInsideSolid(point));
            return isInside ? -distance : distance;
        }

    private:
        bool isInsideSolid(const gp_Pnt& point)
        {
            return std::any_of(classifiers.begin(), classifiers.end(), [&](const auto& it) {
                it->Perform(point, Precision::Confusion());
                return it->State() == TopAbs_IN;
            });
        }

        bool isBelowFace(const gp_Pnt& point) const
        {
            for (int index = 1; index <= distss.NbSolution(); index++) {
                if (distss.SupportTypeShape1(index) == BRepExtrema_IsInFace) {
                    double u {};
                    double v {};
                    distss.ParOnFaceS1(index, u, v);
                    BRepGProp_Face props(TopoDS::Face(distss.SupportOnShape1(index)));
                    gp_Vec normal;
                    gp_Pnt center;
                    props.Normal(u, v, center, normal);
                    return normal.Dot(gp_Vec(center, point)) < 0;
                }
            }
            return false;
        }

        BRepExtrema_DistShapeShape distss;
        std::vector<std::unique_ptr<BRepClass3d_SolidClassifier>> classifiers;
    };

    explicit Private(const TopoDS_Shape& shape)
        : surface(shape)
    {
        // Of solids use the shells, also those of the hollows, because otherwise the distance
        // for inner points can be zero
        TopoDS_Compound shells;
        BRep_Builder builder;
        builder.MakeCompound(shells);
        for (TopExp_Explorer xp(shape, TopAbs_SOLID); xp.More(); xp.Next()) {
            for (TopExp_Explorer it(xp.Current(), TopAbs_SHELL); it.More(); it.Next()) {
                builder.Add(shells, it.Current());
            }
            solids.push_back(xp.Current());
        }

        const bool hasLooseFace = TopExp_Explorer(shape, TopAbs_FACE, TopAbs_SOLID).More();
        const bool hasLooseEdge = TopExp_Explorer(shape, TopAbs_EDGE, TopAbs_FACE).More();
        if (solids.empty() || hasLooseFace || hasLooseEdge) {
            solids.clear();
        }
        else {
            surface = shells;
        }
    }

    std::unique_ptr<Gauge> take()
    {
        {
            const std::lock_guard<std::mutex> lock(mutex);
            if (!idle.empty()) {
                auto gauge = std::move(idle.back());
                idle.pop_back();
                return gauge;
            }
        }
        return std::make_unique<Gauge>(surface, solids);
    }

    void giveBack(std::unique_ptr<Gauge> gauge)
    {
        const std::lock_guard<std::mutex> lock(mutex);
        idle.push_back(std::move(gauge));
    }

private:
    TopoDS_Shape surface;
    std::vector<TopoDS_Shape> solids;  // empty if the shape has more than solids
    std::mutex mutex;
    std::vector<std::unique_ptr<Gauge>> idle;
};

InspectNominalShape::InspectNominalShape(const TopoDS_Shape& shape, float /*radius*/)
{
    if (shape.IsNull()) {
        throw Base::ValueError("Nominal shape is empty");
    }
    d = std::make_unique<Private>(shape);
}

InspectNominalShape::~InspectNominalShape() = default;

float InspectNominalShape::getDistance(const Base::Vector3d& point) const
{
    auto gauge = d->take();
    const float distance = gauge->measure(gp_Pnt(point.x, point.y, point.z));
    d->giveBack(std::move(gauge));
    return distance;
}

// ----------------------------------------------------------------

TYPESYSTEM_SOURCE(Inspection::PropertyDistanceList, App::PropertyLists)

PropertyDistanceList::PropertyDistanceList() = default;

PropertyDistanceList::~PropertyDistanceList() = default;

void PropertyDistanceList::setSize(int newSize)
{
    _lValueList.resize(newSize);
}

int PropertyDistanceList::getSize() const
{
    return static_cast<int>(_lValueList.size());
}

void PropertyDistanceList::setValue(float lValue)
{
    aboutToSetValue();
    _lValueList.resize(1);
    _lValueList[0] = lValue;
    hasSetValue();
}

void PropertyDistanceList::setValues(const std::vector<float>& values)
{
    aboutToSetValue();
    _lValueList = values;
    hasSetValue();
}

PyObject* PropertyDistanceList::getPyObject()
{
    PyObject* list = PyList_New(getSize());
    for (int i = 0; i < getSize(); i++) {
        PyList_SetItem(list, i, PyFloat_FromDouble(_lValueList[i]));
    }
    return list;
}

void PropertyDistanceList::setPyObject(PyObject* value)
{
    if (PyList_Check(value)) {
        Py_ssize_t nSize = PyList_Size(value);
        std::vector<float> values;
        values.resize(nSize);

        for (Py_ssize_t i = 0; i < nSize; ++i) {
            PyObject* item = PyList_GetItem(value, i);
            if (!PyFloat_Check(item)) {
                std::string error = std::string("type in list must be float, not ");
                error += item->ob_type->tp_name;
                throw Py::TypeError(error);
            }

            values[i] = (float)PyFloat_AsDouble(item);
        }

        setValues(values);
    }
    else if (PyFloat_Check(value)) {
        setValue((float)PyFloat_AsDouble(value));
    }
    else {
        std::string error = std::string("type must be float or list of float, not ");
        error += value->ob_type->tp_name;
        throw Py::TypeError(error);
    }
}

void PropertyDistanceList::Save(Base::Writer& writer) const
{
    if (writer.isForceXML()) {
        writer.Stream() << writer.ind() << "<FloatList count=\"" << getSize() << "\">" << std::endl;
        writer.incInd();
        for (int i = 0; i < getSize(); i++) {
            writer.Stream() << writer.ind() << "<F v=\"" << _lValueList[i] << "\"/>" << std::endl;
        }
        writer.decInd();
        writer.Stream() << writer.ind() << "</FloatList>" << std::endl;
    }
    else {
        writer.Stream() << writer.ind() << "<FloatList file=\"" << writer.addFile(getName(), this)
                        << "\"/>" << std::endl;
    }
}

void PropertyDistanceList::Restore(Base::XMLReader& reader)
{
    reader.readElement("FloatList");
    std::string file(reader.getAttribute<const char*>("file", ""));

    if (!file.empty()) {
        // initiate a file read
        reader.addFile(file.c_str(), this);
    }
    else if (reader.hasAttribute("count")) {
        std::vector<float> values(reader.getAttribute<unsigned long>("count"));
        for (auto& value : values) {
            reader.readElement("F");
            value = static_cast<float>(reader.getAttribute<double>("v"));
        }
        reader.readEndElement("FloatList");
        setValues(values);
    }
}

void PropertyDistanceList::SaveDocFile(Base::Writer& writer) const
{
    Base::OutputStream str(writer.Stream());
    uint32_t uCt = (uint32_t)getSize();
    str << uCt;
    for (float it : _lValueList) {
        str << it;
    }
}

void PropertyDistanceList::RestoreDocFile(Base::Reader& reader)
{
    Base::InputStream str(reader);
    uint32_t uCt = 0;
    str >> uCt;
    auto values = Base::readCounted<std::vector<float>>(
        str,
        uCt,
        [](Base::InputStream& in, float& it) {
            in >> it;
        }
    );
    setValues(values);
}

App::Property* PropertyDistanceList::Copy() const
{
    PropertyDistanceList* p = new PropertyDistanceList();
    p->_lValueList = _lValueList;
    return p;
}

void PropertyDistanceList::Paste(const App::Property& from)
{
    aboutToSetValue();
    _lValueList = dynamic_cast<const PropertyDistanceList&>(from)._lValueList;
    hasSetValue();
}

unsigned int PropertyDistanceList::getMemSize() const
{
    return static_cast<unsigned int>(_lValueList.size() * sizeof(float));
}

// ----------------------------------------------------------------

namespace Inspection
{
// Helper internal class for QtConcurrent map operation. Holds sums-of-squares and counts for RMS
// calculation
class DistanceInspectionRMS
{
public:
    DistanceInspectionRMS() = default;
    DistanceInspectionRMS& operator+=(const DistanceInspectionRMS& rhs)
    {
        this->m_numv += rhs.m_numv;
        this->m_sumsq += rhs.m_sumsq;
        return *this;
    }
    double getRMS()
    {
        if (this->m_numv == 0) {
            return 0.0;
        }
        return sqrt(this->m_sumsq / (double)this->m_numv);
    }
    int m_numv {0};
    double m_sumsq {0.0};
};
}  // namespace Inspection

namespace
{
/// The placement of the containers of an object, which its geometry does not know about.
Base::Placement parentPlacement(const App::DocumentObject* object)
{
    const auto* feature = freecad_cast<App::GeoFeature*>(object);
    if (!feature) {
        return {};
    }
    return feature->globalPlacement() * feature->Placement.getValue().inverse();
}

struct Nominal
{
    std::unique_ptr<InspectNominalGeometry> geometry;
    Base::Matrix4D toNominal;
};

/// \a parent is the placement of the containers of the points to be checked.
std::vector<Nominal> makeNominals(
    const std::vector<App::DocumentObject*>& objects,
    const Base::Placement& parent
)
{
    std::vector<Nominal> nominals;
    for (auto it : objects) {
        std::unique_ptr<InspectNominalGeometry> nominal;
        if (auto* mesh = freecad_cast<Mesh::Feature*>(it)) {
            nominal = std::make_unique<InspectNominalMesh>(mesh->Mesh.getValue(), 0.0F);
        }
        else if (auto* points = freecad_cast<Points::Feature*>(it)) {
            nominal = std::make_unique<InspectNominalPoints>(points->Points.getValue(), 0.0F);
        }
        else if (auto* part = freecad_cast<Part::Feature*>(it)) {
            nominal = std::make_unique<InspectNominalShape>(part->Shape.getValue(), 0.0F);
        }

        if (nominal) {
            nominals.push_back(
                {std::move(nominal), (parentPlacement(it).inverse() * parent).toMatrix()}
            );
        }
    }
    return nominals;
}

/// The threads that measure to \a objects.
void setupThreads(QThreadPool& threads, const std::vector<App::DocumentObject*>& objects)
{
    const bool hasShape = std::any_of(objects.begin(), objects.end(), [](const auto* object) {
        return object->template isDerivedFrom<Part::Feature>();
    });
    if (hasShape) {
        // With a thread for every core, measuring to many simple faces takes longer than with
        // one thread: the threads wait for each other inside of OCCT
        threads.setMaxThreadCount(std::max(1, QThread::idealThreadCount() / 2));
    }
}

float nearestDistance(const std::vector<Nominal>& nominals, const Base::Vector3d& point)
{
    float nearest = std::numeric_limits<float>::max();
    if (!std::isfinite(point.x) || !std::isfinite(point.y) || !std::isfinite(point.z)) {
        return nearest;  // scanners write such points where they saw nothing
    }
    for (const auto& it : nominals) {
        float distance = it.geometry->getDistance(it.toNominal * point);
        if (std::fabs(distance) < std::fabs(nearest)) {
            nearest = distance;
        }
    }
    return nearest;
}
}  // namespace

std::vector<float> Inspection::distances(
    const std::vector<Base::Vector3d>& points,
    const std::vector<App::DocumentObject*>& nominals
)
{
    const std::vector<Nominal> geometries = makeNominals(nominals, Base::Placement());
    std::vector<float> result(points.size());
    std::vector<std::size_t> index(points.size());
    std::iota(index.begin(), index.end(), 0);
    QThreadPool threads;
    setupThreads(threads, nominals);
    QtConcurrent::blockingMap(&threads, index, [&](std::size_t i) {
        result[i] = nearestDistance(geometries, points[i]);
    });
    return result;
}

PROPERTY_SOURCE(Inspection::Feature, App::DocumentObject)

Feature::Feature()
{
    ADD_PROPERTY(SearchRadius, (0.05));
    ADD_PROPERTY(Thickness, (0.0));
    ADD_PROPERTY(Actual, (nullptr));
    ADD_PROPERTY(Nominals, (nullptr));
    ADD_PROPERTY(Distances, (0.0));
}

Feature::~Feature() = default;

short Feature::mustExecute() const
{
    if (SearchRadius.isTouched()) {
        return 1;
    }
    if (Thickness.isTouched()) {
        return 1;
    }
    if (Actual.isTouched()) {
        return 1;
    }
    if (Nominals.isTouched()) {
        return 1;
    }
    return 0;
}

App::DocumentObjectExecReturn* Feature::execute()
{
    App::DocumentObject* pcActual = Actual.getValue();
    if (!pcActual) {
        throw Base::ValueError("No actual geometry to inspect specified");
    }

    std::unique_ptr<InspectActualGeometry> actual;
    if (pcActual->isDerivedFrom<Mesh::Feature>()) {
        Mesh::Feature* mesh = static_cast<Mesh::Feature*>(pcActual);
        actual = std::make_unique<InspectActualMesh>(mesh->Mesh.getValue());
    }
    else if (pcActual->isDerivedFrom<Points::Feature>()) {
        Points::Feature* pts = static_cast<Points::Feature*>(pcActual);
        actual = std::make_unique<InspectActualPoints>(pts->Points.getValue());
    }
    else if (pcActual->isDerivedFrom<Part::Feature>()) {
        Part::Feature* part = static_cast<Part::Feature*>(pcActual);
        actual = std::make_unique<InspectActualShape>(part->Shape.getShape());
    }
    else {
        throw Base::TypeError("Unknown geometric type");
    }

    // get a list of nominals
    const std::vector<Nominal> inspectNominal
        = makeNominals(Nominals.getValues(), parentPlacement(pcActual));

    unsigned long count = actual->countPoints();
    std::vector<float> vals(count);
    std::function<DistanceInspectionRMS(int)> fMap = [&](unsigned int index) {
        DistanceInspectionRMS res;
        const Base::Vector3d pnt = actual->getPoint(index);

        float fMinDist = nearestDistance(inspectNominal, pnt);
        if (fMinDist > this->SearchRadius.getValue()) {
            fMinDist = std::numeric_limits<float>::max();
        }
        else if (-fMinDist > this->SearchRadius.getValue()) {
            fMinDist = -std::numeric_limits<float>::max();
        }
        else {
            res.m_sumsq += static_cast<double>(fMinDist) * static_cast<double>(fMinDist);
            res.m_numv++;
        }

        vals[index] = fMinDist;
        return res;
    };

    DistanceInspectionRMS res;

    // Build vector of increasing indices
    std::vector<unsigned long> index(count);
    std::iota(index.begin(), index.end(), 0);
    // Perform map-reduce operation : compute distances and update sum of squares for RMS
    // computation
    QThreadPool threads;
    setupThreads(threads, Nominals.getValues());
    QFuture<DistanceInspectionRMS> future
        = QtConcurrent::mappedReduced(&threads, index, fMap, &DistanceInspectionRMS::operator+=);
    // Setup progress bar
    Base::SequencerLauncher seq("Inspecting...", 100);
    unsigned int currentStep = 0;
    const unsigned int steps = static_cast<unsigned int>(actual->countPoints());
    QFutureWatcher<DistanceInspectionRMS> watcher;
    QObject::connect(
        &watcher,
        &QFutureWatcher<DistanceInspectionRMS>::progressValueChanged,
        [&](int value) {
            if (steps == 0) {
                return;
            }
            const unsigned int step = (100U * static_cast<unsigned int>(value)) / steps;
            if (step > currentStep) {
                currentStep = step;
                seq.next();
            }
        }
    );
    if (QCoreApplication::instance()) {
        // Keep UI responsive during computation
        QEventLoop loop;
        QObject::connect(
            &watcher,
            &QFutureWatcher<DistanceInspectionRMS>::finished,
            &loop,
            &QEventLoop::quit
        );
        watcher.setFuture(future);
        loop.exec();
    }
    else {
        // The console application has no event loop
        future.waitForFinished();
    }
    res = future.result();

    Base::Console().message(
        "RMS value for '{}' with search radius [{:.4f},{:.4f}] is: {:.4f}\n",
        this->Label.getValue(),
        -this->SearchRadius.getValue(),
        this->SearchRadius.getValue(),
        res.getRMS()
    );
    Distances.setValues(vals);

    return nullptr;
}

// ----------------------------------------------------------------

PROPERTY_SOURCE(Inspection::Group, App::DocumentObjectGroup)


Group::Group() = default;

Group::~Group() = default;
