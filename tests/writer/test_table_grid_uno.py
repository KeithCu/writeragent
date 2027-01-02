# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Native UNO tests for Writer table grid and parent-nesting helpers."""
import os
import tempfile

import uno
from plugin.doc.text_helpers import held_redlines, normalize_linebreaks
from plugin.framework.uno_context import create_property_value, get_desktop
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import TestingFactory, with_native_doc
from plugin.writer.specialized.tables import (
    ManageTableStructure,
    TableDelete,
    TableInsert,
    TableMergeCells,
    TableSplitCell,
)
from plugin.writer.table_grid import _table_parent, band_cell_names, nesting_for, not_nested
from tests.harness.vcl_main import run_on_vcl_main
from tests.writer.doc_builders import insert_named_table, load_word_docx, word_field, word_run


@native_test
@with_native_doc("writer", reuse=False)
def test_column_band_cells_matches_libreoffice_delete_uno(ctx, doc):
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    t_name = TableInsert().execute(tool_ctx, rows=2, columns=3, data=[["a1", "b1", "c1"], ["a2", "b2", "c2"]])["table_name"]
    TableMergeCells().execute_safe(tool_ctx, name=t_name, cell_range="A1:B1")
    table = doc.getTextTables().getByName(t_name)
    predicted_texts = {normalize_linebreaks(table.getCellByName(n).getString()) for n in band_cell_names(table, "column", 0)}
    assert predicted_texts == {"a1\nb1", "a2", "b2"}

    before_texts = {normalize_linebreaks(table.getCellByName(n).getString()) for n in table.getCellNames()}
    table.getColumns().removeByIndex(0, 1)
    after_texts = {normalize_linebreaks(table.getCellByName(n).getString()) for n in table.getCellNames()}
    assert before_texts - after_texts == predicted_texts


@native_test
@with_native_doc("writer", reuse=False)
def test_table_parent_reads_parent_text_uno(ctx, doc):
    """_table_parent returns not_nested() for body, frame, and header tables, and None for nested."""
    body = doc.getText()
    body.setString("")
    outer = insert_named_table(doc, "Outer", 2, 2, {"A1": "a1", "B2": ""})
    assert _table_parent(outer) == not_nested()

    b2 = outer.getCellByName("B2")
    inner = doc.createInstance("com.sun.star.text.TextTable")
    inner.setName("Inner")
    inner.initialize(1, 1)
    b2.insertTextContent(b2.createTextCursor(), inner, False)
    assert _table_parent(inner) is None
    assert nesting_for(doc, inner, "Inner") == {
        "is_nested": True,
        "parent_table": "Outer",
        "parent_cell": "B2",
    }

    frame = doc.createInstance("com.sun.star.text.TextFrame")
    body.insertTextContent(body.getEnd(), frame, False)
    in_frame = doc.createInstance("com.sun.star.text.TextTable")
    in_frame.setName("InFrame")
    in_frame.initialize(1, 1)
    frame.getText().insertTextContent(frame.getText().createTextCursor(), in_frame, False)
    assert _table_parent(in_frame) == not_nested()

    page_style = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
    page_style.setPropertyValue("HeaderIsOn", True)
    hdr_text = page_style.getPropertyValue("HeaderText")
    in_header = doc.createInstance("com.sun.star.text.TextTable")
    in_header.setName("InHeader")
    in_header.initialize(1, 1)
    hdr_text.insertTextContent(hdr_text.createTextCursor(), in_header, False)
    assert _table_parent(in_header) == not_nested()


