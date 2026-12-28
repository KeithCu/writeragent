# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Run imported Writer notebook code cells against the shared ``notebook:…`` venv kernel."""

from __future__ import annotations

import logging
import re
import threading
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from plugin.calc.python.workbook_lifecycle import ensure_python_session_cleared_on_unload
from plugin.chatbot.dialogs import msgbox
from plugin.framework import async_drain_guard, queue_executor
from plugin.framework.doc_type import is_writer
from plugin.doc.text_helpers import PARAGRAPH_SERVICE, clone_text_range, enter_paragraph_after_break
from plugin.framework.errors import best_effort, document_is_disposed, is_disposal, reraise_if_disposed
from plugin.framework.blocking_wait import run_blocking_in_thread
from plugin.framework.i18n import _
from plugin.framework.send_cancellation import get_current_send_cancellation, is_cancelled
from plugin.framework.uno_context import enum_has_more, get_active_document, get_ctx, get_toolkit, supports_service
from plugin.framework.vcl_pumping import process_events_to_idle
from plugin.notebook import form_lookup
from plugin.notebook.cell_registry import NotebookCodeCell, NotebookDocState, find_cell_by_hex, load_registry, save_registry
from plugin.notebook.layout import (
    APPEND_PARAGRAPH,
    IMAGE_OMITTED_TEXT,
    IN_PROMPT_RE,
    OUTPUT_IMAGE_TITLE,
    PARAGRAPH_BREAK,
    STYLE_MD_H1,
    STYLE_MD_H2,
    STYLE_NOTEBOOK_IN,
    STYLE_NOTEBOOK_OUT,
    doc_key,
    format_in_prompt,
    prepare_display_text,
)
from plugin.notebook.writer_importer import (
    collapse_cr,
    insert_run_image,
    output_para_style,
    paragraph_span,
    resolve_para_style,
    strip_ansi,
)
from plugin.scripting.payload_codec import (
    find_image_payloads,
    host_unpack_data,
    is_only_image_payloads,
    strip_image_payloads,
)
from plugin.scripting.session_manager import notebook_session_id, pin_script_document, release_script_document
from plugin.scripting.venv_worker import run_code_in_user_venv

if TYPE_CHECKING:
    from collections.abc import Iterator

log = logging.getLogger("writeragent.notebook")

# Per-document re-entrancy guard. Shared ``notebook:…`` kernel must not run two
# cells at once—a second ▶ while execute_code pumps VCL interleaves registry/output. Same key as ``layout.doc_key``
# (RuntimeUID, else ``id``) so two PyUNO wrappers of one document cannot
# both pass. Run All holds this key for the whole sequence so a ▶ mid-batch
# is skipped.
#
# Stop is a separate signal so the busy guard never blocks it. The hamburger
# sets the per-doc Event on the UI thread. Chat Stop only latches
# SendCancellation on that same thread. ``execute_code`` waits without a VCL
# pump, so neither click lands during the in-flight cell. Between cells,
# ``flush_ui_idle`` delivers the click when no drain owns VCL. That flush
# no-ops while a chat drain holds the owner (event-driven drain has already
# returned to VCL). A chat-owned sequence therefore pumps between cells with
# ``pump_ui_idle`` instead (depth <= 1 still pumps). ``_begin_run``/``_end_run``
# do not reset the chat scope.
_stop_flags: dict[str, threading.Event] = {}
_stop_lock = threading.Lock()

_OUT_PROMPT_RE = re.compile(r"^Out \[[0-9 ]*\]:")


# ---------------------------------------------------------------------------
# Data Models & Process Execution State
# ---------------------------------------------------------------------------


@dataclass
class RunResult:
    status: str
    execution_count: int | None
    message: str = ""
    cells_run: int = 0


def _begin_run(busy_key: str) -> bool:
    """Claim the per-document busy key and start its stop Event atomically.

    Two PyUNO wrappers of one document (▶ and the menu) can reach this on
    different threads; the check and the add must not interleave.
    """
    with _stop_lock:
        if busy_key in _stop_flags:
            return False
        _stop_flags[busy_key] = threading.Event()
        return True


def _end_run(busy_key: str) -> None:
    """Drop the busy key and its stop Event; Stop while idle creates neither."""
    with _stop_lock:
        _stop_flags.pop(busy_key, None)


def _is_stop_requested(busy_key: str) -> bool:
    """True when the per-document stop Event is set or the active send scope is cancelled.

    Chat Stop cancels ``SendCancellation`` only; Run All reads that scope
    directly so a chat-owned Run All stops between cells even though the
    per-document Event is not set.
    """
    with _stop_lock:
        ev = _stop_flags.get(busy_key)
    if ev is not None and ev.is_set():
        return True
    return is_cancelled(get_current_send_cancellation())


def request_stop() -> None:
    """Ask the in-flight cell / remaining Run All sequence to stop.

    Must not check ``_stop_flags`` as a busy guard — Stop has to land while
    that key is held. Every in-flight run is signalled;
    Stop while idle must not create state.
    """
    with _stop_lock:
        events = list(_stop_flags.values())
    for ev in events:
        ev.set()


def execute_code(ctx: Any, doc: Any, code: str) -> dict[str, Any]:
    """Run *code* in the notebook kernel off the UI thread without a VCL pump.

    ``pump_idle=False``: ``processEventsToIdle`` waits for ``LayoutIdle``, which
    livelocks (92% CPU, never returns) on notebooks with many in-flow form
    controls — the same bug ``flush_ui_idle`` documents after import. Drain
    *between* cells in Run All, never here. Both Stop buttons run
    on this same UI thread, and this wait does not pump, so a click during the
    cell is not seen until the worker returns. Stop therefore skips cells that
    have not started; it does not abort the in-flight cell.
    """
    session_id = notebook_session_id(doc)
    if not session_id:
        return {"status": "error", "message": "Could not resolve notebook Python session."}

    ensure_python_session_cleared_on_unload(doc, session_id)

    busy_key = doc_key(doc)
    script_session_id = pin_script_document(doc)

    def _run() -> dict[str, Any]:
        try:
            # Both Stop buttons run on the UI thread; this wait is pump_idle=False,
            # so the per-doc Event cannot flip during the pipe wait — read it once here.
            if _is_stop_requested(busy_key):
                return {"status": "stopped", "message": "Stopped."}
            return run_code_in_user_venv(
                code,
                session_id=session_id,
                script_session_id=script_session_id,
                cancel=get_current_send_cancellation(),
            )
        except Exception:
            if _is_stop_requested(busy_key):
                return {"status": "stopped", "message": "Stopped."}
            raise

    try:
        return run_blocking_in_thread(ctx, _run, pump_idle=False)
    finally:
        # run_blocking_in_thread returns only after _run finishes, so the pin outlives the script;
        # releasing here also covers a failure before _run starts.
        release_script_document(script_session_id)


