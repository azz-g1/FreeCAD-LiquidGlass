# SPDX-License-Identifier: LGPL-2.1-or-later

"""GUI initialization of the MCP module.

Adds the preference page and the status rectangle and starts the server if the user enabled it. It is
disabled by default.

The server manager creates its ``QtMainThreadDispatcher``, on this thread, when it
first starts to listen, so a disabled server adds nothing to the application.

FreeCAD runs this file with ``exec()`` inside a method, so the names defined at
the top level are not visible from inside a function: import them there.
"""


def _initialize_mcp_gui() -> None:
    import FreeCAD
    import FreeCADGui
    from PySide6 import QtCore

    from mcpserver import config, dlg_settings_mcp, lifecycle, status_indicator

    FreeCADGui.addPreferencePage(
        dlg_settings_mcp.DlgSettingsMCP, FreeCAD.Qt.QT_TRANSLATE_NOOP("QObject", "General")
    )

    manager = lifecycle.MCPServerManager.instance()
    status_indicator.install(FreeCADGui.getMainWindow(), manager)

    # Not manager.stop itself: the manager disconnects that one when it stops.
    def stop_at_quit() -> None:
        manager.stop()

    QtCore.QCoreApplication.instance().aboutToQuit.connect(stop_at_quit)

    try:
        enabled = config.load_settings().enabled
    except config.ConfigError as error:
        FreeCAD.Console.PrintDeveloperError(f"MCP: the server was not started: {error}\n")
        return
    if enabled:
        # A failure is reported by the manager and shown on the preference page.
        manager.start()


_initialize_mcp_gui()
