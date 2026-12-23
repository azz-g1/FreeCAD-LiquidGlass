# SPDX-License-Identifier: LGPL-2.1-or-later

"""Loopback-only Streamable HTTP transport of MCP 2026-07-28 and 2025-11-25.

``POST /mcp`` carries one JSON-RPC message and is answered with
``application/json``, or with ``202`` and no body when there is nothing to
answer. There are no server-sent events, so every other method is ``405``.

``initialize`` is answered with an ``Mcp-Session-Id``. It only tells the clients
apart, see ``agents``: the server keeps no state that a request depends on, and one
without the header, or with an unknown one, is served all the same. ``DELETE`` with
the header says that the client is done.

Every request must name this server in ``Host``, must not come from a web page of
another origin, and must carry the bearer token. All of that is checked before
the body is parsed. Nothing a client sends is ever copied into the log.

A 2026-07-28 request must mirror its version, method and, where it names one, its
tool, resource or prompt in the ``MCP-Protocol-Version``, ``Mcp-Method`` and
``Mcp-Name`` headers. Such a request that cannot be run is answered with ``400``,
or with ``404`` for an unknown method, and never reaches the executor.

Requests that may touch FreeCAD documents are run through an ``executor(context,
fn)`` hook, which must return ``fn()`` or raise ``McpError``. The default calls
``fn`` on the HTTP thread. All other methods always run on the HTTP thread, so
that discovery cannot block on a busy main thread.
"""

import base64
import http.server
import json
import re
import socket
import socketserver
import sys
import threading
import time
from collections.abc import Callable

from mcpserver import agents, config, protocol

MAX_BODY_BYTES = 4 * 1024 * 1024

# Reading from a client that stops sending ends after this long.
_SOCKET_TIMEOUT_SEC = 30
# A rejected body is still read, within these limits: closing with unread data
# resets the connection, and the client would never see the reply.
_DRAIN_LIMIT_BYTES = 4 * MAX_BODY_BYTES
_DRAIN_TIMEOUT_SEC = 5

_LOOPBACK_ORIGIN = re.compile(r"http://(?:127\.0\.0\.1|localhost|\[::1\])(?::[0-9]{1,5})?")
_CONTENT_LENGTH = re.compile(r"[0-9]{1,12}")

# Only these method names are written to the log. Anything else a client sends
# could be a secret.
_LOGGED_METHODS = frozenset(
    "initialize ping server/discover tools/list tools/call resources/list "
    "resources/templates/list resources/read prompts/list prompts/get "
    "notifications/initialized notifications/cancelled".split()
)

# The methods that need Mcp-Name, and the parameter it mirrors.
_SESSION_HEADER = "Mcp-Session-Id"
_NAMED_METHODS = {"tools/call": "name", "resources/read": "uri", "prompts/get": "name"}
_HEADER_TEXT = re.compile(r"[\t -~]*")
_BASE64_PREFIX = "=?base64?"
_BASE64_SUFFIX = "?="

# Argument names by which a tool call says which document it works on.
_DOCUMENT_ARGUMENTS = ("doc_name", "document", "document_name")


def _default_log(message: str) -> None:
    import FreeCAD

    FreeCAD.Console.PrintLog(f"MCP: {message}\n")


def _direct_executor(context: protocol.RequestContext, fn: Callable):
    return fn()


def _reject_constant(name: str):
    raise ValueError(f"{name} is not JSON")


def _decode_name(value: str) -> str | None:
    """Return the name an ``Mcp-Name`` value stands for, or None if it is malformed."""
    if not (
        len(value) >= len(_BASE64_PREFIX) + len(_BASE64_SUFFIX)
        and value.startswith(_BASE64_PREFIX)
        and value.endswith(_BASE64_SUFFIX)
    ):
        return value
    try:
        encoded = value[len(_BASE64_PREFIX) : -len(_BASE64_SUFFIX)]
        return base64.b64decode(encoded, validate=True).decode("utf-8")
    except ValueError:
        return None


class _HttpServer(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, owner: "McpHttpServer") -> None:
        self.owner = owner
        super().__init__(address, _RequestHandler)

    def server_bind(self) -> None:
        # HTTPServer.server_bind looks up the host name, which can take seconds.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def handle_error(self, request, client_address) -> None:
        # The default prints a traceback, whose text could quote the request.
        error = sys.exc_info()[1]
        self.owner.log(f"HTTP connection failed: {type(error).__name__}")


