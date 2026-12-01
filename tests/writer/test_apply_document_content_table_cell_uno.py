# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# apply_content(target='search') editing text inside a table cell. replace_preserving_format
# builds its cursor on the matched range's own XText (target_range.getText(), the cell); a
# cursor on the body text (model.getText()) raises the UNO RuntimeException "End of content
# node doesn't have the proper start node" and leaves the cell uneditable.
import uno  # noqa: F401

from plugin.testing_runner import native_test
from plugin.writer.apply_document_content import ApplyDocumentContent
from plugin.tests.testing_utils import (
    TestingFactory,
    with_native_doc,
)
from tests.writer.doc_builders import (
    accept_all_changes,
    insert_named_table,
    reject_all_changes,
)
from tests.writer.roundtrip import roundtrip


@native_test
@with_native_doc("writer")
@roundtrip
def test_apply_document_content_edits_table_cell_uno(ctx, doc):
    """Editing a cell's text via target='search' works; a cursor on the body XText instead of
    the cell's XText would raise RuntimeException."""
    text = doc.getText()
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(3, 2)
    text.insertTextContent(text.createTextCursor(), tbl, False)
    tbl.getCellByName("A2").setString("MinerU")

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    # plain-text content -> format-preserving path (where the bug lived).
    res = ApplyDocumentContent().execute(
        tool_ctx, content=["MinerU-EDIT"], old_content="MinerU", target="search"
    )
    assert res.get("status") == "ok", f"expected to edit the cell; got {res}"
    assert "MinerU-EDIT" in tbl.getCellByName("A2").getString()


@native_test
@with_native_doc("writer")
@roundtrip
def test_apply_document_content_refuses_host_cell_with_nested_table_uno(ctx, doc):
    """Rewriting a host cell via apply_content would wipe the nested table."""
    text = doc.getText()
    outer = doc.createInstance("com.sun.star.text.TextTable")
    outer.initialize(2, 2)
    text.insertTextContent(text.getEnd(), outer, False)
    host = outer.getCellByName("B2")
    host.setString("HOST_CAPTION")
    nested = doc.createInstance("com.sun.star.text.TextTable")
    nested.initialize(1, 1)
    host.insertTextContent(host.getEnd(), nested, False)
    nested.setName("ApplyNested")
    nested.getCellByName("A1").setString("KEEP_INNER")

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    res = ApplyDocumentContent().execute(
        tool_ctx, content=["WIPED"], old_content="HOST_CAPTION", target="search"
    )
    assert res.get("status") == "error", res
    assert "table_set_cell" in (res.get("message") or ""), res
    assert doc.getTextTables().hasByName("ApplyNested")
    assert nested.getCellByName("A1").getString() == "KEEP_INNER"


@native_test
@with_native_doc("writer")
@roundtrip
def test_empty_one_cell_leaves_the_table_uno(ctx, doc):
    """Clearing one cell while a sibling still has text is a text edit, not a table delete."""
    table = insert_named_table(doc, "Fee", 2, 2, {"A1": "Custas", "B1": "Honorarios"})
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    res = ApplyDocumentContent().execute(
        tool_ctx, content=[""], old_content="Custas", target="search"
    )
    assert res.get("status") == "ok", res
    assert "table_deleted" not in res
    assert "table_still_present" not in res
    assert doc.getTextTables().hasByName("Fee")
    assert table.getCellByName("A1").getString().strip() == ""
    assert "Honorarios" in table.getCellByName("B1").getString()


@native_test
@with_native_doc("writer")
@roundtrip
def test_empty_replacement_of_the_last_text_deletes_the_table_uno(ctx, doc):
    """Blanking the table's only text deletes the table instead of leaving an empty shell and reporting success."""
    text = doc.getText()
    insert_named_table(doc, "Fee", 2, 2, {"A1": "ONLY_FEE"})
    text.insertString(text.getEnd(), "KEEP_OUTSIDE", False)
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    res = ApplyDocumentContent().execute(
        tool_ctx, content=[""], old_content="ONLY_FEE", target="search"
    )
    assert res.get("status") == "ok", res
    assert res.get("table_deleted") == "Fee", res
    assert doc.getTextTables().hasByName("Fee") is False
    assert "KEEP_OUTSIDE" in text.getString()
    assert "ONLY_FEE" not in text.getString()


