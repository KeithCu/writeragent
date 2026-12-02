"""Unit tests for plugin/writer/range_copy.py."""
from typing import Any
from unittest.mock import MagicMock, call, patch

import pytest

from plugin.doc.text_helpers import TrackedDeletions
from plugin.framework.errors import DocumentDisposedError
from plugin.writer import range_copy as rc
from plugin.tests.testing_utils import FakeUnoEnum


@pytest.fixture(autouse=True)
def _clear_scratch_style_holds():
    rc._scratch_style_holds.clear()
    rc._synced_scratch_styles.clear()
    rc._synced_scratch_doc_props.clear()
    yield
    rc._scratch_style_holds.clear()
    rc._synced_scratch_styles.clear()
    rc._synced_scratch_doc_props.clear()


def test_copy_cell_xtext_copies_direct_char_formatting() -> None:
    portion = MagicMock()
    portion.getPropertyValue.side_effect = lambda name: (
        "Text" if name == "TextPortionType" else 150.0 if name == "CharWeight" else None
    )
    portion.getPropertyValues.side_effect = lambda names: tuple(
        150.0 if n == "CharWeight" else None for n in names
    )
    portion.getString.return_value = "Bold"

    para = MagicMock()
    para.supportsService.return_value = False
    para.createEnumeration.return_value = FakeUnoEnum([portion])

    src_cell = MagicMock()
    src_cell.createEnumeration.return_value = FakeUnoEnum([para])

    dest_doc = MagicMock()
    dest_cell = MagicMock()
    dest_cursor = MagicMock()
    run = MagicMock()
    run.getPropertyValues.side_effect = lambda names: tuple(
        100.0 if n == "CharWeight" else None for n in names
    )
    dest_cell.createTextCursor.return_value = dest_cursor
    dest_cell.createTextCursorByRange.return_value = run

    rc._copy_cell_xtext(MagicMock(), src_cell, dest_doc, dest_cell, TrackedDeletions(MagicMock()))

    dest_cell.insertString.assert_any_call(dest_cursor, "Bold", False)
    run.setPropertyValue.assert_any_call("CharWeight", 150.0)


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


def test_apply_temp_para_style_clones_missing_style_parents_first() -> None:
    from typing import Any
    from plugin.writer.styles import _STYLE_KEEPALIVE

    temp_doc = MagicMock()
    temp_cursor = MagicMock()
    dest_family = temp_doc.getStyleFamilies.return_value.getByName.return_value

    inserted_styles: dict[str, Any] = {}

    def _dest_has_by_name(name: str) -> bool:
        return name == "Standard" or name in inserted_styles

    dest_family.hasByName.side_effect = _dest_has_by_name

    def _dest_insert_by_name(name: str, clone: Any) -> None:
        inserted_styles[name] = clone

    dest_family.insertByName.side_effect = _dest_insert_by_name

    parent_clone = MagicMock()
    child_clone = MagicMock()
    temp_doc.createInstance.side_effect = [parent_clone, child_clone]

    src_doc = MagicMock()
    src_family = src_doc.getStyleFamilies.return_value.getByName.return_value
    src_family.hasByName.side_effect = lambda name: name in ("LetterChild", "LetterParent", "Standard")

    source_child = MagicMock()
    source_child.getParentStyle.return_value = "LetterParent"
    source_child.getPropertyValue.return_value = ""

    source_parent = MagicMock()
    source_parent.getParentStyle.return_value = "Standard"
    source_parent.getPropertyValue.return_value = ""

    def _src_get_by_name(name: str) -> Any:
        if name == "LetterChild":
            return source_child
        if name == "LetterParent":
            return source_parent
        return MagicMock()

    src_family.getByName.side_effect = _src_get_by_name

    initial_keepalive_len = len(_STYLE_KEEPALIVE)

    with patch("plugin.writer.styles.copy_direct_style_properties", return_value=([], [])):
        res = rc.apply_temp_para_style(temp_doc, temp_cursor, "LetterChild", src_doc=src_doc)

    assert res is True
    assert temp_doc.createInstance.call_count == 2
    assert dest_family.insertByName.call_args_list == [
        call("LetterParent", parent_clone),
        call("LetterChild", child_clone),
    ]
    parent_clone.setParentStyle.assert_called_once_with("Standard")
    child_clone.setParentStyle.assert_called_once_with("LetterParent")
    temp_cursor.setPropertyValue.assert_called_once_with("ParaStyleName", "LetterChild")
    assert len(_STYLE_KEEPALIVE) == initial_keepalive_len
    rc.release_scratch_style_holds(temp_doc)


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

    with patch("plugin.writer.styles.copy_direct_style_properties", return_value=([], [])):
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

    with patch("plugin.writer.styles.copy_direct_style_properties", return_value=([], [])):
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


