
import itertools
from contextlib import contextmanager
from typing import Any, Sequence
from unittest.mock import ANY, MagicMock, patch

import pytest

from plugin.framework.constants import HTML_WRITER_FILTER
from plugin.writer.html_import import (
    _wrap_html_fragment,
    content_has_markup,
    ensure_html_linebreaks,
    insert_html_fragment_at_cursor,
    replace_xtext_with_html,
)
from plugin.tests.testing_utils import DisposedException, FakeUnoEnum, without_edit_review




def test_ensure_html_linebreaks_does_not_unescape_again():
    """ensure_html_linebreaks leaves normalized character references escaped.

    Entry points normalize complete references while keeping ``< > & " '``
    escaped, so ``&lt;p&gt;`` must stay an entity, not a ``<p>`` element.
    """
    from plugin.writer.html_import_styles import normalize_character_references

    norm = normalize_character_references("&lt;p&gt;hello&lt;/p&gt;")
    assert norm == "&lt;p&gt;hello&lt;/p&gt;"
    out = ensure_html_linebreaks(norm)
    assert "<p>hello</p>" not in out
    assert "&lt;p&gt;hello&lt;/p&gt;" in out

    inside = normalize_character_references("<p>see &lt;b&gt;x&lt;/b&gt;</p>")
    wrapped = ensure_html_linebreaks(inside)
    assert "<b>" not in wrapped
    assert "&lt;b&gt;x&lt;/b&gt;" in wrapped
    assert "<p>see" in wrapped


def test_ensure_html_linebreaks_escapes_prose_angle_brackets():
    out = ensure_html_linebreaks("<p>List<String> and 2 < 3</p>")
    assert "List&lt;String&gt;" in out
    assert "2 &lt; 3" in out
    assert "<p>" in out and "</p>" in out


def test_insert_content_entry_points_normalize_complete_entities():
    from plugin.writer import html_import

    raw = "<p>&sect 2o &amp;lt;b&amp;gt;x&amp;lt;/b&amp;gt;</p>"
    expected = "<p>&sect 2o &amp;lt;b&amp;gt;x&amp;lt;/b&amp;gt;</p>"

    model = MagicMock()
    model.getPropertyValue.return_value = False

    with patch.object(html_import, "_insert_mixed_or_plain_html") as mock_mixed:
        html_import.replace_full_document(model, MagicMock(), raw)
        assert mock_mixed.call_args.args[3] == expected

    cursor = MagicMock()
    model.getText.return_value.createTextCursor.return_value = cursor
    with patch.object(html_import, "_insert_mixed_or_plain_html") as mock_mixed:
        html_import.insert_content_at_position(model, MagicMock(), raw, "beginning")
        assert mock_mixed.call_args.args[3] == expected

    text_range = MagicMock()
    text_range.getText.return_value = MagicMock()
    with patch.object(html_import, "_insert_mixed_or_plain_html") as mock_mixed, \
         patch("plugin.writer.html_import.raise_if_range_hosts_nested_table"):
        html_import.replace_single_range_with_content(model, text_range, raw, MagicMock())
        assert mock_mixed.call_args.args[3] == expected


def test_replace_single_range_block_html_in_cell_raises_coded_error():
    from plugin.framework.errors import ToolExecutionError
    from plugin.writer import html_import

    model = MagicMock()
    text_range = MagicMock()
    cell_cursor = MagicMock()
    cell_cursor.getPropertyValue.return_value = MagicMock()  # TextTable is not None
    text_obj = MagicMock()
    text_obj.createTextCursorByRange.return_value = cell_cursor
    text_range.getText.return_value = text_obj

    with patch.object(html_import, "_insert_mixed_or_plain_html", side_effect=RuntimeError("nested xtext failure")), \
         patch("plugin.writer.html_import.raise_if_range_hosts_nested_table"):
        with pytest.raises(ToolExecutionError) as exc_info:
            html_import.replace_single_range_with_content(model, text_range, "<p>block</p>", MagicMock())
        assert exc_info.value.code == "TABLE_BLOCK_IN_CELL"
        assert "Rich/block HTML can't be inserted inside a table cell" in str(exc_info.value)


def test_replace_xtext_with_html_undo_rollback_on_import_failure():
    text = MagicMock()
    cursor = MagicMock()
    text.createTextCursor.return_value = cursor

    model = MagicMock()
    model.getPropertyValue.return_value = False
    undo_mgr = MagicMock()
    undo_mgr.isLocked.return_value = False
    undo_title = None

    def enter_ctx(title):
        nonlocal undo_title
        undo_title = title

    undo_mgr.enterUndoContext.side_effect = enter_ctx
    undo_mgr.getAllUndoActionTitles.side_effect = lambda: [undo_title]
    model.getUndoManager.return_value = undo_mgr

    with patch(
        "plugin.writer.html_import.insert_html_fragment_at_cursor",
        side_effect=RuntimeError("import failed"),
    ):
        with pytest.raises(RuntimeError, match="import failed"):
            replace_xtext_with_html(text, "<p>New</p>", model=model)

    undo_mgr.enterUndoContext.assert_called_once()
    undo_mgr.leaveUndoContext.assert_called_once()
    undo_mgr.undo.assert_called_once()
    assert len(text.setString.call_args_list) == 1
    assert text.setString.call_args_list[0].args == ("",)


def _undo_model():
    model = MagicMock()
    model.getPropertyValue.return_value = False
    undo_mgr = MagicMock()
    undo_mgr.isLocked.return_value = False
    model.getUndoManager.return_value = undo_mgr
    model.getTextTables.return_value.getCount.side_effect = itertools.count()  # a table import adds one
    return model


def test_replace_xtext_with_html_applies_and_reports_data_lo_attrs():
    """Header/footer writes strip data-lo-* before the import and apply them after it."""
    text = MagicMock()
    text.getString.return_value = ""
    imported: list[str] = []
    html = (
        '<p data-lo-style="Header" data-lo-para="margin-left:1cm; font-weight:bold">H</p>'
        '<table><tr><td><p data-lo-para="margin-top:1cm">c</p></td></tr></table>'
    )
    with patch(
        "plugin.writer.html_import.insert_html_fragment_at_cursor",
        side_effect=lambda cursor, prepared, **kw: imported.append(prepared),
    ), patch(
        "plugin.writer.html_import_styles.apply_block_lo_styles", return_value=["font-weight"],
    ) as apply_styles:
        failed = replace_xtext_with_html(text, html, model=_undo_model())

    assert "data-lo-" not in imported[0]
    args, kwargs = apply_styles.call_args
    assert args[1] is text
    assert [(r.style, r.para) for r in args[3]] == [("Header", "margin-left:1cm; font-weight:bold")]
    # The table-cell declaration is never applied, so it is reported.
    assert failed.unapplied_para == ["margin-top", "font-weight"]


def test_replace_xtext_with_html_preserves_tex_backslashes_and_expands_prose():
    """Header/footer writes expand prose escapes outside TeX while keeping TeX backslashes."""
    text = MagicMock()
    text.getString.return_value = ""
    imported: list[str] = []
    html = r"<p>Rate $\nu$ \(\tau\) a\nb</p>"
    with patch(
        "plugin.writer.html_import.insert_html_fragment_at_cursor",
        side_effect=lambda cursor, prepared, **kw: imported.append(prepared),
    ):
        replace_xtext_with_html(text, html, model=_undo_model())

    assert len(imported) == 1
    assert r"$\nu$" in imported[0]
    assert r"\(\tau\)" in imported[0]
    assert "a\nb" in imported[0]


def test_replace_xtext_with_html_plain_html_skips_style_walk():
    text = MagicMock()
    text.getString.return_value = ""
    with patch("plugin.writer.html_import.insert_html_fragment_at_cursor"), patch(
        "plugin.writer.html_import_styles.apply_block_lo_styles",
    ) as apply_styles:
        assert replace_xtext_with_html(text, "<p>New</p>", model=_undo_model()).unapplied_para == []
    apply_styles.assert_not_called()


def test_replace_xtext_with_html_undo_rollback_on_field_restore_failure():
    text = MagicMock()
    cursor = MagicMock()
    text.createTextCursor.return_value = cursor

    model = MagicMock()
    model.getPropertyValue.return_value = False
    undo_mgr = MagicMock()
    undo_mgr.isLocked.return_value = False
    undo_title = None

    def enter_ctx(title):
        nonlocal undo_title
        undo_title = title

    undo_mgr.enterUndoContext.side_effect = enter_ctx
    undo_mgr.getAllUndoActionTitles.side_effect = lambda: [undo_title]
    model.getUndoManager.return_value = undo_mgr

    with patch("plugin.writer.html_import.insert_html_fragment_at_cursor"), \
         patch("plugin.writer.field_restore.restore_field_placeholders", side_effect=RuntimeError("field failed")):
        with pytest.raises(RuntimeError, match="field failed"):
            replace_xtext_with_html(text, "<p>New</p>", model=model)

    undo_mgr.enterUndoContext.assert_called_once()
    undo_mgr.leaveUndoContext.assert_called_once()
    undo_mgr.undo.assert_called_once()


def test_replace_xtext_with_html_leave_failure_raises_undo_context_leak():
    from plugin.doc.compound_undo import UndoContextLeakError

    text = MagicMock()
    text.getString.return_value = ""
    text.createTextCursor.return_value = MagicMock()
    model = MagicMock()
    model.getPropertyValue.return_value = False
    undo_mgr = MagicMock()
    undo_mgr.isLocked.return_value = False
    undo_mgr.leaveUndoContext.side_effect = RuntimeError("leave failed")
    model.getUndoManager.return_value = undo_mgr

    with patch("plugin.writer.html_import.insert_html_fragment_at_cursor"), \
         patch("plugin.writer.field_restore.restore_field_placeholders"):
        with pytest.raises(UndoContextLeakError) as exc_info:
            replace_xtext_with_html(text, "<p>New</p>", model=model)

    assert exc_info.value.code == "UNDO_CONTEXT_LEAK"
    assert "leave failed" in str(exc_info.value)
    undo_mgr.undo.assert_not_called()


def test_replace_xtext_with_html_undo_manager_locked_refuses_clear():
    from plugin.doc.compound_undo import undo_unavailable_message
    from plugin.framework.errors import ToolExecutionError

    text = MagicMock()
    cursor = MagicMock()
    text.createTextCursor.return_value = cursor

    model = MagicMock()
    model.getPropertyValue.return_value = False
    undo_mgr = MagicMock()
    undo_mgr.isLocked.return_value = True
    model.getUndoManager.return_value = undo_mgr

    with pytest.raises(ToolExecutionError) as exc_info:
        replace_xtext_with_html(text, "<p>New</p>", model=model)

    assert exc_info.value.code == "UNDO_UNAVAILABLE"
    assert str(exc_info.value) == undo_unavailable_message("this header or footer rewrite")
    text.setString.assert_not_called()


def test_replace_xtext_with_html_rollback_failure_keeps_code():
    from plugin.framework.errors import ToolExecutionError

    text = MagicMock()
    cursor = MagicMock()
    cursor.insertDocumentFromURL.side_effect = RuntimeError("import boom")
    text.createTextCursor.return_value = cursor

    model = MagicMock()
    model.getPropertyValue.return_value = False
    undo_mgr = MagicMock()
    undo_mgr.isLocked.return_value = False
    undo_title = None

    def enter_ctx(title):
        nonlocal undo_title
        undo_title = title

    undo_mgr.enterUndoContext.side_effect = enter_ctx
    undo_mgr.getAllUndoActionTitles.side_effect = lambda: [undo_title]
    undo_mgr.undo.side_effect = RuntimeError("undo boom")
    model.getUndoManager.return_value = undo_mgr

    with pytest.raises(ToolExecutionError, match="Rollback failed") as exc_info:
        replace_xtext_with_html(text, "<p>New</p>", model=model)

    assert exc_info.value.code == "ROLLBACK_FAILED"
    assert "import boom" in str(exc_info.value)
    assert "undo boom" in str(exc_info.value)



def test_insert_inline_at_cursor_plain_text_does_not_wrap_in_p():
    """Plain text wrapped in <p> split the host paragraph when inserted mid-paragraph."""

    from plugin.writer import html_import

    cursor = MagicMock()
    with patch.object(html_import, "insert_html_fragment_at_cursor") as frag:
        html_import.insert_inline_at_cursor(MagicMock(), MagicMock(), cursor, "bem ")
    cursor.getText.return_value.insertString.assert_called_once_with(cursor, "bem ", False)
    frag.assert_not_called()


def test_insert_inline_at_cursor_keeps_edge_whitespace_of_markup():
    """The HTML import drops a fragment's edge whitespace: "<b>muito</b> " fused with the next word."""

    from plugin.writer import html_import

    cursor = MagicMock()
    cursor.getText.return_value.getString.return_value = ""
    cursor.getText.return_value.createTextCursor.return_value.getString.return_value = ""
    text = cursor.getText.return_value
    text.compareRegionStarts.return_value = 1
    with patch.object(html_import, "insert_html_fragment_at_cursor") as frag:
        html_import.insert_inline_at_cursor(MagicMock(), MagicMock(), cursor, "<b>muito</b> ")
    text.insertString.assert_called_once_with(cursor, " ", False)
    frag.assert_called_once()
    assert frag.call_args.args[1] == "<body><b>muito</b>"
    assert frag.call_args.kwargs["wrap"] is False
    cursor.gotoRange.assert_called_once_with(text.createTextCursorByRange.return_value.getStart.return_value, False)


@pytest.mark.parametrize("fragment", ["<b>x</b>\n", "\r\n<b>x</b>"])
def test_insert_inline_at_cursor_drops_edge_newlines(fragment):
    from plugin.writer import html_import

    cursor = MagicMock()
    text = cursor.getText.return_value
    text.getString.return_value = ""
    with patch.object(html_import, "insert_html_fragment_at_cursor") as frag:
        html_import.insert_inline_at_cursor(MagicMock(), MagicMock(), cursor, fragment)
    text.insertString.assert_not_called()
    frag.assert_called_once()
    assert frag.call_args.args[1] == "<body><b>x</b>"


def test_insert_inline_at_cursor_does_not_unescape_plain_text_again():
    """apply_document_content.py decodes only complete references; a second html.unescape turned "&sect 2o"
    into "§ 2o"."""

    from plugin.writer import html_import

    cursor = MagicMock()
    with patch.object(html_import, "insert_html_fragment_at_cursor"):
        html_import.insert_inline_at_cursor(MagicMock(), MagicMock(), cursor, "&sect 2o ")
    cursor.getText.return_value.insertString.assert_called_once_with(cursor, "&sect 2o ", False)


def test_insert_inline_at_cursor_paints_ruby_instead_of_gluing_the_reading():
    import re
    from plugin.writer import field_restore, html_import

    cursor = MagicMock()
    cursor.getText.return_value.getString.return_value = ""
    hit_cur = MagicMock()
    hit_cur.goRight.return_value = True
    hit_cur.getString.return_value = "漢字"
    m = re.match(r"\[\[WA-RUBY:([a-zA-Z0-9]+):(\d+)\]\]", "[[WA-RUBY:abc123:0]]")
    assert m is not None
    with patch.object(html_import, "insert_html_fragment_at_cursor") as frag, \
         patch.object(
             field_restore,
             "find_tokens",
             side_effect=lambda _t, prefix, _re, **_kw: [(hit_cur, m)] if prefix.startswith("[[WA-RUBY:") else [],
         ):
        html_import.insert_inline_at_cursor(MagicMock(), MagicMock(), cursor, "<ruby>漢字<rt>かんじ</rt></ruby>")
    imported = frag.call_args.args[1]
    assert imported.startswith("<body>[[WA-RUBY:") and imported.endswith(":0]]漢字")
    hit_cur.setString.assert_called_once_with("")
    hit_cur.setPropertyValue.assert_any_call("RubyText", "かんじ")


def test_place_ruby_clears_token_and_skips_when_base_mismatches():
    import re
    from plugin.writer import field_restore, html_import, html_ruby

    hit_cur = MagicMock()
    hit_cur.goRight.return_value = True
    hit_cur.getString.return_value = "OTHER"
    m = re.match(r"\[\[WA-RUBY:([a-zA-Z0-9]+):(\d+)\]\]", "[[WA-RUBY:abc123:0]]")
    assert m is not None
    with patch.object(field_restore, "find_tokens", return_value=[(hit_cur, m)]):
        html_import._place_ruby(MagicMock(), [html_ruby.ImportRubySpan("漢字", "かんじ", 0)], "abc123")
    hit_cur.setString.assert_called_once_with("")
    hit_cur.setPropertyValue.assert_not_called()


def test_place_ruby_writes_ruby_position():
    import re
    from plugin.writer import field_restore, html_import, html_ruby

    hit_cur = MagicMock()
    hit_cur.goRight.return_value = True
    hit_cur.getString.return_value = "東京"
    m = re.match(r"\[\[WA-RUBY:([a-zA-Z0-9]+):(\d+)\]\]", "[[WA-RUBY:abc123:0]]")
    assert m is not None
    with patch.object(field_restore, "find_tokens", return_value=[(hit_cur, m)]):
        html_import._place_ruby(MagicMock(), [html_ruby.ImportRubySpan("東京", "とうきょう", position=1)], "abc123")
    hit_cur.setPropertyValue.assert_any_call("RubyPosition", 1)




@pytest.mark.parametrize(
    ("content", "expected_merge"),
    [("<p>x</p>", False), ("<table><tr><td>A</td></tr></table>", True)],
)
def test_full_document_in_review_mode_imports_into_a_fresh_paragraph(content, expected_merge):
    """Imported at the start of the deleted text, the new paragraphs took its character formatting
    (an 18pt bold opening heading spread over the whole document)."""

    from plugin.writer import html_import
    from plugin.writer.html_import_styles import WriteReport

    model = MagicMock()
    model.getPropertyValue.return_value = True  # RecordChanges
    text = model.getText.return_value
    text.createTextCursor.return_value.getText.return_value = text
    text.createTextCursor.return_value.getPropertyValue.return_value.getParentSection.return_value = None
    leftover = text.createTextCursorByRange.return_value
    with patch.object(html_import, "_insert_mixed_or_plain_html") as imp, \
         patch.object(html_import, "_deletion_author"), \
         patch.object(html_import, "_drop_leftover_paragraph") as drop_leftover:
        imp.return_value = WriteReport(added_content=True)
        dropped = html_import.replace_full_document(model, MagicMock(), content)
    assert dropped == WriteReport(added_content=True)
    cursor = text.createTextCursor.return_value
    text.insertControlCharacter.assert_called_once_with(cursor, 0, False)
    cursor.goLeft.assert_called_once_with(1, False)
    drop_leftover.assert_called_once_with(
        leftover, merge_forward_after_table=expected_merge, model=model, first_imported=ANY
    )


def test_full_document_without_review_imports_in_place():
    from plugin.writer import html_import
    from plugin.writer.html_import_styles import WriteReport

    model = MagicMock()
    model.getPropertyValue.return_value = False
    with patch.object(html_import, "_insert_mixed_or_plain_html") as imp, \
         patch.object(html_import, "_deletion_author"), \
         patch.object(html_import, "_drop_leftover_paragraph") as drop_leftover:
        imp.return_value = WriteReport(added_content=True)
        dropped = html_import.replace_full_document(model, MagicMock(), "<p>x</p>")
    assert dropped == WriteReport(added_content=True)
    model.getText.return_value.insertControlCharacter.assert_not_called()
    imp.assert_called_once()
    drop_leftover.assert_called_once()


def test_deletion_author_noop_when_review_authors_missing(monkeypatch):
    """LibrePy omits review_authors; tracked-delete helper must not ImportError."""
    import contextlib
    import sys

    import plugin.writer.html_import as html_import

    monkeypatch.setitem(sys.modules, "plugin.writer.review_authors", None)
    cm = html_import._deletion_author(object(), object(), strict=False)
    with cm:
        pass
    assert isinstance(cm, contextlib.nullcontext)


def test_html_import_avoids_document_helpers_ops_review_authors():
    """LibrePy RPS insert loads html_import.py; chat export/replace stay local imports."""
    import plugin.writer.html_import as fmt
    from tests.harness.import_guards import assert_no_toplevel_import

    assert_no_toplevel_import(fmt, {"plugin.doc.document_helpers", "ops", "review_authors"})


_FRAME = ('<div data-lo-style="Standard"><div style="float:left" class="graphic-fr1" id="Assinatura">'
          '<img style="height:1cm" alt="" src=""/></div><div style="clear:both; line-height:0;">&nbsp;</div>'
          'Pelotas.</div>')


def test_full_document_refuses_before_deleting_anything():
    from plugin.framework.errors import ToolExecutionError
    from plugin.writer import html_import
    from tests.writer.test_image_placeholders import _graphics_doc

    model = _graphics_doc()
    with pytest.raises(ToolExecutionError):
        html_import.replace_full_document(model, None, _FRAME)
    model.getText.assert_not_called()


@pytest.mark.parametrize(
    "html_input,expected",
    [
        ("<b>foo</b>", "foo"),
        ("<p>Hello</p><p>World</p>", "Hello\nWorld"),
        ("<ruby>漢字<rt>かんじ</rt></ruby>", "漢字"),
        ("  plain text search  ", "plain text search"),
    ],
)
def test_html_to_plain_text_values(html_input: str, expected: str):
    from plugin.writer.html_import import html_to_plain_text

    assert html_to_plain_text(html_input) == expected


def test_content_has_markup_cases():
    # Unclosed elements and attribute variants are markup
    assert content_has_markup("<h4>Title</h4>") is True
    assert content_has_markup("<h4>Title") is True
    assert content_has_markup('<a href="x">t</a>') is True
    assert content_has_markup('<a href="x">t') is True
    assert content_has_markup("<b class=x>t</b>") is True
    assert content_has_markup("<b class=x>t") is True

    # Unknown angle-bracket prose is not markup
    assert content_has_markup("<spanish>hi</spanish>") is False
    assert content_has_markup("a < b") is False
    assert content_has_markup("List<String>") is False

    # TeX, MathML, HTML, and ruby are markup
    assert content_has_markup(r"formula \(x\)") is True
    assert content_has_markup(r"formula \[x\]") is True
    assert content_has_markup("cost $$10") is True
    assert content_has_markup("<math>...</math>") is True
    assert content_has_markup("<b>bold</b>") is True
    assert content_has_markup("<ruby>漢字<rt>かんじ</rt></ruby>") is True
    assert content_has_markup("<p>前<ruby>漢字<rt>かんじ</rt></ruby>後</p>") is True
    assert content_has_markup("The identity $x^2$ holds.") is False

    # Markdown and plain prose are not markup
    assert content_has_markup("**bold**") is False
    assert content_has_markup("# Heading") is False
    assert content_has_markup("| col1 | col2 |") is False
    assert content_has_markup("Issue # 5") is False
    assert content_has_markup("a | b") is False
    assert content_has_markup("2**3") is False
    assert content_has_markup("__init__") is False
    assert content_has_markup("```code```") is False
    assert content_has_markup("- [ ] todo") is False
    assert content_has_markup("Jane Doe") is False
    assert content_has_markup("Hello world, this is plain text.") is False
    assert content_has_markup("") is False
    assert content_has_markup(None) is False

    from plugin.writer.html_import import content_needs_html_import
    assert content_needs_html_import("The identity $x^2$ holds.") is True
    assert content_needs_html_import("costs $5 and $7") is False
    assert content_needs_html_import("R$ 5,00 e R$ 9,00") is False
    assert content_needs_html_import("Select $A:$B in Calc") is False




