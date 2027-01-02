# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.

"""Unit tests for plugin.chatbot.rich_text (append_rich_text_with_span, theme colors, HTML detection)."""

import sys
from unittest.mock import MagicMock, patch

import pytest

from plugin.chatbot.rich_text import (
    CHAT_FONT_NAME,
    ChatTheme,
    append_rich_text_with_span,
    _drop_list_sentinel,
    _tighten_list_indent,
    apply_chat_char_props,
    apply_rich_control_para_margins,
    get_theme_colors,
    link_plain_cell_refs,
    normalize_portion_font,
    render_calc_cell_refs,
    span_matches_message,
    strip_legacy_ai_label,
)
from plugin.tests.testing_utils import FakeUnoEnum


class MockTextCursor:
    """Offset-based mock for XTextCursor used by append_rich_text_with_span."""

    def __init__(self, text=None, start=0, end=0):
        self._text = text
        self._start = start
        self._end = end
        self.go_right_calls = []
        self.CharHeight = None
        self.CharWeight = None
        self.CharColor = None
        self.CharFontName = None
        self.CharBackColor = None

    def _length(self):
        return len(self._text._content) if self._text is not None else 0

    def gotoEnd(self, select):
        end = self._length()
        self._end = end
        if not select:
            self._start = end

    def gotoStart(self, select):
        self._end = 0
        if not select:
            self._start = 0

    def goRight(self, count, select):
        self.go_right_calls.append((count, select))
        if self._text is None:
            return True
        new_pos = min(self._length(), self._end + count)
        moved = new_pos != self._end
        self._end = new_pos
        if not select:
            self._start = new_pos
        return moved

    def goLeft(self, count, select):
        if self._text is None or self._end <= 0:
            return False
        new_pos = max(0, self._end - count)
        moved = new_pos != self._end
        self._end = new_pos
        if not select:
            self._start = new_pos
        return moved

    def getStart(self):
        lo = min(self._start, self._end)
        return MockTextCursor(self._text, lo, lo)

    def getEnd(self):
        hi = max(self._start, self._end)
        return MockTextCursor(self._text, hi, hi)

    def gotoRange(self, target, select):
        if target is None:
            return
        pos = target._end
        self._end = pos
        if not select:
            self._start = pos

    def insertDocumentFromURL(self, url, props):
        pass

    def getString(self):
        if self._text is None:
            return ""
        lo, hi = sorted((self._start, self._end))
        return self._text._content[lo:hi]

    def setString(self, s):
        if self._text is None:
            return
        lo, hi = sorted((self._start, self._end))
        self._text._content = self._text._content[:lo] + s + self._text._content[hi:]
        self._start = lo
        self._end = lo + len(s)

    def createEnumeration(self):
        enum = MagicMock()
        enum.hasMoreElements.return_value = False
        return enum


class MockText:
    """Offset-based mock for XText."""

    def __init__(self):
        self._content = ""

    def createTextCursor(self):
        return MockTextCursor(self, 0, 0)

    def createTextCursorByRange(self, rng):
        if rng is None:
            return MockTextCursor(self, 0, 0)
        return MockTextCursor(self, rng._start, rng._end)

    def getStart(self):
        return MockTextCursor(self, 0, 0)

    def getEnd(self):
        end = len(self._content)
        return MockTextCursor(self, end, end)

    def compareRegionStarts(self, first, second):
        # XTextRangeCompare: 1 when *first* starts before *second*.
        return (first._start < second._start) - (first._start > second._start)

    def createEnumeration(self):
        paragraph = MagicMock()
        paragraph.supportsService.side_effect = lambda name: name == "com.sun.star.text.Paragraph"
        paragraph.getStart.return_value = self.getStart()
        return FakeUnoEnum([paragraph])

    def getString(self):
        return self._content

    def setString(self, s):
        self._content = s

    def insertString(self, cursor, text, absorb):
        if cursor is None or cursor._text is not self:
            self._content += text
            return
        lo, hi = sorted((cursor._start, cursor._end))
        if absorb:
            self._content = self._content[:lo] + text + self._content[hi:]
            pos = lo + len(text)
        else:
            self._content = self._content[:hi] + text + self._content[hi:]
            pos = hi + len(text)
        cursor._start = pos
        cursor._end = pos