class _RequestHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = _SOCKET_TIMEOUT_SEC

    def __getattr__(self, name: str):
        # BaseHTTPRequestHandler looks up do_<METHOD> and answers 501 without
        # it. Every method must pass the same checks.
        if name.startswith("do_"):
            return self._handle
        raise AttributeError(name)

    def version_string(self) -> str:
        return "FreeCAD-MCP"

    def log_message(self, format: str, *args) -> None:
        # The default writes the request line to stderr.
        pass

    def _reply(self, status: int, message: dict | None = None, headers: dict | None = None) -> None:
        body = b"" if message is None else json.dumps(message, separators=(",", ":")).encode()
        # One request per connection: unread data can never become a request.
        self.close_connection = True
        self.send_response(status)
        if message is not None:
            self.send_header("Content-Type", "application/json")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _declared_length(self) -> int | None:
        """Return the ``Content-Length``, 0 without one, or None if it is invalid."""
        values = set(self.headers.get_all("Content-Length", []))
        if not values:
            return 0
        value = values.pop().strip()
        if values or not _CONTENT_LENGTH.fullmatch(value):
            return None
        return int(value)

    def _reject(self, status: int, headers: dict | None = None) -> None:
        """Answer without having read the body."""
        self._reply(status, headers=headers)
        length = self._declared_length()
        remaining = min(length or 0, _DRAIN_LIMIT_BYTES)
        deadline = time.monotonic() + _DRAIN_TIMEOUT_SEC
        try:
            self.wfile.flush()
            self.connection.shutdown(socket.SHUT_WR)
            while remaining > 0 and time.monotonic() < deadline:
                self.connection.settimeout(max(deadline - time.monotonic(), 0.001))
                chunk = self.rfile.read1(min(remaining, 65536))
                if not chunk:
                    break
                remaining -= len(chunk)
        except OSError:
            pass  # the client is gone or too slow; the connection is closed anyway

    def _host_is_valid(self) -> bool:
        port = self.server.owner.actual_port
        hosts = self.headers.get_all("Host", [])
        return len(hosts) == 1 and hosts[0] in (f"{config.HOST}:{port}", f"localhost:{port}")

    def _origin_is_valid(self) -> bool:
        origins = self.headers.get_all("Origin", [])
        return all(_LOOPBACK_ORIGIN.fullmatch(origin) for origin in origins)

    def _authenticate(self) -> tuple[str, int] | None:
        """Return ``(token, token_version)`` for a valid bearer token, else None."""
        values = self.headers.get_all("Authorization", [])
        if len(values) != 1:
            return None
        scheme, _, token = values[0].strip().partition(" ")
        token = token.strip()
        if scheme.lower() != "bearer" or not token:
            return None
        ok, version = self.server.owner.auth_store.verify_token(token)
        return (token, version) if ok else None

    def _handle(self) -> None:
        log = self.server.owner.log
        if not self._host_is_valid():
            log("HTTP request refused: bad Host header")
            return self._reject(403)
        if not self._origin_is_valid():
            log("HTTP request refused: foreign Origin")
            return self._reject(403)
        # A connection that was accepted before stop() outlives the listener.
        if self.server.owner._stopped.is_set():
            log("HTTP request refused: the server is stopped")
            return self._reject(401, {"WWW-Authenticate": "Bearer"})
        credentials = self._authenticate()
        if credentials is None:
            log("HTTP request refused: missing or invalid bearer token")
            return self._reject(401, {"WWW-Authenticate": "Bearer"})
        if self.path != config.ENDPOINT_PATH:
            return self._reject(404)
        if self.command == "DELETE" and (agent_id := self._agent_id()) is not None:
            agents.team.leave(agent_id)
            return self._reject(200)
        if self.command != "POST":
            return self._reject(405, {"Allow": "POST"})

        if "Transfer-Encoding" in self.headers or "Content-Length" not in self.headers:
            return self._reject(411)
        length = self._declared_length()
        if length is None:
            return self._reject(400)
        if length > self.server.owner.max_body_bytes:
            log("HTTP request refused: body too large")
            return self._reject(413)
        body = self.rfile.read(length)
        if len(body) != length:
            return self._reply(400)
        try:
            payload = json.loads(body.decode("utf-8"), parse_constant=_reject_constant)
        except (ValueError, RecursionError):
            message = protocol.error_response(None, protocol.PARSE_ERROR, "Parse error")
            return self._reply(400, message)

        # The body can take long to arrive, so access is checked again. The stop
        # flag is read last: verifying the token reads a file.
        token, token_version = credentials
        owner = self.server.owner
        if owner.auth_store.verify_token(token) != (True, token_version) or owner._stopped.is_set():
            log("HTTP request refused: access ended while the body arrived")
            return self._reply(401, headers={"WWW-Authenticate": "Bearer"})

        self._handle_message(payload, *credentials)

    def _header_value(self, name: str) -> str | None:
        """Return a header that was sent exactly once and holds only header text."""
        values = self.headers.get_all(name, [])
        if len(values) != 1:
            return None
        value = values[0].strip(" \t")
        return value if _HEADER_TEXT.fullmatch(value) else None

    def _agent_id(self) -> str | None:
        return agents.valid_id(self._header_value(_SESSION_HEADER))

    def _check_request_metadata(self, request: dict) -> None:
        """Raise ``McpError`` unless a 2026-07-28 request can be run."""

        def mismatch(header: str) -> protocol.McpError:
            return protocol.McpError(
                protocol.HEADER_MISMATCH,
                f"Header mismatch: {header} is missing, invalid or differs from the body",
            )

        version = self._header_value("MCP-Protocol-Version")
        meta = protocol.request_meta(request)
        if version is None or meta.get(protocol.META_PROTOCOL_VERSION, version) != version:
            raise mismatch("MCP-Protocol-Version")
        # The other headers of a version this server does not know are unknown too.
        if version not in protocol.SUPPORTED_PROTOCOL_VERSIONS:
            raise protocol.unsupported_version_error(version)
        method = request["method"]
        if self._header_value("Mcp-Method") != method:
            raise mismatch("Mcp-Method")
        if method in _NAMED_METHODS:
            params = request.get("params")
            params = params if isinstance(params, dict) else {}
            name = self._header_value("Mcp-Name")
            name = None if name is None else _decode_name(name)
            # Checked on its own: a body without a name would also compare as None.
            if name is None or name != params.get(_NAMED_METHODS[method]):
                raise mismatch("Mcp-Name")
        self.server.owner.check_stateless_request(request)

    def _handle_message(self, payload: object, token: str, token_version: int) -> None:
        owner = self.server.owner
        request = payload if isinstance(payload, dict) else {}
        method = request.get("method")
        method = method if isinstance(method, str) else None
        request_id = request.get("id")
        if type(request_id) not in (str, int):
            request_id = None
        label = method if method in _LOGGED_METHODS else "other"
        versions = [v.strip(" \t") for v in self.headers.get_all("MCP-Protocol-Version", [])]
        modern_header = any(version != protocol.PROTOCOL_VERSION for version in versions)
        header = versions[0] if versions else None
        # initialize negotiates the version, so a supported version header by itself
        # says nothing yet. With Mcp-Method it is a 2026-07-28 request, and an
        # unsupported version is refused like on any other request.
        if (
            method == "initialize"
            and "Mcp-Method" not in self.headers
            and all(version in protocol.SUPPORTED_PROTOCOL_VERSIONS for version in versions)
        ):
            modern_header = False
            header = None

        # Only a request is held to the 2026-07-28 rules: that revision defines
        # none for notifications.
        is_request = request.get("jsonrpc") == "2.0" and method is not None
        is_request = is_request and request_id is not None
        stateless = is_request and (modern_header or protocol.is_stateless_request(request))
        if stateless:
            try:
                self._check_request_metadata(request)
            except protocol.McpError as error:
                owner.log(
                    f"{protocol.STATELESS_PROTOCOL_VERSION} request refused: {label} {error.code}"
                )
                message = protocol.error_response(request_id, error.code, error.message, error.data)
                status = 404 if error.code == protocol.METHOD_NOT_FOUND else 400
                return self._reply(status, message)
        elif header is not None and header not in protocol.SUPPORTED_PROTOCOL_VERSIONS:
            owner.log("HTTP request refused: unsupported protocol version")
            error = protocol.unsupported_version_error(header)
            message = protocol.error_response(request_id, error.code, error.message, error.data)
            return self._reply(400, message)

        version = protocol.PROTOCOL_VERSION
        if stateless or header == protocol.STATELESS_PROTOCOL_VERSION:
            version = protocol.STATELESS_PROTOCOL_VERSION
        owner.log(f"{version} request: {label}")
        agent_id = self._agent_id()
        headers = None
        if agent_id is None and stateless:
            info = protocol.request_meta(request).get(protocol.META_CLIENT_INFO)
            agent_id = agents.shared_id(info.get("name")) if isinstance(info, dict) else None
        elif agent_id is None and is_request and method == "initialize":
            params = request.get("params")
            info = params.get("clientInfo") if isinstance(params, dict) else None
            agent_id = agents.make_id(info.get("name") if isinstance(info, dict) else None)
            headers = {_SESSION_HEADER: agent_id}
        if is_request and agent_id is not None:
            agents.team.arrive(agent_id)
        response = owner.dispatch(payload, method, token, token_version, version, agent_id)
        if response is None:
            return self._reply(202)
        # Only a message that is not valid JSON-RPC has no id to answer to.
        invalid = (
            response.get("id") is None
            and response.get("error", {}).get("code") == protocol.INVALID_REQUEST
        )
        self._reply(400 if invalid else 200, response, headers)


