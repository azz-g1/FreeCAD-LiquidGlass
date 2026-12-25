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

#include <algorithm>
#include <cstddef>
#include <cstdint>
#include <string>
#include <vector>

#include "Exception.h"
#include "Stream.h"

namespace Base
{

/** Read a list whose number of elements is stored in front of it.
 *
 * The number can be wrong if the data is damaged. So, the memory grows with the data that is really
 * there instead of being allocated for the announced number of elements at once.
 *
 * @param str: the stream to read from
 * @param count: the announced number of elements
 * @param readElement: a function that reads one element: void(InputStream&, T&)
 * @throws Base::BadFormatError if the data ends before all elements have been read
 */
template<typename Container, typename ReadElement>
Container readCounted(InputStream& str, std::size_t count, ReadElement&& readElement)
{
    constexpr std::size_t maxReserve = 65536;
    Container values;
    values.reserve(std::min(count, maxReserve));
    for (std::size_t i = 0; i < count; ++i) {
        auto value = typename Container::value_type();
        readElement(str, value);
        if (!str) {
            throw Base::BadFormatError("Data ends before all announced elements were read");
        }
        values.push_back(value);
    }
    return values;
}

/// Same as readCounted() for a text
inline std::string readCountedString(InputStream& str, std::size_t count)
{
    constexpr std::size_t blockSize = 65536;
    std::string value;
    while (value.size() < count) {
        const std::size_t offset = value.size();
        const std::size_t block = std::min(count - offset, blockSize);
        value.resize(offset + block);
        str.read(value.data() + offset, static_cast<int>(block));
        if (!str) {
            throw Base::BadFormatError("Data ends before all announced characters were read");
        }
    }
    return value;
}

}  // namespace Base