class MockDoc:
    """Minimal mock for a Writer document used by append_rich_text_with_span."""

    def __init__(self):
        self._text = MockText()
        self._controller = MagicMock()

    @property
    def CharacterCount(self):
        return len(self._text._content)

    def getText(self):
        return self._text

    def getCurrentController(self):
        return self._controller


class TestAppendRichText:
    """Tests for append_rich_text_with_span formatting logic."""

    def _call(self, text, role="assistant"):
        doc = MockDoc()
        append_rich_text_with_span(doc, text, role=role)
        return doc

    @pytest.mark.parametrize(
        "value, role, value_2, value_3",
        [
            pytest.param("Hello", "user", "You: ", "Hello", id="test_user_role_prefix"),
            pytest.param("World", "assistant", "Assistant: ", "World", id="test_assistant_role_prefix"),
        ],
    )
    def test_user_role_prefix(self, value, role, value_2, value_3):
        doc = self._call(value, role=role)
        content = doc.getText().getString()
        assert value_2 in content
        assert value_3 in content


    def test_assistant_role_prefix_uses_gettext(self):
        with patch("plugin.chatbot.rich_text._", side_effect=lambda message: "アシスタント:" if message == "Assistant:" else message):
            doc = self._call("World", role="assistant")
        content = doc.getText().getString()
        assert "アシスタント: World" in content
        assert "Assistant:" not in content

    @pytest.mark.parametrize(
        "value, value_2",
        [
            # Non-HTML text is inserted via insertString (no HTML import).
            pytest.param("Just some text", "Just some text", id="test_plain_text_inserted_for_non_html"),
            pytest.param("", "Assistant: ", id="test_empty_text"),
        ],
    )
    def test_plain_text_inserted_for_non_html(self, value, value_2):
        doc = self._call(value, role="assistant")
        content = doc.getText().getString()
        assert value_2 in content

    def test_append_rich_text_anchors_body_start_without_character_count_offset(self):
        """The body range starts one past the prefix's last character, not at a document-start count."""

        doc = MockDoc()
        append_rich_text_with_span(doc, "done", role="assistant")

        by_range = []
        original_by_range = doc.getText().createTextCursorByRange

        def patched_by_range(rng):
            c = original_by_range(rng)
            by_range.append(c)
            return c

        doc.getText().createTextCursorByRange = patched_by_range

        append_rich_text_with_span(doc, "how are you?", role="user")

        body_range = by_range[-1]
        assert body_range.go_right_calls == [(1, False)]
        assert body_range.CharColor == 0x2A6099

    @pytest.mark.parametrize(
        ("field_color", "dialog_color", "expected"),
        [
            pytest.param(0xFFFFFF, 0xEFF0F1, (0xE0E1E2, 0x2A6099, 0x1E293B), id="light"),
            pytest.param(0x1E1E1E, None, (0x1E1E1E, 0x60A5FA, 0xE2E8F0), id="dark"),
        ],
    )
    def test_get_theme_colors_from_doc(self, field_color, dialog_color, expected):
        """get_theme_colors resolves light and dark palettes from the document window."""

        doc = MockDoc()
        style_settings = MagicMock(FieldColor=field_color)
        if dialog_color is not None:
            style_settings.DialogColor = dialog_color
        doc.getCurrentController().getFrame().getContainerWindow().StyleSettings = style_settings
        assert get_theme_colors(doc) == expected

    def test_get_theme_colors_from_style_window(self):
        """get_theme_colors can read StyleSettings directly from the sidebar window."""

        style_window = MagicMock(StyleSettings=MagicMock(FieldColor=0x1E1E1E))
        assert get_theme_colors(style_window=style_window) == (0x1E1E1E, 0x60A5FA, 0xE2E8F0)

    def test_get_theme_colors_graceful_fallback(self):
        """get_theme_colors returns standard light palette when StyleSettings are missing."""

        assert get_theme_colors(MockDoc()) == (0xE0E1E2, 0x2A6099, 0x1E293B)

    def test_append_rich_text_uses_dynamic_dark_colors(self):
        """append_rich_text_with_span formats role prefix using dynamic dark mode colors."""
        doc = MockDoc()
        style_settings = MagicMock()
        style_settings.FieldColor = 0x1E1E1E  # Dark mode
        doc.getCurrentController().getFrame().getContainerWindow().StyleSettings = style_settings

        created_cursors = []
        def track_cursor(rng):
            c = MockTextCursor()
            created_cursors.append(c)
            return c
        doc.getText().createTextCursorByRange = track_cursor

        append_rich_text_with_span(doc, "hi", role="user")
        prefix_cursor = next((c for c in created_cursors if c.CharWeight == 150.0), None)
        assert prefix_cursor is not None, "no bold prefix cursor"
        assert prefix_cursor.CharColor == 0x60A5FA  # Dark-mode-optimized user blue

    def test_html_body_preserves_span_colors(self):
        """Successful HTML import must not blanket-overwrite body CharColor."""

        doc = MockDoc()
        body_cursors = []

        def track_body_cursor(rng):
            c = MockTextCursor()
            body_cursors.append(c)
            return c

        # The body range is created from the prefix anchor, by range.
        doc.getText().createTextCursorByRange = track_body_cursor

        with patch("plugin.writer.html_import.insert_html_fragment_at_cursor"):
            append_rich_text_with_span(doc, '<p><span style="color:#ff0000">red</span></p>', role="assistant")

        assert len(body_cursors) >= 2
        assert body_cursors[-1].CharColor is None

    def test_plain_body_gets_role_color(self):
        """Non-HTML body still receives the role tint."""

        doc = MockDoc()
        body_cursors = []

        def track_body_cursor(rng):
            c = MockTextCursor()
            body_cursors.append(c)
            return c

        # The body range is created from the prefix anchor, by range.
        doc.getText().createTextCursorByRange = track_body_cursor
        append_rich_text_with_span(doc, "plain answer", role="assistant")

        assert len(body_cursors) >= 2
        assert body_cursors[-1].CharColor == 0x1E293B

    def test_html_import_failure_does_not_insert_raw_tags(self):
        """A filter exception must not leave the tags in the hidden doc."""
        from plugin.chatbot.rich_text_paste import render_messages_to_hidden_doc

        doc = MockDoc()
        with patch(
            "plugin.writer.html_import.insert_html_fragment_at_cursor",
            side_effect=RuntimeError("filter"),
        ):
            render_messages_to_hidden_doc(doc, [("assistant", "<p>Hi</p>")])

        content = doc.getText().getString()
        assert "<p>" not in content
        assert "Hi" in content

    def test_full_document_imports_body_only(self):
        """A full HTML document is reduced to its body before the filter."""

        doc = MockDoc()
        seen: list[str] = []

        def _capture(_cursor, fragment, **kwargs):
            seen.append(fragment)

        full = "<html><head><script>alert(1)</script></head><body><p>Hi</p></body></html>"
        with patch("plugin.writer.html_import.insert_html_fragment_at_cursor", side_effect=_capture):
            ok, _added = append_rich_text_with_span(doc, full, role="assistant")

        assert ok is True
        assert seen == ["<p>Hi</p>"]

    def test_bad_element_does_not_leave_tags_or_a_partial_row(self):
        """A filter that writes tags and then raises must not leave them."""
        from plugin.chatbot.rich_text_paste import render_messages_to_hidden_doc

        doc = MockDoc()

        def _writes_tags_then_raises(_cursor, fragment, **kwargs):
            doc.getText().insertString(None, fragment, False)
            raise RuntimeError("bad element")

        with patch("plugin.writer.html_import.insert_html_fragment_at_cursor", side_effect=_writes_tags_then_raises):
            render_messages_to_hidden_doc(doc, [("assistant", "<p>Hi</p><script>alert(1)</script>")])

        assert "<" not in doc.getText().getString()

        doc = MockDoc()
        calls = {"n": 0}

        def _later_edit_inserts_foreign_text(_cursor, fragment, **kwargs):
            del fragment
            calls["n"] += 1
            doc.getText().insertString(None, "NOT_IN_MESSAGES", False)
            raise RuntimeError("later edit failed")

        with patch("plugin.writer.html_import.insert_html_fragment_at_cursor", side_effect=_later_edit_inserts_foreign_text):
            render_messages_to_hidden_doc(
                doc,
                [("user", "keep me"), ("assistant", "<p>second</p>")],
            )

        content = doc.getText().getString()
        assert "NOT_IN_MESSAGES" not in content
        assert "keep me" in content
        assert "second" in content
        assert "<p>" not in content
        assert calls["n"] == 1

    def test_render_rejects_an_edit_that_is_not_the_message(self):
        """A later edit that returns success but wrote other text must not stay."""
        from plugin.chatbot.rich_text_paste import render_messages_to_hidden_doc

        doc = MockDoc()

        def _lie(target, text, role="assistant", style_window=None):
            del text, role, style_window
            target.getText().insertString(None, "NOT_IN_MESSAGES", False)
            return True, "NOT_IN_MESSAGES"

        with patch("plugin.chatbot.rich_text_paste.append_rich_text_with_span", side_effect=_lie):
            render_messages_to_hidden_doc(doc, [("assistant", "hello")])

        content = doc.getText().getString()
        assert "NOT_IN_MESSAGES" not in content
        assert "hello" in content