@native_test
@with_native_doc("writer", reuse=False)
def test_table_row_delete_undo_updates_nested_totals_on_main_thread_uno(ctx, doc):
    """Reading nested native totals right after Undo or Redo on the VCL main thread returns recalculated values."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    for idx, expected_deleted in ((1, ("50", "25")), (2, ("40", "20"))):
        outer = insert_named_table(doc, "TaxOuter%d" % idx, 2, 2)
        host = outer.getCellByName("A2")
        nested = doc.createInstance("com.sun.star.text.TextTable")
        nested.initialize(6, 2)
        host.insertTextContent(host.getEnd(), nested, False)
        nested.setName("TaxNested%d" % idx)
        for name, value in {
            "A1": "Item", "B1": "Cost",
            "A2": "a", "B2": "10",
            "A3": "b", "B3": "20",
            "A4": "c", "B4": "30",
            "A5": "Total", "A6": "Tax",
        }.items():
            nested.getCellByName(name).setString(value)
        nested.getCellByName("B5").setFormula("sum <B2:B4>")
        nested.getCellByName("B6").setFormula("<B5>*0.5")
        um = doc.getUndoManager()
        um.clear()

        def _delete_and_read(tbl=nested, row_idx=idx) -> tuple[dict, tuple[str, str]]:
            out = ManageTableStructure().execute(tool_ctx, action="delete", axis="row", name=tbl.getName(), index=row_idx)
            return out, (tbl.getCellByName("B4").getString(), tbl.getCellByName("B5").getString())

        def _undo_and_read(tbl=nested) -> tuple[str, str]:
            um.undo()
            return tbl.getCellByName("B5").getString(), tbl.getCellByName("B6").getString()

        def _redo_and_read(tbl=nested) -> tuple[str, str]:
            um.redo()
            return tbl.getCellByName("B4").getString(), tbl.getCellByName("B5").getString()

        res, after_delete = run_on_vcl_main(ctx, _delete_and_read)
        assert res["status"] == "ok", res
        assert after_delete == expected_deleted, (idx, after_delete)
        for _idx in range(3):
            assert run_on_vcl_main(ctx, _undo_and_read) == ("60", "30")
            assert run_on_vcl_main(ctx, _redo_and_read) == expected_deleted


@native_test
def test_table_row_delete_undo_redo_updates_word_total_on_main_thread_uno(ctx):
    """Reading a Word TableFormula total right after delete, Undo, or Redo on the VCL main thread is current."""
    bold = "<w:b/>"
    rows = [
        ["Item", "Cost"],
        ["a", "10"],
        ["b", "20"],
        ["c", "30"],
        ["Total", word_run("EUR ") + word_field("=SUM(B2:B4)", "60", bold) + word_run(" net", bold)],
    ]
    for idx, expected_deleted in ((1, "EUR 50 net"), (2, "EUR 40 net")):
        wdoc = load_word_docx(ctx, rows)
        try:
            tool_ctx = TestingFactory.create_context(doc=wdoc, ctx=ctx, env="native")
            tbl = wdoc.getTextTables().getByIndex(0)
            um = wdoc.getUndoManager()
            um.clear()

            def _delete_and_read(table=tbl, row_idx=idx) -> tuple[dict, str]:
                out = ManageTableStructure().execute(tool_ctx, action="delete", axis="row", name=table.getName(), index=row_idx)
                return out, table.getCellByName("B4").getString()

            def _undo_and_read(table=tbl) -> str:
                um.undo()
                return table.getCellByName("B5").getString()

            def _redo_and_read(table=tbl) -> str:
                um.redo()
                return table.getCellByName("B4").getString()

            res, after_delete = run_on_vcl_main(ctx, _delete_and_read)
            assert res["status"] == "ok", res
            assert after_delete == expected_deleted, (idx, after_delete)
            for _idx in range(3):
                assert run_on_vcl_main(ctx, _undo_and_read) == "EUR 60 net"
                assert run_on_vcl_main(ctx, _redo_and_read) == expected_deleted
        finally:
            TestingFactory.close_doc(wdoc)


@native_test
def test_table_middle_row_delete_warns_when_word_currency_total_becomes_zero_uno(ctx):
    """Deleting a middle row of a Word USD table recalculates before warning, so the 'now 0' warning fires."""
    wdoc = load_word_docx(
        ctx,
        [
            ["Item", "Cost"],
            ["a", "USD 1,200.00"],
            ["b", "USD 300.50"],
            ["c", "USD 10.00"],
            ["Total", word_field('=SUM(B2:B4) \\# "$#,##0.00"', "$1,510.50")],
        ],
    )
    try:
        tool_ctx = TestingFactory.create_context(doc=wdoc, ctx=ctx, env="native")
        tbl = wdoc.getTextTables().getByIndex(0)

        def _delete_and_read() -> tuple[dict, str]:
            out = ManageTableStructure().execute(tool_ctx, action="delete", axis="row", name=tbl.getName(), index=2)
            return out, tbl.getCellByName("B4").getString()

        res, after_delete = run_on_vcl_main(ctx, _delete_and_read)
        assert res["status"] == "ok", res
        assert after_delete == "0", after_delete
        warnings = " ".join(res.get("warnings") or [])
        assert "now 0" in warnings and "$1,510.50" in warnings, res
    finally:
        TestingFactory.close_doc(wdoc)


@native_test
def test_table_row_delete_respects_field_auto_update_off_uno(ctx):
    """With FieldAutoUpdate off, deleting a row in table 1 leaves table 2's Word total intact across Undo and Redo."""
    table1 = [
        ["Item", "Cost"],
        ["a", "10"],
        ["b", "20"],
        ["c", "30"],
        ["Total", word_field("=SUM(B2:B4)", "60")],
    ]
    table2 = [
        ["Item", "Cost"],
        ["a", "USD 1,200.00"],
        ["b", "USD 300.50"],
        ["Total", word_field('=SUM(B2:B3) \\# "$#,##0.00"', "$1,500.50")],
    ]
    wdoc = load_word_docx(ctx, table1, table2)
    try:
        wdoc.createInstance("com.sun.star.document.Settings").FieldAutoUpdate = False
        tool_ctx = TestingFactory.create_context(doc=wdoc, ctx=ctx, env="native")
        t1 = wdoc.getTextTables().getByIndex(0)
        t2 = wdoc.getTextTables().getByIndex(1)
        um = wdoc.getUndoManager()
        um.clear()

        def _delete_and_read() -> tuple[dict, str]:
            out = ManageTableStructure().execute(tool_ctx, action="delete", axis="row", name=t1.getName(), index=1)
            return out, t2.getCellByName("B4").getString()

        def _undo_and_read() -> str:
            um.undo()
            return t2.getCellByName("B4").getString()

        def _redo_and_read() -> str:
            um.redo()
            return t2.getCellByName("B4").getString()

        res, after_delete = run_on_vcl_main(ctx, _delete_and_read)
        assert res["status"] == "ok", res
        assert after_delete == "$1,500.50", after_delete
        assert run_on_vcl_main(ctx, _undo_and_read) == "$1,500.50"
        assert run_on_vcl_main(ctx, _redo_and_read) == "$1,500.50"
    finally:
        TestingFactory.close_doc(wdoc)


@native_test
def test_refused_row_delete_does_not_recalculate_fields_or_drop_redo_uno(ctx):
    """Refusing a row delete leaves unrelated Word totals intact (when no native formula was rewritten) and keeps pending Redo."""
    five_row = [
        ["Item", "Cost"],
        ["a", "10"],
        ["b", "20"],
        ["c", "30"],
        ["Total", word_field("=SUM(B2:B4)", "60")],
    ]
    other = [
        ["Item", "Cost"],
        ["a", "USD 1,200.00"],
        ["b", "USD 300.50"],
        ["Total", word_field('=SUM(B2:B3) \\# "$#,##0.00"', "$1,500.50")],
    ]
    cases = (
        ("only_row", [["10", word_field("=A1*2", "20")]], 0, None, False, False),
        ("out_of_range", five_row, 9, None, True, False),
        ("band_left_in_place", five_row, 2, "TABLE_BAND_NOT_DELETED", False, True),
    )
    for label, edited, idx, expected_code, setup_redo, protect_merge in cases:
        wdoc = load_word_docx(ctx, edited, other)
        try:
            tool_ctx = TestingFactory.create_context(doc=wdoc, ctx=ctx, env="native")
            t1 = wdoc.getTextTables().getByIndex(0)
            t2 = wdoc.getTextTables().getByIndex(1)
            um = wdoc.getUndoManager()
            rows_before = len(edited)
            if setup_redo:
                um.clear()
                body = wdoc.getText()
                # write_word_grid_docx leaves no paragraph after the last table, so getEnd() sits
                # inside it and insertString throws RuntimeException.
                body.insertString(body.getStart(), "undo me", False)
                um.undo()
                assert um.isRedoPossible(), label

            def _run(table=t1, other_table=t2, row_idx=idx, do_merge=protect_merge) -> tuple[dict, int, str]:
                if do_merge:
                    # Merge in the same callback as the delete and read: the merge marks fields
                    # dirty, and LibreOffice's idle job otherwise turns the unrelated total into 0.
                    table.getCellByName("A2").setPropertyValue("IsProtected", True)
                    cur = table.createCursorByCellName("A2")
                    cur.gotoCellByName("A3", True)
                    assert cur.mergeRange()
                out = ManageTableStructure().execute_safe(
                    tool_ctx, action="delete", axis="row", name=table.getName(), index=row_idx
                )
                return out, table.getRows().getCount(), other_table.getCellByName("B4").getString()

            res, rows_after, other_total = run_on_vcl_main(ctx, _run)
            assert res["status"] == "error", (label, res)
            if expected_code is not None:
                assert res["code"] == expected_code, (label, res)
            assert rows_after == rows_before, (label, rows_after, rows_before)
            assert other_total == "$1,500.50", (label, other_total)
            if setup_redo:
                assert um.isRedoPossible(), (label, "pending Redo was dropped")
        finally:
            TestingFactory.close_doc(wdoc)


