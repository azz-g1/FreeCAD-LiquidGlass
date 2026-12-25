// SPDX-License-Identifier: LGPL-2.1-or-later

#include <algorithm>
#include <memory>

#include <Inventor/SoDB.h>

#include <QSignalSpy>
#include <QTest>

#include <Gui/MainWindow.h>
#include <Gui/RibbonBar.h>
#include <Gui/SegmentedControl.h>
#include <Gui/ToolBarManager.h>

#include "GlassTestHelpers.h"

// NOLINTBEGIN(readability-magic-numbers)

class RibbonBarTest: public QObject
{
    Q_OBJECT

public:
    RibbonBarTest()
    {
        // The fixed groups of the ribbon need the standard commands.
        tests::initGuiApplication(home, /*guiEnabled=*/true);
        // The main window needs the scene database when it becomes active.
        SoDB::init();
        window = std::make_unique<Gui::MainWindow>();
    }

private Q_SLOTS:
    void init()
    {
        ribbon = new Gui::RibbonBar(window.get());
        window->addToolBar(ribbon);
        window->resize(1600, 600);
        window->show();
    }

    void cleanup()
    {
        // Also deletes the tool bars that the ribbon has taken over.
        delete ribbon;
        qDeleteAll(window->findChildren<Gui::ToolBar*>(Qt::FindDirectChildrenOnly));
    }

    void test_ToolBarsMoveOutOfTheWindow()  // NOLINT
    {
        auto shown = addToolBar("Shown", {"One"});
        auto hidden = addToolBar("Hidden", {"Two"});
        auto foreign = addToolBar("Foreign", {"Three"});
        hidden->hide();

        ribbon->setToolBars({"Shown", "Hidden"});

        for (auto bar : {shown, hidden}) {
            QCOMPARE(bar->parentWidget(), ribbon->stash());
            QCOMPARE(window->toolBarArea(bar), Qt::NoToolBarArea);
        }
        // Being out of sight does not change which tool bars are switched on.
        QVERIFY(!shown->isHidden());
        QVERIFY(hidden->isHidden());
        QCOMPARE(foreign->parentWidget(), window.get());
    }

    void test_GroupsFollowTheOrderOfTheWorkbench()  // NOLINT
    {
        addToolBar("Beta", {"B"});
        addToolBar("Alpha", {"A"});

        ribbon->setToolBars({"Alpha", "Beta"});

        QTRY_COMPARE(captions(), QStringList({"Alpha", "Beta"}));
        QCOMPARE(tools(), QStringList({"A", "B"}));
    }

    void test_CaptionLeavesOutGeneralWords()  // NOLINT
    {
        addToolBar("Drawing", {"A"})->setWindowTitle("Drawing Tools");
        addToolBar("Modeling", {"B"})->setWindowTitle("Modeling Features");

        ribbon->setToolBars({"Drawing", "Modeling"});

        QTRY_COMPARE(captions(), QStringList({"Drawing", "Modeling"}));
    }

    void test_CommonAndHiddenToolBarsGetNoGroup()  // NOLINT
    {
        addToolBar("File", {"New"});
        addToolBar("Hidden", {"Two"})->hide();
        addToolBar("Shown", {"One"});

        ribbon->setToolBars({"File", "Hidden", "Shown"});

        QTRY_COMPARE(captions(), QStringList({"Shown"}));
    }

    void test_GroupFollowsItsToolBar()  // NOLINT
    {
        auto bar = addToolBar("Group", {"One"});
        ribbon->setToolBars({"Group"});
        QTRY_COMPARE(tools(), QStringList({"One"}));

        auto added = bar->addAction("Two");
        QTRY_COMPARE(tools(), QStringList({"One", "Two"}));

        added->setVisible(false);
        QTRY_COMPARE(tools(), QStringList({"One"}));

        bar->hide();
        QTRY_COMPARE(captions(), QStringList());

        bar->show();
        QTRY_COMPARE(captions(), QStringList({"Group"}));

        delete bar;
        QTRY_COMPARE(captions(), QStringList());
    }

    void test_ClickRunsTheTool()  // NOLINT
    {
        auto bar = addToolBar("Group", {"One"});
        auto action = bar->actions().constFirst();
        QSignalSpy triggered(action, &QAction::triggered);
        ribbon->setToolBars({"Group"});
        QTRY_COMPARE(tools(), QStringList({"One"}));

        QTest::mouseClick(toolButtons().constFirst(), Qt::LeftButton);
        QCOMPARE(triggered.count(), 1);

        action->setEnabled(false);
        QVERIFY(!toolButtons().constFirst()->isEnabled());
    }

    void test_FirstRowDoesNotRepeatTheTabs()  // NOLINT
    {
        addToolBar("Group", {"One"});
        ribbon->setToolBars({"Group"});
        QTRY_COMPARE(captions(), QStringList({"Group"}));

        // The tabs "View" and "Tools" hold the tools for the view and for measuring.
        QStringList names;
        for (auto button : sorted(tests::shownButtons(ribbon, {}))) {
            if (button->property("ribbonSize").toString() == QLatin1String("small")) {
                names << button->defaultAction()->data().toString();
            }
        }
        QCOMPARE(names, QStringList({"Std_New", "Std_Open", "Std_Save"}));
    }

