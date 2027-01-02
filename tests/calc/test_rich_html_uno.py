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

from plugin.doc.text_helpers import iter_elements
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
        insert_cell_html_rich(
            _FailPasteDoc(doc), ctx, "D6", "<table><tr><td><b>new</b></td></tr></table>"
        )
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
    return [portion for para in iter_elements(cell.getText().createEnumeration()) for portion in iter_elements(para.createEnumeration())]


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

    formats = doc.getNumberFormats()
    locale = doc.getPropertyValue("CharLocale")
    two_decimals = formats.queryKey("#,##0.00", locale, False)
    if two_decimals == -1:
        two_decimals = formats.addNew("#,##0.00", locale)
    pct = sheet.getCellByPosition(3, 0)
    pct.setPropertyValue("NumberFormat", two_decimals)
    res = _execute_calc_tool(doc, ctx, "insert_html", {"cell": "D1", "html": "50%"})
    assert res.get("status") == "ok", res
    assert "%" in pct.getString(), pct.getString()
    whole = sheet.getCellByPosition(4, 0)
    whole.setPropertyValue("NumberFormat", two_decimals)
    res = _execute_calc_tool(doc, ctx, "insert_html", {"cell": "E1", "html": "5"})
    assert res.get("status") == "ok", res
    assert int(whole.getPropertyValue("NumberFormat")) == two_decimals
    formula = sheet.getCellByPosition(5, 0)
    res = _execute_calc_tool(doc, ctx, "insert_html", {"cell": "F1", "html": "<b>=1+1</b>"})
    assert res.get("status") == "ok", res
    assert formula.getValue() == 2.0
    assert formats.getByKey(int(formula.getPropertyValue("NumberFormat"))).getPropertyValue("FormatString") != "@"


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

    # A plain later paragraph over a cell that already has a look gets Default.
    below = sheet.getCellByPosition(4, 5)
    below.setString("total")
    below.setPropertyValue("CharWeight", FontWeight.BOLD)
    below.setPropertyValue("CharColor", 0xFF0000)
    res = _execute_calc_tool(doc, ctx, "insert_html", {"cell": "E5", "html": "<p>a</p><p>plain</p>"})
    assert res.get("status") == "ok", res
    portion = _cell_portions(below)[0]
    assert portion.getString() == "plain"
    assert (portion.getPropertyValue("CharColor"), portion.getPropertyValue("CharWeight")) == (-1, FontWeight.NORMAL)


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


@native_test
@with_native_doc("calc")
def test_insert_cell_html_other_cells_keep_clean_font_name_uno(ctx, doc):
    import re
    import tempfile
    import zipfile
    from pathlib import Path

    from plugin.framework.uno_context import create_property_value

    sheet = doc.getSheets().getByIndex(0)
    default_font = sheet.getCellByPosition(0, 0).getPropertyValue("CharFontName")

    r1 = _execute_calc_tool(doc, ctx, "insert_html", {"cell": "A1", "html": "<p>Title</p><p>detail</p>"})
    assert r1.get("status") == "ok", r1
    note_windows_html_paste_leftover()

    r2 = _execute_calc_tool(
        doc,
        ctx,
        "insert_html",
        {"cell": "C1", "html": "<table><tr><td>h1</td><td><b>h2</b></td></tr><tr><td>v1</td><td>v2</td></tr></table>"},
    )
    assert r2.get("status") == "ok", r2

    for coord in ((0, 0), (0, 1), (2, 1), (3, 1), (2, 2), (3, 2)):
        cell = sheet.getCellByPosition(*coord)
        assert cell.getPropertyValue("CharFontName") == default_font, (coord, cell.getPropertyValue("CharFontName"))
        for portion in _cell_portions(cell):
            assert portion.getPropertyValue("CharFontName") == default_font, (coord, portion.getPropertyValue("CharFontName"))

    with tempfile.TemporaryDirectory() as tmp:
        xlsx = Path(tmp) / "clean_font.xlsx"
        doc.storeToURL(xlsx.resolve().as_uri(), (create_property_value("FilterName", "Calc MS Excel 2007 XML"),))
        with zipfile.ZipFile(xlsx) as zf:
            styles = zf.read("xl/styles.xml").decode("utf-8", errors="replace")
        fonts = re.findall(r'<name val="([^"]*)"', styles)
        assert fonts and all(";" not in name for name in fonts), fonts