@native_test
def test_table_column_delete_updates_totals_on_main_thread_uno(ctx):
    """Reading a Word TableFormula column sum right after delete, Undo, or Redo on the VCL main thread is current."""
    rows = [
        ["Item", "a", "b", "c", "Total"],
        ["Cost", "10", "20", "30", word_field("=SUM(B2:D2)", "60")],
    ]
    for idx, expected_deleted in ((1, "50"), (2, "40")):
        wdoc = load_word_docx(ctx, rows)
        try:
            tool_ctx = TestingFactory.create_context(doc=wdoc, ctx=ctx, env="native")
            tbl = wdoc.getTextTables().getByIndex(0)
            um = wdoc.getUndoManager()
            um.clear()

            def _delete_and_read(table=tbl, col_idx=idx) -> tuple[dict, str]:
                out = ManageTableStructure().execute(tool_ctx, action="delete", axis="column", name=table.getName(), index=col_idx)
                return out, table.getCellByName("D2").getString()

            def _undo_and_read(table=tbl) -> str:
                um.undo()
                return table.getCellByName("E2").getString()

            def _redo_and_read(table=tbl) -> str:
                um.redo()
                return table.getCellByName("D2").getString()

            res, after_delete = run_on_vcl_main(ctx, _delete_and_read)
            assert res["status"] == "ok", res
            assert after_delete == expected_deleted, (idx, after_delete)
            after_undo = run_on_vcl_main(ctx, _undo_and_read)
            assert after_undo == "60", (idx, after_undo)
            after_redo = run_on_vcl_main(ctx, _redo_and_read)
            assert after_redo == expected_deleted, (idx, after_redo)
        finally:
            TestingFactory.close_doc(wdoc)


