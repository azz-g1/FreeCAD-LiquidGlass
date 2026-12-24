// SPDX-License-Identifier: LGPL-2.1-or-later

#include <cstdlib>
#include <memory>

#include <QDockWidget>
#include <QLabel>
#include <QLayout>
#include <QMainWindow>
#include <QMdiArea>
#include <QMdiSubWindow>
#include <QMenu>
#include <QPushButton>
#include <QSignalSpy>
#include <QStatusBar>
#include <QTabWidget>
#include <QTest>
#include <QToolBar>

#include <Gui/PanelRail.h>
#include <Gui/SegmentedControl.h>
#ifdef Q_OS_MACOS
# include <Gui/GlassChrome.h>
# include <Gui/StatusBarLabel.h>
# include <Gui/TitleBar.h>
#endif

#include "GlassTestHelpers.h"

// NOLINTBEGIN(readability-magic-numbers)

/** The panels of the glass interface.
 *
 * GlassChrome is only part of the build for macOS. The tests run without a real screen, where no
 * native view exists that could hold the glass, so the window with a GlassChrome is never shown.
 */
class GlassPanelsTest: public QObject
{
    Q_OBJECT

public:
    GlassPanelsTest()
    {
        tests::initGuiApplication(home, /*guiEnabled=*/false);
    }

private Q_SLOTS:
    void init()
    {
        window = std::make_unique<QMainWindow>();
        window->resize(1000, 700);
    }

    void cleanup()
    {
        window.reset();
    }

    void test_SegmentsAreExclusive()  // NOLINT
    {
        Gui::SegmentedControl control;
        control.setSegments({"One", "Two", "Three"});
        control.show();
        QSignalSpy activated(&control, &Gui::SegmentedControl::activated);

        control.setCurrentIndex(1);
        QCOMPARE(control.currentIndex(), 1);
        QCOMPARE(activated.count(), 0);

        QTest::mouseClick(control.findChildren<QToolButton*>().at(2), Qt::LeftButton);
        QCOMPARE(control.currentIndex(), 2);
        QCOMPARE(activated.count(), 1);
        QCOMPARE(activated.constFirst().constFirst().toInt(), 2);

        control.setSegments({"Only", "Two"});
        QCOMPARE(control.count(), 2);
        QCOMPARE(tests::shownButtons(&control, {}).constFirst()->text(), QStringLiteral("Only"));
    }

    void test_SinglePanelShowsItsTitle()  // NOLINT
    {
        auto model = addPanel("Model");
        window->show();
        headerOf(model)->refresh();

        QCOMPARE(segmentTexts(model), QStringList());
        auto title = model->titleBarWidget()->findChild<QLabel*>();
        QVERIFY(title->isVisible());
        QCOMPARE(title->text(), QStringLiteral("Model"));
    }

    void test_PanelsInOnePlaceShareTheHeader()  // NOLINT
    {
        // Tasks was there first, but Model has the first place.
        auto tasks = addPanel("Tasks");
        auto model = addPanel("Model");
        window->tabifyDockWidget(tasks, model);
        window->show();
        tasks->raise();
        refreshHeaders();

        for (auto panel : {tasks, model}) {
            QCOMPARE(segmentTexts(panel), QStringList({"Model", "Tasks"}));
        }
        QCOMPARE(segmentsOf(model)->currentIndex(), 0);
        QCOMPARE(segmentsOf(tasks)->currentIndex(), 1);
        QTRY_VERIFY(model->visibleRegion().isEmpty());

        QTest::mouseClick(segmentsOf(tasks)->findChildren<QToolButton*>().at(0), Qt::LeftButton);

        QTRY_VERIFY(!model->visibleRegion().isEmpty());
        QTRY_VERIFY(tasks->visibleRegion().isEmpty());
        QCOMPARE(segmentsOf(tasks)->currentIndex(), 1);
    }

