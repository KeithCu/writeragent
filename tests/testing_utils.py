# testing_utils.py
# Native UNO test harness. Pytest document stubs live in doc_stubs.py
# and are re-exported here so suites keep importing plugin.tests.testing_utils.

# Contents:
#   doc stubs        — re-exported from doc_stubs.py
#   keeper / pool    — _STATE, _NATIVE_DOC_POOL
#   Windows factory  — leftover names, skip_*
#   Draw/Impress     — close_draw_family_doc
#   reset            — _reset_writer_doc / _reset_calc_doc
#   TestingFactory   — create_native_doc, native_doc, execute_tool
#   suite helpers    — execute_calc_tool, native_writer_tool_context,
#                      writer_services_tool_context
#   HTTP mocks       — create_mock_http_response

import _thread
from collections.abc import Callable
import contextlib
import gc
import os
from pathlib import Path
import struct
import sys
import threading
import time
import unittest
import zlib
from typing import Any
from unittest.mock import MagicMock, patch

# testing_runner imports tests.testing_utils while suites import
# plugin.tests.testing_utils; alias both so keeper/pool state is shared.
def _register_testing_utils_aliases() -> None:
    this = sys.modules[__name__]
    # sys.modules alone is not enough: pytest monkeypatch walks parent
    # attributes. The first import may be either dotted name, so bind both.
    import plugin.tests as plugin_tests
    import tests as tests_pkg

    sys.modules["plugin.tests.testing_utils"] = this
    sys.modules["tests.testing_utils"] = this
    plugin_tests.testing_utils = this
    tests_pkg.testing_utils = this


_register_testing_utils_aliases()

from . import doc_stubs as _doc_stubs  # noqa: E402
from plugin.framework.blocking_wait import automatic_gc_suspended  # noqa: E402
from plugin.framework.doc_type import CALC_DOCUMENT_SERVICE  # noqa: E402
from plugin.framework.send_cancellation import SendCancellation  # noqa: E402

# Explicit re-exports: ruff F401 drops unused "from .doc_stubs import X".
ElementStub = _doc_stubs.ElementStub
WriterDocStub = _doc_stubs.WriterDocStub
MockDocument = _doc_stubs.MockDocument
MockTextCursor = _doc_stubs.MockTextCursor
CalcCellStub = _doc_stubs.CalcCellStub
CalcRangeStub = _doc_stubs.CalcRangeStub
CalcSheetStub = _doc_stubs.CalcSheetStub
CalcSheetsStub = _doc_stubs.CalcSheetsStub
CalcControllerStub = _doc_stubs.CalcControllerStub
CalcDocStub = _doc_stubs.CalcDocStub
MockContext = _doc_stubs.MockContext


