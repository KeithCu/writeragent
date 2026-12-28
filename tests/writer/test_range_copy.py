"""Unit tests for plugin/writer/range_copy.py."""
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from plugin.framework.errors import DocumentDisposedError
from plugin.tests.testing_utils import DisposedException
from plugin.writer import range_copy as rc


@pytest.fixture(autouse=True)
def _clear_scratch_style_holds():
    rc._scratch_style_holds.clear()
    rc._synced_scratch_styles.clear()
    rc._synced_scratch_doc_props.clear()
    yield
    rc._scratch_style_holds.clear()
    rc._synced_scratch_styles.clear()
    rc._synced_scratch_doc_props.clear()


def test_apply_temp_para_style_returns_bool_status() -> None:
    temp_doc = MagicMock()
    temp_cursor = MagicMock()
    families = temp_doc.getStyleFamilies.return_value
    para_styles = families.getByName.return_value

    # Empty style returns False
    assert rc.apply_temp_para_style(temp_doc, temp_cursor, "") is False
    temp_cursor.setPropertyValue.assert_not_called()

    # Style missing in temp doc with no src_doc returns False
    para_styles.hasByName.return_value = False
    assert rc.apply_temp_para_style(temp_doc, temp_cursor, "CustomStyle", src_doc=None) is False
    temp_cursor.setPropertyValue.assert_not_called()

    # src_doc present, source family has no such name -> False
    src_doc = MagicMock()
    src_styles = src_doc.getStyleFamilies.return_value.getByName.return_value
    src_styles.hasByName.return_value = False
    assert rc.apply_temp_para_style(temp_doc, temp_cursor, "CustomStyle", src_doc=src_doc) is False
    temp_cursor.setPropertyValue.assert_not_called()

    # src_doc present, but createInstance returns None -> False
    src_styles.hasByName.return_value = True
    temp_doc.createInstance.return_value = None
    assert rc.apply_temp_para_style(temp_doc, temp_cursor, "CustomStyle", src_doc=src_doc) is False
    temp_cursor.setPropertyValue.assert_not_called()

    # Style present in temp doc applies and returns True
    para_styles.hasByName.return_value = True
    assert rc.apply_temp_para_style(temp_doc, temp_cursor, "Header") is True
    temp_cursor.setPropertyValue.assert_called_once_with("ParaStyleName", "Header")

    # Exception during setPropertyValue returns False
    temp_cursor.setPropertyValue.side_effect = RuntimeError("fail")
    assert rc.apply_temp_para_style(temp_doc, temp_cursor, "Header") is False


