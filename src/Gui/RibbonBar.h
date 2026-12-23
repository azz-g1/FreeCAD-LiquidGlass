// SPDX-License-Identifier: LGPL-2.1-or-later

#pragma once

#include <functional>

#include <QHash>
#include <QPointer>
#include <QSet>
#include <QStringList>
#include <QToolBar>
#include <QToolButton>

#include <FCGlobal.h>

class QHBoxLayout;
class QMenu;

namespace Gui
{

class MainWindow;
class RibbonGroup;
class RibbonKeyboard;
class SegmentedControl;
class SideScroller;

/** The fixed tool area of the glass interface.
 *
 * Instead of many movable tool bars it shows one bar: quick access and tabs in the first row and
 * the tools of the current tab in the second, in captioned groups. There is one group per tool bar
 * of the workbench. All tools show their names; where the window is too narrow for that, the groups
 * scroll sideways. The tool bars themselves still exist, but are kept out of sight as the source
 * of the groups, so everything that shows, hides or fills tool bars keeps working.
 */
class GuiExport RibbonBar: public QToolBar
{
    Q_OBJECT

public:
    explicit RibbonBar(MainWindow* window);
    ~RibbonBar() override;

    /// The parent of the tool bars the ribbon has taken over.
    QWidget* stash() const;
    /// Takes over the tool bars called \a names and shows them in this order.
    void setToolBars(const QStringList& names);
    /// Tells whether \a toolBar is switched on, even though it is out of sight.
    static bool isSwitchedOn(const QToolBar* toolBar);

    /// Moves the focus of the keyboard to the tabs, or back if it is in the ribbon already.
    void toggleFocus();

    bool eventFilter(QObject* object, QEvent* event) override;

private:
    enum Tab
    {
        WorkbenchTab,
        ViewTab,
        ToolsTab,
        TabCount
    };

    void collect();
    void createFixedParts();
    QToolBar* commandBar(const QString& title, const QStringList& commands);
    void addQuickButtons(QHBoxLayout* row, const QStringList& commands, int area);
    void addFixedGroup(Tab tab, const QString& title, const QStringList& commands);
    void setWorkbench(const QString& name);
    void setTab(int tab);
    void schedule();
    void update();
    void updateGroups();
    void fitGroups();
    void keepFocus(const std::function<void()>& change);
    void fillStructureTools(QToolBar* bar);
    bool hasRoomForStructure() const;

    MainWindow* window;
    RibbonKeyboard* keyboard;
    QWidget* hiddenBars;
    QWidget* content;
    QHBoxLayout* settingsRow = nullptr;
    QHBoxLayout* quickRow = nullptr;
    QWidget* structureTools = nullptr;
    QToolBar* structureBar = nullptr;
    QHBoxLayout* groupRow = nullptr;
    QWidget* groupArea = nullptr;
    SideScroller* scroller = nullptr;
    SegmentedControl* tabs = nullptr;
    QStringList order;
    QString workbenchTitle;
    QHash<QToolBar*, RibbonGroup*> groups;
    QHash<QToolBar*, Tab> fixedGroups;
    QList<QToolBar*> fixedOrder;
    QSet<QToolBar*> known;
    QSet<QToolBar*> outdated;
    int tab = WorkbenchTab;
    bool scheduled = false;
    bool switched = false;
};

}  // namespace Gui
