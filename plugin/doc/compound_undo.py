# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Compound undo context helper for grouping document mutations into a single undo step.

LibrePy and WriterAgent both use ``WriterCompoundUndo`` to wrap document modifications into
one Ctrl+Z step without depending on ``edit_review.py``. ``UndoStepOrRollback`` and
``commit_or_rollback`` add automatic rollback on failure and raise or return
``RollbackFailedError`` (code ``ROLLBACK_FAILED``) whenever the edit failed and could not
be undone, and ``UndoContextLeakError`` (code ``UNDO_CONTEXT_LEAK``) when the edit landed
but its undo group could not be closed.
``UndoLock`` keeps writes off the stack and ``add_undo_action`` records an edit LibreOffice does not record itself.
"""

from __future__ import annotations

import itertools
import logging
import threading
from dataclasses import dataclass
from functools import partial
from types import FunctionType, MethodType
from typing import TYPE_CHECKING, Any, Literal, cast
import uno
import unohelper
from com.sun.star.document import XUndoAction

from plugin.framework.errors import (
    ToolExecutionError,
    WriterAgentException,
    best_effort,
    format_error_payload,
    is_disposal,
    reraise_if_disposed,
    resolve_exception_message,
    uno_read,
)
from plugin.framework.i18n import _
from plugin.framework.thread_guard import unwrap_uno
from plugin.framework.uno_context import get_runtime_uid, uno_any
from plugin.framework.uno_listeners import BaseCloseListener

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

log = logging.getLogger(__name__)

# Shared by edit_review and html_import's LibrePy fallback so both arms of
# run_writer_mutation_with_optional_review record the same Ctrl+Z title.
AGENT_EDIT_UNDO_TITLE = "WriterAgent edit"

_SURGICAL_UNDO_TITLE = "WriterAgent surgical edit"
_surgical_batch_counter = itertools.count(1)


def next_surgical_undo_title() -> str:
    """A process-unique grouped-undo title for one surgical batch (base + a monotonic counter)."""
    return "%s#%d" % (_SURGICAL_UNDO_TITLE, next(_surgical_batch_counter))


def next_agent_edit_undo_title() -> str:
    """A process-unique grouped-undo title for one HTML/import edit (shares the monotonic counter)."""
    return "%s#%d" % (AGENT_EDIT_UNDO_TITLE, next(_surgical_batch_counter))


def is_undo_locked(um: Any) -> bool:
    """Return True when *um* reports that undo recording is currently locked."""
    return um.isLocked() is True


class UndoLock:
    """Keep writes off the document's undo stack: ``with UndoLock(doc) as um:``.

    Without this, the first Ctrl+Z presses undo invisible bookkeeping instead of the
    visible edit. ``hide=False`` locks recording (nothing is recorded, Redo is left alone).
    ``hide=True`` merges the writes into the newest undo entry with
    ``enterHiddenUndoContext`` when one exists (UndoManagerHelper_Impl::impl_enterUndoContext
    throws EmptyUndoStackException on an empty stack, framework/source/fwe/helper/
    undomanagerhelper.cxx), and locks otherwise. An already-locked manager is left alone:
    Undo and Redo hold LockGuard (SfxUndoManager::ImplUndo, svl/source/undo/undo.cxx), and
    unlock() would re-enable recording in a document where it is off (Undo/Steps 0, no view),
    after which the next undo group crashes LibreOffice. Yields the manager or None.
    Class, not generator (docs/framework/exception-policy.md).
    """

    _doc: Any
    _hide: bool
    _um: Any
    _hidden: bool
    _locked: bool

    def __init__(self, doc: Any, *, hide: bool = False) -> None:
        self._doc = doc
        self._hide = hide
        self._um = None
        self._hidden = False
        self._locked = False

    def __enter__(self) -> Any:
        raw_doc = unwrap_uno(self._doc)
        # SfxBaseModel::MethodEntryCheck (sfxbasemodel.cxx) throws NotInitializedException
        # for a model that is still loading.
        um = uno_read(lambda: raw_doc.getUndoManager(), None)
        if um is None:
            return None
        self._um = um
        best_effort(self._take, "UndoLock: could not lock the undo manager")
        return um

    def _take(self) -> None:
        um = self._um
        if is_undo_locked(um):
            return
        if self._hide and um.isUndoPossible():
            um.enterHiddenUndoContext()
            self._hidden = True
        else:
            um.lock()
            self._locked = True

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: Any) -> Literal[False]:
        if self._hidden:
            best_effort(self._um.leaveUndoContext, "UndoLock: leaveUndoContext failed")
        elif self._locked:
            try:
                self._um.unlock()
            except Exception:
                # A stuck lock makes a later rollback's undo() throw and silently loses atomicity.
                log.warning("UndoLock: unlock failed; the undo manager may be left locked", exc_info=True)
        return False


class ControllerLock:
    """Defer layout and repaint across a batch via ``XModel.lockControllers``.

    Leaves an already-locked model alone because Draw/Impress stores the lock as
    a single boolean (``SdXImpressDocument::lockControllers``,
    ``sd/source/ui/unoidl/unomodel.cxx:2177-2198``) rather than a counter, so an
    unconditional unlock would clear an outer caller's lock. Class rather than
    ``@contextmanager`` because pyuno wraps exceptions re-raised from a
    generator context manager in ``RuntimeException``.
    """

    _doc: Any
    _locked: bool

    def __init__(self, doc: Any) -> None:
        self._doc = doc
        self._locked = False

    def __enter__(self) -> ControllerLock:
        if self._doc.hasControllersLocked() is True:
            return self
        self._doc.lockControllers()
        self._locked = True
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: Any,
    ) -> None:
        if not self._locked:
            return
        self._locked = False
        try:
            self._doc.unlockControllers()
        except Exception as unlock_exc:
            if exc_type is None:
                reraise_if_disposed(unlock_exc)
            log.warning("unlockControllers failed", exc_info=True)


def _noop() -> None:
    return None


class _UndoAction(unohelper.Base, XUndoAction):
    """UNO ``XUndoAction`` delegating undo and redo to instance callables."""

    _title: str
    _on_undo: Callable[[], Any]
    _on_redo: Callable[[], Any]

    def __init__(self, title: str, on_undo: Callable[[], Any], on_redo: Callable[[], Any]) -> None:
        super().__init__()
        self._title = title
        self._on_undo = on_undo
        self._on_redo = on_redo

    def release(self) -> None:
        """Drop callback closures so held UNO proxies are freed synchronously before teardown."""
        self._on_undo = _noop
        self._on_redo = _noop

    # XUndoAction.Title (readonly). Python UNO requires a property; getTitle() alone fails addUndoAction.
    @property  # type: ignore[misc]
    def Title(self) -> str:  # type: ignore[override]  # ty: ignore[invalid-property-type-override]  # pyright: ignore[reportIncompatibleMethodOverride]
        return self._title

    # An exception here would make LibreOffice clear the whole undo stack
    # (SfxUndoManager::ImplUndo, catch branch, svl/source/undo/undo.cxx).
    def undo(self) -> None:
        best_effort(self._on_undo, "undo action failed")

    def redo(self) -> None:
        best_effort(self._on_redo, "redo action failed")


_UNDO_ACTION_REGISTRIES_LOCK = threading.Lock()
_UNDO_ACTION_REGISTRIES: dict[str, _DocumentUndoRegistry] = {}


class _DocumentUndoRegistry(BaseCloseListener):
    """Per-document holder that releases Python undo-action callbacks before document teardown.

    When LibreOffice destroys a C++ ``UndoActionWrapper`` (on ``SfxUndoManager::Clear`` or
    ``ScDocShell::~ScDocShell`` -> ``delete m_pDocument->mpUndoManager``), PyUNO's
    ``Adapter::~Adapter`` calls ``pyuno::decreaseRefCount`` (``pyuno/source/module/pyuno_gc.cxx``),
    which spawns an unsynchronized ``pyunoGCThread`` to ``Py_XDECREF`` the Python action. If that
    thread drops the last reference to a shape proxy (``SvxShape::~SvxShape``,
    ``svx/source/unodraw/unoshape.cxx``) during document teardown, heap corruption aborts soffice.
    Holding strong references here keeps ``pyunoGCThread`` from dropping the last ref on ``clear()``,
    and releasing callbacks synchronously at ``XCloseListener.notifyClosing`` (which both UI and
    programmatic closes reach before ``SfxBaseModel::dispose``) frees the proxies while the document
    is still intact. ``OnPrepareUnload`` is not used because ``SfxObjectShell::PrepareClose``
    (``sfx2/source/doc/objxtor.cxx``) fires it before the save prompt, and a cancelled close must
    leave Undo working.
    """

    _uid: str
    _actions: list[_UndoAction]

    def __init__(self, uid: str) -> None:
        super().__init__()
        self._uid = uid
        self._actions = []

    def track(self, action: _UndoAction) -> None:
        with _UNDO_ACTION_REGISTRIES_LOCK:
            self._actions.append(action)

    def release_actions(self, *, unregister: bool = False) -> None:
        with _UNDO_ACTION_REGISTRIES_LOCK:
            actions = self._actions
            self._actions = []
            if unregister and _UNDO_ACTION_REGISTRIES.get(self._uid) is self:
                _UNDO_ACTION_REGISTRIES.pop(self._uid, None)
        for action in actions:
            action.release()

    def on_notify_closing(self, Source: Any) -> None:  # noqa: N803 -- UNO signature
        self.release_actions(unregister=True)

    def on_disposing(self, Source: Any) -> None:  # noqa: N803 -- UNO signature
        self.release_actions(unregister=True)


def _ensure_undo_registry(doc: Any) -> _DocumentUndoRegistry | None:
    uid = get_runtime_uid(doc)
    if not uid:
        return None
    with _UNDO_ACTION_REGISTRIES_LOCK:
        existing = _UNDO_ACTION_REGISTRIES.get(uid)
        if existing is not None:
            return existing
        reg = _DocumentUndoRegistry(uid)
        _UNDO_ACTION_REGISTRIES[uid] = reg
    try:
        doc.addCloseListener(reg)
    except Exception as exc:
        with _UNDO_ACTION_REGISTRIES_LOCK:
            if _UNDO_ACTION_REGISTRIES.get(uid) is reg:
                _UNDO_ACTION_REGISTRIES.pop(uid, None)
        reraise_if_disposed(exc)
        log.warning("compound_undo: could not attach document close listener for undo actions", exc_info=True)
        return None
    return reg


def release_document_undo_actions(doc: Any) -> None:
    """Test-harness only; production closes go through the listener.

    Out-of-process URP test harnesses call this before ``gc.collect()`` and the
    pre-close settle so async ``releasehack`` proxy releases finish before
    ``doc.close(True)`` tears down the document.
    """
    uid = get_runtime_uid(doc)
    if not uid:
        return
    with _UNDO_ACTION_REGISTRIES_LOCK:
        reg = _UNDO_ACTION_REGISTRIES.get(uid)
    if reg is not None:
        reg.release_actions(unregister=False)


def add_undo_action(
    um: Any,
    title: str,
    on_undo: Callable[[], Any] = _noop,
    on_redo: Callable[[], Any] = _noop,
) -> None:
    """Add one undo entry for an edit LibreOffice does not record itself. Nothing is added
    while *um* is locked (UndoManagerHelper_Impl::impl_addUndoAction,
    framework/source/fwe/helper/undomanagerhelper.cxx).

    Tracks the action against the manager's parent document (``DocumentUndoManager::getParent``,
    ``sfx2/source/doc/docundomanager.cxx``) so held UNO proxies are released before document close.
    """
    if is_undo_locked(um):
        return
    action = _UndoAction(title, on_undo, on_redo)
    um.addUndoAction(action)
    doc = uno_read(lambda: um.getParent(), None)
    if doc is not None:
        reg = _ensure_undo_registry(doc)
        if reg is not None:
            reg.track(action)


def add_shape_insert_undo(um: Any, title: str, shape: Any) -> None:
    """Add one undo entry for a shape insert, which ``SvxDrawPage::add`` does not record
    (svx/source/unodraw/unopage.cxx).

    Undo reads the shape's page and z-order when it runs: a front slide insert can move the
    shape to another page object, and ``SvxDrawPage::remove`` ignores a shape on another page.
    Redo puts the shape back at that page and z-order, because ``add`` always appends on top.
    """
    slot: list[Any] = []

    def undo() -> None:
        page = shape.getParent()
        slot[:] = (page, shape.getPropertyValue("ZOrder"))
        page.remove(shape)

    def redo() -> None:
        page, z_order = slot
        page.add(shape)
        shape.setPropertyValue("ZOrder", z_order)

    add_undo_action(um, title, undo, redo)


MISSING_PROP = object()


def unlocked_undo_manager(doc: Any) -> Any | None:
    """Return *doc*'s undo manager when present and unlocked, else None."""
    if doc is None:
        return None
    um = uno_read(lambda: unwrap_uno(doc).getUndoManager(), None)
    return None if (um is None or is_undo_locked(um)) else um