def test_apply_temp_para_style_missing_follow_style_returns_true() -> None:
    from typing import Any

    # Case 1: Source FollowStyle is "AbsentFollow" (absent in dest)
    temp_doc = MagicMock()
    temp_cursor = MagicMock()
    dest_family = temp_doc.getStyleFamilies.return_value.getByName.return_value
    inserted_styles: dict[str, Any] = {}
    dest_family.hasByName.side_effect = lambda name: name in inserted_styles
    dest_family.insertByName.side_effect = lambda name, clone: inserted_styles.setdefault(name, clone)

    clone1 = MagicMock()
    temp_doc.createInstance.return_value = clone1

    src_doc = MagicMock()
    src_family = src_doc.getStyleFamilies.return_value.getByName.return_value
    src_family.hasByName.return_value = True
    source_style = MagicMock()
    source_style.getParentStyle.return_value = ""

    def _get_prop1(name: str) -> Any:
        if name == "FollowStyle":
            return "AbsentFollow"
        return None

    source_style.getPropertyValue.side_effect = _get_prop1
    src_family.getByName.return_value = source_style

    with patch("plugin.writer.style_copy.copy_direct_style_properties", return_value=([], [])):
        res = rc.apply_temp_para_style(temp_doc, temp_cursor, "MyStyle", src_doc=src_doc)

    assert res is True
    temp_cursor.setPropertyValue.assert_called_with("ParaStyleName", "MyStyle")
    follow_calls = [c for c in clone1.setPropertyValue.call_args_list if c.args and c.args[0] == "FollowStyle"]
    assert follow_calls == []

    # Case 2: FollowStyle equals the style's own name (present after insert)
    temp_doc2 = MagicMock()
    temp_cursor2 = MagicMock()
    dest_family2 = temp_doc2.getStyleFamilies.return_value.getByName.return_value
    inserted_styles2: dict[str, Any] = {}
    dest_family2.hasByName.side_effect = lambda name: name in inserted_styles2

    call_order: list[str] = []

    def _insert2(name: str, cl: Any) -> None:
        call_order.append(f"insert:{name}")
        inserted_styles2[name] = cl

    dest_family2.insertByName.side_effect = _insert2

    clone2 = MagicMock()

    def _set_prop2(name: str, val: Any) -> None:
        if name == "FollowStyle":
            call_order.append(f"follow:{val}")

    clone2.setPropertyValue.side_effect = _set_prop2
    temp_doc2.createInstance.return_value = clone2

    src_doc2 = MagicMock()
    src_family2 = src_doc2.getStyleFamilies.return_value.getByName.return_value
    src_family2.hasByName.return_value = True
    source_style2 = MagicMock()
    source_style2.getParentStyle.return_value = ""
    source_style2.getPropertyValue.side_effect = lambda name: "SelfFollow" if name == "FollowStyle" else None
    src_family2.getByName.return_value = source_style2

    with patch("plugin.writer.style_copy.copy_direct_style_properties", return_value=([], [])):
        res2 = rc.apply_temp_para_style(temp_doc2, temp_cursor2, "SelfFollow", src_doc=src_doc2)

    assert res2 is True
    temp_cursor2.setPropertyValue.assert_called_with("ParaStyleName", "SelfFollow")
    assert call_order == ["insert:SelfFollow", "follow:SelfFollow"]
    rc.release_scratch_style_holds(temp_doc)
    rc.release_scratch_style_holds(temp_doc2)


def test_apply_temp_para_style_disposal_propagates() -> None:
    temp_doc = MagicMock()
    temp_cursor = MagicMock()
    temp_doc.getStyleFamilies.return_value.getByName.return_value.hasByName.return_value = False

    src_doc = MagicMock()
    src_family = src_doc.getStyleFamilies.return_value.getByName.return_value
    src_family.hasByName.return_value = True
    src_family.getByName.side_effect = DocumentDisposedError("test document disposed")

    with pytest.raises(DocumentDisposedError):
        rc.apply_temp_para_style(temp_doc, temp_cursor, "CustomStyle", src_doc=src_doc)


def test_apply_temp_para_style_raw_disposed_propagates() -> None:
    temp_doc = MagicMock()
    temp_cursor = MagicMock()
    temp_doc.getStyleFamilies.side_effect = DisposedException("scratch doc disposed")

    with pytest.raises(DocumentDisposedError):
        rc.apply_temp_para_style(temp_doc, temp_cursor, "Text body")


def test_every_para_writer_property_is_copied_by_range_reads(monkeypatch) -> None:
    """Every UNO property written from data-lo-para must be in _COPIED_PARA_PROPERTIES.

    Range and header reads copy paragraphs into a scratch document first, so any
    property missing from this list is dropped on range and header content reads.
    """
    from plugin.writer import html_import_styles, styles

    class _FakeStruct:
        Mode = 0
        Height = 0

    monkeypatch.setitem(styles.uno.__dict__, "createUnoStruct", lambda _name: _FakeStruct())
    writers = html_import_styles._para_writers()
    assert writers

    samples = {
        "text-align": "center",
        "line-height": "150%",
        "background-color": "#ff0000",
        "char-background": "#d9d9d9",
        "highlight": "#ffff00",
    }
    written_props: set[str] = set()
    for name, converter in writers.items():
        sample = samples.get(name, "1cm")
        result = converter(sample)
        assert result is not None, f"converter failed for {name}"
        written_props.add(result[0])

    assert written_props.issubset(set(rc._COPIED_PARA_PROPERTIES) | set(rc._PARA_LEVEL_CHAR_PROPERTIES))


