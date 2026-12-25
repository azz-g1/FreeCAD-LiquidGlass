// SPDX-License-Identifier: LGPL-2.1-or-later

#include <algorithm>

#include <QComboBox>
#include <QEvent>
#include <QHBoxLayout>
#include <QLabel>
#include <QMainWindow>
#include <QMenu>
#include <QMouseEvent>
#include <QPainter>
#include <QStyleOptionToolButton>
#include <QTimer>
#include <QVBoxLayout>

#include <Base/UnhandledException.h>

#include "Application.h"
#include "Command.h"
#include "MainWindow.h"
#include "MDIView.h"
#include "RibbonBar.h"
#include "RibbonKeyboard.h"
#include "SegmentedControl.h"
#include "SideScroller.h"
#include "ToolBarManager.h"
#ifdef Q_OS_MACOS
# include "GlassChrome.h"
# include "TitleBar.h"
#endif

using namespace Gui;

namespace
{

// Longer names are cut off where space is short. The tool tip has the whole name.
constexpr int wholeText = 260;
constexpr int maxText = 132;
constexpr int maxShortText = 90;
constexpr int lineGap = 9;
// Free space between tools, so that the backgrounds of active ones do not touch
constexpr int toolGap = 2;
constexpr int rightMargin = 4;
constexpr int rowsPerColumn = 4;
// A caption gets this much space, even if its tools need less.
constexpr int maxCaption = 90;
constexpr int captionPadding = 12;

// The parts of the ribbon that Tab stops at, in this order
enum KeyboardArea
{
    TitleArea,
    WorkbenchArea,
    QuickArea,
    TabArea,
    ToolArea
};

// This tool bar holds the settings of Draft and BIM instead of commands. It moves into the
// first row of the ribbon as it is.
const QString& settingsToolBar()
{
    static const QString name = QStringLiteral("Draft tray");
    return name;
}

// The same in all workbenches, so it has its place in the first row.
const QString& structureToolBar()
{
    static const QString name = QStringLiteral("Structure");
    return name;
}

// Tool bars that every workbench has. Their commands have a fixed place in the ribbon.
const QStringList& commonToolBars()
{
    static const QStringList names {
        QStringLiteral("File"),
        QStringLiteral("Edit"),
        QStringLiteral("Clipboard"),
        QStringLiteral("Workbench"),
        QStringLiteral("Macro"),
        QStringLiteral("View"),
        QStringLiteral("Individual Views"),
        QStringLiteral("Help"),
    };
    return names;
}

int ribbonIconSize()
{
    return ToolBarManager::getInstance()->toolBarIconSize() * 5 / 6;
}

/// A tool of the ribbon.
class RibbonButton: public QToolButton
{
public:
    enum Kind
    {
        Quick,  // icon only, in the first row
        Named   // name beside the icon
    };

    RibbonButton(QAction* action, QToolButton* source, Kind kind, QWidget* parent, int textWidth = maxText)
        : QToolButton(parent)
        , textWidth(textWidth)
        , named(kind == Named)
    {
        setDefaultAction(action);
        setAutoRaise(true);
        setProperty("ribbonSize", named ? QStringLiteral("named") : QStringLiteral("small"));
        if (source && source->menu()) {
            // The button of the tool bar owns the menu and keeps it up to date.
            setMenu(source->menu());
            setPopupMode(source->popupMode());
        }
        const int size = ribbonIconSize();
        setIconSize(QSize(size, size));
        setToolButtonStyle(named ? Qt::ToolButtonTextBesideIcon : Qt::ToolButtonIconOnly);
        if (named) {
            // All tools of a column are as wide as the widest one.
            setSizePolicy(QSizePolicy::Preferred, QSizePolicy::Fixed);
        }
        setVisible(action->isVisible());
        connect(action, &QAction::visibleChanged, this, [this, action]() {
            setVisible(action->isVisible());
        });
    }

    QSize sizeHint() const override
    {
        QSize size = QToolButton::sizeHint();
        if (named && menu()) {
            size.setWidth(arrowRect().right() + 1 + arrowMargin);
        }
        else if (named) {
            // The base class makes room for the whole name.
            const QFontMetrics metrics = fontMetrics();
            size.rwidth() -= metrics.size(Qt::TextShowMnemonic, text()).width()
                - metrics.horizontalAdvance(label());
        }
        return size;
    }

