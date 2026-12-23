// SPDX-License-Identifier: LGPL-2.1-or-later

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
#include <QTest>
#include <QToolBar>

#include <Gui/SegmentedControl.h>
#ifdef Q_OS_MACOS
# include <Gui/GlassChrome.h>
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
        auto model = addPanel("Model");
        auto tasks = addPanel("Tasks");
        window->tabifyDockWidget(model, tasks);
        window->show();
        refreshHeaders();
        QCOMPARE(segmentTexts(model), QStringList({"Model", "Tasks"}));
        QSignalSpy triggered(tasks->toggleViewAction(), &QAction::triggered);

        tasks->titleBarWidget()->findChild<QToolButton*>("panelClose")->click();
        refreshHeaders();

        QVERIFY(tasks->isHidden());
        QCOMPARE(triggered.count(), 1);
        QCOMPARE(segmentTexts(model), QStringList());
    }

    void test_DetachButtonFloatsAndDocks()  // NOLINT
    {
        auto model = addPanel("Model");
        window->show();
        auto detach = model->titleBarWidget()->findChild<QToolButton*>("panelDetach");

        headerOf(model)->refresh();
        QCOMPARE(detach->property("windowButton").toString(), QStringLiteral("detach"));
        const QString detachTip = detach->toolTip();
        detach->click();
        QVERIFY(model->isFloating());
        headerOf(model)->refresh();
        QCOMPARE(detach->property("windowButton").toString(), QStringLiteral("attach"));
        QVERIFY(detach->toolTip() != detachTip);
        detach->click();
        QVERIFY(!model->isFloating());

        model->setFeatures(QDockWidget::DockWidgetMovable);
        headerOf(model)->refresh();
        QVERIFY(detach->isHidden());
        QVERIFY(model->titleBarWidget()->findChild<QToolButton*>("panelClose")->isHidden());
    }

    void test_PointerShowsTheSignsOfBothButtons()  // NOLINT
    {
        auto model = addPanel("Model");
        window->show();
        auto header = model->titleBarWidget();
        auto close = header->findChild<QToolButton*>("panelClose");
        auto detach = header->findChild<QToolButton*>("panelDetach");
        QVERIFY(close->x() < detach->x());
        QVERIFY(!close->toolTip().isEmpty());

        const QPointF at(5, 5);
        QEnterEvent enter(at, at, at);
        QCoreApplication::sendEvent(close->parentWidget(), &enter);
        QVERIFY(close->property("lit").toBool());
        QVERIFY(detach->property("lit").toBool());

        QEvent leave(QEvent::Leave);
        QCoreApplication::sendEvent(close->parentWidget(), &leave);
        QVERIFY(!close->property("lit").toBool());
        QVERIFY(!detach->property("lit").toBool());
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
