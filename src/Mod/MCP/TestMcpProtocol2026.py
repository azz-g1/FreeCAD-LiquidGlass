# SPDX-License-Identifier: LGPL-2.1-or-later

"""Tests of MCP 2026-07-28 served side by side with 2025-11-25.

The HTTP requests here are written from the specification, with their own header
encoding, so that they do not share a mistake with the stdio bridge.

Set ``FREECAD_MCP_CLAUDE_PROBE=1`` to also check that the locally installed
``claude`` command connects with 2026-07-28, in a temporary configuration directory.
"""

import base64
import http.client
import json
import os
import shutil
import subprocess
import tempfile
import unittest

from mcpserver import config, protocol, transport_http
from TestMcpTransport import _BridgeProcess

_VERSION = "2026-07-28"
_LEGACY = "2025-11-25"
_SUPPORTED = [_VERSION, _LEGACY]
_PV = "io.modelcontextprotocol/protocolVersion"
_CAPS = "io.modelcontextprotocol/clientCapabilities"
_TIMEOUT = 30

_PNG_1 = b"\x89PNG\r\n\x1a\nfirst"
_PNG_2 = b"\x89PNG\r\n\x1a\nsecond"
# Names that cannot be sent in a header as they are.
_URI = "freecad://documents/Gehäuse 部品"
_PROMPTS = ("prüfen", " padded ", "=?base64?literal?=", "tab\there")
_NAME_PARAMS = {"tools/call": "name", "resources/read": "uri", "prompts/get": "name"}
_CACHEABLE = (
    ("server/discover", {}),
    ("tools/list", {}),
    ("prompts/list", {}),
    ("resources/list", {}),
    ("resources/templates/list", {}),
    ("resources/read", {"uri": "freecad://info"}),
)
_OMIT = object()


def _sentinel(value):
    return "=?base64?" + base64.b64encode(value.encode()).decode() + "?="


def _header_name(value):
    plain = all(" " <= c <= "~" for c in value) and value == value.strip()
    if plain and not (value.startswith("=?base64?") and value.endswith("?=")):
        return value
    return _sentinel(value)


def _message(method, params=None, version=_VERSION, capabilities=_OMIT, request_id=1):
    """A 2026-07-28 request. ``version`` or ``capabilities`` None leaves it out."""
    meta = {}
    if version is not None:
        meta[_PV] = version
    if capabilities is _OMIT:
        capabilities = {}
    if capabilities is not None:
        meta[_CAPS] = capabilities
    params = {**(params or {}), "_meta": meta}
    return {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}


def _legacy(method, params=None, request_id=1):
    message = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        message["params"] = params
    return message