class TestLeadingListImport:
    """A reply that opens with <ol>/<ul> lost its first item's number (release QA area 5).

    Writer pastes the first imported paragraph into the "Assistant: "
    paragraph, so the first <li> became plain text and the rest started at 1.
    """

    def _imported(self, html):
        seen: list[str] = []

        def _capture(_cursor, fragment, **kwargs):
            seen.append(fragment)

        with patch("plugin.writer.html_import.insert_html_fragment_at_cursor", side_effect=_capture):
            ok, _added = append_rich_text_with_span(MockDoc(), html, role="assistant")
            assert ok
        return seen

    @pytest.mark.parametrize(
        "value, value_2",
        [
            pytest.param("<ol><li>a</li><li>b</li></ol>", "<p>\u200b</p><ol><li>a</li><li>b</li></ol>", id="test_leading_ordered_list_gets_sentinel_paragraph"),
            pytest.param("<p>Here:</p><ol><li>a</li></ol>", "<p>Here:</p><ol><li>a</li></ol>", id="test_intro_paragraph_keeps_sharing_the_prefix_line"),
        ],
    )
    def test_leading_ordered_list_gets_sentinel_paragraph(self, value, value_2):
        assert self._imported(value) == [value_2]

    def test_leading_list_with_whitespace_and_attributes(self):
        seen = self._imported('\n  <OL start="11">\n<li>a</li></OL>')
        assert seen[0].startswith("<p>\u200b</p>")
        seen = self._imported("<ul><li>a</li></ul>")
        assert seen[0].startswith("<p>\u200b</p><ul>")

    def test_numbered_paragraphs_start_on_their_own_line(self):
        """gpt-oss-20b sent <p>1. ...</p><p>2. ...</p>; item 1 sat on the label line."""
        html = "<p>1. Lighthouses use a lens.</p>\n<p>2. Colors matter.</p>"
        assert self._imported(html) == ["<p>\u200b</p>" + html]
        for lead in ("\n<p>6. Six</p>", '<p class="x"> 2) Two</p>', "<p>\u2022 dot</p>", "<p>- dash</p>"):
            assert self._imported(lead)[0].startswith("<p>\u200b</p>"), lead

    def test_prose_paragraphs_keep_sharing_the_prefix_line(self):
        for html in ("<p>2024 was a good year.</p>", "<p>**Bold** text</p>", "<p>1.5 million keepers</p>"):
            assert self._imported(html) == [html], html


    def test_sentinel_is_deleted_after_import(self):
        class Probe:
            def __init__(self, char):
                self.char = char

            def goRight(self, count, select):
                return True

            def getString(self):
                return self.char

            def setString(self, value):
                self.char = value

        anchor = MagicMock()
        for char, expected in (("\u200b", ""), ("x", "x")):
            probe = Probe(char)
            text_obj = MagicMock()
            text_obj.createTextCursorByRange.return_value = probe
            _drop_list_sentinel(text_obj, anchor)
            assert probe.char == expected

    def test_compact_list_matches_its_message(self):
        """A full repaint checked the span against "abc" and wrote plain "abc"."""

        html = "<ol><li>alpha</li><li>beta</li><li>gamma</li></ol>"
        assert span_matches_message("Assistant: \nalpha\nbeta\ngamma\n", "assistant", html)
        assert span_matches_message("Assistant: \na\nb\nc\n", "assistant", "<ul><li>a</li><li>b</li><li>c</li></ul>")
        assert span_matches_message("Assistant: abc", "assistant", "<ul><li>a</li><li>b</li><li>c</li></ul>")
        assert span_matches_message("Assistant: \nhello\nworld\n", "assistant", "<p>hello</p><p>world</p>")
        assert span_matches_message("Assistant: helloworld", "assistant", "<p>hello</p><p>world</p>")
        assert span_matches_message("Assistant: a & b", "assistant", "a &amp; b")
        assert span_matches_message("\n\nAssistant: hello", "assistant", "hello")

        assert not span_matches_message("Assistant: hello", "assistant", "hello world")
        assert not span_matches_message("Assistant: hello", "assistant", "hello hello")
        assert not span_matches_message("Assistant: alpha gamma", "assistant", "alpha beta gamma")
        assert not span_matches_message("Assistant: alpha\nINTRUDER", "assistant", html)

        with patch("plugin.chatbot.rich_text._", side_effect=lambda msg: "Asistente:" if msg == "Assistant:" else msg):
            assert span_matches_message("Asistente: hola mundo", "assistant", "hola mundo")
            assert span_matches_message("Asistente: Assistant dice hola", "assistant", "Assistant dice hola")

    def test_render_dropped_words_falls_back_to_plain(self):
        from plugin.chatbot.rich_text_paste import render_messages_to_hidden_doc

        doc = MockDoc()

        def _partial_import(cursor, fragment, **kwargs):
            del fragment
            doc.getText().insertString(cursor, "hello", False)

        with patch("plugin.writer.html_import.insert_html_fragment_at_cursor", side_effect=_partial_import):
            render_messages_to_hidden_doc(doc, [("assistant", "<p>hello world</p>")])

        content = doc.getText().getString()
        assert "hello world" in content
        assert "<p>" not in content