def test_release_scratch_style_holds_drops_the_proxy() -> None:
    temp_doc = MagicMock()
    temp_cursor = MagicMock()
    dest_family = temp_doc.getStyleFamilies.return_value.getByName.return_value
    dest_family.hasByName.return_value = False

    clone = MagicMock()
    temp_doc.createInstance.return_value = clone

    src_doc = MagicMock()
    src_family = src_doc.getStyleFamilies.return_value.getByName.return_value
    src_family.hasByName.return_value = True
    source_style = MagicMock()
    source_style.getParentStyle.return_value = ""
    source_style.getPropertyValue.return_value = ""
    src_family.getByName.return_value = source_style

    with patch("plugin.writer.styles.copy_direct_style_properties", return_value=([], [])):
        res = rc.apply_temp_para_style(temp_doc, temp_cursor, "CustomStyle", src_doc=src_doc)

    assert res is True
    doc_id = id(temp_doc)
    assert doc_id in rc._scratch_style_holds
    assert rc._scratch_style_holds[doc_id] == [clone]

    rc.release_scratch_style_holds(temp_doc)
    assert doc_id not in rc._scratch_style_holds

    # Second release is a no-op
    rc.release_scratch_style_holds(temp_doc)
    assert doc_id not in rc._scratch_style_holds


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
    }
    written_props: set[str] = set()
    for name, converter in writers.items():
        sample = samples.get(name, "1cm")
        result = converter(sample)
        assert result is not None, f"converter failed for {name}"
        written_props.add(result[0])

    assert written_props.issubset(set(rc._COPIED_PARA_PROPERTIES))


def test_begin_next_paragraph_steps_into_the_new_paragraph_and_survives_a_refused_break() -> None:
    dest_text = MagicMock()
    cursor = MagicMock()
    rc.begin_next_paragraph(dest_text, cursor)
    dest_text.insertControlCharacter.assert_called_once_with(cursor, rc.PARAGRAPH_BREAK, False)
    cursor.gotoNextParagraph.assert_called_once_with(False)

    dest_text.reset_mock()
    cursor.reset_mock()
    dest_text.insertControlCharacter.side_effect = RuntimeError("break refused")
    rc.begin_next_paragraph(dest_text, cursor)
    cursor.gotoNextParagraph.assert_not_called()


def test_copy_field_into_sets_offset():
    from plugin.writer.range_copy import _copy_field_into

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

    res = _copy_field_into(dest_doc, dest_text, dest_cursor, src_field)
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
        assert _copy_field_into(dest_doc2, dest_text, dest_cursor, fld) is True
        copied_props = [c.args[0] for c in copied_fld.setPropertyValue.call_args_list]
        assert ("Content" in copied_props) is expect_content
        assert ("Hint" in copied_props) is expect_content


def test_copy_field_into_copies_fixed_and_format_properties():
    from plugin.writer.range_copy import _copy_field_into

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
    ):
        src = MagicMock()
        src.getSupportedServiceNames.return_value = [svc]
        src.getPropertyValue.side_effect = lambda name, v=vals: v[name] if name in v else (_ for _ in ()).throw(KeyError(name))
        dest_doc = MagicMock()
        copied = MagicMock()
        dest_doc.createInstance.return_value = copied
        assert _copy_field_into(dest_doc, MagicMock(), MagicMock(), src) is True
        got = {c.args[0]: c.args[1] for c in copied.setPropertyValue.call_args_list}
        for k, v in expected.items():
            assert got.get(k) == v, (svc, k, got)


