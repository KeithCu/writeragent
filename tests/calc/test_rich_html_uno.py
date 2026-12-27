# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
# Copyright (c) 2026 LibreCalc AI Assistant (Calc integration features, originally MIT)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.

import uno

from plugin.framework.uno_context import enum_has_more
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import (
    TestingFactory,
    execute_calc_tool as _execute_calc_tool,
    note_windows_html_paste_leftover,
    with_native_doc,
)
from com.sun.star.awt import FontWeight
from com.sun.star.frame import DispatchResultState


def _cell_has_bold_text(cell, needle: str) -> bool:
    """Return True if any text portion in *cell* is bold and contains *needle*."""
    top = cell.getText().createEnumeration()
    while enum_has_more(top):
        block = top.nextElement()
        try:
            inner = block.createEnumeration()
        except Exception:
            # Calc cells may not advertise Paragraph; mirror document.get_string_without_... logic.
            portions = [block]
        else:
            portions = []
            while enum_has_more(inner):
                portions.append(inner.nextElement())
            if not portions:
                portions = [block]
        for portion in portions:
            try:
                wv = portion.getPropertyValue("CharWeight")
                ptxt = portion.getString()
                # UNO may use float/enum; BOLD is 150, NORMAL 100 in awt.FontWeight.
                is_bold = wv == FontWeight.BOLD or (wv is not None and float(wv) >= 135.0)
            except (TypeError, ValueError, Exception):
                continue
            if is_bold and needle in ptxt:
                return True
    return False


@native_test
@with_native_doc("calc")
def test_insert_cell_html(ctx, doc):
    active_sheet = doc.getCurrentController().getActiveSheet()
    res = _execute_calc_tool(
        doc,
        ctx,
        "insert_html",
        {
            "cell": "Z99",
            "html": "Plain <b>BoldBit</b> tail",
        },
    )
    assert res.get("status") == "ok", f"insert_html failed: {res}"
    # Kept Writer stays open after paste. Windows defers this suite until after
    # document_research_uno 3/3 (34648929578). Cached leftover_open
    # for later leftover reuse. Do not enum getComponents.
    note_windows_html_paste_leftover()

    cell = active_sheet.getCellByPosition(25, 98)
    s = cell.getString()
    assert "BoldBit" in s and "Plain" in s and "tail" in s, f"unexpected cell string: {s!r}"
    assert _cell_has_bold_text(cell, "BoldBit"), "expected a bold text portion containing BoldBit"


@native_test
@with_native_doc("calc")
def test_insert_cell_html_sheet_prefix_without_switching(ctx, doc):
    sheets = doc.getSheets()
    sheets.insertNewByName("Sheet2", sheets.getCount())
    active = doc.getCurrentController().getActiveSheet()
    assert active.getName() != "Sheet2"
    res = _execute_calc_tool(
        doc,
        ctx,
        "insert_html",
        {"cell": "Sheet2.A1", "html": "<b>remote</b>"},
    )
    assert res.get("status") == "ok", res
    cell = sheets.getByName("Sheet2").getCellByPosition(0, 0)
    assert "remote" in cell.getString()


@native_test
@with_native_doc("calc")
def test_insert_cell_html_is_one_undo_step_uno(ctx, doc):
    from plugin.doc.compound_undo import undo_titles

    sheet = doc.getSheets().getByIndex(0)
    d5 = sheet.getCellByPosition(3, 4)
    d5.setString("old")

    before = undo_titles(doc)
    assert before is not None

    res = _execute_calc_tool(doc, ctx, "insert_html", {"cell": "D5", "html": "<b>new</b>"})
    assert res.get("status") == "ok", res
    assert "new" in d5.getString()

    after = undo_titles(doc)
    assert after is not None
    delta = after[: len(after) - len(before)]
    assert delta == ("WriterAgent: Insert HTML",)

    doc.getUndoManager().undo()
    assert d5.getString() == "old"


