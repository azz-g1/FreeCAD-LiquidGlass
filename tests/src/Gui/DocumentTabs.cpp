// SPDX-License-Identifier: LGPL-2.1-or-later

#include <memory>

#include <QContextMenuEvent>
#include <QLabel>
#include <QMainWindow>
#include <QMdiArea>
#include <QMdiSubWindow>
#include <QSignalSpy>
#include <QStatusBar>
#include <QTabBar>
#include <QTest>

#include <Gui/DocumentTabs.h>

#include "GlassTestHelpers.h"

// NOLINTBEGIN(readability-magic-numbers)

namespace
{

class ContextMenuCounter: public QObject
{
public:
    int count = 0;
    QPoint position;

    bool eventFilter(QObject* object, QEvent* event) override
    {
        if (event->type() == QEvent::ContextMenu) {
            ++count;
            position = static_cast<QContextMenuEvent*>(event)->pos();
            return true;
        }
        return QObject::eventFilter(object, event);
    }
};

}  // namespace

class DocumentTabsTest: public QObject
{
    Q_OBJECT

public:
    DocumentTabsTest()
    {
        tests::initGuiApplication(home, /*guiEnabled=*/false);
    }

private Q_SLOTS:
    void init()
    {
        // The same setup as in the main window
        window = std::make_unique<QMainWindow>();
        area = new QMdiArea;
        area->setViewMode(QMdiArea::TabbedView);
        area->setTabsMovable(true);
        source = area->findChild<QTabBar*>();
        QVERIFY(source);
        source->setTabsClosable(true);
        window->setCentralWidget(area);
        box = new Gui::DocumentTabs(area, window->statusBar());
        tabs = box->findChild<QTabBar*>();
        QVERIFY(tabs);
        start = box->findChild<QToolButton*>("startTab");
        QVERIFY(start);
        window->resize(1000, 600);
        window->show();
    }

    void cleanup()
    {
        window.reset();
    }

    void test_TabsMirrorTheDocuments()  // NOLINT
    {
        QVERIFY(texts().isEmpty());

        addDocument("First");
        auto second = addDocument("Second");
        QTRY_COMPARE(texts(), QStringList({"First", "Second"}));
        QTRY_COMPARE(tabs->currentIndex(), 1);
        QVERIFY(source->isHidden());

        second->setWindowTitle("Renamed");
        QTRY_COMPARE(texts(), QStringList({"First", "Renamed"}));

        second->close();
        QTRY_COMPARE(texts(), QStringList({"First"}));
    }

    void test_ClickShowsTheDocument()  // NOLINT
    {
        auto first = addDocument("First");
        auto second = addDocument("Second");
        QTRY_COMPARE(tabs->count(), 2);
        QTRY_COMPARE(area->activeSubWindow(), second);

        QTest::mouseClick(tabs, Qt::LeftButton, {}, tabs->tabRect(0).center());

        QTRY_COMPARE(area->activeSubWindow(), first);
        QCOMPARE(tabs->currentIndex(), 0);
    }

    void test_StartPageHasItsOwnPlace()  // NOLINT
    {
        auto document = addDocument("Document");
        QTRY_COMPARE(texts(), QStringList({"Document"}));
        QCOMPARE(start->text(), QStringLiteral("Start"));
        QVERIFY(!start->isChecked());

        auto page = addDocument("Welcome", "StartView");
        QTRY_VERIFY(start->isChecked());
        QCOMPARE(start->text(), QStringLiteral("Welcome"));
        QCOMPARE(texts(), QStringList({"Document"}));
        // No document looks selected while the start page is shown.
        QVERIFY(tabs->property("noCurrent").toBool());

        // The tab bar already has this tab as the current one, but it must still react.
        QTest::mouseClick(tabs, Qt::LeftButton, {}, tabs->tabRect(0).center());
        QTRY_COMPARE(area->activeSubWindow(), document);
        QTRY_VERIFY(!start->isChecked());
        QVERIFY(!tabs->property("noCurrent").toBool());

        QTest::mouseClick(start, Qt::LeftButton);
        QTRY_COMPARE(area->activeSubWindow(), page);
        QTRY_VERIFY(start->isChecked());

        // Clicking it again must not switch it off.
        QTest::mouseClick(start, Qt::LeftButton);
        QTest::qWait(0);
        QTRY_VERIFY(start->isChecked());
    }

    void test_ClosingAsksForTheRightDocument()  // NOLINT
    {
        // The start page shifts the indices of the documents.
        addDocument("Welcome", "StartView");
        addDocument("First");
        addDocument("Second");
        QTRY_COMPARE(tabs->count(), 2);
        QSignalSpy requested(source, &QTabBar::tabCloseRequested);

        QTest::mouseClick(tabs, Qt::MiddleButton, {}, tabs->tabRect(0).center());

        QCOMPARE(requested.count(), 1);
        QCOMPARE(requested.constFirst().constFirst().toInt(), 1);
        QTRY_COMPARE(texts(), QStringList({"Second"}));

        Q_EMIT tabs->tabCloseRequested(0);
        QTRY_COMPARE(texts(), QStringList());
        QTRY_VERIFY(start->isChecked());
    }

