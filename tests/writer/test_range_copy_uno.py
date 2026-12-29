# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""UNO tests for range_copy view-cursor preservation."""

from typing import Any

import uno

from plugin.framework.uno_context import enum_has_more
from plugin.testing_runner import native_test
from plugin.tests.testing_utils import with_native_doc
from plugin.writer.page import copy_page_style
from com.sun.star.beans import PropertyValue
from com.sun.star.text.ControlCharacter import PARAGRAPH_BREAK
from com.sun.star.text.TextContentAnchorType import AS_CHARACTER
from com.sun.star.util import DateTime
from tests.writer.doc_builders import accept_all_changes
from tests.writer.roundtrip import roundtrip


@native_test
@with_native_doc("writer")
@roundtrip
def test_page_style_clone_with_header_table_keeps_view_cursor_uno(ctx: Any, doc: Any) -> None:
    text = doc.getText()
    cur = text.createTextCursor()
    cur.gotoStart(False)
    text.insertString(cur, "First body paragraph.", False)
    text.insertControlCharacter(cur, 0, False)
    text.insertString(cur, "Second body paragraph.", False)

    page_styles = doc.getStyleFamilies().getByName("PageStyles")
    standard = page_styles.getByName("Standard")
    standard.setPropertyValue("HeaderIsOn", True)
    header_text = standard.getPropertyValue("HeaderText")
    h_cur = header_text.createTextCursor()
    header_text.insertString(h_cur, "Header title", False)
    header_text.insertControlCharacter(h_cur, 0, False)
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(1, 2)
    header_text.insertTextContent(h_cur, tbl, False)

    vc = doc.getCurrentController().getViewCursor()
    vc.gotoStart(False)
    assert text.compareRegionStarts(vc.getStart(), text.getStart()) == 0

    copy_page_style(doc, "Standard", "CloneX")

    assert text.compareRegionStarts(vc.getStart(), text.getStart()) == 0
    assert text.compareRegionStarts(vc.getStart(), text.getEnd()) != 0

    clone = page_styles.getByName("CloneX")
    clone_header = clone.getPropertyValue("HeaderText")
    has_table = False
    enum = clone_header.createEnumeration()
    while enum_has_more(enum):
        el = enum.nextElement()
        if hasattr(el, "supportsService") and el.supportsService("com.sun.star.text.TextTable"):
            has_table = True
            break
    assert has_table


@native_test
@with_native_doc("writer")
@roundtrip
def test_copy_flow_into_xtext_clones_para_table_para_structure_uno(ctx: Any, doc: Any) -> None:
    from plugin.writer.range_copy import copy_flow_into_xtext

    page_styles = doc.getStyleFamilies().getByName("PageStyles")
    standard = page_styles.getByName("Standard")
    standard.setPropertyValue("HeaderIsOn", True)
    standard.setPropertyValue("FooterIsOn", True)
    src = standard.getPropertyValue("HeaderText")
    dest = standard.getPropertyValue("FooterText")

    cur = src.createTextCursor()
    src.insertString(cur, "one", False)
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(1, 1)
    src.insertTextContent(src.getEnd(), tbl, False)
    tbl.getCellByName("A1").setString("cell")
    cur.gotoEnd(False)
    src.insertString(cur, "after", False)

    copy_flow_into_xtext(doc, src, dest)

    structure = []
    enum = dest.createEnumeration()
    while enum_has_more(enum):
        el = enum.nextElement()
        if hasattr(el, "supportsService") and el.supportsService("com.sun.star.text.TextTable"):
            structure.append("TextTable")
        else:
            structure.append(f"Paragraph:{el.getString()}")
    assert structure == ["Paragraph:one", "TextTable", "Paragraph:after"], structure


@native_test
@with_native_doc("writer")
@roundtrip
def test_copy_page_style_drops_multi_para_deletion_and_handles_wholly_struck_uno(ctx: Any, doc: Any) -> None:
    from plugin.tests.testing_utils import strike_across_paragraphs

    page_styles = doc.getStyleFamilies().getByName("PageStyles")
    standard = page_styles.getByName("Standard")
    standard.setPropertyValue("HeaderIsOn", True)
    header = standard.getPropertyValue("HeaderText")
    strike_across_paragraphs(doc, header)

    copy_page_style(doc, "Standard", "ClonedPartial")
    cloned_header = page_styles.getByName("ClonedPartial").getPropertyValue("HeaderText")
    assert "gone" not in cloned_header.getString()
    assert "Keep" in cloned_header.getString()
    assert "After" in cloned_header.getString()

    # Wholly struck header: clones without raising and is empty.
    standard.setPropertyValue("FooterIsOn", True)
    footer = standard.getPropertyValue("FooterText")
    footer.setString("AllStruck")
    f_cur = footer.createTextCursor()
    f_cur.gotoStart(False)
    f_cur.gotoEnd(True)
    doc.setPropertyValue("RecordChanges", True)
    try:
        f_cur.setString("")
    finally:
        doc.setPropertyValue("RecordChanges", False)

    copy_page_style(doc, "Standard", "ClonedEmptyFooter")
    cloned_footer = page_styles.getByName("ClonedEmptyFooter").getPropertyValue("FooterText")
    assert cloned_footer.getString().strip() == ""


@native_test
@with_native_doc("writer")
@roundtrip
def test_copy_page_style_with_struck_tables_uno(ctx: Any, doc: Any) -> None:
    import base64
    import os
    import tempfile
    from plugin.framework.uno_context import supports_service
    from plugin.writer.page import _scan_region_content

    def _has_table(text_obj: Any) -> bool:
        enum = text_obj.createEnumeration()
        while enum_has_more(enum):
            if supports_service(enum.nextElement(), "com.sun.star.text.TextTable"):
                return True
        return False

    page_styles = doc.getStyleFamilies().getByName("PageStyles")
    standard = page_styles.getByName("Standard")
    standard.setPropertyValue("HeaderIsOn", True)
    header = standard.getPropertyValue("HeaderText")

    # 1. Table holding only a Title field, cleared while recording -> clones empty without raising.
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(1, 1)
    header.insertTextContent(header.getStart(), tbl, False)
    a1 = tbl.getCellByName("A1")
    a1.insertTextContent(a1.createTextCursor(), doc.createInstance("com.sun.star.text.textfield.docinfo.Title"), False)
    doc.setPropertyValue("RecordChanges", True)
    try:
        header.setString("")
    finally:
        doc.setPropertyValue("RecordChanges", False)
    assert _has_table(header)

    copy_page_style(doc, "Standard", "CloneStruckTitleTable")
    cloned_header = page_styles.getByName("CloneStruckTitleTable").getPropertyValue("HeaderText")
    assert not _has_table(cloned_header)

    # 2. Struck logo table -> clone reports no skipped shapes.
    accept_all_changes(doc, ctx)
    header.setString("")
    logo_tbl = doc.createInstance("com.sun.star.text.TextTable")
    logo_tbl.initialize(1, 1)
    header.insertTextContent(header.getStart(), logo_tbl, False)
    logo_cell = logo_tbl.getCellByName("A1")
    png_bytes = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
    )
    fd, img_path = tempfile.mkstemp(suffix=".png")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(png_bytes)
        gfx = doc.createInstance("com.sun.star.text.TextGraphicObject")
        gfx.setPropertyValue("GraphicURL", uno.systemPathToFileUrl(img_path))
        gfx.setPropertyValue("AnchorType", AS_CHARACTER)
        logo_cell.insertTextContent(logo_cell.createTextCursor(), gfx, False)
    finally:
        os.unlink(img_path)

    assert len(_scan_region_content(doc, header)["images"]) == 1
    doc.setPropertyValue("RecordChanges", True)
    try:
        header.setString("")
    finally:
        doc.setPropertyValue("RecordChanges", False)
    assert _has_table(header)

    res = copy_page_style(doc, "Standard", "CloneStruckLogoTable")
    assert res["skipped_shapes"] == [], res