def test_styled_insert_propagates_style_pass_failure():
    from plugin.writer import html_import, html_import_styles

    cursor = MagicMock()
    cursor.getText.return_value.getString.return_value = ""
    cursor.getText.return_value.createTextCursor.return_value.getString.return_value = ""
    with patch.object(html_import_styles, "apply_block_lo_styles", side_effect=RuntimeError("style")), \
         patch.object(html_import, "insert_html_fragment_at_cursor"):
        with pytest.raises(RuntimeError, match="style"):
            html_import._insert_mixed_or_plain_html(
                MagicMock(), MagicMock(), cursor,
                '<p data-lo-style="Heading1">x</p>',
                apply_styles=True,
            )


def test_trailing_paragraph_not_deleted_when_portion_walk_fails():
    """A failed portion inspection is not 'empty'. Deleting can drop a frame."""

    class _Para:
        def __init__(self, text, boom=None):
            self._text = text
            self._boom = boom

        def getString(self):
            return self._text

        def supportsService(self, _service):
            return False

        def createEnumeration(self):
            if self._boom is not None:
                raise self._boom
            raise AssertionError("only the empty paragraph is walked")

    deleted = []

    class _Text:
        def getString(self):
            return ""

        def setString(self, _s):
            pass

        def createTextCursor(self):
            cursor = MagicMock()
            cursor.getString.return_value = "Old"
            return cursor

        def createEnumeration(self):
            return FakeUnoEnum([_Para("kept"), _Para("", boom=RuntimeError("portion"))])

        def createTextCursorByRange(self, _para):
            deleted.append("delete")
            return MagicMock()

    model = MagicMock()
    model.getPropertyValue.return_value = False
    model.findFirst.return_value = None
    undo_mgr = MagicMock()
    undo_mgr.isLocked.return_value = False
    model.getUndoManager.return_value = undo_mgr

    with patch("plugin.writer.html_import.insert_html_fragment_at_cursor"):
        replace_xtext_with_html(_Text(), "<p>New</p>", model=model)
    assert deleted == []


def test_trailing_paragraph_still_deleted_when_walk_is_empty_text():
    class _Portion:
        def getString(self):
            return ""

        def getPropertyValue(self, name):
            assert name == "TextPortionType"
            return "Text"

    class _Para:
        def __init__(self, text, walk):
            self._text = text
            self._walk = walk

        def getString(self):
            return self._text

        def supportsService(self, _service):
            return False

        def createEnumeration(self):
            return FakeUnoEnum(self._walk)

        def getEnd(self):
            return object()

    deleted = []

    class _Text:
        def getString(self):
            return ""

        def setString(self, _s):
            pass

        def createTextCursor(self):
            cursor = MagicMock()
            cursor.getString.return_value = "Old"
            return cursor

        def createEnumeration(self):
            return FakeUnoEnum([_Para("kept", []), _Para("", [_Portion()])])

        def createTextCursorByRange(self, _para):
            cursor = MagicMock()
            deleted.append("delete")
            return cursor

    model = MagicMock()
    model.getPropertyValue.return_value = False
    model.findFirst.return_value = None
    undo_mgr = MagicMock()
    undo_mgr.isLocked.return_value = False
    model.getUndoManager.return_value = undo_mgr

    with patch("plugin.writer.html_import.insert_html_fragment_at_cursor"):
        replace_xtext_with_html(_Text(), "<p>New</p>", model=model)
    assert deleted == ["delete"]


def test_trailing_paragraph_disposal_is_not_success():
    from plugin.framework.errors import DocumentDisposedError

    class _Para:
        def getString(self):
            return ""

        def supportsService(self, _service):
            return False

        def createEnumeration(self):
            raise DisposedException("gone")

    class _Text:
        def getString(self):
            return ""

        def setString(self, _s):
            pass

        def createTextCursor(self):
            cursor = MagicMock()
            cursor.getString.return_value = "Old"
            return cursor

        def createEnumeration(self):
            return FakeUnoEnum([_Para(), _Para()])

    model = MagicMock()
    model.getPropertyValue.return_value = False
    model.findFirst.return_value = None
    undo_mgr = MagicMock()
    undo_mgr.isLocked.return_value = False
    undo_title = None

    def enter_ctx(title):
        nonlocal undo_title
        undo_title = title

    undo_mgr.enterUndoContext.side_effect = enter_ctx
    undo_mgr.getAllUndoActionTitles.side_effect = lambda: [undo_title]
    model.getUndoManager.return_value = undo_mgr

    with patch("plugin.writer.html_import.insert_html_fragment_at_cursor"):
        with pytest.raises(DocumentDisposedError):
            replace_xtext_with_html(_Text(), "<p>New</p>", model=model)


def test_uno_read_probes_raise_on_disposal_and_default_otherwise():
    from plugin.framework.errors import DocumentDisposedError
    from plugin.framework.uno_context import supports_service
    from plugin.writer.html_import import _cursor_paragraph_has_content
    from plugin.writer.html_import_styles import resolve_paragraph_style_token

    class RuntimeException(Exception):
        pass

    closed = MagicMock()
    closed.supportsService.side_effect = DisposedException("closed")
    with pytest.raises(DocumentDisposedError):
        supports_service(closed, "com.sun.star.drawing.Shape")

    odd = MagicMock()
    odd.supportsService.side_effect = RuntimeException("uno")
    assert supports_service(odd, "com.sun.star.drawing.Shape") is False

    # Fail safe: an unreadable paragraph still counts as non-empty.
    cursor = MagicMock()
    cursor.getText.side_effect = RuntimeException("uno")
    assert _cursor_paragraph_has_content(cursor) is True

    fam = MagicMock()
    names = ("Heading 1", "Heading 1", "Text Body")
    fam.getElementNames.return_value = names
    fam.hasByName.return_value = True
    assert resolve_paragraph_style_token(fam, "Heading1", element_names=names)[0] == "Heading 1"




@pytest.mark.parametrize(
    ("html", "expected"),
    [
        ("", False),
        (None, False),
        ("hello world", False),
        ("<b>bold</b> text", False),
        ('<span style="background: transparent">Title</span>', False),
        ("<span>", False),
        ("<param>", False),
        ("List<String>", False),
        ("<span>a<br>b</span>", False),
        ("<p>a paragraph</p>", True),
        ("<h1>title</h1>", True),
        ("<h3>x</h3>", True),
        ("<ul><li>x</li></ul>", True),
        ("<P>X</P>", True),
        ("<p\n style=a>", True),
        ("<p\tx>", True),
        ("<dl><dt>x</dt></dl>", True),
        ("<figure></figure>", True),
        ("<header>h</header>", True),
    ],
)
def test_content_has_block_markup(html, expected):
    """R3: pins the block-vs-inline classification that gates the clear 'rich HTML in a table cell' error in replace_single_range_with_content; inline tags go through the in-cell path."""
    from plugin.writer.html_import import content_has_block_markup

    assert content_has_block_markup(html) is expected


def test_text_runs_magic_mock_returns_empty():
    from plugin.writer.html_import import _text_runs

    mock_range = MagicMock()
    assert _text_runs(mock_range) == []


def test_text_runs_redline_handling():
    from plugin.writer.html_import import _text_runs

    def _portion(kind: str, text: str = "", *, is_start: bool = False) -> MagicMock:
        p = MagicMock()
        p.getPropertyValue.side_effect = lambda name: is_start if name == "IsStart" else kind
        p.getString.return_value = text
        return p

    portions = [
        _portion("Text", "a"),
        _portion("Redline", is_start=True),
        _portion("Text", "b"),
        _portion("Redline", is_start=False),
    ]
    para = MagicMock()
    para_enum = MagicMock()
    para_enum.hasMoreElements.side_effect = [True] * len(portions) + [False]
    para_enum.nextElement.side_effect = portions
    para.createEnumeration.return_value = para_enum

    rng = MagicMock()
    rng_enum = MagicMock()
    rng_enum.hasMoreElements.side_effect = [True, False]
    rng_enum.nextElement.return_value = para
    rng.createEnumeration.return_value = rng_enum

    assert [r.getString() for r in _text_runs(rng)] == ["a", "b"]


def make_paragraph_edge_range(is_start: bool, is_end: bool) -> MagicMock:
    """Mock an XTextRange whose start and end cursors report paragraph boundary status."""
    start_cur = MagicMock()
    start_cur.isStartOfParagraph.return_value = is_start
    end_cur = MagicMock()
    end_cur.isEndOfParagraph.return_value = is_end
    text = MagicMock()
    text.createTextCursorByRange.side_effect = lambda pos: start_cur if pos == "start" else end_cur
    rng = MagicMock()
    rng.getText.return_value = text
    rng.getStart.return_value = "start"
    rng.getEnd.return_value = "end"
    rng.insertDocumentFromURL = MagicMock()
    return rng


@pytest.mark.parametrize(
    ("content", "start_edge", "end_edge", "expected_apply", "expected_note"),
    [
        ('<p data-lo-style="Heading2">content</p>', True, True, True, None),
        ('<p data-lo-style="Heading2">content</p>', True, False, False, "STYLE_IGNORED_PARTIAL_MATCH"),
        ('<p data-lo-style="Heading2">content</p>', False, True, False, "STYLE_IGNORED_PARTIAL_MATCH"),
        ('<p data-lo-style="Heading2">content</p>', False, False, False, "STYLE_IGNORED_PARTIAL_MATCH"),
        ('<p data-lo-para="text-align:center">content</p>', True, True, True, None),
        ('<p data-lo-para="text-align:center">content</p>', True, False, False, "STYLE_IGNORED_PARTIAL_MATCH"),
        ('<p data-lo-para="text-align:center">content</p>', False, True, False, "STYLE_IGNORED_PARTIAL_MATCH"),
        ('<p data-lo-para="text-align:center">content</p>', False, False, False, "STYLE_IGNORED_PARTIAL_MATCH"),
        ('<ol><li data-lo-list="Numbering 123">content</li></ol>', True, True, True, None),
        ('<ol><li data-lo-list="Numbering 123">content</li></ol>', False, False, False, "STYLE_IGNORED_PARTIAL_MATCH"),
        ('<ol><li data-lo-list-id="listAuto1">content</li></ol>', True, True, True, None),
        ('<ol><li data-lo-list-id="listAuto1">content</li></ol>', False, False, False, "STYLE_IGNORED_PARTIAL_MATCH"),
        ('<ol><li data-lo-list-level="1">content</li></ol>', True, True, True, None),
        ('<ol><li data-lo-list-level="0">content</li></ol>', True, True, True, None),
        ('<ol><li data-lo-list-unnumbered="true">content</li></ol>', True, True, True, None),
    ],
)
def test_lo_style_for_replaced_range(content, start_edge, end_edge, expected_apply, expected_note):
    from plugin.writer.html_import import _lo_style_for_replaced_range

    apply, note = _lo_style_for_replaced_range(
        content, make_paragraph_edge_range(start_edge, end_edge)
    )
    assert apply is expected_apply
    assert note == expected_note


def test_lo_style_for_replaced_range_non_block_tokens():
    from plugin.writer.html_import import _lo_style_for_replaced_range

    rng = MagicMock()

    # Span token -> (False, None), range cursor methods not probed
    apply, note = _lo_style_for_replaced_range('<span data-lo-style="Heading2">x</span>', rng)
    assert apply is False
    assert note is None
    rng.getText.assert_not_called()

    # Body-text mention -> (False, None)
    apply, note = _lo_style_for_replaced_range('<p>The attribute data-lo-style is cool</p>', rng)
    assert apply is False
    assert note is None
    rng.getText.assert_not_called()

    # Table-only token -> (False, None)
    apply, note = _lo_style_for_replaced_range(
        '<table><tr><td data-lo-style="Heading2">cell</td></tr></table>', rng
    )
    assert apply is False
    assert note is None
    rng.getText.assert_not_called()

    # Span para -> (False, None), range cursor methods not probed
    rng.reset_mock()
    apply, note = _lo_style_for_replaced_range('<span data-lo-para="text-align:center">x</span>', rng)
    assert apply is False
    assert note is None
    rng.getText.assert_not_called()

    # Table-only para -> (False, None)
    rng.reset_mock()
    apply, note = _lo_style_for_replaced_range(
        '<table><tr><td data-lo-para="text-align:center">cell</td></tr></table>', rng
    )
    assert apply is False
    assert note is None
    rng.getText.assert_not_called()


def test_lo_style_for_replaced_range_multiblock_partial():
    from plugin.writer.html_import import _lo_style_for_replaced_range

    def make_range(is_start: bool, is_end: bool, *, same_para: bool) -> MagicMock:
        rng = make_paragraph_edge_range(is_start, is_end)
        rng.getText.return_value.compareRegionStarts.return_value = 0 if same_para else 1
        return rng

    # Multi-paragraph partial: middle-only attrs apply cleanly without warning.
    assert _lo_style_for_replaced_range(
        '<p>a</p><p data-lo-style="Heading2">b</p><p>c</p>',
        make_range(False, False, same_para=False),
    ) == (True, None)

    # Multi-paragraph partial: styled edge + styled middle applies middle and warns.
    assert _lo_style_for_replaced_range(
        '<p data-lo-style="Standard">a</p><p data-lo-style="Heading2">b</p><p data-lo-style="Standard">c</p>',
        make_range(False, False, same_para=False),
    ) == (True, "STYLE_IGNORED_PARTIAL_MATCH")

    # Multi-paragraph partial: styled edges only skips all and warns.
    assert _lo_style_for_replaced_range(
        '<p data-lo-style="Standard">a</p><p>b</p><p data-lo-style="Standard">c</p>',
        make_range(False, False, same_para=False),
    ) == (False, "STYLE_IGNORED_PARTIAL_MATCH")

    # Multi-paragraph whole-start + partial-end: styled first block applies without warning.
    assert _lo_style_for_replaced_range(
        '<p data-lo-style="Heading1">a</p><p>b</p>',
        make_range(True, False, same_para=False),
    ) == (True, None)

    # Single-paragraph partial: even multi-block HTML skips all block styles and warns.
    assert _lo_style_for_replaced_range(
        '<p data-lo-style="Caption">CAPX</p><p data-lo-style="Heading2">HEADX</p>',
        make_range(True, False, same_para=True),
    ) == (False, "STYLE_IGNORED_PARTIAL_MATCH")


def test_styled_insert_epilogue_cursor_move():
    from plugin.writer import html_import

    model = MagicMock()
    model_text = MagicMock()
    model.getText.return_value = model_text

    cursor = MagicMock()
    cursor_text = MagicMock()
    cursor.getText.return_value = cursor_text

    parked = MagicMock()
    cursor_text.createTextCursorByRange.return_value = parked

    with patch.object(html_import, "insert_html_fragment_at_cursor"), \
         patch("plugin.writer.html_import_styles.apply_block_lo_styles"), \
         patch.object(html_import, "_finish_html_import"):
        html_import._insert_mixed_or_plain_html(
            model, MagicMock(), cursor,
            '<p data-lo-style="Heading1">Heading</p>',
            apply_styles=True,
        )

    # cursor.gotoRange received the parked cursor's start
    cursor.gotoRange.assert_called_with(parked.getStart.return_value, False)
    # model.getText().createTextCursor is not called
    model_text.createTextCursor.assert_not_called()

@pytest.mark.parametrize(
    ("html", "expected_count", "expected_headings"),
    [
        # Unclosed tag closes when the next paragraph begins.
        ("<h1>Title<p>Next", 2, [{"level": 1, "text": "Title"}]),
        # data-lo-style to non-heading style overrides the heading tag.
        ('<h1 data-lo-style="Quotations">Title</h1>', 1, []),
        # Heading11 is beyond LibreOffice heading level 1-10 range.
        ('<p data-lo-style="Heading11">Title</p>', 1, []),
        # Shared first child slot: outer style token overrides inner tag level.
        ('<blockquote data-lo-style="Heading2"><h1>Title</h1></blockquote>', 1, [{"level": 2, "text": "Title"}]),
        ('<li data-lo-style="Heading3"><h1>Title</h1></li>', 1, [{"level": 3, "text": "Title"}]),
        ('<blockquote data-lo-style="Quotations"><h1>Title</h1></blockquote>', 1, []),
        # Entity references decoded and nested markup text combined.
        ("<h1>Tom &amp; <b>Jerry</b></h1>", 1, [{"level": 1, "text": "Tom & Jerry"}]),
        # Heading text longer than 120 chars is truncated with an ellipsis.
        ("<h1>" + "A" * 130 + "</h1>", 1, [{"level": 1, "text": "A" * 120 + "…"}]),
        # Styled div counts as a paragraph slot.
        ('<div data-lo-style="Heading1">Hello</div>', 1, [{"level": 1, "text": "Hello"}]),
        # <br> inside paragraph separates text with whitespace.
        ('<p data-lo-style="Heading1">Hello<br>World</p>', 1, [{"level": 1, "text": "Hello World"}]),
        # Plain text without HTML tags: blank lines delimit paragraphs.
        ("Hello\n\nWorld", 2, []),
        ("Hello\nWorld", 1, []),
        # Ruby markup without math is stripped to base text.
        ("<ruby>漢字<rt>かんじ</rt></ruby>", 1, []),
        # Normalized HTML tags in prose stay text, not a heading block.
        ("<p>Intro</p>&lt;h2&gt;Sub&lt;/h2&gt;", 1, []),
        # Escapes inside TeX math keep their backslash while prose escapes expand.
        (r"<h1>Angle \(\theta + \nu\) x</h1>", 1, [{"level": 1, "text": r"Angle \(\theta + \nu\) x"}]),
        (r"<h1>A $\tau$ z</h1>", 1, [{"level": 1, "text": r"A $\tau$ z"}]),
        (r"<h1>Line\nTwo</h1>", 1, [{"level": 1, "text": "Line Two"}]),
    ],
)
def test_summarize_written_blocks_fixtures(html: str, expected_count: int, expected_headings: list[dict[str, Any]]) -> None:
    from plugin.writer.html_import_styles import summarize_written_blocks

    summary = summarize_written_blocks(html)
    assert summary["paragraph_count"] == expected_count
    assert summary["headings"] == expected_headings


def test_summarize_written_blocks_drops_specified_heading_styles():
    from plugin.writer.html_import_styles import summarize_written_blocks

    html = '<p data-lo-style="Heading1">One</p><p data-lo-style="Heading2">Two</p>'
    summary = summarize_written_blocks(html, drop_heading_styles={"Heading1"})
    assert summary["paragraph_count"] == 2
    assert summary["headings"] == [{"level": 2, "text": "Two"}]


def test_summarize_written_blocks_matches_extractor_slot_counts():
    """Verify summarize_written_blocks paragraph counts match _BlockLoStyleExtractor.records."""
    from plugin.writer.html_import_styles import _BlockLoStyleExtractor, summarize_written_blocks

    fixtures = [
        "<blockquote><p>Quote</p></blockquote>",
        "<ul><li>Item 1</li><li>Item 2</li></ul>",
        "<table><tr><td>Cell</td></tr></table><p>After</p>",
        '<p data-lo-style="Heading 10">Ten</p>',
    ]
    for html in fixtures:
        ex = _BlockLoStyleExtractor()
        ex.feed(html)
        ex.close()
        summary = summarize_written_blocks(html)
        assert summary["paragraph_count"] == len(ex.records), f"Mismatch for {html}"


def test_place_formulas_reports_every_attempt():
    import re as _re
    from plugin.writer import field_restore, html_import
    from plugin.writer.math.html_math_segment import MathSegment

    model = MagicMock()
    ctx = MagicMock()
    text_obj = MagicMock()

    formulas = [
        MathSegment(kind="tex", text="x+1", display_block=False),
        MathSegment(kind="tex", text="y=2", display_block=True),
        MathSegment(kind="math", text="<math display='block'><mi>z</mi></math>", display_block=True),
        MathSegment(kind="tex", text="w", display_block=False),
    ]
    cursors = [MagicMock(), MagicMock(), MagicMock()]
    for cur in cursors:
        cur.isEndOfParagraph.return_value = True
        cur.isStartOfParagraph.return_value = True
    token_re = _re.compile(r"\[\[WA-MATH:([a-zA-Z0-9]+):(\d+)\]\]")
    hits = [
        (cursors[0], token_re.match("[[WA-MATH:abc12345:0]]")),
        (cursors[1], token_re.match("[[WA-MATH:abc12345:1]]")),
        (cursors[2], token_re.match("[[WA-MATH:abc12345:2]]")),
    ]

    def fake_tex(ctx, text, *, display_block=False):
        if text == "x+1":
            return MagicMock(ok=True, starmath="x + 1", error_message=None)
        return MagicMock(ok=False, starmath=None, error_message="tex syntax error")

    def fake_mathml(ctx, text):
        return MagicMock(ok=True, starmath="z", error_message=None)

    with patch.object(field_restore, "find_tokens", return_value=hits), \
         patch.object(html_import, "convert_latex_to_starmath", side_effect=fake_tex), \
         patch.object(html_import, "convert_mathml_to_starmath", side_effect=fake_mathml), \
         patch.object(html_import, "insert_writer_math_formula") as mock_formula:
        attempts = html_import._place_formulas(model, ctx, text_obj, formulas, "abc12345")

    assert attempts == [
        {"kind": "tex", "display_block": False, "snippet": "x+1", "ok": True},
        {"kind": "tex", "display_block": True, "snippet": "y=2", "ok": False, "error": "tex syntax error"},
        {"kind": "mathml", "display_block": True, "snippet": "<math display='block'><mi>z</mi></math>", "ok": True},
        {"kind": "tex", "display_block": False, "snippet": "w", "ok": False, "error": "formula position lost in the HTML import"},
    ]
    assert mock_formula.call_count == 2
    cursors[1].getText.return_value.insertString.assert_called_once_with(
        cursors[1], "[Math import failed] y=2", False
    )


