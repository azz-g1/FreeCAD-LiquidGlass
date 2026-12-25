// SPDX-License-Identifier: LGPL-2.1-or-later
/****************************************************************************
 *                                                                          *
 *   Copyright (c) 2026 The FreeCAD Project Association                     *
 *                                                                          *
 *   This file is part of FreeCAD.                                          *
 *                                                                          *
 *   FreeCAD is free software: you can redistribute it and/or modify it     *
 *   under the terms of the GNU Lesser General Public License as            *
 *   published by the Free Software Foundation, either version 2.1 of the   *
 *   License, or (at your option) any later version.                        *
 *                                                                          *
 *   FreeCAD is distributed in the hope that it will be useful, but         *
 *   WITHOUT ANY WARRANTY; without even the implied warranty of             *
 *   MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the GNU       *
 *   Lesser General Public License for more details.                        *
 *                                                                          *
 *   You should have received a copy of the GNU Lesser General Public       *
 *   License along with FreeCAD. If not, see                                *
 *   <https://www.gnu.org/licenses/>.                                       *
 *                                                                          *
 ***************************************************************************/


#pragma once

#include <Python.h>
#include <string>

#include "Exception.h"

namespace Base
{

/** Convert a Python str to UTF-8.
 *
 * PyUnicode_AsUTF8() returns null for a str that has no UTF-8 form, e.g. one with a lone surrogate.
 * Python makes such strings itself for file names with bytes it cannot decode.
 *
 * @throws Base::ValueError if the text cannot be converted
 */
inline std::string pyUnicodeToUtf8(PyObject* str)
{
    const char* utf8 = PyUnicode_AsUTF8(str);
    if (!utf8) {
        PyErr_Clear();
        throw Base::ValueError("Text cannot be converted to UTF-8");
    }
    return utf8;
}

}  // namespace Base
