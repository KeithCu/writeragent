# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Hidden scratch documents, with their creation, registry and cleanup.

The registry also covers user files opened hidden and read-only for document
research.
"""

from __future__ import annotations

import logging
import threading
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

from plugin.framework.blocking_wait import automatic_gc_suspended
from plugin.framework.errors import best_effort, reraise_if_disposed, uno_disposal_message
from plugin.framework.thread_guard import main_thread_only
from plugin.framework.uno_context import create_property_value, get_desktop, get_runtime_uid

log = logging.getLogger("writeragent.scratch_writer")

# _scratch_lock guards the three names below it.
# Scratch documents (including user files opened hidden and read-only for research)
# are excluded from every desktop walk via iter_open_models (reason there): counting one
# broadens tools/list, fires a false tools/list_changed, and breaks single-open-document
# fallback (NO_ACTIVE_DOCUMENT). Keyed by RuntimeUID rather than Hidden because user-hidden
# documents must still count, and LibreOffice never reuses a uid in a process so stale
# entries are safe.
_scratch_lock = threading.Lock()
_scratch_uids: set[str] = set()
_scratch_loads = 0
_after_loads: list[Callable[[], object]] = []


# View id of Writer's page preview (SwPagePreview, sw/source/uibase/app/swmodule.cxx).
# Closing a normal SwView clears Writer's active-view pointer (view.cxx
# ~SwViewGlueDocShell), and the Manage Changes dialog dereferences that pointer
# (redlndlg.cxx, SwRedlineAcceptDlg constructor), so LibreOffice would abort. A page
# preview never sets the pointer and still has a layout. Its controller has no view
# cursor. Calc, Draw, Impress and Math have no view 7 and use their default view
# (docfac.cxx GetViewNo_Impl).
_PAGE_PREVIEW_VIEW_ID = 7


def load_scratch_document(
    desktop: Any,
    url: str,
    *,
    props: tuple[Any, ...] = (),
    normal_view: bool = False,
) -> Any:
    """Load *url* hidden as a WriterAgent scratch document and register its RuntimeUID.

    Used for both blank scratch Writers and user files opened hidden and
    read-only for document research. A Writer document gets a page-preview
    view by default; pass ``normal_view=True`` only for a Writer that needs
    a normal view's controller and is never closed. Returns what
    ``loadComponentFromURL`` returned (``None`` included).
    """
    global _scratch_loads, _after_loads
    with _scratch_lock:
        _scratch_loads += 1
    try:
        view = () if normal_view else (create_property_value("ViewId", _PAGE_PREVIEW_VIEW_ID),)
        doc = desktop.loadComponentFromURL(
            url, "_blank", 0, (create_property_value("Hidden", True), *view, *props)
        )
        uid = get_runtime_uid(doc) if doc is not None else ""
        if uid:
            with _scratch_lock:
                _scratch_uids.add(uid)
        return doc
    finally:
        deferred: list[Callable[[], object]] = []
        with _scratch_lock:
            _scratch_loads -= 1
            if _scratch_loads == 0 and _after_loads:
                deferred, _after_loads = _after_loads, []
        for report in deferred:
            best_effort(report, "scratch load: deferred report failed")


def close_scratch_document(doc: Any) -> None:
    """``close(True)``, then unregister.

    A failed close raises and leaves the id registered, because the document may still be open.
    """
    uid = get_runtime_uid(doc)  # read first; a closed model cannot answer
    # PyUNO drops the GIL during close(True) (pyuno_callable.cxx:PyUNO_callable_call),
    # so automatic GC in a URP client can free proxy cycles and send URP releases on a
    # separate thread (bridge.cxx:Bridge::makeReleaseCall) while soffice is closing, and
    # soffice aborts (salplug.cxx:SalAbort). Collection resumes when the ``with`` exits,
    # after close returns. Inside soffice, gc_policy already keeps automatic GC off, so
    # this only matters for URP clients.
    with automatic_gc_suspended():
        doc.close(True)
    with _scratch_lock:
        _scratch_uids.discard(uid)


def is_scratch_uid(uid: str) -> bool:
    """Return True when *uid* is a currently registered WriterAgent scratch RuntimeUID."""
    if not uid:
        return False
    with _scratch_lock:
        return uid in _scratch_uids


def is_scratch_document(doc: Any) -> bool:
    """Return True when *doc* is a currently registered WriterAgent scratch document."""
    return is_scratch_uid(get_runtime_uid(doc))


def reset_for_tests() -> None:
    """Clear registered scratch RuntimeUIDs and deferred load callbacks (tests only)."""
    global _scratch_loads, _after_loads
    with _scratch_lock:
        _scratch_uids.clear()
        _scratch_loads = 0
        _after_loads = []


def run_after_scratch_loads(report: Callable[[], object]) -> None:
    """Run *report* now, or once when the scratch loads in progress finish.

    ``OnViewCreated`` is broadcast inside ``loadComponentFromURL`` when the model is already
    enumerated on the desktop, so an immediate report would count it before its ``RuntimeUID``
    can be registered (``sfxbasemodel.cxx`` assigns the uid; the caller sees the model only
    when the load returns). Each distinct report runs once, in order.
    """
    with _scratch_lock:
        if _scratch_loads:
            if report not in _after_loads:
                _after_loads.append(report)
            return
    report()


def _close_scratch_doc(doc: Any) -> None:
    """Close a hidden scratch document we are about to abandon, so it does not leak."""
    try:
        close_scratch_document(doc)
    except Exception:
        log.debug("new_blank_writer: doc.close() failed", exc_info=True)


@main_thread_only
def clear_writer_body(doc: Any, *, keep_chars: int = 0) -> bool:
    """Empty *doc* of template content or leftovers from a reused scratch doc. True when clean afterwards.

    Not just the body text: a letterhead template is often an empty table or a logo
    anchored to the page, whose body string is "". Testing the text alone would leave
    that table in the scratch doc and it would come back in range reads, so tables,
    text frames and drawing shapes are disposed explicitly before the text is cleared.

    When *keep_chars* > 0, that many leading characters stay in place so a reused
    Writer keeps its first paragraph and deleted content cannot leave formatting
    behind on the guard paragraph.
    """
    if doc is None:
        return False
    removed = False
    for supplier in ("getTextTables", "getTextFrames"):
        try:
            container = getattr(doc, supplier)()
            names = list(container.getElementNames())
        except Exception as e:
            reraise_if_disposed(e, uno_disposal_message(e), object_type="Writer")
            continue
        for name in names:
            try:
                if container.hasByName(name):  # a nested table goes with its parent
                    container.getByName(name).dispose()
                    removed = True
            except Exception as e:
                reraise_if_disposed(e, uno_disposal_message(e), object_type="Writer")
                log.debug("clear_writer_body: could not dispose %s %r", supplier, name, exc_info=True)
    try:
        page = doc.getDrawPage()
        # Bounded, never `while getCount()`: if a remove silently fails the count never
        # drops, and an unbounded loop here would freeze the main thread.
        removal_budget = int(page.getCount())
        for i in range(removal_budget - 1, -1, -1):
            try:
                before = page.getCount()
                page.remove(page.getByIndex(i))
                if page.getCount() < before:
                    removed = True
            except Exception as e:
                reraise_if_disposed(e, uno_disposal_message(e), object_type="Writer")
                continue
    except Exception as e:
        reraise_if_disposed(e, uno_disposal_message(e), object_type="Writer")
        log.debug("clear_writer_body: could not empty the draw page", exc_info=True)
    try:
        text = doc.getText()
        if text.getString()[keep_chars:].strip():
            removed = True
        if keep_chars:
            rest = text.createTextCursor()
            rest.gotoStart(False)
            rest.goRight(keep_chars, False)
            rest.gotoEnd(True)
            rest.setString("")
        else:
            # SwXText::setString adds nodes so a leading table or section can be deleted.
            text.setString("")
    except Exception as e:
        reraise_if_disposed(e, uno_disposal_message(e), object_type="Writer")
        log.debug("clear_writer_body failed", exc_info=True)
    if removed:
        log.debug("clear_writer_body: removed leftover content from a scratch Writer")

    try:
        return (
            doc.getTextTables().getCount() == 0
            and doc.getTextFrames().getCount() == 0
            and doc.getDrawPage().getCount() == 0
            and not doc.getText().getString()[keep_chars:].strip()
        )
    except Exception as e:
        reraise_if_disposed(e, uno_disposal_message(e), object_type="Writer")
        return False


def new_blank_writer(ctx: Any = None) -> Any:
    """Hidden, **empty** Writer used as a scratch buffer.

    ``private:factory/swriter`` is the only way to get a Writer with the
    user's own styles, and it honours the user's default template. A firm
    that sets its petition model as that template would otherwise get the
    model's text in every scratch doc. Callers append to it and read the
    whole body back, so the model's header ("AO DOUTO JUIZO DO ...") comes
    back glued to the real content and lands in range reads, plain-text
    conversions, and full-document rewrites. Empty the body before the
    caller sees the document.

    Returns None when the desktop is unavailable (no-VCL helper processes). The
    returned document has a page-preview view, so ``getViewCursor`` is not
    available.
    """
    desktop = get_desktop(ctx)
    if desktop is None:
        return None

    doc = load_scratch_document(desktop, "private:factory/swriter")
    if doc is None:
        return None
    if not clear_writer_body(doc):
        log.debug("new_blank_writer: template content survived clear_writer_body")
        _close_scratch_doc(doc)
        return None
    # Other document lookups wrap the model so a later off-thread use is
    # caught by the dev thread guard.
    from plugin.framework.thread_guard import guard_uno

    return guard_uno(doc)
