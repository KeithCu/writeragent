# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Per-send cancellation scopes and agent activity tracking.

Exposes SendCancellation, agent_session, send_scope, and stop-checking primitives.
"""

from __future__ import annotations

import logging
import threading
from contextlib import contextmanager
from contextvars import ContextVar, Token
from typing import TYPE_CHECKING, Any, Callable, ClassVar, Protocol

if TYPE_CHECKING:
    from collections.abc import Generator
    from plugin.framework.queue_executor import MainThread

log = logging.getLogger(__name__)

_AGENT_ACTIVE_LOCK = threading.Lock()
# Scopes whose agent_session has not exited yet (identity, under the lock).
_AGENT_OPEN_SCOPES: list[SendCancellation] = []
_current_send_cancellation: ContextVar[SendCancellation | None] = ContextVar("current_send_cancellation", default=None)


class ScopeUnset:
    """Marker: enqueue reads the current send instead of a caller-supplied scope."""


# ``_enqueue_work`` reads the current send unless the caller passes the scope
# that was current when a pending post was stored.
SCOPE_UNSET = ScopeUnset()


class CancellableClient(Protocol):
    def stop(self) -> None: ...


class SendCancelled(Exception):
    """Raised when main-thread work is skipped because the user stopped the send."""


ApprovalCallback = Callable[[str, str, Any], Any]


def unpack_approval(result: Any) -> tuple[bool, str | None]:
    """Unpack an approval result into (proceed, optional_query_override)."""
    if isinstance(result, tuple):
        proceed = bool(result[0])
        override = str(result[1]) if len(result) > 1 and result[1] is not None else None
        return proceed, override
    return bool(result), None


def acquire_unless_cancelled(lock: threading.Lock, cancel: SendCancellation | None) -> bool:
    """Acquire *lock*, polling Stop every 50 ms; return False if cancelled before acquiring."""
    if is_cancelled(cancel):
        return False
    if lock.acquire(blocking=False):
        return True
    while not lock.acquire(timeout=0.05):
        if is_cancelled(cancel):
            return False
    return True


def wait_for_approval(event: threading.Event, cancel: SendCancellation | None, timeout: float = 0.2) -> bool:
    """Block until *event* is set, or the send is stopped.

    A set event wins a race with stop.
    """
    while not event.is_set():
        if is_cancelled(cancel):
            return False
        event.wait(timeout)
    return True


class SendCancellation:
    """Per-send cancellation: flag, registered HTTP clients, and optional hooks."""

    def __init__(self) -> None:
        self._cancelled: threading.Event = threading.Event()
        self._lock: threading.Lock = threading.Lock()
        self._hooks: list[Callable[[], None]] = []
        self._executors: list[MainThread] = []

    def is_cancelled(self) -> bool:
        return self._cancelled.is_set()

    def bind_executor(self, executor: MainThread) -> None:
        """Track a :class:`MainThread` whose pending work Stop must cancel."""
        with self._lock:
            if executor not in self._executors:
                self._executors.append(executor)

    def register_client(self, client: CancellableClient) -> None:
        # Resolve .stop() at registration time so cancel() only needs one list of
        # plain callables — no duck-type dispatch needed there.
        # Stop can fire before the drain creates/registers the client; if the
        # scope is already cancelled, register_on_cancel calls stop() immediately.
        self.register_on_cancel(client.stop)

    def register_on_cancel(self, hook: Callable[[], None]) -> None:
        with self._lock:
            # Equality, not identity, because each adapter.stop access is a new
            # bound method that compares equal. A hook is held once; one
            # unregister removes it.
            already = self._cancelled.is_set()
            if hook in self._hooks:
                return
            self._hooks.append(hook)
        # Stop can win the race: a hook registered after cancel() must still run.
        if already:
            try:
                hook()
            except Exception:
                log.exception("SendCancellation: error in late cancel hook")

    def unregister_on_cancel(self, hook: Callable[[], None]) -> None:
        with self._lock:
            if hook in self._hooks:
                self._hooks.remove(hook)

    def claim_cancel(self) -> Callable[[], None] | None:
        """Latch the cancellation flag and return a closure to run registered hooks.

        Returns None if cancellation was already claimed.
        """
        # Set the flag under the lock so two callers cannot both run the hooks.
        with self._lock:
            if self._cancelled.is_set():
                return None
            self._cancelled.set()
            hooks = list(self._hooks)
            executors = list(self._executors)

        def _run_cancel() -> None:
            for hook in hooks:
                try:
                    hook()
                except Exception:
                    log.exception("SendCancellation: error in cancel hook")
            # Unbound Stop only latches the flag. Do not fall back to main:
            # that would cancel MCP, grammar, and peer items posted before the
            # drain bound this scope. The sidebar drain checks is_cancelled()
            # and returns.
            for executor in executors:
                executor.cancel_pending_work(self)

        return _run_cancel

    def cancel(self) -> None:
        run = self.claim_cancel()
        if run is not None:
            run()


def get_current_send_cancellation() -> SendCancellation | None:
    return _current_send_cancellation.get()


class send_scope:
    """Set the current send only while a callback of that send runs.

    Implemented as a class so UNO exceptions unwind untouched (see
    docs/framework/exception-policy.md).
    """

    __slots__: ClassVar[tuple[str, ...]] = ("_scope", "_token")

    def __init__(self, scope: SendCancellation | None) -> None:
        self._scope: SendCancellation | None = scope
        self._token: Token[SendCancellation | None] | None = None

    def __enter__(self) -> SendCancellation | None:
        self._token = _current_send_cancellation.set(self._scope)
        return self._scope

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        del exc_type, exc, tb
        token = self._token
        self._token = None
        if token is not None:
            _current_send_cancellation.reset(token)


def is_cancelled(scope: SendCancellation | None) -> bool:
    """Return True if *scope* is cancelled.

    Strict ``is True``: a non-bool return (e.g. a MagicMock scope in specialized
    delegation tests, or a stub host) must not read as a user Stop, or
    incomplete/step-limit results turn into error/USER_STOPPED.
    """
    return scope is not None and scope.is_cancelled() is True


@contextmanager
def agent_session(scope: SendCancellation | None = None) -> Generator[SendCancellation, None, None]:
    """Mark a chat/agent session as active and expose a :class:`SendCancellation` scope.

    Pass an existing *scope* when Stop must be able to cancel before the drain
    body starts (Send ``actionPerformed`` returns, then AsyncCallback runs drain).
    """
    if scope is None:
        scope = SendCancellation()
    # Bind here, not when StartSendEffect creates the scope: Stop before the
    # deferred drain must not cancel_pending_work that posted closer.
    from plugin.framework.queue_executor import main

    scope.bind_executor(main)
    token = _current_send_cancellation.set(scope)
    with _AGENT_ACTIVE_LOCK:
        _AGENT_OPEN_SCOPES.append(scope)
    abort = True
    try:
        yield scope
        abort = False
    finally:
        # Cancel on abort (exception / GeneratorExit), not on success. Stop and
        # disposing() call cancel() while still inside the with-body; do not
        # cancel again when _do_send returns normally after Stop.
        if abort and not scope.is_cancelled():
            scope.cancel()
        with _AGENT_ACTIVE_LOCK:
            _AGENT_OPEN_SCOPES.remove(scope)
            previous = token.old_value
            previous_open = previous in _AGENT_OPEN_SCOPES
        _restore_send_cancellation(scope, token, previous_open)


def _restore_send_cancellation(scope: SendCancellation, token: Token[SendCancellation | None], previous_open: bool) -> None:
    """Undo agent_session's ``set`` without resurrecting a finished scope.

    The event-driven drain keeps a session open across VCL callbacks, so
    two documents' sessions can exit in either order on the main thread.
    ``ContextVar.reset`` restores the value from when *this* session
    started. Exiting A first would reset B's live scope to None; exiting B
    would then restore A's finished (maybe cancelled) scope, and later
    main-thread work outside any session would be bound to it (posts
    dropped by its Stop, LLM lane and indexer waits seeing "cancelled").
    Leave the variable alone if another session is now current; when this
    scope is current, restore the earlier value only while that session is
    still open, otherwise None.
    """
    if _current_send_cancellation.get() is not scope:
        return
    try:
        if previous_open or token.old_value is None or token.old_value is Token.MISSING:
            _current_send_cancellation.reset(token)
        else:
            _current_send_cancellation.set(None)
    except ValueError:
        # Token from another Context (exit on a different thread/context).
        _current_send_cancellation.set(None)


def is_agent_active() -> bool:
    with _AGENT_ACTIVE_LOCK:
        return bool(_AGENT_OPEN_SCOPES)
