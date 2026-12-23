# SPDX-License-Identifier: LGPL-2.1-or-later

"""MCP JSON-RPC 2.0 engine and the tool, resource and prompt registries.

The engine is stateless and knows nothing about HTTP or threads: it takes one
decoded JSON message and returns the response object, or None when there is
nothing to answer. It never imports ``FreeCADGui``.

Two revisions of the protocol are served side by side. In 2026-07-28 every request
names its version and the client capabilities in ``params._meta``, there is no
handshake, and ``server/discover`` describes the server. 2025-11-25 starts with
``initialize``. A request that names any other version is refused, never served as
2025-11-25.

Handler signatures (``context`` is the ``RequestContext`` given to ``handle``,
which may be None):

* tool: ``handler(arguments: dict, context) -> ToolResult``
* resource: ``handler(uri: str, context) -> str | bytes | dict | list``
* resource template: ``handler(uri: str, variables: dict, context)``, same returns
* prompt: ``handler(arguments: dict, context) -> str | list of messages``

A handler may raise ``McpError`` to answer with a JSON-RPC error. Any other
exception from a tool becomes a tool result with ``isError``.

Tool input schemas may use the JSON Schema keywords listed in
``_SCHEMA_KEYWORDS``. Registration rejects any other keyword, so that a
constraint is never silently left unchecked.
"""

import base64
import copy
import importlib
import json
import math
import re
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass, field

import mcpserver

PROTOCOL_VERSION = "2025-11-25"
STATELESS_PROTOCOL_VERSION = "2026-07-28"
SUPPORTED_PROTOCOL_VERSIONS = (STATELESS_PROTOCOL_VERSION, PROTOCOL_VERSION)

META_PROTOCOL_VERSION = "io.modelcontextprotocol/protocolVersion"
META_CLIENT_INFO = "io.modelcontextprotocol/clientInfo"
META_CLIENT_CAPABILITIES = "io.modelcontextprotocol/clientCapabilities"
META_SERVER_INFO = "io.modelcontextprotocol/serverInfo"
# Request metadata that 2025-11-25 does not have, besides the protocol version.
_STATELESS_META_KEYS = (
    META_CLIENT_CAPABILITIES,
    META_CLIENT_INFO,
    "io.modelcontextprotocol/logLevel",
)

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
RESOURCE_NOT_FOUND = -32002  # 2025-11-25 only; 2026-07-28 uses INVALID_PARAMS
HEADER_MISMATCH = -32020
UNSUPPORTED_PROTOCOL_VERSION = -32022

# Running arbitrary code is never offered, whatever a provider module registers.
FORBIDDEN_TOOL_NAMES = frozenset({"execute_python"})

_MAIN_THREAD_METHODS = frozenset({"tools/call", "resources/read"})
# The 2026-07-28 results that must carry caching hints.
_CACHEABLE_METHODS = frozenset(
    "server/discover tools/list prompts/list resources/list resources/templates/list "
    "resources/read".split()
)
_TOOL_NAME = re.compile(r"[A-Za-z0-9_.\-]{1,128}")
_TEMPLATE_VARIABLE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")