@native_test
@with_native_doc("calc")
def test_failed_paste_restores_cell_text_uno(ctx, doc):
    from plugin.calc.rich_html import insert_cell_html_rich
    from plugin.doc.compound_undo import undo_titles
    from plugin.framework.errors import ToolExecutionError

    sheet = doc.getSheets().getByIndex(0)
    d6 = sheet.getCellByPosition(3, 5)
    d6.setString("old")

    before = undo_titles(doc)
    assert before is not None

    class _FailPasteCtrl:
        def __init__(self, inner):
            self._inner = inner

        def insertTransferable(self, _xfer):
            raise RuntimeError("boom")

        def __getattr__(self, name):
            return getattr(self._inner, name)

    class _FailPasteDoc:
        def __init__(self, inner):
            self._inner = inner

        def getCurrentController(self):
            return _FailPasteCtrl(self._inner.getCurrentController())

        def __getattr__(self, name):
            return getattr(self._inner, name)

    try:
        insert_cell_html_rich(_FailPasteDoc(doc), ctx, "D6", "<b>new</b>")
    except ToolExecutionError:
        pass
    else:
        raise AssertionError("Expected ToolExecutionError on failed paste")

    assert d6.getString() == "old"
    assert undo_titles(doc) == before


@native_test
@with_native_doc("calc")
def test_insert_result_into_calc_undo(ctx, doc):
    """Running a script that inserts structured content into Calc can be reverted with Ctrl+Z."""
    from plugin.scripting.python_runner import insert_result_into_calc

    active_sheet = doc.getCurrentController().getActiveSheet()
    primes_result = {
        "title": "Prime Numbers in Range",
        "primes": [
            {"position": 1000, "prime": 7919},
            {"position": 1001, "prime": 7927},
        ],
    }

    insert_result_into_calc(doc, ctx, primes_result)
    # Kept Writer stays open after paste. Windows defers this suite until after
    # document_research_uno 3/3 (34648929578). Cached leftover_open
    # for later leftover reuse. Do not enum getComponents.
    note_windows_html_paste_leftover()
    assert active_sheet.getCellByPosition(0, 0).getString() == "Prime Numbers in Range"
    assert active_sheet.getCellByPosition(0, 2).getString() == "position"
    assert active_sheet.getCellByPosition(1, 2).getString() == "prime"

    um = doc.getUndoManager()
    assert um is not None
    assert um.isUndoPossible() is True

    um.undo()
    assert active_sheet.getCellByPosition(0, 0).getString() == "", "A1 title should revert after single undo"
    assert active_sheet.getCellByPosition(0, 2).getString() == "", "A3 position header should revert after single undo"
    assert active_sheet.getCellByPosition(1, 2).getString() == "", "B3 prime header should revert after single undo"


@native_test
@with_native_doc("calc")
def test_insert_cell_html_reports_replaced_formula(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)
    a1 = sheet.getCellByPosition(0, 0)
    a1.setFormula("=1+2")

    res = _execute_calc_tool(doc, ctx, "insert_html", {"cell": "A1", "html": "<b>x</b>"})
    note_windows_html_paste_leftover()
    assert res.get("status") == "ok", res
    assert res["replaced_text"] == "=1+2"
    assert "x" in a1.getString()

    res_empty = _execute_calc_tool(doc, ctx, "insert_html", {"cell": "B1", "html": "<b>y</b>"})
    assert res_empty.get("status") == "ok", res_empty
    assert "replaced_text" not in res_empty


@native_test
@with_native_doc("calc")
def test_repeated_pastes_open_no_new_frames_uno(ctx, doc):
    from plugin.framework.uno_context import get_desktop

    desktop = get_desktop(ctx)
    res1 = _execute_calc_tool(doc, ctx, "insert_html", {"cell": "C1", "html": "<b>one</b>"})
    assert res1.get("status") == "ok", res1
    note_windows_html_paste_leftover()
    frames_after_first = desktop.getFrames().getCount()

    for idx, html in enumerate(("<i>two</i>", "<u>three</u>"), start=2):
        res = _execute_calc_tool(doc, ctx, "insert_html", {"cell": f"C{idx}", "html": html})
        assert res.get("status") == "ok", res

    assert desktop.getFrames().getCount() == frames_after_first