def test_copy_flow_into_xtext_one_paragraph_text_then_field():
    from plugin.writer.range_copy import (
        _COPIED_PARA_PROPERTIES,
        copy_flow_into_xtext,
    )

    doc = MagicMock()
    src_text = MagicMock()

    portion_text = MagicMock()
    portion_text.getPropertyValue.return_value = "Text"
    portion_text.getPropertyValues.side_effect = lambda names: tuple(
        150.0 if n == "CharWeight" else None for n in names
    )
    portion_text.getString.return_value = "Page "

    portion_field = MagicMock()
    portion_field.getPropertyValue.side_effect = (
        lambda name: "TextField" if name == "TextPortionType" else MagicMock()
    )

    para = MagicMock()
    para.supportsService.return_value = False
    para.createEnumeration.return_value = FakeUnoEnum([portion_text, portion_field])

    src_text.createEnumeration.return_value = FakeUnoEnum([para])

    dest_text = MagicMock()
    cursor = MagicMock()
    run = MagicMock()
    run.getPropertyValues.side_effect = lambda names: tuple(
        100.0 if n == "CharWeight" else None for n in names
    )
    dest_text.createTextCursor.return_value = cursor
    dest_text.createTextCursorByRange.return_value = run

    with patch("plugin.writer.range_copy._copy_field_into", return_value=True) as mock_field_into, \
         patch("plugin.writer.range_copy._copy_properties") as mock_props, \
         patch("plugin.writer.html_export.new_blank_writer") as mock_blank:
        res = copy_flow_into_xtext(doc, src_text, dest_text)

    assert res == 1
    cursor.setString.assert_called_with("")
    dest_text.insertString.assert_any_call(cursor, "Page ", False)
    dest_text.insertControlCharacter.assert_not_called()
    mock_field_into.assert_called_once()
    mock_blank.assert_not_called()
    run.setPropertyValue.assert_called_once_with("CharWeight", 150.0)

    prop_tuples = [call.args[2] for call in mock_props.call_args_list]
    assert _COPIED_PARA_PROPERTIES in prop_tuples


def test_copy_flow_into_xtext_breaks_only_between_paragraphs():
    from com.sun.star.text.ControlCharacter import PARAGRAPH_BREAK

    from plugin.writer.range_copy import copy_flow_into_xtext

    doc = MagicMock()
    src_text = MagicMock()

    p1_portion = MagicMock()
    p1_portion.getPropertyValue.return_value = "Text"
    p1_portion.getString.return_value = "A"
    para1 = MagicMock()
    para1.supportsService.return_value = False
    para1.createEnumeration.return_value = FakeUnoEnum([p1_portion])

    p2_portion = MagicMock()
    p2_portion.getPropertyValue.return_value = "Text"
    p2_portion.getString.return_value = "B"
    para2 = MagicMock()
    para2.supportsService.return_value = False
    para2.createEnumeration.return_value = FakeUnoEnum([p2_portion])

    src_text.createEnumeration.return_value = FakeUnoEnum([para1, para2])

    dest_text = MagicMock()
    cursor = MagicMock()
    dest_text.createTextCursor.return_value = cursor

    with patch("plugin.writer.range_copy._copy_properties"):
        copy_flow_into_xtext(doc, src_text, dest_text)

    dest_text.insertControlCharacter.assert_called_once_with(cursor, PARAGRAPH_BREAK, False)

    insert_calls = [c.args[1] for c in dest_text.insertString.call_args_list]
    assert insert_calls == ["A", "B"]

    calls = dest_text.mock_calls
    break_idx = None
    insert_a_idx = None
    for idx, c in enumerate(calls):
        if c[0] == "insertControlCharacter":
            break_idx = idx
        elif c[0] == "insertString" and c.args[1] == "A":
            insert_a_idx = idx

    assert break_idx is not None
    assert insert_a_idx is not None
    assert insert_a_idx < break_idx


def test_copy_xtext_into_doc_does_not_select_and_clones_graphic():
    from types import SimpleNamespace
    from plugin.writer.range_copy import copy_xtext_into_doc

    src_doc = MagicMock()
    graphic = object()
    shape = MagicMock()
    shape.supportsService.side_effect = lambda name: name == "com.sun.star.text.TextGraphicObject"
    shape.getPropertyValue.side_effect = lambda name: {
        "AnchorType": SimpleNamespace(value="AT_CHARACTER"), "Graphic": graphic, "Width": 100, "Height": 100,
    }.get(name)
    frame_portion = MagicMock()
    frame_portion.getPropertyValue.side_effect = lambda name: "Frame" if name == "TextPortionType" else None
    frame_portion.getString.return_value = ""
    frame_portion.createContentEnumeration.return_value = FakeUnoEnum([shape])
    para = MagicMock()
    para.supportsService.return_value = False
    para.createEnumeration.return_value = FakeUnoEnum([frame_portion])
    para.createContentEnumeration.return_value = FakeUnoEnum([])
    src_text = MagicMock()
    src_text.createEnumeration.return_value = FakeUnoEnum([para])

    dest_text = MagicMock()
    dest_cursor = MagicMock()
    dest_text.createTextCursor.return_value = dest_cursor
    dest_text.getString.return_value = ""
    dest_doc = MagicMock()
    dest_doc.getText.return_value = dest_text
    clone = MagicMock()
    dest_doc.createInstance.return_value = clone

    copy_xtext_into_doc(src_doc, src_text, dest_doc)

    src_doc.getCurrentController().select.assert_not_called()
    dest_doc.createInstance.assert_called_with("com.sun.star.text.TextGraphicObject")
    clone.setPropertyValue.assert_any_call("Graphic", graphic)
    dest_text.insertTextContent.assert_called()




