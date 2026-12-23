// SPDX-License-Identifier: LGPL-2.1-or-later

#include <algorithm>
#include <limits>

#include <QAbstractButton>
#include <QApplication>
#include <QButtonGroup>
#include <QKeyEvent>
#include <QMenu>
#include <QStyleHints>
#include <QToolButton>

#include "RibbonKeyboard.h"

using namespace Gui;

namespace
{

bool isUsable(const QWidget* widget)
{
    return widget && widget->isVisible() && widget->isEnabled();
}

QRect globalRect(const QWidget* widget)
{
    return {widget->mapToGlobal(QPoint(0, 0)), widget->size()};
}

/// The free space between two ranges, 0 if they overlap.
int gap(int firstStart, int firstEnd, int secondStart, int secondEnd)
{
    return std::max({0, secondStart - firstEnd, firstStart - secondEnd});
}

/// True for one of several choices. Left and right change the choice there.
bool isChoice(const QWidget* widget)
{
    const auto button = qobject_cast<const QAbstractButton*>(widget);
    return button && button->group() && button->group()->exclusive();
}

// The arrow keys of a Mac count as keys of the number pad.
Qt::KeyboardModifiers modifiersOf(const QKeyEvent* event)
{
    return event->modifiers() & ~Qt::KeypadModifier;
}

bool opensMenu(const QKeyEvent* event)
{
    return event->key() == Qt::Key_Down && modifiersOf(event) == Qt::AltModifier;
}

bool isOwnKey(const QKeyEvent* event)
{
    if (opensMenu(event)) {
        return true;
    }
    if (event->key() == Qt::Key_Backtab) {
        return (modifiersOf(event) & ~Qt::ShiftModifier) == Qt::NoModifier;
    }
    if (modifiersOf(event) != Qt::NoModifier) {
        return false;
    }
    switch (event->key()) {
        case Qt::Key_Tab:
        case Qt::Key_Escape:
        case Qt::Key_Space:
        case Qt::Key_Return:
        case Qt::Key_Enter:
        case Qt::Key_Left:
        case Qt::Key_Right:
        case Qt::Key_Up:
        case Qt::Key_Down:
        case Qt::Key_Home:
        case Qt::Key_End:
            return true;
        default:
            return false;
    }
}

bool isActivationKey(int key)
{
    return key == Qt::Key_Space || key == Qt::Key_Return || key == Qt::Key_Enter;
}

}  // namespace

RibbonKeyboard::RibbonKeyboard(QObject* parent)
    : QObject(parent)
{
    connect(qApp, &QApplication::focusChanged, this, &RibbonKeyboard::focusChanged);
}

void RibbonKeyboard::add(QWidget* widget, int area)
{
    if (qobject_cast<QAbstractButton*>(widget) && !isChoice(widget)) {
        // Not the click focus: a click must leave the focus in the 3D view.
        widget->setFocusPolicy(Qt::TabFocus);
    }
    if (!areas.contains(widget)) {
        widget->installEventFilter(this);
        connect(widget, &QObject::destroyed, this, [this, widget]() { areas.remove(widget); });
    }
    areas.insert(widget, area);
}

void RibbonKeyboard::setFallback(std::function<void()> function)
{
    fallback = std::move(function);
}

QWidget* RibbonKeyboard::focused() const
{
    auto widget = QApplication::focusWidget();
    return areas.contains(widget) ? widget : nullptr;
}

bool RibbonKeyboard::enter(int area)
{
    QWidget* target = nullptr;
    for (auto it = areas.cbegin(); it != areas.cend() && !target; ++it) {
        auto button = qobject_cast<QAbstractButton*>(it.key());
        if (it.value() == area && isChoice(button) && button->isChecked() && isUsable(button)) {
            target = button;
        }
    }
    if (!target && isUsable(recent.value(area))) {
        target = recent.value(area);
    }
    if (!target) {
        target = firstOf(area);
    }
    if (!target) {
        return false;
    }
    target->setFocus(Qt::TabFocusReason);
    return true;
}