class TestTightenListIndent:
    """Tests for _tighten_list_indent post-processing helper."""

    @pytest.fixture(autouse=True)
    def _mock_uno_helpers(self, monkeypatch):
        mock_uno = sys.modules["uno"]
        monkeypatch.setattr(mock_uno, "Any", MagicMock(side_effect=lambda type_str, val: val))
        monkeypatch.setattr(mock_uno, "invoke", MagicMock(side_effect=lambda obj, method, args: None))
        return mock_uno

    def _make_list_para(self, text="• item", level=0, list_id="list1", is_number=True):
        """Create a mock paragraph that uses NumberingRules."""
        para = MagicMock()
        props = {
            "NumberingIsNumber": is_number,
            "NumberingLevel": level,
            "ListId": list_id,
        }
        para.getPropertyValue.side_effect = lambda name: props[name]
        para.getString.return_value = text

        rule_prop_left = MagicMock()
        rule_prop_left.Name = "LeftMargin"
        rule_prop_left.Value = 635

        rule_prop_flo = MagicMock()
        rule_prop_flo.Name = "FirstLineOffset"
        rule_prop_flo.Value = -635

        rule_prop_other = MagicMock()
        rule_prop_other.Name = "BulletChar"
        rule_prop_other.Value = "\u2022"

        rules = MagicMock()
        rules.getByIndex.return_value = [rule_prop_left, rule_prop_flo, rule_prop_other]
        props["NumberingRules"] = rules

        return para, rules

    def _make_body_range(self, paragraphs):
        """Create a mock body_range whose createEnumeration yields paragraphs."""
        enum = MagicMock()
        enum.hasMoreElements.side_effect = [True] * len(paragraphs) + [False]
        enum.nextElement.side_effect = paragraphs
        body_range = MagicMock()
        body_range.createEnumeration.return_value = enum
        return body_range

    def test_tightens_list_paragraph(self, _mock_uno_helpers):
        para, rules = self._make_list_para(level=0)
        body_range = self._make_body_range([para])

        _tighten_list_indent(body_range)

        _mock_uno_helpers.invoke.assert_called_once()

    def test_skips_non_list_paragraph(self, _mock_uno_helpers):
        para, _ = self._make_list_para(is_number=False)
        body_range = self._make_body_range([para])

        _tighten_list_indent(body_range)

        _mock_uno_helpers.invoke.assert_not_called()

    def test_deduplicates_by_list_id_and_level(self, _mock_uno_helpers):
        para1, _ = self._make_list_para(text="item 1", level=0, list_id="same")
        para2, _ = self._make_list_para(text="item 2", level=0, list_id="same")
        body_range = self._make_body_range([para1, para2])

        _tighten_list_indent(body_range)

        assert _mock_uno_helpers.invoke.call_count == 1

    def test_processes_different_levels(self, _mock_uno_helpers):
        para1, _ = self._make_list_para(level=0, list_id="L1")
        para2, _ = self._make_list_para(level=1, list_id="L1")
        body_range = self._make_body_range([para1, para2])

        _tighten_list_indent(body_range)

        assert _mock_uno_helpers.invoke.call_count == 2


