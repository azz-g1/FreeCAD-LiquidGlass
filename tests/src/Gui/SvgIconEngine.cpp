// SPDX-License-Identifier: LGPL-2.1-or-later

#include <QImage>
#include <QTemporaryFile>
#include <QTest>

#include <Gui/Application.h>
#include <Gui/BitmapFactory.h>
#include <Gui/SvgIconEngine.h>
#include <src/App/InitApplication.h>

// NOLINTBEGIN(readability-magic-numbers)

class testSvgIconEngine: public QObject
{
    Q_OBJECT

public:
    testSvgIconEngine()
    {
        tests::initApplication();
        if (!Gui::Application::Instance) {
            new Gui::Application(/*GUIenabled=*/false);
        }
    }

private Q_SLOTS:

    // At 40 pixels the edge lies between two pixels. Scaling a pixmap of 64 pixels would blur it.
    void test_EdgesAreSharpAtEverySize()  // NOLINT
    {
        QTemporaryFile file;
        QVERIFY(file.open());
        file.write(
            "<svg xmlns=\"http://www.w3.org/2000/svg\" viewBox=\"0 0 64 64\">"
            "<path d=\"M0,0 H24 V64 H0 Z\" fill=\"#3465a4\"/></svg>"
        );
        file.close();
        const QIcon icon(new Gui::SvgIconEngine(file.fileName()));

        const QImage image = icon.pixmap(QSize(20, 20), 2.0).toImage();
        QCOMPARE(image.size(), QSize(40, 40));
        QCOMPARE(image.pixelColor(14, 20), QColor(0x34, 0x65, 0xa4));
        QCOMPARE(image.pixelColor(15, 20).alpha(), 0);
    }

    // The menus of macOS ask for all these sizes, hundreds of times on each change of the workbench.
    void test_MenusGetSmallIconsAndPicturesLargeOnes()  // NOLINT
    {
        QTemporaryFile file;
        QVERIFY(file.open());
        file.write(
            "<svg xmlns=\"http://www.w3.org/2000/svg\" viewBox=\"0 0 64 64\">"
            "<path d=\"M0,0 H24 V64 H0 Z\" fill=\"#3465a4\"/></svg>"
        );
        file.close();
        const QIcon icon(new Gui::SvgIconEngine(file.fileName()));
        QCOMPARE(icon.availableSizes(), QList<QSize>({QSize(16, 16)}));
        QCOMPARE(Gui::BitmapFactoryInst::pictureSize(icon), QSize(64, 64));

        for (int side : {16, 64, 100}) {
            const QIcon fixed(QPixmap(side, side));
            QCOMPARE(Gui::BitmapFactoryInst::pictureSize(fixed), QSize(side, side));
        }
        QVERIFY(Gui::BitmapFactoryInst::pictureSize(QIcon()).isEmpty());
    }

    void test_DrawsEachIconOnce()  // NOLINT
    {
        QTemporaryFile file;
        QVERIFY(file.open());
        file.write(
            "<svg xmlns=\"http://www.w3.org/2000/svg\" viewBox=\"0 0 64 64\">"
            "<path d=\"M0,0 H24 V64 H0 Z\" fill=\"#3465a4\"/></svg>"
        );
        file.close();
        Gui::SvgIconEngine first(file.fileName());
        Gui::SvgIconEngine second(file.fileName());
        const QSize size(32, 32);
        for (auto mode : {QIcon::Normal, QIcon::Disabled}) {
            const auto key = first.pixmap(size, mode, QIcon::Off).cacheKey();
            QCOMPARE(second.pixmap(size, mode, QIcon::Off).cacheKey(), key);
        }
        const QImage normal = first.pixmap(size, QIcon::Normal, QIcon::Off).toImage();
        const QImage disabled = first.pixmap(size, QIcon::Disabled, QIcon::Off).toImage();
        QVERIFY(normal != disabled);

        // Another theme needs other disabled icons.
        const auto before = first.pixmap(size, QIcon::Disabled, QIcon::Off).cacheKey();
        const QPalette old = QApplication::palette();
        QApplication::setPalette(QPalette(Qt::darkRed));
        const auto after = first.pixmap(size, QIcon::Disabled, QIcon::Off).cacheKey();
        QApplication::setPalette(old);
        QVERIFY(before != after);
    }
};

// NOLINTEND(readability-magic-numbers)

QTEST_MAIN(testSvgIconEngine)

#include "SvgIconEngine.moc"
