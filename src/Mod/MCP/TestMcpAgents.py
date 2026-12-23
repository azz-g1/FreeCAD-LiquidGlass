# SPDX-License-Identifier: LGPL-2.1-or-later

"""Tests of several AI agents that work in one FreeCAD."""

import json
import time
import unittest
from unittest import mock

import FreeCAD

from mcpserver import agents, client_snippets, protocol, tools_document
from TestMcpDocument import _ToolTestCase
from TestMcpTransport import StdioBridgeTests, _echo, _initialize, _request, _ServerTestCase


def _clear_team(test):
    agents.team.clear()
    test.addCleanup(agents.team.clear)


class TeamTests(unittest.TestCase):
    def setUp(self):
        self.team = agents.Team()

    def names(self):
        return [agent.name for agent in self.team.present()]

    def test_known_clients_have_names_and_colors(self):
        expected = {
            "claude-code": "Claude",
            "codex-mcp-client": "Codex",
            "Antigravity": "Antigravity",
            "agy": "Antigravity",
            "opencode": "OpenCode",
            "My Client/2 <b>": "My client 2 b",
            "": "Client",
            None: "Client",
        }
        colors = set()
        for given, name in expected.items():
            agent = self.team.arrive(agents.make_id(given))
            self.assertEqual(agent.kind, name)
            colors.add((agent.kind, agent.color))
        self.assertEqual(len({color for kind, color in colors if kind != "Client"}), 5)

    def test_only_ids_of_the_right_form_count(self):
        good = agents.make_id("claude-code")
        self.assertEqual(agents.valid_id(good), good)
        self.assertEqual(agents.valid_id(agents.make_id("x" * 500)) is None, False)
        for bad in (None, 3, "", "claude", "claude.", "a b.12", "Claude.12", "x.1\n", "a" * 99 + ".1"):
            self.assertIsNone(agents.valid_id(bad), bad)
        self.assertEqual(agents.shared_id("Codex"), "codex.0")
        self.assertIsNone(agents.shared_id(" "))
        self.assertIsNone(agents.shared_id(7))

    def test_agents_of_one_kind_are_numbered(self):
        first, second = agents.make_id("claude"), agents.make_id("claude")
        self.team.arrive(first)
        self.team.arrive(second)
        self.team.arrive(first)
        self.assertEqual(self.names(), ["Claude", "Claude 2"])
        self.team.leave(first)
        self.assertEqual(self.names(), ["Claude 2"])
        self.team.arrive(agents.make_id("claude"))
        self.assertEqual(self.names(), ["Claude 2", "Claude"])

    def test_a_silent_agent_gives_its_number_away(self):
        old, new = agents.make_id("codex"), agents.make_id("codex")
        self.team.arrive(old)
        now = time.monotonic()
        with mock.patch.object(time, "monotonic", lambda: now + agents.PRESENT_SECONDS + 1):
            self.assertEqual(self.names(), [])
            self.assertEqual(self.team.arrive(new).name, "Codex")
            self.assertEqual(self.team.arrive(old).name, "Codex 2")

    def test_the_number_of_agents_is_limited(self):
        for _ in range(200):
            self.team.arrive(agents.make_id("claude"))
        self.assertLessEqual(len(self.team.present()), 64)

    def test_changes_are_told_to_the_others_once(self):
        claude = self.team.arrive(agents.make_id("claude"))
        codex = self.team.arrive(agents.make_id("codex"))
        self.team.record(claude, "Doc", "partdesign_pad", {"Pad", "Body"})
        self.assertIsNone(self.team.news(claude))
        self.assertEqual(
            self.team.news(codex),
            {
                "changes": [
                    {
                        "agent": "Claude",
                        "document": "Doc",
                        "tool": "partdesign_pad",
                        "objects": ["Body", "Pad"],
                    }
                ]
            },
        )
        self.assertIsNone(self.team.news(codex))
        # Someone who comes later starts with reading the document.
        self.assertIsNone(self.team.news(self.team.arrive(agents.make_id("agy"))))

        for number in range(50):
            self.team.record(claude, "Doc", "import", {f"Part{n}" for n in range(30)})
        news = self.team.news(codex)
        self.assertEqual(len(news["changes"]) + news["earlier_changes"], 50)
        self.assertLessEqual(len(news["changes"]), 20)
        self.assertEqual(news["changes"][0]["more_objects"], 20)

    def test_a_client_that_runs_once_per_task_misses_nothing(self):
        claude = self.team.arrive(agents.make_id("claude"))
        first = agents.make_id("codex")
        self.team.arrive(first)
        self.team.leave(first)
        self.team.record(claude, "Doc", "create_body", {"Body"})
        again = self.team.arrive(agents.make_id("codex"))
        self.assertEqual(again.name, "Codex")
        self.assertEqual(self.team.news(again)["changes"][0]["tool"], "create_body")


