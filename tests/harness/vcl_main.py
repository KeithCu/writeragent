# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Run a UNO call of a native test on LibreOffice's VCL main thread.

A UNO call from the runner arrives on a URP worker thread. A few methods change the document
there without taking SolarMutex and race the main thread:

- table rows, columns, and merges: ``TableModel::insertColumns``, ``TableModel::insertRows``,
  and ``TableModel::merge`` (svx/source/table/tablemodel.cxx:587,777,1043) and
  ``CellCursor::merge`` (svx/source/table/cellcursor.cxx:238) post
  ``ViewOverlayManager::UpdateTags`` (sd/source/ui/view/ViewShellBase.cxx). When the main thread
  runs the event before the post returns its id, the view keeps the id of a freed event, and
  closing the document cancels that one: soffice aborts, or fails later on a corrupted heap. The
  busier the machine, the more often.
- comments: see ``run_on_vcl_main``.
- ``XUndoManager.clearRedo`` and ``XUndoManager.leaveUndoContext``: ``impl_clearRedo`` and
  ``impl_leaveUndoContext`` (framework/source/fwe/helper/undomanagerhelper.cxx) run after
  ``impl_processRequest`` releases SolarMutex. Clearing Redo (directly, or in
  ``SfxUndoManager::ImplLeaveListAction``, svl/source/undo/undo.cxx:1057, when closing a non-empty
  group) frees the undone actions while the main thread's idle jobs walk the same document.

In the extension these calls already run on the main thread.
"""

from __future__ import annotations

import functools
import importlib
import threading
from collections.abc import Callable
from typing import Any, TypeVar

import unohelper
from com.sun.star.awt import XCallback

from plugin.framework.thread_guard import unwrap_uno

_T = TypeVar("_T")

# True when the checks run inside soffice (inproc_worker), already on the VCL main thread.
_on_vcl_main = False
_inside = threading.local()
_ctx: Any = None

_UNGUARDED_HELPERS = (
    ("plugin.doc.compound_undo", "WriterCompoundUndo.close"),
    ("plugin.doc.compound_undo", "WriterCompoundUndo.rollback_if_top"),
    ("plugin.draw.bridge", "_replace_annotations"),
    ("plugin.draw.tables", "_ensure_table_dims"),
    ("plugin.draw.tables", "edit_table_band"),
    ("plugin.draw.comments", "_run_page_comment_mutation"),
)

# LibreOffice invokes XUndoAction callbacks from UndoManagerHelper_Impl::impl_doUndoRedo
# (framework/source/fwe/helper/undomanagerhelper.cxx:624) while holding SolarMutex, so
# posting an AsyncCallback to the VCL main thread from inside them would deadlock.
_SOLARMUTEX_CALLBACKS = (
    ("plugin.doc.compound_undo", "_UndoAction.undo"),
    ("plugin.doc.compound_undo", "_UndoAction.redo"),
)


def set_on_vcl_main() -> None:
    """Make :func:`run_on_vcl_main` call directly; posting to the current thread and waiting never returns."""
    global _on_vcl_main
    _on_vcl_main = True


class _VclCallback(unohelper.Base, XCallback):
    def __init__(self, fn: Callable[[], _T]) -> None:
        self._fn = fn
        self.done = threading.Event()
        self.result: Any = None
        self.exc: BaseException | None = None

    def notify(self, aData: Any) -> None:
        try:
            self.result = self._fn()
        except BaseException as exc:
            self.exc = exc
        finally:
            self.done.set()


def run_on_vcl_main(ctx: Any, fn: Callable[[], _T]) -> _T:
    """Run *fn* on LibreOffice's VCL main thread (holding SolarMutex) via AsyncCallback.

    SdGenericDrawPage::createAndInsertAnnotation (sd/source/ui/unoidl/unopage.cxx:2530),
    SdGenericDrawPage::removeAnnotation (unopage.cxx:2540), and sd::Annotation setters
    (sd/source/core/annotations/Annotation.cxx:169-236) omit SolarMutexGuard while firing
    OnAnnotationInserted/Changed/Removed -> AnnotationManagerImpl::UpdateTags
    (sd/source/ui/annotations/annotationmanager.cxx:950-1036). Calling them directly from
    a URP worker thread races the VCL main thread's posted UpdateTagsHdl and corrupts the
    heap under repeated rebuilds.
    """
    # LibreOffice invokes callbacks on a PyUNO _DummyThread (already on the VCL main thread or
    # holding SolarMutex), matching MainThread.is_current().
    if (
        _on_vcl_main
        or getattr(_inside, "active", False)
        or isinstance(threading.current_thread(), threading._DummyThread)
    ):
        return fn()
    cb = _VclCallback(fn)
    raw_ctx = unwrap_uno(ctx)
    poster = raw_ctx.getServiceManager().createInstanceWithContext("com.sun.star.awt.AsyncCallback", raw_ctx)
    poster.addCallback(cb, None)
    assert cb.done.wait(timeout=30.0), "AsyncCallback did not fire within 30s"
    if cb.exc is not None:
        raise cb.exc
    return cb.result


def _wrap_targets(targets: tuple[tuple[str, str], ...], wrap: Callable[[Callable[..., Any]], Callable[..., Any]]) -> None:
    for module_name, qualname in targets:
        *classes, name = qualname.split(".")
        owner = functools.reduce(getattr, classes, importlib.import_module(module_name))
        target = getattr(owner, name)
        if hasattr(target, "__wrapped__"):
            continue  # already done for the office before a recycle
        setattr(owner, name, functools.wraps(target)(wrap(target)))


def _run_on_main_wrapper(helper: Callable[..., Any]) -> Callable[..., Any]:
    def _on_main(*args: Any, **kwargs: Any) -> Any:
        return run_on_vcl_main(_ctx, lambda: helper(*args, **kwargs))

    return _on_main


def _solarmutex_callback_wrapper(fn: Callable[..., Any]) -> Callable[..., Any]:
    def _direct(*args: Any, **kwargs: Any) -> Any:
        prev = getattr(_inside, "active", False)
        _inside.active = True
        try:
            return fn(*args, **kwargs)
        finally:
            _inside.active = prev

    return _direct


def run_unguarded_helpers_on_vcl_main(ctx: Any) -> None:
    """Send the plugin helpers around the unguarded methods through :func:`run_on_vcl_main` for the whole run."""
    global _ctx
    _ctx = ctx
    _wrap_targets(_UNGUARDED_HELPERS, _run_on_main_wrapper)
    _wrap_targets(_SOLARMUTEX_CALLBACKS, _solarmutex_callback_wrapper)
