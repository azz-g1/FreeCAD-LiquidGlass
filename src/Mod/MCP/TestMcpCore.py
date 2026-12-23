# SPDX-License-Identifier: LGPL-2.1-or-later

"""Unit tests of the MCP configuration, auth store, protocol engine and registries."""

import base64
import fcntl
import json
import os
import shutil
import stat
import sys
import tempfile
import threading
import types
import unittest
from unittest import mock

import FreeCAD

import mcpserver
from mcpserver import config, protocol

_TEST_GROUP_PARENT = "User parameter:BaseApp/Preferences/Mod"
_TEST_GROUP_NAME = "MCPTest"

_PNG_1 = b"\x89PNG\r\n\x1a\n" + b"first image"
_PNG_2 = b"\x89PNG\r\n\x1a\n" + b"second image"

_ECHO_SCHEMA = {
    "type": "object",
    "properties": {
        "text": {"type": "string", "minLength": 1},
        "count": {"type": "integer", "minimum": 1, "maximum": 5},
        "mode": {"type": "string", "enum": ["a", "b"]},
    },
    "required": ["text"],
    "additionalProperties": False,
}


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.parent = FreeCAD.ParamGet(_TEST_GROUP_PARENT)
        self.parent.RemGroup(_TEST_GROUP_NAME)
        self.group = FreeCAD.ParamGet(f"{_TEST_GROUP_PARENT}/{_TEST_GROUP_NAME}")

    def tearDown(self):
        self.group = None
        self.parent.RemGroup(_TEST_GROUP_NAME)

    def test_default_settings(self):
        settings = config.load_settings(self.group)
        self.assertFalse(settings.enabled)
        self.assertEqual(settings.port, 47110)
        self.assertEqual(settings.allowed_workspace, "")
        self.assertEqual(settings.request_timeout_sec, 60)
        self.assertEqual(settings.log_level, "info")
        self.assertEqual(settings.host, "127.0.0.1")
        with self.assertRaises(AttributeError):
            settings.host = "0.0.0.0"

    def test_save_and_load(self):
        saved = config.Settings(
            enabled=True,
            port=50000,
            allowed_workspace="/tmp/workspace",
            request_timeout_sec=5,
            log_level="debug",
        )
        config.save_settings(saved, self.group)
        self.assertEqual(config.load_settings(self.group), saved)

    def test_invalid_persisted_values_are_rejected(self):
        for port in (0, 80, 1023, 65536, -1):
            self.group.SetInt("Port", port)
            with self.assertRaises(config.ConfigError, msg=str(port)):
                config.load_settings(self.group)
        for port in (1024, 65535):
            self.group.SetInt("Port", port)
            self.assertEqual(config.load_settings(self.group).port, port)
        for timeout in (4, 601):
            self.group.SetInt("RequestTimeoutSec", timeout)
            with self.assertRaises(config.ConfigError):
                config.load_settings(self.group)
        self.group.SetInt("RequestTimeoutSec", 600)
        self.group.SetString("AllowedWorkspace", "relative/path")
        with self.assertRaises(config.ConfigError):
            config.load_settings(self.group)


class AuthStoreTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.mkdtemp()
        self.store = config.AuthStore(self.directory)

    def tearDown(self):
        shutil.rmtree(self.directory)

    def mode(self, path):
        return stat.S_IMODE(os.stat(path).st_mode)

    def test_default_location_is_user_app_data(self):
        store = config.AuthStore()
        base = FreeCAD.getUserAppDataDir()
        self.assertEqual(store.auth_file_path(), os.path.join(base, "mcp_auth.json"))
        self.assertEqual(store.runtime_file_path(), os.path.join(base, "mcp_runtime.json"))

    def test_files_are_owner_only(self):
        old_mask = os.umask(0)
        try:
            token = self.store.get_or_create_token()
            self.store.publish_runtime_endpoint(47110, ["2025-11-25"])
        finally:
            os.umask(old_mask)
        self.assertGreaterEqual(len(token), 43)
        self.assertEqual(self.store.get_or_create_token(), token)
        self.assertEqual(self.mode(self.store.auth_file_path()), 0o600)
        self.assertEqual(self.mode(self.store.runtime_file_path()), 0o600)

        os.chmod(self.store.auth_file_path(), 0o644)
        self.store.get_or_create_token()
        self.assertEqual(self.mode(self.store.auth_file_path()), 0o600)

    def test_exclusive_temp_file_and_atomic_replace(self):
        real_open, real_replace = os.open, os.replace
        opened, replaced = [], []

        def recording_open(path, flags, mode=0o777):
            opened.append((path, flags, mode))
            return real_open(path, flags, mode)

        def recording_replace(source, target):
            replaced.append((source, target))
            real_replace(source, target)

        with mock.patch.object(os, "open", recording_open):
            with mock.patch.object(os, "replace", recording_replace):
                self.store.get_or_create_token()
                self.store.rotate_token()

        created = [
            entry for entry in opened if entry[1] & os.O_CREAT and entry[0].endswith(".tmp")
        ]
        self.assertEqual(len(created), 2)
        for path, flags, mode in created:
            self.assertTrue(flags & os.O_EXCL)
            self.assertFalse(flags & os.O_TRUNC)
            self.assertEqual(mode, 0o600)
            self.assertEqual(os.path.dirname(path), self.directory)
        self.assertNotEqual(created[0][0], created[1][0])
        self.assertEqual([source for source, _ in replaced], [entry[0] for entry in created])
        self.assertEqual({target for _, target in replaced}, {self.store.auth_file_path()})

    def test_failed_replace_keeps_old_token_and_no_temp_file(self):
        token = self.store.get_or_create_token()
        with mock.patch.object(os, "replace", side_effect=OSError("disk")):
            with self.assertRaises(OSError):
                self.store.rotate_token()
        self.assertEqual(self.store.get_or_create_token(), token)
        self.assertEqual(sorted(os.listdir(self.directory)), ["mcp_auth.json", "mcp_store.lock"])

    def test_rotation_invalidates_previous_token(self):
        self.assertEqual(self.store.verify_token("anything"), (False, 0))
        old = self.store.get_or_create_token()
        self.store.publish_runtime_endpoint(47110, ["2025-11-25"])
        self.assertEqual(self.store.verify_token(old), (True, 1))
        for candidate in ("", "wrong", "é", None):
            self.assertEqual(self.store.verify_token(candidate), (False, 1))

        new = self.store.rotate_token()
        self.assertNotEqual(new, old)
        self.assertEqual(self.store.verify_token(old), (False, 2))
        self.assertEqual(self.store.verify_token(new), (True, 2))
        with open(self.store.runtime_file_path(), encoding="utf-8") as stream:
            self.assertEqual(json.load(stream)["token_version"], 2)

    def test_damaged_token_file(self):
        with open(self.store.auth_file_path(), "w", encoding="utf-8") as stream:
            stream.write("{broken")
        with self.assertRaises(config.AuthStoreError):
            self.store.get_or_create_token()
        self.assertEqual(self.store.verify_token("x"), (False, 0))
        token = self.store.rotate_token()
        self.assertEqual(self.store.verify_token(token), (True, 1))

    def test_runtime_endpoint_is_cleared_only_by_its_owner(self):
        self.assertFalse(self.store.clear_runtime_endpoint())
        token = self.store.get_or_create_token()
        self.store.publish_runtime_endpoint(47111, ["2025-11-25"])
        with open(self.store.runtime_file_path(), encoding="utf-8") as stream:
            text = stream.read()
        self.assertNotIn(token, text)
        self.assertEqual(
            json.loads(text),
            {
                "url": "http://127.0.0.1:47111/mcp",
                "port": 47111,
                "pid": os.getpid(),
                "protocol_versions": ["2025-11-25"],
                "token_version": 1,
            },
        )
        self.assertTrue(self.store.clear_runtime_endpoint())
        self.assertFalse(os.path.exists(self.store.runtime_file_path()))

        other_pid = os.getppid()
        with mock.patch.object(os, "getpid", return_value=other_pid):
            self.store.publish_runtime_endpoint(47112, ["2025-11-25"])
        self.assertFalse(self.store.clear_runtime_endpoint())
        self.assertTrue(os.path.exists(self.store.runtime_file_path()))
        self.assertTrue(self.store.clear_runtime_endpoint(expected_pid=other_pid))

    def interleave(self, first, second):
        """Run ``second`` while ``first`` is stopped right after its first file read.

        Returns both results. ``second`` must not finish before ``first`` goes on.
        Each operation takes its own lock descriptor, as two processes would.
        """
        paused, resume = threading.Event(), threading.Event()
        real_read = config._read_json
        results = {}

        def pausing_read(path):
            content = real_read(path)
            if threading.current_thread().name == "first" and not paused.is_set():
                paused.set()
                resume.wait(10)
            return content

        def run(operation):
            results[threading.current_thread().name] = operation()

        threads = [
            threading.Thread(target=run, args=(operation,), name=name, daemon=True)
            for name, operation in (("first", first), ("second", second))
        ]
        with mock.patch.object(config, "_read_json", pausing_read):
            try:
                threads[0].start()
                self.assertTrue(paused.wait(10))
                threads[1].start()
                threads[1].join(0.5)
                self.assertTrue(threads[1].is_alive(), "the operations were not serialized")
            finally:
                resume.set()
                for thread in threads:
                    if thread.ident is not None:
                        thread.join(10)
        return results["first"], results["second"]

    def test_concurrent_first_use_creates_one_token(self):
        other = config.AuthStore(self.directory)
        first, second = self.interleave(self.store.get_or_create_token, other.get_or_create_token)
        self.assertEqual(first, second)
        self.assertEqual(self.store.verify_token(first), (True, 1))

    def test_concurrent_rotations_get_distinct_versions(self):
        self.store.get_or_create_token()
        other = config.AuthStore(self.directory)
        first, second = self.interleave(self.store.rotate_token, other.rotate_token)
        self.assertEqual(self.store.verify_token(first), (False, 3))
        self.assertEqual(self.store.verify_token(second), (True, 3))

    def test_cleanup_does_not_delete_an_endpoint_published_meanwhile(self):
        self.store.publish_runtime_endpoint(47110, ["2025-11-25"])
        other = config.AuthStore(self.directory)
        own_pid, other_pid = os.getpid(), os.getppid()

        def pid():
            return other_pid if threading.current_thread().name == "second" else own_pid

        with mock.patch.object(os, "getpid", pid):
            cleared, _ = self.interleave(
                self.store.clear_runtime_endpoint,
                lambda: other.publish_runtime_endpoint(47111, ["2025-11-25"]),
            )
        self.assertTrue(cleared)
        with open(self.store.runtime_file_path(), encoding="utf-8") as stream:
            self.assertEqual(json.load(stream)["pid"], other_pid)

    @staticmethod
    def lock_from_child_process(path):
        """Try to lock ``path`` without waiting, in a forked Python process.

        Returns 0 if the child got the lock and 1 if another process holds it.
        Forking needs no interpreter path, which an embedded Python may not have.
        """
        pid = os.fork()
        if pid == 0:
            status = 2
            try:
                # A new open file description: the inherited one would share the lock.
                descriptor = os.open(path, os.O_RDONLY)
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    status = 0
                except BlockingIOError:
                    status = 1
            finally:
                os._exit(status)  # never return into the test runner
        return os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])

    def test_lock_excludes_other_processes(self):
        path = os.path.join(self.directory, "mcp_store.lock")
        with self.store._locked():
            self.assertEqual(self.lock_from_child_process(path), 1)
        self.assertEqual(self.lock_from_child_process(path), 0)
        self.assertEqual(self.mode(path), 0o600)

    def test_token_is_not_in_user_parameters(self):
        token = self.store.get_or_create_token()
        rotated = self.store.rotate_token()
        self.store.publish_runtime_endpoint(47110, ["2025-11-25"])
        export = os.path.join(self.directory, "export.cfg")
        FreeCAD.ParamGet("User parameter:BaseApp").Export(export)
        with open(export, encoding="utf-8") as stream:
            text = stream.read()
        self.assertNotIn(token, text)
        self.assertNotIn(rotated, text)