@native_test
@with_native_doc("writer")
@roundtrip
def test_copy_page_style_cell_deleted_break_merges_uno(ctx: Any, doc: Any) -> None:
    from plugin.doc.text_helpers import iter_elements
    from plugin.framework.uno_context import supports_service

    page_styles = doc.getStyleFamilies().getByName("PageStyles")
    standard = page_styles.getByName("Standard")
    standard.setPropertyValue("HeaderIsOn", True)
    header = standard.getPropertyValue("HeaderText")

    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(1, 1)
    header.insertTextContent(header.getStart(), tbl, False)
    a1 = tbl.getCellByName("A1")
    cur = a1.createTextCursor()
    a1.insertString(cur, "First", False)
    a1.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
    a1.insertString(cur, "Second", False)

    doc.setPropertyValue("RecordChanges", True)
    try:
        del_cur = a1.createTextCursor()
        del_cur.gotoStart(False)
        del_cur.gotoEndOfParagraph(False)
        del_cur.gotoNextParagraph(True)
        del_cur.setString("")
    finally:
        doc.setPropertyValue("RecordChanges", False)

    copy_page_style(doc, "Standard", "CloneMergedCell")
    cloned_header = page_styles.getByName("CloneMergedCell").getPropertyValue("HeaderText")
    cloned_tbl = next(el for el in iter_elements(cloned_header.createEnumeration()) if supports_service(el, "com.sun.star.text.TextTable"))
    paras = [el.getString() for el in iter_elements(cloned_tbl.getCellByName("A1").createEnumeration())]
    assert paras == ["FirstSecond"], paras


@native_test
@with_native_doc("writer")
@roundtrip
def test_copy_page_style_preserves_input_field_in_cell_uno(ctx: Any, doc: Any) -> None:
    page_styles = doc.getStyleFamilies().getByName("PageStyles")
    standard = page_styles.getByName("Standard")
    standard.setPropertyValue("HeaderIsOn", True)
    header = standard.getPropertyValue("HeaderText")

    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(1, 1)
    header.insertTextContent(header.getStart(), tbl, False)
    a1 = tbl.getCellByName("A1")
    inp = doc.createInstance("com.sun.star.text.TextField.Input")
    inp.setPropertyValue("Content", "CellInput")
    inp.setPropertyValue("Hint", "Prompt")
    a1.insertTextContent(a1.createTextCursor(), inp, False)

    copy_page_style(doc, "Standard", "CloneInputCell")
    cloned_header = page_styles.getByName("CloneInputCell").getPropertyValue("HeaderText")
    enum = cloned_header.createEnumeration()
    cloned_tbl = None
    while enum_has_more(enum):
        el = enum.nextElement()
        if el.supportsService("com.sun.star.text.TextTable"):
            cloned_tbl = el
            break
    assert cloned_tbl is not None
    assert cloned_tbl.getCellByName("A1").getString() == "CellInput"


@native_test
@with_native_doc("writer")
@roundtrip
def test_copy_page_style_keeps_set_expression_value_uno(ctx: Any, doc: Any) -> None:
    page_styles = doc.getStyleFamilies().getByName("PageStyles")
    standard = page_styles.getByName("Standard")
    standard.setPropertyValue("FooterIsOn", True)
    footer = standard.getPropertyValue("FooterText")

    master = doc.createInstance("com.sun.star.text.fieldmaster.SetExpression")
    master.setPropertyValue("Name", "Exhibit")
    master.setPropertyValue("SubType", 0)

    cur = footer.createTextCursor()
    footer.insertString(cur, "Var: ", False)
    fld = doc.createInstance("com.sun.star.text.textfield.SetExpression")
    fld.setPropertyValue("SubType", 0)
    fld.setPropertyValue("Content", "40+2")
    fld.attachTextFieldMaster(master)
    footer.insertTextContent(cur, fld, False)
    doc.getTextFields().refresh()

    copy_page_style(doc, "Standard", "CloneVar")
    doc.getText().createTextCursor().setPropertyValue("PageDescName", "CloneVar")
    doc.getTextFields().refresh()
    cloned_footer = page_styles.getByName("CloneVar").getPropertyValue("FooterText")
    assert cloned_footer.getString() == "Var: 42", (cloned_footer.getString(), footer.getString())


@native_test
@with_native_doc("writer", reuse=False)
def test_range_read_keeps_clipped_text_of_partially_covered_field_uno(ctx: Any, doc: Any) -> None:
    from plugin.tests.testing_utils import TestingFactory
    from plugin.writer.get_document_content import GetDocumentContent

    text = doc.getText()
    cur = text.createTextCursor()
    master = doc.createInstance("com.sun.star.text.fieldmaster.User")
    master.setPropertyValue("Name", "u1")
    master.setPropertyValue("Content", "ABCDE")

    text.insertString(cur, "xx", False)
    fld = doc.createInstance("com.sun.star.text.textfield.User")
    fld.attachTextFieldMaster(master)
    text.insertTextContent(cur, fld, False)
    text.insertString(cur, "yy", False)
    doc.getTextFields().refresh()

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    rng = GetDocumentContent().execute(tool_ctx, scope="range", start=3, end=5)
    assert rng.get("status") == "ok", rng
    assert "BC" in rng["content"], rng["content"]
    assert "ABCDE" not in rng["content"], rng["content"]


def _html_table_grid(html: str) -> list[list[tuple[int, int, str]]]:
    import re

    rows: list[list[tuple[int, int, str]]] = []
    for tr in re.findall(r"<tr\b.*?</tr>", html, re.S):
        cells: list[tuple[int, int, str]] = []
        for attrs, inner in re.findall(r"<t[dh]\b([^>]*)>(.*?)</t[dh]>", tr, re.S):
            cs = re.search(r'colspan="(\d+)"', attrs)
            rs = re.search(r'rowspan="(\d+)"', attrs)
            clean = " / ".join(
                t.strip() for t in re.sub(r"<[^>]+>", "\n", inner).split("\n") if t.strip()
            )
            cells.append((int(cs.group(1)) if cs else 1, int(rs.group(1)) if rs else 1, clean))
        rows.append(cells)
    return rows


