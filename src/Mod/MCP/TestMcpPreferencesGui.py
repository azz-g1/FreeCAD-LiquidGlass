# SPDX-License-Identifier: LGPL-2.1-or-later

"""GUI tests of the MCP preference page, the client snippets and the autostart.

Run them in the desktop application with its own, empty user directory, because
they change the settings and the token::

    FREECAD_USER_HOME="$(mktemp -d)" FreeCAD -t TestMcpPreferencesGui

The test thread is the Qt main thread: everything that waits for the server or for
another process does so on a worker thread while the test processes events.
"""

import concurrent.futures
import http.client
import json
import os
import shlex
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock

import FreeCAD
import FreeCADGui
from PySide6 import QtCore, QtWidgets

from mcpserver import client_snippets, config, dispatcher, lifecycle, protocol

_TIMEOUT = 30
# Starting or ending a whole FreeCAD.
_PROCESS_TIMEOUT = 180

# What the second FreeCAD runs once it has started: quit when asked to.
_QUIT_SCRIPT = """
import os
import time

import FreeCADGui
from PySide6 import QtCore

_deadline = time.monotonic() + {timeout}
_timer = QtCore.QTimer(FreeCADGui.getMainWindow())


def _poll():
    if os.path.exists({flag!r}) or time.monotonic() > _deadline:
        _timer.stop()
        FreeCADGui.getMainWindow().close()


_timer.timeout.connect(_poll)
_timer.start(100)
"""


def _pump(finished, timeout_sec=_TIMEOUT):
    """Process events until ``finished()`` is true, or raise after ``timeout_sec``."""
    deadline = time.monotonic() + timeout_sec
    while not finished():
        if time.monotonic() > deadline:
            raise AssertionError(f"not finished after {timeout_sec} seconds")
        QtCore.QCoreApplication.processEvents()
        time.sleep(0.005)


def _on_worker(fn, *args, timeout_sec=_TIMEOUT):
    """Call ``fn`` on a new thread, process events until it ends and return its result."""
    future = concurrent.futures.Future()

    def work():
        try:
            future.set_result(fn(*args))
        except BaseException as error:
            future.set_exception(error)

    threading.Thread(target=work, daemon=True).start()
    _pump(future.done, timeout_sec)
    return future.result()


def _free_port():
    with socket.socket() as probe:
        probe.bind((config.HOST, 0))
        return probe.getsockname()[1]


def _send_discovery(connection, token):
    """Send ``server/discover`` and return ``(status, reply or None, headers)``. Blocks."""
    version = protocol.STATELESS_PROTOCOL_VERSION
    meta = {protocol.META_PROTOCOL_VERSION: version, protocol.META_CLIENT_CAPABILITIES: {}}
    message = {"jsonrpc": "2.0", "id": 1, "method": "server/discover", "params": {"_meta": meta}}
    try:
        connection.request(
            "POST",
            config.ENDPOINT_PATH,
            body=json.dumps(message),
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "MCP-Protocol-Version": version,
                "Mcp-Method": "server/discover",
            },
        )
        response = connection.getresponse()
        body = response.read()
        return response.status, json.loads(body) if body else None, response.headers
    finally:
        connection.close()


def _discover(port, token):
    connection = http.client.HTTPConnection(config.HOST, port, timeout=_TIMEOUT)
    return _on_worker(_send_discovery, connection, token)


def _find_dialog():
    for widget in QtWidgets.QApplication.topLevelWidgets():
        name = widget.metaObject().className()
        if name == "Gui::Dialog::DlgPreferencesImp" and widget.isVisible():
            return widget
    return None


def _dismiss_message_boxes():
    for widget in QtWidgets.QApplication.topLevelWidgets():
        if isinstance(widget, QtWidgets.QMessageBox) and widget.isVisible():
            widget.reject()


