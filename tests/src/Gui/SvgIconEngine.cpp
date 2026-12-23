// SPDX-License-Identifier: LGPL-2.1-or-later

#include <QImage>
#include <QTemporaryFile>
#include <QTest>

#include <Gui/Application.h>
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
};

// NOLINTEND(readability-magic-numbers)

QTEST_MAIN(testSvgIconEngine)

#include "SvgIconEngine.moc"