@native_test(nightly=True)
@with_native_doc("writer", reuse=False)
def test_range_and_selection_read_preserve_merged_and_irregular_tables_uno(ctx: Any, doc: Any) -> None:
    """TABLES-05: range/selection reads recreate horizontal, vertical, 2D merges and irregular rows."""
    from plugin.tests.testing_utils import TestingFactory
    from plugin.writer.apply_document_content import ApplyDocumentContent
    from plugin.writer.get_document_content import GetDocumentContent

    def _run_case(rows: int, cols: int, setup_fn: Any) -> None:
        text = doc.getText()
        text.setString("")
        cur = text.createTextCursor()
        text.insertString(cur, "Intro paragraph.", False)
        text.insertControlCharacter(cur, 0, False)
        tbl = doc.createInstance("com.sun.star.text.TextTable")
        tbl.initialize(rows, cols)
        text.insertTextContent(cur, tbl, False)
        for n in tbl.getCellNames():
            tbl.getCellByName(n).setString("cell" + n)
        setup_fn(tbl)
        for n in tbl.getCellNames():
            if not tbl.getCellByName(n).getString():
                tbl.getCellByName(n).setString("new" + n)
        cur.gotoEnd(False)
        text.insertString(cur, "Outro paragraph.", False)

        names_before = list(tbl.getCellNames())
        tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
        full = GetDocumentContent().execute(tool_ctx, scope="full")
        assert full.get("status") == "ok", full
        rng = GetDocumentContent().execute(tool_ctx, scope="range", start=0, end=full["document_length"])
        assert rng.get("status") == "ok", rng
        assert _html_table_grid(rng["content"]) == _html_table_grid(full["content"])

        sel = text.createTextCursor()
        sel.gotoStart(False)
        sel.gotoEnd(True)
        doc.getCurrentController().select(sel)
        sel_read = GetDocumentContent().execute(tool_ctx, scope="selection")
        assert sel_read.get("status") == "ok", sel_read
        assert _html_table_grid(sel_read["content"]) == _html_table_grid(full["content"])

        wrote = ApplyDocumentContent().execute(tool_ctx, target="selection", content=sel_read["content"])
        assert wrote.get("status") == "error", wrote
        assert wrote.get("code") == "OBJECT_IN_REPLACE_RANGE", wrote
        assert list(doc.getTextTables().getByIndex(0).getCellNames()) == names_before

        # Clear the body and import the selection HTML to verify the merged structure itself round-trips.
        text.setString("")
        imported = ApplyDocumentContent().execute(tool_ctx, target="end", content=sel_read["content"])
        assert imported.get("status") == "ok", imported
        tbl_after = doc.getTextTables().getByIndex(0)
        assert list(tbl_after.getCellNames()) == names_before

    def _merge(t: Any, a: str, b: str) -> None:
        c = t.createCursorByCellName(a)
        c.gotoCellByName(b, True)
        assert c.mergeRange()

    def _split(t: Any) -> None:
        assert t.createCursorByCellName("B2").splitRange(1, False)
        assert "C2" in t.getCellNames()

    _run_case(3, 3, lambda t: _merge(t, "A1", "B1"))
    _run_case(3, 3, lambda t: _merge(t, "A1", "A2"))
    _run_case(3, 3, lambda t: _merge(t, "A1", "B2"))
    _run_case(3, 2, _split)


@native_test
@with_native_doc("writer", reuse=False)
def test_range_and_selection_read_wrap_footnotes_and_fields_uno(ctx: Any, doc: Any) -> None:
    """NOTES-09: range/selection reads mark footnotes and fields instead of bare digits, keeping links intact."""
    from plugin.tests.testing_utils import TestingFactory
    from plugin.writer.get_document_content import GetDocumentContent

    text = doc.getText()
    cur = text.createTextCursor()
    text.insertString(cur, "Intro paragraph one.", False)
    fn1 = doc.createInstance("com.sun.star.text.Footnote")
    text.insertTextContent(cur, fn1, False)
    fn1.setString("First note.")
    text.insertControlCharacter(cur, 0, False)

    fn2 = doc.createInstance("com.sun.star.text.Footnote")
    text.insertTextContent(cur, fn2, False)
    fn2.setString("Second note.")
    text.insertString(cur, "The HOST paragraph has ", False)
    link_start = cur.getStart()
    text.insertString(cur, "a link", False)
    link_cur = text.createTextCursorByRange(link_start)
    link_cur.gotoRange(cur.getEnd(), True)
    link_cur.setPropertyValue("HyperLinkURL", "https://example.com/clause")
    text.insertString(cur, " here.", False)
    fn3 = doc.createInstance("com.sun.star.text.Footnote")
    text.insertTextContent(cur, fn3, False)
    fn3.setString("Third note.")
    text.insertControlCharacter(cur, 0, False)

    pnum = doc.createInstance("com.sun.star.text.textfield.PageNumber")
    pnum.setPropertyValue("NumberingType", 4)
    pnum.setPropertyValue("SubType", uno.Enum("com.sun.star.text.PageNumberType", "CURRENT"))
    text.insertTextContent(cur, pnum, False)
    text.insertString(cur, "HOST ref ", False)

    bm = doc.createInstance("com.sun.star.text.Bookmark")
    bm.setName("_RefBody")
    bc = text.createTextCursor()
    bc.gotoStart(False)
    bc.goRight(5, True)
    text.insertTextContent(bc, bm, True)

    ref = doc.createInstance("com.sun.star.text.textfield.GetReference")
    ref.setPropertyValue("SourceName", "_RefBody")
    ref.setPropertyValue("ReferenceFieldSource", 2)
    ref.setPropertyValue("ReferenceFieldPart", 2)
    cur.gotoEnd(False)
    text.insertTextContent(cur, ref, False)
    doc.getTextFields().refresh()

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    full = GetDocumentContent().execute(tool_ctx, scope="full")
    rng = GetDocumentContent().execute(tool_ctx, scope="range", start=0, end=full["document_length"])
    assert rng.get("status") == "ok", rng
    html = rng["content"]

    assert ">2The HOST" not in html, html
    assert "here.3<" not in html, html
    assert ">1HOST" not in html, html
    assert "Error: Reference source not found" not in html, html
    assert 'class="Footnote_20_anchor"' in html, html
    assert ">2</a></span>The HOST" in html, html
    assert 'href="https://example.com/clause"' in html, html
    assert 'href="#ftn0"' in html, html
    assert '<span title="page-number">' in html, html
    assert 'href="#_RefBody"' in html, html


