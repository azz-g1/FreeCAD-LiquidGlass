// SPDX-License-Identifier: LGPL-2.1-or-later

#include <algorithm>
#include <utility>

#include <QAction>
#include <QDockWidget>
#include <QMainWindow>
#include <QPainter>
#include <QPainterPath>
#include <QScopedValueRollback>
#include <QTabWidget>
#include <QVBoxLayout>

#include "PanelRail.h"

using namespace Gui;

namespace
{

/// The panels of the side bar, from top to bottom and from left to right.
const QStringList& panelNames()
{
    static const QStringList names {
        QStringLiteral("Model"),
        QStringLiteral("Tree view"),
        QStringLiteral("Tasks"),
        QStringLiteral("Property view"),
    };
    return names;
}

/// The tabs for the properties of the view and of the data, inside of \a panel.
QTabWidget* propertyTabs(const QDockWidget* panel)
{
    return panel->findChild<QTabWidget*>(QStringLiteral("propertyTab"));
}

/// True if the user can see \a panel. Those behind another one are parked outside of the window.
bool isInFront(const QDockWidget* panel)
{
    return !panel->isHidden() && panel->geometry().right() >= 0;
}

}  // namespace

RailButton::RailButton(Sign sign, QWidget* parent)
    : QToolButton(parent)
    , sign(sign)
{
    setFocusPolicy(Qt::TabFocus);
}

QSize RailButton::sizeHint() const
{
    constexpr int side = 32;
    return {side, side};
}

void RailButton::paintEvent(QPaintEvent* event)
{
    QToolButton::paintEvent(event);

    // All signs are drawn on a field of 20 x 20.
    constexpr qreal field = 20;
    QPainter painter(this);
    painter.setRenderHint(QPainter::Antialiasing);
    painter.translate((width() - field) / 2, (height() - field) / 2);
    const QColor color = palette().color(QPalette::ButtonText);
    painter.setPen(QPen(color, 1.5, Qt::SolidLine, Qt::RoundCap, Qt::RoundJoin));

    // NOLINTBEGIN(readability-magic-numbers)
    switch (sign) {
        case Sign::Model:
            // A tree with two branches
            painter.drawRoundedRect(QRectF(2.5, 2.5, 6, 5), 1.5, 1.5);
            painter.drawPolyline(QPolygonF({{5.5, 7.5}, {5.5, 15.5}, {10.5, 15.5}}));
            painter.drawLine(QPointF(5.5, 10), QPointF(10.5, 10));
            painter.drawRoundedRect(QRectF(11, 7.75, 6.5, 4.5), 1.5, 1.5);
            painter.drawRoundedRect(QRectF(11, 13.5, 6.5, 4.5), 1.5, 1.5);
            break;
        case Sign::Tasks:
            // Two ticked lines
            painter.drawPolyline(QPolygonF({{2.5, 6}, {4.5, 8}, {8, 4}}));
            painter.drawPolyline(QPolygonF({{2.5, 14}, {4.5, 16}, {8, 12}}));
            painter.drawLine(QPointF(11.5, 6), QPointF(17.5, 6));
            painter.drawLine(QPointF(11.5, 14), QPointF(17.5, 14));
            break;
        case Sign::View: {
            // An eye
            QPainterPath eye(QPointF(1.75, 10));
            eye.quadTo(QPointF(10, -0.5), QPointF(18.25, 10));
            eye.quadTo(QPointF(10, 20.5), QPointF(1.75, 10));
            painter.drawPath(eye);
            painter.drawEllipse(QPointF(10, 10), 2.5, 2.5);
            break;
        }
        case Sign::Data:
            // A table of names and values
            painter.drawRoundedRect(QRectF(2.5, 3, 15, 14), 2.5, 2.5);
            painter.drawLine(QPointF(8.5, 3), QPointF(8.5, 17));
            painter.drawLine(QPointF(2.5, 7.75), QPointF(17.5, 7.75));
            painter.drawLine(QPointF(2.5, 12.25), QPointF(17.5, 12.25));
            break;
    }
    // NOLINTEND(readability-magic-numbers)
}

