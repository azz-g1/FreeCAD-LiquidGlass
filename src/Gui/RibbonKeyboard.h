// SPDX-License-Identifier: LGPL-2.1-or-later

#pragma once

#include <functional>

#include <QHash>
#include <QObject>
#include <QPointer>

#include <FCGlobal.h>

class QAbstractButton;
class QKeyEvent;
class QWidget;

namespace Gui
{

/** Makes the tools of the ribbon usable with the keyboard.
 *
 * The tools are in areas. Tab moves from area to area and then out of the ribbon, the arrow keys
 * move between the tools, and Space or Return uses one. The focus then goes back to where it came
 * from, usually the 3D view, as many commands work on what has the focus. Escape goes back without
 * using a tool. The mouse never moves the focus here.
 */
class GuiExport RibbonKeyboard: public QObject
{
    Q_OBJECT

public:
    explicit RibbonKeyboard(QObject* parent = nullptr);

    /// Lets the keyboard reach \a widget. Tab visits the areas in the order of their numbers.
    void add(QWidget* widget, int area);
    /// Called to give the focus away if the widget that had it before is gone.
    void setFallback(std::function<void()> function);

    /// The widget of the ribbon that has the focus, or null.
    QWidget* focused() const;
    /// Moves the focus into an area, to the tool that had it last or to the first one.
    bool enter(int area);
    /// Gives the focus back to the widget that had it before the ribbon.
    void leave();

    bool eventFilter(QObject* object, QEvent* event) override;

Q_SIGNALS:
    /// A tool got the focus.
    void focusMoved(QWidget* widget);

private:
    void focusChanged(QWidget* old, QWidget* now);
    bool press(QWidget* widget, QKeyEvent* event);
    void activate(QAbstractButton* button);
    void openMenu(QAbstractButton* button);
    void moveToArea(QWidget* from, bool forward);
    void moveOut(QWidget* from, bool forward);
    QWidget* firstOf(int area, bool last = false) const;
    QWidget* neighbor(const QWidget* from, int key) const;

    QHash<QWidget*, int> areas;
    QHash<int, QPointer<QWidget>> recent;
    QPointer<QWidget> previous;
    std::function<void()> fallback;
};

}  // namespace Gui
