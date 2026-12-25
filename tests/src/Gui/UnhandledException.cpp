// SPDX-License-Identifier: LGPL-2.1-or-later

#include <stdexcept>
#include <string>
#include <vector>

#include <Inventor/SoDB.h>
#include <Inventor/events/SoMouseButtonEvent.h>
#include <Inventor/nodes/SoEventCallback.h>
#include <Inventor/nodes/SoSeparator.h>

#include <QCloseEvent>
#include <QPushButton>
#include <QTest>
#include <QTimer>

#include <CXX/Objects.hxx>

#include <Base/Console.h>
#include <Base/Exception.h>
#include <Base/Interpreter.h>
#include <Base/UnhandledException.h>
#include <App/Application.h>
#include <Gui/Command.h>
#include <Gui/MDIView.h>
#include <Gui/Quarter/Quarter.h>
#include <Gui/Quarter/QuarterWidget.h>

#include "GlassTestHelpers.h"

// Every one of these exceptions used to end the application, because the widgets of Qt cannot pass
// on an exception. So a failure of this test is a crash.

namespace
{

class ErrorCollector: public Base::ILogger
{
public:
    ErrorCollector()
    {
        bErr = true;
        Base::Console().attachObserver(this);
    }

    ~ErrorCollector() override
    {
        Base::Console().detachObserver(this);
    }

    void sendLog(
        const std::string& /*notifier*/,
        const std::string& message,
        Base::LogStyle level,
        Base::IntendedRecipient /*recipient*/,
        Base::ContentType /*content*/
    ) override
    {
        if (level == Base::LogStyle::Error) {
            errors.push_back(message);
        }
    }

    const char* name() override
    {
        return "ErrorCollector";
    }

    bool contains(const std::string& text) const
    {
        return count(text) > 0;
    }

    int count(const std::string& text) const
    {
        int number = 0;
        for (const auto& error : errors) {
            number += error.find(text) != std::string::npos ? 1 : 0;
        }
        return number;
    }

private:
    std::vector<std::string> errors;
};

class FailingButton: public QPushButton
{
public:
    void fail()
    {
        throw Base::RuntimeError("member slot failed");
    }

protected:
    void mouseDoubleClickEvent(QMouseEvent* /*event*/) override
    try {
        throw std::runtime_error("event handler failed");
    }
    catch (...) {
        Base::reportUnhandledException();
    }
};

class FailingView: public Gui::MDIView
{
public:
    FailingView()
        : MDIView(nullptr, nullptr)
    {}

    bool canClose() override
    {
        throw Base::RuntimeError("cannot ask");
    }
};

long exitCode = 0;

}  // namespace

class UnhandledExceptionTest: public QObject
{
    Q_OBJECT

public:
    UnhandledExceptionTest()
    {
        tests::initGuiApplication(home, /*guiEnabled=*/false);
    }

private Q_SLOTS:
    void clickRunsAllSlots()
    {
        ErrorCollector log;
        FailingButton button;
        bool reached = false;
        connect(&button, &QPushButton::clicked, &button, &FailingButton::fail);
        connect(&button, &QPushButton::clicked, &button, [] { throw 1; });
        connect(&button, &QPushButton::clicked, &button, [&reached] { reached = true; });

        QTest::mouseClick(&button, Qt::LeftButton);

        QVERIFY(reached);
        QVERIFY(log.contains("member slot failed"));
        QVERIFY(log.contains("unknown exception"));
    }

    void timer()
    {
        ErrorCollector log;
        QTimer::singleShot(0, [] { throw std::runtime_error("timer failed"); });
        QTRY_VERIFY(log.contains("timer failed"));
    }

    void eventHandler()
    {
        ErrorCollector log;
        FailingButton button;
        QTest::mouseDClick(&button, Qt::LeftButton);
        QVERIFY(log.contains("event handler failed"));
    }

    void repeatedErrorIsReportedOnce()
    {
        ErrorCollector log;
        QPushButton button;
        connect(&button, &QPushButton::clicked, &button, [] {
            throw std::runtime_error("again and again");
        });
        for (int i = 0; i < 20; ++i) {
            button.click();
        }
        QCOMPARE(log.count("again and again"), 1);
    }

    void pythonError()
    {
        ErrorCollector log;
        QPushButton button;
        connect(&button, &QPushButton::clicked, &button, [] {
            Base::PyGILStateLocker lock;
            throw Py::ValueError("python failed");
        });
        button.click();

        Base::PyGILStateLocker lock;
        QVERIFY(!PyErr_Occurred());
        QVERIFY(log.contains("python failed"));
    }

    void requestToExit()
    {
        Base::setExitHandler([](const Base::SystemExitException& e) { exitCode = e.getExitCode(); });
        QPushButton button;
        connect(&button, &QPushButton::clicked, &button, [] {
            Base::Interpreter().runString("import sys; sys.exit(7)");
        });
        button.click();
        Base::setExitHandler(nullptr);
        QCOMPARE(exitCode, 7L);
    }

    void viewStaysOpenWhenAskingFails()
    {
        ErrorCollector log;
        FailingView view;
        QCloseEvent event;
        QCoreApplication::sendEvent(&view, &event);
        QVERIFY(!event.isAccepted());
        QVERIFY(log.contains("cannot ask"));
    }

    void eventIn3DView()
    {
        SoDB::init();
        SIM::Coin3D::Quarter::Quarter::init();

        ErrorCollector log;
        SIM::Coin3D::Quarter::QuarterWidget widget;
        int calls = 0;
        auto root = new SoSeparator;
        auto callback = new SoEventCallback;
        callback->addEventCallback(
            SoMouseButtonEvent::getClassTypeId(),
            [](void* data, SoEventCallback* /*node*/) {
                if (++*static_cast<int*>(data) == 1) {
                    throw Base::RuntimeError("3D event failed");
                }
            },
            &calls
        );
        root->addChild(callback);
        widget.setSceneGraph(root);
        widget.resize(200, 200);

        QTest::mousePress(widget.viewport(), Qt::LeftButton);
        QVERIFY(log.contains("3D event failed"));

        // The view must still handle the next events
        const int before = calls;
        QTest::mouseRelease(widget.viewport(), Qt::LeftButton);
        QVERIFY(calls > before);
        widget.setSceneGraph(nullptr);
    }

    // Runs when the application quits
    void macroWithoutTextsIsSaved()
    {
        auto macro = new Gui::MacroCommand("Std_Macro_Test");
        macro->setScriptName("test.FCMacro");
        Gui::Application::Instance->commandManager().addCommand(macro);

        Gui::MacroCommand::save();

        auto group = App::GetApplication().GetParameterGroupByPath(
            "User parameter:BaseApp/Macro/Macros/Std_Macro_Test"
        );
        QCOMPARE(group->GetASCII("Script"), std::string("test.FCMacro"));
        QCOMPARE(group->GetASCII("Pixmap", "none"), std::string("none"));
    }

private:
    QTemporaryDir home;
};

QTEST_MAIN(UnhandledExceptionTest)

#include "UnhandledException.moc"
