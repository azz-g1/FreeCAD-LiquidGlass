# SPDX-License-Identifier: LGPL-2.1-or-later

"""Tests of the MCP loopback HTTP transport and of the stdio bridge.

Set ``FREECAD_MCP_CLAUDE_PROBE=1`` to also check the connection from the locally
installed ``claude`` command, in a temporary configuration directory.
"""

import contextlib
import http.client
import http.server
import io
import json
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest

import mcpserver
from mcpserver import config, protocol, transport_http

_BRIDGE = os.path.join(os.path.dirname(mcpserver.__file__), "stdio_bridge.py")
_PYTHON = os.path.join(sys.prefix, "bin", "python3")

_USE_STORE_TOKEN = object()
_TIMEOUT = 30
# For a reply that must come at once.
_SOCKET_WAIT = 10


def _request(method, request_id=1, params=None):
    message = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        message["params"] = params
    return message


def _initialize(request_id=1):
    params = {
        "protocolVersion": protocol.PROTOCOL_VERSION,
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "1"},
    }
    return _request("initialize", request_id, params)


def _echo(request_id=1, text="hello"):
    params = {"name": "echo", "arguments": {"text": text}}
    return _request("tools/call", request_id, params)


_INITIALIZED = {"jsonrpc": "2.0", "method": "notifications/initialized"}


class _Recorder:
    """A foreign HTTP server that records requests and sends a fixed reply."""

    def __init__(self, status=200, headers=None, body=b""):
        requests = self.requests = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                requests.append((self.path, self.headers))
                self.send_response(status)
                for name, value in (headers or {}).items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_port
        self.url = f"http://127.0.0.1:{self.port}/mcp"
        self._thread = threading.Thread(target=self._server.serve_forever, args=(0.1,))
        self._thread.start()

    def close(self):
        self._server.shutdown()
        self._thread.join()
        self._server.server_close()


class _BridgeProcess:
    """The packaged bridge as a subprocess, driven line by line."""

    def __init__(self, arguments, environment=None):
        self.process = subprocess.Popen(
            [_PYTHON, _BRIDGE, *arguments],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env={**os.environ, **(environment or {})},
        )
        self._lines = queue.Queue()
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    def _read(self):
        for line in self.process.stdout:
            self._lines.put(line)

    def send(self, message):
        if not isinstance(message, bytes):
            message = json.dumps(message).encode()
        self.process.stdin.write(message + b"\n")
        self.process.stdin.flush()

    def receive(self):
        return json.loads(self._lines.get(timeout=_TIMEOUT))

    def call(self, message):
        self.send(message)
        return self.receive()

    def close(self):
        """Close stdin and return ``(exit code, unread stdout lines, stderr)``."""
        self.process.stdin.close()
        code = self.process.wait(timeout=_TIMEOUT)
        self._reader.join(timeout=_TIMEOUT)
        unread = []
        while not self._lines.empty():
            unread.append(self._lines.get())
        return code, unread, self.process.stderr.read().decode("utf-8", "replace")

    def kill(self):
        if self.process.poll() is None:
            self.process.kill()
            self.process.wait()
        self._reader.join(timeout=_TIMEOUT)
        for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
            stream.close()