@native_test
@with_native_doc("writer", reuse=False)
def test_table_delete_updates_other_table_totals_on_main_thread_uno(ctx, doc):
    """Formulas in another table update immediately on band delete, Undo, and Redo on the VCL main thread."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    src = insert_named_table(
        doc,
        "SrcRows",
        5,
        2,
        {"A1": "Item", "B1": "Cost", "A2": "a", "B2": "10", "A3": "b", "B3": "20", "A4": "c", "B4": "30", "A5": "Total"},
    )
    src.getCellByName("B5").setFormula("sum <B2:B4>")
    other_rows = insert_named_table(doc, "OtherRows", 1, 1)
    other_rows.getCellByName("A1").setFormula("sum <SrcRows.B2:B4>")

    cols = insert_named_table(doc, "SrcCols", 2, 5, {"A1": "Item", "B1": "a", "C1": "b", "D1": "c", "E1": "Total"})
    for cell_name, val in (("B2", 10), ("C2", 20), ("D2", 30)):
        cols.getCellByName(cell_name).setValue(val)
    cols.getCellByName("E2").setFormula("sum <B2:D2>")
    other_cols = insert_named_table(doc, "OtherCols", 1, 1)
    other_cols.getCellByName("A1").setFormula("sum <SrcCols.B2:D2>")

    um = doc.getUndoManager()
    for axis, name, src_tbl, src_before, src_after, other_tbl in (
        ("row", "SrcRows", src, "B5", "B4", other_rows),
        ("column", "SrcCols", cols, "E2", "D2", other_cols),
    ):
        um.clear()

        def _del(ax=axis, nm=name, tbl=src_tbl, cell=src_after, ref=other_tbl) -> tuple[dict, str, str]:
            out = ManageTableStructure().execute(tool_ctx, action="delete", axis=ax, name=nm, index=2)
            return out, tbl.getCellByName(cell).getString(), ref.getCellByName("A1").getString()

        def _undo(tbl=src_tbl, cell=src_before, ref=other_tbl) -> tuple[str, str]:
            um.undo()
            return tbl.getCellByName(cell).getString(), ref.getCellByName("A1").getString()

        def _redo(tbl=src_tbl, cell=src_after, ref=other_tbl) -> tuple[str, str]:
            um.redo()
            return tbl.getCellByName(cell).getString(), ref.getCellByName("A1").getString()

        res, after_src, after_other = run_on_vcl_main(ctx, _del)
        assert res["status"] == "ok", (axis, res)
        assert (after_src, after_other) == ("40", "40"), (axis, after_src, after_other)
        after_undo = run_on_vcl_main(ctx, _undo)
        assert after_undo == ("60", "60"), (axis, after_undo)
        after_redo = run_on_vcl_main(ctx, _redo)
        assert after_redo == ("40", "40"), (axis, after_redo)

    # Renaming an unrelated table via setName (as restore_table_names does after apply_content)
    # must not leave Other's sum stale when deleting middle row 2 (where Other's formula text is
    # unchanged before the delete), nor refresh unrelated Word currency totals when FieldAutoUpdate is off.
    doc.getText().setString("Lead\n")
    src_ren = insert_named_table(
        doc,
        "SrcRen",
        5,
        2,
        {"A1": "Item", "B1": "Cost", "A2": "a", "B2": "10", "A3": "b", "B3": "20", "A4": "c", "B4": "30", "A5": "Total"},
    )
    src_ren.getCellByName("B5").setFormula("sum <B2:B4>")
    other_ren = insert_named_table(doc, "OtherRen", 1, 1)
    other_ren.getCellByName("A1").setFormula("sum <SrcRen.B2:B4>")
    unrel = insert_named_table(doc, "Unrelated", 2, 2, {"A1": "x"})
    doc.getTextFields().refresh()
    unrel.setName("UnrelatedTmp")
    unrel.setName("Unrelated")
    um.clear()

    def _del_after_rename() -> tuple[dict, str, str]:
        out = ManageTableStructure().execute(tool_ctx, action="delete", axis="row", name="SrcRen", index=2)
        return out, other_ren.getCellByName("A1").getFormula(), other_ren.getCellByName("A1").getString()

    res_ren, formula_ren, val_ren = run_on_vcl_main(ctx, _del_after_rename)
    assert res_ren["status"] == "ok", res_ren
    assert (formula_ren, val_ren) == ("sum <SrcRen.B2:B3>", "40"), (formula_ren, val_ren)

    def _undo_after_rename() -> tuple[str, str]:
        um.undo()
        return other_ren.getCellByName("A1").getFormula(), other_ren.getCellByName("A1").getString()

    after_undo_ren = run_on_vcl_main(ctx, _undo_after_rename)
    assert after_undo_ren == ("sum <SrcRen.B2:B4>", "60"), after_undo_ren

    # With FieldAutoUpdate off, rewriting Other's formula before middle-row delete keeps unrelated Word totals intact.
    doc.createInstance("com.sun.star.document.Settings").FieldAutoUpdate = False
    currency = insert_named_table(
        doc,
        "CurrencyTotals",
        4,
        2,
        {"A1": "Item", "B1": "Cost", "A2": "a", "B2": "USD 1,200.00", "A3": "b", "B3": "USD 300.50", "A4": "Total"},
    )
    _insert_table_formula_field(doc, currency, "B4", "sum (<B2:B3>)", "$1,500.50")

    def _del_no_auto_update() -> tuple[dict, str, str]:
        out = ManageTableStructure().execute(tool_ctx, action="delete", axis="row", name="SrcRen", index=2)
        return out, other_ren.getCellByName("A1").getFormula(), currency.getCellByName("B4").getString()

    res_off, formula_off, cur_off = run_on_vcl_main(ctx, _del_no_auto_update)
    assert res_off["status"] == "ok", res_off
    assert formula_off == "sum <SrcRen.B2:B3>", formula_off
    assert cur_off == "$1,500.50", cur_off


def _insert_table_formula_field(doc, table, cell_name: str, formula: str, presentation: str):
    cell = table.getCellByName(cell_name)
    tf = doc.createInstance("com.sun.star.text.TextField.TableFormula")
    tf.setPropertyValue("Content", formula)
    tf.setPropertyValue("IsShowFormula", False)
    tf.setPropertyValue("CurrentPresentation", presentation)
    cell.insertTextContent(cell.createTextCursor(), tf, False)
    return tf


@native_test
@with_native_doc("writer", reuse=False)
def test_band_delete_warns_when_unrelated_currency_total_becomes_zero_uno(ctx, doc):
    """On an ODT document with FieldAutoUpdate on, band delete warns for zeroed unrelated totals; a refused delete leaves them intact."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    um = doc.getUndoManager()

    def _add_unrelated_tables():
        currency = insert_named_table(
            doc,
            "Totals",
            4,
            2,
            {
                "A1": "Item", "B1": "Cost",
                "A2": "a", "B2": "USD 1,200.00",
                "A3": "b", "B3": "USD 300.50",
                "A4": "Total",
            },
        )
        _insert_table_formula_field(doc, currency, "B4", "sum (<B2:B3>)", "$1,500.50")
        numeric = insert_named_table(
            doc,
            "NumTotals",
            4,
            2,
            {"A1": "Item", "B1": "Val", "A2": "a", "B2": "10", "A3": "b", "B3": "20", "A4": "Total"},
        )
        _insert_table_formula_field(doc, numeric, "B4", "sum (<B2:B3>)", "30")
        return currency, numeric

    # 1. Plain table row delete and column delete with FieldAutoUpdate on: warns on Totals, quiet on NumTotals.
    for axis in ("row", "column"):
        doc.getText().setString("Lead\n")
        doc.createInstance("com.sun.star.document.Settings").FieldAutoUpdate = True
        insert_named_table(
            doc,
            "Plain",
            3,
            3,
            {"A1": "a", "B1": "b", "C1": "c", "A2": "1", "B2": "2", "C2": "3", "A3": "4", "B3": "5", "C3": "6"},
        )
        def _del_plain(ax=axis):
            # Add the totals in the same callback as the delete and reads: clearing the previous
            # pass marks fields dirty, and LibreOffice's DocumentTimerManager::DoIdleJobs
            # (sw/source/core/doc/DocumentTimerManager.cxx) could otherwise turn the currency
            # total into 0 before the delete.
            cur, num = _add_unrelated_tables()
            um.clear()
            assert cur.getCellByName("B4").getString() == "$1,500.50"
            out = ManageTableStructure().execute(tool_ctx, action="delete", axis=ax, name="Plain", index=1)
            return out, cur.getCellByName("B4").getString(), num.getCellByName("B4").getString(), list(um.getAllUndoActionTitles())

        res, cur_after, num_after, titles = run_on_vcl_main(ctx, _del_plain)
        assert res["status"] == "ok", (axis, res)
        assert cur_after == "0", (axis, cur_after)
        assert num_after == "30", (axis, num_after)
        warnings = res.get("warnings") or []
        assert len(warnings) == 1, (axis, res)
        assert "B4" in warnings[0] and "Totals" in warnings[0] and "$1,500.50" in warnings[0] and "now 0" in warnings[0], (axis, res)
        assert len(titles) == 1, (axis, titles)

    # 2. With FieldAutoUpdate off, plain row delete leaves Totals intact with no warning.
    doc.getText().setString("Lead\n")
    doc.createInstance("com.sun.star.document.Settings").FieldAutoUpdate = False
    insert_named_table(doc, "PlainOff", 3, 2, {"A1": "a", "B1": "1", "A2": "b", "B2": "2", "A3": "c", "B3": "3"})
    currency_off, _numeric = _add_unrelated_tables()

    def _del_off():
        assert currency_off.getCellByName("B4").getString() == "$1,500.50"
        out = ManageTableStructure().execute(tool_ctx, action="delete", axis="row", name="PlainOff", index=1)
        return out, currency_off.getCellByName("B4").getString()

    res_off, cur_off = run_on_vcl_main(ctx, _del_off)
    assert res_off["status"] == "ok", res_off
    assert cur_off == "$1,500.50", cur_off
    assert "warnings" not in res_off, res_off

    # 3. A refused delete does not rewrite the mixed table's native formula, so its Word total stays intact.
    doc.getText().setString("Lead\n")
    doc.createInstance("com.sun.star.document.Settings").FieldAutoUpdate = False
    src_mix = insert_named_table(
        doc,
        "SrcMixed",
        5,
        2,
        {"A1": "Item", "B1": "Cost", "A2": "a", "B2": "10", "A3": "b", "B3": "20", "A4": "c", "B4": "30", "A5": "Total"},
    )
    src_mix.getCellByName("A2").setPropertyValue("IsProtected", True)
    cur_mix = src_mix.createCursorByCellName("A2")
    cur_mix.gotoCellByName("A3", True)
    assert cur_mix.mergeRange()
    mixed = insert_named_table(
        doc,
        "Mixed",
        4,
        2,
        {"A1": "Item", "B1": "Cost", "A2": "a", "B2": "USD 1,200.00", "A3": "b", "B3": "USD 300.50", "A4": ""},
    )
    mixed.getCellByName("A4").setFormula("sum <SrcMixed.B2:B4>")
    _insert_table_formula_field(doc, mixed, "B4", "sum (<B2:B3>)", "$1,500.50")

    def _del_mixed_refused():
        assert mixed.getCellByName("B4").getString() == "$1,500.50"
        out = ManageTableStructure().execute_safe(tool_ctx, action="delete", axis="row", name="SrcMixed", index=2)
        return out, mixed.getCellByName("B4").getString()

    res_mix, mix_after = run_on_vcl_main(ctx, _del_mixed_refused)
    assert res_mix["status"] == "error" and res_mix["code"] == "TABLE_BAND_NOT_DELETED", res_mix
    assert mix_after == "$1,500.50", mix_after
    assert "now 0" not in res_mix["message"], res_mix


