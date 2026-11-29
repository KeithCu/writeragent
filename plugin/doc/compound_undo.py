# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Compound undo context helper for grouping document mutations into a single undo step.

LibrePy and WriterAgent both use this to wrap document modifications into one Ctrl+Z step
without depending on ``edit_review.py``. ``UndoStepOrRollback`` adds automatic rollback-on-raise
for multi-step Calc writes and egress helpers.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from plugin.framework.errors import ToolExecutionError, format_error_payload, is_disposal, reraise_if_disposed

log = logging.getLogger(__name__)


def _is_undo_locked(um: Any) -> bool:
    fn = getattr(um, "isLocked", None)
    if fn is None:
        return False
    return fn() is True


class UndoLock:
    """Keep bookkeeping writes off the document's undo stack: ``with UndoLock(doc):``.

    Without this, the first Ctrl+Z presses undo invisible bookkeeping instead of the
    visible edit. Does nothing when undo is already off. ``unlock()`` turns recording back on
    (UndoManagerHelper_Impl::unlock, framework/source/fwe/helper/undomanagerhelper.cxx),
    which would enable undo in a document where it is disabled (Undo/Steps 0, no view);
    with Undo/Steps 0 the next undo group crashes LibreOffice. Best-effort: a manager that
    is missing or fails to lock is ignored. A class rather than a generator context manager
    so pyuno exceptions pass through unchanged (docs/framework/exception-policy.md).
    """

    _doc: Any
    _manager: Any | None

    def __init__(self, doc: Any) -> None:
        self._doc = doc
        self._manager = None

    def __enter__(self) -> None:
        try:
            manager = self._doc.getUndoManager()
            if not _is_undo_locked(manager):
                manager.lock()
                self._manager = manager
        except Exception:
            log.debug("UndoLock: could not lock the undo manager", exc_info=True)

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: Any) -> None:
        if self._manager is None:
            return
        try:
            self._manager.unlock()
        except Exception:
            # A stuck lock can make a later rollback's undo() throw and silently degrade atomicity.
            log.warning("UndoLock: unlock failed; the undo manager may be left locked", exc_info=True)


def undo_titles(doc: Any) -> tuple[str, ...] | None:
    """Return the undo-stack titles of ``doc`` as a tuple, newest first.

    ``()`` means the stack is empty. ``None`` means the titles could not be read: the
    document has no undo manager, ``getUndoManager()`` returned None, or the read raised.
    Callers that compare two snapshots must treat ``None`` as unknown and refuse, never
    as an empty stack. A disposed document is re-raised as ``DocumentDisposedError`` so a
    closed document is not mistaken for an unreadable stack.
    """
    if not hasattr(doc, "getUndoManager"):
        return None
    try:
        um = doc.getUndoManager()
        if um is None:
            return None
        return tuple(um.getAllUndoActionTitles() or ())
    except Exception as exc:
        reraise_if_disposed(exc)
        log.exception("undo_titles: could not read undo titles")
        return None


