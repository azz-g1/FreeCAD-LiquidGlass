// SPDX-License-Identifier: LGPL-2.1-or-later

#include <QAbstractButton>
#include <QAbstractItemView>
#include <QAbstractSpinBox>
#include <QAction>
#include <QApplication>
#include <QChildEvent>
#include <QDialog>
#include <QDockWidget>
#include <QGraphicsOpacityEffect>
#include <QHoverEvent>
#include <QLabel>
#include <QLayout>
#include <QLineEdit>
#include <QMainWindow>
#include <QMdiArea>
#include <QMdiSubWindow>
#include <QMenu>
#include <QMouseEvent>
#include <QPainter>
#include <QPaintEvent>
#include <QPropertyAnimation>
#include <QPushButton>
#include <QStatusBar>
#include <QStyle>
#include <QTabBar>
#include <QTimer>
#include <QToolBar>
#include <QToolButton>

#include <Base/UnhandledException.h>

#include "GlassChrome.h"
#include "PanelRail.h"
#include "SegmentedControl.h"
#include "TitleBar.h"

using namespace Gui;

namespace
{

constexpr int toolBarInset = 3;
constexpr int windowMargin = 8;
constexpr int numberIndent = 7;
constexpr qreal dockRadius = 16;
constexpr qreal statusBarRadius = 10;
constexpr qreal menuRadius = 12;

bool isPanel(const QObject* object)
{
    return qobject_cast<const QToolBar*>(object) || qobject_cast<const QDockWidget*>(object)
        || qobject_cast<const QStatusBar*>(object);
}

// The document area lies below the title bar on purpose, so its widgets must not
// shrink themselves to stay clear of it.
void ignoreSafeArea(QWidget* root)
{
    root->setAttribute(Qt::WA_ContentsMarginsRespectsSafeArea, false);
    const auto children = root->findChildren<QWidget*>();
    for (auto child : children) {
        child->setAttribute(Qt::WA_ContentsMarginsRespectsSafeArea, false);
    }
}

bool isDropDown(const QWidget* widget)
{
    return qobject_cast<const QMenu*>(widget) || widget->inherits("QComboBoxPrivateContainer")
        || widget->windowType() == Qt::ToolTip
        || (widget->windowType() == Qt::Popup && qobject_cast<const QAbstractItemView*>(widget));
}

// Style sheets have no influence on the distance between a number and the edge of its box.
void indentNumber(QAbstractSpinBox* box)
{
    for (auto parent = box->parentWidget(); parent; parent = parent->parentWidget()) {
        if (qobject_cast<QAbstractItemView*>(parent)) {
            // Editors in tables line up with the text of the other rows.
            return;
        }
    }
    if (auto edit = box->findChild<QLineEdit*>()) {
        QMargins margins = edit->textMargins();
        margins.setLeft(std::max(margins.left(), numberIndent));
        edit->setTextMargins(margins);
    }
}

// Style sheets cannot tell on their own which buttons need room for the arrow of a menu.
void markMenuButton(QAbstractButton* button)
{
    bool hasMenu = false;
    if (auto push = qobject_cast<QPushButton*>(button)) {
        hasMenu = push->menu();
    }
    else if (auto tool = qobject_cast<QToolButton*>(button)) {
        const auto action = tool->defaultAction();
        hasMenu = tool->menu() || (action && action->menu())
            || tool->actions().size() > (action ? 1 : 0);
    }
    const bool hasIcon = hasMenu && !button->icon().isNull();
    if (button->property("menuArrow").toBool() == hasMenu
        && button->property("menuIcon").toBool() == hasIcon) {
        return;
    }
    button->setProperty("menuArrow", hasMenu);
    button->setProperty("menuIcon", hasIcon);
    if (button->testAttribute(Qt::WA_WState_Polished)) {
        button->style()->unpolish(button);
        button->style()->polish(button);
        button->updateGeometry();
    }
}

bool isDark(const QWidget* widget)
{
    return widget->palette().color(QPalette::WindowText).lightness() > 127;
}

// Returns true for a widget that lies on top of the text of a cell, as editors do.
bool coversCell(const QWidget* widget)
{
    const auto viewport = widget->parentWidget();
    const auto view = viewport ? qobject_cast<const QAbstractItemView*>(viewport->parentWidget())
                               : nullptr;
    if (!view || view->viewport() != viewport
        || !viewport->window()->testAttribute(Qt::WA_TranslucentBackground)) {
        return false;
    }
    const QModelIndex index = view->indexAt(widget->geometry().center());
    // Other views may keep widgets of their own in empty cells, which need no help.
    return index.isValid() && view->indexWidget(index) == widget
        && (view->inherits("Gui::PropertyEditor::PropertyEditor")
            || !index.data(Qt::DisplayRole).toString().isEmpty());
}

// Takes away the text below an editor, so that the editor can be translucent itself.
void clearBelow(QWidget* editor, const QRegion& region)
{
    const auto labels = editor->findChildren<QLabel*>();
    for (auto label : labels) {
        label->setAutoFillBackground(false);
    }
    QPainter painter(editor);
    painter.setClipRegion(region);
    painter.setCompositionMode(QPainter::CompositionMode_Clear);
    painter.fillRect(editor->rect(), Qt::black);
}

// Area of the panel that gets glass, in panel coordinates.
QRect glassRect(const QWidget* panel)
{
    auto toolBar = qobject_cast<const QToolBar*>(panel);
    if (qobject_cast<const QStatusBar*>(panel)) {
        return panel->rect().adjusted(0, GlassChrome::statusBarGap, 0, 0);
    }
    if (!toolBar) {
        return panel->rect();
    }

    // The last tool bar of a row is stretched to the window edge. The glass only
    // covers its buttons.
    QRect used;
    const auto children = toolBar->findChildren<QWidget*>(Qt::FindDirectChildrenOnly);
    for (auto child : children) {
        if (child->isVisibleTo(toolBar) && !child->isWindow()) {
            used |= child->geometry();
        }
    }
    if (used.isEmpty()) {
        return {};
    }
    constexpr int padding = 8;
    QRect rect = toolBar->rect();
    if (toolBar->orientation() == Qt::Horizontal) {
        rect.setRight(std::min(rect.right(), used.right() + padding));
        rect.adjust(0, toolBarInset, 0, -toolBarInset);
    }
    else {
        rect.setBottom(std::min(rect.bottom(), used.bottom() + padding));
        rect.adjust(toolBarInset, 0, -toolBarInset, 0);
    }
    return rect;
}

}  // namespace

