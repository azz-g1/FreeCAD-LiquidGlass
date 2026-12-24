// SPDX-License-Identifier: LGPL-2.1-or-later

#pragma once

#include <QPointer>
#include <QStringList>
#include <QWidget>

#include <FCGlobal.h>

class QHBoxLayout;
class QMainWindow;

namespace Gui
{

class StatusBarLabel;

/** What the glass interface shows in the title bar of the main window: the name of the application
 * and the document on the left, messages in the middle and a few tools on the right.
 */
class GuiExport TitleBar: public QWidget
{
    Q_OBJECT

public:
    explicit TitleBar(QMainWindow* window);

    /// Shows the text of \a label in the middle. The title bar becomes its parent.
    void setMessageLabel(StatusBarLabel* label);
    /// Shows the message in columns if it consists of \a parts, see StatusBarLabel::setColumns().
    /// It then starts at a fixed place, so that it can be read while the pointer moves.
    void setMessageColumns(const QStringList& parts);
    /// Shows \a text in place of the message label until it is empty.
    void setStatusMessage(const QString& text);
    /// The place for tools at the right end.
    QHBoxLayout* toolRow() const;
    /// Covers the title bar of the window. Without one, as in full screen mode, the
    /// window makes room at the top.
    void place();

    bool eventFilter(QObject* object, QEvent* event) override;

protected:
    bool event(QEvent* event) override;
    void resizeEvent(QResizeEvent* event) override;
    void mousePressEvent(QMouseEvent* event) override;
    void mouseDoubleClickEvent(QMouseEvent* event) override;

private:
    void updateTitle();
    void arrange();

    QMainWindow* window;
    StatusBarLabel* title;
    StatusBarLabel* status;
    QPointer<StatusBarLabel> message;
    QWidget* tools;
    QHBoxLayout* row;
    int buttonsWidth = 0;
};

}  // namespace Gui