def test_mixed_inserters_report_math_and_preserve_returns():
    from plugin.writer import html_import

    model = MagicMock()
    model.getPropertyValue.return_value = False
    cursor = MagicMock()
    cursor.getText.return_value.getString.return_value = ""
    model.getText.return_value.getString.return_value = ""
    model.getText.return_value.createTextCursor.return_value = cursor
    text_range = MagicMock()
    text_range.getText.return_value = model.getText.return_value
    model.getText.return_value.createTextCursorByRange.return_value.getText.return_value = model.getText.return_value
    ctx = MagicMock()

    fake_attempt = [{"kind": "tex", "display_block": False, "snippet": "a", "ok": True}]

    def fake_place(mod, c, text_obj, formulas, nonce):
        return list(fake_attempt)

    # 1. replace_full_document returns WriteReport with math
    with patch.object(html_import, "insert_html_fragment_at_cursor"), \
         patch.object(html_import, "_place_formulas", side_effect=fake_place):
        ret_full = html_import.replace_full_document(model, ctx, r"<p>\(a\)</p>")
    assert ret_full.unapplied_para == []
    assert ret_full.math == fake_attempt

    # 2. insert_content_at_position(..., "end") returns WriteReport with math
    with patch.object(html_import, "insert_html_fragment_at_cursor"), \
         patch.object(html_import, "_place_formulas", side_effect=fake_place):
        ret_end = html_import.insert_content_at_position(model, ctx, r"<p>\(a\)</p>", "end")
    assert ret_end.unapplied_para == []
    assert ret_end.math == fake_attempt

    # 3. replace_single_range_with_content returns WriteReport with math
    with patch.object(html_import, "insert_html_fragment_at_cursor"), \
         patch.object(html_import, "_place_formulas", side_effect=fake_place), \
         patch("plugin.writer.html_import.raise_if_range_hosts_nested_table"):
        ret_range = html_import.replace_single_range_with_content(
            model, text_range, r"<p>\(a\)</p>", ctx
        )
    assert ret_range.unapplied_para == []
    assert ret_range.math == fake_attempt


def test_replace_single_range_returns_failures_and_inline_skipped():
    from plugin.writer import html_import, html_import_styles

    model = MagicMock()
    ctx = MagicMock()
    text_range = MagicMock()
    text_obj = MagicMock()
    text_obj.getString.return_value = ""
    text_range.getText.return_value = text_obj
    cursor = MagicMock()
    text_obj.createTextCursorByRange.return_value = cursor

    # Block replacement returns failures from _insert_mixed_or_plain_html
    fake_report = html_import_styles.WriteReport(unapplied_para=["font-size"])
    with patch("plugin.writer.html_import.raise_if_range_hosts_nested_table"), \
         patch.object(html_import, "_insert_mixed_or_plain_html", return_value=fake_report) as mock_ins, \
         patch.object(html_import, "_lo_style_for_replaced_range", return_value=(True, None)):
        rep = html_import.replace_single_range_with_content(
            model, text_range, '<p data-lo-para="font-size:12pt">text</p>', ctx
        )
    assert rep.unapplied_para == ["font-size"]
    assert rep.style_skips == []
    mock_ins.assert_called_once()

    # Inline replacement returns property names from skipped inline tags
    cursor.getPropertyValue.return_value = "Standard"
    with patch("plugin.writer.html_import.raise_if_range_hosts_nested_table"), \
         patch.object(html_import, "insert_html_fragment_at_cursor"), \
         patch("plugin.writer.record_changes.is_recording_changes", return_value=False):
        rep_inline = html_import.replace_single_range_with_content(
            model, text_range, '<span data-lo-para="text-align:center; font-size:10pt">inline</span>', ctx
        )
    assert rep_inline.unapplied_para == ["text-align", "font-size"]
    assert rep_inline.style_skips == []


def test_plain_html_leaves_math_empty():
    from plugin.writer import html_import

    model = MagicMock()
    cursor = MagicMock()
    cursor.getText.return_value.getString.return_value = ""
    ctx = MagicMock()

    with patch.object(html_import, "insert_html_fragment_at_cursor"):
        report = html_import._insert_mixed_or_plain_html(
            model, ctx, cursor, "<p>hi</p>"
        )
    assert report.unapplied_para == []
    assert report.math == []


class TestWriterMathPreservation:
    def test_mixed_math_preservation(self):
        """Verify that \\nabla in TeX is preserved while \\n in HTML prose is expanded."""
        from plugin.writer import field_restore, html_import

        ctx = MagicMock()
        model = MagicMock()
        cursor = MagicMock()
        cursor.getText.return_value.getString.return_value = ""

        # r"\nabla" has 1 backslash, r"\n" has 1 backslash.
        test_content = r"<p>Equation: \[\nabla \cdot \mathbf{E}\]</p> and a newline: \nHello."

        def fake_find_tokens(text_obj, prefix, token_re, **_kwargs):
            if not prefix.startswith("[[WA-MATH:"):
                return []
            tok_cursor = MagicMock()
            tok_cursor.isEndOfParagraph.return_value = True
            tok_cursor.isStartOfParagraph.return_value = True
            return [(tok_cursor, token_re.match(prefix + "0]]"))]

        with patch.object(html_import, "insert_html_fragment_at_cursor") as mock_insert_html, \
             patch.object(field_restore, "find_tokens", side_effect=fake_find_tokens), \
             patch.object(html_import, "convert_latex_to_starmath") as mock_convert_tex, \
             patch.object(html_import, "insert_writer_math_formula"):
            mock_convert_tex.return_value = MagicMock(ok=True, starmath="mocked")

            html_import._insert_mixed_or_plain_html(model, ctx, cursor, test_content)

            imported_html = mock_insert_html.call_args[0][1]
            assert "\nHello." in imported_html
            assert "\\nHello." not in imported_html

            tex_chunk = mock_convert_tex.call_args[0][1]
            assert tex_chunk == r"\nabla \cdot \mathbf{E}"

    def test_brl_currency_never_becomes_a_formula(self):
        """End-to-end insert path: ``R$ 1.234,56`` pairs must not build a Math object.

        Regression for the Writer corruption where the text between two ``R$``
        amounts was swallowed into a formula (italic serif, spaces eaten).
        """
        from plugin.writer.html_import import _insert_mixed_or_plain_html

        ctx = MagicMock()
        model = MagicMock()
        cursor = MagicMock()
        cursor.getText.return_value.getString.return_value = ""
        cursor.getText.return_value.createTextCursor.return_value.getString.return_value = ""

        content = (
            "<p>Requer a condena\u00e7\u00e3o em R$ 12.798,82, como montante "
            "indenizat\u00f3rio por ventura arbitrado, evitando-se, assim, o "
            "enriquecimento sem causa, al\u00e9m de R$ 500,00 de custas.</p>"
        )

        with patch("plugin.writer.html_import.insert_html_fragment_at_cursor") as mock_insert_html:
            with patch("plugin.writer.html_import.convert_latex_to_starmath") as mock_convert_tex:
                with patch("plugin.writer.html_import.insert_writer_math_formula") as mock_formula:
                    _insert_mixed_or_plain_html(model, ctx, cursor, content)

        mock_convert_tex.assert_not_called()
        mock_formula.assert_not_called()
        inserted = "".join(c[0][1] for c in mock_insert_html.call_args_list)
        assert "R$ 12.798,82" in inserted
        assert "R$ 500,00" in inserted
        assert "evitando-se, assim" in inserted

    def test_plain_html_expansion(self):
        """Verify that expansion still happens when no math is present."""
        from plugin.writer.html_import import _insert_mixed_or_plain_html

        ctx = MagicMock()
        model = MagicMock()
        cursor = MagicMock()
        cursor.getText.return_value.getString.return_value = ""
        cursor.getText.return_value.createTextCursor.return_value.getString.return_value = ""

        test_content = "Line 1\\nLine 2"

        with patch("plugin.writer.html_import.insert_html_fragment_at_cursor") as mock_insert_html:
            _insert_mixed_or_plain_html(model, ctx, cursor, test_content)

            inserted_html = mock_insert_html.call_args[0][1]
            assert "Line 1" in inserted_html
            assert "Line 2" in inserted_html
            assert "Line 1\\n" not in inserted_html

    def test_apply_document_content_plain_text_expansion(self):
        """Verify that ApplyDocumentContent expands \\n for plain text."""
        from plugin.writer.apply_document_content import ApplyDocumentContent
        from plugin.writer.html_import_styles import WriteReport

        tool = ApplyDocumentContent()
        ctx = MagicMock()
        ctx.doc = MagicMock()
        # The lock rule is True. Keep isLocked.return_value = False.
        ctx.doc.getUndoManager.return_value.isLocked.return_value = False
        ctx.ctx = MagicMock()
        ctx.services = MagicMock()

        # Plain text content (no markup)
        content = "Line 1\\nLine 2"

        with (
            patch("plugin.writer.html_import.replace_full_document") as mock_replace,
            # doc.agent_edit_review_mode is read from live config by both modules; pin off for isolated runs without init_config.
            patch("plugin.writer.apply_document_content.get_agent_edit_review_mode", return_value="off"),
            patch("plugin.writer.edit_review.get_agent_edit_review_mode", return_value="off"),
        ):
            mock_replace.return_value = WriteReport()
            tool.execute(ctx, content=content, target="full_document")

            passed_content = mock_replace.call_args[0][2]
            assert passed_content == "Line 1\nLine 2"


def test_conversion():
    # 1. Plain text with single newlines
    inp = "Line 1\nLine 2"
    expected_body = "<p>Line 1<br>\nLine 2</p>"
    result = ensure_html_linebreaks(inp)
    assert expected_body in result
    assert "<!DOCTYPE html>" in result

    # 2. Plain text with double newlines
    inp = "Para 1\n\nPara 2"
    expected_body = "<p>Para 1</p>\n<p>Para 2</p>"
    result = ensure_html_linebreaks(inp)
    assert expected_body in result

    # 3. Text with basic HTML tags (should be untouched, but wrapped)
    inp = "<h1>Title</h1>\n<p>Body</p>"
    result = ensure_html_linebreaks(inp)
    assert inp in result

    # 4. Mix of single and double newlines
    inp = "Title\nSubtitle\n\nMain content\nMore content"
    expected_body = "<p>Title<br>\nSubtitle</p>\n<p>Main content<br>\nMore content</p>"
    result = ensure_html_linebreaks(inp)
    assert expected_body in result


def test_full_document_not_double_wrapped():
    # Docling + css-inline: single wrapper, body markup preserved (not nested <!DOCTYPE>).
    inp = (
        '<!DOCTYPE html><html style="font-family: Arial"><head></head>'
        '<body><h2 style="font-weight: bold">Title</h2><p>Body</p></body></html>'
    )
    result = ensure_html_linebreaks(inp)
    assert result.lower().count("<html>") == 1, result
    assert result.lower().count("<body>") == 1, result
    assert '<h2 style="font-weight: bold">Title</h2>' in result, result
    assert "<p>Body</p>" in result, result


def test_block_only_html_not_wrapped_in_p_or_br():
    for tag_sample in (
        "<table><tr><td>A</td></tr></table>",
        "<h4>T</h4>",
        "<dl><dt>A</dt><dd>B</dd></dl>",
        "<figure><figcaption>C</figcaption></figure>",
        "<address>A</address>",
        "<details><summary>S</summary>D</details>",
    ):
        res = ensure_html_linebreaks(tag_sample)
        assert "<!DOCTYPE html>" in res
        assert "<p>" not in res
        assert "<br>" not in res
        assert tag_sample in res


# ---------------------------------- recording-mode replace atomicity (fallback)

class _FakeCursor:
    def __init__(self):
        self.value = "OLD TEXT"

    def getString(self):
        return self.value

    def setString(self, v):  # the tracked delete empties the range
        self.value = v

    def getStart(self):
        return self

    def getEnd(self):
        return self

    def gotoStartOfParagraph(self, _expand):
        return True

    def gotoEndOfParagraph(self, _expand):
        return True

    def gotoRange(self, _other, _expand):
        pass

    def createEnumeration(self):
        return _EmptyEnum()


class _EmptyEnum:
    def hasMoreElements(self):
        return False


class _FakeText:
    """Records insertString calls; the first (the new text) FAILS, so a restore must follow."""

    def __init__(self):
        self.cursor = _FakeCursor()
        self.inserts = []
        self._failed_once = False

    def createTextCursorByRange(self, _r):
        return self.cursor

    def insertString(self, _cursor, s, _sel):
        self.inserts.append(s)
        if not self._failed_once:
            self._failed_once = True
            raise RuntimeError("insert boom")  # the new-text insert fails after the delete


class _FakeRange:
    def __init__(self, text):
        self._text = text

    def getText(self):
        return self._text

    def getString(self):
        return self._text.cursor.getString()

    def getStart(self):
        return self._text.cursor

    def getEnd(self):
        return self._text.cursor


def test_replace_preserving_format_restores_original_on_insert_failure():
    # inside an undo context (in_undo_context=True) the replace deletes then inserts. If the
    # insert fails after the delete, the ORIGINAL is restored (best-effort net; the caller's context
    # rollback also cleans up). The failure still propagates.
    import contextlib
    from unittest.mock import patch

    import plugin.writer.html_import as fmt

    text = _FakeText()
    target = _FakeRange(text)
    with patch("plugin.writer.record_changes.is_recording_changes", return_value=True), \
         patch("plugin.writer.review_authors.deletion_author", lambda _doc, _doomed, **_kw: contextlib.nullcontext()), \
         pytest.raises(RuntimeError, match="insert boom"):
        fmt.replace_preserving_format(object(), target, "NEW TEXT", in_undo_context=True)

    # The new-text insert was attempted and failed; then the ORIGINAL was re-inserted (restore) so
    # the range is never left a bare partial deletion.
    assert text.inserts == ["NEW TEXT", "OLD TEXT"]


def test_replace_preserving_format_atomic_setstring_when_not_in_undo_context():
    # when the caller has NOT opened an undo context (in_undo_context=False --
    # the default, used by whole-block / streamed / direct callers), there is nothing to roll back a
    # delete-then-insert, so the recording replace uses a SINGLE atomic setString (one UNO action) --
    # never a separate delete + insert that could fail mid-way into a partial deletion. Whether an undo
    # manager merely EXISTS is irrelevant; only an actually-open context makes the two-step safe.
    from unittest.mock import patch

    import plugin.writer.html_import as fmt

    text = _FakeText()
    target = _FakeRange(text)
    with patch("plugin.writer.record_changes.is_recording_changes", return_value=True):
        fmt.replace_preserving_format(object(), target, "NEW TEXT")  # in_undo_context defaults to False

    assert text.cursor.getString() == "NEW TEXT"  # single atomic replace
    assert text.inserts == []                     # no delete-then-insert two-step at all


def test_insert_content_at_position_text_selection_clears_range():
    from unittest.mock import MagicMock, patch

    from plugin.writer.html_import import insert_content_at_position

    text_rng = MagicMock()
    text_rng.getText.return_value.createTextCursorByRange.return_value = MagicMock()
    text_rng.supportsService.return_value = False

    sel = MagicMock()
    sel.getCount.return_value = 1
    sel.getByIndex.return_value = text_rng

    controller = MagicMock()
    controller.getSelection.return_value = sel

    model = MagicMock()
    model.getCurrentController.return_value = controller
    model.getText.return_value.createTextCursor.return_value = MagicMock()

    with patch(
        "plugin.writer.html_import._insert_mixed_or_plain_html"
    ), patch(
        # Master nested-table check walks MagicMock enumerations forever.
        "plugin.writer.html_import.raise_if_range_hosts_nested_table",
    ):
        insert_content_at_position(model, MagicMock(), "<p>hi</p>", "selection")

    text_rng.setString.assert_called_once_with("")


def test_insert_content_at_position_two_ranges_clears_non_collapsed_range():
    from unittest.mock import MagicMock, patch

    from plugin.writer.html_import import insert_content_at_position

    rng0 = MagicMock()
    rng0.getStart.return_value = MagicMock()
    rng0.getEnd.return_value = MagicMock()
    rng0.getText.return_value.compareRegionStarts.return_value = 0
    rng0.supportsService.return_value = False

    rng1 = MagicMock()
    rng1.getStart.return_value = MagicMock()
    rng1.getEnd.return_value = MagicMock()
    rng1.getText.return_value.compareRegionStarts.return_value = -1
    rng1.getText.return_value.createTextCursorByRange.return_value = MagicMock()
    rng1.supportsService.return_value = False

    sel = MagicMock()
    sel.getCount.return_value = 2
    sel.getByIndex.side_effect = lambda i: rng0 if i == 0 else rng1

    controller = MagicMock()
    controller.getSelection.return_value = sel

    model = MagicMock()
    model.getCurrentController.return_value = controller
    model.getText.return_value.createTextCursor.return_value = MagicMock()

    with patch(
        "plugin.writer.html_import._insert_mixed_or_plain_html"
    ), patch(
        "plugin.writer.html_import.raise_if_range_hosts_nested_table",
    ):
        insert_content_at_position(model, MagicMock(), "<p>hi</p>", "selection")

    rng0.setString.assert_not_called()
    rng1.setString.assert_called_once_with("")


def test_insert_content_at_position_no_caret_refuses():
    from unittest.mock import MagicMock, patch

    from plugin.framework.errors import ToolExecutionError
    from plugin.writer.html_import import insert_content_at_position

    sel = MagicMock()
    sel.getCount.return_value = 0

    controller = MagicMock()
    controller.getSelection.return_value = sel
    controller.getViewCursor.side_effect = Exception("no view")

    body_cursor = MagicMock()
    body_text = MagicMock()
    body_text.createTextCursor.return_value = body_cursor
    model = MagicMock()
    model.getCurrentController.return_value = controller
    model.getText.return_value = body_text

    with patch("plugin.writer.html_import._insert_mixed_or_plain_html") as mock_insert:
        with pytest.raises(ToolExecutionError) as exc_info:
            insert_content_at_position(model, MagicMock(), "<p>hi</p>", "selection")

    assert exc_info.value.code == "SELECTION_NOT_TEXT"
    mock_insert.assert_not_called()
    body_cursor.gotoEnd.assert_not_called()






@pytest.mark.parametrize(("position", "goto"), [("beginning", "gotoStart"), ("end", "gotoEnd")])
def test_insert_content_at_position_extremes_apply_styles(position: str, goto: str):
    """Beginning needs no PARAGRAPH_BREAK prep and end runs absorb prep; both pass apply_styles=True."""
    from unittest.mock import MagicMock, patch

    from plugin.writer.html_import import insert_content_at_position

    body_cursor = MagicMock()
    body_text = MagicMock()
    body_text.createTextCursor.return_value = body_cursor
    model = MagicMock()
    model.getPropertyValue.return_value = False
    model.getText.return_value = body_text

    with patch("plugin.writer.html_import._insert_mixed_or_plain_html") as mock_insert, patch(
        "plugin.writer.html_import._open_absorb_paragraph_at_end",
    ):
        insert_content_at_position(model, MagicMock(), '<p data-lo-style="Heading1">x</p>', position)

    getattr(body_cursor, goto).assert_called_once_with(False)
    mock_insert.assert_called_once()
    assert mock_insert.call_args.kwargs.get("apply_styles") is True


def test_insert_content_at_position_recorded_empty_beginning():
    from unittest.mock import MagicMock, patch

    from plugin.writer.html_import import insert_content_at_position

    body_cursor = MagicMock()
    body_cursor.isStartOfParagraph.return_value = True
    body_cursor.isEndOfParagraph.return_value = True
    body_text = MagicMock()
    body_cursor.getText.return_value = body_text
    body_text.createTextCursor.return_value = body_cursor
    model = MagicMock()
    model.getPropertyValue.side_effect = lambda name: name == "RecordChanges"
    model.getText.return_value = body_text

    with patch("plugin.writer.html_import._import_and_drop_leftover") as mock_drop:
        insert_content_at_position(model, MagicMock(), "<p>x</p>", "beginning")

    body_text.insertControlCharacter.assert_called_once_with(body_cursor, 0, False)
    mock_drop.assert_called_once()
    assert mock_drop.call_args.kwargs.get("apply_styles") is True
    assert mock_drop.call_args.kwargs.get("merge_forward_after_table") is False


def test_insert_content_at_position_unrecorded_empty_beginning():
    from unittest.mock import MagicMock, patch

    from plugin.writer.html_import import insert_content_at_position

    body_cursor = MagicMock()
    body_cursor.isStartOfParagraph.return_value = True
    body_cursor.isEndOfParagraph.return_value = True
    body_text = MagicMock()
    body_cursor.getText.return_value = body_text
    body_text.createTextCursor.return_value = body_cursor
    model = MagicMock()
    model.getPropertyValue.return_value = False
    model.getText.return_value = body_text

    with patch("plugin.writer.html_import._import_and_drop_leftover") as mock_drop:
        insert_content_at_position(model, MagicMock(), "<p>x</p>", "beginning")

    body_text.insertControlCharacter.assert_not_called()
    mock_drop.assert_called_once()
    assert mock_drop.call_args.kwargs.get("apply_styles") is True
    assert mock_drop.call_args.kwargs.get("merge_forward_after_table") is True


def test_insert_content_at_position_whole_paragraph_selection_applies_styles():
    from unittest.mock import MagicMock, patch

    from plugin.writer.html_import import insert_content_at_position

    rng = make_paragraph_edge_range(True, True)

    controller = MagicMock()
    model = MagicMock()
    model.getCurrentController.return_value = controller

    from plugin.writer.html_import_styles import WriteReport

    with patch("plugin.writer.html_import.live_insert_range", return_value=(rng, False)), \
         patch("plugin.writer.html_import.raise_if_range_hosts_nested_table"), \
         patch("plugin.writer.record_changes.is_recording_changes", return_value=False), \
         patch("plugin.writer.html_import._insert_mixed_or_plain_html") as mock_insert:
        mock_insert.return_value = WriteReport()
        report = insert_content_at_position(
            model, MagicMock(), '<p data-lo-style="Heading1">x</p>', "selection"
        )

    rng.setString.assert_called_once_with("")
    mock_insert.assert_called_once()
    assert mock_insert.call_args.kwargs.get("apply_styles") is True
    assert report.style_skips == []


