# SPDX-License-Identifier: LGPL-2.1-or-later

"""End-to-end tests of the MCP server in a running desktop FreeCAD.

Run them with ``CI`` unset, with their own, empty ``FREECAD_USER_HOME`` and
parameter files, because they change the settings and the token, and with a private
``TMPDIR``. A startup macro calls :func:`run_and_exit` once, from the event loop::

    # run.FCMacro
    from PySide6 import QtCore
    import TestMcpIntegrationGui
    QtCore.QTimer.singleShot(0, TestMcpIntegrationGui.run_and_exit)

    d="$(cd "$(mktemp -d)" && pwd -P)" && mkdir "$d/tmp"
    FREECAD_USER_HOME="$d" TMPDIR="$d/tmp" FREECAD_MCP_TEST_REPORT="$d/report.txt" \\
        FreeCAD --user-cfg "$d/user.cfg" --system-cfg "$d/system.cfg" "$d/run.FCMacro"

FreeCAD then quits through its own event loop. Its exit status does not say whether
the tests passed: FreeCAD drops the exit code of the event loop and ends with 0. A run
has passed only if the process ended cleanly and the report, new from this run, shows
every expected test as ``ok``, skips none and ends with ``OK``.

The module is also an ordinary ``unittest`` module.

Set ``FREECAD_MCP_CLAUDE_PROBE=1`` to also check the connection from the locally
installed ``claude`` command, in a temporary configuration directory.

Two clients talk to the server: one speaks 2026-07-28 over HTTP, the other speaks
2025-11-25 through the packaged ``stdio_bridge.py``. The test thread is the Qt main
thread, which runs the document requests: everything that waits for the server or
for another process does so on a worker thread while the test processes events.
"""

import base64
import concurrent.futures
import functools
import http.client
import io
import itertools
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest

import FreeCAD
import FreeCADGui
from PySide6 import QtCore

import mcpserver
import TestMcpPreferencesGui as preferences_tests
import TestMcpViewAndPromptsGui as view_tests
import TestMcpViewOverlayGui as overlay_tests
from mcpserver import client_snippets, config, lifecycle, protocol, tools_view

# Longer than the request timeout of the server.
_TIMEOUT = 90
_CLI_TIMEOUT = 120
_VERSION = protocol.STATELESS_PROTOCOL_VERSION
_LEGACY = protocol.PROTOCOL_VERSION
_WHITE = (255, 255, 255)
_PICTURE_SIZE = (400, 300)
_FORBIDDEN_CALL = {"name": "execute_python", "arguments": {"code": "pass"}}
_NOTIFICATION_PARAMETERS = "User parameter:BaseApp/Preferences/NotificationArea"
_POPUPS = "NonIntrusiveNotificationsEnabled"


def _on_worker(fn, *args, timeout_sec=_TIMEOUT):
    return preferences_tests._on_worker(fn, *args, timeout_sec=timeout_sec)


def _concurrently(*sessions):
    """Run ``sessions`` on one thread each and process events until all have ended."""
    pool = concurrent.futures.ThreadPoolExecutor(len(sessions))
    futures = [pool.submit(session) for session in sessions]
    pool.shutdown(wait=False)
    preferences_tests._pump(lambda: all(future.done() for future in futures), _TIMEOUT)
    return [future.result() for future in futures]


class _Client:
    """One MCP client. ``exchange`` blocks; ``request`` and ``call`` process events."""

    def __init__(self):
        self._ids = itertools.count(1)

    def request(self, method, params=None):
        return _on_worker(self.exchange, method, params)

    def call(self, tool, /, **arguments):
        """Return the result of ``tools/call``, which may report a tool error."""
        reply = self.request("tools/call", {"name": tool, "arguments": arguments})
        if "result" not in reply:
            raise AssertionError(f"{tool}: {reply}")
        return reply["result"]


class _HttpClient(_Client):
    """A 2026-07-28 client that speaks HTTP itself and keeps the token it was given."""

    def __init__(self, port, token):
        super().__init__()
        self._port = port
        self._token = token

    def post(self, method, params=None):
        """Send one request and return ``(status, reply or None)``. Blocks."""
        meta = {protocol.META_PROTOCOL_VERSION: _VERSION, protocol.META_CLIENT_CAPABILITIES: {}}
        params = {**(params or {}), "_meta": meta}
        message = {"jsonrpc": "2.0", "id": next(self._ids), "method": method, "params": params}
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": _VERSION,
            "Mcp-Method": method,
        }
        if method == "tools/call":
            headers["Mcp-Name"] = params["name"]
        connection = http.client.HTTPConnection(config.HOST, self._port, timeout=_TIMEOUT)
        try:
            connection.request(
                "POST", config.ENDPOINT_PATH, body=json.dumps(message), headers=headers
            )
            response = connection.getresponse()
            body = response.read()
            return response.status, json.loads(body) if body else None
        finally:
            connection.close()

    def exchange(self, method, params=None):
        status, reply = self.post(method, params)
        if status != 200:
            raise AssertionError(f"{method}: HTTP {status} {reply}")
        if "result" in reply and reply["result"].get("resultType") != "complete":
            raise AssertionError(f"{method}: not a complete 2026-07-28 result: {reply}")
        return reply