def _close_modal_after(timeout_sec):
    """Return a timer that ends a menu or dialog loop that is still running then."""

    def close():
        widget = QtWidgets.QApplication.activePopupWidget()
        widget = widget or QtWidgets.QApplication.activeModalWidget()
        if widget is not None:
            widget.close()

    timer = QtCore.QTimer()
    timer.timeout.connect(close)
    timer.start(timeout_sec * 1000)
    return timer


class _Page:
    """The visible MCP page of an open preference dialog."""

    def __init__(self, dialog):
        self.dialog = dialog
        self.find()

    def find(self):
        """Look the page up again: Reset replaces it."""
        forms = self.dialog.findChildren(QtWidgets.QWidget, "DlgSettingsMCP")
        visible = [form for form in forms if form.isVisible()]
        if len(visible) != 1:
            raise AssertionError(f"{len(visible)} visible MCP pages")
        self.form = visible[0]

    def child(self, kind, name):
        widget = self.form.findChild(kind, name)
        if widget is None:
            raise AssertionError(f"no widget {name}")
        return widget

    @property
    def enabled(self):
        return self.child(QtWidgets.QCheckBox, "mcpEnabled")

    @property
    def port(self):
        return self.child(QtWidgets.QSpinBox, "mcpPort")

    @property
    def workspace(self):
        return self.child(QtWidgets.QLineEdit, "mcpWorkspace")

    @property
    def status(self):
        return self.child(QtWidgets.QLabel, "mcpStatus").text()

    def click(self, name):
        self.child(QtWidgets.QPushButton, name).click()

    def snippet(self, client):
        self.child(QtWidgets.QComboBox, "mcpClient").setCurrentText(client)
        return self.child(QtWidgets.QPlainTextEdit, "mcpSnippet").toPlainText()

    def press(self, button):
        box = self.dialog.findChild(QtWidgets.QDialogButtonBox, "buttonBox")
        box.button(button).click()

    def apply(self, enabled, port):
        self.enabled.setChecked(enabled)
        self.port.setValue(port)
        self.press(QtWidgets.QDialogButtonBox.Apply)

    def reset_page(self):
        """Choose "Reset Page" in the menu of the Reset button of the dialog."""
        chosen = []
        timer = QtCore.QTimer()

        def choose():
            for widget in QtWidgets.QApplication.topLevelWidgets():
                if isinstance(widget, QtWidgets.QMenu) and widget.isVisible():
                    timer.stop()
                    action = widget.actions()[0]
                    chosen.append(action.text())
                    action.trigger()
                    widget.close()
                    return

        timer.timeout.connect(choose)
        timer.start(20)
        limit = _close_modal_after(_TIMEOUT)
        self.dialog.findChild(QtWidgets.QPushButton, "buttonReset").click()
        limit.stop()
        timer.stop()
        if not chosen or "MCP" not in chosen[0]:
            raise AssertionError(f"the page was not reset: {chosen}")
        self.find()