def test_copy_properties_skips_values_the_style_already_gives():
    """Copying an inherited value would make it a hand-set one on the copy, and the read would
    then report margin-right:0cm on every paragraph as if the user had set it."""
    from plugin.writer import range_copy as rc

    src, dst, style = MagicMock(), MagicMock(), MagicMock()
    src.getPropertyValue.side_effect = {"ParaLeftMargin": 3251, "ParaRightMargin": 0}.get
    style.getPropertyValue.side_effect = {"ParaLeftMargin": 0, "ParaRightMargin": 0}.get

    rc._copy_properties(src, dst, ("ParaLeftMargin", "ParaRightMargin"), style)

    dst.setPropertyValue.assert_called_once_with("ParaLeftMargin", 3251)


def test_copy_properties_without_a_style_copies_everything_readable():
    from plugin.writer import range_copy as rc

    src, dst = MagicMock(), MagicMock()
    src.getPropertyValue.side_effect = {"CharWeight": 150.0}.get

    rc._copy_properties(src, dst, ("CharWeight",))

    dst.setPropertyValue.assert_called_once_with("CharWeight", 150.0)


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


def test_paint_direct_formatting_puts_paragraph_font_on_the_paragraph_not_each_run():
    """Paragraph-level font/colour is painted on the paragraph; runs only get what differs."""
    from plugin.writer import range_copy as rc

    para = MagicMock()
    para.getPropertyValue.side_effect = lambda name: 150.0 if name == "CharWeight" else None
    style = MagicMock()
    style.getPropertyValue.side_effect = lambda name: 100.0 if name == "CharWeight" else None
    portion = MagicMock()
    portion.getPropertyValue.side_effect = (
        lambda name: 150.0 if name == "CharWeight" else (2 if name == "CharPosture" else None)
    )

    para_start = MagicMock(name="para_start")
    para_cursor = MagicMock()
    para_cursor.getStart.return_value = para_start
    run = MagicMock()
    temp_text = MagicMock()
    temp_text.createTextCursor.return_value = para_cursor
    temp_text.createTextCursorByRange.return_value = run

    rc.paint_direct_formatting(para, [(portion, "bold")], temp_text, 0, 4, style)

    para_cursor.setPropertyValue.assert_any_call("CharWeight", 150.0)
    run_props = [c.args[0] for c in run.setPropertyValue.call_args_list]
    assert "CharWeight" not in run_props
    run.setPropertyValue.assert_any_call("CharPosture", 2)


def test_source_style_is_cached_and_tolerates_a_missing_style():
    from plugin.writer import range_copy as rc

    model = MagicMock()
    families = model.getStyleFamilies.return_value.getByName.return_value
    families.getByName.side_effect = lambda n: "STYLE" if n == "Standard" else (_ for _ in ()).throw(KeyError(n))

    cache = {}
    assert rc.source_style(model, "Standard", cache) == "STYLE"
    assert rc.source_style(model, "Standard", cache) == "STYLE"
    assert families.getByName.call_count == 1  # second read served from the cache
    assert rc.source_style(model, "Nope", cache) is None
    assert rc.source_style(model, "", cache) is None


def test_copy_cell_xtext_clones_frame_graphic_only_when_graphics_true():
    from plugin.writer import range_copy as rc

    frame_portion = MagicMock()
    frame_portion.getPropertyValue.side_effect = lambda k: "Frame" if k == "TextPortionType" else None

    para = MagicMock()
    para.supportsService.return_value = False
    para.createEnumeration.return_value = FakeUnoEnum([frame_portion])

    src_cell = MagicMock()
    src_cell.createEnumeration.side_effect = lambda: FakeUnoEnum([para])
    dest_cell = MagicMock()

    with (
        patch.object(rc, "visible_portions", return_value=[(frame_portion, "")]),
        patch.object(rc, "_copy_math_or_text", return_value=""),
        patch.object(rc, "clone_graphics", return_value=1) as clone,
    ):
        rc._copy_cell_xtext(MagicMock(), src_cell, MagicMock(), dest_cell, TrackedDeletions(MagicMock()))
        assert clone.call_count == 2
        assert clone.call_args_list[0].args[0] is frame_portion
        assert clone.call_args_list[1].args[0] is para