@native_test
@with_native_doc("calc")
def test_insert_cell_html_protected_sheet_keeps_unlocked_and_merged_uno(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)
    unlocked = uno.createUnoStruct("com.sun.star.util.CellProtection")
    unlocked.IsLocked = False

    d5 = sheet.getCellRangeByName("D5")
    d5.setString("old")
    d5.setPropertyValue("CellProtection", unlocked)
    d5.setPropertyValue("CellBackColor", 0x1F3864)
    d5.setPropertyValue("CharColor", 0xFFFFFF)

    d6 = sheet.getCellRangeByName("D6")
    d6.setPropertyValue("CellProtection", unlocked)

    d7 = sheet.getCellRangeByName("D7")
    d7.setPropertyValue("CellProtection", unlocked)
    d7.setPropertyValue("NumberFormat", 4)

    d8_e8 = sheet.getCellRangeByName("D8:E8")
    d8_e8.merge(True)
    d8_e8.setPropertyValue("CellProtection", unlocked)
    sheet.getCellRangeByName("D8").setString("oldm")

    sheet.getCellRangeByName("D9:D10").setPropertyValue("CellProtection", unlocked)
    sheet.getCellRangeByName("D11:D15").setPropertyValue("CellProtection", unlocked)
    # Locked merged range below unlocked input cell H4.
    h5_i5 = sheet.getCellRangeByName("H5:I5")
    h5_i5.merge(True)
    sheet.getCellRangeByName("H5").setString("lockedmerge")
    h4 = sheet.getCellRangeByName("H4")
    h4.setString("keep")
    h4.setPropertyValue("CellProtection", unlocked)

    # Estimated 2x3 footprint unlocked; real pasted width of the staggered colspan table reaches column L (locked).
    j4 = sheet.getCellRangeByName("J4")
    j4.setString("keep")
    sheet.getCellRangeByName("J4:K6").setPropertyValue("CellProtection", unlocked)

    last_row = sheet.getRows().getCount()
    sheet.getCellByPosition(2, last_row - 1).setPropertyValue("CellProtection", unlocked)

    sheet.protect("secret")
    try:
        r1 = _execute_calc_tool(doc, ctx, "insert_html", {"cell": "D5", "html": "<b>ok</b>"})
        assert r1.get("status") == "ok", r1
        note_windows_html_paste_leftover()
        assert d5.getPropertyValue("CellProtection").IsLocked is False
        assert d5.getPropertyValue("CellBackColor") == 0x1F3864
        assert d5.getPropertyValue("CharColor") == 0xFFFFFF
        assert _cell_has_bold_text(d5, "ok")
        doc.getUndoManager().undo()
        assert d5.getString() == "old"
        assert d5.getPropertyValue("CellProtection").IsLocked is False
        doc.getUndoManager().redo()
        assert d5.getString() == "ok"

        w1 = _execute_calc_tool(doc, ctx, "write_range", {"range": ["D5"], "values": "again"})
        assert w1.get("status") == "ok", w1
        assert d5.getString() == "again"

        r2 = _execute_calc_tool(doc, ctx, "insert_html", {"cell": "D6", "html": "a<br>b <a href='http://x.y/'>lnk</a>"})
        assert r2.get("status") == "ok", r2
        assert d6.getPropertyValue("CellProtection").IsLocked is False
        # Calc appends a trailing space after an inserted URL TextField.
        assert d6.getString() == "a\nb lnk ", repr(d6.getString())
        fields = [
            p.getPropertyValue("TextField")
            for p in _cell_portions(d6)
            if p.getPropertyValue("TextPortionType") == "TextField"
        ]
        assert len(fields) == 1 and fields[0].getPropertyValue("URL") == "http://x.y/"

        r3 = _execute_calc_tool(doc, ctx, "insert_html", {"cell": "D7", "html": "42"})
        assert r3.get("status") == "ok", r3
        assert d7.getPropertyValue("CellProtection").IsLocked is False
        assert d7.getString() == "42.00"

        r4 = _execute_calc_tool(doc, ctx, "insert_html", {"cell": "D8", "html": "<b>keep</b>"})
        assert r4.get("status") == "ok", r4
        assert d8_e8.getIsMerged() is True
        assert sheet.getCellRangeByName("D8").getPropertyValue("CellProtection").IsLocked is False
        assert _cell_has_bold_text(sheet.getCellRangeByName("D8"), "keep")

        r5 = _execute_calc_tool(doc, ctx, "insert_html", {"cell": "D9", "html": "<p>one</p><p>two</p>"})
        assert r5.get("status") == "ok", r5
        assert sheet.getCellRangeByName("D9").getString() == "one"
        assert sheet.getCellRangeByName("D10").getString() == "two"
        assert sheet.getCellRangeByName("D9").getPropertyValue("CellProtection").IsLocked is False
        assert sheet.getCellRangeByName("D10").getPropertyValue("CellProtection").IsLocked is False

        # Date format is preserved via FormulaLocal; apostrophe and "=" stay literal text.
        d11 = sheet.getCellRangeByName("D11")
        assert _execute_calc_tool(doc, ctx, "insert_html", {"cell": "D11", "html": "12/31/2026"})["status"] == "ok"
        assert d11.getString() == "12/31/26"
        assert d11.getPropertyValue("CellProtection").IsLocked is False

        d12 = sheet.getCellRangeByName("D12")
        assert _execute_calc_tool(doc, ctx, "insert_html", {"cell": "D12", "html": "<b>42</b>"})["status"] == "ok"
        assert d12.getValue() == 42.0
        assert d12.getPropertyValue("CharWeight") == FontWeight.BOLD
        assert d12.getPropertyValue("CellProtection").IsLocked is False

        d13 = sheet.getCellRangeByName("D13")
        assert _execute_calc_tool(doc, ctx, "insert_html", {"cell": "D13", "html": "'x"})["status"] == "ok"
        assert d13.getString() == "'x"

        d14 = sheet.getCellRangeByName("D14")
        assert _execute_calc_tool(doc, ctx, "insert_html", {"cell": "D14", "html": "=1+1"})["status"] == "ok"
        assert d14.getString() == "=1+1"

        # Non-BMP emoji run colors the whole span (UTF-16 cursor units).
        d15 = sheet.getCellRangeByName("D15")
        assert (
            _execute_calc_tool(
                doc,
                ctx,
                "insert_html",
                {"cell": "D15", "html": '<span style="color:#ff0000">\U0001F600\U0001F600\U0001F600\U0001F600</span> t'},
            )["status"]
            == "ok"
        )
        d15_portions = [(p.getString(), p.getPropertyValue("CharColor")) for p in _cell_portions(d15)]
        assert d15_portions == [("\U0001F600" * 4, 0xFF0000), (" t", -1)], d15_portions

        # A table or multi-paragraph paste reaching a locked range refuses with CELLS_PROTECTED
        # without clearing the unlocked anchor or unmerging the locked cells.
        r_locked = _execute_calc_tool(
            doc, ctx, "insert_html", {"cell": "H4", "html": "<table><tr><td>h1</td><td>h2</td></tr></table>"}
        )
        assert r_locked.get("status") == "error" and r_locked.get("code") == "CELLS_PROTECTED", r_locked
        assert "$H$4:$I$5" in r_locked.get("message", ""), r_locked
        assert h4.getString() == "keep"
        assert h5_i5.getIsMerged() is True
        assert sheet.getCellRangeByName("H5").getString() == "lockedmerge"

        r_para_locked = _execute_calc_tool(
            doc, ctx, "insert_html", {"cell": "H4", "html": "<p>one</p><p>two</p>"}
        )
        assert r_para_locked.get("status") == "error" and r_para_locked.get("code") == "CELLS_PROTECTED", r_para_locked
        assert h4.getString() == "keep"
        assert h5_i5.getIsMerged() is True
        assert sheet.getCellRangeByName("H5").getString() == "lockedmerge"

        # A staggered colspan table whose real range exceeds the 2x3 estimate is caught after paste without clearing J4.
        staggered = "<table><tr><td colspan=2>a</td><td>b</td></tr><tr><td>c</td><td colspan=2>d</td></tr></table>"
        r_over = _execute_calc_tool(doc, ctx, "insert_html", {"cell": "J4", "html": staggered})
        assert r_over.get("status") == "error" and r_over.get("code") == "CELLS_PROTECTED", r_over
        assert j4.getString() == "keep"

        # Clamped footprint at the last row succeeds without IndexOutOfBoundsException.
        r_edge = _execute_calc_tool(doc, ctx, "insert_html", {"cell": f"C{last_row}", "html": "<p>a</p><p>b</p>"})
        assert r_edge.get("status") == "ok", r_edge
        assert sheet.getCellByPosition(2, last_row - 1).getString() == "a"
    finally:
        sheet.unprotect("secret")