// ----------------------------------------------------------------------------

PanelRail::PanelRail(QMainWindow* window)
    : QWidget(window)
    , window(window)
    , showAll(new QToolButton(this))
    , model(new RailButton(RailButton::Sign::Model, this))
    , tasks(new RailButton(RailButton::Sign::Tasks, this))
    , view(new RailButton(RailButton::Sign::View, this))
    , data(new RailButton(RailButton::Sign::Data, this))
{
    setObjectName(QStringLiteral("panelRail"));
    hide();

    // The style sheet gives this its icon.
    showAll->setObjectName(QStringLiteral("railShow"));
    showAll->setProperty("windowButton", QStringLiteral("show"));
    showAll->setFixedSize(20, 20);
    showAll->setFocusPolicy(Qt::TabFocus);
    showAll->setToolTip(tr("Show the side bar"));
    showAll->setAccessibleName(showAll->toolTip());

    auto column = new QVBoxLayout(this);
    column->setContentsMargins(0, 10, 0, 10);
    column->setSpacing(6);
    column->addWidget(showAll, 0, Qt::AlignHCenter);
    column->addSpacing(4);
    for (auto button : {model, tasks, view, data}) {
        column->addWidget(button, 0, Qt::AlignHCenter);
    }
    column->addStretch(1);

    model->setObjectName(QStringLiteral("railModel"));
    tasks->setObjectName(QStringLiteral("railTasks"));
    view->setObjectName(QStringLiteral("railView"));
    data->setObjectName(QStringLiteral("railData"));

    connect(showAll, &QToolButton::clicked, this, [this]() { showPanels(); });
    connect(model, &QToolButton::clicked, this, [this]() {
        for (auto panel : panels()) {
            if (panel->isHidden() && panel->objectName() != QLatin1String("Tasks")
                && panel->objectName() != QLatin1String("Property view")) {
                showPanels(panel);
                return;
            }
        }
    });
    connect(tasks, &QToolButton::clicked, this, [this]() {
        showPanels(this->window->findChild<QDockWidget*>(QStringLiteral("Tasks"), Qt::FindDirectChildrenOnly));
    });
    connect(view, &QToolButton::clicked, this, [this]() { showProperties(0); });
    connect(data, &QToolButton::clicked, this, [this]() { showProperties(1); });
}

bool PanelRail::holds(const QDockWidget* panel)
{
    return panelNames().contains(panel->objectName());
}

QList<QDockWidget*> PanelRail::panels() const
{
    QList<QDockWidget*> found;
    for (const auto& name : panelNames()) {
        if (auto panel = window->findChild<QDockWidget*>(name)) {
            found << panel;
        }
    }
    return found;
}

void PanelRail::setShown(QDockWidget* panel, bool on)
{
    if (panel->isHidden() != on) {
        return;
    }
    // This action also remembers the choice for the next start. It is disabled while the panel
    // must not be closed for good, but it can always be brought back from here.
    auto action = panel->toggleViewAction();
    const bool enabled = action->isEnabled();
    action->setEnabled(true);
    action->trigger();
    action->setEnabled(enabled);
    if (panel->isHidden() == on) {
        panel->setVisible(on);
    }
}