    void test_ClosedPanelLeavesTheHeader()  // NOLINT
    {
        auto report = addPanel("Report view");
        auto console = addPanel("Python console");
        window->tabifyDockWidget(report, console);
        window->show();
        refreshHeaders();
        QCOMPARE(segmentTexts(report), QStringList({"Report view", "Python console"}));
        QSignalSpy triggered(console->toggleViewAction(), &QAction::triggered);

        console->titleBarWidget()->findChild<QToolButton*>("panelClose")->click();
        refreshHeaders();

        QVERIFY(console->isHidden());
        QCOMPARE(triggered.count(), 1);
        QCOMPARE(segmentTexts(report), QStringList());
    }

    void test_OnlyOneButtonBesideTheName()  // NOLINT
    {
        auto model = addPanel("Model");
        auto report = addPanel("Report view");
        window->show();
        refreshHeaders();
        for (auto panel : {model, report}) {
            const auto buttons = panel->titleBarWidget()->findChildren<QToolButton*>();
            QCOMPARE(buttons.size(), 1);
            QCOMPARE(buttons.constFirst()->objectName(), QStringLiteral("panelClose"));
            QVERIFY(!buttons.constFirst()->toolTip().isEmpty());
            panel->setFeatures(QDockWidget::DockWidgetMovable);
        }
        refreshHeaders();
        // The side bar can still be hidden, because its panels come back from the rail.
        QVERIFY(!model->titleBarWidget()->findChild<QToolButton*>("panelClose")->isHidden());
        QVERIFY(report->titleBarWidget()->findChild<QToolButton*>("panelClose")->isHidden());
    }

    void test_RailTakesThePlaceOfHiddenPanels()  // NOLINT
    {
        // In another order than the one of the side bar
        auto tasks = addPanel("Tasks");
        auto model = addPanel("Model");
        window->tabifyDockWidget(tasks, model);
        Gui::PanelRail rail(window.get());
        window->show();
        rail.refresh();
        QVERIFY(!rail.isNeeded());

        rail.hidePanels();
        QVERIFY(rail.isNeeded());
        QVERIFY(model->isHidden() && tasks->isHidden());
        QCOMPARE(railButtons(rail), QStringList({"railModel", "railTasks"}));

        rail.findChild<QToolButton*>("railTasks")->click();
        QVERIFY(!rail.isNeeded());
        QVERIFY(!model->isHidden() && !tasks->isHidden());
        QTRY_VERIFY(!tasks->visibleRegion().isEmpty());
        QTRY_VERIFY(model->visibleRegion().isEmpty());

        rail.hidePanels();
        rail.findChild<QToolButton*>("railShow")->click();
        QVERIFY(!rail.isNeeded());
        QVERIFY(!model->isHidden() && !tasks->isHidden());
    }

    void test_RailOffersTheProperties()  // NOLINT
    {
        auto model = addPanel("Model");
        auto tabs = addProperties(model);
        auto tasks = addPanel("Tasks");
        window->tabifyDockWidget(model, tasks);
        Gui::PanelRail rail(window.get());
        window->show();

        rail.hidePanels();
        QCOMPARE(
            railButtons(rail),
            QStringList({"railModel", "railTasks", "railView", "railData"})
        );
        rail.findChild<QToolButton*>("railData")->click();
        QCOMPARE(tabs->currentIndex(), 1);
        QTRY_VERIFY(!model->visibleRegion().isEmpty());

        rail.hidePanels();
        rail.findChild<QToolButton*>("railView")->click();
        QCOMPARE(tabs->currentIndex(), 0);
    }

    void test_SideBarKeepsItsPlaces_data()  // NOLINT
    {
        QTest::addColumn<QString>("mode");
        for (const char* mode : {"together", "floating", "right", "stacked", "hidden", "none home"}) {
            QTest::newRow(mode) << QString::fromLatin1(mode);
        }
    }

