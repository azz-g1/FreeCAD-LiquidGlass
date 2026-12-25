// SPDX-License-Identifier: LGPL-2.1-or-later
// SPDX-FileCopyrightText: 2004 Werner Mayer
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


#include <Standard_Failure.hxx>

#include <App/DocumentObjectPy.h>
#include <Base/Console.h>
#include <Base/Exception.h>
#include <Base/GeometryPyCXX.h>
#include <Base/Interpreter.h>
#include <Base/PyExtensionModule.h>
#include <Base/PyObjectBase.h>

#include "InspectionFeature.h"


namespace Inspection
{
class Module: public Base::PyExtensionModule<Module>
{
public:
    Module()
        : Base::PyExtensionModule<Module>("Inspection")
    {
        add_varargs_method(
            "distances",
            &Module::distances,
            "distances(points, objects) -> list of float\n"
            "\n"
            "How far each point is from the nearest of the parts, meshes and point clouds:\n"
            "outside positive, inside negative. Points are in global coordinates."
        );
        initialize("This module is the Inspection module.");  // register with Python
    }

private:
    Py::Object distances(const Py::Tuple& args)
    {
        PyObject* pyPoints {};
        PyObject* pyObjects {};
        if (!PyArg_ParseTuple(args.ptr(), "OO", &pyPoints, &pyObjects)) {
            throw Py::Exception();
        }
        std::vector<Base::Vector3d> points;
        for (const auto& item : Py::Sequence(pyPoints)) {
            points.push_back(Base::getVectorFromTuple<double>(Py::Object(item).ptr()));
        }
        std::vector<App::DocumentObject*> objects;
        for (const auto& item : Py::Sequence(pyObjects)) {
            const Py::Object object(item);
            if (!PyObject_TypeCheck(object.ptr(), &App::DocumentObjectPy::Type)) {
                throw Py::TypeError("Expected a list of document objects");
            }
            objects.push_back(
                static_cast<App::DocumentObjectPy*>(object.ptr())->getDocumentObjectPtr()
            );
        }
        try {
            Py::List list;
            for (float value : Inspection::distances(points, objects)) {
                list.append(Py::Float(value));
            }
            return list;
        }
        catch (const Standard_Failure& e) {
            throw Py::Exception(Base::PyExc_FC_CADKernelError, e.what());
        }
        catch (const Base::Exception& e) {
            e.setPyException();
            throw Py::Exception();
        }
    }
};

PyObject* initModule()
{
    return Base::Interpreter().addModule(new Module);
}

}  // namespace Inspection


/* Python entry */
PyMOD_INIT_FUNC(Inspection)
{
    // ADD YOUR CODE HERE
    //
    //
    PyObject* mod = Inspection::initModule();
    Base::Console().log("Loading Inspection module… done\n");
    // clang-format off
    Inspection::PropertyDistanceList    ::init();
    Inspection::Feature                 ::init();
    Inspection::Group                   ::init();
    // clang-format on
    PyMOD_Return(mod);
}
