// SPDX-License-Identifier: LGPL-2.1-or-later

#include <algorithm>

#include <QAction>
#include <QApplication>
#include <QDockWidget>
#include <QHBoxLayout>
#include <QKeyEvent>
#include <QLabel>
#include <QMainWindow>
#include <QPointer>
#include <QSignalBlocker>
#include <QStyle>
#include <QToolButton>

#include <Base/UnhandledException.h>

#include "PanelRail.h"
#include "SegmentedControl.h"

using namespace Gui;

SegmentedControl::SegmentedControl(QWidget* parent)
    : QFrame(parent)
    , row(new QHBoxLayout(this))
{
    row->setContentsMargins(2, 2, 2, 2);
    row->setSpacing(2);
    buttons.setExclusive(true);
    connect(&buttons, &QButtonGroup::idClicked, this, &SegmentedControl::activated);
    connect(&buttons, &QButtonGroup::idToggled, this, &SegmentedControl::updateFocusPolicies);
}

void SegmentedControl::setSegments(const QStringList& texts)
{
    while (count() > texts.size()) {
        auto button = buttons.button(count() - 1);
        buttons.removeButton(button);
        button->hide();
        button->deleteLater();
    }
    while (count() < texts.size()) {
        auto button = new QToolButton(this);
        button->setCheckable(true);
        button->installEventFilter(this);
        button->setToolButtonStyle(Qt::ToolButtonTextBesideIcon);
        button->setSizePolicy(QSizePolicy::MinimumExpanding, QSizePolicy::Fixed);
        buttons.addButton(button, count());
        row->addWidget(button);
        button->show();
    }
    for (int i = 0; i < texts.size(); ++i) {
        setText(i, texts[i]);
    }
    updateFocusPolicies();
}

void SegmentedControl::setText(int index, const QString& text)
{
    if (auto button = buttons.button(index); button && button->text() != text) {
        button->setText(text);
    }
}

void SegmentedControl::setIcon(int index, const QIcon& icon)
{
    if (auto button = buttons.button(index)) {
        button->setIcon(icon);
    }
}

int SegmentedControl::count() const
{
    return static_cast<int>(buttons.buttons().size());
}

int SegmentedControl::currentIndex() const
{
    return buttons.checkedId();
}

void SegmentedControl::setCurrentIndex(int index)
{
    if (auto button = buttons.button(index); button && !button->isChecked()) {
        button->setChecked(true);
    }
}

void SegmentedControl::setKeyboardReachable(bool on)
{
    if (reachable != on) {
        reachable = on;
        updateFocusPolicies();
    }
}

void SegmentedControl::focusCurrent()
{
    if (auto button = buttons.checkedButton()) {
        button->setFocus(Qt::TabFocusReason);
    }
}

// Like the tabs of a tab bar, the segments are one stop for Tab. None of them gets the focus by a
// click, so that it stays in the 3D view.
void SegmentedControl::updateFocusPolicies()
{
    const auto all = buttons.buttons();
    for (auto button : all) {
        button->setFocusPolicy(reachable && button->isChecked() ? Qt::TabFocus : Qt::NoFocus);
    }
}

bool SegmentedControl::eventFilter(QObject* object, QEvent* event)
try {
    if (event->type() == QEvent::ShortcutOverride || event->type() == QEvent::KeyPress) {
        auto key = static_cast<QKeyEvent*>(event);
        // The arrow keys of a Mac count as keys of the number pad.
        if ((key->modifiers() & ~Qt::KeypadModifier) == Qt::NoModifier) {
            switch (key->key()) {
                case Qt::Key_Left:
                case Qt::Key_Right:
                case Qt::Key_Home:
                case Qt::Key_End:
                case Qt::Key_Space:
                    // Space is the shortcut of a command otherwise.
                    if (event->type() == QEvent::ShortcutOverride) {
                        event->accept();
                        return true;
                    }
                    return pressKey(key);
                default:
                    break;
            }
        }
    }
    return QFrame::eventFilter(object, event);
}
catch (...) {
    Base::reportUnhandledException();
    return false;
}

bool SegmentedControl::pressKey(QKeyEvent* event)
{
    const int last = count() - 1;
    int index = currentIndex();
    switch (event->key()) {
        case Qt::Key_Left:
            index += isRightToLeft() ? 1 : -1;
            break;
        case Qt::Key_Right:
            index += isRightToLeft() ? -1 : 1;
            break;
        case Qt::Key_Home:
            index = 0;
            break;
        case Qt::Key_End:
            index = last;
            break;
        default:
            // The segment that has the focus is selected already.
            return true;
    }
    index = std::clamp(index, 0, std::max(last, 0));
    if (auto button = buttons.button(index); button && index != currentIndex()) {
        button->setFocus(Qt::TabFocusReason);
        button->click();
    }
    return true;
}