# ---------------------------------------------------------------------------
# Low-Level Cursor & Paragraph DOM Inspection
# ---------------------------------------------------------------------------


def _plain_text(value: Any) -> str:
    """UNO ``getString()`` is a str; MagicMock probes must not look non-empty."""
    return value if isinstance(value, str) else ""


def _paragraph_string(cursor: Any) -> str:
    """Text of the paragraph containing *cursor*.

    Writer ``XTextCursor.getString()`` returns the selection, so a collapsed
    cursor returns ``""``; expand to the enclosing paragraph when empty so
    chrome checks and ``clear_cell_output`` do not miss markdown boundaries.
    Mocks that already return paragraph text from ``getString()`` keep working.
    """
    selected = _plain_text(cursor.getString() or "")
    if selected.strip():
        return selected
    probe = paragraph_span(cursor.getText(), cursor)
    return _plain_text(probe.getString() or "")


def _para_style_name(cursor: Any) -> str:
    return str(cursor.ParaStyleName or "")


def _style_compact(para_style: str) -> str:
    return para_style.lower().replace(" ", "")


def _style_is_heading12(para_style: str) -> bool:
    return _style_compact(para_style) in ("heading1", "heading2")


def _style_is_preformatted(para_style: str) -> bool:
    # STYLE_NOTEBOOK_OUT is the output style. Preformatted Text also counts:
    # documents imported earlier use it, and it is the fallback.
    compact = _style_compact(para_style)
    return compact in ("preformattedtext", "preformatted") or compact == _style_compact(STYLE_NOTEBOOK_OUT)


def _same_paragraph(a: Any, b: Any) -> bool:
    """True when *a* and *b* are in the same Writer paragraph."""
    text = a.getText()
    ca = text.createTextCursorByRange(a)
    cb = text.createTextCursorByRange(b)
    ca.gotoStartOfParagraph(False)
    cb.gotoStartOfParagraph(False)
    return int(text.compareRegionStarts(ca, cb)) == 0


def _frame_portions(cursor: Any) -> Iterator[Any]:
    """Yield ``Frame`` portions of the paragraph containing *cursor* (▶, code field, or image).

    A Writer text cursor enumerates paragraphs, not text portions: reading
    ``TextPortionType`` on those paragraphs raises ``UnknownPropertyException``,
    and Run / Run All would treat ▶ and code-field paragraphs as frameless.
    So this expands to the enclosing paragraph, takes that paragraph, then
    enumerates its portions.
    """
    para_rng = paragraph_span(cursor.getText(), cursor)
    paras = para_rng.createEnumeration()
    if not enum_has_more(paras):
        return
    para = paras.nextElement()
    portions = para.createEnumeration()
    steps = 0
    while steps < 64 and enum_has_more(portions):
        steps += 1
        portion = portions.nextElement()
        if str(portion.getPropertyValue("TextPortionType") or "") == "Frame":
            yield portion


def _paragraph_has_frame(cursor: Any) -> bool:
    """True when the paragraph contains an in-flow ▶, code field, or image."""
    return any(True for _p in _frame_portions(cursor))


def _paragraph_has_foreign_frame(cursor: Any) -> bool:
    """True when the paragraph contains a Frame that is not a cell-output image.

    ``SwXTextPortion::createContentEnumeration`` returns the anchored object via
    ``FrameClientToXTextContent`` (``sw/source/core/unocore/unoobj2.cxx``): a
    ``ControlShape`` for ▶ or a code field, ``SwXTextGraphicObject`` for an
    image, or a text frame / OLE object. Only cell-output images carry
    ``OUTPUT_IMAGE_TITLE``; any other Frame content counts as foreign.
    """
    for portion in _frame_portions(cursor):
        contents = portion.createContentEnumeration("com.sun.star.text.TextContent")
        seen = False
        while enum_has_more(contents):
            seen = True
            obj = contents.nextElement()
            if str(obj.getPropertyValue("Title") or "") != OUTPUT_IMAGE_TITLE:
                return True
        # An empty enumeration means we cannot identify the Frame's object, so
        # count it as foreign and never delete the paragraph.
        if not seen:
            return True
    return False


def _is_leftover_empty_paragraph(cursor: Any) -> bool:
    """Empty row that is not a heading and not stdout — leftover gap or ▶+field.

    ``getString`` omits ControlShapes, so the ▶+field paragraph looks like this.
    A leftover blank *between* field and markdown looks the same; insert fills
    that blank, while clear skips it so ``setString`` cannot eat frames.
    """
    if _paragraph_string(cursor).strip():
        return False
    style = _para_style_name(cursor)
    if _style_is_preformatted(style) or _style_is_heading12(style):
        return False
    return True


# ---------------------------------------------------------------------------
# Bookmark & Cell Range Boundary Detection
# ---------------------------------------------------------------------------


def _cursor_after_bookmark(doc: Any, bookmark_name: str) -> Any | None:
    if not bookmark_name:
        return None

    def _get() -> Any:
        bookmarks = doc.getBookmarks()
        if not bookmarks.hasByName(bookmark_name):
            return None
        bm = bookmarks.getByName(bookmark_name)
        anchor = bm.getAnchor()
        text = doc.getText()
        cursor = text.createTextCursorByRange(anchor)
        cursor.collapseToEnd()
        return cursor

    return best_effort(_get, f"notebook run: bookmark {bookmark_name!r} not usable")


def _code_field_paragraph_end(doc: Any, cell: NotebookCodeCell) -> Any | None:
    shape = form_lookup.find_control_shape_by_name(doc, cell.code_field_name)
    if shape is None:
        return None

    def _get() -> Any:
        anchor = shape.getAnchor()
        text = doc.getText()
        cursor = text.createTextCursorByRange(anchor)
        cursor.gotoEndOfParagraph(False)
        return cursor

    return best_effort(_get, f"notebook run: code field anchor unusable for {cell.code_field_name}")