@native_test
@with_native_doc("writer", reuse=False)
def test_header_footer_read_keeps_docinfo_user_and_cross_reference_text_uno(ctx: Any, doc: Any) -> None:
    """NOTES-10 / PAGE-11: header/footer scratch read keeps DocInfo, User, and GetReference values."""
    from plugin.tests.testing_utils import TestingFactory
    from plugin.writer.page import PageGetHeaderFooterText, PageSetHeaderFooterText

    text = doc.getText()
    text.setString("Third paragraph here.")
    bm = doc.createInstance("com.sun.star.text.Bookmark")
    bm.setName("_Ref9")
    bc = text.createTextCursor()
    bc.gotoStart(False)
    bc.goRight(5, True)
    text.insertTextContent(bc, bm, True)

    props = doc.getDocumentProperties()
    props.Title = "The Title"
    props.Description = "Matter 1234"
    props.Keywords = ("alpha", "beta")
    props.getUserDefinedProperties().addProperty("Matter", 0, "M-1234")

    standard = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
    standard.setPropertyValue("FooterIsOn", True)
    ft = standard.getPropertyValue("FooterText")
    ft.setString("Page  ref  desc  keys  matter  client  date  title  end")

    def _after(needle: str) -> Any:
        s = ft.getString()
        idx = s.index(needle) + len(needle)
        c = ft.createTextCursor()
        c.gotoStart(False)
        c.goRight(idx, False)
        return c

    ft.insertTextContent(_after("title "), doc.createInstance("com.sun.star.text.textfield.docinfo.Title"), False)
    dt_field = doc.createInstance("com.sun.star.text.textfield.DateTime")
    dt = DateTime()
    dt.Year, dt.Month, dt.Day = 2020, 2, 3
    dt_field.setPropertyValue("IsFixed", True)
    dt_field.setPropertyValue("IsDate", True)
    dt_field.setPropertyValue("DateTimeValue", dt)
    ft.insertTextContent(_after("date "), dt_field, False)

    master = doc.createInstance("com.sun.star.text.fieldmaster.User")
    master.setPropertyValue("Name", "Client")
    master.setPropertyValue("Content", "Acme")
    uf = doc.createInstance("com.sun.star.text.textfield.User")
    uf.attachTextFieldMaster(master)
    ft.insertTextContent(_after("client "), uf, False)

    cf = doc.createInstance("com.sun.star.text.textfield.docinfo.Custom")
    cf.setPropertyValue("Name", "Matter")
    ft.insertTextContent(_after("matter "), cf, False)

    ft.insertTextContent(_after("keys "), doc.createInstance("com.sun.star.text.textfield.docinfo.KeyWords"), False)
    ft.insertTextContent(_after("desc "), doc.createInstance("com.sun.star.text.textfield.docinfo.Description"), False)

    rf = doc.createInstance("com.sun.star.text.textfield.GetReference")
    rf.setPropertyValue("SourceName", "_Ref9")
    rf.setPropertyValue("ReferenceFieldSource", 2)
    rf.setPropertyValue("ReferenceFieldPart", 2)
    ft.insertTextContent(_after("ref "), rf, False)

    pn = doc.createInstance("com.sun.star.text.textfield.PageNumber")
    pn.setPropertyValue("NumberingType", 3)
    pn.setPropertyValue("SubType", uno.Enum("com.sun.star.text.PageNumberType", "CURRENT"))
    ft.insertTextContent(_after("Page "), pn, False)
    doc.getTextFields().refresh()

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    read = PageGetHeaderFooterText().execute(tool_ctx, style="Standard", region="footer", include_images=True)
    assert read.get("status") == "ok", read
    html = read["content"]
    assert "Error: Reference source not found" not in html, html
    for expected in ("Third", "Matter 1234", "alpha", "M-1234", "Acme", "The Title"):
        assert expected in html, (expected, html)

    refused = PageSetHeaderFooterText().execute(tool_ctx, style="Standard", region="footer", content=html)
    assert refused.get("status") == "error", refused
    assert refused.get("code") == "FIELD_NOT_RESTORED", refused

    import re

    plain_html = re.sub(
        r'<span\b[^>]*\btitle="(?:description|keywords|user-defined)"[^>]*>(.*?)</span>',
        r"\1",
        html,
    )
    wrote = PageSetHeaderFooterText().execute(tool_ctx, style="Standard", region="footer", content=plain_html)
    assert wrote.get("status") == "ok", wrote
    doc.getTextFields().refresh()
    after_ft = standard.getPropertyValue("FooterText")
    after_text = after_ft.getString()
    assert "Error: Reference source not found" not in after_text, after_text
    for expected in ("Third", "Matter 1234", "alpha", "M-1234", "Acme", "The Title"):
        assert expected in after_text, (expected, after_text)
    live_fields = 0
    para_enum = after_ft.createEnumeration()
    while enum_has_more(para_enum):
        p_enum = para_enum.nextElement().createEnumeration()
        while enum_has_more(p_enum):
            if p_enum.nextElement().getPropertyValue("TextPortionType") == "TextField":
                live_fields += 1
    # Page number, date, and title stay from HEADER_FIELD_SPECS. With Track
    # Changes off, the unchanged User field and GetReference cross-reference
    # are put back as live fields too.
    assert live_fields == 5, live_fields


@native_test
@with_native_doc("writer", reuse=False)
def test_range_read_matches_full_read_for_modified_builtin_style_uno(ctx: Any, doc: Any) -> None:
    """PARAGRAPH-13: range read syncs modified built-in styles so RES_UL_SPACE margins match full read."""
    from plugin.tests.testing_utils import TestingFactory
    from plugin.writer.get_document_content import GetDocumentContent

    fam = doc.getStyleFamilies().getByName("ParagraphStyles")
    fam.getByName("Text body").setPropertyValue("ParaBottomMargin", 212)
    child = doc.createInstance("com.sun.star.style.ParagraphStyle")
    child.setParentStyle("Text body")
    fam.insertByName("Clause Text", child)

    text = doc.getText()
    cur = text.createTextCursor()
    for idx, (label, style_name) in enumerate(
        (("Bravo builtin.", "Text body"), ("Charlie child.", "Clause Text"))
    ):
        if idx:
            text.insertControlCharacter(cur, 0, False)
        text.insertString(cur, label, False)
        cur.gotoStartOfParagraph(False)
        cur.gotoEndOfParagraph(True)
        cur.setPropertyValue("ParaStyleName", style_name)
        cur.setPropertyValue("ParaTopMargin", 212)
        cur.gotoEnd(False)

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    full = GetDocumentContent().execute(tool_ctx, scope="full")
    rng = GetDocumentContent().execute(tool_ctx, scope="range", start=0, end=full["document_length"])
    assert rng.get("status") == "ok", rng
    assert rng["content"] == full["content"], (rng["content"], full["content"])
    assert "0.0972in" not in rng["content"], rng["content"]


@native_test
@with_native_doc("writer", reuse=False)
def test_range_read_preserves_hidden_run_and_direct_outline_level_uno(ctx: Any, doc: Any) -> None:
    """CHARACTER-04 / HEADINGS-15: range read preserves CharHidden spans and direct OutlineLevel tags."""
    from plugin.tests.testing_utils import TestingFactory
    from plugin.writer.get_document_content import GetDocumentContent

    text = doc.getText()
    cur = text.createTextCursor()
    text.insertString(cur, "The quick brown fox.", False)
    run = text.createTextCursor()
    run.gotoStart(False)
    run.goRight(4, False)
    run.goRight(5, True)
    run.setPropertyValue("CharHidden", True)

    cur.gotoEnd(False)
    text.insertControlCharacter(cur, 0, False)
    text.insertString(cur, "Direct outline heading", False)
    cur.gotoStartOfParagraph(False)
    cur.gotoEndOfParagraph(True)
    cur.setPropertyValue("OutlineLevel", 3)

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    full = GetDocumentContent().execute(tool_ctx, scope="full")
    rng = GetDocumentContent().execute(tool_ctx, scope="range", start=0, end=full["document_length"])
    assert rng.get("status") == "ok", rng
    assert '<span style="display:none">quick</span>' in rng["content"], rng["content"]
    assert '<h3 data-lo-style="Standard">' in rng["content"], rng["content"]
    assert rng["content"] == full["content"], (rng["content"], full["content"])


