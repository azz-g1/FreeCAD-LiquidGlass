// SPDX-License-Identifier: LGPL-2.1-or-later

#pragma once

#include <QByteArray>
#include <QIconEngine>
#include <QString>

#include <FCGlobal.h>

namespace Gui
{

/** Draws an icon of the glass interface in the colors of the current theme.
 *
 * The files are drawn in the colors of the light theme. The dark theme replaces them while
 * painting, so an icon that a command already holds follows when the theme changes.
 * src/Gui/Icons/liquid-glass.md describes how to draw such an icon.
 */
class GuiExport GlassIconEngine: public QIconEngine
{
public:
    explicit GlassIconEngine(const QString& fileName);

    /// Returns the file for the icon \a name, or nothing if the main window does not use the
    /// glass interface, there is no such file, or the user has an own icon with this name.
    static QString findFile(const QString& name);

    void paint(QPainter* painter, const QRect& rect, QIcon::Mode mode, QIcon::State state) override;
    QPixmap pixmap(const QSize& size, QIcon::Mode mode, QIcon::State state) override;
    QList<QSize> availableSizes(QIcon::Mode mode = QIcon::Normal, QIcon::State state = QIcon::Off) override;
    QIconEngine* clone() const override;
    QString key() const override;

private:
    QString fileName;
    QByteArray contents;
};

}  // namespace Gui
