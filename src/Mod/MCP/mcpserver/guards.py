# SPDX-License-Identifier: LGPL-2.1-or-later

"""Workspace confinement and atomic mutation, shared by every tool module.

All tool modules that read or write a file, or change a document, go through this
module, so that the rules exist once.

Workspace
    A file path is accepted only inside the ``AllowedWorkspace`` setting. A
    relative path is relative to it. Root and target are made canonical with
    ``Path.resolve()`` and compared by path components. This assumes a **trusted
    local directory**: nothing else replaces a file or a directory by a symbolic
    link between the check and the use of the path. Such a concurrent (TOCTOU)
    race is not defended against.

Opening documents
    Restoring a FreeCAD document can run Python code (``PropertyPythonObject`` and
    ``FeaturePython`` proxies) and can open further documents (external links).
    Version 1 of ``open_document`` is therefore limited to **trusted native C++
    FreeCAD document types**: an archive that holds a Python proxy is refused, and
    so is one whose direct or indirect links leave the workspace. The archive is
    read through its local file headers in order, which is how FreeCAD reads it;
    the central directory, which could describe other content, is not used.
    One inert value is accepted: the GUI saves every native sketch with a
    ``TempoVis`` Python property holding JSON ``null``. It is allowed only in
    ``GuiDocument.xml``, in exactly that form, for the view provider of an object
    that ``Document.xml`` of the same archive declares once, as a native sketch.

Mutation
    ``transacted_mutation`` runs a change inside one undo transaction, recomputes,
    and aborts the transaction if anything fails.
"""

import contextlib
import datetime
import functools
import os
import struct
import tempfile
import xml.parsers.expat
import zlib
from collections.abc import Callable
from pathlib import Path

from mcpserver import agents, config, live, protocol

MAX_LINK_DEPTH = 8
MAX_ARCHIVES = 32
MAX_XML_BYTES = 16 * 1024 * 1024

_DOCUMENT_PARAMETERS = "User parameter:BaseApp/Preferences/Document"
_LOCAL_HEADER = struct.Struct("<4sHHHHHIIIHH")
_LOCAL_SIGNATURE = b"PK\x03\x04"
_END_SIGNATURES = (b"PK\x01\x02", b"PK\x05\x06")
# Encrypted entries and entries whose sizes follow the data cannot be read the way
# FreeCAD reads them.
_REFUSED_ZIP_FLAGS = 0x0001 | 0x0004 | 0x0008
_SKETCH_TYPE = "Sketcher::SketchObject"
_SKETCH_VIEW_TYPE = "SketcherGui::ViewProviderSketch"
_OBJECT_PATH = ["Document", "Objects", "Object"]
_VIEW_PROVIDER_PATH = ["Document", "ViewProviderData", "ViewProvider"]
_TEMPOVIS_PATH = [*_VIEW_PROVIDER_PATH, "Properties", "Property"]
# The only content of an idle TempoVis: JSON null, without a module or a class.
_NULL_PYTHON = {"value": "bnVsbA==", "encoded": "yes", "json": "yes"}