@native_test
@with_native_doc("calc")
def test_insert_cell_html_keeps_merged_cells_uno(ctx, doc):
    sheet = doc.getSheets().getByIndex(0)

    m1 = sheet.getCellRangeByName("F1:G2")
    m1.merge(True)
    f1 = sheet.getCellRangeByName("F1")
    f1.setString("merged")
    r1 = _execute_calc_tool(doc, ctx, "insert_html", {"cell": "F1", "html": "<b>new</b>"})
    assert r1.get("status") == "ok", r1
    note_windows_html_paste_leftover()
    assert m1.getIsMerged() is True
    assert _cell_has_bold_text(f1, "new")
    doc.getUndoManager().undo()
    assert m1.getIsMerged() is True
    assert f1.getString() == "merged"

    m2 = sheet.getCellRangeByName("F5:G5")
    m2.merge(True)
    r2 = _execute_calc_tool(doc, ctx, "insert_html", {"cell": "F5", "html": "<p>a</p><p>b</p>"})
    assert r2.get("status") == "ok", r2
    assert m2.getIsMerged() is True
    assert sheet.getCellRangeByName("F5").getString() == "a"
    assert sheet.getCellRangeByName("F6").getString() == "b"

    m3 = sheet.getCellRangeByName("F9:G9")
    m3.merge(True)
    r3 = _execute_calc_tool(doc, ctx, "insert_html", {"cell": "F8", "html": "<p>top</p><p>bot</p>"})
    assert r3.get("status") == "ok", r3
    assert m3.getIsMerged() is True
    assert sheet.getCellRangeByName("F8").getString() == "top"
    assert sheet.getCellRangeByName("F9").getString() == "bot"
    doc.getUndoManager().undo()
    assert m3.getIsMerged() is True
    assert sheet.getCellRangeByName("F8").getString() == ""
    assert sheet.getCellRangeByName("F9").getString() == ""

    # Leave merged range unmerged when the paste wrote into a covered cell so text stays visible.
    m4 = sheet.getCellRangeByName("F12:G12")
    m4.merge(True)
    r4 = _execute_calc_tool(
        doc, ctx, "insert_html", {"cell": "F11", "html": "<table><tr><td>h1</td><td>h2</td></tr></table>"}
    )
    assert r4.get("status") == "ok", r4
    assert m4.getIsMerged() is False
    assert sheet.getCellRangeByName("F12").getString() == "h1"
    assert sheet.getCellRangeByName("G12").getString() == "h2"

    # Clamped colspan-first table keeps a merge under column 2+ intact.
    m5 = sheet.getCellRangeByName("L4:M4")
    m5.merge(True)
    r5 = _execute_calc_tool(
        doc,
        ctx,
        "insert_html",
        {"cell": "K1", "html": "<table><tr><td colspan=2>T</td></tr><tr><td>a</td><td>b</td></tr><tr><td>c</td><td>d</td></tr></table>"},
    )
    assert r5.get("status") == "ok", r5
    assert m5.getIsMerged() is True

    # Pasting at the sheet's last row or last column clips instead of raising.
    last_row = sheet.getRows().getCount()
    r_last_row = _execute_calc_tool(doc, ctx, "insert_html", {"cell": f"A{last_row}", "html": "<p>a</p><p>b</p>"})
    assert r_last_row.get("status") == "ok", r_last_row
    assert sheet.getCellByPosition(0, last_row - 1).getString() == "a"

    r_last_col = _execute_calc_tool(
        doc, ctx, "insert_html", {"cell": "XFD5", "html": "<table><tr><td>h1</td><td>h2</td></tr></table>"}
    )
    assert r_last_col.get("status") == "ok", r_last_col

    # Unprotected paste cutting through an array formula fails and keeps the anchor text.
    sheet.getCellRangeByName("O5").setString("keep")
    sheet.getCellRangeByName("O6:P7").setArrayFormula("=1+1")
    r_arr = _execute_calc_tool(
        doc, ctx, "insert_html", {"cell": "O5", "html": "<table><tr><td>a</td><td>b</td></tr></table>"}
    )
    assert r_arr.get("status") == "error", r_arr
    assert sheet.getCellRangeByName("O5").getString() == "keep"