def test_open_absorb_paragraph_at_end_inserts_break_when_end_para_has_text():
    from unittest.mock import MagicMock

    from plugin.writer import html_import as hi

    cursor = MagicMock()
    text = MagicMock()
    # Simulate non-empty absorb paragraph
    para = MagicMock()
    para.getString.return_value = "Existing"
    text_obj = MagicMock()
    text_obj.createTextCursorByRange.return_value = para
    cursor.getText.return_value = text_obj
    cursor.getStart.return_value = MagicMock()

    hi._open_absorb_paragraph_at_end(text, cursor, recording=False)
    text.insertControlCharacter.assert_called_once_with(cursor, 0, False)


def test_open_absorb_paragraph_at_end_inserts_break_for_image_only_paragraph():
    from unittest.mock import MagicMock

    from plugin.writer import html_import as hi

    cursor = MagicMock()
    text = MagicMock()
    para = MagicMock()
    para.getString.return_value = ""

    portion = MagicMock()
    portion.getString.return_value = ""
    portion.getPropertyValue.return_value = "TextContent"
    inner_para = MagicMock()
    inner_para.createEnumeration.return_value = FakeUnoEnum([portion])
    para.createEnumeration.return_value = FakeUnoEnum([inner_para])
    text_obj = MagicMock()
    text_obj.createTextCursorByRange.return_value = para
    cursor.getText.return_value = text_obj
    cursor.getStart.return_value = MagicMock()

    hi._open_absorb_paragraph_at_end(text, cursor, recording=False)
    text.insertControlCharacter.assert_called_once_with(cursor, 0, False)


def test_open_absorb_paragraph_at_end_skips_break_when_end_para_empty():
    from unittest.mock import MagicMock

    from plugin.writer import html_import as hi

    cursor = MagicMock()
    text = MagicMock()
    para = MagicMock()
    para.getString.return_value = ""
    para.createEnumeration.return_value = FakeUnoEnum([])
    text_obj = MagicMock()
    text_obj.createTextCursorByRange.return_value = para
    cursor.getText.return_value = text_obj
    cursor.getStart.return_value = MagicMock()

    hi._open_absorb_paragraph_at_end(text, cursor, recording=False)
    text.insertControlCharacter.assert_not_called()


def test_open_absorb_paragraph_at_end_opens_break_for_spaces_or_recording():
    from unittest.mock import MagicMock

    from plugin.writer import html_import as hi

    cursor = MagicMock()
    text = MagicMock()
    para = MagicMock()
    para.getString.return_value = "   "
    text_obj = MagicMock()
    text_obj.createTextCursorByRange.return_value = para
    cursor.getText.return_value = text_obj
    cursor.getStart.return_value = MagicMock()

    hi._open_absorb_paragraph_at_end(text, cursor, recording=False)
    text.insertControlCharacter.assert_called_once_with(cursor, 0, False)

    text.reset_mock()
    para.getString.return_value = ""
    para.createEnumeration.return_value = FakeUnoEnum([])
    hi._open_absorb_paragraph_at_end(text, cursor, recording=True)
    text.insertControlCharacter.assert_called_once_with(cursor, 0, False)


def test_insert_content_at_position_nested_table_is_not_appended_at_end():
    from unittest.mock import MagicMock, patch

    from plugin.framework.errors import ToolExecutionError
    from plugin.writer.html_import import insert_content_at_position

    text_rng = MagicMock()
    text_rng.getText.return_value.createTextCursorByRange.return_value = MagicMock()
    text_rng.supportsService.return_value = False
    sel = MagicMock()
    sel.getCount.return_value = 1
    sel.getByIndex.return_value = text_rng
    controller = MagicMock()
    controller.getSelection.return_value = sel
    body_cursor = MagicMock()
    model = MagicMock()
    model.getCurrentController.return_value = controller
    model.getText.return_value.createTextCursor.return_value = body_cursor

    with patch(
        "plugin.writer.html_import._insert_mixed_or_plain_html"
    ) as mock_insert, patch(
        "plugin.writer.html_import.raise_if_range_hosts_nested_table",
        side_effect=ToolExecutionError("nested tables"),
    ):
        with pytest.raises(ToolExecutionError, match="nested tables"):
            insert_content_at_position(model, MagicMock(), "<p>hi</p>", "selection")
    mock_insert.assert_not_called()
    body_cursor.gotoEnd.assert_not_called()


def test_insert_content_at_position_clear_failure_is_not_moved_to_end():
    from unittest.mock import MagicMock, patch

    from plugin.writer.html_import import insert_content_at_position

    text_rng = MagicMock()
    text_rng.getText.return_value.createTextCursorByRange.return_value = MagicMock()
    text_rng.supportsService.return_value = False
    text_rng.setString.side_effect = RuntimeError("clear failed")
    sel = MagicMock()
    sel.getCount.return_value = 1
    sel.getByIndex.return_value = text_rng
    controller = MagicMock()
    controller.getSelection.return_value = sel
    body_cursor = MagicMock()
    model = MagicMock()
    model.getCurrentController.return_value = controller
    model.getText.return_value.createTextCursor.return_value = body_cursor

    with patch(
        "plugin.writer.html_import._insert_mixed_or_plain_html"
    ) as mock_insert, patch(
        "plugin.writer.html_import.raise_if_range_hosts_nested_table",
    ):
        with pytest.raises(RuntimeError, match="clear failed"):
            insert_content_at_position(model, MagicMock(), "<p>hi</p>", "selection")
    mock_insert.assert_not_called()
    body_cursor.gotoEnd.assert_not_called()


def test_open_absorb_paragraph_at_end_raises_when_break_fails():
    from unittest.mock import MagicMock

    from plugin.writer import html_import as hi

    cursor = MagicMock()
    text = MagicMock()
    para = MagicMock()
    para.getString.return_value = "Existing"
    text_obj = MagicMock()
    text_obj.createTextCursorByRange.return_value = para
    cursor.getText.return_value = text_obj
    cursor.getStart.return_value = MagicMock()
    text.insertControlCharacter.side_effect = RuntimeError("break failed")
    with pytest.raises(RuntimeError, match="break failed"):
        hi._open_absorb_paragraph_at_end(text, cursor, recording=False)


class _FakeReplacePortion:
    def __init__(self, text="", portion_type="Text"):
        self.TextPortionType = portion_type
        self._text = text

    def getString(self):
        return self._text

    def getStart(self):
        return object()

    def getPropertyValue(self, name):
        if name == "TextPortionType":
            return self.TextPortionType
        return None


class _FakeReplacePara:
    def __init__(self, portions):
        self._portions = portions

    def createEnumeration(self):
        return FakeUnoEnum(self._portions)


class _FakeReplaceCursor:
    def __init__(self, go_right_fn=None, paras=None):
        self.moves = []
        self.writes = []
        self._go_right_fn = go_right_fn
        self._paras = paras or []

    def goRight(self, n, expand):
        self.moves.append((n, expand))
        if self._go_right_fn is not None:
            return self._go_right_fn(n, expand)
        return True

    def setString(self, value):
        self.writes.append(value)

    def getEnd(self):
        return object()

    def gotoRange(self, _end, _expand):
        return None

    def getPropertyValue(self, _name):
        return None

    def createEnumeration(self):
        return FakeUnoEnum(self._paras)


class _FakeReplaceText:
    def __init__(self, cursor=None):
        self.cursor = cursor or _FakeReplaceCursor()
        self.inserts = []

    def createTextCursorByRange(self, r):
        if isinstance(r, _FakeReplaceRange):
            self.cursor._paras = r._paras
        return self.cursor

    def insertString(self, *_args):
        self.inserts.append("insert")


class _FakeReplaceRange:
    def __init__(self, text, string, paras=None):
        self._text = text
        self._string = string
        if paras is None and string:
            self._paras = [_FakeReplacePara([_FakeReplacePortion(string)])]
        else:
            self._paras = paras or []

    def getText(self):
        return self._text

    def getString(self):
        return self._string

    def getStart(self):
        return object()

    def createEnumeration(self):
        return FakeUnoEnum(self._paras)


@pytest.mark.parametrize(
    "old_str, new_str, go_right_fn",
    [
        pytest.param("AB", "XY", lambda _n, _exp: False, id="replace"),
        pytest.param("AAAAAX", "AAAAAY", lambda _n, _exp: False, id="equal_run"),
        pytest.param("ABCD", "AB", lambda _n, exp: not exp, id="shrink"),
    ],
)
def test_replace_preserving_format_raises_when_go_right_stops(old_str, new_str, go_right_fn):
    from unittest.mock import MagicMock, patch
    from plugin.framework.errors import ToolExecutionError
    from plugin.writer import html_import as hi, record_changes

    cursor = _FakeReplaceCursor(go_right_fn=go_right_fn)
    text = _FakeReplaceText(cursor)
    with patch.object(record_changes, "is_recording_changes", return_value=False):
        with pytest.raises(ToolExecutionError, match="did not advance"):
            hi.replace_preserving_format(MagicMock(), _FakeReplaceRange(text, old_str), new_str)
    assert cursor.writes == []
    assert text.inserts == []


def test_replace_preserving_format_equal_string_is_noop():
    from unittest.mock import MagicMock, patch
    from plugin.writer import html_import as hi, record_changes

    text = _FakeReplaceText()
    with patch.object(record_changes, "is_recording_changes", return_value=False):
        wrote = hi.replace_preserving_format(MagicMock(), _FakeReplaceRange(text, "IDENTICAL"), "IDENTICAL")

    assert wrote is False
    assert text.cursor.moves == []
    assert text.cursor.writes == []


def test_parse_paragraph_tracks_bookmarks_without_creating_barriers():
    from plugin.writer.html_import import _parse_paragraph

    portions = [
        _FakeReplacePortion("", "Bookmark"),
        _FakeReplacePortion("Definitions", "Text"),
        _FakeReplacePortion("", "Bookmark"),
    ]
    parsed = _parse_paragraph(object(), portions)
    assert parsed.text == "Definitions"
    assert parsed.has_bookmarks is True
    assert parsed.barriers == []
    assert [r.getString() for r in parsed.segments[0].runs] == ["Definitions"]


def test_common_affix_lengths():
    from plugin.writer.html_import import _common_affix_lengths

    assert _common_affix_lengths("abcXdef", "abcYdef") == (3, 3)
    assert _common_affix_lengths("aaa", "aaaa") == (3, 0)
    assert _common_affix_lengths("", "x") == (0, 0)


def test_plan_paragraph_edits_aligns_across_objects_and_refuses_crossing():
    from plugin.framework.errors import ToolExecutionError
    from plugin.writer.html_import import _parse_paragraph, _plan_paragraph_edits

    def _assert_segment_edit(plan, expected_seg, expected_text):
        assert plan.ops
        assert all(op.segment is expected_seg for op in plan.ops)
        reconstructed = plan.parsed.text
        for op in plan.ops:
            reconstructed = reconstructed[: op.i1] + op.new_sub + reconstructed[op.i2 :]
        assert reconstructed == expected_text

    # Point comment between Supplier and shall: edit after comment stays inside post-comment segment.
    p_comment = _parse_paragraph(
        object(),
        [
            _FakeReplacePortion("Supplier", "Text"),
            _FakeReplacePortion("", "Annotation"),
            _FakeReplacePortion(" shall deliver", "Text"),
        ],
    )
    _assert_segment_edit(_plan_paragraph_edits(p_comment, "Supplier must deliver"), p_comment.segments[1], "Supplier must deliver")

    # Edit crossing the comment anchor is refused naming Annotation.
    with pytest.raises(ToolExecutionError, match="Annotation") as exc_info:
        _plan_paragraph_edits(p_comment, "Deliver")
    assert exc_info.value.code == "OBJECT_IN_REPLACE_RANGE"

    # Multi-char field and 2-digit footnote: edits on either side stay in their Text segment;
    # edits overlapping the object refuse naming TextField / Footnote.
    p_field = _parse_paragraph(
        object(),
        [
            _FakeReplacePortion("Under Clause ", "Text"),
            _FakeReplacePortion("12.3", "TextField"),
            _FakeReplacePortion(" within ten days.", "Text"),
        ],
    )
    _assert_segment_edit(
        _plan_paragraph_edits(p_field, "Under Clause 12.3 within thirty days."),
        p_field.segments[1],
        "Under Clause 12.3 within thirty days.",
    )
    with pytest.raises(ToolExecutionError, match="TextField") as exc_info:
        _plan_paragraph_edits(p_field, "Under Clause 99.9 within ten days.")
    assert exc_info.value.code == "OBJECT_IN_REPLACE_RANGE"

    p_fn = _parse_paragraph(
        object(),
        [
            _FakeReplacePortion("Price per unit", "Text"),
            _FakeReplacePortion("10", "Footnote"),
            _FakeReplacePortion(" (EUR)", "Text"),
        ],
    )
    _assert_segment_edit(
        _plan_paragraph_edits(p_fn, "Cost per unit10 (EUR)"),
        p_fn.segments[0],
        "Cost per unit10 (EUR)",
    )
    with pytest.raises(ToolExecutionError, match="Footnote") as exc_info:
        _plan_paragraph_edits(p_fn, "Cost per unit (EUR)")
    assert exc_info.value.code == "OBJECT_IN_REPLACE_RANGE"

    # As-character frame: crossing refuses naming Frame.
    p_frame = _parse_paragraph(
        object(),
        [
            _FakeReplacePortion("object ", "Text"),
            _FakeReplacePortion("", "Frame"),
            _FakeReplacePortion(" inline", "Text"),
        ],
    )
    with pytest.raises(ToolExecutionError, match="Frame") as exc_info:
        _plan_paragraph_edits(p_frame, "replaced")
    assert exc_info.value.code == "OBJECT_IN_REPLACE_RANGE"

    # Clearing LineBreak reports "" from portion.getString() but "\n" in range.getString().
    p_lb = _parse_paragraph(
        object(),
        [
            _FakeReplacePortion("Top", "Text"),
            _FakeReplacePortion("", "LineBreak"),
            _FakeReplacePortion("Bottom", "Text"),
        ],
    )
    assert p_lb.text == "Top\nBottom"
    _assert_segment_edit(_plan_paragraph_edits(p_lb, "Top\nLower"), p_lb.segments[1], "Top\nLower")
    with pytest.raises(ToolExecutionError, match="LineBreak") as exc_info:
        _plan_paragraph_edits(p_lb, "TopBottom")
    assert exc_info.value.code == "OBJECT_IN_REPLACE_RANGE"

    # Long shared prefix before a field barrier keeps planned offsets paragraph-relative.
    p_long = _parse_paragraph(
        object(),
        [
            _FakeReplacePortion("x" * 3000, "Text"),
            _FakeReplacePortion("12.3", "TextField"),
            _FakeReplacePortion(" tail", "Text"),
        ],
    )
    long_plan = _plan_paragraph_edits(p_long, "x" * 3000 + "12.3 end")
    assert long_plan.ops[0].i1 >= p_long.barriers[0].end
    _assert_segment_edit(long_plan, p_long.segments[1], "x" * 3000 + "12.3 end")


def test_plan_paragraph_edits_splits_bookmarked_paragraph_ops():
    from plugin.framework.errors import ToolExecutionError
    from plugin.writer.html_import import _parse_paragraph, _plan_paragraph_edits

    toc_bm = MagicMock()
    toc_bm.getName.return_value = "_Toc12345"
    parsed = _parse_paragraph(
        MagicMock(),
        [
            _fake_portion("Bookmark", "", Bookmark=toc_bm, IsCollapsed=False, IsStart=True),
            _fake_portion("Text", "Section 1: "),
            _fake_portion("Text", "IMPORTANT"),
            _fake_portion("Text", " terms apply"),
            _fake_portion("Bookmark", "", Bookmark=toc_bm, IsCollapsed=False, IsStart=False),
        ],
        ends_at_para_end=True,
    )
    rewritten = "Section 1.1: IMPORTANT terms apply now"
    plan = _plan_paragraph_edits(parsed, rewritten)
    assert len(plan.ops) == 2
    bold_start, bold_end = len("Section 1: "), len("Section 1: IMPORTANT")
    for op in plan.ops:
        assert op.i2 <= bold_start or op.i1 >= bold_end
    reconstructed = plan.parsed.text
    for op in plan.ops:
        reconstructed = reconstructed[: op.i1] + op.new_sub + reconstructed[op.i2 :]
    assert reconstructed == rewritten

    # Interior range bookmark: editing both ends splits into two ops around _Ref100 (the
    # regression guard here — a single positional span would cross the bookmark and refuse);
    # deleting the bookmarked text itself still refuses with OBJECT_IN_REPLACE_RANGE.
    ref_bm = MagicMock()
    ref_bm.getName.return_value = "_Ref100"
    parsed_ref = _parse_paragraph(
        MagicMock(),
        [
            _fake_portion("Text", "Section 1: "),
            _fake_portion("Bookmark", "", Bookmark=ref_bm, IsCollapsed=False, IsStart=True),
            _fake_portion("Text", "IMPORTANT"),
            _fake_portion("Bookmark", "", Bookmark=ref_bm, IsCollapsed=False, IsStart=False),
            _fake_portion("Text", " terms apply"),
        ],
        ends_at_para_end=True,
    )
    ref_plan = _plan_paragraph_edits(parsed_ref, rewritten)
    assert len(ref_plan.ops) == 2
    with pytest.raises(ToolExecutionError, match="_Ref100") as exc_info:
        _plan_paragraph_edits(parsed_ref, "Section 1.1:  terms apply now")
    assert exc_info.value.code == "OBJECT_IN_REPLACE_RANGE"
    with pytest.raises(ToolExecutionError, match="_Ref100") as exc_info:
        _plan_paragraph_edits(parsed_ref, "Replaced")
    assert exc_info.value.code == "OBJECT_IN_REPLACE_RANGE"


def test_plan_paragraph_edits_per_op_bookmark_hazard_on_deleted_word():
    from plugin.framework.errors import ToolExecutionError
    from plugin.writer.html_import import _parse_paragraph, _plan_paragraph_edits

    # Point bookmark at the start of a deleted word inside a multi-edit rewrite refuses because
    # its own delete opcode would remove the mark, matching that deletion sent alone.
    point_bm = MagicMock()
    point_bm.getName.return_value = "_Hlk100"
    parsed_point = _parse_paragraph(
        MagicMock(),
        [
            _fake_portion("Text", "The "),
            _fake_portion("Bookmark", "", Bookmark=point_bm, IsCollapsed=True, IsStart=True),
            _fake_portion("Text", "big dog runs"),
        ],
        ends_at_para_end=True,
    )
    with pytest.raises(ToolExecutionError, match="_Hlk100") as exc_info:
        _plan_paragraph_edits(parsed_point, "The dog runs fast")
    assert exc_info.value.code == "OBJECT_IN_REPLACE_RANGE"

    # A whole-paragraph _Toc range bookmark keeps surviving text on the same rewrite and passes.
    toc_bm = MagicMock()
    toc_bm.getName.return_value = "_Toc200"
    parsed_toc = _parse_paragraph(
        MagicMock(),
        [
            _fake_portion("Bookmark", "", Bookmark=toc_bm, IsCollapsed=False, IsStart=True),
            _fake_portion("Text", "The big dog runs"),
            _fake_portion("Bookmark", "", Bookmark=toc_bm, IsCollapsed=False, IsStart=False),
        ],
        ends_at_para_end=True,
    )
    plan = _plan_paragraph_edits(parsed_toc, "The dog runs fast")
    assert len(plan.ops) == 2
    reconstructed = plan.parsed.text
    for op in plan.ops:
        reconstructed = reconstructed[: op.i1] + op.new_sub + reconstructed[op.i2 :]
    assert reconstructed == "The dog runs fast"


def test_replace_untracked_refuses_divergent_portion_and_preflights_multi_para():
    from unittest.mock import MagicMock, patch
    from plugin.framework.errors import ToolExecutionError
    from plugin.writer import html_import as hi, record_changes

    # ContentControl omits its inner text in portion.getString() while range.getString() includes it.
    text = _FakeReplaceText()
    cc_para = _FakeReplacePara([
        _FakeReplacePortion("Client ", "Text"),
        _FakeReplacePortion("", "ContentControl"),
        _FakeReplacePortion(" signed.", "Text"),
    ])
    rng = _FakeReplaceRange(text, "Client Acme Ltd signed.", [cc_para])
    with patch.object(record_changes, "is_recording_changes", return_value=False):
        with pytest.raises(ToolExecutionError, match="ContentControl") as exc_info:
            hi.replace_preserving_format(MagicMock(), rng, "Client Acme Ltd approved.")
    assert exc_info.value.code == "OBJECT_IN_REPLACE_RANGE"
    assert text.cursor.writes == []
    assert text.inserts == []

    # Multi-paragraph pre-flight: para 0 is editable, para 1 overwrites a TextField -> zero writes.
    text2 = _FakeReplaceText()
    para0 = _FakeReplacePara([_FakeReplacePortion("First line.", "Text")])
    para1 = _FakeReplacePara([
        _FakeReplacePortion("Clause ", "Text"),
        _FakeReplacePortion("12.3", "TextField"),
        _FakeReplacePortion(" applies.", "Text"),
    ])
    rng2 = _FakeReplaceRange(text2, "First line.\nClause 12.3 applies.", [para0, para1])
    with patch.object(record_changes, "is_recording_changes", return_value=False):
        with pytest.raises(ToolExecutionError, match="TextField") as exc_info2:
            hi.replace_preserving_format(MagicMock(), rng2, "Changed first.\nClause 99.9 applies.")
    assert exc_info2.value.code == "OBJECT_IN_REPLACE_RANGE"
    assert text2.cursor.writes == []
    assert text2.inserts == []

    # Multi-paragraph range with a manual line break whose line count changes inside that paragraph
    # refuses with AMBIGUOUS_LINE_BREAK (not OBJECT_IN_REPLACE_RANGE / LineBreak).
    text3 = _FakeReplaceText()
    soft_para0 = _FakeReplacePara([_FakeReplacePortion("Acme Ltd\n1 Main St", "Text")])
    soft_para1 = _FakeReplacePara([_FakeReplacePortion("Body.", "Text")])
    rng3 = _FakeReplaceRange(text3, "Acme Ltd\n1 Main St\nBody.", [soft_para0, soft_para1])
    with patch.object(record_changes, "is_recording_changes", return_value=False):
        with pytest.raises(ToolExecutionError, match="manual line break") as exc_info3:
            hi.replace_preserving_format(MagicMock(), rng3, "Beta Ltd\nBody.")
    assert exc_info3.value.code == "AMBIGUOUS_LINE_BREAK"
    assert text3.cursor.writes == []
    assert text3.inserts == []


