// SPDX-License-Identifier: LGPL-2.1-or-later

#include <cstdint>
#include <sstream>
#include <vector>

#include <gtest/gtest.h>

#include "Base/CountedRead.h"

namespace
{
std::vector<float> readFloats(const std::string& data, std::size_t count)
{
    std::istringstream input(data);
    Base::InputStream str(input);
    return Base::readCounted<std::vector<float>>(
        str,
        count,
        [](Base::InputStream& in, float& value) { in >> value; }
    );
}

std::string makeFloats(std::size_t count)
{
    std::ostringstream output;
    Base::OutputStream str(output);
    for (std::size_t i = 0; i < count; ++i) {
        str << static_cast<float>(i);
    }
    return output.str();
}
}  // namespace

TEST(CountedRead, readsAllElements)
{
    // more elements than are reserved at the beginning
    constexpr std::size_t count = 100000;
    const auto values = readFloats(makeFloats(count), count);
    ASSERT_EQ(values.size(), count);
    EXPECT_FLOAT_EQ(values.front(), 0.0F);
    EXPECT_FLOAT_EQ(values.back(), static_cast<float>(count - 1));
}

TEST(CountedRead, readsNothing)
{
    EXPECT_TRUE(readFloats("", 0).empty());
}

TEST(CountedRead, throwsIfDataEndsEarly)
{
    EXPECT_THROW(readFloats(makeFloats(3), 4), Base::BadFormatError);
    EXPECT_THROW(readFloats(makeFloats(3), UINT32_MAX), Base::BadFormatError);
}

TEST(CountedRead, readsText)
{
    const std::string text(100000, 'x');
    std::istringstream input(text);
    Base::InputStream str(input);
    EXPECT_EQ(Base::readCountedString(str, text.size()), text);
}

TEST(CountedRead, throwsIfTextEndsEarly)
{
    std::istringstream input("abc");
    Base::InputStream str(input);
    EXPECT_THROW(Base::readCountedString(str, UINT32_MAX), Base::BadFormatError);
}