@native_test
@with_native_doc("writer", reuse=False)
def test_table_structure_tools_warn_when_unrelated_currency_total_becomes_zero_uno(ctx, doc):
    """On an ODT document with FieldAutoUpdate on, every table-structure tool warns when unrelated Word totals become 0."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")

    def _setup_tables():
        doc.RecordChanges = False
        doc.getText().setString("Lead\n")
        insert_named_table(
            doc,
            "Plain",
            3,
            3,
            {"A1": "a", "B1": "b", "C1": "c", "A2": "1", "B2": "2", "C2": "3", "A3": "4", "B3": "5", "C3": "6"},
        )
        currency = insert_named_table(
            doc,
            "Totals",
            4,
            2,
            {
                "A1": "Item", "B1": "Cost",
                "A2": "a", "B2": "USD 1,200.00",
                "A3": "b", "B3": "USD 300.50",
                "A4": "Total",
            },
        )
        _insert_table_formula_field(doc, currency, "B4", "sum (<B2:B3>)", "$1,500.50")
        body = doc.getText()
        body.insertString(body.getEnd(), "\nTail", False)
        doc.getCurrentController().getViewCursor().gotoRange(body.getEnd(), False)
        return currency

    ops = (
        ("insert_row", lambda: ManageTableStructure().execute(tool_ctx, action="insert", axis="row", name="Plain", index=1)),
        ("insert_col", lambda: ManageTableStructure().execute(tool_ctx, action="insert", axis="column", name="Plain", index=1)),
        ("merge", lambda: TableMergeCells().execute(tool_ctx, name="Plain", cell_range="A1:B1")),
        ("split_rows", lambda: TableSplitCell().execute(tool_ctx, name="Plain", cell="A1", direction="rows", parts=2)),
        ("split_cols", lambda: TableSplitCell().execute(tool_ctx, name="Plain", cell="A1", direction="columns", parts=2)),
        ("table_insert", lambda: TableInsert().execute(tool_ctx, rows=2, columns=2)),
        ("table_delete", lambda: TableDelete().execute(tool_ctx, name="Plain")),
    )

    doc.createInstance("com.sun.star.document.Settings").FieldAutoUpdate = True
    for label, run_op in ops:
        def _exec_on(fn=run_op):
            cur = _setup_tables()
            assert cur.getCellByName("B4").getString() == "$1,500.50"
            out = fn()
            return out, cur.getCellByName("B4").getString()

        res, cur_after = run_on_vcl_main(ctx, _exec_on)
        assert res["status"] == "ok", (label, res)
        assert cur_after == "0", (label, cur_after)
        warns = res.get("warnings") or []
        assert any("B4" in w and "Totals" in w and "$1,500.50" in w and "now 0" in w for w in warns), (label, res)

    # Tracked table_delete strikes cells in place without dirtying fields, so Totals stays intact with no warning.
    def _exec_tracked_delete():
        cur = _setup_tables()
        doc.RecordChanges = True
        try:
            out = TableDelete().execute(tool_ctx, name="Plain")
        finally:
            doc.RecordChanges = False
        return out, cur.getCellByName("B4").getString()

    res_tr, cur_tr = run_on_vcl_main(ctx, _exec_tracked_delete)
    assert res_tr["status"] == "ok" and res_tr.get("tracked") is True, res_tr
    assert cur_tr == "$1,500.50", cur_tr
    assert not any("now 0" in w for w in (res_tr.get("warnings") or [])), res_tr

    # With FieldAutoUpdate off, structure edits leave Totals intact with no warning.
    doc.createInstance("com.sun.star.document.Settings").FieldAutoUpdate = False
    for label, run_op in ops:
        def _exec_off(fn=run_op):
            cur = _setup_tables()
            out = fn()
            return out, cur.getCellByName("B4").getString()

        res_off, cur_off = run_on_vcl_main(ctx, _exec_off)
        assert res_off["status"] == "ok", (label, res_off)
        assert cur_off == "$1,500.50", (label, cur_off)
        assert not any("now 0" in w for w in (res_off.get("warnings") or [])), (label, res_off)


def _src_other_after_rename(doc, src_name: str, other_name: str):
    src = insert_named_table(
        doc,
        src_name,
        5,
        2,
        {"A1": "Item", "B1": "Cost", "A2": "a", "B2": "10", "A3": "b", "B3": "20", "A4": "c", "B4": "30", "A5": "Total"},
    )
    src.getCellByName("B5").setFormula("sum <B2:B4>")
    other = insert_named_table(doc, other_name, 1, 1)
    other.getCellByName("A1").setFormula("sum <%s.B2:B4>" % src_name)
    unrel = insert_named_table(doc, "Unrelated" + src_name, 2, 2, {"A1": "x"})
    doc.getTextFields().refresh()
    unrel.setName("Tmp" + src_name)
    unrel.setName("Unrelated" + src_name)
    return src, other


def _redline_table_names(doc):
    """Table names of tracked changes, holding every redline until the last is read."""
    held = held_redlines(doc.getRedlines())
    names = []
    for redline in held:
        start = redline.getPropertyValue("RedlineStart")
        table = start.getPropertyValue("TextTable")
        names.append(None if table is None else str(table.getName()))
    return names


@native_test
@with_native_doc("writer", reuse=False)
def test_insert_merge_split_keep_other_table_totals_after_rename_uno(ctx, doc):
    """After an unrelated setName, insert, merge, and split keep another table's total current, including Undo of insert."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    um = doc.getUndoManager()

    doc.getText().setString("Lead\n")
    _src, other = _src_other_after_rename(doc, "SrcIns", "OtherIns")
    um.clear()

    def _insert():
        out = ManageTableStructure().execute(tool_ctx, action="insert", axis="row", name="SrcIns", index=2)
        doc.getTextFields().refresh()
        return out, other.getCellByName("A1").getFormula(), other.getCellByName("A1").getString()

    res, formula, value = run_on_vcl_main(ctx, _insert)
    assert res["status"] == "ok", res
    assert value == "60", (formula, value)

    def _undo_insert():
        um.undo()
        doc.getTextFields().refresh()
        return other.getCellByName("A1").getFormula(), other.getCellByName("A1").getString()

    undo_formula, undo_value = run_on_vcl_main(ctx, _undo_insert)
    assert undo_value == "60", (undo_formula, undo_value)

    doc.getText().setString("Lead\n")
    insert_named_table(
        doc,
        "SrcMrg",
        5,
        3,
        {
            "A1": "Item", "B1": "Note", "C1": "Cost",
            "A2": "a", "B2": "x", "C2": "1",
            "A3": "b", "B3": "y", "C3": "2",
            "A4": "c", "B4": "z", "C4": "3",
            "A5": "Total",
        },
    )
    other_m = insert_named_table(doc, "OtherMrg", 1, 1)
    other_m.getCellByName("A1").setFormula("sum <SrcMrg.C2:C4>")
    unrel_m = insert_named_table(doc, "UnrelatedSrcMrg", 2, 2, {"A1": "x"})
    doc.getTextFields().refresh()
    unrel_m.setName("TmpSrcMrg")
    unrel_m.setName("UnrelatedSrcMrg")
    um.clear()

    def _merge():
        out = TableMergeCells().execute(tool_ctx, name="SrcMrg", cell_range="A2:B2")
        doc.getTextFields().refresh()
        return out, other_m.getCellByName("A1").getFormula(), other_m.getCellByName("A1").getString()

    res_m, formula_m, value_m = run_on_vcl_main(ctx, _merge)
    assert res_m["status"] == "ok", res_m
    assert value_m == "6", (formula_m, value_m)
    assert "?" not in formula_m, formula_m

    doc.getText().setString("Lead\n")
    _src_s, other_s = _src_other_after_rename(doc, "SrcSpl", "OtherSpl")
    um.clear()

    def _split():
        out = TableSplitCell().execute(tool_ctx, name="SrcSpl", cell="A2", direction="rows", parts=2)
        doc.getTextFields().refresh()
        return out, other_s.getCellByName("A1").getFormula(), other_s.getCellByName("A1").getString()

    res_s, formula_s, value_s = run_on_vcl_main(ctx, _split)
    assert res_s["status"] == "ok", res_s
    assert value_s == "60", (formula_s, value_s)

    doc.getText().setString("Lead\n")
    _src_tr, other_tr = _src_other_after_rename(doc, "SrcTrk", "OtherTrk")
    um.clear()

    def _tracked_insert():
        doc.RecordChanges = True
        try:
            out = ManageTableStructure().execute(tool_ctx, action="insert", axis="row", name="SrcTrk", index=2)
            doc.getTextFields().refresh()
            return (
                out,
                other_tr.getCellByName("A1").getFormula(),
                other_tr.getCellByName("A1").getString(),
                _redline_table_names(doc),
            )
        finally:
            doc.RecordChanges = False

    res_tr, formula_tr, value_tr, tables_tr = run_on_vcl_main(ctx, _tracked_insert)
    assert res_tr["status"] == "ok", res_tr
    assert value_tr == "60", (formula_tr, value_tr)
    assert "OtherTrk" not in tables_tr, tables_tr

    doc.getText().setString("Lead\n")
    src_stale, _other_stale = _src_other_after_rename(doc, "SrcStale", "OtherStale")
    um.clear()

    def _merge_stale_total():
        src_stale.getCellByName("B2").setString("20")
        doc.RecordChanges = True
        try:
            out = TableMergeCells().execute(tool_ctx, name="SrcStale", cell_range="A2:B2")
            return out, doc.getRedlines().getCount()
        finally:
            doc.RecordChanges = False

    res_stale, n_redlines = run_on_vcl_main(ctx, _merge_stale_total)
    assert res_stale["status"] == "ok", res_stale
    assert n_redlines == 0, n_redlines