def test_iter_nested_texts_walks_nested_tables():
    from plugin.doc.text_helpers import DeletionState
    from plugin.writer.range_copy import iter_nested_texts

    def _rows():
        r = MagicMock()
        r.getPropertyValue.return_value = True
        rows = MagicMock()
        rows.getCount.return_value = 1
        rows.getByIndex.return_value = r
        return rows

    inner_cell = MagicMock()
    inner_cell.createEnumeration.return_value = FakeUnoEnum([])
    inner_tbl = MagicMock()
    inner_tbl.supportsService.side_effect = lambda s: s == "com.sun.star.text.TextTable"
    inner_tbl.getRows.return_value = _rows()
    inner_tbl.getCellNames.return_value = ["A1"]
    inner_tbl.getCellByName.return_value = inner_cell

    outer_cell = MagicMock()
    outer_cell.createEnumeration.return_value = FakeUnoEnum([inner_tbl])
    outer_tbl = MagicMock()
    outer_tbl.supportsService.side_effect = lambda s: s == "com.sun.star.text.TextTable"
    outer_tbl.getRows.return_value = _rows()
    outer_tbl.getCellNames.return_value = ["A1"]
    outer_tbl.getCellByName.return_value = outer_cell

    root = MagicMock()
    root.createEnumeration.return_value = FakeUnoEnum([outer_tbl])
    assert list(iter_nested_texts(MagicMock(), root, DeletionState())) == [root, outer_cell, inner_cell]


def test_iter_nested_texts_skips_struck_table():
    from plugin.doc.text_helpers import DeletionState
    from plugin.writer.range_copy import iter_nested_texts

    cell = MagicMock()
    tbl = MagicMock()
    tbl.supportsService.side_effect = lambda s: s == "com.sun.star.text.TextTable"
    tbl.getCellNames.return_value = ["A1"]
    tbl.getCellByName.return_value = cell

    root = MagicMock()
    root.createEnumeration.return_value = FakeUnoEnum([tbl])
    with patch("plugin.writer.range_copy.table_is_struck", return_value=True):
        assert list(iter_nested_texts(MagicMock(), root, DeletionState())) == [root]


def test_table_is_struck():
    from plugin.doc.text_helpers import DeletionState
    from plugin.writer.range_copy import table_is_struck

    def _table(row_flags):
        tbl = MagicMock()
        rows = MagicMock()
        rows.getCount.return_value = len(row_flags)
        objs = []
        for flag in row_flags:
            r = MagicMock()
            r.getPropertyValue.side_effect = lambda p, f=flag: f if p == "HasTextChangesOnly" else None
            objs.append(r)
        rows.getByIndex.side_effect = lambda i: objs[i]
        tbl.getRows.return_value = rows
        return tbl

    doc = MagicMock()
    assert table_is_struck(doc, _table([True]), DeletionState(True)) is True
    with patch("plugin.writer.range_copy.table_is_all_deleted", return_value=True):
        assert table_is_struck(doc, _table([False, False]), DeletionState(False)) is True
        assert table_is_struck(doc, _table([False, True]), DeletionState(False)) is False
    with patch("plugin.writer.range_copy.table_is_all_deleted", return_value=False):
        assert table_is_struck(doc, _table([False, False]), DeletionState(False)) is False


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