def test_begin_next_paragraph_steps_into_the_new_paragraph_and_survives_a_refused_break() -> None:
    dest_text = MagicMock()
    cursor = MagicMock()
    rc.begin_next_paragraph(dest_text, cursor)
    dest_text.insertControlCharacter.assert_called_once_with(cursor, rc.PARAGRAPH_BREAK, False)
    cursor.gotoNextParagraph.assert_called_once_with(False)
    cursor.setPropertiesToDefault.assert_called_once_with(rc._COPIED_CHAR_PROPERTIES)

    dest_text.reset_mock()
    cursor.reset_mock()
    dest_text.insertControlCharacter.side_effect = RuntimeError("break refused")
    rc.begin_next_paragraph(dest_text, cursor)
    cursor.gotoNextParagraph.assert_not_called()
    cursor.setPropertiesToDefault.assert_not_called()


def test_copy_text_run_sets_char_style_before_comparing_automatic_color() -> None:
    """Internet link inherits blue, so CharColor -1 matches the unstyled run until the style is set."""
    portion = MagicMock()
    dest_text = MagicMock()
    cursor = MagicMock()
    cursor.getStart.return_value = MagicMock(name="start")
    run = MagicMock()
    dest_text.createTextCursorByRange.return_value = run

    color_idx = rc._COPIED_CHAR_PROPERTIES.index("CharColor")
    wanted = [""] * len(rc._COPIED_CHAR_PROPERTIES)
    wanted[0] = "Internet link"
    wanted[color_idx] = -1
    portion.getPropertyValues.return_value = tuple(wanted)

    styled = {"on": False}

    def _set(name: str, value: Any) -> None:
        if name == "CharStyleName" and value:
            styled["on"] = True

    def _current(_names: tuple[str, ...]) -> tuple[Any, ...]:
        current = [""] * len(rc._COPIED_CHAR_PROPERTIES)
        current[color_idx] = -1
        if styled["on"]:
            current[0] = "Internet link"
            current[color_idx] = 0x000080
        return tuple(current)

    run.setPropertyValue.side_effect = _set
    run.getPropertyValues.side_effect = _current

    rc.copy_text_run(portion, dest_text, cursor, "terms")

    run.setPropertyValue.assert_any_call("CharColor", -1)


def test_copy_field_into_sets_offset():
    from plugin.writer.range_copy import copy_field_into

    src_field = MagicMock()
    src_field.getSupportedServiceNames.return_value = ["com.sun.star.text.textfield.PageNumber"]

    def _get_prop(name: str):
        if name == "Offset":
            return 1
        if name == "SubType":
            return 0
        if name == "NumberingType":
            return 2
        return None

    src_field.getPropertyValue.side_effect = _get_prop

    dest_doc = MagicMock()
    new_field = MagicMock()
    dest_doc.createInstance.return_value = new_field
    dest_text = MagicMock()
    dest_cursor = MagicMock()

    res = copy_field_into(dest_doc, dest_text, dest_cursor, src_field)
    assert res is True
    new_field.setPropertyValue.assert_any_call("Offset", 1)
    new_field.setPropertyValue.assert_any_call("SubType", 0)
    new_field.setPropertyValue.assert_any_call("NumberingType", 2)

    # Input fields copy Content and Hint; other services (e.g. TableFormula) do not.
    for svc, expect_content in (
        ("com.sun.star.text.textfield.Input", True),
        ("com.sun.star.text.textfield.TableFormula", False),
    ):
        fld = MagicMock()
        fld.getSupportedServiceNames.return_value = [svc]
        fld.getPropertyValue.side_effect = lambda name: {"Content": "val", "Hint": "hint"}.get(name)
        dest_doc2 = MagicMock()
        copied_fld = MagicMock()
        dest_doc2.createInstance.return_value = copied_fld
        assert copy_field_into(dest_doc2, dest_text, dest_cursor, fld) is True
        copied_props = [c.args[0] for c in copied_fld.setPropertyValue.call_args_list]
        assert ("Content" in copied_props) is expect_content
        assert ("Hint" in copied_props) is expect_content


