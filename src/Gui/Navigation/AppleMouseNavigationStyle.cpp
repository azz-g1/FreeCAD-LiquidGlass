// SPDX-License-Identifier: LGPL-2.1-or-later

#include <Inventor/SbViewportRegion.h>
#include <Inventor/events/SoKeyboardEvent.h>
#include <Inventor/events/SoLocation2Event.h>
#include <Inventor/events/SoMotion3Event.h>
#include <Inventor/events/SoMouseButtonEvent.h>
#include <Inventor/nodes/SoCamera.h>

#include "Inventor/SoMouseWheelEvent.h"
#include "Navigation/NavigationStyle.h"
#include "View3DInventorViewer.h"


using namespace Gui;

// ----------------------------------------------------------------------------------

/* TRANSLATOR Gui::AppleMouseNavigationStyle */

TYPESYSTEM_SOURCE(Gui::AppleMouseNavigationStyle, Gui::UserNavigationStyle)

AppleMouseNavigationStyle::AppleMouseNavigationStyle() = default;

AppleMouseNavigationStyle::~AppleMouseNavigationStyle() = default;

std::string AppleMouseNavigationStyle::userFriendlyName() const
{
    return "Apple Mouse";
}

const char* AppleMouseNavigationStyle::mouseButtons(ViewerMode mode)
{
    switch (mode) {
        case NavigationStyle::SELECTION:
            return QT_TR_NOOP("Press left mouse button");
        case NavigationStyle::PANNING:
            return QT_TR_NOOP("Swipe on the surface of the mouse");
        case NavigationStyle::DRAGGING:
            return QT_TR_NOOP("Press left mouse button and move mouse");
        case NavigationStyle::ZOOMING:
            return QT_TR_NOOP("Press right mouse button and move mouse forward or backward");
        default:
            return "No description";
    }
}

bool AppleMouseNavigationStyle::movedFrom(const std::optional<SbVec2s>& start, const SbVec2s& pos) const
{
    // The whole mouse is one button, so it easily slips a bit during a click.
    return start && SbVec2f(pos - *start).length() > float(selectionMoveThreshold());
}

SbBool AppleMouseNavigationStyle::processWheelEvent(const SoMouseWheelEvent* const event)
{
    if (this->button1down || this->button2down || this->button3down) {
        // The finger that holds the button also rests on the touch surface.
        return true;
    }
    return inherited::processWheelEvent(event);
}