    QSize minimumSizeHint() const override
    {
        return sizeHint();
    }

protected:
    void initStyleOption(QStyleOptionToolButton* option) const override
    {
        QToolButton::initStyleOption(option);
        if (named) {
            option->text = label();
            // The style would put the arrow at the end of the column, far from short names.
            option->features &= ~(QStyleOptionToolButton::MenuButtonPopup
                                  | QStyleOptionToolButton::HasMenu);
        }
    }

    void paintEvent(QPaintEvent* event) override
    {
        QToolButton::paintEvent(event);
        if (named && menu()) {
            QPainter painter(this);
            painter.setRenderHint(QPainter::Antialiasing);
            static const QIcon light(QStringLiteral("qss:images_classic/chevron-down-white.svg"));
            static const QIcon dark(QStringLiteral("qss:images_classic/chevron-down-black.svg"));
            const bool onDark = palette().color(QPalette::WindowText).lightness() > 127;
            constexpr qreal faint = 0.45;
            painter.setOpacity(isEnabled() ? 1.0 : faint);
            (onDark ? light : dark).paint(&painter, arrowRect());
        }
    }

    void mousePressEvent(QMouseEvent* event) override
    {
        if (named && menu() && popupMode() == MenuButtonPopup && event->button() == Qt::LeftButton
            && event->position().x() >= arrowRect().left() - arrowGap / 2) {
            showMenu();
            return;
        }
        QToolButton::mousePressEvent(event);
    }

private:
    /// The arrow follows the name at the same distance as in all other buttons.
    QRect arrowRect() const
    {
        constexpr int padding = 3;   // see the style sheet
        constexpr int iconSpace = 4;  // of QCommonStyle
        const int left = padding + iconSize().width() + iconSpace
            + fontMetrics().horizontalAdvance(label()) + arrowGap;
        return {left, (height() - arrowSize) / 2, arrowSize, arrowSize};
    }

    // The same as for the other buttons in the style sheet
    static constexpr int arrowSize = 10;
    static constexpr int arrowGap = 6;
    static constexpr int arrowMargin = 6;

    QString label() const
    {
        QString name = text().remove(QLatin1Char('&'));
        for (const auto& dots : {QStringLiteral("..."), QStringLiteral("\u2026")}) {
            if (name.endsWith(dots)) {
                name.chop(dots.size());
            }
        }
        return fontMetrics().elidedText(name, Qt::ElideRight, textWidth);
    }

    int textWidth;
    bool named;
};

/// Takes the width the window offers.
class RibbonContent: public QWidget
{
public:
    using QWidget::QWidget;

    QSize sizeHint() const override
    {
        constexpr int narrow = 300;
        return {narrow, QWidget::sizeHint().height()};
    }

    QSize minimumSizeHint() const override
    {
        return sizeHint();
    }
};

QString commandOf(const QAction* action)
{
    return action->data().toString();
}

}  // namespace

namespace Gui
{

/// The tools of one tool bar above their caption. The caption opens them as a menu.
class RibbonGroup: public QWidget
{
public:
    enum Level
    {
        Short,   // all names, cut off early
        Medium,  // only long names cut off
        Full     // whole names
    };

    RibbonGroup(QToolBar* source, const QString& title, RibbonKeyboard* keyboard, QWidget* parent)
        : QWidget(parent)
        , keyboard(keyboard)
        , source(source)
        , title(title)
        , caption(new QToolButton(this))
    {
        auto column = new QVBoxLayout(this);
        column->setContentsMargins(0, 0, 0, 0);
        column->setSpacing(0);
        for (auto level : {Short, Medium, Full}) {
            tools[level] = new QWidget(this);
            column->addWidget(tools[level], 1);
        }
        column->addWidget(caption, 0);

        auto menu = new QMenu(this);
        connect(menu, &QMenu::aboutToShow, this, [this, menu]() { fillMenu(menu); });

        caption->setObjectName(QStringLiteral("ribbonCaption"));
        caption->setText(title);
        caption->setToolTip(source->windowTitle());
        caption->setSizePolicy(QSizePolicy::Expanding, QSizePolicy::Fixed);
        caption->setAutoRaise(true);
        // The visible text can be cut off.
        caption->setAccessibleName(source->windowTitle());
        keyboard->add(caption, ToolArea);
        caption->setPopupMode(QToolButton::InstantPopup);
        caption->setMenu(menu);
        fill(Full);
        setLevel(Full);
    }