@native_test
@with_native_doc("calc")
def test_insert_html_on_array_cell_is_refused_uno(ctx, doc):
    """insert_html on a cell of an array formula answers an error and leaves the array intact."""
    sheet = doc.getSheets().getByIndex(0)
    for r in range(8):
        sheet.getCellByPosition(1, r + 1).setValue(r + 1)
        sheet.getCellByPosition(2, r + 1).setValue((r + 1) * 10)
    sheet.getCellRangeByName("G2:G9").setArrayFormula("=B2:B9+C2:C9")
    doc.calculateAll()
    before_formulas = sheet.getCellRangeByName("G2:G9").getFormulaArray()
    before_data = sheet.getCellRangeByName("G2:G9").getDataArray()

    res = _execute_calc_tool(doc, ctx, "insert_html", {"cell": "G4", "html": "<p>nope</p>"})
    assert res.get("status") == "error", res
    assert "is part of array" in (res.get("message") or ""), res
    assert sheet.getCellRangeByName("G2:G9").getFormulaArray() == before_formulas
    assert sheet.getCellRangeByName("G2:G9").getDataArray() == before_data


@native_test
@with_native_doc("calc")
def test_insert_html_array_footprint_and_one_cell_array_uno(ctx, doc):
    """A multi-row HTML paste refuses an array in the footprint; a one-cell array may be replaced."""
    sheet = doc.getSheets().getByIndex(0)
    for r in range(8):
        sheet.getCellByPosition(1, r + 1).setValue(r + 1)
        sheet.getCellByPosition(2, r + 1).setValue((r + 1) * 10)
    sheet.getCellRangeByName("J2:J9").setArrayFormula("=B2:B9+C2:C9")
    sheet.getCellRangeByName("G2:G3").setArrayFormula("=B2:B3+C2:C3")
    doc.calculateAll()
    j_before = sheet.getCellRangeByName("J2:J9").getFormulaArray()
    g_before = sheet.getCellRangeByName("G2:G3").getFormulaArray()

    two = _execute_calc_tool(doc, ctx, "insert_html", {"cell": "J1", "html": "<p>a</p><p>b</p>"})
    assert two.get("status") == "error", two
    assert "J2 is part of array J2:J9" in (two.get("message") or ""), two
    assert sheet.getCellRangeByName("J2:J9").getFormulaArray() == j_before

    three = _execute_calc_tool(doc, ctx, "insert_html", {"cell": "G1", "html": "<p>a</p><p>b</p><p>c</p>"})
    assert three.get("status") == "error", three
    assert "G2 is part of array G2:G3" in (three.get("message") or ""), three
    assert sheet.getCellRangeByName("G2:G3").getFormulaArray() == g_before

    sheet.getCellRangeByName("J1").setArrayFormula("=SUM(B2:B4*C2:C4)")
    doc.calculateAll()
    one = _execute_calc_tool(doc, ctx, "insert_html", {"cell": "J1", "html": "<p><b>Total</b> x</p>"})
    assert one.get("status") == "ok", one
    assert not str(sheet.getCellRangeByName("J1").getFormula()).startswith("{=")
    assert "Total" in sheet.getCellRangeByName("J1").getString()