def _is_foreign_frame_paragraph(doc: Any, cell: NotebookCodeCell, cursor: Any) -> bool:
    """True when *cursor* holds any Frame not titled ``OUTPUT_IMAGE_TITLE`` outside *cell*'s row.

    Covers another cell's ▶/code field, markdown images, older outputs titled
    ``"Notebook output"``, text frames, OLE objects, and unreadable Frames.
    """
    if not _paragraph_has_foreign_frame(cursor):
        return False
    end = _code_field_paragraph_end(doc, cell)
    return end is None or not _same_paragraph(cursor, end)


def _is_output_bookmark_home(cursor: Any, doc: Any, cell: NotebookCodeCell) -> bool:
    """True when *cursor* is in *this* cell's code-field row (or leftover Output).

    Only the cell's own ``In [n]:`` gutter is home—counting any label drifts the bookmark onto the next cell.
    """
    content = _paragraph_string(cursor).strip()
    if content == "Output":
        return True
    end = _code_field_paragraph_end(doc, cell)
    if end is not None and _same_paragraph(cursor, end):
        return True
    # No code field (UNO tests that only insert a bookmark): In [n]: is home.
    if end is None and IN_PROMPT_RE.match(content):
        return True
    return False


def _is_next_cell_boundary(para_style: str, content: str, notebook_in_resolved: str | None) -> bool:
    stripped = content.strip()
    # ▶ and the code field sit in their own text-empty paragraph after the
    # In [n]: gutter; require non-empty text so that row is not treated as a boundary.
    if notebook_in_resolved and para_style == notebook_in_resolved and stripped:
        return True
    if IN_PROMPT_RE.match(stripped):
        return True
    if _OUT_PROMPT_RE.match(stripped) or _style_is_preformatted(para_style):
        return False
    # Treat following markdown blockquote/list (and other non-output notebook body
    # that belongs to the next cell / markdown cell) as a stop boundary so clearing
    # outputs never deletes them.
    return bool(stripped and _style_compact(para_style))


def _region_starts_before(text: Any, first: Any, second: Any) -> bool:
    """True when *first* starts before *second*.

    ``XTextRangeCompare.compareRegionStarts`` returns 1 when the first range
    starts earlier (``offapi/com/sun/star/text/XTextRangeCompare.idl`` lines 37-40).
    """
    return int(text.compareRegionStarts(first, second)) > 0


def _first_kept_object_after(text: Any, start_range: Any, end_range: Any | None) -> tuple[Any, Any] | None:
    """First non-paragraph body element after *start_range* and before *end_range*.

    ``SwXParagraphEnumerationImpl::NextElement_Impl``
    (``sw/source/core/unocore/unoobj2.cxx``) yields a ``TextTable`` as its own
    element. ``SwXTextCursor::gotoNextParagraph`` (``unoobj.cxx``) then
    ``GoNextPara`` (``sw/source/core/crsr/pam.cxx``) moves to the next content
    node, so from the paragraph before a table the cursor lands after the
    table. A run writes text and pictures, never a table or another such
    object. The table anchor is not a valid body cursor position, so the
    caller parks on the paragraph returned here. ``getAnchor()`` plus
    ``compareRegionStarts`` locate the object between the cell and the next
    boundary.
    """
    prev_para = None
    enum = text.createEnumeration()
    start = start_range.getStart()
    end = None if end_range is None else end_range.getStart()
    while enum_has_more(enum):
        element = enum.nextElement()
        if supports_service(element, PARAGRAPH_SERVICE):
            prev_para = element
            continue
        anchor = element.getAnchor()
        if not _region_starts_before(text, start, anchor):
            continue
        if end is not None and not _region_starts_before(text, anchor, end):
            continue
        if prev_para is None:
            continue
        return prev_para, element
    return None


def _park_before_kept_object(text: Any, end: Any, prev_para: Any) -> None:
    """Move *end* so ``setString("")`` stops before the object after *prev_para*.

    An empty paragraph immediately before that object stays, matching the
    spacer kept before the next cell. Otherwise the selection ends at the
    end of *prev_para*, which clears that paragraph's text and leaves the
    object in place.
    """
    probe = text.createTextCursorByRange(prev_para.getStart())
    if _is_leftover_empty_paragraph(probe) and not _paragraph_has_frame(probe):
        end.gotoRange(prev_para.getStart(), False)
        end.gotoStartOfParagraph(False)
        return
    end.gotoRange(prev_para.getEnd(), False)


def _paragraph_is_followed_by_kept_object(text: Any, cursor: Any) -> bool:
    """True when a table or other non-paragraph element sits right after *cursor*."""
    found = _first_kept_object_after(text, cursor, None)
    if found is None:
        return False
    prev_para, _element = found
    prev_cursor = text.createTextCursorByRange(prev_para.getStart())
    return _same_paragraph(cursor, prev_cursor)


def _selection_start_range(doc: Any) -> Any | None:
    """Collapsed start of the view cursor / selection, or None if unavailable."""

    def _lookup() -> Any:
        vc = doc.getCurrentController().getViewCursor()
        cur = doc.getText().createTextCursorByRange(vc)
        cur.collapseToStart()
        return cur

    return best_effort(_lookup, "notebook run from here: no view selection")


def _cell_end_range(doc: Any, cell: NotebookCodeCell) -> Any | None:
    """Range at or after this cell's code field (bookmark, else ControlShape)."""
    cur = _cursor_after_bookmark(doc, cell.output_start_bookmark)
    if cur is not None:
        return cur
    return _code_field_paragraph_end(doc, cell)


