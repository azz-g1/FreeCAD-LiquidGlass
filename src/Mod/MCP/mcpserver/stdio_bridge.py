# SPDX-License-Identifier: LGPL-2.1-or-later

"""Proxy from the MCP stdio transport to the FreeCAD loopback HTTP endpoint.

Run it as a script, with the files FreeCAD writes into its user data directory::

    python stdio_bridge.py --auth-file <dir>/mcp_auth.json \\
                           --runtime-file <dir>/mcp_runtime.json

or against a fixed endpoint, with the token in an environment variable::

    python stdio_bridge.py --url http://127.0.0.1:<port>/mcp --token-env <VAR>

It reads one JSON-RPC message per line from stdin and writes only JSON-RPC
messages to stdout; diagnostics go to stderr. The files are read again for every
message, so a rotated token or a restarted server is picked up at once.

A request that names its protocol version in ``params._meta``, and
``server/discover``, is sent with the headers that MCP 2026-07-28 requires to
mirror the body. Other messages get the version that ``initialize`` negotiated.

Every request carries an ``Mcp-Session-Id``, by which FreeCAD tells several clients
apart and shows their names. The name is that of ``--client``, or else the one that the
client gives itself. FreeCAD is told when the client is done.

The token is only ever sent to ``http://127.0.0.1:<port>/mcp``: proxies are not
used and redirects are not followed.

This file uses the standard library only and imports nothing from FreeCAD.
"""

import argparse
import base64
import http.client
import json
import math
import os
import re
import secrets
import sys
import urllib.error
import urllib.request

# Longer than the largest request timeout the server can be configured with.
HTTP_TIMEOUT_SEC = 630

# JSON-RPC error code for a message the bridge could not get answered.
BRIDGE_ERROR = -32000

_ENDPOINT = re.compile(r"http://127\.0\.0\.1:([0-9]{1,5})/mcp")
# Anything else cannot be sent in a header, and the failure would quote it.
_TOKEN = re.compile(r"[!-~]+")

_STATELESS_VERSION = "2026-07-28"
_CLIENT_META = "io.modelcontextprotocol/clientInfo"
_GOODBYE_TIMEOUT_SEC = 2
_VERSION_META = "io.modelcontextprotocol/protocolVersion"
# The methods that need Mcp-Name, and the parameter it mirrors.
_NAMED_METHODS = {"tools/call": "name", "resources/read": "uri", "prompts/get": "name"}
_PLAIN_NAME = re.compile(r"[ -~]*")
# What a header can carry unchanged: space and tab only inside the value.
_HEADER_SAFE = re.compile(r"(?:[!-~](?:[\t -~]*[!-~])?)?")