@native_test
@with_native_doc("calc")
def test_insert_html_nested_table_refuses_array_below_uno(ctx, doc):
    """A nested-table paste refuses an array in the extra rows that nested table occupies."""
    sheet = doc.getSheets().getByIndex(0)
    sheet.getCellRangeByName("A1").setString("keep")
    sheet.getCellRangeByName("A3:A4").setArrayFormula("=1+1")
    doc.calculateAll()
    before = sheet.getCellRangeByName("A3:A4").getFormulaArray()
    html = (
        "<table><tr><td>"
        "<table><tr><td>n1</td></tr><tr><td>n2</td></tr><tr><td>n3</td></tr></table>"
        "</td></tr></table>"
    )
    res = _execute_calc_tool(doc, ctx, "insert_html", {"cell": "A1", "html": html})
    assert res.get("status") == "error", res
    assert "A3 is part of array A3:A4" in (res.get("message") or ""), res
    assert sheet.getCellRangeByName("A1").getString() == "keep"
    assert sheet.getCellRangeByName("A3:A4").getFormulaArray() == before


@native_test
@with_native_doc("calc")
def test_insert_html_nested_table_array_footprint_uno(ctx, doc):
    """Nested-table pastes refuse arrays the expanded rows reach and allow arrays just below a flattened paste."""
    sheet = doc.getSheets().getByIndex(0)
    nested = "<table><tr><td>n1</td></tr><tr><td>n2</td></tr><tr><td>n3</td></tr></table>"
    inner = "<table><tr><td>m1</td></tr><tr><td>m2</td></tr></table>"
    bullets = (
        "<table><tr><td>"
        "<table><tr><td><ul><li>a</li><li>b</li><li>c</li></ul></td></tr>"
        "<tr><td>d</td></tr></table>"
        "</td></tr></table>"
    )
    cases = (
        (bullets, "A5:A6", True),
        ("<table><tr><td>" + nested + "<p>mid</p>" + inner + "</td></tr></table>", "A6:A7", True),
        ("<table><tr><td><br>" + nested + "</td></tr></table>", "A4:A5", False),
        (
            "<table><tr><td>f</td></tr></table>"
            "<table><tr><td>" + nested + "</td></tr></table>",
            "A5:A6",
            False,
        ),
    )
    for html, array_range, refused in cases:
        sheet.getCellRangeByName("A1:A20").clearContents(1023)
        sheet.getCellRangeByName("A1").setString("keep")
        sheet.getCellRangeByName(array_range).setArrayFormula("=1+1")
        doc.calculateAll()
        before = sheet.getCellRangeByName(array_range).getFormulaArray()
        res = _execute_calc_tool(doc, ctx, "insert_html", {"cell": "A1", "html": html})
        if refused:
            assert res.get("status") == "error", res
            assert "is part of array" in (res.get("message") or ""), res
            assert sheet.getCellRangeByName("A1").getString() == "keep"
        else:
            assert res.get("status") == "ok", res
        assert sheet.getCellRangeByName(array_range).getFormulaArray() == before, array_range


