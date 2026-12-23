# SPDX-License-Identifier: LGPL-2.1-or-later

"""The one MCP server of this FreeCAD process.

``MCPServerManager.instance()`` owns the listener for as long as the application
runs, independently of any dialog that shows or changes it. Call it on the main
thread only. Starting needs a Qt application, whose event loop runs the document
requests.
"""

import os

from PySide6 import QtCore

from mcpserver import agents, config, dispatcher, live, protocol, transport_http

STATE_STOPPED = "stopped"
STATE_RUNNING = "running"
STATE_ERROR = "error"

# What the server does for its clients, for the user to see at a glance.
ACTIVITY_OFF = "off"  # stopped or failed
ACTIVITY_IDLE = "idle"
ACTIVITY_WORKING = "working"
ACTIVITY_PAUSED = "paused"


def _load_registries():
    registries = (protocol.ToolRegistry(), protocol.ResourceRegistry(), protocol.PromptRegistry())
    protocol.load_registered_providers(*registries)
    return registries


def _print_error(message: str) -> None:
    import FreeCAD

    # A developer error reaches the report view and stderr. PrintError would also
    # open a notification popup, which can crash FreeCAD when it exits.
    FreeCAD.Console.PrintDeveloperError(f"MCP: {message}\n")


class MCPServerManager:
    """Start, stop and describe the MCP listener.

    A failed start leaves the state ``error`` with ``last_error`` set, and a later
    start can succeed. ``port`` 0 picks a free port. ``report_error`` is given
    the failures; by default they go to the report view.
    """

    _instance: "MCPServerManager | None" = None

    @classmethod
    def instance(cls) -> "MCPServerManager":
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    def __init__(
        self,
        auth_store: config.AuthStore | None = None,
        *,
        registry_factory=_load_registries,
        log=None,
        report_error=_print_error,
    ) -> None:
        self.auth_store = auth_store or config.AuthStore()
        self._registry_factory = registry_factory
        self._log = log
        self._report_error = report_error
        self._server: transport_http.McpHttpServer | None = None
        self._dispatcher: dispatcher.QtMainThreadDispatcher | None = None
        # The port that was asked for, which differs from the bound one for port 0.
        self._requested_port: int | None = None
        self._state = STATE_STOPPED
        self._last_error: str | None = None
        self._quit_connected = False
        self._listeners: list = []

    def add_listener(self, listener) -> None:
        """Call ``listener()`` on the main thread whenever ``status()`` may have changed."""
        self._listeners.append(listener)

    def remove_listener(self, listener) -> None:
        self._listeners.remove(listener)

    def _notify(self) -> None:
        for listener in list(self._listeners):
            listener()

    def _activity(self, busy: bool) -> str:
        if self._state != STATE_RUNNING:
            return ACTIVITY_OFF
        # A call that has started still ends, so paused comes after it.
        if busy:
            return ACTIVITY_WORKING
        return ACTIVITY_PAUSED if self._dispatcher.paused else ACTIVITY_IDLE

    def status(self) -> dict:
        active, busy = self._dispatcher.load() if self._dispatcher else (0, False)
        return {
            "state": self._state,
            "url": self._server.url if self._server else None,
            "port": self._server.actual_port if self._server else None,
            "last_error": self._last_error,
            "active_requests": active,
            "busy": busy,
            "paused": self._state == STATE_RUNNING and self._dispatcher.paused,
            "activity": self._activity(busy),
            "agents": [agent.name for agent in agents.team.present()],
            "protocol_versions": list(protocol.SUPPORTED_PROTOCOL_VERSIONS),
        }

    def start(self, port: int | None = None) -> dict:
        """Listen on ``port``, or on the configured one. Returns ``status()``."""
        if self._server is not None and port is None:
            return self.status()
        try:
            settings = config.load_settings()
        except config.ConfigError as error:
            self._fail(error)
            return self.status()
        port = settings.port if port is None else port
        return self._listen(port, settings.request_timeout_sec)

    def pause(self) -> dict:
        """Let the clients wait until ``resume``. The server keeps listening."""
        if self._state == STATE_RUNNING:
            self._dispatcher.pause()
            self._notify()
        return self.status()

    def resume(self) -> dict:
        if self._dispatcher is not None:
            self._dispatcher.resume()
            self._notify()
        return self.status()

    def stop(self) -> dict:
        """Stop listening and fail the requests that have not started."""
        return self._stop("SERVER_STOPPING")

    def restart(self) -> dict:
        """Close the listener and open it again on the same port."""
        port = self._requested_port if self._server is not None else None
        # The runtime file stays until the new one atomically replaces it.
        self._close_listener()
        return self.start(port)

    def apply_config(self, cfg: config.Settings) -> dict:
        """Follow the settings. The listener restarts only if it has to."""
        if not cfg.enabled:
            # Disabling takes access away from the requests that are queued.
            return self._stop("UNAUTHORIZED")
        return self._listen(cfg.port, cfg.request_timeout_sec)

    def rotate_token(self) -> str:
        """Replace the token. Connected clients and queued requests lose access at once."""
        return self.auth_store.rotate_token()

    def _stop(self, reason: str) -> dict:
        self._close_listener(reason)
        self._clear_endpoint()
        self._state = STATE_STOPPED
        self._last_error = None
        if self._dispatcher is not None:
            self._dispatcher.resume()  # the next start is not paused
        self._notify()
        return self.status()

    def _listen(self, port: int, request_timeout_sec: int) -> dict:
        if self._server is not None:
            if port == self._requested_port:
                # Used for the requests that arrive from now on.
                self._server._request_timeout_sec = request_timeout_sec
                return self.status()
            self._close_listener()
        try:
            if port != 0:
                config.validate_port(port)
            tools, resources, prompts = self._registry_factory()
            if self._dispatcher is None:
                self._dispatcher = dispatcher.QtMainThreadDispatcher(self.auth_store)
                self._dispatcher.on_activity = self._notify
                self._dispatcher.on_waiting = live.approach
            self._server = transport_http.McpHttpServer(
                protocol.McpProtocolEngine(tools, resources, prompts),
                tools,
                self.auth_store,
                port,
                executor=self._dispatcher.open(),
                log=self._log,
                request_timeout_sec=request_timeout_sec,
            )
            # Publishing creates the token, so it comes before the first request.
            self.auth_store.publish_runtime_endpoint(
                self._server.actual_port, protocol.SUPPORTED_PROTOCOL_VERSIONS
            )
            try:
                self._server.start()
            except Exception:
                # No serving loop runs, and stop() would wait for one for ever.
                # Without a thread it only closes the socket.
                self._server._thread = None
                raise
        except Exception as error:
            self._fail(error)
            return self.status()
        self._requested_port = port
        self._state = STATE_RUNNING
        self._last_error = None
        QtCore.QCoreApplication.instance().aboutToQuit.connect(self.stop)
        self._quit_connected = True
        self._notify()
        return self.status()

    def _fail(self, error: Exception) -> None:
        self._close_listener()
        self._clear_endpoint()
        self._state = STATE_ERROR
        self._last_error = f"{type(error).__name__}: {error}"
        self._report_error(f"the server could not start: {self._last_error}")
        self._notify()

    def _close_listener(self, reason: str = "SERVER_STOPPING") -> None:
        # Queued requests are failed first, so that no HTTP thread is left waiting
        # for the thread that is closing the server.
        if self._dispatcher is not None:
            self._dispatcher.shutdown(reason)
        if self._server is not None:
            self._server.stop()
        self._server = None
        if self._quit_connected:
            QtCore.QCoreApplication.instance().aboutToQuit.disconnect(self.stop)
            self._quit_connected = False

    def _clear_endpoint(self) -> None:
        """Remove the runtime file if it is ours, and leave any other one untouched."""
        try:
            self.auth_store.clear_runtime_endpoint(expected_pid=os.getpid())
        except OSError as error:
            self._report_error(f"cannot remove the runtime file: {error}")