def test_copy_cell_xtext_marks_struck_only_when_requested():
    from plugin.writer import range_copy as rc
    from plugin.writer.xhtml_style_postprocess import DELETED_MARK

    def _run(*, mark_struck: bool):
        para = MagicMock()
        para.supportsService.return_value = False
        para.getString.return_value = "gone"
        redline_start = MagicMock()
        redline_start.getPropertyValue.side_effect = lambda k: (
            "Redline" if k == "TextPortionType" else ("Delete" if k == "RedlineType" else k == "IsStart")
        )
        redline_end = MagicMock()
        redline_end.getPropertyValue.side_effect = lambda k: (
            "Redline" if k == "TextPortionType" else ("Delete" if k == "RedlineType" else False)
        )
        text_portion = MagicMock()
        text_portion.getPropertyValue.side_effect = lambda k: "Text" if k == "TextPortionType" else None
        text_portion.getString.return_value = "gone"
        p_enum = MagicMock()
        p_enum.hasMoreElements.side_effect = [True, True, True, False]
        p_enum.nextElement.side_effect = [redline_start, text_portion, redline_end]
        para.createEnumeration.return_value = p_enum
        para.createContentEnumeration.return_value.hasMoreElements.return_value = False

        cell_enum = MagicMock()
        cell_enum.hasMoreElements.side_effect = [True, False]
        cell_enum.nextElement.return_value = para
        src_cell = MagicMock()
        src_cell.createEnumeration.return_value = cell_enum

        dest_cell = MagicMock()
        dest_cursor = MagicMock()
        dest_cell.createTextCursor.return_value = dest_cursor

        with patch.object(rc, "clone_graphics", return_value=0):
            rc._copy_cell_xtext(MagicMock(), src_cell, MagicMock(), dest_cell, TrackedDeletions(MagicMock()), mark_struck=mark_struck)
        return dest_cell

    marked = _run(mark_struck=True)
    marked.insertString.assert_any_call(marked.createTextCursor.return_value, DELETED_MARK, False)

    unmarked = _run(mark_struck=False)
    unmarked.insertString.assert_not_called()


def test_copy_cell_xtext_skips_struck_nested_table():
    from plugin.writer import range_copy as rc

    nested_tbl = MagicMock()
    nested_tbl.supportsService.side_effect = lambda s: s == "com.sun.star.text.TextTable"
    cell_enum = MagicMock()
    cell_enum.hasMoreElements.side_effect = [True, False]
    cell_enum.nextElement.return_value = nested_tbl
    src_cell = MagicMock()
    src_cell.createEnumeration.return_value = cell_enum

    with (
        patch.object(rc, "table_is_struck", return_value=True),
        patch.object(rc, "copy_table") as mock_copy_table,
    ):
        rc._copy_cell_xtext(MagicMock(), src_cell, MagicMock(), MagicMock(), TrackedDeletions(MagicMock()), mark_struck=True)
    mock_copy_table.assert_not_called()


def test_cells_all_tracked_deleted_accepts_struck_marker_without_raw_text():
    from plugin.doc.text_helpers import DeletionState
    from plugin.writer.range_copy import cells_all_tracked_deleted

    cell = MagicMock()
    cell.getString.return_value = ""

    def _state_with_delete(_c):
        return DeletionState(saw_delete=True)

    def _state_blank(_c):
        return DeletionState(saw_delete=False)

    with (
        patch("plugin.writer.range_copy.TrackedDeletions") as td_cls,
        patch("plugin.writer.range_copy.get_string_without_tracked_deletions", return_value=""),
    ):
        td_cls.return_value.state_at.side_effect = _state_with_delete
        assert cells_all_tracked_deleted([cell], MagicMock()) is True

        td_cls.return_value.state_at.side_effect = _state_blank
        assert cells_all_tracked_deleted([cell], MagicMock()) is False


def test_writer_cell_name_roundtrips_with_writer_cell_position():
    for col, row, expected in (
        (0, 0, "A1"),
        (25, 0, "Z1"),
        (26, 2, "a3"),
        (51, 9, "z10"),
        (52, 0, "AA1"),
        (53, 4, "AB5"),
    ):
        name = rc._writer_cell_name(col, row)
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

    dest_table = MagicMock()
    dest_table.getPropertyValue.return_value = 10000
    dest_table.createCursorByCellName.side_effect = _FakeCursor
    rc._apply_table_merges(dest_table, 2, n_grid_cols, x_grid, rel_sum, merges)
    assert merged_pairs == [("C1", "C2"), ("A2", "B2")]