@native_test(nightly=True)
@with_native_doc("calc")
def test_paste_formatting_does_not_reach_the_next_paste_uno(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)
    cases = [
        ("<p align='center'>centered</p>", "plain_after_center"),
        ("<b><font color='#ff0000' size='7'>big red</font></b>", "plain_after_bold"),
        ("<ul><li>item</li></ul>", "plain_after_list"),
        ("<p dir='rtl'>rtl</p>", "plain_after_rtl"),
        ("<a href='http://x.y/'>link</a>", "plain_after_link"),
    ]
    for row, (styled_html, plain_text) in enumerate(cases):
        r1 = _execute_calc_tool(doc, ctx, "insert_html", {"cell": f"E{row * 2 + 1}", "html": styled_html})
        assert r1.get("status") == "ok", r1
        note_windows_html_paste_leftover()

        if styled_html == "<ul><li>item</li></ul>":
            r_right = _execute_calc_tool(doc, ctx, "insert_html", {"cell": "F1", "html": "<p align='right'>r</p>"})
            assert r_right.get("status") == "ok", r_right
            right_cell = sheet.getCellByPosition(5, 0)
            right_para = right_cell.getText().createEnumeration().nextElement()
            assert int(right_para.getPropertyValue("ParaAdjust")) == 1

        plain_addr = f"E{row * 2 + 2}"
        r2 = _execute_calc_tool(doc, ctx, "insert_html", {"cell": plain_addr, "html": plain_text})
        assert r2.get("status") == "ok", r2

        cell = sheet.getCellByPosition(4, row * 2 + 1)
        assert cell.getString() == plain_text
        para = cell.getText().createEnumeration().nextElement()
        portion = para.createEnumeration().nextElement()
        assert float(portion.getPropertyValue("CharWeight")) == 100.0
        assert float(portion.getPropertyValue("CharHeight")) == 10.0
        assert int(portion.getPropertyValue("CharColor")) == -1
        assert int(para.getPropertyValue("ParaAdjust")) == 0


def _cell_portions(cell) -> list:
    portions = []
    paragraphs = cell.getText().createEnumeration()
    while enum_has_more(paragraphs):
        runs = paragraphs.nextElement().createEnumeration()
        while enum_has_more(runs):
            portions.append(runs.nextElement())
    return portions


def _look(portion) -> tuple:
    return tuple(portion.getPropertyValue(n) for n in ("CharFontName", "CharHeight", "CharColor"))


_GEORGIA = ("Georgia", 16.0, 0xFF0000)


def _assert_look(cell, html: str, styled: dict) -> None:
    """Every run of *cell* has the Georgia look except what *html* styles."""
    name, size, color = _GEORGIA
    for portion in _cell_portions(cell):
        if portion.getPropertyValue("TextPortionType") == "TextField":
            assert portion.getPropertyValue("TextField").getPropertyValue("URL") == "http://x.y/", html
            assert _look(portion)[:2] == (name, size), (html, _look(portion))
            # The link keeps its own color; .xlsx export writes the stored one.
            assert portion.getPropertyValue("CharColor") != color, html
            continue
        text = portion.getString()
        expected = {"CharFontName": name, "CharHeight": size, "CharColor": color, "CharWeight": FontWeight.NORMAL, "CharPosture": "NONE"}
        expected.update(styled.get(text, {}))
        actual = {prop: portion.getPropertyValue(prop) for prop in expected}
        actual["CharPosture"] = actual["CharPosture"].value
        assert actual == expected, (html, text, actual)