@native_test
@with_native_doc("calc")
def test_insert_html_aligned_table_keeps_content_and_refuses_array_uno(ctx, doc):
    """Top-level aligned tables take the paste path, preserve rows, and guard arrays."""
    sheet = doc.getSheets().getByIndex(0)
    for align, cells in (("left", ("L1", "L2")), ("right", ("R1", "R2"))):
        sheet.getCellRangeByName("A1:D10").clearContents(1023)
        html = f'<table align="{align}"><tr><td>{cells[0]}</td></tr><tr><td>{cells[1]}</td></tr></table><p>z</p>'
        res = _execute_calc_tool(doc, ctx, "insert_html", {"cell": "A1", "html": html})
        note_windows_html_paste_leftover()
        assert res.get("status") == "ok", res
        assert [sheet.getCellByPosition(0, r).getString() for r in range(3)] == [cells[0], cells[1], "z"]

    sheet.getCellRangeByName("A1:D10").clearContents(1023)
    res_last = _execute_calc_tool(
        doc,
        ctx,
        "insert_html",
        {"cell": "A1", "html": '<p>a</p><table align="left"><tr><td>L1</td></tr><tr><td>L2</td></tr></table>'},
    )
    assert res_last.get("status") == "ok", res_last
    assert [sheet.getCellByPosition(0, r).getString() for r in range(3)] == ["a", "L1", "L2"]

    sheet.getCellRangeByName("A1:D10").clearContents(1023)
    sheet.getCellRangeByName("A1").setString("keep")
    sheet.getCellRangeByName("A2:A3").setArrayFormula("=1+1")
    doc.calculateAll()
    before = sheet.getCellRangeByName("A2:A3").getFormulaArray()
    res = _execute_calc_tool(
        doc, ctx, "insert_html", {"cell": "A1", "html": '<table align="left"><tr><td>L1</td></tr><tr><td>L2</td></tr></table><p>z</p>'}
    )
    assert res.get("status") == "error", res
    assert "is part of array" in (res.get("message") or ""), res
    assert sheet.getCellRangeByName("A1").getString() == "keep"
    assert sheet.getCellRangeByName("A2:A3").getFormulaArray() == before

    sheet.getCellRangeByName("A1:D10").clearContents(1023)
    sheet.getCellRangeByName("A1").setString("keep")
    sheet.getCellRangeByName("C2:C3").setArrayFormula("=1+1")
    doc.calculateAll()
    before_wide = sheet.getCellRangeByName("C2:C3").getFormulaArray()
    wide_html = (
        '<table align="left"><tr><td>a</td><td>b</td><td>c</td></tr>'
        "<tr><td>d</td><td>e</td><td>f</td></tr></table><p>z</p>"
    )
    res_wide = _execute_calc_tool(doc, ctx, "insert_html", {"cell": "A1", "html": wide_html})
    assert res_wide.get("status") == "error", res_wide
    assert "is part of array" in (res_wide.get("message") or ""), res_wide
    assert sheet.getCellRangeByName("A1").getString() == "keep"
    assert sheet.getCellRangeByName("C2:C3").getFormulaArray() == before_wide


@native_test
@with_native_doc("calc")
def test_insert_html_lone_aligned_table_keeps_content_uno(ctx, doc):
    """A lone aligned table is not dropped by Writer's Backspace copy heuristic."""
    sheet = doc.getSheets().getByIndex(0)
    left = '<table align="left"><tr><td>L1</td></tr><tr><td>L2</td></tr></table>'
    right = '<table align="right"><tr><td>R1</td></tr><tr><td>R2</td></tr></table>'
    for html, expected in (
        (left, ["L1", "L2"]),
        (right, ["R1", "R2"]),
        (left + right, ["L1", "L2", "R1", "R2"]),
    ):
        sheet.getCellRangeByName("A1:D10").clearContents(1023)
        res = _execute_calc_tool(doc, ctx, "insert_html", {"cell": "A1", "html": html})
        note_windows_html_paste_leftover()
        assert res.get("status") == "ok", (html, res)
        assert [sheet.getCellByPosition(0, r).getString() for r in range(len(expected))] == expected