void PanelRail::arrange(QDockWidget* front)
{
    // The main window does not tell where a hidden panel is. It gets its place when it appears.
    auto all = panels();
    all.removeIf([](auto panel) { return panel->isHidden(); });
    if (all.isEmpty()) {
        return;
    }
    auto isHome = [this](QDockWidget* panel) {
        return panel->parentWidget() == window && !panel->isFloating()
            && window->dockWidgetArea(panel) == Qt::LeftDockWidgetArea;
    };
    auto bringHome = [this](QDockWidget* panel) {
        if (panel->isFloating()) {
            panel->setFloating(false);
        }
        window->addDockWidget(Qt::LeftDockWidgetArea, panel);
    };
    const auto first = all.constFirst();
    for (auto panel : std::as_const(all)) {
        if (!front && isInFront(panel) && isHome(panel)) {
            front = panel;
        }
    }
    bool moved = false;
    if (!isHome(first)) {
        bringHome(first);
        moved = true;
    }
    for (auto panel : all.sliced(1)) {
        // This one lies below the others, which share one place.
        const bool below = panel->objectName() == QLatin1String("Property view");
        const bool shared = window->tabifiedDockWidgets(first).contains(panel);
        if (isHome(panel) && shared != below && !(below && moved)) {
            continue;
        }
        bringHome(panel);
        if (!below) {
            window->tabifyDockWidget(first, panel);
        }
        moved = true;
    }
    if (moved) {
        (front ? front : first)->raise();
    }
}

void PanelRail::hidePanels()
{
    {
        const QScopedValueRollback guard(changing, true);
        const auto all = panels();
        for (auto panel : all) {
            if (isInFront(panel) && panel->objectName() != QLatin1String("Property view")) {
                front = panel;
            }
        }
        for (auto panel : all) {
            setShown(panel, false);
        }
    }
    refresh();
}

void PanelRail::showPanels(QDockWidget* first)
{
    {
        const QScopedValueRollback guard(changing, true);
        const auto all = panels();
        if (!first) {
            first = front ? front.data() : all.value(0);
        }
        // The panel that appears first stays before the others.
        if (first) {
            setShown(first, true);
        }
        for (auto panel : all) {
            setShown(panel, true);
        }
        if (first) {
            first->raise();
        }
        arrange(first);
        // Or else this would look like a panel that something else has opened.
        needed = false;
    }
    refresh();
}

void PanelRail::showProperties(int index)
{
    const auto all = panels();
    for (auto panel : all) {
        auto tabs = panel->isHidden() ? propertyTabs(panel) : nullptr;
        if (tabs) {
            tabs->setCurrentIndex(index);
            showPanels(panel);
            return;
        }
    }
}

void PanelRail::refresh()
{
    if (changing) {
        return;
    }
    {
        const QScopedValueRollback guard(changing, true);
        arrange();
    }
    const auto all = panels();
    const auto shown = std::find_if(all.begin(), all.end(), [](auto panel) {
        return !panel->isHidden();
    });
    const bool someHidden = std::any_of(all.begin(), all.end(), [](auto panel) {
        return panel->isHidden();
    });
    if (needed && shown != all.end() && someHidden) {
        // Something else has opened a panel, as a command does with its task. The hidden ones come
        // along, or else there would be no way to reach them.
        showPanels(*shown);
        return;
    }
    needed = !all.isEmpty() && shown == all.end();

    QDockWidget* tree = nullptr;
    QDockWidget* task = nullptr;
    QTabWidget* tabs = nullptr;
    for (auto panel : all) {
        if (!panel->isHidden()) {
            continue;
        }
        if (panel->objectName() == QLatin1String("Tasks")) {
            task = panel;
        }
        else if (panel->objectName() != QLatin1String("Property view")) {
            tree = panel;
        }
        if (!tabs) {
            tabs = propertyTabs(panel);
        }
    }
    auto offer = [](RailButton* button, bool on, const QString& text) {
        if (on && button->toolTip() != text) {
            button->setToolTip(text);
            button->setAccessibleName(text);
        }
        if (button->isHidden() == on) {
            button->setVisible(on);
        }
    };
    offer(model, tree, tree ? tree->windowTitle() : QString());
    offer(tasks, task, task ? task->windowTitle() : QString());
    offer(view, tabs, tabs ? tabs->tabText(0) : QString());
    offer(data, tabs, tabs ? tabs->tabText(1) : QString());
}

#include "moc_PanelRail.cpp"