    /// The first group has no line before it and starts at the edge of the ribbon.
    void setFirst(bool on)
    {
        first = on;
        layout()->setContentsMargins(indent(), 0, 0, 0);
        QWidget::update();
    }

    void setTitle(const QString& text)
    {
        // The next call of setLevel() shows it.
        title = text;
    }

    void setLevel(Level level)
    {
        for (auto other : {Short, Medium, Full}) {
            tools[other]->setVisible(level == other);
        }
        caption->setText(caption->fontMetrics().elidedText(
            title,
            Qt::ElideRight,
            widthAt(level) - indent() - captionPadding
        ));
    }

    int widthAt(Level level)
    {
        if (!tools[level]->layout()) {
            fill(level);
        }
        // A long caption must not take the space of the tools.
        caption->ensurePolished();
        // The font metrics may round down, which would cut off a caption that needs all of it.
        const int textWidth = caption->fontMetrics().horizontalAdvance(title) + 1;
        const int captionWidth = textWidth + captionPadding;
        const int toolWidth = tools[level]->sizeHint().width();
        return indent() + std::max(toolWidth, std::min(captionWidth, maxCaption));
    }

    bool isEmpty() const
    {
        return empty;
    }

protected:
    void paintEvent(QPaintEvent*) override
    {
        if (first) {
            return;
        }
        // A fine line sets the group apart from the one before.
        QPainter painter(this);
        QColor line = palette().color(QPalette::WindowText);
        constexpr int faint = 36;
        line.setAlpha(faint);
        constexpr int inset = 6;
        painter.fillRect(QRect(0, inset, 1, height() - 2 * inset), line);
    }

private:
    int indent() const
    {
        return first ? 0 : lineGap;
    }

    QWidget* createTool(QAction* action, QWidget* parent, int textWidth)
    {
        auto widget = source->widgetForAction(action);
        if (auto button = qobject_cast<QToolButton*>(widget)) {
            auto tool = new RibbonButton(action, button, RibbonButton::Named, parent, textWidth);
            keyboard->add(tool, ToolArea);
            return tool;
        }
        // Commands with a widget of their own can only create it inside of a tool bar.
        const QByteArray command = commandOf(action).toUtf8();
        if (command.isEmpty()) {
            return nullptr;
        }
        auto host = new QToolBar(parent);
        host->setIconSize(QSize(ribbonIconSize(), ribbonIconSize()));
        Application::Instance->commandManager().addTo(command.constData(), host);
        const auto inside = host->findChildren<QToolButton*>();
        for (auto button : inside) {
            keyboard->add(button, ToolArea);
        }
        return host;
    }

    void fill(Level level)
    {
        QWidget* parent = tools[level];
        auto row = new QHBoxLayout(parent);
        row->setContentsMargins(0, 0, 0, 0);
        row->setSpacing(toolGap);

        QList<QList<QAction*>> sections {{}};
        const auto actions = source->actions();
        for (auto action : actions) {
            if (action->isSeparator()) {
                if (!sections.last().isEmpty()) {
                    sections.append(QList<QAction*>());
                }
            }
            else if (source->widgetForAction(action)) {
                sections.last() << action;
            }
        }
        empty = sections.first().isEmpty();

        QVBoxLayout* column = nullptr;
        int used = 0;
        int switches = 0;
        QList<RibbonButton*> buttons;
        const int textWidth = level == Full ? wholeText : (level == Medium ? maxText : maxShortText);
        for (const auto& section : std::as_const(sections)) {
            for (auto action : section) {
                auto tool = createTool(action, parent, textWidth);
                if (!tool) {
                    continue;
                }
                if (!column || used == rowsPerColumn) {
                    column = new QVBoxLayout;
                    column->setSpacing(toolGap);
                    row->addLayout(column);
                    used = 0;
                }
                if (auto button = dynamic_cast<RibbonButton*>(tool)) {
                    column->addWidget(tool, 1, Qt::AlignVCenter);
                    buttons << button;
                    switches += action->isCheckable() ? 1 : 0;
                }
                else {
                    column->addWidget(tool, 1, Qt::AlignLeft | Qt::AlignVCenter);
                }
                ++used;
            }
        }
        if (switches * 2 > buttons.size()) {
            // Switches show a background while they are on, which looks best in one size.
            int width = 0;
            for (auto button : std::as_const(buttons)) {
                width = std::max(width, button->sizeHint().width());
            }
            for (auto button : std::as_const(buttons)) {
                button->setMinimumWidth(width);
            }
        }
        // The rows are at the same height in all columns and groups, full or not.
        for (; column && used < rowsPerColumn; ++used) {
            column->addWidget(new QWidget(parent), 1);
        }
        row->addStretch();
    }