bool GlassChrome::isSupported()
{
    return GlassBackdrop::isSupported();
}

void GlassChrome::fadeIn(QWidget* widget)
{
    if (GlassBackdrop::reduceMotion() || !widget->isVisible()) {
        return;
    }
    constexpr int duration = 140;
    constexpr qreal start = 0.25;
    auto effect = new QGraphicsOpacityEffect(widget);
    effect->setOpacity(start);
    // Replaces an effect that is still running.
    widget->setGraphicsEffect(effect);
    auto animation = new QPropertyAnimation(effect, "opacity", effect);
    animation->setDuration(duration);
    animation->setStartValue(start);
    animation->setEndValue(1.0);
    animation->setEasingCurve(QEasingCurve::OutCubic);
    connect(animation, &QPropertyAnimation::finished, widget, [widget, effect]() {
        if (widget->graphicsEffect() == effect) {
            widget->setGraphicsEffect(nullptr);
        }
    });
    animation->start();
}

GlassChrome::GlassChrome(QMainWindow* window, QMdiArea* mdiArea)
    : QObject(window)
    , window(window)
    , mdiArea(mdiArea)
    , placeholder(new QWidget(window))
{
    // Only the panels need native views. Without this Qt would also give one to each of
    // their siblings, and the empty placeholder would swallow the mouse.
    QCoreApplication::setAttribute(Qt::AA_DontCreateNativeWidgetSiblings);

    window->setWindowFlag(Qt::ExpandedClientAreaHint);
    window->setWindowFlag(Qt::NoTitleBarBackgroundHint);
    window->setAttribute(Qt::WA_TranslucentBackground);
    window->setContentsMargins(windowMargin, 0, windowMargin, windowMargin);

    // The main window keeps laying out its panels around the central widget. That is
    // now an empty placeholder, while the document area spans the window behind it.
    placeholder->setObjectName(QStringLiteral("glassPlaceholder"));
    placeholder->setAttribute(Qt::WA_TransparentForMouseEvents);
    placeholder->setAttribute(Qt::WA_NoSystemBackground);
    window->setCentralWidget(placeholder);
    mdiArea->setParent(window);
    mdiArea->lower();
    ignoreSafeArea(mdiArea);

    window->installEventFilter(this);
    placeholder->installEventFilter(this);
    connect(mdiArea, &QMdiArea::subWindowActivated, this, [this](QMdiSubWindow* subWindow) {
        if (subWindow) {
            ignoreSafeArea(subWindow);
            // Without delay, so that a view is visible again before it gets the focus.
            updateDocumentArea();
        }
        scheduleRefresh();
    });

    rail = new PanelRail(window);
    adopt(rail);

    const auto children = window->findChildren<QWidget*>(Qt::FindDirectChildrenOnly);
    for (auto child : children) {
        if (isPanel(child)) {
            adopt(child);
        }
    }
    qApp->installEventFilter(this);
    GlassBackdrop::watchDisplayOptions(this, [this]() { scheduleRefresh(); });
}