class _NativeDocPool(dict):
    """Pool for native LibreOffice documents, tracking clean state across tests."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.clean_doc_ids: set = set()

    def clear(self):
        super().clear()
        self.clean_doc_ids.clear()

    def mark_clean(self, doc, clean: bool = True) -> None:
        if clean:
            self.clean_doc_ids.add(id(doc))
        else:
            self.clean_doc_ids.discard(id(doc))

    def is_clean(self, doc) -> bool:
        return id(doc) in self.clean_doc_ids


_NATIVE_DOC_POOL: _NativeDocPool = _NativeDocPool()
_BUILTIN_PARA_STYLES: set = set()
_BUILTIN_CHAR_STYLES: set = set()

# When True, stderr breadcrumbs trace reset_native_doc / _reset_calc_doc steps.
_LOG_NATIVE_DOC_TEARDOWN = False


def _native_teardown_progress(msg: str) -> None:
    if not _LOG_NATIVE_DOC_TEARDOWN:
        return
    from plugin.testing_runner import _progress_verbose as _progress

    _progress(msg)


class _HarnessState:
    """Process-wide leftover / keeper flags shared across both import aliases.

    Leftover paste Writers are never closed because ``close(True)`` hangs 30s on Windows.
    """

    __slots__ = (
        "keeper_uid",
        "keeper_doc",
        "leftover_open",
        "hidden_open_bitmap",
        "notebook_host",
        "math_ole_uids",
    )

    def __init__(self) -> None:
        self.keeper_uid = ""
        self.keeper_doc = None
        self.leftover_open = 0
        self.hidden_open_bitmap = False
        self.notebook_host = False
        self.math_ole_uids: set[str] = set()


_STATE = _HarnessState()


def set_harness_keeper_uid(uid: str, doc=None) -> None:
    """Record the hidden keeper Writer (uid + doc) for later setActiveFrame."""
    uid_s = str(uid or "")
    if uid_s == "-":
        uid_s = ""
    _STATE.keeper_uid = uid_s
    _STATE.keeper_doc = doc if uid_s else None


def _writer_doc_uid(doc) -> str:
    try:
        return str(getattr(doc, "RuntimeUID", None) or "")
    except Exception:
        return ""


def _writer_frame_name(doc) -> str:
    try:
        frame = doc.getCurrentController().getFrame()
        name = frame.getName()
        return str(name or "")
    except Exception:
        return ""


def _native_doc_svc(doc) -> str:
    """Return writer / calc / impress / draw; ``is True`` avoids truthy MagicMock."""
    try:
        if doc.supportsService("com.sun.star.text.TextDocument") is True:
            return "writer"
        if doc.supportsService("com.sun.star.sheet.SpreadsheetDocument") is True:
            return "calc"
        if doc.supportsService("com.sun.star.presentation.PresentationDocument") is True:
            return "impress"
        if doc.supportsService("com.sun.star.drawing.DrawingDocument") is True:
            return "draw"
    except Exception:
        return ""
    return ""


def _iter_open_writer_docs(desktop):
    """Yield (uid, doc) for open TextDocuments. Read-only enum; no close."""
    try:
        enum = desktop.getComponents().createEnumeration()
    except Exception:
        return
    n = 0
    while n < 64:
        try:
            if enum.hasMoreElements() is not True:
                break
            component = enum.nextElement()
        except Exception:
            break
        n += 1
        try:
            if component.supportsService("com.sun.star.text.TextDocument"):
                yield _writer_doc_uid(component), component
        except Exception:
            continue


def reactivate_harness_keeper(desktop=None) -> bool:
    """Reactivate the hidden keeper frame so factory loads do not target a leftover doc."""
    from plugin.testing_runner import _progress_verbose as _progress

    doc = _STATE.keeper_doc
    if doc is None:
        return False
    try:
        frame = doc.getCurrentController().getFrame()
        if desktop is None:
            desktop = frame.getCreator()
        desktop.setActiveFrame(frame)
        _progress("html_paste_writer: keeper reactivated uid=%s" % _STATE.keeper_uid)
        return True
    except Exception as exc:
        _progress(
            "html_paste_writer: keeper reactivate failed uid=%s err=%s"
            % (_STATE.keeper_uid or "-", type(exc).__name__)
        )
        return False


def prepare_windows_writer_factory(ctx) -> int:
    """Harness-only: log foreign leftover Writers and reactivate the keeper.

    After HTML paste on Windows, kept paste Writers (for example from
    ``rich_html``) stay open when ``close`` is skipped; closing them wedges
    later factory loads. Enumerate Writers the harness did not open (neither
    the keeper nor any document in ``_NATIVE_DOC_POOL``), cache that count, and
    ``setActiveFrame`` the keeper without closing paste leftovers. The enum is
    read-only and safe before a load. Returns how many non-harness Writers are
    still open. Windows-only caller. Call before every Windows
    ``private:factory/`` load (Writer or Calc).
    """
    if ctx is None:
        return 0
    from plugin.framework.uno_context import get_desktop
    from plugin.testing_runner import _progress_verbose as _progress

    desktop = get_desktop(ctx)
    keeper = _STATE.keeper_uid
    pooled_uids = sorted(
        uid
        for uid in (_writer_doc_uid(d) for d in _NATIVE_DOC_POOL.values())
        if uid
    )
    harness_uids = set(pooled_uids)
    if keeper:
        harness_uids.add(keeper)
    leftover_uids = []
    leftover_frames = []
    for uid, doc in _iter_open_writer_docs(desktop):
        if not uid or uid in harness_uids:
            continue
        leftover_uids.append(uid)
        leftover_frames.append(_writer_frame_name(doc) or "-")
    leftover_open = len(leftover_uids)
    _set_windows_leftover_open(leftover_open)
    _progress(
        "html_paste_writer: leftovers open=%s uids=%s frames=%s keeper=%s pooled=%s"
        % (leftover_open, leftover_uids, leftover_frames, keeper or "-", pooled_uids)
    )
    reactivate_harness_keeper(desktop)
    return leftover_open


# Last leftover count from prepare lives on _STATE.leftover_open;
# native_doc's Calc-reuse and Draw-family-close checks and skip_windows_cross_app_factory
# read the cached count, because walking desktop.getComponents() there can hang after a paste.
# Only Writers the harness did not open (not keeper, not pooled) count here.


def _set_windows_leftover_open(n: int) -> None:
    """Cache leftover Writer count (prepare writes; native_doc and the cross-app skip read)."""
    _STATE.leftover_open = int(n or 0)


def forget_office_documents() -> None:
    """Clear pooled documents, cached leftover count, per-office Windows flags, and dead-office registries after office recycle.

    The runner calls this when it replaces soffice, because the new office holds none of the
    old documents, restarts RuntimeUID numbering (so stale Math-OLE uids would skip unrelated
    closes), has not hit the system-bitmap error (so Hidden opens should run again), and needs
    fresh GlobalEventBroadcaster listeners.
    """
    _NATIVE_DOC_POOL.clear()
    _set_windows_leftover_open(0)
    _set_windows_hidden_open_bitmap(False)
    _clear_windows_math_ole_uids()
    # Lazy imports: testing_utils is loaded by lightweight unit tests that never import Calc.
    from plugin.calc.python import editor_context_menu, workbook_lifecycle
    from plugin.calc.python.workbook_state import WorkbookState
    from plugin.doc import document_helpers
    from plugin.framework import scratch_writer
    from plugin.notebook import notebook_controls
    from plugin.writer import review_view_attachment

    workbook_lifecycle.reset_for_tests()
    editor_context_menu.reset_for_tests()
    notebook_controls.reset_for_tests()
    document_helpers.reset_for_tests()
    review_view_attachment.reset_for_tests()
    WorkbookState.reset_for_tests()
    scratch_writer.reset_for_tests()


def reinstall_office_hooks_for_tests(ctx: Any) -> None:
    """Re-install the office-scoped UNO hooks the runner uses after ``forget_office_documents()``."""
    from plugin.doc.document_helpers import reinstall_open_doc_types_listener
    from plugin.menu_handlers import install_office_hooks

    install_office_hooks(ctx)
    reinstall_open_doc_types_listener()


def _windows_leftover_open() -> int:
    return int(_STATE.leftover_open or 0)


def _windows_should_reuse_calc(ctx) -> bool:
    """True when Writers the harness did not open (kept paste Writers) are open on Windows, because a new scalc factory hangs with them open (lifecycle doc 34593327841, 34643210006)."""
    if ctx is None or sys.platform != "win32":
        return False
    return _windows_leftover_open() > 0


def note_windows_html_paste_leftover() -> None:
    """Mark leftover_open after ``insert_cell_html_rich`` skips close on Windows."""
    if sys.platform != "win32":
        return
    if _windows_leftover_open() <= 0:
        _set_windows_leftover_open(1)
    # Do not import testing_runner here: unit tests mock sys.platform to
    # win32, and a first import of shutil then looks for _winapi.
    print(
        "html_paste_writer: noted leftover_open=%s" % _windows_leftover_open(),
        file=sys.stderr,
        flush=True,
    )


# >2 leftover Writers: a cross-app Draw/Impress factory load hangs 30s on Windows (3 hung; 4 was too loose).
_WINDOWS_CROSS_APP_LEFTOVER_MAX = 2


def _raise_windows_skip(log_line: str, skip_msg: str) -> None:
    """Print a leftover skip breadcrumb and raise unittest.SkipTest."""

    print(log_line, file=sys.stderr, flush=True)
    raise unittest.SkipTest(skip_msg)


def windows_cross_app_factory_unsafe(leftover_open: int | None = None) -> bool:
    """True when leftover Draw/Impress factory would hang on Windows."""
    if leftover_open is None:
        leftover_open = _windows_leftover_open()
    return sys.platform == "win32" and int(leftover_open or 0) > _WINDOWS_CROSS_APP_LEFTOVER_MAX


def skip_windows_cross_app_factory(factory_url: str, leftover_open: int) -> None:
    """Skip leftover Draw/Impress factory when leftover Writer count exceeds the Windows limit."""
    if factory_url not in ("private:factory/sdraw", "private:factory/simpress"):
        return
    if not windows_cross_app_factory_unsafe(leftover_open):
        return
    app = factory_url.rsplit("/", 1)[-1]
    _raise_windows_skip(
        "windows leftover skip: leftover %s leftovers=%s" % (app, leftover_open),
        "Windows leftover Draw/Impress skip (%s, leftovers=%s)" % (app, leftover_open),
    )


def _set_windows_hidden_open_bitmap(on: bool) -> None:
    _STATE.hidden_open_bitmap = bool(on)


def _windows_hidden_open_bitmap() -> bool:
    return bool(_STATE.hidden_open_bitmap)


def windows_hidden_open_bitmap_err(err: str | None) -> bool:
    """True when a Windows Hidden sibling open failed with system bitmap."""
    if sys.platform != "win32" or not err:
        return False
    return "system bitmap" in str(err).lower()


def skip_windows_hidden_open_after_bitmap(reason: str) -> None:
    """Skip a later Hidden sibling open or Hidden ``_blank`` load, because the next Hidden open hangs 30s after a Windows system-bitmap failure."""
    if not _windows_hidden_open_bitmap():
        return
    _raise_windows_skip(
        "windows hidden skip: %s after system bitmap" % reason,
        "Windows Hidden skip after system bitmap (%s)" % reason,
    )


def set_uno_dialog_visible(dlg: Any, visible: bool) -> None:
    """Show or hide a ``UnoControlDialog`` via its peer without holding ``UnoControlContainer::GetMutex()``.

    Avoids the Windows URP ``GetMutex`` / ``SendMessageW`` deadlock; see
    ``docs/framework/uno-test-lifecycle.md`` (Windows URP ``UnoControlDialog.setVisible`` /
    ``dispose`` deadlock).
    """
    dlg.getPeer().setVisible(visible)


def dispose_uno_dialog(dlg: Any) -> None:
    """Tear down a ``UnoControlDialog`` over URP without deadlocking or freeing ``ImplFrameData`` early.

    Child controls share the dialog frame's ``ImplFrameData`` (``vcl/source/window/stacking.cxx``)
    and read or clear it during ``Window::dispose`` (``vcl/source/window/window.cxx``), so children
    must be disposed before the top-level peer. Disposing the peer before ``dlg.dispose()`` keeps
    ``WinSalInstance::DestroyFrame`` out from under ``UnoControlContainer::dispose``'s
    ``GetMutex()`` guard.
    """
    # Shared helper: callers may dispose a dialog that was never mapped or already lost its peer.
    peer = dlg.getPeer()
    if peer is not None:
        peer.setVisible(False)
    for ctrl in dlg.getControls():
        ctrl.dispose()
    if peer is not None:
        peer.dispose()
    dlg.dispose()


def note_windows_hidden_open_bitmap(err: str | None) -> None:
    """Record a Windows Hidden bitmap so later sibling opens skip."""
    if not windows_hidden_open_bitmap_err(err):
        return
    _set_windows_hidden_open_bitmap(True)
    print(
        "windows hidden bitmap: later Hidden opens skip",
        file=sys.stderr,
        flush=True,
    )


def set_windows_notebook_host(on: bool) -> None:
    """Use a separate pooled Writer for notebook UNO suites so form-run state does not leak."""
    _STATE.notebook_host = bool(on)


def _windows_notebook_host() -> bool:
    return bool(_STATE.notebook_host)


def _reraise_native_open_failure(
    exc: BaseException, factory_url: str, pre_open: str = "no_probe"
) -> None:
    """Re-raise factory-open failures with the previous-test breadcrumb attached.

    URP ``DisposedException`` on ``loadComponentFromURL`` usually means the
    *previous* ``@with_native_doc`` close killed soffice/the bridge. Keep
    ``Binary URP bridge`` in the message so ``_is_uno_bridge_disposed`` still
    matches and the runner aborts remaining suites. ``pre_open`` is the cheap
    getServiceManager probe taken *before* load (alive vs already disposed).
    """
    from plugin.testing_runner import (
        _is_uno_bridge_disposed,
        _progress,
        format_lifecycle_breadcrumb,
    )

    crumb = format_lifecycle_breadcrumb()
    if _is_uno_bridge_disposed(exc):
        msg = (
            "create_native_doc loadComponentFromURL(%s) DisposedException / URP dead "
            "pre_open=%s (%s: %s) %s"
            % (factory_url, pre_open, type(exc).__name__, exc, crumb)
        )
        _progress("LIFECYCLE native_doc open FAIL %s" % msg)
        raise RuntimeError("Binary URP bridge disposed during call; %s" % msg) from exc
    raise


def _log_close_doc_failure(exc: BaseException) -> None:
    """Log (do not re-raise) a dispose during ``close_doc`` so the trail is named."""
    from plugin.testing_runner import (
        _is_uno_bridge_disposed,
        _progress,
        _soffice_pids,
        format_lifecycle_breadcrumb,
    )

    if not _is_uno_bridge_disposed(exc):
        return
    _progress(
        "LIFECYCLE close_doc dispose pids=%s %s"
        % (_soffice_pids(), format_lifecycle_breadcrumb())
    )


def _log_office_health_after_close(ctx, doc_type: str) -> None:
    """Harness-only: probe the desktop after close; log if the office is already dead.

    Draw/Impress never reuse a pooled doc, so each test closes. If that close
    (or a delayed crash) kills URP, the next factory open is the named victim.
    This probe prints at close time. It does not restart office or skip tests.
    """
    from plugin.testing_runner import (
        _is_uno_bridge_disposed,
        _progress,
        _soffice_pids,
        format_lifecycle_breadcrumb,
    )

    try:
        from plugin.framework.uno_context import get_desktop

        desktop = get_desktop(ctx)
        desktop.getComponents()
    except Exception as exc:
        if _is_uno_bridge_disposed(exc):
            _progress(
                "LIFECYCLE office dead after close doc_type=%s pids=%s %s"
                % (doc_type, _soffice_pids(), format_lifecycle_breadcrumb())
            )


def _default_native_doc_reuse(doc_type: str) -> bool:
    return doc_type in ("calc", "writer")


# Pre-close URP settle after gc.collect() (see close_doc). Draw soak amplifier
# was duplicate_slide + held SvxShape proxies; Writer forms/charts/shapes share
# the SfxItemPool path. Measured 0/80 on the killer; post-close wait did not help.
_CLOSE_DOC_URP_SETTLE_S = 0.05

# Post-close and pre-close URP settle durations for Draw/Impress teardown.
# Without post-close settle, the next factory load hangs; without pre-close
# settle, already-queued async URP releases on TID "releasehack"
# (binaryurp/source/bridge.cxx:Bridge::makeReleaseCall) race close(True)'s
# SdrModel/SfxItemPool teardown (svx/source/unodraw/unoshape.cxx:~SvxShape).
# 0.15 s (POSIX) / 0.25 s (Windows, ~20 s total across Windows Draw/Impress
# tests) passed 30/30 Linux MALLOC_PERTURB_=170 200-cell backlog closes vs
# aborting at iter 4/15 with 0 s (GHA 46596170499), and passed all 3 Windows
# UNO shards (draw_tables 8/8, peer_message 6/6) in GHA 46603582519. Windows
# stays below the 0.75 s #716 value that was paired with setModified +
# gc.collect and hung peer Impress. Keep these out of close_doc so Writer/Calc
# closes are not taxed.
_DRAW_FAMILY_POST_CLOSE_SETTLE_S = 0.75 if sys.platform == "win32" else 0.15
_DRAW_FAMILY_PRE_CLOSE_SETTLE_S = 0.25 if sys.platform == "win32" else 0.15


def _draw_family_raw_close() -> bool:
    """True on Windows where Impress/Draw skips pre-close ``setModified`` and ``gc.collect`` because those hang close."""
    return sys.platform == "win32"


def _draw_family_doc_label(doc) -> str:
    """Harness-only: impress / draw / unknown for close breadcrumbs."""
    try:
        # ``is True``: MagicMock.supportsService() is truthy and must not
        # look like Draw-family during unit tests (Windows pytest).
        if doc.supportsService("com.sun.star.presentation.PresentationDocument") is True:
            return "impress"
    except Exception:
        pass
    try:
        if doc.supportsService("com.sun.star.drawing.DrawingDocument") is True:
            return "draw"
    except Exception:
        pass
    return "unknown"


# plugin/draw/math_insert.py MATH_CLSID; closing a Draw doc holding this OLE can crash soffice on Windows.
_MATH_OLE_CLSID = "078B7ABA-54FC-457F-8551-6147e776a997"


def mark_windows_math_ole_doc(doc) -> None:
    """Record a Draw/Impress doc holding a Math OLE so Windows teardown skips closing it."""
    if sys.platform != "win32" or not doc:
        return
    try:
        uid = str(getattr(doc, "RuntimeUID", None) or "")
    except Exception:
        uid = ""
    if not uid:
        return
    _STATE.math_ole_uids.add(uid)


def _windows_math_ole_uids() -> set[str]:
    return set(_STATE.math_ole_uids)


def _clear_windows_math_ole_uids() -> None:
    """Drop all Math-OLE marks (recycle and unit tests)."""
    _STATE.math_ole_uids.clear()


def _draw_doc_has_math_ole(doc) -> bool:
    """True when a Draw/Impress page still has a Math OLE2Shape."""
    if not doc:
        return False
    try:
        pages = doc.getDrawPages()
        n_pages = pages.getCount()
    except Exception:
        return False
    try:
        page_count = int(n_pages)
    except (TypeError, ValueError):
        return False
    for i in range(page_count):
        try:
            page = pages.getByIndex(i)
            n_shapes = int(page.getCount())
        except Exception:
            continue
        for j in range(n_shapes):
            try:
                shape = page.getByIndex(j)
                clsid = str(getattr(shape, "CLSID", "") or "")
            except Exception:
                continue
            if clsid == _MATH_OLE_CLSID:
                return True
    return False


def _windows_should_skip_math_ole_close(uid: str = "") -> bool:
    """True when Windows must not ``close_doc`` this marked Math OLE uid.

    Extra UNO on Math-OLE Draw docs during teardown can exit soffice early on
    Windows. Skip close only when ``mark_windows_math_ole_doc`` recorded the
    uid; do not walk the document. Unmarked Draw close stays GC + 50 ms +
    ``close(True)``. Harness-only; not a product fix.
    """
    if sys.platform != "win32" or not uid:
        return False
    return uid in _windows_math_ole_uids()


def _windows_should_skip_draw_family_close() -> bool:
    """True when native_doc must not close Impress/Draw on Windows.

    When Writers the harness did not open (kept paste Writers) are open,
    ``close_draw_family_doc`` on win32 can kill soffice during raw ``close(True)``
    and abort the runner. Skip ``close_draw_family_doc`` on win32 only when
    ``_windows_leftover_open() > 0``. The caller drops the proxy and requests a
    suite-end recycle. Peer skip-close uses the same rule. Math OLE Draw still
    uses ``close_doc`` with its own skip. Harness-only; not a product fix.
    """
    if sys.platform != "win32":
        return False
    return _windows_leftover_open() > 0


def _release_undo_actions_before_close(doc) -> None:
    """Drop WriterAgent undo-action shape proxies before close or when the harness clears undo.

    Runs before GC/settle on close so URP releasehack finishes before close(True), and
    after ``_clear_undo`` empties the stack so cleared actions do not stay tracked across
    pooled-document resets.
    """
    # Lazy: host boundary; unit tests import testing_utils without PyUNO.
    try:
        from plugin.doc.compound_undo import release_document_undo_actions

        release_document_undo_actions(doc)
    except Exception as exc:
        from plugin.testing_runner import _progress_verbose

        _progress_verbose("release_undo_actions_before_close failed: %s: %s" % (type(exc).__name__, exc))


def close_draw_family_doc(doc):
    """Harness-only Impress/Draw close. Does **not** go through ``close_doc``.

    On Windows, pre-close ``setModified`` and ``gc.collect`` hang close/dispose,
    so Draw-family teardown skips both, pauses automatic GC, waits
    ``_DRAW_FAMILY_PRE_CLOSE_SETTLE_S`` so already-queued async URP releases on
    TID ``releasehack`` finish ``~SvxShape`` / ``~SdrObject`` before
    ``close(True)`` destroys ``SdrModel``'s ``SfxItemPool``, then calls
    ``close(True)``. Callers drop the proxy and run
    ``settle_after_draw_family_close``. POSIX still marks unmodified and runs
    ``gc.collect()`` before the same GC-paused settle and ``close(True)``.
    Peer tests keep Writer open across the Windows raw close and re-activate
    it before closing Writer. Logs svc/uid and each step. Harness-only; not a
    product fix.
    """
    if not doc:
        return
    from plugin.testing_runner import _progress, _progress_verbose

    svc = _draw_family_doc_label(doc)
    uid = "?"
    try:
        uid = str(getattr(doc, "RuntimeUID", None) or "?")
    except Exception:
        uid = "?"
    _progress_verbose("close_draw_family: start svc=%s uid=%s" % (svc, uid))
    _release_undo_actions_before_close(doc)
    if _draw_family_raw_close():
        # Skip setModified and gc.collect — those hang Windows peer Impress close/dispose.
        step = "raw close"
    else:
        try:
            if hasattr(doc, "setModified"):
                doc.setModified(False)
                _progress_verbose("close_draw_family: setModified(False) ok svc=%s uid=%s" % (svc, uid))
        except Exception as exc:
            _progress_verbose(
                "close_draw_family: setModified skipped svc=%s uid=%s err=%s"
                % (svc, uid, type(exc).__name__)
            )
        gc.collect()
        step = "close"
    _progress_verbose(
        "close_draw_family: settle %.2fs then %s(True) start svc=%s uid=%s"
        % (_DRAW_FAMILY_PRE_CLOSE_SETTLE_S, step, svc, uid)
    )
    # Pause automatic GC across both the pre-close settle and close(True):
    # - The settle lets refcount-dropped proxies already queued on URP TID "releasehack"
    #   (binaryurp/source/bridge.cxx:Bridge::makeReleaseCall) finish ~SvxShape / ~SdrObject
    #   before close(True) tears down SdrModel's SfxItemPool (svx/source/unodraw/unoshape.cxx).
    # - Pausing automatic GC stops other runner threads from dispatching fresh cyclic-GC
    #   releases while sleeping or while PyUNO drops the GIL inside close(True); see
    #   close_scratch_document for the frame-cycle details.
    # The try stays inside the with so a close failure is logged before GC is restored and collected.
    with automatic_gc_suspended():
        time.sleep(_DRAW_FAMILY_PRE_CLOSE_SETTLE_S)
        try:
            if hasattr(doc, "close"):
                doc.close(True)
            elif hasattr(doc, "dispose"):
                doc.dispose()
        except Exception as exc:
            _log_close_doc_failure(exc)
            _progress(
                "close_draw_family: %s failed svc=%s uid=%s err=%s"
                % (step, svc, uid, type(exc).__name__)
            )
        else:
            _progress_verbose("close_draw_family: %s(True) done svc=%s uid=%s" % (step, svc, uid))


def settle_after_draw_family_close() -> None:
    """GC and sleep after closing Impress/Draw so URP teardown finishes before the next factory load.

    Call after ``close_draw_family_doc`` and after dropping the local reference,
    because the next factory load hangs if the proxy is still held or skipped.
    """
    gc.collect()
    time.sleep(_DRAW_FAMILY_POST_CLOSE_SETTLE_S)


# offapi/com/sun/star/sheet/CellFlags.idl — VALUE|DATETIME|STRING|ANNOTATION|FORMULA|HARDATTR|STYLES|OBJECTS|EDITATTR|FORMATTED
_CALC_CLEAR_ALL = 1 | 2 | 4 | 8 | 16 | 32 | 64 | 128 | 256 | 512


def _native_doc_alive(doc) -> bool:
    try:
        doc.getCurrentController()
        return True
    except Exception:
        return False


def _clear_named_container(container) -> None:
    if container is None or not hasattr(container, "getElementNames"):
        return
    for name in list(container.getElementNames()):
        try:
            container.removeByName(name)
        except Exception:
            pass


def _clear_undo(doc) -> None:
    try:
        mgr = doc.getUndoManager()
        if mgr is not None:
            mgr.clear()
            _release_undo_actions_before_close(doc)
    except Exception:
        pass


def _remove_all_calc_charts(doc) -> None:
    sheets = doc.getSheets()
    for i in range(sheets.getCount()):
        try:
            charts = sheets.getByIndex(i).getCharts()
            for name in list(charts.getElementNames()):
                try:
                    charts.removeByName(name)
                except Exception:
                    pass
        except Exception:
            pass
    try:
        objs = doc.getEmbeddedObjects()
        for name in list(objs.getElementNames()):
            try:
                objs.removeByName(name)
            except Exception:
                pass
    except Exception:
        pass


def _probe_soffice_before_udprops(doc, _ctx=None) -> None:
    """Cheap RuntimeUID read before clearing udprops; avoids desktop.getComponents() after paste close."""
    _native_teardown_progress("udprops probe: RuntimeUID start")
    try:
        uid = getattr(doc, "RuntimeUID", None)
        _native_teardown_progress("udprops probe: RuntimeUID done uid=%s" % uid)
    except Exception as exc:
        _native_teardown_progress("udprops probe: RuntimeUID failed %r" % (exc,))


def _clear_writeragent_udprops(doc, ctx=None) -> None:
    # Write the scripts UDProp directly because doc.isReadonly() hung on Windows;
    # do not skip this write, because skipping relocated the hang to getDocumentProperties().
    from plugin.doc import udprops as udprops_mod

    # Keep suite noise low: the desktop/clipboard probe runs only when
    # with_native_doc armed teardown logs (test_insert_cell_html).
    if _LOG_NATIVE_DOC_TEARDOWN and ctx is not None:
        _probe_soffice_before_udprops(doc, ctx)
    try:
        from plugin.calc.python.spill import SPILL_REGISTRY_PROP
        from plugin.scripting.document_scripts import DOCUMENT_SCRIPTS_UDPROP
        from plugin.scripting.session_manager import PYTHON_WORKBOOK_SESSION_PROP

        _native_teardown_progress("udprops clear: DOCUMENT_SCRIPTS start")
        udprops_mod.set_document_property(doc, DOCUMENT_SCRIPTS_UDPROP, "")
        _native_teardown_progress("udprops clear: DOCUMENT_SCRIPTS done")
        udprops_mod.set_document_property(doc, PYTHON_WORKBOOK_SESSION_PROP, "")
        udprops_mod.set_document_property(doc, "WriterAgentSessionID", "")
        udprops_mod.set_document_property(doc, SPILL_REGISTRY_PROP, "")
        _native_teardown_progress("udprops clear: all done")
    except Exception:
        pass


def _remove_all_calc_pivots(doc) -> None:
    # A pivot left on Sheet1 is written out again over later tests' cells when the doc is
    # reloaded, and LibreOffice 26.8 shows #SPILL! there (ScDPObject::Output).
    sheets = doc.getSheets()
    for i in range(sheets.getCount()):
        pivots = sheets.getByIndex(i).getDataPilotTables()
        for name in list(pivots.getElementNames()):
            pivots.removeByName(name)


def _reset_calc_workbook_state(doc) -> None:
    """Detach SheetModifyDispatcher listeners, cancel pending debounce passes, and clear WorkbookState."""
    from plugin.calc.python.workbook_state import WorkbookState

    state = WorkbookState.known(doc)
    if state is None:
        return
    state.detach_listeners()
    state.clear()


def _clear_calc_conditional_format_ranges(sheet) -> None:
    """Clear leftover conditional formats after the used-area wipe.

    A rule on an empty cell sits outside the used area. Clearing each remaining
    rule's range removes the cell attribute and the list entry.
    """
    for fmt in list(sheet.ConditionalFormats.getConditionalFormats()):
        fmt.getPropertyValue("Range").clearContents(_CALC_CLEAR_ALL)


def _reset_calc_doc(doc, ctx) -> None:  # ctx unused; same signature as writer reset
    _native_teardown_progress("native_doc: _reset_calc_doc start")
    _reset_calc_workbook_state(doc)
    _native_teardown_progress("native_doc: _reset_calc_doc remove_charts start")
    _remove_all_calc_charts(doc)
    _native_teardown_progress("native_doc: _reset_calc_doc remove_charts done")
    _native_teardown_progress("native_doc: _reset_calc_doc remove_pivots start")
    _remove_all_calc_pivots(doc)
    _native_teardown_progress("native_doc: _reset_calc_doc remove_pivots done")
    sheets = doc.getSheets()
    while sheets.getCount() > 1:
        name = sheets.getByIndex(sheets.getCount() - 1).Name
        sheets.removeByName(name)
    sheet = sheets.getByIndex(0)
    try:
        draw_page = sheet.getDrawPage()
        while draw_page.getCount() > 0:
            draw_page.remove(draw_page.getByIndex(draw_page.getCount() - 1))
    except Exception:
        pass
    try:
        if sheet.Name != "Sheet1":
            sheet.setName("Sheet1")
    except Exception:
        pass
    # Hidden and filtered flags survive clearContents. Showing a hidden row also clears its
    # filtered flag (ScTable::ShowRows, sc/source/core/data/table2.cxx). With rows still filtered,
    # copyRange skips them and getSelection() leaves them out (ScTabViewObj::getSelection).
    sheet.getRows().IsVisible = True
    sheet.getColumns().IsVisible = True
    try:
        _native_teardown_progress("native_doc: _reset_calc_doc clearContents start")
        cursor = sheet.createCursor()
        cursor.gotoStartOfUsedArea(False)
        cursor.gotoEndOfUsedArea(True)
        try:
            cursor.merge(False)
        except Exception:
            pass
        # gotoEndOfUsedArea uses GetTableArea / GetPrintArea
        # (sc/source/ui/unoobj/cursuno.cxx ScCellCursorObj::gotoEndOfUsedArea,
        # sc/source/core/data/table1.cxx ScTable::GetPrintArea). Direct formatting
        # expands that area. A conditional format on an empty cell sits outside it.
        cursor.clearContents(_CALC_CLEAR_ALL)
        _clear_calc_conditional_format_ranges(sheet)
        _native_teardown_progress("native_doc: _reset_calc_doc clearContents done")
    except Exception:
        _native_teardown_progress("native_doc: _reset_calc_doc clearContents fallback start")
        cursor = sheet.createCursor()
        cursor.gotoStartOfUsedArea(False)
        cursor.gotoEndOfUsedArea(True)
        cursor.clearContents(_CALC_CLEAR_ALL)
        _clear_calc_conditional_format_ranges(sheet)
        _native_teardown_progress("native_doc: _reset_calc_doc clearContents fallback done")
    _clear_named_container(getattr(doc, "NamedRanges", None))
    try:
        _clear_named_container(sheet.NamedRanges)
    except Exception:
        pass
    _clear_named_container(getattr(doc, "DatabaseRanges", None))
    try:
        import uno

        settings = doc.getNumberFormatSettings()
        nd = uno.createUnoStruct("com.sun.star.util.Date")
        nd.Year, nd.Month, nd.Day = 1899, 12, 30
        settings.setPropertyValue("NullDate", nd)
    except Exception:
        pass
    try:
        # Tests may turn AutoCalc off; a pooled Calc doc must start with the default.
        doc.enableAutomaticCalculation(True)
    except Exception:
        pass
    try:
        controller = doc.getCurrentController()
        controller.setActiveSheet(sheet)
        controller.select(sheet.getCellByPosition(0, 0))
        _native_teardown_progress("native_doc: _reset_calc_doc select done")
    except Exception:
        pass
    _clear_writeragent_udprops(doc, ctx)
    _clear_undo(doc)
    _native_teardown_progress("native_doc: _reset_calc_doc done")


# Built-in styles that tests rewrite (inserting HTML restyles Heading 1 and Heading 2, for
# example), captured once from the first pooled document so reset can undo it. Only the short
# list below is read and restored: touching a style makes LibreOffice build it, and building
# Preformatted Text or Source Text puts a fixed-pitch Liberation Mono font into the document,
# so a later test that sets that font by name would export it as Liberation Mono1.
# Style name -> (fingerprint property names, fingerprint values, {property: (set directly, value)}).
_WRITER_STYLE_FAMILIES = ("ParagraphStyles", "CharacterStyles")
_WRITER_STYLE_SENTINELS: dict[str, tuple[str, ...]] = {
    "ParagraphStyles": tuple("Heading %d" % level for level in range(1, 11))
    + ("Title", "Subtitle", "Text body", "Quotations", "Table Heading", "Table Contents"),
    "CharacterStyles": ("Emphasis", "Strong Emphasis", "Internet Link"),
}
_WRITER_STYLE_FINGERPRINT_PROPS = (
    "CharFontName",
    "CharHeight",
    "CharWeight",
    "CharPosture",
    "CharColor",
    "NumberingStyleName",
    "ParaAdjust",
    "ParaTopMargin",
    "ParaBottomMargin",
    "ParaLeftMargin",
    "ParaRightMargin",
    "ParaFirstLineIndent",
    "ParaBackColor",
    "ParentStyle",
)
_WRITER_STYLE_BASELINE: dict[str, dict[str, tuple[tuple[str, ...], tuple[Any, ...], dict[str, tuple[bool, Any]]]]] = {}
_PROPERTY_ATTRIBUTE_READONLY = 16  # com.sun.star.beans.PropertyAttribute.READONLY


def _writer_style_values(style: Any, names: tuple[str, ...]) -> tuple[Any, ...]:
    try:
        return tuple(style.getPropertyValues(names))
    except Exception:
        return tuple(_writer_style_value_or_none(style, name) for name in names)


def _writer_style_value_or_none(style: Any, name: str) -> Any:
    try:
        return style.getPropertyValue(name)
    except Exception:
        return None


def _writer_style_snapshot(style: Any) -> dict[str, tuple[bool, Any]]:
    """Writable plain-valued properties of a style as ``{name: (set directly, value)}``."""
    try:
        names = tuple(
            prop.Name
            for prop in style.getPropertySetInfo().getProperties()
            if not (prop.Attributes & _PROPERTY_ATTRIBUTE_READONLY)
        )
        states = style.getPropertyStates(names)
    except Exception:
        return {}
    values = _writer_style_values(style, names)
    out: dict[str, tuple[bool, Any]] = {}
    for name, state, value in zip(names, states, values):
        # Interface-valued properties (complex colors, graphics) are proxies that cannot be compared.
        if type(value).__name__ == "pyuno":
            continue
        out[name] = (str(getattr(state, "value", state)) == "DIRECT_VALUE", value)
    return out


def _capture_writer_style_baseline(doc: Any) -> None:
    """Record the sentinel built-in styles and the built-in style names of a fresh Writer document, once per process."""
    if _WRITER_STYLE_BASELINE:
        return
    try:
        families = doc.getStyleFamilies()
    except Exception:
        return
    for family_name in _WRITER_STYLE_FAMILIES:
        captured: dict[str, tuple[tuple[str, ...], tuple[Any, ...], dict[str, tuple[bool, Any]]]] = {}
        try:
            styles = families.getByName(family_name)
            # Names only: getElementNames lists every built-in style without building it.
            style_names = list(styles.getElementNames())
        except Exception:
            continue
        if family_name == "ParagraphStyles":
            _BUILTIN_PARA_STYLES.update(style_names)
        elif family_name == "CharacterStyles":
            _BUILTIN_CHAR_STYLES.update(style_names)
        for name in _WRITER_STYLE_SENTINELS.get(family_name, ()):
            if name not in style_names:
                continue
            try:
                style = styles.getByName(name)
                info = style.getPropertySetInfo()
                fp_names = tuple(n for n in _WRITER_STYLE_FINGERPRINT_PROPS if info.hasPropertyByName(n))
                captured[name] = (fp_names, _writer_style_values(style, fp_names), _writer_style_snapshot(style))
            except Exception:
                continue
        _WRITER_STYLE_BASELINE[family_name] = captured


def _restore_writer_builtin_styles(doc: Any) -> None:
    """Put back any sentinel built-in paragraph or character style a test rewrote.

    One batched read of a few key properties per style spots a changed style cheaply; only
    those are compared property by property and restored.
    """
    if not _WRITER_STYLE_BASELINE:
        return
    try:
        families = doc.getStyleFamilies()
    except Exception:
        return
    for family_name, baseline in _WRITER_STYLE_BASELINE.items():
        try:
            styles = families.getByName(family_name)
        except Exception:
            continue
        for name, (fp_names, fp_values, snapshot) in baseline.items():
            try:
                if not styles.hasByName(name):
                    continue
                style = styles.getByName(name)
                if _writer_style_values(style, fp_names) == fp_values:
                    continue
                current = _writer_style_snapshot(style)
                for prop, wanted in snapshot.items():
                    if current.get(prop) == wanted:
                        continue
                    try:
                        if wanted[0]:
                            style.setPropertyValue(prop, wanted[1])
                        else:
                            style.setPropertyToDefault(prop)
                    except Exception:
                        pass
            except Exception:
                continue


def _reset_writer_style_families(doc) -> None:
    """Drop user HTML styles and restore built-in CharWeight (Standard can pick up bold)."""
    try:
        families = doc.getStyleFamilies()
    except Exception:
        return
    # Restore "Standard" paragraph style properties (the primary built-in style that picks up bold/char formatting)
    try:
        para_styles = families.getByName("ParagraphStyles")
        if para_styles.hasByName("Standard"):
            std = para_styles.getByName("Standard")
            for prop in (
                "CharWeight",
                "CharHeight",
                "CharPosture",
                "CharUnderline",
                "CharOverline",
                "CharColor",
                "CharBackColor",
                "CharFontName",
                "CharFontNameAsian",
                "CharFontNameComplex",
            ):
                try:
                    std.setPropertyToDefault(prop)
                except Exception:
                    pass
    except Exception:
        pass

    global _BUILTIN_PARA_STYLES, _BUILTIN_CHAR_STYLES
    for family_name, builtin_set in (
        ("ParagraphStyles", _BUILTIN_PARA_STYLES),
        ("CharacterStyles", _BUILTIN_CHAR_STYLES),
    ):
        try:
            styles = families.getByName(family_name)
        except Exception:
            continue
        try:
            names = list(styles.getElementNames())
        except Exception:
            continue
        if not builtin_set:
            for name in names:
                try:
                    st = styles.getByName(name)
                    if hasattr(st, "isUserDefined") and not bool(st.isUserDefined()):
                        builtin_set.add(name)
                except Exception:
                    builtin_set.add(name)
        for name in names:
            if name not in builtin_set:
                try:
                    styles.removeByName(name)
                except Exception:
                    pass
    _restore_writer_builtin_styles(doc)


def _reset_writer_page_regions(doc) -> None:
    """Switch leftover headers and footers off and reset PageDescName to Standard."""
    try:
        styles = doc.getStyleFamilies().getByName("PageStyles")
    except Exception:
        styles = None
    if styles is not None:
        try:
            names = list(styles.getElementNames())
        except Exception:
            names = []
        for name in names:
            try:
                style = styles.getByName(name)
            except Exception:
                continue
            # Switching a header or footer off deletes its text, tables, paragraph formatting,
            # height and sharing flags, and switching it on later builds a fresh, empty, shared
            # one (sw/source/core/layout/atrfrm.cxx lcl_DelHFFormat; unostyle.cxx
            # SwXPageStyle::SetPropertyValues_Impl). Emptying the text instead would leave the
            # last paragraph's style, alignment and margins for the next test. If this raises,
            # native_doc closes the document and opens a new one.
            # A test that sets HeaderIsShared or FooterIsShared back to True after unsharing must
            # use reuse=False: LibreOffice keeps a hidden copy of the first-page text that
            # switching the header off does not delete (SwXPageStyle::setPropertyValue,
            # StashFrameFormat).
            header_on, footer_on = style.getPropertyValues(("HeaderIsOn", "FooterIsOn"))
            if header_on:
                style.setPropertyValue("HeaderIsOn", False)
            if footer_on:
                style.setPropertyValue("FooterIsOn", False)
    try:
        body = doc.getText().createTextCursor()
        body.gotoStart(False)
        body.gotoEnd(True)
        body.setPropertyValue("PageDescName", "Standard")
        # A leftover offset renumbers the next test's page fields.
        body.setPropertyValue("PageNumberOffset", None)
    except Exception:
        pass


def _reset_writer_draw_page(doc) -> None:
    """Remove shapes left on the draw page after the wipe.

    Free shapes (custom, drawing, and control shapes, for example one anchored to the page) are
    not in the text-content collections the wipe walks, and deleting the body text does not
    remove a shape that is not anchored in it. One left behind changes the draw-page count and
    index 0 for every later suite, and shape text joins the chat context.
    """
    try:
        page = doc.getDrawPage()
        count = int(page.getCount())
    except Exception:
        return
    for index in range(count - 1, -1, -1):
        try:
            page.remove(page.getByIndex(index))
        except Exception:
            pass


def _leave_writer_draw_shell(helper, frame) -> None:
    """Leave Writer's draw shell so the view has a text caret again.

    Selecting a shape marks it in the draw view. ``SwXTextView::select`` of a text
    cursor then calls ``EnterStdMode``, which does not unmark draw objects
    (sw/source/uibase/uno/unotxvw.cxx:164, sw/source/uibase/wrtsh/select.cxx:572).
    The view cursor then raises "no text selection"
    (sw/source/uibase/uno/unotxvw.cxx:846-860). ``FN_ESCAPE`` leaves draw mode
    (sw/source/uibase/uiview/view2.cxx:1232-1252). Writer can apply that shell
    change up to 120 ms late (``SwView::AttrChangedNotify`` defers ``SelectShell``
    to a 120 ms timer, sw/source/uibase/uiview/view.cxx:548-573, :843);
    ``SwXTextView::getSelection`` calls ``StopShellTimer()``
    (sw/source/uibase/uno/unotxvw.cxx:262-263), which runs a pending
    ``SelectShell`` at once (view.cxx:1923-1936).
    """
    helper.executeDispatch(frame, ".uno:Escape", "", 0, ())
    # Escape queues the switch back to the text shell; reading the selection
    # applies it at once so the following ResetAttributes sees a text caret.
    frame.getController().getSelection()


def _writer_pool_is_clean(doc) -> bool:
    """False if wipe left text, bold, graphics, draw-page shapes, or no text caret — caller should factory-load."""
    try:
        if (doc.getText().getString() or "").strip():
            return False
        cursor = doc.getText().createTextCursor()
        cursor.gotoStart(False)
        if float(cursor.getPropertyValue("CharWeight") or 100) >= 135.0:
            return False
        if hasattr(doc, "getGraphicObjects") and doc.getGraphicObjects().getCount() > 0:
            return False
        if hasattr(doc, "getDrawPage") and doc.getDrawPage().getCount() > 0:
            return False
        # getStart raises "no text selection" while the view is still in the draw shell.
        doc.getCurrentController().getViewCursor().getStart()
    except Exception:
        return False
    return True


def _reset_writer_doc(doc, ctx) -> None:
    # Do not wrap the wipe in lockControllers. Deleting the body text empties sections such as
    # a table of contents, and Writer keeps their frames half-dead until the next layout pass
    # (sw/source/core/layout/sectfrm.cxx SwSectionFrame::DelEmpty -> SwRootFrame::InsertEmptySct,
    # flushed by SwLayAction through DeleteEmptySct). Each unlocked UNO call below ends its own
    # layout action, so those frames are gone before the next step. Under one lock they live on
    # through the dispatches and the section removal, and LibreOffice 26.2 aborts (SalAbort)
    # while wiping a document that holds a table of contents.
    try:
        doc.setPropertyValue("RecordChanges", False)
    except Exception:
        pass
    helper = ctx.getServiceManager().createInstanceWithContext("com.sun.star.frame.DispatchHelper", ctx)
    frame = None
    try:
        frame = doc.getCurrentController().getFrame()
        helper.executeDispatch(frame, ".uno:AcceptAllTrackedChanges", "", 0, ())
    except Exception:
        pass
    try:
        cursor = doc.getText().createTextCursor()
        cursor.gotoStart(False)
        cursor.gotoEnd(True)
        cursor.setString("")
        cursor.gotoStart(False)
        cursor.gotoEnd(True)
        # The one paragraph left can keep a heading style, list, or character style; HTML
        # inserted at "end" with apply_styles=False would then inherit them. ResetAttributes
        # below clears direct formatting but not these.
        try:
            cursor.setPropertyValue("ParaStyleName", "Standard")
        except Exception:
            pass
        try:
            cursor.setPropertyValue("NumberingRules", None)
        except Exception:
            pass
        try:
            cursor.setPropertyToDefault("CharStyleName")
        except Exception:
            pass
    except Exception:
        pass
    try:
        # Clears direct character and paragraph formatting such as leftover bold (CharWeight 150).
        # SelectAll acts on the draw selection while a shape is marked, so leave that shell first.
        # After Escape the caret can still sit outside the body, and ResetAttributes then leaves
        # the empty paragraph's direct CharWeight; gotoStart puts the caret back in the body.
        _leave_writer_draw_shell(helper, frame)
        doc.getCurrentController().getViewCursor().gotoStart(False)
        helper.executeDispatch(frame, ".uno:SelectAll", "", 0, ())
        helper.executeDispatch(frame, ".uno:ResetAttributes", "", 0, ())
        cursor = doc.getText().createTextCursor()
        cursor.gotoStart(False)
        doc.getCurrentController().select(cursor)
    except Exception:
        pass
    for getter in ("getTextTables", "getTextFrames", "getGraphicObjects", "getEmbeddedObjects", "getTextSections", "getBookmarks"):
        if not hasattr(doc, getter):
            continue
        try:
            container = getattr(doc, getter)()
            if hasattr(container, "hasElements") and not container.hasElements():
                continue
            for name in list(container.getElementNames()):
                try:
                    content = container.getByName(name)
                    doc.getText().removeTextContent(content)
                except Exception:
                    try:
                        container.getByName(name).dispose()
                    except Exception:
                        pass
        except Exception:
            pass
    _reset_writer_page_regions(doc)
    _reset_writer_draw_page(doc)
    _reset_writer_style_families(doc)
    _clear_undo(doc)


def reset_native_doc(doc, doc_type: str, ctx) -> None:
    """Wipe a Writer or Calc document so the next native test can reuse it."""
    if doc_type == "calc":
        _reset_calc_doc(doc, ctx)
    elif doc_type == "writer":
        _reset_writer_doc(doc, ctx)
    else:
        raise ValueError("reset_native_doc only supports writer and calc")

def _exception_leaving_native_doc(exc: BaseException) -> BaseException:
    """Return the object native_doc's generator is allowed to raise.

    CPython contextlib._GeneratorContextManager.__exit__ assigns
    exc.__traceback__ when the generator re-raises the same object throw()
    injected (the ``exc is value`` branch, Lib/contextlib.py; CI 3.12
    lines 158 and 191). PyUNO exceptions implement __setattr__ as
    uno._uno_struct__setattr__, which cannot store a traceback and raises
    "Couldn't convert <traceback object> to a UNO type", hiding the real
    message (for example "Binary URP bridge disposed during call").
    A different object takes the ``exc is not value`` branch, which does
    not assign __traceback__ on the UNO exception. __cause__ is set on the
    new RuntimeError, not on the UNO object.
    """
    setter = getattr(getattr(type(exc), "__setattr__", None), "__name__", "")
    if setter != "_uno_struct__setattr__":
        return exc
    text = str(exc).strip() or str(getattr(exc, "Message", "") or "") or type(exc).__name__
    wrapped = RuntimeError(text)
    wrapped.__cause__ = exc
    wrapped.__suppress_context__ = True
    return wrapped


class TestingFactory:
    """Unified factory for creating test documents and contexts."""

    @staticmethod
    def create_doc(env="mock", doc_type="writer", content=None, **kwargs):
        """Create a mock document stub (or raise for native — use create_native_doc).

        - ``calc`` → :class:`CalcDocStub` (prefer ``data=`` 2D grid)
        - otherwise → :class:`WriterDocStub` (``content=`` paragraph list, ``items=`` style families)
        """
        if env == "native":
            raise NotImplementedError("Native doc creation requires a ctx. Use create_native_doc(ctx, ...)")

        if doc_type == "calc":
            calc_kwargs = dict(kwargs)
            if "data" not in calc_kwargs and content is not None and not isinstance(content, list):
                calc_kwargs["data"] = content
            return CalcDocStub(**calc_kwargs)

        elements = content if isinstance(content, list) else []
        return WriterDocStub(elements, doc_type=doc_type, **kwargs)

    @staticmethod
    def create_native_doc(ctx, doc_type="writer", hidden=True):
        """Creates a real hidden document in LibreOffice.

        On URP ``DisposedException``, logs the previous native test (and PIDs)
        then re-raises a ``RuntimeError`` that still matches
        ``_is_uno_bridge_disposed`` so the runner names the *previous* test,
        not only this factory open. See ``docs/framework/uno-test-lifecycle.md``.
        """
        from plugin.framework.uno_context import get_desktop
        import uno

        desktop = get_desktop(ctx)
        props = []
        if hidden:
            props.append(uno.createUnoStruct("com.sun.star.beans.PropertyValue", Name="Hidden", Value=True))

        if doc_type.startswith("private:") or doc_type.startswith("file://"):
            factory_url = doc_type
        else:
            factory_url = {
                "writer": "private:factory/swriter",
                "calc": "private:factory/scalc",
                "draw": "private:factory/sdraw",
                "impress": "private:factory/simpress"
            }.get(doc_type, "private:factory/swriter")

        from plugin.testing_runner import probe_uno_bridge

        leftover_open = 0
        # On Windows, count leftover Writers and reactivate the keeper frame
        # before the load, then skip loads that hang: Draw/Impress with many
        # leftovers, or any factory load with none after a system-bitmap failure.
        if sys.platform == "win32" and factory_url.startswith("private:factory/"):
            leftover_open = prepare_windows_writer_factory(ctx)
            from plugin.testing_runner import _progress_verbose as _progress

            _progress(
                "create_native_doc: windows factory leftover_open=%s url=%s"
                % (leftover_open, factory_url)
            )
            skip_windows_cross_app_factory(factory_url, leftover_open)
            if leftover_open == 0:
                skip_windows_hidden_open_after_bitmap(
                    "create_native_doc Hidden _blank"
                )

        # Distinguish "bridge already dead" (previous test) from "died during load".
        pre_open = probe_uno_bridge(ctx)
        if pre_open == "disposed":
            _reraise_native_open_failure(
                RuntimeError("Binary URP bridge already disposed before loadComponentFromURL"),
                factory_url,
                pre_open=pre_open,
            )
            raise
        try:
            if sys.platform == "win32" and leftover_open:
                from plugin.testing_runner import _progress_verbose as _progress

                _progress(
                    "create_native_doc: load start url=%s"
                    % factory_url
                )
            doc = desktop.loadComponentFromURL(factory_url, "_blank", 0, tuple(props))
            if sys.platform == "win32" and leftover_open:
                from plugin.testing_runner import _progress_verbose as _progress

                uid = ""
                try:
                    uid = str(getattr(doc, "RuntimeUID", None) or "")
                except Exception:
                    uid = ""
                _progress(
                    "create_native_doc: load done url=%s uid=%s"
                    % (factory_url, uid or "-")
                )
        except Exception as exc:
            _reraise_native_open_failure(exc, factory_url, pre_open=pre_open)
            raise
        return doc

    @staticmethod
    def close_doc(doc):
        """Safely closes a document instance if available."""
        if not doc:
            return
        uid = ""
        is_writer = False
        if sys.platform == "win32":
            try:
                uid = str(getattr(doc, "RuntimeUID", None) or "")
            except Exception:
                uid = ""
            # Check Math OLE mark from RuntimeUID only because supportsService/getDrawPages killed soffice.
            if _windows_should_skip_math_ole_close(uid):
                from plugin.testing_runner import _progress_verbose as _progress, _soffice_pids

                leftover_open = _windows_leftover_open()
                reactivate_harness_keeper()
                _progress(
                    "close_doc: skip math ole close (windows) uid=%s "
                    "leftovers=%s keeper=%s pids=%s"
                    % (
                        uid or "-",
                        leftover_open,
                        _STATE.keeper_uid or "-",
                        _soffice_pids(),
                    )
                )
                return
            try:
                is_writer = bool(
                    doc.supportsService("com.sun.star.text.TextDocument") is True
                )
            except Exception:
                is_writer = False
            if is_writer:
                from plugin.testing_runner import _progress_verbose as _progress

                _progress("close_doc: start uid=%s" % (uid or "-"))
        for key, pooled in list(_NATIVE_DOC_POOL.items()):
            if pooled is doc:
                del _NATIVE_DOC_POOL[key]
        _NATIVE_DOC_POOL.mark_clean(doc, False)
        try:
            _release_undo_actions_before_close(doc)
            # Release PyUNO sequences before Calc tears down the document.
            # Large getDataArray results held across close can abort soffice (glibc double-free).
            gc.collect()
            # Draw/Calc close can race async URP shape releases (binaryurp/source/bridge.cxx
            # Bridge::makeReleaseCall on TID "releasehack") with SfxItemPool teardown if Python
            # still holds page/shape proxies. GC plus a short settle lets wrappers finish before
            # close, and pausing automatic GC around close(True) stops background runner threads
            # from dispatching fresh releases while PyUNO drops the GIL.
            time.sleep(_CLOSE_DOC_URP_SETTLE_S)
            with automatic_gc_suspended():
                if hasattr(doc, "close"):
                    doc.close(True)
                elif hasattr(doc, "dispose"):
                    doc.dispose()
            if sys.platform == "win32" and is_writer:
                from plugin.testing_runner import _progress_verbose as _progress

                # Reactivate keeper so the next factory does not target a leftover Writer.
                reactivate_harness_keeper()
                _progress("close_doc: done uid=%s" % (uid or "-"))
        except Exception as exc:
            # Harness-only: swallowing DisposedException here poisons the next factory open;
            # log the close failure trail instead.
            _log_close_doc_failure(exc)


    @staticmethod
    @contextlib.contextmanager
    def native_doc(ctx, doc_type="writer", hidden=True, reuse=None):
        """Yield a native LO document. Writer and Calc default to wipe-and-reuse pool (pass reuse=False for fresh doc)."""
        if reuse is None:
            # A visible Calc document is opened fresh: a pooled one stops being the current view once
            # another document takes over, and Calc's undo of a filter or a sheet insert or move then
            # does nothing (sc/source/ui/undo/undodat.cxx:965-969 ScUndoQuery::Undo).
            reuse = _default_native_doc_reuse(doc_type) and (hidden or doc_type != "calc")
        # Wipe-and-reuse the pooled Calc when leftover Writers make a new scalc factory unsafe.
        if doc_type == "calc" and not reuse and _windows_should_reuse_calc(ctx):
            from plugin.testing_runner import _progress_verbose as _progress

            reuse = True
            _progress("native_doc: leftover calc reuse")
        use_pool = bool(reuse) and doc_type in ("writer", "calc")
        doc = None
        pooled = False
        if use_pool:
            # Separate notebook pool on all platforms; see set_windows_notebook_host.
            pool_kind = "notebook_host" if (
                doc_type == "writer" and _windows_notebook_host()
            ) else doc_type
            key = (id(ctx), pool_kind, bool(hidden))
            candidate = _NATIVE_DOC_POOL.get(key)
            if candidate is not None and _native_doc_alive(candidate):
                try:
                    if not _NATIVE_DOC_POOL.is_clean(candidate):
                        reset_native_doc(candidate, doc_type, ctx)
                        _NATIVE_DOC_POOL.mark_clean(candidate, True)
                    if doc_type == "writer" and not _writer_pool_is_clean(candidate):
                        TestingFactory.close_doc(candidate)
                        doc = None
                    else:
                        doc = candidate
                        pooled = True
                except Exception:
                    # Reset failed: replace on every platform; Calc may hit the scalc-factory hang
                    # _windows_should_reuse_calc guards, accepted because a half-reset pooled doc poisons later tests.
                    TestingFactory.close_doc(candidate)
                    doc = None
            if doc is None:
                doc = TestingFactory.create_native_doc(ctx, doc_type=doc_type, hidden=hidden)
                if doc_type == "writer":
                    _capture_writer_style_baseline(doc)
                _NATIVE_DOC_POOL[key] = doc
                _NATIVE_DOC_POOL.mark_clean(doc, True)
                pooled = True
        else:
            doc = TestingFactory.create_native_doc(ctx, doc_type=doc_type, hidden=hidden)
        if doc_type == "calc" and doc is not None:
            try:
                from plugin.scripting.session_manager import calc_workbook_base_session_id

                calc_workbook_base_session_id(doc)
            except Exception:
                pass
        body_exc: BaseException | None = None
        try:
            _NATIVE_DOC_POOL.mark_clean(doc, False)
            yield doc
        except BaseException as exc:
            body_exc = _exception_leaving_native_doc(exc)
        finally:
            teardown_exc: BaseException | None = None
            try:
                if pooled:
                    # Wipe before leaving the pool: tests without @with_native_doc still
                    # see this document as the desktop's current component (init scripts, charts).
                    _native_teardown_progress(
                        "native_doc: teardown reset start doc_type=%s" % doc_type
                    )
                    try:
                        reset_native_doc(doc, doc_type, ctx)
                        _NATIVE_DOC_POOL.mark_clean(doc, True)
                    except Exception:
                        _NATIVE_DOC_POOL.mark_clean(doc, False)
                        # Do not return from finally: that swallows a failed test
                        # body and warns on 3.12+ (SyntaxWarning: return in finally).
                        _native_teardown_progress(
                            "native_doc: teardown reset failed; close_doc"
                        )
                        TestingFactory.close_doc(doc)
                    else:
                        _native_teardown_progress("native_doc: teardown reset done")
                else:
                    # Non-pooled Draw/Impress use close_draw_family_doc + settle (or skip
                    # close on Windows when leftovers remain); Math OLE Draw keeps close_doc.
                    uid = ""
                    try:
                        uid = str(getattr(doc, "RuntimeUID", None) or "")
                    except Exception:
                        uid = ""
                    if (
                        doc_type in ("impress", "draw")
                        and not _windows_should_skip_math_ole_close(uid)
                    ):
                        from plugin.testing_runner import _progress_verbose as _progress

                        leftover_open = _windows_leftover_open()
                        if _windows_should_skip_draw_family_close():
                            from plugin.testing_runner import current_office

                            # Skip closing while leftover Writers are open; suite-end recycle tears down.
                            _progress(
                                "native_doc: teardown skip impress/draw close leftover_open=%s"
                                % leftover_open
                            )
                            doc = None
                            current_office().request_recycle("%s close skipped" % doc_type)
                            _log_office_health_after_close(ctx, doc_type)
                        else:
                            _progress(
                                "native_doc: teardown close_draw_family start doc_type=%s"
                                % doc_type
                            )
                            close_draw_family_doc(doc)
                            doc = None
                            settle_after_draw_family_close()
                            _log_office_health_after_close(ctx, doc_type)
                            _progress(
                                "native_doc: teardown close_draw_family done doc_type=%s"
                                % doc_type
                            )
                    else:
                        _native_teardown_progress("native_doc: teardown close_doc start")
                        TestingFactory.close_doc(doc)
                        # Harness probe (not a product fix): if close toasted URP, name
                        # it now instead of waiting for the next loadComponentFromURL.
                        _log_office_health_after_close(ctx, doc_type)
                        _native_teardown_progress("native_doc: teardown close_doc done")
            except BaseException as exc:
                teardown_exc = _exception_leaving_native_doc(exc)
            if teardown_exc is not None:
                if body_exc is None:
                    body_exc = teardown_exc
                else:
                    _log_close_doc_failure(teardown_exc)
                    _native_teardown_progress(
                        "native_doc: teardown failed after body error: %s" % teardown_exc
                    )
        if body_exc is not None:
            raise body_exc



    @staticmethod
    def create_context(doc=None, ctx=None, env="mock", doc_type="writer", services=None, **ctx_kwargs):
        """Create a ToolContext for mock or native tests.

        Mock: builds a stub doc via :meth:`create_doc` when ``doc`` is omitted.
        Native: requires an existing ``doc`` (compose with ``@with_native_doc`` /
        :meth:`native_doc`); does not open documents itself.

        Pass ``services=`` to use the live plugin registry (``get_services()``) instead
        of a fresh ``ServiceRegistry``. Extra ``ctx_kwargs`` go to ``ToolContext``
        (e.g. ``status_callback``, ``active_page_index``).
        """
        from plugin.framework.tool import ToolContext
        from plugin.framework.service import ServiceRegistry

        if env == "mock":
            if doc is None:
                doc = TestingFactory.create_doc(env="mock", doc_type=doc_type)
            if ctx is None:
                ctx = MockContext()
            if services is None:
                services = ServiceRegistry()
            return ToolContext(doc=doc, ctx=ctx, doc_type=doc_type, services=services, caller="test", **ctx_kwargs)

        # Native env — caller owns document lifecycle (@with_native_doc).
        if doc is None:
            raise ValueError("create_context(env='native') requires doc= (use @with_native_doc)")
        if services is None:
            from plugin.doc.document_helpers import DocumentService
            from plugin.framework.event_bus import EventBus
            services = ServiceRegistry()
            services.register("document", DocumentService())
            services.register("events", EventBus())

        return ToolContext(doc=doc, ctx=ctx, doc_type=doc_type, services=services, caller="test", **ctx_kwargs)

    @staticmethod
    def execute_tool(doc, ctx, name, args=None, *, doc_type="calc", services=None, **ctx_kwargs):
        """Run a registered tool against a live (or stub) document.

        Defaults to ``get_services()`` so native Calc/Draw suites share one path.
        ``KeyError`` / ``ValueError`` from the registry become
        ``{"status": "error", "error": ...}`` (same contract as the old per-file helpers).
        """
        from plugin.app import get_tools, get_services

        if services is None:
            services = get_services()
        tctx = TestingFactory.create_context(
            doc=doc,
            ctx=ctx,
            env="native",
            doc_type=doc_type,
            services=services,
            **ctx_kwargs,
        )
        try:
            return get_tools().execute(name, tctx, **(args or {}))
        except (KeyError, ValueError) as e:
            return {"status": "error", "error": str(e)}


def execute_calc_tool(doc, ctx, name, args):
    """Registered Calc tool. One copy of the old per-file ``_execute_calc_tool``.

    ``doc_type`` stays ``calc`` (also the ``TestingFactory.execute_tool`` default).
    Analysis suites that call GoalSeek/Solver directly do not use this: those
    tools are ToolBaseDummy and are not in the chat registry.
    """
    return TestingFactory.execute_tool(doc, ctx, name, args, doc_type="calc")


def calc_formula_grammar_access(ctx, update: bool):
    """Configuration access to ``/org.openoffice.Office.Calc/Formula/Syntax``."""
    from plugin.framework.uno_context import create_property_value

    provider = ctx.ServiceManager.createInstanceWithContext("com.sun.star.configuration.ConfigurationProvider", ctx)
    node = create_property_value("nodepath", "/org.openoffice.Office.Calc/Formula/Syntax")
    service = "com.sun.star.configuration.ConfigurationUpdateAccess" if update else "com.sun.star.configuration.ConfigurationAccess"
    return provider.createInstanceWithArguments(service, (node,))


def native_writer_tool_context(doc, ctx):
    """Native Writer ToolContext via ``TestingFactory.create_context``.

    ``doc_type`` stays the create_context default (``writer``).
    """
    return TestingFactory.create_context(doc=doc, ctx=ctx, env="native")


def pinned_writer_tool_context(doc, ctx):
    """``native_writer_tool_context`` with ``selection_pin`` set from the current view selection.

    Tools then act on that selection even after the test moves the live caret.
    """
    # Call-time imports, like the other plugin imports in this module, keep the
    # native runner's import of testing_utils free of tool-registry modules.
    from plugin.doc.text_helpers import selection_cursor_snapshot
    from plugin.framework.tool import SelectionPin

    tctx = native_writer_tool_context(doc, ctx)
    tctx.selection_pin = SelectionPin(selection_cursor_snapshot(doc), doc)
    return tctx


def writer_services_tool_context(doc, ctx):
    """Writer ToolContext using live ``get_services()``.

    Page header/footer tools need the plugin registry. A partial bootstrap
    where ``get_services`` cannot be imported must still build a context
    (``services=None``) so the suite fails in the tool, not at import.
    """
    from plugin.framework.tool import ToolContext

    services = None
    try:
        from plugin.app import get_services

        services = get_services()
    except Exception:
        services = None
    return ToolContext(doc, ctx, "writer", services, "test")


def libreoffice_version(ctx: Any) -> tuple[int, ...]:
    """Return the LibreOffice major.minor version tuple from ``ooSetupVersion`` (e.g. ``(26, 8)``)."""
    from plugin.framework.uno_context import lo_version

    ver = lo_version(ctx)
    assert ver is not None, "ooSetupVersion unreadable"
    return ver


def with_native_doc(doc_type="writer", hidden=True, reuse=None):
    """Decorator to inject a native LibreOffice document into a test function and guarantee teardown.

    Writer/Calc: wipe-and-reuse pooled document by default (faster than factory+close). Pass reuse=False
    when the test requires a virgin factory document.
    Draw/Impress never reuse. Factory-open DisposedException is annotated with
    the previous native test (docs/framework/uno-test-lifecycle.md).
    """
    def decorator(func):
        import functools
        import inspect

        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            # Resolve ctx from args if present (native_test functions may receive ctx as first arg or kwargs)
            ctx = kwargs.get("ctx", None)
            if ctx is None and len(args) > 0:
                ctx = args[0]

            # Split body execution from wipe-and-reuse teardown in verbose logs.
            log_teardown = func.__name__ == "test_insert_cell_html"
            global _LOG_NATIVE_DOC_TEARDOWN
            prev_teardown_log = _LOG_NATIVE_DOC_TEARDOWN
            if log_teardown:
                _LOG_NATIVE_DOC_TEARDOWN = True
                from plugin.testing_runner import _progress_verbose as _progress

                _progress(
                    "with_native_doc: enter name=%s doc_type=%s" % (func.__name__, doc_type)
                )
            try:
                with TestingFactory.native_doc(ctx, doc_type=doc_type, hidden=hidden, reuse=reuse) as doc:
                    sig = inspect.signature(func)
                    call_kwargs = {}
                    # Inject by parameter name so ctx is never dropped when doc is added.
                    if "ctx" in sig.parameters:
                        call_kwargs["ctx"] = ctx
                    if "doc" in sig.parameters:
                        call_kwargs["doc"] = doc
                    if call_kwargs:
                        result = func(**call_kwargs)
                    elif len(sig.parameters) == 1:
                        result = func(doc)
                    else:
                        result = func(*args, **kwargs)
                    if log_teardown:
                        from plugin.testing_runner import _progress_verbose as _progress

                        _progress(
                            "with_native_doc: body returned name=%s; teardown start"
                            % func.__name__
                        )
                    return result
            finally:
                _LOG_NATIVE_DOC_TEARDOWN = prev_teardown_log
                if log_teardown:
                    from plugin.testing_runner import _progress_verbose as _progress

                    _progress("with_native_doc: teardown done name=%s" % func.__name__)
        return wrapper
    return decorator

def create_mock_client():
    """Creates a pre-configured MagicMock for an LlmClient."""
    mock_client = MagicMock()
    mock_client.config = MagicMock()
    mock_client.config.get.return_value = False
    return mock_client

def create_mock_http_response(
    status_code=200,
    json_data=None,
    *,
    reason=None,
    body=None,
    sse_lines=None,
    iter_side_effect=None,
    headers=None,
):
    """Mock ``http.client.HTTPResponse`` for pytest (no UNO, no live HTTP).

    * ``json_data`` / ``body`` feed sync ``response.read()``.
    * ``sse_lines`` feeds ``for line in response`` / ``iterate_sse`` (bytes or str).
    * ``iter_side_effect`` is raised after those lines (timeout / connection reset
      mid-stream). HTTP 4xx/5xx use ``status`` + ``reason`` + body. ``LlmClient``
      retries 429/503 up to three total attempts with backoff; other statuses raise immediately.
    """
    import http.client
    import json

    mock_resp = MagicMock()
    mock_resp.status = status_code
    mock_resp.reason = (
        reason if reason is not None else http.client.responses.get(status_code, "")
    )
    header_map = dict(headers or {})

    def _getheader(name, default=None):
        return header_map.get(name, header_map.get(str(name).lower(), default))

    mock_resp.getheader.side_effect = _getheader

    if body is None and json_data is not None:
        body = json.dumps(json_data).encode("utf-8")
    mock_resp.read.return_value = b"" if body is None else body

    lines = []
    if sse_lines is not None:
        for line in sse_lines:
            if isinstance(line, str):
                line = line.encode("utf-8")
            if not line.endswith(b"\n"):
                line = line + b"\n"
            lines.append(line)

    if iter_side_effect is not None:
        def _iter():
            yield from lines
            raise iter_side_effect

        # return_value (not side_effect): ``for line in response`` matches
        # existing LlmClient tests that set ``__iter__.return_value = iter(...)``.
        mock_resp.__iter__.return_value = _iter()
    else:
        mock_resp.__iter__.return_value = iter(lines)
    return mock_resp


def agent_changes(model: Any) -> list[dict[str, Any]]:
    """Pending agent changes, one entry per logical change (grouped by token), in document
    order of first appearance: ``{"token", "old", "new"}``.

    Primarily a preview helper for tests.
    """
    from plugin.doc.text_helpers import redline_bounds
    from plugin.writer import review_scan as _review_scan

    grouped: dict[str, dict[str, Any]] = {}

    def on_item(rl: Any) -> bool:
        token = _review_scan.agent_review_token(
            rl.getPropertyValue("RedlineAuthor"),
            rl.getPropertyValue("RedlineComment"),
        )
        if token is None:
            return True
        entry = grouped.setdefault(token, {"token": token, "old": "", "new": ""})
        t, start, end = redline_bounds(rl)
        if t is None or start is None:
            return True
        span = t.createTextCursorByRange(start)
        span.gotoRange(end, True)
        text = span.getString()
        kind_raw = rl.getPropertyValue("RedlineType")
        kind = str(kind_raw) if kind_raw is not None else None
        if kind == "Delete":
            entry["old"] += text
        elif kind == "Insert":
            entry["new"] += text
        return True

    _review_scan.scan_redlines(model, on_item)
    return list(grouped.values())


class FakeUndoManager:
    """In-memory XUndoManager fake for unit tests.

    ``titles`` stores undo titles newest-first, matching LibreOffice's
    ``getAllUndoActionTitles()``. On an outermost ``enterUndoContext``,
    optional ``limit`` drops the oldest entry (tail) if the stack is full,
    and inserts the open group's title at index 0. An outermost
    ``leaveUndoContext`` with ``drop_empty`` removes that index-0 entry when
    nothing was recorded.
    """

    def __init__(
        self,
        *,
        titles: list[str] | None = None,
        limit: int | None = None,
        locked: bool = False,
        undo_error: BaseException | None = None,
        drop_empty: bool = False,
    ) -> None:
        self.titles: list[str] = list(titles or [])
        self.limit = limit
        self.locked = locked
        self.undo_error = undo_error
        self.drop_empty = drop_empty
        self.entered: list[str] = []
        self.undone: int = 0
        self._ctx_stack: list[str] = []
        self._ctx_recorded: bool = False

    def isLocked(self) -> bool:
        return self.locked

    def isUndoPossible(self) -> bool:
        return not self._ctx_stack and bool(self.titles)

    def getAllUndoActionTitles(self) -> tuple[str, ...]:
        return tuple(self.titles)

    def record(self) -> None:
        """Mark that an undoable change occurred inside the active context."""
        if self._ctx_stack:
            self._ctx_recorded = True

    def enterUndoContext(self, title: str) -> None:
        if self.locked:
            return
        if not self._ctx_stack:
            self._ctx_recorded = False
            if self.limit is not None and len(self.titles) >= self.limit:
                del self.titles[max(0, self.limit - 1) :]
            self.titles.insert(0, title)
        self.entered.append(title)
        self._ctx_stack.append(title)

    def leaveUndoContext(self) -> None:
        if self.locked or not self._ctx_stack:
            return
        self._ctx_stack.pop()
        if not self._ctx_stack:
            recorded = self._ctx_recorded
            self._ctx_recorded = False
            if self.drop_empty and not recorded and self.titles:
                self.titles.pop(0)

    def undo(self) -> None:
        if self.undo_error is not None:
            raise self.undo_error
        if self.titles:
            self.titles.pop(0)
            self.undone += 1

    def clearRedo(self) -> None:
        return None


def without_edit_review():
    """Patch ``__import__`` so ``plugin.writer.edit_review`` and ``plugin.writer.recorded_edit`` raise ``ImportError``."""
    real_import = __import__

    def _blocked(name, globals=None, locals=None, fromlist=(), level=0):
        if name in ("plugin.writer.edit_review", "plugin.writer.recorded_edit"):
            raise ImportError(f"No module named {name!r}")
        return real_import(name, globals, locals, fromlist, level)

    return patch("builtins.__import__", side_effect=_blocked)


def fill_five_paragraphs(text: Any) -> list[Any]:
    """Populate *text* with 5 same-style paragraphs and return the paragraph objects."""
    paras = ["Keep", "Start gone1", "gone2", "gone3 Tail", "After"]
    text.setString("")
    cursor = text.createTextCursor()
    cursor.gotoStart(False)
    for idx, line in enumerate(paras):
        if idx > 0:
            text.insertControlCharacter(cursor, 0, False)
        text.insertString(cursor, line, False)

    enum = text.createEnumeration()
    para_objs = []
    while enum.hasMoreElements():
        para_objs.append(enum.nextElement())
    return para_objs


def strike_middle_three_paragraphs(
    doc: Any, text: Any, para_objs: list[Any] | None = None
) -> None:
    """Strike from para 1 after 'Start ' to para 3 before 'Tail' and assert 1 continuous redline."""
    if para_objs is None:
        enum = text.createEnumeration()
        para_objs = []
        while enum.hasMoreElements():
            para_objs.append(enum.nextElement())

    del_cur = text.createTextCursorByRange(para_objs[1].getStart())
    del_cur.goRight(len("Start "), False)
    end_cur = text.createTextCursorByRange(para_objs[3].getStart())
    end_cur.goRight(len("gone3 "), False)
    del_cur.gotoRange(end_cur, True)

    was_recording = bool(doc.getPropertyValue("RecordChanges"))
    doc.setPropertyValue("RecordChanges", True)
    try:
        del_cur.setString("")
    finally:
        doc.setPropertyValue("RecordChanges", was_recording)

    redlines = doc.getRedlines()
    assert redlines.getCount() == 1, f"Expected 1 continuous redline, got {redlines.getCount()}"
    mid_enum = para_objs[2].createEnumeration()
    while mid_enum.hasMoreElements():
        portion = mid_enum.nextElement()
        assert portion.getPropertyValue("TextPortionType") != "Redline", (
            "Middle paragraph unexpectedly has a Redline portion (redline was split)"
        )


def strike_across_paragraphs(doc: Any, text: Any) -> None:
    """Populate *text* with 5 same-style paragraphs and strike from para 1 to para 3."""
    para_objs = fill_five_paragraphs(text)
    strike_middle_three_paragraphs(doc, text, para_objs)


def strike_across_table(doc: Any, text: Any) -> Any:
    """Insert a 1x1 table between two paragraphs, strike across it, and assert precondition."""
    text.setString("")
    cur = text.createTextCursor()
    text.insertString(cur, "Before delstart", False)
    text.insertControlCharacter(cur, 0, False)
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(1, 1)
    text.insertTextContent(text.getEnd(), tbl, False)
    tbl.getCellByName("A1").setString("CellGone")
    cur.gotoEnd(False)
    text.insertString(cur, "delend After", False)

    enum = text.createEnumeration()
    els = []
    while enum.hasMoreElements():
        els.append(enum.nextElement())
    del_cur = text.createTextCursorByRange(els[0].getStart())
    del_cur.goRight(len("Before "), False)
    end_cur = text.createTextCursorByRange(els[2].getStart())
    end_cur.goRight(len("delend "), False)
    del_cur.gotoRange(end_cur, True)
    was_recording = bool(doc.getPropertyValue("RecordChanges"))
    doc.setPropertyValue("RecordChanges", True)
    try:
        del_cur.setString("")
    finally:
        doc.setPropertyValue("RecordChanges", was_recording)

    assert doc.getRedlines().getCount() == 1
    assert doc.getTextTables().hasByName(tbl.getName())
    assert tbl.getCellByName("A1").getString() == "CellGone"
    return tbl


def strike_all_after_leading_table(doc: Any, ctx: Any) -> Any:
    """Create a leading 1x1 table followed by two paragraphs, then Select All + Delete under RecordChanges."""
    text = doc.getText()
    text.setString("")
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(1, 1)
    text.insertTextContent(text.getEnd(), tbl, False)
    tbl.getCellByName("A1").setString("cellA1")
    cur = text.createTextCursor()
    cur.gotoEnd(False)
    text.insertString(cur, "p1", False)
    text.insertControlCharacter(cur, 0, False)
    text.insertString(cur, "p2", False)

    helper = ctx.getServiceManager().createInstanceWithContext("com.sun.star.frame.DispatchHelper", ctx)
    frame = doc.getCurrentController().getFrame()
    was_recording = bool(doc.getPropertyValue("RecordChanges"))
    doc.setPropertyValue("RecordChanges", True)
    try:
        helper.executeDispatch(frame, ".uno:SelectAll", "", 0, ())
        helper.executeDispatch(frame, ".uno:SelectAll", "", 0, ())
        helper.executeDispatch(frame, ".uno:Delete", "", 0, ())
    finally:
        doc.setPropertyValue("RecordChanges", was_recording)
    return tbl


def cancelled_scope() -> SendCancellation:
    """Return a ``SendCancellation`` that is already cancelled."""
    scope = SendCancellation()
    scope.cancel()
    return scope


def mark_calc(doc: Any) -> Any:
    """Configure a mock document so ``supportsService`` matches only Calc."""
    doc.supportsService.side_effect = lambda s: s == CALC_DOCUMENT_SERVICE
    return doc


def png_bytes(width: int, height: int, rgb: tuple[int, int, int] = (255, 0, 0)) -> bytes:
    """A valid solid RGB PNG of the given pixel size."""

    def chunk(kind: bytes, body: bytes) -> bytes:
        crc = zlib.crc32(kind + body) & 0xFFFFFFFF
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", crc)

    pixel = bytes(rgb)
    rows = b"".join(b"\x00" + pixel * width for _row in range(height))
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


def unique_png_bytes(r: int, g: int, b: int) -> bytes:
    """Minimal 1x1 RGB PNG of one colour, so each embedded graphic exports distinct bytes."""
    return png_bytes(1, 1, (r, g, b))


def pid_is_alive(pid: int | None) -> bool:
    """True if *pid* still names a live process.

    ``os.kill(pid, 0)`` is POSIX only; on Windows signal 0 fails with WinError 87, so
    the Windows branch opens the process and checks for ``STILL_ACTIVE``.
    """
    if pid is None or pid <= 0:
        return False
    if sys.platform == "win32":
        # ctypes.WinDLL exists only on Windows.
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        access = 0x00100000 | 0x1000  # SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION
        handle = kernel32.OpenProcess(access, False, int(pid))
        if not handle:
            return ctypes.get_last_error() == 5  # ERROR_ACCESS_DENIED: exists but not ours
        exit_code = ctypes.c_ulong()
        still_active = 259
        alive = bool(kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))) and exit_code.value == still_active
        kernel32.CloseHandle(handle)
        return alive
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def pid_is_running(pid: int | None) -> bool:
    """True if *pid* names a live, non-zombie process.

    Calls :func:`pid_is_alive` and, on Linux, treats a ``Z`` (zombie) state in
    ``/proc/<pid>/stat`` as stopped. A vanished ``/proc`` entry means the process
    was reaped between the two checks.
    """
    if not pid_is_alive(pid):
        return False
    if sys.platform.startswith("linux"):
        try:
            stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        except (FileNotFoundError, ProcessLookupError):
            return False
        except OSError:
            # Any other read error is not proof of exit; pid_is_alive has already found the pid.
            return True
        after_comm = stat.rsplit(")", 1)[-1].split()
        if after_comm and after_comm[0] == "Z":
            return False
    return True


class DisposedException(Exception):
    """Unit-test stand-in for ``com.sun.star.lang.DisposedException``.

    ``is_disposal`` in ``plugin/framework/errors.py`` matches on the type name, so code
    under test treats this as a UNO disposal without a live bridge.
    """


class FakeUnoEnum:
    def __init__(self, items: list[Any]) -> None:
        self._items = list(items)
        self._idx = 0

    def hasMoreElements(self) -> bool:
        return self._idx < len(self._items)

    def nextElement(self) -> Any:
        item = self._items[self._idx]
        self._idx += 1
        return item


class FakeUnoPortion:
    """Minimal UNO TextPortion fake.

    Place ``Redline`` markers only in the start and end paragraphs of a tracked
    change; LibreOffice emits no marker in intermediate paragraphs
    (``lcl_FillRedlineArray`` in ``sw/source/core/unocore/unoportenum.cxx``).
    """

    def __init__(
        self,
        ptype: str,
        text: str = "",
        *,
        redline_type: str | None = None,
        is_start: bool = False,
        collapsed: bool = False,
        inner: list[Any] | None = None,
    ) -> None:
        self._ptype = ptype
        self._text = text
        self._redline_type = redline_type
        self._is_start = is_start
        self._collapsed = collapsed
        self._inner = inner

    def getPropertyValue(self, name: str) -> Any:
        if name == "TextPortionType":
            return self._ptype
        if name == "IsStart":
            # IsStart is MAYBEVOID in GetTextPortionExtensionPropertyMap (unomap1.cxx); void -> None off Redline portions.
            return self._is_start if self._ptype == "Redline" else None
        if name == "IsCollapsed" and self._ptype == "Redline":
            return self._collapsed
        if name == "RedlineType" and self._ptype == "Redline":
            return self._redline_type
        if name == self._ptype and self._inner is not None:
            inner = self._inner

            class _Container:
                def createEnumeration(self) -> FakeUnoEnum:
                    return FakeUnoEnum(inner)

                def supportsService(self, svc: str) -> bool:
                    return svc == "com.sun.star.text.textfield.MetadataField"

            return _Container()
        raise KeyError(name)

    def getString(self) -> str:
        return self._text


def mock_portion(kind: str, text: str = "", **props: Any) -> MagicMock:
    """MagicMock TextPortion: ``TextPortionType`` is *kind*, other properties come from *props* (missing ones read as None), and ``contents`` feeds ``createContentEnumeration``."""
    p = MagicMock()
    p.getString.return_value = text
    p.getPropertyValue.side_effect = lambda k: kind if k == "TextPortionType" else props.get(k)
    p.createContentEnumeration.side_effect = lambda _svc: FakeUnoEnum(props.get("contents", []))
    return p


class FakeUnoPara:
    """Minimal UNO Paragraph fake; see ``FakeUnoPortion`` for cross-paragraph redline placement."""

    def __init__(self, portions: list[Any], **props: Any) -> None:
        self._portions = list(portions)
        self._props = props

    def supportsService(self, name: str) -> bool:
        return name == "com.sun.star.text.Paragraph"

    def createEnumeration(self) -> FakeUnoEnum:
        return FakeUnoEnum(self._portions)

    def getPropertyValue(self, name: str) -> Any:
        if name in self._props:
            return self._props[name]
        raise KeyError(name)

    def getString(self) -> str:
        return "".join(p.getString() for p in self._portions)


def logo_32_path() -> str:
    """Return the path to logo_32.png across source and release-bundle layouts."""
    here = os.path.abspath(__file__)
    directory = os.path.dirname(here)
    for _unused in range(6):
        for rel in ("extension/assets/logo_32.png", "assets/logo_32.png"):
            candidate = os.path.join(directory, *rel.split("/"))
            if os.path.isfile(candidate):
                return candidate
        parent = os.path.dirname(directory)
        if parent == directory:
            break
        directory = parent
    raise FileNotFoundError("logo_32.png not found")


def linked_logo_for_test(logo: str | None = None) -> tuple[str, str | None]:
    """Return ``(path, cleanup_dir)`` for a copy of *logo* outside ``tempfile.gettempdir()``.

    ``_should_link_image_path`` embeds files under ``tempfile.gettempdir()``, so
    when the checkout itself lives under ``/tmp`` (as in ``make release``), the
    test must copy the fixture into a writable directory outside tempdir.
    """
    import shutil
    import tempfile

    from plugin.writer.images.image_tools import _should_link_image_path

    if logo is None:
        logo = logo_32_path()
    if _should_link_image_path(logo):
        return logo, None

    candidates: list[str] = []
    xdg_cache = os.environ.get("XDG_CACHE_HOME")
    if xdg_cache:
        candidates.append(xdg_cache)
    home = os.path.expanduser("~")
    if home and home != "~":
        candidates.append(os.path.join(home, ".cache"))
        candidates.append(home)

    for base in candidates:
        try:
            os.makedirs(base, exist_ok=True)
            tmp_dir = tempfile.mkdtemp(prefix="wa_linked_img_", dir=base)
        except OSError:
            continue
        dst = os.path.join(tmp_dir, os.path.basename(logo))
        try:
            shutil.copyfile(logo, dst)
            if _should_link_image_path(dst):
                return dst, tmp_dir
        except OSError:
            pass
        shutil.rmtree(tmp_dir, ignore_errors=True)

    raise unittest.SkipTest("No writable directory outside tempfile.gettempdir() for linked-image test")


def run_in_dummy_thread(fn: Callable[[], None], timeout: float = 5.0) -> None:
    """Run *fn* on a raw ``_thread`` (which Python sees as ``threading._DummyThread``)."""
    done = threading.Event()
    exc: list[BaseException] = []

    def target() -> None:
        try:
            fn()
        except BaseException as err:
            exc.append(err)
        finally:
            done.set()

    _thread.start_new_thread(target, ())
    if not done.wait(timeout):
        raise TimeoutError(f"Dummy thread failed to finish within {timeout} s")
    if exc:
        raise exc[0]


def open_print_preview(ctx: Any) -> Any:
    """Open a new Writer document and switch it to Print Preview; the caller closes it.

    ``.uno:PrintPreview`` only posts the switch (``SwDocShell::Execute``, sw/source/uibase/app/docsh2.cxx),
    so a busy soffice can still show the normal view when the dispatch returns.
    """
    from plugin.framework.uno_context import execute_dispatch, get_desktop

    doc = get_desktop(ctx).loadComponentFromURL("private:factory/swriter", "_blank", 0, ())
    try:
        execute_dispatch(ctx, doc.getCurrentController(), ".uno:PrintPreview")
        deadline = time.monotonic() + 10
        while hasattr(doc.getCurrentController(), "getViewCursor"):
            assert time.monotonic() < deadline, "Print Preview did not open"
            time.sleep(0.05)
    except BaseException:
        TestingFactory.close_doc(doc)
        raise
    return doc