def test_pair_replace_block_matches_similar_paragraphs_across_drop_and_insert():
    from plugin.writer.html_import import _pair_replace_block

    # Dropping a heading while editing the following body pairs the body with itself.
    assert _pair_replace_block(["Scope", "This applies to X."], ["This applies to Y."]) == [(1, 0)]
    # Inserting a new line before an edited body pairs the body with itself.
    assert _pair_replace_block(["This applies to X."], ["New Heading", "This applies to Y."]) == [(0, 1)]


def test_replace_preserving_format_atomic_when_split_author_false_even_in_undo_context():
    # Configurable coloring: split_author=False forces the SINGLE atomic setString (one author -> one
    # color) even INSIDE an open undo context, where split_author=True (the default) would use the
    # two-step delete+insert for split-author coloring. The two-step is gated on BOTH flags, so turning
    # coloring off collapses every recorded replace — surgical or whole-block — to one color, still
    # all-or-nothing.
    from unittest.mock import patch

    import plugin.writer.html_import as fmt

    text = _FakeText()
    target = _FakeRange(text)
    with patch("plugin.writer.record_changes.is_recording_changes", return_value=True):
        wrote = fmt.replace_preserving_format(
            object(), target, "NEW TEXT", in_undo_context=True, split_author=False
        )

    assert wrote is True
    assert text.cursor.getString() == "NEW TEXT"  # single atomic replace, not the two-step
    assert text.inserts == []                     # no delete-then-insert two-step at all


def test_replace_preserving_format_two_step_when_split_author_true_in_undo_context():
    # Complement: with split_author=True (default) AND an open undo context, the replace uses the
    # two-step (delete authored distinctly via deletion_author, then insert) so by-author coloring
    # renders two colors. A clean (non-failing) insert leaves exactly the new text.
    import contextlib
    from unittest.mock import patch

    import plugin.writer.html_import as fmt

    class _OkText(_FakeText):
        def insertString(self, _cursor, s, _sel):  # never fails -> no restore
            self.inserts.append(s)

    text = _OkText()
    target = _FakeRange(text)
    with patch("plugin.writer.record_changes.is_recording_changes", return_value=True), \
         patch("plugin.writer.review_authors.deletion_author", lambda _doc, _doomed, **_kw: contextlib.nullcontext()):
        fmt.replace_preserving_format(object(), target, "NEW TEXT", in_undo_context=True)

    assert text.cursor.getString() == ""   # the deletion emptied the range (step 1)
    assert text.inserts == ["NEW TEXT"]    # then the new text was inserted (step 2)


def test_run_writer_mutation_with_optional_review_import_error():
    """LibrePy omits edit_review; helper must apply the mutation directly."""
    from unittest.mock import MagicMock

    from plugin.writer.html_import import run_writer_mutation_with_optional_review

    apply_fn = MagicMock(return_value="outcome")

    with (
        without_edit_review(),
        patch("plugin.writer.html_import.record_changes.is_recording_changes", side_effect=[False, True]),
    ):
        assert run_writer_mutation_with_optional_review(MagicMock(), MagicMock(), apply_fn) == ("outcome", False)
        assert run_writer_mutation_with_optional_review(MagicMock(), MagicMock(), apply_fn) == ("outcome", True)
    assert apply_fn.call_count == 2


def test_run_writer_mutation_with_optional_review_import_error_rolls_back():
    """LibrePy fallback wraps the write in UndoStepOrRollback so mid-write errors undo."""
    from unittest.mock import MagicMock

    from plugin.framework.errors import ToolExecutionError
    from plugin.writer.html_import import run_writer_mutation_with_optional_review

    titles: list[str] = []
    um = MagicMock()
    um.isLocked.return_value = False
    um.isUndoPossible.side_effect = lambda: bool(titles)
    um.getAllUndoActionTitles.side_effect = lambda: tuple(titles)
    um.enterUndoContext.side_effect = lambda title: titles.insert(0, title)
    um.undo.side_effect = lambda: titles.pop(0)

    doc = MagicMock()
    doc.getUndoManager.return_value = um

    def failing_apply():
        raise ToolExecutionError("mid-write failure", code="WRITE_FAILED")

    with without_edit_review():
        with pytest.raises(ToolExecutionError) as exc_info:
            run_writer_mutation_with_optional_review(doc, MagicMock(), failing_apply)

    assert exc_info.value.code == "WRITE_FAILED"
    assert um.enterUndoContext.call_count == 1
    assert um.leaveUndoContext.call_count == 1
    assert um.undo.call_count == 1
    assert um.clearRedo.call_count == 1

    locked_um = MagicMock()
    locked_um.isLocked.return_value = True
    locked_doc = MagicMock()
    locked_doc.getUndoManager.return_value = locked_um
    never_called = MagicMock()

    with without_edit_review():
        with pytest.raises(ToolExecutionError) as locked_exc:
            run_writer_mutation_with_optional_review(locked_doc, MagicMock(), never_called)

    assert locked_exc.value.code == "UNDO_UNAVAILABLE"
    never_called.assert_not_called()


@contextmanager
def _capture_temp_buffer(content_holder):
    @contextmanager
    def fake_with_temp_buffer(content=None, ext=None):
        content_holder["content"] = content
        yield ("/tmp/fake.html", "file:///tmp/fake.html")

    with patch("plugin.writer.html_import.with_temp_buffer", side_effect=fake_with_temp_buffer):
        yield


def test_wrap_html_fragment_skips_full_document():
    full = "<html><head></head><body><p>Hi</p></body></html>"
    assert _wrap_html_fragment(full, extra_css="ignored") == full


def test_wraps_bare_fragment():
    cursor = MagicMock()
    holder = {}
    with _capture_temp_buffer(holder):
        insert_html_fragment_at_cursor(cursor, "<p>Hi</p>")
    assert "<!DOCTYPE html>" in holder["content"]
    assert "<p>Hi</p>" in holder["content"]
    cursor.insertDocumentFromURL.assert_called_once()


def test_extra_css_in_head():
    cursor = MagicMock()
    holder = {}
    css = "ul, ol { margin-left: 0.2cm; padding-left: 0.3cm; }"
    with _capture_temp_buffer(holder):
        insert_html_fragment_at_cursor(cursor, "<ul><li>x</li></ul>", extra_css=css)
    assert css in holder["content"]
    assert "<style>" in holder["content"]


def test_prewrapped_skips_rewrap():
    cursor = MagicMock()
    holder = {}
    prewrapped = "<html><body><b>Bold</b></body></html>"
    with _capture_temp_buffer(holder):
        insert_html_fragment_at_cursor(cursor, prewrapped, wrap=False)
    assert holder["content"] == prewrapped


def test_advances_cursor_when_advance_true():
    """The cursor continues right after the imported content, in its own text. Jumping to the
    BODY end sent later segments of a mid-document edit to the end (#46/#47) and raised
    RuntimeException for a cursor in a frame or cell (#52)."""
    cursor = MagicMock()
    parked = cursor.getText.return_value.createTextCursorByRange.return_value

    with _capture_temp_buffer({}):
        insert_html_fragment_at_cursor(cursor, "<p>Hi</p>", advance=True)

    cursor.getText.return_value.createTextCursorByRange.assert_called_once_with(cursor.getEnd())
    cursor.gotoRange.assert_called_once_with(parked.getStart(), False)


def test_insert_html_fragment_at_cursor_advance_false_leaves_cursor():
    """Without advance=True, no parked cursor is created and cursor.gotoRange is not called."""
    cursor = MagicMock()

    with _capture_temp_buffer({}):
        insert_html_fragment_at_cursor(cursor, "<p>Hi</p>", advance=False)

    cursor.getText.return_value.createTextCursorByRange.assert_not_called()
    cursor.gotoRange.assert_not_called()


def test_filter_name_starwriter():
    cursor = MagicMock()
    filter_holder = {}

    @contextmanager
    def fake_with_temp_buffer(content=None, ext=None):
        yield ("/tmp/fake.html", "file:///tmp/fake.html")

    def capture_insert(url, props):
        filter_holder["props"] = props

    cursor.insertDocumentFromURL.side_effect = capture_insert

    with patch("plugin.writer.html_import.with_temp_buffer", side_effect=fake_with_temp_buffer):
        insert_html_fragment_at_cursor(cursor, "<p>Hi</p>")

    assert filter_holder["props"][0].Name == "FilterName"
    assert filter_holder["props"][0].Value == HTML_WRITER_FILTER


def test_replace_full_document_and_insert_content_call_restore_with_text_obj():
    from plugin.writer.html_import import insert_content_at_position, replace_full_document

    doc = MagicMock()
    body_text = MagicMock()
    body_text.getString.return_value = ""
    doc.getText.return_value = body_text
    cur = MagicMock()
    body_text.createTextCursor.return_value = cur
    cur.getText.return_value = body_text
    cur.getPropertyValue.return_value.getParentSection.return_value = None

    with (
        patch("plugin.writer.html_import.insert_html_fragment_at_cursor"),
        patch("plugin.writer.field_restore.restore_field_placeholders") as mock_restore,
    ):
        replace_full_document(doc, MagicMock(), "<p>Page <span title='page-number'/></p>")
        mock_restore.assert_called_once()
        assert mock_restore.call_args[0][0] is doc
        assert mock_restore.call_args[0][1] is body_text
        assert mock_restore.call_args[1]["nonce"] is not None

    with (
        patch("plugin.writer.html_import.insert_html_fragment_at_cursor"),
        patch("plugin.writer.field_restore.restore_field_placeholders") as mock_restore,
    ):
        insert_content_at_position(doc, MagicMock(), "<p>Page <span title='page-number'/></p>", "beginning")
        mock_restore.assert_called_once()
        assert mock_restore.call_args[0][0] is doc
        assert mock_restore.call_args[0][1] is body_text
        assert mock_restore.call_args[1]["nonce"] is not None


@pytest.mark.parametrize(
    "content,at_start,at_end,expected",
    [
        ("new ", False, False, "inline"),
        ("<b>x</b> ", True, False, "inline"),
        (r"\(x\)", False, False, "inline"),
        (r"<p>\(x\)</p>", False, False, "after"),
        ("<p>A</p>", False, False, "after"),
        ("<p>A</p>", False, True, "after"),
        ("A\nB", False, False, "after"),
        ("<p>A</p>", True, False, "import"),
        ("<p>A</p>", True, True, "import"),
        ("new ", True, True, "import"),
    ],
)
def test_insert_content_at_position_caret_routing(content, at_start, at_end, expected):
    from plugin.writer.html_import import insert_content_at_position
    from plugin.writer.html_import_styles import WriteReport

    rng = MagicMock()
    rng_text = MagicMock()
    rng_text.compareRegionStarts.return_value = 0
    cursor = MagicMock()
    cursor.isStartOfParagraph.return_value = at_start
    cursor.isEndOfParagraph.return_value = at_end
    rng_text.createTextCursorByRange.return_value = cursor
    rng.getText.return_value = rng_text

    model = MagicMock()
    model.getCurrentController.return_value = MagicMock()

    with (
        patch("plugin.writer.html_import.live_insert_range", return_value=(rng, False)),
        patch("plugin.writer.html_import.raise_if_range_hosts_nested_table"),
        patch("plugin.writer.html_import.insert_inline_at_cursor") as mock_inline,
        patch("plugin.writer.html_import.insert_html_after_paragraph", return_value=WriteReport()) as mock_after,
        patch("plugin.writer.html_import._insert_mixed_or_plain_html", return_value=WriteReport()) as mock_import,
    ):
        report = insert_content_at_position(model, MagicMock(), content, "selection")

    rng.setString.assert_called_once_with("")
    if expected == "inline":
        mock_inline.assert_called_once()
        mock_after.assert_not_called()
        mock_import.assert_not_called()
    elif expected == "after":
        mock_after.assert_called_once()
        mock_inline.assert_not_called()
        mock_import.assert_not_called()
        assert report.snapped_to_paragraph is (not at_end)
    else:
        mock_import.assert_called_once()
        mock_inline.assert_not_called()
        mock_after.assert_not_called()


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("$$\nx\n$$", False),
        (r"a" + "\n" + r"\(x\)", True),
        (r"a\n\nb \(x\)", True),
        (r"\(\nabla\)", False),
    ],
)
def test_content_is_block_math_cases(content, expected):
    from plugin.writer.html_import import content_is_block

    assert content_is_block(content) is expected


def test_insert_content_at_position_explicit_selection_skips_live_read():
    from plugin.writer.html_import import insert_content_at_position
    from plugin.writer.html_import_styles import WriteReport

    model = MagicMock()
    controller = MagicMock()
    model.getCurrentController.return_value = controller
    rng = MagicMock()
    rng.supportsService.return_value = False
    cursor = MagicMock()
    rng.getText.return_value.createTextCursorByRange.return_value = cursor
    rng.getText.return_value.compareRegionStarts.return_value = 1

    with patch("plugin.writer.html_import._lo_style_for_replaced_range", return_value=(False, None)), \
         patch("plugin.writer.html_import._insert_mixed_or_plain_html", return_value=WriteReport()):
        insert_content_at_position(model, MagicMock(), "new", "selection", selection=rng)

    controller.getSelection.assert_not_called()
    rng.setString.assert_called_once_with("")


@pytest.mark.parametrize("brk", ["\n", "\r\n"])
def test_paragraph_break_helpers_handle_crlf(brk):
    from plugin.writer.html_import import (
        _delete_preceding_break,
        _drop_leftover_paragraph,
        without_trailing_break,
    )

    cur = MagicMock()
    cur.goLeft.return_value = True
    cur.getString.return_value = brk
    assert _delete_preceding_break(cur) is True
    cur.setString.assert_called_once_with("")

    leftover = MagicMock()
    leftover.isStartOfParagraph.return_value = True
    leftover.getString.side_effect = ["", brk, brk]
    leftover.goLeft.return_value = False
    leftover.goRight.return_value = True
    following = leftover.getText.return_value.createTextCursorByRange.return_value
    following.getPropertyValue.side_effect = lambda name: MagicMock(value="NONE") if name == "BreakType" else ""
    _drop_leftover_paragraph(leftover, merge_forward_after_table=True)
    leftover.setString.assert_called_once_with("")

    rng = MagicMock()
    text = MagicMock()
    rng.getText.return_value = text
    start = MagicMock()
    end = MagicMock()
    start.isStartOfParagraph.return_value = True
    end.isStartOfParagraph.return_value = True
    end.goLeft.return_value = True
    end.getString.return_value = brk
    text.createTextCursorByRange.side_effect = [start, end]
    assert without_trailing_break(rng) is start


def test_numbering_format_roundtrips_list_id_level_and_restart():
    from plugin.writer.html_import import _numbering_format, _restore_numbering

    para = MagicMock()
    para.getPropertyValue.side_effect = lambda name: {
        "NumberingStyleName": "Numbering 123",
        "ListId": "list-xyz",
        "NumberingIsNumber": True,
        "NumberingLevel": 2,
        "ParaIsNumberingRestart": True,
        "NumberingStartValue": -1,
    }[name]
    para.getPropertyState.side_effect = lambda name: MagicMock(
        value="DIRECT_VALUE" if name == "NumberingStyleName" else "DEFAULT_VALUE"
    )
    enum = MagicMock()
    enum.hasMoreElements.side_effect = [True, False]
    enum.nextElement.return_value = para
    cursor = MagicMock()
    cursor.createEnumeration.return_value = enum

    fmt = _numbering_format(cursor)
    assert fmt == {
        "NumberingIsNumber": True,
        "NumberingStyleName": "Numbering 123",
        "ListId": "list-xyz",
        "NumberingLevel": 2,
        "ParaIsNumberingRestart": True,
    }

    target = MagicMock()
    target.getPropertyValue.side_effect = lambda name: {
        "NumberingLevel": 2,
        "ParaIsNumberingRestart": False,
    }[name]
    _restore_numbering(target, fmt)
    target.setPropertyValues.assert_called_once_with(
        ("ListId", "NumberingStyleName"), ("list-xyz", "Numbering 123")
    )
    assert {call.args for call in target.setPropertyValue.call_args_list} == {
        ("ParaIsNumberingRestart", True),
        ("NumberingIsNumber", True),
    }


def test_drop_leftover_paragraph_keeps_break_of_trailing_bare_content():
    from plugin.writer.html_import import _drop_leftover_paragraph

    leftover_enum = MagicMock()
    leftover_enum.hasMoreElements.return_value = False

    leftover = MagicMock()
    leftover.isStartOfParagraph.return_value = False
    leftover.getString.side_effect = ["", "l"]
    leftover.goLeft.return_value = True
    leftover.createEnumeration.return_value = leftover_enum

    _drop_leftover_paragraph(leftover, merge_forward_after_table=True)
    leftover.setString.assert_not_called()
    leftover.goRight.assert_not_called()


@pytest.mark.parametrize(
    "portion_type, should_drop",
    [
        ("Bookmark", True),
        ("SoftPageBreak", True),
        ("Redline", True),
        ("ReferenceMark", False),
        ("Frame", False),
    ],
)
def test_drop_leftover_paragraph_ignores_markers_but_keeps_real_objects(portion_type, should_drop):
    from plugin.writer.html_import import _drop_leftover_paragraph

    portion = MagicMock()
    portion.getPropertyValue.return_value = portion_type
    para = MagicMock()
    para_enum = MagicMock()
    para_enum.hasMoreElements.side_effect = [True, False]
    para_enum.nextElement.return_value = portion
    para.createEnumeration.return_value = para_enum

    leftover_enum = MagicMock()
    leftover_enum.hasMoreElements.side_effect = [True, False]
    leftover_enum.nextElement.return_value = para

    leftover = MagicMock()
    leftover.getString.side_effect = ["", "\n"]
    leftover.createEnumeration.return_value = leftover_enum
    leftover.goLeft.return_value = True

    _drop_leftover_paragraph(leftover, merge_forward_after_table=False)
    if should_drop:
        leftover.setString.assert_called_once_with("")
    else:
        leftover.setString.assert_not_called()




@pytest.mark.parametrize(("counts", "expected_added"), [([2, 2], 0), ([2, 3], 1)])
def test_insert_mixed_or_plain_html_reports_tables_added(counts, expected_added):
    from plugin.writer import html_import

    model = MagicMock()
    model.getTextTables.return_value.getCount.side_effect = counts
    cursor = MagicMock()
    with (
        patch.object(html_import, "insert_html_fragment_at_cursor"),
        patch.object(html_import, "_drop_empty_paragraph_before_table"),
        patch.object(html_import, "_finish_html_import"),
    ):
        rep = html_import._insert_mixed_or_plain_html(
            model, MagicMock(), cursor, "<table><tr><td>x</td></tr></table>", apply_styles=False
        )
    assert rep.tables_added == expected_added


def test_raise_if_no_table_added_and_table_count_disposed():
    from plugin.framework.errors import DocumentDisposedError, ToolExecutionError
    from plugin.writer import html_import

    html_import.raise_if_no_table_added(None)
    html_import.raise_if_no_table_added(1)
    with pytest.raises(ToolExecutionError) as exc_info:
        html_import.raise_if_no_table_added(0)
    assert exc_info.value.code == "TABLE_INSERT_FAILED"

    model = MagicMock()
    model.getTextTables.side_effect = DisposedException("gone")
    with pytest.raises(DocumentDisposedError):
        html_import._table_count(model)


def test_insert_content_at_position_selection_none_end_refuses():
    from plugin.framework.errors import ToolExecutionError
    from plugin.writer import html_import

    model = MagicMock()
    rng = MagicMock()
    rng_text = rng.getText.return_value
    rng_text.createTextCursorByRange.side_effect = [MagicMock(), None]

    with patch.object(html_import, "insert_html_fragment_at_cursor") as ins:
        with pytest.raises(ToolExecutionError) as exc_info:
            html_import.insert_content_at_position(model, MagicMock(), "<p>x</p>", "selection", selection=rng)
    assert exc_info.value.code == "SELECTION_SPANS_TABLE"
    ins.assert_not_called()


@pytest.mark.parametrize("recording", [False, True])
def test_replace_whole_paragraphs_works_without_styles_module(recording):
    import sys
    from plugin.writer import html_import, record_changes

    model = MagicMock()
    rng = MagicMock()
    text_obj = rng.getText.return_value
    cursor = MagicMock()
    cursor.goLeft.return_value = False
    second = MagicMock()
    second.goRight.return_value = False
    text_obj.createTextCursorByRange.side_effect = lambda r: second if r is rng.getEnd.return_value else cursor
    cursor.getPropertySetInfo.return_value = None
    second.getPropertySetInfo.return_value = None

    with (
        patch.dict(sys.modules, {"plugin.writer.styles": None}),
        patch.object(record_changes, "is_recording_changes", return_value=recording),
        patch.object(record_changes, "record_changes", return_value=MagicMock()),
        patch.object(record_changes, "redline_spans", return_value=[]),
        patch.object(html_import, "_import_and_drop_leftover", return_value=MagicMock()) as imp,
    ):
        html_import._replace_whole_paragraphs(
            model, MagicMock(), rng, "<p>new</p>", apply_styles=True, hosts=(None,)
        )

    imp.assert_called_once()


def test_insert_inline_at_cursor_plain_decodes_complete_entities():
    from plugin.writer import html_import

    model = MagicMock()
    cursor = MagicMock()
    text = cursor.getText.return_value
    text.getString.return_value = ""
    html_import.insert_inline_at_cursor(model, MagicMock(), cursor, "R&#36;5 &sect 2o &lt;b&gt;")
    text.insertString.assert_called_once_with(cursor, "R$5 &sect 2o <b>", False)


def test_insert_mixed_html_and_math_decodes_tex_entities():
    import re as _re
    from plugin.writer import field_restore, html_import
    from plugin.writer.math.html_math_segment import MathSegment
    from plugin.writer.math.math_mml_convert import MathConversionResult

    model = MagicMock()
    cursor = MagicMock()
    token_re = _re.compile(r"\[\[WA-MATH:([a-zA-Z0-9]+):(\d+)\]\]")
    hits = [(cursor, token_re.match("[[WA-MATH:n1:0]]"))]
    with (
        patch.object(field_restore, "find_tokens", return_value=hits),
        patch.object(html_import, "convert_latex_to_starmath", return_value=MathConversionResult(ok=True, starmath="a < b", error_message=None)) as conv,
        patch.object(html_import, "insert_writer_math_formula"),
    ):
        html_import._place_formulas(model, MagicMock(), MagicMock(), [MathSegment("tex", "a &lt; b", False)], "n1")
    assert conv.call_args.args[1] == "a < b"