class WriterCompoundUndo:
    """Wrap ``XUndoManager.enterUndoContext`` / ``leaveUndoContext`` for one Ctrl+Z step.

    Prefer ``with WriterCompoundUndo(doc, title):``. Explicit :meth:`close` remains
    for streamed sessions that open in ``__init__`` and finish later. Safe to call
    ``close`` multiple times.

    Known limitation: the streamed sessions keep this undo context open for the whole
    stream, so a keystroke or other edit the user makes in the document while the agent
    is streaming lands in the agent's undo step (one Ctrl+Z reverts both). We deliberately
    do NOT block document input while streaming; closing the context per batch instead
    would split the agent edit into many undo steps.
    """

    _title: str
    _undo_manager: Any | None
    _open: bool
    entered: bool
    leave_error: BaseException | None
    rollback_error: BaseException | None
    left_no_entry: bool
    _titles_before: tuple[str, ...] | None

    def __init__(self, doc: Any, title: str, *, warn: bool = True) -> None:
        # warn=False keeps a missing or locked undo manager out of the log, for callers that
        # run on every edit and treat a body without a group as normal.
        self._title = title
        self._undo_manager = None
        self._open = False
        self.entered = False
        self.leave_error = None
        self.rollback_error = None
        self.left_no_entry = False
        self._titles_before = None
        try:
            if not hasattr(doc, "getUndoManager"):
                if warn:
                    log.warning("WriterCompoundUndo: doc has no getUndoManager, undo grouping skipped (title=%r)", title)
                return
            um = doc.getUndoManager()
            if um is None:
                if warn:
                    log.warning("WriterCompoundUndo: getUndoManager() returned None, undo grouping skipped (title=%r)", title)
                return
            if _is_undo_locked(um):
                if warn:
                    log.warning("WriterCompoundUndo: undo manager is locked, undo grouping skipped (title=%r)", title)
                return
            self._titles_before = undo_titles(doc)
            um.enterUndoContext(title)
            self._undo_manager = um
            self._open = True
            self.entered = True
            log.debug("WriterCompoundUndo: context entered %r", title)
        except Exception as e:
            reraise_if_disposed(e)
            if warn:
                log.warning("WriterCompoundUndo: enterUndoContext failed, undo grouping disabled (title=%r): %s", title, e)

    @classmethod
    def try_enter(cls, doc: Any, title: str) -> WriterCompoundUndo | None:
        inst = cls(doc, title, warn=False)
        return inst if inst.entered else None

    def __enter__(self) -> WriterCompoundUndo:
        return self

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: Any) -> None:
        # Do not swallow exceptions; only close the undo group.
        self.close()

    def close(self) -> bool:
        """End the compound undo context. True when no context remains open."""
        if not self._open:
            log.debug("WriterCompoundUndo.close: already closed or never opened (title=%r)", self._title)
            return True
        um = self._undo_manager
        if um is None:
            self._open = False
            return True
        try:
            log.debug("WriterCompoundUndo: leaving context %r", self._title)
            um.leaveUndoContext()
        except Exception as e:
            reraise_if_disposed(e)
            self.leave_error = e
            # Keep _open so a later close() can retry; clearing it leaves the context open.
            log.exception("leaveUndoContext failed (title=%r)", self._title)
            return False
        self._open = False
        return True

    def rollback_if_top(self) -> bool:
        """Roll back the undo context if it is the top action on the undo stack.

        A successful rollback also clears Redo so the rolled-back group cannot
        be re-applied via Redo.

        An empty group leaves no entry (``SfxUndoManager::ImplLeaveListAction``),
        so unchanged titles set ``left_no_entry = True`` and return False. At a full
        undo stack, ``EnterListAction`` drops the oldest entry on entry and
        ``ImplLeaveListAction`` does not restore it, so an empty group leaves
        ``before[:-1]``. ``left_no_entry`` is set only when the closed group was
        empty and outermost. With an enclosing group open, or after a non-empty
        stack was cleared, it stays False because the stack cannot tell.
        """
        if not self.entered or self._open or self._titles_before is None or self._undo_manager is None:
            return False
        try:
            # Direct read kept so read failures land in self.rollback_error for ROLLBACK_FAILED rather than returning None.
            raw = self._undo_manager.getAllUndoActionTitles()
            after = tuple(raw or ())
            # EnterListAction drops the oldest entry when the undo stack is at its step limit
            # (SfxUndoManager::ImplAddUndoAction_NoNotify, svl/source/undo/undo.cxx), and
            # ImplLeaveListAction removes an empty group without restoring it, leaving before[:-1].
            # An empty list after a non-empty one is an edit that cleared the stack
            # (sw UndoManager::DelAllUndoObj), so it says nothing about what landed.
            if after == self._titles_before or (after and after == self._titles_before[:-1]):
                # While an enclosing group is open the top-level titles include it and never
                # change, and isUndoPossible is False (UndoManagerHelper::isUndoPossible,
                # framework/source/fwe/helper/undomanagerhelper.cxx). When after is empty,
                # before was also empty, so no outer group is open (an open outer group
                # would be a title entry) and isUndoPossible is skipped because it is False
                # on an empty stack.
                self.left_no_entry = not after or bool(self._undo_manager.isUndoPossible())
                return False
            if after and after[0] == self._title:
                self._undo_manager.undo()
                # A rolled-back group must not come back through Redo;
                # impl_clearRedo throws only while a list action is open,
                # and this method already returns False when self._open is True.
                self._undo_manager.clearRedo()
                return True
            return False
        except Exception as e:
            reraise_if_disposed(e)
            self.rollback_error = e
            log.exception("rollback_if_top failed (title=%r)", self._title)
            return False


