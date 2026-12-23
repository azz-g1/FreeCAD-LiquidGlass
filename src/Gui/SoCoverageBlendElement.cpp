// SPDX-License-Identifier: LGPL-2.1-or-later

#include <QOpenGLContext>

#include <Inventor/actions/SoGLRenderAction.h>

#include "SoCoverageBlendElement.h"

SO_ELEMENT_SOURCE(SoCoverageBlendElement);

bool SoCoverageBlendElement::active = false;

SoCoverageBlendElement::Scope::Scope(bool on)
    : previous(active)
{
    active = on;
}

SoCoverageBlendElement::Scope::~Scope()
{
    active = previous;
}

void SoCoverageBlendElement::initClass()
{
    SO_ELEMENT_INIT_CLASS(SoCoverageBlendElement, inherited);
    // Takes the place of SoGLLazyElement, whose stack index it shares.
    SO_ENABLE(SoGLRenderAction, SoCoverageBlendElement);
}

SoCoverageBlendElement::~SoCoverageBlendElement() = default;

void SoCoverageBlendElement::enableBlendingElt(
    int sfactor,
    int dfactor,
    int alphaSfactor,
    int alphaDfactor
)
{
    const bool ordinary = sfactor == GL_SRC_ALPHA && dfactor == GL_ONE_MINUS_SRC_ALPHA
        && alphaSfactor == 0 && alphaDfactor == 0;
    if (active && ordinary) {
        alphaSfactor = GL_ONE;
        alphaDfactor = GL_ONE_MINUS_SRC_ALPHA;
    }
    inherited::enableBlendingElt(sfactor, dfactor, alphaSfactor, alphaDfactor);
}
