# SPDX-License-Identifier: LGPL-2.1-or-later

"""MCP settings and the per-user bearer token and runtime endpoint files.

Non-secret settings live in the FreeCAD parameter system. The server only ever
listens on the loopback address, so there is no host setting.

Storage policy for secrets: the bearer token is never written to ``user.cfg`` or
any other FreeCAD parameter. It is kept in ``mcp_auth.json`` in the user's
application data directory, next to ``mcp_runtime.json`` which describes the
running endpoint. Both files are POSIX owner-only (mode ``0600``): they are
written to a new, exclusively created temporary file in the same directory and
then atomically moved into place, so their content is never readable by other
users and never partially written. Anything running as the same user can read
them; that is the trust boundary.

Several FreeCAD processes can share these files. Every operation that changes
them holds an exclusive ``flock`` on ``mcp_store.lock`` from its first read to its
last write. That file is empty and is never deleted. Reading needs no lock,
because a file is only ever replaced as a whole.
"""

import contextlib
import fcntl
import hmac
import json
import os
import secrets
from dataclasses import dataclass

import mcpserver

PARAMETER_PATH = "User parameter:BaseApp/Preferences/Mod/MCP"

HOST = "127.0.0.1"
ENDPOINT_PATH = "/mcp"

MIN_PORT = 1024
MAX_PORT = 65535
DEFAULT_REQUEST_TIMEOUT_SEC = 60
MIN_REQUEST_TIMEOUT_SEC = 5
MAX_REQUEST_TIMEOUT_SEC = 600
LOG_LEVELS = ("error", "warning", "info", "debug")
DEFAULT_LOG_LEVEL = "info"
MIN_LIVE_STEP_MSEC = 50
MAX_LIVE_STEP_MSEC = 2000
DEFAULT_LIVE_STEP_MSEC = 400

AUTH_FILE_NAME = "mcp_auth.json"
RUNTIME_FILE_NAME = "mcp_runtime.json"
LOCK_FILE_NAME = "mcp_store.lock"
FILE_MODE = 0o600


class ConfigError(ValueError):
    """A setting has a value that is not allowed."""


class AuthStoreError(RuntimeError):
    """An auth or runtime file exists but cannot be used."""