void RibbonKeyboard::leave()
{
    if (isUsable(previous)) {
        previous->setFocus(Qt::OtherFocusReason);
    }
    else if (fallback) {
        fallback();
    }
    if (auto widget = focused()) {
        widget->clearFocus();
    }
}

void RibbonKeyboard::focusChanged(QWidget* old, QWidget* now)
{
    if (!now || !areas.contains(now)) {
        return;
    }
    // There is no old widget after a switch between applications.
    if (old && !areas.contains(old)) {
        previous = old;
    }
    recent[areas.value(now)] = now;
    Q_EMIT focusMoved(now);
}

bool RibbonKeyboard::eventFilter(QObject* object, QEvent* event)
{
    auto widget = qobject_cast<QWidget*>(object);
    if (!widget || !areas.contains(widget)) {
        return false;
    }
    switch (event->type()) {
        case QEvent::ShortcutOverride:
            // Space and Escape are shortcuts of commands otherwise.
            if (isOwnKey(static_cast<QKeyEvent*>(event))) {
                event->accept();
                return true;
            }
            return false;
        case QEvent::KeyPress:
            return isOwnKey(static_cast<QKeyEvent*>(event))
                && press(widget, static_cast<QKeyEvent*>(event));
        case QEvent::KeyRelease: {
            // Not on the press: the repeated events of a held key would go to the 3D view.
            auto key = static_cast<QKeyEvent*>(event);
            auto button = qobject_cast<QAbstractButton*>(widget);
            if (!button || isChoice(button) || !isActivationKey(key->key())) {
                return false;
            }
            if (button->isDown() && !key->isAutoRepeat()) {
                button->setDown(false);
                activate(button);
            }
            return true;
        }
        default:
            return false;
    }
}

bool RibbonKeyboard::press(QWidget* widget, QKeyEvent* event)
{
    auto button = qobject_cast<QAbstractButton*>(widget);
    const int key = event->key();
    if (key == Qt::Key_Escape) {
        leave();
        return true;
    }
    if (key == Qt::Key_Tab || key == Qt::Key_Backtab) {
        moveToArea(widget, key == Qt::Key_Tab);
        return true;
    }
    if (opensMenu(event)) {
        if (!button) {
            return false;
        }
        openMenu(button);
        return true;
    }
    if (isActivationKey(key)) {
        if (!button) {
            return false;
        }
        if (!event->isAutoRepeat() && !isChoice(button)) {
            button->setDown(true);
        }
        return true;
    }
    const bool sideways = key == Qt::Key_Left || key == Qt::Key_Right;
    if ((!button && !sideways) || (isChoice(widget) && key != Qt::Key_Up && key != Qt::Key_Down)) {
        return false;
    }
    QWidget* target = nullptr;
    if (key == Qt::Key_Home || key == Qt::Key_End) {
        target = firstOf(areas.value(widget), key == Qt::Key_End);
    }
    else {
        target = neighbor(widget, key);
    }
    if (target) {
        target->setFocus(Qt::TabFocusReason);
    }
    return true;
}

void RibbonKeyboard::activate(QAbstractButton* button)
{
    auto tool = qobject_cast<QToolButton*>(button);
    if (tool && tool->menu() && tool->popupMode() == QToolButton::InstantPopup) {
        openMenu(button);
        return;
    }
    const QPointer<QAbstractButton> guard(button);
    leave();
    if (guard) {
        guard->click();
    }
}

void RibbonKeyboard::openMenu(QAbstractButton* button)
{
    const QPointer<QToolButton> tool(qobject_cast<QToolButton*>(button));
    if (!tool || !tool->menu()) {
        return;
    }
    // The commands in the menu also work on what has the focus.
    leave();
    if (tool) {
        tool->showMenu();
    }
}

