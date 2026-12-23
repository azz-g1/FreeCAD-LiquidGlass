# SPDX-License-Identifier: LGPL-2.1-or-later

"""Setup text that connects an MCP client to this FreeCAD.

No snippet holds the bearer token. The recommended ones start ``stdio_bridge.py``,
which reads the token from the auth file every time it needs it. The direct HTTP
ones name the environment variable ``TOKEN_ENV_VAR`` instead.

Nothing here writes a configuration file of a client: the text is for the user to
run or to paste.
"""

import json
import os
import shlex
import sys
from typing import NamedTuple

from mcpserver import config

# Not "freecad", which an addon may already use.
SERVER_NAME = "freecad-native"
TOKEN_ENV_VAR = "FREECAD_MCP_TOKEN"

CLAUDE_CODE = "Claude Code"
CODEX = "Codex"
ANTIGRAVITY = "Antigravity (agy)"
CLAUDE_DESKTOP = "Claude Desktop"
TEAM = "All three (for OCH)"
HTTP = "HTTP (env var)"
CLIENTS = (CLAUDE_CODE, CODEX, ANTIGRAVITY, TEAM, CLAUDE_DESKTOP, HTTP)

# The command that registers a stdio server, without the server command itself.
_STDIO_PREFIXES = {
    CLAUDE_CODE: ("claude", "mcp", "add", "--scope", "user", SERVER_NAME, "--"),
    CODEX: ("codex", "mcp", "add", SERVER_NAME, "--"),
    ANTIGRAVITY: ("agy", "mcp", "add", SERVER_NAME, "--"),
}
# The names that FreeCAD shows at the pointers of these agents.
_NAMES = {CLAUDE_CODE: "Claude", CODEX: "Codex", ANTIGRAVITY: "Antigravity"}


class Snippet(NamedTuple):
    """The setup of one client.

    ``commands`` holds the argument lists of the commands that ``text`` shows. It
    is empty for JSON and for an unavailable setup. ``available`` is False if this
    FreeCAD cannot provide that setup; ``text`` then says what to do instead.
    """

    text: str
    commands: tuple[tuple[str, ...], ...]
    available: bool


def resolve_standalone_python() -> str | None:
    """Return the Python interpreter of this installation, or None without one.

    ``sys.executable`` is not it: inside FreeCAD that is FreeCAD itself.
    """
    path = os.path.join(sys.prefix, "bin", "python3")
    if os.path.isfile(path) and os.access(path, os.X_OK):
        return path
    return None


def bridge_argv(auth_store: config.AuthStore) -> list[str] | None:
    """Return the command that runs the stdio bridge, or None without a Python.

    Every path is absolute, so it works from any directory and without any
    environment variable.
    """
    python = resolve_standalone_python()
    if python is None:
        return None
    bridge = os.path.join(os.path.dirname(__file__), "stdio_bridge.py")
    return [
        python,
        os.path.abspath(bridge),
        "--auth-file",
        os.path.abspath(auth_store.auth_file_path()),
        "--runtime-file",
        os.path.abspath(auth_store.runtime_file_path()),
    ]


def endpoint_url(port: int) -> str:
    return f"http://{config.HOST}:{port}{config.ENDPOINT_PATH}"


def http_commands(port: int) -> tuple[tuple[str, ...], ...]:
    """Return the commands of Claude Code, Codex and agy for direct HTTP."""
    url = endpoint_url(port)
    # Passed on literally: the client expands it, the shell must not.
    header = f"Authorization: Bearer ${{{TOKEN_ENV_VAR}}}"
    claude = ("claude", "mcp", "add", "--scope", "user", "--transport", "http", SERVER_NAME, url)
    codex = ("codex", "mcp", "add", SERVER_NAME, "--url", url)
    return (
        claude + ("--header", header),
        codex + ("--bearer-token-env-var", TOKEN_ENV_VAR),
        ("agy", "mcp", "add", "--header", header, SERVER_NAME, url),
    )


def _commands_snippet(commands: tuple[tuple[str, ...], ...]) -> Snippet:
    # No comment lines: an interactive zsh would not take them as comments.
    return Snippet("\n".join(shlex.join(command) for command in commands), commands, True)


def client_snippet(client: str, auth_store: config.AuthStore, port: int) -> Snippet:
    """Return the setup of ``client``, one of ``CLIENTS``.

    ``port`` is only used by the direct HTTP setup: the bridge reads it from the
    runtime file.
    """
    if client == HTTP:
        return _commands_snippet(http_commands(port))
    if client not in CLIENTS:
        raise ValueError(f"unknown client {client!r}")
    argv = bridge_argv(auth_store)
    if argv is None:
        text = (
            "The stdio bridge is unavailable: this installation has no standalone "
            f'Python interpreter. Choose "{HTTP}" to connect directly.'
        )
        return Snippet(text, (), False)
    if client == CLAUDE_DESKTOP:
        server = {"command": argv[0], "args": argv[1:]}
        return Snippet(json.dumps({"mcpServers": {SERVER_NAME: server}}, indent=2), (), True)
    # OCH starts the three command-line agents with the setup that each has for itself.
    chosen = tuple(_STDIO_PREFIXES) if client == TEAM else (client,)
    return _commands_snippet(
        tuple((*_STDIO_PREFIXES[name], *argv, "--client", _NAMES[name]) for name in chosen)
    )
