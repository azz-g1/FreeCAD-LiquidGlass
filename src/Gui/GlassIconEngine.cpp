// SPDX-License-Identifier: LGPL-2.1-or-later

#include <algorithm>

#include <QDir>
#include <QFile>
#include <QFileInfo>
#include <QPainter>
#include <QPixmapCache>

#include <Base/Color.h>

#include "Application.h"
#include "BitmapFactory.h"
#include "GlassIconEngine.h"
#include "MainWindow.h"
#include "StyleParameters/ParameterManager.h"

using namespace Gui;

namespace
{

DEFINE_STYLE_PARAMETER(TextForegroundColor, Base::Color(0.0F, 0.0F, 0.0F));

// The colors that the files may use, and what the dark theme shows instead
const ColorMap& darkColors()
{
    static const ColorMap colors {
        {0x1d1d1f, 0xf5f5f7},  // existing material and references
        {0x0068d6, 0x8ac8ff},  // what the tool adds
        {0xd1242f, 0xffa8a0},  // what the tool removes
    };
    return colors;
}

bool isDarkTheme()
{
    if (!Application::Instance) {
        return false;
    }
    const auto text = Application::Instance->styleParameterManager()->resolve(TextForegroundColor);
    return text.asValue<QColor>().lightness() > 127;
}

}  // namespace

GlassIconEngine::GlassIconEngine(const QString& fileName)
    : fileName(fileName)
{
    QFile file(fileName);
    if (file.open(QFile::ReadOnly | QFile::Text)) {
        contents = file.readAll();
    }
}

QString GlassIconEngine::findFile(const QString& name)
{
    const auto window = getMainWindow();
    if (name.isEmpty() || !window || !window->property("liquidGlass").toBool()) {
        return {};
    }
    const QString file = QStringLiteral(":/icons/liquid-glass/%1.svg").arg(name);
    if (!QFile::exists(file)) {
        return {};
    }
    const QStringList paths = BitmapFactory().getPaths();
    const bool replacedByUser = std::ranges::any_of(paths, [&name](const QString& path) {
        return !path.startsWith(QLatin1Char(':'))
            && !QDir(path).entryList({name + QStringLiteral(".*")}, QDir::Files).isEmpty();
    });
    return replacedByUser ? QString() : file;
}

void GlassIconEngine::paint(QPainter* painter, const QRect& rect, QIcon::Mode mode, QIcon::State state)
{
    const qreal ratio = painter->device()->devicePixelRatioF();
    painter->drawPixmap(rect, pixmap(rect.size() * ratio, mode, state));
}

QPixmap GlassIconEngine::pixmap(const QSize& size, QIcon::Mode mode, QIcon::State /*state*/)
{
    const bool dark = isDarkTheme();
    const bool disabled = mode == QIcon::Disabled;
    const QString cacheKey = QStringLiteral("GlassIcon_%1_%2x%3_%4%5")
                                 .arg(fileName)
                                 .arg(size.width())
                                 .arg(size.height())
                                 .arg(int(dark))
                                 .arg(int(disabled));
    QPixmap result;
    if (QPixmapCache::find(cacheKey, &result)) {
        return result;
    }

    result = BitmapFactory().pixmapFromSvg(contents, size, dark ? darkColors() : ColorMap());
    if (disabled) {
        constexpr qreal faint = 0.4;
        QPixmap dimmed(result.size());
        dimmed.fill(Qt::transparent);
        QPainter painter(&dimmed);
        painter.setOpacity(faint);
        painter.drawPixmap(0, 0, result);
        painter.end();
        result = dimmed;
    }
    QPixmapCache::insert(cacheKey, result);
    return result;
}

QList<QSize> GlassIconEngine::availableSizes(QIcon::Mode /*mode*/, QIcon::State /*state*/)
{
    // The same as for the icons of the other themes
    constexpr int size = 64;
    return {QSize(size, size)};
}

QIconEngine* GlassIconEngine::clone() const
{
    return new GlassIconEngine(*this);
}

QString GlassIconEngine::key() const
{
    return QStringLiteral("GlassIconEngine");
}