def _reanchor_output_bookmark(doc: Any, cell: NotebookCodeCell) -> Any | None:
    """Keep ``nb_out_*`` at the end of this cell's ▶+field paragraph.

    ``clear_cell_output`` calls ``setString("")``, which deletes any point
    bookmark at the range start; re-anchor before clear/insert so re-runs
    replace in-cell stdout instead of appending at document end.

    Find the insert point **after** removing the old bookmark, because a cursor
    captured before ``removeTextContent`` goes stale. Re-insert with
    ``gotoEndOfParagraph`` (inside the control paragraph), not ``para.getEnd()``
    (the paragraph break).
    """
    name = cell.output_start_bookmark
    if not name:
        return None
    current = _cursor_after_bookmark(doc, name)
    if current is not None and _is_output_bookmark_home(current, doc, cell):
        return current
    # A PARAGRAPH_BREAK at the end of the home paragraph pulls a point bookmark
    # into the new paragraph (output or next cell). Move it back inside the
    # ▶+field paragraph, or—for bookmark-only cells with no code field (e.g. a
    # deleted code field; exercised by test_apply_run_result_stdout_is_own_paragraph)—
    # onto the previous paragraph when it is home or the bookmark landed on a
    # next-cell boundary; otherwise the next clear deletes the bookmark.
    insert_at = _code_field_paragraph_end(doc, cell)
    if insert_at is None and current is not None:
        prev = doc.getText().createTextCursorByRange(current)
        if prev.gotoPreviousParagraph(False):
            if _is_output_bookmark_home(prev, doc, cell) or _is_next_cell_boundary(
                _para_style_name(current),
                _paragraph_string(current),
                resolve_para_style(doc, STYLE_NOTEBOOK_IN),
            ):
                prev.gotoEndOfParagraph(False)
                insert_at = prev
    if insert_at is None:
        return current
    try:
        text = doc.getText()
        bookmarks = doc.getBookmarks()
        if bookmarks.hasByName(name):
            text.removeTextContent(bookmarks.getByName(name))
        bookmark = doc.createInstance("com.sun.star.text.Bookmark")
        bookmark.Name = name
        text.insertTextContent(insert_at, bookmark, False)
        return _cursor_after_bookmark(doc, name)
    except Exception as exc:
        reraise_if_disposed(exc)
        log.exception("notebook run: failed to reanchor bookmark %r", name)
        return _cursor_after_bookmark(doc, name)


# ---------------------------------------------------------------------------
# Paragraph Deletion & Spacer Formatting
# ---------------------------------------------------------------------------


def _delete_paragraph_at(cursor: Any) -> bool:
    """Delete the paragraph containing *cursor*, including its trailing break.

    Select from this paragraph start to the next paragraph start so the range
    is the empty body plus PARAGRAPH_BREAK — not the next paragraph's first
    character (``goRight(1)`` after ``gotoEndOfParagraph`` is version-fragile).
    """

    def _delete() -> bool:
        text = cursor.getText()
        sel = text.createTextCursorByRange(cursor)
        sel.gotoStartOfParagraph(False)
        nxt = text.createTextCursorByRange(sel)
        if nxt.gotoNextParagraph(False):
            nxt.gotoStartOfParagraph(False)
            sel.gotoRange(nxt.getStart(), True)
        else:
            sel.gotoEndOfParagraph(True)
        sel.setString("")
        return True

    return best_effort(_delete, "notebook run: delete empty paragraph failed", False)


def _collapse_leading_empty_paragraphs(doc: Any, cell: NotebookCodeCell, notebook_in: str | None) -> None:
    """Remove blank paragraphs between the cell's nb_out_* bookmark and the first stdout line.

    Skip extra PARAGRAPH_BREAK when the output paragraph is already empty—otherwise blanks accumulate on re-run.
    """
    for _unused in range(16):
        start = _cursor_after_bookmark(doc, cell.output_start_bookmark)
        if start is None:
            return
        # Bookmark at the paragraph break reports as the *next* para (often a
        # leftover blank). Snap to the ▶+field bookmark paragraph so we delete
        # that blank instead of treating it as the bookmark's home.
        if not _is_output_bookmark_home(start, doc, cell):
            start = _code_field_paragraph_end(doc, cell) or start
        nxt = doc.getText().createTextCursorByRange(start)
        if not nxt.gotoNextParagraph(False):
            return
        content = _paragraph_string(nxt)
        if _is_next_cell_boundary(_para_style_name(nxt), content, notebook_in):
            return
        if _is_foreign_frame_paragraph(doc, cell, nxt):
            return
        if content.strip():
            return
        if _paragraph_has_frame(nxt):
            return
        # ``gotoNextParagraph`` steps over a table, and deleting this empty
        # paragraph would select through that table.
        if _paragraph_is_followed_by_kept_object(doc.getText(), nxt):
            return
        if not _delete_paragraph_at(nxt):
            return


def _apply_para_style(cursor: Any, style: str | None) -> None:
    if not style:
        return
    cursor.setPropertyValue("ParaStyleName", style)


