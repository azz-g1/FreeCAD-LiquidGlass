// SPDX-License-Identifier: LGPL-2.1-or-later

#include <atomic>
#include <chrono>
#include <exception>
#include <string>

#include <CXX/Objects.hxx>

#include "UnhandledException.h"
#include "Console.h"
#include "Exception.h"
#include "Interpreter.h"
#include "PyException.h"

using namespace Base;

namespace
{

std::atomic<ExitHandler> exitHandler {nullptr};

// A paint or mouse handler that fails is called again many times per second
bool isRepeated(const std::string& message)
{
    using Clock = std::chrono::steady_clock;
    thread_local std::string lastMessage;
    thread_local Clock::time_point lastTime;

    const auto now = Clock::now();
    const bool repeated = message == lastMessage && now - lastTime < std::chrono::seconds(1);
    if (!repeated) {
        lastMessage = message;
        lastTime = now;
    }
    return repeated;
}

void exitApplication(const SystemExitException& e)
{
    if (const ExitHandler handler = exitHandler.load()) {
        handler(e);
    }
    else {
        Console().error("Request to exit ignored: {}\n", e.what());
    }
}

void report(const Exception& e)
{
    if (!isRepeated(e.what())) {
        e.reportException();
    }
}

void reportCurrentException()
{
    try {
        throw;
    }
    catch (const SystemExitException& e) {
        exitApplication(e);
    }
    catch (const Exception& e) {
        report(e);
    }
    catch (const Py::Exception&) {
        PyGILStateLocker lock;
        if (PyErr_ExceptionMatches(PyExc_SystemExit)) {
            exitApplication(SystemExitException());
        }
        else {
            report(PyException());
        }
    }
    catch (const std::exception& e) {
        if (!isRepeated(e.what())) {
            Console().error("Unhandled exception: {}\n", e.what());
        }
    }
    catch (...) {
        if (!isRepeated("unknown")) {
            Console().error("Unhandled unknown exception\n");
        }
    }
}

}  // namespace

void Base::reportUnhandledException() noexcept
{
    // The report itself runs code of the user interface, which may fail in the same way
    thread_local bool reporting = false;
    if (reporting) {
        return;
    }

    reporting = true;
    try {
        reportCurrentException();
    }
    catch (...) {  // NOLINT(bugprone-empty-catch)
        // There is no way left to report it
    }
    reporting = false;
}

void Base::setExitHandler(ExitHandler handler) noexcept
{
    exitHandler = handler;
}