// ----------------------------------------------------------------------------

namespace
{

/// The place of a panel among those it shares its place with. The main window cannot tell:
/// it reorders its children whenever one of them is raised.
int placeOf(const QDockWidget* panel)
{
    static const QStringList known {
        QStringLiteral("Model"),
        QStringLiteral("Tree view"),
        QStringLiteral("Tasks"),
        QStringLiteral("Property view"),
        QStringLiteral("Report view"),
        QStringLiteral("Python console"),
    };
    const auto place = known.indexOf(panel->objectName());
    if (place >= 0) {
        return static_cast<int>(place);
    }
    const auto header = qobject_cast<const PanelHeader*>(panel->titleBarWidget());
    return static_cast<int>(known.size()) + (header ? header->number() : 0);
}

int panelCount = 0;

/// Sets a property that the style sheet looks at.
void setStyleProperty(QWidget* widget, const char* name, const QVariant& value)
{
    if (widget->property(name) != value) {
        widget->setProperty(name, value);
        widget->style()->unpolish(widget);
        widget->style()->polish(widget);
        widget->update();
    }
}

}  // namespace

PanelHeader::PanelHeader(QDockWidget* panel)
    : QWidget(panel)
    , panel(panel)
    , segments(new SegmentedControl(this))
    , title(new QLabel(this))
    , close(new QToolButton(this))
    , creationNumber(panelCount++)
{
    auto row = new QHBoxLayout(this);
    row->setContentsMargins(10, 9, 10, 5);
    row->setSpacing(6);
    row->addWidget(segments, 1);
    row->addWidget(title, 1);
    row->addWidget(close);

    // The style sheet gives this its icon.
    close->setObjectName(QStringLiteral("panelClose"));
    close->setFocusPolicy(Qt::NoFocus);
    close->setFixedSize(20, 20);

    connect(panel->toggleViewAction(), &QAction::triggered, panel, [panel](bool shown) {
        if (shown) {
            // Not behind the panels it shares its place with.
            panel->raise();
        }
    });
    // The toggle action also remembers that the user closed the panel.
    connect(close, &QToolButton::clicked, panel, [this, panel]() {
        if (PanelRail::holds(panel)) {
            Q_EMIT putAway();
        }
        else {
            panel->toggleViewAction()->trigger();
        }
    });
    connect(segments, &SegmentedControl::activated, this, [this](int index) {
        if (index >= 0 && index < group.size() && group[index] != this->panel) {
            const QPointer<QDockWidget> other = group[index];
            const bool focused = segments->isAncestorOf(QApplication::focusWidget());
            other->raise();
            auto header = other ? qobject_cast<PanelHeader*>(other->titleBarWidget()) : nullptr;
            if (focused && header) {
                // The other panel has a header of its own, so the focus has to go along.
                header->refresh();
                header->segments->focusCurrent();
            }
        }
        // This header stays with its own panel.
        segments->setCurrentIndex(static_cast<int>(group.indexOf(this->panel)));
    });
    refresh();
}

void PanelHeader::refresh()
{
    group.clear();
    auto window = qobject_cast<QMainWindow*>(panel->parentWidget());
    if (window && !panel->isFloating()) {
        const auto tabbed = window->tabifiedDockWidgets(panel);
        // Every header of the group has to list the panels in the same order.
        const auto all = window->findChildren<QDockWidget*>(Qt::FindDirectChildrenOnly);
        for (auto other : all) {
            if (other == panel || (tabbed.contains(other) && !other->isHidden())) {
                group << other;
            }
        }
        std::stable_sort(group.begin(), group.end(), [](auto first, auto second) {
            return placeOf(first) < placeOf(second);
        });
    }

    const bool shared = group.size() > 1;
    if (shared) {
        QStringList texts;
        for (auto other : std::as_const(group)) {
            texts << other->windowTitle();
        }
        segments->setSegments(texts);
        segments->setCurrentIndex(static_cast<int>(group.indexOf(panel)));
    }
    title->setText(panel->windowTitle());
    segments->setVisible(shared);
    // Panels behind others are not hidden, but parked outside of the window.
    segments->setKeyboardReachable(panel->geometry().right() >= 0);
    title->setVisible(!shared);
    // The panels of the side bar do not close. They only leave their buttons on the rail.
    const bool sideBar = PanelRail::holds(panel);
    setStyleProperty(
        close,
        "windowButton",
        sideBar ? QStringLiteral("hide") : QStringLiteral("close")
    );
    close->setToolTip(sideBar ? tr("Hide the side bar") : tr("Close this panel"));
    close->setAccessibleName(close->toolTip());
    close->setVisible(sideBar || panel->features().testFlag(QDockWidget::DockWidgetClosable));
}