@native_test
@with_native_doc("writer", reuse=False)
def test_column_insert_keeps_other_table_total_uno(ctx, doc):
    """After a column insert, another table's total stays 60 once fields refresh, including Undo."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    um = doc.getUndoManager()

    doc.getText().setString("Lead\n")
    src, other = _src_other_after_rename(doc, "SrcCol", "OtherCol")
    um.clear()

    def _insert():
        out = ManageTableStructure().execute(tool_ctx, action="insert", axis="column", name="SrcCol", index=0)
        doc.getTextFields().refresh()
        return (
            out,
            other.getCellByName("A1").getFormula(),
            other.getCellByName("A1").getString(),
            [src.getCellByName(n).getString() for n in ("C2", "C3", "C4")],
        )

    res, formula, value, costs = run_on_vcl_main(ctx, _insert)
    assert res["status"] == "ok", res
    assert costs == ["10", "20", "30"], costs
    assert value == "60", (formula, value)

    def _undo_insert():
        um.undo()
        doc.getTextFields().refresh()
        return other.getCellByName("A1").getFormula(), other.getCellByName("A1").getString()

    undo_formula, undo_value = run_on_vcl_main(ctx, _undo_insert)
    assert undo_value == "60", (undo_formula, undo_value)


@native_test
@with_native_doc("writer", reuse=False)
def test_row_insert_merge_split_keep_other_table_total_uno(ctx, doc):
    """After a row insert, merge, or split, another table's total stays 60 once fields refresh."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")

    def _across_row(src_name, other_name):
        src = insert_named_table(
            doc,
            src_name,
            3,
            4,
            {"A2": "q", "B2": "10", "C2": "20", "D2": "30"},
        )
        other = insert_named_table(doc, other_name, 1, 1)
        other.getCellByName("A1").setFormula("sum <%s.B2:D2>" % src_name)
        doc.getTextFields().refresh()
        return src, other

    doc.getText().setString("Lead\n")
    src_row, other_row = _across_row("SrcRowTot", "OtherRowTot")

    def _insert_row():
        out = ManageTableStructure().execute(tool_ctx, action="insert", axis="row", name="SrcRowTot", index=1)
        doc.getTextFields().refresh()
        return (
            out,
            other_row.getCellByName("A1").getFormula(),
            other_row.getCellByName("A1").getString(),
            [src_row.getCellByName(n).getString() for n in ("B3", "C3", "D3")],
        )

    res_row, formula_row, value_row, costs_row = run_on_vcl_main(ctx, _insert_row)
    assert res_row["status"] == "ok", res_row
    assert costs_row == ["10", "20", "30"], costs_row
    assert value_row == "60", (formula_row, value_row)

    doc.getText().setString("Lead\n")
    src_spl, other_spl = _across_row("SrcSplTot", "OtherSplTot")

    def _split_rows():
        out = TableSplitCell().execute(tool_ctx, name="SrcSplTot", cell="B2", direction="rows", parts=2)
        doc.getTextFields().refresh()
        return (
            out,
            other_spl.getCellByName("A1").getFormula(),
            other_spl.getCellByName("A1").getString(),
            [src_spl.getCellByName(n).getString() for n in ("B2", "C2", "D2")],
        )

    res_spl, formula_spl, value_spl, costs_spl = run_on_vcl_main(ctx, _split_rows)
    assert res_spl["status"] == "ok", res_spl
    assert costs_spl == ["10", "20", "30"], costs_spl
    assert value_spl == "60", (formula_spl, value_spl)

    doc.getText().setString("Lead\n")
    src_mrg = insert_named_table(
        doc,
        "SrcMrgTot",
        5,
        2,
        {"B2": "10", "B3": "20", "B4": "30"},
    )
    other_mrg = insert_named_table(doc, "OtherMrgTot", 1, 1)
    other_mrg.getCellByName("A1").setFormula("sum <SrcMrgTot.B2:B4>")
    doc.getTextFields().refresh()

    def _merge():
        out = TableMergeCells().execute(tool_ctx, name="SrcMrgTot", cell_range="A2:A4")
        doc.getTextFields().refresh()
        return (
            out,
            other_mrg.getCellByName("A1").getFormula(),
            other_mrg.getCellByName("A1").getString(),
            [src_mrg.getCellByName(n).getString() for n in ("B2", "B3", "B4")],
        )

    res_mrg, formula_mrg, value_mrg, costs_mrg = run_on_vcl_main(ctx, _merge)
    assert res_mrg["status"] == "ok", res_mrg
    assert costs_mrg == ["10", "20", "30"], costs_mrg
    assert value_mrg == "60", (formula_mrg, value_mrg)