class TestGenericTokensStayInTheTranscript:
    def test_append_and_render_keep_tokens_and_still_import_formatting(self):
        from plugin.chatbot.rich_text_paste import render_messages_to_hidden_doc

        text = "Use List<String>, write <user@example.com>, see <https://example.com/a>."
        doc = MockDoc()
        with patch("plugin.writer.html_import.insert_html_fragment_at_cursor") as mock_insert:
            ok, _added = append_rich_text_with_span(doc, text, role="assistant")
        assert ok is True
        mock_insert.assert_not_called()
        content = doc.getText().getString()
        assert "List<String>" in content
        assert "<user@example.com>" in content
        assert "<https://example.com/a>" in content

        doc = MockDoc()
        with patch("plugin.writer.html_import.insert_html_fragment_at_cursor") as mock_insert:
            render_messages_to_hidden_doc(doc, [("assistant", text)])
        mock_insert.assert_not_called()
        rendered = doc.getText().getString()
        assert "List<String>" in rendered
        assert "<user@example.com>" in rendered
        assert "<https://example.com/a>" in rendered

        doc = MockDoc()
        with patch("plugin.writer.html_import.insert_html_fragment_at_cursor") as mock_insert:
            append_rich_text_with_span(doc, "<b>bold</b> and <i>italic</i> <script>x</script>", role="assistant")
        mock_insert.assert_called_once()