def test_copy_field_into_scratch_handles_getref_docinfo_and_user_master():
    from types import SimpleNamespace

    src_doc = MagicMock()
    dest_doc = MagicMock()
    dest_text = MagicMock()
    dest_cursor = MagicMock()

    # 1. GetReference in scratch doc returns False without inserting a broken field.
    ref = MagicMock()
    ref.getSupportedServiceNames.return_value = ["com.sun.star.text.textfield.GetReference"]
    assert rc._copy_field_into(dest_doc, dest_text, dest_cursor, ref, src_doc=src_doc) is False
    dest_doc.createInstance.assert_not_called()

    # Same-doc GetReference clones SourceName / ReferenceFieldSource / ReferenceFieldPart.
    ref_vals = {"SourceName": "_Ref1", "ReferenceFieldSource": 2, "ReferenceFieldPart": 2, "SequenceNumber": 0}
    ref.getPropertyValue.side_effect = lambda p: ref_vals[p] if p in ref_vals else (_ for _ in ()).throw(KeyError(p))
    same_clone = MagicMock()
    src_doc.createInstance.return_value = same_clone
    assert rc._copy_field_into(src_doc, dest_text, dest_cursor, ref, src_doc=src_doc) is True
    set_props = {c.args[0]: c.args[1] for c in same_clone.setPropertyValue.call_args_list}
    assert set_props["SourceName"] == "_Ref1"
    assert set_props["ReferenceFieldPart"] == 2

    # 2. docinfo.Custom in scratch doc syncs DocumentProperties + UserDefinedProperties and sets Name.
    src_udp = MagicMock()
    src_udp.getPropertySetInfo.return_value.getProperties.return_value = [SimpleNamespace(Name="Matter")]
    src_udp.getPropertyValue.side_effect = lambda n: "M-1234" if n == "Matter" else None
    src_dp = SimpleNamespace(
        Title="T", Subject="", Description="Desc", Author="", ModifiedBy="", PrintedBy="",
        Keywords=("k1",), CreationDate=None, ModificationDate=None, PrintDate=None,
        EditingCycles=1, EditingDuration=None, TemplateName="",
        getUserDefinedProperties=lambda: src_udp,
    )
    dest_udp = MagicMock()
    dest_udp.getPropertySetInfo.return_value.hasPropertyByName.return_value = False
    dest_dp = SimpleNamespace(
        Title="", Subject="", Description="", Author="", ModifiedBy="", PrintedBy="",
        Keywords=(), CreationDate=None, ModificationDate=None, PrintDate=None,
        EditingCycles=0, EditingDuration=None, TemplateName="",
        getUserDefinedProperties=lambda: dest_udp,
    )
    src_doc.getDocumentProperties.return_value = src_dp
    dest_doc.getDocumentProperties.return_value = dest_dp

    custom_src = MagicMock()
    custom_src.getSupportedServiceNames.return_value = ["com.sun.star.text.textfield.docinfo.Custom"]
    custom_src.getPropertyValue.side_effect = lambda p: {"Name": "Matter", "IsFixed": False}[p] if p in ("Name", "IsFixed") else (_ for _ in ()).throw(KeyError(p))
    custom_src.getPresentation.return_value = "M-1234"
    custom_clone = MagicMock()
    custom_clone.getPresentation.return_value = "M-1234"
    dest_doc.createInstance.return_value = custom_clone

    assert rc._copy_field_into(dest_doc, dest_text, dest_cursor, custom_src, src_doc=src_doc) is True
    assert dest_dp.Title == "T"
    assert dest_dp.Description == "Desc"
    dest_udp.addProperty.assert_called_once_with("Matter", 0, "M-1234")
    custom_clone.setPropertyValue.assert_any_call("Name", "Matter")

    # 3. User field in scratch doc creates and attaches its TextFieldMaster.
    src_master = MagicMock()
    src_master.getPropertyValue.side_effect = lambda p: {"Name": "Client", "Content": "Acme"}[p] if p in ("Name", "Content") else (_ for _ in ()).throw(KeyError(p))
    user_src = MagicMock()
    user_src.getSupportedServiceNames.return_value = ["com.sun.star.text.textfield.User"]
    user_src.getTextFieldMaster.return_value = src_master
    user_src.getPropertyValue.side_effect = lambda p: False if p == "IsFixed" else (_ for _ in ()).throw(KeyError(p))
    user_src.getPresentation.return_value = "Acme"

    dest_masters = MagicMock()
    dest_masters.hasByName.return_value = False
    dest_doc.getTextFieldMasters.return_value = dest_masters
    dest_master = MagicMock()
    user_clone = MagicMock()
    user_clone.getPresentation.return_value = "Acme"
    dest_doc.createInstance.side_effect = lambda svc: dest_master if "fieldmaster" in svc else user_clone

    assert rc._copy_field_into(dest_doc, dest_text, dest_cursor, user_src, src_doc=src_doc) is True
    dest_master.setPropertyValue.assert_any_call("Name", "Client")
    dest_master.setPropertyValue.assert_any_call("Content", "Acme")
    master_props = [c.args[0] for c in dest_master.setPropertyValue.call_args_list]
    assert "Value" not in master_props
    user_clone.attachTextFieldMaster.assert_called_once_with(dest_master)

    # 4. Non-header-spec field that renders empty in scratch is removed so caller writes presentation text.
    broken_clone = MagicMock()
    broken_clone.getPresentation.return_value = ""
    dest_doc.createInstance.side_effect = None
    dest_doc.createInstance.return_value = broken_clone
    assert rc._copy_field_into(dest_doc, dest_text, dest_cursor, custom_src, src_doc=src_doc) is False
    dest_text.removeTextContent.assert_called_once_with(broken_clone)


