// SPDX-License-Identifier: LGPL-2.1-or-later

#pragma once

#include <exception>

#include <CXX/Extensions.hxx>

#include "Exception.h"
#include "PyObjectBase.h"

namespace Base
{

/** Base class of the Python modules.
 * PyCXX only handles its own exceptions. Any other C++ exception would pass through the Python
 * interpreter, which is C code, so this class turns it into a Python error.
 */
template<class Module>
class PyExtensionModule: public Py::ExtensionModule<Module>
{
protected:
    using Py::ExtensionModule<Module>::ExtensionModule;

    Py::Object invoke_method_noargs(void* method_def) override
    {
        return translateExceptions([&]() {
            return Py::ExtensionModule<Module>::invoke_method_noargs(method_def);
        });
    }

    Py::Object invoke_method_varargs(void* method_def, const Py::Tuple& args) override
    {
        return translateExceptions([&]() {
            return Py::ExtensionModule<Module>::invoke_method_varargs(method_def, args);
        });
    }

    Py::Object invoke_method_keyword(
        void* method_def,
        const Py::Tuple& args,
        const Py::Dict& keywords
    ) override
    {
        return translateExceptions([&]() {
            return Py::ExtensionModule<Module>::invoke_method_keyword(method_def, args, keywords);
        });
    }

private:
    template<class Function>
    static Py::Object translateExceptions(Function function)
    {
        try {
            return function();
        }
        catch (const Py::BaseException&) {
            throw;
        }
        catch (const Base::Exception& e) {
            e.setPyException();
        }
        catch (const std::exception& e) {
            PyErr_SetString(PyExc_FC_GeneralError, e.what());
        }
        catch (...) {
            PyErr_SetString(PyExc_FC_GeneralError, "Unknown C++ exception");
        }
        throw Py::Exception();
    }
};

}  // namespace Base
