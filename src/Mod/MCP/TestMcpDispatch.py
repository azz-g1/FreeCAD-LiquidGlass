# SPDX-License-Identifier: LGPL-2.1-or-later

"""Tests of the main-thread dispatcher and of the server lifecycle.

They run headless and in the GUI. The test thread is the Qt main thread, so every
blocking client call is made on a worker thread while the test pumps events.
"""

import concurrent.futures
import contextlib
import fcntl
import http.client
import json
import os
import socket
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

import FreeCAD
from PySide6 import QtCore

from mcpserver import config, dispatcher, lifecycle, protocol, transport_http

_TIMEOUT = 10

# Kept alive for the whole process if a headless run has to create it.
_application = QtCore.QCoreApplication.instance() or QtCore.QCoreApplication([])


def _on_main_thread():
    return QtCore.QThread.currentThread() == QtCore.QCoreApplication.instance().thread()


def _pump(finished, timeout_sec=_TIMEOUT):
    """Process events until ``finished()`` is true, or raise after ``timeout_sec``."""
    deadline = time.monotonic() + timeout_sec
    while not finished():
        if time.monotonic() > deadline:
            raise AssertionError(f"not finished after {timeout_sec} seconds")
        QtCore.QCoreApplication.processEvents()
        time.sleep(0.002)


def pump_until(future_or_thread, timeout_sec=_TIMEOUT):
    """Process events until a future or thread is done. Returns the future's result."""
    if isinstance(future_or_thread, threading.Thread):
        _pump(lambda: not future_or_thread.is_alive(), timeout_sec)
        return None
    _pump(future_or_thread.done, timeout_sec)
    return future_or_thread.result()


def _on_worker(fn, *args):
    """Call ``fn`` on a new thread and return a future of its result."""
    future = concurrent.futures.Future()

    def work():
        try:
            future.set_result(fn(*args))
        except BaseException as error:
            future.set_exception(error)

    threading.Thread(target=work, daemon=True).start()
    return future


def _error_name(response):
    return response.get("error", {}).get("data", {}).get("error")


class _DispatchTestCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.store = config.AuthStore(temporary.name)
        self.token = self.store.get_or_create_token()

    def open_document(self, name):
        document = FreeCAD.newDocument(name)
        self.assertEqual(document.Name, name)

        def close():
            if name in FreeCAD.listDocuments():
                FreeCAD.closeDocument(name)

        self.addCleanup(close)
        return document

    def context(self, *, timeout=_TIMEOUT, mutates=False, document=None):
        ok, version = self.store.verify_token(self.token)
        self.assertTrue(ok)
        return protocol.RequestContext(
            token=self.token,
            token_version=version,
            method="tools/call",
            tool_name="test",
            mutates=mutates,
            target_doc_name=document,
            deadline=time.monotonic() + timeout,
            protocol_version=protocol.PROTOCOL_VERSION,
        )

    @contextlib.contextmanager
    def late_waiter(self, context):
        """Let callers resume only after their item is done and past the deadline."""

        class LateEvent(threading.Event):
            def wait(self, timeout=None):
                finished = super().wait(_TIMEOUT)
                time.sleep(max(0.0, context.deadline - time.monotonic()) + 0.05)
                return finished

        init = dispatcher._WorkItem.__init__

        def init_with_late_event(item, *args):
            init(item, *args)
            item.done = LateEvent()

        with mock.patch.object(dispatcher._WorkItem, "__init__", init_with_late_event):
            yield

    def assert_failure(self, name, call):
        with self.assertRaises(protocol.McpError) as caught:
            call()
        self.assertEqual(caught.exception.data, {"error": name})