def test_copy_field_into_copies_fixed_and_format_properties():
    from plugin.writer.range_copy import copy_field_into

    for svc, vals, expected in (
        ("com.sun.star.text.textfield.FileName", {"FileFormat": 2, "IsFixed": False}, {"FileFormat": 2, "IsFixed": False}),
        (
            "com.sun.star.text.textfield.DateTime",
            {"IsDate": True, "IsFixed": True, "DateTimeValue": "DT_STRUCT"},
            {"IsDate": True, "IsFixed": True, "DateTimeValue": "DT_STRUCT"},
        ),
        (
            "com.sun.star.text.textfield.Author",
            {"FullName": True, "IsFixed": True, "Content": "Other Person"},
            {"FullName": True, "IsFixed": True, "Content": "Other Person"},
        ),
        ("com.sun.star.text.textfield.Chapter", {"ChapterFormat": 2, "Level": 1}, {"ChapterFormat": 2, "Level": 1}),
        (
            "com.sun.star.text.textfield.User",
            {"NumberFormat": 10042, "IsShowFormula": False, "IsVisible": False, "IsFixedLanguage": True},
            {"NumberFormat": 10042, "IsShowFormula": False, "IsVisible": False, "IsFixedLanguage": True},
        ),
    ):
        src = MagicMock()
        src.getSupportedServiceNames.return_value = [svc]
        src.getPropertyValue.side_effect = lambda name, v=vals: v[name] if name in v else (_ for _ in ()).throw(KeyError(name))
        dest_doc = MagicMock()
        copied = MagicMock()
        dest_doc.createInstance.return_value = copied
        created: list[object] = []
        assert copy_field_into(dest_doc, MagicMock(), MagicMock(), src, created_out=created) is True
        assert created == [copied]
        got = {c.args[0]: c.args[1] for c in copied.setPropertyValue.call_args_list}
        for k, v in expected.items():
            assert got.get(k) == v, (svc, k, got)


def test_copy_properties_continues_past_one_the_target_refuses():
    """The temp document is a plain Writer doc and need not offer every source property."""
    from plugin.writer import range_copy as rc

    src, dst = MagicMock(), MagicMock()
    src.getPropertyValue.side_effect = {"CharPosture": 1, "CharWeight": 150.0}.get

    def refuse_posture(name, _value):
        if name == "CharPosture":
            raise RuntimeError("unsupported")

    dst.setPropertyValue.side_effect = refuse_posture

    rc._copy_properties(src, dst, ("CharPosture", "CharWeight"))

    assert [c.args[0] for c in dst.setPropertyValue.call_args_list] == ["CharPosture", "CharWeight"]


def test_paint_direct_formatting_still_paints_char_when_para_copy_raises():
    """A refused Para* must not skip the portion Char* loop — that paint is why the
    temp-doc path exists (bold/colour on a range read)."""
    from plugin.writer import range_copy as rc

    para = MagicMock()
    portion = MagicMock()
    portion.getPropertyValue.side_effect = lambda name: 150.0 if name == "CharWeight" else None
    para_start = MagicMock(name="para_start")
    para_cursor = MagicMock()
    para_cursor.getStart.return_value = para_start
    para_cursor.gotoEndOfParagraph.side_effect = RuntimeError("refused Para*")
    run = MagicMock()
    temp_text = MagicMock()
    temp_text.createTextCursor.return_value = para_cursor
    temp_text.createTextCursorByRange.return_value = run

    rc.paint_direct_formatting(para, [(portion, "bold")], temp_text, 0, 4)

    run.setPropertyValue.assert_any_call("CharWeight", 150.0)