@native_test
@with_native_doc("calc")
def test_insert_html_aligned_nested_table_refuses_array_below_uno(ctx, doc):
    """Aligned nested tables inside cells are counted in the paste footprint."""
    sheet = doc.getSheets().getByIndex(0)
    left_nested = '<table align="left"><tr><td>n1</td></tr><tr><td>n2</td></tr><tr><td>n3</td></tr></table>'
    right_nested = '<table align="right"><tr><td>n1</td></tr><tr><td>n2</td></tr><tr><td>n3</td></tr></table>'
    wide_nested = '<table align="left"><tr><td>a</td><td>b</td><td>c</td></tr><tr><td>d</td><td>e</td><td>f</td></tr></table>'
    caption_aligned = '<table align="left"><caption>cap</caption><tr><td>L1</td></tr><tr><td>L2</td></tr></table><p>z</p>'
    float_inline_nested = '<table align="left"><tr><td><table><tr><td>n1</td></tr><tr><td>n2</td></tr></table></td></tr></table><p>z</p>'
    cases = (
        (f"<table><tr><td>{left_nested}</td></tr></table>", "A4:A5"),
        (f"<table><tr><td>{right_nested}</td></tr></table>", "A4:A5"),
        (f"<table><tr><td>host{left_nested}</td></tr></table>", "A4:A5"),
        (f"<table><tr><td>t1</td></tr></table><table><tr><td>{left_nested}</td></tr></table>", "A5:A6"),
        (f"<table><tr><td>{wide_nested}</td></tr></table>", "C2:C3"),
        (caption_aligned, "A4"),
        (float_inline_nested, "A3"),
    )
    for html, array_range in cases:
        sheet.getCellRangeByName("A1:D10").clearContents(1023)
        sheet.getCellRangeByName("A1").setString("keep")
        sheet.getCellRangeByName(array_range).setArrayFormula("=1+1")
        doc.calculateAll()
        before = sheet.getCellRangeByName(array_range).getFormulaArray()
        res = _execute_calc_tool(doc, ctx, "insert_html", {"cell": "A1", "html": html})
        note_windows_html_paste_leftover()
        assert res.get("status") == "error", (html, res)
        assert "is part of array" in (res.get("message") or ""), (html, res)
        assert sheet.getCellRangeByName("A1").getString() == "keep"
        assert sheet.getCellRangeByName(array_range).getFormulaArray() == before, array_range


@native_test
@with_native_doc("calc")
def test_insert_cell_html_keeps_validation_comment_and_conditional_format_uno(ctx, doc):
    """Paragraph HTML keeps a cell's dropdown, comment, and conditional format, including across Undo."""
    sheet = doc.getSheets().getByIndex(0)
    cell = sheet.getCellByPosition(0, 30)
    cell.setString("old")
    validation = cell.getPropertyValue("Validation")
    validation.setPropertyValue("Type", uno.Enum("com.sun.star.sheet.ValidationType", "LIST"))
    validation.setFormula1('"Yes";"No"')
    cell.setPropertyValue("Validation", validation)
    sheet.getAnnotations().insertNew(cell.getCellAddress(), "keep note")
    added = _execute_calc_tool(
        doc,
        ctx,
        "conditional_formatting_add",
        {"range": ["A31:A40"], "operator": "EQUAL", "formula1": '"old"', "bg_color": 0xFF0000},
    )
    assert added.get("status") == "ok", added

    # "<b>new</b>" takes the FormulaLocal shortcut; "aa <b>bb</b>" takes the text branch.
    for html, needle in (("<b>new</b>", "new"), ("aa <b>bb</b>", "bb")):
        res = _execute_calc_tool(doc, ctx, "insert_html", {"cell": "A31", "html": html})
        assert res.get("status") == "ok", res
        note_windows_html_paste_leftover()
        assert needle in cell.getString()
        assert cell.getPropertyValue("Validation").getPropertyValue("Type").value == "LIST"
        assert cell.getAnnotation().getString() == "keep note"
        assert cell.getPropertyValue("ConditionalFormat").getCount() == 1

        doc.getUndoManager().undo()
        assert cell.getString() == "old"
        assert cell.getPropertyValue("Validation").getPropertyValue("Type").value == "LIST"
        assert cell.getAnnotation().getString() == "keep note"
        assert cell.getPropertyValue("ConditionalFormat").getCount() == 1