@native_test
@with_native_doc("writer")
@roundtrip
def test_substring_clear_inside_a_cell_keeps_the_table_uno(ctx, doc):
    """Deleting part of a cell is not deleting the table, even when the other cells are empty."""
    table = insert_named_table(doc, "Fee", 1, 1, {"A1": "Custas processuais"})
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    res = ApplyDocumentContent().execute(
        tool_ctx, content=[""], old_content="Custas", target="search"
    )
    assert res.get("status") == "ok", res
    assert "table_deleted" not in res
    assert doc.getTextTables().hasByName("Fee")
    leftover = table.getCellByName("A1").getString()
    assert "processuais" in leftover
    assert "Custas" not in leftover


@native_test
@with_native_doc("writer")
@roundtrip
def test_emptying_an_inner_table_deletes_only_the_inner_table_uno(ctx, doc):
    """The inner table's last text deletes that table. The outer table and its other cell stay."""
    outer = insert_named_table(doc, "Outer", 2, 2, {"A1": "KEEP_HOST"})
    host = outer.getCellByName("B2")
    inner = doc.createInstance("com.sun.star.text.TextTable")
    inner.initialize(1, 1)
    host.insertTextContent(host.getEnd(), inner, False)
    inner.setName("Inner")
    inner.getCellByName("A1").setString("INNER_ONLY")
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    res = ApplyDocumentContent().execute(
        tool_ctx, content=[""], old_content="INNER_ONLY", target="search"
    )
    assert res.get("status") == "ok", res
    assert res.get("table_deleted") == "Inner", res
    assert doc.getTextTables().hasByName("Inner") is False
    assert doc.getTextTables().hasByName("Outer")
    assert "KEEP_HOST" in outer.getCellByName("A1").getString()


@native_test
@with_native_doc("writer")
@roundtrip
def test_emptied_table_stays_until_review_accept_uno(ctx, doc):
    """Under review the delete is a tracked change. removeTextContent would drop the table with no redline."""
    from plugin.framework.config import get_config, save

    insert_named_table(doc, "Fee", 2, 2, {"A1": "ONLY_FEE"})
    before = doc.getRedlines().getCount()
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    flag = "doc.agent_edit_review_mode"
    prev = get_config(flag)
    save({flag: "record"})
    try:
        res = ApplyDocumentContent().execute(
            tool_ctx, content=[""], old_content="ONLY_FEE", target="search"
        )
        assert res.get("status") == "ok", res
        assert res.get("table_deleted") == "Fee", res
        assert res.get("pending_review") is True, res
        assert doc.getTextTables().hasByName("Fee"), "the table stays until the user accepts"
        assert doc.getRedlines().getCount() > before
        accept_all_changes(doc, ctx)
        assert doc.getTextTables().hasByName("Fee") is False
    finally:
        save({flag: prev})


@native_test
@with_native_doc("writer")
@roundtrip
def test_emptied_table_user_recording_with_review_off_reports_tracked_uno(ctx, doc):
    """In Off mode while the user records, emptying a table reports tracked/pending_review via the session delta."""
    from plugin.framework.config import get_config, save

    insert_named_table(doc, "Fee", 2, 2, {"A1": "ONLY_FEE"})
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    before = doc.getRedlines().getCount()
    flag = "doc.agent_edit_review_mode"
    prev = get_config(flag)
    save({flag: "off"})
    doc.setPropertyValue("RecordChanges", True)
    try:
        res = ApplyDocumentContent().execute(
            tool_ctx, content=[""], old_content="ONLY_FEE", target="search"
        )
        assert res.get("status") == "ok", res
        assert res.get("table_deleted") == "Fee", res
        assert res.get("tracked") is True, res
        assert res.get("pending_review") is True, res
        assert "review_mode" not in res, res
        assert doc.getTextTables().hasByName("Fee"), "the table stays until the user accepts"
        assert doc.getRedlines().getCount() > before
        accept_all_changes(doc, ctx)
        assert doc.getTextTables().hasByName("Fee") is False
    finally:
        doc.setPropertyValue("RecordChanges", False)
        save({flag: prev})