    void test_SideBarKeepsItsPlaces()  // NOLINT
    {
        QFETCH(QString, mode);
        // In another order than the one of the side bar
        auto tasks = addPanel("Tasks");
        auto model = addPanel("Model");
        window->tabifyDockWidget(tasks, model);
        Gui::PanelRail rail(window.get());
        window->show();
        if (mode == "floating") {
            tasks->setFloating(true);
        }
        else if (mode == "right" || mode == "hidden") {
            window->addDockWidget(Qt::RightDockWidgetArea, tasks);
            tasks->setHidden(mode == "hidden");
        }
        else if (mode == "stacked") {
            window->addDockWidget(Qt::LeftDockWidgetArea, tasks);
        }
        else if (mode == "none home") {
            window->addDockWidget(Qt::RightDockWidgetArea, tasks);
            model->setFloating(true);
        }
        QCoreApplication::processEvents();

        rail.refresh();
        if (mode == "hidden") {
            // It stays hidden, and gets its place when it appears.
            QVERIFY(tasks->isHidden());
            tasks->show();
            rail.refresh();
        }
        for (auto panel : {model, tasks}) {
            QVERIFY(!panel->isFloating());
            QCOMPARE(window->dockWidgetArea(panel), Qt::LeftDockWidgetArea);
        }
        QCOMPARE(window->tabifiedDockWidgets(model), QList<QDockWidget*>({tasks}));
        QVERIFY(!model->isHidden());
        QTRY_VERIFY(!model->visibleRegion().isEmpty());
        refreshHeaders();
        QCOMPARE(segmentTexts(model), QStringList({"Model", "Tasks"}));

        // Nothing is left to do then, and the user's choice stays.
        tasks->raise();
        QTRY_VERIFY(!tasks->visibleRegion().isEmpty());
        QSignalSpy moved(tasks, &QDockWidget::dockLocationChanged);
        rail.refresh();
        QCoreApplication::processEvents();
        QCOMPARE(moved.count(), 0);
        QVERIFY(!tasks->visibleRegion().isEmpty());

        // The button of a panel that was hidden elsewhere brings it to the front.
        rail.hidePanels();
        window->addDockWidget(Qt::RightDockWidgetArea, tasks);
        rail.findChild<QToolButton*>("railTasks")->click();
        QCOMPARE(window->tabifiedDockWidgets(model), QList<QDockWidget*>({tasks}));
        QTRY_VERIFY(!tasks->visibleRegion().isEmpty());
        QTRY_VERIFY(model->visibleRegion().isEmpty());
    }

    void test_SeparatePropertiesStayBelowTheTree()  // NOLINT
    {
        auto properties = addPanel("Property view");
        auto tasks = addPanel("Tasks");
        auto tree = addPanel("Tree view");
        window->addDockWidget(Qt::RightDockWidgetArea, tree);
        window->tabifyDockWidget(properties, tasks);
        Gui::PanelRail rail(window.get());
        window->show();
        QCoreApplication::processEvents();

        rail.refresh();
        window->layout()->activate();
        QCOMPARE(window->tabifiedDockWidgets(tree), QList<QDockWidget*>({tasks}));
        QCOMPARE(window->dockWidgetArea(properties), Qt::LeftDockWidgetArea);
        QVERIFY(window->tabifiedDockWidgets(properties).isEmpty());
        // Tasks was in front before and stays there.
        QTRY_VERIFY(!tasks->visibleRegion().isEmpty());
        QTRY_VERIFY(properties->y() > tasks->geometry().bottom());
        QCOMPARE(properties->x(), tasks->x());

        QSignalSpy moved(properties, &QDockWidget::dockLocationChanged);
        rail.refresh();
        QCOMPARE(moved.count(), 0);
    }