    void fillMenu(QMenu* menu)
    {
        menu->clear();
        const auto actions = source->actions();
        for (auto action : actions) {
            const QByteArray command = commandOf(action).toUtf8();
            if (action->isSeparator()) {
                menu->addSeparator();
            }
            else if (command.isEmpty()
                     || !Application::Instance->commandManager().addTo(command.constData(), menu)) {
                menu->addAction(action);
            }
        }
    }

    RibbonKeyboard* keyboard;
    QToolBar* source;
    QString title;
    QWidget* tools[Full + 1] = {};
    QToolButton* caption;
    bool empty = true;
    bool first = false;
};

}  // namespace Gui

RibbonBar::RibbonBar(MainWindow* window)
    : QToolBar(window)
    , window(window)
    , keyboard(new RibbonKeyboard(this))
    , hiddenBars(new QWidget(this))
    , content(new RibbonContent(this))
{
    setObjectName(QStringLiteral("RibbonBar"));
    setWindowTitle(tr("Tools"));
    setMovable(false);
    setFloatable(false);
    setAllowedAreas(Qt::TopToolBarArea);
    toggleViewAction()->setVisible(false);

    hiddenBars->hide();
    content->setSizePolicy(QSizePolicy::Expanding, QSizePolicy::Fixed);
    addWidget(content);

    connect(window, &MainWindow::workbenchActivated, this, &RibbonBar::setWorkbench);
    keyboard->setFallback([window]() {
        if (auto view = window->activeWindow()) {
            view->setFocus();
        }
    });
    connect(keyboard, &RibbonKeyboard::focusMoved, this, [this](QWidget* widget) {
        if (groupArea && groupArea->isAncestorOf(widget)) {
            // Clear of the buttons that lie over the ends
            const int margin = SideScroller::buttonSpace() / 2;
            const int left = widget->mapTo(groupArea, QPoint(0, 0)).x();
            scroller->showRange(left - margin, left + widget->width() + margin);
        }
    });
}

void RibbonBar::toggleFocus()
{
    if (keyboard->focused()) {
        keyboard->leave();
    }
    else {
        keyboard->enter(TabArea);
    }
}

/// Runs \a change, which may take away the tool that has the focus. Qt would give the focus to any
/// other tool then, and the next key would use that one.
void RibbonBar::keepFocus(const std::function<void()>& change)
{
    const QPointer<QWidget> focused = keyboard->focused();
    const bool inside = focused;
    change();
    if (inside && (!focused || !focused->isVisible())) {
        keyboard->leave();
    }
}

QWidget* RibbonBar::stash() const
{
    return hiddenBars;
}

bool RibbonBar::isSwitchedOn(const QToolBar* toolBar)
{
    auto ribbon = getMainWindow()->ribbon();
    if (ribbon && toolBar->parentWidget() == ribbon->stash()) {
        return !toolBar->isHidden();
    }
    return toolBar->isVisible();
}

void RibbonBar::setToolBars(const QStringList& names)
{
    if (!tabs) {
        createFixedParts();
    }
    order = names;
    collect();
    schedule();
}

// Other code may put a tool bar back into the main window, for example to restore a layout.
RibbonBar::~RibbonBar()
{
    // The tool bars are deleted after the members that their signals would change.
    for (auto bar : std::as_const(known)) {
        disconnect(bar, nullptr, this, nullptr);
        bar->removeEventFilter(this);
    }
}