class ProtocolTestCase(unittest.TestCase):
    def setUp(self):
        self.tools = protocol.ToolRegistry()
        self.resources = protocol.ResourceRegistry()
        self.prompts = protocol.PromptRegistry()
        self.engine = protocol.McpProtocolEngine(self.tools, self.resources, self.prompts)
        self.calls = []

        def echo(arguments, context):
            self.calls.append(arguments)
            return protocol.ToolResult({"echo": arguments["text"], "units": "mm"})

        def capture(arguments, context):
            return protocol.ToolResult(
                {"width": 2},
                images=(protocol.ImageContent(_PNG_1), protocol.ImageContent(_PNG_2)),
            )

        def fail(arguments, context):
            raise RuntimeError("no such object")

        self.add_tool("echo", echo, _ECHO_SCHEMA)
        self.add_tool("capture_view", capture)
        self.add_tool("fail", fail, mutates=True)
        self.resources.register(
            protocol.ResourceSpec("freecad://info", "info", lambda uri, context: {"ok": True})
        )
        self.resources.register_template(
            protocol.ResourceTemplateSpec(
                "freecad://documents/{name}",
                "document",
                lambda uri, variables, context: variables["name"],
                mime_type="text/plain",
            )
        )
        self.prompts.register(
            protocol.PromptSpec(
                "review",
                lambda arguments, context: f"Review {arguments['doc']}",
                description="Review a document",
                arguments=(protocol.PromptArgument("doc", "Document name", True),),
            )
        )

    def add_tool(self, name, handler, schema=None, mutates=False):
        schema = schema or {"type": "object"}
        self.tools.register(protocol.ToolSpec(name, name, schema, handler, mutates=mutates))

    def request(self, method, params=None):
        message = {"jsonrpc": "2.0", "id": 7, "method": method}
        if params is not None:
            message["params"] = params
        response = self.engine.handle(message)
        self.assertEqual(response["jsonrpc"], "2.0")
        self.assertEqual(response["id"], 7)
        json.dumps(response, allow_nan=False)
        return response

    def result(self, method, params=None):
        response = self.request(method, params)
        self.assertNotIn("error", response)
        return response["result"]

    def error_code(self, method, params=None):
        return self.request(method, params)["error"]["code"]

    def call(self, name, arguments=None):
        return self.result("tools/call", {"name": name, "arguments": arguments or {}})