# Names that are read and written through XShape methods, not as properties.
_SHAPE_ACCESSORS = {"Position": ("getPosition", "setPosition"), "Size": ("getSize", "setSize")}


def read_object_value(target: Any, name: str) -> Any:
    """Read property *name*, or ``Position`` / ``Size`` of a shape; ``MISSING_PROP`` if it cannot be read."""
    accessors = _SHAPE_ACCESSORS.get(name)
    read = getattr(target, accessors[0]) if accessors else partial(target.getPropertyValue, name)
    return uno_read(read, MISSING_PROP)


def write_object_value(target: Any, name: str, value: Any) -> None:
    """Write back a value that :func:`read_object_value` returned."""
    accessors = _SHAPE_ACCESSORS.get(name)
    if accessors:
        getattr(target, accessors[1])(value)
    elif isinstance(value, tuple):
        # PyUNO passes a tuple as []any, which a []string or []short property refuses,
        # so the property's own type is named.
        type_name = target.getPropertySetInfo().getPropertyByName(name).Type.typeName
        uno.invoke(target, "setPropertyValue", cast("Any", (name, uno_any(type_name, value))))
    else:
        target.setPropertyValue(name, value)


def _resolve_target(target: Any) -> Any | None:
    # Match function/method/partial rather than bare callable() because callable
    # test doubles would return a child double instead of themselves.
    return uno_read(target, None) if isinstance(target, (FunctionType, MethodType, partial)) else target


