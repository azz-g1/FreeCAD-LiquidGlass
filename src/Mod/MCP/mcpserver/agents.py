# SPDX-License-Identifier: LGPL-2.1-or-later

"""The AI agents that work in this FreeCAD at the same time.

Each connected client is one agent with a name, a number if there are several of its
kind, and a color for its pointer. Agents share the documents: what one of them changes
is told to the others with their next result.

Identity
    A client is known by an id ``<name>.<hex digits>``, which the server hands out as
    ``Mcp-Session-Id`` or ``stdio_bridge.py`` makes for its client. The id says who it
    is, so it stays valid when FreeCAD starts again. It grants nothing: access depends
    on the token alone. A client without an id is the one unnamed agent.

``Team`` may be used by any thread. ``working`` and ``current`` are for the main thread.
"""

import collections
import contextlib
import dataclasses
import itertools
import re
import secrets
import threading
import time

# An agent that asks for nothing this long is taken as gone. Its number is free then.
PRESENT_SECONDS = 180
_MAX_AGENTS = 64
_MAX_CHANGES = 200
# How much one result tells about the work of others.
_MAX_TOLD = 20
_MAX_OBJECTS = 10

_ID = re.compile(r"([a-z0-9]+(?:-[a-z0-9]+)*)\.([0-9a-f]{1,32})")
_MAX_ID = 80
_STEP = re.compile(r"MCP (.+): \w+")

UNNAMED = "AI"
_UNNAMED_COLOR = "#146ee6"
# part of the name that a client gives itself: (name shown to the user, color)
_KNOWN = {
    "claude": ("Claude", "#d97757"),
    "codex": ("Codex", "#0f9d76"),
    "antigravity": ("Antigravity", "#4f6df5"),
    "agy": ("Antigravity", "#4f6df5"),
    "gemini": ("Antigravity", "#4f6df5"),
    "opencode": ("OpenCode", "#8a56d8"),
}
_OTHER_COLORS = ("#c2417c", "#0e8fa8", "#a87310", "#5f7d1f")


@dataclasses.dataclass
class Agent:
    """One client, as the user and the other agents see it."""

    id: str | None
    kind: str
    color: str
    number: int = 1
    seen: float = 0.0
    told: int = 0  # the number of the last change it knows about
    tool: str | None = None  # what it is doing or waiting for
    document: str | None = None  # where it worked last

    @property
    def name(self) -> str:
        return self.kind if self.number == 1 else f"{self.kind} {self.number}"


def make_id(client_name: object) -> str:
    """Return a new id for a client that calls itself ``client_name``."""
    text = client_name if isinstance(client_name, str) else ""
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower())[:40].strip("-")
    return f"{slug or 'client'}.{secrets.token_hex(8)}"


def shared_id(client_name: object) -> str | None:
    """Return the id of all clients of that name, for requests that have no session."""
    if not isinstance(client_name, str) or not client_name.strip():
        return None
    return make_id(client_name).partition(".")[0] + ".0"


def valid_id(value: object) -> str | None:
    """Return ``value`` if it is an id, else None."""
    if isinstance(value, str) and len(value) <= _MAX_ID and _ID.fullmatch(value):
        return value
    return None


def _describe(agent_id: str | None) -> tuple[str, str]:
    """Return the kind and the color of the agent."""
    if agent_id is None:
        return UNNAMED, _UNNAMED_COLOR
    slug = agent_id.partition(".")[0]
    for part, known in _KNOWN.items():
        if part in slug.split("-") or (len(part) > 3 and part in slug):
            return known
    color = _OTHER_COLORS[sum(slug.encode()) % len(_OTHER_COLORS)]
    return slug.replace("-", " ").capitalize()[:24].strip(), color