void RibbonBar::collect()
{
    const auto settings = window->findChildren<QToolBar*>(settingsToolBar());
    for (auto bar : settings) {
        if (bar->parentWidget() == content && window->toolBarArea(bar) == Qt::NoToolBarArea) {
            continue;
        }
        const bool on = !bar->isHidden();
        window->removeToolBar(bar);
        bar->setMovable(false);
        // A tool bar would rather hide its buttons than ask for more space.
        bar->setSizePolicy(QSizePolicy::Fixed, QSizePolicy::Preferred);
        settingsRow->addWidget(bar);
        bar->setVisible(on);
    }
    const auto bars = window->findChildren<QToolBar*>(Qt::FindDirectChildrenOnly);
    for (auto bar : bars) {
        if (bar == this) {
            continue;
        }
        if (!order.contains(bar->objectName())) {
            // Tool bars that belong to nobody get a row of their own.
            if (window->toolBarArea(bar) == Qt::TopToolBarArea && !bar->isFloating()
                && !window->toolBarBreak(bar) && bar->y() == y()) {
                window->insertToolBarBreak(bar);
            }
            continue;
        }
        const bool on = !bar->isHidden();
        window->removeToolBar(bar);
        bar->setParent(hiddenBars);
        bar->setVisible(on);
        outdated << bar;
    }
    const auto taken = hiddenBars->findChildren<QToolBar*>(Qt::FindDirectChildrenOnly);
    for (auto bar : taken) {
        // Restoring a window layout gives every known tool bar its place back, even here.
        if (window->toolBarArea(bar) != Qt::NoToolBarArea) {
            const bool on = !bar->isHidden();
            window->removeToolBar(bar);
            bar->setVisible(on);
        }
    }
    // The rows of the tool bars that are gone would stay as empty space above.
    while (window->toolBarArea(this) == Qt::TopToolBarArea && window->toolBarBreak(this)) {
        window->removeToolBarBreak(this);
    }
    for (auto bar : taken) {
        if (known.contains(bar)) {
            continue;
        }
        known << bar;
        bar->installEventFilter(this);
        connect(bar, &QObject::destroyed, this, [this, bar]() {
            known.remove(bar);
            outdated.remove(bar);
            delete groups.take(bar);
            if (structureBar == bar) {
                structureBar = nullptr;
            }
        });
    }
}

// The hidden tool bar creates the buttons, including those with a menu.
QToolBar* RibbonBar::commandBar(const QString& title, const QStringList& commands)
{
    auto bar = new QToolBar(title, hiddenBars);
    auto& manager = Application::Instance->commandManager();
    for (const auto& name : commands) {
        const QByteArray command = name.toUtf8();
        if (name == QLatin1String("Separator")) {
            bar->addSeparator();
        }
        else if (manager.getCommandByName(command.constData())
                 && manager.addTo(command.constData(), bar)) {
            bar->actions().constLast()->setData(name);
        }
    }
    return bar;
}

void RibbonBar::addQuickButtons(QHBoxLayout* row, const QStringList& commands, int area)
{
    auto bar = commandBar(QString(), commands);
    const auto actions = bar->actions();
    for (auto action : actions) {
        if (action->isSeparator()) {
            row->addSpacing(8);
        }
        else if (auto source = qobject_cast<QToolButton*>(bar->widgetForAction(action))) {
            auto parent = row->parentWidget() ? row->parentWidget() : content;
            auto button = new RibbonButton(action, source, RibbonButton::Quick, parent);
            keyboard->add(button, area);
            row->addWidget(button);
        }
    }
}

void RibbonBar::addFixedGroup(Tab tab, const QString& title, const QStringList& commands)
{
    auto bar = commandBar(title, commands);
    fixedGroups.insert(bar, tab);
    fixedOrder << bar;
    outdated << bar;
}