def _write_values(values: tuple[tuple[Any, str, Any], ...], after_write: Callable[[], Any]) -> None:
    resolved: dict[int, Any | None] = {}
    for target, name, value in values:
        tid = id(target)
        if tid not in resolved:
            resolved[tid] = _resolve_target(target)
        obj = resolved[tid]
        if obj is None:
            continue
        # An object the user has deleted by hand must not stop the others from being restored.
        best_effort(partial(write_object_value, obj, name, value), "undo: could not restore %s" % name)
    after_write()


def edit_with_property_undo(
    doc: Any,
    title: str,
    targets: Sequence[tuple[Any, Sequence[str]]],
    edit: Callable[[], Any],
    *,
    after_write: Callable[[], Any] = _noop,
) -> Any:
    """Run *edit* and add one undo entry restoring what changed on *targets*.

    *targets* pairs each object (or a function/method/``partial`` that finds the live
    object, or returns ``None``) with the names to watch: property names, or
    ``Position`` and ``Size`` for a shape. Undo and Redo resolve any finder target when
    they run, skip targets that resolve to ``None``, write only the values that changed
    in the order given, then call *after_write*. Adds nothing when *edit* raises,
    nothing changed, or *doc* has no unlocked undo manager.
    """
    um = unlocked_undo_manager(doc)
    if um is None:
        return edit()
    resolved_before: dict[int, Any | None] = {}
    keys: list[tuple[Any | None, Any, str]] = []
    for target, names in targets:
        tid = id(target)
        if tid not in resolved_before:
            resolved_before[tid] = _resolve_target(target)
        obj = resolved_before[tid]
        for name in names:
            keys.append((obj, target, name))
    before = [MISSING_PROP if obj is None else read_object_value(obj, name) for obj, _target, name in keys]
    result = edit()
    resolved_after: dict[int, Any | None] = {}
    undo_values: list[tuple[Any, str, Any]] = []
    redo_values: list[tuple[Any, str, Any]] = []
    for (_obj_before, target, name), old in zip(keys, before):
        if old is MISSING_PROP:
            continue
        tid = id(target)
        if tid not in resolved_after:
            resolved_after[tid] = _resolve_target(target)
        obj = resolved_after[tid]
        if obj is None:
            continue
        new = read_object_value(obj, name)
        if new is MISSING_PROP or new == old:
            continue
        undo_values.append((target, name, old))
        redo_values.append((target, name, new))
    if undo_values:
        undo = partial(_write_values, tuple(undo_values), after_write)
        add_undo_action(um, title, undo, partial(_write_values, tuple(redo_values), after_write))
    return result