class Team:
    """The agents, and what they have changed."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._agents: dict[str | None, Agent] = {}
        self._changes: collections.deque = collections.deque(maxlen=_MAX_CHANGES)
        self._numbers = itertools.count(1)
        self._last_change = 0
        # Clients that run once per task come back under their name, with a new id.
        self._left: dict[str, int] = {}

    def _present(self) -> list[Agent]:
        oldest = time.monotonic() - PRESENT_SECONDS
        return [agent for agent in self._agents.values() if agent.seen >= oldest]

    def arrive(self, agent_id: str | None) -> Agent:
        """Return the agent with this id, which has just asked for something."""
        with self._lock:
            agent = self._agents.get(agent_id)
            present = self._present()
            if agent is None:
                agent = Agent(agent_id, *_describe(agent_id), told=-1)
                self._agents[agent_id] = agent
            if agent not in present:
                taken = {other.number for other in present if other.kind == agent.kind}
                if agent.number in taken or agent.told < 0:
                    agent.number = next(n for n in itertools.count(1) if n not in taken)
                if agent.told < 0:
                    agent.told = self._left.pop(agent.name, self._last_change)
            agent.seen = time.monotonic()
            if len(self._agents) > _MAX_AGENTS:
                self._forget(min(self._agents.values(), key=lambda other: other.seen))
            return agent

    def _forget(self, agent: Agent) -> None:
        del self._agents[agent.id]
        self._left.pop(agent.name, None)
        self._left[agent.name] = agent.told
        while len(self._left) > _MAX_AGENTS:
            del self._left[next(iter(self._left))]

    def leave(self, agent_id: str | None) -> None:
        """Forget a client that has said goodbye."""
        with self._lock:
            agent = self._agents.get(agent_id)
            if agent is not None:
                self._forget(agent)

    def present(self) -> list[Agent]:
        """Return copies of the agents that are at work, in the order they arrived."""
        with self._lock:
            return [dataclasses.replace(agent) for agent in self._present()]

    def record(self, agent: Agent, document: str, tool: str, objects=()) -> None:
        """Remember a change of ``agent``, to tell the others about it."""
        with self._lock:
            self._last_change = next(self._numbers)
            self._changes.append((self._last_change, agent.name, document, tool, sorted(objects)))

    def news(self, agent: Agent) -> dict | None:
        """Return what others have changed since the last call for ``agent``, if anything."""
        with self._lock:
            changes = [c for c in self._changes if c[0] > agent.told and c[1] != agent.name]
            agent.told = self._last_change
        if not changes:
            return None
        told = []
        for _, name, document, tool, objects in changes[-_MAX_TOLD:]:
            change = {"agent": name, "document": document, "tool": tool}
            change["objects"] = objects[:_MAX_OBJECTS]
            if len(objects) > _MAX_OBJECTS:
                change["more_objects"] = len(objects) - _MAX_OBJECTS
            told.append(change)
        news = {"changes": told}
        if len(changes) > len(told):
            news["earlier_changes"] = len(changes) - len(told)
        return news

    def clear(self) -> None:
        with self._lock:
            self._agents.clear()
            self._changes.clear()
            self._left.clear()


team = Team()

# The agent whose tool is running. Main thread only.
_current: Agent | None = None


@contextlib.contextmanager
def working(context):
    """Make the agent of the request ``context`` the current one."""
    global _current
    previous = _current
    _current = team.arrive(getattr(context, "agent_id", None))
    _current.tool = getattr(context, "tool_name", None)
    try:
        yield _current
    finally:
        # The time that the tool took does not count as absence.
        _current.seen = time.monotonic()
        _current.tool = None
        _current = previous


def current() -> Agent:
    """Return the agent whose tool is running, or else the unnamed one."""
    return _current or Agent(None, *_describe(None))


def own_document() -> str | None:
    """Return the document of the current agent, if others could have activated another."""
    return current().document if len(team.present()) > 1 else None


def step_name(tool: str) -> str:
    """Return the name of the undo step that the current agent makes with ``tool``."""
    agent = current()
    return f"MCP: {tool}" if agent.id is None else f"MCP {agent.name}: {tool}"


def step_owner(step: str) -> str | None:
    """Return the name of the agent that made an undo step, or None if it has none."""
    match = _STEP.fullmatch(step)
    return match.group(1) if match else None