class _ServerTestCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = temporary.name
        self.store = config.AuthStore(self.directory)
        self.token = self.store.get_or_create_token()
        self.log = []
        self.contexts = []

        self.tools = protocol.ToolRegistry()
        schema = {
            "type": "object",
            "properties": {"text": {"type": "string"}, "document": {"type": "string"}},
        }

        def echo(arguments, context):
            return protocol.ToolResult(dict(arguments))

        self.tools.register(protocol.ToolSpec("echo", "echo", schema, echo))
        self.tools.register(protocol.ToolSpec("set_label", "set", schema, echo, mutates=True))
        resources = protocol.ResourceRegistry()
        resources.register(
            protocol.ResourceSpec("freecad://info", "info", lambda uri, context: {"ok": True})
        )
        prompts = protocol.PromptRegistry()
        prompts.register(protocol.PromptSpec("hello", lambda arguments, context: "hello"))
        self.engine = protocol.McpProtocolEngine(self.tools, resources, prompts)
        self.server = self.start_server()

    def start_server(self, **options):
        server = transport_http.McpHttpServer(
            self.engine, self.tools, self.store, log=self.log.append, **options
        )
        self.addCleanup(server.stop)
        server.start()
        return server

    def send(
        self,
        message=None,
        *,
        method="POST",
        path="/mcp",
        body=None,
        token=_USE_STORE_TOKEN,
        headers=None,
        host=None,
        server=None,
    ):
        """Return ``(status, headers, body)`` of one request."""
        server = server or self.server
        if message is not None:
            body = json.dumps(message).encode()
        if token is _USE_STORE_TOKEN:
            token = self.token
        connection = http.client.HTTPConnection("127.0.0.1", server.actual_port, timeout=_TIMEOUT)
        try:
            connection.putrequest(method, path, skip_host=host is not None)
            if host is not None:
                connection.putheader("Host", host)
            if token is not None:
                connection.putheader("Authorization", f"Bearer {token}")
            for name, value in (headers or {}).items():
                connection.putheader(name, value)
            if body is not None and "Content-Length" not in (headers or {}):
                connection.putheader("Content-Length", str(len(body)))
            connection.endheaders(body)
            response = connection.getresponse()
            return response.status, response.headers, response.read()
        finally:
            connection.close()

    def reply(self, message, **options):
        status, headers, body = self.send(message, **options)
        self.assertEqual(status, 200, body)
        self.assertEqual(headers["Content-Type"], "application/json")
        return json.loads(body)