def test_insert_mixed_html_and_math_failed_tex_fallback_decodes_entities():
    import re as _re
    from plugin.writer import field_restore, html_import
    from plugin.writer.math.html_math_segment import MathSegment
    from plugin.writer.math.math_mml_convert import MathConversionResult

    model = MagicMock()
    cursor = MagicMock()
    token_re = _re.compile(r"\[\[WA-MATH:([a-zA-Z0-9]+):(\d+)\]\]")
    hits = [(cursor, token_re.match("[[WA-MATH:n1:0]]"))]
    with (
        patch.object(field_restore, "find_tokens", return_value=hits),
        patch.object(
            html_import,
            "convert_latex_to_starmath",
            return_value=MathConversionResult(ok=False, starmath="", error_message="bad"),
        ),
    ):
        attempts = html_import._place_formulas(
            model, MagicMock(), MagicMock(), [MathSegment("tex", r"\badcmd{a} &lt; b", False)], "n1"
        )
    cursor.getText.return_value.insertString.assert_called_once_with(
        cursor, r"[Math import failed] \badcmd{a} < b", False
    )
    assert attempts[0]["snippet"] == r"\badcmd{a} < b"


def test_insert_content_at_position_non_text_selection_raises_coded_error():
    from plugin.framework.errors import ToolExecutionError
    from plugin.writer import html_import

    model = MagicMock()
    rng = MagicMock()
    rng.getText.side_effect = RuntimeError("no text selection")

    with patch.object(html_import, "insert_html_fragment_at_cursor") as ins:
        with pytest.raises(ToolExecutionError) as exc_info:
            html_import.insert_content_at_position(model, MagicMock(), "<p>x</p>", "selection", selection=rng)
    assert exc_info.value.code == "SELECTION_NOT_TEXT"
    ins.assert_not_called()


def test_raise_if_protected_sections_lists_names():
    from plugin.framework.errors import ToolExecutionError
    from plugin.writer import html_import

    def _make_section(*, protected: bool, doc_index: Any = None, impl_chain: str | list[str] = "SwXBodyText"):
        chain = [impl_chain] if isinstance(impl_chain, str) else list(impl_chain)
        sec = MagicMock()
        sec.getPropertyValue.side_effect = lambda prop: {
            "IsProtected": protected,
            "DocumentIndex": doc_index,
        }[prop]
        node: Any = None
        for name in reversed(chain):
            cur = MagicMock()
            cur.getImplementationName.return_value = name
            cur.getPropertyValue.side_effect = lambda prop, parent=node: parent if prop == "ParentText" else None
            node = cur
        sec.getAnchor.return_value.getText.return_value = node
        return sec

    sections = {
        "IndexSec": _make_section(protected=True, doc_index=MagicMock()),
        "HeaderSec": _make_section(protected=True, impl_chain="SwXHeadFootText"),
        "HeaderCellSec": _make_section(protected=True, impl_chain=["SwXCell", "SwXHeadFootText"]),
        "HeaderFrameSec": _make_section(protected=True, impl_chain=["SwXTextFrame", "SwXHeadFootText"]),
        "UnprotSec": _make_section(protected=False),
        "BodyProtA": _make_section(protected=True),
        "BodyProtB": _make_section(protected=True),
        "BodyCellProt": _make_section(protected=True, impl_chain=["SwXCell", "SwXBodyText"]),
        "PageFrameProt": _make_section(protected=True, impl_chain=["SwXTextFrame"]),
    }
    model = MagicMock()
    model.getTextSections.return_value.getElementNames.return_value = list(sections.keys())
    model.getTextSections.return_value.getByName.side_effect = sections.__getitem__

    with pytest.raises(ToolExecutionError) as exc_info:
        html_import.raise_if_protected_sections(model)
    assert exc_info.value.code == "PROTECTED_SECTION"
    msg = str(exc_info.value)
    assert "'BodyProtA'" in msg
    assert "'BodyProtB'" in msg
    assert "'BodyCellProt'" in msg
    assert "'PageFrameProt'" in msg
    assert "IndexSec" not in msg
    assert "HeaderSec" not in msg
    assert "HeaderCellSec" not in msg
    assert "HeaderFrameSec" not in msg
    assert "UnprotSec" not in msg


def test_insert_html_fragment_at_cursor_errors():
    from plugin.framework.errors import DocumentDisposedError, ToolExecutionError
    from plugin.writer import html_import

    cursor = MagicMock()
    cursor.insertDocumentFromURL.side_effect = RuntimeError("cannot insert file inside content controls")
    with pytest.raises(ToolExecutionError) as exc_info:
        html_import.insert_html_fragment_at_cursor(cursor, "<b>x</b>")
    assert exc_info.value.code == "MARKUP_IN_CONTROL"

    cursor.insertDocumentFromURL.side_effect = RuntimeError("broken html")
    with pytest.raises(ToolExecutionError) as exc_info:
        html_import.insert_html_fragment_at_cursor(cursor, "<b>x</b>")
    assert exc_info.value.code == "HTML_IMPORT_FAILED"

    class _DisposedError(Exception):
        pass

    _DisposedError.__name__ = "DisposedException"
    cursor.insertDocumentFromURL.side_effect = _DisposedError("gone")
    with pytest.raises(DocumentDisposedError):
        html_import.insert_html_fragment_at_cursor(cursor, "<b>x</b>")


def test_replace_single_range_in_cell_preserves_markup_in_control():
    from plugin.framework.errors import ToolExecutionError
    from plugin.writer import html_import

    model = MagicMock()
    text_obj = MagicMock()
    start_cursor = MagicMock()
    start_cursor.getPropertyValue.return_value = MagicMock()  # TextTable is not None -> in_table_cell
    text_obj.createTextCursorByRange.return_value = start_cursor

    text_range = MagicMock()
    text_range.getText.return_value = text_obj
    text_range.getString.return_value = "old"

    with (
        patch("plugin.writer.html_import.image_placeholders.keep_placeholder_images") as keep_imgs,
        patch("plugin.writer.html_import.raise_if_range_hosts_nested_table"),
        patch("plugin.writer.html_import._range_covers_whole_paragraphs", return_value=False),
        patch("plugin.writer.html_import._lo_style_for_replaced_range", return_value=(False, None)),
        patch(
            "plugin.writer.html_import._insert_mixed_or_plain_html",
            side_effect=ToolExecutionError("cannot insert inside control", code="MARKUP_IN_CONTROL"),
        ),
    ):
        keep_imgs.return_value.__enter__.return_value = "<p>block</p>"
        with pytest.raises(ToolExecutionError) as exc_info:
            html_import.replace_single_range_with_content(model, text_range, "<p>block</p>", MagicMock())
    assert exc_info.value.code == "MARKUP_IN_CONTROL"


def test_split_nested_links_handles_inner_links_and_leaves_malformed_or_bookmarks():
    from plugin.writer.html_import import _split_nested_links

    one = '<p><a href="https://outer">before <a href="https://inner"><img src="x"/></a> after</a></p>'
    assert _split_nested_links(one) == (
        '<p><a href="https://outer">before </a><a href="https://inner"><img src="x"/></a><a href="https://outer"> after</a></p>'
    )

    two = '<p><a href="https://o">a <a href="https://i1">1</a> b <a href="https://i2">2</a> c</a></p>'
    assert _split_nested_links(two) == (
        '<p><a href="https://o">a </a><a href="https://i1">1</a><a href="https://o"> b </a>'
        '<a href="https://i2">2</a><a href="https://o"> c</a></p>'
    )

    unclosed = '<p><a href="https://o">before <a href="https://i">in</a> after</p>'
    assert _split_nested_links(unclosed) == unclosed

    bookmark = '<p><a name="bm">before <a href="https://i">in</a> after</a></p>'
    assert _split_nested_links(bookmark) == bookmark

    self_closed = '<p><a name="bm"/><a href="https://o">ok</a></p>'
    assert _split_nested_links(self_closed) == self_closed

    self_closed_inside = '<p><a href="https://o">a <a name="bm"/> b</a></p>'
    assert _split_nested_links(self_closed_inside) == self_closed_inside

    with_id = '<p><a href="https://o" id="x" name="n">before <a href="https://i">in</a> after</a></p>'
    assert _split_nested_links(with_id) == (
        '<p><a href="https://o" id="x" name="n">before </a><a href="https://i">in</a>'
        '<a href="https://o"> after</a></p>'
    )

    unquoted_slash = '<p><a href=https://o/>before <a href="https://i">in</a> after</a></p>'
    assert _split_nested_links(unquoted_slash) == (
        '<p><a href=https://o/>before </a><a href="https://i">in</a><a href=https://o/> after</a></p>'
    )

    non_anchor = '<p><a-b>before <a href="https://i">in</a> after</a-b></p>'
    assert _split_nested_links(non_anchor) == non_anchor

    quoted_id_text = '<p><a href="o" title="see id=5">a <a href="i">b</a> c</a></p>'
    assert _split_nested_links(quoted_id_text) == (
        '<p><a href="o" title="see id=5">a </a><a href="i">b</a><a href="o" title="see id=5"> c</a></p>'
    )


def test_deletion_shape_skips_redline_scan_when_no_break_eligible():
    from plugin.writer import html_import, record_changes

    model = MagicMock()
    text_obj = MagicMock()
    rng = MagicMock()
    prev_cur = MagicMock()
    prev_cur.goLeft.return_value = False
    follow_cur = MagicMock()
    follow_cur.goRight.return_value = False
    text_obj.createTextCursorByRange.side_effect = [prev_cur, follow_cur]

    with (
        patch.object(record_changes, "has_redline_covering") as covering,
        patch.object(record_changes, "has_redline_overlapping") as overlapping,
    ):
        shape, doomed = html_import._deletion_shape(model, text_obj, rng)

    assert shape == "text"
    assert doomed is rng
    covering.assert_not_called()
    overlapping.assert_not_called()
    model.getRedlines.assert_not_called()


def test_append_locked_matches_note():
    from plugin.writer.html_import import EditLock, append_locked_matches_note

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


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Text \xa0two spaces.", [5]),
        ("Text \xa0 three spaces.", [5]),
        ("Text \xa0 \xa0four spaces.", [5, 7]),
        ("\xa0Leading one.", [0]),
        ("\xa0 Leading two.", [0]),
        ("\xa0 \xa0Leading three.", [0, 2]),
        ("Trailing \xa0", [9]),
        ("Section 4.\xa0 The", []),
        ("Item\xa0 \xa0 \xa0 \xa0 next", []),
        ("Keep\xa0nbsp here", []),
        ("100\xa0km and\xa0more", []),
        ("Normal text.", []),
        ("", []),
    ],
)
def test_nbsp_space_offsets(text, expected):
    from plugin.writer.html_import import nbsp_space_offsets

    assert nbsp_space_offsets(text) == expected


@pytest.mark.parametrize(
    ("text", "prev_char", "expected"),
    [
        ("Text \xa0two spaces.", "", "Text  two spaces."),
        ("Text \xa0two spaces.", ".", "Text  two spaces."),
        ("\xa0Leading one.", "", " Leading one."),
        ("\xa0Mid nbsp.", ".", "\xa0Mid nbsp."),
        ("\xa0After space.", " ", " After space."),
        ("\xa0After nbsp.", "\xa0", "\xa0After nbsp."),
        ("Keep\xa0nbsp\n\xa0Second line.", ".", "Keep\xa0nbsp\n Second line."),
        ("Section 4.\xa0 The", "", "Section 4.\xa0 The"),
        ("Trailing \xa0", "x", "Trailing  "),
    ],
)
def test_normalize_nbsp_text(text, prev_char, expected):
    from plugin.writer.html_import import normalize_nbsp_text

    assert normalize_nbsp_text(text, prev_char=prev_char) == expected


@pytest.mark.parametrize(
    ("old_text", "new_text", "prev_char", "expected"),
    [
        ("\xa0\xa0By: Alice", "\xa0\xa0By: Bob", "", "\xa0\xa0By: Bob"),
        ("\xa0\n\xa0\xa0By: Alice\n\xa0", "\xa0\n\xa0\xa0By: Bob\n\xa0", "", "\xa0\n\xa0\xa0By: Bob\n\xa0"),
        (
            "Alpha old\n\xa0\xa0By: Firm\nBeta old",
            "Alpha new\n\xa0\xa0By: Firm\nBeta new",
            "",
            "Alpha new\n\xa0\xa0By: Firm\nBeta new",
        ),
        ("Text  two spaces.", "Text \xa0two spaces.", "", "Text  two spaces."),
        (
            "\xa0\xa0By: Alice  end",
            "\xa0\xa0By: Bob \xa0end",
            "",
            "\xa0\xa0By: Bob  end",
        ),
        ("old", "new \xa0spaces and\xa0nbsp", ".", "new  spaces and\xa0nbsp"),
    ],
)
def test_normalize_replaced_nbsp_preserves_existing_doc_nbsp(old_text, new_text, prev_char, expected):
    from plugin.writer.html_import import normalize_replaced_nbsp

    assert normalize_replaced_nbsp(old_text, new_text, prev_char=prev_char) == expected


def test_html_to_plain_text_strips_export_list_labels():
    from plugin.writer.apply_document_content import ApplyDocumentContent
    from plugin.writer.html_import import html_to_plain_text

    exported = (
        '<ol><li><p class="P1" style="margin-left:0cm;">'
        '<span class="ListLabel_20_1" style="display:block;float:left;min-width:0.635cm;">(a)</span>'
        'First clause<span class="odfLiEnd"/>\xa0</p></li>'
        '<li><p class="P1" style="margin-left:0cm;">'
        '<span class="ListLabel_20_1" style="display:block;float:left;min-width:0.635cm;">(b)</span>'
        'Second clause<span class="odfLiEnd"/>\xa0</p></li></ol>'
    )
    assert html_to_plain_text(exported) == "First clause\nSecond clause"
    assert ApplyDocumentContent._replacement_plain(exported) == "First clause\nSecond clause"


def test_plain_text_if_markup_strips_export_annotation_spans():
    from plugin.writer.html_import import plain_text_if_markup

    exported = (
        '<p data-lo-style="Standard">The Buyer shall'
        '<span title="annotation" class="annotation_style_by_filter">'
        '<br/>[ANNOTATION:<br/><span title="dc:creator">BY \'Ana\'</span>'
        '<br/><span>NOTE: \'Check amount.\'</span>]</span>'
        ' pay the Price.</p>'
    )
    assert plain_text_if_markup(exported) == "The Buyer shall pay the Price."


def test_plain_text_if_markup_annotation_only_keeps_newlines_and_edges():
    from plugin.writer.html_import import plain_text_if_markup

    assert plain_text_if_markup('A\n<span title="annotation">note</span>B') == "A\nB"
    assert plain_text_if_markup('The Buyer shall <span title="annotation">x</span>') == "The Buyer shall "


def test_plain_text_if_markup_ignores_data_title_annotation():
    from plugin.writer.html_import import plain_text_if_markup

    assert plain_text_if_markup('<p>A<span data-title="annotation">B</span>C</p>') == "ABC"
    assert plain_text_if_markup('<p>A<span class="c" title="annotation">B</span>C</p>') == "AC"


def test_insert_inline_at_cursor_plain_text_normalizes_echoed_nbsp():
    from plugin.writer.html_import import insert_inline_at_cursor

    model = MagicMock()
    ctx = MagicMock()
    cursor = MagicMock()
    text = MagicMock()
    cursor.getText.return_value = text
    probe_cur = MagicMock()
    probe_cur.isStartOfParagraph.return_value = False
    probe_cur.goLeft.return_value = True
    probe_cur.getString.return_value = "."
    text.createTextCursorByRange.return_value = probe_cur

    insert_inline_at_cursor(model, ctx, cursor, "\xa0Keep nbsp and \xa0two spaces")
    text.insertString.assert_called_once_with(cursor, "\xa0Keep nbsp and  two spaces", False)


def test_pending_change_authors_holds_redlines_until_scan_ends():
    from plugin.writer.html_import import pending_change_authors
    from tests.writer.doc_builders import streaming_redlines_probe

    redlines, released, seen_released_during_scan = streaming_redlines_probe()
    model = MagicMock()
    model.getRedlines.return_value = redlines
    assert pending_change_authors(model) == []
    assert seen_released_during_scan == [False]
    assert released == [True]


def test_insert_content_at_position_refuses_when_undo_locked():
    from plugin.doc.compound_undo import undo_unavailable_message
    from plugin.framework.errors import ToolExecutionError
    from plugin.writer.html_import import insert_content_at_position

    model = MagicMock()
    model.getUndoManager().isLocked.return_value = True

    with patch("plugin.writer.html_import._insert_at_end") as mock_end:
        with pytest.raises(ToolExecutionError) as exc_info:
            insert_content_at_position(model, MagicMock(), "<p>hello</p>", "end")

    assert exc_info.value.code == "UNDO_UNAVAILABLE"
    assert str(exc_info.value) == undo_unavailable_message("this insert")
    mock_end.assert_not_called()


def test_dispose_bookmarks_propagates_disposed_exception():
    from plugin.writer.html_import import _dispose_bookmarks

    model = MagicMock()
    model.getBookmarks().hasByName.return_value = True
    model.getBookmarks().getByName.return_value.dispose.side_effect = DisposedException("gone")

    with pytest.raises(DisposedException):
        _dispose_bookmarks(model, ["X"])


def test_capture_and_clear_stamped_style_attrs_clears_only_differing_style_stamps():
    from plugin.writer.html_import import _capture_absorb_style_stamp, _clear_stamped_style_attrs

    class _State:
        def __init__(self, value: str) -> None:
            self.value = value

    class _Info:
        def __init__(self, names: set[str]) -> None:
            self._names = names

        def hasPropertyByName(self, prop: str) -> bool:
            return prop in self._names

    class _Style:
        def __init__(self, name: str, values: dict[str, Any], direct: set[str], parent: str = "", follow: str = "") -> None:
            self.name = name
            self._values = values
            self._direct = direct
            self._parent = parent
            self._follow = follow or name

        def getPropertySetInfo(self) -> _Info:
            return _Info(set(self._values))

        def getPropertyValue(self, prop: str) -> Any:
            if prop == "FollowStyle":
                return self._follow
            return self._values.get(prop)

        def getPropertyValues(self, props: Sequence[str]) -> tuple[Any, ...]:
            return tuple(self.getPropertyValue(p) for p in props)

        def getPropertyState(self, prop: str) -> _State:
            return _State("DIRECT_VALUE" if prop in self._direct else "DEFAULT_VALUE")

        def getPropertyStates(self, props: Sequence[str]) -> tuple[_State, ...]:
            return tuple(self.getPropertyState(p) for p in props)

        def getParentStyle(self) -> str:
            return self._parent

    class _Fam:
        def __init__(self, styles: dict[str, _Style]) -> None:
            self._styles = styles

        def getElementNames(self) -> tuple[str, ...]:
            return tuple(self._styles.keys())

        def getByName(self, name: str) -> _Style:
            return self._styles[name]

    base_vals: dict[str, Any] = {
        "CharHeight": 12.0,
        "CharHeightAsian": 12.0,
        "CharHeightComplex": 12.0,
        "CharPosture": "NONE",
        "CharPostureAsian": "NONE",
        "CharPostureComplex": "NONE",
        "CharColor": -1,
        "CharWeight": 100.0,
        "CharWeightAsian": 100.0,
        "CharWeightComplex": 100.0,
        "CharFontName": "Serif",
        "CharFontNameAsian": "Serif",
        "CharFontNameComplex": "Serif",
        "ParaAdjust": 0,
        "ParaTabStops": (),
        "ParaWidows": 2,
        "ParaOrphans": 2,
        "ParaKeepTogether": False,
        "ParaSplit": True,
        "ParaIsHyphenation": False,
        "ParaContextMargin": False,
    }
    lead = _Style(
        "Big Lead",
        {
            **base_vals,
            "CharHeight": 20.0,
            "CharPosture": "ITALIC",
            "CharColor": 0x336699,
            "ParaAdjust": 3,
            "ParaTabStops": ((3000, "LEFT"),),
            "ParaWidows": 4,
            "ParaOrphans": 3,
            "ParaKeepTogether": True,
            "ParaSplit": False,
            "ParaIsHyphenation": True,
            "ParaContextMargin": True,
        },
        {
            "CharHeight",
            "CharPosture",
            "CharColor",
            "ParaAdjust",
            "ParaTabStops",
            "ParaWidows",
            "ParaOrphans",
            "ParaKeepTogether",
            "ParaSplit",
            "ParaIsHyphenation",
            "ParaContextMargin",
        },
        parent="Standard",
        follow="Big Lead",
    )
    body = _Style("Text body", base_vals, set(), parent="Standard")
    std = _Style("Standard", base_vals, set())
    fam = _Fam({"Big Lead": lead, "Text body": body, "Standard": std})

    model = MagicMock()
    model.getPropertyValue.return_value = False
    model.getStyleFamilies.return_value.getByName.return_value = fam

    # Cursor has ParaStyleName="Big Lead" and a direct CharColor override (must not be captured).
    cursor = MagicMock()
    cursor.getPropertyValue.return_value = "Big Lead"
    cursor.isEndOfParagraph.return_value = True
    cursor.getPropertySetInfo.return_value = _Info(set(base_vals))
    cursor.getPropertyStates.side_effect = lambda names: tuple(
        _State("DIRECT_VALUE" if n == "CharColor" else "DEFAULT_VALUE") for n in names
    )

    source_style, stamped = _capture_absorb_style_stamp(model, cursor)
    assert source_style == "Big Lead"
    assert stamped == {
        "CharHeight": 20.0,
        "CharPosture": "ITALIC",
        "ParaAdjust": 3,
        "ParaTabStops": ((3000, "LEFT"),),
        "ParaWidows": 4,
        "ParaOrphans": 3,
        "ParaKeepTogether": True,
        "ParaSplit": False,
        "ParaIsHyphenation": True,
        "ParaContextMargin": True,
    }

    # Paragraph 1 has style "Big Lead" (same as source_style -> skipped without enumeration).
    # Paragraph 2 has style "Text body" with stamped CharHeight=20.0, ParaAdjust=3, ParaTabStops,
    # ParaWidows, ParaOrphans, ParaKeepTogether, ParaSplit, ParaIsHyphenation, ParaContextMargin,
    # plus an explicit CharPosture="OBLIQUE" (different from stamped "ITALIC") that must stay untouched.
    reset_props: list[str] = []

    class _Para:
        def __init__(self, vals: dict[str, Any], direct: set[str]) -> None:
            self._vals = vals
            self._direct = direct

        def getPropertySetInfo(self) -> _Info:
            return _Info(set(self._vals))

        def getPropertyValue(self, prop: str) -> Any:
            return self._vals.get(prop)

        def getPropertyValues(self, props: Sequence[str]) -> tuple[Any, ...]:
            return tuple(self.getPropertyValue(p) for p in props)

        def getPropertyState(self, prop: str) -> _State:
            return _State("DIRECT_VALUE" if prop in self._direct else "DEFAULT_VALUE")

        def getPropertyStates(self, props: Sequence[str]) -> tuple[_State, ...]:
            return tuple(self.getPropertyState(p) for p in props)

        def setPropertiesToDefault(self, names: tuple[str, ...]) -> None:
            reset_props.extend(names)

    para_body = _Para(
        {
            **base_vals,
            "CharHeight": 20.0,
            "CharPosture": "OBLIQUE",
            "ParaAdjust": 3,
            "ParaTabStops": ((3000, "LEFT"),),
            "ParaWidows": 4,
            "ParaOrphans": 3,
            "ParaKeepTogether": True,
            "ParaSplit": False,
            "ParaIsHyphenation": True,
            "ParaContextMargin": True,
        },
        {
            "CharHeight",
            "CharPosture",
            "ParaAdjust",
            "ParaTabStops",
            "ParaWidows",
            "ParaOrphans",
            "ParaKeepTogether",
            "ParaSplit",
            "ParaIsHyphenation",
            "ParaContextMargin",
        },
    )
    walk_cur = MagicMock()
    walk_cur.getPropertyValue.side_effect = ["Big Lead", "Text body"]
    walk_cur.gotoNextParagraph.side_effect = [True, False]
    para_cur = MagicMock()
    para_cur.createEnumeration.return_value = FakeUnoEnum([para_body])
    text_obj = MagicMock()
    text_obj.createTextCursorByRange.side_effect = [walk_cur, para_cur]

    _clear_stamped_style_attrs(model, text_obj, MagicMock(), None, source_style, stamped)
    assert set(reset_props) == {
        "CharHeight",
        "ParaAdjust",
        "ParaTabStops",
        "ParaWidows",
        "ParaOrphans",
        "ParaKeepTogether",
        "ParaSplit",
        "ParaIsHyphenation",
        "ParaContextMargin",
    }
    assert text_obj.createTextCursorByRange.call_count == 2


