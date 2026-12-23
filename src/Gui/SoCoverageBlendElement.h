// SPDX-License-Identifier: LGPL-2.1-or-later

#pragma once

#include <Inventor/elements/SoGLLazyElement.h>

/** Lets transparent objects leave their true coverage in the alpha channel.
 *
 * Coin blends the alpha values like the colors, so a transparent object makes the picture more
 * see-through than it should be. That shows as soon as something lies behind the view.
 * It is only different from SoGLLazyElement while a Scope exists.
 */
class SoCoverageBlendElement: public SoGLLazyElement
{
    using inherited = SoGLLazyElement;

    SO_ELEMENT_HEADER(SoCoverageBlendElement);

public:
    static void initClass();

    class Scope
    {
    public:
        explicit Scope(bool on);
        ~Scope();
        Scope(const Scope&) = delete;
        Scope& operator=(const Scope&) = delete;

    private:
        bool previous;
    };

protected:
    ~SoCoverageBlendElement() override;
    void enableBlendingElt(int sfactor, int dfactor, int alphaSfactor, int alphaDfactor) override;

private:
    static bool active;
};
