// SPDX-License-Identifier: LGPL-2.1-or-later

#include <QApplication>
#include <QCache>
#include <QFile>
#include <QPainter>
#include <QStyle>
#include <QStyleOption>

#include "BitmapFactory.h"
#include "SvgIconEngine.h"

using namespace Gui;

namespace
{

/// Icons that were drawn already.
///
/// The menu bar of macOS asks for hundreds of icons again on each change of the workbench. They do
/// not fit into QPixmapCache, which all parts of the program share, and drawing them again takes
/// most of the time of such a change.
QCache<QString, QPixmap>& drawnIcons()
{
    constexpr int maxKiB = 32 * 1024;
    static QCache<QString, QPixmap> cache = []() {
        // Pixmaps must not outlive the application.
        qAddPostRoutine([]() { drawnIcons().clear(); });
        return QCache<QString, QPixmap>(maxKiB);
    }();
    return cache;
}

void keep(const QString& key, const QPixmap& icon)
{
    constexpr int bytesPerPixel = 4;
    constexpr int bytesPerKiB = 1024;
    const int cost = icon.width() * icon.height() * bytesPerPixel / bytesPerKiB;
    drawnIcons().insert(key, new QPixmap(icon), qMax(1, cost));
}

}  // namespace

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
    const QString normalKey = QStringLiteral("%1_%2").arg(side).arg(fileName);
    QPixmap normal;
    if (auto known = drawnIcons().object(normalKey)) {
        normal = *known;
    }
    else {
        normal = BitmapFactory().pixmapFromSvg(contents, QSize(side, side));
        keep(normalKey, normal);
    }
    if (mode == QIcon::Normal) {
        return normal;
    }
    // The same look as for icons made of pixmaps. It depends on the colors of the theme.
    QStyleOption option;
    option.palette = QApplication::palette();
    const QString modeKey
        = QStringLiteral("%1_%2_%3").arg(int(mode)).arg(option.palette.cacheKey()).arg(normalKey);
    if (auto known = drawnIcons().object(modeKey)) {
        return *known;
    }
    const QPixmap result = QApplication::style()->generatedIconPixmap(mode, normal, &option);
    keep(modeKey, result);
    return result;
}

QList<QSize> SvgIconEngine::availableSizes(QIcon::Mode /*mode*/, QIcon::State /*state*/)
{
    // The menus of macOS draw icons in this size and then show them with 16 points.
    constexpr int size = 16;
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