def test_clear_stamped_style_attrs_restores_direct_sibling_margin():
    from plugin.writer.html_import import _clear_stamped_style_attrs

    class _State:
        def __init__(self, value: str) -> None:
            self.value = value

    class _Info:
        def __init__(self, names: set[str]) -> None:
            self._names = names

        def hasPropertyByName(self, prop: str) -> bool:
            return prop in self._names

    class _Style:
        def __init__(self, values: dict[str, Any]) -> None:
            self._values = values

        def getPropertyValue(self, prop: str) -> Any:
            return self._values.get(prop)

        def getPropertyValues(self, props: Sequence[str]) -> tuple[Any, ...]:
            return tuple(self.getPropertyValue(p) for p in props)

    class _Fam:
        def __init__(self, styles: dict[str, _Style]) -> None:
            self._styles = styles

        def getElementNames(self) -> tuple[str, ...]:
            return tuple(self._styles.keys())

        def getByName(self, name: str) -> _Style:
            return self._styles[name]

    reset_props: list[str] = []
    set_calls: list[tuple[str, Any]] = []

    class _Para:
        def __init__(self, vals: dict[str, Any], direct: set[str]) -> None:
            self._vals = vals
            self._direct = direct

        def getPropertySetInfo(self) -> _Info:
            return _Info(set(self._vals))

        def getPropertyValue(self, prop: str) -> Any:
            return self._vals.get(prop)

        def getPropertyValues(self, props: Sequence[str]) -> tuple[Any, ...]:
            return tuple(self.getPropertyValue(p) for p in props)

        def getPropertyState(self, prop: str) -> _State:
            return _State("DIRECT_VALUE" if prop in self._direct else "DEFAULT_VALUE")

        def getPropertyStates(self, props: Sequence[str]) -> tuple[_State, ...]:
            return tuple(self.getPropertyState(p) for p in props)

        def setPropertiesToDefault(self, names: tuple[str, ...]) -> None:
            reset_props.extend(names)

        def setPropertyValue(self, prop: str, value: Any) -> None:
            set_calls.append((prop, value))

    h1 = _Style({"ParaTopMargin": 423, "ParaBottomMargin": 212})
    fam = _Fam({"Heading 1": h1})
    model = MagicMock()
    model.getPropertyValue.return_value = False
    model.getStyleFamilies.return_value.getByName.return_value = fam

    para = _Para(
        {"ParaTopMargin": 0, "ParaBottomMargin": 900},
        {"ParaTopMargin", "ParaBottomMargin"},
    )
    walk_cur = MagicMock()
    walk_cur.getPropertyValue.side_effect = ["Heading 1"]
    walk_cur.gotoNextParagraph.side_effect = [False]
    para_cur = MagicMock()
    para_cur.createEnumeration.return_value = FakeUnoEnum([para])
    text_obj = MagicMock()
    text_obj.createTextCursorByRange.side_effect = [walk_cur, para_cur]

    _clear_stamped_style_attrs(
        model,
        text_obj,
        MagicMock(),
        None,
        "Text body",
        {"ParaTopMargin": 0, "ParaBottomMargin": 247},
    )
    assert reset_props == ["ParaTopMargin"]
    assert set_calls == [("ParaBottomMargin", 900)]


def test_drop_leftover_paragraph_joins_at_char_frame_but_keeps_as_char_frame():
    from types import SimpleNamespace
    from plugin.writer.html_import import _drop_leftover_paragraph, non_text_portion_type
    from tests.testing_utils import FakeUnoEnum

    def _make_para(anchor_value):
        obj = MagicMock()
        obj.getPropertyValue.side_effect = lambda p: SimpleNamespace(value=anchor_value) if p == "AnchorType" else None
        portion = MagicMock()
        portion.getPropertyValue.side_effect = lambda p: "Frame" if p == "TextPortionType" else None
        portion.createContentEnumeration.side_effect = lambda _svc: FakeUnoEnum([obj])
        para = MagicMock()
        para.createEnumeration.side_effect = lambda: FakeUnoEnum([portion])
        return para

    at_char_para = _make_para("AT_CHARACTER")
    as_char_para = _make_para("AS_CHARACTER")

    assert non_text_portion_type(at_char_para, ignore_markers=True, ignore_at_char_frames=True) is None
    assert non_text_portion_type(at_char_para, ignore_markers=True, ignore_at_char_frames=False) == "Frame"
    assert non_text_portion_type(as_char_para, ignore_markers=True, ignore_at_char_frames=True) == "Frame"

    # _drop_leftover_paragraph joins backward for AT_CHARACTER, and returns early for AS_CHARACTER.
    for para, expect_join in ((at_char_para, True), (as_char_para, False)):
        leftover = MagicMock()
        leftover.isStartOfParagraph.return_value = True
        leftover.getString.side_effect = ["", "\n"]
        leftover.goLeft.return_value = True
        leftover.createEnumeration.side_effect = lambda: FakeUnoEnum([para])
        _drop_leftover_paragraph(leftover, merge_forward_after_table=False)
        if expect_join:
            leftover.setString.assert_called_once_with("")
        else:
            leftover.setString.assert_not_called()


def test_raise_if_import_tokens_left_catches_surviving_placeholder_token():
    from plugin.framework.errors import ToolExecutionError
    from plugin.writer import html_import

    nonce = "abc12345"

    bad_text = MagicMock()
    bad_text.getString.return_value = f"x [[WA-TAB:{nonce}]] y"
    bad_text.createEnumeration.side_effect = RuntimeError("enum broken")
    with pytest.raises(ToolExecutionError, match=rf"WA-TAB:{nonce}"):
        html_import._raise_if_import_tokens_left(bad_text, nonce, model=None)

    unreadable = MagicMock()
    unreadable.getString.side_effect = RuntimeError("unreadable")
    with pytest.raises(ToolExecutionError):
        html_import._raise_if_import_tokens_left(unreadable, nonce, model=None)

    clean = MagicMock()
    clean.getString.return_value = "clean"
    html_import._raise_if_import_tokens_left(clean, nonce, model=None)


def test_insert_raw_inline_html_prefixes_body():
    from plugin.writer.html_import import _insert_raw_inline_html

    model = MagicMock()
    text = MagicMock()
    text.compareRegionStarts.return_value = 1
    cursor = MagicMock()

    with patch("plugin.writer.html_import.insert_html_fragment_at_cursor") as mock_insert:
        _insert_raw_inline_html(model, text, cursor, "<mark>quick</mark>")

    mock_insert.assert_called_once_with(cursor, "<body><mark>quick</mark>", wrap=False)


def _fake_enum(items):
    it = iter(items)
    buf = []

    class _Enum:
        def hasMoreElements(self):
            if buf:
                return True
            try:
                buf.append(next(it))
                return True
            except StopIteration:
                return False

        def nextElement(self):
            return buf.pop(0) if buf else next(it)

    return _Enum()


def _fake_portion(kind: str, text: str = "", **props):
    p = MagicMock()
    p.getString.return_value = text
    p.getPropertyValue.side_effect = lambda k: kind if k == "TextPortionType" else props.get(k)
    if "contents" in props:
        p.createContentEnumeration.side_effect = lambda _svc: _fake_enum(props["contents"])
    else:
        p.createContentEnumeration.side_effect = lambda _svc: _fake_enum([])
    return p


def _fake_frame_obj(service: str, name: str, *, clsid: str = ""):
    obj = MagicMock()
    obj.getName.return_value = name
    obj.supportsService.side_effect = lambda s: s == service
    obj.CLSID = clsid
    return obj


def _fake_para(portions, anchored=()):
    para = MagicMock()
    para.supportsService.side_effect = lambda s: s == "com.sun.star.text.Paragraph"
    para.createEnumeration.side_effect = lambda: _fake_enum(portions)
    para.createContentEnumeration.side_effect = lambda _svc: _fake_enum(anchored)
    return para


def _fake_range_for_paras(paras, *, collapsed: bool = False):
    text = MagicMock()
    text.compareRegionStarts.return_value = 0 if collapsed else 1
    rng = MagicMock()
    rng.getText.return_value = text
    cur = MagicMock()
    cur.createEnumeration.side_effect = lambda: _fake_enum(paras)
    text.createTextCursorByRange.return_value = cur
    return rng


def test_inventory_range_objects_classifies_all_inline_and_anchored_objects():
    from plugin.writer import html_import

    ann_field = MagicMock()
    ann_field.getPropertyValue.side_effect = lambda k: "Alice" if k == "Author" else ""
    bm_user = MagicMock()
    bm_user.getName.return_value = "_Ref100"
    bm_mcp = MagicMock()
    bm_mcp.getName.return_value = "_mcp_abc123"
    fn = MagicMock()
    fn.supportsService.return_value = False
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
            _fake_portion("Text", "Alpha "),
            _fake_portion("Annotation", "", TextField=ann_field),
            _fake_portion("Bookmark", "", Bookmark=bm_user),
            _fake_portion("Bookmark", "", Bookmark=bm_mcp),
            _fake_portion("Bookmark", "", Bookmark=bm_goback, IsCollapsed=True),
            _fake_portion("Bookmark", "", Bookmark=bm_xref_head),
            _fake_portion("Footnote", "1", Footnote=fn),
            _fake_portion("TextField", "1", TextField=page_field),
            _fake_portion("TextField", "Clause 4", TextField=xref_field),
            _fake_portion("ContentControl", ""),
            _fake_portion("TextFieldStart", ""),
            _fake_portion("Frame", "", contents=[frame_obj, chart_obj, pic_obj]),
        ],
        anchored=[at_para_pic],
    )
    rng = _fake_range_for_paras([para])

    items = html_import.inventory_range_objects(None, rng, check_sections=False)
    kinds = [(obj.kind, obj.name) for obj in items]
    assert kinds == [
        ("comment", "Alice"),
        ("bookmark", "_Ref100"),
        ("footnote", ""),
        ("field", "page-number"),
        ("field", ""),
        ("content_control", ""),
        ("form_field", ""),
        ("frame", "Box1"),
        ("chart", "Object1"),
        ("image", "SigPic"),
    ]
    # _mcp_*, Word's _GoBack, and single-paragraph __RefHeading__* marks are skipped.
    assert not any(obj.name in ("_mcp_abc123", "_GoBack", "__RefHeading___1") for obj in items)
    assert not any(obj.name == "LogoPara" for obj in items)

    # Across multiple paragraphs, __RefHeading__* IS deleted by Writer so it is inventoried.
    multi_rng = _fake_range_for_paras([para, _fake_para([_fake_portion("Text", "Second")])])
    multi_items = html_import.inventory_range_objects(None, multi_rng, check_sections=False)
    assert any(obj.kind == "bookmark" and obj.name == "__RefHeading___1" for obj in multi_items)

    with_para = html_import.inventory_range_objects(
        None, rng, check_sections=False, include_paragraph_anchored=True
    )
    assert any(obj.kind == "image" and obj.name == "LogoPara" for obj in with_para)