GlassChrome::~GlassChrome() = default;

void GlassChrome::setDocumentStyle(std::function<DocumentStyle(const QWidget*)> style)
{
    documentStyle = std::move(style);
    scheduleRefresh();
}

void GlassChrome::setTitleBar(TitleBar* bar)
{
    titleBar = bar;
    // The same as for panels, but without glass
    bar->setAttribute(Qt::WA_DontCreateNativeAncestors);
    bar->setAttribute(Qt::WA_TranslucentBackground);
    bar->setAttribute(Qt::WA_NativeWindow);
    ignoreSafeArea(bar);
    scheduleRefresh();
}

QRect GlassChrome::contentRect() const
{
    QRect rect = placeholder ? placeholder->geometry() : window->rect();
    if (rail && rail->isNeeded()) {
        rect.setLeft(std::min(rect.right(), rect.left() + PanelRail::railWidth + windowMargin));
    }
    return rect;
}

void GlassChrome::adopt(QWidget* panel)
{
    if (panels.contains(panel)) {
        return;
    }
    panel->setAttribute(Qt::WA_DontCreateNativeAncestors);
    // First: the native window that comes next takes its pixel format from this.
    panel->setAttribute(Qt::WA_TranslucentBackground);
    panel->setAttribute(Qt::WA_NativeWindow);
    // Panels stay below the title bar anyway. Hidden tabs are parked far outside the window,
    // where Qt would turn the whole distance into a margin and blow up the window.
    if (auto dock = qobject_cast<QDockWidget*>(panel); dock && !dock->titleBarWidget()) {
        auto header = new PanelHeader(dock);
        dock->setTitleBarWidget(header);
        connect(header, &PanelHeader::putAway, rail, &PanelRail::hidePanels);
    }
    ignoreSafeArea(panel);
    panels.insert(panel, std::make_shared<GlassBackdrop>());
    panel->installEventFilter(this);
    connect(panel, &QObject::destroyed, this, [this](QObject* object) { panels.remove(object); });
    scheduleRefresh();
}

void GlassChrome::adoptPopup(QWidget* popup)
{
    // Transparency has to be requested before the native window exists.
    if (popups.contains(popup) || !popup->isWindow() || popup->testAttribute(Qt::WA_WState_Created)
        || popup->testAttribute(Qt::WA_TranslucentBackground)
        || !(isDropDown(popup) || qobject_cast<QDialog*>(popup))) {
        return;
    }
    showOnGlass(popup);
}

void GlassChrome::adoptWindow(QWidget* widget)
{
    if (popups.contains(widget) || widget == window || !widget->isWindow()
        || !qobject_cast<QMainWindow*>(widget) || widget->testAttribute(Qt::WA_WState_Created)
        || !documentStyle || documentStyle(widget) == DocumentStyle::Plain) {
        return;
    }
    showOnGlass(widget);
}

void GlassChrome::showOnGlass(QWidget* popup)
{
    popup->setAttribute(Qt::WA_TranslucentBackground);
    popups.insert(popup, std::make_shared<GlassBackdrop>());
    connect(popup, &QObject::destroyed, this, [this](QObject* object) { popups.remove(object); });

    // The style sheet only makes windows transparent that have something behind them.
    popup->setProperty("liquidGlass", true);
    if (popup->testAttribute(Qt::WA_WState_Polished)) {
        popup->style()->unpolish(popup);
        popup->style()->polish(popup);
    }
}

void GlassChrome::updatePopup(QWidget* popup)
{
    auto backdrop = popups.value(popup);
    if (!backdrop || !popup->isWindow() || !popup->internalWinId()) {
        return;
    }
    const bool dropDown = isDropDown(popup);
    const bool frameless = dropDown || popup->windowFlags().testFlag(Qt::FramelessWindowHint);
    backdrop->placeBehindWindow(
        popup,
        dropDown ? GlassBackdrop::WindowKind::Menu : GlassBackdrop::WindowKind::Dialog,
        dropDown ? menuRadius : (frameless ? dockRadius : 0),
        isDark(popup)
    );
}

