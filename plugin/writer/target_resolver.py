from __future__ import annotations

import itertools
from typing import TYPE_CHECKING, Any

from plugin.doc.text_helpers import (
    clone_text_range,
    cursor_spanning_range,
    iter_elements,
    live_insert_range,
    live_selection_range,
)
from plugin.framework.errors import ToolExecutionError, make_tool_error, reraise_if_disposed, uno_read
from plugin.framework.uno_context import supports_service
from plugin.writer import replace_refusals, search_find, search_miss, search_normalize
from plugin.doc.compound_undo import next_agent_edit_undo_title
from plugin.writer.recorded_edit import commit_recorded_mutation, edit_is_recorded
from plugin.writer.edit_locks import edge_blocking_section, open_edge_paragraph
from plugin.writer.table_protection import edit_lock

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping
    from plugin.framework.tool import ToolContext


def covering_cursors(text: Any) -> Iterator[Any]:
    """Cursors that cover leading tables and the rest of *text*.

    ``SwXTextCursor::gotoStart`` (``sw/source/core/unocore/unoobj.cxx``) steps past leading
    tables, so a cursor over the whole text leaves them out. A cell can itself start with a
    nested table; its cursor starts at its first paragraph because ``expand_to_full_paragraphs``
    cannot expand a range that begins inside another table. In a table cell
    (``com.sun.star.text.CellProperties``), ``SwXTextCursor::gotoEnd`` runs
    ``MoveSection(GoCurrSection, fnSectionEnd)`` (``unoobj.cxx:1118-1125``) rather than
    ``GoInDoc``, so a cell starting with a text section stops at that section's end; moving to
    the cell's last paragraph before ``gotoEnd(True)`` leaves any leading section and still
    covers trailing tables. Later tables lie inside the last cursor.
    """
    elems = iter_elements(text.createEnumeration())
    for el in elems:
        if not el.supportsService("com.sun.star.text.TextTable"):
            cursor = cursor_spanning_range(el)
            if supports_service(text, "com.sun.star.text.CellProperties"):
                last_para = el
                for tail in elems:
                    if not tail.supportsService("com.sun.star.text.TextTable"):
                        last_para = tail
                if last_para is not el:
                    cursor.gotoRange(last_para.getEnd(), True)
            cursor.gotoEnd(True)
            yield cursor
            return
        for name in el.getCellNames():
            yield from covering_cursors(el.getCellByName(name))


def leading_tables(text: Any) -> list[Any]:
    """Return leading top-level ``TextTable`` elements at the start of *text*'s enumeration.

    These are the tables whose cells ``covering_cursors`` covers instead of the table element.
    Tables inside a section are included.
    """
    return list(
        itertools.takewhile(
            lambda el: el.supportsService("com.sun.star.text.TextTable"),
            iter_elements(text.createEnumeration()),
        )
    )


def will_open_edge_paragraph(doc: Any, target: str, *, review: bool | None = None) -> bool:
    """True when an insert at *target* will open a new paragraph (unrecorded).

    Matches ``open_edge_paragraph`` so pre-write protection checks are skipped only when the
    insert will land outside the leading table, index or protected section.
    """
    if target not in ("beginning", "end") or edit_is_recorded(doc, review=review):
        return False
    if target == "beginning" and leading_tables(doc.getText()):
        return True
    return edge_blocking_section(doc, target) is not None


def _span_cursor(rng: Any, fail: str) -> Any:
    try:
        return cursor_spanning_range(rng)
    except Exception as e:
        reraise_if_disposed(e)
        raise ValueError(fail % e)


def _pinned_range(ctx: ToolContext) -> Any | None:
    pin = ctx.selection_pin
    if pin is not None and pin.range is not None and pin.applies_to(ctx.doc):
        return pin.range
    return None


def request_selection_range(ctx: ToolContext) -> Any | None:
    """Range a Writer tool acts on for target='selection' or insert-at-caret.

    That is ``ctx.selection_pin.range`` when the pin is set for ``ctx.doc``, else
    ``live_selection_range`` of the document's controller.
    """
    pinned = _pinned_range(ctx)
    if pinned is not None:
        return pinned
    controller = uno_read(lambda: ctx.doc.getCurrentController(), None)
    return live_selection_range(controller)