void RibbonKeyboard::moveToArea(QWidget* from, bool forward)
{
    QList<int> numbers = areas.values();
    std::sort(numbers.begin(), numbers.end());
    numbers.erase(std::unique(numbers.begin(), numbers.end()), numbers.end());
    if (!forward) {
        std::reverse(numbers.begin(), numbers.end());
    }
    const int own = areas.value(from);
    for (int number : std::as_const(numbers)) {
        if ((forward ? number > own : number < own) && enter(number)) {
            return;
        }
    }
    moveOut(from, forward);
}

// The tools are created as they are needed, so the order in which Qt visits them is of no use
// inside of the ribbon. This finds the first widget that is not a part of it.
void RibbonKeyboard::moveOut(QWidget* from, bool forward)
{
    // On a Mac Tab only visits text fields and lists, unless the user has chosen otherwise.
    const bool all = QGuiApplication::styleHints()->tabFocusBehavior() == Qt::TabFocusAllControls;
    const int needed = all ? Qt::TabFocus : Qt::StrongFocus;
    auto next = [forward](const QWidget* widget) {
        return forward ? widget->nextInFocusChain() : widget->previousInFocusChain();
    };
    for (auto widget = next(from); widget && widget != from; widget = next(widget)) {
        if (!areas.contains(widget) && (widget->focusPolicy() & needed) == needed
            && !widget->focusProxy() && widget->window() == from->window() && isUsable(widget)) {
            widget->setFocus(forward ? Qt::TabFocusReason : Qt::BacktabFocusReason);
            return;
        }
    }
    leave();
}

QWidget* RibbonKeyboard::firstOf(int area, bool last) const
{
    QWidget* found = nullptr;
    auto before = [](const QWidget* first, const QWidget* second) {
        const QRect a = globalRect(first);
        const QRect b = globalRect(second);
        if (a.left() != b.left()) {
            return first->isRightToLeft() ? a.right() > b.right() : a.left() < b.left();
        }
        return a.top() < b.top();
    };
    for (auto it = areas.cbegin(); it != areas.cend(); ++it) {
        if (it.value() == area && isUsable(it.key())
            && (!found || (last ? before(found, it.key()) : before(it.key(), found)))) {
            found = it.key();
        }
    }
    return found;
}

QWidget* RibbonKeyboard::neighbor(const QWidget* from, int key) const
{
    const QRect own = globalRect(from);
    const int area = areas.value(const_cast<QWidget*>(from));
    // Sideways the nearest column counts first, then the nearest row in it. Up and down stay in
    // the column as long as there is something in it. Other areas come last.
    constexpr int slack = 2;
    constexpr int distanceWeight = 4;
    constexpr int penalty = 10000;
    QWidget* found = nullptr;
    int best = std::numeric_limits<int>::max();
    for (auto it = areas.cbegin(); it != areas.cend(); ++it) {
        if (it.key() == from || !isUsable(it.key()) || it.key()->window() != from->window()) {
            continue;
        }
        const QRect other = globalRect(it.key());
        const bool sameArea = it.value() == area;
        int distance = 0;
        int score = 0;
        if (key == Qt::Key_Left || key == Qt::Key_Right) {
            distance = key == Qt::Key_Right ? other.left() - own.right() : own.left() - other.right();
            const int off = std::abs(other.center().y() - own.center().y());
            if (!sameArea && off > own.height() / 2) {
                continue;
            }
            score = distanceWeight * distance + off + (sameArea ? 0 : penalty);
        }
        else {
            distance = key == Qt::Key_Down ? other.top() - own.bottom() : own.top() - other.bottom();
            const int off = gap(own.left(), own.right(), other.left(), other.right());
            score = distance + (off > 0 ? penalty + distanceWeight * off : 0);
        }
        if (distance >= -slack && score < best) {
            best = score;
            found = it.key();
        }
    }
    return found;
}