class TestMcpPreferencesGui(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not FreeCAD.GuiUp:
            raise RuntimeError("these tests need the FreeCAD GUI")
        if not os.environ.get("FREECAD_USER_HOME"):
            raise RuntimeError("set FREECAD_USER_HOME: these tests change settings and token")
        cls.manager = lifecycle.MCPServerManager.instance()
        # As startup left them, before any test changes something.
        cls.startup_state = cls.manager.status()["state"]
        cls.startup_settings = FreeCAD.ParamGet(config.PARAMETER_PATH).GetContents()
        cls.startup_runtime = os.path.exists(cls.manager.auth_store.runtime_file_path())

    def setUp(self):
        self.reset_state()
        self.addCleanup(self.reset_state)

    def reset_state(self):
        self.manager.stop()
        FreeCAD.ParamGet(config.PARAMETER_PATH).Clear()
        if os.path.exists(self.runtime_file()):
            os.unlink(self.runtime_file())

    def runtime_file(self):
        return self.manager.auth_store.runtime_file_path()

    def token(self):
        return self.manager.auth_store.get_or_create_token()

    def state(self):
        return self.manager.status()["state"]

    def in_preferences(self, body):
        """Open the preferences on the MCP page and call ``body(page)``."""
        failures = []
        ran = []
        opener = QtCore.QTimer()
        guard = QtCore.QTimer()

        def run():
            dialog = _find_dialog()
            if dialog is None:
                return
            opener.stop()
            limit.stop()
            try:
                body(_Page(dialog))
                ran.append(True)
            except BaseException as error:  # raised again below
                failures.append(error)
            finally:
                if dialog.isVisible():
                    box = dialog.findChild(QtWidgets.QDialogButtonBox, "buttonBox")
                    box.button(QtWidgets.QDialogButtonBox.Cancel).click()

        opener.timeout.connect(run)
        guard.timeout.connect(_dismiss_message_boxes)
        opener.start(20)
        guard.start(200)
        # Only for a dialog that is never found: every wait of a body is bounded.
        limit = _close_modal_after(_TIMEOUT)
        try:
            FreeCADGui.showPreferencesByName("General", "DlgSettingsMCP")
        finally:
            opener.stop()
            guard.stop()
            limit.stop()
        if failures:
            raise failures[0]
        self.assertTrue(ran, "the preference dialog did not open")

    def assert_serves(self, port):
        status, reply, _ = _discover(port, self.token())
        self.assertEqual(status, 200, reply)
        self.assertIn("result", reply)

    def assert_refused(self, port):
        with self.assertRaises(ConnectionRefusedError):
            _discover(port, self.token())

    def accepted_connection(self, port):
        """Return an open connection that the server accepted and has not heard from."""
        connection = http.client.HTTPConnection(config.HOST, port, timeout=_TIMEOUT)
        self.addCleanup(connection.close)
        _on_worker(connection.connect)
        # A lost connection must fail the request, not be replaced by a new one.
        connection.auto_open = 0
        # Connections are accepted in order, so this reply shows that the first one was.
        self.assert_serves(port)
        return connection

    def assert_unauthorized(self, connection, token):
        status, _, headers = _on_worker(_send_discovery, connection, token)
        self.assertEqual(status, 401)
        self.assertEqual(headers["WWW-Authenticate"], "Bearer")

    def test_page_is_registered_under_general(self):
        def body(page):
            model = page.dialog.findChild(QtWidgets.QTreeView, "groupsTreeView").model()
            group_role = QtCore.Qt.UserRole + 1
            page_role = QtCore.Qt.UserRole + 2
            pages = {}
            for row in range(model.rowCount()):
                group = model.index(row, 0)
                for child in range(model.rowCount(group)):
                    item = model.index(child, 0, group)
                    pages[item.data(page_role)] = (group.data(group_role), item.data())
            self.assertEqual(pages.get("DlgSettingsMCP"), ("General", "MCP"))

        self.in_preferences(body)

    def test_fresh_profile_is_disabled_and_stopped(self):
        self.assertEqual(self.startup_state, "stopped")
        self.assertFalse(self.startup_settings)
        self.assertFalse(self.startup_runtime)

        def body(page):
            self.assertFalse(page.enabled.isChecked())
            self.assertEqual(page.port.value(), 47110)
            self.assertEqual((page.port.minimum(), page.port.maximum()), (1024, 65535))
            timeout = page.child(QtWidgets.QSpinBox, "mcpTimeout")
            self.assertEqual((timeout.minimum(), timeout.value(), timeout.maximum()), (5, 60, 600))
            self.assertEqual(page.workspace.text(), "")
            self.assertEqual(page.status, "Stopped")
            token = page.child(QtWidgets.QLineEdit, "mcpToken")
            self.assertEqual(token.echoMode(), QtWidgets.QLineEdit.Password)
            self.assertEqual(token.text(), self.token())
            page.click("mcpShowToken")
            self.assertEqual(token.echoMode(), QtWidgets.QLineEdit.Normal)
            page.click("mcpShowToken")
            self.assertEqual(token.echoMode(), QtWidgets.QLineEdit.Password)

        self.in_preferences(body)
        self.assertEqual(self.state(), "stopped")

    def test_cancel_keeps_settings_and_server(self):
        before = config.load_settings()

        def body(page):
            page.enabled.setChecked(True)
            page.port.setValue(_free_port())
            page.press(QtWidgets.QDialogButtonBox.Cancel)

        self.in_preferences(body)
        self.assertEqual(config.load_settings(), before)
        self.assertEqual(self.state(), "stopped")
        self.assertFalse(os.path.exists(self.runtime_file()))

    def test_live_buttons_ignore_uncommitted_edits(self):
        saved = config.Settings(port=_free_port())
        config.save_settings(saved)

        def body(page):
            edited = _free_port()
            page.enabled.setChecked(True)
            page.port.setValue(edited)
            page.click("mcpStart")
            self.assertEqual(page.status, f"Running on http://127.0.0.1:{saved.port}/mcp")
            self.assert_serves(saved.port)
            page.click("mcpRestart")
            self.assertEqual(self.manager.status()["port"], saved.port)
            self.assert_serves(saved.port)
            page.click("mcpStop")
            self.assertEqual(page.status, "Stopped")
            self.assert_refused(saved.port)
            self.assertEqual(config.load_settings(), saved)
            self.assertEqual(page.port.value(), edited)

        self.in_preferences(body)
        self.assertEqual(config.load_settings(), saved)

    def test_apply_starts_server_and_keeps_token_out_of_user_cfg(self):
        port = _free_port()

        def body(page):
            page.apply(True, port)
            self.assertEqual(page.status, f"Running on http://127.0.0.1:{port}/mcp")
            self.assert_serves(port)

        self.in_preferences(body)
        self.assertIsInstance(self.manager._dispatcher, dispatcher.QtMainThreadDispatcher)
        saved = config.load_settings()
        self.assertEqual((saved.enabled, saved.port), (True, port))

        token = self.token().encode()
        with open(FreeCAD.ConfigGet("UserParameter"), "rb") as stream:
            user_config = stream.read()
        self.assertIn(str(port).encode(), user_config)
        self.assertNotIn(token, user_config)
        auth_file = self.manager.auth_store.auth_file_path()
        self.assertEqual(os.stat(auth_file).st_mode & 0o777, 0o600)
        self.assertEqual(os.stat(self.runtime_file()).st_mode & 0o777, 0o600)
        with open(auth_file, "rb") as stream:
            self.assertIn(token, stream.read())

    def test_generated_bridge_command_runs_unchanged(self):
        self.manager.apply_config(config.Settings(enabled=True, port=_free_port()))
        self.assertEqual(self.state(), "running")

        server = json.loads(
            client_snippets.client_snippet(
                client_snippets.CLAUDE_DESKTOP, self.manager.auth_store, 47110
            ).text
        )["mcpServers"]["freecad-native"]
        argv = [server["command"], *server["args"]]
        self.assertNotEqual(
            os.path.realpath(argv[0]),
            os.path.realpath(QtCore.QCoreApplication.applicationFilePath()),
        )
        for path in (argv[0], argv[1], argv[3], argv[5]):
            self.assertTrue(os.path.isabs(path), path)
        self.assertEqual((argv[2], argv[4]), ("--auth-file", "--runtime-file"))

        # The commands of the other clients register this command and add a name.
        names = {"Claude Code": "Claude", "Codex": "Codex", "Antigravity (agy)": "Antigravity"}
        for client, name in names.items():
            text = client_snippets.client_snippet(client, self.manager.auth_store, 47110).text
            words = shlex.split(text)
            self.assertIn("freecad-native", words[: words.index("--")])
            self.assertEqual(words[words.index("--") + 1 :], [*argv, "--client", name])

        requests = (
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 2, "method": "ping"},
        )
        data = "".join(json.dumps(request) + "\n" for request in requests).encode()
        with tempfile.TemporaryDirectory() as elsewhere:
            # No FREECAD_USER_HOME and nothing else of this environment.
            process = subprocess.Popen(
                argv,
                cwd=elsewhere,
                env={"HOME": elsewhere, "PATH": "/usr/bin:/bin"},
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            try:
                output, errors = _on_worker(process.communicate, data)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()
        self.assertEqual(process.returncode, 0, errors)
        replies = [json.loads(line) for line in output.splitlines()]
        self.assertEqual([reply["id"] for reply in replies], [1, 2], errors)
        self.assertIsInstance(replies[0]["result"]["tools"], list)

    def test_snippets_hold_no_token(self):
        port = _free_port()
        self.manager.apply_config(config.Settings(enabled=True, port=port))
        url = f"http://127.0.0.1:{port}/mcp"

        def body(page):
            token = self.token()
            for client in client_snippets.CLIENTS:
                text = page.snippet(client)
                self.assertTrue(text, client)
                self.assertNotIn(token, text, client)
                self.assertIn("freecad-native", text, client)
            commands = [shlex.split(line) for line in page.snippet("HTTP (env var)").splitlines()]
            self.assertEqual([words[0] for words in commands], ["claude", "codex", "agy"])
            for words in commands:
                self.assertIn(url, words)
            header = "Authorization: Bearer ${FREECAD_MCP_TOKEN}"
            self.assertIn(header, commands[0])
            self.assertEqual(commands[1][-2:], ["--bearer-token-env-var", "FREECAD_MCP_TOKEN"])
            self.assertIn(header, commands[2])

        self.in_preferences(body)

    def test_setup_client_is_remembered(self):
        def shown(page):
            return page.child(QtWidgets.QComboBox, "mcpClient").currentText()

        def choose(page):
            self.assertEqual(shown(page), client_snippets.CLAUDE_CODE)
            page.snippet(client_snippets.TEAM)
            page.press(QtWidgets.QDialogButtonBox.Ok)

        def cancel(page):
            self.assertEqual(shown(page), client_snippets.TEAM)
            text = page.child(QtWidgets.QPlainTextEdit, "mcpSnippet").toPlainText()
            self.assertEqual(len(text.splitlines()), 3)
            page.snippet(client_snippets.CODEX)
            page.press(QtWidgets.QDialogButtonBox.Cancel)

        def reset(page):
            self.assertEqual(shown(page), client_snippets.TEAM)
            page.reset_page()
            self.assertEqual(shown(page), client_snippets.CLAUDE_CODE)

        self.in_preferences(choose)
        self.in_preferences(cancel)
        self.in_preferences(reset)

        # A name of another version must not leave the list empty.
        FreeCAD.ParamGet(config.PARAMETER_PATH).SetString("SetupClient", "Unknown")
        self.in_preferences(
            lambda page: self.assertEqual(shown(page), client_snippets.CLAUDE_CODE)
        )

    def test_wrapped_texts_are_not_cut_off(self):
        def body(page):
            error = "a long reason why the server could not start " * 8
            page.child(QtWidgets.QLabel, "mcpStatus").setText(error)
            labels = [w for w in page.form.findChildren(QtWidgets.QLabel) if w.wordWrap()]
            self.assertGreaterEqual(len(labels), 5)
            groups = page.form.findChildren(QtWidgets.QGroupBox)
            self.assertEqual(len(groups), 5)

            def whole():
                # A box that is too low lets its rows overlap.
                return all(w.height() >= w.heightForWidth(w.width()) for w in labels) and all(
                    w.height() >= w.minimumSizeHint().height() for w in groups
                )

            narrow = None
            for width in (780, 960, 1200):
                before = page.form.width()
                page.dialog.resize(width, 600)
                _pump(lambda: page.form.width() != before, 5)
                _pump(whole, 5)
                narrow = narrow or page.form.height()
            # A wider page needs fewer lines and gives the room back.
            _pump(lambda: page.form.height() < narrow, 5)

        self.in_preferences(body)

    def test_page_without_standalone_python(self):
        def body(page):
            self.assertEqual(page.status, "Stopped")
            notice = page.child(QtWidgets.QLabel, "mcpSnippetNotice")
            copy = page.child(QtWidgets.QPushButton, "mcpCopySetup")
            stdio = [name for name in client_snippets.CLIENTS if name != client_snippets.HTTP]
            for client in stdio:
                text = page.snippet(client)
                self.assertIn("unavailable", text, client)
                self.assertIn(client_snippets.HTTP, text, client)
                self.assertNotIn("stdio_bridge.py", text, client)
                self.assertTrue(notice.isVisible())
                self.assertIn("unavailable", notice.text())
                self.assertFalse(copy.isEnabled())
            self.assertIn("http://127.0.0.1:47110/mcp", page.snippet(client_snippets.HTTP))
            self.assertTrue(copy.isEnabled())

        with mock.patch.object(client_snippets, "resolve_standalone_python", return_value=None):
            self.in_preferences(body)

    def test_second_process_autostarts_and_cleans_up(self):
        port = _free_port()
        self.in_preferences(lambda page: page.apply(True, port))
        self.assert_serves(port)
        self.manager.stop()
        self.assertFalse(os.path.exists(self.runtime_file()))

        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        flag = os.path.join(temporary.name, "quit")
        script = os.path.join(temporary.name, "mcp_quit_when_asked.py")
        with open(script, "w", encoding="utf-8") as stream:
            stream.write(_QUIT_SCRIPT.format(timeout=_PROCESS_TIMEOUT, flag=flag))
        log_path = os.path.join(temporary.name, "freecad.log")
        environment = {name: value for name, value in os.environ.items() if name != "CI"}
        with open(log_path, "wb") as log:
            process = subprocess.Popen(
                [
                    QtCore.QCoreApplication.applicationFilePath(),
                    "--user-cfg",
                    FreeCAD.ConfigGet("UserParameter"),
                    "--system-cfg",
                    FreeCAD.ConfigGet("SystemParameter"),
                    script,
                ],
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
            )

        def stop_process():
            if process.poll() is None:
                process.kill()
                process.wait()

        self.addCleanup(stop_process)

        def output():
            with open(log_path, encoding="utf-8", errors="replace") as stream:
                return stream.read()[-4000:]

        def endpoint_pid():
            try:
                with open(self.runtime_file(), encoding="utf-8") as stream:
                    return json.load(stream).get("pid")
            except FileNotFoundError:
                return None

        _pump(lambda: endpoint_pid() == process.pid or process.poll() is not None, _PROCESS_TIMEOUT)
        self.assertIsNone(process.poll(), output())
        self.assertEqual(os.stat(self.runtime_file()).st_mode & 0o777, 0o600)
        self.assert_serves(port)

        with open(flag, "w", encoding="utf-8"):
            pass
        _pump(lambda: process.poll() is not None, _PROCESS_TIMEOUT)
        self.assertEqual(process.returncode, 0, output())
        self.assertFalse(os.path.exists(self.runtime_file()), output())
        self.assertNotIn(self.token(), output())

    def test_port_in_use_is_shown_and_recovered(self):
        first = _free_port()
        blocker = socket.socket()
        self.addCleanup(blocker.close)
        blocker.bind((config.HOST, 0))
        blocker.listen()
        taken = blocker.getsockname()[1]

        def body(page):
            page.apply(True, first)
            self.assertEqual(self.state(), "running")

            page.apply(True, taken)
            self.assertTrue(page.status.startswith("Error: "), page.status)
            self.assertEqual(self.state(), "error")
            self.assertIsNone(self.manager.status()["url"])
            self.assertFalse(os.path.exists(self.runtime_file()))
            self.assert_refused(first)
            saved = config.load_settings()
            self.assertEqual((saved.enabled, saved.port), (True, taken))

            # The endpoint of another, running process is not ours to remove.
            foreign = json.dumps({"pid": os.getppid(), "port": taken})
            with open(self.runtime_file(), "w", encoding="utf-8") as stream:
                stream.write(foreign)
            page.click("mcpStart")
            self.assertTrue(page.status.startswith("Error: "), page.status)
            with open(self.runtime_file(), encoding="utf-8") as stream:
                self.assertEqual(stream.read(), foreign)
            os.unlink(self.runtime_file())

            second = _free_port()
            page.apply(True, second)
            self.assertEqual(page.status, f"Running on http://127.0.0.1:{second}/mcp")
            self.assert_serves(second)

        self.in_preferences(body)

    def test_reset_while_listening(self):
        port = _free_port()

        def body(page):
            page.workspace.setText(tempfile.gettempdir())
            page.apply(True, port)
            self.assertEqual(self.state(), "running")

            page.reset_page()
            self.assertFalse(page.enabled.isChecked())
            self.assertEqual(page.port.value(), 47110)
            self.assertEqual(page.workspace.text(), "")
            self.assertIs(lifecycle.MCPServerManager.instance(), self.manager)
            self.assertEqual(page.status, f"Running on http://127.0.0.1:{port}/mcp")
            self.assert_serves(port)

            page.press(QtWidgets.QDialogButtonBox.Apply)
            self.assertEqual(page.status, "Stopped")
            self.assert_refused(port)

        self.in_preferences(body)
        self.assertEqual(config.load_settings(), config.Settings())
        self.assertFalse(os.path.exists(self.runtime_file()))

    def test_rotation_revokes_clients(self):
        port = _free_port()

        def body(page):
            page.apply(True, port)
            old = self.token()
            connected = self.accepted_connection(port)

            page.click("mcpRegenerateToken")
            new = self.token()
            self.assertNotEqual(new, old)
            self.assertEqual(page.child(QtWidgets.QLineEdit, "mcpToken").text(), new)
            self.assert_unauthorized(connected, old)
            self.assertEqual(_discover(port, old)[0], 401)
            self.assertEqual(_discover(port, new)[0], 200)

        self.in_preferences(body)

    def test_apply_disable_revokes_accepted_connection(self):
        port = _free_port()

        def body(page):
            page.apply(True, port)
            token = self.token()
            connected = self.accepted_connection(port)

            page.apply(False, port)
            self.assertEqual(page.status, "Stopped")
            self.assert_unauthorized(connected, token)
            self.assert_refused(port)

            page.apply(True, port)
            self.assertEqual(_discover(port, token)[0], 200)

        self.in_preferences(body)

    def test_stop_button_revokes_accepted_connection(self):
        port = _free_port()

        def body(page):
            page.apply(True, port)
            token = self.token()
            connected = self.accepted_connection(port)

            page.click("mcpStop")
            self.assertEqual(page.status, "Stopped")
            self.assert_unauthorized(connected, token)
            self.assert_refused(port)

            page.click("mcpStart")
            self.assertEqual(_discover(port, token)[0], 200)

        self.in_preferences(body)

    def test_workspace_takes_only_absolute_paths(self):
        def body(page):
            page.workspace.setFocus()
            page.workspace.insert("relative/folder")
            self.assertEqual(page.workspace.text(), "")
            page.workspace.insert(tempfile.gettempdir())
            page.press(QtWidgets.QDialogButtonBox.Apply)
            self.assertEqual(config.load_settings().allowed_workspace, tempfile.gettempdir())
            page.click("mcpClearWorkspace")
            page.press(QtWidgets.QDialogButtonBox.Apply)
            self.assertEqual(config.load_settings().allowed_workspace, "")

        self.in_preferences(body)
