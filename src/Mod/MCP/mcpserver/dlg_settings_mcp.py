# SPDX-License-Identifier: LGPL-2.1-or-later

"""The Preferences -> General -> MCP page.

The page only shows and changes things. The listener belongs to
``MCPServerManager``, which outlives every page.

The settings are kept when the user applies the dialog. The Start, Stop, Restart,
Pause and token buttons act at once and write no setting. Applying makes the server
follow the settings again.

Every widget that holds a setting has the ``prefPath`` and ``prefEntry``
properties, by which the Reset button of the dialog finds what to remove.
"""

import FreeCAD
from PySide6 import QtCore, QtGui, QtWidgets

import mcpserver
from mcpserver import client_snippets, config, lifecycle, status_indicator

translate = FreeCAD.Qt.translate

_CONTEXT = "DlgSettingsMCP"
_PREF_PATH = "Mod/MCP"
_REFRESH_MSEC = 1000
# The client shown last under "Agent setup". Only this page uses it.
_SETUP_CLIENT = "SetupClient"


def _persisted(widget: QtWidgets.QWidget, entry: str) -> None:
    widget.setProperty("prefPath", _PREF_PATH)
    widget.setProperty("prefEntry", entry)


def _note(text: str) -> QtWidgets.QLabel:
    label = QtWidgets.QLabel(text)
    label.setWordWrap(True)
    return label


class _Form(QtWidgets.QWidget):
    """The page, never lower than its wrapped texts need at the present width.

    The scroll area of the dialog goes by the minimum size of the layout, which
    does not count the additional lines. The rows would be squeezed together. With
    less than the preferred height the layout also takes room from boxes that have
    none to spare, so the minimum of the height for the width is not enough.
    """

    def event(self, event: QtCore.QEvent) -> bool:
        done = super().event(event)
        if event.type() in (QtCore.QEvent.Resize, QtCore.QEvent.LayoutRequest):
            self.setMinimumHeight(max(0, self.layout().totalHeightForWidth(self.width())))
        return done


