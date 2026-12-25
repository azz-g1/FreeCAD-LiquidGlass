// SPDX-License-Identifier: LGPL-2.1-or-later

#include <algorithm>
#include <cstdlib>

#include <QEvent>
#include <QPropertyAnimation>
#include <QScrollBar>
#include <QTimer>
#include <QToolButton>
#include <QWheelEvent>

#include <Base/UnhandledException.h>

#include "SideScroller.h"

using namespace Gui;

namespace
{

constexpr int buttonWidth = 16;
constexpr int buttonGap = 2;

}  // namespace

SideScroller::SideScroller(const QString& toolTip, QWidget* parent)
    : QScrollArea(parent)
    , animation(new QPropertyAnimation(horizontalScrollBar(), "value", this))
    , settle(new QTimer(this))
{
    setFrameShape(QFrame::NoFrame);
    setFocusPolicy(Qt::NoFocus);
    setHorizontalScrollBarPolicy(Qt::ScrollBarAlwaysOff);
    setVerticalScrollBarPolicy(Qt::ScrollBarAlwaysOff);
    setSizePolicy(QSizePolicy::Expanding, QSizePolicy::Fixed);
    setWidgetResizable(true);
    viewport()->setAutoFillBackground(false);
    constexpr int duration = 220;
    animation->setDuration(duration);
    animation->setEasingCurve(QEasingCurve::OutCubic);

    // After swiping no item should stay cut off.
    constexpr int pause = 160;
    settle->setSingleShot(true);
    settle->setInterval(pause);
    connect(settle, &QTimer::timeout, this, [this]() {
        const int value = horizontalScrollBar()->value();
        scrollTo((value + itemWidth / 2) / itemWidth * itemWidth);
    });

    back = createButton(QStringLiteral("scrollLeft"), toolTip, -1);
    forward = createButton(QStringLiteral("scrollRight"), toolTip, 1);
    connect(horizontalScrollBar(), &QScrollBar::valueChanged, this, &SideScroller::updateButtons);
    connect(horizontalScrollBar(), &QScrollBar::rangeChanged, this, &SideScroller::updateButtons);
    updateButtons();
}

void SideScroller::setScrolling(bool on)
{
    scrolling = on;
    if (!on) {
        rewind();
    }
    const int space = on && itemWidth > 0 ? buttonWidth + buttonGap : 0;
    if (viewportMargins().left() != space) {
        setViewportMargins(space, 0, space, 0);
    }
    updateButtons();
}

void SideScroller::setItemWidth(int width)
{
    itemWidth = width;
}

int SideScroller::buttonSpace()
{
    return 2 * (buttonWidth + buttonGap);
}

void SideScroller::rewind()
{
    animation->stop();
    horizontalScrollBar()->setValue(0);
}

void SideScroller::showRange(int left, int right)
{
    const int value = horizontalScrollBar()->value();
    const int width = viewport()->width();
    if (left < value) {
        scrollTo(left);
    }
    else if (right > value + width) {
        scrollTo(right - width);
    }
}

void SideScroller::scrollTo(int value)
{
    auto bar = horizontalScrollBar();
    animation->stop();
    animation->setStartValue(bar->value());
    animation->setEndValue(std::clamp(value, 0, bar->maximum()));
    animation->start();
}

QSize SideScroller::sizeHint() const
{
    return minimumSizeHint();
}

QSize SideScroller::minimumSizeHint() const
{
    return {1, widget() ? widget()->minimumSizeHint().expandedTo(widget()->minimumSize()).height() : 1};
}

bool SideScroller::eventFilter(QObject* object, QEvent* event)
{
    if (object == widget() && event->type() == QEvent::LayoutRequest) {
        updateGeometry();
    }
    return QScrollArea::eventFilter(object, event);
}

void SideScroller::resizeEvent(QResizeEvent* event)
{
    QScrollArea::resizeEvent(event);
    updateButtons();
}

void SideScroller::wheelEvent(QWheelEvent* event)
try {
    auto bar = horizontalScrollBar();
    if (bar->maximum() == 0) {
        event->ignore();
        return;
    }
    // A wheel that only turns up and down moves the content sideways as well.
    const bool exact = !event->pixelDelta().isNull();
    const QPoint delta = exact ? event->pixelDelta() : event->angleDelta() / 2;
    const int distance = std::abs(delta.x()) > std::abs(delta.y()) ? delta.x() : delta.y();
    animation->stop();
    bar->setValue(bar->value() - distance);
    if (itemWidth > 0) {
        settle->start();
    }
    event->accept();
}
catch (...) {
    Base::reportUnhandledException();
}

QToolButton* SideScroller::createButton(const QString& name, const QString& toolTip, int direction)
{
    auto button = new QToolButton(this);
    button->setObjectName(name);
    button->setAutoRaise(true);
    button->setFocusPolicy(Qt::NoFocus);
    button->setToolTip(toolTip);
    button->hide();
    connect(button, &QToolButton::clicked, this, [this, direction]() {
        const bool running = animation->state() == QAbstractAnimation::Running;
        const int from = running ? animation->endValue().toInt() : horizontalScrollBar()->value();
        const int side = isRightToLeft() ? -direction : direction;
        // Without items some of the content stays in sight as a point of reference.
        const int step = itemWidth > 0 ? itemWidth : viewport()->width() * 4 / 5;
        scrollTo(from + side * step);
    });
    return button;
}

void SideScroller::updateButtons()
{
    const auto bar = horizontalScrollBar();
    const bool atStart = bar->value() <= bar->minimum();
    const bool atEnd = bar->value() >= bar->maximum();
    const bool showBack = scrolling && !(isRightToLeft() ? atEnd : atStart);
    const bool showForward = scrolling && !(isRightToLeft() ? atStart : atEnd);

    const int inset = itemWidth > 0 ? 2 : 4;
    const QRect area = rect();
    back->setGeometry(0, inset, buttonWidth, area.height() - 2 * inset);
    forward->setGeometry(area.width() - buttonWidth, inset, buttonWidth, area.height() - 2 * inset);
    back->setVisible(showBack);
    forward->setVisible(showForward);
    back->raise();
    forward->raise();
    if (itemWidth == 0 && (showBack || showForward)) {
        // The buttons lie over the ends of the content, which is cut off below them, as the
        // buttons are translucent.
        constexpr int covered = buttonWidth + buttonGap;
        viewport()->setMask(
            viewport()->rect().adjusted(showBack ? covered : 0, 0, showForward ? -covered : 0, 0)
        );
    }
    else {
        viewport()->clearMask();
    }
}
