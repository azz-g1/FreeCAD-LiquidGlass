// SPDX-License-Identifier: LGPL-2.1-or-later

#pragma once

#include <QFrame>
#include <QList>
#include <QPointer>

#include <FCGlobal.h>

class QLabel;
class QMdiArea;
class QStatusBar;
class QTabBar;
class QToolButton;

namespace Gui
{

class SideScroller;

/** The tabs of the open documents as a box at the left end of the status bar. The start page has a
 * fixed place there, beside two documents. Any others are reached by scrolling, and a number at the
 * end tells how many documents there are.
 *
 * QMdiArea insists on having its tab bar as a child, so that one stays hidden and this one shows
 * the same tabs.
 */
class GuiExport DocumentTabs: public QFrame
{
    Q_OBJECT

public:
    DocumentTabs(QMdiArea* mdiArea, QStatusBar* bar);

    bool eventFilter(QObject* object, QEvent* event) override;

private:
    void scheduleSync();
    void sync();
    void showStart();
    void showDocument(int index);
    /// Puts the box into the status bar and keeps everything else clear of it.
    void place();

    QPointer<QMdiArea> mdiArea;
    QPointer<QTabBar> source;
    QStatusBar* bar;
    QToolButton* start;
    SideScroller* scroller;
    QTabBar* tabs;
    QLabel* total;
    /// The indices of the documents and the start page in the tab bar of the MDI area
    QList<int> documents;
    int startIndex = -1;
    int shownIndex = -1;
    bool syncPending = false;
};

}  // namespace Gui