    void test_PanelsCannotBeMoved()  // NOLINT
    {
#ifdef Q_OS_MACOS
        auto add = [this](const QString& name, Qt::DockWidgetArea area) {
            auto dock = new QDockWidget(name, window.get());
            dock->setObjectName(name);
            dock->setWidget(new QWidget);
            if (area != Qt::NoDockWidgetArea) {
                window->addDockWidget(area, dock);
            }
            return dock;
        };
        auto model = add("Model", Qt::LeftDockWidgetArea);
        auto report = add("Report view", Qt::BottomDockWidgetArea);
        auto tool = add("Tool", Qt::NoDockWidgetArea);
        Gui::GlassChrome glass(window.get(), new QMdiArea);
        for (auto dock : {report, tool}) {
            // There would be no native view for the glass.
            dock->hide();
            dock->setFloating(true);
        }
        QCoreApplication::processEvents();

        glass.refresh();

        for (auto dock : {model, report}) {
            QVERIFY(!dock->isFloating());
            QCOMPARE(dock->features(), QDockWidget::DockWidgetFeatures(QDockWidget::DockWidgetClosable));
        }
        QCOMPARE(window->dockWidgetArea(report), Qt::BottomDockWidgetArea);
        // This one never had a place in the window.
        QVERIFY(tool->isFloating());
        QVERIFY(tool->features().testFlag(QDockWidget::DockWidgetMovable));
#else
        QSKIP("GlassChrome is only part of the build for macOS");
#endif
    }

    void test_PanelOpenedByACommandBringsTheOthers()  // NOLINT
    {
        auto model = addPanel("Model");
        auto tasks = addPanel("Tasks");
        window->tabifyDockWidget(model, tasks);
        Gui::PanelRail rail(window.get());
        window->show();
        rail.hidePanels();

        tasks->show();
        rail.refresh();

        QVERIFY(!rail.isNeeded());
        QVERIFY(!model->isHidden());
        QTRY_VERIFY(!tasks->visibleRegion().isEmpty());
    }

    void test_OnlyPanelsOfTheSideBarAreHidden()  // NOLINT
    {
        auto model = addPanel("Model");
        auto report = addPanel("Report view");
        window->show();
        refreshHeaders();
        auto buttonOf = [](QDockWidget* panel) {
            return panel->titleBarWidget()->findChild<QToolButton*>("panelClose");
        };
        QCOMPARE(buttonOf(model)->property("windowButton").toString(), QStringLiteral("hide"));
        QCOMPARE(buttonOf(report)->property("windowButton").toString(), QStringLiteral("close"));
        QSignalSpy putAway(headerOf(model), &Gui::PanelHeader::putAway);

        buttonOf(model)->click();
        QCOMPARE(putAway.count(), 1);
        QVERIFY(!model->isHidden());
        buttonOf(report)->click();
        QVERIFY(report->isHidden());
    }

    void test_GlassTakesOverTheWindow()  // NOLINT
    {
#ifdef Q_OS_MACOS
        auto before = new QDockWidget("Before", window.get());
        window->addDockWidget(Qt::LeftDockWidgetArea, before);
        auto area = new QMdiArea;
        Gui::GlassChrome glass(window.get(), area);
        auto after = new QDockWidget("After", window.get());
        window->addDockWidget(Qt::RightDockWidgetArea, after);
        auto toolBar = window->addToolBar("Tools");
        QCoreApplication::processEvents();

        QCOMPARE(area->parentWidget(), window.get());
        QVERIFY(window->centralWidget() != area);
        QVERIFY(window->testAttribute(Qt::WA_TranslucentBackground));
        for (QWidget* panel : QWidgetList {before, after, toolBar}) {
            QVERIFY(panel->testAttribute(Qt::WA_TranslucentBackground));
        }
        for (auto dock : {before, after}) {
            QVERIFY(qobject_cast<Gui::PanelHeader*>(dock->titleBarWidget()));
        }
#else
        QSKIP("GlassChrome is only part of the build for macOS");
#endif
    }

