# SPDX-License-Identifier: LGPL-2.1-or-later

"""Run document requests on the FreeCAD main thread, one at a time.

An executor is the ``executor(context, fn)`` hook of the HTTP transport: it
returns ``fn()`` or raises ``McpError``. ``QtMainThreadDispatcher`` serves live
HTTP requests in the desktop application. ``DirectExecutor`` runs ``fn`` on the
calling thread and is only for synchronous headless handlers and unit tests.

Both check, right before ``fn`` runs, that the request is still allowed: its token
is still the current one, no task dialog or edit mode is in the way of a change,
and its target document is still the one that was open when it was queued. The
deadline is looked at after those checks, so that nothing starts late, and a
request that is then too late has timed out, whatever the checks said. A call
that has started is never interrupted.

Failures carry their name in ``data["error"]``: ``QUEUE_TIMEOUT``,
``EXECUTION_TIMEOUT``, ``UNAUTHORIZED``, ``BUSY``, ``DOCUMENT_STALE``,
``SERVER_STOPPING`` and ``PAUSED``.
"""

import functools
import itertools
import threading
import time
from collections.abc import Callable

from PySide6 import QtCore

from mcpserver import config, protocol

# JSON-RPC codes of the range that is free for implementations.
ERROR_CODES = {
    "QUEUE_TIMEOUT": -32010,
    "EXECUTION_TIMEOUT": -32011,
    "UNAUTHORIZED": -32012,
    "BUSY": -32013,
    "DOCUMENT_STALE": -32014,
    "SERVER_STOPPING": -32015,
    "PAUSED": -32016,
}

_ERROR_TEXT = {
    "QUEUE_TIMEOUT": "the request waited too long and was not run",
    "EXECUTION_TIMEOUT": "the request did not finish in time; FreeCAD does not interrupt it",
    "UNAUTHORIZED": "access was revoked or the server disabled before the request could run",
    "BUSY": "a task dialog or edit mode is open in FreeCAD; the request was not run",
    "DOCUMENT_STALE": "the document was closed or replaced before the request could run",
    "SERVER_STOPPING": "the server is stopping; the request was not run",
    "PAUSED": "the user paused the work of AI clients in FreeCAD; the request was not run. "
    "Wait for the user to resume, then send it again",
}


def _failure(name: str) -> protocol.McpError:
    return protocol.McpError(ERROR_CODES[name], f"{name}: {_ERROR_TEXT[name]}", {"error": name})


# ---------------------------------------------------------------------------
# Document lifetime identity
#
# A document name is reused after a close, so every opened document gets a number
# that is never given out again. FreeCAD reports openings and closings on the main
# thread; other threads only read the map.

_generation_lock = threading.Lock()
_generations: dict[str, int] = {}
_next_generation = itertools.count(1)
_observer = None


class _DocumentObserver:
    def slotCreatedDocument(self, document) -> None:
        with _generation_lock:
            _generations[document.Name] = next(_next_generation)

    def slotDeletedDocument(self, document) -> None:
        with _generation_lock:
            _generations.pop(document.Name, None)


def _install_document_observer() -> None:
    """Start tracking documents, those already open included. Main thread only."""
    global _observer
    if _observer is not None:
        return
    import FreeCAD

    observer = _DocumentObserver()
    FreeCAD.addDocumentObserver(observer)
    with _generation_lock:
        _generations.clear()
        for name in FreeCAD.listDocuments():
            _generations[name] = next(_next_generation)
    _observer = observer


def _snapshot_generation(doc_name: str | None) -> int:
    """Read the map without calling FreeCAD, so that any thread may use it."""
    with _generation_lock:
        return _generations.get(doc_name, 0)


def get_document_generation(doc_name: str) -> int:
    """Return the generation of the open document ``doc_name``, or 0 if it is not open.

    The first call starts the tracking and must be made on the main thread.
    """
    _install_document_observer()
    return _snapshot_generation(doc_name)


# ---------------------------------------------------------------------------
# Checks made right before a request runs