def _check_int_range(name: str, value: object, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ConfigError(f"{name} must be an integer from {low} to {high}, got {value!r}")
    return value


def validate_port(port: object) -> int:
    """Return ``port`` if it is an allowed TCP port, else raise ``ConfigError``."""
    return _check_int_range("Port", port, MIN_PORT, MAX_PORT)


@dataclass(frozen=True)
class Settings:
    """The non-secret MCP settings. Creating an instance validates it."""

    enabled: bool = False
    port: int = mcpserver.DEFAULT_PORT
    # Blank means that no workspace is configured: file I/O must be refused.
    allowed_workspace: str = ""
    request_timeout_sec: int = DEFAULT_REQUEST_TIMEOUT_SEC
    log_level: str = DEFAULT_LOG_LEVEL
    # Show the work of the clients step by step, and how long one step takes.
    live_build: bool = True
    live_step_msec: int = DEFAULT_LIVE_STEP_MSEC

    def __post_init__(self) -> None:
        if not isinstance(self.enabled, bool):
            raise ConfigError(f"Enabled must be a boolean, got {self.enabled!r}")
        validate_port(self.port)
        workspace = self.allowed_workspace
        if not isinstance(workspace, str) or (workspace and not os.path.isabs(workspace)):
            raise ConfigError(f"AllowedWorkspace must be blank or absolute, got {workspace!r}")
        _check_int_range(
            "RequestTimeoutSec",
            self.request_timeout_sec,
            MIN_REQUEST_TIMEOUT_SEC,
            MAX_REQUEST_TIMEOUT_SEC,
        )
        if self.log_level not in LOG_LEVELS:
            raise ConfigError(f"LogLevel must be one of {LOG_LEVELS}, got {self.log_level!r}")
        if not isinstance(self.live_build, bool):
            raise ConfigError(f"LiveBuild must be a boolean, got {self.live_build!r}")
        _check_int_range(
            "LiveStepMsec", self.live_step_msec, MIN_LIVE_STEP_MSEC, MAX_LIVE_STEP_MSEC
        )

    @property
    def host(self) -> str:
        return HOST


def _default_parameters():
    import FreeCAD

    return FreeCAD.ParamGet(PARAMETER_PATH)


def load_settings(parameters=None) -> Settings:
    """Read the settings. An invalid persisted value raises ``ConfigError``."""
    if parameters is None:
        parameters = _default_parameters()
    return Settings(
        enabled=parameters.GetBool("Enabled", False),
        port=parameters.GetInt("Port", mcpserver.DEFAULT_PORT),
        allowed_workspace=parameters.GetString("AllowedWorkspace", ""),
        request_timeout_sec=parameters.GetInt("RequestTimeoutSec", DEFAULT_REQUEST_TIMEOUT_SEC),
        log_level=parameters.GetString("LogLevel", DEFAULT_LOG_LEVEL),
        live_build=parameters.GetBool("LiveBuild", True),
        live_step_msec=parameters.GetInt("LiveStepMsec", DEFAULT_LIVE_STEP_MSEC),
    )


def save_settings(settings: Settings, parameters=None) -> None:
    """Write the settings. ``settings`` is already validated by construction."""
    if parameters is None:
        parameters = _default_parameters()
    parameters.SetBool("Enabled", settings.enabled)
    parameters.SetInt("Port", settings.port)
    parameters.SetString("AllowedWorkspace", settings.allowed_workspace)
    parameters.SetInt("RequestTimeoutSec", settings.request_timeout_sec)
    parameters.SetString("LogLevel", settings.log_level)
    parameters.SetBool("LiveBuild", settings.live_build)
    parameters.SetInt("LiveStepMsec", settings.live_step_msec)


def _read_json(path: str) -> dict | None:
    """Return the JSON object in ``path``, or None if there is no such file.

    An auth file that does not have mode ``FILE_MODE`` is given it again. Any other
    file is left as it is: reading the runtime file of another process must not
    change it.
    """
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    except OSError as error:
        raise AuthStoreError(f"cannot open {path}: {error.strerror}") from error
    try:
        with os.fdopen(descriptor, "r", encoding="utf-8") as stream:
            if (
                os.path.basename(path) == AUTH_FILE_NAME
                and os.fstat(stream.fileno()).st_mode & 0o777 != FILE_MODE
            ):
                os.fchmod(stream.fileno(), FILE_MODE)
            content = json.load(stream)
    except (OSError, ValueError) as error:
        # The decode error text can quote the file, which may hold the token.
        raise AuthStoreError(f"cannot read {path}") from error
    if not isinstance(content, dict):
        raise AuthStoreError(f"{path} does not hold a JSON object")
    return content


def _write_json(path: str, content: dict) -> None:
    """Atomically replace ``path`` with an owner-only file holding ``content``."""
    directory, name = os.path.split(path)
    os.makedirs(directory, exist_ok=True)
    temporary = os.path.join(directory, f".{name}.{secrets.token_hex(8)}.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, FILE_MODE)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            # The umask may have removed owner bits from the requested mode.
            os.fchmod(stream.fileno(), FILE_MODE)
            json.dump(content, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except BaseException:
        if os.path.lexists(temporary):
            os.unlink(temporary)
        raise


class AuthStore:
    """The bearer token and runtime endpoint files of one user.

    Every call reads from disk, so a rotation takes effect at once, also when
    another FreeCAD process made it.
    """

    def __init__(self, directory: str | None = None) -> None:
        if directory is None:
            import FreeCAD

            directory = FreeCAD.getUserAppDataDir()
        self._directory = directory

    def auth_file_path(self) -> str:
        return os.path.join(self._directory, AUTH_FILE_NAME)

    def runtime_file_path(self) -> str:
        return os.path.join(self._directory, RUNTIME_FILE_NAME)

    @contextlib.contextmanager
    def _locked(self):
        """Exclude every other writer, in this process or another one.

        Not reentrant: a second ``_locked`` inside the first would block for ever.
        """
        os.makedirs(self._directory, exist_ok=True)
        path = os.path.join(self._directory, LOCK_FILE_NAME)
        descriptor = os.open(path, os.O_RDONLY | os.O_CREAT | os.O_NOFOLLOW, FILE_MODE)
        try:
            os.fchmod(descriptor, FILE_MODE)
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            yield
        finally:
            os.close(descriptor)  # also releases the lock

    def _read_auth(self) -> tuple[str, int] | None:
        path = self.auth_file_path()
        record = _read_json(path)
        if record is None:
            return None
        token = record.get("token")
        version = record.get("token_version")
        if not isinstance(token, str) or not token or type(version) is not int or version < 1:
            raise AuthStoreError(f"{path} is not a valid token file; rotate the token")
        return token, version

    def _new_token(self, version: int) -> str:
        token = secrets.token_urlsafe(32)
        _write_json(self.auth_file_path(), {"token": token, "token_version": version})
        return token

    def _ensure_token(self) -> tuple[str, int]:
        """Return ``(token, version)``, creating them if needed. Needs the lock."""
        record = self._read_auth()
        if record is not None:
            return record
        return self._new_token(1), 1

    def get_or_create_token(self) -> str:
        """Return the persistent token, creating it on first use.

        A damaged token file raises ``AuthStoreError``; ``rotate_token`` replaces it.
        """
        with self._locked():
            return self._ensure_token()[0]

    def rotate_token(self) -> str:
        """Replace the token, which invalidates the previous one."""
        with self._locked():
            try:
                record = self._read_auth()
            except AuthStoreError:
                record = None
            version = record[1] + 1 if record else 1
            token = self._new_token(version)

            try:
                endpoint = _read_json(self.runtime_file_path())
            except AuthStoreError:
                endpoint = None
            if endpoint is not None:
                endpoint["token_version"] = version
                _write_json(self.runtime_file_path(), endpoint)
            return token

    def verify_token(self, candidate: object) -> tuple[bool, int]:
        """Return ``(ok, token_version)``. The version is 0 without a usable token."""
        try:
            record = self._read_auth()
        except AuthStoreError:
            record = None
        if record is None:
            return False, 0
        token, version = record
        if not isinstance(candidate, str):
            return False, version
        ok = hmac.compare_digest(
            candidate.encode("utf-8", "surrogatepass"), token.encode("utf-8", "surrogatepass")
        )
        return ok, version

    def publish_runtime_endpoint(self, port: int, protocol_versions) -> dict:
        """Record that this process serves MCP on ``port``."""
        validate_port(port)
        with self._locked():
            endpoint = {
                "url": f"http://{HOST}:{port}{ENDPOINT_PATH}",
                "port": port,
                "pid": os.getpid(),
                "protocol_versions": list(protocol_versions),
                "token_version": self._ensure_token()[1],
            }
            _write_json(self.runtime_file_path(), endpoint)
        return endpoint

    def clear_runtime_endpoint(self, expected_pid: int | None = None) -> bool:
        """Delete the runtime file only if it records ``expected_pid``.

        The default is this process, so that an instance which failed to start
        never removes the endpoint of another one. Returns True if deleted.
        """
        if expected_pid is None:
            expected_pid = os.getpid()
        with self._locked():
            try:
                endpoint = _read_json(self.runtime_file_path())
            except AuthStoreError:
                return False
            if endpoint is None or endpoint.get("pid") != expected_pid:
                return False
            try:
                os.unlink(self.runtime_file_path())
            except FileNotFoundError:
                return False
        return True
