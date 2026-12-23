// SPDX-License-Identifier: LGPL-2.1-or-later

#include <QImage>
#include <QTemporaryFile>
#include <QTest>

#include <Gui/Application.h>
#include <Gui/GlassIconEngine.h>
#include <Gui/StyleParameters/ParameterManager.h>
#include <src/App/InitApplication.h>

// NOLINTBEGIN(readability-magic-numbers)

class testGlassIconEngine: public QObject
{
    Q_OBJECT

public:
    testGlassIconEngine()
    {
        tests::initApplication();
        app = new Gui::Application(/*GUIenabled=*/false);
    }

private:
    static QColor center(const QIcon& icon, QIcon::Mode mode = QIcon::Normal)
    {
        const QImage image = icon.pixmap(QSize(16, 16), 1.0, mode).toImage();
        return image.pixelColor(8, 8);
    }

    void setTextColor(const char* color)
    {
        app->styleParameterManager()->addSource(new Gui::StyleParameters::InMemoryParameterSource(
            {{.name = "TextForegroundColor", .value = color}},
            {.name = "Test"}
        ));
        app->styleParameterManager()->reload();
    }

    Gui::Application* app;

private Q_SLOTS:

    void test_ColorsFollowTheTheme()  // NOLINT
    {
        QTemporaryFile file;
        QVERIFY(file.open());
        file.write(
            "<svg xmlns=\"http://www.w3.org/2000/svg\" viewBox=\"0 0 64 64\">"
            "<path d=\"M0,0 H64 V64 H0 Z\" fill=\"#0068d6\"/></svg>"
        );
        file.close();
        const QIcon icon(new Gui::GlassIconEngine(file.fileName()));

        setTextColor("#000000");
        QCOMPARE(center(icon), QColor(0x00, 0x68, 0xd6));
        QCOMPARE(center(icon).alpha(), 255);
        QVERIFY(center(icon, QIcon::Disabled).alpha() < 128);

        // The same icon, as a command keeps it when the theme changes
        setTextColor("#ffffff");
        QCOMPARE(center(icon), QColor(0x8a, 0xc8, 0xff));
    }
};

// NOLINTEND(readability-magic-numbers)

QTEST_MAIN(testGlassIconEngine)

#include "GlassIconEngine.moc"