class TestChatTypography:
    """Tests for shared sidebar chat typography helpers."""

    def test_typography_helpers_write_expected_properties(self):
        target = MagicMock()
        apply_chat_char_props(target, bg_color=0xABCDEF)
        assert target.CharFontName == CHAT_FONT_NAME
        assert target.CharBackColor == 0xABCDEF

        portion = MagicMock()
        portion.CharFontName = "Times New Roman"
        portion.CharFontNameAsian = "Times New Roman"
        portion.CharFontNameComplex = "Times New Roman"
        portion.CharHeight = 18.0
        portion.CharWeight = 0.0
        normalize_portion_font(portion)
        assert portion.CharFontName == CHAT_FONT_NAME
        assert portion.CharFontNameAsian == CHAT_FONT_NAME
        assert portion.CharFontNameComplex == CHAT_FONT_NAME
        assert portion.CharHeight != 18.0
        assert portion.CharWeight != 0.0

        cursor = MagicMock()
        apply_rich_control_para_margins(cursor)
        assert isinstance(cursor.ParaLeftMargin, int)
        assert isinstance(cursor.ParaRightMargin, int)
        assert cursor.ParaFirstLineIndent == 0
        assert cursor.ParaTopMargin == 0
        assert cursor.ParaBottomMargin == 0
        assert cursor.ParaTabStops == ()

    def test_configure_hidden_writer_for_chat(self):
        from plugin.chatbot.rich_text_paste import configure_hidden_writer_for_chat

        std_para = MagicMock()
        para_styles = MagicMock()
        para_styles.hasByName.return_value = True
        para_styles.getByName.return_value = std_para
        style_families = MagicMock()
        style_families.hasByName.return_value = True
        style_families.getByName.return_value = para_styles
        cursor = MagicMock()
        text = MagicMock()
        text.createTextCursor.return_value = cursor
        doc = MagicMock()
        doc.getStyleFamilies.return_value = style_families
        doc.getText.return_value = text

        configure_hidden_writer_for_chat(doc)

        assert std_para.CharFontName == CHAT_FONT_NAME


class TestChatThemeAndImporter:
    """Test suite for ChatTheme and HiddenDocHTMLImporter classes."""

    def test_chat_theme_resolution(self):
        style_window = MagicMock()
        style_settings = MagicMock()
        style_settings.FieldColor = 0x1E1E1E
        style_window.StyleSettings = style_settings

        theme = ChatTheme.resolve(style_window=style_window)
        assert theme.bg_color == 0x1E1E1E
        assert theme.user_color == 0x60A5FA
        assert theme.assistant_color == 0xE2E8F0


