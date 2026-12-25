// SPDX-License-Identifier: LGPL-2.1-or-later

#pragma once

#include <cmath>

#include <Standard_DomainError.hxx>

namespace Part
{

/// OCCT never returns when a curve is trimmed with a parameter that is not a number
inline void checkParameterRange(double first, double last)
{
    if (std::isnan(first) || std::isnan(last)) {
        throw Standard_DomainError("Parameter is not a number");
    }
}

}  // namespace Part