@native_test
@with_native_doc("writer")
@roundtrip
def test_rejecting_the_emptied_table_restores_it_uno(ctx, doc):
    """Rejecting the tracked delete puts the table and its text back."""
    from plugin.framework.config import get_config, save

    insert_named_table(doc, "Fee", 2, 2, {"A1": "ONLY_FEE"})
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    flag = "doc.agent_edit_review_mode"
    prev = get_config(flag)
    save({flag: "record"})
    try:
        res = ApplyDocumentContent().execute(
            tool_ctx, content=[""], old_content="ONLY_FEE", target="search"
        )
        assert res.get("status") == "ok" and res.get("pending_review") is True, res
        reject_all_changes(doc, ctx)
        assert doc.getTextTables().hasByName("Fee")
        assert "ONLY_FEE" in doc.getTextTables().getByName("Fee").getCellByName("A1").getString()
    finally:
        save({flag: prev})


def _apply_clear(ctx, doc, old_content, **kwargs):
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    return ApplyDocumentContent().execute(
        tool_ctx, content=[""], old_content=old_content, target="search", **kwargs
    )


@native_test
@with_native_doc("writer")
@roundtrip
def test_all_matches_of_every_remaining_cell_deletes_the_table_uno(ctx, doc):
    """all_matches repeats one string. When that string is every remaining cell, the table goes.

    Those matches must not also be cleared as text: that would be a second redline on a
    table the delete already removes.
    """
    insert_named_table(doc, "Fee", 1, 2, {"A1": "FEE", "B1": "FEE"})
    res = _apply_clear(ctx, doc, "FEE", all_matches=True)
    assert res.get("status") == "ok", res
    assert res.get("table_deleted") == "Fee", res
    assert doc.getTextTables().hasByName("Fee") is False
    assert "FEE" not in doc.getText().getString()


@native_test
@with_native_doc("writer")
@roundtrip
def test_all_matches_clears_body_text_and_deletes_the_table_uno(ctx, doc):
    """A body hit of the same string is a text edit. The table whose only text is that string is deleted."""
    text = doc.getText()
    text.insertString(text.getEnd(), "FEE", False)
    insert_named_table(doc, "Fee", 1, 1, {"A1": "FEE"})
    text.insertString(text.getEnd(), "KEEP_OUTSIDE", False)
    res = _apply_clear(ctx, doc, "FEE", all_matches=True)
    assert res.get("status") == "ok", res
    assert res.get("table_deleted") == "Fee", res
    assert res.get("replaced_count") == 1, res
    assert doc.getTextTables().hasByName("Fee") is False
    assert "KEEP_OUTSIDE" in text.getString()
    assert "FEE" not in text.getString()


@native_test
@with_native_doc("writer")
@roundtrip
def test_all_matches_deletes_every_table_whose_only_text_is_that_string_uno(ctx, doc):
    """Two tables, each with only that string, both go. table_deleted is the list of names."""
    insert_named_table(doc, "FeeA", 1, 1, {"A1": "FEE"})
    insert_named_table(doc, "FeeB", 1, 1, {"A1": "FEE"})
    res = _apply_clear(ctx, doc, "FEE", all_matches=True)
    assert res.get("status") == "ok", res
    assert sorted(res.get("table_deleted") or []) == ["FeeA", "FeeB"], res
    assert doc.getTextTables().hasByName("FeeA") is False
    assert doc.getTextTables().hasByName("FeeB") is False