class GuardError(Exception):
    """A refused or failed operation, reported to the client as a tool error."""

    def __init__(self, code: str, message: str, details: dict | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details


def tool_handler(handler: Callable) -> Callable:
    """Turn ``handler(arguments) -> dict`` into an MCP tool handler.

    The result also tells what other agents have changed in the meantime.
    """

    @functools.wraps(handler)
    def run(arguments: dict, context) -> protocol.ToolResult:
        try:
            with agents.working(context) as agent, live.tool_call(context):
                result = handler(arguments)
                news = agents.team.news(agent)
                if news is not None:
                    result = {**result, "work_of_others": news}
                return protocol.ToolResult(result)
        except GuardError as error:
            return protocol.ToolResult.error(error.message, error.code, error.details)

    return run


# ---------------------------------------------------------------------------
# Workspace confinement


def workspace_root() -> Path:
    """Return the canonical allowed workspace, or raise ``GuardError``."""
    try:
        workspace = config.load_settings().allowed_workspace
    except config.ConfigError as error:
        raise GuardError("CONFIG_INVALID", str(error)) from error
    if not workspace:
        raise GuardError(
            "WORKSPACE_NOT_CONFIGURED",
            "no allowed workspace is configured; set it in Preferences -> General -> MCP",
        )
    try:
        root = Path(workspace).resolve()
        is_directory = root.is_dir()
    except (OSError, RuntimeError, ValueError) as error:
        raise GuardError("WORKSPACE_MISSING", f"the workspace cannot be used: {error}") from error
    if not is_directory:
        raise GuardError("WORKSPACE_MISSING", f"the workspace is not a directory: {workspace}")
    return root


def _resolve(path: str | Path) -> Path:
    try:
        return Path(path).resolve()
    except (OSError, RuntimeError, ValueError) as error:
        raise GuardError("INVALID_PATH", f"the path cannot be resolved: {error}") from error


def resolve_workspace_path(path: str) -> Path:
    """Return the canonical form of ``path``, which must be inside the workspace.

    A relative path is relative to the workspace. Nothing is created or changed.
    """
    root = workspace_root()
    if not isinstance(path, str) or not path or "\0" in path:
        raise GuardError("INVALID_PATH", "the path must be a non-empty string")
    target = _resolve(os.path.join(root, path))
    if not target.is_relative_to(root):
        raise GuardError(
            "PATH_OUTSIDE_WORKSPACE", f"{path} is outside the allowed workspace {root}"
        )
    return target


def _checks_extension() -> bool:
    import FreeCAD

    return FreeCAD.ParamGet(_DOCUMENT_PARAMETERS).GetBool("CheckExtension", True)


def document_file_name(path: str) -> str:
    """Return the file name FreeCAD would save ``path`` as.

    Mirrors ``checkFileName`` in ``src/App/Document.cpp``, which appends the
    ``.FCStd`` extension unless the user switched that off.
    """
    if not _checks_extension():
        return path
    lower = path.lower()
    for suffix in (".fcbak.fcstd", ".fcbak"):
        if lower.endswith(suffix):
            return path[: -len(suffix)] + ".FCStd"
    dot = path.rfind(".")
    if dot >= 0 and path[dot + 1 :].lower() == "fcstd":
        return path
    return path + ("FCStd" if dot >= 0 and dot == len(path) - 1 else ".FCStd")


# ---------------------------------------------------------------------------
# Publishing files


def publish_file(target: Path, write: Callable[[str], None], *, overwrite: bool = False) -> None:
    """Create or replace ``target`` as a whole, or leave everything as it was.

    ``target`` is a path returned by ``resolve_workspace_path``. ``write`` is
    given a path of the same file name in a new directory next to ``target``,
    which is removed afterwards with whatever else was written there. The file is
    then moved over ``target`` in one step.
    """
    if target.is_dir():
        raise GuardError("INVALID_PATH", f"{target} is a directory")
    if target.exists():
        if not overwrite:
            raise GuardError("FILE_EXISTS", f"{target} exists; pass overwrite=true to replace it")
        if not os.access(target, os.W_OK):
            raise GuardError("FILE_NOT_WRITABLE", f"{target} is write protected")
    if not target.parent.is_dir():
        raise GuardError("DIRECTORY_MISSING", f"the directory {target.parent} does not exist")
    try:
        with tempfile.TemporaryDirectory(
            prefix=".mcp-publish-", dir=target.parent, ignore_cleanup_errors=True
        ) as directory:
            temporary = os.path.join(directory, target.name)
            write(temporary)
            if not os.path.isfile(temporary) or not os.path.getsize(temporary):
                raise GuardError("WRITE_FAILED", f"nothing was written for {target}")
            os.replace(temporary, target)
    except GuardError:
        raise
    except Exception as error:
        raise GuardError("WRITE_FAILED", f"{target} could not be written: {error}") from error


def _gui_document(document):
    import FreeCAD

    if not FreeCAD.GuiUp:
        return None
    import FreeCADGui

    return FreeCADGui.getDocument(document.Name)


def publish_document(document, path: str | None = None, *, overwrite: bool = False) -> Path:
    """Save ``document`` inside the workspace and return the file written.

    Without ``path`` the document is saved to its own file, which must be inside
    the workspace. A ``path`` naming another existing file needs ``overwrite``.
    On failure the destination, ``FileName`` and ``Label`` stay as they were.
    """
    workspace_root()
    if document.Partial:
        raise GuardError("PARTIAL_DOCUMENT", "a partially loaded document cannot be saved")
    current = document.FileName
    if path is None:
        if not current:
            raise GuardError("NO_FILE_NAME", "the document has never been saved; pass a path")
        target = resolve_workspace_path(current)
        own_file = True
    else:
        if not isinstance(path, str) or not path:
            raise GuardError("INVALID_PATH", "the path must be a non-empty string")
        target = resolve_workspace_path(document_file_name(path))
        # A symbolic link can lead from a document name to any other file.
        if _checks_extension() and target.suffix.lower() != ".fcstd":
            raise GuardError("INVALID_PATH", f"{target} is not a .FCStd file")
        own_file = bool(current) and _resolve(current) == target

    gui_document = _gui_document(document)
    modified = gui_document.Modified if gui_document else None
    # saveCopy leaves out what save() and saveAs() set, so it is set here first.
    previous = {
        name: getattr(document, name)
        for name in ("FileName", "Label", "LastModifiedDate", "TipName")
    }

    def write(temporary: str) -> None:
        now = datetime.datetime.now(datetime.timezone.utc)
        document.LastModifiedDate = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        tip = getattr(document, "Tip", None)
        if tip is not None:
            document.TipName = tip.Name
        if not own_file:
            document.Label = target.stem
        document.saveCopy(temporary)
        # Before the file is moved into place, so that the move is the last step.
        document.FileName = str(target)

    try:
        publish_file(target, write, overwrite=overwrite or own_file)
    except BaseException:
        for name, value in previous.items():
            if getattr(document, name) != value:
                setattr(document, name, value)
        if gui_document:
            gui_document.Modified = modified
        raise
    if gui_document:
        # Quitting must not ask about changes that are on disk.
        gui_document.Modified = False
    return target


# ---------------------------------------------------------------------------
# Checking a document archive before it is opened


def _invalid_archive(path: Path, reason: str) -> GuardError:
    return GuardError("INVALID_ARCHIVE", f"{path} is not a usable FreeCAD document: {reason}")


def _untrusted_proxy(path: Path) -> GuardError:
    return GuardError(
        "UNTRUSTED_PYTHON_PROXY",
        f"{path} holds Python proxy objects, which run Python code when loaded. This server "
        "only opens native FreeCAD document types. If you trust the file, open it yourself "
        "in FreeCAD (File -> Open).",
        {"file": str(path)},
    )


def _link_outside(path: Path, link: str) -> GuardError:
    return GuardError(
        "EXTERNAL_LINK_OUTSIDE_WORKSPACE",
        f"{path} links to {link}, which is outside the allowed workspace",
        {"file": str(path), "link": link},
    )


def _inflate(stream, path: Path, method: int, compressed: int, size: int, limit: int) -> bytes:
    """Return the entry that starts at the position of ``stream``."""
    too_large = GuardError(
        "ARCHIVE_LIMIT_EXCEEDED", f"{path} holds more than {limit} bytes of XML in one entry"
    )
    # Deflate never grows data by more than a few bytes per block.
    if compressed > limit + limit // 1000 + 64 or (method == 0 and size > limit):
        raise too_large
    data = stream.read(compressed)
    if len(data) != compressed:
        raise _invalid_archive(path, "truncated entry")
    if method == 0:
        if size != compressed:
            raise _invalid_archive(path, "inconsistent entry sizes")
        return data
    inflater = zlib.decompressobj(-zlib.MAX_WBITS)
    try:
        text = inflater.decompress(data, limit + 1)
    except zlib.error as error:
        raise _invalid_archive(path, "damaged compressed data") from error
    if len(text) > limit:
        raise too_large
    if not inflater.eof or inflater.unused_data:
        raise _invalid_archive(path, "inconsistent compressed data")
    return text


def _xml_entries(path: Path, limit: int) -> list[bytes]:
    """Return ``Document.xml`` and, after it, every ``GuiDocument.xml`` of the archive.

    FreeCAD parses the first entry as the document, whatever its name, and then
    reads the following local headers in order.
    """
    entries = []
    position = 0
    with open(path, "rb") as stream:
        while True:
            stream.seek(position)
            header = stream.read(_LOCAL_HEADER.size)
            if position and header[:4] in _END_SIGNATURES:
                return entries
            if len(header) != _LOCAL_HEADER.size or header[:4] != _LOCAL_SIGNATURE:
                raise _invalid_archive(path, "not a zip archive")
            fields = _LOCAL_HEADER.unpack(header)
            flags, method = fields[2], fields[3]
            compressed, size, name_length, extra_length = fields[7:]
            if flags & _REFUSED_ZIP_FLAGS or method not in (0, 8):
                raise _invalid_archive(path, "unsupported zip features")
            if 0xFFFFFFFF in (compressed, size):
                raise _invalid_archive(path, "zip64 entries are not supported")
            name = stream.read(name_length)
            data_start = position + _LOCAL_HEADER.size + name_length + extra_length
            if not position and name != b"Document.xml":
                raise _invalid_archive(path, "Document.xml is not the first entry")
            if not position or name == b"GuiDocument.xml":
                stream.seek(data_start)
                entries.append(_inflate(stream, path, method, compressed, size, limit))
            position = data_start + compressed


def _linked_files(
    path: Path, text: bytes, sketches: set[str] | None = None
) -> tuple[list[str], set[str]]:
    """Scan one XML entry, refusing Python proxies, and return ``(links, sketches)``.

    ``links`` are the external link targets. Without ``sketches`` the entry is
    ``Document.xml``, which may hold no Python value at all, and the returned set
    names its native sketches. With that set the entry is a ``GuiDocument.xml``,
    where the view provider of such a sketch may hold the inert ``TempoVis``.
    """
    links = []
    stack = []
    declared = {}  # object name -> may be a native sketch; False once declared twice
    owner = None  # the name of the enclosing view provider
    values = None  # inside an accepted TempoVis: how many Python elements it has

    def start_element(name: str, attributes: dict) -> None:
        nonlocal owner, values
        # FreeCAD matches local names, and never writes a prefix itself.
        if ":" in name or any(":" in key for key in attributes):
            raise _invalid_archive(path, "XML namespaces are not supported")
        stack.append(name)
        if values is not None:
            # One <Python>, directly in the property, with nothing inside it.
            direct = len(stack) == len(_TEMPOVIS_PATH) + 1
            if not direct or values or name != "Python" or attributes != _NULL_PYTHON:
                raise _untrusted_proxy(path)
            values = 1
            return
        if stack == _VIEW_PROVIDER_PATH:
            owner = attributes.get("name")
        if name == "Python":
            raise _untrusted_proxy(path)
        if name != "_Property" and attributes.get("type") == "App::PropertyPythonObject":
            if not (
                sketches is not None
                and stack == _TEMPOVIS_PATH
                and owner in sketches
                and attributes.get("name") == "TempoVis"
                # Any further attribute would describe a dynamic property.
                and attributes.keys() <= {"name", "type", "status"}
            ):
                raise _untrusted_proxy(path)
            values = 0
        if name in ("Object", "ViewProvider") and any(
            "Python" in attributes.get(key, "") for key in ("type", "ViewType")
        ):
            raise _untrusted_proxy(path)
        if sketches is None and stack == _OBJECT_PATH:
            key = attributes.get("name")
            declared[key] = (
                key not in declared
                and attributes.get("type") == _SKETCH_TYPE
                and attributes.get("ViewType", _SKETCH_VIEW_TYPE) == _SKETCH_VIEW_TYPE
            )
        if name == "XLink" and attributes.get("file"):
            links.append(attributes["file"])

    def end_element(name: str) -> None:
        nonlocal values
        if values is not None and stack == _TEMPOVIS_PATH:
            if not values:
                raise _untrusted_proxy(path)
            values = None
        stack.pop()

    def character_data(data: str) -> None:
        if values is not None and data.strip(" \t\r\n"):
            raise _untrusted_proxy(path)

    def start_doctype(*args) -> None:
        raise _invalid_archive(path, "document type declarations are not supported")

    parser = xml.parsers.expat.ParserCreate()
    parser.StartElementHandler = start_element
    parser.EndElementHandler = end_element
    parser.CharacterDataHandler = character_data
    parser.StartDoctypeDeclHandler = start_doctype
    try:
        parser.Parse(text, True)
    except (xml.parsers.expat.ExpatError, LookupError, ValueError) as error:
        raise _invalid_archive(path, f"invalid XML: {error}") from error
    return links, {name for name, native in declared.items() if native and name}


def check_document_archive(
    path: Path,
    *,
    max_depth: int = MAX_LINK_DEPTH,
    max_archives: int = MAX_ARCHIVES,
    max_xml_bytes: int = MAX_XML_BYTES,
) -> tuple[Path, ...]:
    """Raise ``GuardError`` unless ``path`` and all it links to may be opened.

    ``path`` is a path returned by ``resolve_workspace_path``. Returns the
    canonical paths of the archives that were checked.
    """
    root = workspace_root()
    # An archive is identified by its file and by the directory it was reached
    # through, because a relative link can be resolved against either.
    first = (path, path.parent)
    visited = {first}
    pending = [(path, 0)]
    checked = []
    for archive, depth in pending:  # grows while it is walked: breadth first
        real = _resolve(archive)
        checked.append(real)
        try:
            texts = _xml_entries(real, max_xml_bytes)
        except OSError as error:
            raise _invalid_archive(real, f"cannot be read: {error.strerror}") from error
        # Each archive's own objects decide what its GuiDocument.xml may hold.
        links, sketches = _linked_files(real, texts[0])
        for text in texts[1:]:
            links += _linked_files(real, text, sketches)[0]
        bases = {real.parent, _resolve(archive.parent)}
        for link in links:
            if "://" in link or "\0" in link:
                raise _link_outside(real, link)
            for base in bases:
                joined = os.path.join(base, link)
                # FreeCAD removes ".." from the text before it opens the file.
                cleaned = Path(os.path.normpath(joined))
                target = _resolve(cleaned)
                if not (target.is_relative_to(root) and _resolve(joined).is_relative_to(root)):
                    raise _link_outside(real, link)
                key = (target, _resolve(cleaned.parent))
                if key in visited or not target.is_file():
                    continue
                if depth + 1 > max_depth or len(visited) >= max_archives:
                    raise GuardError(
                        "ARCHIVE_LIMIT_EXCEEDED",
                        f"the external links of {path} are too deep or too many",
                        {"max_depth": max_depth, "max_archives": max_archives},
                    )
                visited.add(key)
                pending.append((cleaned, depth + 1))
    return tuple(dict.fromkeys(checked))


# ---------------------------------------------------------------------------
# Transactions and recompute


def require_no_transaction(document) -> None:
    """Raise ``ACTIVE_TRANSACTION`` if someone else has a transaction open or booked.

    A booked transaction has no changes yet, so ``HasPendingTransaction`` does not
    show it, and opening another one would end it.
    """
    import FreeCAD

    if (
        document.getBookedTransactionID() != 0
        or document.HasPendingTransaction
        or FreeCAD.getActiveTransaction() is not None
    ):
        raise GuardError(
            "ACTIVE_TRANSACTION",
            f"a transaction is open in {document.Name}; finish or cancel it first",
        )


def invalid_objects(document) -> dict[str, str]:
    """Return ``{name: status text}`` of the objects that failed to recompute."""
    return {obj.Name: obj.getStatusString() for obj in document.Objects if "Invalid" in obj.State}


def _touched_names(document, created: set[str]) -> set[str]:
    """Return the objects the next recompute can change."""
    touched = set()
    for obj in document.Objects:
        if obj.Name in created or "Touched" in obj.State:
            touched.add(obj.Name)
            touched.update(
                other.Name for other in obj.InListRecursive if other.Document == document
            )
    return touched


def recompute_and_inspect(
    document, *, invalid_before: dict[str, str], created: set[str] = frozenset(), tolerated=()
) -> dict:
    """Recompute and return ``recompute_count``, ``errors`` and ``warnings``.

    A failure that was already there with the same text, or that belongs to an
    object in ``tolerated``, is a warning. Every other one is an error, and so is
    an invalid shape of an object that was created or touched.
    """
    touched = _touched_names(document, created)
    count = document.recompute()
    errors = []
    warnings = []
    if document.RecomputesFrozen:
        warnings.append({"message": "recomputes are frozen, so the result was not checked"})
    if count < 0:
        errors.append({"message": "the recompute failed"})
    for obj in document.Objects:
        if "Invalid" in obj.State:
            message = obj.getStatusString()
            known = obj.Name in tolerated or invalid_before.get(obj.Name) == message
            (warnings if known else errors).append({"object": obj.Name, "message": message})
        elif obj.Name in touched and obj.Name not in tolerated:
            shape = getattr(obj, "Shape", None)
            if hasattr(shape, "isNull") and not shape.isNull() and not shape.isValid():
                errors.append({"object": obj.Name, "message": "the shape is not valid"})
    return {"recompute_count": count, "errors": errors, "warnings": warnings}


def history_counts(document) -> dict:
    return {"undo_count": document.UndoCount, "redo_count": document.RedoCount}


def transacted_mutation(
    document,
    tool_name: str,
    mutate: Callable[[], object],
    *,
    allow_clear_redo: bool = False,
    tolerated=(),
    edited=None,
) -> tuple[object, dict]:
    """Run ``mutate()`` as one undo step and return ``(its result, summary)``.

    Nothing is run if a transaction is already open, or if there is redo history
    and ``allow_clear_redo`` is false: FreeCAD drops that history at the first
    change, also when the change is then aborted. A failure of ``mutate`` or of
    the recompute aborts the transaction and raises ``GuardError``. A live build
    shows the sketch ``edited`` in its editor meanwhile.
    """
    require_no_transaction(document)
    if document.Partial:
        raise GuardError("PARTIAL_DOCUMENT", "a partially loaded document cannot be changed")
    if document.RedoCount > 0 and not allow_clear_redo:
        raise GuardError(
            "REDO_HISTORY_PRESENT",
            "this change would discard the redo history; pass allow_clear_redo=true to accept that",
            history_counts(document),
        )

    # Only now: the editor recomputes when it closes, which can drop the redo history.
    live.announce(document, tool_name)
    with live.editing(edited):
        value, summary, created = _run_transaction(document, tool_name, mutate, tolerated)
    summary.update(history_counts(document))
    live.reveal(document, created)
    return value, summary


def _run_transaction(document, tool_name: str, mutate, tolerated) -> tuple[object, dict, set]:
    invalid_before = invalid_objects(document)
    names_before = {obj.Name for obj in document.Objects}
    document.openTransaction(agents.step_name(tool_name))
    if document.getBookedTransactionID() == 0:
        raise GuardError("TRANSACTION_UNAVAILABLE", "FreeCAD did not open a transaction")
    try:
        value = mutate()
        created = {obj.Name for obj in document.Objects} - names_before
        changed = created | {obj.Name for obj in document.Objects if "Touched" in obj.State}
        summary = recompute_and_inspect(
            document, invalid_before=invalid_before, created=created, tolerated=tolerated
        )
        if summary["errors"]:
            first = summary["errors"][0]
            raise GuardError(
                "RECOMPUTE_FAILED",
                f"{first.get('object', document.Name)}: {first['message']}",
                summary,
            )
        document.commitTransaction()
    except BaseException as error:
        document.abortTransaction()
        rolled_back = document.getBookedTransactionID() == 0
        # Abort restores the properties, not the error state of the objects.
        # A failure here must not hide why the change failed.
        with contextlib.suppress(Exception):
            document.recompute()
        if not isinstance(error, Exception):
            raise
        if isinstance(error, GuardError):
            code, message, details = error.code, error.message, dict(error.details or {})
        else:
            code, message, details = "MUTATION_FAILED", f"{type(error).__name__}: {error}", {}
        details.update(history_counts(document), rolled_back=rolled_back)
        raise GuardError(code, message, details) from error
    agents.team.record(agents.current(), document.Name, tool_name, changed)
    return value, summary, created
