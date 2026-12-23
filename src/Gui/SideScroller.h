// SPDX-License-Identifier: LGPL-2.1-or-later

#pragma once

#include <QScrollArea>

#include <FCGlobal.h>

class QPropertyAnimation;
class QTimer;
class QToolButton;

namespace Gui
{

/** Moves a row of tools or tabs sideways if there is too little space for it. Buttons at both ends
 * exist only while there is more to see on their side.
 */
class GuiExport SideScroller: public QScrollArea
{
    Q_OBJECT

public:
    explicit SideScroller(const QString& toolTip, QWidget* parent = nullptr);

    void setScrolling(bool on);
    /// Scrolls by whole items of this width. The buttons get a place of their own then, as
    /// they would hide a large part of the items otherwise.
    void setItemWidth(int width);
    /// The width both buttons take beside the items.
    static int buttonSpace();
    void rewind();
    /// Scrolls until the range is in sight.
    void showRange(int left, int right);

    QSize sizeHint() const override;
    QSize minimumSizeHint() const override;
    bool eventFilter(QObject* object, QEvent* event) override;

protected:
    void resizeEvent(QResizeEvent* event) override;
    void wheelEvent(QWheelEvent* event) override;

private:
    QToolButton* createButton(const QString& name, const QString& toolTip, int direction);
    void scrollTo(int value);
    void updateButtons();

    QPropertyAnimation* animation;
    QTimer* settle;
    QToolButton* back = nullptr;
    QToolButton* forward = nullptr;
    int itemWidth = 0;
    bool scrolling = false;
};

}  // namespace Gui