void GlassChrome::updatePanel(QWidget* panel)
{
    auto backdrop = panels.value(panel);
    if (!backdrop) {
        return;
    }
    QRect rect = glassRect(panel);
    // A panel that was torn off is a window of its own.
    const bool floating = panel->isWindow();
    // The ribbon takes over single tool bars, which are part of its glass then.
    const bool inside = qobject_cast<QToolBar*>(panel) && panel->parentWidget() != window;
    if ((!floating && (panel->window() != window || inside)) || !panel->isVisible()
        || rect.isEmpty()) {
        backdrop->remove();
        return;
    }
    const qreal radius = std::min(
        qobject_cast<QStatusBar*>(panel) ? statusBarRadius : dockRadius,
        std::min(rect.width(), rect.height()) / 2.0
    );
    if (floating) {
        // Glass only refracts its own window, so show the desktop behind it instead.
        panel->clearMask();
        backdrop->placeBehindWindow(
            panel,
            GlassBackdrop::WindowKind::Panel,
            radius,
            isDark(panel)
        );
        return;
    }
    if (auto toolBar = qobject_cast<QToolBar*>(panel)) {
        // Let the document area have the mouse beside the glass.
        if (toolBar->mask() != QRegion(rect)) {
            toolBar->setMask(rect);
        }
    }
    rect.translate(panel->mapTo(window, QPoint(0, 0)));
    const bool dense = panel == rail || qobject_cast<QDockWidget*>(panel);
    backdrop->place(panel, rect, radius, isDark(panel), dense);
}

QMdiSubWindow* GlassChrome::topDocument() const
{
    // Ask what is on top: activeSubWindow() is null while another application is in front, and
    // currentSubWindow() can be null while a document is still shown.
    const auto subWindows = mdiArea->subWindowList(QMdiArea::StackingOrder);
    for (auto it = subWindows.rbegin(); it != subWindows.rend(); ++it) {
        if (!(*it)->isHidden()) {
            return *it;
        }
    }
    return nullptr;
}

// The panels have fixed places. An earlier version could have left them anywhere.
void GlassChrome::fixPlace(QDockWidget* dock)
{
    if (dock->parentWidget() != window) {
        // It shares a floating window with other panels.
        if (window->isAncestorOf(dock)) {
            window->addDockWidget(Qt::BottomDockWidgetArea, dock);
        }
    }
    else if (window->dockWidgetArea(dock) == Qt::NoDockWidgetArea) {
        // Whoever made this never meant it to have a place in the main window.
        return;
    }
    constexpr auto mobile = QDockWidget::DockWidgetMovable | QDockWidget::DockWidgetFloatable;
    if (dock->features() & mobile) {
        dock->setFeatures(dock->features() & ~mobile);
    }
    if (dock->isFloating()) {
        dock->setFloating(false);
    }
}

void GlassChrome::updateRail()
{
    if (!rail || !placeholder || !window->isVisible()) {
        return;
    }
    rail->refresh();
    if (rail->isNeeded()) {
        QRect area = placeholder->geometry();
        area.setWidth(PanelRail::railWidth);
        if (rail->geometry() != area) {
            rail->setGeometry(area);
        }
    }
    if (rail->isHidden() == rail->isNeeded()) {
        rail->setVisible(rail->isNeeded());
        if (rail->isNeeded()) {
            rail->raise();
        }
    }
}