def test_apply_temp_para_style_syncs_existing_builtin_and_releases_caches():
    from types import SimpleNamespace

    src_standard = MagicMock()
    src_standard.getParentStyle.return_value = ""
    src_standard.getPropertyValue.side_effect = lambda p: 282 if p == "ParaBottomMargin" else 0
    src_standard.getPropertyState.return_value = SimpleNamespace(value="DIRECT_VALUE")

    src_tb = MagicMock()
    src_tb.getParentStyle.return_value = "Standard"
    src_tb.getPropertyValue.side_effect = lambda p: 212 if p == "ParaBottomMargin" else 0
    src_tb.getPropertyState.return_value = SimpleNamespace(value="DIRECT_VALUE")

    dst_standard = MagicMock()
    dst_standard.getPropertyValue.side_effect = lambda p: 0
    dst_tb = MagicMock()
    dst_tb.getPropertyValue.side_effect = lambda p: 247 if p == "ParaBottomMargin" else 0

    src_family = MagicMock()
    src_family.hasByName.side_effect = lambda n: n in ("Standard", "Text body")
    src_family.getByName.side_effect = lambda n: src_standard if n == "Standard" else src_tb

    dst_family = MagicMock()
    dst_family.hasByName.side_effect = lambda n: n in ("Standard", "Text body")
    dst_family.getByName.side_effect = lambda n: dst_standard if n == "Standard" else dst_tb

    src_doc = MagicMock()
    src_doc.getStyleFamilies.return_value.getByName.return_value = src_family
    temp_doc = MagicMock()
    temp_doc.getStyleFamilies.return_value.getByName.return_value = dst_family
    cursor = MagicMock()

    assert rc.apply_temp_para_style(temp_doc, cursor, "Text body", src_doc=src_doc) is True
    dst_standard.setPropertyValue.assert_called_once_with("ParaBottomMargin", 282)
    dst_tb.setPropertyValue.assert_called_once_with("ParaBottomMargin", 212)
    assert id(temp_doc) in rc._synced_scratch_styles

    rc.release_scratch_style_holds(temp_doc)
    assert id(temp_doc) not in rc._synced_scratch_styles
    assert id(temp_doc) not in rc._synced_scratch_doc_props


def test_clone_window_objects_clones_footnotes_and_fields_in_reverse_order():
    fn_portion = MagicMock()
    fn_portion.getPropertyValue.side_effect = lambda p: "Footnote" if p == "TextPortionType" else None
    text_portion = MagicMock()
    text_portion.getPropertyValue.side_effect = lambda p: "Text" if p == "TextPortionType" else None
    ref_field = MagicMock()
    ref_field.getSupportedServiceNames.return_value = ["com.sun.star.text.textfield.GetReference"]
    ref_field.getPropertyValue.side_effect = lambda p: "_Ref5" if p == "SourceName" else None
    ref_portion = MagicMock()
    ref_portion.getPropertyValue.side_effect = lambda p: "TextField" if p == "TextPortionType" else ref_field

    portions = [(fn_portion, "2"), (text_portion, " mid "), (ref_portion, "Target")]
    dest_text = MagicMock()
    cursors: list[MagicMock] = []

    def _new_cur():
        c = MagicMock()
        cursors.append(c)
        return c

    dest_text.createTextCursor.side_effect = _new_cur
    src_doc, dest_doc, para = MagicMock(), MagicMock(), MagicMock()

    with (
        patch.object(rc, "_copy_footnote_into", return_value=True) as mock_fn,
        patch.object(rc, "clone_graphics", return_value=0),
    ):
        rc.clone_window_objects(src_doc, para, portions, dest_doc, dest_text, 0, 12, TrackedDeletions(MagicMock()))

    # Reverse order: GetReference at [6..12) gets HyperLinkURL first, then Footnote at [0..1).
    cursors[0].setPropertyValue.assert_called_once_with("HyperLinkURL", "#_Ref5")
    mock_fn.assert_called_once()
    assert mock_fn.call_args.kwargs["absorb"] is True