def undo_titles(doc: Any) -> tuple[str, ...] | None:
    """Return the undo-stack titles of ``doc`` as a tuple, newest first.

    ``()`` means the stack is empty. ``None`` means the read raised.
    Callers that compare two snapshots must treat ``None`` as unknown and refuse, never
    as an empty stack. A disposed document is re-raised as ``DocumentDisposedError`` so a
    closed document is not mistaken for an unreadable stack.
    """
    try:
        return tuple(doc.getUndoManager().getAllUndoActionTitles() or ())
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
    rollback_reason: BaseException | str | None
    deferred_to_outer: bool
    _titles_before: tuple[str, ...] | None
    _evicted_on_enter: bool

    def __init__(self, doc: Any, title: str, *, warn: bool = True) -> None:
        # warn=False keeps a locked undo manager out of the log for callers that report it
        # themselves (try_enter and a refusing UndoStepOrRollback).
        self._title = title
        self._undo_manager = None
        self._open = False
        self.entered = False
        self.leave_error = None
        self.rollback_reason = None
        self.deferred_to_outer = False
        self._titles_before = None
        self._evicted_on_enter = False
        try:
            um = doc.getUndoManager()
            if is_undo_locked(um):
                if warn:
                    log.warning("WriterCompoundUndo: undo manager is locked, undo grouping skipped (title=%r)", title)
                return
            self._titles_before = undo_titles(doc)
            um.enterUndoContext(title)
            # When the stack is full of identical titles, EnterListAction drops the oldest entry
            # at enter (ImplAddUndoAction_NoNotify, svl/source/undo/undo.cxx:580-593), so a
            # non-empty failed group leaves after == before. At top level the open group is
            # already listed, so an unchanged length inside the group proves eviction happened.
            if self._titles_before and all(t == title for t in self._titles_before):
                inside = undo_titles(doc)
                if inside is None:
                    # An unreadable read cannot tell eviction from an empty group, so rollback refuses.
                    self._titles_before = None
                elif len(inside) == len(self._titles_before):
                    self._evicted_on_enter = True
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

        Sets ``rollback_reason`` and returns False whenever the context entered
        but could not be rolled back (close failed, stack unreadable, another
        entry sits on top, the stack was cleared, or ``undo`` raised). Leaves
        ``rollback_reason`` as None when the context never entered, when an
        empty outermost group left no entry (``SfxUndoManager::ImplLeaveListAction``,
        ``svl/source/undo/undo.cxx``), or when an enclosing undo group is open so
        the outer guard owns the rollback.
        """
        self.rollback_reason = None
        self.deferred_to_outer = False
        if not self.entered or self._undo_manager is None:
            return False
        if self._open:
            self.rollback_reason = self.leave_error
            return False
        if self._titles_before is None:
            self.rollback_reason = _UNDO_STACK_UNREADABLE
            return False
        try:
            # Direct read kept so read failures land in self.rollback_reason for ROLLBACK_FAILED rather than returning None.
            raw = self._undo_manager.getAllUndoActionTitles()
            after = tuple(raw or ())
            # EnterListAction drops the oldest entry when the undo stack is at its step limit
            # (SfxUndoManager::ImplAddUndoAction_NoNotify, svl/source/undo/undo.cxx:580-593).
            # An empty group is removed without restoring it, leaving before[:-1]. When every
            # prior entry had the same title, a non-empty group leaves after == before, so
            # _evicted_on_enter distinguishes it from an unsaturated empty group. While an
            # enclosing group is open, top-level titles include it and never change, and
            # isUndoPossible is False (framework/source/fwe/helper/undomanagerhelper.cxx:944-951).
            nested = bool(after) and not self._undo_manager.isUndoPossible()
            unchanged = after == self._titles_before and (nested or not self._evicted_on_enter)
            if unchanged or (after and after == self._titles_before[:-1]):
                self.deferred_to_outer = nested
                return False
            if after and after[0] == self._title:
                self._undo_manager.undo()
                # A rolled-back group must not come back through Redo;
                # impl_clearRedo throws only while a list action is open,
                # and this method already returns False when self._open is True.
                self._undo_manager.clearRedo()
                return True
            # An empty after after a non-empty before is an edit that cleared the stack
            # (sw UndoManager::DelAllUndoObj), so it says nothing about what landed.
            self.rollback_reason = _NOT_NEWEST_UNDO_STEP
            return False
        except Exception as e:
            reraise_if_disposed(e)
            self.rollback_reason = e
            log.exception("rollback_if_top failed (title=%r)", self._title)
            return False


class RollbackFailedError(ToolExecutionError):
    """The edit failed and was not undone, so the document may hold part of it."""

    def __init__(self, reason: object, cause: object) -> None:
        details = cause.details if isinstance(cause, WriterAgentException) else None
        super().__init__(
            f"Rollback failed; the document may be only partly edited ({reason}). Cause: {cause}",
            code="ROLLBACK_FAILED",
            details=details or None,
        )


class UndoContextLeakError(ToolExecutionError):
    """The edit is in the document, but its undo group could not be closed."""

    def __init__(self, reason: BaseException) -> None:
        super().__init__(
            f"The edit was applied, but its undo step could not be closed "
            f"({resolve_exception_message(reason)}). Do not repeat the call. Undo may stay "
            "unavailable in this document until it is closed and reopened.",
            code="UNDO_CONTEXT_LEAK",
        )


_NOT_NEWEST_UNDO_STEP = "the edit was not the newest undo step, so it was not undone"
_UNDO_STACK_UNREADABLE = "the undo stack could not be read, so the edit was not undone"


class UndoStepOrRollback(WriterCompoundUndo):
    """One Ctrl+Z step for a ``with`` body that changes the document in several calls.

    The body's edits land in one group titled *title*. If the body raises, the group is
    closed and then undone, but only while it is still the newest undo entry
    (``rollback_if_top``), so a user edit that landed on top is never undone in its place.
    When the undo runs (or an empty outermost group leaves no entry, or an enclosing
    group is open to roll back instead), the original exception propagates. When the body
    failed and could not be undone (``rollback_reason`` is set), ``__exit__`` raises
    ``RollbackFailedError`` chained from the body exception so callers never report a
    partial edit as a clean failure. When the body succeeded but the group could not be
    closed (``leave_error`` is set), ``__exit__`` raises ``UndoContextLeakError``
    (code ``UNDO_CONTEXT_LEAK``) chained from ``leave_error``; the edit stays in the
    document. A disposed document is not rolled back and propagates
    ``DocumentDisposedError``. When the group could not be entered (undo locked, or
    ``enterUndoContext`` raised), ``entered`` is False. Without *what* the body then runs
    with no group and nothing can be rolled back. With *what*, ``__enter__`` raises
    ``undo_unavailable_error(what)`` (``UNDO_UNAVAILABLE``) before the body runs, so
    nothing is written.

    Implemented as a class rather than ``@contextmanager``, as every context manager that
    wraps UNO calls should be. When an exception leaves the block, the generator wrapper
    assigns ``exc.__traceback__`` (CPython ``Lib/contextlib.py``,
    ``_GeneratorContextManager.__exit__``). pyuno exception objects forward every attribute
    write to the UNO value (``_uno_struct__setattr__`` in ``pyuno/source/module/uno.py``),
    so that assignment raises "Couldn't convert <traceback object> to a UNO type" in place
    of the original UNO error, and callers such as ``is_disposal`` see the wrong exception.
    """

    rolled_back: bool
    _what: str | None

    def __init__(self, doc: Any, title: str, *, what: str | None = None) -> None:
        # A refusing guard reports the locked manager itself, so it does not also log it.
        super().__init__(doc, title, warn=what is None)
        self.rolled_back = False
        self._what = what

    def __enter__(self) -> UndoStepOrRollback:
        if self._what is not None and not self.entered:
            raise undo_unavailable_error(self._what)
        return self

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: Any) -> None:
        self.close()
        if exc is None:
            if self.leave_error is not None:
                raise UndoContextLeakError(self.leave_error) from self.leave_error
            return
        # A nested guard's UndoContextLeakError is a body failure here; its cause (no list action open)
        # makes this leave fail too, so the outer reports ROLLBACK_FAILED instead of undoing.
        if isinstance(exc, Exception) and not is_disposal(exc):
            self.rolled_back = self.rollback_if_top()
            if self.rollback_reason is not None:
                raise RollbackFailedError(self.rollback_reason, exc) from exc


def undo_unavailable_message(what: str = "this content edit") -> str:
    """The UNDO_UNAVAILABLE message when LibreOffice is not recording undo for the document."""
    return (
        f"Cannot apply {what}: LibreOffice is not recording undo for this document, "
        "so the change could not be undone. Nothing was changed. Do not repeat the call. "
        "Tell the user to save, close and reopen the document; if it still fails, "
        "Undo/Steps in LibreOffice's Expert Configuration must be at least 1."
    )


def undo_unavailable_user_message() -> str:
    """User-facing UNDO_UNAVAILABLE message for dialogs (no agent instructions)."""
    return _(
        "LibreOffice is not recording undo for this document, so nothing was changed. "
        "Save, close, and reopen the document; if it still fails, set Undo/Steps in "
        "LibreOffice's Expert Configuration to at least 1."
    )


def undo_unavailable_user_text(exc: BaseException) -> str | None:
    """Return dialog text when *exc* is UNDO_UNAVAILABLE, else None."""
    if isinstance(exc, ToolExecutionError) and exc.code == "UNDO_UNAVAILABLE":
        return undo_unavailable_user_message()
    return None


def undo_unavailable_error(what: str = "this content edit") -> ToolExecutionError:
    """The UNDO_UNAVAILABLE error when LibreOffice is not recording undo for the document."""
    return ToolExecutionError(undo_unavailable_message(what), code="UNDO_UNAVAILABLE")


@dataclass(frozen=True)
class UndoOutcome:
    """Result of :func:`commit_or_rollback`.

    ``rolled_back`` is True only when ``rollback_if_top`` actually ran undo.
    ``error`` is None when the edit succeeded (or when mutate raised and was rolled
    back or left no entry; then ``mutate_error`` holds the exception). Otherwise it is
    one of three dicts:

    * the dict ``mutate`` returned, when rollback succeeded or left no entry.
    * ``code == "UNDO_CONTEXT_LEAK"`` (paired with :attr:`leak_failure`): mutate succeeded
      but ``leaveUndoContext`` failed. The edit is in the document, nothing was rolled
      back, and the undo group is still open; ``leak_failure`` holds the
      ``UndoContextLeakError`` and ``error`` holds its ``format_error_payload``.
    * ``code == "ROLLBACK_FAILED"`` (paired with :attr:`rollback_failure`): mutate failed
      and could not be undone (``undo`` raised, ``leaveUndoContext`` failed, or the group
      was not the newest top-level undo step). ``error`` is ``format_error_payload`` of
      ``rollback_failure`` and ``mutate_error`` is None.
    Document disposal still raises from :func:`commit_or_rollback`; it is never stored
    on ``mutate_error``.
    """

    error: dict[str, Any] | None = None
    rolled_back: bool = False
    mutate_error: Exception | None = None
    rollback_failure: RollbackFailedError | None = None
    leak_failure: UndoContextLeakError | None = None
    deferred: bool = False

    def raise_failure(self) -> None:
        """Re-raise a failed rollback, context leak, or mutate error when the caller uses exception flow."""
        if self.rollback_failure is not None:
            raise self.rollback_failure
        if self.leak_failure is not None:
            raise self.leak_failure
        if self.mutate_error is not None:
            raise self.mutate_error


def commit_or_rollback(
    doc: Any,
    title: str,
    mutate: Any,
    *,
    what: str = "this content edit",
    session: Any | None = None,
) -> UndoOutcome:
    """Run mutate inside an undo context with title.

    A locked undo manager, or one whose enterUndoContext raises, raises
    ``undo_unavailable_error(what)`` (``ToolExecutionError`` with ``UNDO_UNAVAILABLE``).
    Rolls back on an exception from mutate or on a returned error dict. Document disposal is
    re-raised immediately (not returned on the outcome). Other mutate exceptions are
    returned on ``UndoOutcome.mutate_error``, unless rollback failed, in which case
    ``rollback_failure`` holds the ``RollbackFailedError`` and ``error`` holds its
    formatted payload.

    Optional ``session`` (duck-typed review session with ``changes`` and
    ``discard_changes_since``) lets Writer paths drop review records after rollback
    without importing ``edit_review`` here. The snapshot is ``len(session.changes)`` taken
    before ``mutate()`` runs.

    ``mutate`` returns an error dict or None; any dict is treated as an error.
    """
    group = WriterCompoundUndo.try_enter(doc, title)
    if group is None:
        raise undo_unavailable_error(what)

    error: dict[str, Any] | None = None
    exc_cause: Exception | None = None
    rolled_back = False
    rollback_failure: RollbackFailedError | None = None
    leak_failure: UndoContextLeakError | None = None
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
        # An exception or a returned error dict rolls the group back.
        roll_back = exc_cause is not None or error is not None
        if roll_back:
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
            if group.rollback_reason is not None:
                if exc_cause is not None:
                    cause: object = exc_cause
                else:
                    assert error is not None
                    cause = error.get("message", error)
                rollback_failure = RollbackFailedError(group.rollback_reason, cause)
                error = format_error_payload(rollback_failure)
                exc_cause = None
        elif not left and group.leave_error is not None:
            leak_failure = UndoContextLeakError(group.leave_error)
            error = format_error_payload(leak_failure)

    if exc_cause is not None:
        reraise_if_disposed(exc_cause)
        return UndoOutcome(
            error=error,
            rolled_back=rolled_back,
            mutate_error=exc_cause,
            rollback_failure=rollback_failure,
            leak_failure=leak_failure,
            deferred=group.deferred_to_outer,
        )
    return UndoOutcome(
        error=error,
        rolled_back=rolled_back,
        rollback_failure=rollback_failure,
        leak_failure=leak_failure,
        deferred=group.deferred_to_outer,
    )