    void test_TabsSwitchTheGroups()  // NOLINT
    {
        addToolBar("Group", {"One"});
        ribbon->setToolBars({"Group"});
        QTRY_COMPARE(captions(), QStringList({"Group"}));
        QCOMPARE(tabs()->count(), 3);
        QCOMPARE(tabs()->currentIndex(), 0);

        clickTab(1);
        QTRY_COMPARE(captions(), QStringList({"Fit", "Standard Views", "Camera", "Display"}));

        clickTab(2);
        // The commands of the group "Inspect" belong to a module that is not loaded here, and a
        // group without tools stays hidden.
        QTRY_COMPARE(captions(), QStringList({"Clipboard", "Macro", "Application"}));

        clickTab(0);
        QTRY_COMPARE(captions(), QStringList({"Group"}));
    }

    void test_NewWorkbenchReturnsToItsOwnTools()  // NOLINT
    {
        addToolBar("Group", {"One"});
        ribbon->setToolBars({"Group"});
        clickTab(1);
        QTRY_VERIFY(captions().contains("Camera"));

        Q_EMIT window->workbenchActivated("NoneWorkbench");

        QCOMPARE(tabs()->currentIndex(), 0);
        QTRY_COMPARE(captions(), QStringList({"Group"}));
    }

    void test_AppearingToolsComeToTheFront()  // NOLINT
    {
        auto bar = addToolBar("Editing", {"Leave"});
        bar->hide();
        ribbon->setToolBars({"Editing"});
        clickTab(1);
        QTRY_VERIFY(captions().contains("Camera"));

        bar->show();

        QCOMPARE(tabs()->currentIndex(), 0);
        QTRY_COMPARE(captions(), QStringList({"Editing"}));
    }

    void test_NarrowWindowScrolls()  // NOLINT
    {
        QStringList names;
        for (int i = 0; i < 12; ++i) {
            const QString name = QStringLiteral("Group %1").arg(i);
            addToolBar(name, {QStringLiteral("A tool with a long name %1").arg(i)});
            names << name;
        }
        ribbon->setToolBars(names);
        QTRY_COMPARE(captions().size(), names.size());

        window->resize(700, 600);
        QTRY_COMPARE(tests::shownButtons(ribbon, "scrollRight").size(), 1);
        QVERIFY(tests::shownButtons(ribbon, "scrollLeft").isEmpty());

        QTest::mouseClick(tests::shownButtons(ribbon, "scrollRight").constFirst(), Qt::LeftButton);
        QTRY_COMPARE(tests::shownButtons(ribbon, "scrollLeft").size(), 1);

        window->resize(4000, 600);
        QTRY_VERIFY(tests::shownButtons(ribbon, "scrollRight").isEmpty());
        QVERIFY(tests::shownButtons(ribbon, "scrollLeft").isEmpty());
    }

private:
    Gui::ToolBar* addToolBar(const QString& name, const QStringList& tools)
    {
        auto bar = new Gui::ToolBar(window.get());
        bar->setObjectName(name);
        bar->setWindowTitle(name);
        for (const auto& tool : tools) {
            bar->addAction(tool);
        }
        window->addToolBar(bar);
        bar->show();
        return bar;
    }

    Gui::SegmentedControl* tabs() const
    {
        return ribbon->findChild<Gui::SegmentedControl*>();
    }

    void clickTab(int index) const
    {
        QTest::mouseClick(tabs()->findChildren<QToolButton*>().at(index), Qt::LeftButton);
    }

    /// The buttons of one kind from left to right, as a new group may be a later child.
    QList<QToolButton*> sorted(QList<QToolButton*> buttons) const
    {
        std::stable_sort(buttons.begin(), buttons.end(), [this](auto first, auto second) {
            return first->mapTo(ribbon, QPoint()).x() < second->mapTo(ribbon, QPoint()).x();
        });
        return buttons;
    }

    QStringList captions() const
    {
        QStringList texts;
        for (auto button : sorted(tests::shownButtons(ribbon, "ribbonCaption"))) {
            texts << button->text();
        }
        return texts;
    }

    QList<QToolButton*> toolButtons() const
    {
        auto buttons = tests::shownButtons(ribbon, {});
        buttons.removeIf([](const QToolButton* button) {
            return button->property("ribbonSize").toString() != QLatin1String("named");
        });
        return sorted(buttons);
    }

    QStringList tools() const
    {
        QStringList texts;
        for (auto button : toolButtons()) {
            texts << button->text();
        }
        return texts;
    }

    QTemporaryDir home;
    std::unique_ptr<Gui::MainWindow> window;
    Gui::RibbonBar* ribbon = nullptr;
};

// NOLINTEND(readability-magic-numbers)

QTEST_MAIN(RibbonBarTest)

#include "RibbonBar.moc"