class UndoStepOrRollback(WriterCompoundUndo):
    """One Ctrl+Z step for a ``with`` body that changes the document in several calls.

    The body's edits land in one group titled *title*. If the body raises, the group is
    closed and then undone, but only while it is still the newest undo entry
    (``rollback_if_top``), so a user edit that landed on top is never undone in its place.
    The exception is always re-raised, and a disposed document is not rolled back.
    ``rolled_back`` says whether the undo ran; ``rollback_error`` holds the exception when the
    undo raised; a caller that reports the body's failure must turn a set ``rollback_error`` into
    ``rollback_failed_error``, or it reports a partial edit as a clean refusal. With a missing or
    locked undo manager the
    body runs without a group (``entered`` is False) and nothing can be rolled back;
    callers that must refuse in that state should use ``commit_or_rollback``.

    Implemented as a class rather than ``@contextmanager``, as every context manager that
    wraps UNO calls should be. When an exception leaves the block, the generator wrapper
    assigns ``exc.__traceback__`` (CPython ``Lib/contextlib.py``,
    ``_GeneratorContextManager.__exit__``). pyuno exception objects forward every attribute
    write to the UNO value (``_uno_struct__setattr__`` in ``pyuno/source/module/uno.py``),
    so that assignment raises "Couldn't convert <traceback object> to a UNO type" in place
    of the original UNO error, and callers such as ``is_disposal`` see the wrong exception.
    """

    rolled_back: bool

    def __init__(self, doc: Any, title: str, *, warn: bool = True) -> None:
        super().__init__(doc, title, warn=warn)
        self.rolled_back = False

    def __enter__(self) -> UndoStepOrRollback:
        return self

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: Any) -> None:
        self.close()
        if isinstance(exc, Exception) and not is_disposal(exc):
            self.rolled_back = self.rollback_if_top()


class UndoUnavailable(RuntimeError):
    """Raised when an undo manager cannot be entered or is locked."""


def rollback_failed_error(rollback_error: BaseException, cause: object) -> ToolExecutionError:
    """The ROLLBACK_FAILED error for an edit that failed and whose undo then raised.

    The document may hold part of the edit. *cause* is the original failure (an exception
    or an error message), kept in the text so the reason for the rollback is not lost.
    """
    return ToolExecutionError(
        f"Rollback failed; the document may be only partly edited ({rollback_error}). Cause: {cause}",
        code="ROLLBACK_FAILED",
    )


def undo_unavailable_message(what: str = "this content edit") -> str:
    """The UNDO_UNAVAILABLE message when LibreOffice is not recording undo for the document."""
    return (
        f"Cannot apply {what}: LibreOffice is not recording undo for this document, "
        "so the change could not be undone. Nothing was changed. Do not repeat the call. "
        "Tell the user to save, close and reopen the document; if it still fails, "
        "Undo/Steps in LibreOffice's Expert Configuration must be at least 1."
    )


def undo_unavailable_error(what: str = "this content edit") -> ToolExecutionError:
    """The UNDO_UNAVAILABLE error when LibreOffice is not recording undo for the document."""
    return ToolExecutionError(undo_unavailable_message(what), code="UNDO_UNAVAILABLE")