    void test_MessageStaysInPlaceWhileNumbersChange()  // NOLINT
    {
#ifdef Q_OS_MACOS
        window->setWindowTitle("Document");
        Gui::TitleBar bar(window.get());
        bar.resize(1400, 30);
        auto label = new Gui::StatusBarLabel;
        label->setElideMode(Qt::ElideMiddle);
        bar.setMessageLabel(label);
        auto show = [&](const QStringList& parts) {
            label->setText(parts.join(' '));
            bar.setMessageColumns(parts);
            QCoreApplication::processEvents();
            return label->geometry();
        };
        const QString name = "Preselected: Document.Part.Face1";

        const QRect place = show({name, "(9.34 mm,", "0.00 mm,", "5.16 mm)"});
        QVERIFY(label->hasColumns());
        QCOMPARE(show({name, "(-197.40 mm,", "39.34 mm,", "-505.16 mm)"}), place);
        QCOMPARE(show({name, "(11.11 mm,", "-1.00 mm,", "88.88 mm)"}), place);
        // Shorter and longer names start at the same place.
        const QStringList numbers {"(1.00 mm,", "2.00 mm,", "3.00 mm)"};
        QCOMPARE(show(QStringList("Preselected: A.B.Face1") + numbers), place);
        const QRect longer = show(QStringList(name + "23456") + numbers);
        QCOMPARE(longer.left(), place.left());
        QVERIFY(longer.width() > place.width());
        // The numbers do not come back afterwards.
        QCOMPARE(show({name, "(9.34 mm,", "0.00 mm,", "5.16 mm)"}), longer);

        // It never covers the title, however long the name is.
        const QRect wide = show(QStringList(QString(500, 'x')) + numbers);
        QVERIFY(bar.rect().contains(wide));
        QVERIFY(wide.left() > bar.findChild<QLabel*>("windowTitle")->geometry().right());

        // Other messages are still in the middle.
        label->setText("Ready");
        bar.setMessageColumns(numbers);
        QVERIFY(!label->hasColumns());
        QVERIFY(std::abs(label->geometry().center().x() - bar.rect().center().x()) <= 1);
#else
        QSKIP("TitleBar is only part of the build for macOS");
#endif
    }

    void test_DocumentsStayBelowThePanels()  // NOLINT
    {
#ifdef Q_OS_MACOS
        auto dock = new QDockWidget("Model", window.get());
        window->addDockWidget(Qt::LeftDockWidgetArea, dock);
        auto area = new QMdiArea;
        Gui::GlassChrome glass(window.get(), area);
        auto lowest = [this]() {
            return window->findChildren<QWidget*>(Qt::FindDirectChildrenOnly).constFirst();
        };

        // As the main window does with a panel that another one covers
        dock->lower();
        QCOMPARE(lowest(), dock);

        QCoreApplication::processEvents();
        glass.refresh();
        QCOMPARE(lowest(), area);
#else
        QSKIP("GlassChrome is only part of the build for macOS");
#endif
    }

    void test_DocumentStyleDecidesTheArea()  // NOLINT
    {
#ifdef Q_OS_MACOS
        using Style = Gui::GlassChrome::DocumentStyle;
        auto dock = new QDockWidget("Model", window.get());
        window->addDockWidget(Qt::LeftDockWidgetArea, dock);
        auto area = new QMdiArea;
        area->setViewMode(QMdiArea::TabbedView);
        Gui::GlassChrome glass(window.get(), area);
        auto document = area->addSubWindow(new QWidget);
        document->show();
        window->layout()->activate();

        glass.setDocumentStyle([](const QWidget*) { return Style::FullBleed; });
        glass.refresh();
        QCOMPARE(area->geometry().left(), window->rect().left());
        QCOMPARE(area->width(), window->width());
        QVERIFY(!document->property("glassBox").toBool());

        glass.setDocumentStyle([](const QWidget*) { return Style::Boxed; });
        glass.refresh();
        QVERIFY(glass.contentRect().left() > window->rect().left());
        QCOMPARE(area->geometry().left(), glass.contentRect().left());
        QCOMPARE(area->width(), glass.contentRect().width());
        QVERIFY(document->property("glassBox").toBool());
#else
        QSKIP("GlassChrome is only part of the build for macOS");
#endif
    }

