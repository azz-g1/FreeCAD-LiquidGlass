// SPDX-License-Identifier: LGPL-2.1-or-later

#include <QAction>
#include <QMenu>
#include <QSignalSpy>
#include <QStyleHints>
#include <QTest>
#include <QToolButton>
#include <QWindow>

#include <Gui/RibbonKeyboard.h>
#include <Gui/SegmentedControl.h>

// NOLINTBEGIN(readability-magic-numbers)

using Gui::RibbonKeyboard;
using Gui::SegmentedControl;

/// A window like the main window: tabs, two columns of tools below them and a document.
class testRibbonKeyboard: public QObject
{
    Q_OBJECT

private Q_SLOTS:
    void init()
    {
        window = new QWidget;
        window->resize(400, 300);
        tabs = new SegmentedControl(window);
        tabs->setSegments({QStringLiteral("Part"), QStringLiteral("View"), QStringLiteral("Tools")});
        tabs->setCurrentIndex(0);
        tabs->setGeometry(100, 0, 220, 30);
        document = new QWidget(window);
        document->setFocusPolicy(Qt::StrongFocus);
        document->setGeometry(0, 150, 400, 150);

        keyboard = new RibbonKeyboard(window);
        const auto segments = tabs->findChildren<QToolButton*>();
        for (auto segment : segments) {
            keyboard->add(segment, 0);
        }
        // a c
        // b d
        const QList<QPoint> places {{100, 40}, {100, 70}, {200, 40}, {200, 70}};
        for (int i = 0; i < places.size(); ++i) {
            tools[i] = new QToolButton(window);
            tools[i]->setGeometry(QRect(places[i], QSize(80, 25)));
            keyboard->add(tools[i], 1);
        }
        window->show();
        window->activateWindow();
        QVERIFY(QTest::qWaitForWindowActive(window));
        document->setFocus();
        QCOMPARE(QApplication::focusWidget(), document);
    }

    void cleanup()
    {
        delete window;
    }

    void test_clickLeavesFocusInDocument()  // NOLINT
    {
        QSignalSpy clicked(tools[0], &QToolButton::clicked);
        QSignalSpy activated(tabs, &SegmentedControl::activated);
        QTest::mouseClick(tools[0], Qt::LeftButton);
        for (auto segment : tabs->findChildren<QToolButton*>()) {
            QTest::mouseClick(segment, Qt::LeftButton);
            QCOMPARE(QApplication::focusWidget(), document);
        }
        QCOMPARE(clicked.count(), 1);
        QCOMPARE(activated.count(), 3);
        QCOMPARE(tabs->currentIndex(), 2);
    }

    void test_arrowsChangeTab()  // NOLINT
    {
        QSignalSpy activated(tabs, &SegmentedControl::activated);
        QVERIFY(keyboard->enter(0));
        press(Qt::Key_Right);
        QCOMPARE(tabs->currentIndex(), 1);
        press(Qt::Key_End);
        QCOMPARE(tabs->currentIndex(), 2);
        press(Qt::Key_Right);
        QCOMPARE(tabs->currentIndex(), 2);
        press(Qt::Key_Home);
        QCOMPARE(tabs->currentIndex(), 0);
        QCOMPARE(activated.count(), 3);
        QVERIFY(keyboard->focused());
    }

    void test_onlyCurrentTabIsTabStop()  // NOLINT
    {
        const auto segments = tabs->findChildren<QToolButton*>();
        for (auto segment : segments) {
            QCOMPARE(segment->focusPolicy(), segment->isChecked() ? Qt::TabFocus : Qt::NoFocus);
        }
        tabs->setKeyboardReachable(false);
        for (auto segment : segments) {
            QCOMPARE(segment->focusPolicy(), Qt::NoFocus);
        }
    }

    void test_arrowsMoveBetweenTools()  // NOLINT
    {
        keyboard->enter(0);
        press(Qt::Key_Down);
        QCOMPARE(QApplication::focusWidget(), tools[0]);
        press(Qt::Key_Down);
        QCOMPARE(QApplication::focusWidget(), tools[1]);
        press(Qt::Key_Down);
        QCOMPARE(QApplication::focusWidget(), tools[1]);
        press(Qt::Key_Right);
        QCOMPARE(QApplication::focusWidget(), tools[3]);
        press(Qt::Key_Up);
        QCOMPARE(QApplication::focusWidget(), tools[2]);
        // As on a Mac
        press(Qt::Key_Left, Qt::KeypadModifier);
        QCOMPARE(QApplication::focusWidget(), tools[0]);
        press(Qt::Key_End);
        QCOMPARE(QApplication::focusWidget(), tools[3]);
    }

    void test_arrowsSkipDisabledAndHiddenTools()  // NOLINT
    {
        tools[2]->setEnabled(false);
        tools[1]->hide();
        keyboard->enter(1);
        QCOMPARE(QApplication::focusWidget(), tools[0]);
        press(Qt::Key_Right);
        QCOMPARE(QApplication::focusWidget(), tools[3]);
    }