def test_paint_direct_formatting_with_base_range_keeps_host_para_and_paints_char_diffs():
    from plugin.writer import range_copy as rc

    para = MagicMock()
    portion = MagicMock()
    portion.getPropertyValue.side_effect = lambda name: 150.0 if name == "CharWeight" else 0
    base_range = MagicMock(name="base_range")
    run = MagicMock()
    run.getPropertyValue.side_effect = lambda name: 100.0 if name == "CharWeight" else 0
    temp_text = MagicMock()
    temp_text.createTextCursorByRange.return_value = run

    rc.paint_direct_formatting(para, [(portion, "tail")], temp_text, 0, 4, base_range=base_range)

    temp_text.createTextCursor.assert_not_called()
    temp_text.createTextCursorByRange.assert_called_once_with(base_range)
    assert [c.args for c in run.setPropertyValue.call_args_list] == [("CharWeight", 150.0)]


def test_paint_direct_formatting_writes_automatic_color_on_a_styled_link() -> None:
    """A styled run inherits the link blue, so CharColor -1 must be compared with the run."""
    para = MagicMock()
    para.getPropertyValue.side_effect = lambda name: -1 if name == "CharColor" else None
    portion = MagicMock()
    portion.getPropertyValue.side_effect = lambda name: {
        "CharStyleName": "Internet link",
        "CharColor": -1,
    }.get(name)
    para_start = MagicMock(name="para_start")
    para_cursor = MagicMock()
    para_cursor.getStart.return_value = para_start
    run = MagicMock()
    styled = {"on": False}

    def _set(name: str, _value: Any) -> None:
        if name == "CharStyleName":
            styled["on"] = True

    def _run_prop(name: str) -> Any:
        if name == "CharColor":
            return 0x000080 if styled["on"] else -1
        if name == "CharStyleName":
            return "Internet link" if styled["on"] else ""
        return None

    run.setPropertyValue.side_effect = _set
    run.getPropertyValue.side_effect = _run_prop
    temp_text = MagicMock()
    temp_text.createTextCursor.return_value = para_cursor
    temp_text.createTextCursorByRange.return_value = run

    rc.paint_direct_formatting(para, [(portion, "terms")], temp_text, 0, 5)

    run.setPropertyValue.assert_any_call("CharColor", -1)


def test_clone_graphics_keeps_automatic_name_when_taken():
    from plugin.writer.range_copy import clone_graphics

    shape = MagicMock()
    shape.supportsService.side_effect = lambda s: s == "com.sun.star.text.TextGraphicObject"
    shape.getName.return_value = "Image1"
    shape.getPropertyValue.return_value = MagicMock(value="AT_PARAGRAPH")

    enum = MagicMock()
    enum.hasMoreElements.side_effect = [True, False]
    enum.nextElement.return_value = shape
    host = MagicMock()
    host.createContentEnumeration.return_value = enum

    clone = MagicMock()
    dest_doc = MagicMock()
    dest_doc.createInstance.return_value = clone
    dest_doc.getGraphicObjects.return_value.hasByName.return_value = True

    clone_graphics(host, dest_doc, MagicMock(), MagicMock())
    clone.setName.assert_not_called()


def test_writer_cell_name_roundtrips_with_writer_cell_position():
    for col, row, expected in (
        (0, 0, "A1"),
        (25, 0, "Z1"),
        (26, 2, "a3"),
        (51, 9, "z10"),
        (52, 0, "AA1"),
        (53, 4, "AB5"),
    ):
        name = rc.writer_cell_name(col, row)
        assert name == expected
        assert rc.writer_cell_position(name) == (col, row)