def _gui_is_busy(doc_name: str | None) -> bool:
    """True if the user is in a task dialog or edit mode that a change would disturb."""
    import FreeCAD

    if not FreeCAD.GuiUp:
        return False
    import FreeCADGui

    documents = [FreeCADGui.activeDocument()]
    if doc_name in FreeCAD.listDocuments():
        documents.append(FreeCADGui.getDocument(doc_name))
    if FreeCADGui.Control.activeDialog():
        return True
    return any(
        FreeCADGui.Control.activeDialog(document) or document.getInEdit() is not None
        for document in documents
        if document is not None
    )


def _check_still_allowed(
    auth_store: config.AuthStore, context: protocol.RequestContext, generation: int
) -> None:
    """Raise ``McpError`` if the request must no longer run.

    ``generation`` is that of the target document when the request was queued, or
    0 if there was none.
    """
    ok, version = auth_store.verify_token(context.token)
    if not ok or version != context.token_version:
        raise _failure("UNAUTHORIZED")
    if context.mutates and _gui_is_busy(context.target_doc_name):
        raise _failure("BUSY")
    if generation and _snapshot_generation(context.target_doc_name) != generation:
        raise _failure("DOCUMENT_STALE")


# ---------------------------------------------------------------------------
# Executors


class DirectExecutor:
    """Run a request on the calling thread, which must be the main thread."""

    def __init__(self, auth_store: config.AuthStore) -> None:
        _install_document_observer()
        self._auth_store = auth_store

    def __call__(self, context: protocol.RequestContext, fn: Callable):
        generation = _snapshot_generation(context.target_doc_name)
        try:
            _check_still_allowed(self._auth_store, context, generation)
        finally:
            # Also when the checks refuse: expiry comes first.
            if time.monotonic() > context.deadline:
                raise _failure("QUEUE_TIMEOUT")
        return fn()


class _WorkItem:
    """One queued request and the box its outcome is put in."""

    def __init__(self, context: protocol.RequestContext, fn: Callable) -> None:
        self.context = context
        self.fn = fn
        self.generation = _snapshot_generation(context.target_doc_name)
        self.done = threading.Event()
        self.result = None
        self.error: BaseException | None = None
        self.answered = False  # result or error is what the caller gets

    def fail(self, error: BaseException) -> None:
        self.error = error
        self.answered = True
        self.done.set()


_WORK_EVENT = QtCore.QEvent.Type(QtCore.QEvent.registerEventType())


class _WorkEvent(QtCore.QEvent):
    def __init__(self, item: _WorkItem) -> None:
        super().__init__(_WORK_EVENT)
        self.item = item


class _Opening:
    """The time from one opening of a dispatcher to the next ``shutdown``."""

    def __init__(self) -> None:
        self.closed_as: str | None = None  # the failure given once it is over