def test_render_calc_cell_refs_html():
    from plugin.calc.navigation import WRITERAGENT_CELL_URL_PREFIX

    text = (
        '<p>See <a href="cell://B2">B2</a> and <a href=\'cell://Sheet1.C3\'>C3</a> '
        'and <a href="cell://Orders!A1">A1</a>.</p>'
    )
    out = render_calc_cell_refs(text)
    assert f'href="{WRITERAGENT_CELL_URL_PREFIX}B2"' in out
    assert f"href='{WRITERAGENT_CELL_URL_PREFIX}Sheet1.C3'" in out
    assert f'href="{WRITERAGENT_CELL_URL_PREFIX}Orders.A1"' in out
    assert 'href="cell://' not in out.lower()
    assert "href='cell://" not in out.lower()


def test_render_calc_cell_refs_quoted_sheet():
    from plugin.calc.navigation import WRITERAGENT_CELL_URL_PREFIX

    out = render_calc_cell_refs('<p><a href="cell://\'Q1-2026\'.B2">x</a></p>')
    assert f'href="{WRITERAGENT_CELL_URL_PREFIX}Q1-2026.B2"' in out

    out_space = render_calc_cell_refs('<p><a href="cell://\'Data Sheet\'.A1">y</a></p>')
    assert f'href="{WRITERAGENT_CELL_URL_PREFIX}Data Sheet.A1"' in out_space

    out_single = render_calc_cell_refs("<p><a href='cell://B2'>z</a></p>")
    assert f"href='{WRITERAGENT_CELL_URL_PREFIX}B2'" in out_single


def test_render_calc_cell_refs_special_sheet_names():
    from plugin.calc.navigation import WRITERAGENT_CELL_URL_PREFIX

    sheets = ("Sheet1", "Bob's list", "v1.2", "Sales&region", '5" list')
    text = (
        '<p><a href="cell://Bob\'s list.B1">a</a> '
        '<a href="cell://Bob&#x27;s list.B1">b</a> '
        '<a href="cell://v1.2.B1">c</a> '
        "<a href='cell://v1.2.B1'>d</a> "
        '<a href="cell://Sales&amp;region.B1">g</a> '
        '<a href="cell://5&quot; list.B1">h</a> '
        '<a href="cell://Unknown\'s.B1">e</a> '
        '<a href="cell://u1.2.B1">f</a></p>'
    )
    out = render_calc_cell_refs(text, sheets)
    assert out.count(f'href="{WRITERAGENT_CELL_URL_PREFIX}\'Bob\'\'s list\'.B1"') == 2
    assert out.count(f'href="{WRITERAGENT_CELL_URL_PREFIX}\'v1.2\'.B1"') == 2
    assert f'href="{WRITERAGENT_CELL_URL_PREFIX}Sales&amp;region.B1"' in out
    assert f'href="{WRITERAGENT_CELL_URL_PREFIX}5&quot; list.B1"' in out
    assert 'href="cell://Unknown\'s.B1"' in out
    assert 'href="cell://u1.2.B1"' in out