class _StdioClient(_Client):
    """A 2025-11-25 client of the packaged bridge, which it starts as a process."""

    def __init__(self, auth_store):
        super().__init__()
        python = client_snippets.resolve_standalone_python()
        if python is None:
            raise AssertionError("this installation has no standalone Python")
        self.process = subprocess.Popen(
            [
                python,
                os.path.join(os.path.dirname(mcpserver.__file__), "stdio_bridge.py"),
                "--auth-file",
                auth_store.auth_file_path(),
                "--runtime-file",
                auth_store.runtime_file_path(),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

    def _send(self, message):
        self.process.stdin.write(json.dumps(message).encode() + b"\n")
        self.process.stdin.flush()

    def exchange(self, method, params=None):
        request_id = next(self._ids)
        message = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            message["params"] = params
        self._send(message)
        line = self.process.stdout.readline()
        if not line:
            raise AssertionError(f"{method}: the bridge ended without a reply")
        reply = json.loads(line)
        if reply.get("id") != request_id or "resultType" in reply.get("result", {}):
            raise AssertionError(f"{method}: not the 2025-11-25 reply to it: {reply}")
        return reply

    def initialize(self):
        """Do the 2025-11-25 handshake. Blocks."""
        params = {
            "protocolVersion": _LEGACY,
            "capabilities": {},
            "clientInfo": {"name": "integration-test", "version": "1"},
        }
        reply = self.exchange("initialize", params)
        self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return reply

    def close(self):
        """End the input and return ``(exit code, unread output, error output)``. Blocks."""
        self.process.stdin.close()
        unread = self.process.stdout.read()
        errors = self.process.stderr.read().decode("utf-8", "replace")
        return self.process.wait(timeout=_TIMEOUT), unread, errors

    def kill(self):
        """Stop the bridge if it still runs and close its pipes. Blocks."""
        if self.process.poll() is None:
            self.process.kill()
        self.process.wait(timeout=_TIMEOUT)
        for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
            stream.close()


def _is_blue(rgb):
    return rgb[2] > 110 and rgb[0] < 60 and rgb[1] < 60


def _bounds(picture, matches, box=None):
    """Return ``(left, top, right, bottom, count)`` of the matching pixels inside ``box``."""
    left, top, right, bottom = box or (0, 0, picture.width, picture.height)
    hits = [
        (x, y)
        for y in range(top, bottom)
        for x in range(left, right)
        if matches(picture.rgb(x, y))
    ]
    if not hits:
        raise AssertionError("no matching pixel in the picture")
    xs, ys = zip(*hits)
    return min(xs), min(ys), max(xs) + 1, max(ys) + 1, len(hits)


def _document_state(document, body):
    """Return what a refused or rolled back change must leave as it was."""
    return {
        "history": (document.UndoCount, document.RedoCount),
        "booked": document.getBookedTransactionID(),
        "pending": document.HasPendingTransaction,
        "transaction": FreeCAD.getActiveTransaction(),
        "objects": {
            obj.Name: (
                sorted(
                    name
                    for name in obj.PropertiesList
                    # A cache that FreeCAD adds when a shape is read.
                    if obj.getTypeIdOfProperty(name) != "Part::PropertyShapeCache"
                ),
                bool(obj.Visibility),
            )
            for obj in document.Objects
        },
        "tip": document.getObject(body).Tip.Name,
        "volume": document.getObject(body).Shape.Volume,
    }


def _plate_volume(size, diameter):
    width, height, thickness = size
    return (width * height - math.pi * (diameter / 2) ** 2) * thickness


class _Plate:
    """The internal names of the objects of a plate with a hole."""

    def __init__(self, **names):
        self.__dict__.update(names)


class TestMcpIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not FreeCAD.GuiUp:
            raise RuntimeError("these tests need the FreeCAD GUI")
        if not os.environ.get("FREECAD_USER_HOME"):
            raise RuntimeError("set FREECAD_USER_HOME: these tests change settings and token")

        # Test 3 provokes a modelling error on purpose. A notification popup for it
        # that is still alive when the program quits crashes Qt, so popups are off.
        # Registered first, so that it is undone after every other class cleanup.
        notifications = FreeCAD.ParamGet(_NOTIFICATION_PARAMETERS)
        had_popups = _POPUPS in notifications.GetBools()
        popups = notifications.GetBool(_POPUPS, True)

        def restore_popups():
            if had_popups:
                notifications.SetBool(_POPUPS, popups)
            else:
                notifications.RemBool(_POPUPS)

        cls.addClassCleanup(restore_popups)
        notifications.SetBool(_POPUPS, False)

        cls.manager = lifecycle.MCPServerManager.instance()
        # As startup left them, before any test changes something.
        cls.startup_state = cls.manager.status()["state"]
        cls.startup_settings = FreeCAD.ParamGet(config.PARAMETER_PATH).GetContents()
        cls.startup_runtime = os.path.exists(cls.manager.auth_store.runtime_file_path())

        # Read before the first temporary directory, which sets it if it is None.
        previous_tempdir = tempfile.tempdir
        temporary = tempfile.TemporaryDirectory(prefix="mcp-integration-")
        cls.addClassCleanup(temporary.cleanup)
        # A temporary directory of this process alone, so that the captures of
        # another running FreeCAD are not taken for leftovers of these tests.
        captures = tempfile.TemporaryDirectory(prefix="mcp-integration-tmp-")
        cls.addClassCleanup(captures.cleanup)
        # Registered last, so that it is undone before that directory is removed.
        cls.addClassCleanup(setattr, tempfile, "tempdir", previous_tempdir)
        cls.capture_tmp = os.path.realpath(captures.name)
        tempfile.tempdir = cls.capture_tmp
        cls.root = os.path.realpath(temporary.name)
        cls.workspace = os.path.join(cls.root, "workspace")
        cls.outside = os.path.join(cls.root, "outside")
        os.mkdir(cls.workspace)
        os.mkdir(cls.outside)

        def restore_server():
            cls.manager.stop()
            FreeCAD.ParamGet(config.PARAMETER_PATH).Clear()

        cls.addClassCleanup(restore_server)

    def setUp(self):
        existing = set(FreeCAD.listDocuments())

        def close_documents():
            created = set(FreeCAD.listDocuments()) - existing
            for name in created:
                FreeCAD.closeDocument(name)
            if created:
                view_tests._process_events()

        self.addCleanup(close_documents)

    # -- the server and its clients --

    def serve(self):
        """Return the port of the running server, and start one if there is none."""
        if self.manager.status()["state"] != lifecycle.STATE_RUNNING:
            settings = config.Settings(
                enabled=True,
                port=preferences_tests._free_port(),
                allowed_workspace=self.workspace,
            )
            config.save_settings(settings)
            self.manager.apply_config(settings)
        status = self.manager.status()
        self.assertEqual(status["state"], lifecycle.STATE_RUNNING, status)
        return status["port"]

    def stdio_client(self):
        client = _StdioClient(self.manager.auth_store)
        self.addCleanup(_on_worker, client.kill)
        return client

    def connect(self):
        """Connect one client of each protocol version."""
        port = self.serve()
        self.a = _HttpClient(port, self.manager.auth_store.get_or_create_token())
        self.b = self.stdio_client()
        reply = _on_worker(self.b.initialize)
        self.assertEqual(reply["result"]["protocolVersion"], _LEGACY, reply)

    def ok(self, client, tool, /, **arguments):
        """Return the ``structuredContent`` of a successful call.

        What it tells about the work of the other client differs between the two.
        """
        result = client.call(tool, **arguments)
        self.assertFalse(result["isError"], f"{tool}: {result['content']}")
        (text,) = result["content"]
        self.assertEqual(text["type"], "text")
        self.assertEqual(json.loads(text["text"]), result["structuredContent"])
        content = result["structuredContent"]
        return {name: content[name] for name in content if name != "work_of_others"}

    def refused(self, client, code, tool, /, **arguments):
        result = client.call(tool, **arguments)
        self.assertTrue(result["isError"], f"{tool}: {result['content']}")
        error = result["structuredContent"]["error"]
        self.assertEqual(error["code"], code, error)
        return error

    # -- the model --

    def constrain(self, client, plate, sketch, constraints):
        self.ok(
            client,
            "sketch_add_constraints",
            document=plate.document,
            sketch=sketch,
            constraints=constraints,
        )
        report = self.ok(client, "get_sketch_info", document=plate.document, sketch=sketch)
        self.assertEqual(report["solve_status"], 0, report)
        self.assertEqual(report["dof"], 0, report)
        self.assertTrue(report["fully_constrained"], report)

    def build_plate(self, name):
        """Model a 40 x 30 x 8 plate with a 6 mm hole through it, by MCP calls only."""
        a, b = self.a, self.b
        plate = _Plate(document=self.ok(a, "create_document", name=name)["name"])
        document = plate.document
        plate.body = self.ok(b, "create_body", document=document)["body"]

        plate.outline = self.ok(a, "create_sketch", document=document, body=plate.body)["sketch"]
        self.ok(
            b,
            "sketch_add_geometry",
            document=document,
            sketch=plate.outline,
            geometry=[{"type": "rectangle", "width": 40, "height": 30}],
        )
        center = {"type": "Symmetric", "first": 0, "first_pos": "start"}
        center.update({"second": 2, "second_pos": "start", "third": -1, "third_pos": "start"})
        self.constrain(
            a,
            plate,
            plate.outline,
            [
                center,
                {"type": "DistanceX", "first": 0, "value": 40, "name": "Width"},
                {"type": "DistanceY", "first": 1, "value": 30, "name": "Height"},
            ],
        )
        plate.pad = self.ok(
            b, "partdesign_pad", document=document, sketch=plate.outline, length=8
        )["feature"]

        body = {"document": document, "object_path": plate.body}
        plate.token_before_hole = self.ok(a, "inspect_geometry", **body)["state_token"]
        # The token is accepted on the Body as long as the Body is unchanged.
        self.ok(a, "inspect_geometry", state_token=plate.token_before_hole, **body)

        plate.circle = self.ok(b, "create_sketch", document=document, body=plate.body)["sketch"]
        self.ok(
            a,
            "sketch_add_geometry",
            document=document,
            sketch=plate.circle,
            geometry=[{"type": "circle", "diameter": 6}],
        )
        center = {"type": "Coincident", "first": 0, "first_pos": "center"}
        center.update({"second": -1, "second_pos": "start"})
        diameter = {"type": "Diameter", "first": 0, "value": 6, "name": "HoleDiameter"}
        self.constrain(b, plate, plate.circle, [center, diameter])
        plate.pocket = self.ok(
            a,
            "partdesign_pocket",
            document=document,
            sketch=plate.circle,
            type="ThroughAll",
            reversed=True,
        )["feature"]
        self.assertTrue(self.ok(b, "check_geometry", **body)["valid"])
        return plate

    def assert_live_plate(self, plate, size, diameter):
        shape = FreeCAD.getDocument(plate.document).getObject(plate.body).Shape
        self.assertEqual(len(shape.Solids), 1)
        self.assertTrue(shape.isValid())
        box = shape.optimalBoundingBox(False, False)
        for actual, wanted in zip((box.XLength, box.YLength, box.ZLength), size, strict=True):
            self.assertAlmostEqual(actual, wanted, delta=1e-6)
        self.assertAlmostEqual(shape.Volume, _plate_volume(size, diameter), delta=1e-2)
        return shape

    def inspect_plate(self, client, plate, size, diameter):
        """Return ``(geometry, topology, slice)`` of the plate after checking them."""
        width, height, thickness = size
        body = {"document": plate.document, "object_path": plate.body}
        geometry = self.ok(client, "inspect_geometry", **body)
        topology = self.ok(client, "inspect_topology", **body)
        section = self.ok(
            client, "slice_geometry", normal=[0, 0, 1], distance=thickness / 2, **body
        )
        for facts in (geometry, topology, section):
            self.assertEqual(facts["frame"], "global")
            self.assertEqual(facts["state_token"], geometry["state_token"])

        self.assertTrue(geometry["isValid"])
        self.assertEqual(geometry["counts"]["Solids"], 1)
        wanted = {
            "XMin": -width / 2,
            "XMax": width / 2,
            "YMin": -height / 2,
            "YMax": height / 2,
            "ZMin": 0,
            "ZMax": thickness,
            "XLength": width,
            "YLength": height,
            "ZLength": thickness,
        }
        for key, value in wanted.items():
            self.assertAlmostEqual(geometry["BoundBox"][key], value, delta=1e-6, msg=key)
        self.assertAlmostEqual(geometry["Volume"], _plate_volume(size, diameter), delta=1e-2)

        (hole,) = topology["cylindrical_features"]
        self.assertEqual(hole["classification"], "hole", hole)
        self.assertAlmostEqual(hole["radius"], diameter / 2, delta=1e-6)
        for actual, value in zip(hole["center"], (0, 0, thickness / 2), strict=True):
            self.assertAlmostEqual(actual, value, delta=1e-6)

        loops = {loop["classification"]: loop for loop in section["loops"]}
        self.assertEqual(len(section["loops"]), 2, section["loops"])
        self.assertEqual(set(loops), {"outer", "inner"})
        for name, x, y, perimeter in (
            ("outer", width / 2, height / 2, 2 * (width + height)),
            ("inner", diameter / 2, diameter / 2, math.pi * diameter),
        ):
            self.assertTrue(loops[name]["closed"])
            self.assertAlmostEqual(loops[name]["perimeter"], perimeter, delta=1e-5)
            box = loops[name]["bbox_2d"]
            for key, value in (("u_min", -x), ("u_max", x), ("v_min", -y), ("v_max", y)):
                self.assertAlmostEqual(box[key], value, delta=1e-5, msg=f"{name} {key}")
        return geometry, topology, section

    def assert_plate(self, plate, size, diameter):
        """Check the live document and what both clients see of it."""
        shape = self.assert_live_plate(plate, size, diameter)
        sight = self.inspect_plate(self.a, plate, size, diameter)
        self.assertEqual(self.inspect_plate(self.b, plate, size, diameter), sight)

        geometry, _, section = sight
        self.assertAlmostEqual(geometry["Volume"], shape.Volume, delta=1e-6)
        wires = shape.copy().slice(FreeCAD.Vector(0, 0, 1), size[2] / 2)
        for live, told in zip(
            sorted(wire.Length for wire in wires),
            sorted(loop["perimeter"] for loop in section["loops"]),
            strict=True,
        ):
            self.assertAlmostEqual(told, live, delta=1e-6)
        return sight

    # -- visual sight --

    def captures(self, client, tool, /, **arguments):
        """Return ``[(facts, picture)]`` of a capture, which holds images and text only."""
        width, height = _PICTURE_SIZE
        result = client.call(tool, width=width, height=height, **arguments)
        self.assertFalse(result["isError"], f"{tool}: {result['content']}")
        self.assertNotIn("structuredContent", result)
        content = result["content"]
        if tool == "capture_multiview":
            order = ["text", "image"] * (len(content) // 2)
        else:
            order = ["image", "text"]
        self.assertEqual([block["type"] for block in content], order)
        texts = [block["text"] for block in content if block["type"] == "text"]
        images = [block for block in content if block["type"] == "image"]
        pictures = []
        for text, image in zip(texts, images, strict=True):
            self.assertEqual(image["mimeType"], "image/png")
            self.assertNotIn(image["data"][:64], text)
            self.assertNotIn("iVBOR", text)
            picture = view_tests._Picture(base64.b64decode(image["data"], validate=True))
            self.assertEqual((picture.width, picture.height), _PICTURE_SIZE)
            pictures.append((json.loads(text), picture))
        return pictures

    def look(self, client, plate, hole):
        """Take every kind of picture of the revised plate and compare it with ``hole``."""
        document = {"document": plate.document}
        pictures = self.captures(client, "capture_multiview", **document)
        views = {facts["view"]: (facts, picture) for facts, picture in pictures}
        self.assertEqual(list(views), ["isometric", "front", "top", "right"])
        for name, (_, picture) in views.items():
            self.assertGreater(_bounds(picture, _is_blue)[4], 500, name)

        # From the top: the 50 x 35 plate, and the background through its 8 mm hole.
        facts, top = views["top"]
        scale = facts["mm_per_pixel"]
        left, upper, right, lower, _ = _bounds(top, _is_blue)
        self.assertAlmostEqual((right - left) * scale, 50.0, delta=4 * scale)
        self.assertAlmostEqual((lower - upper) * scale, 35.0, delta=4 * scale)
        inside = (left + 3, upper + 3, right - 3, lower - 3)
        through = _bounds(top, lambda rgb: rgb == _WHITE, inside)
        hole_x = (through[0] + through[2]) / 2
        hole_y = (through[1] + through[3]) / 2
        for extent in (through[2] - through[0], through[3] - through[1]):
            self.assertAlmostEqual(extent * scale, 2 * hole["radius"], delta=4 * scale)

        # Cutting away y < 0 leaves the upper half of the same picture.
        ((cut, section),) = self.captures(
            client,
            "capture_section_view",
            view="top",
            point=[0, 0, 0],
            normal=[0, -1, 0],
            **document,
        )
        self.assertAlmostEqual(cut["mm_per_pixel"], scale, delta=1e-6)
        self.assertNotEqual(section._bytes, top._bytes)
        half = _bounds(section, _is_blue)
        self.assertAlmostEqual(half[1], upper, delta=1)
        self.assertAlmostEqual((half[2] - half[0]) * scale, 50.0, delta=4 * scale)
        self.assertAlmostEqual((half[3] - half[1]) * scale, 17.5, delta=4 * scale)

        target = {
            "object_path": plate.body,
            "subelements": [hole["face"]],
            "state_token": hole["state_token"],
        }
        ((callout, annotated),) = self.captures(
            client, "capture_annotated_view", view="top", targets=[target], **document
        )
        (label,) = callout["labels"]
        self.assertEqual(label["object_path"], plate.body)
        self.assertEqual(label["subelement"], hole["face"])
        for actual, value in zip(label["world_point_mm"], hole["center"], strict=True):
            self.assertAlmostEqual(actual, value, delta=1e-6)
        self.assertAlmostEqual(callout["mm_per_pixel"], scale, delta=1e-3 * scale)
        self.assertTrue(label["in_image"])
        x, y = label["pixel_xy"]
        self.assertAlmostEqual(x, hole_x, delta=1.5)
        self.assertAlmostEqual(y, hole_y, delta=1.5)
        self.assertEqual(top.rgb(int(x), int(y)), _WHITE)
        self.assertEqual(annotated.rgb(int(x), int(y)), overlay_tests._PIN)

    def check_visual_sight(self, plate, topology):
        document = FreeCAD.getDocument(plate.document)
        document.getObject(plate.pocket).ViewObject.ShapeAppearance = (
            view_tests._matte(view_tests._BLUE),
        )
        view = tools_view.resolve_document_3d_view(document.Name).view
        animation = view.isAnimationEnabled()
        view.setAnimationEnabled(False)
        view.viewIsometric()
        view.fitAll()
        view.setAnimationEnabled(animation)
        view_tests._process_events()
        gui_document = FreeCADGui.getDocument(document.Name)
        gui_document.Modified = False
        camera = tools_view.snapshot_camera(view)
        leftovers = overlay_tests._capture_directories()

        (feature,) = topology["cylindrical_features"]
        hole = {**feature, "state_token": topology["state_token"]}
        for client in (self.a, self.b):
            with self.subTest(client=type(client).__name__):
                self.look(client, plate, hole)

                restored = tools_view.snapshot_camera(view)
                self.assertEqual(restored.camera_type, camera.camera_type)
                self.assertEqual(restored.viewport_mapping, camera.viewport_mapping)
                # Not the clipping distances: every repaint on screen sets them anew.
                for name in ("position", "orientation"):
                    pairs = zip(getattr(restored, name), getattr(camera, name), strict=True)
                    for actual, value in pairs:
                        self.assertAlmostEqual(actual, value, places=4, msg=name)
                for name in ("height", "focal_distance", "aspect_ratio"):
                    self.assertAlmostEqual(
                        getattr(restored, name), getattr(camera, name), places=4, msg=name
                    )
                self.assertFalse(view.hasClippingPlane())
                self.assertFalse(gui_document.Modified)
                self.assertEqual(overlay_tests._capture_directories(), leftovers)

    # -- tests --

    def test_1_preferences_apply_serves_two_clients(self):
        auth_store = self.manager.auth_store
        self.assertEqual(self.startup_state, lifecycle.STATE_STOPPED)
        self.assertFalse(self.startup_settings)
        self.assertFalse(self.startup_runtime)
        port = preferences_tests._free_port()
        self.assertTrue(config.MIN_PORT <= port <= config.MAX_PORT, port)

        def body(page):
            self.assertFalse(page.enabled.isChecked())
            self.assertEqual(self.manager.status()["state"], lifecycle.STATE_STOPPED)
            page.workspace.setText(self.workspace)
            page.apply(True, port)
            self.assertEqual(page.status, f"Running on http://127.0.0.1:{port}/mcp")

        preferences_tests.TestMcpPreferencesGui.in_preferences(self, body)
        settings = config.load_settings()
        self.assertEqual(
            (settings.enabled, settings.port, settings.allowed_workspace),
            (True, port, self.workspace),
        )
        self.assertEqual(self.manager.status()["port"], port)

        token = auth_store.get_or_create_token()
        for path in (auth_store.auth_file_path(), auth_store.runtime_file_path()):
            self.assertTrue(
                os.path.samefile(os.path.dirname(path), FreeCAD.getUserAppDataDir()), path
            )
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600, path)
        with open(FreeCAD.ConfigGet("UserParameter"), "rb") as stream:
            user_config = stream.read()
        self.assertIn(str(port).encode(), user_config)
        self.assertNotIn(token.encode(), user_config)

        a = _HttpClient(port, token)
        b = self.stdio_client()
        start = threading.Barrier(2)

        def session_a():
            start.wait(_TIMEOUT)
            return (
                a.exchange("server/discover"),
                a.exchange("tools/list"),
                a.exchange("tools/call", _FORBIDDEN_CALL),
            )

        def session_b():
            start.wait(_TIMEOUT)
            return (
                b.initialize(),
                b.exchange("tools/list"),
                b.exchange("tools/call", _FORBIDDEN_CALL),
            )

        (discovered, listed_a, refused_a), (initialized, listed_b, refused_b) = _concurrently(
            session_a, session_b
        )
        self.assertEqual(discovered["result"]["supportedVersions"], [_VERSION, _LEGACY])
        self.assertEqual(initialized["result"]["protocolVersion"], _LEGACY)
        tools = listed_a["result"]["tools"]
        self.assertEqual(listed_b["result"]["tools"], tools)
        names = {tool["name"] for tool in tools}
        self.assertLessEqual(
            {"create_document", "inspect_geometry", "capture_multiview", "capture_section_view"},
            names,
        )
        self.assertNotIn("execute_python", names)
        for reply in (refused_a, refused_b):
            self.assertEqual(reply["error"]["code"], protocol.INVALID_PARAMS, reply)

        code, unread, errors = _on_worker(b.close)
        self.assertEqual((code, unread), (0, b""), errors)
        self.assertNotIn(token, errors)

    def test_2_parametric_plate_lifecycle(self):
        self.connect()
        a, b = self.a, self.b
        plate = self.build_plate("McpPlate")
        document = FreeCAD.getDocument(plate.document)
        body = {"document": plate.document, "object_path": plate.body}

        before = _document_state(document, plate.body)
        self.assertEqual(before["booked"], 0)
        for client in (a, b):
            error = self.refused(
                client,
                "STALE_REFERENCE",
                "inspect_geometry",
                state_token=plate.token_before_hole,
                **body,
            )
            self.assertEqual(error["details"]["object_path"], plate.body)
            self.refused(
                client,
                "STALE_REFERENCE",
                "partdesign_chamfer",
                document=plate.document,
                body=plate.body,
                references=[f"{plate.body}:Edge1"],
                state_token=plate.token_before_hole,
                size=0.5,
            )
        self.assertEqual(_document_state(document, plate.body), before)

        self.assert_plate(plate, (40, 30, 8), 6)

        undo_count = document.UndoCount
        for client, sketch, name, value in (
            (a, plate.outline, "Width", 50),
            (b, plate.outline, "Height", 35),
        ):
            self.ok(
                client,
                "sketch_modify_constraint",
                document=plate.document,
                sketch=sketch,
                name=name,
                value=value,
            )
        self.ok(
            a,
            "set_object_properties",
            document=plate.document,
            object=plate.pad,
            properties={"Length": 10},
        )
        self.ok(
            b,
            "sketch_modify_constraint",
            document=plate.document,
            sketch=plate.circle,
            name="HoleDiameter",
            value=8,
        )
        self.ok(a, "recompute_document", document=plate.document)
        self.assertEqual(document.UndoCount, undo_count + 4)
        self.assert_plate(plate, (50, 35, 10), 8)

        for client in (a, b, a, b):
            self.ok(client, "undo", document=plate.document, of_others=True)
        self.assertEqual(document.RedoCount, 4)
        self.assert_plate(plate, (40, 30, 8), 6)
        before = _document_state(document, plate.body)
        self.refused(
            a,
            "REDO_HISTORY_PRESENT",
            "sketch_modify_constraint",
            document=plate.document,
            sketch=plate.outline,
            name="Width",
            value=45,
        )
        self.assertEqual(document.RedoCount, 4)
        self.assertEqual(_document_state(document, plate.body), before)
        for client in (b, a, b, a):
            self.ok(client, "redo", document=plate.document, of_others=True)
        self.assertEqual(document.RedoCount, 0)
        _, topology, _ = self.assert_plate(plate, (50, 35, 10), 8)

        self.check_visual_sight(plate, topology)
        self.save_and_reopen(plate)

    def save_and_reopen(self, plate):
        """Save inside the workspace, be refused outside it, and read the file back."""
        a, b = self.a, self.b

        def tree(name):
            listed = self.ok(a, "get_document_tree", document=name)["objects"]
            for entry in listed:
                self.assertIsNone(entry["error"], entry)
            return [
                (entry["name"], entry["type"], entry["parent"], entry.get("tip"))
                for entry in listed
            ]

        features = tree(plate.document)
        types = {name: type_id for name, type_id, _, _ in features}
        self.assertEqual(
            [types[n] for n in (plate.body, plate.outline, plate.pad, plate.circle, plate.pocket)],
            [
                "PartDesign::Body",
                "Sketcher::SketchObject",
                "PartDesign::Pad",
                "Sketcher::SketchObject",
                "PartDesign::Pocket",
            ],
        )

        path = os.path.join(self.workspace, "plate.FCStd")
        saved = self.ok(a, "save_document", document=plate.document, path="plate.FCStd")
        self.assertEqual(saved["saved_to"], path)
        document = FreeCAD.getDocument(plate.document)
        with open(path, "rb") as stream:
            content = stream.read()
        before = (document.FileName, document.Label, _document_state(document, plate.body))
        for client, target in (
            (a, os.path.join(self.outside, "escape.FCStd")),
            (b, "../escape.FCStd"),
        ):
            self.refused(
                client,
                "PATH_OUTSIDE_WORKSPACE",
                "save_document",
                document=plate.document,
                path=target,
            )
        self.assertEqual(os.listdir(self.outside), [])
        self.assertEqual(sorted(os.listdir(self.root)), ["outside", "workspace"])
        self.assertEqual(os.listdir(self.workspace), ["plate.FCStd"])
        with open(path, "rb") as stream:
            self.assertEqual(stream.read(), content)
        after = (document.FileName, document.Label, _document_state(document, plate.body))
        self.assertEqual(after, before)
        self.assertFalse(FreeCADGui.getDocument(plate.document).Modified)

        self.ok(b, "close_document", document=plate.document)
        self.assertNotIn(plate.document, FreeCAD.listDocuments())
        opened = self.ok(a, "open_document", path="plate.FCStd")
        self.assertEqual(opened["invalid_objects"], {})
        reopened = _Plate(**{**vars(plate), "document": opened["name"]})
        self.assertEqual(tree(reopened.document), features)
        for client, sketch, values in (
            (a, reopened.outline, {"Width": 50, "Height": 35}),
            (b, reopened.circle, {"HoleDiameter": 8}),
        ):
            report = self.ok(client, "get_sketch_info", document=reopened.document, sketch=sketch)
            self.assertEqual(report["dof"], 0, report)
            named = {item["name"]: item["value"] for item in report["constraints"] if item["name"]}
            self.assertEqual(set(named), set(values))
            for name, value in values.items():
                self.assertAlmostEqual(named[name], value, delta=1e-6, msg=name)
        pad = FreeCAD.getDocument(reopened.document).getObject(reopened.pad)
        self.assertAlmostEqual(pad.Length.Value, 10, delta=1e-9)
        self.assert_plate(reopened, (50, 35, 10), 8)

    def test_3_failed_fillet_is_rolled_back(self):
        self.connect()
        a, b = self.a, self.b
        plate = self.build_plate("McpRollback")
        document = FreeCAD.getDocument(plate.document)
        body = {"document": plate.document, "object_path": plate.body}
        edges = self.ok(a, "inspect_subelements", kind="edge", limit=500, **body)
        # The upright edge at the corner x = 20, y = 15.
        (edge,) = [
            item["index_name"]
            for item in edges["items"]
            if item["curve_type"] == "Line"
            and all(
                abs(point[0] - 20) < 1e-6 and abs(point[1] - 15) < 1e-6
                for point in item["endpoints"]
            )
        ]
        dressup = {
            "document": plate.document,
            "body": plate.body,
            "references": [f"{plate.body}:{edge}"],
        }

        before = _document_state(document, plate.body)
        result = a.call(
            "partdesign_fillet", state_token=edges["state_token"], radius=100, **dressup
        )
        self.assertTrue(result["isError"], result["content"])
        error = result["structuredContent"]["error"]
        self.assertIn(
            error["code"],
            (
                "RECOMPUTE_FAILED",
                "INVALID_SHAPE",
                "EMPTY_SHAPE",
                "MULTIPLE_SOLIDS",
                "MUTATION_FAILED",
            ),
            error,
        )
        self.assertTrue(error["details"]["rolled_back"], error)
        self.assertEqual(_document_state(document, plate.body), before)
        self.assertFalse(
            [obj.Name for obj in document.Objects if obj.TypeId == "PartDesign::Fillet"]
        )
        volume = _plate_volume((40, 30, 8), 6)
        self.assertAlmostEqual(before["volume"], volume, delta=1e-2)

        token = self.ok(b, "inspect_geometry", **body)["state_token"]
        chamfer = self.ok(b, "partdesign_chamfer", state_token=token, size=0.5, **dressup)
        self.assertTrue(chamfer["is_valid"])
        self.assertEqual(chamfer["solid_count"], 1)
        # A prism of 0.5 * 0.5 / 2 along the 8 mm edge.
        self.assertAlmostEqual(chamfer["volume"], volume - 1.0, delta=1e-2)
        shape = document.getObject(plate.body).Shape
        self.assertEqual(len(shape.Solids), 1)
        self.assertTrue(shape.isValid())
        self.assertAlmostEqual(shape.Volume, volume - 1.0, delta=1e-2)

    def test_4_token_rotation_and_shutdown(self):
        port = self.serve()
        auth_store = self.manager.auth_store
        old = auth_store.get_or_create_token()
        cached = _HttpClient(port, old)
        self.assertEqual(_on_worker(cached.post, "server/discover")[0], 200)

        new = self.manager.rotate_token()
        self.assertNotEqual(new, old)
        self.assertEqual(_on_worker(cached.post, "server/discover")[0], 401)
        self.assertEqual(_on_worker(cached.post, "tools/list")[0], 401)
        fresh = _HttpClient(port, new)
        self.assertTrue(fresh.request("tools/list")["result"]["tools"])

        with open(auth_store.runtime_file_path(), encoding="utf-8") as stream:
            self.assertEqual(json.load(stream)["pid"], os.getpid())
        self.manager.stop()
        self.assertEqual(self.manager.status()["state"], lifecycle.STATE_STOPPED)
        self.assertFalse(os.path.exists(auth_store.runtime_file_path()))
        with self.assertRaises(ConnectionRefusedError):
            _on_worker(fresh.post, "server/discover")

    if os.environ.get("FREECAD_MCP_CLAUDE_PROBE") == "1":

        # No docstring and no output: unittest writes the name and "ok" on one line.
        def test_claude_cli_desktop_interop(self):
            claude = shutil.which("claude")
            self.assertIsNotNone(claude, "claude is not on PATH")
            self.serve()
            url = self.manager.status()["url"]
            token = self.manager.auth_store.get_or_create_token()
            # The protocol trace of the server, kept instead of being logged.
            trace = []
            server = self.manager._server
            self.addCleanup(setattr, server, "log", server.log)
            server.log = trace.append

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
                    FREECAD_MCP_PROBE_TOKEN=token,
                )

                def run(*arguments):
                    command = functools.partial(
                        subprocess.run,
                        [claude, *arguments],
                        cwd=directory,
                        env=environment,
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        text=True,
                        timeout=_CLI_TIMEOUT,
                    )
                    return _on_worker(command, timeout_sec=_CLI_TIMEOUT + 10)

                version = run("--version").stdout.strip()
                added = run(
                    "mcp",
                    "add",
                    "--transport",
                    "http",
                    "freecad-desktop",
                    url,
                    "-H",
                    "Authorization: Bearer ${FREECAD_MCP_PROBE_TOKEN}",
                )
                listed = run("mcp", "list") if added.returncode == 0 else added

            detail = "\n".join(
                [f"claude {version}", added.stderr, listed.stdout, listed.stderr, *trace]
            ).replace(token, "<redacted>")
            self.assertEqual(added.returncode, 0, detail)
            lines = [x for x in listed.stdout.splitlines() if x.startswith("freecad-desktop:")]
            self.assertEqual(len(lines), 1, detail)
            self.assertIn("Connected", lines[0], detail)
            self.assertIn(f"{_VERSION} request: server/discover", trace, detail)
            self.assertNotIn(f"{_LEGACY} request: initialize", trace, detail)


def run_and_exit(report_path: str | None = None, module: str = __name__) -> None:
    """Run the tests of ``module``, write the report and quit FreeCAD.

    The report goes to ``report_path``, or else to the file that
    ``FREECAD_MCP_TEST_REPORT`` names. Call this once, from the event loop.
    Qt is asked for exit code 0 only after a passed run, but the FreeCAD process
    does not pass that code on: read the report.
    """
    exit_code = 1
    try:
        path = report_path or os.environ["FREECAD_MCP_TEST_REPORT"]
        output = io.StringIO()
        suite = unittest.defaultTestLoader.loadTestsFromModule(sys.modules[module])
        result = unittest.TextTestRunner(stream=output, verbosity=2).run(suite)
        partial = f"{path}.tmp"
        with open(partial, "w", encoding="utf-8") as stream:
            stream.write(output.getvalue())
            stream.flush()
        os.replace(partial, path)
        if result.wasSuccessful():
            exit_code = 0
    finally:
        # Also after a failure above: FreeCAD must never stay open.
        QtCore.QCoreApplication.exit(exit_code)