class AgentTransportTests(_ServerTestCase):
    def setUp(self):
        super().setUp()
        _clear_team(self)

    def names(self):
        return [agent.name for agent in agents.team.present()]

    def test_a_session_only_tells_who_asks(self):
        message = _initialize()
        message["params"]["clientInfo"]["name"] = "claude-code"
        _, headers, _ = self.send(message)
        session = headers["Mcp-Session-Id"]
        self.assertRegex(session, r"^claude-code\.[0-9a-f]{16}$")
        self.assertEqual(self.names(), ["Claude"])

        sent = {"Mcp-Session-Id": session}
        with mock.patch.object(
            self.engine, "handle", side_effect=self.engine.handle
        ) as handle:
            status, headers, _ = self.send(_echo(), headers=sent)
        self.assertEqual((status, headers["Mcp-Session-Id"]), (200, None))
        self.assertEqual(handle.call_args.args[1].agent_id, session)

        # An unknown or broken one is no reason to refuse, nor does it give access.
        for other in ("codex.12ab", "nonsense", ""):
            self.assertEqual(self.send(_echo(), headers={"Mcp-Session-Id": other})[0], 200)
        self.assertEqual(self.names(), ["Claude", "Codex"])
        self.assertEqual(self.send(_echo(), headers=sent, token="wrong")[0], 401)
        self.assertEqual(self.send(method="DELETE", headers=sent, token="wrong")[0], 401)

        self.assertEqual(self.send(method="DELETE", headers=sent)[0], 200)
        self.assertEqual(self.names(), ["Codex"])
        self.assertEqual(self.send(method="DELETE")[0], 405)

    def test_a_stateless_request_names_its_client(self):
        version = protocol.STATELESS_PROTOCOL_VERSION
        meta = {
            protocol.META_PROTOCOL_VERSION: version,
            protocol.META_CLIENT_CAPABILITIES: {},
            protocol.META_CLIENT_INFO: {"name": "codex", "version": "1"},
        }
        headers = {"MCP-Protocol-Version": version, "Mcp-Method": "tools/list"}
        for number in range(2):
            message = _request("tools/list", number, {"_meta": meta})
            status, reply, body = self.send(message, headers=headers)
            self.assertEqual((status, reply["Mcp-Session-Id"]), (200, None), body)
        self.assertEqual(self.names(), ["Codex"])


class AgentBridgeTests(StdioBridgeTests):
    """The bridge says who its client is. Also runs the other bridge tests with a name."""

    def setUp(self):
        super().setUp()
        _clear_team(self)

    def bridge(self, arguments=None, environment=None, name=("--client", "Antigravity")):
        if arguments is None:
            arguments = [
                "--auth-file",
                self.store.auth_file_path(),
                "--runtime-file",
                self.store.runtime_file_path(),
            ]
        return super().bridge([*arguments, *name], environment)

    def test_bridges_are_told_apart_and_say_goodbye(self):
        named, first, second = self.bridge(), self.bridge(name=()), self.bridge(name=())
        message = _initialize()
        message["params"]["clientInfo"]["name"] = "claude-code"
        for bridge in (named, first, second):
            self.assertIn("result", bridge.call(message))
            self.assertIn("result", bridge.call(_echo(2)))
        names = [agent.name for agent in agents.team.present()]
        self.assertEqual(names, ["Antigravity", "Claude", "Claude 2"])
        for bridge in (named, first):
            code, _, errors = bridge.close()
            self.assertEqual((code, errors), (0, ""))
        self.assertEqual([agent.name for agent in agents.team.present()], ["Claude 2"])
        # Without a server there is nobody to say goodbye to.
        self.server.stop()
        self.assertEqual(second.close()[0], 0)


