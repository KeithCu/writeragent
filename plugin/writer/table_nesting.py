# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Nested-table discovery, mutation guards, host-cell paragraph read/write helpers, and the
empty paragraph that keeps an added table apart from the table next to it.

Host-cell contract: read and write use the same definition — the cell's direct
paragraph children only. Tracked deletions are hidden on read
(get_string_without_tracked_deletions), and frame text is not host text because
the write cannot clear it. Nested tables are still discovered through frame
portions. Callers run on the UI thread: the read helper is @main_thread_only.
"""
from typing import Any, Iterator, final

from com.sun.star.style.BreakType import NONE as BREAK_NONE

from plugin.doc.text_helpers import (
    FAILED,
    DeletionState,
    get_string_without_tracked_deletions,
    held_redlines,
    is_text_table,
    iter_elements,
    iter_portions,
    redline_endpoints,
)
from plugin.framework.errors import ToolExecutionError, uno_read
from plugin.framework.uno_context import create_property_value, supports_service
from . import record_changes
from .range_copy import table_is_struck


def table_parent_text(table: Any) -> Any:
    """Containing XText via the top-left cell's ``ParentText``.

    ``getAnchor().getText()`` is None for a text table: the table ``SwXTextRange`` constructor
    calls ``SetPositions``, whose ``InvalidateImpl`` clears ``m_pTableOrSectionFormat``, so
    ``SwXTextRange::getText`` (``sw/source/core/unocore/unoobj2.cxx``) skips
    ``sw::CreateParentXText`` and returns an empty reference.
    """
    return uno_read(lambda: table.getCellByPosition(0, 0).getPropertyValue("ParentText"), None)


@final
class TablesKeptApart:
    """Put an empty paragraph between each table the ``with`` block adds and a table directly next to it.

    Two tables with no paragraph between them become one table when a .docx file is opened.
    Wrap the whole write, because style and host-paragraph restores match paragraphs to the
    content's blocks by position. *content* is the HTML being written; content without a
    <table> needs no check, and None means the block always adds a table.
    """

    def __init__(self, model: Any, content: str | None = None) -> None:
        self._model = model
        self._check = content is None or "<table" in content.lower()
        self._before: dict[str, Any] = {}

    def _tables(self) -> dict[str, Any]:
        tables = self._model.getTextTables()
        return {name: tables.getByName(name) for name in tables.getElementNames()}

    def __enter__(self) -> None:
        if self._check:
            self._before = self._tables()

    def __exit__(self, exc_type: Any, _exc: Any, _tb: Any) -> None:
        if exc_type is not None or not self._check:
            return
        # Compare the objects: a replace can give a new table the name of the one it replaced.
        added = [table for name, table in self._tables().items() if table != self._before.get(name)]
        recording = record_changes.is_recording_changes(self._model)
        seen: list[Any] = []
        for table in added:
            if table in seen:
                continue
            text = table_parent_text(table)
            elements = list(iter_elements(text.createEnumeration()))
            # Last pair first, so the element after *el* is a paragraph when a pair is separated.
            for prev, el in reversed(list(zip(elements, elements[1:]))):
                if is_text_table(prev) and is_text_table(el) and (prev in added or el in added):
                    self._separate(text, el, recording=recording, old=None if prev in added else prev)
            seen.extend(el for el in elements if is_text_table(el))

    def _separate(self, text: Any, table: Any, *, recording: bool, old: Any | None) -> None:
        """Insert an empty paragraph before *table*; *old* is the table before it, or None when that one is new too.

        LibreOffice records or splits the change here from the last cell of the table before
        (``DocumentContentOperationsManager::AppendTextNode``,
        sw/source/core/doc/DocumentContentOperationsManager.cxx), so an old table needs care:

        - One that is struck: a paragraph would split a deletion that runs across the old table, and
          would be left over once the deletion is accepted, so the two tables stay touching. If the
          deletion is rejected and the new table is kept, a .docx file merges them.
        - One that has no pending change: recording would change its last row in ways Undo cannot
          restore (``GetAllValidRanges``, sw/source/core/doc/docredln.cxx), and Reject could delete
          the row. The paragraph goes in unrecorded, then it and *table* are marked as one insertion.
        - One that the same author has pending: a recorded paragraph folds into that insertion.
        - One that is pending otherwise: any paragraph would split that insertion, and Reject would
          leave part of the table behind, so the two tables stay touching.
        """
        mark: str | None = None
        if old is not None:
            if table_is_struck(self._model, old, DeletionState()):
                return
            before = own = None
            for rl in held_redlines(self._model.getRedlines()):
                kind = rl.getPropertyValue("RedlineType")
                if kind not in ("Insert", "Delete"):
                    continue
                start, end = redline_endpoints(rl)
                if kind == "Delete":
                    # Inserting *table* splits a deletion that runs across the old table, right here.
                    if end == table:
                        return
                elif end == table:
                    before = rl.getPropertyValue("RedlineAuthor")
                elif start == table:
                    own = rl.getPropertyValue("RedlineAuthor")
            if before is not None and not (recording and own == before):
                return
            if before is None:
                # None when nothing was recorded, or when an earlier insertion runs across the table.
                mark = own
        with record_changes.record_changes(self._model, recording and mark is None):
            # Created inline: a held SwXParagraph breaks later enumeration (SwXParagraph::attachToText).
            text.insertTextContentBefore(self._model.createInstance("com.sun.star.text.Paragraph"), table)
        if mark is None:
            return
        elements = list(iter_elements(text.createEnumeration()))
        at = elements.index(table)
        cursor = text.createTextCursorByRange(elements[at - 1].getStart())
        cursor.gotoRange(elements[at + 1].getStart(), True)
        # Without an author, makeRedline credits the first author in the document
        # (SwUnoCursorHelper::makeRedline, sw/source/core/unocore/unocrsrhelper.cxx).
        cursor.makeRedline("Insert", (create_property_value("RedlineAuthor", mark),))


def ensure_beginning_paragraph(doc: Any, section: Any | None = None) -> bool:
    """Insert an empty paragraph before a leading body table or *section*; True when one was inserted.

    *section* is the index or protected section the body starts with, if any
    (``edge_blocking_section``). ``SwXTextCursor::gotoStart``
    (``sw/source/core/unocore/unoobj.cxx``) steps past leading tables and enters a leading
    section, so inserting at ``gotoStart`` lands after the table or inside the section.
    ``SwXText::insertTextContentBefore`` (``sw/source/core/unocore/unotext.cxx``) opens an empty
    paragraph before *section*, or before a leading table (before its outermost leading
    ``TextSection``, so a leading protected section is never entered). A ``PageDescName`` (with its
    ``PageNumberOffset``) or ``BreakType`` set directly on the old first element moves onto that
    paragraph (matching ``SplitNode`` when pressing Enter before it, so it is not pushed to a later page).
    Nothing is added while recording: ``AppendTextNode`` on the body start node is unrecorded and
    Reject All would leave an extra empty paragraph behind. Call inside an undo step so rollback
    and Ctrl+Z remove the paragraph and restore the page properties.
    """
    if record_changes.is_recording_changes(doc):
        return False
    text = doc.getText()
    first = next(iter_elements(text.createEnumeration()), None)
    if first is None or (section is None and not is_text_table(first)):
        return False
    page_style = uno_read(lambda: first.getPropertyValue("PageDescName"), None)
    page_number = uno_read(lambda: first.getPropertyValue("PageNumberOffset"), None)
    break_type = uno_read(lambda: first.getPropertyValue("BreakType"), BREAK_NONE)
    anchor: Any = section
    if not is_text_table(first):
        # A break or page style from the paragraph style belongs to that paragraph and stays there.
        if first.getPropertyState("PageDescName").value != "DIRECT_VALUE":
            page_style = None
        if first.getPropertyState("BreakType").value != "DIRECT_VALUE":
            break_type = BREAK_NONE
    else:
        anchor = first
        sec = uno_read(lambda: first.getPropertyValue("TextSection"), None)
        while sec is not None:
            anchor = sec
            sec = uno_read(lambda: anchor.getParentSection(), None)
    has_break = break_type is not None and break_type != BREAK_NONE
    # Clear the old first element before inserting: undo runs in reverse, and LibreOffice keeps the
    # wrong page layout if it gets its page style back while the new paragraph is still in front of it.
    if page_style:
        first.setPropertyValue("PageDescName", "")
    if has_break:
        first.setPropertyValue("BreakType", BREAK_NONE)
    # Created inline: a held SwXParagraph breaks later enumeration (SwXParagraph::attachToText).
    text.insertTextContentBefore(doc.createInstance("com.sun.star.text.Paragraph"), anchor)
    if page_style or has_break:
        cursor = text.createTextCursor()
        cursor.gotoStart(False)
        if has_break:
            cursor.setPropertyValue("BreakType", break_type)
        if page_style:
            cursor.setPropertyValue("PageDescName", page_style)
            if page_number is not None:
                cursor.setPropertyValue("PageNumberOffset", page_number)
    return True


def _container_xtext(obj: Any) -> Any | None:
    """Inner XText of an as-character TextFrame, else None.

    A table inside a frame still lives in the host cell — setString on the
    cell would destroy it — so discovery walks into the frame. A TextSection
    is a range of the same XText, not a separate one, so it is not a container.
    """
    if not supports_service(obj, "com.sun.star.text.TextFrame"):
        return None
    return uno_read(lambda: obj.getText(), None)


# Each walk wraps createEnumeration in uno_read so a plain fake or covered cell,
# which cannot enumerate, yields nothing; a disposed document still raises.
def _iter_text_frames_in_para(para: Any) -> Iterator[Any]:
    """As-character TextFrames in *para* (portion property ``TextFrame``).

    Probed: a frame in a cell is not an XEnumeration sibling — the cell enum
    is only Paragraph; the frame hangs off a portion.
    """
    for portion, _kind in iter_portions(uno_read(lambda: para.createEnumeration(), None)):
        if portion is None:
            continue
        frame = uno_read(lambda: portion.getPropertyValue("TextFrame"), None)
        if frame is not None:
            yield frame


def _iter_nested_tables(xtext: Any, *, into_containers: bool = True) -> Iterator[Any]:
    """Yield TextTables in *xtext*, following frame containers when asked.

    When *into_containers* is true (cell / body), follow TextFrame siblings and
    as-character TextFrame portions. Once inside a container, leave it false so
    the frame's own portions do not re-enter the same frame (UNO hands back a
    new proxy each time).
    """
    for element in iter_elements(uno_read(lambda: xtext.createEnumeration(), None)):
        if is_text_table(element):
            yield element
            continue
        if not into_containers:
            continue
        inner = _container_xtext(element)
        if inner is not None:
            yield from _iter_nested_tables(inner, into_containers=False)
            continue
        for frame in _iter_text_frames_in_para(element):
            nested = _container_xtext(frame)
            if nested is not None:
                yield from _iter_nested_tables(nested, into_containers=False)


def host_paragraphs(cell: Any) -> Iterator[Any]:
    """Direct paragraph children of a host cell (frame text is a different XText)."""
    for element in iter_elements(uno_read(lambda: cell.createEnumeration(), None)):
        if supports_service(element, "com.sun.star.text.Paragraph"):
            yield element


def cell_hosted_table_names(cell: Any) -> list[str]:
    """Names of TextTables hosted in *cell* (direct, or inside a frame in the cell).

    Writer nests a TextTable as a sibling of the cell's paragraphs — not via
    anchors or geometry. Empty if the cell cannot be enumerated (plain fakes,
    covered/merged cells). Used by set/delete guards so they scan one cell,
    not the whole document.
    """
    names: list[str] = []
    for table in _iter_nested_tables(cell):
        nested_name = uno_read(lambda: str(table.getName() or ""), "")
        if nested_name:
            names.append(nested_name)
    return names


def raise_if_range_hosts_nested_table(text_range: Any) -> None:
    """Refuse a rewrite that would setString a host cell (wipes nested tables)."""

    def host_text() -> Any:
        text_obj = text_range.getText()
        cur = text_obj.createTextCursorByRange(text_range.getStart())
        return FAILED if cur.getPropertyValue("TextTable") is None else text_obj

    text_obj = uno_read(host_text, FAILED)
    hosted = [] if text_obj is FAILED else cell_hosted_table_names(text_obj)
    if not hosted:
        return

    raise ToolExecutionError(
        "This range is in a table cell that contains nested table(s) %s. "
        "Use table_set_cell for the host cell's own paragraphs, or "
        "edit those tables by name."
        % ", ".join(hosted),
        code="NESTED_TABLE_IN_CELL",
    )


def cell_plain_siblings(cell: Any, state: DeletionState) -> str:
    """Host-cell paragraph text; pending tracked deletions stay hidden."""
    parts = [get_string_without_tracked_deletions(para, state) for para in host_paragraphs(cell)]
    return "\n".join(part for part in parts if part)


def set_host_paragraphs(cell: Any, text: str) -> None:
    """Rewrite the cell's own paragraph siblings; leave tables and frames.

    Direct paragraphs only — frame text is a different XText and is not host
    text, so it is neither read nor written. Blank paragraphs are dropped on
    read, so they are not preserved. No paragraphs: insert at getStart() so a
    caption lands before a table that table_insert placed at getEnd().
    """
    paras = list(host_paragraphs(cell))
    if not paras:
        cell.insertString(cell.getStart(), text, False)
        return
    paras[0].setString(text)
    for extra in paras[1:]:
        extra.setString("")