@native_test
@with_native_doc("writer", reuse=False)
def test_range_read_keeps_sequence_field_number_and_cell_xref_uno(ctx: Any, doc: Any) -> None:
    """Sequence fields outside the range keep their real number, and table-cell GetReference links match full read."""
    from plugin.tests.testing_utils import TestingFactory
    from plugin.writer.get_document_content import GetDocumentContent

    text = doc.getText()
    cur = text.createTextCursor()
    master = doc.createInstance("com.sun.star.text.fieldmaster.SetExpression")
    master.setPropertyValue("Name", "Exhibit")
    master.setPropertyValue("SubType", 1)  # SetVariableType.SEQUENCE

    seq_field_2 = None
    for idx in range(3):
        if idx:
            text.insertControlCharacter(cur, 0, False)
        text.insertString(cur, "See Exhibit ", False)
        fld = doc.createInstance("com.sun.star.text.textfield.SetExpression")
        fld.setPropertyValue("SubType", 1)
        fld.setPropertyValue("NumberingType", 4)  # ARABIC
        fld.setPropertyValue("Content", "Exhibit+1")
        fld.attachTextFieldMaster(master)
        text.insertTextContent(cur, fld, False)
        text.insertString(cur, " end.", False)
        if idx == 1:
            seq_field_2 = fld

    # Bookmark with a leading digit and space to exercise the ODF xref href mapping.
    bm = doc.createInstance("com.sun.star.text.Bookmark")
    bm.setName("9 Clause")
    bc = text.createTextCursor()
    bc.gotoStart(False)
    bc.goRight(3, True)
    text.insertTextContent(bc, bm, True)

    cur.gotoEnd(False)
    text.insertControlCharacter(cur, 0, False)
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(1, 2)
    text.insertTextContent(cur, tbl, False)
    tbl.getCellByName("A1").setString("Ref:")
    b1 = tbl.getCellByName("B1")
    b1_cur = b1.createTextCursor()
    ref = doc.createInstance("com.sun.star.text.textfield.GetReference")
    ref.setPropertyValue("SourceName", "9 Clause")
    ref.setPropertyValue("ReferenceFieldSource", 2)
    ref.setPropertyValue("ReferenceFieldPart", 2)
    b1.insertTextContent(b1_cur, ref, False)
    doc.getTextFields().refresh()

    assert seq_field_2 is not None
    seq_val = int(seq_field_2.getPropertyValue("SequenceValue"))
    cur.gotoEnd(False)
    text.insertControlCharacter(cur, 0, False)
    text.insertString(cur, "See ", False)
    seq_ref = doc.createInstance("com.sun.star.text.textfield.GetReference")
    seq_ref.setPropertyValue("ReferenceFieldSource", 1)
    seq_ref.setPropertyValue("SourceName", "Exhibit")
    seq_ref.setPropertyValue("ReferenceFieldPart", 0)
    seq_ref.setPropertyValue("SequenceNumber", seq_val)
    text.insertTextContent(cur, seq_ref, False)
    doc.getTextFields().refresh()

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    full = GetDocumentContent().execute(tool_ctx, scope="full")
    assert full.get("status") == "ok", full
    assert 'href="#9 Clause"' in full["content"], full["content"]
    seq_href = f'href="#refExhibit{seq_val}"'
    assert seq_href in full["content"], full["content"]

    # Range starting at paragraph 3 (excluding sequence fields 1 and 2) through document end, including the closing sequence-ref paragraph.
    first_two_len = len("See Exhibit 1 end.") + 1 + len("See Exhibit 2 end.") + 1
    rng = GetDocumentContent().execute(
        tool_ctx, scope="range", start=first_two_len, end=full["document_length"]
    )
    assert rng.get("status") == "ok", rng
    assert "See Exhibit 3 end." in rng["content"], rng
    assert "See Exhibit 1 end." not in rng["content"], rng
    assert 'href="#9 Clause"' in rng["content"], rng["content"]
    assert seq_href in rng["content"], rng["content"]
    assert 'href="#Exhibit"' not in rng["content"], rng["content"]
    assert "Error: Reference source not found" not in rng["content"], rng["content"]


@native_test
@with_native_doc("writer")
def test_range_read_syncs_builtin_numbering_style_levels_uno(ctx: Any, doc: Any) -> None:
    from plugin.doc.text_helpers import read_visible_body
    from plugin.writer.html_export import document_to_content
    from tests.writer.doc_builders import body_paragraphs, seed_styled_body

    num_fam = doc.getStyleFamilies().getByName("NumberingStyles")
    num_style = num_fam.getByName("Numbering 123")
    rules = num_style.getPropertyValue("NumberingRules")
    props = tuple(
        PropertyValue(p.Name, p.Handle, 2, p.State) if p.Name == "NumberingType" else p
        for p in rules.getByIndex(0)
    )
    uno.invoke(rules, "replaceByIndex", (0, uno.Any("[]com.sun.star.beans.PropertyValue", props)))
    num_style.setPropertyValue("NumberingRules", rules)

    seed_styled_body(
        doc,
        [
            ("Standard", "Intro"),
            ("Standard", "Alpha"),
            ("Standard", "Beta"),
            ("Standard", "Outro"),
        ],
    )
    paras = body_paragraphs(doc.getText())
    paras[1].setPropertyValue("NumberingStyleName", "Numbering 123")
    paras[2].setPropertyValue("NumberingStyleName", "Numbering 123")

    html = document_to_content(
        doc,
        ctx,
        scope="range",
        range_start=0,
        range_end=len(read_visible_body(doc)[0]) + 1,
    )
    assert ">I.<" in html, html
    assert ">II.<" in html, html
    assert ">1.<" not in html, html


@native_test
@with_native_doc("writer")
def test_range_read_preserves_unnumbered_entry_in_numbered_builtin_style_uno(ctx: Any, doc: Any) -> None:
    from plugin.doc.text_helpers import read_visible_body
    from plugin.writer.html_export import document_to_content
    from tests.writer.doc_builders import body_paragraphs, seed_styled_body
    from tests.writer.roundtrip import assert_roundtrip

    para_fam = doc.getStyleFamilies().getByName("ParagraphStyles")
    para_fam.getByName("Text body").setPropertyValue("NumberingStyleName", "Numbering 123")

    seed_styled_body(
        doc,
        [
            ("Text body", "Clause A"),
            ("Text body", "No number"),
            ("Text body", "Clause B"),
        ],
    )
    paras = body_paragraphs(doc.getText())
    paras[1].setPropertyValue("NumberingStyleName", "")

    html = document_to_content(
        doc,
        ctx,
        scope="range",
        range_start=0,
        range_end=len(read_visible_body(doc)[0]) + 1,
    )
    assert '<p data-lo-style="Textbody" data-lo-list-unnumbered="true">No number</p>' in html, html
    assert html.count("data-lo-list-unnumbered") == 1, html

    writes = assert_roundtrip(ctx, doc, "list")
    assert writes >= 1