class SnippetTests(unittest.TestCase):
    def test_every_agent_is_named(self):
        store = mock.Mock()
        store.auth_file_path.return_value = "/a/mcp_auth.json"
        store.runtime_file_path.return_value = "/a/mcp_runtime.json"
        snippet = client_snippets.client_snippet(client_snippets.TEAM, store, 47110)
        self.assertEqual(
            [(words[0], *words[-2:]) for words in snippet.commands],
            [
                ("claude", "--client", "Claude"),
                ("codex", "--client", "Codex"),
                ("agy", "--client", "Antigravity"),
            ],
        )
        self.assertEqual(len(snippet.text.splitlines()), 3)


class SharedDocumentTests(_ToolTestCase):
    def setUp(self):
        super().setUp()
        _clear_team(self)
        self.claude = agents.make_id("claude")
        self.codex = agents.make_id("codex")
        for agent in (self.claude, self.codex):
            agents.team.arrive(agent)

    def ask(self, agent, tool, **arguments):
        """Return ``(is error, content)`` of a call that ``agent`` makes."""
        context = protocol.RequestContext(
            token="",
            token_version=0,
            method="tools/call",
            tool_name=tool,
            mutates=False,
            target_doc_name=None,
            deadline=time.monotonic() + 60,
            protocol_version="",
            agent_id=agent,
        )
        params = {"name": tool, "arguments": arguments}
        reply = self.engine.handle(_request("tools/call", 1, params), context)["result"]
        return reply["isError"], reply["structuredContent"]

    def made(self, agent, tool, **arguments):
        failed, content = self.ask(agent, tool, **arguments)
        self.assertFalse(failed, json.dumps(content))
        return content

    def document(self):
        name = self.made(self.claude, "create_document", name="Shared")["name"]
        document = FreeCAD.getDocument(name)
        document.UndoMode = 1
        document.openTransaction("by the user")
        document.addObject("Part::Box", "Box")
        document.commitTransaction()
        document.recompute()
        return document

    def set_length(self, agent, value, **arguments):
        return self.made(
            agent, "set_expression", object="Box", property="Length", expression=value, **arguments
        )

    def test_the_others_are_told(self):
        document = self.document()
        news = self.made(self.codex, "list_documents")["work_of_others"]
        self.assertEqual(news["changes"][0]["tool"], "create_document")
        self.assertNotIn("work_of_others", self.set_length(self.claude, "20 mm"))
        news = self.made(self.codex, "list_documents")["work_of_others"]["changes"]
        self.assertEqual(
            news,
            [
                {
                    "agent": "Claude",
                    "document": document.Name,
                    "tool": "set_expression",
                    "objects": ["Box"],
                }
            ],
        )
        self.assertNotIn("work_of_others", self.made(self.codex, "list_documents"))

    def test_nobody_undoes_the_step_of_another_agent(self):
        document = self.document()
        self.set_length(self.claude, "20 mm")
        self.assertEqual(document.UndoNames[0], "MCP Claude: set_expression")
        failed, content = self.ask(self.codex, "undo")
        self.assertTrue(failed)
        self.assertIn("STEP_OF_ANOTHER_AGENT", json.dumps(content))
        self.assertEqual(document.Box.Length.Value, 20)

        self.made(self.claude, "undo")
        self.assertTrue(self.ask(self.codex, "redo")[0])
        self.made(self.claude, "redo")
        self.made(self.codex, "undo", of_others=True)
        self.assertEqual(document.Box.Length.Value, 10)
        # The steps of the user are open to all, as before.
        self.made(self.codex, "undo")
        self.assertEqual(document.Objects, [])

    def test_a_new_document_does_not_lead_the_others_astray(self):
        shared = self.document()
        other = self.made(self.codex, "create_document", name="Other")["name"]
        self.assertEqual(FreeCAD.ActiveDocument.Name, other)
        self.assertEqual(self.set_length(self.claude, "30 mm")["document"], shared.Name)
        self.assertEqual(shared.Box.Length.Value, 30)
        # One agent alone follows the user.
        agents.team.leave(self.codex)
        failed, content = self.ask(
            self.claude, "set_expression", object="Box", property="Length", expression="5 mm"
        )
        self.assertTrue(failed)
        self.assertIn(other, json.dumps(content))

    def test_the_status_names_the_team(self):
        status = self.made(self.codex, "get_server_status")
        self.assertEqual(
            status["agents"],
            [
                {"name": "Claude", "you": False, "doing": None},
                {"name": "Codex", "you": True, "doing": "get_server_status"},
            ],
        )


# Only the bridge tests with a name belong here, not the imported ones.
del StdioBridgeTests