    void test_MenusAndDialogsBecomeTranslucent()  // NOLINT
    {
#ifdef Q_OS_MACOS
        Gui::GlassChrome glass(window.get(), new QMdiArea);
        QMenu menu;
        menu.ensurePolished();
        QVERIFY(menu.testAttribute(Qt::WA_TranslucentBackground));
        QVERIFY(menu.property("liquidGlass").toBool());

        QWidget other;
        other.ensurePolished();
        QVERIFY(!other.testAttribute(Qt::WA_TranslucentBackground));

        QPushButton plain;
        plain.ensurePolished();
        QVERIFY(!plain.property("menuArrow").toBool());
        QPushButton withMenu;
        withMenu.setMenu(&menu);
        withMenu.ensurePolished();
        QVERIFY(withMenu.property("menuArrow").toBool());
#else
        QSKIP("GlassChrome is only part of the build for macOS");
#endif
    }

    void test_FadeInLeavesNothingBehind()  // NOLINT
    {
#ifdef Q_OS_MACOS
        QWidget widget;
        Gui::GlassChrome::fadeIn(&widget);
        QVERIFY(!widget.graphicsEffect());

        widget.show();
        Gui::GlassChrome::fadeIn(&widget);
        // The user may have asked the system for less animation, so there need not be an effect.
        QTRY_VERIFY(!widget.graphicsEffect());
#else
        QSKIP("GlassChrome is only part of the build for macOS");
#endif
    }

private:
    QDockWidget* addPanel(const QString& name)
    {
        auto panel = new QDockWidget(name, window.get());
        panel->setObjectName(name);
        panel->setWidget(new QWidget);
        window->addDockWidget(Qt::LeftDockWidgetArea, panel);
        panel->setTitleBarWidget(new Gui::PanelHeader(panel));
        return panel;
    }

    /// Puts the tabs of the property view into \a panel.
    static QTabWidget* addProperties(QDockWidget* panel)
    {
        auto tabs = new QTabWidget(panel->widget());
        tabs->setObjectName("propertyTab");
        for (const auto& name : {QStringLiteral("View"), QStringLiteral("Data")}) {
            auto page = new QWidget;
            page->setObjectName("propertyEditor" + name);
            tabs->addTab(page, name);
        }
        return tabs;
    }

    static Gui::PanelHeader* headerOf(const QDockWidget* panel)
    {
        return qobject_cast<Gui::PanelHeader*>(panel->titleBarWidget());
    }

    /// GlassChrome does this whenever a panel changes.
    void refreshHeaders() const
    {
        const auto panels = window->findChildren<QDockWidget*>();
        for (auto panel : panels) {
            headerOf(panel)->refresh();
        }
    }

    static Gui::SegmentedControl* segmentsOf(const QDockWidget* panel)
    {
        return panel->titleBarWidget()->findChild<Gui::SegmentedControl*>();
    }

    static QStringList railButtons(const Gui::PanelRail& rail)
    {
        QStringList names;
        const auto buttons = rail.findChildren<Gui::RailButton*>();
        for (auto button : buttons) {
            if (!button->isHidden()) {
                names << button->objectName();
            }
        }
        return names;
    }

    /// The names of the panels offered in the header, if there is a choice.
    static QStringList segmentTexts(const QDockWidget* panel)
    {
        QStringList texts;
        const auto segments = segmentsOf(panel);
        if (!segments->isHidden()) {
            for (auto button : tests::shownButtons(segments, {})) {
                texts << button->text();
            }
        }
        return texts;
    }

    QTemporaryDir home;
    std::unique_ptr<QMainWindow> window;
};

// NOLINTEND(readability-magic-numbers)

QTEST_MAIN(GlassPanelsTest)

#include "GlassPanels.moc"