def request_insert_range(ctx: ToolContext) -> tuple[Any | None, bool]:
    """(range, after_object) to insert at: the pinned selection, else live_insert_range."""
    pinned = _pinned_range(ctx)
    if pinned is not None:
        return pinned, False
    return live_insert_range(uno_read(lambda: ctx.doc.getCurrentController(), None))


def require_selection_range(ctx: ToolContext) -> Any:
    """request_selection_range(ctx), or ToolExecutionError when the view has no caret."""
    rng = request_selection_range(ctx)
    if rng is None:
        raise ToolExecutionError("No text cursor is available in the document view; nothing was changed.")
    return rng


def update_selection_pin(ctx: ToolContext, text_range: Any) -> None:
    """Move the turn's pinned Writer selection to *text_range* when a pin exists for ctx.doc."""
    pin = ctx.selection_pin
    if pin is not None and text_range is not None and pin.applies_to(ctx.doc):
        pin.range = clone_text_range(text_range)


def resolve_target_cursor(
    ctx: ToolContext,
    target: str,
    old_content: str | None,
    *,
    case_sensitive: bool | None = None,
) -> Any:
    """
    Resolves the `target` ("beginning", "end", "selection", "search")
    and returns a valid TextCursor pointing to the desired location.

    If `target` == "search", it finds the text matching `old_content`
    and returns a TextCursor spanning that match. If not found, raises ValueError.

    Returns:
        com.sun.star.text.XTextCursor positioned or spanning the target area.
    """
    doc = ctx.doc

    if target in ("end", "beginning", "full_document"):
        cursor = doc.getText().createTextCursor()
        if target == "end":
            cursor.gotoEnd(False)
        elif target == "beginning":
            cursor.gotoStart(False)
        elif target == "full_document":
            cursor.gotoStart(False)
            cursor.gotoEnd(True)
        return cursor
    if target == "selection":
        # Resolve the pinned Send-time range (sidebar) or the live selection/caret (MCP);
        # NEVER fall back to document end (a gotoEnd fallback would append edits at the very
        # end and still report ok). Only when unavailable do we raise a clear error, so a
        # headless MCP client that never set a selection is told to use set_selection / target='search'.
        rng = request_selection_range(ctx)
        if rng is None:
            raise ValueError(
                "Could not resolve the current selection. Select text first, or use "
                "target='search' with old_content, or call set_selection.")
        # Build the cursor in the SELECTION's own text object: a selection inside a table cell or
        # text frame is a different XText, and gotoRange on a body cursor raises a raw UNO
        # RuntimeException that escapes callers expecting ValueError. Same pattern as the search
        # branch below.
        return _span_cursor(
            rng,
            "Could not span the current selection (%s). Use target='search' "
            "with old_content, or call set_selection.",
        )

    if target != "search":
        raise ValueError(f"Unknown target {target!r}; use end, selection, beginning, full_document or search.")

    search_string = search_normalize.prepare_old_content(old_content)
    if not search_string:
        raise ValueError("old_content is empty after normalization.")

    found = search_find.find_first_range(doc, search_string, case_sensitive=case_sensitive)

    if found is None:
        raise ValueError(
            search_miss.build_search_not_found_response(
                doc, search_string, refuse_oversized=True, case_sensitive=case_sensitive
            )["message"]
        )

    # Build the cursor in the MATCH's own text object, not the body: a match inside a table cell
    # or text frame is a different XText, and gotoRange across text objects raises (see
    # `_parked_cursor` in html_import.py). createTextCursorByRange on found.getText() keeps the
    # cursor in-scope.
    return _span_cursor(
        found,
        "Could not span the search match (%s). Use a shorter, unique substring.",
    )