def test_render_calc_cell_refs_passthrough():
    assert render_calc_cell_refs("no links here") == "no links here"
    assert render_calc_cell_refs("") == ""


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        ("<p>See Sheet1.B2</p>", '<p>See <a href="cell://Sheet1.B2">Sheet1.B2</a></p>'),
        ("<p>See Sheet1!B2</p>", '<p>See <a href="cell://Sheet1.B2">Sheet1!B2</a></p>'),
        ("<p>See 'My Sheet'.C3</p>", '<p>See <a href="cell://My Sheet.C3">\'My Sheet\'.C3</a></p>'),
        ("<p>See 'My Sheet'!C3</p>", '<p>See <a href="cell://My Sheet.C3">\'My Sheet\'!C3</a></p>'),
        ("<p>Cell $A$1 and $B2</p>", '<p>Cell <a href="cell://A1">$A$1</a> and <a href="cell://B2">$B2</a></p>'),
        ("<p>Range A1:B5</p>", '<p>Range <a href="cell://A1:B5">A1:B5</a></p>'),
        ("<p>Range Orders.A1:H500</p>", '<p>Range <a href="cell://Orders.A1:H500">Orders.A1:H500</a></p>'),
        ("<p>Abs $Sheet1.$A$1:$B$5</p>", '<p>Abs <a href="cell://Sheet1.A1:B5">$Sheet1.$A$1:$B$5</a></p>'),
        ("<p>Same Sheet1.A1:Sheet1.B5</p>", '<p>Same <a href="cell://Sheet1.A1:B5">Sheet1.A1:Sheet1.B5</a></p>'),
        ("<p>See Données.C3</p>", '<p>See <a href="cell://Données.C3">Données.C3</a></p>'),
        ("<p>See sheet1.B2</p>", '<p>See <a href="cell://sheet1.B2">sheet1.B2</a></p>'),
        ("<p>'O''Brien'.A1</p>", '<p><a href="cell://\'O\'\'Brien\'.A1">\'O\'\'Brien\'.A1</a></p>'),
        ("<p>See Bob's list.B1</p>", '<p>See <a href="cell://\'Bob\'\'s list\'.B1">Bob\'s list.B1</a></p>'),
        ("<p>See 'Bob's list'.B1</p>", '<p>See <a href="cell://\'Bob\'\'s list\'.B1">\'Bob\'s list\'.B1</a></p>'),
        ("<p>See v1.2.B1</p>", '<p>See <a href="cell://\'v1.2\'.B1">v1.2.B1</a></p>'),
        ("<p>See 'v1.2'.B1</p>", '<p>See <a href="cell://\'v1.2\'.B1">\'v1.2\'.B1</a></p>'),
        ("<p>See v1.2.A1:v1.2.B5</p>", '<p>See <a href="cell://\'v1.2\'.A1:B5">v1.2.A1:v1.2.B5</a></p>'),
        (
            "<p>See Bob's list.A1:Bob's list.B5</p>",
            '<p>See <a href="cell://\'Bob\'\'s list\'.A1:B5">Bob\'s list.A1:Bob\'s list.B5</a></p>',
        ),
    ],
)
def test_link_plain_cell_refs_links_qualified_absolute_and_ranges(html, expected):
    sheets = ("Sheet1", "My Sheet", "Orders", "Données", "O'Brien", "Bob's list", "v1.2")
    assert link_plain_cell_refs(html, sheets) == expected


@pytest.mark.parametrize(
    "html",
    [
        "<p>MP3 and H2O and an A1 grade</p>",
        "<p>version 1.2.3 and v2.A1x</p>",
        "<p>song.mp3, Python3.11, e.g. B2</p>",
        "<p>US$100, A$50, C$20</p>",
        "<p>John 3:16 at 10:30</p>",
        '<p><a href="cell://Sheet1.B2">Sheet1.B2</a> <code>$A$1</code> <pre>A1:B5</pre></p>',
        "<p>https://x.com/data.B2 and user@Sheet1.A1</p>",
        "<p>A1:B2:C3 and Sheet1.A1.foo and LOG10(A1)</p>",
        "<p>R&amp;D.A1</p>",
        "<p>Sheet1.ZZZZ9 and A1:ZZZ9</p>",
        '<p title="Sheet1.A1">ok</p>',
        "Plain Sheet1.B2 and $A$1 and A1:B5 with no tags",
        "<p>file.MP3, Q1.FY24, Sheet9.B2</p>",
        "<p>See Unknown's.B1 and u1.2.B1</p>",
        "<p>See section a1:b2 and v1.2.b1</p>",
        "<p>$x.C3</p>",
    ],
)
def test_link_plain_cell_refs_leaves_prose_alone(html):
    sheets = ("Sheet1", "My Sheet", "Orders", "Données", "O'Brien", "Bob's list", "v1.2", "$x")
    assert link_plain_cell_refs(html, sheets) == html


def test_link_plain_cell_refs_feeds_existing_link_pipeline():
    from plugin.chatbot.rich_text_paste import extract_cell_links_from_html

    sheets = ("My Sheet", "O'Brien", "Bob's list", "v1.2")
    linked = link_plain_cell_refs("<p>See 'My Sheet'.C3, 'O''Brien'.A1, Bob's list.B1, v1.2.B1, and A1:B5</p>", sheets)
    pairs = extract_cell_links_from_html(render_calc_cell_refs(linked, sheets))
    assert pairs == [
        ("'My Sheet'.C3", "My Sheet.C3"),
        ("'O''Brien'.A1", "'O''Brien'.A1"),
        ("Bob's list.B1", "'Bob''s list'.B1"),
        ("v1.2.B1", "'v1.2'.B1"),
        ("A1:B5", "A1:B5"),
    ]


class TestStripLegacyAiLabel:
    def test_strips_ai_prefix(self):
        assert strip_legacy_ai_label("AI: Hello") == "Hello"
        assert strip_legacy_ai_label("  ai:  Hello") == "Hello"

    def test_leaves_user_text(self):
        assert strip_legacy_ai_label("You: hi") == "You: hi"