@native_test
@with_native_doc("writer", reuse=False)
def test_range_read_restores_mismatched_scratch_field_presentation_uno(ctx: Any, doc: Any) -> None:
    """Range read restores a non-live scratch field whose presentation differs from the source doc."""
    from plugin.tests.testing_utils import TestingFactory
    from plugin.writer.get_document_content import GetDocumentContent

    text = doc.getText()
    cur = text.createTextCursor()
    master = doc.createInstance("com.sun.star.text.fieldmaster.User")
    master.setPropertyValue("Name", "Flag")
    master.setPropertyValue("IsExpression", True)
    master.setPropertyValue("Value", 1.0)

    user_fld = doc.createInstance("com.sun.star.text.textfield.User")
    user_fld.attachTextFieldMaster(master)
    text.insertString(cur, "State: ", False)
    text.insertTextContent(cur, user_fld, False)
    text.insertString(cur, " -> ", False)

    cond = doc.createInstance("com.sun.star.text.textfield.ConditionalText")
    cond.setPropertyValue("Condition", "Flag == 1")
    cond.setPropertyValue("TrueContent", "BRANCH_TRUE")
    cond.setPropertyValue("FalseContent", "BRANCH_FALSE")
    text.insertTextContent(cur, cond, False)
    text.insertString(cur, " end.", False)
    doc.getTextFields().refresh()

    assert cond.getPresentation(False) == "BRANCH_TRUE", cond.getPresentation(False)

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    rng_true = GetDocumentContent().execute(tool_ctx, scope="range", start=0, end=len(text.getString()))
    assert rng_true.get("status") == "ok", rng_true
    assert "BRANCH_TRUE" in rng_true["content"], rng_true["content"]
    assert "BRANCH_FALSE" not in rng_true["content"], rng_true["content"]

    master.setPropertyValue("Value", 0.0)
    doc.getTextFields().refresh()
    assert cond.getPresentation(False) == "BRANCH_FALSE", cond.getPresentation(False)

    rng_false = GetDocumentContent().execute(tool_ctx, scope="range", start=0, end=len(text.getString()))
    assert rng_false.get("status") == "ok", rng_false
    assert "BRANCH_FALSE" in rng_false["content"], rng_false["content"]
    assert "BRANCH_TRUE" not in rng_false["content"], rng_false["content"]


def _paragraphs(xtext: Any) -> list[Any]:
    from plugin.doc.text_helpers import iter_elements

    return list(iter_elements(xtext.createEnumeration()))


def _apply_internet_link(text: Any, needle: str, *, color: int | None = None) -> Any:
    found = text.getString().index(needle)
    cur = text.createTextCursor()
    cur.gotoStart(False)
    cur.goRight(found, False)
    cur.goRight(len(needle), True)
    cur.setPropertyValue("CharStyleName", "Internet link")
    cur.setPropertyValue("HyperLinkURL", "https://example.com/terms")
    if color is not None:
        cur.setPropertyValue("CharColor", color)
    return cur


def _plain_html_block(html: str, needle: str) -> str:
    import re

    blocks = re.findall(r"<p\b.*?</p>", html, re.DOTALL)
    matched = [block for block in blocks if needle in block]
    assert matched, html
    return matched[0]


def _assert_plain_unlinked(html: str, needle: str) -> None:
    block = _plain_html_block(html, needle)
    lowered = block.lower()
    assert "<a " not in lowered and "<a>" not in lowered, block
    assert "<u" not in lowered and "underline" not in lowered, block
    assert "internet_20_link" not in lowered, block


def _portion_with(para: Any, needle: str) -> Any:
    from plugin.doc.text_helpers import iter_elements

    for portion in iter_elements(para.createEnumeration()):
        if needle in (portion.getString() or ""):
            return portion
    raise AssertionError(f"{needle!r} not in {para.getString()!r}")


@native_test
@with_native_doc("writer", reuse=False)
def test_footer_read_write_keeps_plain_line_and_empty_lines_after_a_link_uno(ctx: Any, doc: Any) -> None:
    """A footer paragraph that ends in a link must not underline later lines or drop trailing blanks."""
    from plugin.tests.testing_utils import TestingFactory
    from plugin.writer.page import PageGetHeaderFooterText, PageSetHeaderFooterText

    standard = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
    standard.setPropertyValue("FooterIsOn", True)
    footer = standard.getPropertyValue("FooterText")
    cur = footer.createTextCursor()
    footer.insertString(cur, "See the terms", False)
    footer.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
    footer.insertString(cur, "Next line plain", False)
    footer.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
    footer.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
    _apply_internet_link(footer, "the terms")

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    read = PageGetHeaderFooterText().execute(tool_ctx, style="Standard", region="footer", include_images=True)
    assert read.get("status") == "ok", read
    html = read["content"]
    _assert_plain_unlinked(html, "Next line plain")

    wrote = PageSetHeaderFooterText().execute(tool_ctx, style="Standard", region="footer", content=html)
    assert wrote.get("status") == "ok", wrote
    after = standard.getPropertyValue("FooterText")
    paras = _paragraphs(after)
    assert [p.getString() for p in paras] == ["See the terms", "Next line plain", "", ""], [p.getString() for p in paras]
    plain = _portion_with(paras[1], "Next line plain")
    assert plain.getPropertyValue("CharUnderline") == 0, plain.getPropertyValue("CharUnderline")
    assert not plain.getPropertyValue("CharStyleName"), plain.getPropertyValue("CharStyleName")
    assert not plain.getPropertyValue("HyperLinkURL"), plain.getPropertyValue("HyperLinkURL")


@native_test
@with_native_doc("writer")
def test_selection_read_keeps_plain_paragraph_after_a_link_uno(ctx: Any, doc: Any) -> None:
    """A body selection over a link and the next paragraph must not read that paragraph as underlined."""
    from plugin.tests.testing_utils import TestingFactory
    from plugin.writer.get_document_content import GetDocumentContent

    text = doc.getText()
    cur = text.createTextCursor()
    text.insertString(cur, "See the terms", False)
    text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
    text.insertString(cur, "Next line plain", False)
    _apply_internet_link(text, "the terms")

    sel = text.createTextCursor()
    sel.gotoStart(False)
    sel.gotoEnd(True)
    doc.getCurrentController().select(sel)
    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    read = GetDocumentContent().execute(tool_ctx, scope="selection")
    assert read.get("status") == "ok", read
    _assert_plain_unlinked(read["content"], "Next line plain")