class _ServerTestCase(_DispatchTestCase):
    """A running manager with a real HTTP listener and three tools."""

    def setUp(self):
        super().setUp()
        self.calls = []  # (tool, ran on the main thread, calls running at once)
        self.depth = 0
        self.prompt_threads = []
        self.hold_action = None
        self.errors = []
        self.manager = lifecycle.MCPServerManager(
            self.store,
            registry_factory=self.registries,
            log=lambda message: None,
            report_error=self.errors.append,
        )
        self.addCleanup(self.manager.stop)
        status = self.manager.start(0)
        self.assertEqual(status["state"], "running", status["last_error"])

    def registries(self):
        schema = {"type": "object", "properties": {"document": {"type": "string"}}}
        tools = protocol.ToolRegistry()

        def handler(name):
            def run(arguments, context):
                self.depth += 1
                self.calls.append((name, _on_main_thread(), self.depth))
                try:
                    if name == "hold":
                        self.hold_action()
                    else:
                        # A nested event loop must not start the next call.
                        QtCore.QCoreApplication.processEvents()
                        time.sleep(0.02)
                        QtCore.QCoreApplication.processEvents()
                finally:
                    self.depth -= 1
                return protocol.ToolResult({"tool": name})

            return run

        for name, mutates in (("probe", False), ("mutate", True), ("hold", False)):
            spec = protocol.ToolSpec(name, name, schema, handler(name), mutates=mutates)
            tools.register(spec)

        def prompt(arguments, context):
            self.prompt_threads.append(_on_main_thread())
            return "hello"

        prompts = protocol.PromptRegistry()
        prompts.register(protocol.PromptSpec("hello", prompt))
        return tools, protocol.ResourceRegistry(), prompts

    def ran(self, tool):
        return sum(1 for name, _, _ in self.calls if name == tool)

    def request(self, method, params=None, *, token=None, headers=None, port=None):
        """Send one request and return the decoded reply. Blocks."""
        message = {"jsonrpc": "2.0", "id": 1, "method": method}
        if params is not None:
            message["params"] = params
        port = port or self.manager.status()["port"]
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2 * _TIMEOUT)
        try:
            connection.request(
                "POST",
                "/mcp",
                body=json.dumps(message),
                headers={
                    "Authorization": f"Bearer {token or self.token}",
                    "Content-Type": "application/json",
                    **(headers or {}),
                },
            )
            response = connection.getresponse()
            body = response.read()
            return json.loads(body) if body else {"status": response.status}
        finally:
            connection.close()

    def call(self, tool, *, document=None, token=None):
        """Start a ``tools/call`` on a worker thread."""
        arguments = {} if document is None else {"document": document}
        params = {"name": tool, "arguments": arguments}
        # Read here: the manager belongs to the main thread.
        port = self.manager.status()["port"]
        self.assertTrue(port)
        return _on_worker(lambda: self.request("tools/call", params, token=token, port=port))

    def assert_ran(self, response):
        self.assertIn("result", response, response)
        self.assertFalse(response["result"]["isError"], response)

    def call_behind_held_slot(self, tool, then, *, document=None):
        """Queue ``tool`` while the main thread is inside another call.

        ``then(queued)`` runs inside that first call. Returns the reply to the
        queued call.
        """
        queued = []

        def hold():
            queued.append(self.call(tool, document=document))
            _pump(lambda: self.manager.status()["active_requests"] == 2)
            self.assertTrue(self.manager.status()["busy"])
            then(queued[0])

        self.hold_action = hold
        self.assert_ran(pump_until(self.call("hold")))
        return pump_until(queued[0])


