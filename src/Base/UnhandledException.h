// SPDX-License-Identifier: LGPL-2.1-or-later

#pragma once

#ifndef FC_GLOBAL_H
# include <FCGlobal.h>
#endif

namespace Base
{

class SystemExitException;

/** Reports the exception that is being handled. Call it only inside a catch block.
 *
 * The widgets of Qt cannot pass on an exception: one that leaves an event handler or a virtual
 * function called by Qt ends the application at once, and the user loses the unsaved work. So such a
 * function must end with
 * @code
 * catch (...) {
 *     Base::reportUnhandledException();
 * }
 * @endcode
 * Slots connected with a function pointer or a lambda need nothing, see QtGuard.
 *
 * A request to quit, e.g. sys.exit() in Python, goes to the exit handler.
 */
BaseExport void reportUnhandledException() noexcept;

using ExitHandler = void (*)(const SystemExitException&);

/** Sets the function that quits the application. */
BaseExport void setExitHandler(ExitHandler handler) noexcept;

}  // namespace Base
