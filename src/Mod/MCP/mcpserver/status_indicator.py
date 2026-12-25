# SPDX-License-Identifier: LGPL-2.1-or-later

"""The colored rectangle that shows the state of the MCP server.

It stands in the title bar of the main window, left of Undo. A window without that
title bar shows it in the status bar. A click opens a menu to start, pause, resume
and stop the server.

=======  ==========================================
red      the server is off, or could not start
gray     the server is on and nothing asks for it
green    a client is at work
orange   the user paused the work of the clients
=======  ==========================================
"""

import weakref

import FreeCAD
from PySide6 import QtCore, QtGui, QtWidgets

from mcpserver import agents, lifecycle

translate = FreeCAD.Qt.translate

_CONTEXT = "McpStatusIndicator"
OBJECT_NAME = "mcpStatusIndicator"
# How long the work of a client stays visible after its last request.
LINGER_MSEC = 3000
_TITLE_BAR_TOOLS = "titleBarTools"
_GAP = 24

COLORS = {
    lifecycle.ACTIVITY_OFF: "#d93a32",
    lifecycle.ACTIVITY_IDLE: "#7d828a",
    lifecycle.ACTIVITY_WORKING: "#279f49",
    lifecycle.ACTIVITY_PAUSED: "#e67e14",
}


def activity_text(activity: str) -> str:
    return {
        lifecycle.ACTIVITY_OFF: translate(_CONTEXT, "Off"),
        lifecycle.ACTIVITY_IDLE: translate(_CONTEXT, "Idle"),
        lifecycle.ACTIVITY_WORKING: translate(_CONTEXT, "Working"),
        lifecycle.ACTIVITY_PAUSED: translate(_CONTEXT, "Paused"),
    }[activity]