class TestMcpDispatch(_ServerTestCase):
    def test_calls_run_one_at_a_time_on_the_main_thread(self):
        futures = [self.call("probe") for _ in range(3)]
        for future in futures:
            self.assert_ran(pump_until(future))
        self.assertEqual(self.calls, [("probe", True, 1)] * 3)
        status = self.manager.status()
        self.assertEqual((status["active_requests"], status["busy"]), (0, False))

    def test_discovery_and_lists_do_not_wait_for_the_main_thread(self):
        # No events are processed here, so a dispatched request would never be answered.
        initialize = {
            "protocolVersion": protocol.PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "test", "version": "1"},
        }
        self.assertIn("result", self.request("initialize", initialize))
        self.assertIn("result", self.request("ping"))
        for method in ("tools/list", "resources/list", "prompts/list"):
            self.assertIn("result", self.request(method))
        self.assertIn("result", self.request("prompts/get", {"name": "hello"}))
        self.assertEqual(self.prompt_threads, [False])

        version = protocol.STATELESS_PROTOCOL_VERSION
        meta = {protocol.META_PROTOCOL_VERSION: version, protocol.META_CLIENT_CAPABILITIES: {}}
        discovery = self.request(
            "server/discover",
            {"_meta": meta},
            headers={"MCP-Protocol-Version": version, "Mcp-Method": "server/discover"},
        )
        self.assertIn("result", discovery)

    def test_expired_queued_call_never_runs(self):
        executor = dispatcher.QtMainThreadDispatcher(self.store)
        self.addCleanup(executor.shutdown)
        ran = []
        second = []

        def slot_one():
            context = self.context(timeout=0.2)
            second.append(_on_worker(executor, context, lambda: ran.append("two")))
            _pump(lambda: second[0].done())
            return "one"

        self.assertEqual(pump_until(_on_worker(executor, self.context(), slot_one)), "one")
        self.assert_failure("QUEUE_TIMEOUT", second[0].result)
        QtCore.QCoreApplication.processEvents()
        self.assertEqual(ran, [])

        # A call that has started is left to finish.
        def slow():
            time.sleep(1.0)
            ran.append("slow")

        future = _on_worker(executor, self.context(timeout=0.5), slow)
        self.assert_failure("EXECUTION_TIMEOUT", lambda: pump_until(future))
        _pump(lambda: ran == ["slow"])

    def test_validation_past_the_deadline_does_not_start_the_call(self):
        verify = self.store.verify_token

        def slow_verify(candidate):
            time.sleep(0.5)
            return verify(candidate)

        context = self.context(timeout=0.25)
        ran = []
        with mock.patch.object(self.store, "verify_token", slow_verify):
            direct = dispatcher.DirectExecutor(self.store)
            self.assert_failure(
                "QUEUE_TIMEOUT", lambda: direct(context, lambda: ran.append("direct"))
            )
            context.deadline = time.monotonic() + 0.25
            executor = dispatcher.QtMainThreadDispatcher(self.store)
            self.addCleanup(executor.shutdown)
            future = _on_worker(executor, context, lambda: ran.append("queued"))
            self.assert_failure("QUEUE_TIMEOUT", lambda: pump_until(future))
        self.assertEqual(ran, [])

    def test_a_late_waiter_gets_what_happened_by_the_deadline(self):
        executor = dispatcher.QtMainThreadDispatcher(self.store)
        self.addCleanup(executor.shutdown)
        context = self.context(timeout=0.5)

        def finish_late():
            time.sleep(max(0.0, context.deadline - time.monotonic()) + 0.05)
            return "late"

        with self.late_waiter(context):
            future = _on_worker(executor, context, finish_late)
            self.assert_failure("EXECUTION_TIMEOUT", lambda: pump_until(future))
            context.deadline = time.monotonic() + 0.5
            future = _on_worker(executor, context, lambda: "in time")
            self.assertEqual(pump_until(future), "in time")

    def test_a_refusal_after_the_deadline_is_a_queue_timeout(self):
        context = self.context(timeout=0.25)
        ran = []

        def refuse_late(candidate):
            time.sleep(max(0.0, context.deadline - time.monotonic()) + 0.05)
            return False, context.token_version

        def run():
            ran.append(True)

        with mock.patch.object(self.store, "verify_token", refuse_late):
            direct = dispatcher.DirectExecutor(self.store)
            self.assert_failure("QUEUE_TIMEOUT", lambda: direct(context, run))
            executor = dispatcher.QtMainThreadDispatcher(self.store)
            self.addCleanup(executor.shutdown)
            context.deadline = time.monotonic() + 0.25
            # The caller does not give up by itself, so the dispatcher decides.
            with self.late_waiter(context):
                future = _on_worker(executor, context, run)
                self.assert_failure("QUEUE_TIMEOUT", lambda: pump_until(future))
        self.assertEqual(ran, [])

    def test_stop_at_the_deadline_still_reports_the_stop(self):
        executor = dispatcher.QtMainThreadDispatcher(self.store)
        fail = dispatcher._WorkItem.fail

        def fail_after_the_deadline(item, error):
            time.sleep(max(0.0, item.context.deadline - time.monotonic()) + 0.1)
            fail(item, error)

        context = self.context(timeout=0.5)
        queued = _on_worker(executor, context, lambda: None)
        while executor.load()[0] != 1:
            self.assertLess(time.monotonic(), context.deadline)
            time.sleep(0.002)
        with mock.patch.object(dispatcher._WorkItem, "fail", fail_after_the_deadline):
            executor.shutdown()
        self.assert_failure("SERVER_STOPPING", lambda: queued.result(timeout=_TIMEOUT))

    def test_pause_holds_calls_until_resume(self):
        executor = dispatcher.QtMainThreadDispatcher(self.store)
        self.addCleanup(executor.shutdown)
        executor.pause()
        ran = []
        queued = _on_worker(executor, self.context(), lambda: ran.append("queued"))
        end = time.monotonic() + 0.3
        while time.monotonic() < end:
            QtCore.QCoreApplication.processEvents()
            time.sleep(0.005)
        self.assertEqual((ran, queued.done()), ([], False))
        executor.resume()
        pump_until(queued)
        self.assertEqual(ran, ["queued"])

        executor.pause()
        late = _on_worker(executor, self.context(timeout=0.2), lambda: ran.append("late"))
        self.assert_failure("PAUSED", lambda: pump_until(late))
        executor.resume()
        pump_until(_on_worker(executor, self.context(), lambda: ran.append("after")))
        self.assertEqual(ran, ["queued", "after"])

    def test_activity_of_the_server(self):
        self.assertEqual(self.manager.status()["activity"], "idle")
        self.assertEqual(self.manager.stop()["activity"], "off")
        seen = []
        self.manager.add_listener(lambda: seen.append(self.manager.status()["activity"]))
        self.assertEqual(self.manager.start(0)["activity"], "idle")
        self.assert_ran(pump_until(self.call("probe")))
        self.assertEqual(seen[:3], ["idle", "working", "idle"])
        self.assertEqual(self.manager.pause()["activity"], "paused")
        self.assertTrue(self.manager.status()["paused"])
        self.assertEqual(self.manager.resume()["activity"], "idle")
        self.manager.pause()
        self.assertEqual(self.manager.stop()["activity"], "off")
        # A server that was paused when it stopped does not start paused.
        self.assertEqual(self.manager.start(0)["activity"], "idle")

    def test_an_old_executor_stays_closed_after_reopening(self):
        shared = dispatcher.QtMainThreadDispatcher(self.store)
        self.addCleanup(shared.shutdown)
        old = shared.open()
        shared.shutdown("UNAUTHORIZED")
        new = shared.open()
        ran = []
        refused = _on_worker(old, self.context(), lambda: ran.append("old"))
        self.assert_failure("UNAUTHORIZED", lambda: pump_until(refused))
        pump_until(_on_worker(new, self.context(), lambda: ran.append("new")))
        self.assertEqual(ran, ["new"])

    def test_stop_fails_queued_calls_without_deadlock(self):
        # Disabling the server takes access away, the others only stop it.
        disable = config.Settings(enabled=False)
        for label, reason, state, close in (
            ("stop", "SERVER_STOPPING", "stopped", self.manager.stop),
            ("restart", "SERVER_STOPPING", "running", self.manager.restart),
            ("disable", "UNAUTHORIZED", "stopped", lambda: self.manager.apply_config(disable)),
        ):
            with self.subTest(label):
                self.assertEqual(self.manager.start(0)["state"], "running")

                def close_while_held(queued):
                    self.assertEqual(close()["state"], state)
                    # The main thread is still here, so the reply cannot depend on it.
                    concurrent.futures.wait([queued], timeout=_TIMEOUT)
                    self.assertTrue(queued.done())

                response = self.call_behind_held_slot("mutate", close_while_held)
                self.assertEqual(_error_name(response), reason, response)
                self.assertEqual(self.ran("mutate"), 0)
                if state == "running":
                    self.assert_ran(pump_until(self.call("probe")))

        # The same while the main thread is idle and no call has started.
        for reason, close in (
            ("SERVER_STOPPING", self.manager.stop),
            ("UNAUTHORIZED", lambda: self.manager.apply_config(disable)),
        ):
            with self.subTest(reason):
                self.assertEqual(self.manager.start(0)["state"], "running")
                queued = self.call("mutate")
                deadline = time.monotonic() + _TIMEOUT
                while self.manager.status()["active_requests"] != 1:
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.002)
                close()
                response = queued.result(timeout=_TIMEOUT)
                self.assertEqual(_error_name(response), reason, response)
        self.assertEqual(self.ran("mutate"), 0)

    def test_token_rotation_revokes_queued_calls(self):
        tokens = []
        response = self.call_behind_held_slot(
            "mutate", lambda queued: tokens.append(self.manager.rotate_token())
        )
        self.assertEqual(_error_name(response), "UNAUTHORIZED", response)
        self.assertEqual(self.ran("mutate"), 0)
        self.assert_ran(pump_until(self.call("mutate", token=tokens[0])))
        self.assertEqual(self.ran("mutate"), 1)

    def test_reopened_document_is_not_the_queued_target(self):
        name = "McpDispatchPartA"
        self.open_document(name)
        first = dispatcher.get_document_generation(name)
        self.assertGreater(first, 0)

        def reopen(queued):
            FreeCAD.closeDocument(name)
            self.assertEqual(dispatcher.get_document_generation(name), 0)
            self.assertEqual(FreeCAD.newDocument(name).Name, name)

        response = self.call_behind_held_slot("mutate", reopen, document=name)
        self.assertEqual(_error_name(response), "DOCUMENT_STALE", response)
        self.assertEqual(self.ran("mutate"), 0)
        self.assertGreater(dispatcher.get_document_generation(name), first)
        self.assert_ran(pump_until(self.call("mutate", document=name)))

        # Documents that were open before the tracking started are tracked too.
        FreeCAD.removeDocumentObserver(dispatcher._observer)
        dispatcher._observer = None
        self.assertGreater(dispatcher.get_document_generation(name), 0)

    @contextlib.contextmanager
    def task_dialog(self, document):
        if FreeCAD.GuiUp:
            import FreeCADGui
            from PySide6 import QtWidgets

            gui_document = FreeCADGui.getDocument(document.Name)
            panel = types.SimpleNamespace(form=QtWidgets.QWidget())
            FreeCADGui.Control.showDialog(panel, gui_document)
            try:
                self.assertTrue(FreeCADGui.Control.activeDialog(gui_document))
                yield
            finally:
                FreeCADGui.Control.closeDialog(gui_document)
                _pump(lambda: not FreeCADGui.Control.activeDialog(gui_document))
        else:
            with self.stub_gui(dialog=True):
                yield

    @contextlib.contextmanager
    def edit_mode(self, document):
        if FreeCAD.GuiUp:
            import FreeCADGui

            class Editable:
                def setEdit(self, view_object, mode=0):
                    return True

                def unsetEdit(self, view_object, mode=0):
                    return True

            feature = document.addObject("App::FeaturePython", "Editable")
            feature.ViewObject.Proxy = Editable()
            gui_document = FreeCADGui.getDocument(document.Name)
            gui_document.setEdit(feature.Name)
            try:
                self.assertIsNotNone(gui_document.getInEdit())
                yield
            finally:
                gui_document.resetEdit()
        else:
            with self.stub_gui(in_edit=object()):
                yield

    @contextlib.contextmanager
    def stub_gui(self, *, dialog=False, in_edit=None):
        """Without a GUI, stand in for the parts of it that the guard asks."""
        gui_document = types.SimpleNamespace(getInEdit=lambda: in_edit)
        stub = types.ModuleType("FreeCADGui")
        stub.activeDocument = lambda: gui_document
        stub.getDocument = lambda name: gui_document
        stub.Control = types.SimpleNamespace(activeDialog=lambda document=None: dialog)
        previous = sys.modules.get("FreeCADGui")
        gui_up = FreeCAD.GuiUp
        sys.modules["FreeCADGui"] = stub
        FreeCAD.GuiUp = 1
        try:
            yield
        finally:
            FreeCAD.GuiUp = gui_up
            if previous is None:
                del sys.modules["FreeCADGui"]
            else:
                sys.modules["FreeCADGui"] = previous

    def test_changes_are_refused_while_the_user_is_busy(self):
        name = "McpDispatchBusy"
        document = self.open_document(name)
        for busy in (self.task_dialog, self.edit_mode):
            with self.subTest(busy.__name__), busy(document):
                response = pump_until(self.call("mutate", document=name))
                self.assertEqual(_error_name(response), "BUSY", response)
                self.assert_ran(pump_until(self.call("probe", document=name)))
                self.assertIn("result", self.request("tools/list"))
        self.assertEqual(self.ran("mutate"), 0)
        self.assert_ran(pump_until(self.call("mutate", document=name)))