class McpError(Exception):
    """A failure that is answered with a JSON-RPC error object."""

    def __init__(self, code: int, message: str, data: object = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


@dataclass
class RequestContext:
    """What the transport knows about one request."""

    token: str = field(repr=False)  # keep the secret out of logs
    token_version: int
    method: str
    tool_name: str | None
    mutates: bool
    target_doc_name: str | None
    deadline: float
    protocol_version: str
    agent_id: str | None = None  # see mcpserver.agents


def error_response(request_id: object, code: int, message: str, data: object = None) -> dict:
    """Build a JSON-RPC error response."""
    error = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": request_id, "error": error}


def request_meta(payload: dict) -> dict:
    """Return ``params._meta`` of a message, or an empty dict if it has none."""
    params = payload.get("params")
    meta = params.get("_meta") if isinstance(params, dict) else None
    return meta if isinstance(meta, dict) else {}


def is_stateless_request(payload: dict) -> bool:
    """True if the body of a request must not be served as 2025-11-25.

    That is discovery, any request with metadata that only 2026-07-28 defines, and
    any request that names another version than 2025-11-25.
    """
    meta = request_meta(payload)
    return (
        payload.get("method") == "server/discover"
        or any(key in meta for key in _STATELESS_META_KEYS)
        or meta.get(META_PROTOCOL_VERSION, PROTOCOL_VERSION) != PROTOCOL_VERSION
    )


def unsupported_version_error(requested: str) -> McpError:
    return McpError(
        UNSUPPORTED_PROTOCOL_VERSION,
        "Unsupported protocol version",
        {"supported": list(SUPPORTED_PROTOCOL_VERSIONS), "requested": _clean_text(requested)},
    )


def _server_info() -> dict:
    return {"name": mcpserver.SERVER_NAME, "version": mcpserver.PACKAGE_VERSION}


def _capabilities() -> dict:
    return {"tools": {}, "resources": {}, "prompts": {}}


def _complete_result(method: str, result: dict) -> dict:
    """Add what 2026-07-28 requires of a completed result."""
    result = {"resultType": "complete", **result}
    result["_meta"] = {**result.get("_meta", {}), META_SERVER_INFO: _server_info()}
    if method in _CACHEABLE_METHODS:
        # Documents change at any time, and belong to this user.
        result.update(ttlMs=0, cacheScope="private")
    return result


def _clean_text(text: str) -> str:
    """Make ``text`` encodable: file names can carry lone surrogates."""
    return text.encode("utf-8", "replace").decode("utf-8")


def _check_keys(value: object) -> None:
    """Raise ``TypeError`` for a key that is not a string, at any depth.

    ``json.dumps`` would convert it, possibly onto another key of the same object.
    """
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError("object keys must be strings")
            _check_keys(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _check_keys(item)


def _dump_json(value: object) -> str:
    try:
        _check_keys(value)
        text = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        text.encode("utf-8")
    except (TypeError, ValueError, RecursionError) as error:
        raise McpError(INTERNAL_ERROR, "Internal error: result is not valid JSON") from error
    return text


def _log_error(message: str) -> None:
    import FreeCAD

    FreeCAD.Console.PrintError(f"MCP: {_clean_text(message)}\n")


# ---------------------------------------------------------------------------
# Tool results


@dataclass(frozen=True)
class ImageContent:
    """One image of a tool result, as raw encoded bytes."""

    data: bytes = field(repr=False)
    mime_type: str = "image/png"


@dataclass
class ToolResult:
    """What every tool handler returns.

    ``data`` is a JSON object holding every fact of the result. Without images it
    is sent as ``structuredContent`` and repeated as JSON text for older clients.
    With images it is sent as JSON text after the images and ``structuredContent``
    is left out, because some clients drop the content blocks when it is present.
    """

    data: dict
    images: tuple[ImageContent, ...] = ()
    is_error: bool = False

    @classmethod
    def error(cls, message: str, code: str = "tool_error", details: object = None) -> "ToolResult":
        """A failed tool execution."""
        error = {"code": code, "message": _clean_text(message)}
        if details is not None:
            error["details"] = details
        return cls({"error": error}, is_error=True)

    def to_mcp(self) -> dict:
        """Return the ``tools/call`` result, or raise ``McpError`` if malformed."""
        if (
            not isinstance(self.data, dict)
            or not isinstance(self.is_error, bool)
            or not isinstance(self.images, (list, tuple))
            or not all(
                isinstance(image, ImageContent)
                and isinstance(image.data, bytes)
                and image.data
                and isinstance(image.mime_type, str)
                and image.mime_type.startswith("image/")
                for image in self.images
            )
        ):
            raise McpError(INTERNAL_ERROR, "Internal error: invalid tool result")

        text = _dump_json(self.data)
        text_block = {"type": "text", "text": text}
        if not self.images:
            return {
                "content": [text_block],
                "structuredContent": json.loads(text),
                "isError": self.is_error,
            }

        content = []
        for image in self.images:
            encoded = base64.b64encode(image.data).decode("ascii")
            if encoded in text:
                raise McpError(INTERNAL_ERROR, "Internal error: image data repeated in the text")
            content.append({"type": "image", "data": encoded, "mimeType": image.mime_type})
        content.append(text_block)
        return {"content": content, "isError": self.is_error}


# ---------------------------------------------------------------------------
# Input schema validation

_SCHEMA_TYPES = {
    "object": lambda value: isinstance(value, dict),
    "array": lambda value: isinstance(value, list),
    "string": lambda value: isinstance(value, str),
    "boolean": lambda value: isinstance(value, bool),
    # As in JSON Schema, 5.0 and 5e0 are integers.
    "integer": lambda value: (
        (isinstance(value, int) and not isinstance(value, bool))
        or (isinstance(value, float) and value.is_integer())
    ),
    "number": lambda value: (
        (isinstance(value, int) and not isinstance(value, bool))
        or (isinstance(value, float) and math.isfinite(value))
    ),
    "null": lambda value: value is None,
}

_SCHEMA_KEYWORDS = frozenset(
    # annotations
    "$schema title description default examples format deprecated "
    # assertions
    "type enum const anyOf oneOf allOf "
    "properties required additionalProperties minProperties maxProperties "
    "items minItems maxItems uniqueItems "
    "minLength maxLength pattern "
    "minimum maximum exclusiveMinimum exclusiveMaximum".split()
)


def _check_schema(schema: object, path: str) -> None:
    """Raise ``ValueError`` if ``schema`` uses anything that is not validated."""
    if not isinstance(schema, dict):
        raise ValueError(f"schema at {path} must be an object")
    unknown = sorted(set(schema) - _SCHEMA_KEYWORDS)
    if unknown:
        raise ValueError(f"unsupported schema keywords at {path}: {', '.join(unknown)}")
    types = schema.get("type", [])
    for name in types if isinstance(types, list) else [types]:
        if name not in _SCHEMA_TYPES:
            raise ValueError(f"unsupported schema type at {path}: {name!r}")
    for name, child in schema.get("properties", {}).items():
        _check_schema(child, f"{path}.{name}")
    if "items" in schema:
        _check_schema(schema["items"], f"{path}[]")
    if not isinstance(schema.get("additionalProperties", True), bool):
        _check_schema(schema["additionalProperties"], f"{path}.*")
    for keyword in ("anyOf", "oneOf", "allOf"):
        for child in schema.get(keyword, []):
            _check_schema(child, path)
    if "pattern" in schema:
        re.compile(schema["pattern"])


def _json_equal(left: object, right: object) -> bool:
    """Equality as in JSON: unlike Python, ``true`` is not ``1``."""
    if isinstance(left, bool) or isinstance(right, bool):
        return left is right
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(map(_json_equal, left, right))
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(_json_equal(left[k], right[k]) for k in left)
    return left == right


def _schema_violation(value: object, schema: dict, path: str) -> str | None:
    """Return a description of the first violation of ``schema``, or None."""
    if "type" in schema:
        types = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        if not any(_SCHEMA_TYPES[name](value) for name in types):
            return f"{path} must be of type {' or '.join(types)}"
    if "const" in schema and not _json_equal(value, schema["const"]):
        return f"{path} must equal {schema['const']!r}"
    if "enum" in schema and not any(_json_equal(value, item) for item in schema["enum"]):
        return f"{path} must be one of {schema['enum']!r}"

    for child in schema.get("allOf", []):
        violation = _schema_violation(value, child, path)
        if violation:
            return violation
    if "anyOf" in schema:
        if all(_schema_violation(value, child, path) for child in schema["anyOf"]):
            return f"{path} matches none of the allowed forms"
    if "oneOf" in schema:
        matches = sum(not _schema_violation(value, child, path) for child in schema["oneOf"])
        if matches != 1:
            return f"{path} must match exactly one of the allowed forms"

    if isinstance(value, dict):
        return _object_violation(value, schema, path)
    if isinstance(value, list):
        return _array_violation(value, schema, path)
    if isinstance(value, str):
        if len(value) < schema.get("minLength", 0):
            return f"{path} is too short"
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            return f"{path} is too long"
        if "pattern" in schema and not re.search(schema["pattern"], value):
            return f"{path} does not match the required pattern"
    elif _SCHEMA_TYPES["number"](value):
        if "minimum" in schema and value < schema["minimum"]:
            return f"{path} must be at least {schema['minimum']}"
        if "maximum" in schema and value > schema["maximum"]:
            return f"{path} must be at most {schema['maximum']}"
        if "exclusiveMinimum" in schema and value <= schema["exclusiveMinimum"]:
            return f"{path} must be greater than {schema['exclusiveMinimum']}"
        if "exclusiveMaximum" in schema and value >= schema["exclusiveMaximum"]:
            return f"{path} must be less than {schema['exclusiveMaximum']}"
    elif isinstance(value, float):
        return f"{path} must be a finite number"
    return None


def _object_violation(value: dict, schema: dict, path: str) -> str | None:
    for name in schema.get("required", []):
        if name not in value:
            return f"{path}.{name} is required"
    if len(value) < schema.get("minProperties", 0):
        return f"{path} has too few properties"
    if "maxProperties" in schema and len(value) > schema["maxProperties"]:
        return f"{path} has too many properties"
    properties = schema.get("properties", {})
    additional = schema.get("additionalProperties", True)
    for name, item in value.items():
        if name in properties:
            child = properties[name]
        elif additional is False:
            return f"{path}.{name} is not a known property"
        else:
            child = {} if additional is True else additional
        violation = _schema_violation(item, child, f"{path}.{name}")
        if violation:
            return violation
    return None


def _array_violation(value: list, schema: dict, path: str) -> str | None:
    if len(value) < schema.get("minItems", 0):
        return f"{path} has too few items"
    if "maxItems" in schema and len(value) > schema["maxItems"]:
        return f"{path} has too many items"
    if schema.get("uniqueItems"):
        for index, item in enumerate(value):
            if any(_json_equal(item, other) for other in value[:index]):
                return f"{path} must not repeat items"
    child = schema.get("items", {})
    for index, item in enumerate(value):
        violation = _schema_violation(item, child, f"{path}[{index}]")
        if violation:
            return violation
    return None


def _as_integers(value: object, schema: dict) -> object:
    """Give handlers an ``int`` where a valid integer argument was written as a float."""
    for keyword in ("allOf", "anyOf", "oneOf"):
        for child in schema.get(keyword, []):
            if not _schema_violation(value, child, ""):
                value = _as_integers(value, child)
    types = schema.get("type", [])
    types = types if isinstance(types, list) else [types]
    if isinstance(value, float) and "integer" in types and "number" not in types:
        return int(value)
    if isinstance(value, dict):
        properties = schema.get("properties", {})
        additional = schema.get("additionalProperties", True)
        other = additional if isinstance(additional, dict) else {}
        return {k: _as_integers(v, properties.get(k, other)) for k, v in value.items()}
    if isinstance(value, list):
        return [_as_integers(item, schema.get("items", {})) for item in value]
    return value


# ---------------------------------------------------------------------------
# Specifications and registries


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    input_schema: dict
    handler: Callable
    # True if the tool changes a document or a file.
    mutates: bool = False
    title: str | None = None
    annotations: dict | None = None


@dataclass(frozen=True)
class ResourceSpec:
    uri: str
    name: str
    handler: Callable
    description: str = ""
    mime_type: str = "application/json"
    title: str | None = None


@dataclass(frozen=True)
class ResourceTemplateSpec:
    uri_template: str  # variables as {name}; each matches one URI segment
    name: str
    handler: Callable
    description: str = ""
    mime_type: str = "application/json"
    title: str | None = None


@dataclass(frozen=True)
class PromptArgument:
    name: str
    description: str = ""
    required: bool = False


@dataclass(frozen=True)
class PromptSpec:
    name: str
    handler: Callable
    description: str = ""
    arguments: tuple[PromptArgument, ...] = ()
    title: str | None = None


def _add_unique(entries: dict, key: str, value: object, kind: str) -> None:
    if not key:
        raise ValueError(f"{kind} needs a name")
    if key in entries:
        raise ValueError(f"{kind} {key!r} is already registered")
    entries[key] = value


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, ToolSpec] = {}

    def register(self, spec: ToolSpec) -> None:
        if spec.name in FORBIDDEN_TOOL_NAMES:
            raise ValueError(f"tool {spec.name!r} must not be offered")
        if not _TOOL_NAME.fullmatch(spec.name):
            raise ValueError(f"invalid tool name: {spec.name!r}")
        _check_schema(spec.input_schema, spec.name)
        if spec.input_schema.get("type") != "object":
            raise ValueError(f"the input schema of {spec.name!r} must have type 'object'")
        _add_unique(self._tools, spec.name, spec, "tool")

    def get(self, name: str) -> ToolSpec | None:
        return self._tools.get(name)

    def specs(self) -> tuple[ToolSpec, ...]:
        return tuple(self._tools.values())


class ResourceRegistry:
    def __init__(self) -> None:
        self._resources: dict[str, ResourceSpec] = {}
        self._templates: dict[str, tuple[ResourceTemplateSpec, re.Pattern]] = {}

    def register(self, spec: ResourceSpec) -> None:
        _add_unique(self._resources, spec.uri, spec, "resource")

    def register_template(self, spec: ResourceTemplateSpec) -> None:
        # re.split alternates literal text (even indices) and variable names.
        parts = _TEMPLATE_VARIABLE.split(spec.uri_template)
        literals, names = parts[::2], parts[1::2]
        if not names or len(set(names)) != len(names) or any(set("{}") & set(x) for x in literals):
            raise ValueError(f"unsupported URI template: {spec.uri_template!r}")
        pattern = re.escape(literals[0])
        for name, literal in zip(names, literals[1:]):
            pattern += f"(?P<{name}>[^/?#]+)" + re.escape(literal)
        entry = (spec, re.compile(pattern))
        _add_unique(self._templates, spec.uri_template, entry, "resource template")

    def specs(self) -> tuple[ResourceSpec, ...]:
        return tuple(self._resources.values())

    def template_specs(self) -> tuple[ResourceTemplateSpec, ...]:
        return tuple(spec for spec, _ in self._templates.values())

    def resolve(self, uri: str):
        """Return ``(spec, variables)`` for ``uri``, or None.

        ``variables`` is None for a fixed resource.
        """
        if uri in self._resources:
            return self._resources[uri], None
        for spec, pattern in self._templates.values():
            match = pattern.fullmatch(uri)
            if match:
                variables = {k: urllib.parse.unquote(v) for k, v in match.groupdict().items()}
                return spec, variables
        return None


class PromptRegistry:
    def __init__(self) -> None:
        self._prompts: dict[str, PromptSpec] = {}
        self._instructions = ""

    def register(self, spec: PromptSpec) -> None:
        _add_unique(self._prompts, spec.name, spec, "prompt")

    def get(self, name: str) -> PromptSpec | None:
        return self._prompts.get(name)

    def specs(self) -> tuple[PromptSpec, ...]:
        return tuple(self._prompts.values())

    def set_instructions(self, text: str) -> None:
        """Set the server instructions that clients receive."""
        if not isinstance(text, str):
            raise TypeError("instructions must be a string")
        self._instructions = text

    def get_instructions(self) -> str:
        return self._instructions


def load_registered_providers(
    tool_reg: ToolRegistry, res_reg: ResourceRegistry, prompt_reg: PromptRegistry
) -> tuple[str, ...]:
    """Let every provider module register its entries.

    A provider that needs a module this build does not have is skipped as a
    whole. A missing provider module, or a missing part of this package, is an
    error. Returns the names of the loaded providers.
    """
    loaded = []
    for module_name in mcpserver.get_provider_modules():
        registries = (tool_reg, res_reg, prompt_reg)
        saved = [{k: copy.copy(v) for k, v in vars(registry).items()} for registry in registries]
        try:
            module = importlib.import_module(module_name)
            module.register(tool_reg, res_reg, prompt_reg)
        except ImportError as error:
            missing = error.name or ""
            if (
                not missing
                or module_name == missing
                or module_name.startswith(missing + ".")
                or missing.split(".")[0] == mcpserver.__name__
            ):
                raise
            for registry, state in zip(registries, saved):
                vars(registry).update(state)

            import FreeCAD

            FreeCAD.Console.PrintWarning(
                f"MCP: provider {module_name} skipped, module {missing} is not available\n"
            )
            continue
        loaded.append(module_name)
    return tuple(loaded)


# ---------------------------------------------------------------------------
# Shapes of MCP objects, checked with the schema validator above

_STRING = {"type": "string"}
_OBJECT = {"type": "object"}
_BASE64 = {
    "type": "string",
    "pattern": r"\A(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?\Z",
}
_ROLE = {"enum": ["user", "assistant"]}
_ANNOTATIONS = {
    "type": "object",
    "properties": {
        "audience": {"type": "array", "items": _ROLE},
        "priority": {"type": "number", "minimum": 0, "maximum": 1},
        "lastModified": _STRING,
    },
}
_ICON = {
    "type": "object",
    "required": ["src"],
    "properties": {
        "src": _STRING,
        "mimeType": _STRING,
        "sizes": {"type": "array", "items": _STRING},
        "theme": {"enum": ["light", "dark"]},
    },
}
_RESOURCE_CONTENTS = {
    "type": "object",
    "required": ["uri"],
    "properties": {
        "uri": _STRING,
        "mimeType": _STRING,
        "text": _STRING,
        "blob": _BASE64,
        "_meta": _OBJECT,
    },
    "anyOf": [{"required": ["text"]}, {"required": ["blob"]}],
}


def _content_block(required: dict, optional: dict | None = None) -> dict:
    common = {"annotations": _ANNOTATIONS, "_meta": _OBJECT}
    return {
        "type": "object",
        "required": list(required),
        "properties": {**required, **(optional or {}), **common},
    }


_CONTENT_BLOCKS = {
    "text": _content_block({"text": _STRING}),
    "image": _content_block({"data": _BASE64, "mimeType": _STRING}),
    "audio": _content_block({"data": _BASE64, "mimeType": _STRING}),
    "resource_link": _content_block(
        {"uri": _STRING, "name": _STRING},
        {
            "title": _STRING,
            "description": _STRING,
            "mimeType": _STRING,
            "size": {"type": "integer"},
            "icons": {"type": "array", "items": _ICON},
        },
    ),
    "resource": _content_block({"resource": _RESOURCE_CONTENTS}),
}

_PROMPT_MESSAGE = {
    "type": "object",
    "required": ["role", "content"],
    "properties": {
        "role": _ROLE,
        "content": {"type": "object", "required": ["type"], "properties": {"type": _STRING}},
    },
}

_INITIALIZE_PARAMS = {
    "type": "object",
    "required": ["protocolVersion", "capabilities", "clientInfo"],
    "properties": {
        "protocolVersion": {"type": "string", "minLength": 1},
        "capabilities": _OBJECT,
        "clientInfo": {
            "type": "object",
            "required": ["name", "version"],
            "properties": {"name": _STRING, "version": _STRING},
        },
    },
}


def _is_prompt_message(message: object) -> bool:
    if _schema_violation(message, _PROMPT_MESSAGE, "message"):
        return False
    content = message["content"]
    shape = _CONTENT_BLOCKS.get(content["type"])
    return shape is not None and not _schema_violation(content, shape, "content")


# ---------------------------------------------------------------------------
# Protocol engine


def _listing(spec, **fields) -> dict:
    """A list entry without the empty optional fields."""
    if spec.title:
        fields["title"] = spec.title
    return {key: value for key, value in fields.items() if value not in (None, "")}


def _required_string(params: dict, key: str) -> str:
    value = params.get(key)
    if not isinstance(value, str) or not value:
        raise McpError(INVALID_PARAMS, f"Invalid params: {key} must be a non-empty string")
    return value


def _arguments(params: dict) -> dict:
    arguments = params.get("arguments", {})
    if not isinstance(arguments, dict):
        raise McpError(INVALID_PARAMS, "Invalid params: arguments must be an object")
    return arguments


class McpProtocolEngine:
    def __init__(
        self, tool_reg: ToolRegistry, res_reg: ResourceRegistry, prompt_reg: PromptRegistry
    ) -> None:
        self._tools = tool_reg
        self._resources = res_reg
        self._prompts = prompt_reg
        shared = {
            "tools/list": self._list_tools,
            "tools/call": self._call_tool,
            "resources/list": self._list_resources,
            "resources/templates/list": self._list_resource_templates,
            "resources/read": self._read_resource,
            "prompts/list": self._list_prompts,
            "prompts/get": self._get_prompt,
        }
        # 2025-11-25
        self._methods = {
            "initialize": self._initialize,
            "ping": lambda params, context: {},
            **shared,
        }
        # 2026-07-28
        self._stateless_methods = {"server/discover": self._discover, **shared}

    @staticmethod
    def needs_main_thread_dispatch(method: str) -> bool:
        """True if the method runs handlers that may touch FreeCAD documents.

        Everything else, ``server/discover`` included, only reads the registries.
        """
        return method in _MAIN_THREAD_METHODS

    def check_stateless_request(self, payload: dict) -> None:
        """Raise ``McpError`` if a 2026-07-28 request cannot be run at all.

        ``payload`` is a request with a string ``method``.
        """
        meta = request_meta(payload)
        version = meta.get(META_PROTOCOL_VERSION)
        if not isinstance(version, str):
            raise McpError(
                INVALID_PARAMS, f"Invalid params: _meta {META_PROTOCOL_VERSION} is required"
            )
        if version != STATELESS_PROTOCOL_VERSION:
            raise unsupported_version_error(version)
        if not isinstance(meta.get(META_CLIENT_CAPABILITIES), dict):
            raise McpError(
                INVALID_PARAMS, f"Invalid params: _meta {META_CLIENT_CAPABILITIES} is required"
            )
        if payload["method"] not in self._stateless_methods:
            raise McpError(METHOD_NOT_FOUND, "Method not found")

    def handle(self, payload: object, context: RequestContext | None = None) -> dict | None:
        """Answer one decoded JSON-RPC message.

        Returns None for notifications and for responses sent by the client. A
        request is served as 2026-07-28 if its body or ``context`` says so.
        """
        if isinstance(payload, list):
            return error_response(None, INVALID_REQUEST, "Invalid Request: batching not supported")
        if not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0":
            return error_response(None, INVALID_REQUEST, "Invalid Request")

        has_id = "id" in payload
        request_id = payload.get("id")
        if has_id and (isinstance(request_id, bool) or not isinstance(request_id, (str, int))):
            return error_response(None, INVALID_REQUEST, "Invalid Request: bad id")
        method = payload.get("method")
        if method is None and has_id and ("result" in payload or "error" in payload):
            return None
        if not isinstance(method, str):
            return error_response(request_id, INVALID_REQUEST, "Invalid Request: no method")
        if not has_id:
            # A notification is never answered, and never runs a request method.
            return None

        stateless = is_stateless_request(payload) or (
            context is not None and context.protocol_version == STATELESS_PROTOCOL_VERSION
        )
        try:
            if stateless:
                self.check_stateless_request(payload)
            handler = (self._stateless_methods if stateless else self._methods).get(method)
            if handler is None:
                raise McpError(METHOD_NOT_FOUND, "Method not found")
            params = payload.get("params", {})
            if not isinstance(params, dict):
                raise McpError(INVALID_PARAMS, "Invalid params: not an object")
            result = handler(params, context)
            if stateless:
                result = _complete_result(method, result)
        except McpError as error:
            code = error.code
            if stateless and code == RESOURCE_NOT_FOUND:
                code = INVALID_PARAMS
            return error_response(request_id, code, error.message, error.data)
        except Exception as error:
            _log_error(f"{method} failed: {type(error).__name__}: {error}")
            return error_response(request_id, INTERNAL_ERROR, "Internal error")
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    def _discover(self, params: dict, context) -> dict:
        return {
            "supportedVersions": list(SUPPORTED_PROTOCOL_VERSIONS),
            "capabilities": _capabilities(),
            "instructions": self._prompts.get_instructions(),
        }

    def _initialize(self, params: dict, context) -> dict:
        violation = _schema_violation(params, _INITIALIZE_PARAMS, "params")
        if violation:
            raise McpError(INVALID_PARAMS, f"Invalid params: {violation}")
        # The protocol requires answering with a supported version, whatever was asked.
        result = {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": _capabilities(),
            "serverInfo": _server_info(),
        }
        instructions = self._prompts.get_instructions()
        if instructions:
            result["instructions"] = instructions
        return result

    @staticmethod
    def _reject_cursor(params: dict) -> None:
        # Lists are complete, so this server never hands out a cursor.
        if params.get("cursor") is not None:
            raise McpError(INVALID_PARAMS, "Invalid params: unknown cursor")

    def _list_tools(self, params: dict, context) -> dict:
        self._reject_cursor(params)
        return {
            "tools": [
                _listing(
                    spec,
                    name=spec.name,
                    description=spec.description,
                    inputSchema=copy.deepcopy(spec.input_schema),
                    annotations=copy.deepcopy(spec.annotations),
                )
                for spec in self._tools.specs()
            ]
        }

    def _call_tool(self, params: dict, context) -> dict:
        name = _required_string(params, "name")
        spec = self._tools.get(name)
        if spec is None:
            raise McpError(INVALID_PARAMS, f"Invalid params: unknown tool {_clean_text(name)}")
        arguments = _arguments(params)
        violation = _schema_violation(arguments, spec.input_schema, "arguments")
        if violation:
            raise McpError(INVALID_PARAMS, f"Invalid params: {_clean_text(violation)}")

        arguments = _as_integers(arguments, spec.input_schema)

        try:
            result = spec.handler(arguments, context)
        except McpError:
            raise
        except Exception as error:
            _log_error(f"tool {name} failed: {type(error).__name__}: {error}")
            result = ToolResult.error(str(error) or type(error).__name__, type(error).__name__)
        if not isinstance(result, ToolResult):
            _log_error(f"tool {name} returned {type(result).__name__} instead of ToolResult")
            raise McpError(INTERNAL_ERROR, "Internal error: invalid tool result")
        return result.to_mcp()

    def _list_resources(self, params: dict, context) -> dict:
        self._reject_cursor(params)
        return {
            "resources": [
                _listing(
                    spec,
                    uri=spec.uri,
                    name=spec.name,
                    description=spec.description,
                    mimeType=spec.mime_type,
                )
                for spec in self._resources.specs()
            ]
        }

    def _list_resource_templates(self, params: dict, context) -> dict:
        self._reject_cursor(params)
        return {
            "resourceTemplates": [
                _listing(
                    spec,
                    uriTemplate=spec.uri_template,
                    name=spec.name,
                    description=spec.description,
                    mimeType=spec.mime_type,
                )
                for spec in self._resources.template_specs()
            ]
        }

    def _read_resource(self, params: dict, context) -> dict:
        uri = _required_string(params, "uri")
        resolved = self._resources.resolve(uri)
        if resolved is None:
            raise McpError(RESOURCE_NOT_FOUND, "Resource not found", {"uri": _clean_text(uri)})
        spec, variables = resolved
        if variables is None:
            value = spec.handler(uri, context)
        else:
            value = spec.handler(uri, variables, context)

        contents = {"uri": uri, "mimeType": spec.mime_type}
        if isinstance(value, str):
            contents["text"] = _clean_text(value)
        elif isinstance(value, bytes):
            contents["blob"] = base64.b64encode(value).decode("ascii")
        elif isinstance(value, (dict, list)):
            contents["text"] = _dump_json(value)
        else:
            raise McpError(INTERNAL_ERROR, "Internal error: invalid resource content")
        return {"contents": [contents]}

    def _list_prompts(self, params: dict, context) -> dict:
        self._reject_cursor(params)
        return {
            "prompts": [
                _listing(
                    spec,
                    name=spec.name,
                    description=spec.description,
                    arguments=[
                        {
                            "name": argument.name,
                            "description": argument.description,
                            "required": argument.required,
                        }
                        for argument in spec.arguments
                    ],
                )
                for spec in self._prompts.specs()
            ]
        }

    def _get_prompt(self, params: dict, context) -> dict:
        name = _required_string(params, "name")
        spec = self._prompts.get(name)
        if spec is None:
            raise McpError(INVALID_PARAMS, f"Invalid params: unknown prompt {_clean_text(name)}")
        arguments = _arguments(params)
        if not all(isinstance(value, str) for value in arguments.values()):
            raise McpError(INVALID_PARAMS, "Invalid params: prompt arguments must be strings")
        for argument in spec.arguments:
            if argument.required and argument.name not in arguments:
                raise McpError(INVALID_PARAMS, f"Invalid params: {argument.name} is required")

        messages = spec.handler(arguments, context)
        if isinstance(messages, str):
            messages = [{"role": "user", "content": {"type": "text", "text": messages}}]
        if isinstance(messages, list):
            messages = json.loads(_dump_json(messages))
        if not isinstance(messages, list) or not all(map(_is_prompt_message, messages)):
            raise McpError(INTERNAL_ERROR, "Internal error: invalid prompt messages")
        result = {"messages": messages}
        if spec.description:
            result["description"] = spec.description
        return result