@native_test
@with_native_doc("writer")
@roundtrip
def test_all_matches_keeps_the_table_when_one_cell_has_more_text_uno(ctx, doc):
    """One fully covered cell must not condemn a sibling that still has other text."""
    table = insert_named_table(doc, "Fee", 1, 2, {"A1": "FEE", "B1": "FEE extra"})
    res = _apply_clear(ctx, doc, "FEE", all_matches=True)
    assert res.get("status") == "ok", res
    assert "table_deleted" not in res
    assert doc.getTextTables().hasByName("Fee")
    assert "FEE" not in table.getCellByName("A1").getString()
    leftover = table.getCellByName("B1").getString()
    assert "extra" in leftover
    assert "FEE" not in leftover


@native_test
@with_native_doc("writer")
@roundtrip
def test_first_match_deletes_only_the_first_table_uno(ctx, doc):
    """The same last-text string in two tables: the default search deletes only the first."""
    insert_named_table(doc, "FeeA", 1, 1, {"A1": "FEE"})
    insert_named_table(doc, "FeeB", 1, 1, {"A1": "FEE"})
    res = _apply_clear(ctx, doc, "FEE")
    assert res.get("status") == "ok", res
    assert res.get("table_deleted") == "FeeA", res
    assert doc.getTextTables().hasByName("FeeA") is False
    assert doc.getTextTables().hasByName("FeeB")
    assert "FEE" in doc.getTextTables().getByName("FeeB").getCellByName("A1").getString()


@native_test
@with_native_doc("writer")
@roundtrip
def test_occurrence_deletes_only_the_second_table_uno(ctx, doc):
    """occurrence=1 is the second table, not both."""
    insert_named_table(doc, "FeeA", 1, 1, {"A1": "FEE"})
    insert_named_table(doc, "FeeB", 1, 1, {"A1": "FEE"})
    res = _apply_clear(ctx, doc, "FEE", occurrence=1)
    assert res.get("status") == "ok", res
    assert res.get("table_deleted") == "FeeB", res
    assert doc.getTextTables().hasByName("FeeB") is False
    assert doc.getTextTables().hasByName("FeeA")
    assert "FEE" in doc.getTextTables().getByName("FeeA").getCellByName("A1").getString()


@native_test
@with_native_doc("writer")
@roundtrip
def test_empty_host_caption_refuses_and_keeps_the_nested_table_uno(ctx, doc):
    """The caption is the outer table's only own text, and that cell hosts a nested table.

    The outer table must not be auto-deleted, and the text replace must still refuse:
    setString on the host cell would wipe the inner table.
    """
    outer = insert_named_table(doc, "Outer", 1, 1, {"A1": "HOST_CAPTION"})
    host = outer.getCellByName("A1")
    inner = doc.createInstance("com.sun.star.text.TextTable")
    inner.initialize(1, 1)
    host.insertTextContent(host.getEnd(), inner, False)
    inner.setName("Inner")
    inner.getCellByName("A1").setString("KEEP_INNER")
    res = _apply_clear(ctx, doc, "HOST_CAPTION")
    assert res.get("status") == "error", res
    assert "table_set_cell" in (res.get("message") or ""), res
    assert "table_deleted" not in res
    assert doc.getTextTables().hasByName("Outer")
    assert doc.getTextTables().hasByName("Inner")
    assert "HOST_CAPTION" in host.getString()
    assert inner.getCellByName("A1").getString() == "KEEP_INNER"