class TestMcpDirectExecutor(_DispatchTestCase):
    def test_checks_before_running(self):
        executor = dispatcher.DirectExecutor(self.store)
        self.assertEqual(executor(self.context(), lambda: 7), 7)
        ran = []

        def run():
            ran.append(True)

        self.assert_failure("QUEUE_TIMEOUT", lambda: executor(self.context(timeout=-1), run))
        context = self.context()
        self.store.rotate_token()
        self.assert_failure("UNAUTHORIZED", lambda: executor(context, run))
        self.assertEqual(ran, [])


class TestMcpLifecycle(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.store = config.AuthStore(temporary.name)
        self.errors = []
        self.manager = lifecycle.MCPServerManager(
            self.store, log=lambda message: None, report_error=self.errors.append
        )
        self.addCleanup(self.manager.stop)

    def endpoint(self):
        with open(self.store.runtime_file_path(), encoding="utf-8") as stream:
            return json.load(stream)

    def test_repeated_starts_reuse_one_dispatcher(self):
        used = []
        for _ in range(3):
            self.assertEqual(self.manager.start(0)["state"], "running")
            used.append(self.manager._dispatcher)
            self.assertEqual(self.manager.restart()["state"], "running")
            used.append(self.manager._dispatcher)
            self.manager.stop()
        self.assertEqual(used, [used[0]] * 6)

    def test_runtime_file_is_checked_and_removed_under_the_store_lock(self):
        self.assertEqual(self.manager.start(0)["state"], "running")
        path = self.store.runtime_file_path()
        lock = os.path.join(os.path.dirname(path), config.LOCK_FILE_NAME)
        load, unlink = json.load, os.unlink
        steps = []  # (step, the store lock was held)

        def lock_is_held():
            descriptor = os.open(lock, os.O_RDONLY)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return False
            except BlockingIOError:
                return True
            finally:
                os.close(descriptor)

        def probed_load(stream):
            steps.append(("read", lock_is_held()))
            return load(stream)

        def probed_unlink(target, *args, **kwargs):
            if target == path:
                steps.append(("unlink", lock_is_held()))
            unlink(target, *args, **kwargs)

        with mock.patch.object(json, "load", probed_load):
            with mock.patch.object(os, "unlink", probed_unlink):
                self.manager.stop()
        self.assertEqual(steps, [("read", True), ("unlink", True)])
        self.assertFalse(os.path.exists(path))

    def test_default_reporter_sends_a_bind_failure_to_the_developer_console(self):
        manager = lifecycle.MCPServerManager(self.store)
        self.addCleanup(manager.stop)
        console = FreeCAD.Console
        developer = mock.patch.object(
            console, "PrintDeveloperError", wraps=console.PrintDeveloperError
        )
        user = mock.patch.object(console, "PrintError", wraps=console.PrintError)
        with developer as developer_error, user as user_error:
            with socket.socket() as blocker:
                blocker.bind((config.HOST, 0))
                blocker.listen()
                status = manager.start(blocker.getsockname()[1])
        self.assertEqual(status["state"], "error")
        self.assertTrue(status["last_error"])
        developer_error.assert_called_once()
        self.assertIn(status["last_error"], developer_error.call_args.args[0])
        user_error.assert_not_called()

        self.assertEqual(manager.start(0)["state"], "running")
        self.assertEqual(manager.stop()["state"], "stopped")

    def test_serving_thread_that_cannot_start_leaves_a_recoverable_error(self):
        start = threading.Thread.start

        def refuse(thread):
            if thread.name == "McpHttpServer":
                raise RuntimeError("can't start new thread")
            start(thread)

        # Waiting for a serving loop that never ran would not return.
        with mock.patch.object(transport_http._HttpServer, "shutdown") as shutdown:
            with mock.patch.object(threading.Thread, "start", refuse):
                status = self.manager.start(0)
        shutdown.assert_not_called()
        self.assertEqual(status["state"], "error")
        self.assertIn("can't start new thread", status["last_error"])
        self.assertEqual(len(self.errors), 1, self.errors)
        self.assertFalse(os.path.exists(self.store.runtime_file_path()))

        self.assertEqual(self.manager.start(0)["state"], "running")
        self.assertEqual(self.endpoint()["pid"], os.getpid())

    def test_changed_port_restarts_the_listener(self):
        self.assertEqual(self.manager.start(0)["state"], "running")
        asked = []

        def listen_anywhere(engine, tools, store, port, **options):
            asked.append(port)
            return server_class(engine, tools, store, 0, **options)

        server_class = transport_http.McpHttpServer
        listener = self.manager._server
        changed = config.Settings(enabled=True, port=config.MIN_PORT)
        with mock.patch.object(transport_http, "McpHttpServer", listen_anywhere):
            status = self.manager.apply_config(changed)
            self.assertEqual(status["state"], "running", status["last_error"])
            self.assertIsNot(self.manager._server, listener)
            self.assertEqual(self.endpoint()["port"], status["port"])
            listener = self.manager._server
            self.manager.apply_config(changed)
            self.assertIs(self.manager._server, listener)
        self.assertEqual(asked, [config.MIN_PORT])

    def test_bind_failure_foreign_runtime_file_and_recovery(self):
        store, manager = self.store, self.manager
        path = store.runtime_file_path()

        # The endpoint of another live process: the parent of this one.
        with open(path, "w", encoding="utf-8") as stream:
            json.dump({"pid": os.getppid(), "port": 1}, stream)
        os.chmod(path, 0o400)  # not the mode this server would give it

        def file_state():
            with open(path, "rb") as stream:
                content = stream.read()
            status = os.stat(path)
            return (
                content,
                status.st_ino,
                status.st_mode,
                status.st_mtime_ns,
                status.st_ctime_ns,
            )

        foreign = file_state()
        with socket.socket() as blocker:
            blocker.bind((config.HOST, 0))
            blocker.listen()
            status = manager.start(blocker.getsockname()[1])
            self.assertEqual(status["state"], "error")
            self.assertTrue(status["last_error"])
            self.assertIsNone(status["url"])
            self.assertEqual(file_state(), foreign)
            self.assertEqual(len(self.errors), 1, self.errors)
            self.assertIn(status["last_error"], self.errors[0])

        status = manager.start(0)
        self.assertEqual(status["state"], "running", status["last_error"])
        self.assertIsNone(status["last_error"])
        self.assertEqual(self.endpoint()["pid"], os.getpid())
        self.assertEqual(self.endpoint()["port"], status["port"])
        self.assertEqual(os.stat(path).st_mode & 0o777, config.FILE_MODE)

        # Unchanged settings leave the listener alone.
        unchanged = types.SimpleNamespace(enabled=True, port=0, request_timeout_sec=30)
        self.assertEqual(manager.apply_config(unchanged)["url"], status["url"])

        status = manager.restart()
        self.assertEqual(status["state"], "running", status["last_error"])
        self.assertEqual(self.endpoint()["port"], status["port"])

        # A running listener that cannot move to its new port removes its own file.
        with socket.socket() as blocker:
            blocker.bind((config.HOST, 0))
            blocker.listen()
            moved = config.Settings(enabled=True, port=blocker.getsockname()[1])
            self.assertEqual(manager.apply_config(moved)["state"], "error")
            self.assertFalse(os.path.exists(path))
        self.assertEqual(manager.apply_config(unchanged)["state"], "running")

        disabled = config.Settings(enabled=False)
        self.assertEqual(manager.apply_config(disabled)["state"], "stopped")
        self.assertFalse(os.path.exists(path))

        self.assertEqual(manager.start(0)["state"], "running")
        self.assertEqual(manager.stop()["state"], "stopped")
        self.assertFalse(os.path.exists(path))
