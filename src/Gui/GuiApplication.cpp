/***************************************************************************
 *   Copyright (c) 2015 Werner Mayer <wmayer[at]users.sourceforge.net>     *
 *                                                                         *
 *   This file is part of the FreeCAD CAx development system.              *
 *                                                                         *
 *   This library is free software; you can redistribute it and/or         *
 *   modify it under the terms of the GNU Library General Public           *
 *   License as published by the Free Software Foundation; either          *
 *   version 2 of the License, or (at your option) any later version.      *
 *                                                                         *
 *   This library  is distributed in the hope that it will be useful,      *
 *   but WITHOUT ANY WARRANTY; without even the implied warranty of        *
 *   MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the         *
 *   GNU Library General Public License for more details.                  *
 *                                                                         *
 *   You should have received a copy of the GNU Library General Public     *
 *   License along with this library; see the file COPYING.LIB. If not,    *
 *   write to the Free Software Foundation, Inc., 59 Temple Place,         *
 *   Suite 330, Boston, MA  02111-1307, USA                                *
 *                                                                         *
 ***************************************************************************/


#include <FCConfig.h>

#ifdef FC_OS_WIN32
# include <Windows.h>
#elif defined(Q_OS_UNIX)
# include <sys/types.h>
# include <ctime>
# include <unistd.h>
#endif

#include <sstream>
#include <QAbstractSpinBox>
#include <QByteArray>
#include <QComboBox>
#include <QLineEdit>
#include <QTextStream>
#include <QFileInfo>
#include <QFileOpenEvent>
#include <QSessionManager>
#include <QThread>
#include <QTimer>


#include <QLocalServer>
#include <QLocalSocket>


#include <App/Application.h>
#include <Base/Console.h>
#include <Base/Exception.h>
#include <Base/UnhandledException.h>

#include "GuiApplication.h"
#include "Application.h"
#include "Command.h"
#include "MainWindow.h"
#include "SpaceballEvent.h"


using namespace Gui;

GUIApplication::GUIApplication(int& argc, char** argv)
    : GUIApplicationNativeEventAware(argc, argv)
{
    connect(
        this,
        &GUIApplication::commitDataRequest,
        this,
        &GUIApplication::commitData,
        Qt::DirectConnection
    );

    Base::setExitHandler(&GUIApplication::quitWithExitCode);
}

GUIApplication::~GUIApplication()
{
    Base::setExitHandler(nullptr);
}

void GUIApplication::quitWithExitCode(const Base::SystemExitException& e)
{
    auto app = qobject_cast<GUIApplication*>(QCoreApplication::instance());
    if (!app) {
        return;
    }

    const auto quit = [app, e]() {
        app->caughtException = std::make_shared<Base::SystemExitException>(e);
        QCoreApplication::exit(static_cast<int>(e.getExitCode()));
    };
    if (QThread::currentThread() == app->thread()) {
        quit();
    }
    else {
        QMetaObject::invokeMethod(app, quit, Qt::QueuedConnection);
    }
}