class QtMainThreadDispatcher(QtCore.QObject):
    """Run requests of other threads on the Qt main thread, one at a time.

    Create it on the main thread. It is owned by the application object, because
    the last Python reference to it can be dropped by an HTTP thread. It is never
    deleted: after ``deleteLater`` the process aborts at exit (PySide 6.11). So one
    dispatcher serves every restart of a listener: ``open`` starts accepting again
    after ``shutdown``.
    """

    # A call can run its own event loop. The events that arrive then are held
    # back, for every dispatcher, until the call has returned.
    _executing = False
    _held_back: list = []

    def __init__(self, auth_store: config.AuthStore) -> None:
        application = QtCore.QCoreApplication.instance()
        if application is None or QtCore.QThread.currentThread() != application.thread():
            raise RuntimeError("the dispatcher must be created on the Qt main thread")
        super().__init__(application)
        _install_document_observer()
        self._auth_store = auth_store
        self._lock = threading.Lock()
        self._pending: list[_WorkItem] = []  # queued, the callback has not started
        self._running = False  # a callback is running
        self._paused = False
        # Called on the main thread when a call starts or ends.
        self.on_activity: Callable[[], None] | None = None
        # Called on the main thread, during a call, with the context of one that waits.
        self.on_waiting: Callable[[protocol.RequestContext], None] | None = None
        self._opening = _Opening()
        self._owner_thread = threading.get_ident()

    def open(self) -> Callable:
        """Accept requests, and return the executor of this opening.

        After ``shutdown`` that executor stays closed, also when the dispatcher is
        opened again: a thread of an old listener can never queue anything.
        """
        with self._lock:
            if self._opening.closed_as is not None:
                self._opening = _Opening()
            return functools.partial(self._submit, self._opening)

    def __call__(self, context: protocol.RequestContext, fn: Callable):
        """Queue ``fn`` and wait for it until ``context.deadline``."""
        return self._submit(self._opening, context, fn)

    def _submit(self, opening: _Opening, context: protocol.RequestContext, fn: Callable):
        if threading.get_ident() == self._owner_thread:
            raise RuntimeError("waiting on the main thread for the main thread would never end")
        item = _WorkItem(context, fn)
        with self._lock:
            if opening.closed_as is not None:
                raise _failure(opening.closed_as)
            self._pending.append(item)
        self._post(item)

        item.done.wait(max(0.0, context.deadline - time.monotonic()))
        with self._lock:
            if item in self._pending:
                self._pending.remove(item)
                raise _failure("PAUSED" if self._paused else "QUEUE_TIMEOUT")
        # It was refused, or its call has started. This thread can resume long
        # after the deadline, so what counts is when the call finished.
        if not item.answered:
            raise _failure("EXECUTION_TIMEOUT")
        if item.error is not None:
            raise item.error
        return item.result

    def load(self) -> tuple[int, bool]:
        """Return the number of queued and running calls, and whether one is running."""
        with self._lock:
            return len(self._pending) + self._running, self._running

    @property
    def paused(self) -> bool:
        return self._paused

    def pause(self) -> None:
        """Start no further call. A running one ends, and the others wait for ``resume``.

        A call whose time runs out meanwhile fails with ``PAUSED``.
        """
        with self._lock:
            self._paused = True

    def resume(self) -> None:
        with self._lock:
            self._paused = False
            waiting = list(self._pending)
        for item in waiting:
            # An item that is posted twice runs once: it is then no longer pending.
            self._post(item)

    def shutdown(self, reason: str = "SERVER_STOPPING") -> None:
        """Fail everything that has not started with ``reason`` and accept nothing more.

        Does not wait for a call that is running.
        """
        with self._lock:
            if self._opening.closed_as is not None:
                return
            self._opening.closed_as = reason
            # Under the lock: a caller that finds its item gone finds the reason.
            for item in self._pending:
                item.fail(_failure(reason))
            self._pending.clear()

    def _post(self, item: _WorkItem) -> None:
        QtCore.QCoreApplication.postEvent(self, _WorkEvent(item))

    def event(self, event: QtCore.QEvent) -> bool:
        if event.type() != _WORK_EVENT:
            return super().event(event)
        self._process(event.item)
        return True

    def _process(self, item: _WorkItem) -> None:
        shared = QtMainThreadDispatcher
        if shared._executing:
            shared._held_back.append((self, item))
            if self.on_waiting is not None:
                self.on_waiting(item.context)
            return
        shared._executing = True
        try:
            self._run(item)
        finally:
            shared._executing = False
            held_back, shared._held_back = shared._held_back, []
            for dispatcher, waiting in held_back:
                dispatcher._post(waiting)

    def _run(self, item: _WorkItem) -> None:
        """Check ``item`` and run it, unless it is gone or too late.

        It stays pending during the checks, so that the caller or ``shutdown`` can
        still take it back.
        """
        with self._lock:
            if self._paused or item not in self._pending:
                return
        refusal = None
        try:
            _check_still_allowed(self._auth_store, item.context, item.generation)
        except BaseException as error:  # handed to the waiting thread
            refusal = error

        with self._lock:
            if item not in self._pending:
                return
            self._pending.remove(item)
            if time.monotonic() > item.context.deadline:
                refusal = _failure("QUEUE_TIMEOUT")
            if refusal is not None:
                item.fail(refusal)
                return
            self._running = True

        self._report_activity()
        try:
            item.result = item.fn()
        except BaseException as error:  # handed to the waiting thread
            item.error = error
        finally:
            item.answered = time.monotonic() <= item.context.deadline
            with self._lock:
                self._running = False
            item.done.set()
            self._report_activity()

    def _report_activity(self) -> None:
        if self.on_activity is not None:
            self.on_activity()
