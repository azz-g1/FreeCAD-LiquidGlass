// SPDX-License-Identifier: LGPL-2.1-or-later

#pragma once

#include <QButtonGroup>
#include <QFrame>
#include <QStringList>

#include <FCGlobal.h>

class QDockWidget;
class QHBoxLayout;
class QKeyEvent;
class QLabel;
class QToolButton;

namespace Gui
{

/** A row of mutually exclusive choices in one rounded box, used instead of tabs. */
class GuiExport SegmentedControl: public QFrame
{
    Q_OBJECT

public:
    explicit SegmentedControl(QWidget* parent = nullptr);

    void setSegments(const QStringList& texts);
    void setText(int index, const QString& text);
    void setIcon(int index, const QIcon& icon);
    int count() const;
    int currentIndex() const;
    /// Selects a segment without emitting activated().
    void setCurrentIndex(int index);
    /// Decides whether Tab stops at the selected segment. It does by default.
    void setKeyboardReachable(bool on);
    /// Gives the focus of the keyboard to the selected segment.
    void focusCurrent();

    bool eventFilter(QObject* object, QEvent* event) override;

Q_SIGNALS:
    /// The user picked a segment.
    void activated(int index);

private:
    void updateFocusPolicies();
    bool pressKey(QKeyEvent* event);

    QButtonGroup buttons;
    QHBoxLayout* row;
    bool reachable = true;
};

/** Title bar of a glass panel. Panels that share a place are offered as segments, in one row with
 * the button to close the panel, or to hide the side bar.
 */
class GuiExport PanelHeader: public QWidget
{
    Q_OBJECT

public:
    explicit PanelHeader(QDockWidget* panel);

    /// Shows which panels share the place of this one.
    void refresh();
    /// Counts the panels in the order they were created.
    int number() const
    {
        return creationNumber;
    }

Q_SIGNALS:
    /// The user wants to have the side bar out of the way.
    void putAway();

private:
    QDockWidget* panel;
    SegmentedControl* segments;
    QLabel* title;
    QToolButton* close;
    int creationNumber;
    QList<QDockWidget*> group;
};

}  // namespace Gui