bool GUIApplication::notify(QObject* receiver, QEvent* event)
{
    if (!receiver) {
        Base::Console().log(
            "GUIApplication::notify: Unexpected null receiver, event type: {}\n",
            (int)event->type()
        );
        return false;
    }

    // https://github.com/FreeCAD/FreeCAD/issues/16905
    std::string exceptionWarning =
#if FC_DEBUG
        "Exceptions must be caught before they go through Qt."
        " Ignoring this will cause crashes on some systems.\n";
#else
        "";
#endif

    try {
        if (event->type() == Spaceball::ButtonEvent::ButtonEventType
            || event->type() == Spaceball::MotionEvent::MotionEventType) {
            return processSpaceballEvent(receiver, event);
        }
        else {
            return QApplication::notify(receiver, event);
        }
    }
    catch (const Base::SystemExitException& e) {
        quitWithExitCode(e);
        return true;
    }
    catch (const Base::Exception& e) {
        Base::Console().error(
            "Unhandled Base::Exception caught in GUIApplication::notify.\n"
            "The error message is: {}\n{}",
            e.what(),
            exceptionWarning
        );
    }
    catch (const std::exception& e) {
        Base::Console().error(
            "Unhandled std::exception caught in GUIApplication::notify.\n"
            "The error message is: {}\n{}",
            e.what(),
            exceptionWarning
        );
    }
    catch (...) {
        Base::Console().error(
            "Unhandled unknown exception caught in GUIApplication::notify.\n{}",
            exceptionWarning
        );
    }

    // Print some more information to the log file (if active) to ease bug fixing
    try {
        std::stringstream dump;
        dump << "The event type " << (int)event->type() << " was sent to "
             << receiver->metaObject()->className() << "\n";
        dump << "Object tree:\n";
        if (receiver->isWidgetType()) {
            QWidget* w = qobject_cast<QWidget*>(receiver);
            while (w) {
                dump << "\t";
                dump << w->metaObject()->className();
                QString name = w->objectName();
                if (!name.isEmpty()) {
                    dump << " (" << (const char*)name.toUtf8() << ")";
                }
                w = w->parentWidget();
                if (w) {
                    dump << " is child of\n";
                }
            }
            std::string str = dump.str();
            Base::Console().log("{}", str);
        }
    }
    catch (...) {
        Base::Console().log("Invalid recipient and/or event in GUIApplication::notify\n");
    }

    return true;
}

void GUIApplication::commitData(QSessionManager& manager)
{
#ifdef FC_OS_MACOSX
    // The Dock and a logout come here first, and then send the event QEvent::Quit. If the main
    // window quits on its own when it is closed, the system ends the program right there, in the
    // middle of closing, and the settings are lost.
    QWidget* mainWindow = Gui::getMainWindow();
    const QVariant quitOnClosed = mainWindow->property("QuitOnClosed");
    mainWindow->setProperty("QuitOnClosed", QVariant());
    closedForQuit = mainWindow->close();
    if (!closedForQuit) {
        // cancel the shutdown
        mainWindow->setProperty("QuitOnClosed", quitOnClosed);
        manager.release();
        manager.cancel();
    }
#else
    if (manager.allowsInteraction()) {
        if (!Gui::getMainWindow()->close()) {
            // cancel the shutdown
            manager.release();
            manager.cancel();
        }
    }
    else {
        // no user interaction allowed, thus close all documents and
        // the main window
        App::GetApplication().closeAllDocuments();
        Gui::getMainWindow()->close();
    }
#endif
}

bool GUIApplication::event(QEvent* ev)
try {
    if (ev->type() == QEvent::FileOpen) {
        // (macOS workaround when opening FreeCAD by opening a .FCStd file in 1.0)
        // With the current implementation of the splash screen boot procedure, Qt will
        // start an event loop before FreeCAD is fully initialized. This event loop will
        // process the QFileOpenEvent that is sent by macOS before the main window is ready.
        if (!Gui::getMainWindow()->property("eventLoop").toBool()) {
            // If we never reach this point when opening FreeCAD by double clicking an
            // .FCStd file, then the workaround isn't needed anymore and can be removed
            QEvent* eventCopy = new QFileOpenEvent(static_cast<QFileOpenEvent*>(ev)->file());
            QTimer::singleShot(0, [eventCopy, this]() {
                QCoreApplication::postEvent(this, eventCopy);
            });
            return true;
        }

        QString file = static_cast<QFileOpenEvent*>(ev)->file();
        QFileInfo fi(file);
        if (fi.suffix().toLower() == QLatin1String("fcstd")) {
            QByteArray fn = file.toUtf8();
            Application::Instance->open(fn, "FreeCAD");
            return true;
        }
    }

    const bool handled = GUIApplicationNativeEventAware::event(ev);
#ifdef FC_OS_MACOSX
    // When the Dock or a logout ends the program, the system calls exit() as soon as this event
    // is accepted. Then the event loop does not return, and what usually saves the settings after
    // it is never reached.
    if (ev->type() == QEvent::Quit && Application::Instance) {
        if (ev->isAccepted()) {
            saveSettings();
        }
        else if (closedForQuit) {
            // Another window stays open, but without the main window there is nothing to go on with.
            exit(0);
        }
    }
#endif
    return handled;
}
catch (...) {
    Base::reportUnhandledException();
    return true;
}

