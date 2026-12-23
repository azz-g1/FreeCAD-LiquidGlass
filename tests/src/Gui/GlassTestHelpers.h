// SPDX-License-Identifier: LGPL-2.1-or-later

#pragma once

#include <QTemporaryDir>
#include <QToolButton>

#include <Gui/Application.h>
#include <src/App/InitApplication.h>

namespace tests
{

/// Starts the application with empty preferences, so that a theme chosen by the user of this
/// computer has no influence. \a home must exist as long as the application.
inline void initGuiApplication(const QTemporaryDir& home, bool guiEnabled)
{
    qputenv("FREECAD_USER_HOME", home.path().toUtf8());
    initApplication();
    if (!Gui::Application::Instance) {
        new Gui::Application(guiEnabled);
    }
}

/// Returns the buttons called \a name below \a root that are not hidden themselves.
inline QList<QToolButton*> shownButtons(const QWidget* root, const QString& name)
{
    QList<QToolButton*> buttons = root->findChildren<QToolButton*>(name);
    buttons.removeIf([root](const QToolButton* button) { return !button->isVisibleTo(root); });
    return buttons;
}

}  // namespace tests
