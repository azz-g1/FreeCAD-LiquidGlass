// SPDX-License-Identifier: LGPL-2.1-or-later

#include <algorithm>

#include <QContextMenuEvent>
#include <QCoreApplication>
#include <QEvent>
#include <QHBoxLayout>
#include <QLabel>
#include <QMdiArea>
#include <QMdiSubWindow>
#include <QMouseEvent>
#include <QSignalBlocker>
#include <QStatusBar>
#include <QStyle>
#include <QTabBar>
#include <QTimer>
#include <QToolButton>

#include <Base/UnhandledException.h>

#include "Application.h"
#include "Command.h"
#include "DocumentTabs.h"
#include "GlassChrome.h"
#include "SideScroller.h"

using namespace Gui;

namespace
{

constexpr int visibleDocuments = 2;
constexpr int minTabWidth = 110;
constexpr int maxTabWidth = 190;
constexpr int barMargin = 3;

/// All tabs have the same width, so that a certain number of them is in sight.
class EqualTabBar: public QTabBar
{
public:
    using QTabBar::QTabBar;

    int tabWidth() const
    {
        int width = minTabWidth;
        for (int i = 0; i < count(); ++i) {
            width = std::max(width, QTabBar::tabSizeHint(i).width());
        }
        return std::min(width, maxTabWidth);
    }

protected:
    QSize tabSizeHint(int index) const override
    {
        return {tabWidth(), QTabBar::tabSizeHint(index).height()};
    }

    QSize minimumTabSizeHint(int index) const override
    {
        return tabSizeHint(index);
    }
};

bool isStartPage(const QMdiSubWindow* subWindow)
{
    return subWindow->widget() && subWindow->widget()->objectName() == QLatin1String("StartView");
}

}  // namespace

DocumentTabs::DocumentTabs(QMdiArea* mdiArea, QStatusBar* bar)
    : QFrame(bar)
    , mdiArea(mdiArea)
    , source(mdiArea->findChild<QTabBar*>())
    , bar(bar)
    , start(new QToolButton(this))
    , scroller(new SideScroller(tr("More documents"), this))
    , tabs(new EqualTabBar)
    , total(new QLabel(this))
{
    // The style sheet gives the box its look.
    setObjectName(QStringLiteral("documentTabs"));
    auto row = new QHBoxLayout(this);
    row->setContentsMargins(2, 2, 2, 2);
    row->setSpacing(2);
    row->addWidget(start);
    row->addWidget(scroller);
    row->addWidget(total);

    start->setObjectName(QStringLiteral("startTab"));
    start->setCheckable(true);
    start->setAutoRaise(true);
    start->setFocusPolicy(Qt::NoFocus);
    start->setSizePolicy(QSizePolicy::Fixed, QSizePolicy::Expanding);
    connect(start, &QToolButton::clicked, this, &DocumentTabs::showStart);

    total->setObjectName(QStringLiteral("documentCount"));
    total->setAlignment(Qt::AlignCenter);
    total->hide();

    tabs->setDrawBase(false);
    tabs->setExpanding(false);
    tabs->setMovable(true);
    tabs->setTabsClosable(true);
    tabs->setUsesScrollButtons(false);
    tabs->setElideMode(Qt::ElideMiddle);
    tabs->setFocusPolicy(Qt::NoFocus);
    tabs->installEventFilter(this);
    scroller->setWidget(tabs);
    tabs->setAutoFillBackground(false);

    if (source) {
        source->hide();
        connect(tabs, &QTabBar::currentChanged, this, &DocumentTabs::showDocument);
        // While the start page is shown, the tab bar still has a current tab.
        connect(tabs, &QTabBar::tabBarClicked, this, &DocumentTabs::showDocument);
        connect(tabs, &QTabBar::tabMoved, this, [this](int from, int to) {
            if (from < documents.size() && to < documents.size()) {
                source->moveTab(documents[from], documents[to]);
            }
        });
        connect(tabs, &QTabBar::tabCloseRequested, this, [this](int index) {
            if (index >= 0 && index < documents.size()) {
                Q_EMIT source->tabCloseRequested(documents[index]);
            }
        });
        connect(source, &QTabBar::currentChanged, this, &DocumentTabs::scheduleSync);
        connect(source, &QTabBar::tabMoved, this, &DocumentTabs::scheduleSync);
    }
    connect(mdiArea, &QMdiArea::subWindowActivated, this, &DocumentTabs::scheduleSync);
    // The sub-windows are children of the viewport.
    mdiArea->viewport()->installEventFilter(this);
    bar->installEventFilter(this);
    sync();
}

void DocumentTabs::scheduleSync()
{
    // A hidden tab bar does not tell when its texts change, but its windows do. Wait until
    // it has seen the same event.
    if (!syncPending) {
        syncPending = true;
        QTimer::singleShot(0, this, &DocumentTabs::sync);
    }
}

void DocumentTabs::showStart()
{
    if (startIndex >= 0 && source) {
        source->setCurrentIndex(startIndex);
    }
    else {
        Application::Instance->commandManager().runCommandByName("Start_Start");
    }
    // Clicking the current one must not switch it off.
    scheduleSync();
}