class ProtocolTests(ProtocolTestCase):
    def test_initialize_ping_and_notification(self):
        params = {
            "protocolVersion": "2025-11-25",
            "capabilities": {"roots": {"listChanged": True}},
            "clientInfo": {"name": "test-client", "version": "1.0"},
        }
        result = self.result("initialize", params)
        self.assertEqual(result["protocolVersion"], "2025-11-25")
        self.assertEqual(set(result["capabilities"]), {"tools", "resources", "prompts"})
        self.assertEqual(result["serverInfo"]["name"], "FreeCAD")
        self.assertTrue(result["serverInfo"]["version"])
        self.assertNotIn("instructions", result)

        self.prompts.set_instructions("Lengths are in millimetres.")
        self.assertEqual(self.prompts.get_instructions(), "Lengths are in millimetres.")
        self.assertEqual(
            self.result("initialize", params)["instructions"], "Lengths are in millimetres."
        )

        notification = {"jsonrpc": "2.0", "method": "notifications/initialized"}
        self.assertIsNone(self.engine.handle(notification))
        self.assertEqual(self.result("ping"), {})

    def test_initialize_requires_its_fields(self):
        complete = {
            "protocolVersion": "2025-11-25",
            "capabilities": {},
            "clientInfo": {"name": "test-client", "version": "1.0"},
        }
        self.result("initialize", complete)
        invalid = [{k: v for k, v in complete.items() if k != name} for name in complete]
        invalid += [
            {**complete, "protocolVersion": 1},
            {**complete, "capabilities": []},
            {**complete, "clientInfo": {}},
            {**complete, "clientInfo": {"name": "test-client"}},
            {**complete, "clientInfo": {"name": "test-client", "version": 1}},
        ]
        for params in invalid:
            self.assertEqual(self.error_code("initialize", params), -32602, repr(params))

    def test_notification_does_not_run_a_tool(self):
        message = {
            "jsonrpc": "2.0",
            "method": "tools/call",
            "params": {"name": "echo", "arguments": {"text": "x"}},
        }
        self.assertIsNone(self.engine.handle(message))
        self.assertEqual(self.calls, [])

    def test_unknown_method(self):
        self.assertEqual(self.error_code("mcp/nonexistent_method"), -32601)

    def test_batch_and_malformed_messages(self):
        batch = [{"jsonrpc": "2.0", "id": 1, "method": "ping"}]
        for payload in (batch, [], "ping", {"id": 1, "method": "ping"}):
            self.assertEqual(self.engine.handle(payload)["error"]["code"], -32600)
        for request_id in (None, True, 1.5, {}):
            message = {"jsonrpc": "2.0", "id": request_id, "method": "ping"}
            self.assertEqual(self.engine.handle(message)["error"]["code"], -32600)

    def test_tools_list_and_call(self):
        listed = self.result("tools/list")["tools"]
        self.assertEqual([tool["name"] for tool in listed], ["echo", "capture_view", "fail"])
        self.assertEqual(listed[0]["inputSchema"], _ECHO_SCHEMA)
        self.assertNotIn("outputSchema", listed[0])
        self.assertEqual(self.call("echo", {"text": "hi"})["structuredContent"]["echo"], "hi")

    def test_unknown_tool_and_execute_python(self):
        names = [tool["name"] for tool in self.result("tools/list")["tools"]]
        self.assertNotIn("execute_python", names)
        for name in ("missing", "execute_python"):
            self.assertEqual(self.error_code("tools/call", {"name": name}), -32602)
        with self.assertRaises(ValueError):
            self.add_tool("execute_python", lambda arguments, context: None)

    def test_schema_violations(self):
        bad_arguments = (
            {},
            {"text": 3},
            {"text": ""},
            {"text": "x", "count": "2"},
            {"text": "x", "count": True},
            {"text": "x", "count": 0},
            {"text": "x", "count": 6},
            {"text": "x", "mode": "c"},
            {"text": "x", "extra": 1},
            [],
            None,
        )
        for arguments in bad_arguments:
            params = {"name": "echo", "arguments": arguments}
            self.assertEqual(self.error_code("tools/call", params), -32602, repr(arguments))
        self.assertEqual(self.calls, [])
        self.call("echo", {"text": "x", "count": 5, "mode": "b"})
        self.assertEqual(len(self.calls), 1)

    def test_integer_written_as_float(self):
        for written in ("5", "5.0", "5e0"):
            self.call("echo", {"text": "x", "count": json.loads(written)})
            self.assertIs(type(self.calls[-1]["count"]), int)
            self.assertEqual(self.calls[-1]["count"], 5)
        for written in ("5.5", "6.0", "0.0", "true", "NaN", "Infinity"):
            params = {"name": "echo", "arguments": {"text": "x", "count": json.loads(written)}}
            self.assertEqual(self.error_code("tools/call", params), -32602, written)

    def test_unsupported_schema_keyword_is_rejected(self):
        schema = {"type": "object", "properties": {"a": {"$ref": "#/x"}}}
        with self.assertRaises(ValueError):
            self.add_tool("ref", lambda arguments, context: None, schema)

    def test_data_result(self):
        result = self.call("echo", {"text": "hi"})
        self.assertFalse(result["isError"])
        self.assertEqual(result["structuredContent"], {"echo": "hi", "units": "mm"})
        self.assertEqual([block["type"] for block in result["content"]], ["text"])
        self.assertEqual(json.loads(result["content"][0]["text"]), result["structuredContent"])

    def test_image_result_has_no_structured_content(self):
        result = self.call("capture_view")
        self.assertNotIn("structuredContent", result)
        self.assertEqual([b["type"] for b in result["content"]], ["image", "image", "text"])
        first, second, text = result["content"]
        self.assertEqual(base64.b64decode(first["data"]), _PNG_1)
        self.assertEqual(base64.b64decode(second["data"]), _PNG_2)
        self.assertEqual(first["mimeType"], "image/png")
        self.assertEqual(json.loads(text["text"]), {"width": 2})
        self.assertNotIn(first["data"], text["text"])
        self.assertNotIn(second["data"], text["text"])

    def test_tool_execution_error(self):
        result = self.call("fail")
        self.assertTrue(result["isError"])
        self.assertEqual(
            result["structuredContent"]["error"],
            {"code": "RuntimeError", "message": "no such object"},
        )
        self.assertEqual(json.loads(result["content"][0]["text"]), result["structuredContent"])

    def test_invalid_handler_results(self):
        encoded = base64.b64encode(_PNG_1).decode("ascii")
        invalid = (
            None,
            {"plain": "dict"},
            protocol.ToolResult(["not", "an", "object"]),
            protocol.ToolResult({"value": float("nan")}),
            protocol.ToolResult({"row": {"1": "first", 1: "second"}}),
            protocol.ToolResult({"rows": [({None: 1},)]}),
            protocol.ToolResult({"value": _PNG_1}),
            protocol.ToolResult({}, images=(_PNG_1,)),
            protocol.ToolResult({}, images=(protocol.ImageContent(b""),)),
            protocol.ToolResult({"copy": encoded}, images=(protocol.ImageContent(_PNG_1),)),
        )
        for index, value in enumerate(invalid):
            self.add_tool(f"invalid{index}", lambda arguments, context, v=value: v)
            response = self.request("tools/call", {"name": f"invalid{index}"})
            self.assertEqual(response["error"]["code"], -32603, repr(value))
            self.assertNotIn("result", response)

    def test_resources(self):
        listed = self.result("resources/list")["resources"]
        self.assertEqual([resource["uri"] for resource in listed], ["freecad://info"])
        templates = self.result("resources/templates/list")["resourceTemplates"]
        self.assertEqual(templates[0]["uriTemplate"], "freecad://documents/{name}")

        contents = self.result("resources/read", {"uri": "freecad://info"})["contents"]
        self.assertEqual(json.loads(contents[0]["text"]), {"ok": True})
        uri = "freecad://documents/My%20Part"
        contents = self.result("resources/read", {"uri": uri})["contents"]
        self.assertEqual(contents, [{"uri": uri, "mimeType": "text/plain", "text": "My Part"}])
        self.assertEqual(self.error_code("resources/read", {"uri": "freecad://nope"}), -32002)
        self.assertEqual(self.error_code("resources/read", {}), -32602)

    def test_prompts(self):
        listed = self.result("prompts/list")["prompts"]
        self.assertEqual(listed[0]["name"], "review")
        self.assertTrue(listed[0]["arguments"][0]["required"])
        result = self.result("prompts/get", {"name": "review", "arguments": {"doc": "Box"}})
        self.assertEqual(result["messages"][0]["content"]["text"], "Review Box")
        self.assertEqual(self.error_code("prompts/get", {"name": "review"}), -32602)
        self.assertEqual(self.error_code("prompts/get", {"name": "missing"}), -32602)

    def get_prompt(self, name, messages):
        self.prompts.register(protocol.PromptSpec(name, lambda arguments, context: messages))
        return self.request("prompts/get", {"name": name})

    def test_prompt_content_blocks(self):
        blocks = (
            {"type": "text", "text": "x", "annotations": {"audience": ["user"], "priority": 1}},
            {"type": "image", "data": "aGk=", "mimeType": "image/png"},
            {"type": "audio", "data": "aGk=", "mimeType": "audio/wav"},
            {"type": "resource_link", "uri": "freecad://info", "name": "info"},
            {"type": "resource", "resource": {"uri": "freecad://info", "text": "x"}},
            {"type": "resource", "resource": {"uri": "freecad://info", "blob": "aGk="}},
        )
        messages = [{"role": "assistant", "content": block} for block in blocks]
        self.assertEqual(self.get_prompt("valid", messages)["result"]["messages"], messages)

    def test_malformed_prompt_messages(self):
        blocks = (
            {"type": "text"},
            {"type": "text", "text": 1},
            {"type": "text", "text": "x", "annotations": {"priority": 2}},
            {"type": "image", "data": "aGk="},
            {"type": "image", "data": "not base64!", "mimeType": "image/png"},
            {"type": "audio", "mimeType": "audio/wav"},
            {"type": "resource_link", "uri": "freecad://info"},
            {"type": "resource", "resource": {"uri": "freecad://info"}},
            {"type": "resource", "resource": {"text": "x"}},
            {"type": "video"},
            {"type": ["text"], "text": "x"},
            {"text": "x"},
        )
        invalid = [[{"role": "user", "content": block}] for block in blocks]
        invalid += [
            [{"role": "system", "content": {"type": "text", "text": "x"}}],
            [{"role": "user"}],
            ["text"],
            ({"role": "user", "content": {"type": "text", "text": "x"}},),
            None,
        ]
        for index, messages in enumerate(invalid):
            response = self.get_prompt(f"invalid{index}", messages)
            self.assertEqual(response["error"]["code"], -32603, repr(messages))

    def test_main_thread_classification(self):
        self.assertFalse(self.tools.get("echo").mutates)
        self.assertTrue(self.tools.get("fail").mutates)
        for method in ("tools/call", "resources/read"):
            self.assertTrue(self.engine.needs_main_thread_dispatch(method))
        for method in (
            "initialize",
            "ping",
            "tools/list",
            "resources/list",
            "resources/templates/list",
            "prompts/list",
            "prompts/get",
        ):
            self.assertFalse(self.engine.needs_main_thread_dispatch(method))