void GUIApplication::saveSettings()
{
    try {
        MacroCommand::save();
        App::Application::saveParameters();
    }
    catch (const Base::Exception& e) {
        Base::Console().error("Saving the settings failed: {}\n", e.what());
    }
    catch (const std::exception& e) {
        Base::Console().error("Saving the settings failed: {}\n", e.what());
    }
}

// ----------------------------------------------------------------------------

class GUISingleApplication::Private
{
public:
    explicit Private(GUISingleApplication* q_ptr)
        : q_ptr(q_ptr)
        , timer(new QTimer(q_ptr))
    {
        timer->setSingleShot(true);
        std::string exeName = App::Application::getExecutableName();
        serverName = QString::fromStdString(exeName);
    }

    ~Private()
    {
        if (server) {
            server->close();
        }
        delete server;
    }

    void setupConnection()
    {
        QLocalSocket socket;
        socket.connectToServer(serverName);
        if (socket.waitForConnected(1000)) {
            this->running = true;
        }
        else {
            startServer();
        }
    }

    void startServer()
    {
        // Start a QLocalServer to listen for connections
        server = new QLocalServer();
        QObject::connect(
            server,
            &QLocalServer::newConnection,
            q_ptr,
            &GUISingleApplication::receiveConnection
        );
        // first attempt
        if (!server->listen(serverName)) {
            if (server->serverError() == QAbstractSocket::AddressInUseError) {
                // second attempt
                server->removeServer(serverName);
                server->listen(serverName);
            }
        }
        if (server->isListening()) {
            Base::Console().log("Local server '{}' started\n", qPrintable(serverName));
        }
        else {
            Base::Console().log("Local server '{}' failed to start\n", qPrintable(serverName));
        }
    }

    GUISingleApplication* q_ptr;
    QTimer* timer;
    QLocalServer* server {nullptr};
    QString serverName;
    QList<QString> messages;
    bool running {false};
};

GUISingleApplication::GUISingleApplication(int& argc, char** argv)
    : GUIApplication(argc, argv)
    , d_ptr(new Private(this))
{
    d_ptr->setupConnection();
    connect(d_ptr->timer, &QTimer::timeout, this, &GUISingleApplication::processMessages);
}

GUISingleApplication::~GUISingleApplication() = default;

bool GUISingleApplication::isRunning() const
{
    return d_ptr->running;
}

bool GUISingleApplication::sendMessage(const QString& message, int timeout)
{
    QLocalSocket socket;
    bool connected = false;
    for (int i = 0; i < 2; i++) {
        socket.connectToServer(d_ptr->serverName);
        connected = socket.waitForConnected(timeout / 2);
        if (connected || i > 0) {
            break;
        }
        int ms = 250;
#if defined(Q_OS_WIN)
        Sleep(DWORD(ms));
#else
        usleep(ms * 1000);
#endif
    }
    if (!connected) {
        return false;
    }

    QTextStream ts(&socket);
    ts.setEncoding(QStringConverter::Utf8);
    ts << message << Qt::endl;

    return socket.waitForBytesWritten(timeout);
}

void GUISingleApplication::readFromSocket()
{
    auto socket = qobject_cast<QLocalSocket*>(sender());
    if (socket) {
        QTextStream in(socket);
        in.setEncoding(QStringConverter::Utf8);
        while (socket->canReadLine()) {
            d_ptr->timer->stop();
            QString message = in.readLine();
            Base::Console().log("Received message: {}\n", message.toStdString());
            d_ptr->messages.push_back(message);
            d_ptr->timer->start(1000);
        }
    }
}