@native_test
@with_native_doc("writer", reuse=False)
def test_footer_write_link_does_not_turn_blue_uno(ctx: Any, doc: Any) -> None:
    """A footer link with direct CharColor -1 does not turn blue; automatic color comes back as black."""
    from plugin.tests.testing_utils import TestingFactory
    from plugin.writer.page import PageGetHeaderFooterText, PageSetHeaderFooterText

    standard = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
    standard.setPropertyValue("FooterIsOn", True)
    footer = standard.getPropertyValue("FooterText")
    footer.setString("See the terms")
    _apply_internet_link(footer, "the terms", color=-1)

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    read = PageGetHeaderFooterText().execute(tool_ctx, style="Standard", region="footer", include_images=True)
    assert read.get("status") == "ok", read
    html = read["content"]
    # Automatic color on a link is exported as #000000 so the write does not keep the link blue.
    assert "color:#000000" in html, html
    wrote = PageSetHeaderFooterText().execute(tool_ctx, style="Standard", region="footer", content=html)
    assert wrote.get("status") == "ok", wrote
    link = _portion_with(_paragraphs(standard.getPropertyValue("FooterText"))[0], "the terms")
    color = link.getPropertyValue("CharColor")
    # HTML import stores #000000 as direct black (0); a full-document round trip does the same.
    # A scratch copy that skips automatic CharColor writes the link blue (128).
    assert color in (-1, 0), color


@native_test
@with_native_doc("writer", reuse=False)
def test_header_table_write_link_does_not_turn_blue_uno(ctx: Any, doc: Any) -> None:
    """A header-table link with direct CharColor -1 does not turn blue; automatic color comes back as black."""
    from plugin.framework.uno_context import supports_service
    from plugin.tests.testing_utils import TestingFactory
    from plugin.writer.page import PageGetHeaderFooterText, PageSetHeaderFooterText

    standard = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
    standard.setPropertyValue("HeaderIsOn", True)
    header = standard.getPropertyValue("HeaderText")
    header.setString("")
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(1, 1)
    header.insertTextContent(header.getStart(), tbl, False)
    cell = tbl.getCellByName("A1")
    cell.setString("See the terms")
    _apply_internet_link(cell, "the terms", color=-1)

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    read = PageGetHeaderFooterText().execute(tool_ctx, style="Standard", region="header", include_images=True)
    assert read.get("status") == "ok", read
    html = read["content"]
    assert "color:#000000" in html, html
    wrote = PageSetHeaderFooterText().execute(tool_ctx, style="Standard", region="header", content=html)
    assert wrote.get("status") == "ok", wrote
    header_after = standard.getPropertyValue("HeaderText")
    table = next(el for el in _paragraphs(header_after) if supports_service(el, "com.sun.star.text.TextTable"))
    link = _portion_with(_paragraphs(table.getCellByName("A1"))[0], "the terms")
    color = link.getPropertyValue("CharColor")
    assert color in (-1, 0), color


def _set_char_height(xtext: Any, height: float) -> None:
    cur = xtext.createTextCursor()
    cur.gotoStart(False)
    cur.gotoEnd(True)
    cur.setPropertyValue("CharHeight", height)


def _insert_page_number(doc: Any, xtext: Any) -> Any:
    field = doc.createInstance("com.sun.star.text.textfield.PageNumber")
    field.setPropertyValue("SubType", uno.Enum("com.sun.star.text.PageNumberType", "CURRENT"))
    cur = xtext.createTextCursor()
    cur.gotoEnd(False)
    xtext.insertTextContent(cur, field, False)
    return field


def _text_field_portion(para: Any) -> Any:
    enum = para.createEnumeration()
    while enum_has_more(enum):
        portion = enum.nextElement()
        if portion.getPropertyValue("TextPortionType") == "TextField":
            return portion
    raise AssertionError(f"no TextField in {para.getString()!r}")


def _fill_link_blank_field_text(doc: Any, xtext: Any) -> None:
    """A line that ends in a link, a blank, a page-number field, then a text line."""
    cur = xtext.createTextCursor()
    xtext.insertString(cur, "See the terms", False)
    xtext.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
    xtext.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
    _insert_page_number(doc, xtext)
    cur.gotoEnd(False)
    xtext.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
    xtext.insertString(cur, "Small two", False)
    _apply_internet_link(xtext, "the terms")
    _set_char_height(xtext, 7.0)


def _assert_blank_and_field_keep_size(paras: list[Any]) -> None:
    blank = paras[1]
    assert blank.getString() == "", blank.getString()
    assert blank.getPropertyValue("CharHeight") == 7.0, blank.getPropertyValue("CharHeight")
    assert blank.getPropertyValue("CharUnderline") == 0, blank.getPropertyValue("CharUnderline")
    field = _text_field_portion(paras[2])
    assert field.getPropertyValue("CharHeight") == 7.0, field.getPropertyValue("CharHeight")


@native_test
@with_native_doc("writer", reuse=False)
def test_header_table_write_keeps_blank_and_field_size_after_a_link_uno(ctx: Any, doc: Any) -> None:
    """A header-table blank and page-number field stay 7pt after a link line is read and written back."""
    from plugin.framework.uno_context import supports_service
    from plugin.tests.testing_utils import TestingFactory
    from plugin.writer.page import PageGetHeaderFooterText, PageSetHeaderFooterText

    standard = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
    standard.setPropertyValue("HeaderIsOn", True)
    header = standard.getPropertyValue("HeaderText")
    header.setString("")
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(1, 1)
    header.insertTextContent(header.getStart(), tbl, False)
    cell = tbl.getCellByName("A1")
    cell.setString("")
    _fill_link_blank_field_text(doc, cell)

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    read = PageGetHeaderFooterText().execute(tool_ctx, style="Standard", region="header", include_images=True)
    assert read.get("status") == "ok", read
    wrote = PageSetHeaderFooterText().execute(tool_ctx, style="Standard", region="header", content=read["content"])
    assert wrote.get("status") == "ok", wrote
    header_after = standard.getPropertyValue("HeaderText")
    table = next(el for el in _paragraphs(header_after) if supports_service(el, "com.sun.star.text.TextTable"))
    _assert_blank_and_field_keep_size(_paragraphs(table.getCellByName("A1")))


@native_test
@with_native_doc("writer")
def test_copy_flow_into_xtext_keeps_blank_and_field_size_uno(ctx: Any, doc: Any) -> None:
    """copy_flow_into_xtext keeps a 7pt blank, a 7pt field line, and a 7pt field after plain text."""
    from plugin.writer.range_copy import copy_flow_into_xtext

    standard = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
    standard.setPropertyValue("HeaderIsOn", True)
    standard.setPropertyValue("FooterIsOn", True)
    footer = standard.getPropertyValue("FooterText")
    dest = standard.getPropertyValue("HeaderText")
    _fill_link_blank_field_text(doc, footer)
    cur = footer.createTextCursor()
    cur.gotoEnd(False)
    footer.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
    footer.insertString(cur, "Page ", False)
    _insert_page_number(doc, footer)
    # Size lives on the field when the line also has plain text; a field that is
    # the whole line stores its size on the paragraph. The new line inherits 7pt
    # from the line above, so reset it and put 7pt only on the field.
    mixed = footer.createTextCursor()
    mixed.gotoEnd(False)
    mixed.gotoStartOfParagraph(False)
    mixed.gotoEndOfParagraph(True)
    mixed.setPropertyToDefault("CharHeight")
    run = footer.createTextCursor()
    run.gotoEnd(False)
    run.goLeft(1, True)
    run.setPropertyValue("CharHeight", 7.0)

    copy_flow_into_xtext(doc, footer, dest)

    paras = _paragraphs(dest)
    _assert_blank_and_field_keep_size(paras)
    mixed_field = _text_field_portion(paras[4])
    assert mixed_field.getPropertyValue("CharHeight") == 7.0, mixed_field.getPropertyValue("CharHeight")


