// SPDX-License-Identifier: LGPL-2.1-or-later

// This header takes the place of the Qt header with the same name, includes it and adds a guard to
// the one function through which Qt calls every slot that is connected with a function pointer or a
// lambda. The guard reports an exception instead of letting it reach Qt, which would end the
// application (see UnhandledException.h).

#pragma once

#pragma GCC system_header

#ifdef Q_MOC_RUN
# include_next <QtCore/qobjectdefs_impl.h>
#else

# include "../../UnhandledException.h"

// The macro has parameters and so replaces only the definition of the function in the Qt header,
// 'call_internal(void** args, Lambda&& fn)', but not its calls, 'call_internal<R>(...)'.
# define call_internal(ARGS, FUNCTION) \
        call_internal(void** args, Lambda&& fn) noexcept(std::is_nothrow_invocable_v<Lambda>) \
        { \
            if constexpr (std::is_nothrow_invocable_v<Lambda>) { \
                call_unguarded<R>(args, std::forward<Lambda>(fn)); \
            } \
            else { \
                try { \
                    call_unguarded<R>(args, std::forward<Lambda>(fn)); \
                } \
                catch (...) { \
                    Base::reportUnhandledException(); \
                } \
            } \
        } \
        template<typename R, typename Lambda> \
        static void call_unguarded(ARGS, FUNCTION)

# include_next <QtCore/qobjectdefs_impl.h>

# undef call_internal

// Fails if a new version of Qt calls the slots in another way
static_assert(
    requires(void (*slot)()) { QtPrivate::FunctorCallBase::call_unguarded<void>(nullptr, slot); },
    "The guard for slots does not fit this version of Qt"
);

#endif