void GlassChrome::updateDocumentArea()
{
    if (!mdiArea) {
        return;
    }
    // The main window puts a panel below everything else when another one takes its place, and
    // leaves it there when it is alone again. The documents would cover its content then.
    const auto siblings = window->findChildren<QWidget*>(Qt::FindDirectChildrenOnly);
    if (mdiArea->parentWidget() == window && siblings.constFirst() != mdiArea) {
        mdiArea->lower();
    }
    // QMdiArea reserves a strip for its tabs at the bottom, although the status bar shows them.
    // Push that strip out of the free area.
    const auto tabBar = mdiArea->findChild<QTabBar*>();
    const int strip = tabBar ? tabBar->sizeHint().height() : 0;
    const auto top = topDocument();
    const auto style = top && top->widget() && documentStyle ? documentStyle(top->widget())
                                                             : DocumentStyle::Plain;
    const bool fullBleed = style == DocumentStyle::FullBleed;
    const QRect area = (fullBleed ? window->rect() : contentRect()).adjusted(0, 0, 0, strip);
    if (mdiArea->geometry() != area) {
        mdiArea->setGeometry(area);
    }

    const bool boxed = style == DocumentStyle::Boxed;
    if (boxed && !top->property("glassBox").toBool()) {
        // The style sheet takes away the background of the window and its content.
        top->setProperty("glassBox", true);
        QWidgetList widgets = top->findChildren<QWidget*>();
        widgets.prepend(top);
        for (auto widget : std::as_const(widgets)) {
            widget->style()->unpolish(widget);
            widget->style()->polish(widget);
        }
        // Keep square content clear of the round corners. The start page has a margin itself.
        if (top->layout() && top->widget()->objectName() != QLatin1String("StartView")) {
            constexpr int inset = 8;
            top->layout()->setContentsMargins(inset, inset + 2, inset, inset);
        }
    }
    // The other documents stay visible below the one on top and would shine through. A mask does
    // not hold back 3D views.
    const QRegion nothing(-1, -1, 1, 1);
    const auto subWindows = mdiArea->subWindowList();
    for (auto subWindow : subWindows) {
        auto view = qobject_cast<QMainWindow*>(subWindow->widget());
        if (auto content = view ? view->centralWidget() : nullptr) {
            content->setVisible(!boxed || subWindow == top);
        }
        if (boxed && subWindow != top) {
            subWindow->setMask(nothing);
        }
        else if (subWindow->mask() == nothing) {
            subWindow->clearMask();
        }
    }
    if (boxed && window->isVisible()) {
        // In line with the panels beside it
        constexpr int topGap = 2;
        documentBackdrop.placeBelowContent(
            window,
            contentRect().adjusted(0, topGap, 0, 0),
            dockRadius,
            isDark(window)
        );
    }
    else {
        documentBackdrop.remove();
    }
}

void GlassChrome::refresh()
{
    refreshPending = false;
    if (titleBar && window->isVisible()) {
        titleBar->place();
    }
    const auto docks = window->findChildren<QDockWidget*>();
    for (auto dock : docks) {
        if (panels.contains(dock)) {
            fixPlace(dock);
        }
    }
    updateRail();
    updateDocumentArea();
    if (window->isVisible()) {
        windowBackdrop.placeBehindWindow(window, GlassBackdrop::WindowKind::Main, 0, isDark(window));
    }
    const auto widgets = panels.keys();
    for (auto panel : widgets) {
        updatePanel(static_cast<QWidget*>(panel));
        if (auto dock = qobject_cast<QDockWidget*>(panel)) {
            if (auto header = qobject_cast<PanelHeader*>(dock->titleBarWidget())) {
                header->refresh();
            }
        }
    }
    // The theme may change while a dialog is open.
    const auto open = popups.keys();
    for (auto popup : open) {
        if (static_cast<QWidget*>(popup)->isVisible()) {
            updatePopup(static_cast<QWidget*>(popup));
        }
    }
}

void GlassChrome::scheduleRefresh()
{
    if (!refreshPending) {
        refreshPending = true;
        QTimer::singleShot(0, this, &GlassChrome::refresh);
    }
}

bool GlassChrome::isFree(const QPoint& pos) const
{
    if (!window->rect().contains(pos) || contentRect().contains(pos)) {
        return false;
    }
    for (auto it = panels.cbegin(); it != panels.cend(); ++it) {
        auto panel = static_cast<QWidget*>(it.key());
        if (panel->isVisible() && !panel->isWindow() && panel->geometry().contains(pos)) {
            return false;
        }
    }
    return true;
}