class StatusIndicator(QtWidgets.QAbstractButton):
    """Follows ``manager`` and controls it through a menu."""

    def __init__(self, manager, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(parent)
        self._manager = manager
        self._activity = lifecycle.ACTIVITY_OFF
        self.setObjectName(OBJECT_NAME)
        self.setFixedSize(76, 22)
        self.setCursor(QtCore.Qt.PointingHandCursor)
        self.setFocusPolicy(QtCore.Qt.TabFocus)
        self.clicked.connect(self._open_menu)
        self._linger = QtCore.QTimer(self)
        self._linger.setSingleShot(True)
        self._linger.setInterval(LINGER_MSEC)
        self._linger.timeout.connect(self.refresh)
        # Not a bound method: the manager outlives this widget and must not keep it.
        reference = weakref.ref(self)

        def follow() -> None:
            indicator = reference()
            if indicator is not None:
                indicator.refresh()

        manager.add_listener(follow)
        self.destroyed.connect(lambda: manager.remove_listener(follow))
        self.refresh()

    def activity(self) -> str:
        """What the rectangle shows. Work stays visible for ``LINGER_MSEC``."""
        return self._activity

    def refresh(self) -> None:
        status = self._manager.status()
        activity = status["activity"]
        if activity == lifecycle.ACTIVITY_WORKING:
            self._linger.start()
        elif activity == lifecycle.ACTIVITY_IDLE and self._linger.isActive():
            activity = lifecycle.ACTIVITY_WORKING
        else:
            self._linger.stop()
        text = translate(_CONTEXT, "MCP server: {}").format(activity_text(activity))
        detail = status["last_error"] or status["url"]
        self.setToolTip(f"{text}\n{detail}" if detail else text)
        self.setAccessibleName(text)
        if activity != self._activity:
            self._activity = activity
            # A call keeps the main thread busy, so an update would come too late.
            self.repaint()

    def paintEvent(self, event) -> None:
        painter = QtGui.QPainter(self)
        painter.setRenderHint(QtGui.QPainter.Antialiasing)
        color = QtGui.QColor(COLORS[self._activity])
        if self.underMouse():
            color = color.lighter(115)
        painter.setPen(
            QtGui.QPen(self.palette().highlight(), 1.5) if self.hasFocus() else QtCore.Qt.NoPen
        )
        painter.setBrush(color)
        area = QtCore.QRectF(self.rect()).adjusted(0.75, 0.75, -0.75, -0.75)
        painter.drawRoundedRect(area, 6, 6)
        font = self.font()
        font.setPixelSize(12)
        font.setBold(True)
        painter.setFont(font)
        painter.setPen(QtCore.Qt.white)
        painter.drawText(self.rect(), QtCore.Qt.AlignCenter, "MCP")

    def enterEvent(self, event) -> None:
        super().enterEvent(event)
        self.update()

    def leaveEvent(self, event) -> None:
        super().leaveEvent(event)
        self.update()

    def create_menu(self) -> QtWidgets.QMenu:
        manager = self._manager
        status = manager.status()
        # Not a child of the indicator: the title bar has a native window of its own,
        # and Qt accepts only a top level window as the parent of a menu's window.
        menu = QtWidgets.QMenu(self.window())
        menu.addAction(self.toolTip().splitlines()[0]).setEnabled(False)
        if status["state"] == lifecycle.STATE_RUNNING:
            for agent in agents.team.present():
                if agent.id is not None:
                    self._add_agent(menu, agent)
        menu.addSeparator()
        if status["state"] == lifecycle.STATE_RUNNING:
            if status["paused"]:
                menu.addAction(translate(_CONTEXT, "Resume"), manager.resume)
            else:
                menu.addAction(translate(_CONTEXT, "Pause"), manager.pause)
            menu.addAction(translate(_CONTEXT, "Stop Server"), manager.stop)
        else:
            menu.addAction(translate(_CONTEXT, "Start Server"), manager.start)
        menu.addSeparator()
        menu.addAction(translate(_CONTEXT, "MCP Preferences…"), self._open_preferences)
        return menu

    @staticmethod
    def _add_agent(menu: QtWidgets.QMenu, agent) -> None:
        """Name an agent that is at work, with the color of its pointer."""
        picture = QtGui.QPixmap(32, 32)
        picture.setDevicePixelRatio(2)
        picture.fill(QtCore.Qt.transparent)
        painter = QtGui.QPainter(picture)
        painter.setRenderHint(QtGui.QPainter.Antialiasing)
        painter.setPen(QtCore.Qt.NoPen)
        painter.setBrush(QtGui.QColor(agent.color))
        painter.drawEllipse(3, 3, 10, 10)
        painter.end()
        icon = QtGui.QIcon(picture)
        # The menu would show the picture of a disabled entry in gray.
        icon.addPixmap(picture, QtGui.QIcon.Disabled)
        entry = menu.addAction(icon, agent.name)
        entry.setEnabled(False)
        entry.setIconVisibleInMenu(True)

    def _open_menu(self) -> None:
        menu = self.create_menu()
        menu.setAttribute(QtCore.Qt.WA_DeleteOnClose)
        menu.popup(self.mapToGlobal(QtCore.QPoint(0, self.height() + 4)))

    @staticmethod
    def _open_preferences() -> None:
        import FreeCADGui

        # After the menu has closed: the dialog runs its own event loop.
        QtCore.QTimer.singleShot(
            0, lambda: FreeCADGui.showPreferencesByName("General", "DlgSettingsMCP")
        )


def install(window: QtWidgets.QMainWindow, manager) -> StatusIndicator:
    """Put one indicator into ``window`` and return it."""
    indicator = StatusIndicator(manager)
    tools = window.findChild(QtWidgets.QWidget, _TITLE_BAR_TOOLS)
    if tools is not None:
        tools.layout().insertWidget(0, indicator, 0, QtCore.Qt.AlignVCenter)
        tools.layout().insertSpacing(1, _GAP)
    else:
        window.statusBar().addPermanentWidget(indicator)
    indicator.show()
    return indicator