class HttpTransportTests(_ServerTestCase):
    def test_binds_loopback_only(self):
        self.assertEqual(self.server.address, ("127.0.0.1", self.server.actual_port))
        self.assertGreater(self.server.actual_port, 0)

    def test_other_methods_and_paths(self):
        for method in ("GET", "DELETE", "PUT", "OPTIONS", "HEAD", "BOGUS"):
            status, headers, _ = self.send(method=method)
            self.assertEqual(status, 405, method)
            self.assertEqual(headers["Allow"], "POST", method)
            self.assertIsNone(headers["Mcp-Session-Id"])
        for path in ("/", "/mcp/", "/other", "/mcp?x=1"):
            self.assertEqual(self.send(_request("ping"), path=path)[0], 404, path)

    def test_missing_or_wrong_bearer_is_401(self):
        for token in (None, "", "wrong", self.token + "x"):
            for method in ("POST", "GET"):
                status, headers, body = self.send(method=method, token=token)
                self.assertEqual(status, 401, (token, method))
                self.assertEqual(headers["WWW-Authenticate"], "Bearer")
                self.assertEqual(body, b"")
        basic = {"Authorization": f"Basic {self.token}"}
        self.assertEqual(self.send(_request("ping"), token=None, headers=basic)[0], 401)
        os.unlink(self.store.auth_file_path())  # revoked
        self.assertEqual(self.send(_request("ping"))[0], 401)

    def test_foreign_origin_and_host_are_403(self):
        port = self.server.actual_port
        ping = _request("ping")
        for origin in (
            "http://evil.example",
            "https://127.0.0.1",
            "http://127.0.0.1.evil.example",
            "http://localhost@evil.example",
            "null",
        ):
            self.assertEqual(self.send(ping, headers={"Origin": origin})[0], 403, origin)
        for origin in ("http://127.0.0.1", f"http://localhost:{port}", "http://[::1]:3000"):
            self.assertEqual(self.send(ping, headers={"Origin": origin})[0], 200, origin)
        for host in (f"evil.example:{port}", "127.0.0.1", "127.0.0.1:1", f"[::1]:{port}"):
            self.assertEqual(self.send(ping, host=host)[0], 403, host)
        self.assertEqual(self.send(ping, host=f"localhost:{port}")[0], 200)

    def test_body_size_limit(self):
        limit = transport_http.MAX_BODY_BYTES
        message = json.dumps(_request("ping")).encode()
        self.assertEqual(self.send(body=message.ljust(limit))[0], 200)
        self.assertEqual(self.send(body=message.ljust(limit + 1))[0], 413)
        declared = {"Content-Length": "100000000000"}
        self.assertEqual(self.send(headers=declared)[0], 413)

    def test_invalid_bodies(self):
        for body in (b"{broken", b"\xff\xfe", b'{"a": NaN}', b"[" * 100000, b""):
            status, _, reply = self.send(body=body)
            self.assertEqual(status, 400, body[:20])
            self.assertEqual(json.loads(reply)["error"]["code"], protocol.PARSE_ERROR)
        status, _, reply = self.send([_request("ping")])
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(reply)["error"]["code"], protocol.INVALID_REQUEST)
        self.assertEqual(self.send()[0], 411)
        self.assertEqual(self.send(headers={"Content-Length": "-1"})[0], 400)

    def test_full_flow_2025(self):
        result = self.reply(_initialize())["result"]
        self.assertEqual(result["protocolVersion"], "2025-11-25")
        status, _, body = self.send(_INITIALIZED)
        self.assertEqual((status, body), (202, b""))
        version = {"MCP-Protocol-Version": "2025-11-25"}
        listed = self.reply(_request("tools/list", 2), headers=version)["result"]["tools"]
        self.assertEqual([tool["name"] for tool in listed], ["echo", "set_label"])
        result = self.reply(_echo(3), headers=version)["result"]
        self.assertEqual(result["structuredContent"], {"text": "hello"})
        error = self.reply(_request("mcp/nonexistent_method", 4))["error"]
        self.assertEqual(error["code"], -32601)
        call = _request("tools/call", 5, {"name": "execute_python", "arguments": {}})
        self.assertEqual(self.reply(call)["error"]["code"], -32602)
        self.assertIn("2025-11-25 request: tools/call", self.log)

    def test_unsupported_protocol_version_header(self):
        headers = {"MCP-Protocol-Version": "2026-07-28"}
        status, _, body = self.send(_request("server/discover", "d"), headers=headers)
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body)["id"], "d")
        self.assertIn("result", self.reply(_initialize(), headers=headers))

    def test_executor_only_for_document_methods(self):
        def executor(context, fn):
            self.contexts.append(context)
            if context.tool_name == "set_label":
                raise protocol.McpError(protocol.INTERNAL_ERROR, "busy")
            return fn()

        server = self.start_server(executor=executor, request_timeout_sec=10)
        for message in (
            _initialize(),
            _request("ping"),
            _request("tools/list"),
            _request("resources/list"),
            _request("resources/templates/list"),
            _request("prompts/list"),
            _request("prompts/get", params={"name": "hello"}),
        ):
            self.assertIn("result", self.reply(message, server=server), message)
        notification = {"jsonrpc": "2.0", "method": "tools/call", "params": {"name": "echo"}}
        self.assertEqual(self.send(notification, server=server)[0], 202)
        self.assertEqual(self.contexts, [])

        before = time.monotonic()
        self.assertIn("result", self.reply(_echo(), server=server))
        params = {"name": "set_label", "arguments": {"document": "Part"}}
        reply = self.reply(_request("tools/call", 8, params), server=server)
        self.assertEqual((reply["id"], reply["error"]["message"]), (8, "busy"))
        read = _request("resources/read", params={"uri": "freecad://info"})
        self.assertIn("result", self.reply(read, server=server))

        echo, label, resource = self.contexts
        self.assertEqual(
            (echo.method, echo.tool_name, echo.mutates, echo.target_doc_name),
            ("tools/call", "echo", False, None),
        )
        self.assertEqual(
            (label.tool_name, label.mutates, label.target_doc_name), ("set_label", True, "Part")
        )
        self.assertEqual((resource.method, resource.tool_name), ("resources/read", None))
        self.assertEqual((echo.token, echo.token_version), (self.token, 1))
        self.assertEqual(echo.protocol_version, "2025-11-25")
        self.assertGreaterEqual(echo.deadline, before + 9)
        self.assertLessEqual(echo.deadline, time.monotonic() + 10)
        self.assertNotIn(self.token, repr(echo))

    def test_token_rotation_is_immediate(self):
        ping = _request("ping")
        self.assertEqual(self.send(ping)[0], 200)
        new = self.store.rotate_token()
        self.assertEqual(self.send(ping, token=self.token)[0], 401)
        self.assertEqual(self.send(ping, token=new)[0], 200)

    def unsent_ping(self):
        """Return a connection to the server and the body of a ``ping`` for it."""
        # Shorter than the server waits for a body, so a server that waits fails.
        connection = http.client.HTTPConnection(
            "127.0.0.1", self.server.actual_port, timeout=_SOCKET_WAIT
        )
        self.addCleanup(connection.close)
        return connection, json.dumps(_request("ping")).encode()

    def send_headers(self, connection, body):
        connection.putrequest("POST", "/mcp")
        connection.putheader("Authorization", f"Bearer {self.token}")
        connection.putheader("Content-Length", str(len(body)))
        connection.endheaders()

    def assert_unauthorized(self, response):
        self.assertEqual(response.status, 401)
        self.assertEqual(response.headers["WWW-Authenticate"], "Bearer")
        self.assertEqual(response.read(), b"")

    def revoke_while_body_is_pending(self, revoke):
        """Call ``revoke`` between the headers and the body, and expect ``401``."""
        authenticated = threading.Event()
        revoked = threading.Event()
        verify = self.store.verify_token

        def verify_token(candidate):
            result = verify(candidate)
            authenticated.set()
            return result

        self.store.verify_token = verify_token
        connection, body = self.unsent_ping()
        responses = queue.Queue()

        def client():
            try:
                self.send_headers(connection, body)
                if not revoked.wait(_TIMEOUT):
                    raise TimeoutError("access was not revoked")
                connection.send(body)
                responses.put(connection.getresponse())
            except Exception as error:
                responses.put(error)

        thread = threading.Thread(target=client, daemon=True)
        thread.start()
        self.assertTrue(authenticated.wait(_TIMEOUT))
        revoke()
        revoked.set()
        response = responses.get(timeout=_TIMEOUT)
        thread.join(_TIMEOUT)
        if isinstance(response, Exception):
            raise response
        self.assert_unauthorized(response)

    def test_stop_rejects_idle_accepted_connection_before_body(self):
        connection, body = self.unsent_ping()
        connection.connect()
        # Connections are accepted in order, so this reply shows that the idle one was.
        self.assertEqual(self.send(_request("ping"))[0], 200)
        self.server.stop()
        self.send_headers(connection, body)
        self.assert_unauthorized(connection.getresponse())

    def test_stop_during_pending_body_returns_401(self):
        self.revoke_while_body_is_pending(self.server.stop)

    def test_rotate_token_during_pending_body_returns_401(self):
        self.revoke_while_body_is_pending(self.store.rotate_token)

    def test_logs_never_hold_the_token(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            self.send(_request(self.token))
            self.send(_echo(text=self.token))
            self.send(_request("ping"), path=f"/{self.token}")
            self.send(_request("ping"), host=self.token)
            self.send(_request("ping"), headers={"Origin": self.token})
            self.send(_request("ping"), headers={"MCP-Protocol-Version": self.token})
            self.send(body=self.token.encode())
            self.send(method=self.token)
        self.assertTrue(self.log)
        self.assertNotIn(self.token, "\n".join(self.log))
        self.assertNotIn(self.token, output.getvalue())

    if os.environ.get("FREECAD_MCP_CLAUDE_PROBE") == "1":

        def test_claude_cli_probe_2025(self):
            claude = shutil.which("claude")
            self.assertIsNotNone(claude, "claude is not on PATH")
            with tempfile.TemporaryDirectory() as directory:
                environment = {
                    **os.environ,
                    "CLAUDE_CONFIG_DIR": os.path.join(directory, "config"),
                    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
                    "DISABLE_AUTOUPDATER": "1",
                    "NO_PROXY": "127.0.0.1,localhost",
                    "no_proxy": "127.0.0.1,localhost",
                    "FREECAD_MCP_PROBE_TOKEN": self.token,
                }

                def run(*arguments):
                    return subprocess.run(
                        [claude, *arguments],
                        cwd=directory,
                        env=environment,
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        text=True,
                        timeout=120,
                    )

                version = run("--version").stdout.strip()
                added = run(
                    "mcp",
                    "add",
                    "--transport",
                    "http",
                    "freecad-probe",
                    self.server.url,
                    "-H",
                    "Authorization: Bearer ${FREECAD_MCP_PROBE_TOKEN}",
                )
                listed = run("mcp", "list") if added.returncode == 0 else added
                detail = "\n".join(
                    [f"claude {version}", added.stderr, listed.stdout, listed.stderr, *self.log]
                ).replace(self.token, "<redacted>")
                self.assertEqual(added.returncode, 0, detail)
                lines = [x for x in listed.stdout.splitlines() if x.startswith("freecad-probe:")]
                self.assertEqual(len(lines), 1, detail)
                self.assertIn("Connected", lines[0], detail)


class StdioBridgeTests(_ServerTestCase):
    def setUp(self):
        super().setUp()
        self.store.publish_runtime_endpoint(self.server.actual_port, ["2025-11-25"])

    def bridge(self, arguments=None, environment=None):
        if arguments is None:
            arguments = [
                "--auth-file",
                self.store.auth_file_path(),
                "--runtime-file",
                self.store.runtime_file_path(),
            ]
        bridge = _BridgeProcess(arguments, environment)
        self.addCleanup(bridge.kill)
        return bridge

    def explicit_bridge(self, url, token=None):
        arguments = ["--url", url, "--token-env", "FREECAD_MCP_TEST_TOKEN"]
        return self.bridge(arguments, {"FREECAD_MCP_TEST_TOKEN": token or self.token})

    def recorder(self, *arguments, **options):
        recorder = _Recorder(*arguments, **options)
        self.addCleanup(recorder.close)
        return recorder

    def write_runtime(self, url, pid):
        with open(self.store.runtime_file_path(), "w", encoding="utf-8") as stream:
            json.dump({"url": url, "pid": pid}, stream)

    def assert_bridge_error(self, reply, request_id, reason):
        self.assertEqual(reply["id"], request_id, reply)
        self.assertEqual(reply["error"]["data"]["reason"], reason, reply)
        self.assertNotIn(self.token, json.dumps(reply))

    def test_framing_notifications_and_eof(self):
        bridge = self.bridge()
        self.assertEqual(bridge.call(_initialize())["result"]["protocolVersion"], "2025-11-25")
        bridge.send(_INITIALIZED)
        bridge.send({"jsonrpc": "2.0", "id": 99, "result": {}})
        bridge.send(b"")
        # The next line answers this request, so the three above wrote nothing.
        reply = bridge.call(_echo("two", "line\nbreak"))
        self.assertEqual(reply["id"], "two")
        self.assertEqual(reply["result"]["structuredContent"], {"text": "line\nbreak"})
        self.assertEqual(bridge.call(b"{broken")["error"]["code"], -32700)
        code, unread, _ = bridge.close()
        self.assertEqual((code, unread), (0, []))

    def test_files_are_read_for_every_request(self):
        bridge = self.bridge()
        stale = self.explicit_bridge(self.server.url)
        self.assertIn("result", bridge.call(_echo(1)))
        self.assertIn("result", stale.call(_echo(1)))
        self.store.rotate_token()
        self.assertIn("result", bridge.call(_echo(2)))
        self.assert_bridge_error(stale.call(_echo(2)), 2, "unauthorized")

        self.server.stop()
        restarted = self.start_server()
        self.store.publish_runtime_endpoint(restarted.actual_port, ["2025-11-25"])
        self.assertIn("result", bridge.call(_echo(3)))

    def test_dead_process_and_missing_files(self):
        recorder = self.recorder()
        ended = subprocess.Popen([_PYTHON, "-c", "pass"])
        ended.wait(timeout=_TIMEOUT)
        bridge = self.bridge()
        for pid in (ended.pid, 0, -1, None):
            self.write_runtime(recorder.url, pid)
            self.assert_bridge_error(bridge.call(_echo(1)), 1, "not_running")
        os.unlink(self.store.runtime_file_path())
        bridge.send(_INITIALIZED)
        self.assert_bridge_error(bridge.call(_echo(2)), 2, "not_running")
        self.write_runtime(recorder.url, os.getpid())
        os.unlink(self.store.auth_file_path())
        self.assert_bridge_error(bridge.call(_echo(3)), 3, "not_running")
        self.assertEqual(recorder.requests, [])

        self.token = self.store.get_or_create_token()
        self.store.publish_runtime_endpoint(self.server.actual_port, ["2025-11-25"])
        self.assertIn("result", bridge.call(_echo(4)))
        code, unread, stderr = bridge.close()
        self.assertEqual((code, unread), (0, []))
        self.assertNotIn(self.token, stderr)

    def test_foreign_urls_and_redirects_are_refused(self):
        recorder = self.recorder()
        bridge = self.bridge()
        for url in (
            f"http://localhost:{recorder.port}/mcp",
            f"https://127.0.0.1:{recorder.port}/mcp",
            f"http://127.0.0.1:{recorder.port}/other",
            f"http://127.0.0.1:{recorder.port}@192.0.2.1/mcp",
            "http://192.0.2.1:80/mcp",
        ):
            self.write_runtime(url, os.getpid())
            self.assert_bridge_error(bridge.call(_echo(1)), 1, "invalid_endpoint")
            explicit = self.explicit_bridge(url)
            self.assert_bridge_error(explicit.call(_echo(2)), 2, "invalid_endpoint")
        self.assertEqual(recorder.requests, [])

        for status in (301, 302, 303, 307, 308):
            redirector = self.recorder(status, {"Location": recorder.url})
            explicit = self.explicit_bridge(redirector.url)
            self.assert_bridge_error(explicit.call(_echo(3)), 3, "redirect_rejected")
            self.assertEqual(len(redirector.requests), 1)
            _, _, stderr = explicit.close()
            self.assertNotIn(self.token, stderr)
        self.assertEqual(recorder.requests, [])

    def test_proxies_are_not_used(self):
        proxy = self.recorder()
        address = f"http://127.0.0.1:{proxy.port}"
        names = ("http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY")
        environment = {**dict.fromkeys(names, address), "no_proxy": "", "NO_PROXY": ""}
        bridge = self.bridge(environment=environment)
        self.assertIn("result", bridge.call(_echo(1)))
        self.assertEqual(proxy.requests, [])

    def test_http_errors_are_forwarded(self):
        error = {"jsonrpc": "2.0", "id": "kept", "error": {"code": -32011, "message": "no"}}
        failing = self.recorder(400, body=json.dumps(error).encode())
        bridge = self.explicit_bridge(failing.url)
        self.assertEqual(bridge.call(_echo(1)), error)
        headers = failing.requests[0][1]
        self.assertEqual(headers["Accept"], "application/json, text/event-stream")
        self.assertEqual(headers["Content-Type"], "application/json")
        bridge.send(_INITIALIZED)
        self.assertEqual(bridge.call(_echo(2)), error)
        self.assertEqual(bridge.close()[:2], (0, []))

        plain = self.recorder(500, body=b"<html>failure</html>")
        reply = self.explicit_bridge(plain.url).call(_echo(3))
        self.assert_bridge_error(reply, 3, "http_error")

    def test_invalid_replies_are_not_forwarded(self):
        bridge = self.bridge()
        invalid = (
            b'{"jsonrpc":"2.0","id":1,"error":"failed"}',
            b'{"jsonrpc":"2.0","id":1,"error":{"code":"1","message":"no"}}',
            b'{"jsonrpc":"2.0","id":1,"error":{"code":1}}',
            b'{"jsonrpc":"2.0","id":1,"result":{"value":NaN}}',
            b'{"jsonrpc":"2.0","id":1,"result":{"value":1e400}}',
            b'{"jsonrpc":"2.0","id":1,"result":"text"}',
            b'{"jsonrpc":"2.0","id":null,"result":{}}',
            b'{"jsonrpc":"2.0","id":true,"result":{}}',
            b'{"jsonrpc":"2.0","id":1,"result":{},"error":{"code":1,"message":"no"}}',
            b'{"jsonrpc":"2.0","id":1,"method":"ping","result":{}}',
            b'{"jsonrpc":"1.0","id":1,"result":{}}',
        )
        for status, reason in ((200, "invalid_response"), (400, "http_error")):
            for body in invalid:
                peer = self.recorder(status, body=body)
                self.write_runtime(peer.url, os.getpid())
                with self.subTest(status=status, body=body):
                    self.assert_bridge_error(bridge.call(_echo(7)), 7, reason)
        # What the bridge itself writes stays valid JSON for any input.
        self.assertEqual(bridge.call(b'{"id":NaN,"method":"ping"}')["error"]["code"], -32700)
        os.unlink(self.store.runtime_file_path())
        self.assert_bridge_error(bridge.call(_echo({"not": "an id"})), None, "not_running")
        self.assertEqual(bridge.close()[:2], (0, []))
