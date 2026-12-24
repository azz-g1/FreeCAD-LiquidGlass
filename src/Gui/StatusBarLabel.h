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

#pragma once

#include <QContextMenuEvent>
#include <QLabel>
#include <QList>
#include <QStringList>

#include <FCGlobal.h>

namespace Gui
{
/**
 * @brief Label for displaying information in the status bar
 *
 * A QLabel subclass whose right-click context menu lets the user toggle the
 * status-bar items. Visibility/persistence and the menu contents are owned by
 * MainWindow's status-bar registry; this class only forwards the request.
 *
 * Optional text elision: when an elide mode other than Qt::ElideNone is set the
 * label paints its text shortened to the current width and reports a small
 * horizontal minimum size, so the layout can shrink it under width pressure
 * (used for Preselection so it never crowds out Input Hints).
 *
 * Optional columns: a text that changes all the time, such as the coordinates below the pointer,
 * can be given in parts. Each part keeps its place while the others get longer or shorter.
 */
class GuiExport StatusBarLabel: public QLabel
{
    Q_OBJECT
public:
    explicit StatusBarLabel(QWidget* parent = nullptr);

    /// Enables horizontal text elision. Defaults to Qt::ElideNone (no elision).
    void setElideMode(Qt::TextElideMode mode);
    Qt::TextElideMode elideMode() const
    {
        return m_elideMode;
    }

    /// Shows the \a parts of the current text in columns until the text changes. The first one is
    /// aligned to the left, the numbers in the others to the right. Does nothing if the parts,
    /// joined by spaces, are not the text.
    void setColumns(const QStringList& parts);
    bool hasColumns() const;
    /// The space all columns need. It only grows until resetColumns() is called.
    int columnsWidth() const;
    void resetColumns();

    QSize minimumSizeHint() const override;

protected:
    void contextMenuEvent(QContextMenuEvent* event) override;
    void setVisible(bool visible) override;
    void paintEvent(QPaintEvent* event) override;

private:
    QFont columnFont() const;
    void paintColumns();

    Qt::TextElideMode m_elideMode = Qt::ElideNone;
    QStringList m_columns;
    QList<int> m_columnWidths;
};

}  // Namespace Gui