@native_test
@with_native_doc("writer")
@roundtrip
def test_empty_replacement_of_a_merged_banner_deletes_the_table_uno(ctx, doc):
    """A merged A1:B1 is one cell. Covered names are absent from getCellNames; the banner is the last text."""
    table = insert_named_table(doc, "Fee", 2, 2, {"A1": "BANNER"})
    cursor = table.createCursorByCellName("A1")
    cursor.gotoCellByName("B1", True)
    cursor.mergeRange()
    res = _apply_clear(ctx, doc, "BANNER")
    assert res.get("status") == "ok", res
    assert res.get("table_deleted") == "Fee", res
    assert doc.getTextTables().hasByName("Fee") is False


def _cell_with_two_paragraphs(cell, first, second):
    """Two paragraphs in one cell. setString cannot make the break."""
    cell.setString(first)
    cursor = cell.createTextCursor()
    cursor.gotoEnd(False)
    cell.insertControlCharacter(cursor, 0, False)  # PARAGRAPH_BREAK
    cell.insertString(cell.getEnd(), second, False)


@native_test
@with_native_doc("writer")
@roundtrip
def test_clearing_the_first_paragraph_of_a_cell_keeps_the_table_uno(ctx, doc):
    """A match of one paragraph is not the cell's whole text, so the table stays."""
    table = insert_named_table(doc, "Fee", 1, 1, {})
    cell = table.getCellByName("A1")
    _cell_with_two_paragraphs(cell, "Line1", "Line2")
    res = _apply_clear(ctx, doc, "Line1")
    assert res.get("status") == "ok", res
    assert "table_deleted" not in res
    assert doc.getTextTables().hasByName("Fee")
    leftover = cell.getString()
    assert "Line2" in leftover
    assert "Line1" not in leftover


@native_test
@with_native_doc("writer")
@roundtrip
def test_empty_replacement_of_a_two_paragraph_cell_deletes_the_table_uno(ctx, doc):
    """The cell's own getString is the last text. Search must agree with that string or the shell stays."""
    table = insert_named_table(doc, "Fee", 1, 1, {})
    cell = table.getCellByName("A1")
    _cell_with_two_paragraphs(cell, "Line1", "Line2")
    full = cell.getString().strip()
    assert "Line1" in full and "Line2" in full
    res = _apply_clear(ctx, doc, full)
    assert res.get("status") == "ok", res
    assert res.get("table_deleted") == "Fee", res
    assert doc.getTextTables().hasByName("Fee") is False


@native_test
@with_native_doc("writer")
@roundtrip
def test_apply_document_content_table_position_after_uno(ctx, doc):
    """Tip: inserting a table with position='after' must preserve the table, not delete it."""
    text = doc.getText()
    cur = text.createTextCursor()
    text.insertString(cur, "Header paragraph", False)

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    html = "<table><tr><td>Col A</td><td>Col B</td></tr></table>"
    assert doc.getTextTables().getCount() == 0

    res = ApplyDocumentContent().execute(
        tool_ctx,
        content=[html],
        old_content="Header",
        target="search",
        position="after",
    )
    assert res.get("status") == "ok", f"Expected ok, got {res}"
    assert res.get("inserted") is True
    assert doc.getTextTables().getCount() == 1, "Expected table to be created"
    table = doc.getTextTables().getByIndex(0)
    assert table.getCellByName("A1").getString() == "Col A"
    assert table.getCellByName("B1").getString() == "Col B"


@native_test
@with_native_doc("writer")
@roundtrip
def test_emptying_a_table_with_a_protected_cell_is_refused_uno(ctx, doc):
    table = insert_named_table(doc, "Fee", 1, 2, {"A1": "ONLY_FEE"})
    table.getCellByName("B1").setPropertyValue("IsProtected", True)
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    try:
        for all_matches in (False, True):
            res = ApplyDocumentContent().execute_safe(
                tool_ctx,
                content=[""],
                old_content="ONLY_FEE",
                target="search",
                all_matches=all_matches,
            )
            assert res["status"] == "error" and res["code"] == "CELLS_PROTECTED", res
            assert doc.getTextTables().hasByName("Fee")
            assert table.getCellByName("A1").getString() == "ONLY_FEE"
    finally:
        table.getCellByName("B1").setPropertyValue("IsProtected", False)