void RibbonBar::createFixedParts()
{
    auto rows = new QVBoxLayout(content);
    rows->setContentsMargins(0, 2, rightMargin, 0);
    rows->setSpacing(4);

    // First row: quick access and view tools, tabs, settings
    // Both sides get the same width, so that the tabs stay in the middle.
    quickRow = new QHBoxLayout;
    auto leftSide = new QHBoxLayout;
    auto rightSide = new QHBoxLayout;
    for (auto side : {leftSide, rightSide}) {
        side->setSpacing(1);
    }
    rows->addLayout(quickRow);
    quickRow->addLayout(leftSide, 1);
    // The selector is up here to leave the whole second row to the tools.
    auto selectorBar = new QToolBar(content);
    Application::Instance->commandManager().addTo("Std_Workbench", selectorBar);
    if (auto box = selectorBar->findChild<QComboBox*>()) {
        // The list of workbenches is filled later and can change.
        box->setSizeAdjustPolicy(QComboBox::AdjustToContents);
        // The style sheet needs more room beside the text than the box asks for.
        box->setProperty("ribbonSize", QStringLiteral("workbench"));
        keyboard->add(box, WorkbenchArea);
    }
    leftSide->addWidget(selectorBar, 0, Qt::AlignVCenter);
    leftSide->addSpacing(lineGap);
    addQuickButtons(
        leftSide,
        {QStringLiteral("Std_New"),
         QStringLiteral("Std_Open"),
         QStringLiteral("Std_Save")},
        QuickArea
    );
    structureTools = new QWidget(content);
    auto structureRow = new QHBoxLayout(structureTools);
    structureRow->setContentsMargins(lineGap, 0, 0, 0);
    structureRow->setSpacing(1);
    leftSide->addWidget(structureTools);
    leftSide->addSpacing(lineGap);
    addQuickButtons(
        leftSide,
        {QStringLiteral("Std_ViewFitAll"),
         QStringLiteral("Std_ViewFitSelection"),
         QStringLiteral("Std_ViewGroup"),
         QStringLiteral("Std_DrawStyle"),
         QStringLiteral("Separator"),
         QStringLiteral("Std_Measure"),
         QStringLiteral("Std_MassProperties")},
        QuickArea
    );
    leftSide->addSpacing(lineGap);
    leftSide->addStretch(1);
    tabs = new SegmentedControl(content);
    tabs->setSegments({workbenchTitle, tr("View"), tr("Tools")});
    tabs->setCurrentIndex(tab);
    const auto segments = tabs->findChildren<QToolButton*>();
    for (auto segment : segments) {
        keyboard->add(segment, TabArea);
    }
    connect(tabs, &SegmentedControl::activated, this, &RibbonBar::setTab);
    quickRow->addWidget(tabs, 0, Qt::AlignVCenter);
    quickRow->addLayout(rightSide, 1);
    rightSide->addSpacing(lineGap);
    rightSide->addStretch(1);
    // The same place in every workbench that has these settings
    settingsRow = new QHBoxLayout;
    rightSide->addLayout(settingsRow);
#ifdef Q_OS_MACOS
    if (auto titleBar = window->titleBar()) {
        addQuickButtons(
            titleBar->toolRow(),
            {QStringLiteral("Std_Undo"), QStringLiteral("Std_Redo"), QStringLiteral("Std_Refresh")},
            TitleArea
        );
    }
#endif

    // Second row: groups
    auto toolRow = new QHBoxLayout;
    rows->addLayout(toolRow);
    content->installEventFilter(this);
    scroller = new SideScroller(tr("More tools"), content);
    groupArea = new QWidget;
    // The ribbon keeps its height, no matter which tools it shows.
    constexpr int rowPadding = 6;
    constexpr int captionHeight = 18;
    groupArea->setMinimumHeight(rowsPerColumn * (ribbonIconSize() + rowPadding) + captionHeight);
    groupRow = new QHBoxLayout(groupArea);
    groupRow->setContentsMargins(0, 0, 0, 0);
    groupRow->setSpacing(lineGap);
    groupRow->addStretch(1);
    scroller->setWidget(groupArea);
    // The scroll area gives its content an opaque background.
    groupArea->setAutoFillBackground(false);
    toolRow->addWidget(scroller, 1);

    addFixedGroup(
        ViewTab,
        tr("Fit"),
        {QStringLiteral("Std_ViewFitAll"),
         QStringLiteral("Std_ViewFitSelection"),
         QStringLiteral("Std_AlignToSelection")}
    );
    addFixedGroup(
        ViewTab,
        tr("Standard Views"),
        {QStringLiteral("Std_ViewIsometric"),
         QStringLiteral("Std_ViewFront"),
         QStringLiteral("Std_ViewTop"),
         QStringLiteral("Std_ViewRight"),
         QStringLiteral("Std_ViewRear"),
         QStringLiteral("Std_ViewBottom"),
         QStringLiteral("Std_ViewLeft")}
    );
    addFixedGroup(
        ViewTab,
        tr("Camera"),
        {QStringLiteral("Std_OrthographicCamera"), QStringLiteral("Std_PerspectiveCamera")}
    );
    addFixedGroup(
        ViewTab,
        tr("Display"),
        {QStringLiteral("Std_DrawStyle"),
         QStringLiteral("Std_ToggleVisibility"),
         QStringLiteral("Std_ToggleTransparency"),
         QStringLiteral("Std_SetAppearance"),
         QStringLiteral("Std_ToggleClipPlane"),
         QStringLiteral("Std_AxisCross"),
         QStringLiteral("Std_ViewFullscreen")}
    );
    addFixedGroup(
        ToolsTab,
        tr("Inspect"),
        {QStringLiteral("Std_Measure"), QStringLiteral("Std_MassProperties")}
    );
    addFixedGroup(
        ToolsTab,
        tr("Clipboard"),
        {QStringLiteral("Std_Paste"), QStringLiteral("Std_Copy"), QStringLiteral("Std_Cut")}
    );
    addFixedGroup(
        ToolsTab,
        tr("Macro"),
        {QStringLiteral("Std_DlgMacroRecord"),
         QStringLiteral("Std_DlgMacroExecute"),
         QStringLiteral("Std_DlgMacroExecuteDirect")}
    );
    addFixedGroup(
        ToolsTab,
        tr("Application"),
        {QStringLiteral("Std_DlgPreferences"),
         QStringLiteral("Std_DlgCustomize"),
         QStringLiteral("Std_AddonMgr"),
         QStringLiteral("Std_WhatsThis")}
    );
}