void DocumentTabs::showDocument(int index)
{
    if (source && index >= 0 && index < documents.size()) {
        source->setCurrentIndex(documents[index]);
        scheduleSync();
    }
}

void DocumentTabs::sync()
{
    syncPending = false;
    if (!source || !mdiArea) {
        return;
    }

    const auto subWindows = mdiArea->subWindowList();
    documents.clear();
    startIndex = -1;
    for (int i = 0; i < std::min<int>(source->count(), subWindows.size()); ++i) {
        if (isStartPage(subWindows[i])) {
            startIndex = i;
        }
        else {
            documents << i;
        }
        subWindows[i]->removeEventFilter(this);
        subWindows[i]->installEventFilter(this);
    }

    const int count = static_cast<int>(documents.size());
    const int current = static_cast<int>(documents.indexOf(source->currentIndex()));
    {
        const QSignalBlocker blocker(tabs);
        while (tabs->count() > count) {
            tabs->removeTab(tabs->count() - 1);
        }
        while (tabs->count() < count) {
            tabs->addTab(QString());
        }
        for (int i = 0; i < count; ++i) {
            const QString text = source->tabText(documents[i]);
            const QIcon icon = source->tabIcon(documents[i]);
            if (tabs->tabText(i) != text) {
                tabs->setTabText(i, text);
            }
            if (tabs->tabIcon(i).cacheKey() != icon.cacheKey()) {
                tabs->setTabIcon(i, icon);
            }
            // Long names may be cut off.
            const QString tip = source->tabToolTip(documents[i]);
            tabs->setTabToolTip(i, tip.isEmpty() ? text : tip);
        }
        if (current >= 0) {
            tabs->setCurrentIndex(current);
        }
    }
    if (const bool noCurrent = current < 0; tabs->property("noCurrent").toBool() != noCurrent) {
        tabs->setProperty("noCurrent", noCurrent);
        tabs->style()->unpolish(tabs);
        tabs->style()->polish(tabs);
    }
    start->setText(startIndex >= 0 ? source->tabText(startIndex) : tr("Start"));
    start->setChecked(startIndex >= 0 && startIndex == source->currentIndex());

    const int tabWidth = static_cast<EqualTabBar*>(tabs)->tabWidth();
    const bool scrolling = count > visibleDocuments;
    tabs->setMinimumWidth(count * tabWidth);
    scroller->setVisible(count > 0);
    scroller->setItemWidth(tabWidth);
    scroller->setFixedWidth(
        std::min(count, visibleDocuments) * tabWidth + (scrolling ? SideScroller::buttonSpace() : 0)
    );
    scroller->setScrolling(scrolling);
    // Without scrolling all documents are in sight.
    total->setText(QString::number(count));
    total->setToolTip(tr("%n open documents", nullptr, count));
    total->setVisible(scrolling);
    place();
    if (current != shownIndex || !scrolling) {
        shownIndex = current;
        if (scrolling && current >= 0) {
            layout()->activate();
            scroller->showRange(current * tabWidth, (current + 1) * tabWidth);
        }
    }
}

void DocumentTabs::place()
{
    const QSize size = sizeHint();
    constexpr int gap = GlassChrome::statusBarGap;
    bar->setMinimumHeight(gap + size.height() + 2 * barMargin);
    const int top = gap + (bar->height() - gap - size.height()) / 2;
    const QRect area(barMargin, top, size.width(), size.height());
    if (geometry() != area) {
        setGeometry(area);
    }
    QMargins margins = bar->contentsMargins();
    const QMargins wanted(area.right() + barMargin, gap, barMargin, 0);
    if (margins != wanted) {
        margins = wanted;
        bar->setContentsMargins(margins);
    }
}

bool DocumentTabs::eventFilter(QObject* object, QEvent* event)
try {
    switch (event->type()) {
        case QEvent::WindowTitleChange:
        case QEvent::WindowIconChange:
        case QEvent::ModifiedChange:
        case QEvent::ChildAdded:
        case QEvent::ChildRemoved:
            if (object != tabs && object != bar) {
                scheduleSync();
            }
            break;
        case QEvent::StyleChange:
            if (object == bar) {
                scheduleSync();
            }
            break;
        case QEvent::Resize:
            if (object == bar) {
                place();
            }
            break;
        case QEvent::MouseButtonRelease: {
            const auto mouse = static_cast<QMouseEvent*>(event);
            const int index = object == tabs ? tabs->tabAt(mouse->position().toPoint()) : -1;
            if (index >= 0 && mouse->button() == Qt::MiddleButton) {
                Q_EMIT tabs->tabCloseRequested(index);
                return true;
            }
            break;
        }
        case QEvent::ContextMenu: {
            const auto menu = static_cast<QContextMenuEvent*>(event);
            const int index = object == tabs ? tabs->tabAt(menu->pos()) : -1;
            if (index >= 0 && index < documents.size() && source) {
                // The original knows the menu of the window.
                QContextMenuEvent forwarded(
                    menu->reason(),
                    source->tabRect(documents[index]).center(),
                    menu->globalPos()
                );
                QCoreApplication::sendEvent(source, &forwarded);
                return true;
            }
            break;
        }
        default:
            break;
    }
    return QFrame::eventFilter(object, event);
}
catch (...) {
    Base::reportUnhandledException();
    return false;
}