def test_range_replace_lock_allows_carried_wrappers_and_refuses_uncarried_objects():
    from plugin.writer import html_import

    pic_obj = _fake_frame_obj("com.sun.star.text.TextGraphicObject", "Pic1")
    page_field = MagicMock()
    page_field.supportsService.side_effect = lambda s: s == "com.sun.star.text.textfield.PageNumber"
    pt_bm = MagicMock()
    pt_bm.getName.return_value = "pt_mark"
    rng = _fake_range_for_paras(
        [
            _fake_para(
                [
                    _fake_portion("Frame", "", contents=[pic_obj]),
                    _fake_portion("TextField", "1", TextField=page_field),
                    _fake_portion("Bookmark", "", Bookmark=pt_bm, IsCollapsed=True),
                ]
            )
        ]
    )

    # Without wrappers, picture, field, and point bookmark are refused and named.
    lock = html_import.range_replace_lock(None, [rng], content="<p>plain</p>", check_sections=False)
    assert lock is not None
    assert lock.code == "OBJECT_IN_REPLACE_RANGE"
    assert "Pic1" in lock.message and "page-number" in lock.message and "pt_mark" in lock.message

    # With anchor error code, code switches to OBJECT_IN_ANCHOR_RANGE.
    anc_lock = html_import.range_replace_lock(
        None, [rng], content="plain", code="OBJECT_IN_ANCHOR_RANGE", check_sections=False
    )
    assert anc_lock is not None and anc_lock.code == "OBJECT_IN_ANCHOR_RANGE"

    # Carrying the image wrapper, restorable field span, and point-bookmark anchor allows the write.
    carried = '<p><a id="pt_mark"/><span id="Pic1"><img src=""/></span> <span title="page-number">1</span></p>'
    assert html_import.range_replace_lock(None, [rng], content=carried, check_sections=False) is None

    # A range bookmark is still refused even if HTML carries <a id="...">, because import collapses it.
    rng_bm = MagicMock()
    rng_bm.getName.return_value = "rng_mark"
    rng_with_span = _fake_range_for_paras(
        [_fake_para([_fake_portion("Bookmark", "", Bookmark=rng_bm, IsCollapsed=False)])]
    )
    span_lock = html_import.range_replace_lock(
        None, [rng_with_span], content='<p><a id="rng_mark"/>text</p>', check_sections=False
    )
    assert span_lock is not None and span_lock.code == "OBJECT_IN_REPLACE_RANGE"
    assert "rng_mark" in span_lock.message

    # Two PageNumber fields require two carried spans, not one.
    two_fields_rng = _fake_range_for_paras(
        [
            _fake_para(
                [
                    _fake_portion("TextField", "1", TextField=page_field),
                    _fake_portion("TextField", "2", TextField=page_field),
                ]
            )
        ]
    )
    one_field_lock = html_import.range_replace_lock(
        None, [two_fields_rng], content='<p><span title="page-number">1</span></p>', check_sections=False
    )
    assert one_field_lock is not None and "page-number" in one_field_lock.message
    assert (
        html_import.range_replace_lock(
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
    math_rng = _fake_range_for_paras([_fake_para([_fake_portion("Frame", "", contents=[math_obj])])])
    assert (
        html_import.range_replace_lock(
            None, [math_rng], content="<p>x</p><!-- <math><mi>a</mi></math> -->", check_sections=False
        )
        is not None
    )
    assert (
        html_import.range_replace_lock(
            None, [math_rng], content="<p><math><mi>a</mi></math></p>", check_sections=False
        )
        is None
    )

    # Empty <ruby><rt></rt></ruby> produces no ruby span and is refused; non-empty <rt> passes.
    ruby_rng = _fake_range_for_paras([_fake_para([_fake_portion("Ruby", "漢字")])])
    assert (
        html_import.range_replace_lock(
            None, [ruby_rng], content="<p><ruby>漢字<rt></rt></ruby></p>", check_sections=False
        )
        is not None
    )
    assert (
        html_import.range_replace_lock(
            None, [ruby_rng], content="<p><ruby>漢字<rt>かんじ</rt></ruby></p>", check_sections=False
        )
        is None
    )


def test_section_lock_refuses_enclosed_toc_hidden_section_and_boundary_crossing():
    from plugin.writer import html_import

    def _make_section(
        name: str,
        *,
        protected: bool = False,
        visible: bool = True,
        linked: bool = False,
        doc_index: Any = None,
        anchor_text: Any = None,
        parent: Any = None,
    ):
        sec = MagicMock()
        sec.getName.return_value = name
        sec.getParentSection.return_value = parent
        anchor = MagicMock()
        anchor.getText.return_value = anchor_text
        sec.getAnchor.return_value = anchor
        file_link = MagicMock(FileURL="file:///src.odt" if linked else "")
        props = {
            "IsProtected": protected,
            "IsVisible": visible,
            "FileLink": file_link,
            "DDECommandType": "",
            "DocumentIndex": doc_index,
        }
        sec.getPropertyValue.side_effect = lambda k: props[k]
        return sec

    body_text = MagicMock()
    body_text.compareRegionStarts.side_effect = lambda a, b: 1
    body_text.compareRegionEnds.side_effect = lambda a, b: -1

    def _doc_with(sec_map):
        doc = MagicMock()
        secs = MagicMock()
        secs.hasElements.return_value = True
        secs.getElementNames.return_value = tuple(sec_map.keys())
        secs.getByName.side_effect = sec_map.__getitem__
        doc.getTextSections.return_value = secs
        return doc

    def _rng(start_sec=None, end_sec=None):
        start = MagicMock()
        start.getPropertyValue.side_effect = lambda k: start_sec if k == "TextSection" else None
        end = MagicMock()
        end.getPropertyValue.side_effect = lambda k: end_sec if k == "TextSection" else None
        r = MagicMock()
        r.getStart.return_value = start
        r.getEnd.return_value = end
        r.getText.return_value = body_text
        return r

    # 1. Enclosed TOC -> None when replacing=False (formatting/style), DOCUMENT_INDEX when replacing=True (HEADINGS-06).
    toc_idx = MagicMock()
    toc_idx.getName.return_value = "Table of Contents1"
    toc_sec = _make_section(
        "Table of Contents1", protected=True, doc_index=toc_idx, anchor_text=body_text
    )
    with patch("plugin.writer.html_import.uno_same", side_effect=lambda a, b: a is b):
        assert html_import.section_lock(_doc_with({"Table of Contents1": toc_sec}), _rng(), replacing=False) is None
        lock_toc = html_import.section_lock(_doc_with({"Table of Contents1": toc_sec}), _rng(), replacing=True)
    assert lock_toc is not None
    assert lock_toc.code == "DOCUMENT_INDEX"
    assert "Table of Contents1" in lock_toc.message

    # 2. Range running into a hidden section -> HIDDEN_SECTION when replacing=True (PAGE-04).
    hid_sec = _make_section("SecHide", visible=False, anchor_text=body_text)
    with patch("plugin.writer.html_import.uno_same", side_effect=lambda a, b: a is b):
        assert html_import.section_lock(_doc_with({"SecHide": hid_sec}), _rng(None, hid_sec), replacing=False) is None
        lock_hid = html_import.section_lock(_doc_with({"SecHide": hid_sec}), _rng(None, hid_sec), replacing=True)
    assert lock_hid is not None
    assert lock_hid.code == "HIDDEN_SECTION"
    assert "SecHide" in lock_hid.message

    # 3. Enclosed linked section -> None when replacing=False, LINKED_SECTION when replacing=True (PAGE-05);
    # endpoint linked section still blocks even when replacing=False.
    lnk_sec = _make_section("SecLink", linked=True, anchor_text=body_text)
    with patch("plugin.writer.html_import.uno_same", side_effect=lambda a, b: a is b):
        assert html_import.section_lock(_doc_with({"SecLink": lnk_sec}), _rng(), replacing=False) is None
        lock_lnk = html_import.section_lock(_doc_with({"SecLink": lnk_sec}), _rng(), replacing=True)
        lock_lnk_end = html_import.section_lock(_doc_with({"SecLink": lnk_sec}), _rng(lnk_sec, lnk_sec), replacing=False)
    assert lock_lnk is not None and lock_lnk.code == "LINKED_SECTION"
    assert "SecLink" in lock_lnk.message
    assert lock_lnk_end is not None and lock_lnk_end.code == "LINKED_SECTION"

    # 4. Crossing a plain section boundary -> SECTION_BOUNDARY when replacing=True, None when False (PAGE-05).
    plain_sec = _make_section("SecPlain", anchor_text=body_text)
    body_text_no_enclose = MagicMock()
    body_text_no_enclose.compareRegionStarts.side_effect = lambda a, b: 1 if b is r_end else -1
    r_start = MagicMock()
    r_start.getPropertyValue.return_value = None
    r_end = MagicMock()
    r_end.getPropertyValue.side_effect = lambda k: plain_sec if k == "TextSection" else None
    cross_rng = MagicMock()
    cross_rng.getStart.return_value = r_start
    cross_rng.getEnd.return_value = r_end
    cross_rng.getText.return_value = body_text_no_enclose
    with patch("plugin.writer.html_import.uno_same", side_effect=lambda a, b: a is b):
        assert html_import.section_lock(_doc_with({"SecPlain": plain_sec}), cross_rng, replacing=False) is None
        lock_cross = html_import.section_lock(_doc_with({"SecPlain": plain_sec}), cross_rng, replacing=True)
    assert lock_cross is not None
    assert lock_cross.code == "SECTION_BOUNDARY"
    assert "SecPlain" in lock_cross.message

    # 5. Enclosed nested plain section -> SECTION_BOUNDARY when replacing inside its parent,
    # None when replacing=False or when its parent is also wholly enclosed (Select-All) (PAGE-05-nested).
    outer_sec = _make_section("SecOuter", anchor_text=body_text)
    inner_sec = _make_section("SecInner", anchor_text=body_text, parent=outer_sec)
    nested_doc = _doc_with({"SecOuter": outer_sec, "SecInner": inner_sec})
    with patch("plugin.writer.html_import.uno_same", side_effect=lambda a, b: a is b):
        assert html_import.section_lock(nested_doc, _rng(outer_sec, outer_sec), replacing=False) is None
        lock_nested = html_import.section_lock(nested_doc, _rng(outer_sec, outer_sec), replacing=True)
        assert html_import.section_lock(nested_doc, _rng(None, None), replacing=True) is None
    assert lock_nested is not None
    assert lock_nested.code == "SECTION_BOUNDARY"
    assert "SecInner" in lock_nested.message

    # 6. Hidden must not hide linked at an endpoint or protected when enclosed (replacing=False).
    hid_lnk_sec = _make_section("SecHidLink", visible=False, linked=True, anchor_text=body_text)
    hid_prot_sec = _make_section("SecHidProt", visible=False, protected=True, anchor_text=body_text)
    with patch("plugin.writer.html_import.uno_same", side_effect=lambda a, b: a is b):
        lock_hl = html_import.section_lock(
            _doc_with({"SecHidLink": hid_lnk_sec}), _rng(hid_lnk_sec, hid_lnk_sec), replacing=False
        )
        lock_hp = html_import.section_lock(
            _doc_with({"SecHidProt": hid_prot_sec}), _rng(), replacing=False
        )
    assert lock_hl is not None and lock_hl.code == "LINKED_SECTION"
    assert lock_hp is not None and lock_hp.code == "PROTECTED_SECTION"


def test_carried_anchor_ids_requires_real_id_or_name_attribute():
    from plugin.writer import html_import

    assert html_import._carried_anchor_ids('<a data-id="keep">t</a>') == frozenset()
    assert html_import._carried_anchor_ids('<a id="ok">t</a>') == {"ok"}
    assert html_import._carried_anchor_ids('<a href="#x" name="n2"></a>') == {"n2"}


def test_check_bookmark_edit_hazard_point_bookmark_and_clipped_range():
    from plugin.framework.errors import ToolExecutionError
    from plugin.writer import html_import

    parsed = html_import._ParsedPara(
        para=MagicMock(),
        portions=[],
        text="abcd",
        segments=[],
        barriers=[],
        bookmarks=(html_import._BookmarkSpan("bookmark 'BM' (Bookmark)", 2, 2),),
        ends_at_para_end=False,
    )
    for rep in ("X", "XY"):
        with pytest.raises(ToolExecutionError) as exc_info:
            html_import._check_bookmark_edit_hazard(parsed, 0, 4, rep)
        assert exc_info.value.code == "OBJECT_IN_REPLACE_RANGE"
    html_import._check_bookmark_edit_hazard(parsed, 0, 4, "XYZ")
    html_import._check_bookmark_edit_hazard(parsed, 0, 4, "WXYZ")

    bm_obj = MagicMock()
    bm_obj.getName.return_value = "BM"
    clipped_parsed = html_import._parse_paragraph(
        MagicMock(),
        [
            _fake_portion("Bookmark", "", Bookmark=bm_obj, IsCollapsed=False, IsStart=True),
            _fake_portion("Text", "c"),
        ],
        ends_at_para_end=False,
    )
    assert len(clipped_parsed.bookmarks) == 1
    assert clipped_parsed.bookmarks[0].whole is False
    html_import._check_bookmark_edit_hazard(clipped_parsed, 0, 1, "")

    whole_parsed = html_import._parse_paragraph(
        MagicMock(),
        [
            _fake_portion("Bookmark", "", Bookmark=bm_obj, IsCollapsed=False, IsStart=True),
            _fake_portion("Text", "cde"),
            _fake_portion("Bookmark", "", Bookmark=bm_obj, IsCollapsed=False, IsStart=False),
        ],
        ends_at_para_end=False,
    )
    with pytest.raises(ToolExecutionError) as exc_info:
        html_import._check_bookmark_edit_hazard(whole_parsed, 0, 3, "")
    assert exc_info.value.code == "OBJECT_IN_REPLACE_RANGE"


def test_inventory_range_objects_detects_page_breaks_and_formatted_tables():
    from types import SimpleNamespace
    from plugin.writer import html_import

    p0 = _fake_para([_fake_portion("Text", "First")])
    p0.getPropertyState.return_value = SimpleNamespace(value="DIRECT_VALUE")
    p0.getPropertyValue.side_effect = lambda k: SimpleNamespace(value="PAGE_BEFORE") if k == "BreakType" else ""
    p1 = _fake_para([_fake_portion("Text", "Second")])
    p1.getPropertyState.return_value = SimpleNamespace(value="DIRECT_VALUE")
    p1.getPropertyValue.side_effect = lambda k: "Landscape" if k == "PageDescName" else None
    p2_style_break = _fake_para([_fake_portion("Text", "Third")])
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
    cur.createEnumeration.side_effect = lambda: _fake_enum([p0, tbl, p1, p2_style_break, tbl_brk])
    text.createTextCursorByRange.return_value = cur
    text.compareRegionStarts.return_value = 1
    rng = MagicMock()
    rng.getText.return_value = text

    without_first = html_import.inventory_range_objects(
        None, rng, check_sections=False, check_table_formatting=True,
    )
    # Paragraph breaks are verified post-import for block writes (not refused pre-import);
    # table breaks stay refused pre-import.
    assert [(o.kind, o.name) for o in without_first] == [
        ("formatted_table", "FeesTable"),
        ("page_break", "PAGE_BEFORE"),
    ]

    # Inline replacements request include_paragraph_breaks=True and refuse paragraph breaks pre-import.
    with_para_breaks = html_import.inventory_range_objects(
        None, rng, check_sections=False, check_table_formatting=False, include_paragraph_breaks=True,
    )
    assert [(o.kind, o.name) for o in with_para_breaks] == [
        ("page_break", "Landscape"),
        ("page_break", "PAGE_BEFORE"),
    ]

    cur.createEnumeration.side_effect = lambda: _fake_enum([p0, p1])
    assert html_import.range_replace_lock(None, [rng], content="<p>A</p><p>B</p>", check_sections=False) is None
    assert html_import.range_replace_lock(
        None, [rng], content="<p>A</p><p>B</p>", check_sections=False, expected_block_count=2
    ) is None
    shrink_lock = html_import.range_replace_lock(
        None, [rng], content="<p>Only one</p>", check_sections=False, expected_block_count=1
    )
    assert shrink_lock is not None and shrink_lock.code == "OBJECT_IN_REPLACE_RANGE"
    inline_lock = html_import.range_replace_lock(None, [rng], content="<b>inline</b>", check_sections=False)
    assert inline_lock is not None and inline_lock.code == "OBJECT_IN_REPLACE_RANGE"
    assert "Landscape" in inline_lock.message

    # _section_lock_from_objects: enclosed formatted sections refuse when check_enclosed_formatted_sections=True,
    # while endpoint formatted sections (editing inside a 2-col section) stay allowed.
    endpoint_fmt = [html_import.RangeObject("formatted_section", "section 'Cols'", "Cols", "SECTION_BOUNDARY")]
    enclosed_fmt = [
        html_import.RangeObject("enclosed_section", "section 'Cols'", "Cols", "SECTION_BOUNDARY"),
        html_import.RangeObject("enclosed_formatted_section", "section 'Cols'", "Cols", "SECTION_BOUNDARY"),
    ]
    assert html_import._section_lock_from_objects(
        endpoint_fmt, replacing=True, check_enclosed_formatted_sections=True,
    ) is None
    sec_lock = html_import._section_lock_from_objects(
        enclosed_fmt, replacing=True, check_enclosed_formatted_sections=True,
    )
    assert sec_lock is not None and sec_lock.code == "SECTION_BOUNDARY" and sec_lock.subject == "Cols"
    full_lock = html_import._section_lock_from_objects(enclosed_fmt, replacing=True, full_document=True)
    assert full_lock is not None and full_lock.code == "SECTION_BOUNDARY"


def test_raise_if_direct_breaks_lost_verifies_restored_and_rolls_back_missing():
    from types import SimpleNamespace
    from plugin.framework.errors import ToolExecutionError
    from plugin.writer import html_import

    def _para_with(direct_props: dict[str, Any]) -> MagicMock:
        para = MagicMock()
        para.supportsService.side_effect = lambda s: s == "com.sun.star.text.Paragraph"
        para.getPropertyStates.side_effect = lambda names: tuple(
            SimpleNamespace(value="DIRECT_VALUE" if n in direct_props else "DEFAULT_VALUE")
            for n in names
        )
        para.getPropertyValues.side_effect = lambda names: tuple(direct_props[n] for n in names)
        return para

    page_before = SimpleNamespace(value="PAGE_BEFORE")
    none_break = SimpleNamespace(value="NONE")

    # 1. Index 0 direct break and non-blocking NONE break on index 1+ are exempt even when count changes.
    hosts_exempt = (
        html_import._HostPara("Standard", {"BreakType": page_before}),
        html_import._HostPara("Standard", {"BreakType": none_break}),
    )
    html_import._raise_if_direct_breaks_lost(hosts_exempt, [_para_with({})])

    # 2. Restored BreakType + PageDescName + PageNumberOffset on paragraph 2 passes.
    hosts_with_breaks = (
        html_import._HostPara("Standard", {}),
        html_import._HostPara(
            "Standard",
            {"BreakType": page_before, "PageDescName": "Wide", "PageNumberOffset": 5},
        ),
    )
    restored = _para_with({"BreakType": page_before, "PageDescName": "Wide", "PageNumberOffset": 5})
    html_import._raise_if_direct_breaks_lost(hosts_with_breaks, [_para_with({}), restored])

    # 3. Missing PageNumberOffset on restored PageDescName raises.
    lost_offset = _para_with({"BreakType": page_before, "PageDescName": "Wide", "PageNumberOffset": 0})
    with pytest.raises(ToolExecutionError) as exc_off:
        html_import._raise_if_direct_breaks_lost(hosts_with_breaks, [_para_with({}), lost_offset])
    assert exc_off.value.code == "OBJECT_IN_REPLACE_RANGE"
    assert "Wide" in str(exc_off.value)

    # 4. Shrunk or grown element count without partial_last raises with requested error code / full_document hint.
    with pytest.raises(ToolExecutionError) as exc_full:
        html_import._raise_if_direct_breaks_lost(hosts_with_breaks, [_para_with({})], full_document=True)
    assert exc_full.value.code == "OBJECT_IN_REPLACE_RANGE"
    assert "target='search'" in str(exc_full.value)

    with pytest.raises(ToolExecutionError) as exc_anc:
        html_import._raise_if_direct_breaks_lost(
            hosts_with_breaks,
            [_para_with({}), restored, _para_with({})],
            code="OBJECT_IN_ANCHOR_RANGE",
        )
    assert exc_anc.value.code == "OBJECT_IN_ANCHOR_RANGE"

    # 5. Same count with dropped break (e.g. style changed or replaced by table) raises.
    tbl = MagicMock()
    tbl.supportsService.side_effect = lambda s: s == "com.sun.star.text.TextTable"
    with pytest.raises(ToolExecutionError) as exc_tbl:
        html_import._raise_if_direct_breaks_lost(hosts_with_breaks, [_para_with({}), tbl])
    assert exc_tbl.value.code == "OBJECT_IN_REPLACE_RANGE"

    # 6. partial_last=True maps hosts[-1] to new_elems[-1] when >= 2 elements remain, and raises when collapsed to 1.
    html_import._raise_if_direct_breaks_lost(
        hosts_with_breaks,
        [_para_with({}), _para_with({}), restored],
        partial_last=True,
    )
    with pytest.raises(ToolExecutionError) as exc_collapse:
        html_import._raise_if_direct_breaks_lost(hosts_with_breaks, [restored], partial_last=True)
    assert exc_collapse.value.code == "OBJECT_IN_REPLACE_RANGE"


def test_isolate_inline_import_cursor_exit_logs_left_failure_and_cleans_right_marker():
    """Cleanup failure on the left marker must not mask an active error or skip the right marker."""
    from plugin.framework.errors import ToolExecutionError
    from plugin.writer import html_import

    right_mark = MagicMock()
    right_mark.getString.return_value = "\u200b"
    guard = html_import._IsolateInlineImportCursor(MagicMock(), MagicMock(), MagicMock())
    guard._mode = "bracket"
    guard._right_mark = right_mark

    with (
        patch("plugin.writer.html_import._insert_start_from_anchor", side_effect=RuntimeError("boom")),
        pytest.raises(ToolExecutionError),
        guard,
    ):
        raise ToolExecutionError("fail")

    right_mark.setString.assert_called_once_with("")


def test_restore_host_para_props_maps_paragraphs_one_to_one():
    from contextlib import nullcontext
    from types import SimpleNamespace
    from plugin.writer import html_import, record_changes

    class _FakePara:
        def __init__(self, style: str, direct: dict[str, Any] | None = None):
            self.style = style
            self.direct: dict[str, Any] = dict(direct or {})
            self.written: dict[str, Any] = {}

        def supportsService(self, svc: str) -> bool:
            return svc == "com.sun.star.text.Paragraph"

        def getPropertyStates(self, names):
            return tuple(
                SimpleNamespace(value="DIRECT_VALUE" if n in self.direct else "DEFAULT_VALUE")
                for n in names
            )

        def getPropertyValues(self, names):
            return tuple(self.direct[n] for n in names)

        def getPropertyValue(self, name: str):
            if name == "ParaStyleName":
                return self.style
            if name == "FillStyle":
                return SimpleNamespace(value="NONE")
            return self.direct.get(name)

        def setPropertyValue(self, name: str, value: Any) -> None:
            self.direct[name] = value
            self.written[name] = value

    def _run_restore(paras, hosts, content, *, stamped, host_reused):
        with patch.object(record_changes, "record_changes", side_effect=lambda *_a, **_kw: nullcontext()):
            html_import._restore_host_para_props(
                MagicMock(),
                paras,
                hosts,
                content,
                stamped=stamped,
                host_reused=host_reused,
            )

    hosts = (
        html_import._HostPara("Text body", {"ParaWidows": 3, "ParaLeftMargin": 400}),
        html_import._HostPara(
            "Text body",
            {
                "ParaKeepTogether": True,
                "ParaLeftMargin": 1500,
                "ParaRightMargin": 800,
                "ParaBottomMargin": 600,
            },
        ),
        html_import._HostPara("Text body", {"ParaWidows": 4}),
    )

    # 1. Equal counts: one-to-one mapping, explicit data-lo-para wins, non-stamped direct
    # value from content is kept, stamped value is overwritten, style-changed slot is skipped.
    p0 = _FakePara("Text body")
    p1 = _FakePara("Text body", {"ParaLeftMargin": 2000, "ParaRightMargin": 300, "ParaBottomMargin": 100})
    p2 = _FakePara("Heading 1")
    html = (
        '<p data-lo-style="Textbody">One</p>'
        '<p data-lo-style="Textbody" data-lo-para="margin-left:2cm">Two</p>'
        '<h1 data-lo-style="Heading1">Three</h1>'
    )
    _run_restore(
        [p0, p1, p2],
        hosts,
        html,
        stamped={"ParaBottomMargin": 100, "ParaRightMargin": 999},
        host_reused=True,
    )
    assert p0.written == {"ParaWidows": 3, "ParaLeftMargin": 400}
    assert p1.written == {"ParaKeepTogether": True, "ParaBottomMargin": 600}
    assert p1.direct["ParaLeftMargin"] == 2000  # explicit data-lo-para won
    assert p1.direct["ParaRightMargin"] == 300  # content direct value (!= stamped) kept
    assert p2.written == {}  # style changed from Text body to Heading 1

    # 2. Count mismatch with host_reused=True restores only slot 0.
    q0 = _FakePara("Text body")
    q1 = _FakePara("Text body")
    _run_restore([q0, q1], hosts, "<p>A</p><p>B</p>", stamped={}, host_reused=True)
    assert q0.written == {"ParaWidows": 3, "ParaLeftMargin": 400}
    assert q1.written == {}

    # 3. Count mismatch with host_reused=False restores nothing.
    r0 = _FakePara("Text body")
    r1 = _FakePara("Text body")
    _run_restore([r0, r1], hosts, "<p>A</p><p>B</p>", stamped={}, host_reused=False)
    assert r0.written == {}
    assert r1.written == {}

    # 4. Table elements do not advance the block_paras index.
    class _FakeTable(_FakePara):
        def supportsService(self, svc: str) -> bool:
            return False

    para_a = _FakePara("Text body", {"ParaTopMargin": 100})
    table = _FakeTable("Text body")
    para_b = _FakePara("Text body", {"ParaTopMargin": 100})
    table_hosts = (
        html_import._HostPara("Text body", {"ParaTopMargin": 100}),
        None,
        html_import._HostPara("Text body", {"ParaTopMargin": 600}),
    )
    table_html = (
        '<p data-lo-style="Textbody" data-lo-para="margin-top:1mm">A</p>'
        "<table><tr><td>x</td></tr></table>"
        '<p data-lo-style="Textbody" data-lo-para="margin-top:1mm">B</p>'
    )
    _run_restore(
        [para_a, table, para_b],
        table_hosts,
        table_html,
        stamped={"ParaTopMargin": 100},
        host_reused=True,
    )
    assert para_b.written == {}


def test_restore_host_para_props_clears_stamped_values():
    from contextlib import nullcontext
    from types import SimpleNamespace
    from plugin.writer import html_import, record_changes

    class _Info:
        def __init__(self, names: set[str]) -> None:
            self._names = names

        def hasPropertyByName(self, prop: str) -> bool:
            return prop in self._names

    class _FakePara:
        def __init__(self, style: str, direct: dict[str, Any] | None = None):
            self.style = style
            self.direct: dict[str, Any] = dict(direct or {})
            self.written: dict[str, Any] = {}
            self.reset: list[str] = []

        def supportsService(self, svc: str) -> bool:
            return svc == "com.sun.star.text.Paragraph"

        def getPropertySetInfo(self) -> _Info:
            return _Info(set(self.direct) | {"ParaTopMargin", "ParaBottomMargin", "ParaContextMargin"})

        def getPropertyState(self, name: str):
            return SimpleNamespace(value="DIRECT_VALUE" if name in self.direct else "DEFAULT_VALUE")

        def getPropertyStates(self, names: Sequence[str]):
            return tuple(self.getPropertyState(n) for n in names)

        def getPropertyValues(self, names: Sequence[str]):
            return tuple(self.direct[n] for n in names)

        def getPropertyValue(self, name: str):
            if name == "ParaStyleName":
                return self.style
            if name == "FillStyle":
                return SimpleNamespace(value="NONE")
            return self.direct.get(name)

        def setPropertyValue(self, name: str, value: Any) -> None:
            self.direct[name] = value
            self.written[name] = value

        def setPropertiesToDefault(self, names: Sequence[str]) -> None:
            for n in names:
                self.reset.append(n)
                self.direct.pop(n, None)
            if set(names) & {"ParaTopMargin", "ParaBottomMargin", "ParaContextMargin"}:
                for sib in ("ParaTopMargin", "ParaBottomMargin", "ParaContextMargin"):
                    self.direct.pop(sib, None)

    def _run_restore(paras, hosts, content, *, stamped, host_reused, foreign_stamp: bool = False):
        with patch.object(record_changes, "record_changes", side_effect=lambda *_a, **_kw: nullcontext()):
            html_import._restore_host_para_props(
                MagicMock(),
                paras,
                hosts,
                content,
                stamped=stamped,
                host_reused=host_reused,
                foreign_stamp=foreign_stamp,
            )

    # 1. Mapped paragraph with empty host clears stamped props while keeping explicit data-lo-para sibling.
    p0 = _FakePara("Text body", {"ParaWidows": 4, "ParaTopMargin": 500})
    p1 = _FakePara("Text body", {"ParaWidows": 4, "ParaTopMargin": 500, "ParaBottomMargin": 900})
    p2 = _FakePara("Heading 1", {"ParaWidows": 4})
    _run_restore(
        [p0, p1, p2],
        (
            html_import._HostPara("Text body", {"ParaWidows": 4, "ParaTopMargin": 500}),
            html_import._HostPara("Text body", {}),
            html_import._HostPara("Text body", {"ParaLeftMargin": 700}),
        ),
        (
            '<p data-lo-style="Textbody">A</p>'
            '<p data-lo-style="Textbody" data-lo-para="margin-bottom:9mm">B</p>'
            '<h1 data-lo-style="Heading1">C</h1>'
        ),
        stamped={"ParaWidows": 4, "ParaTopMargin": 500},
        host_reused=True,
    )
    assert p0.reset == []
    assert set(p1.reset) == {"ParaWidows", "ParaTopMargin"}
    assert p1.direct == {"ParaBottomMargin": 900}
    assert p2.reset == ["ParaWidows"]
    assert p2.written == {}

    # 2. Unmapped partial write: foreign_stamp=True clears foreign stamped props and restores hosts[0]
    # on non-edge paragraphs; foreign_stamp=False leaves unmapped middle paragraphs untouched.
    u0 = _FakePara("Text body", {"ParaWidows": 4, "ParaLeftMargin": 1500})
    u1 = _FakePara("Text body", {"ParaWidows": 4, "ParaLeftMargin": 1500})
    u2 = _FakePara("Text body", {"ParaWidows": 4, "ParaLeftMargin": 1500})
    _run_restore(
        [u0, u1, u2],
        (html_import._HostPara("Text body", {"ParaLeftMargin": 400}), None),
        "<p>A1</p><p>A2</p><p>B</p>",
        stamped={"ParaWidows": 4, "ParaLeftMargin": 1500},
        host_reused=False,
        foreign_stamp=True,
    )
    assert u0.direct == {"ParaLeftMargin": 400}
    assert u1.direct == {"ParaLeftMargin": 400}
    assert u2.direct == {"ParaWidows": 4, "ParaLeftMargin": 1500}

    m0 = _FakePara("Text body", {"ParaAdjust": 2, "ParaLeftMargin": 900})
    m1 = _FakePara("Text body", {"ParaAdjust": 2, "ParaLeftMargin": 900})
    m2 = _FakePara("Text body", {"ParaAdjust": 2, "ParaLeftMargin": 900})
    _run_restore(
        [m0, m1, m2],
        (None, None),
        "<p>A</p><p>Mid</p><p>B</p>",
        stamped={"ParaAdjust": 2, "ParaLeftMargin": 900},
        host_reused=False,
        foreign_stamp=False,
    )
    assert m1.direct == {"ParaAdjust": 2, "ParaLeftMargin": 900}
    assert m1.reset == []