class McpHttpServer:
    """The MCP endpoint ``http://127.0.0.1:<actual_port>/mcp``.

    Creating it binds the port, ``start`` serves on a background thread and
    ``stop`` closes it. ``port`` 0 picks a free one. ``log`` is called from the
    HTTP threads with messages that hold no client data.
    """

    def __init__(
        self,
        engine: protocol.McpProtocolEngine,
        tools: protocol.ToolRegistry,
        auth_store: config.AuthStore,
        port: int = 0,
        *,
        executor: Callable | None = None,
        log: Callable[[str], None] | None = None,
        request_timeout_sec: float = config.DEFAULT_REQUEST_TIMEOUT_SEC,
        max_body_bytes: int = MAX_BODY_BYTES,
    ) -> None:
        self._engine = engine
        self._tools = tools
        self.auth_store = auth_store
        self._executor = executor or _direct_executor
        self.log = log or _default_log
        self._request_timeout_sec = request_timeout_sec
        self.max_body_bytes = max_body_bytes
        self._thread: threading.Thread | None = None
        self._stopped = threading.Event()
        self._server = _HttpServer((config.HOST, port), self)
        self.actual_port: int = self._server.server_port

    @property
    def address(self) -> tuple[str, int]:
        """The address of the listening socket."""
        return self._server.socket.getsockname()

    @property
    def url(self) -> str:
        return f"http://{config.HOST}:{self.actual_port}{config.ENDPOINT_PATH}"

    def start(self) -> None:
        if self._thread is not None:
            raise RuntimeError("the server is already running")
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.1},
            name="McpHttpServer",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        """Stop listening. Does not wait for requests that are still running.

        A connection that is already open stays open, but a request on it that has
        not been admitted yet is refused with ``401``.
        """
        self._stopped.set()
        if self._thread is not None:
            self._server.shutdown()
            self._thread.join()
            self._thread = None
        self._server.server_close()

    def check_stateless_request(self, request: dict) -> None:
        """Raise ``McpError`` if the engine cannot run this 2026-07-28 request."""
        self._engine.check_stateless_request(request)

    def _context(
        self,
        payload: object,
        method: str | None,
        token: str,
        token_version: int,
        protocol_version: str,
        agent_id: str | None,
    ) -> protocol.RequestContext:
        params = payload.get("params") if isinstance(payload, dict) else None
        params = params if isinstance(params, dict) else {}
        tool_name = document = None
        mutates = False
        if method == "tools/call":
            name = params.get("name")
            if isinstance(name, str):
                tool_name = name
                spec = self._tools.get(name)
                mutates = spec is not None and spec.mutates
            arguments = params.get("arguments")
            if isinstance(arguments, dict):
                values = (arguments.get(key) for key in _DOCUMENT_ARGUMENTS)
                document = next((v for v in values if isinstance(v, str) and v), None)
        return protocol.RequestContext(
            token=token,
            token_version=token_version,
            method=method or "",
            tool_name=tool_name,
            mutates=mutates,
            target_doc_name=document,
            deadline=time.monotonic() + self._request_timeout_sec,
            protocol_version=protocol_version,
            agent_id=agent_id,
        )

    def dispatch(
        self,
        payload: object,
        method: str | None,
        token: str,
        token_version: int,
        protocol_version: str = protocol.PROTOCOL_VERSION,
        agent_id: str | None = None,
    ) -> dict | None:
        """Give one authenticated message to the engine."""
        context = self._context(
            payload, method, token, token_version, protocol_version, agent_id
        )

        def run():
            return self._engine.handle(payload, context)

        # A notification runs nothing, so it never has to wait for the executor.
        is_request = isinstance(payload, dict) and "id" in payload
        try:
            if is_request and self._engine.needs_main_thread_dispatch(context.method):
                return self._executor(context, run)
            return run()
        except protocol.McpError as error:
            code, message, data = error.code, error.message, error.data
        except Exception as error:
            self.log(f"request failed: {type(error).__name__}")
            code, message, data = protocol.INTERNAL_ERROR, "Internal error", None
        request_id = payload.get("id") if isinstance(payload, dict) else None
        return protocol.error_response(request_id, code, message, data)