def _split_if_stdout_mashed_onto_chrome(doc: Any, text: Any, cursor: Any, display: str, output_style: str | None, notebook_in: str | None) -> None:
    """If insertString prepended onto the next cell heading, split after stdout.

    Detect mash by looking at the **rest** of the paragraph after *display*.
    Do **not** insert a trailing break when the rest is empty, so Output does
    not gain an extra blank paragraph.
    """
    cursor.gotoStartOfParagraph(False)
    n = min(len(display.encode("utf-16-le")) // 2, 32767)
    rest = text.createTextCursorByRange(cursor)
    if n:
        rest.goRight(n, False)
    rest.gotoEndOfParagraph(True)
    leftover = _plain_text(rest.getString() or "")
    leftover_text = leftover.strip()
    if not leftover_text:
        _apply_para_style(cursor, output_style)
        _ensure_one_spacer_before_next_cell(text, cursor, notebook_in)
        return
    if n:
        cursor.goRight(n, False)
    text.insertControlCharacter(cursor, PARAGRAPH_BREAK, False)
    enter_paragraph_after_break(cursor)

    # Leftover inherits the output style from fill, so _is_next_cell_boundary
    # would skip (stdout style). Restore markdown/gutter from the text.
    if IN_PROMPT_RE.match(leftover_text):
        _apply_para_style(cursor, notebook_in)
    else:
        heading = resolve_para_style(doc, STYLE_MD_H2) or resolve_para_style(doc, STYLE_MD_H1)
        _apply_para_style(cursor, heading)
    if output_style:
        prev = text.createTextCursorByRange(cursor)
        if prev.gotoPreviousParagraph(False):
            prev.gotoStartOfParagraph(False)
            _apply_para_style(prev, output_style)


def _ensure_one_spacer_before_next_cell(text: Any, cursor: Any, notebook_in: str | None) -> None:
    """If output sits flush against the next cell boundary or foreign frame, insert exactly one blank.

    ``clear_cell_output`` may have kept a spacer; do not add a second, and do
    not insert a trailing blank when there is no following cell.
    """
    nxt = text.createTextCursorByRange(cursor)
    if not nxt.gotoNextParagraph(False):
        return
    nxt_text = _paragraph_string(nxt)
    if not nxt_text.strip() and not _paragraph_has_frame(nxt):
        return
    if not (
        _is_next_cell_boundary(_para_style_name(nxt), nxt_text, notebook_in)
        or _paragraph_has_foreign_frame(nxt)
    ):
        return
    text.insertControlCharacter(cursor, PARAGRAPH_BREAK, False)


# ---------------------------------------------------------------------------
# Output Clearing & Rendering
# ---------------------------------------------------------------------------


def format_run_output_text(result: dict[str, Any], execution_count: int | None = None) -> str:
    """Plain-text body for a cell output block (stdout, errors, scalar result).

    ``Out [n]:`` is only for execute_result / last-line values, not print streams.
    """
    parts: list[str] = []
    stdout = collapse_cr(strip_ansi(result.get("stdout") or "")).strip()
    if stdout:
        parts.append(stdout)
    if result.get("status") == "error":
        tb = result.get("traceback") or result.get("message") or "Error"
        parts.append(collapse_cr(strip_ansi(str(tb))).strip())
    elif result.get("status") == "ok":
        wire = result.get("result")
        if wire is not None and not is_only_image_payloads(wire):
            stripped = strip_image_payloads(wire) if find_image_payloads(wire) else wire
            value = best_effort(lambda: host_unpack_data(stripped), "notebook run: host_unpack_data failed", stripped)
            rendered = repr(value)
            if execution_count is not None:
                parts.append(f"Out [{execution_count}]: {rendered}")
            else:
                parts.append(rendered)
    return "\n\n".join(p for p in parts if p.strip())


def clear_cell_output(doc: Any, cell: NotebookCodeCell) -> None:
    """Remove body content after the output bookmark through the next cell boundary.

    Writer ``XText`` has no ``deleteContents``, so clearing uses
    ``cursor.setString("")`` on the selected range (same as ``html_import`` /
    ``streamed_edit``).

    Re-anchor the point bookmark to the ▶+field paragraph first and start the
    deletion at the *next* paragraph so ``setString("")`` does not delete the
    bookmark. Still clear whitespace-only ranges so empty paragraphs do not
    accumulate under the cell. A table, or another body object the paragraph
    walk steps over, ends the range the same way the next cell does.
    """
    _reanchor_output_bookmark(doc, cell)
    text = doc.getText()
    notebook_in = resolve_para_style(doc, STYLE_NOTEBOOK_IN)
    # Start from this cell's field paragraph so a drifted bookmark does not rewrite the next ▶+field.
    start = _code_field_paragraph_end(doc, cell)
    if start is None:
        start = _cursor_after_bookmark(doc, cell.output_start_bookmark)
    if start is None:
        return
    end = text.createTextCursorByRange(start)
    # The bookmark sits in the ▶+field paragraph (whose getString() is empty
    # because frames are omitted); skip past it so setString does not delete ▶,
    # the TextField, and the bookmark.
    skip_home = _is_output_bookmark_home(start, doc, cell) or (_is_leftover_empty_paragraph(start) and not _paragraph_has_frame(start))
    if skip_home:
        if not end.gotoNextParagraph(False):
            return
    if _is_next_cell_boundary(_para_style_name(end), _paragraph_string(end), notebook_in):
        return
    if _is_foreign_frame_paragraph(doc, cell, end):
        return
    range_start = text.createTextCursorByRange(end)
    # Keep the empty paragraph before the next cell boundary—deleting it mashes stdout onto the heading.
    last_empty_before_boundary = None
    if _is_leftover_empty_paragraph(end) and not _paragraph_has_frame(end):
        last_empty_before_boundary = text.createTextCursorByRange(end)
    found_boundary = False
    while end.gotoNextParagraph(False):
        if _is_next_cell_boundary(_para_style_name(end), _paragraph_string(end), notebook_in) or _is_foreign_frame_paragraph(doc, cell, end):
            if last_empty_before_boundary is not None:
                end.gotoRange(last_empty_before_boundary, False)
            end.gotoStartOfParagraph(False)
            found_boundary = True
            break
        if _is_leftover_empty_paragraph(end) and not _paragraph_has_frame(end):
            last_empty_before_boundary = text.createTextCursorByRange(end)
        else:
            last_empty_before_boundary = None
    if not found_boundary:
        end.gotoEnd(False)
    kept = _first_kept_object_after(text, range_start, end)
    if kept is not None:
        prev_para, _element = kept
        _park_before_kept_object(text, end, prev_para)
    sel = text.createTextCursorByRange(range_start)
    sel.gotoStartOfParagraph(False)
    sel.gotoRange(end.getStart(), True)
    try:
        sel.setString("")
    except Exception as exc:
        reraise_if_disposed(exc)
        log.exception("notebook run: failed to clear output for cell %d", cell.index)
    name = cell.output_start_bookmark
    if not name or not doc.getBookmarks().hasByName(name):
        _reanchor_output_bookmark(doc, cell)


def _insert_stdout_paragraph(doc: Any, cell: NotebookCodeCell, cursor: Any, display: str, output_style: str | None, notebook_in: str | None) -> Any:
    """Insert *display* as its own paragraph under the code field; do not eat the next cell.

    Fill an existing empty paragraph when present, and split only when the
    current paragraph has content (▶+field or next-cell markdown) or stdout
    would share a line with following markdown. Never write into the ▶+field
    paragraph itself. Returns a cursor at the start of the stdout paragraph;
    that position stays in the stdout paragraph through both the spacer and
    mash splits.
    """
    text = doc.getText()

    # Bookmark on the paragraph break reports as the following markdown. Snap
    # back so PARAGRAPH_BREAK does not split that heading and prepend stdout.
    field_end = _code_field_paragraph_end(doc, cell)
    if field_end is not None:
        cursor.gotoRange(field_end, False)
    elif _is_next_cell_boundary(_para_style_name(cursor), _paragraph_string(cursor), notebook_in):
        prev = text.createTextCursorByRange(cursor)
        if prev.gotoPreviousParagraph(False):
            prev.gotoEndOfParagraph(False)
            cursor.gotoRange(prev, False)

    target = None
    if _is_output_bookmark_home(cursor, doc, cell):
        cursor.gotoEndOfParagraph(False)
        nxt = text.createTextCursorByRange(cursor)
        if nxt.gotoNextParagraph(False):
            nxt_text = _paragraph_string(nxt)
            if not nxt_text.strip() and not _style_is_heading12(_para_style_name(nxt)) and not _paragraph_has_frame(nxt):
                # Import lead_break leaves an empty para after ▶+field. Fill it
                # rather than inserting another break (field | blank | stdout).
                target = nxt
    elif not _paragraph_string(cursor).strip() and not _style_is_heading12(_para_style_name(cursor)):
        # Leftover empty gap (Text Body) or empty output style: fill in place.
        # Never write into a ▶+field paragraph (this cell or the next).
        if _paragraph_has_frame(cursor):
            cursor.gotoEndOfParagraph(False)
        else:
            target = cursor
    else:
        nxt = text.createTextCursorByRange(cursor)
        if nxt.gotoNextParagraph(False):
            nxt_text = _paragraph_string(nxt)
            if not nxt_text.strip() and not _paragraph_has_frame(nxt):
                target = nxt

    if target is None:
        text.insertControlCharacter(cursor, PARAGRAPH_BREAK, False)
        enter_paragraph_after_break(cursor)
        target = cursor

    target.gotoStartOfParagraph(False)
    # Only a paragraph that already had text can be mashed onto the next
    # cell's chrome. On an empty output slot everything after the 32k
    # insert cap is still our stdout; splitting it would restyle the tail as
    # Heading 2, which would then stop the next clear at that heading.
    had_text = bool(_paragraph_string(target).strip())
    _apply_para_style(target, output_style)
    text.insertString(target, display, False)
    stdout_para = text.createTextCursorByRange(target)
    stdout_para.gotoStartOfParagraph(False)
    if had_text:
        _split_if_stdout_mashed_onto_chrome(doc, text, target, display, output_style, notebook_in)
    else:
        _ensure_one_spacer_before_next_cell(text, target, notebook_in)
    _reanchor_output_bookmark(doc, cell)
    _collapse_leading_empty_paragraphs(doc, cell, notebook_in)
    return stdout_para


def apply_run_result(doc: Any, cell: NotebookCodeCell, result: dict[str, Any], *, ctx: Any | None = None) -> None:
    """Write stdout/errors/result and optional image after the output bookmark."""
    out_text = format_run_output_text(result, cell.execution_count)
    _reanchor_output_bookmark(doc, cell)
    cursor = _cell_end_range(doc, cell)
    output_style = output_para_style(doc)
    notebook_in = resolve_para_style(doc, STYLE_NOTEBOOK_IN)
    display = prepare_display_text(out_text)
    images = find_image_payloads(result.get("result")) if result.get("status") == "ok" else []
    if not display.strip() and not images:
        return
    if cursor is None:
        # Never append at the document end when the bookmark is missing.
        log.warning("notebook run: output bookmark missing for cell %d; not appending at document end", cell.index)
        return
    if display.strip():
        cursor = _insert_stdout_paragraph(doc, cell, cursor, display, output_style, notebook_in)
    if images:
        text = doc.getText()
        # SwXText::insertControlCharacter(APPEND_PARAGRAPH) appends a new text
        # node after the cursor's paragraph and moves the cursor into it
        # (sw/source/core/unocore/unotext.cxx).
        for img in images:
            text.insertControlCharacter(cursor, APPEND_PARAGRAPH, False)
            if not insert_run_image(doc, img, ctx=ctx, images_before=0, text_cursor=cursor):
                _apply_para_style(cursor, output_style)
                text.insertString(cursor, IMAGE_OMITTED_TEXT, False)
        _ensure_one_spacer_before_next_cell(text, cursor, notebook_in)


# ---------------------------------------------------------------------------
# Gutter Prompt & Viewport Preservation
# ---------------------------------------------------------------------------


def _leading_text_cursor(text: Any, para: Any) -> Any | None:
    """Cursor over leading Text portions of paragraph cursor *para*, stopping before in-flow shapes."""
    # *para* is a text cursor. Its enumeration yields the paragraph;
    # portions are on that paragraph. Reading TextPortionType on the
    # cursor's own elements raises UnknownPropertyException.
    paras = para.createEnumeration()
    if not enum_has_more(paras):
        return None
    paragraph = paras.nextElement()
    enum = paragraph.createEnumeration()
    first = None
    last = None
    while enum_has_more(enum):
        portion = enum.nextElement()
        ptype = str(portion.getPropertyValue("TextPortionType") or "")
        if ptype == "Frame":
            break
        if ptype != "Text":
            continue
        if first is None:
            first = portion
        last = portion
    if first is None or last is None:
        return None
    cursor = text.createTextCursorByRange(first.getStart())
    cursor.gotoRange(last.getEnd(), True)
    return cursor


def _gutter_text_cursor(text: Any, para: Any) -> Any | None:
    """Range to rewrite for ``In [n]:`` — never a range that contains ControlShapes."""
    cursor = _leading_text_cursor(text, para)
    if cursor is not None:
        return cursor
    # Fallback when portion enumeration is unavailable (unit mocks): expand only
    # as far as getString() so we do not cover AS_CHARACTER positions it omits.
    def _fallback() -> Any:
        content = para.getString() or ""
        cursor = text.createTextCursorByRange(para.getStart())
        n = min(len(content), 32767)
        if n:
            cursor.goRight(n, True)
        return cursor

    return best_effort(_fallback, "notebook run: gutter text cursor fallback failed")


def update_in_prompt(doc: Any, cell: NotebookCodeCell, execution_count: int | None) -> None:
    """Update the ``In [n]:`` gutter. Never setString a range that contains ControlShapes."""
    new_line = format_in_prompt(execution_count)
    text = doc.getText()

    # Walk only the paragraph before this cell's code field. A document-wide
    # search for the first ``In [n]:`` would rewrite cell 1's gutter when this
    # cell's ControlShape is missing (the importer does not write a
    # ``Cell N: Code`` heading to search for).
    shape = form_lookup.find_control_shape_by_name(doc, cell.code_field_name)
    cursor = text.createTextCursorByRange(shape.getAnchor()) if shape is not None else None
    if cursor is None or not cursor.gotoPreviousParagraph(False):
        log.warning(
            "notebook run: could not find code field %r to update In prompt for cell %d",
            cell.code_field_name,
            cell.index,
        )
        return
    para = paragraph_span(text, cursor)
    try:
        cursor = _gutter_text_cursor(text, para)
        if cursor is None:
            return
        cursor.setString(new_line)
    except Exception as exc:
        reraise_if_disposed(exc)
        log.exception("notebook run: failed to update in prompt for cell %d", cell.index)


def _save_view_cursor(doc: Any) -> Any | None:
    return best_effort(
        lambda: clone_text_range(doc.getCurrentController().getViewCursor()),
        "notebook run: save view cursor failed",
    )


def _restore_view_to_cell(doc: Any, cell: NotebookCodeCell, saved: Any | None = None) -> None:
    """Keep the view on the cell that ran instead of jumping to the document end."""
    vc = best_effort(lambda: doc.getCurrentController().getViewCursor(), "notebook run: no view cursor")
    if vc is None:
        return
    shape = form_lookup.find_control_shape_by_name(doc, cell.code_field_name)

    def _go() -> None:
        if shape is not None:
            vc.gotoRange(shape.getAnchor(), False)
            return
        if saved is not None:
            vc.gotoRange(saved, False)

    best_effort(_go, "notebook run: restore view to cell failed")


# ---------------------------------------------------------------------------
# Execution Entry Points & Menu Actions
# ---------------------------------------------------------------------------


_FATAL_WORKER_CODES = frozenset({"VENV_TIMEOUT", "WORKER_IPC_ERROR"})


def _execute_and_apply(ctx: Any, doc: Any, state: NotebookDocState, cell: NotebookCodeCell, code: str) -> RunResult:
    """Run *code* for *cell* and write outputs. Caller holds the busy key."""
    saved_view = _save_view_cursor(doc)
    result = execute_code(ctx, doc, code)
    # After execute so live smoke can tell ok from a sandbox dunder deny.
    log.info("notebook run cell index=%d field=%s status=%s", cell.index, cell.code_field_name, result.get("status"))
    # The venv worker reports Stop as an error with code CANCELLED. That cell
    # did not finish: no traceback, no In [n].
    if result.get("status") == "stopped" or result.get("code") == "CANCELLED":
        # In [n] / outputs only for cells that actually finished.
        return RunResult("stopped", None, "Stopped.", cells_run=0)

    cell.last_run_status = "ok" if result.get("status") == "ok" else "error"

    execution_count = state.next_execution_count
    cell.execution_count = execution_count
    state.next_execution_count = execution_count + 1

    clear_cell_output(doc, cell)
    apply_run_result(doc, cell, result, ctx=ctx)
    update_in_prompt(doc, cell, execution_count)
    save_registry(doc, state)
    # Skip processEventsToIdle: same LayoutIdle livelock as post-import flush
    # on notebooks with many in-flow form controls.
    _restore_view_to_cell(doc, cell, saved_view)

    if result.get("status") != "ok":
        msg = result.get("message") or _("Cell execution failed.")
        # The worker was killed or lost; later cells would run in a fresh
        # kernel without this cell's state. Run All stops after this one.
        status = "fatal" if result.get("code") in _FATAL_WORKER_CODES else "error"
        return RunResult(status, execution_count, str(msg), cells_run=1)
    return RunResult("ok", execution_count, cells_run=1)


def run_cell(ctx: Any, doc: Any, cell_id: str) -> RunResult:
    """Execute one code cell on the main thread (venv work blocks without a VCL pump)."""
    with form_lookup.control_lookup_scope(doc):
        state = load_registry(doc)
        if state is None:
            return RunResult("error", None, _("No notebook registry on document."))
        cell = next((c for c in state.code_cells if c.cell_id == cell_id), None)
        if cell is None:
            return RunResult("error", None, _("Unknown notebook cell."))

        code = form_lookup.read_code_from_field(doc, cell.code_field_name)
        if code is None:
            log.warning("notebook run: code field %r missing for cell %d", cell.code_field_name, cell.index)
            return RunResult("error", None, _("Code field is missing."))
        if not code.strip():
            return RunResult("error", None, _("Code cell is empty."))

        # Shared kernel: one run per document so concurrent ▶ clicks or
        # multiple PyUNO wrappers cannot interleave registry/output updates.
        busy_key = doc_key(doc)
        if not _begin_run(busy_key):
            log.info("notebook run skipped: a cell is already running on this document")
            return RunResult("busy", None, "A cell is already running.")
        try:
            one = _execute_and_apply(ctx, doc, state, cell, code)
            if one.status == "fatal":
                return RunResult("error", one.execution_count, one.message, cells_run=one.cells_run)
            return one
        finally:
            _end_run(busy_key)


def run_cell_for_doc_hex(ctx: Any, doc: Any, hex_id: str) -> None:
    """Run a cell on a known Writer *doc* (button listener or protocol dispatch)."""
    state = _notebook_doc_or_msgbox(ctx, doc)
    if state is None:
        return
    cell = find_cell_by_hex(state, hex_id)
    if cell is None:
        msgbox(ctx, "WriterAgent", _("Could not find notebook cell for this control."))
        return
    # Execution errors (sandbox, syntax, traceback) already land under the cell
    # via apply_run_result. A modal here blocked the document and would make
    # Run All unusable. Keep msgbox only for the setup failures above.
    result = run_cell(ctx, doc, cell.cell_id)
    if result.status == "error" and not result.cells_run:
        msgbox(ctx, "WriterAgent", result.message)


def find_run_from_here_index(doc: Any, state: NotebookDocState) -> int:
    """Index of the first code cell at or after the view selection.

    A cell matches when the selection starts at or before that cell's
    ``nb_out_*`` bookmark (or code-field paragraph). Selection before the
    first cell is index 0 (same as Run All). After the last cell's end
    returns ``len(code_cells)`` (nothing left to run).
    """
    cells = state.code_cells
    if not cells:
        return 0
    sel = _selection_start_range(doc)
    if sel is None:
        return 0
    text = doc.getText()
    found_end = False
    for i, cell in enumerate(cells):
        end = _cell_end_range(doc, cell)
        if end is None:
            continue
        found_end = True
        cmp = best_effort(
            lambda: int(text.compareRegionStarts(sel, end)),
            "notebook run from here: compareRegionStarts failed",
        )
        if cmp is None:
            continue
        if cmp >= 0:
            return i
    if not found_end:
        return 0
    return len(cells)


def flush_ui_idle(ctx: Any | None) -> None:
    """Pump VCL until idle. Do **not** call this after bulk notebook import.

    ``ProcessEventsToIdle`` waits for ``SwViewShell::LayoutIdle``. With hundreds of
    in-flow form controls that idle task re-arms a QTimer, so the pump never
    returns (92% CPU livelock; py-spy + gdb on the numpy fixture).
    """
    if ctx is None:
        return
    best_effort(lambda: process_events_to_idle(ctx), "processEventsToIdle failed")


def _pump_between_notebook_cells(ctx: Any) -> None:
    """Deliver a Stop click between cells.

    While a drain owner is set, call ``pump_ui_idle`` (depth 1 still
    delivers VCL). ``flush_ui_idle`` calls ``process_events_to_idle``, which
    does not pump while an owner is set. The event-driven drain has already
    returned but still holds the owner across slices, so between-cell
    ``flush_ui_idle`` no-ops and chat Stop never runs. With no owner, keep
    ``flush_ui_idle`` (hamburger Stop, and the tests that patch it). Do not
    pump inside ``execute_code`` (LayoutIdle).
    """

    def _pump() -> None:
        queue_executor.pump_main_thread_work_queue(max_items=1)
        if async_drain_guard.get_drain_owner() is not None:
            queue_executor.pump_ui_idle(get_toolkit(ctx), max_queue_items=1)
        else:
            flush_ui_idle(ctx)

    best_effort(_pump, "notebook run: between-cell pump failed")


def run_cells(ctx: Any, doc: Any, *, start_index: int = 0) -> RunResult:
    """Execute code cells from *start_index* in registry order.

    Holds the busy key for the whole sequence so a ▶ is skipped (``busy``).
    Stop does not take this guard. It is observed between cells: the in-flight
    ``execute_code`` wait does not pump VCL, so a Stop click cannot land until
    that wait returns. Empty fields are skipped (single-cell ▶ still errors).
    A missing code field is logged and skipped. A traceback is written under
    the cell and the batch continues unless Stop was requested. Drain between
    cells only.
    """
    with form_lookup.control_lookup_scope(doc):
        state = load_registry(doc)
        if state is None:
            return RunResult("error", None, _("No notebook registry on document."))

        busy_key = doc_key(doc)
        if not _begin_run(busy_key):
            log.info("notebook run skipped: a cell is already running on this document")
            return RunResult("busy", None, "A cell is already running.")
        executed = 0
        last_count: int | None = None
        try:
            cells = state.code_cells[max(0, start_index) :]
            for cell in cells:
                if _is_stop_requested(busy_key):
                    return RunResult("stopped", last_count, "Stopped.", cells_run=executed)
                code = form_lookup.read_code_from_field(doc, cell.code_field_name)
                if code is None:
                    log.warning("notebook run: code field %r missing for cell %d; skipping", cell.code_field_name, cell.index)
                    continue
                if not code.strip():
                    continue
                if executed > 0:
                    # LayoutIdle livelock is during execute, not this between-cell pump.
                    # Stop clicks are delivered here; check the flag before the next cell.
                    _pump_between_notebook_cells(ctx)
                if document_is_disposed(doc) or _is_stop_requested(busy_key):
                    return RunResult("stopped", last_count, "Stopped.", cells_run=executed)
                try:
                    one = _execute_and_apply(ctx, doc, state, cell, code)
                except Exception as exc:
                    # Tip: stop quietly only when the document is gone; a live RuntimeException propagates.
                    if document_is_disposed(doc) or is_disposal(exc):
                        return RunResult("stopped", last_count, "Stopped.", cells_run=executed)
                    raise
                if one.status == "stopped":
                    return RunResult("stopped", last_count, "Stopped.", cells_run=executed)
                executed += 1
                last_count = one.execution_count
                if one.status == "fatal":
                    return RunResult("error", one.execution_count, one.message, cells_run=executed)
                if _is_stop_requested(busy_key):
                    return RunResult("stopped", last_count, "Stopped.", cells_run=executed)
            return RunResult("ok", last_count, cells_run=executed)
        finally:
            _end_run(busy_key)


def _notebook_doc_or_msgbox(ctx: Any, doc: Any) -> NotebookDocState | None:
    """Shared setup for Run All / Run From Here. Msgbox only for setup failures."""
    if doc is None:
        msgbox(ctx, "WriterAgent", _("Open a Writer document first."))
        return None
    if not is_writer(doc):
        msgbox(ctx, "WriterAgent", _("Notebook run is only supported in LibreOffice Writer."))
        return None
    state = load_registry(doc)
    if state is None or not state.code_cells:
        msgbox(ctx, "WriterAgent", _("This document has no imported notebook. File → Open a Jupyter notebook (.ipynb) first."))
        return None
    return state


def run_all_for_doc(ctx: Any, doc: Any) -> RunResult | None:
    """Menu/toolbar: execute every code cell in registry order."""
    if _notebook_doc_or_msgbox(ctx, doc) is None:
        return None
    return run_cells(ctx, doc, start_index=0)


def _doc_from_frame(ctx: Any | None = None, frame: Any | None = None) -> tuple[Any, Any]:
    resolved = ctx if ctx is not None else get_ctx()
    doc = None
    if frame is not None:
        ctrl = frame.getController()
        if ctrl is not None:
            doc = ctrl.getModel()
    if doc is None:
        doc = get_active_document(resolved)
    return resolved, doc


def run_all_from_menu(ctx: Any | None = None, frame: Any | None = None) -> None:
    resolved, doc = _doc_from_frame(ctx, frame)
    run_all_for_doc(resolved, doc)


def run_from_here_from_menu(ctx: Any | None = None, frame: Any | None = None) -> None:
    """Menu/toolbar: execute from the code cell at or after the selection."""
    resolved, doc = _doc_from_frame(ctx, frame)
    with form_lookup.control_lookup_scope(doc):
        state = _notebook_doc_or_msgbox(resolved, doc)
        if state is None:
            return
        run_cells(resolved, doc, start_index=find_run_from_here_index(doc, state))


def stop_from_menu(ctx: Any | None = None, frame: Any | None = None) -> None:
    request_stop()