void RibbonBar::setWorkbench(const QString& name)
{
    workbenchTitle = Application::Instance->workbenchMenuText(name);
    tab = WorkbenchTab;
    switched = true;
    if (tabs) {
        tabs->setText(WorkbenchTab, workbenchTitle);
        tabs->setCurrentIndex(tab);
        scroller->rewind();
    }
    schedule();
}

void RibbonBar::setTab(int index)
{
    switched = switched || tab != index;
    tab = index;
    if (tabs) {
        tabs->setCurrentIndex(index);
        scroller->rewind();
    }
    schedule();
}

void RibbonBar::schedule()
{
    if (!scheduled) {
        scheduled = true;
        QTimer::singleShot(0, this, &RibbonBar::update);
    }
}

void RibbonBar::update()
{
    scheduled = false;
    if (tabs) {
        keepFocus([this]() { updateGroups(); });
    }
}

void RibbonBar::updateGroups()
{
    collect();

    auto structure = order.contains(structureToolBar())
        ? hiddenBars->findChild<ToolBar*>(structureToolBar(), Qt::FindDirectChildrenOnly)
        : nullptr;
    if (structure && structure->isHidden()) {
        structure = nullptr;
    }
    if (structure != structureBar || outdated.contains(structure)) {
        fillStructureTools(structure);
    }
    const bool structureOnTop = hasRoomForStructure();
    structureTools->setVisible(structure && structureOnTop);

    // The groups that belong to the current tab, in order
    QList<QToolBar*> wanted;
    if (tab == WorkbenchTab) {
        for (const auto& name : std::as_const(order)) {
            if (commonToolBars().contains(name) || name == structureToolBar()) {
                continue;
            }
            auto bar = hiddenBars->findChild<ToolBar*>(name, Qt::FindDirectChildrenOnly);
            if (!bar || bar->isHidden()) {
                continue;
            }
            wanted << bar;
        }
        if (structure && !structureOnTop) {
            wanted << structure;
        }
    }
    else {
        for (auto bar : std::as_const(fixedOrder)) {
            if (fixedGroups.value(bar) == tab) {
                wanted << bar;
            }
        }
    }

    groupArea->setUpdatesEnabled(false);
    for (auto bar : std::as_const(outdated)) {
        if (auto group = groups.take(bar)) {
            group->hide();
            group->deleteLater();
        }
    }
    outdated.clear();
    for (auto group : std::as_const(groups)) {
        group->hide();
        groupRow->removeWidget(group);
    }
    int position = 0;
    bool first = true;
    for (auto bar : std::as_const(wanted)) {
        // The captions leave out the name of the workbench.
        QString title = bar->windowTitle();
        if (!fixedGroups.contains(bar)) {
            if (title.startsWith(workbenchTitle + QLatin1Char(' '))) {
                title.remove(0, workbenchTitle.size() + 1);
            }
            for (const auto& suffix : {QStringLiteral(" Features"), QStringLiteral(" Tools")}) {
                if (title.endsWith(suffix)) {
                    title.chop(suffix.size());
                }
            }
        }
        // Creating buttons takes most of the time, so the groups are kept for the next visit.
        auto& group = groups[bar];
        if (group) {
            group->setTitle(title);
        }
        else {
            group = new RibbonGroup(bar, title, keyboard, groupArea);
        }
        groupRow->insertWidget(position++, group);
        group->setVisible(!group->isEmpty());
        if (!group->isEmpty()) {
            group->setFirst(first);
            first = false;
        }
    }
    fitGroups();
    groupArea->setUpdatesEnabled(true);
    if (switched) {
        switched = false;
#ifdef Q_OS_MACOS
        GlassChrome::fadeIn(groupArea);
#endif
    }
}