class BridgeError(Exception):
    """A message cannot be answered by the server. Never holds the token."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message


class _RejectRedirects(urllib.request.HTTPRedirectHandler):
    def http_error_302(self, request, fp, code, message, headers):
        return None  # urllib then raises HTTPError for the 3xx status

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def _build_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _RejectRedirects())


def _read_record(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as stream:
            record = json.load(stream)
    except FileNotFoundError as error:
        raise BridgeError("not_running", f"FreeCAD MCP server is not running: no {path}") from error
    except (OSError, ValueError, RecursionError) as error:
        raise BridgeError("not_running", f"cannot read {path}") from error
    if not isinstance(record, dict):
        raise BridgeError("not_running", f"{path} does not hold a JSON object")
    return record


def _check_alive(pid: object) -> None:
    """Raise unless ``pid`` is a running process of this user."""
    if type(pid) is int and pid > 0:
        try:
            os.kill(pid, 0)
            return
        except (ProcessLookupError, PermissionError, OverflowError):
            # Not permitted means the id now belongs to somebody else.
            pass
    raise BridgeError("not_running", "FreeCAD MCP server is not running: its process has ended")


def _check_url(url: object) -> str:
    match = _ENDPOINT.fullmatch(url) if isinstance(url, str) else None
    if not match or not 0 < int(match.group(1)) <= 65535:
        raise BridgeError("invalid_endpoint", "the endpoint is not http://127.0.0.1:<port>/mcp")
    return url


def _endpoint(options: argparse.Namespace) -> tuple[str, str]:
    """Return ``(url, token)`` as they are now."""
    if options.url is not None:
        url = _check_url(options.url)
        token = os.environ.get(options.token_env)
    else:
        runtime = _read_record(options.runtime_file)
        _check_alive(runtime.get("pid"))
        url = _check_url(runtime.get("url"))
        token = _read_record(options.auth_file).get("token")
    if not isinstance(token, str) or not _TOKEN.fullmatch(token):
        raise BridgeError("no_token", "there is no usable token")
    return url, token


def _error(request_id: object, code: int, message: str, data: object = None) -> dict:
    error = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": request_id, "error": error}


def _reject_constant(name: str):
    raise ValueError(f"{name} is not JSON")


def _finite_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("number out of range")
    return value


def _load_json(data: bytes) -> object:
    """Decode UTF-8 JSON. Unlike ``json.loads``, refuse NaN and infinite numbers."""
    return json.loads(
        data.decode("utf-8"), parse_constant=_reject_constant, parse_float=_finite_float
    )


def _is_id(value: object) -> bool:
    return type(value) in (str, int)


def _parse_reply(body: bytes) -> dict | None:
    """Return the JSON-RPC response in ``body``, or None if it is not a valid one."""
    try:
        reply = _load_json(body)
    except (ValueError, RecursionError):
        return None
    if (
        not isinstance(reply, dict)
        or reply.get("jsonrpc") != "2.0"
        or "id" not in reply
        or "method" in reply
        or ("result" in reply) == ("error" in reply)
    ):
        return None
    if "result" in reply:
        valid = _is_id(reply["id"]) and isinstance(reply["result"], dict)
    else:
        error = reply["error"]
        valid = (
            (reply["id"] is None or _is_id(reply["id"]))
            and isinstance(error, dict)
            and type(error.get("code")) is int
            and isinstance(error.get("message"), str)
        )
    return reply if valid else None


def _encode_name(value: str) -> str:
    """Return ``value`` as an ``Mcp-Name`` header: as it is, or in the Base64 form."""
    # A plain value that looks encoded must be encoded, or the server would decode it.
    looks_encoded = value.startswith("=?base64?") and value.endswith("?=")
    if _PLAIN_NAME.fullmatch(value) and value == value.strip(" ") and not looks_encoded:
        return value
    encoded = base64.b64encode(value.encode("utf-8", "replace")).decode("ascii")
    return f"=?base64?{encoded}?="


def _mirrored_headers(message: object) -> dict:
    """Return the headers that repeat what a message says about itself, if anything."""
    if not isinstance(message, dict):
        return {}
    method = message.get("method")
    if not isinstance(method, str):
        return {}
    params = message.get("params")
    params = params if isinstance(params, dict) else {}
    meta = params.get("_meta")
    meta = meta if isinstance(meta, dict) else {}
    version = meta.get(_VERSION_META, _STATELESS_VERSION if method == "server/discover" else None)
    if not isinstance(version, str) or not _HEADER_SAFE.fullmatch(version):
        return {}
    headers = {"MCP-Protocol-Version": version}
    if _HEADER_SAFE.fullmatch(method):
        headers["Mcp-Method"] = method
    if method in _NAMED_METHODS:
        name = params.get(_NAMED_METHODS[method])
        if isinstance(name, str):
            headers["Mcp-Name"] = _encode_name(name)
    return headers


class Bridge:
    def __init__(self, options: argparse.Namespace) -> None:
        self._options = options
        self._opener = _build_opener()
        self._protocol_version: str | None = None
        self._session_id: str | None = None
        if options.client is not None:
            self._introduce(options.client)

    def _introduce(self, name: str) -> None:
        """Make the id of this client, in the form that ``mcpserver.agents`` reads."""
        slug = re.sub(r"[^a-z0-9]+", "-", name.lower())[:40].strip("-")
        self._session_id = f"{slug or 'client'}.{secrets.token_hex(8)}"

    def _notice_client(self, message: object) -> None:
        """Take the name of the client from the first message that has it."""
        params = message.get("params") if isinstance(message, dict) else None
        if self._session_id is not None or not isinstance(params, dict):
            return
        meta = params.get("_meta")
        info = params.get("clientInfo") if message.get("method") == "initialize" else None
        if info is None and isinstance(meta, dict):
            info = meta.get(_CLIENT_META)
        if isinstance(info, dict) and isinstance(info.get("name"), str):
            self._introduce(info["name"])

    def leave(self) -> None:
        """Tell the server that the client is done. It does not matter if that fails."""
        if self._session_id is None:
            return
        try:
            url, token = _endpoint(self._options)
            request = urllib.request.Request(url, method="DELETE")
            request.add_header("Mcp-Session-Id", self._session_id)
            request.add_unredirected_header("Authorization", f"Bearer {token}")
            self._opener.open(request, timeout=_GOODBYE_TIMEOUT_SEC).close()
        except (BridgeError, OSError, http.client.HTTPException):
            pass

    def _post(self, body: bytes, message: object) -> dict | None:
        """Send one message and return the JSON-RPC reply, if there is one."""
        url, token = _endpoint(self._options)
        request = urllib.request.Request(url, data=body, method="POST")
        request.add_header("Accept", "application/json, text/event-stream")
        request.add_header("Content-Type", "application/json")
        headers = _mirrored_headers(message)
        if not headers and self._protocol_version is not None:
            headers = {"MCP-Protocol-Version": self._protocol_version}
        self._notice_client(message)
        if self._session_id is not None:
            headers = {**headers, "Mcp-Session-Id": self._session_id}
        for name, value in headers.items():
            request.add_header(name, value)
        request.add_unredirected_header("Authorization", f"Bearer {token}")
        try:
            try:
                with self._opener.open(request, timeout=HTTP_TIMEOUT_SEC) as response:
                    return _parse_reply(response.read())
            except urllib.error.HTTPError as error:
                with error:
                    if 300 <= error.code < 400:
                        raise BridgeError("redirect_rejected", "the server tried to redirect")
                    reply = _parse_reply(error.read())
                    if reply is not None and "error" in reply:
                        return reply
                    if error.code == 401:
                        raise BridgeError("unauthorized", "the server rejected the token")
                    raise BridgeError("http_error", f"the server answered HTTP {error.code}")
        except (OSError, http.client.HTTPException) as error:
            raise BridgeError(
                "connection_failed", f"cannot reach the server: {type(error).__name__}"
            ) from error

    def forward(self, line: bytes) -> dict | None:
        """Return what to write for one input line, or None to write nothing."""
        try:
            message = _load_json(line)
        except (ValueError, RecursionError):
            return _error(None, -32700, "Parse error")

        method = message.get("method") if isinstance(message, dict) else None
        has_id = isinstance(message, dict) and "id" in message
        # Notifications, and responses of the client, are never answered.
        silent = isinstance(message, dict) and (
            (isinstance(method, str) and not has_id)
            or (method is None and has_id and ("result" in message or "error" in message))
        )
        request_id = message["id"] if has_id and _is_id(message["id"]) else None

        try:
            reply = self._post(line.strip(), message)
            if silent:
                return None
            if reply is None:
                raise BridgeError("invalid_response", "the server sent no JSON-RPC response")
        except Exception as error:
            if not isinstance(error, BridgeError):
                # The text of an unexpected error could quote the token.
                error = BridgeError("internal_error", f"bridge failure: {type(error).__name__}")
            print(f"stdio_bridge: {error.message}", file=sys.stderr, flush=True)
            if silent:
                return None
            return _error(request_id, BRIDGE_ERROR, error.message, {"reason": error.reason})

        if method == "initialize":
            result = reply.get("result")
            version = result.get("protocolVersion") if isinstance(result, dict) else None
            if isinstance(version, str) and _TOKEN.fullmatch(version):
                self._protocol_version = version
        return reply


def _parse_arguments(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="MCP stdio bridge to a running FreeCAD.")
    parser.add_argument("--auth-file", help="absolute path of mcp_auth.json")
    parser.add_argument("--runtime-file", help="absolute path of mcp_runtime.json")
    parser.add_argument("--url", help="endpoint, http://127.0.0.1:<port>/mcp")
    parser.add_argument("--token-env", help="environment variable that holds the token")
    parser.add_argument("--client", help="name of the client, shown in FreeCAD")
    options = parser.parse_args(argv)
    files = (options.auth_file, options.runtime_file)
    explicit = (options.url, options.token_env)
    by_files = all(files) and explicit == (None, None)
    by_url = all(explicit) and files == (None, None)
    if not (by_files or by_url):
        parser.error("give either --auth-file and --runtime-file, or --url and --token-env")
    return options


def main(argv: list[str] | None = None) -> int:
    bridge = Bridge(_parse_arguments(argv))
    try:
        for line in iter(sys.stdin.buffer.readline, b""):
            if not line.strip():
                continue
            reply = bridge.forward(line)
            if reply is not None:
                text = json.dumps(reply, allow_nan=False, separators=(",", ":"))
                sys.stdout.buffer.write(text.encode() + b"\n")
                sys.stdout.buffer.flush()
    except (BrokenPipeError, KeyboardInterrupt):
        # The client is gone. Keep the interpreter from flushing into the pipe.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
    bridge.leave()
    return 0


if __name__ == "__main__":
    sys.exit(main())
