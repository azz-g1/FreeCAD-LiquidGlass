// SPDX-License-Identifier: LGPL-2.1-or-later

#include <QApplication>
#include <QFile>
#include <QPainter>
#include <QPixmapCache>
#include <QStyle>
#include <QStyleOption>

#include "BitmapFactory.h"
#include "SvgIconEngine.h"

using namespace Gui;

SvgIconEngine::SvgIconEngine(const QString& fileName)
    : fileName(fileName)
{
    QFile file(fileName);
    if (file.open(QFile::ReadOnly | QFile::Text)) {
        contents = file.readAll();
    }
}

void SvgIconEngine::paint(QPainter* painter, const QRect& rect, QIcon::Mode mode, QIcon::State state)
{
    const qreal ratio = painter->device()->devicePixelRatioF();
    QPixmap image = pixmap(rect.size() * ratio, mode, state);
    image.setDevicePixelRatio(ratio);
    QRectF target(QPointF(), image.deviceIndependentSize());
    target.moveCenter(QRectF(rect).center());
    painter->drawPixmap(target.topLeft(), image);
}

QPixmap SvgIconEngine::pixmap(const QSize& size, QIcon::Mode mode, QIcon::State /*state*/)
{
    // A button that has no space yet asks for this.
    if (size.isEmpty()) {
        return {};
    }
    // All icons are square. The drawing must not be stretched if the space is not.
    const int side = qMin(size.width(), size.height());
    const QString cacheKey = QStringLiteral("SvgIcon_%1_%2").arg(side).arg(fileName);
    QPixmap result;
    if (!QPixmapCache::find(cacheKey, &result)) {
        result = BitmapFactory().pixmapFromSvg(contents, QSize(side, side));
        QPixmapCache::insert(cacheKey, result);
    }
    if (mode == QIcon::Normal) {
        return result;
    }
    // The same look as for icons made of pixmaps
    QStyleOption option;
    option.palette = QApplication::palette();
    return QApplication::style()->generatedIconPixmap(mode, result, &option);
}

QList<QSize> SvgIconEngine::availableSizes(QIcon::Mode /*mode*/, QIcon::State /*state*/)
{
    // The size that BitmapFactory uses for pixmaps
    constexpr int size = 64;
    return {QSize(size, size)};
}

QIconEngine* SvgIconEngine::clone() const
{
    return new SvgIconEngine(*this);
}

QString SvgIconEngine::key() const
{
    return QStringLiteral("SvgIconEngine");
}
