// SPDX-License-Identifier: LGPL-2.1-or-later

#pragma once

#include <QByteArray>
#include <QIconEngine>
#include <QString>

#include <FCGlobal.h>

namespace Gui
{

/** Draws an SVG icon at exactly the size that is needed on the screen.
 *
 * An icon made of a pixmap has one fixed size and gets blurred when it is scaled to another.
 */
class GuiExport SvgIconEngine: public QIconEngine
{
public:
    explicit SvgIconEngine(const QString& fileName);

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