def _apply_bare_url_link(text: Any, needle: str) -> None:
    found = text.getString().index(needle)
    cur = text.createTextCursor()
    cur.gotoStart(False)
    cur.goRight(found, False)
    cur.goRight(len(needle), True)
    cur.setPropertyValue("HyperLinkURL", "https://example.com/t")
    cur.setPropertyValue("CharColor", -1)
    cur.setPropertyValue("CharUnderline", 0)


@native_test
@with_native_doc("writer", reuse=False)
def test_footer_write_bare_url_link_does_not_turn_blue_uno(ctx: Any, doc: Any) -> None:
    """A footer link with only HyperLinkURL stays un-underlined and does not turn blue after the write back."""
    from plugin.tests.testing_utils import TestingFactory
    from plugin.writer.page import PageGetHeaderFooterText, PageSetHeaderFooterText

    standard = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
    standard.setPropertyValue("FooterIsOn", True)
    footer = standard.getPropertyValue("FooterText")
    footer.setString("bare link")
    _apply_bare_url_link(footer, "bare link")

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    read = PageGetHeaderFooterText().execute(tool_ctx, style="Standard", region="footer", include_images=True)
    assert read.get("status") == "ok", read
    wrote = PageSetHeaderFooterText().execute(tool_ctx, style="Standard", region="footer", content=read["content"])
    assert wrote.get("status") == "ok", wrote
    link = _portion_with(_paragraphs(standard.getPropertyValue("FooterText"))[0], "bare link")
    assert link.getPropertyValue("CharColor") in (-1, 0), link.getPropertyValue("CharColor")
    assert link.getPropertyValue("CharUnderline") == 0, link.getPropertyValue("CharUnderline")


@native_test
@with_native_doc("writer", reuse=False)
def test_header_table_write_bare_url_link_does_not_turn_blue_uno(ctx: Any, doc: Any) -> None:
    """A header-table link with only HyperLinkURL stays un-underlined and does not turn blue after the write back."""
    from plugin.framework.uno_context import supports_service
    from plugin.tests.testing_utils import TestingFactory
    from plugin.writer.page import PageGetHeaderFooterText, PageSetHeaderFooterText

    standard = doc.getStyleFamilies().getByName("PageStyles").getByName("Standard")
    standard.setPropertyValue("HeaderIsOn", True)
    header = standard.getPropertyValue("HeaderText")
    header.setString("")
    tbl = doc.createInstance("com.sun.star.text.TextTable")
    tbl.initialize(1, 1)
    header.insertTextContent(header.getStart(), tbl, False)
    cell = tbl.getCellByName("A1")
    cell.setString("bare link")
    _apply_bare_url_link(cell, "bare link")

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    read = PageGetHeaderFooterText().execute(tool_ctx, style="Standard", region="header", include_images=True)
    assert read.get("status") == "ok", read
    wrote = PageSetHeaderFooterText().execute(tool_ctx, style="Standard", region="header", content=read["content"])
    assert wrote.get("status") == "ok", wrote
    header_after = standard.getPropertyValue("HeaderText")
    table = next(el for el in _paragraphs(header_after) if supports_service(el, "com.sun.star.text.TextTable"))
    link = _portion_with(_paragraphs(table.getCellByName("A1"))[0], "bare link")
    assert link.getPropertyValue("CharColor") in (-1, 0), link.getPropertyValue("CharColor")
    assert link.getPropertyValue("CharUnderline") == 0, link.getPropertyValue("CharUnderline")


@native_test
@with_native_doc("writer", reuse=False)
def test_copy_cell_xtext_keeps_bare_url_field_size_uno(ctx: Any, doc: Any) -> None:
    """A cell copy keeps a 7pt URL-only page-number field after normal-size text."""
    from plugin.doc.text_helpers import TrackedDeletions
    from plugin.writer.range_copy import _copy_cell_xtext

    text = doc.getText()
    src_tbl = doc.createInstance("com.sun.star.text.TextTable")
    src_tbl.initialize(1, 1)
    text.insertTextContent(text.getEnd(), src_tbl, False)
    cell = src_tbl.getCellByName("A1")
    cur = cell.createTextCursor()
    cell.insertString(cur, "Page ", False)
    _insert_page_number(doc, cell)
    field_run = cell.createTextCursor()
    field_run.gotoEnd(False)
    field_run.goLeft(1, True)
    field_run.setPropertyValue("CharHeight", 7.0)
    field_run.setPropertyValue("HyperLinkURL", "https://example.com/t")
    field_run.setPropertyValue("CharColor", -1)
    field_run.setPropertyValue("CharUnderline", 0)

    dest_tbl = doc.createInstance("com.sun.star.text.TextTable")
    dest_tbl.initialize(1, 1)
    text.insertTextContent(text.getEnd(), dest_tbl, False)
    _copy_cell_xtext(doc, cell, doc, dest_tbl.getCellByName("A1"), TrackedDeletions(doc))

    copied = _text_field_portion(_paragraphs(dest_tbl.getCellByName("A1"))[0])
    assert copied.getPropertyValue("CharHeight") == 7.0, copied.getPropertyValue("CharHeight")
    assert copied.getPropertyValue("HyperLinkURL") == "https://example.com/t", copied.getPropertyValue("HyperLinkURL")
    assert copied.getPropertyValue("CharUnderline") == 0, copied.getPropertyValue("CharUnderline")
    assert copied.getPropertyValue("CharColor") in (-1, 0), copied.getPropertyValue("CharColor")


@native_test
@with_native_doc("writer", reuse=False)
def test_range_read_joined_bare_url_link_keeps_plain_look_uno(ctx: Any, doc: Any) -> None:
    """A range read of a tracked join keeps a URL-only link black and un-underlined, like the full read."""
    from plugin.tests.testing_utils import TestingFactory
    from plugin.writer.get_document_content import GetDocumentContent
    from tests.writer.doc_builders import strike_substring

    text = doc.getText()
    cur = text.createTextCursor()
    text.insertString(cur, "Alpha gone", False)
    text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
    text.insertString(cur, "bare link end", False)
    text.insertControlCharacter(cur, PARAGRAPH_BREAK, False)
    text.insertString(cur, "last", False)
    _apply_bare_url_link(text, "bare link")
    strike_substring(doc, text, "gone\n", ctx=ctx, author="Alice")

    tool_ctx = TestingFactory.create_context(doc=doc, ctx=ctx, env="native")
    full = GetDocumentContent().execute(tool_ctx, scope="full")
    assert full.get("status") == "ok", full
    rng = GetDocumentContent().execute(tool_ctx, scope="range", start=0, end=full["document_length"])
    assert rng.get("status") == "ok", rng
    full_block = _plain_html_block(full["content"], "bare link")
    range_block = _plain_html_block(rng["content"], "bare link")
    assert "color:#000000" in full_block, full_block
    assert "text-decoration:none" in full_block, full_block
    assert "color:#000000" in range_block, range_block
    assert "text-decoration:none" in range_block, range_block
