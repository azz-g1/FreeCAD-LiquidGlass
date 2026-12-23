// SPDX-License-Identifier: LGPL-2.1-or-later

#pragma once

#include <functional>
#include <memory>

#include <QHash>
#include <QObject>
#include <QPointer>
#include <QRect>

#include <FCGlobal.h>

class QDockWidget;
class QMainWindow;
class QMdiArea;
class QMdiSubWindow;
class QMouseEvent;
class QWidget;

namespace Gui
{

/** Native half of the glass chrome: one Liquid Glass view behind one panel.
 *
 * The panel must be a native child widget. The glass view is its sibling, placed
 * directly below it, so it refracts whatever the window shows underneath.
 */
class GlassBackdrop
{
public:
    GlassBackdrop();
    ~GlassBackdrop();
    GlassBackdrop(const GlassBackdrop&) = delete;
    GlassBackdrop& operator=(const GlassBackdrop&) = delete;

    static bool isSupported();

    /// What a window behind which the desktop shines through is used for.
    enum class WindowKind
    {
        Main,
        Panel,
        Dialog,
        Menu
    };

    /// Places the glass below \a panel. \a rect is in the coordinates of the panel's top-level window.
    /// \a dense dims what shines through, for panels that hold a lot of text.
    void place(QWidget* panel, const QRect& rect, qreal radius, bool dark, bool dense);
    /// Places the glass below everything that \a window paints itself, for a document without
    /// a native view. \a rect is in window coordinates.
    void placeBelowContent(QWidget* window, const QRect& rect, qreal radius, bool dark);
    /// Fills \a window with the system's window material, below everything Qt paints.
    /// A \a radius above 0 rounds the corners, for windows without a native frame.
    void placeBehindWindow(QWidget* window, WindowKind kind, qreal radius, bool dark);
    void remove();

    /// Hides the title that the system draws into the title bar of \a window.
    static void hideTitle(QWidget* window);
    /// Shows the icon of the app bundle in the alerts of the system.
    static void useBundleIcon();
    /// Returns how far the buttons at the left end of the title bar reach.
    static int windowButtonsWidth(QWidget* window);
    /// Handles the current mouse press as one on the title bar: moves the window, or does what
    /// the user has chosen for a double click.
    static void pressTitle(QWidget* window);
    /// True if the user has asked the system for less animation.
    static bool reduceMotion();
    /// True if the user has asked the system for less transparency. All backdrops are opaque then,
    /// from the next time they are placed.
    static bool reduceTransparency();
    /// Calls \a changed whenever the user changes one of these settings, as long as \a owner exists.
    static void watchDisplayOptions(QObject* owner, std::function<void()> changed);

private:
    struct Private;
    std::unique_ptr<Private> d;
};

class PanelRail;
class TitleBar;

/** Lets the document area fill the whole main window and turns the tool bars and
 * dock widgets around it into Liquid Glass panels floating above it. Dialogs, menus and
 * drop-down lists become translucent as well.
 */
class GuiExport GlassChrome: public QObject
{
    Q_OBJECT

public:
    /// The free space above the glass of the status bar, as below the ribbon
    static constexpr int statusBarGap = 5;

    /// True on systems that provide Liquid Glass (macOS 26 or later).
    static bool isSupported();
    /// Lets \a widget with its new content appear softly instead of all at once.
    static void fadeIn(QWidget* widget);

    /// Takes over the central area of \a window. Must run before the window is shown.
    GlassChrome(QMainWindow* window, QMdiArea* mdiArea);
    ~GlassChrome() override;

    enum class DocumentStyle
    {
        Plain,
        FullBleed,  ///< extends below the panels, as a 3D view can
        Boxed       ///< transparent, lies on a glass panel of its own
    };

    /// Tells how the content of a document window is shown.
    void setDocumentStyle(std::function<DocumentStyle(const QWidget*)> style);

    /// Gives glass to a document that is about to get a window of its own.
    void adoptWindow(QWidget* widget);

    /// Lets \a bar take the place of the system's title bar.
    void setTitleBar(TitleBar* bar);

    /// The part of the main window that no panel covers, in main window coordinates.
    QRect contentRect() const;

    /// Repositions the document area and all glass panels.
    void refresh();

    bool eventFilter(QObject* object, QEvent* event) override;

private:
    void adopt(QWidget* panel);
    void adoptPopup(QWidget* popup);
    void showOnGlass(QWidget* widget);
    void updatePopup(QWidget* popup);
    void updatePanel(QWidget* panel);
    QMdiSubWindow* topDocument() const;
    void updateDocumentArea();
    void updateRail();
    void fixPlace(QDockWidget* dock);
    void scheduleRefresh();
    bool handleSeparator(QWidget* target, QMouseEvent* event);
    bool isFree(const QPoint& pos) const;

    QMainWindow* window;
    GlassBackdrop windowBackdrop;
    GlassBackdrop documentBackdrop;
    QPointer<QMdiArea> mdiArea;
    QPointer<QWidget> placeholder;
    QPointer<TitleBar> titleBar;
    QPointer<PanelRail> rail;
    QHash<QObject*, std::shared_ptr<GlassBackdrop>> panels;
    QHash<QObject*, std::shared_ptr<GlassBackdrop>> popups;
    std::function<DocumentStyle(const QWidget*)> documentStyle;
    bool refreshPending = false;
    bool movingSeparator = false;
    bool separatorCursor = false;
};

}  // namespace Gui