@native_test
@with_native_doc("writer", reuse=False)
def test_refused_middle_row_delete_keeps_unrelated_word_amounts_uno(ctx, doc):
    """Protect-then-merge refuses a covered-row delete and keeps Word amounts; merge-then-protect lets LibreOffice delete that row."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    doc.createInstance("com.sun.star.document.Settings").FieldAutoUpdate = True
    src, other = _src_other_after_rename(doc, "SrcRef", "OtherRef")
    currency = insert_named_table(
        doc,
        "CurrencyRef",
        4,
        2,
        {"A1": "Item", "B1": "Cost", "A2": "a", "B2": "USD 1,200.00", "A3": "b", "B3": "USD 300.50", "A4": "Total"},
    )
    _insert_table_formula_field(doc, currency, "B4", "sum (<B2:B3>)", "$1,500.50")

    def _refuse():
        src.getCellByName("A2").setPropertyValue("IsProtected", True)
        cur = src.createCursorByCellName("A2")
        cur.gotoCellByName("A3", True)
        assert cur.mergeRange()
        before = currency.getCellByName("B4").getString()
        out = ManageTableStructure().execute_safe(tool_ctx, action="delete", axis="row", name="SrcRef", index=2)
        return before, out, currency.getCellByName("B4").getString(), src.getRows().getCount()

    before, res, after, rows = run_on_vcl_main(ctx, _refuse)
    assert before == "$1,500.50", before
    assert res["status"] == "error" and res["code"] == "TABLE_BAND_NOT_DELETED", res
    assert after == "$1,500.50", after
    assert rows == 5
    assert "now 0" not in res["message"], res
    assert other.getCellByName("A1").getString() == "60"

    src_mp, _other_mp = _src_other_after_rename(doc, "SrcMP", "OtherMP")

    def _merge_then_protect():
        cur = src_mp.createCursorByCellName("A2")
        cur.gotoCellByName("A3", True)
        assert cur.mergeRange()
        src_mp.getCellByName("A2").setPropertyValue("IsProtected", True)
        covered_protected = src_mp.getCellByName("A3").getPropertyValue("IsProtected")
        out = ManageTableStructure().execute(tool_ctx, action="delete", axis="row", name="SrcMP", index=2)
        return covered_protected, out, src_mp.getRows().getCount()

    covered_protected, res_mp, rows_mp = run_on_vcl_main(ctx, _merge_then_protect)
    assert covered_protected is False, covered_protected
    assert res_mp["status"] == "ok", res_mp
    assert rows_mp == 4, rows_mp


_DDE_TABLE_FODT = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<office:document xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0"'
    ' xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0"'
    ' xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0"'
    ' office:version="1.3" office:mimetype="application/vnd.oasis.opendocument.text">'
    '<office:body><office:text><text:p>Lead</text:p><table:table table:name="Src">'
    '<office:dde-source office:name="lnk" office:dde-application="soffice" office:dde-topic="none.ods"'
    ' office:dde-item="Sheet1.A1:B3" office:automatic-update="false"/>'
    '<table:table-column table:number-columns-repeated="2"/>'
    + '<table:table-row><table:table-cell><text:p>10</text:p></table:table-cell>'
      '<table:table-cell><text:p>20</text:p></table:table-cell></table:table-row>' * 3
    + '</table:table><text:p>End</text:p></office:text></office:body></office:document>'
)


@native_test(nightly=True)
def test_refused_table_edits_name_zeroed_word_totals_uno(ctx):
    """LibreOffice refuses to merge, split, or delete a row of a DDE table; the error names a Word total the formula write zeroed, and nothing is refreshed when no formula was written."""
    fd, path = tempfile.mkstemp(suffix=".fodt")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(_DDE_TABLE_FODT)
    try:
        doc = get_desktop(ctx).loadComponentFromURL(
            uno.systemPathToFileUrl(path), "_blank", 0, (create_property_value("Hidden", True),)
        )
    finally:
        os.unlink(path)
    try:
        tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
        ops = (
            ("Merge", lambda: TableMergeCells().execute(tool_ctx, name="Src", cell_range="A1:B1")),
            ("Split", lambda: TableSplitCell().execute(tool_ctx, name="Src", cell="A1", direction="rows", parts=2)),
            ("Delete", lambda: ManageTableStructure().execute_safe(tool_ctx, action="delete", axis="row", name="Src", index=0)),
            ("InsertRow", lambda: ManageTableStructure().execute_safe(tool_ctx, action="insert", axis="row", name="Src", index=0)),
            ("InsertCol", lambda: ManageTableStructure().execute_safe(tool_ctx, action="insert", axis="column", name="Src", index=0)),
        )

        def _refuse(name, op, native_formula, auto_update):
            doc.createInstance("com.sun.star.document.Settings").FieldAutoUpdate = auto_update
            totals = insert_named_table(doc, name, 4, 2, {"B2": "USD 1,200.00", "B3": "USD 300.50"})
            if native_formula:
                totals.getCellByName("A4").setFormula("sum <Src.B1:B3>")
            _insert_table_formula_field(doc, totals, "B4", "sum (<B2:B3>)", "$1,500.50")
            return op(), totals.getCellByName("B4").getString()

        # No formula refers to Src yet, so a refusal must not refresh fields.
        for label, op in ops:
            res, shown = run_on_vcl_main(ctx, lambda: _refuse("Plain" + label, op, False, True))
            assert res["status"] == "error" and "now 0" not in res["message"], (label, res)
            if label.startswith("Insert"):
                assert res["code"] == "TABLE_BAND_NOT_INSERTED" and "DDE" in res["message"], (label, res)
            assert shown == "$1,500.50", (label, shown)

        for label, op in ops:
            res, shown = run_on_vcl_main(ctx, lambda: _refuse("Mixed" + label, op, True, False))
            assert res["status"] == "error" and shown == "0", (label, res, shown)
            assert "Mixed" + label in res["message"] and "$1,500.50" in res["message"], (label, res)
    finally:
        TestingFactory.close_doc(doc)


@native_test
@with_native_doc("writer", reuse=False)
def test_table_delete_warns_and_restores_native_formula_on_undo_uno(ctx, doc):
    """Untracked table_delete warns about a referring native formula in another table and restores it across Undo/Redo/Undo."""
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    um = doc.getUndoManager()
    insert_named_table(doc, "Src", 2, 1, {"A1": "10", "A2": "20"})
    summary = insert_named_table(doc, "Sum", 1, 1)
    summary.getCellByName("A1").setFormula("sum <Src.A1:A2>")
    doc.getTextFields().refresh()
    um.clear()

    def _read():
        cell = doc.getTextTables().getByName("Sum").getCellByName("A1")
        return str(cell.getFormula()), str(cell.getString())

    assert run_on_vcl_main(ctx, _read) == ("sum <Src.A1:A2>", "30")

    res = run_on_vcl_main(ctx, lambda: TableDelete().execute_safe(tool_ctx, name="Src"))
    assert res["status"] == "ok", res
    warns = res.get("warnings") or []
    assert any("A1" in w and "Sum" in w for w in warns), res

    def _undo():
        um.undo()
        return _read()

    def _redo():
        um.redo()
        return _read()

    assert run_on_vcl_main(ctx, _undo) == ("sum <Src.A1:A2>", "30")
    assert run_on_vcl_main(ctx, _redo)[0] == "sum <Src.?:?>"
    assert run_on_vcl_main(ctx, _undo) == ("sum <Src.A1:A2>", "30")
