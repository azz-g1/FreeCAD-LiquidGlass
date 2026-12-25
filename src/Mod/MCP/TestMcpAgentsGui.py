# SPDX-License-Identifier: LGPL-2.1-or-later

"""GUI tests of several AI agents that build at the same time.

Run them like ``TestMcpLiveGui``, with the main window in view.
"""

import tempfile
import threading
import unittest

import FreeCAD
import FreeCADGui
from PySide6 import QtCore, QtWidgets

import TestMcpIntegrationGui
from mcpserver import agents, client_snippets, config, lifecycle, live, status_indicator
from TestMcpIntegrationGui import _concurrently, _StdioClient

_NAMES = ("claude-code", "codex-mcp-client", "antigravity")


class _Agent(_StdioClient):
    """A client of the packaged bridge that gives itself a name."""

    def __init__(self, auth_store, name):
        super().__init__(auth_store)
        self._name = name

    def exchange(self, method, params=None):
        if method == "initialize":
            params = {**params, "clientInfo": {"name": self._name, "version": "1"}}
        return super().exchange(method, params)

    def do(self, tool, **arguments):
        """Call a tool and return its content. Blocks."""
        result = self.exchange("tools/call", {"name": tool, "arguments": arguments})["result"]
        if result["isError"]:
            raise AssertionError(f"{self._name}, {tool}: {result['structuredContent']}")
        return result["structuredContent"]


class TestMcpAgentsBuild(unittest.TestCase):
    def setUp(self):
        self.addCleanup(config.save_settings, config.load_settings())
        config.save_settings(config.Settings(live_step_msec=150))
        agents.team.clear()
        self.addCleanup(agents.team.clear)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.manager = lifecycle.MCPServerManager(
            config.AuthStore(temporary.name), log=lambda message: None
        )
        self.addCleanup(self.manager.stop)
        self.assertEqual(self.manager.start(0)["state"], "running")
        self.document = FreeCAD.newDocument("Team")
        self.document.UndoMode = 1
        self.addCleanup(FreeCAD.closeDocument, self.document.Name)
        self.clients = [_Agent(self.manager.auth_store, name) for name in _NAMES]
        for client in self.clients:
            self.addCleanup(client.process.kill)
        self.seen = []
        self.watch = QtCore.QTimer()
        self.watch.timeout.connect(self.look)
        self.watch.start(10)
        self.addCleanup(self.watch.stop)

    def look(self):
        shown = {}
        for pointer in live._pointers.values():
            if pointer.isVisible():
                shown[pointer.name()] = (pointer.pos().toTuple(), pointer.color.name())
        self.seen.append(shown)

    def build(self, client, number, start):
        """Make a plate with a hole beside those of the others. Blocks."""
        client.initialize()
        start.wait(60)
        name = f"Plate{number}"
        document = {"document": self.document.Name}
        body = client.do("create_body", name=f"Body{number}", **document)["body"]
        client.do("create_sketch", body=body, support="XY_Plane", name=name, **document)
        left = 50 * number
        client.do(
            "sketch_add_geometry",
            sketch=name,
            geometry=[
                {"type": "rectangle", "corner": [left, 0], "width": 40, "height": 20},
                {"type": "circle", "center": [left + 20, 10], "radius": 5},
            ],
            **document,
        )
        client.do("partdesign_pad", sketch=name, length=10 + 5 * number, **document)
        return client.do("get_server_status")

    def test_three_agents_build_together(self):
        start = threading.Barrier(3)
        results = _concurrently(
            *(
                lambda client=client, number=number: self.build(client, number, start)
                for number, client in enumerate(self.clients)
            )
        )
        for number in range(3):
            volume = self.document.getObject(f"Body{number}").Shape.Volume
            self.assertAlmostEqual(
                volume, (10 + 5 * number) * (800 - 25 * 3.141592653589793), places=4
            )
        self.assertIsNone(FreeCADGui.getDocument(self.document.Name).getInEdit())
        self.assertFalse(self.document.HasPendingTransaction)
        owners = [agents.step_owner(step) for step in self.document.UndoNames]
        self.assertEqual({name: owners.count(name) for name in set(owners)}, {
            "Claude": 4, "Codex": 4, "Antigravity": 4,
        })
        self.assertTrue(all(len(result["agents"]) == 3 for result in results), results)

        # Each had its own pointer, all of them were in view at once, and one moved
        # to its tool while another agent was at work.
        together = [shown for shown in self.seen if len(shown) == 3]
        self.assertTrue(together)
        self.assertEqual(set(together[-1]), {"Claude", "Codex", "Antigravity"})
        self.assertEqual(len({color for _, color in together[-1].values()}), 3)
        moved_together = 0
        for before, after in zip(self.seen, self.seen[1:]):
            both = before.keys() & after.keys()
            moved_together += sum(before[name][0] != after[name][0] for name in both) > 1
        self.assertGreater(moved_together, 0)

        # No caption hides another one.
        places = [
            pointer.bubble().toRect().translated(pointer.pos())
            for pointer in live._pointers.values()
            if pointer.isVisible()
        ]
        self.assertEqual(len(places), 3)
        for index, place in enumerate(places):
            self.assertFalse(any(place.intersects(other) for other in places[index + 1 :]))

        window = QtWidgets.QMainWindow()
        self.addCleanup(window.deleteLater)
        menu = status_indicator.install(window, self.manager).create_menu()
        texts = [action.text() for action in menu.actions()]
        self.assertEqual(set(texts[1:4]), {"Claude", "Codex", "Antigravity"})
        # Qt warns about a menu that belongs to the native title bar.
        self.assertIs(menu.parentWidget(), window)

        closed = _concurrently(*(client.close for client in self.clients))
        self.assertEqual([code for code, _, _ in closed], [0, 0, 0], closed)
        self.assertEqual(agents.team.present(), [])

    def test_the_bridge_exists_for_the_setup_of_all_three(self):
        snippet = client_snippets.client_snippet(
            client_snippets.TEAM, self.manager.auth_store, 47110
        )
        self.assertTrue(snippet.available)
        self.assertEqual(len(snippet.commands), 3)


def run_and_exit(report_path: str | None = None) -> None:
    """Run these tests, write the report and quit, as ``TestMcpIntegrationGui`` does."""
    TestMcpIntegrationGui.run_and_exit(report_path, __name__)