@native_test
@with_native_doc("writer", reuse=False)
@roundtrip
def test_refused_table_into_cell_keeps_view_cursor_uno(ctx, doc):
    """A table that cannot replace a match inside a cell is refused and the user's caret stays put."""
    text = doc.getText()
    text.setString("Before.")
    insert_named_table(doc, "T1", 2, 2, {"A1": "a1", "B1": "b1", "A2": "a2", "B2": "ee4"})
    text.insertString(text.getEnd(), "After.", False)
    vc = doc.getCurrentController().getViewCursor()
    vc.gotoEnd(False)
    caret = text.createTextCursorByRange(vc.getStart())
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    res = ApplyDocumentContent().execute_safe(
        tool_ctx,
        target="search",
        old_content="ee4",
        content=["<table><tr><th>H1</th><th>H2</th></tr><tr><td>v1</td><td>v2</td></tr></table>"],
    )
    assert res["status"] == "error" and res["code"] == "TABLE_INSERT_FAILED", res
    assert vc.TextTable is None
    assert text.compareRegionStarts(caret, vc.getStart()) == 0


@native_test
def test_recorded_replace_refuses_word_inserted_row_text_uno(ctx):
    """apply_content over a Word row insertion's text (row_changes.docx) is refused; Reject All still removes the row."""
    import tempfile
    from pathlib import Path

    from plugin.framework.config import get_config, save
    from tests.writer.corpus_fixture import ROW_CHANGES

    prev = get_config("doc.agent_edit_review_mode")
    save({"doc.agent_edit_review_mode": "record"})
    try:
        # A skipped close_doc on Windows leaves the last copy locked.
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            for all_matches in (False, True):
                # On Windows TestingFactory.close_doc can leave the previous Writer open. Its system
                # file lock makes a second load of the same file read-only (SfxMedium::LockOrigFileOnDemand,
                # sfx2/source/doc/docfile.cxx), which disables Reject All, so each open gets its own file.
                path = Path(folder) / ("row_changes_%d.docx" % all_matches)
                ROW_CHANGES.write(path)
                with TestingFactory.native_doc(ctx, doc_type=uno.systemPathToFileUrl(str(path)), reuse=False) as d:
                    assert not d.isReadonly()
                    tool_ctx = TestingFactory.create_context(doc=d, ctx=ctx, env="native")
                    res = ApplyDocumentContent().execute_safe(
                        tool_ctx, target="search", old_content="New", content=["Newer"], all_matches=all_matches
                    )
                    assert res["status"] == "error" and res["code"] == "CELL_IN_PENDING_INSERTION", res
                    reject_all_changes(d, ctx)
                    table = d.getTextTables().getByIndex(0)
                    assert table.getRows().getCount() == 3
                    assert [table.getCellByName("A%d" % r).getString() for r in (1, 2, 3)] == ["Item", "Old", "Kept"]
    finally:
        save({"doc.agent_edit_review_mode": prev})


@native_test
@with_native_doc("writer", reuse=False)
def test_all_matches_skips_protected_cell_match_uno(ctx, doc):
    doc.getText().setString("Open FEE here.\n")
    tbl = insert_named_table(doc, "ProtAll", 1, 2, {"A1": "Locked FEE", "B1": "Other"})
    tbl.getCellByName("A1").setPropertyValue("IsProtected", True)
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    try:
        res = ApplyDocumentContent().execute_safe(
            tool_ctx, target="search", old_content="FEE", content=["RATE"], all_matches=True
        )
        assert res["status"] == "ok" and res["replaced_count"] == 1, res
        assert "1 more match(es)" in res["message"], res["message"]
        assert "Open RATE here." in doc.getText().getString()
        assert tbl.getCellByName("A1").getString() == "Locked FEE"
    finally:
        tbl.getCellByName("A1").setPropertyValue("IsProtected", False)