void GUISingleApplication::receiveConnection()
{
    QLocalSocket* socket = d_ptr->server->nextPendingConnection();
    if (!socket) {
        return;
    }

    connect(socket, &QLocalSocket::disconnected, socket, &QLocalSocket::deleteLater);
    connect(socket, &QLocalSocket::readyRead, this, &GUISingleApplication::readFromSocket);
}

void GUISingleApplication::processMessages()
{
    QList<QString> msg = d_ptr->messages;
    d_ptr->messages.clear();
    Q_EMIT messageReceived(msg);
}

// ----------------------------------------------------------------------------

WheelEventFilter::WheelEventFilter(QObject* parent)
    : QObject(parent)
    , hGrp(App::GetApplication().GetParameterGroupByPath("User parameter:BaseApp/Preferences/General"))
{}

bool WheelEventFilter::isEnabled() const
{
    return hGrp->GetBool("ComboBoxWheelEventFilter", true);
}

namespace
{
// Marks the widgets whose focus policy this filter changed, so that turning the preference off
// restores only those.
const char* wheelFocusDowngraded = "_fc_wheelFocusDowngraded";

// A wheel event goes to the widget under the cursor, which for a spin box or an editable combo box
// is its internal line edit. Qt propagates it to the parent only for spontaneous events, so pick
// the widget of interest here.
QWidget* wheelTarget(QObject* obj)
{
    auto* widget = qobject_cast<QWidget*>(obj);
    if (!widget) {
        return nullptr;
    }
    if (qobject_cast<QAbstractSpinBox*>(widget) || qobject_cast<QComboBox*>(widget)) {
        return widget;
    }
    if (qobject_cast<QLineEdit*>(widget)) {
        QWidget* parent = widget->parentWidget();
        if (qobject_cast<QAbstractSpinBox*>(parent) || qobject_cast<QComboBox*>(parent)) {
            return parent;
        }
    }
    return nullptr;
}
}  // namespace

void WheelEventFilter::updateFocusPolicy(QWidget* widget) const
{
    if (isEnabled()) {
        if (widget->focusPolicy() == Qt::WheelFocus) {
            widget->setFocusPolicy(Qt::StrongFocus);
            widget->setProperty(wheelFocusDowngraded, true);
        }
    }
    else if (widget->property(wheelFocusDowngraded).toBool()) {
        widget->setFocusPolicy(Qt::WheelFocus);
        widget->setProperty(wheelFocusDowngraded, QVariant());
    }
}

bool WheelEventFilter::eventFilter(QObject* obj, QEvent* ev)
try {
    const QEvent::Type type = ev->type();
    if (type != QEvent::Wheel && type != QEvent::Show && type != QEvent::Polish) {
        return false;
    }

    QWidget* target = wheelTarget(obj);
    if (!target) {
        return false;
    }

    auto* sb = qobject_cast<QAbstractSpinBox*>(target);

    if (type != QEvent::Wheel) {
        // Polish as well as Show: a spin box shown before the filter is installed would keep
        // Qt::WheelFocus and defeat the filter.
        if (sb) {
            updateFocusPolicy(sb);
        }
        return false;
    }

    if (!isEnabled()) {
        return false;
    }

    if (sb) {
        // Qt focuses a Qt::WheelFocus widget before delivering the wheel event, so such a spin box
        // would focus itself on the first notch and then pass the hasFocus() check. Fix the policy
        // and swallow this event.
        if (sb->focusPolicy() == Qt::WheelFocus) {
            updateFocusPolicy(sb);
        }
        else if (sb->hasFocus()) {
            return false;
        }
    }

    // Ignore instead of accept so the scroll reaches the containing scroll area.
    ev->ignore();
    return true;
}
catch (...) {
    Base::reportUnhandledException();
    return false;
}

#include "moc_GuiApplication.cpp"