void RibbonBar::fillStructureTools(QToolBar* bar)
{
    structureBar = bar;
    const auto old = structureTools->findChildren<QToolButton*>(Qt::FindDirectChildrenOnly);
    for (auto button : old) {
        button->hide();
        structureTools->layout()->removeWidget(button);
        button->deleteLater();
    }
    if (!bar) {
        return;
    }
    const auto actions = bar->actions();
    for (auto action : actions) {
        if (auto source = qobject_cast<QToolButton*>(bar->widgetForAction(action));
            source && !action->isSeparator()) {
            auto button = new RibbonButton(action, source, RibbonButton::Quick, structureTools);
            keyboard->add(button, QuickArea);
            structureTools->layout()->addWidget(button);
        }
    }
}

/// Tells whether the first row is long enough for the structure tools, shown or not.
bool RibbonBar::hasRoomForStructure() const
{
    content->layout()->activate();
    int others = quickRow->minimumSize().width();
    const int own = structureTools->sizeHint().width();
    if (!structureTools->isHidden()) {
        others -= own;
    }
    return others + own <= content->width() - rightMargin;
}

void RibbonBar::fitGroups()
{
    QList<RibbonGroup*> shown;
    QHash<RibbonGroup*, RibbonGroup::Level> levels;
    int needed = 0;
    for (int i = 0; i < groupRow->count(); ++i) {
        auto group = static_cast<RibbonGroup*>(groupRow->itemAt(i)->widget());
        if (group && !group->isHidden()) {
            shown << group;
            levels[group] = RibbonGroup::Full;
            needed += group->widthAt(RibbonGroup::Full) + groupRow->spacing();
        }
    }

    // Shorten names from the end until everything fits, then use what space is left.
    const int available = content->width() - rightMargin;
    auto change = [&](RibbonGroup* group, RibbonGroup::Level level) {
        return group->widthAt(level) - group->widthAt(levels[group]);
    };
    for (auto level : {RibbonGroup::Medium, RibbonGroup::Short}) {
        for (auto it = shown.rbegin(); it != shown.rend() && needed > available; ++it) {
            const int difference = change(*it, level);
            if (difference < 0) {
                needed += difference;
                levels[*it] = level;
            }
        }
    }
    const bool scrolling = needed > available;
    if (scrolling) {
        // Without the need to fit, the names can be readable.
        for (auto group : std::as_const(shown)) {
            levels[group] = RibbonGroup::Medium;
        }
    }
    for (auto level : {RibbonGroup::Medium, RibbonGroup::Full}) {
        for (auto group : std::as_const(shown)) {
            if (levels[group] < level && needed + change(group, level) <= available) {
                needed += change(group, level);
                levels[group] = level;
            }
        }
    }
    for (auto group : std::as_const(shown)) {
        group->setLevel(levels[group]);
    }
    scroller->setScrolling(scrolling);
}

bool RibbonBar::eventFilter(QObject* object, QEvent* event)
try {
    if (object == content) {
        if (event->type() == QEvent::Resize) {
            keepFocus([this]() { fitGroups(); });
        }
        if ((event->type() == QEvent::Resize || event->type() == QEvent::LayoutRequest)
            && structureBar && hasRoomForStructure() == structureTools->isHidden()) {
            schedule();
        }
        return false;
    }
    if (auto bar = qobject_cast<QToolBar*>(object)) {
        switch (event->type()) {
            case QEvent::ShowToParent:
                // Tools that appear on their own belong to what the user just started.
                if (qobject_cast<ToolBar*>(bar) && !commonToolBars().contains(bar->objectName())
                    && tab != WorkbenchTab) {
                    setTab(WorkbenchTab);
                }
                schedule();
                break;
            case QEvent::HideToParent:
            case QEvent::ParentChange:
                schedule();
                break;
            case QEvent::ActionAdded:
            case QEvent::ActionRemoved:
            case QEvent::WindowTitleChange:
                outdated << bar;
                schedule();
                break;
            default:
                break;
        }
    }
    return QToolBar::eventFilter(object, event);
}
catch (...) {
    Base::reportUnhandledException();
    return false;
}