_INITIALIZE = _legacy(
    "initialize",
    {"protocolVersion": _LEGACY, "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}},
)
_INITIALIZED = {"jsonrpc": "2.0", "method": "notifications/initialized"}


class _TestCase(unittest.TestCase):
    """One live server on a free port, which serves both versions."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.store = config.AuthStore(temporary.name)
        self.token = self.store.get_or_create_token()
        self.log = []
        self.contexts = []

        tools = protocol.ToolRegistry()
        schema = {"type": "object", "properties": {"text": {"type": "string"}}}

        def echo(arguments, context):
            return protocol.ToolResult(dict(arguments))

        def capture(arguments, context):
            images = (protocol.ImageContent(_PNG_1), protocol.ImageContent(_PNG_2))
            return protocol.ToolResult({"width": 2}, images=images)

        tools.register(protocol.ToolSpec("echo", "echo", schema, echo))
        tools.register(protocol.ToolSpec("capture", "capture", schema, capture))
        resources = protocol.ResourceRegistry()
        for uri in ("freecad://info", _URI):
            resources.register(protocol.ResourceSpec(uri, uri, lambda uri, context: {"uri": uri}))
        resources.register_template(
            protocol.ResourceTemplateSpec(
                "freecad://objects/{name}", "object", lambda uri, variables, context: variables
            )
        )
        prompts = protocol.PromptRegistry()
        for name in _PROMPTS:
            prompts.register(protocol.PromptSpec(name, lambda arguments, context: "hello"))
        prompts.set_instructions("Lengths are in millimetres.")
        engine = protocol.McpProtocolEngine(tools, resources, prompts)

        def executor(context, fn):
            self.contexts.append(context)
            return fn()

        self.server = transport_http.McpHttpServer(
            engine, tools, self.store, executor=executor, log=self.log.append
        )
        self.addCleanup(self.server.stop)
        self.server.start()

    def post(self, message, headers):
        """Return ``(status, decoded body or None)``."""
        connection = http.client.HTTPConnection(
            "127.0.0.1", self.server.actual_port, timeout=_TIMEOUT
        )
        try:
            body = json.dumps(message).encode()
            connection.request(
                "POST",
                "/mcp",
                body,
                {
                    "Authorization": f"Bearer {self.token}",
                    "Content-Type": "application/json",
                    "Accept": "application/json, text/event-stream",
                    **headers,
                },
            )
            response = connection.getresponse()
            # Only the handshake of 2025-11-25 hands out an id. 2026-07-28 has none.
            if message.get("method") != "initialize":
                self.assertIsNone(response.headers["Mcp-Session-Id"])
            data = response.read()
            return response.status, json.loads(data) if data else None
        finally:
            connection.close()

    def headers(self, message, **changes):
        """The headers that mirror ``message``. A change to None removes one."""
        params = message.get("params", {})
        method = message["method"]
        headers = {"MCP-Protocol-Version": params["_meta"].get(_PV, _VERSION), "Mcp-Method": method}
        if method in _NAME_PARAMS:
            headers["Mcp-Name"] = _header_name(params[_NAME_PARAMS[method]])
        names = {"version": "MCP-Protocol-Version", "method": "Mcp-Method", "name": "Mcp-Name"}
        for key, value in changes.items():
            headers[names[key]] = value
        return {name: value for name, value in headers.items() if value is not None}

    def modern(self, method, params=None):
        """Return the result of one successful 2026-07-28 request."""
        message = _message(method, params, request_id=f"{method}-id")
        status, reply = self.post(message, self.headers(message))
        self.assertEqual(status, 200, reply)
        self.assertEqual(reply["id"], f"{method}-id")
        self.assertNotIn("error", reply)
        result = reply["result"]
        self.assertEqual(result["resultType"], "complete", method)
        return result

    def assert_error(self, message, headers, status, code):
        actual, reply = self.post(message, headers)
        self.assertEqual((actual, reply["error"]["code"]), (status, code), (headers, reply))
        self.assertEqual(reply["id"], message["id"])
        return reply["error"]

    def assert_cacheable(self, result, method):
        self.assertIs(type(result["ttlMs"]), int, method)
        self.assertGreaterEqual(result["ttlMs"], 0, method)
        self.assertEqual(result["cacheScope"], "private", method)

    def assert_data_result(self, result):
        self.assertEqual(result["structuredContent"], {"text": "hi"})
        self.assertEqual([block["type"] for block in result["content"]], ["text"])
        self.assertEqual(json.loads(result["content"][0]["text"]), {"text": "hi"})

    def assert_image_result(self, result):
        self.assertNotIn("structuredContent", result)
        self.assertEqual([b["type"] for b in result["content"]], ["image", "image", "text"])
        first, second, text = result["content"]
        self.assertEqual(base64.b64decode(first["data"]), _PNG_1)
        self.assertEqual(base64.b64decode(second["data"]), _PNG_2)
        self.assertEqual(json.loads(text["text"]), {"width": 2})


class StatelessHttpTests(_TestCase):
    def test_discover(self):
        result = self.modern("server/discover")
        self.assertEqual(result["supportedVersions"], _SUPPORTED)
        self.assertEqual(set(result["capabilities"]), {"tools", "resources", "prompts"})
        info = result["_meta"]["io.modelcontextprotocol/serverInfo"]
        self.assertEqual(info["name"], "FreeCAD")
        self.assertTrue(info["version"])
        self.assertEqual(result["instructions"], "Lengths are in millimetres.")
        self.assert_cacheable(result, "server/discover")
        self.assertEqual(self.contexts, [])

    def test_cacheable_results(self):
        for method, params in _CACHEABLE:
            self.assert_cacheable(self.modern(method, params), method)
        self.assertEqual(
            [tool["name"] for tool in self.modern("tools/list")["tools"]], ["echo", "capture"]
        )
        self.assertEqual(len(self.modern("resources/list")["resources"]), 2)
        templates = self.modern("resources/templates/list")["resourceTemplates"]
        self.assertEqual(templates[0]["uriTemplate"], "freecad://objects/{name}")
        self.assertEqual(len(self.modern("prompts/list")["prompts"]), len(_PROMPTS))

    def test_tool_calls_and_prompt(self):
        data = self.modern("tools/call", {"name": "echo", "arguments": {"text": "hi"}})
        self.assert_data_result(data)
        image = self.modern("tools/call", {"name": "capture", "arguments": {}})
        self.assert_image_result(image)
        prompt = self.modern("prompts/get", {"name": _PROMPTS[0]})
        self.assertEqual(prompt["messages"][0]["content"]["text"], "hello")
        for result in (data, image, prompt):
            self.assertNotIn("ttlMs", result)
            self.assertNotIn("cacheScope", result)
        self.assertEqual([c.protocol_version for c in self.contexts], [_VERSION, _VERSION])

    def test_legacy_flow_on_the_same_server(self):
        self.modern("server/discover")
        status, reply = self.post(_INITIALIZE, {})
        self.assertEqual((status, reply["result"]["protocolVersion"]), (200, _LEGACY))
        version = {"MCP-Protocol-Version": _LEGACY}
        self.assertEqual(self.post(_INITIALIZED, version), (202, None))
        status, reply = self.post(_legacy("ping"), version)
        self.assertEqual((status, reply["result"]), (200, {}))
        results = []
        for method, params in (
            ("tools/list", None),
            ("tools/call", {"name": "echo", "arguments": {"text": "hi"}}),
            ("tools/call", {"name": "capture", "arguments": {}}),
        ):
            status, reply = self.post(_legacy(method, params), version)
            self.assertEqual(status, 200, reply)
            results.append(reply["result"])
        for result in results:
            self.assertNotIn("resultType", result)
            self.assertNotIn("ttlMs", result)
        self.assertEqual(len(results[0]["tools"]), 2)
        self.assert_data_result(results[1])
        self.assert_image_result(results[2])
        missing = _legacy("resources/read", {"uri": "freecad://nope"})
        self.assertEqual(self.post(missing, version)[1]["error"]["code"], -32002)
        unknown = _legacy("server/unknown")
        status, reply = self.post(unknown, version)
        self.assertEqual((status, reply["error"]["code"]), (200, -32601))

    def test_encoded_names(self):
        message = _message("resources/read", {"uri": _URI})
        self.assertTrue(self.headers(message)["Mcp-Name"].startswith("=?base64?"))
        contents = self.modern("resources/read", {"uri": _URI})["contents"]
        self.assertEqual(json.loads(contents[0]["text"]), {"uri": _URI})
        for name in _PROMPTS:
            message = _message("prompts/get", {"name": name})
            self.assertEqual(self.headers(message)["Mcp-Name"], _sentinel(name))
            self.assertIn("messages", self.modern("prompts/get", {"name": name}))
        # A client may also encode a name that did not need it.
        message = _message("tools/call", {"name": "echo", "arguments": {"text": "hi"}})
        status, reply = self.post(message, self.headers(message, name=_sentinel("echo")))
        self.assertEqual(status, 200, reply)

    def test_header_mismatches(self):
        call = _message("tools/call", {"name": "echo", "arguments": {"text": "hi"}})
        read = _message("resources/read", {"uri": "freecad://info"})
        get = _message("prompts/get", {"name": _PROMPTS[0]})
        cases = [(call, {"version": value}) for value in (None, _LEGACY, "9999-01-01")]
        cases += [(call, {"method": value}) for value in (None, "tools/list", "Tools/Call")]
        cases += [(call, {"name": value}) for value in (None, "capture", "Echo")]
        cases += [(call, {"name": value}) for value in (_sentinel("capture"), "=?base64?!!!?=")]
        cases += [(read, {"name": None}), (read, {"name": "freecad://nope"})]
        cases += [(get, {"name": None}), (get, {"name": _PROMPTS[0].encode().decode("latin-1")})]
        for message, change in cases:
            with self.subTest(method=message["method"], change=change):
                self.assert_error(message, self.headers(message, **change), 400, -32020)
        # The header is required even when only the method shows the version.
        discover = {"jsonrpc": "2.0", "id": 2, "method": "server/discover"}
        self.assert_error(discover, {"Mcp-Method": "server/discover"}, 400, -32020)
        self.assert_error(call, {}, 400, -32020)
        # A name that cannot be decoded is not equal to a name the body lacks.
        for method in _NAME_PARAMS:
            message = _message(method, {"arguments": {}})
            for name in ("=?base64?!!!?=", "=?base64?/w==?=", None):
                headers = {"MCP-Protocol-Version": _VERSION, "Mcp-Method": method}
                if name is not None:
                    headers["Mcp-Name"] = name
                with self.subTest(method=method, name=name):
                    self.assert_error(message, headers, 400, -32020)
        self.assertEqual(self.contexts, [])

    def test_modern_markers_never_select_the_legacy_version(self):
        # Metadata that only 2026-07-28 has, without any header.
        for key, value in (
            (_CAPS, {}),
            ("io.modelcontextprotocol/clientInfo", {"name": "t", "version": "1"}),
            ("io.modelcontextprotocol/logLevel", "info"),
        ):
            with self.subTest(key=key):
                self.assert_error(_legacy("ping", {"_meta": {key: value}}), {}, 400, -32020)
        discover = _message("server/discover", version=_LEGACY)
        self.assert_error(discover, {}, 400, -32020)
        headers = {"MCP-Protocol-Version": _VERSION, "Mcp-Method": "initialize"}
        self.assert_error(_INITIALIZE, headers, 400, -32602)
        # An ordinary initialize and a progress token are not such markers.
        for message in (_INITIALIZE, _legacy("ping", {"_meta": {"progressToken": 1}})):
            status, reply = self.post(message, {})
            self.assertEqual(status, 200, reply)
            self.assertIn("result", reply)
        self.assertEqual(self.contexts, [])

    def test_missing_metadata(self):
        for method, params in (("tools/list", {}), ("resources/read", {"uri": "freecad://info"})):
            for message in (
                _message(method, params, capabilities=None),
                _message(method, params, capabilities=[]),
                _message(method, params, version=None),
            ):
                self.assert_error(message, self.headers(message), 400, -32602)
        self.assertEqual(self.contexts, [])

    def test_unsupported_version(self):
        for method, params in (
            ("server/discover", {}),
            ("tools/call", {"name": "echo", "arguments": {"text": "hi"}}),
        ):
            message = _message(method, params, version="9999-01-01")
            error = self.assert_error(message, self.headers(message), 400, -32022)
            self.assertEqual(error["data"], {"supported": _SUPPORTED, "requested": "9999-01-01"})
        # Without body metadata the header alone does not select 2025-11-25.
        error = self.assert_error(
            _legacy("tools/list"), {"MCP-Protocol-Version": "9999-01-01"}, 400, -32022
        )
        self.assertEqual(error["data"]["supported"], _SUPPORTED)
        # initialize without Mcp-Method does not excuse an unknown version either.
        for version in ("9999-01-01", "2025-06-18"):
            headers = {"MCP-Protocol-Version": version}
            error = self.assert_error(_INITIALIZE, headers, 400, -32022)
            self.assertEqual(error["data"], {"supported": _SUPPORTED, "requested": version})
        for version in _SUPPORTED:
            status, reply = self.post(_INITIALIZE, {"MCP-Protocol-Version": version})
            self.assertEqual((status, reply["result"]["protocolVersion"]), (200, _LEGACY), reply)
        self.assertEqual(self.contexts, [])

    def test_unknown_methods_and_ping(self):
        for method in ("ping", "initialize", "subscriptions/listen", "mcp/unknown"):
            message = _message(method)
            self.assert_error(message, self.headers(message), 404, -32601)
        self.assertEqual(self.contexts, [])

    def test_invalid_params(self):
        read = _message("resources/read", {"uri": "freecad://nope"})
        status, reply = self.post(read, self.headers(read))
        self.assertEqual((status, reply["error"]["code"]), (200, -32602), reply)
        self.assertEqual(reply["error"]["data"], {"uri": "freecad://nope"})
        for name in ("missing", "execute_python"):
            call = _message("tools/call", {"name": name, "arguments": {}})
            status, reply = self.post(call, self.headers(call))
            self.assertEqual((status, reply["error"]["code"]), (200, -32602), reply)

    def test_log_names_the_version(self):
        self.modern("server/discover")
        self.post(_legacy("tools/list"), {"MCP-Protocol-Version": _LEGACY})
        refused = _message("ping")
        self.post(refused, self.headers(refused))
        secret = _message(self.token, version=self.token)
        self.post(secret, self.headers(secret))
        self.assertIn(f"{_VERSION} request: server/discover", self.log)
        self.assertIn(f"{_LEGACY} request: tools/list", self.log)
        self.assertIn(f"{_VERSION} request refused: ping -32601", self.log)
        self.assertNotIn(self.token, "\n".join(self.log))

    if os.environ.get("FREECAD_MCP_CLAUDE_PROBE") == "1":

        def test_claude_cli_probe_2026(self):
            claude = shutil.which("claude")
            self.assertIsNotNone(claude, "claude is not on PATH")
            with tempfile.TemporaryDirectory() as directory:
                # Settings of a surrounding claude session must not steer this one.
                environment = {
                    key: value
                    for key, value in os.environ.items()
                    if not key.startswith(("CLAUDE", "MCP_", "ANTHROPIC_"))
                }
                environment.update(
                    CLAUDE_CONFIG_DIR=os.path.join(directory, "config"),
                    CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
                    DISABLE_AUTOUPDATER="1",
                    NO_PROXY="127.0.0.1,localhost",
                    no_proxy="127.0.0.1,localhost",
                    FREECAD_MCP_PROBE_TOKEN=self.token,
                )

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
                self.assertIn(f"{_VERSION} request: server/discover", self.log, detail)


class StatelessBridgeTests(_TestCase):
    """The packaged bridge in front of the same kind of server."""

    def setUp(self):
        super().setUp()
        self.store.publish_runtime_endpoint(self.server.actual_port, _SUPPORTED)
        self.bridge = _BridgeProcess(
            [
                "--auth-file",
                self.store.auth_file_path(),
                "--runtime-file",
                self.store.runtime_file_path(),
            ]
        )
        self.addCleanup(self.bridge.kill)

    def result(self, method, params=None):
        reply = self.bridge.call(_message(method, params, request_id=method))
        self.assertEqual(reply["id"], method, reply)
        self.assertNotIn("error", reply)
        self.assertEqual(reply["result"]["resultType"], "complete")
        return reply["result"]

    def test_stateless_requests(self):
        for method, params in _CACHEABLE:
            self.assert_cacheable(self.result(method, params), method)
        call = {"name": "echo", "arguments": {"text": "hi"}}
        self.assert_data_result(self.result("tools/call", call))
        self.assert_image_result(self.result("tools/call", {"name": "capture"}))
        contents = self.result("resources/read", {"uri": _URI})["contents"]
        self.assertEqual(contents[0]["uri"], _URI)
        for name in _PROMPTS:
            self.assertIn("messages", self.result("prompts/get", {"name": name}))
        self.assertIn(f"{_VERSION} request: prompts/get", self.log)
        self.assertEqual(self.bridge.close()[:2], (0, []))

    def test_errors_keep_their_id_and_body(self):
        cases = (
            (_message("ping", request_id="a"), -32601),
            (_message("mcp/unknown", request_id=7), -32601),
            (_message("tools/list", capabilities=None, request_id="b"), -32602),
            (_message("tools/list", version="9999-01-01", request_id="c"), -32022),
            (_message("resources/read", {"uri": "freecad://nope"}, request_id="d"), -32602),
            # Spaces and tabs inside a value can be sent in a header as they are.
            (_message("future method", request_id="e"), -32601),
            (_message("future\tmethod", request_id="f"), -32601),
            (_message("tools/list", version="future version", request_id="g"), -32022),
        )
        for message, code in cases:
            reply = self.bridge.call(message)
            self.assertEqual((reply["id"], reply["error"]["code"]), (message["id"], code), reply)
            # The bridge passes on what the server said, byte for byte in JSON terms.
            _, direct = self.post(message, self.headers(message))
            self.assertEqual(reply, direct)

    def test_legacy_requests(self):
        reply = self.bridge.call(_INITIALIZE)
        self.assertEqual(reply["result"]["protocolVersion"], _LEGACY)
        self.bridge.send(_INITIALIZED)
        self.assertEqual(self.bridge.call(_legacy("ping", request_id=2))["result"], {})
        self.assertEqual(len(self.bridge.call(_legacy("tools/list"))["result"]["tools"]), 2)
        call = _legacy("tools/call", {"name": "capture", "arguments": {}})
        self.assert_image_result(self.bridge.call(call)["result"])
        self.assertIn(f"{_LEGACY} request: tools/call", self.log)
        # A request of the other version on the same bridge is still recognized.
        self.assertEqual(self.result("server/discover")["supportedVersions"], _SUPPORTED)