def test_table_merge_plan_and_apply_merges_handle_staggered_and_irregular_grids(monkeypatch):
    from types import SimpleNamespace

    def _sep(pos: int) -> Any:
        return SimpleNamespace(Position=pos, IsVisible=True)

    def _fake_table(row_seps: list[list[int]], names: list[str], row_spans: dict[str, int]) -> Any:
        rows = MagicMock()
        rows.getCount.return_value = len(row_seps)
        row_objs = []
        for seps in row_seps:
            r = MagicMock()
            r.getPropertyValue.side_effect = lambda p, s=seps: tuple(_sep(x) for x in s) if p == "TableColumnSeparators" else None
            row_objs.append(r)
        rows.getByIndex.side_effect = lambda i: row_objs[i]
        tbl = MagicMock()
        tbl.getPropertyValue.side_effect = lambda p: 10000 if p == "TableColumnRelativeSum" else None
        tbl.getRows.return_value = rows
        tbl.getCellByName.side_effect = lambda n: SimpleNamespace(
            getPropertyValue=lambda p, name=n: row_spans.get(name, 1) if p == "RowSpan" else None
        )
        return tbl

    # Plain rectangular grid returns None (no merge replay needed).
    plain = _fake_table([[5000], [5000]], ["A1", "B1", "A2", "B2"], {})
    assert rc._table_merge_plan(plain, 2, ["A1", "B1", "A2", "B2"]) is None

    # Nearly matching separators within Writer's COLFUZZY (20 twips) collapse to one column -> None.
    fuzzy = _fake_table([[5000], [5010]], ["A1", "B1", "A2", "B2"], {})
    assert rc._table_merge_plan(fuzzy, 2, ["A1", "B1", "A2", "B2"]) is None

    # Old-model split cells (dot names) return None.
    assert rc._table_merge_plan(plain, 2, ["A1.1.1", "B1"]) is None

    # Staggered merge: C1:C2 vertical + A2:B2 horizontal on a 2x3 grid.
    staggered = _fake_table(
        [[3333, 6666], [6666]],
        ["A1", "B1", "C1", "A2"],
        {"C1": 2},
    )
    plan = rc._table_merge_plan(staggered, 2, ["A1", "B1", "C1", "A2"])
    assert plan is not None
    n_grid_cols, x_grid, rel_sum, merges = plan
    assert n_grid_cols == 3
    assert x_grid == [0, 3333, 6666, 10000]
    assert rel_sum == 10000
    assert set(merges) == {(0, 2, 1, 2), (1, 0, 1, 1)}

    monkeypatch.setattr(rc.uno, "createUnoStruct", lambda _name: SimpleNamespace(Position=0, IsVisible=False))
    merged_pairs: list[tuple[str, str]] = []

    class _FakeCursor:
        def __init__(self, start: str):
            self.start = start
            self.end = start

        def gotoCellByName(self, end: str, _expand: bool) -> bool:
            self.end = end
            return True

        def mergeRange(self) -> bool:
            merged_pairs.append((self.start, self.end))
            return True

    invoked: list[tuple[Any, str, Any]] = []
    monkeypatch.setattr(rc, "uno_any", lambda type_name, val: (type_name, val))
    monkeypatch.setattr(rc.uno, "invoke", lambda target, method, args: invoked.append((target, method, args)))

    dest_table = MagicMock()
    dest_table.getPropertyValue.side_effect = lambda p: 10000 if p == "TableColumnRelativeSum" else ()
    dest_table.createCursorByCellName.side_effect = _FakeCursor
    rc._apply_table_merges(dest_table, 2, n_grid_cols, x_grid, rel_sum, merges)
    assert merged_pairs == [("C1", "C2"), ("A2", "B2")]
    # TableColumnSeparators must be sent via uno.invoke as a typed sequence, not a plain tuple.
    dest_table.setPropertyValue.assert_not_called()
    assert len(invoked) == 1
    target, method, args = invoked[0]
    assert target is dest_table
    assert method == "setPropertyValue"
    prop_name, (uno_type, seps) = args
    assert prop_name == "TableColumnSeparators"
    assert uno_type == "[]com.sun.star.text.TableColumnSeparator"
    assert [(s.Position, s.IsVisible) for s in seps] == [(3333, True), (6666, True)]


