"""Unit tests for ``plugin.writer.edit_locks``."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

from tests.testing_utils import FakeUnoEnum, mock_portion


def test_append_locked_matches_note():
    from plugin.writer.edit_locks import EditLock, append_locked_matches_note

    locks = [
        EditLock("PROTECTED_SECTION", "Locked", "msg1"),
        EditLock("PROTECTED_SECTION", "Locked", "msg2"),
    ]
    res = {"status": "ok", "message": "Done."}
    append_locked_matches_note(res, locks)
    assert res["message"] == "Done. 2 more match(es) are in protected or linked content ('Locked') and were not changed."

    unchanged_empty = {"status": "ok", "message": "Done."}
    append_locked_matches_note(unchanged_empty, [])
    assert unchanged_empty["message"] == "Done."

    unchanged_err = {"status": "error", "message": "Failed."}
    append_locked_matches_note(unchanged_err, locks)
    assert unchanged_err["message"] == "Failed."


def test_pending_change_authors_holds_redlines_until_scan_ends():
    from plugin.writer.edit_locks import pending_change_authors
    from tests.writer.doc_builders import streaming_redlines_probe

    redlines, released, seen_released_during_scan = streaming_redlines_probe()
    model = MagicMock()
    model.getRedlines.return_value = redlines
    assert pending_change_authors(model) == []
    assert seen_released_during_scan == [False]
    assert released == [True]


def _fake_frame_obj(service: str, name: str, *, clsid: str = ""):
    obj = MagicMock()
    obj.getName.return_value = name
    obj.supportsService.side_effect = lambda s: s == service
    obj.CLSID = clsid
    return obj


def _fake_para(portions, anchored=()):
    para = MagicMock()
    para.supportsService.side_effect = lambda s: s == "com.sun.star.text.Paragraph"
    para.createEnumeration.side_effect = lambda: FakeUnoEnum(portions)
    para.createContentEnumeration.side_effect = lambda _svc: FakeUnoEnum(anchored)
    return para


def _fake_range_for_paras(paras, *, collapsed: bool = False):
    text = MagicMock()
    text.compareRegionStarts.return_value = 0 if collapsed else 1
    rng = MagicMock()
    rng.getText.return_value = text
    cur = MagicMock()
    cur.createEnumeration.side_effect = lambda: FakeUnoEnum(paras)
    text.createTextCursorByRange.return_value = cur
    return rng


def test_inventory_range_objects_classifies_all_inline_and_anchored_objects():
    from plugin.writer import edit_locks

    ann_field = MagicMock()
    ann_field.getPropertyValue.side_effect = lambda k: "Alice" if k == "Author" else ""
    bm_user = MagicMock()
    bm_user.getName.return_value = "_Ref100"
    bm_mcp = MagicMock()
    bm_mcp.getName.return_value = "_mcp_abc123"
    fn = MagicMock()
    fn.supportsService.return_value = False
    fn.getAnchor.return_value.getString.return_value = "1"
    page_field = MagicMock()
    page_field.supportsService.side_effect = lambda s: s == "com.sun.star.text.textfield.PageNumber"
    xref_field = MagicMock()
    xref_field.supportsService.return_value = False

    frame_obj = _fake_frame_obj("com.sun.star.text.TextFrame", "Box1")
    chart_obj = _fake_frame_obj(
        "com.sun.star.text.TextEmbeddedObject",
        "Object1",
        clsid="12DCAE26-281F-416F-a234-c3086127382e",
    )
    pic_obj = _fake_frame_obj("com.sun.star.text.TextGraphicObject", "SigPic")
    at_para_pic = _fake_frame_obj("com.sun.star.text.TextGraphicObject", "LogoPara")

    bm_goback = MagicMock()
    bm_goback.getName.return_value = "_GoBack"
    bm_xref_head = MagicMock()
    bm_xref_head.getName.return_value = "__RefHeading___1"
    para = _fake_para(
        [
            mock_portion("Text", "Alpha "),
            mock_portion("Annotation", "", TextField=ann_field),
            mock_portion("Bookmark", "", Bookmark=bm_user),
            mock_portion("Bookmark", "", Bookmark=bm_mcp),
            mock_portion("Bookmark", "", Bookmark=bm_goback, IsCollapsed=True),
            mock_portion("Bookmark", "", Bookmark=bm_xref_head),
            mock_portion("Footnote", "1", Footnote=fn),
            mock_portion("TextField", "1", TextField=page_field),
            mock_portion("TextField", "Clause 4", TextField=xref_field),
            mock_portion("ContentControl", ""),
            mock_portion("TextFieldStart", ""),
            mock_portion("Frame", "", contents=[frame_obj, chart_obj, pic_obj]),
        ],
        anchored=[at_para_pic],
    )
    rng = _fake_range_for_paras([para])

    items = edit_locks.inventory_range_objects(None, rng, check_sections=False)
    kinds = [(obj.kind, obj.name) for obj in items]
    assert kinds == [
        ("comment", "Alice"),
        ("bookmark", "_Ref100"),
        ("footnote", "footnote 1"),
        ("field", "page-number"),
        ("field", ""),
        ("content_control", ""),
        ("form_field", "TextFieldStart"),
        ("frame", "Box1"),
        ("chart", "Object1"),
        ("image", "SigPic"),
    ]
    # _mcp_*, Word's _GoBack, and single-paragraph __RefHeading__* marks are skipped.
    assert not any(obj.name in ("_mcp_abc123", "_GoBack", "__RefHeading___1") for obj in items)
    assert not any(obj.name == "LogoPara" for obj in items)

    # Across multiple paragraphs, __RefHeading__* IS deleted by Writer so it is inventoried.
    multi_rng = _fake_range_for_paras([para, _fake_para([mock_portion("Text", "Second")])])
    multi_items = edit_locks.inventory_range_objects(None, multi_rng, check_sections=False)
    assert any(obj.kind == "bookmark" and obj.name == "__RefHeading___1" for obj in multi_items)

    with_para = edit_locks.inventory_range_objects(
        None, rng, check_sections=False, include_paragraph_anchored=True
    )
    assert any(obj.kind == "image" and obj.name == "LogoPara" for obj in with_para)


def test_range_replace_lock_allows_carried_wrappers_and_refuses_uncarried_objects():
    from plugin.writer import edit_locks

    pic_obj = _fake_frame_obj("com.sun.star.text.TextGraphicObject", "Pic1")
    page_field = MagicMock()
    page_field.supportsService.side_effect = lambda s: s == "com.sun.star.text.textfield.PageNumber"
    pt_bm = MagicMock()
    pt_bm.getName.return_value = "pt_mark"
    rng = _fake_range_for_paras(
        [
            _fake_para(
                [
                    mock_portion("Frame", "", contents=[pic_obj]),
                    mock_portion("TextField", "1", TextField=page_field),
                    mock_portion("Bookmark", "", Bookmark=pt_bm, IsCollapsed=True),
                ]
            )
        ]
    )

    # Without wrappers, picture, field, and point bookmark are refused and named.
    lock = edit_locks.range_replace_lock(None, [rng], content="<p>plain</p>", check_sections=False)
    assert lock is not None
    assert lock.code == "OBJECT_IN_REPLACE_RANGE"
    assert "Pic1" in lock.message and "page-number" in lock.message and "pt_mark" in lock.message

    # With anchor error code, code switches to OBJECT_IN_ANCHOR_RANGE.
    anc_lock = edit_locks.range_replace_lock(
        None, [rng], content="plain", code="OBJECT_IN_ANCHOR_RANGE", check_sections=False
    )
    assert anc_lock is not None and anc_lock.code == "OBJECT_IN_ANCHOR_RANGE"

    # Carrying the image wrapper, restorable field span, and point-bookmark anchor allows the write.
    carried = '<p><a id="pt_mark"/><span id="Pic1"><img src=""/></span> <span title="page-number">1</span></p>'
    assert edit_locks.range_replace_lock(None, [rng], content=carried, check_sections=False) is None

    # A range bookmark is still refused even if HTML carries <a id="...">, because import collapses it.
    rng_bm = MagicMock()
    rng_bm.getName.return_value = "rng_mark"
    rng_with_span = _fake_range_for_paras(
        [_fake_para([mock_portion("Bookmark", "", Bookmark=rng_bm, IsCollapsed=False)])]
    )
    span_lock = edit_locks.range_replace_lock(
        None, [rng_with_span], content='<p><a id="rng_mark"/>text</p>', check_sections=False
    )
    assert span_lock is not None and span_lock.code == "OBJECT_IN_REPLACE_RANGE"
    assert "rng_mark" in span_lock.message

    # Two PageNumber fields require two carried spans, not one.
    two_fields_rng = _fake_range_for_paras(
        [
            _fake_para(
                [
                    mock_portion("TextField", "1", TextField=page_field),
                    mock_portion("TextField", "2", TextField=page_field),
                ]
            )
        ]
    )
    one_field_lock = edit_locks.range_replace_lock(
        None, [two_fields_rng], content='<p><span title="page-number">1</span></p>', check_sections=False
    )
    assert one_field_lock is not None and "page-number" in one_field_lock.message
    assert (
        edit_locks.range_replace_lock(
            None,
            [two_fields_rng],
            content='<p><span title="page-number">1</span> <span title="page-number">2</span></p>',
            check_sections=False,
        )
        is None
    )

    # MathML inside an HTML comment does not count as carried; real MathML does.
    from plugin.writer.math.math_mml_convert import MATH_CLSID

    math_obj = _fake_frame_obj("com.sun.star.text.TextEmbeddedObject", "Formula1", clsid=MATH_CLSID)
    math_rng = _fake_range_for_paras([_fake_para([mock_portion("Frame", "", contents=[math_obj])])])
    assert (
        edit_locks.range_replace_lock(
            None, [math_rng], content="<p>x</p><!-- <math><mi>a</mi></math> -->", check_sections=False
        )
        is not None
    )
    assert (
        edit_locks.range_replace_lock(
            None, [math_rng], content="<p><math><mi>a</mi></math></p>", check_sections=False
        )
        is None
    )

    # Empty <ruby><rt></rt></ruby> produces no ruby span and is refused; non-empty <rt> passes.
    ruby_rng = _fake_range_for_paras([_fake_para([mock_portion("Ruby", "漢字")])])
    assert (
        edit_locks.range_replace_lock(
            None, [ruby_rng], content="<p><ruby>漢字<rt></rt></ruby></p>", check_sections=False
        )
        is not None
    )
    assert (
        edit_locks.range_replace_lock(
            None, [ruby_rng], content="<p><ruby>漢字<rt>かんじ</rt></ruby></p>", check_sections=False
        )
        is None
    )


def test_carried_anchor_ids_requires_real_id_or_name_attribute():
    from plugin.writer import edit_locks

    assert edit_locks._carried_anchor_ids('<a data-id="keep">t</a>') == frozenset()
    assert edit_locks._carried_anchor_ids('<a id="ok">t</a>') == {"ok"}
    assert edit_locks._carried_anchor_ids('<a href="#x" name="n2"></a>') == {"n2"}


def test_inventory_range_objects_detects_page_breaks_and_formatted_tables():
    from types import SimpleNamespace
    from plugin.writer import edit_locks

    p0 = _fake_para([mock_portion("Text", "First")])
    p0.getPropertyState.return_value = SimpleNamespace(value="DIRECT_VALUE")
    p0.getPropertyValue.side_effect = lambda k: SimpleNamespace(value="PAGE_BEFORE") if k == "BreakType" else ""
    p1 = _fake_para([mock_portion("Text", "Second")])
    p1.getPropertyState.return_value = SimpleNamespace(value="DIRECT_VALUE")
    p1.getPropertyValue.side_effect = lambda k: "Landscape" if k == "PageDescName" else None
    p2_style_break = _fake_para([mock_portion("Text", "Third")])
    p2_style_break.getPropertyState.return_value = SimpleNamespace(value="DEFAULT_VALUE")
    p2_style_break.getPropertyValue.side_effect = lambda k: SimpleNamespace(value="PAGE_BEFORE") if k == "BreakType" else ""

    tbl = MagicMock()
    tbl.supportsService.side_effect = lambda s: s == "com.sun.star.text.TextTable"
    tbl.getName.return_value = "FeesTable"
    tbl.getPropertyValue.side_effect = lambda k: True if k == "RepeatHeadline" else (
        1 if k == "HeaderRowCount" else (-1 if k == "BackColor" else (6 if k == "HoriOrient" else (0 if "Margin" in k else (True if k == "Split" else ""))))
    )
    tbl.getCellNames.return_value = []
    tbl.getRows.return_value.getCount.return_value = 0
    tbl.getColumns.return_value.getCount.return_value = 0

    tbl_brk = MagicMock()
    tbl_brk.supportsService.side_effect = lambda s: s == "com.sun.star.text.TextTable"
    tbl_brk.getName.return_value = "BreakTable"
    tbl_brk.getPropertyValue.side_effect = lambda k: (
        SimpleNamespace(value="PAGE_BEFORE")
        if k == "BreakType"
        else (-1 if k == "BackColor" else (6 if k == "HoriOrient" else (0 if "Margin" in k or k == "HeaderRowCount" else (True if k == "Split" else ""))))
    )
    tbl_brk.getCellNames.return_value = []
    tbl_brk.getRows.return_value.getCount.return_value = 0
    tbl_brk.getColumns.return_value.getCount.return_value = 0

    text = MagicMock()
    cur = MagicMock()
    cur.createEnumeration.side_effect = lambda: FakeUnoEnum([p0, tbl, p1, p2_style_break, tbl_brk])
    text.createTextCursorByRange.return_value = cur
    text.compareRegionStarts.return_value = 1
    rng = MagicMock()
    rng.getText.return_value = text

    without_first = edit_locks.inventory_range_objects(
        None, rng, check_sections=False, check_table_formatting=True,
    )
    # Paragraph breaks are verified post-import for block writes (not refused pre-import);
    # table breaks stay refused pre-import.
    assert [(o.kind, o.name) for o in without_first] == [
        ("formatted_table", "FeesTable"),
        ("page_break", "PAGE_BEFORE"),
    ]

    # Inline replacements request include_paragraph_breaks=True and refuse paragraph breaks pre-import.
    with_para_breaks = edit_locks.inventory_range_objects(
        None, rng, check_sections=False, check_table_formatting=False, include_paragraph_breaks=True,
    )
    assert [(o.kind, o.name) for o in with_para_breaks] == [
        ("page_break", "Landscape"),
        ("page_break", "PAGE_BEFORE"),
    ]

    cur.createEnumeration.side_effect = lambda: FakeUnoEnum([p0, p1])
    assert edit_locks.range_replace_lock(None, [rng], content="<p>A</p><p>B</p>", check_sections=False) is None
    assert edit_locks.range_replace_lock(
        None, [rng], content="<p>A</p><p>B</p>", check_sections=False, expected_block_count=2
    ) is None
    shrink_lock = edit_locks.range_replace_lock(
        None, [rng], content="<p>Only one</p>", check_sections=False, expected_block_count=1
    )
    assert shrink_lock is not None and shrink_lock.code == "OBJECT_IN_REPLACE_RANGE"
    inline_lock = edit_locks.range_replace_lock(None, [rng], content="<b>inline</b>", check_sections=False)
    assert inline_lock is not None and inline_lock.code == "OBJECT_IN_REPLACE_RANGE"
    assert "Landscape" in inline_lock.message

    # _section_lock_from_objects: enclosed formatted sections refuse when check_enclosed_formatted_sections=True,
    # while endpoint formatted sections (editing inside a 2-col section) stay allowed.
    endpoint_fmt = [edit_locks.RangeObject("formatted_section", "section 'Cols'", "Cols", "SECTION_BOUNDARY")]
    enclosed_fmt = [
        edit_locks.RangeObject("enclosed_section", "section 'Cols'", "Cols", "SECTION_BOUNDARY"),
        edit_locks.RangeObject("enclosed_formatted_section", "section 'Cols'", "Cols", "SECTION_BOUNDARY"),
    ]
    assert edit_locks._section_lock_from_objects(
        endpoint_fmt, replacing=True, check_enclosed_formatted_sections=True,
    ) is None
    sec_lock = edit_locks._section_lock_from_objects(
        enclosed_fmt, replacing=True, check_enclosed_formatted_sections=True,
    )
    assert sec_lock is not None and sec_lock.code == "SECTION_BOUNDARY" and sec_lock.subject == "Cols"
    full_lock = edit_locks._section_lock_from_objects(enclosed_fmt, replacing=True, full_document=True)
    assert full_lock is not None and full_lock.code == "SECTION_BOUNDARY"


def test_inventory_and_recorded_replace_lock_find_notes_in_content_control_and_metadata():
    from plugin.writer import edit_locks

    fn = MagicMock()
    fn.supportsService.return_value = False
    fn.getAnchor.return_value.getString.return_value = "1"
    endnote = MagicMock()
    endnote.supportsService.side_effect = lambda s: s == "com.sun.star.text.Endnote"
    mf_fn = MagicMock()
    mf_fn.supportsService.return_value = False

    cc_container = MagicMock()
    cc_container.createEnumeration.side_effect = lambda: FakeUnoEnum(
        [
            mock_portion("Text", "Alpha"),
            mock_portion("Footnote", "1", Footnote=fn),
            mock_portion("Text", " beta."),
        ]
    )
    meta_container = MagicMock()
    meta_container.createEnumeration.side_effect = lambda: FakeUnoEnum(
        [
            mock_portion("Text", "Gamma"),
            mock_portion("Footnote", "i", Footnote=endnote),
        ]
    )
    meta_field = MagicMock()
    meta_field.supportsService.side_effect = lambda s: s == "com.sun.star.text.textfield.MetadataField"
    meta_field.createEnumeration.side_effect = lambda: FakeUnoEnum(
        [
            mock_portion("Text", "Delta"),
            mock_portion("Footnote", "2", Footnote=mf_fn),
        ]
    )
    para = _fake_para(
        [
            mock_portion("ContentControl", "", ContentControl=cc_container),
            mock_portion("InContentMetadata", "", InContentMetadata=meta_container),
            mock_portion("TextField", "", TextField=meta_field),
        ]
    )
    rng = _fake_range_for_paras([para])

    items = edit_locks.inventory_range_objects(None, rng, check_sections=False)
    assert [(obj.kind, obj.label) for obj in items] == [
        ("content_control", "content control (ContentControl)"),
        ("footnote", "footnote or endnote (Footnote)"),
        ("metadata", "metadata field (InContentMetadata)"),
        ("footnote", "endnote (Footnote)"),
        ("metadata", "metadata field (MetadataField)"),
        ("footnote", "footnote or endnote (Footnote)"),
    ]

    lock = edit_locks.recorded_replace_lock(None, [rng], check_frames=True)
    assert lock is not None
    assert lock.code == "OBJECT_IN_REPLACE_RANGE"
    assert "footnote or endnote (Footnote)" in lock.subject
    assert "endnote (Footnote)" in lock.subject
    assert "footnote_delete" in lock.message

    anchor_lock = edit_locks.recorded_replace_lock(None, [rng], code="OBJECT_IN_ANCHOR_RANGE", check_frames=True)
    assert anchor_lock is not None
    assert anchor_lock.code == "OBJECT_IN_ANCHOR_RANGE"

    # Top-level MetadataField holding only a footnote is refused on its own.
    mf_only = _fake_range_for_paras([_fake_para([mock_portion("TextField", "", TextField=meta_field)])])
    mf_lock = edit_locks.recorded_replace_lock(None, [mf_only], check_frames=False)
    assert mf_lock is not None
    assert mf_lock.code == "OBJECT_IN_REPLACE_RANGE"
    assert "footnote" in mf_lock.subject

    # delete_notes=True allows HTML without read note link markup and refuses markup or delete_notes=False.
    assert edit_locks.recorded_replace_lock(None, [rng], content="<p>New</p>", delete_notes=True, check_frames=True) is None
    markup_lock = edit_locks.recorded_replace_lock(
        None, [rng], content='<p>A<a id="body_ftn1" href="#ftn1">1</a></p>', delete_notes=True, check_frames=True,
    )
    assert markup_lock is not None and markup_lock.code == "OBJECT_IN_REPLACE_RANGE"
    unquoted_lock = edit_locks.recorded_replace_lock(
        None, [rng], content="<p>A<a id=body_ftn1 href=#ftn1>1</a></p>", delete_notes=True, check_frames=True,
    )
    assert unquoted_lock is not None and unquoted_lock.code == "OBJECT_IN_REPLACE_RANGE"
    plain_lock = edit_locks.recorded_replace_lock(
        None, [rng], content="<p>New</p>", delete_notes=False, check_frames=True,
    )
    assert plain_lock is not None and plain_lock.code == "OBJECT_IN_REPLACE_RANGE"


def test_recorded_replace_lock_refuses_uncarried_frames_and_allows_carried():
    from plugin.writer import edit_locks

    frame_obj = MagicMock()
    frame_obj.getName.return_value = "CharBox"
    frame_obj.supportsService.side_effect = lambda s: s == "com.sun.star.text.TextFrame"

    nameless_frame = MagicMock()
    nameless_frame.getName.return_value = ""
    nameless_frame.supportsService.side_effect = lambda s: s == "com.sun.star.text.TextFrame"

    shape_obj = MagicMock()
    shape_obj.getName.return_value = "Callout 1"
    shape_obj.supportsService.side_effect = lambda s: s == "com.sun.star.drawing.Shape"

    frame_portion = mock_portion("Frame", "")
    frame_portion.createContentEnumeration.side_effect = lambda _svc: FakeUnoEnum([frame_obj])
    nameless_portion = mock_portion("Frame", "")
    nameless_portion.createContentEnumeration.side_effect = lambda _svc: FakeUnoEnum([nameless_frame])
    shape_portion = mock_portion("Frame", "")
    shape_portion.createContentEnumeration.side_effect = lambda _svc: FakeUnoEnum([shape_obj])

    frame_rng = _fake_range_for_paras([_fake_para([mock_portion("Text", "Hello "), frame_portion])])
    nameless_rng = _fake_range_for_paras([_fake_para([mock_portion("Text", "Hello "), nameless_portion])])
    shape_rng = _fake_range_for_paras([_fake_para([mock_portion("Text", "Hello "), shape_portion])])

    # Uncarried frame is refused on recorded writes.
    lock = edit_locks.recorded_replace_lock(None, [frame_rng], content="<p>Hello</p>", check_frames=True)
    assert lock is not None
    assert lock.code == "OBJECT_IN_REPLACE_RANGE"
    assert "CharBox" in lock.subject

    anchor_lock = edit_locks.recorded_replace_lock(
        None, [frame_rng], content="<p>Hello</p>", code="OBJECT_IN_ANCHOR_RANGE", check_frames=True,
    )
    assert anchor_lock is not None
    assert anchor_lock.code == "OBJECT_IN_ANCHOR_RANGE"

    # Carried frame wrapper passes.
    carried_html = '<p>Hello <span id="CharBox"><!--Next \'div\' was a \'draw:text-box\'.--><div><p>x</p></div></span></p>'
    assert edit_locks.recorded_replace_lock(None, [frame_rng], content=carried_html, check_frames=True) is None

    # Nameless frame can never be carried and always fails closed.
    nameless_lock = edit_locks.recorded_replace_lock(None, [nameless_rng], content=carried_html, check_frames=True)
    assert nameless_lock is not None
    assert nameless_lock.code == "OBJECT_IN_REPLACE_RANGE"

    # Drawing shapes are not refused by the frame lock.
    assert edit_locks.recorded_replace_lock(None, [shape_rng], content="<p>Hello</p>", check_frames=True) is None

    # Surgical plain-text replace and non-HTML tools pass check_frames=False, while still refusing footnotes.
    assert edit_locks.recorded_replace_lock(None, [frame_rng], content="Hello", check_frames=False) is None

    fn = MagicMock()
    fn.supportsService.return_value = False
    both_rng = _fake_range_for_paras(
        [_fake_para([frame_portion, mock_portion("Footnote", "1", Footnote=fn)])]
    )
    both_lock = edit_locks.recorded_replace_lock(None, [both_rng], content="<p>Hello</p>", check_frames=True)
    assert both_lock is not None
    assert "footnote" in both_lock.subject
    # delete_notes=True skips only the note check, never the frame check.
    both_delete_notes = edit_locks.recorded_replace_lock(
        None, [both_rng], content="<p>Hello</p>", delete_notes=True, check_frames=True,
    )
    assert both_delete_notes is not None
    assert both_delete_notes.code == "OBJECT_IN_REPLACE_RANGE"
    assert "CharBox" in both_delete_notes.subject
    both_no_frames = edit_locks.recorded_replace_lock(None, [both_rng], content="Hello", check_frames=False)
    assert both_no_frames is not None
    assert "footnote" in both_no_frames.subject


def test_range_elements_skips_uno_same_for_xtext_cell_and_cursor(monkeypatch):
    """range_elements must not call @main_thread_only uno_same on XText, cell, or cursor inputs."""
    from plugin.writer import edit_locks

    def _forbid_uno_same(_a: Any, _b: Any) -> bool:
        raise AssertionError("uno_same must not be called by range_elements")

    monkeypatch.setattr(edit_locks, "uno_same", _forbid_uno_same)

    # XText (body) and SwXCell (CellProperties) enumerate directly even when start == end.
    body_para = _fake_para([mock_portion("Text", "Body")])
    body = MagicMock()
    body.supportsService.side_effect = lambda s: s == "com.sun.star.text.Text"
    body.compareRegionStarts.return_value = 0
    body.createEnumeration.side_effect = lambda: FakeUnoEnum([body_para])
    assert edit_locks.range_elements(body) == [body_para]

    cell_para = _fake_para([mock_portion("Text", "")])
    cell = MagicMock()
    cell.supportsService.side_effect = lambda s: s == "com.sun.star.text.CellProperties"
    cell.compareRegionStarts.return_value = 0
    cell.createEnumeration.side_effect = lambda: FakeUnoEnum([cell_para])
    assert edit_locks.range_elements(cell) == [cell_para]

    # TextCursor / TextRange still checks compareRegionStarts and enumerates via createTextCursorByRange.
    cur_para = _fake_para([mock_portion("Text", "Span")])
    text = MagicMock()
    text.compareRegionStarts.return_value = 1
    enum_cur = MagicMock()
    enum_cur.createEnumeration.side_effect = lambda: FakeUnoEnum([cur_para])
    text.createTextCursorByRange.return_value = enum_cur
    cursor = MagicMock()
    cursor.supportsService.side_effect = lambda s: s == "com.sun.star.text.TextCursor"
    cursor.getText.return_value = text
    assert edit_locks.range_elements(cursor) == [cur_para]

    text.compareRegionStarts.return_value = 0
    assert edit_locks.range_elements(cursor) == []


def test_range_replace_lock_footnote_message_omits_track_changes():
    """Untracked footnote/endnote locks suggest footnote_edit and search, not Track Changes, and keep other-object advice."""
    from plugin.writer import edit_locks

    fake_note = MagicMock()
    fake_note.supportsService.side_effect = lambda s: False
    rng = _fake_range_for_paras([_fake_para([mock_portion("Footnote", "", Footnote=fake_note)])])

    for kwargs in (
        {},
        {"code": "OBJECT_IN_ANCHOR_RANGE"},
        {"full_document": True},
    ):
        lock = edit_locks.range_replace_lock(None, [rng], **kwargs)
        assert lock is not None
        assert "turn on Track Changes" not in lock.message
        assert "footnote_edit" in lock.message
        assert "footnote_delete" in lock.message
        assert "search replace" in lock.message

    fake_field = MagicMock()
    fake_field.supportsService.side_effect = lambda s: False
    mixed = _fake_range_for_paras(
        [_fake_para([mock_portion("Footnote", "", Footnote=fake_note), mock_portion("TextField", "", TextField=fake_field)])]
    )
    mixed_lock = edit_locks.range_replace_lock(None, [mixed], code="OBJECT_IN_ANCHOR_RANGE")
    assert mixed_lock is not None
    assert "turn on Track Changes" not in mixed_lock.message
    assert "Choose anchors" in mixed_lock.message
    assert "dedicated tool" in mixed_lock.message
    assert "footnote_edit" in mixed_lock.message
    assert "footnote_delete" in mixed_lock.message


def test_range_replace_lock_delete_notes_unless_content_carries_note_markup():
    """delete_notes skips footnotes unless content carries read note link markup, and still locks other objects."""
    from plugin.writer import edit_locks

    fake_note = MagicMock()
    fake_note.supportsService.side_effect = lambda s: False
    rng = _fake_range_for_paras([_fake_para([mock_portion("Footnote", "", Footnote=fake_note)])])

    assert edit_locks.range_replace_lock(None, [rng], content="<p>x</p>", delete_notes=True) is None
    assert (
        edit_locks.range_replace_lock(
            None, [rng], content='<p data-id="ftn0"><a href="#ftnotes">x</a></p>', delete_notes=True
        )
        is None
    )

    for marked in (
        '<p>N<a href="#ftn0" id="body_ftn0">1</a></p>',
        '<p>N<a href="&#35;ftn0" id="body&#95;ftn0">1</a></p>',
        '<p><a id="ftn12" href="#body_ftn12">12</a> body</p>',
        "<p><a HREF='#FTN3'>3</a></p>",
    ):
        lock = edit_locks.range_replace_lock(None, [rng], content=marked, delete_notes=True)
        assert lock is not None, marked
        assert "footnote" in lock.subject.lower(), (marked, lock)

    fake_field = MagicMock()
    fake_field.supportsService.side_effect = lambda s: False
    mixed = _fake_range_for_paras(
        [_fake_para([mock_portion("Footnote", "", Footnote=fake_note), mock_portion("TextField", "", TextField=fake_field)])]
    )
    mixed_lock = edit_locks.range_replace_lock(None, [mixed], content="<p>x</p>", delete_notes=True)
    assert mixed_lock is not None
    assert "TextField" in mixed_lock.subject
    assert "footnote" not in mixed_lock.subject.lower()
    assert "footnote_edit" not in mixed_lock.message


def test_plain_text_blockers_skips_only_shown_form_fields_when_asked():
    """include_shown_form_fields=False skips TextFieldStartEnd while keeping text form fields blocked."""
    from plugin.writer import edit_locks

    p_text = mock_portion("Text", "Agree ")
    p_text.TextPortionType = "Text"
    p_cb = mock_portion("TextFieldStartEnd", "\u2610")
    p_cb.TextPortionType = "TextFieldStartEnd"
    p_ft = mock_portion("TextFieldStart", "")
    p_ft.TextPortionType = "TextFieldStart"
    para = _fake_para([p_text, p_cb, p_ft])
    para.getPropertyValue.return_value = False
    text_obj = _fake_range_for_paras([para])
    text_obj.supportsService.return_value = False
    text_obj.createEnumeration.side_effect = lambda: FakeUnoEnum([para])

    assert edit_locks.plain_text_blockers(None, text_obj) == [
        "form field (TextFieldStartEnd)",
        "form field (TextFieldStart)",
    ]
    assert edit_locks.plain_text_blockers(None, text_obj, include_shown_form_fields=False) == [
        "form field (TextFieldStart)",
    ]


def test_note_label_empty_and_numbered_marks():
    """Empty endnotes use 'an endnote' and empty footnotes use 'a footnote'."""
    from plugin.writer import edit_locks

    def _note(is_endnote: bool, mark: str) -> MagicMock:
        note = MagicMock()
        note.supportsService.side_effect = lambda s: is_endnote and s == "com.sun.star.text.Endnote"
        note.getAnchor.return_value.getString.return_value = mark
        return note

    assert edit_locks.note_label(_note(False, "1")) == "footnote 1"
    assert edit_locks.note_label(_note(True, "i")) == "endnote i"
    assert edit_locks.note_label(_note(False, "")) == "a footnote"
    assert edit_locks.note_label(_note(True, "  ")) == "an endnote"