@native_test
@with_native_doc("calc")
def test_insert_cell_html_keeps_uniform_bold_and_escapement_uno(ctx, doc):
    """Whole-text bold with a line break stays bold, and sub/superscript stay on their runs."""
    sheet = doc.getSheets().getByIndex(0)

    cell = sheet.getCellByPosition(0, 40)
    cell.setString("old2")
    row = sheet.getRows().getByIndex(40)
    before_height = row.getPropertyValue("Height")
    res = _execute_calc_tool(doc, ctx, "insert_html", {"cell": "A41", "html": "<p><b>one<br>two</b></p>"})
    assert res.get("status") == "ok", res
    note_windows_html_paste_leftover()
    assert cell.getString() == "one\ntwo"
    assert _cell_has_bold_text(cell, "one") and _cell_has_bold_text(cell, "two")
    assert row.getPropertyValue("Height") > before_height

    sub = sheet.getCellByPosition(0, 41)
    sub.setString("old2")
    res = _execute_calc_tool(doc, ctx, "insert_html", {"cell": "A42", "html": "H<sub>2</sub>O"})
    assert res.get("status") == "ok", res
    runs = [(p.getString(), p.getPropertyValue("CharEscapement")) for p in _cell_portions(sub)]
    assert [text for text, _esc in runs] == ["H", "2", "O"], runs
    assert runs[0][1] == 0 and runs[1][1] != 0 and runs[2][1] == 0, runs

    leak = sheet.getCellByPosition(0, 42)
    leak.setString("old2")
    cursor = leak.getText().createTextCursor()
    cursor.gotoEnd(False)
    cursor.goLeft(1, True)
    cursor.setPropertyValue("CharEscapement", 33)
    res = _execute_calc_tool(doc, ctx, "insert_html", {"cell": "A43", "html": "aa <i>bb</i> cc"})
    assert res.get("status") == "ok", res
    assert leak.getString() == "aa bb cc"
    assert all(p.getPropertyValue("CharEscapement") == 0 for p in _cell_portions(leak))

    over = sheet.getCellByPosition(0, 49)
    over.setString("old2")
    cursor = over.getText().createTextCursor()
    cursor.gotoStart(False)
    cursor.gotoEnd(True)
    cursor.setPropertyValue("CharEscapement", 33)
    res = _execute_calc_tool(doc, ctx, "insert_html", {"cell": "A50", "html": "<a href='http://x.y/'>link</a>"})
    assert res.get("status") == "ok", res
    over_fields = [p for p in _cell_portions(over) if p.getPropertyValue("TextPortionType") == "TextField"]
    assert over_fields, _cell_portions(over)
    assert over_fields[0].getPropertyValue("CharEscapement") == 0

    linked_sub = sheet.getCellByPosition(0, 50)
    res = _execute_calc_tool(
        doc, ctx, "insert_html", {"cell": "A51", "html": "H<sub><a href='http://x.y/'>2</a></sub>O"}
    )
    assert res.get("status") == "ok", res
    linked_runs = _cell_portions(linked_sub)
    linked_fields = [p for p in linked_runs if p.getPropertyValue("TextPortionType") == "TextField"]
    assert linked_fields, linked_runs
    assert linked_fields[0].getPropertyValue("CharEscapement") != 0
    by_text = {p.getString(): p.getPropertyValue("CharEscapement") for p in linked_runs}
    assert by_text["H"] == 0 and by_text["O"] == 0, linked_runs

    # Mixed text that starts with a number takes the XText branch and keeps the date format.
    dated = sheet.getCellByPosition(0, 44)
    dated.FormulaLocal = "2024-03-04"
    dated_shown = dated.getString()
    dated_format = dated.getPropertyValue("NumberFormat")
    res = _execute_calc_tool(doc, ctx, "insert_html", {"cell": "A45", "html": "<b>5</b> apples"})
    assert res.get("status") == "ok", res
    assert dated.getString() == "5 apples"
    assert dated.getPropertyValue("NumberFormat") == dated_format
    doc.getUndoManager().undo()
    assert dated.getString() == dated_shown
    assert dated.getPropertyValue("NumberFormat") == dated_format

    unlocked = uno.createUnoStruct("com.sun.star.util.CellProtection")
    unlocked.IsLocked = False
    protected = sheet.getCellByPosition(0, 43)
    protected.setString("old")
    protected.setPropertyValue("CellProtection", unlocked)
    sheet.protect("")
    try:
        res = _execute_calc_tool(doc, ctx, "insert_html", {"cell": "A44", "html": "<p><b>one<br>two</b></p>"})
        assert res.get("status") == "ok", res
        assert _cell_has_bold_text(protected, "one") and _cell_has_bold_text(protected, "two")
        assert protected.getPropertyValue("CellProtection").IsLocked is False
    finally:
        sheet.unprotect("")


@native_test
@with_native_doc("calc")
def test_insert_html_number_over_boolean_shows_the_number_uno(ctx, doc):
    """A number, thousands-separated number, or formula over TRUE must show the value; TRUE stays TRUE."""
    sheet = doc.getSheets().getByIndex(0)
    cell = sheet.getCellByPosition(0, 0)
    for html, shown in (("<b>184</b>", "184"), ("<b>1,234</b>", "1234"), ("<b>=3*4</b>", "12"), ("<b>TRUE</b>", "TRUE")):
        seed = _execute_calc_tool(doc, ctx, "write_range", {"range": ["A1"], "values": "=1=1"})
        assert seed.get("status") == "ok", seed
        assert cell.getString() == "TRUE", cell.getString()
        res = _execute_calc_tool(doc, ctx, "insert_html", {"cell": "A1", "html": html})
        assert res.get("status") == "ok", res
        note_windows_html_paste_leftover()
        assert cell.getString() == shown, (html, cell.getString(), cell.getValue())