@native_test(nightly=True)
@with_native_doc("calc")
def test_insert_cell_html_keeps_the_cell_look_uno(ctx, doc):
    bold = {"CharWeight": FontWeight.BOLD}
    # Each HTML with the runs it styles itself; every other run has the cell's look.
    cases = (
        ("<b>bold</b> rest", {"bold": bold}),
        ("a<br>b", {}),
        ("<a href='http://x.y/'>link</a>", {}),
        ("see <a href='http://x.y/'>link</a>", {}),
        ("<span style='font-size:20pt'>big</span> x", {"big": {"CharHeight": 20.0}}),
        ("<strong>strong</strong> <em>em</em>", {"strong": bold, "em": {"CharPosture": "ITALIC"}}),
        ("<p style='font-size:12pt'>p12</p>", {"p12": {"CharHeight": 12.0}}),
    )
    sheet = doc.getSheets().getByIndex(0)
    for row, (html, styled) in enumerate(cases):
        cell = sheet.getCellByPosition(0, row)
        for prop, value in zip(("CharFontName", "CharHeight", "CharColor"), _GEORGIA):
            cell.setPropertyValue(prop, value)
        res = _execute_calc_tool(doc, ctx, "insert_html", {"cell": f"A{row + 1}", "html": html})
        assert res.get("status") == "ok", res
        note_windows_html_paste_leftover()
        _assert_look(cell, html, styled)
        # Styling that covers the whole content becomes the cell's own.
        if not html.startswith("<p "):
            assert _look(cell) == _GEORGIA, (html, _look(cell))

        # One Undo takes the paste and the restored look back together.
        doc.getUndoManager().undo()
        assert cell.getString() == "" and _look(cell) == _GEORGIA, (html, cell.getString(), _look(cell))


@native_test
@with_native_doc("calc")
def test_insert_cell_html_keeps_the_fill_uno(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)
    white, blue = 0xFFFFFF, 0x1F3864
    for row, html in enumerate(("Q1 <i>total</i>", "42")):
        cell = sheet.getCellByPosition(0, row)
        cell.setPropertyValue("CharColor", white)
        cell.setPropertyValue("CellBackColor", blue)
        res = _execute_calc_tool(doc, ctx, "insert_html", {"cell": f"A{row + 1}", "html": html})
        assert res.get("status") == "ok", res
        note_windows_html_paste_leftover()
        assert (cell.getPropertyValue("CellBackColor"), cell.getPropertyValue("CharColor")) == (blue, white), html
        assert all(p.getPropertyValue("CharColor") == white for p in _cell_portions(cell)), html


_KEPT_PROPS = ("NumberFormat", "HoriJustify", "VertJustify", "IsTextWrapped", "BottomBorder2", "CellProtection", "CellBackColor", "CharUnderline", "CharStrikeout")


def _kept_values(cell) -> dict:
    values = {name: cell.getPropertyValue(name) for name in _KEPT_PROPS}
    values["HoriJustify"] = values["HoriJustify"].value
    return values


@native_test
@with_native_doc("calc")
def test_insert_cell_html_keeps_the_cell_attributes_uno(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)
    line = uno.createUnoStruct("com.sun.star.table.BorderLine2")
    line.OuterLineWidth = line.LineWidth = 50
    unlocked = uno.createUnoStruct("com.sun.star.util.CellProtection")
    unlocked.IsLocked = False
    # Each HTML with the displayed text and the one attribute it sets itself.
    cases = (
        ("Q1 <i>total</i>", "Q1 total", None),
        ("42", "42.00", None),
        ("2024-03-04", "2024-03-04", "NumberFormat"),
        ("<p align='center'>mid</p>", "mid", "HoriJustify"),
    )
    for row, (html, shown, own) in enumerate(cases):
        cell = sheet.getCellByPosition(0, row)
        cell.setString("old")
        for name, value in (
            ("NumberFormat", 4),
            ("HoriJustify", uno.Enum("com.sun.star.table.CellHoriJustify", "RIGHT")),
            ("VertJustify", 2),
            ("IsTextWrapped", True),
            ("BottomBorder2", line),
            ("CellProtection", unlocked),
            ("CellBackColor", 0x1F3864),
            ("CharUnderline", 1),
            ("CharStrikeout", 1),
        ):
            cell.setPropertyValue(name, value)
        # Read back: LibreOffice rounds a border width.
        before = _kept_values(cell)

        res = _execute_calc_tool(doc, ctx, "insert_html", {"cell": f"A{row + 1}", "html": html})
        assert res.get("status") == "ok", res
        note_windows_html_paste_leftover()
        after = _kept_values(cell)
        assert cell.getString() == shown, (html, cell.getString())
        assert {n: v for n, v in after.items() if n != own} == {n: v for n, v in before.items() if n != own}, html
        if own == "HoriJustify":
            assert after[own] == "CENTER"

        # One Undo brings back the old text and all the attributes.
        doc.getUndoManager().undo()
        assert cell.getString() == "old" and _kept_values(cell) == before, html

    plain = sheet.getCellByPosition(2, 0)
    res = _execute_calc_tool(doc, ctx, "insert_html", {"cell": "C1", "html": "<a href='http://x.y/'>link</a>"})
    assert res.get("status") == "ok", res
    field = _cell_portions(plain)[0].getPropertyValue("TextField")
    assert field.getPropertyValue("URL") == "http://x.y/"
    assert _cell_portions(plain)[0].getPropertyValue("CharUnderline") == 1
    assert plain.getPropertyValue("CharUnderline") == 0