    void test_tabLeavesRibbon()  // NOLINT
    {
        QApplication::styleHints()->setTabFocusBehavior(Qt::TabFocusAllControls);
        keyboard->enter(0);
        press(Qt::Key_Tab);
        QCOMPARE(QApplication::focusWidget(), tools[0]);
        press(Qt::Key_Backtab, Qt::ShiftModifier);
        QVERIFY(tabs->isAncestorOf(QApplication::focusWidget()));
        press(Qt::Key_Tab);
        press(Qt::Key_Tab);
        QCOMPARE(QApplication::focusWidget(), document);
    }

    void test_escapeGoesBack()  // NOLINT
    {
        keyboard->enter(1);
        press(Qt::Key_Escape);
        QCOMPARE(QApplication::focusWidget(), document);
    }

    void test_toolRunsWithFocusInDocument_data()  // NOLINT
    {
        QTest::addColumn<int>("key");
        QTest::newRow("space") << int(Qt::Key_Space);
        QTest::newRow("return") << int(Qt::Key_Return);
        QTest::newRow("enter") << int(Qt::Key_Enter);
    }

    void test_toolRunsWithFocusInDocument()  // NOLINT
    {
        QFETCH(int, key);
        int count = 0;
        QWidget* focus = nullptr;
        connect(tools[0], &QToolButton::clicked, this, [&]() {
            ++count;
            focus = QApplication::focusWidget();
        });
        keyboard->enter(1);
        press(static_cast<Qt::Key>(key));
        QCOMPARE(count, 1);
        QCOMPARE(focus, document);
    }

    void test_shortcutsDoNotTakeKeys()  // NOLINT
    {
        // Space hides objects and Escape ends editing in the main window.
        QAction space;
        space.setShortcut(Qt::Key_Space);
        QAction escape;
        escape.setShortcut(Qt::Key_Escape);
        window->addAction(&space);
        window->addAction(&escape);
        QSignalSpy hide(&space, &QAction::triggered);
        QSignalSpy cancel(&escape, &QAction::triggered);
        QSignalSpy clicked(tools[0], &QToolButton::clicked);

        keyboard->enter(1);
        press(Qt::Key_Space);
        keyboard->enter(0);
        press(Qt::Key_Space);
        press(Qt::Key_Escape);
        QCOMPARE(clicked.count(), 1);
        QCOMPARE(hide.count(), 0);
        QCOMPARE(cancel.count(), 0);

        // The ribbon does not hold them back elsewhere.
        QCOMPARE(QApplication::focusWidget(), document);
        press(Qt::Key_Space);
        QCOMPARE(hide.count(), 1);
    }

    void test_menuOpens()  // NOLINT
    {
        QMenu menu;
        menu.addAction(QStringLiteral("Entry"));
        tools[0]->setMenu(&menu);
        tools[0]->setPopupMode(QToolButton::MenuButtonPopup);
        QSignalSpy shown(&menu, &QMenu::aboutToShow);
        QSignalSpy clicked(tools[0], &QToolButton::clicked);
        connect(&menu, &QMenu::aboutToShow, &menu, [&menu]() {
            QMetaObject::invokeMethod(&menu, &QMenu::close, Qt::QueuedConnection);
        });
        keyboard->enter(1);
        press(Qt::Key_Down, Qt::AltModifier);
        QTRY_VERIFY(!menu.isVisible());
        QCOMPARE(shown.count(), 1);
        QCOMPARE(clicked.count(), 0);

        // The caption of a group has nothing but a menu.
        tools[0]->setPopupMode(QToolButton::InstantPopup);
        keyboard->enter(1);
        press(Qt::Key_Return);
        QTRY_VERIFY(!menu.isVisible());
        QCOMPARE(shown.count(), 2);
    }

    void test_fallbackIfPreviousIsGone()  // NOLINT
    {
        auto field = new QWidget(window);
        field->setFocusPolicy(Qt::StrongFocus);
        field->show();
        field->setFocus();
        keyboard->setFallback([this]() { document->setFocus(); });
        keyboard->enter(1);
        delete field;
        press(Qt::Key_Escape);
        QCOMPARE(QApplication::focusWidget(), document);
    }

private:
    void press(Qt::Key key, Qt::KeyboardModifiers modifiers = Qt::NoModifier)
    {
        // Through the window, as only this way shortcuts get their turn
        QTest::keyClick(window->windowHandle(), key, modifiers);
    }

    QWidget* window = nullptr;
    QWidget* document = nullptr;
    SegmentedControl* tabs = nullptr;
    RibbonKeyboard* keyboard = nullptr;
    QToolButton* tools[4] = {};
};

// NOLINTEND(readability-magic-numbers)

QTEST_MAIN(testRibbonKeyboard)

#include "RibbonKeyboard.moc"