// The gaps between dock widgets are the main window's resize handles, but the document
// area now covers them. Hand the mouse back to the main window there.
bool GlassChrome::handleSeparator(QWidget* target, QMouseEvent* event)
{
    const QPoint pos = window->mapFromGlobal(event->globalPosition().toPoint());
    const bool inDocumentArea = mdiArea && (target == mdiArea || mdiArea->isAncestorOf(target));

    auto forward = [&](QEvent::Type type) {
        QMouseEvent copy(
            type,
            pos,
            event->globalPosition(),
            event->button(),
            event->buttons(),
            event->modifiers()
        );
        copy.ignore();
        window->removeEventFilter(this);
        const bool used = static_cast<QObject*>(window)->event(&copy) && copy.isAccepted();
        window->installEventFilter(this);
        return used;
    };
    auto setCursor = [this](bool on, Qt::CursorShape shape = Qt::ArrowCursor) {
        if (separatorCursor && !on) {
            QGuiApplication::restoreOverrideCursor();
        }
        else if (!separatorCursor && on) {
            QGuiApplication::setOverrideCursor(shape);
        }
        separatorCursor = on;
    };

    if (movingSeparator) {
        forward(event->type());
        if (event->type() == QEvent::MouseButtonRelease) {
            movingSeparator = false;
            setCursor(false);
        }
        return true;
    }

    const bool candidate = inDocumentArea && isFree(pos);
    if (event->type() == QEvent::MouseMove && event->buttons() == Qt::NoButton) {
        Qt::CursorShape shape = Qt::ArrowCursor;
        if (candidate) {
            QHoverEvent hover(QEvent::HoverMove, pos, event->globalPosition(), pos);
            static_cast<QObject*>(window)->event(&hover);
            shape = window->cursor().shape();
        }
        setCursor(shape == Qt::SplitHCursor || shape == Qt::SplitVCursor, shape);
        return false;
    }
    if (candidate && event->type() == QEvent::MouseButtonPress
        && event->button() == Qt::LeftButton && forward(event->type())) {
        movingSeparator = true;
        return true;
    }
    return false;
}

bool GlassChrome::eventFilter(QObject* object, QEvent* event)
try {
    switch (event->type()) {
        case QEvent::MouseMove:
        case QEvent::MouseButtonPress:
        case QEvent::MouseButtonRelease:
            if (object->isWidgetType() && object != window) {
                return handleSeparator(static_cast<QWidget*>(object), static_cast<QMouseEvent*>(event));
            }
            break;
        case QEvent::Paint:
            if (object->isWidgetType() && coversCell(static_cast<QWidget*>(object))) {
                clearBelow(
                    static_cast<QWidget*>(object),
                    static_cast<QPaintEvent*>(event)->region()
                );
                break;
            }
            if (object->parent() == window && qobject_cast<QTabBar*>(object)) {
                // The panel headers show the tabs of the main window. What is left of the real
                // ones is a thin line.
                return true;
            }
            if (titleBar && object->parent() == window && qobject_cast<QStatusBar*>(object)) {
                // The title bar shows the messages.
                return true;
            }
            break;
        case QEvent::SafeAreaMarginsChange:
            scheduleRefresh();
            break;
        case QEvent::ActionAdded:
        case QEvent::ActionRemoved:
            if (auto button = qobject_cast<QAbstractButton*>(object)) {
                markMenuButton(button);
            }
            break;
        case QEvent::Polish:
            if (object->isWidgetType()) {
                adoptPopup(static_cast<QWidget*>(object));
                if (auto button = qobject_cast<QAbstractButton*>(object)) {
                    markMenuButton(button);
                }
                if (auto box = qobject_cast<QAbstractSpinBox*>(object)) {
                    indentNumber(box);
                }
            }
            break;
        case QEvent::ChildAdded:
        case QEvent::ChildPolished:
            if (auto dialog = qobject_cast<QDialog*>(object)) {
                // Dialogs get polished after their window was created, which is too late.
                // This comes while they are being filled.
                adoptPopup(dialog);
            }
            if (object == window) {
                auto child = static_cast<QChildEvent*>(event)->child();
                if (isPanel(child)) {
                    adopt(static_cast<QWidget*>(child));
                }
            }
            break;
        case QEvent::Move:
        case QEvent::Resize:
        case QEvent::Show:
        case QEvent::Hide:
        case QEvent::ParentChange:
        case QEvent::WinIdChange:
        case QEvent::ZOrderChange:
        case QEvent::LayoutRequest:
        case QEvent::StyleChange:
        case QEvent::PaletteChange:
            if (event->type() == QEvent::Show && popups.contains(object)) {
                updatePopup(static_cast<QWidget*>(object));
            }
            if (panels.contains(object)) {
                // Qt turns this on again whenever a panel is torn off.
                static_cast<QWidget*>(object)
                    ->setAttribute(Qt::WA_ContentsMarginsRespectsSafeArea, false);
            }
            if (object == window || object == placeholder || panels.contains(object)) {
                scheduleRefresh();
            }
            break;
        default:
            break;
    }
    return QObject::eventFilter(object, event);
}
catch (...) {
    Base::reportUnhandledException();
    return false;
}