@native_test
@with_native_doc("calc")
def test_insert_cell_html_other_cells_do_not_take_the_anchor_look_uno(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)
    anchor = sheet.getCellByPosition(0, 4)
    anchor.setPropertyValue("CharColor", 0xFFFFFF)
    anchor.setPropertyValue("CharWeight", FontWeight.BOLD)
    html = "<table><tr><td>a</td><td><b>b</b></td></tr></table>"
    res = _execute_calc_tool(doc, ctx, "insert_html", {"cell": "A5", "html": html})
    assert res.get("status") == "ok", res
    note_windows_html_paste_leftover()
    # The table lands one row below the anchor.
    for column, weight in ((0, FontWeight.NORMAL), (1, FontWeight.BOLD)):
        portion = _cell_portions(sheet.getCellByPosition(column, 5))[0]
        assert (portion.getPropertyValue("CharColor"), portion.getPropertyValue("CharWeight")) == (-1, weight), column

    # A second paragraph goes into the cell below the anchor.
    anchor = sheet.getCellByPosition(2, 4)
    anchor.setPropertyValue("CharColor", 0xFFFFFF)
    anchor.setPropertyValue("CharWeight", FontWeight.BOLD)
    res = _execute_calc_tool(doc, ctx, "insert_html", {"cell": "C5", "html": "<p>Title</p><p>detail</p>"})
    assert res.get("status") == "ok", res
    for row, text, look in ((4, "Title", (0xFFFFFF, FontWeight.BOLD)), (5, "detail", (-1, FontWeight.NORMAL))):
        portion = _cell_portions(sheet.getCellByPosition(2, row))[0]
        assert portion.getString() == text
        assert (portion.getPropertyValue("CharColor"), portion.getPropertyValue("CharWeight")) == look, text


@native_test
@with_native_doc("calc")
def test_insert_cell_html_in_untouched_cell_uno(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)
    plain = sheet.getCellByPosition(5, 20)
    font = plain.getPropertyValue("CharFontName")
    height = sheet.getRows().getByIndex(20).getPropertyValue("Height")
    # A cell with another look first, so the hidden Writer is reused after it.
    other = sheet.getCellByPosition(0, 0)
    other.setPropertyValue("CharHeight", 16.0)
    other.setPropertyValue("CharFontName", "Georgia")
    res = _execute_calc_tool(doc, ctx, "insert_html", {"cell": "A1", "html": "<b>x</b> y"})
    assert res.get("status") == "ok", res
    note_windows_html_paste_leftover()

    for row, html in enumerate(("42", "<b>bold</b> rest", "<a href='http://x.y/'>link</a>"), start=10):
        cell = sheet.getCellByPosition(2, row)
        res = _execute_calc_tool(doc, ctx, "insert_html", {"cell": f"C{row + 1}", "html": html})
        assert res.get("status") == "ok", res
        # The exact name: .xlsx export writes a fallback list as one unknown font.
        assert cell.getPropertyValue("CharFontName") == font, (html, cell.getPropertyValue("CharFontName"))
        for portion in _cell_portions(cell):
            assert _look(portion)[:2] == (font, 10.0), (html, _look(portion))
        # A link field is a little taller than plain text, but not as tall as a 12 point line.
        limit = height * 1.15 if html.startswith("<a ") else height + 1
        assert sheet.getRows().getByIndex(row).getPropertyValue("Height") < limit, html


