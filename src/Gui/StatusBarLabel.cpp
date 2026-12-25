// SPDX-License-Identifier: LGPL-2.1-or-later
/****************************************************************************
 *                                                                          *
 *   Copyright (c) 2025 Benjamin Nauck <benjamin@nauck.se>                  *
 *                                                                          *
 *   This file is part of FreeCAD.                                          *
 *                                                                          *
 *   FreeCAD is free software: you can redistribute it and/or modify it     *
 *   under the terms of the GNU Lesser General Public License as            *
 *   published by the Free Software Foundation, either version 2.1 of the   *
 *   License, or (at your option) any later version.                        *
 *                                                                          *
 *   FreeCAD is distributed in the hope that it will be useful, but         *
 *   WITHOUT ANY WARRANTY; without even the implied warranty of             *
 *   MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the GNU       *
 *   Lesser General Public License for more details.                        *
 *                                                                          *
 *   You should have received a copy of the GNU Lesser General Public       *
 *   License along with FreeCAD. If not, see                                *
 *   <https://www.gnu.org/licenses/>.                                       *
 *                                                                          *
 ***************************************************************************/

#include <algorithm>

#include <QMenu>
#include <QClipboard>
#include <QApplication>
#include <QContextMenuEvent>
#include <QPainter>
#include <QPaintEvent>
#include <QPointer>
#include <QRegularExpression>
#include <QTimer>

#include <Base/UnhandledException.h>

#include "StatusBarLabel.h"
#include "MainWindow.h"

namespace Gui
{

namespace
{

/// \a text with room for a sign and three digits before the decimal point
QString withRoomForDigits(QString text)
{
    static const QRegularExpression integer(QStringLiteral("-?\\d+"));
    const auto match = integer.match(text);
    if (match.hasMatch()) {
        text.replace(match.capturedStart(), match.capturedLength(), QStringLiteral("-000"));
    }
    return text;
}

}  // namespace

StatusBarLabel::StatusBarLabel(QWidget* parent)
    : QLabel(parent)
{}

void StatusBarLabel::setElideMode(Qt::TextElideMode mode)
{
    if (m_elideMode == mode) {
        return;
    }
    m_elideMode = mode;
    updateGeometry();
    update();
}

void StatusBarLabel::setColumns(const QStringList& parts)
{
    m_columns = parts;
    if (!hasColumns()) {
        m_columns.clear();
        return;
    }
    if (m_columnWidths.size() != parts.size()) {
        m_columnWidths = QList<int>(parts.size(), 0);
    }
    const QFontMetrics metrics(columnFont());
    for (qsizetype i = 0; i < parts.size(); ++i) {
        int width = metrics.horizontalAdvance(parts[i]);
        if (i > 0) {
            width = std::max(width, metrics.horizontalAdvance(withRoomForDigits(parts[i])));
        }
        m_columnWidths[i] = std::max(m_columnWidths[i], width);
    }
    update();
}

bool StatusBarLabel::hasColumns() const
{
    return !m_columns.isEmpty() && m_columns.join(QLatin1Char(' ')) == text();
}

int StatusBarLabel::columnsWidth() const
{
    const int space = QFontMetrics(columnFont()).horizontalAdvance(QLatin1Char(' '));
    int width = 0;
    for (const int column : m_columnWidths) {
        width += column + space;
    }
    return width;
}

void StatusBarLabel::resetColumns()
{
    m_columnWidths.clear();
    if (hasColumns()) {
        setColumns(QStringList(m_columns));
    }
}

QFont StatusBarLabel::columnFont() const
{
    QFont result = font();
#if QT_VERSION >= QT_VERSION_CHECK(6, 7, 0)
    // All digits get the same width.
    result.setFeature("tnum", 1);
#endif
    return result;
}

void StatusBarLabel::paintColumns()
{
    QPainter painter(this);
    painter.setFont(columnFont());
    const QFontMetrics metrics = painter.fontMetrics();
    const int space = metrics.horizontalAdvance(QLatin1Char(' '));
    const QRect area = contentsRect();
    // Only the first part gets shorter where the space does not suffice.
    const int missing = std::max(0, columnsWidth() - area.width());
    int left = area.left();
    for (qsizetype i = 0; i < m_columns.size(); ++i) {
        const int width = std::max(0, m_columnWidths[i] - (i == 0 ? missing : 0));
        const QRect column(left, area.top(), width, area.height());
        const auto side = i == 0 ? Qt::AlignLeft : Qt::AlignRight;
        const QString part = i == 0 ? metrics.elidedText(m_columns[i], m_elideMode, width)
                                    : m_columns[i];
        painter.drawText(column, static_cast<int>(side | Qt::AlignVCenter), part);
        left += width + space;
    }
}

QSize StatusBarLabel::minimumSizeHint() const
{
    if (m_elideMode == Qt::ElideNone) {
        return QLabel::minimumSizeHint();
    }
    // Elidable labels must be allowed to shrink horizontally so the layout can
    // give priority to neighbours with a real minimum (Input Hints, Quick Measure).
    return QSize(0, QLabel::minimumSizeHint().height());
}

void StatusBarLabel::paintEvent(QPaintEvent* event)
{
    if (hasColumns()) {
        paintColumns();
        return;
    }
    if (m_elideMode == Qt::ElideNone) {
        if (!toolTip().isEmpty()) {
            setToolTip(QString());
        }
        QLabel::paintEvent(event);
        return;
    }

    QPainter painter(this);
    const QString elided = fontMetrics().elidedText(text(), m_elideMode, contentsRect().width());

    // when the text doesn't fit, show full string on hover. cleared when it fits
    // so a fully visible label doesn't get a tooltip repeating itself
    const QString tip = (elided != text()) ? text() : QString();
    if (toolTip() != tip) {
        setToolTip(tip);
    }

    painter.drawText(contentsRect(), static_cast<int>(alignment()), elided);
}

void StatusBarLabel::contextMenuEvent(QContextMenuEvent* event)
try {
    event->accept();

    const QPoint globalPos = event->globalPos();
    QPointer<StatusBarLabel> self(this);
    QTimer::singleShot(0, this, [self, globalPos]() {
        if (!self) {
            return;
        }
        QMenu menu(self);
        if (auto* mw = getMainWindow()) {
            mw->buildStatusBarContextMenu(menu);
        }
        if (self->textInteractionFlags() & Qt::TextSelectableByMouse) {
            menu.addSeparator();
            menu.addAction(tr("Copy"), [self]() {
                if (self) {
                    QApplication::clipboard()->setText(self->selectedText());
                }
            });
            menu.addAction(tr("Select All"), [self]() {
                if (self) {
                    self->setSelection(0, self->text().length());
                }
            });
        }
        menu.exec(globalPos);
    });
}
catch (...) {
    Base::reportUnhandledException();
}

void StatusBarLabel::setVisible(bool visible)
{
    if (!visible) {
        clear();  // Drop stale text while hidden
    }
    QLabel::setVisible(visible);
}

}  // namespace Gui