class ProviderTests(unittest.TestCase):
    def setUp(self):
        self.registries = (
            protocol.ToolRegistry(),
            protocol.ResourceRegistry(),
            protocol.PromptRegistry(),
        )

    def provide(self, **providers):
        """Install fake provider modules as the only registered providers."""
        modules = {}
        for name, register in providers.items():
            modules[name] = types.ModuleType(name)
            modules[name].register = register
        patches = (
            mock.patch.dict(sys.modules, modules),
            mock.patch.object(mcpserver, "get_provider_modules", lambda: tuple(providers)),
        )
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    @staticmethod
    def add(tools, name):
        tools.register(protocol.ToolSpec(name, name, {"type": "object"}, lambda a, c: None))

    def test_providers_are_loaded_dynamically(self):
        def good(tools, resources, prompts):
            self.add(tools, "from_provider")
            prompts.set_instructions("provided")

        def needs_missing_module(tools, resources, prompts):
            self.add(tools, "half_registered")
            prompts.set_instructions("overwritten")
            import NoSuchFreeCADModule  # noqa: F401

        self.provide(mcp_good_provider=good, mcp_optional_provider=needs_missing_module)
        loaded = protocol.load_registered_providers(*self.registries)
        self.assertEqual(loaded, ("mcp_good_provider",))
        self.assertEqual([spec.name for spec in self.registries[0].specs()], ["from_provider"])
        self.assertEqual(self.registries[2].get_instructions(), "provided")

    def test_missing_provider_module_is_an_error(self):
        with mock.patch.object(mcpserver, "get_provider_modules", lambda: ("mcp_no_such",)):
            with self.assertRaises(ModuleNotFoundError):
                protocol.load_registered_providers(*self.registries)
