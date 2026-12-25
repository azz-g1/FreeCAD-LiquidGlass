// SPDX-License-Identifier: LGPL-2.1-or-later

#include <algorithm>

#include <QEvent>
#include <QHBoxLayout>
#include <QLabel>
#include <QMainWindow>
#include <QMouseEvent>
#include <QStatusBar>
#include <QWindow>

#include <Base/UnhandledException.h>

#include "GlassChrome.h"
#include "StatusBarLabel.h"
#include "TitleBar.h"

using namespace Gui;

namespace
{

constexpr int minHeight = 30;
constexpr int sideMargin = 12;
constexpr int gap = 16;

int textWidth(const QLabel* label)
{
    return label->text().isEmpty() ? 0 : label->fontMetrics().horizontalAdvance(label->text()) + 2;
}

}  // namespace

TitleBar::TitleBar(QMainWindow* window)
    : QWidget(window)
    , window(window)
    , title(new StatusBarLabel(this))
    , status(new StatusBarLabel(this))
    , tools(new QWidget(this))
    , row(new QHBoxLayout(tools))
{
    row->setContentsMargins(0, 0, 0, 0);
    row->setSpacing(1);
    // Python modules find the row by this name to add a tool.
    tools->setObjectName(QStringLiteral("titleBarTools"));
    title->setObjectName(QStringLiteral("windowTitle"));
    title->setTextFormat(Qt::PlainText);
    status->setTextFormat(Qt::PlainText);
    for (auto label : {title, status}) {
        label->setElideMode(Qt::ElideMiddle);
        // The window can be moved by its title.
        label->setAttribute(Qt::WA_TransparentForMouseEvents);
    }
    window->installEventFilter(this);
    updateTitle();
}

void TitleBar::setMessageLabel(StatusBarLabel* label)
{
    message = label;
    label->setParent(this);
    label->setAttribute(Qt::WA_TransparentForMouseEvents);
    label->show();
    arrange();
}

void TitleBar::setMessageColumns(const QStringList& parts)
{
    if (message) {
        message->setColumns(parts);
        arrange();
    }
}

void TitleBar::setStatusMessage(const QString& text)
{
    // Warnings and errors change the color of the status bar.
    const QColor color = window->statusBar()->palette().color(QPalette::WindowText);
    status->setStyleSheet(QStringLiteral("color: %1").arg(color.name()));
    status->setText(text);
    arrange();
}

QHBoxLayout* TitleBar::toolRow() const
{
    return row;
}

void TitleBar::place()
{
    GlassBackdrop::hideTitle(window);
    const auto handle = window->windowHandle();
    const int native = handle ? handle->safeAreaMargins().top() : 0;
    const int height = std::max(native, minHeight);
    QMargins margins = window->contentsMargins();
    // The window already keeps clear of its own title bar.
    const int missing = height - native;
    if (margins.top() != missing) {
        margins.setTop(missing);
        window->setContentsMargins(margins);
    }
    const int buttons = native > 0 ? GlassBackdrop::windowButtonsWidth(window) : 0;
    if (buttons != buttonsWidth) {
        buttonsWidth = buttons;
        arrange();
    }
    const QRect area(0, 0, window->width(), height);
    if (geometry() != area) {
        setGeometry(area);
    }
    raise();
}

void TitleBar::updateTitle()
{
    QString text = window->windowTitle();
    text.replace(
        QStringLiteral("[*]"),
        window->isWindowModified() ? QStringLiteral("*") : QString()
    );
    text = text.trimmed();
    if (message && title->text() != text) {
        // The names of another document have their own length.
        message->resetColumns();
    }
    title->setText(text);
    arrange();
}

void TitleBar::arrange()
{
    auto put = [this](QLabel* label, int left, int width) {
        const QRect area(left, 0, std::max(0, width), height());
        if (label->geometry() != area) {
            label->setGeometry(area);
        }
    };

    const int toolWidth = tools->sizeHint().width();
    const int toolLeft = width() - sideMargin / 2 - toolWidth;
    tools->setGeometry(toolLeft, 0, toolWidth, height());

    const int titleLeft = buttonsWidth + sideMargin;
    // A long name must not push the messages away from the middle.
    const int titleRight = std::min(width() / 3, toolLeft - gap);
    const int titleWidth = std::clamp(titleRight - titleLeft, 0, textWidth(title));
    put(title, titleLeft, titleWidth);

    // In the middle of the window, as long as the text fits between title and tools
    const int from = titleLeft + titleWidth + gap;
    const int space = std::max(0, toolLeft - gap - from);
    const bool hasStatus = !status->text().isEmpty();
    auto center = [&](QLabel* label, bool shown) {
        const int labelWidth = shown ? std::min(textWidth(label), space) : 0;
        put(label, std::clamp((width() - labelWidth) / 2, from, from + space - labelWidth), labelWidth);
    };
    center(status, hasStatus);
    if (message && message->hasColumns() && !hasStatus) {
        // The start depends on the window only, unless a long text needs more space.
        const int labelWidth = std::min(message->columnsWidth(), space);
        const int start = (width() - width() * 2 / 5) / 2;
        put(message, std::clamp(start, from, from + space - labelWidth), labelWidth);
    }
    else if (message) {
        center(message, !hasStatus);
    }
}

bool TitleBar::event(QEvent* event)
try {
    if (event->type() == QEvent::LayoutRequest) {
        // One of the texts or tools has changed.
        arrange();
    }
    return QWidget::event(event);
}
catch (...) {
    Base::reportUnhandledException();
    return true;
}

void TitleBar::resizeEvent(QResizeEvent* event)
{
    QWidget::resizeEvent(event);
    arrange();
}

void TitleBar::mousePressEvent(QMouseEvent* event)
try {
    if (event->button() == Qt::LeftButton) {
        GlassBackdrop::pressTitle(window);
    }
}
catch (...) {
    Base::reportUnhandledException();
}

void TitleBar::mouseDoubleClickEvent(QMouseEvent* event)
{
    mousePressEvent(event);
}

bool TitleBar::eventFilter(QObject* object, QEvent* event)
try {
    if (object == window
        && (event->type() == QEvent::WindowTitleChange || event->type() == QEvent::ModifiedChange)) {
        updateTitle();
    }
    return QWidget::eventFilter(object, event);
}
catch (...) {
    Base::reportUnhandledException();
    return false;
}