def insert_at_target(
    ctx: ToolContext,
    kwargs: Mapping[str, Any],
    insert: Callable[[Any], dict[str, Any] | None],
    *,
    what: str,
    replace_match: bool = True,
    undo_title: str | None = None,
    code: str = "TOOL_EXECUTION_ERROR",
    block: bool = False,
) -> tuple[dict[str, Any] | None, bool]:
    """Resolve `target` / `old_content` / `case_sensitive` from kwargs (the triple
    `target_params` declares), then run one undo step that deletes the search match
    (when replace_match is True and target == "search") and calls insert(cursor).

    insert receives the resolved cursor: collapsed at the insert point when the match was
    deleted untracked, or still spanning the struck match when the deletion was recorded;
    in both cases content attaches at the cursor's start. Pass block=True when insert adds a
    block beside the cursor's paragraph (an index), so a paragraph opened for it at an edge of
    the body is removed again. insert returns None on success or
    an error dict to abort (the step is
    rolled back and that dict is returned unchanged). Returns ``(None, recorded)`` on
    success (where *recorded* is ``run_in_review_session``'s recording flag), else
    ``(error, False)``: the resolver's message for a bad target or a search
    miss; the protection lock (PROTECTED_SECTION, LINKED_SECTION, CELLS_PROTECTED) when the
    target is inside protected content (except an unrecorded ``beginning`` or ``end``, which opens
    a paragraph outside an index or protected section there); ``MATCH_CROSSES_DELETION`` or ``MATCH_IN_PENDING_INSERTION``
    (unrecorded replace), or ``MATCH_CROSSES_FORMAT_CHANGE`` (recorded or unrecorded replace);
    UNDO_UNAVAILABLE
    (``undo_unavailable_message``); or `code` (the raised ToolExecutionError's own code when it has one) with "Failed to insert {what}; the change
    was rolled back (cause)." when insert raises (or, when the change was not undone, the
    owner's ``RollbackFailedError`` payload). undo_title defaults to
    next_agent_edit_undo_title(). The step runs inside an agent review session, so what
    LibreOffice records of the match deletion and the insert is one tagged change in
    Record/Wait.
    """
    target = kwargs.get("target", "selection")
    try:
        cursor = resolve_target_cursor(
            ctx,
            target,
            kwargs.get("old_content"),
            case_sensitive=kwargs.get("case_sensitive"),
        )
    except search_find.MatchOnlyInIndex as exc:
        return make_tool_error(str(exc), code="DOCUMENT_INDEX"), False
    except ValueError as ve:
        return make_tool_error(str(ve)), False
    if not will_open_edge_paragraph(ctx.doc, target) and (lock := edit_lock(ctx.doc, cursor)) is not None:
        return lock.error(), False
    delete_match = replace_match and target == "search"
    if delete_match:
        recorded = edit_is_recorded(ctx.doc)
        refused, _own = replace_refusals.replace_refusal(ctx.doc, cursor, recorded=recorded)
        if refused is not None:
            return refused, False

    def mutate() -> dict[str, Any] | None:
        if delete_match:
            # Deleting the search match inside the undo bracket ensures the matched text is
            # restored on rollback if the subsequent insert fails. Otherwise, a failed insert
            # would leave the document with missing text.
            cursor.setString("")
        insert_cursor = cursor
        opened = open_edge_paragraph(ctx.doc, target)
        if opened:
            insert_cursor = resolve_target_cursor(ctx, target, None)
        # Upstream LibreOffice SwXText::insertTextContent (sw/source/core/unocore/unotext.cxx)
        # attaches content with bAbsorb=False at xRange->getStart(). When the match is deleted
        # untracked, the cursor is collapsed at the insert point; when the deletion is recorded
        # (or replace_match is False), the cursor still spans the match and the new content
        # attaches at its start.
        error = insert(insert_cursor)
        if error is None and block and opened:
            # The cursor still stands in the opened paragraph, which the block left empty.
            next(iter_elements(insert_cursor.createEnumeration())).dispose()
        return error

    err, recording = commit_recorded_mutation(
        ctx.doc,
        ctx.ctx,
        undo_title or next_agent_edit_undo_title(),
        mutate,
        f"the insert of {what}",
        f"Failed to insert {what}; the change was rolled back",
        code=code,
    )
    return err, err is None and recording