def test_xref_href_matches_full_read_and_odf2xhtml_id_encoding(monkeypatch):
    monkeypatch.setattr(rc, "lo_version_below", lambda *_args: False)
    # Bookmark refs (source_kind=2) keep real bookmark names to match raw <a id="..."/>.
    assert rc._xref_href("Signature Block", 2, 0) == "#Signature Block"
    assert rc._xref_href("Clause.4(a)", 2, 0) == "#Clause.4(a)"
    assert rc._xref_href("9Lead", 2, 0) == "#9Lead"
    assert rc._xref_href("0Lead", 2, 0) == "#0Lead"
    assert rc._xref_href("", 2, 0) == ""
    # Reference marks (0) and sequence refs (1) match common/body.xsl sanitize-id + a_ prefix.
    assert rc._xref_href("Signature Block", 0, 0) == "#Signature_Block"
    assert rc._xref_href("Clause.4(a)", 0, 0) == "#Clause_4_a_"
    assert rc._xref_href("9Lead", 0, 0) == "#a_9Lead"
    assert rc._xref_href("0Lead", 0, 0) == "#0Lead"
    assert rc._xref_href("Ünïcode", 0, 0) == "#_n_code"
    assert rc._xref_href("Exhibit", 1, 1) == "#refExhibit1"
    assert rc._xref_href("Heading 1", 5, 0) == ""
    assert rc._xref_href("", 3, 2) == ""


def test_xref_href_picks_legacy_or_sanitize_id_by_host_version(monkeypatch):
    monkeypatch.setattr(rc, "lo_version_below", lambda *_args: True)
    assert rc._xref_href("Ünïcode", 0, 0) == "#Ünïcode"
    assert rc._xref_href("Ilustración", 1, 1) == "#refIlustración1"
    assert rc._xref_href("9-Lead", 0, 0) == "#a_9-Lead"

    monkeypatch.setattr(rc, "lo_version_below", lambda *_args: False)
    assert rc._xref_href("Ünïcode", 0, 0) == "#_n_code"
    assert rc._xref_href("Ilustración", 1, 1) == "#refIlustraci_n1"
    assert rc._xref_href("9-Lead", 0, 0) == "#a_9_Lead"


def test_live_scratch_field_services_matches_header_field_specs():
    from plugin.writer.html_export import HEADER_FIELD_SPECS

    assert rc._live_scratch_field_services() == {spec.service for spec in HEADER_FIELD_SPECS.values()}


def test_user_field_master_copies_content_or_value_by_is_expression():
    src_doc = MagicMock()
    dest_doc = MagicMock()
    dest_masters = MagicMock()
    dest_masters.hasByName.return_value = False
    dest_doc.getTextFieldMasters.return_value = dest_masters

    for is_expr, expected_prop, forbidden_prop, expected_val in (
        (False, "Content", "Value", "Acme"),
        (True, "Value", "Content", 42.0),
    ):
        src_master = MagicMock()
        vals = {"Name": "Client", "IsExpression": is_expr, "Content": "Acme", "Value": 42.0}
        src_master.getPropertyValue.side_effect = lambda p, v=vals: v[p]
        src_field = MagicMock()
        src_field.getTextFieldMaster.return_value = src_master
        dest_master = MagicMock()
        dest_doc.createInstance.return_value = dest_master
        new_field = MagicMock()

        assert rc._attach_field_master(
            src_doc, dest_doc, "com.sun.star.text.textfield.User", src_field, new_field
        ) is True
        set_props = {c.args[0]: c.args[1] for c in dest_master.setPropertyValue.call_args_list}
        assert set_props[expected_prop] == expected_val
        assert forbidden_prop not in set_props
