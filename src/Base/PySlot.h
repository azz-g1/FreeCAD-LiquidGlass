// SPDX-License-Identifier: LGPL-2.1-or-later

#pragma once

#include <type_traits>

#include "PyObjectBase.h"

namespace Base
{

/** Wraps a function that the Python interpreter calls directly, e.g. the constructor or an operator
 * of a Python type. The interpreter is C code, so a C++ exception must never pass through it. The
 * wrapper turns the exception into a Python error.
 */
template<auto Function>
struct PySlot;

template<typename Result, typename... Args, Result (*Function)(Args...)>
struct PySlot<Function>
{
    static Result call(Args... args)
    {
        PY_TRY
        {
            return Function(args...);
        }
        _PY_CATCH(return failed())
    }

private:
    static Result failed()
    {
        if constexpr (std::is_pointer_v<Result>) {
            return nullptr;
        }
        else {
            return -1;
        }
    }
};

template<auto Function>
inline constexpr auto pySlot = &PySlot<Function>::call;

}  // namespace Base