@dataclass(frozen=True)
class UndoOutcome:
    """Result of :func:`commit_or_rollback`.

    ``rolled_back`` is True only when ``rollback_if_top`` actually ran undo.
    ``nothing_landed`` is True when undo ran or the closed outermost group left no undo entry.
    False on success, when the group did not close, when another entry sits on top, when an
    enclosing undo group is still open, and when the edit cleared a non-empty undo stack.
    ``error`` is None when the edit succeeded (or when mutate raised and was rolled
    back; then ``mutate_error`` holds the exception). Otherwise it is one of three dicts:

    * the dict ``mutate`` returned. Rollback was tried only if the undo context closed.
    * ``code == "UNDO_CONTEXT_LEAK"``: mutate succeeded but ``leaveUndoContext`` failed.
      The edit is in the document, nothing was rolled back, and the undo group is still
      open. A caller that checks only ``ROLLBACK_FAILED`` is therefore reporting "the edit
      landed; the undo group is still open". ``page.py`` and ``styles.py`` turn it into
      an error that says the text was written.
    * ``code == "ROLLBACK_FAILED"`` (checked via :attr:`rollback_failure`): mutate failed
      and the undo that should have reverted it raised. The message carries the original
      cause; ``mutate_error`` is None even if mutate raised.
    Document disposal still raises from :func:`commit_or_rollback`; it is never stored
    on ``mutate_error``.
    ``group_closed`` is False when ``leaveUndoContext`` failed: the undo group is still
    open, nothing was rolled back, and whatever mutate wrote is still in the document.
    ``nothing_landed`` is never True in that state.
    """

    error: dict[str, Any] | None = None
    rolled_back: bool = False
    nothing_landed: bool = False
    mutate_error: Exception | None = None
    group_closed: bool = True

    @property
    def rollback_failure(self) -> dict[str, Any] | None:
        """The ROLLBACK_FAILED error dict when the rollback itself raised, else None."""
        if self.error is not None and self.error.get("code") == "ROLLBACK_FAILED":
            return self.error
        return None

    def raise_mutate_error(self) -> None:
        """Re-raise a failed ``mutate`` when the caller uses exception flow."""
        if self.mutate_error is not None:
            raise self.mutate_error


def commit_or_rollback(
    doc: Any,
    title: str,
    mutate: Any,
    *,
    session: Any | None = None,
) -> UndoOutcome:
    """Run mutate inside an undo context with title.

    Missing or locked undo manager raises UndoUnavailable.
    Rolls back on error dict or exception from mutate. Document disposal is re-raised
    immediately (not returned on the outcome). Other mutate exceptions are returned on
    ``UndoOutcome.mutate_error``.

    Optional ``session`` (duck-typed review session with ``changes`` and
    ``discard_changes_since``) lets Writer paths drop review records after rollback
    without importing ``edit_review`` here. The snapshot is ``len(session.changes)`` taken
    before ``mutate()`` runs.

    ``mutate`` returns an error dict or None; any dict is treated as an error.
    """
    group = WriterCompoundUndo.try_enter(doc, title)
    if group is None:
        raise UndoUnavailable("Undo manager is missing, locked, or could not be entered.")

    error: dict[str, Any] | None = None
    exc_cause: Exception | None = None
    rolled_back = False
    changes_snapshot: int | None = None
    if session is not None:
        changes_snapshot = len(session.changes)
    try:
        res = mutate()
        if isinstance(res, dict):
            error = res
    except Exception as exc:
        exc_cause = exc
    finally:
        left = False
        try:
            left = group.close()
        except Exception as exc:
            if is_disposal(exc):
                exc_cause = exc
        if not left and error is None and exc_cause is None and group.leave_error is not None:
            error = {
                "status": "error",
                "code": "UNDO_CONTEXT_LEAK",
                "message": f"Could not close the undo context; the document may stay in one undo group ({group.leave_error}).",
            }
        failed = error is not None or exc_cause is not None
        if failed and left:
            undone = group.rollback_if_top()
            if undone:
                rolled_back = True
                if session is not None and changes_snapshot is not None:
                    # Discard review records only when undo actually ran, so a partial
                    # edit still in the document keeps them.
                    try:
                        session.discard_changes_since(changes_snapshot)
                    except Exception:
                        log.debug("commit_or_rollback: session discard failed", exc_info=True)
            if group.rollback_error is not None:
                # Keep the original cause and use a code distinct from a clean rollback.
                cause = str(error.get("message")) if error and error.get("message") else str(exc_cause)
                error = format_error_payload(rollback_failed_error(group.rollback_error, cause))
                exc_cause = None

    nothing_landed = rolled_back or group.left_no_entry

    if exc_cause is not None:
        reraise_if_disposed(exc_cause)
        return UndoOutcome(
            error=error,
            rolled_back=rolled_back,
            nothing_landed=nothing_landed,
            mutate_error=exc_cause,
            group_closed=left,
        )
    return UndoOutcome(
        error=error,
        rolled_back=rolled_back,
        nothing_landed=nothing_landed,
        group_closed=left,
    )