class DlgSettingsMCP:
    """A Python preference page: ``form``, ``loadSettings`` and ``saveSettings``."""

    def __init__(self) -> None:
        self._manager = lifecycle.MCPServerManager.instance()
        self._page_error: str | None = None
        self._log_level = config.DEFAULT_LOG_LEVEL

        self.form = _Form()
        self.form.setObjectName("DlgSettingsMCP")
        self.form.setWindowTitle("MCP")
        layout = QtWidgets.QVBoxLayout(self.form)
        layout.addWidget(self._server_group())
        layout.addWidget(self._live_group())
        layout.addWidget(self._workspace_group())
        layout.addWidget(self._token_group())
        layout.addWidget(self._setup_group())
        layout.addStretch()

        # The server can change while the page is open.
        timer = QtCore.QTimer(self.form)
        timer.timeout.connect(self._refresh)
        timer.start(_REFRESH_MSEC)

    # Layout

    def _button(self, name: str, text: str, clicked) -> QtWidgets.QPushButton:
        button = QtWidgets.QPushButton(text)
        button.setObjectName(name)
        # Enter in a field of the dialog must not press one of these.
        button.setAutoDefault(False)
        button.clicked.connect(clicked)
        return button

    def _server_group(self) -> QtWidgets.QGroupBox:
        group = QtWidgets.QGroupBox(translate(_CONTEXT, "Server"))
        rows = QtWidgets.QFormLayout(group)

        self._enabled = QtWidgets.QCheckBox(
            translate(_CONTEXT, "Enable MCP server (auto-start on launch)")
        )
        self._enabled.setObjectName("mcpEnabled")
        _persisted(self._enabled, "Enabled")
        rows.addRow(self._enabled)

        address = QtWidgets.QLabel(translate(_CONTEXT, "127.0.0.1 (local only)"))
        address.setObjectName("mcpAddress")
        rows.addRow(translate(_CONTEXT, "Address"), address)

        self._port = QtWidgets.QSpinBox()
        self._port.setObjectName("mcpPort")
        self._port.setRange(config.MIN_PORT, config.MAX_PORT)
        self._port.setValue(mcpserver.DEFAULT_PORT)
        _persisted(self._port, "Port")
        self._port.valueChanged.connect(self._refresh_snippet)
        rows.addRow(translate(_CONTEXT, "Port"), self._port)

        self._timeout = QtWidgets.QSpinBox()
        self._timeout.setObjectName("mcpTimeout")
        self._timeout.setRange(config.MIN_REQUEST_TIMEOUT_SEC, config.MAX_REQUEST_TIMEOUT_SEC)
        self._timeout.setValue(config.DEFAULT_REQUEST_TIMEOUT_SEC)
        self._timeout.setSuffix(translate(_CONTEXT, " s"))
        _persisted(self._timeout, "RequestTimeoutSec")
        rows.addRow(translate(_CONTEXT, "Request timeout"), self._timeout)

        self._status = _note("")
        self._status.setObjectName("mcpStatus")
        self._status.setTextFormat(QtCore.Qt.PlainText)
        self._status.setTextInteractionFlags(QtCore.Qt.TextSelectableByMouse)
        state = QtWidgets.QHBoxLayout()
        # The same rectangle as in the title bar.
        indicator = status_indicator.StatusIndicator(self._manager)
        indicator.setObjectName("mcpPageIndicator")
        state.addWidget(indicator)
        state.addWidget(self._status, 1)
        rows.addRow(translate(_CONTEXT, "Status"), state)

        buttons = QtWidgets.QHBoxLayout()
        buttons.addWidget(self._button("mcpStart", translate(_CONTEXT, "Start"), self._start))
        buttons.addWidget(self._button("mcpStop", translate(_CONTEXT, "Stop"), self._stop))
        buttons.addWidget(self._button("mcpRestart", translate(_CONTEXT, "Restart"), self._restart))
        self._pause_button = self._button("mcpPause", translate(_CONTEXT, "Pause"), self._pause)
        buttons.addWidget(self._pause_button)
        buttons.addStretch()
        rows.addRow(buttons)
        rows.addRow(
            _note(
                translate(
                    _CONTEXT,
                    "Start, Stop, Restart and Pause act at once, on the saved settings. "
                    "OK and Apply make the server follow the settings on this page.",
                )
            )
        )
        rows.addRow(
            _note(
                translate(
                    _CONTEXT,
                    "The rectangle in the title bar is red when the server is off, gray when it "
                    "is idle, green while an AI client works and orange when it is paused.",
                )
            )
        )
        return group

    def _live_group(self) -> QtWidgets.QGroupBox:
        group = QtWidgets.QGroupBox(translate(_CONTEXT, "Live building"))
        rows = QtWidgets.QFormLayout(group)
        self._live = QtWidgets.QCheckBox(
            translate(_CONTEXT, "Show each step in the 3D view while an AI client builds")
        )
        self._live.setObjectName("mcpLiveBuild")
        _persisted(self._live, "LiveBuild")
        rows.addRow(self._live)

        self._live_step = QtWidgets.QSpinBox()
        self._live_step.setObjectName("mcpLiveStep")
        self._live_step.setRange(config.MIN_LIVE_STEP_MSEC, config.MAX_LIVE_STEP_MSEC)
        self._live_step.setSingleStep(50)
        self._live_step.setValue(config.DEFAULT_LIVE_STEP_MSEC)
        self._live_step.setSuffix(translate(_CONTEXT, " ms"))
        _persisted(self._live_step, "LiveStepMsec")
        rows.addRow(translate(_CONTEXT, "Time per step"), self._live_step)
        self._live.toggled.connect(self._live_step.setEnabled)
        return group

    def _workspace_group(self) -> QtWidgets.QGroupBox:
        group = QtWidgets.QGroupBox(translate(_CONTEXT, "Workspace security"))
        layout = QtWidgets.QVBoxLayout(group)
        layout.addWidget(QtWidgets.QLabel(translate(_CONTEXT, "Allowed Workspace Directory")))

        row = QtWidgets.QHBoxLayout()
        self._workspace = QtWidgets.QLineEdit()
        self._workspace.setObjectName("mcpWorkspace")
        # Only blank or an absolute path can be typed.
        self._workspace.setValidator(
            QtGui.QRegularExpressionValidator(QtCore.QRegularExpression("(/.*)?"), self._workspace)
        )
        _persisted(self._workspace, "AllowedWorkspace")
        row.addWidget(self._workspace)
        row.addWidget(
            self._button("mcpBrowse", translate(_CONTEXT, "Browse…"), self._browse_workspace)
        )
        row.addWidget(
            self._button("mcpClearWorkspace", translate(_CONTEXT, "Clear"), self._workspace.clear)
        )
        layout.addLayout(row)
        layout.addWidget(
            _note(
                translate(
                    _CONTEXT,
                    "Opening, saving, importing and exporting files stay disabled "
                    "until a folder is chosen.",
                )
            )
        )
        return group

    def _token_group(self) -> QtWidgets.QGroupBox:
        group = QtWidgets.QGroupBox(translate(_CONTEXT, "Authentication"))
        layout = QtWidgets.QVBoxLayout(group)

        self._token = QtWidgets.QLineEdit()
        self._token.setObjectName("mcpToken")
        self._token.setReadOnly(True)
        self._token.setEchoMode(QtWidgets.QLineEdit.Password)
        layout.addWidget(self._token)

        row = QtWidgets.QHBoxLayout()
        self._show_token = self._button(
            "mcpShowToken", translate(_CONTEXT, "Show"), self._toggle_token
        )
        row.addWidget(self._show_token)
        row.addWidget(
            self._button("mcpCopyToken", translate(_CONTEXT, "Copy Token"), self._copy_token)
        )
        row.addWidget(
            self._button(
                "mcpRegenerateToken",
                translate(_CONTEXT, "Regenerate Token"),
                self._regenerate_token,
            )
        )
        row.addStretch()
        layout.addLayout(row)
        return group

    def _setup_group(self) -> QtWidgets.QGroupBox:
        group = QtWidgets.QGroupBox(translate(_CONTEXT, "Agent setup"))
        layout = QtWidgets.QVBoxLayout(group)

        self._client = QtWidgets.QComboBox()
        self._client.setObjectName("mcpClient")
        self._client.addItems(list(client_snippets.CLIENTS))
        _persisted(self._client, _SETUP_CLIENT)
        self._client.currentIndexChanged.connect(self._refresh_snippet)
        layout.addWidget(self._client)

        self._notice = _note("")
        self._notice.setObjectName("mcpSnippetNotice")
        layout.addWidget(self._notice)

        self._snippet = QtWidgets.QPlainTextEdit()
        self._snippet.setObjectName("mcpSnippet")
        self._snippet.setReadOnly(True)
        self._snippet.setMinimumHeight(110)
        layout.addWidget(self._snippet)

        row = QtWidgets.QHBoxLayout()
        self._copy_setup_button = self._button(
            "mcpCopySetup", translate(_CONTEXT, "Copy Setup"), self._copy_setup
        )
        row.addWidget(self._copy_setup_button)
        row.addStretch()
        layout.addLayout(row)
        return group

    # The preference page interface

    def loadSettings(self) -> None:
        self._page_error = None
        try:
            settings = config.load_settings()
        except config.ConfigError as error:
            settings = config.Settings()
            self._page_error = str(error)
        self._log_level = settings.log_level
        self._enabled.setChecked(settings.enabled)
        self._port.setValue(settings.port)
        self._timeout.setValue(settings.request_timeout_sec)
        self._workspace.setText(settings.allowed_workspace)
        self._live.setChecked(settings.live_build)
        self._live_step.setEnabled(settings.live_build)
        self._live_step.setValue(settings.live_step_msec)
        client = FreeCAD.ParamGet(config.PARAMETER_PATH).GetString(_SETUP_CLIENT, "")
        # An unknown name, or none, gives the first one.
        self._client.setCurrentIndex(max(0, self._client.findText(client)))
        self._load_token()
        self._refresh()

    def saveSettings(self) -> None:
        """Keep the settings and make the server follow them.

        They are kept also if the server then cannot start, and the status shows
        why: the user can change the port and apply again.
        """
        self._port.interpretText()
        self._timeout.interpretText()
        self._live_step.interpretText()
        try:
            settings = config.Settings(
                enabled=self._enabled.isChecked(),
                port=self._port.value(),
                allowed_workspace=self._workspace.text(),
                request_timeout_sec=self._timeout.value(),
                log_level=self._log_level,
                live_build=self._live.isChecked(),
                live_step_msec=self._live_step.value(),
            )
        except config.ConfigError as error:
            self._show_page_error(str(error))
            return
        config.save_settings(settings)
        FreeCAD.ParamGet(config.PARAMETER_PATH).SetString(
            _SETUP_CLIENT, self._client.currentText()
        )
        self._page_error = None
        self._manager.apply_config(settings)
        # Starting the server creates a missing token.
        self._load_token()
        self._refresh()

    # Status and setup text

    def _show_page_error(self, message: str) -> None:
        self._page_error = message
        self._refresh()

    def _refresh(self) -> None:
        status = self._manager.status()
        message = self._page_error
        if message is None and status["state"] == lifecycle.STATE_ERROR:
            message = status["last_error"]
        if message is not None:
            text = translate(_CONTEXT, "Error: {}").format(message)
            style = "color: #d32f2f;"
        elif status["state"] == lifecycle.STATE_RUNNING:
            text = translate(_CONTEXT, "Running on {}").format(status["url"])
            style = "color: #2e7d32;"
        else:
            text = translate(_CONTEXT, "Stopped")
            style = ""
        self._pause_button.setEnabled(status["state"] == lifecycle.STATE_RUNNING)
        self._pause_button.setText(
            translate(_CONTEXT, "Resume") if status["paused"] else translate(_CONTEXT, "Pause")
        )
        if self._status.text() != text:
            self._status.setText(text)
            self._status.setStyleSheet(style)
        self._refresh_snippet()

    def _refresh_snippet(self) -> None:
        client = self._client.currentText()
        # The port that is served now, or else the one that would be.
        port = self._manager.status()["port"] or self._port.value()
        snippet = client_snippets.client_snippet(client, self._manager.auth_store, port)
        if not snippet.available:
            notice = translate(
                _CONTEXT,
                "The stdio bridge is unavailable. Direct HTTP setup is still available.",
            )
        elif client == client_snippets.HTTP:
            notice = translate(
                _CONTEXT,
                "Run the line of your client, and set {} in the environment of that "
                "client to the token above.",
            ).format(client_snippets.TOKEN_ENV_VAR)
        elif client == client_snippets.CLAUDE_DESKTOP:
            notice = translate(
                _CONTEXT, "Add this to claude_desktop_config.json. It holds no secret."
            )
        else:
            notice = translate(_CONTEXT, "Run this in a terminal. It holds no secret.")
        if self._notice.text() != notice:
            self._notice.setText(notice)
        # Setting the same text again would drop the selection of the user.
        if self._snippet.toPlainText() != snippet.text:
            self._snippet.setPlainText(snippet.text)
        self._copy_setup_button.setEnabled(snippet.available)

    # Actions

    def _start(self) -> None:
        self._page_error = None
        self._manager.start()
        self._load_token()
        self._refresh()

    def _stop(self) -> None:
        self._page_error = None
        self._manager.stop()
        self._refresh()

    def _restart(self) -> None:
        self._page_error = None
        self._manager.restart()
        self._load_token()
        self._refresh()

    def _pause(self) -> None:
        if self._manager.status()["paused"]:
            self._manager.resume()
        else:
            self._manager.pause()
        self._refresh()

    def _browse_workspace(self) -> None:
        directory = QtWidgets.QFileDialog.getExistingDirectory(
            self.form,
            translate(_CONTEXT, "Allowed Workspace Directory"),
            self._workspace.text(),
        )
        if directory:
            self._workspace.setText(directory)

    def _read_token(self) -> str | None:
        """Return the current token, or None after showing why there is none."""
        try:
            return self._manager.auth_store.get_or_create_token()
        except (OSError, config.AuthStoreError) as error:
            self._show_page_error(str(error))
            return None

    def _load_token(self) -> None:
        self._token.setText(self._read_token() or "")

    def _toggle_token(self) -> None:
        hidden = self._token.echoMode() == QtWidgets.QLineEdit.Password
        self._token.setEchoMode(
            QtWidgets.QLineEdit.Normal if hidden else QtWidgets.QLineEdit.Password
        )
        self._show_token.setText(
            translate(_CONTEXT, "Hide") if hidden else translate(_CONTEXT, "Show")
        )

    def _copy_token(self) -> None:
        token = self._read_token()
        if token is not None:
            self._token.setText(token)
            QtWidgets.QApplication.clipboard().setText(token)

    def _regenerate_token(self) -> None:
        try:
            token = self._manager.rotate_token()
        except (OSError, config.AuthStoreError) as error:
            self._show_page_error(str(error))
            return
        self._page_error = None
        self._token.setText(token)
        self._refresh()

    def _copy_setup(self) -> None:
        QtWidgets.QApplication.clipboard().setText(self._snippet.toPlainText())
