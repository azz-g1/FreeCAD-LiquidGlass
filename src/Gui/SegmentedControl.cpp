// SPDX-License-Identifier: LGPL-2.1-or-later

#include <algorithm>

#include <QAction>
#include <QDockWidget>
#include <QHBoxLayout>
#include <QLabel>
#include <QMainWindow>
#include <QSignalBlocker>
#include <QToolButton>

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
        button->setFocusPolicy(Qt::NoFocus);
        button->setToolButtonStyle(Qt::ToolButtonTextBesideIcon);
        button->setSizePolicy(QSizePolicy::MinimumExpanding, QSizePolicy::Fixed);
        buttons.addButton(button, count());
        row->addWidget(button);
        button->show();
    }
    for (int i = 0; i < texts.size(); ++i) {
        setText(i, texts[i]);
    }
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

}  // namespace

PanelHeader::PanelHeader(QDockWidget* panel)
    : QWidget(panel)
    , panel(panel)
    , segments(new SegmentedControl(this))
    , title(new QLabel(this))
    , detach(new QToolButton(this))
    , close(new QToolButton(this))
    , creationNumber(panelCount++)
{
    auto row = new QHBoxLayout(this);
    row->setContentsMargins(10, 9, 10, 5);
    row->setSpacing(6);
    row->addWidget(segments, 1);
    row->addWidget(title, 1);
    row->addWidget(detach);
    row->addWidget(close);

    // The style sheet gives these their icons.
    detach->setObjectName(QStringLiteral("panelDetach"));
    detach->setToolTip(tr("Detach or attach this panel"));
    close->setObjectName(QStringLiteral("panelClose"));
    close->setToolTip(tr("Close this panel"));
    for (auto button : {detach, close}) {
        button->setFocusPolicy(Qt::NoFocus);
        button->setFixedSize(20, 20);
    }

    connect(detach, &QToolButton::clicked, panel, [panel]() {
        panel->setFloating(!panel->isFloating());
        panel->raise();
    });
    connect(panel->toggleViewAction(), &QAction::triggered, panel, [panel](bool shown) {
        if (shown) {
            // Not behind the panels it shares its place with.
            panel->raise();
        }
    });
    // The toggle action also remembers that the user closed the panel.
    connect(close, &QToolButton::clicked, panel, [panel]() { panel->toggleViewAction()->trigger(); });
    connect(segments, &SegmentedControl::activated, this, [this](int index) {
        if (index >= 0 && index < group.size() && group[index] != this->panel) {
            group[index]->raise();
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
    title->setVisible(!shared);
    detach->setVisible(panel->features().testFlag(QDockWidget::DockWidgetFloatable));
    close->setVisible(panel->features().testFlag(QDockWidget::DockWidgetClosable));
}