@native_test
def test_manage_changes_survives_unclearable_paste_writer_uno(ctx):
    from unittest.mock import patch


    from plugin.calc import rich_html
    from plugin.framework.errors import ToolExecutionError
    from plugin.framework.uno_context import get_service_manager
    from plugin.tests.testing_utils import TestingFactory

    with (
        # LibreOffice refuses the AcceptTrackedChanges dispatch on a hidden document, which the SUCCESS assert below needs.
        TestingFactory.native_doc(ctx, "writer", hidden=False, reuse=False) as writer_doc,
        TestingFactory.native_doc(ctx, "calc") as calc_doc,
    ):
        writer_doc.getText().setString("keep")
        with patch.object(rich_html, "clear_writer_body", return_value=False):
            try:
                rich_html.insert_cell_html_rich(calc_doc, ctx, "A1", "<b>x</b>")
            except ToolExecutionError:
                pass
            else:
                raise AssertionError("Expected ToolExecutionError when Writer cannot be emptied")
            finally:
                note_windows_html_paste_leftover()

        dispatcher = get_service_manager(ctx).createInstanceWithContext(
            "com.sun.star.frame.DispatchHelper", ctx
        )
        frame = writer_doc.getCurrentController().getFrame()
        for _idx in range(2):
            result = dispatcher.executeDispatch(frame, ".uno:AcceptTrackedChanges", "", 0, ())
            assert result.State == DispatchResultState.SUCCESS, result
        assert writer_doc.getText().getString() == "keep"


@native_test
@with_native_doc("calc")
def test_insert_cell_html_escaped_tag_stays_text_uno(ctx, doc):
    sheet = doc.getCurrentController().getActiveSheet()
    res = _execute_calc_tool(
        doc,
        ctx,
        "insert_html",
        {"cell": "A1", "html": "&lt;b&gt;literal&lt;/b&gt;"},
    )
    assert res.get("status") == "ok", res
    note_windows_html_paste_leftover()
    assert sheet.getCellByPosition(0, 0).getString() == "<b>literal</b>"


@native_test
def test_insert_cell_html_other_sheet_keeps_active_sheet_and_selection_uno(ctx):
    with TestingFactory.native_doc(ctx, doc_type="calc", hidden=False) as doc:
        sheets = doc.getSheets()
        sales = sheets.getByIndex(0)
        sales.setName("Sales")
        sheets.insertNewByName("Costs", 1)
        costs = sheets.getByName("Costs")

        ctrl = doc.getCurrentController()
        ctrl.setActiveSheet(sales)
        ctrl.select(sales.getCellRangeByName("C3"))

        res = _execute_calc_tool(
            doc,
            ctx,
            "insert_html",
            {"cell": "Costs.A1", "html": "<table><tr><td>H1</td><td>H2</td></tr><tr><td>1</td><td>2</td></tr></table>"},
        )
        note_windows_html_paste_leftover()
        assert res.get("status") == "ok", res
        assert ctrl.getActiveSheet().getName() == "Sales"
        sel_addr = ctrl.getSelection().getRangeAddress()
        assert (sel_addr.Sheet, sel_addr.StartColumn, sel_addr.StartRow) == (0, 2, 2)
        assert costs.getCellRangeByName("A1").getString() == ""
        assert costs.getCellRangeByName("A2").getString() == "H1"
