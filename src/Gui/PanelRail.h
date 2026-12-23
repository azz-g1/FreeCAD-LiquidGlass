// SPDX-License-Identifier: LGPL-2.1-or-later

#pragma once

#include <QList>
#include <QPointer>
#include <QToolButton>
#include <QWidget>

#include <FCGlobal.h>

class QDockWidget;
class QMainWindow;
class QTabWidget;
class QVBoxLayout;

namespace Gui
{

/** Button of the rail that draws a sign in the color of the text. */
class GuiExport RailButton: public QToolButton
{
    Q_OBJECT

public:
    enum class Sign
    {
        Model,
        Tasks,
        View,
        Data
    };

    RailButton(Sign sign, QWidget* parent);

    QSize sizeHint() const override;

protected:
    void paintEvent(QPaintEvent* event) override;

private:
    Sign sign;
};

/** The narrow box that takes the place of the side bar at the left edge while it is hidden.
 *
 * The side bar consists of the panels that work with the model. They have fixed places: the tree and
 * the tasks share the upper one, with the view and data properties below the tree. The rail has a
 * button for each one that is hidden, and one to show them all.
 */
class GuiExport PanelRail: public QWidget
{
    Q_OBJECT

public:
    /// How much space the rail takes away from the documents
    static constexpr int railWidth = 48;

    explicit PanelRail(QMainWindow* window);

    /// True for the panels that belong to the side bar.
    static bool holds(const QDockWidget* panel);
    /// Hides the panels of the side bar. The rail appears instead.
    void hidePanels();
    /// Shows the panels of the side bar, with \a front before the others.
    void showPanels(QDockWidget* front = nullptr);

    /// Follows the panels: keeps them in their places, and decides whether the rail is shown and
    /// which buttons it has.
    void refresh();
    /// True if the rail takes the place of the side bar.
    bool isNeeded() const
    {
        return needed;
    }

private:
    QList<QDockWidget*> panels() const;
    void setShown(QDockWidget* panel, bool on);
    /// Puts the panels that are shown into their places. If one was elsewhere, \a front comes before
    /// the others then, or else the one that was there already.
    void arrange(QDockWidget* front = nullptr);
    void showProperties(int index);

    QMainWindow* window;
    QToolButton* showAll;
    RailButton* model;
    RailButton* tasks;
    RailButton* view;
    RailButton* data;
    QPointer<QDockWidget> front;
    bool needed = false;
    bool changing = false;
};

}  // namespace Gui