    void test_MovingATabMovesTheDocument()  // NOLINT
    {
        addDocument("Welcome", "StartView");
        addDocument("First");
        addDocument("Second");
        QTRY_COMPARE(texts(), QStringList({"First", "Second"}));

        tabs->moveTab(0, 1);

        QCOMPARE(source->tabText(1), QStringLiteral("Second"));
        QCOMPARE(source->tabText(2), QStringLiteral("First"));
        QTest::qWait(0);
        QCOMPARE(texts(), QStringList({"Second", "First"}));
    }

    void test_ContextMenuComesFromTheOriginalTab()  // NOLINT
    {
        addDocument("Welcome", "StartView");
        addDocument("First");
        QTRY_COMPARE(tabs->count(), 1);
        ContextMenuCounter counter;
        source->installEventFilter(&counter);

        const QPoint position = tabs->tabRect(0).center();
        QContextMenuEvent event(QContextMenuEvent::Mouse, position, tabs->mapToGlobal(position));
        QCoreApplication::sendEvent(tabs, &event);

        QCOMPARE(counter.count, 1);
        QCOMPARE(source->tabAt(counter.position), 1);
    }

    void test_MoreThanTwoDocumentsScroll()  // NOLINT
    {
        addDocument("First");
        addDocument("Second");
        QTRY_COMPARE(tabs->count(), 2);
        QTRY_VERIFY(isInSight(0) && isInSight(1));
        QVERIFY(tests::shownButtons(box, "scrollLeft").isEmpty());
        QVERIFY(tests::shownButtons(box, "scrollRight").isEmpty());
        const int width = box->width();

        addDocument("Third");
        addDocument("Fourth");

        // The current document is the last one, so there is more only on the left.
        QTRY_VERIFY(isInSight(3));
        QTRY_VERIFY(!isInSight(0));
        QTRY_COMPARE(tests::shownButtons(box, "scrollLeft").size(), 1);
        QTRY_VERIFY(tests::shownButtons(box, "scrollRight").isEmpty());
        QCOMPARE(tabs->tabRect(0).width(), tabs->tabRect(3).width());

        // Only the buttons need more space, not the additional documents.
        const int wide = box->width();
        QVERIFY(wide > width);
        addDocument("Fifth");
        QTRY_COMPARE(tabs->count(), 5);
        QCOMPARE(box->width(), wide);
    }

    void test_NumberTellsHowManyDocumentsAreOpen()  // NOLINT
    {
        const auto total = box->findChild<QLabel*>("documentCount");
        QVERIFY(total);
        // The start page is not a document.
        addDocument("Welcome", "StartView");
        addDocument("First");
        addDocument("Second");
        QTRY_COMPARE(tabs->count(), 2);
        QVERIFY(total->isHidden());

        auto third = addDocument("Third");
        QTRY_VERIFY(total->isVisible());
        QCOMPARE(total->text(), QStringLiteral("3"));
        addDocument("Fourth");
        QTRY_COMPARE(total->text(), QStringLiteral("4"));
        QVERIFY(box->rect().contains(total->geometry()));

        third->close();
        QTRY_COMPARE(total->text(), QStringLiteral("3"));
        area->activeSubWindow()->close();
        QTRY_VERIFY(total->isHidden());
    }

    void test_StatusBarKeepsClearOfTheTabs()  // NOLINT
    {
        addDocument("First");
        QTRY_COMPARE(tabs->count(), 1);

        const auto bar = window->statusBar();
        QCOMPARE(box->parentWidget(), bar);
        QVERIFY(bar->rect().contains(box->geometry()));
        QVERIFY(bar->contentsMargins().left() > box->geometry().right());
    }

private:
    QMdiSubWindow* addDocument(const QString& title, const QString& name = {})
    {
        auto content = new QWidget;
        content->setObjectName(name);
        auto subWindow = area->addSubWindow(content);
        subWindow->setAttribute(Qt::WA_DeleteOnClose);
        subWindow->setWindowTitle(title);
        subWindow->showMaximized();
        area->setActiveSubWindow(subWindow);
        return subWindow;
    }

    QStringList texts() const
    {
        QStringList result;
        for (int i = 0; i < tabs->count(); ++i) {
            result << tabs->tabText(i);
        }
        return result;
    }

    bool isInSight(int index) const
    {
        const QRect tab = tabs->tabRect(index);
        return tabs->visibleRegion().contains(tab.center());
    }

    QTemporaryDir home;
    std::unique_ptr<QMainWindow> window;
    QMdiArea* area = nullptr;
    QTabBar* source = nullptr;
    Gui::DocumentTabs* box = nullptr;
    QTabBar* tabs = nullptr;
    QToolButton* start = nullptr;
};

// NOLINTEND(readability-magic-numbers)

QTEST_MAIN(DocumentTabsTest)

#include "DocumentTabs.moc"