SbBool AppleMouseNavigationStyle::processSoEvent(const SoEvent* const ev)
{
    // Events when in "ready-to-seek" mode are ignored, except those
    // which influence the seek mode itself -- these are handled further
    // up the inheritance hierarchy.
    if (this->isSeekMode()) {
        return inherited::processSoEvent(ev);
    }
    // Switch off viewing mode
    if (!this->isAnimating() && this->isViewing()) {
        this->setViewing(false);  // by default disable viewing mode to render the scene
    }

    const SoType type(ev->getTypeId());

    const SbViewportRegion& vp = viewer->getSoRenderManager()->getViewportRegion();
    const SbVec2s pos(ev->getPosition());
    const SbVec2f posn = normalizePixelPos(pos);

    const SbVec2f prevnormalized = this->lastmouseposition;
    this->lastmouseposition = posn;

    SbBool processed = false;
    bool offeredToViewer = false;

    const ViewerMode curmode = this->currentmode;
    ViewerMode newmode = curmode;

    // Mismatches in state of the modifier keys happens if the user
    // presses or releases them outside the viewer window.
    syncModifierKeys(ev);

    // give the nodes in the foreground root the chance to handle events (e.g color bar)
    if (!viewer->isEditing() && handleEventInForeground(ev)) {
        return true;
    }

    // Keyboard handling
    if (type.isDerivedFrom(SoKeyboardEvent::getClassTypeId())) {
        processed = processKeyboardEvent(static_cast<const SoKeyboardEvent*>(ev));
    }

    // Mouse button handling
    if (type.isDerivedFrom(SoMouseButtonEvent::getClassTypeId())) {
        const auto event = static_cast<const SoMouseButtonEvent*>(ev);
        const bool press = event->getState() == SoButtonEvent::DOWN;

        switch (event->getButton()) {
            case SoMouseButtonEvent::BUTTON1:
                this->lockrecenter = true;
                this->button1down = press;
                updateSelectionStartPosition(press, pos);
                if (!press && curmode == NavigationStyle::DRAGGING) {
                    // The end of a rotation is not a click.
                    this->setViewing(false);
                    processed = true;
                }
                else if (viewer->isEditing() && curmode == NavigationStyle::SPINNING) {
                    processed = true;
                }
                else {
                    processed = processClickEvent(event);
                }
                break;
            case SoMouseButtonEvent::BUTTON2:
                this->lockrecenter = true;
                this->button2down = press;
                if (press) {
                    zoomStart = pos;
                    break;
                }
                zoomStart.reset();
                if (hasDragged || hasPanned || hasZoomed) {
                    // Don't show the context menu after moving the view
                    processed = true;
                }
                else if (!viewer->isEditing() && this->isPopupMenuEnabled()) {
                    this->openPopupMenu(pos);
                }
                break;
            case SoMouseButtonEvent::BUTTON3:
                // Apple's mouse has no such button, but others may be connected as well.
                this->button3down = press;
                if (press) {
                    this->centerTime = ev->getTime();
                    setupPanningPlane(getCamera());
                    this->lockrecenter = false;
                }
                else if (curmode == NavigationStyle::PANNING) {
                    processed = true;
                }
                break;
            default:
                break;
        }
    }

    // Mouse movement handling
    if (type.isDerivedFrom(SoLocation2Event::getClassTypeId())) {
        this->lockrecenter = true;
        const auto event = static_cast<const SoLocation2Event*>(ev);
        if (curmode == NavigationStyle::SELECTION && this->button1down && !viewer->isEditing()) {
            offeredToViewer = true;
            const bool boxSelection = this->ctrldown;
            processed = handleSelectionDragMotion(event, newmode, boxSelection, boxSelection);
            if (!processed && !boxSelection && movedFrom(selectionStartPosition, pos)) {
                clearClickCandidateState();
                saveCursorPosition(ev);
                this->centerTime = ev->getTime();
                newmode = NavigationStyle::DRAGGING;
                processed = true;
            }
        }
        else if (curmode == NavigationStyle::DRAGGING) {
            this->addToLog(event->getPosition(), event->getTime());
            this->spin(posn);
            moveCursorPosition();
            processed = true;
        }
        else if (curmode == NavigationStyle::ZOOMING) {
            this->zoomByCursor(posn, prevnormalized);
            processed = true;
        }
        else if (curmode == NavigationStyle::PANNING) {
            panCamera(
                viewer->getSoRenderManager()->getCamera(),
                vp.getViewportAspectRatio(),
                this->panningplane,
                posn,
                prevnormalized
            );
            processed = true;
        }
    }

    // Spaceball & Joystick handling
    if (type.isDerivedFrom(SoMotion3Event::getClassTypeId())) {
        this->processMotionEvent(static_cast<const SoMotion3Event*>(ev));
        processed = true;
    }

    const int buttons = int(bool(button1down)) + int(bool(button2down)) + int(bool(button3down));
    if (buttons == 0) {
        if (curmode != NavigationStyle::SPINNING) {
            newmode = NavigationStyle::IDLE;
        }
    }
    else if (buttons > 1) {
        // Finish what the first button started.
        processed = true;
    }
    else if (this->button1down) {
        if (newmode != NavigationStyle::DRAGGING && newmode != NavigationStyle::INTERACT) {
            newmode = NavigationStyle::SELECTION;
        }
    }
    else if (this->button2down) {
        if (newmode == NavigationStyle::ZOOMING || movedFrom(zoomStart, pos)) {
            newmode = NavigationStyle::ZOOMING;
        }
        else {
            newmode = NavigationStyle::IDLE;
        }
    }
    else {
        newmode = NavigationStyle::PANNING;
    }

    // Prevent interrupting rubber-band selection in sketcher
    if (viewer->isEditing() && curmode == NavigationStyle::SELECTION
        && newmode != NavigationStyle::IDLE) {
        newmode = NavigationStyle::SELECTION;
        processed = false;
    }

    // Reset flags when newmode is IDLE and the buttons are released
    if (newmode == IDLE && buttons == 0) {
        hasPanned = false;
        hasDragged = false;
        hasZoomed = false;
    }

    if (newmode != curmode) {
        this->setViewingMode(newmode);
    }

    // If not handled in this class, pass on upwards in the inheritance
    // hierarchy.
    if (!processed && !offeredToViewer) {
        processed = inherited::processSoEvent(ev);
    }
    return processed;
}
