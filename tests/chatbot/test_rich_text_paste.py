# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
"""Unit tests for plugin.chatbot.rich_text_paste."""

from contextlib import ExitStack, contextmanager
import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from plugin.chatbot import rich_text_paste as rich_text_paste_module
from plugin.chatbot.rich_text import ChatTheme
from tests.harness.strip_bundle import is_release_build, module_source_contains
from plugin.chatbot.rich_text_paste import (
    _cell_width_em,
    _column_width_twips,
    _copy_formatted_from_hidden_doc_to_control,
    _text_table_cell_rows,
    _is_writer_text_table,
    _list_prefix_for_paragraph,
    _max_column_ems,
    plain_fallback_text,
    _resolve_portion_char_color,
    _TABLE_V_PAD_MM100,
    _tab_stop_positions_twips,
    append_formatted_rows,
    append_formatted_row,
    cell_links_for_rows,
    extract_cell_links_from_html,
    paint_message_items,
    portion_cell_href,
    portion_looks_like_cell_link,
)


@contextmanager
def _immediate_focus(_ctx, _restore=None, **_kwargs):
    yield



def _uno_enum(items):
    remaining = list(items)
    enum = MagicMock()
    enum.hasMoreElements.side_effect = lambda: bool(remaining)
    enum.nextElement.side_effect = lambda: remaining.pop(0)
    return enum


def _body_table(cells: list[list[str]]):
    table = MagicMock()
    table.supportsService.side_effect = lambda name: name == "com.sun.star.text.TextTable"
    table.createEnumeration.side_effect = RuntimeError("TextTable has no text portions")
    n_rows = len(cells)
    n_cols = len(cells[0]) if cells else 0
    table.getRows.return_value.getCount.return_value = n_rows
    table.getColumns.return_value.getCount.return_value = n_cols

    def _cell(col, row):
        cell = MagicMock()
        cell.getString.return_value = cells[row][col]
        return cell

    table.getCellByPosition.side_effect = _cell
    return table


def _portion(txt, color=-1, font="Liberation Sans", height=10.0, weight=100.0, href="", underline=0):
    p = MagicMock()
    p.getString.return_value = txt
    p.CharColor = color
    p.CharFontName = font
    p.CharHeight = height
    p.CharWeight = weight
    p.HyperLinkURL = href
    p.CharUnderline = underline
    return p


def _para(portions, fallback_text=None):
    p = MagicMock()
    p.supportsService.return_value = False
    p.getPropertyValue.return_value = None
    p.createEnumeration.return_value = _uno_enum(portions)
    if fallback_text is not None:
        p.getString.return_value = fallback_text
    return p


@contextmanager
def _copy_patches(
    theme=None,
    *,
    text_len=0,
    len_side_effect=None,
    insert_side_effect=None,
):
    if theme is None:
        theme = ChatTheme(0, 1, 2)
    len_kw = {"side_effect": len_side_effect} if len_side_effect is not None else {"return_value": text_len}
    insert_kw = {"side_effect": insert_side_effect} if insert_side_effect is not None else {}
    with ExitStack() as stack:
        stack.enter_context(patch("plugin.chatbot.rich_text_paste.focus_preserved", _immediate_focus))
        stack.enter_context(patch("plugin.chatbot.rich_text_paste.ChatTheme.resolve", return_value=theme))
        stack.enter_context(patch("plugin.chatbot.rich_text_paste._rich_control_bg_color", return_value=0))
        mock_len = stack.enter_context(patch("plugin.chatbot.rich_text_paste.get_control_text_length", **len_kw))
        stack.enter_context(patch("plugin.chatbot.rich_text_paste.apply_rich_control_para_margins"))
        stack.enter_context(patch("plugin.chatbot.rich_text_paste.scroll_rich_to_tail"))
        stack.enter_context(patch("plugin.chatbot.rich_text_paste.insert_string_at_rich_cursor", **insert_kw))
        yield mock_len


class TestPastePortionColor:
    def test_resolve_portion_char_color_uses_role_prefix_and_explicit_color(self):
        user = 0x2A6099
        assistant = 0x1E293B
        theme = ChatTheme(0, user, assistant)
        auto_portion = MagicMock(CharColor=-1)
        assert _resolve_portion_char_color(auto_portion, "You: hi", theme, "user") == user
        assert _resolve_portion_char_color(auto_portion, "Assistant: hi", theme, "assistant") == assistant
        with patch("plugin.chatbot.rich_text_paste._", side_effect=lambda message: "アシスタント:" if message == "Assistant:" else message):
            assert _resolve_portion_char_color(auto_portion, "アシスタント: hi", theme, "assistant") == assistant
        assert _resolve_portion_char_color(auto_portion, "body", theme, "user") == user
        assert _resolve_portion_char_color(auto_portion, "plain", theme, "assistant") == assistant
        assert _resolve_portion_char_color(MagicMock(CharColor=0xFF0000), "alert", theme, "assistant") == 0xFF0000
        assert _resolve_portion_char_color(MagicMock(CharColor=0x0000FF), "x", theme, "assistant") == 0x0000FF

    def test_copy_loop_tracks_role_for_automatic_colors_and_tables(self):
        p1 = _para([_portion("You: "), _portion("hello")])
        tbl = _body_table([["user_cell"]])
        p2 = _para([_portion("error alert", color=0xFF0000)])
        p3 = _para([_portion("Assistant: "), _portion("hi")])

        src_doc = MagicMock()
        src_doc.getText.return_value.createEnumeration.return_value = _uno_enum([p1, tbl, p2, p3])

        control = MagicMock()
        model = MagicMock()
        model.createTextCursor.return_value = MagicMock()
        control.getModel.return_value = model

        written: list[tuple[str, Any]] = []
        def _capture(_model, _cursor, text, char_color=None, **_kw):
            written.append((text, char_color))

        user_color = 0x2A6099
        assistant_color = 0x1E293B
        theme = ChatTheme(0, user_color, assistant_color)

        with _copy_patches(theme, insert_side_effect=_capture):
            reason = _copy_formatted_from_hidden_doc_to_control(
                src_doc, control, MagicMock(), role="assistant",
            )

        assert reason is None
        writes_dict = {txt: color for txt, color in written}
        assert writes_dict.get("You: ") == user_color
        assert writes_dict.get("hello") == user_color
        assert writes_dict.get("user_cell") == user_color
        assert writes_dict.get("error alert") == 0xFF0000
        assert writes_dict.get("Assistant: ") == assistant_color
        assert writes_dict.get("hi") == assistant_color

    def test_copy_loop_recolors_only_from_exact_role_label_portion(self):
        def _run_copy(portions, start_role="assistant"):
            src_doc = MagicMock()
            src_doc.getText.return_value.createEnumeration.return_value = _uno_enum([_para(portions)])
            control = MagicMock()
            model = MagicMock()
            model.createTextCursor.return_value = MagicMock()
            control.getModel.return_value = model
            written: list[tuple[str, Any]] = []

            def _capture(_model, _cursor, text, char_color=None, **_kw):
                written.append((text, char_color))

            theme = ChatTheme(0, 0x2A6099, 0x1E293B)
            with _copy_patches(theme, insert_side_effect=_capture):
                reason = _copy_formatted_from_hidden_doc_to_control(
                    src_doc, control, MagicMock(), role=start_role,
                )
            assert reason is None
            return written

        user_color = 0x2A6099
        assistant_color = 0x1E293B

        written = _run_copy([_portion("You: "), _portion("Assistant: hello")], start_role="assistant")
        writes_dict = {txt: color for txt, color in written}
        assert writes_dict.get("You: ") == user_color
        assert writes_dict.get("Assistant: hello") == user_color

        written_mirror = _run_copy([_portion("Assistant: "), _portion("You: quoted")], start_role="user")
        writes_mirror_dict = {txt: color for txt, color in written_mirror}
        assert writes_mirror_dict.get("Assistant: ") == assistant_color
        assert writes_mirror_dict.get("You: quoted") == assistant_color

        with patch("plugin.chatbot.rich_text_paste._", side_effect=lambda message: "アシスタント:" if message == "Assistant:" else message):
            written_ja = _run_copy([_portion("アシスタント:"), _portion("body")], start_role="user")
            writes_ja_dict = {txt: color for txt, color in written_ja}
            assert writes_ja_dict.get("アシスタント:") == assistant_color
            assert writes_ja_dict.get("body") == assistant_color

            written_ja_hi = _run_copy([_portion("アシスタント: hi")], start_role="user")
            writes_ja_hi_dict = {txt: color for txt, color in written_ja_hi}
            assert writes_ja_hi_dict.get("アシスタント: hi") == user_color



class TestEnsureBlankLineAfterTail:
    def test_does_not_insert_when_text_already_ends_with_blank_line(self):
        from plugin.chatbot.rich_text_paste import ensure_blank_line_after_tail

        control = MagicMock()
        model = MagicMock()
        cursor = MagicMock()
        model.createTextCursor.return_value = cursor
        control.getModel.return_value = model

        model.Text = "already\n\n"
        with patch("plugin.chatbot.rich_text_paste.insert_string_at_rich_cursor") as mock_insert:
            ensure_blank_line_after_tail(control)
            mock_insert.assert_not_called()

        model.Text = "needs gap"
        with patch("plugin.chatbot.rich_text_paste.insert_string_at_rich_cursor") as mock_insert:
            ensure_blank_line_after_tail(control)
            mock_insert.assert_called_once_with(model, cursor, "\n\n")

        model.Text = "already\n"
        with patch("plugin.chatbot.rich_text_paste.insert_string_at_rich_cursor") as mock_insert:
            ensure_blank_line_after_tail(control)
            mock_insert.assert_called_once_with(model, cursor, "\n")

    def test_plain_append_respects_existing_newlines(self):
        from plugin.chatbot.rich_text_paste import plain_append_messages

        control = MagicMock()
        model = MagicMock()
        cursor = MagicMock()
        model.createTextCursor.return_value = cursor
        control.getModel.return_value = model

        model.Text = "needs gap"
        inserted = []
        with patch("plugin.chatbot.rich_text_paste.insert_string_at_rich_cursor", side_effect=lambda m, c, s, **kw: inserted.append(s)):
            plain_append_messages(control, [("user", "next")], MagicMock(), MagicMock())
        assert inserted[0] == "\n\n"

        model.Text = "already\n"
        inserted.clear()
        with patch("plugin.chatbot.rich_text_paste.insert_string_at_rich_cursor", side_effect=lambda m, c, s, **kw: inserted.append(s)):
            plain_append_messages(control, [("user", "next")], MagicMock(), MagicMock())
        assert inserted[0] == "\n"

        model.Text = "already\n\n"
        inserted.clear()
        with patch("plugin.chatbot.rich_text_paste.insert_string_at_rich_cursor", side_effect=lambda m, c, s, **kw: inserted.append(s)):
            plain_append_messages(control, [("user", "next")], MagicMock(), MagicMock())
        assert inserted[0] == "You: "

    def test_plain_append_sets_char_back_color_on_rows_and_separators(self):
        from plugin.chatbot.rich_text_paste import plain_append_messages

        control = MagicMock()
        model = MagicMock(Text="", BackgroundColor=0xF3F4F6)
        cursor = MagicMock(CharBackColor=None)
        model.createTextCursor.return_value = cursor
        control.getModel.return_value = model

        recorded: list[tuple[str, Any]] = []

        def record_insert(_model, cur, text, **_kw):
            recorded.append((text, cur.CharBackColor))
            cur.CharBackColor = None

        with patch("plugin.chatbot.rich_text_paste.ChatTheme.resolve", return_value=ChatTheme(0x112233, 0x445566, 0x778899)), \
             patch("plugin.chatbot.rich_text_paste.insert_string_at_rich_cursor", side_effect=record_insert):
            wrote = plain_append_messages(
                control,
                [("user", "hello"), ("assistant", "world")],
                MagicMock(),
                MagicMock(),
            )

        assert wrote is True
        assert recorded == [
            ("You: ", 0xF3F4F6),
            ("hello", 0xF3F4F6),
            ("\n\n", 0xF3F4F6),
            ("Assistant: ", 0xF3F4F6),
            ("world", 0xF3F4F6),
        ]


class TestPaintRethemesAfterClear:
    """Clear and history restore start from an empty control. EditEngine drops the
    chat font and CharBackColor then, and the theme may have changed since creation."""

    def test_plain_paint_rethemes_the_control_after_clearing_it(self):
        control = MagicMock()
        model = MagicMock(Text="")
        control.getModel.return_value = model
        style_window = MagicMock()
        calls = []

        with (
            patch("plugin.chatbot.rich_text_paste.clear_control", side_effect=lambda c: calls.append("clear")),
            patch(
                "plugin.chatbot.rich_text_paste.apply_rich_control_style_defaults",
                side_effect=lambda c, style_window=None: calls.append(("retheme", style_window)),
            ),
            patch(
                "plugin.chatbot.rich_text_paste.plain_append_messages",
                side_effect=lambda *a, **k: calls.append("plain") or True,
            ),
            patch("plugin.chatbot.rich_text_paste.force_rich_full_reformat"),
            patch("plugin.chatbot.rich_text_paste.scroll_rich_to_tail"),
        ):
            paint_message_items(MagicMock(), control, [("assistant", "AI: hello")], style_window=style_window)

        assert calls == ["clear", ("retheme", style_window), "plain"]

    def test_empty_paint_also_rethemes(self):
        control = MagicMock()
        style_window = MagicMock()
        calls = []
        with (
            patch("plugin.chatbot.rich_text_paste.clear_control", side_effect=lambda c: calls.append("clear")),
            patch(
                "plugin.chatbot.rich_text_paste.apply_rich_control_style_defaults",
                side_effect=lambda c, style_window=None: calls.append("retheme"),
            ),
        ):
            assert paint_message_items(MagicMock(), control, [], style_window=style_window) is True
        assert calls == ["clear", "retheme"]

    def test_replace_control_with_plain_clears_and_rethemes(self):
        from plugin.chatbot.rich_text_paste import _replace_control_with_plain

        control = MagicMock()
        style_window = MagicMock()
        calls = []
        with (
            patch("plugin.chatbot.rich_text_paste.clear_control", side_effect=lambda c: calls.append("clear")),
            patch(
                "plugin.chatbot.rich_text_paste.apply_rich_control_style_defaults",
                side_effect=lambda c, style_window=None: calls.append(("retheme", style_window)),
            ),
            patch(
                "plugin.chatbot.rich_text_paste.plain_append_messages",
                side_effect=lambda *a, **k: calls.append("plain") or True,
            ),
        ):
            _replace_control_with_plain(control, [("assistant", "hi")], MagicMock(), style_window)

        assert calls == ["clear", ("retheme", style_window), "plain"]

    def test_paint_message_items_logs_theme_once_per_call(self, caplog):
        control = MagicMock()
        control.getModel.return_value = MagicMock(Text="", BackgroundColor=0xE4E5E6)
        style_window = SimpleNamespace(StyleSettings=SimpleNamespace(FieldColor=0xFFFFFF, DialogColor=0xEFF0F1))

        with caplog.at_level(logging.DEBUG, logger="plugin.chatbot.rich_text_control"):
            with (
                patch("plugin.chatbot.rich_text_paste.clear_control"),
                patch("plugin.chatbot.rich_text_paste.apply_rich_control_style_defaults"),
                patch("plugin.chatbot.rich_text_paste.plain_append_messages", return_value=True),
                patch("plugin.chatbot.rich_text_paste.force_rich_full_reformat"),
                patch("plugin.chatbot.rich_text_paste.scroll_rich_to_tail"),
                patch("plugin.chatbot.rich_text_paste.create_hidden_html_writer", return_value=None),
            ):
                paint_message_items(MagicMock(), control, [], style_window=style_window)
                paint_message_items(MagicMock(), control, [("assistant", "plain")], style_window=style_window)
                paint_message_items(MagicMock(), control, [("assistant", "<p>html</p>")], style_window=style_window)

        theme_records = [r for r in caplog.records if "chat theme paint:" in r.getMessage()]
        assert len(theme_records) == 3

    def test_plain_paint_exception_falls_back_to_replace_control_with_plain(self):
        control = MagicMock()
        control.getModel.return_value = MagicMock(Text="", BackgroundColor=0xE4E5E6)
        style_window = MagicMock()
        plain_calls = []

        def flaky_plain(*_args, **_kwargs):
            plain_calls.append(len(plain_calls))
            if len(plain_calls) == 1:
                raise RuntimeError("plain paint boom")
            return True

        with (
            patch("plugin.chatbot.rich_text_paste.clear_control"),
            patch("plugin.chatbot.rich_text_paste.apply_rich_control_style_defaults"),
            patch("plugin.chatbot.rich_text_paste.plain_append_messages", side_effect=flaky_plain),
        ):
            assert paint_message_items(MagicMock(), control, [("assistant", "hello")], style_window=style_window) is True

        assert plain_calls == [0, 1]


class TestAppendRichTextViaClipboard:
    def test_plain_insert_skips_hidden_writer(self):
        control = MagicMock()
        model = MagicMock(Text="")
        cursor = MagicMock()
        model.createTextCursor.return_value = cursor
        control.getModel.return_value = model
        ctx = MagicMock()
        inserts = []

        def record_insert(_model, _cursor, text, char_color=None, bold=None, **_k):
            inserts.append((text, bold))

        with patch("plugin.chatbot.rich_text_paste.create_hidden_html_writer") as mock_create, \
             patch("plugin.chatbot.rich_text_paste.insert_string_at_rich_cursor", side_effect=record_insert), \
             patch("plugin.chatbot.rich_text_paste.get_control_text_length", return_value=15):
            ok = append_formatted_row(
                ctx,
                control,
                "hello",
                role="user",
            )

        assert ok is True
        mock_create.assert_not_called()
        assert any(txt.startswith("You:") and bold is True for txt, bold in inserts)

    def test_trailing_break_restores_through_the_frame_session_callback(self):
        """BUG A fix 3: the paint path's focus_preserved must use the gated callback."""
        control = MagicMock()
        control.getModel.return_value = MagicMock(Text="")
        query = MagicMock(name="query")
        restore_focus = MagicMock(name="restore_focus")
        calls: list[tuple[object, dict]] = []

        @contextmanager
        def _recording_focus(_ctx, restore=None, **kwargs):
            calls.append((restore, kwargs))
            yield

        with patch("plugin.chatbot.rich_text_paste.create_hidden_html_writer", return_value=MagicMock()), \
             patch("plugin.chatbot.rich_text_paste.configure_hidden_writer_for_chat"), \
             patch("plugin.chatbot.rich_text_paste.append_rich_text_with_span", return_value=(True, "You: hello")), \
             patch("plugin.chatbot.rich_text_paste._copy_formatted_from_hidden_doc_to_control", return_value=None), \
             patch("plugin.chatbot.rich_text_paste.get_control_text_length", return_value=1), \
             patch("plugin.chatbot.rich_text_paste.scroll_rich_to_tail"), \
             patch("plugin.chatbot.rich_text_paste.focus_preserved", _recording_focus), \
             patch("plugin.chatbot.rich_text_paste.ensure_blank_line_after_tail"):
            append_formatted_row(
                MagicMock(), control, "<p>hello</p>", role="user", restore=query, restore_focus=restore_focus,
            )

        assert calls, "user row should restore focus around the trailing break"
        assert all(kwargs.get("restore_focus") is restore_focus for _restore, kwargs in calls)

    def test_not_success_when_later_element_skipped(self):
        control = MagicMock()
        model = MagicMock()
        model.Text = ""
        model.createTextCursor.return_value = MagicMock()
        control.getModel.return_value = model
        ctx = MagicMock()
        doc = MagicMock()
        good = _body_paragraph("kept")
        bad = MagicMock()
        bad.supportsService.return_value = False
        bad.getPropertyValue.return_value = None
        bad.createEnumeration.side_effect = RuntimeError("portion enum failed")
        bad.getString.side_effect = RuntimeError("getString failed")
        doc.getText.return_value.createEnumeration.return_value = _uno_enum([good, bad])
        theme = ChatTheme(0, 1, 2)
        inserted: list[str] = []

        def _capture(_model, _cursor, text, char_color=None, **kwargs):
            inserted.append(text)

        with patch("plugin.chatbot.rich_text_paste.create_hidden_html_writer", return_value=doc), \
             patch("plugin.chatbot.rich_text_paste.configure_hidden_writer_for_chat"), \
             patch("plugin.chatbot.rich_text_paste.append_rich_text_with_span", return_value=(True, "Assistant: Hi")), \
             patch("plugin.chatbot.rich_text_paste.process_events_to_idle"), \
             _copy_patches(theme, text_len=1, insert_side_effect=_capture):
            ok = append_formatted_row(ctx, control, "<p>Hi</p>", role="assistant")

        assert ok is False
        assert "kept" in inserted
        bad.createEnumeration.assert_called()

    def test_element_enum_error_before_insert_degrades_to_plain_string(self):
        control = MagicMock()
        model = MagicMock()
        model.Text = ""
        model.createTextCursor.return_value = MagicMock()
        control.getModel.return_value = model
        ctx = MagicMock()
        doc = MagicMock()
        bad = MagicMock()
        bad.supportsService.return_value = False
        bad.getPropertyValue.return_value = None
        bad.createEnumeration.side_effect = RuntimeError("portion enum failed")
        bad.getString.return_value = "plain"
        good = _body_paragraph("kept")
        doc.getText.return_value.createEnumeration.return_value = _uno_enum([bad, good])
        theme = ChatTheme(0, 1, 2)
        inserted: list[str] = []

        def _capture(_model, _cursor, text, char_color=None, **kwargs):
            inserted.append(text)

        with patch("plugin.chatbot.rich_text_paste.create_hidden_html_writer", return_value=doc), \
             patch("plugin.chatbot.rich_text_paste.configure_hidden_writer_for_chat"), \
             patch("plugin.chatbot.rich_text_paste.append_rich_text_with_span", return_value=(True, "Assistant: Hi")), \
             patch("plugin.chatbot.rich_text_paste.process_events_to_idle"), \
             _copy_patches(theme, text_len=1, insert_side_effect=_capture):
            ok = append_formatted_row(ctx, control, "<p>Hi</p>", role="assistant")

        assert ok is True
        assert "plain" in inserted
        assert "kept" in inserted

    def test_not_success_when_exception_in_copy_loop(self):
        control = MagicMock()
        model = MagicMock()
        model.Text = ""
        model.createTextCursor.return_value = MagicMock()
        control.getModel.return_value = model
        ctx = MagicMock()
        doc = MagicMock()
        good = _body_paragraph("kept")
        doc.getText.return_value.createEnumeration.return_value = _uno_enum([good])
        theme = ChatTheme(0, 1, 2)

        def _raise_on_insert(*args, **kwargs):
            raise RuntimeError("insert failed")

        with patch("plugin.chatbot.rich_text_paste.create_hidden_html_writer", return_value=doc), \
             patch("plugin.chatbot.rich_text_paste.configure_hidden_writer_for_chat"), \
             patch("plugin.chatbot.rich_text_paste.append_rich_text_with_span", return_value=(True, "Assistant: Hi")), \
             patch("plugin.chatbot.rich_text_paste.process_events_to_idle"), \
             _copy_patches(theme, text_len=1, insert_side_effect=_raise_on_insert):
            ok = append_formatted_row(ctx, control, "<p>Hi</p>", role="assistant")

        assert ok is False

class TestHistoryMessageBatching:

    def test_append_formatted_rows_renders_all_messages_in_one_hidden_doc(self):
        control = MagicMock()
        control.getModel.return_value = MagicMock(Text="")
        ctx = MagicMock()
        doc = MagicMock()
        items = [("user", f"<p>msg{i}</p>") for i in range(10)]

        with patch("plugin.chatbot.rich_text_paste.create_hidden_html_writer", return_value=doc) as mock_create, \
             patch("plugin.chatbot.rich_text_paste.configure_hidden_writer_for_chat"), \
             patch("plugin.chatbot.rich_text_paste.render_messages_to_hidden_doc") as mock_render, \
             patch("plugin.chatbot.rich_text_paste._copy_formatted_from_hidden_doc_to_control", return_value=None), \
             patch("plugin.chatbot.rich_text_paste.get_control_text_length", return_value=0), \
             patch("plugin.chatbot.rich_text_paste.scroll_rich_to_tail"):
            append_formatted_rows(ctx, control, items)

        mock_create.assert_called_once_with(ctx)
        assert mock_render.call_args.args[1] == items
        doc.close.assert_called_once_with(True)

    def test_failed_batch_plain_appends_with_role_prefix(self):
        control = MagicMock()
        model = MagicMock()
        model.Text = "prior"
        model.createTextCursor.return_value = MagicMock()
        control.getModel.return_value = model
        ctx = MagicMock()
        doc = MagicMock()
        items = [("user", "<p>Hello</p>"), ("assistant", "<p>it's done</p>")]
        written: list[tuple[str, Any, Any]] = []
        theme = ChatTheme(0, 1, 2)

        def _capture(_model, _cursor, text, char_color=None, bold=None, **_kw):
            written.append((text, char_color, bold))
            model.Text = (model.Text or "") + text

        with patch("plugin.chatbot.rich_text_paste.create_hidden_html_writer", return_value=doc), \
             patch("plugin.chatbot.rich_text_paste.configure_hidden_writer_for_chat"), \
             patch("plugin.chatbot.rich_text_paste.render_messages_to_hidden_doc"), \
             patch("plugin.chatbot.rich_text_paste._copy_formatted_from_hidden_doc_to_control", return_value="failed"), \
             patch("plugin.chatbot.rich_text_paste.get_control_text_length", return_value=5), \
             patch("plugin.chatbot.rich_text_paste.ChatTheme.resolve", return_value=theme), \
             patch("plugin.chatbot.rich_text_paste.insert_string_at_rich_cursor", side_effect=_capture), \
             patch("plugin.calc.navigation.cell_link_registry.drop_from") as mock_drop:
            append_formatted_rows(ctx, control, items)

        mock_drop.assert_called_once_with(control, 5)
        content_writes = [w for w in written if w[0] != "\n\n"]
        assert content_writes == [("You: ", 1, True), ("Hello", 1, False), ("Assistant: ", 2, True), ("it's done", 2, False)]
        doc.close.assert_called_once_with(True)

    def test_unknown_length_skips_rollback(self):
        control = MagicMock()
        control.getModel.return_value = MagicMock(Text="prior")
        ctx = MagicMock()
        items = [("assistant", "<p>kept</p>")]

        with patch("plugin.chatbot.rich_text_paste.create_hidden_html_writer") as mock_create, \
             patch("plugin.chatbot.rich_text_paste._copy_formatted_from_hidden_doc_to_control") as mock_copy, \
             patch("plugin.chatbot.rich_text_paste.get_control_text_length", return_value=None), \
             patch("plugin.chatbot.rich_text_paste.plain_append_messages") as mock_plain, \
             patch("plugin.chatbot.rich_text_paste.rollback_rich_insert") as mock_rollback:
            append_formatted_rows(ctx, control, items)

        mock_create.assert_not_called()
        mock_copy.assert_not_called()
        mock_rollback.assert_not_called()
        mock_plain.assert_called_once()
        assert mock_plain.call_args.args[1] == items

    def test_append_formatted_rows_tags_left_in_the_hidden_doc_are_not_copied(self):
        control = MagicMock()
        model = MagicMock()
        model.Text = "prior"
        model.createTextCursor.return_value = MagicMock()
        control.getModel.return_value = model
        ctx = MagicMock()
        doc = MagicMock()
        doc.getText.return_value.getString.return_value = "Assistant: <script>alert(1)</script>"

        with patch("plugin.chatbot.rich_text_paste.create_hidden_html_writer", return_value=doc), \
             patch("plugin.chatbot.rich_text_paste.configure_hidden_writer_for_chat"), \
             patch("plugin.chatbot.rich_text_paste.render_messages_to_hidden_doc"), \
             patch("plugin.chatbot.rich_text_paste.get_control_text_length", return_value=5), \
             patch("plugin.chatbot.rich_text_paste.rollback_rich_insert") as mock_rollback, \
             patch("plugin.chatbot.rich_text_paste._copy_formatted_from_hidden_doc_to_control") as mock_copy, \
             patch("plugin.chatbot.rich_text_paste.plain_append_messages") as mock_plain:
            append_formatted_rows(ctx, control, [("assistant", "<p>Hi</p><script>alert(1)</script>")])

        mock_copy.assert_not_called()
        mock_rollback.assert_called_once_with(control, 5)
        mock_plain.assert_called_once()
        doc.close.assert_called_once_with(True)

    def test_append_formatted_row_unknown_length_returns_true_and_plain_appends(self):
        control = MagicMock()
        control.getModel.return_value = MagicMock(Text="prior")
        ctx = MagicMock()

        with patch("plugin.chatbot.rich_text_paste.create_hidden_html_writer") as mock_create, \
             patch("plugin.chatbot.rich_text_paste._copy_formatted_from_hidden_doc_to_control") as mock_copy, \
             patch("plugin.chatbot.rich_text_paste.get_control_text_length", return_value=None), \
             patch("plugin.chatbot.rich_text_paste.plain_append_messages") as mock_plain:
            ok = append_formatted_row(ctx, control, "<p>hello</p>", role="assistant")

        assert ok is True
        mock_create.assert_not_called()
        mock_copy.assert_not_called()
        mock_plain.assert_called_once()

    def test_append_formatted_row_copy_failure_with_known_length_returns_false_and_does_not_plain_append(self):
        control = MagicMock()
        control.getModel.return_value = MagicMock(Text="prior")
        ctx = MagicMock()
        doc = MagicMock()

        with patch("plugin.chatbot.rich_text_paste.create_hidden_html_writer", return_value=doc), \
             patch("plugin.chatbot.rich_text_paste.configure_hidden_writer_for_chat"), \
             patch("plugin.chatbot.rich_text_paste.append_rich_text_with_span", return_value=(True, "Assistant: hello")), \
             patch("plugin.chatbot.rich_text_paste._copy_formatted_from_hidden_doc_to_control", return_value="failed"), \
             patch("plugin.chatbot.rich_text_paste.get_control_text_length", return_value=10), \
             patch("plugin.chatbot.rich_text_paste.rollback_rich_insert") as mock_rollback, \
             patch("plugin.chatbot.rich_text_paste.plain_append_messages") as mock_plain:
            ok = append_formatted_row(ctx, control, "<p>hello</p>", role="assistant")

        assert ok is False
        mock_rollback.assert_called_once_with(control, 10)
        mock_plain.assert_not_called()
        doc.close.assert_called_once_with(True)

    def test_html_import_failure_plain_appends(self):
        control = MagicMock()
        model = MagicMock()
        model.Text = ""
        model.createTextCursor.return_value = MagicMock()
        control.getModel.return_value = model
        ctx = MagicMock()
        doc = MagicMock()

        with patch("plugin.chatbot.rich_text_paste.create_hidden_html_writer", return_value=doc), \
             patch("plugin.chatbot.rich_text_paste.configure_hidden_writer_for_chat"), \
             patch("plugin.chatbot.rich_text_paste.append_rich_text_with_span", return_value=(False, "")), \
             patch("plugin.chatbot.rich_text_paste._copy_formatted_from_hidden_doc_to_control") as mock_copy, \
             patch("plugin.chatbot.rich_text_paste.get_control_text_length", return_value=0), \
             patch("plugin.chatbot.rich_text_paste.plain_append_messages") as mock_plain:
            ok = append_formatted_row(ctx, control, "<p>Hi</p>", role="assistant")

        assert ok is True
        mock_copy.assert_not_called()
        mock_plain.assert_called_once()
        assert mock_plain.call_args.args[1] == [("assistant", "<p>Hi</p>")]
        doc.close.assert_called_once_with(True)

    def test_append_formatted_row_dropped_words_plain_appends(self):
        control = MagicMock()
        model = MagicMock()
        model.Text = ""
        model.createTextCursor.return_value = MagicMock()
        control.getModel.return_value = model
        ctx = MagicMock()
        doc = MagicMock()
        doc.getText.return_value.getString.return_value = "Assistant: hello"

        with patch("plugin.chatbot.rich_text_paste.create_hidden_html_writer", return_value=doc), \
             patch("plugin.chatbot.rich_text_paste.configure_hidden_writer_for_chat"), \
             patch("plugin.chatbot.rich_text_paste.append_rich_text_with_span", return_value=(True, "Assistant: hello")), \
             patch("plugin.chatbot.rich_text_paste._copy_formatted_from_hidden_doc_to_control") as mock_copy, \
             patch("plugin.chatbot.rich_text_paste.get_control_text_length", return_value=0), \
             patch("plugin.chatbot.rich_text_paste.rollback_rich_insert") as mock_rollback, \
             patch("plugin.chatbot.rich_text_paste.plain_append_messages") as mock_plain:
            ok = append_formatted_row(ctx, control, "<p>hello world</p>", role="assistant")

        assert ok is True
        mock_copy.assert_not_called()
        mock_rollback.assert_called_once_with(control, 0)
        mock_plain.assert_called_once()
        assert mock_plain.call_args.args[1] == [("assistant", "<p>hello world</p>")]
        doc.close.assert_called_once_with(True)

    def test_append_user_message_scrolls_tail_after_trailing_break(self):
        control = MagicMock()
        control.getModel.return_value = MagicMock(Text="prior\n\n")
        ctx = MagicMock()
        doc = MagicMock()

        with patch("plugin.chatbot.rich_text_paste.create_hidden_html_writer", return_value=doc), \
             patch("plugin.chatbot.rich_text_paste.configure_hidden_writer_for_chat"), \
             patch("plugin.chatbot.rich_text_paste.append_rich_text_with_span", return_value=(True, "You: hello")), \
             patch(
                 "plugin.chatbot.rich_text_paste._copy_formatted_from_hidden_doc_to_control",
                 return_value=None,
             ), \
             patch("plugin.chatbot.rich_text_paste.ensure_blank_line_after_tail") as mock_gap, \
             patch("plugin.chatbot.rich_text_paste.focus_preserved", _immediate_focus), \
             patch("plugin.chatbot.rich_text_paste.scroll_rich_to_tail") as mock_scroll, \
             patch("plugin.chatbot.rich_text_paste.get_control_text_length", return_value=100):
            append_formatted_row(ctx, control, "<p>hello</p>", role="user", auto_scroll=True)

        # One gap before the row and one after the user row for the assistant stream.
        assert [c.args for c in mock_gap.call_args_list] == [(control,), (control,)]
        assert mock_scroll.call_count == 1
        doc.close.assert_called_once_with(True)


class TestListPrefix:
    def _prop(self, name, value):
        prop = MagicMock()
        prop.Name = name
        prop.Value = value
        return prop

    def _para(self, mapping, rules):
        para = MagicMock()
        store = dict(mapping)
        store["NumberingRules"] = rules
        para.getPropertyValue.side_effect = lambda name: store[name]
        return para

    def test_bullet_list_gets_bullet_prefix(self):
        rules = MagicMock()
        rules.getByIndex.return_value = [self._prop("BulletChar", "\u2022")]
        para = self._para(
            {"NumberingIsNumber": True, "NumberingLevel": 0, "ListId": "L1"},
            rules,
        )
        assert _list_prefix_for_paragraph(para, {}) == "\u2022 "

    def test_ordered_list_gets_number_prefix(self):
        rules = MagicMock()
        rules.getByIndex.return_value = [self._prop("NumberingType", 4)]
        para = self._para(
            {
                "NumberingIsNumber": True,
                "NumberingLevel": 0,
                "ListId": "L1",
                "ListLabelString": None,
            },
            rules,
        )
        counters: dict = {}
        assert _list_prefix_for_paragraph(para, counters) == "1. "
        assert _list_prefix_for_paragraph(para, counters) == "2. "

    def test_ordered_list_uses_writer_label_for_start_value(self):
        """<ol start="11"> was drawn from 1: the counter ignored the start value."""
        rules = MagicMock()
        rules.getByIndex.return_value = [self._prop("NumberingType", 4)]
        for label, expected in (("11.", "11. "), ("iv.", "iv. "), ("", "1. ")):
            para = self._para(
                {
                    "NumberingIsNumber": True,
                    "NumberingLevel": 0,
                    "ListId": "L1",
                    "ListLabelString": label,
                },
                rules,
            )
            assert _list_prefix_for_paragraph(para, {}) == expected

    def test_list_prefix_numbering_types_and_labels(self):
        rules_type9 = MagicMock()
        rules_type9.getByIndex.return_value = [self._prop("NumberingType", 9)]
        para9 = self._para(
            {"NumberingIsNumber": True, "NumberingLevel": 0, "ListId": "L1", "ListLabelString": "A."},
            rules_type9,
        )
        assert _list_prefix_for_paragraph(para9, {}) == "A. "

        rules_type6 = MagicMock()
        rules_type6.getByIndex.return_value = [
            self._prop("NumberingType", 6),
            self._prop("BulletChar", "\u2022"),
        ]
        para6 = self._para(
            {"NumberingIsNumber": True, "NumberingLevel": 0, "ListId": "L2", "ListLabelString": ""},
            rules_type6,
        )
        assert _list_prefix_for_paragraph(para6, {}) == "\u2022 "

        rules_type4 = MagicMock()
        rules_type4.getByIndex.return_value = [self._prop("NumberingType", 4)]
        para4 = self._para(
            {"NumberingIsNumber": True, "NumberingLevel": 0, "ListId": "L3", "ListLabelString": ""},
            rules_type4,
        )
        counters: dict = {}
        assert _list_prefix_for_paragraph(para4, counters) == "1. "
        assert _list_prefix_for_paragraph(para4, counters) == "2. "

    def test_missing_type_and_no_bullet_char_returns_number_prefix(self):
        rules = MagicMock()
        rules.getByIndex.return_value = []
        para = self._para(
            {"NumberingIsNumber": True, "NumberingLevel": 0, "ListId": "L1", "ListLabelString": ""},
            rules,
        )
        assert _list_prefix_for_paragraph(para, {}) == "1. "

    def test_not_number_with_large_margin_returns_empty(self):
        para = self._para(
            {"NumberingIsNumber": False, "ParaLeftMargin": 1000},
            None,
        )
        assert _list_prefix_for_paragraph(para, {}) == ""


class TestRichInsertRollback:
    def test_failed_copy_rolls_back_separator_and_drops_spans(self):
        from plugin.calc.navigation import cell_link_registry

        control = MagicMock()
        model = MagicMock()
        model.Text = "hello"
        model.createTextCursor.return_value = MagicMock()
        control.getModel.return_value = model
        ctx = MagicMock()
        doc = MagicMock()
        cell_link_registry.clear(control)
        cell_link_registry.add(control, 0, 5, "A1")
        cell_link_registry.add(control, 5, 9, "B2")

        def _grow(_model, _cursor, text, char_color=None, **kwargs):
            model.Text = model.Text + text

        with patch("plugin.chatbot.rich_text_paste.create_hidden_html_writer", return_value=doc), \
             patch("plugin.chatbot.rich_text_paste.configure_hidden_writer_for_chat"), \
             patch("plugin.chatbot.rich_text_paste.append_rich_text_with_span", return_value=(True, "Assistant: x")), \
             patch(
                 "plugin.chatbot.rich_text_paste._copy_formatted_from_hidden_doc_to_control",
                 return_value="no_content_inserted",
             ), \
             patch("plugin.chatbot.rich_text_paste.insert_string_at_rich_cursor", side_effect=_grow):
            ok = append_formatted_row(ctx, control, "<p>x</p>", role="assistant")

        assert ok is False
        model.createTextCursor.return_value.setString.assert_called_with("")
        assert cell_link_registry.lookup(control, 0) == "A1"
        assert cell_link_registry.lookup(control, 5) is None
        cell_link_registry.clear(control)

    def test_missing_hidden_writer_plain_appends(self):
        control = MagicMock()
        model = MagicMock()
        model.Text = "prior"
        model.createTextCursor.return_value = MagicMock()
        control.getModel.return_value = model
        ctx = MagicMock()

        def _grow(_model, _cursor, text, char_color=None, **kwargs):
            model.Text = model.Text + text

        with patch("plugin.chatbot.rich_text_paste.create_hidden_html_writer", return_value=None), \
             patch("plugin.chatbot.rich_text_paste.insert_string_at_rich_cursor", side_effect=_grow), \
             patch("plugin.chatbot.rich_text_paste.plain_append_messages") as mock_plain:
            ok = append_formatted_row(ctx, control, "<p>Hi &amp; you</p>", role="assistant")

        assert ok is True
        mock_plain.assert_called_once()
        assert mock_plain.call_args.args[1] == [("assistant", "<p>Hi &amp; you</p>")]
        model.createTextCursor.return_value.setString.assert_called_with("")


class TestPaintMessageItems:
    def test_failed_copy_does_not_keep_text_outside_the_list(self):
        """A copy that fails halfway must not leave that partial in the control."""
        control = MagicMock()
        model = MagicMock()
        model.Text = "OLD_SPLICE"
        model.createTextCursor.return_value = MagicMock()
        control.getModel.return_value = model
        ctx = MagicMock()
        doc = MagicMock()
        doc.getText.return_value.getString.return_value = "You: keep me\n\nAssistant: second"
        written: list[str] = []

        def _copy(*_args, **_kwargs):
            model.Text = "PARTIAL_NOT_IN_MESSAGES"
            return "failed"

        def _capture(_model, _cursor, text, **_kwargs):
            written.append(text)
            model.Text = (model.Text or "") + text

        items = [("user", "<p>keep me</p>"), ("assistant", "<p>second</p>")]
        with patch("plugin.chatbot.rich_text_paste.create_hidden_html_writer", return_value=doc), \
             patch("plugin.chatbot.rich_text_paste.configure_hidden_writer_for_chat"), \
             patch("plugin.chatbot.rich_text_paste.render_messages_to_hidden_doc"), \
             patch("plugin.chatbot.rich_text_paste._copy_formatted_from_hidden_doc_to_control", side_effect=_copy), \
             patch("plugin.chatbot.rich_text_paste.insert_string_at_rich_cursor", side_effect=_capture), \
             patch("plugin.chatbot.rich_text_paste.scroll_rich_to_tail"):
            paint_message_items(ctx, control, items)

        assert "PARTIAL_NOT_IN_MESSAGES" not in (model.Text or "")
        assert "OLD_SPLICE" not in (model.Text or "")
        assert any("keep me" in row for row in written)
        assert any("second" in row for row in written)
        doc.close.assert_called_once_with(True)

    def test_tags_left_in_the_hidden_doc_are_not_copied(self):
        control = MagicMock()
        model = MagicMock()
        model.Text = ""
        model.createTextCursor.return_value = MagicMock()
        control.getModel.return_value = model
        ctx = MagicMock()
        doc = MagicMock()
        doc.getText.return_value.getString.return_value = "Assistant: <script>alert(1)</script>"
        written: list[str] = []

        def _capture(_model, _cursor, text, **_kwargs):
            written.append(text)

        with patch("plugin.chatbot.rich_text_paste.create_hidden_html_writer", return_value=doc), \
             patch("plugin.chatbot.rich_text_paste.configure_hidden_writer_for_chat"), \
             patch("plugin.chatbot.rich_text_paste.render_messages_to_hidden_doc"), \
             patch("plugin.chatbot.rich_text_paste._copy_formatted_from_hidden_doc_to_control") as mock_copy, \
             patch("plugin.chatbot.rich_text_paste.insert_string_at_rich_cursor", side_effect=_capture):
            paint_message_items(ctx, control, [("assistant", "<p>Hi</p><script>alert(1)</script>")])

        mock_copy.assert_not_called()
        assert any("Hi" in row for row in written)
        assert not any("<script>" in row for row in written)
        doc.close.assert_called_once_with(True)

    def test_generic_token_in_the_hidden_doc_is_copied(self):
        """``<String>`` is not leftover HTML, so the paint must not strip it."""
        control = MagicMock()
        model = MagicMock()
        model.Text = ""
        model.createTextCursor.return_value = MagicMock()
        control.getModel.return_value = model
        ctx = MagicMock()
        pos = MagicMock()
        pos.Width = 1
        control.getPosSize.return_value = pos
        doc = MagicMock()
        doc.getText.return_value.getString.return_value = "Assistant: List<String> <user@example.com>"

        with patch("plugin.chatbot.rich_text_paste.create_hidden_html_writer", return_value=doc), \
             patch("plugin.chatbot.rich_text_paste.configure_hidden_writer_for_chat"), \
             patch("plugin.chatbot.rich_text_paste.render_messages_to_hidden_doc"), \
             patch("plugin.chatbot.rich_text_paste._copy_formatted_from_hidden_doc_to_control", return_value=None) as mock_copy, \
             patch("plugin.chatbot.rich_text_paste.plain_append_messages") as mock_plain, \
             patch("plugin.chatbot.rich_text_paste.scroll_rich_to_tail"):
            paint_message_items(ctx, control, [("assistant", "<p>List<String> <user@example.com></p>")])

        mock_copy.assert_called_once()
        mock_plain.assert_not_called()
        doc.close.assert_called_once_with(True)

    def test_mixed_paint_creates_hidden_writer_once(self):
        control = MagicMock()
        control.getModel.return_value = MagicMock(Text="")
        ctx = MagicMock()
        doc = MagicMock()
        doc.getText.return_value.getString.return_value = "You: hello\n\nAssistant: bold"

        with patch("plugin.chatbot.rich_text_paste.create_hidden_html_writer", return_value=doc) as mock_create, \
             patch("plugin.chatbot.rich_text_paste.configure_hidden_writer_for_chat"), \
             patch("plugin.chatbot.rich_text_paste.render_messages_to_hidden_doc"), \
             patch("plugin.chatbot.rich_text_paste._copy_formatted_from_hidden_doc_to_control", return_value=None), \
             patch("plugin.chatbot.rich_text_paste.force_rich_full_reformat"), \
             patch("plugin.chatbot.rich_text_paste.scroll_rich_to_tail"):
            items = [("user", "hello"), ("assistant", "<p><b>bold</b></p>")]
            paint_message_items(ctx, control, items)

        mock_create.assert_called_once_with(ctx)
        doc.close.assert_called_once_with(True)

    def test_copy_returns_no_content_inserted_when_nothing_written(self):
        control = MagicMock()
        model = MagicMock()
        model.createTextCursor.return_value = MagicMock()
        control.getModel.return_value = model
        src_doc = MagicMock()
        para_enum = MagicMock()
        para_enum.hasMoreElements.return_value = False
        src_text = MagicMock()
        src_text.createEnumeration.return_value = para_enum
        src_doc.getText.return_value = src_text

        with patch("plugin.chatbot.rich_text_paste.focus_preserved", _immediate_focus), \
             patch("plugin.chatbot.rich_text_paste.ChatTheme.resolve", return_value=ChatTheme(0, 1, 2)), \
             patch("plugin.chatbot.rich_text_paste._rich_control_bg_color", return_value=0), \
             patch("plugin.chatbot.rich_text_paste.get_control_text_length", return_value=0):
            reason = _copy_formatted_from_hidden_doc_to_control(src_doc, control, MagicMock(), role="user")

        assert reason == "no_content_inserted"


def _body_paragraph(text: str):
    para = MagicMock()
    para.supportsService.return_value = False
    # Non-list paragraphs: NumberingIsNumber is void, not an exception.
    para.getPropertyValue.return_value = None
    portion = MagicMock()
    portion.getString.return_value = text
    portion.CharColor = -1
    # Compared with <= after normalize_portion_font lost its try.
    portion.CharFontName = ""
    portion.CharHeight = 10.0
    portion.CharWeight = 100.0
    para.createEnumeration.return_value = _uno_enum([portion])
    return para


class TestFlattenTextTableCopy:
    def test_is_writer_text_table(self):
        table = MagicMock()
        table.supportsService.return_value = True
        assert _is_writer_text_table(table) is True
        para = MagicMock()
        para.supportsService.return_value = False
        assert _is_writer_text_table(para) is False

    def test_flatten_tab_separated_rows(self):
        table = _body_table([["a", "b"], ["c", "d"]])
        assert "\n".join("\t".join(r) for r in _text_table_cell_rows(table)) == "a\tb\nc\td"

        multiline = _body_table([["a\tb", "l1\nl2"], ["x\r\ny", " ok "]])
        assert _text_table_cell_rows(multiline) == [["a b", "l1 l2"], ["x y", "ok"]]

    def test_tab_stops_use_max_column_width_not_header(self):
        rows = [
            ["Item", "Description", "Quantity"],
            ["Apples", "Fresh red apples", "12"],
            ["Bananas", "Ripe yellow bananas", "8"],
            ["Oranges", "Juicy orange citrus", "15"],
        ]
        max_ems = _max_column_ems(rows)
        assert max_ems[0] == _cell_width_em("Bananas")  # wider than bold Item
        stops = _tab_stop_positions_twips(rows)
        assert stops == (
            _column_width_twips(max_ems[0]),
            _column_width_twips(max_ems[0]) + _column_width_twips(max_ems[1]),
        )
        header_only = _tab_stop_positions_twips([rows[0]])
        assert header_only[0] < stops[0]
        # Tab is past the longest glyph so Bananas cannot skip the first stop.
        bananas_twips = int(round(_cell_width_em("Bananas") * 10.0 * 20))
        assert stops[0] > bananas_twips

    def test_tab_stops_tighter_than_char_count_plus_8pt_for_even_cells(self):
        rows = [
            ["Header 1", "Header 2", "Header 3"],
            ["Row 1 Col 1", "Row 1 Col 2", "Row 1 Col 3"],
            ["Row 2 Col 1", "Row 2 Col 2", "Row 2 Col 3"],
        ]
        stops = _tab_stop_positions_twips(rows)
        old = int(round((11 * 10.0 * 0.5 + 8.0) * 20))  # previous 0.5em + 8pt slack
        assert stops[0] < old
        assert stops[1] - stops[0] < old

    def test_cjk_emoji_and_combining_widths(self):
        # CJK characters (W) add 1.0 em each; ASCII adds ~0.55 em each
        cjk_width = _cell_width_em("中文")
        ascii_width = _cell_width_em("ab")
        assert cjk_width == 2.0
        assert ascii_width < cjk_width

        # Combining mark (Mn) adds 0 width
        assert _cell_width_em("e\u0301") == _cell_width_em("e")

        # Emoji with East Asian width W adds 1.0 em
        assert _cell_width_em("😀") == 1.0

    def test_copy_flattens_table_between_paragraphs(self):
        control = MagicMock()
        model = MagicMock()
        model.createTextCursor.return_value = MagicMock()
        control.getModel.return_value = model
        src_doc = MagicMock()
        src_doc.getText.return_value.createEnumeration.return_value = _uno_enum(
            [
                _body_paragraph("before"),
                _body_table([["Col A", "Col B"], ["stream", "plain"]]),
                _body_paragraph("after"),
            ]
        )
        theme = ChatTheme(0, 1, 2)
        inserted: list[str] = []
        header_flags: list[tuple[str, bool, bool]] = []

        def _capture(_model, _cursor, text, char_color=None, **kwargs):
            inserted.append(text)
            header_flags.append((text, bool(kwargs.get("bold")), bool(kwargs.get("underline"))))

        with _copy_patches(theme, text_len=1, insert_side_effect=_capture):
            reason = _copy_formatted_from_hidden_doc_to_control(
                src_doc, control, MagicMock(), role="assistant",
            )

        assert reason is None
        assert "before" in inserted
        assert "Col A\tCol B" in inserted
        assert "stream\tplain" in inserted
        assert "after" in inserted
        assert ("Col A\tCol B", True, True) in header_flags
        assert ("stream\tplain", False, False) in header_flags
        assert ("before", False, False) in header_flags
        assert ("after", False, False) in header_flags

    def test_list_number_is_inserted_normal_weight(self):
        """The first number after "Assistant: " drew bold (sticky label weight)."""
        control = MagicMock()
        model = MagicMock()
        model.createTextCursor.return_value = MagicMock()
        control.getModel.return_value = model
        src_doc = MagicMock()
        label = _body_paragraph("Assistant: ")
        item = _body_paragraph("alpha")
        src_doc.getText.return_value.createEnumeration.return_value = _uno_enum([label, item])
        theme = ChatTheme(0, 1, 2)
        calls: list[tuple[str, object, object]] = []

        def _capture(_model, _cursor, text, char_color=None, **kwargs):
            calls.append((text, kwargs.get("bold"), kwargs.get("underline")))

        with _copy_patches(theme, text_len=1, insert_side_effect=_capture), \
             patch(
                 "plugin.chatbot.rich_text_paste._list_prefix_for_paragraph",
                 side_effect=lambda para, _counters: "1. " if para is item else "",
             ):
            reason = _copy_formatted_from_hidden_doc_to_control(
                src_doc, control, MagicMock(), role="assistant",
            )

        assert reason is None
        assert ("1. ", False, False) in calls

    def test_copy_applies_tab_stops_from_max_width(self):
        control = MagicMock()
        model = MagicMock()
        dest_cursor = MagicMock()
        model.createTextCursor.return_value = dest_cursor
        control.getModel.return_value = model
        src_doc = MagicMock()
        cells = [
            ["Item", "Description", "Quantity"],
            ["Bananas", "Ripe yellow bananas", "8"],
        ]
        src_doc.getText.return_value.createEnumeration.return_value = _uno_enum(
            [_body_table(cells)]
        )
        theme = ChatTheme(0, 1, 2)
        applied: list[tuple[int, ...]] = []

        with _copy_patches(theme, text_len=1), \
             patch(
                 "plugin.chatbot.rich_text_paste._apply_table_tab_stops",
                 side_effect=lambda _cursor, positions: applied.append(tuple(positions)),
             ):
            reason = _copy_formatted_from_hidden_doc_to_control(
                src_doc, control, MagicMock(), role="assistant",
            )

        assert reason is None
        expected = _tab_stop_positions_twips(cells)
        assert applied == [expected, expected]

    def test_copy_applies_vertical_pad_on_first_and_last_row(self):
        control = MagicMock()
        model = MagicMock()
        dest_cursor = MagicMock()
        model.createTextCursor.return_value = dest_cursor
        control.getModel.return_value = model
        src_doc = MagicMock()
        cells = [
            ["Item", "Description"],
            ["Apples", "Fresh red apples"],
            ["Bananas", "Ripe yellow bananas"],
        ]
        src_doc.getText.return_value.createEnumeration.return_value = _uno_enum(
            [_body_table(cells)]
        )
        theme = ChatTheme(0, 1, 2)
        pads: list[tuple[int, int]] = []

        def _capture_vpad(cursor, *, top=0, bottom=0):
            pads.append((top, bottom))

        with _copy_patches(theme, text_len=1), \
             patch("plugin.chatbot.rich_text_paste._apply_table_tab_stops"), \
             patch(
                 "plugin.chatbot.rich_text_paste._apply_table_row_vpad",
                 side_effect=_capture_vpad,
             ):
            reason = _copy_formatted_from_hidden_doc_to_control(
                src_doc, control, MagicMock(), role="assistant",
            )

        assert reason is None
        pad = _TABLE_V_PAD_MM100
        assert pads == [(pad, 0), (0, 0), (0, pad)]

    def test_copy_ok_when_table_portion_enum_would_throw(self):
        control = MagicMock()
        model = MagicMock()
        model.createTextCursor.return_value = MagicMock()
        control.getModel.return_value = model
        src_doc = MagicMock()
        src_doc.getText.return_value.createEnumeration.return_value = _uno_enum(
            [_body_table([["only"]])]
        )
        theme = ChatTheme(0, 1, 2)

        with _copy_patches(theme, text_len=1):
            reason = _copy_formatted_from_hidden_doc_to_control(
                src_doc, control, MagicMock(), role="assistant",
            )

        assert reason is None

    def test_copy_formatted_portion_font_and_link_optimization(self):
        control = MagicMock()
        model = MagicMock()
        font_sets: list[str] = []

        class MockCursor(MagicMock):
            def __setattr__(self, name: str, value: object = None) -> None:
                if name == "CharFontName":
                    font_sets.append(str(value))
                super().__setattr__(name, value)

        dest_cursor = MockCursor()
        model.createTextCursor.return_value = dest_cursor
        control.getModel.return_value = model
        src_doc = MagicMock()

        p1 = _para([_portion("Normal prose", font="Times New Roman")])
        p2 = _para([_portion("Sheet1.A1")])

        src_doc.getText.return_value.createEnumeration.return_value = _uno_enum([p1, p2])
        theme = ChatTheme(0, 1, 2)

        from plugin.calc.navigation import cell_link_registry
        cell_link_registry.clear(control)
        try:
            with _copy_patches(theme, text_len=10) as mock_len:
                reason = _copy_formatted_from_hidden_doc_to_control(
                    src_doc,
                    control,
                    MagicMock(),
                    role="assistant",
                    cell_link_targets=[("Sheet1.A1", "Sheet1.A1")],
                )

            assert reason is None
            from plugin.chatbot.rich_text import CHAT_FONT_NAME
            assert font_sets == [CHAT_FONT_NAME, "Liberation Sans"]
            # One length read per copy; offsets are tracked locally because reading the length walks the whole control.
            assert mock_len.call_count == 1
            spans = cell_link_registry._spans.get(id(control), [])
            assert spans == [(23, 32, "Sheet1.A1")]
        finally:
            cell_link_registry.clear(control)

    @pytest.mark.parametrize(
        ("portions_spec", "queue", "expected_spans"),
        [
            # Failing case 1: href then plain portion with same label consumes both queue entries
            ([("See", "writeragent-cell://A1"), ("See", "")], [("See", "A1"), ("See", "C3")], ["A1", "C3"]),
            # Failing case 2: href consumes queue entry; later plain portion does not take stale address
            ([("See", "writeragent-cell://A1"), ("See", "")], [("See", "A1")], ["A1"]),
            # Correct case 3: two plain portions with matching queue entries
            ([("See", ""), ("See", "")], [("See", "A1"), ("See", "C3")], ["A1", "C3"]),
            # Correct case 4: split label without href matches neither
            ([("Sheet1.", ""), ("A1", "")], [("Sheet1.A1", "Sheet1.A1")], []),
            # Correct case 5: label inside longer portion does not match
            ([("See A1 for details", "")], [("A1", "A1")], []),
            # Correct case 6: single pending link without href
            ([("Sheet1.A1", "")], [("Sheet1.A1", "Sheet1.A1")], ["Sheet1.A1"]),
        ],
    )
    def test_cell_link_queue_consumption(self, portions_spec, queue, expected_spans):
        from plugin.calc.navigation import cell_link_registry

        control = MagicMock()
        model = MagicMock()
        model.createTextCursor.return_value = MagicMock()
        control.getModel.return_value = model
        src_doc = MagicMock()

        para = _para([_portion(txt, href=href) for txt, href in portions_spec])
        src_doc.getText.return_value.createEnumeration.return_value = _uno_enum([para])

        theme = ChatTheme(0, 1, 2)

        cell_link_registry.clear(control)
        try:
            with _copy_patches(theme):
                reason = _copy_formatted_from_hidden_doc_to_control(
                    src_doc,
                    control,
                    MagicMock(),
                    role="assistant",
                    cell_link_targets=list(queue),
                )
            assert reason is None
            registered = [addr for _s, _e, addr in cell_link_registry._spans.get(id(control), [])]
            assert registered == expected_spans
        finally:
            cell_link_registry.clear(control)

    def test_click_tag_only_on_text_drawn_as_link(self):
        """Underlined or href portions get the click tag; a code sample matching a pending label does not."""
        from plugin.calc.navigation import cell_link_registry

        control = MagicMock()
        model = MagicMock()
        model.createTextCursor.return_value = MagicMock()
        control.getModel.return_value = model
        src_doc = MagicMock()
        para = _para(
            [
                _portion("$A$1"),  # inline code: matches the pending label but is not drawn as a link
                _portion("Sheet2.B3", href="writeragent-cell://Sheet2.B3"),
                _portion("Q1 Data.C5", underline=1),
            ]
        )
        src_doc.getText.return_value.createEnumeration.return_value = _uno_enum([para])
        theme = ChatTheme(0, 1, 2)

        cell_link_registry.clear(control)
        try:
            with _copy_patches(theme), patch("plugin.chatbot.rich_text_paste._tag_cell_link") as tag:
                reason = _copy_formatted_from_hidden_doc_to_control(
                    src_doc,
                    control,
                    MagicMock(),
                    role="assistant",
                    cell_link_targets=[("$A$1", "A1")],
                )
            assert reason is None
            assert [c.args[3] for c in tag.call_args_list] == ["Sheet2.B3", "Q1 Data.C5"]
        finally:
            cell_link_registry.clear(control)

    def test_tag_cell_link_tags_inserted_range(self):
        from plugin.chatbot.rich_text_paste import _tag_cell_link

        model = MagicMock()
        sel = model.createTextCursor.return_value
        start, dest = MagicMock(), MagicMock()
        with patch("plugin.chatbot.rich_text_paste.mark_cell_link_range") as mark:
            _tag_cell_link(model, start, dest, "Sheet2.B3")
        sel.gotoRange.assert_any_call(start, False)
        sel.gotoRange.assert_any_call(dest.getStart.return_value, True)
        mark.assert_called_once_with(sel, "Sheet2.B3")

    def test_copy_loop_partial_element_breaks_and_does_not_insert_next_element(self):
        p1_portion1 = _portion("portion1")
        p1_portion2 = MagicMock()
        p1_portion2.getString.side_effect = RuntimeError("portion2 broke")
        p1 = _para([p1_portion1, p1_portion2])
        p2 = _para([_portion("p2_text")])

        src_doc = MagicMock()
        src_doc.getText.return_value.createEnumeration.return_value = _uno_enum([p1, p2])

        control = MagicMock()
        model = MagicMock()
        model.createTextCursor.return_value = MagicMock()
        control.getModel.return_value = model

        inserted_strings: list[str] = []
        def _capture(_model, _cursor, text, char_color=None, **_kw):
            inserted_strings.append(text)

        with _copy_patches(insert_side_effect=_capture):
            reason = _copy_formatted_from_hidden_doc_to_control(
                src_doc, control, MagicMock(), role="assistant",
            )

        assert reason == "element_skipped"
        assert "portion1" in inserted_strings
        assert "p2_text" not in inserted_strings

    def test_control_len_resyncs_after_post_insert_formatting_failure(self):
        """Simulate post-insert formatting raise after text landed; assert length resyncs and link span stays accurate."""
        from plugin.calc.navigation import cell_link_registry

        p1 = _para([_portion("first_portion")], fallback_text="first_fallback")
        p2 = _para([_portion("Sheet1.A1", href="cell://Sheet1.A1")], fallback_text="Sheet1.A1")

        src_doc = MagicMock()
        src_doc.getText.return_value.createEnumeration.return_value = _uno_enum([p1, p2])

        control = MagicMock()
        model = MagicMock()
        model.createTextCursor.return_value = MagicMock()
        control.getModel.return_value = model

        landed_text: list[str] = []

        def _mock_len(_ctrl):
            return len("".join(landed_text))

        failed_once = [False]

        def _mock_insert(_model, _cursor, text, *args, **kwargs):
            landed_text.append(text)
            if not failed_once[0]:
                failed_once[0] = True
                raise RuntimeError("post-insert formatting failed after text landed")

        cell_link_registry.clear(control)
        try:
            with _copy_patches(len_side_effect=_mock_len, insert_side_effect=_mock_insert):
                reason = _copy_formatted_from_hidden_doc_to_control(
                    src_doc, control, MagicMock(), role="assistant",
                )
            assert reason is None
            full_text = "".join(landed_text)
            spans = cell_link_registry._spans.get(id(control), [])
            assert len(spans) == 1
            start, end, addr = spans[0]
            assert addr == "Sheet1.A1"
            assert full_text[start:end] == "Sheet1.A1"
            assert (start, end, addr) == (28, 37, "Sheet1.A1")
        finally:
            cell_link_registry.clear(control)



def test_plain_fallback_text_drops_script_and_unescapes():
    assert plain_fallback_text("<script>alert(1)</script><p>a &amp; b</p>") == "a & b"


def test_plain_transcript_text_strips_html():
    from plugin.chatbot.rich_text_paste import plain_transcript_text

    session = MagicMock(history_notice="")
    session.messages = [
        {"role": "user", "content": "<b>hello</b>"},
        {"role": "assistant", "content": "<p>done</p>"},
    ]
    plain = plain_transcript_text(session, greeting="<i>Welcome</i>")
    assert "<p>" not in plain
    assert "</p>" not in plain
    assert "<b>" not in plain
    assert "<i>" not in plain
    assert "Welcome" in plain
    assert "You: hello" in plain
    assert "User:" not in plain
    assert "done" in plain


def test_plain_transcript_text_shows_typed_slash_line():
    from plugin.chatbot.rich_text_paste import plain_transcript_text

    session = MagicMock(history_notice="")
    session.messages = [
        {
            "role": "user",
            "content": "Expanded system prompt instructions for summarize",
            "_transcript_text": "/summarize in 400 words",
        },
        {"role": "assistant", "content": "<p>Summary.</p>"},
    ]
    plain = plain_transcript_text(session)
    assert "You: /summarize in 400 words" in plain
    assert "Expanded system prompt" not in plain


def test_plain_transcript_text_keeps_stop_banner_on_its_own_line():
    from plugin.chatbot.rich_text_paste import plain_transcript_text
    from plugin.chatbot.tool_loop_actions import STOP_LINE

    session = MagicMock(history_notice="")
    session.messages = [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": "<p>partial</p>"},
        {"role": "assistant", "content": STOP_LINE},
    ]
    plain = plain_transcript_text(session)
    assert "partial\n\n[Stopped by user]" in plain


def test_hidden_writer_close_failure_does_not_escape():
    """CloseVeto-style failure during hidden writer cleanup does not escape."""
    control = MagicMock()
    control.getModel.return_value = MagicMock(Text="")
    ctx = MagicMock()

    def _doc():
        doc = MagicMock()
        doc.getText.return_value.getString.return_value = "Hi"
        doc.close.side_effect = RuntimeError("hidden close veto")
        return doc

    doc = _doc()
    with (
        patch("plugin.chatbot.rich_text_paste.create_hidden_html_writer", return_value=doc),
        patch("plugin.chatbot.rich_text_paste.configure_hidden_writer_for_chat"),
        patch("plugin.chatbot.rich_text_paste.render_messages_to_hidden_doc"),
        patch("plugin.chatbot.rich_text_paste.clear_control"),
        patch("plugin.chatbot.rich_text_paste._copy_formatted_from_hidden_doc_to_control", return_value=None),
        patch("plugin.chatbot.rich_text_paste.force_rich_full_reformat"),
        patch("plugin.chatbot.rich_text_paste.scroll_rich_to_tail"),
    ):
        assert paint_message_items(ctx, control, [("assistant", "<p>Hi</p>")]) is True
    doc.close.assert_called_once_with(True)

    doc = _doc()
    with (
        patch("plugin.chatbot.rich_text_paste.create_hidden_html_writer", return_value=doc),
        patch("plugin.chatbot.rich_text_paste.configure_hidden_writer_for_chat"),
        patch("plugin.chatbot.rich_text_paste.render_messages_to_hidden_doc"),
        patch("plugin.chatbot.rich_text_paste._copy_formatted_from_hidden_doc_to_control", return_value=None),
        patch("plugin.chatbot.rich_text_paste.scroll_rich_to_tail"),
        patch("plugin.chatbot.rich_text_paste.get_control_text_length", return_value=0),
    ):
        append_formatted_rows(ctx, control, [("assistant", "<p>Hi</p>")])
    doc.close.assert_called_once_with(True)

    doc = _doc()
    with (
        patch("plugin.chatbot.rich_text_paste.create_hidden_html_writer", return_value=doc),
        patch("plugin.chatbot.rich_text_paste.configure_hidden_writer_for_chat"),
        patch("plugin.chatbot.rich_text_paste.append_rich_text_with_span", return_value=(True, "Assistant: Hi")),
        patch("plugin.chatbot.rich_text_paste._copy_formatted_from_hidden_doc_to_control", return_value=None),
        patch("plugin.chatbot.rich_text_paste.get_control_text_length", return_value=0),
        patch("plugin.chatbot.rich_text_paste.ensure_blank_line_after_tail"),
    ):
        assert append_formatted_row(ctx, control, "<p>Hi</p>", role="assistant") is True
    doc.close.assert_called_once_with(True)


@pytest.mark.skipif(
    is_release_build() or not module_source_contains(rich_text_paste_module, "hidden writer close failed"),
    reason="Stripped release bundle removes logger .debug call sites (scripts/strip_code.py)",
)
def test_hidden_writer_close_failure_logs_exc_info(caplog):
    """CloseVeto-style failure logs traceback exc_info at all three hidden-writer sites."""
    control = MagicMock()
    control.getModel.return_value = MagicMock(Text="")
    ctx = MagicMock()

    def _doc():
        doc = MagicMock()
        doc.getText.return_value.getString.return_value = "Hi"
        doc.close.side_effect = RuntimeError("hidden close veto")
        return doc

    with caplog.at_level(logging.DEBUG, logger="plugin.chatbot.rich_text_paste"):
        with (
            patch("plugin.chatbot.rich_text_paste.create_hidden_html_writer", return_value=_doc()),
            patch("plugin.chatbot.rich_text_paste.configure_hidden_writer_for_chat"),
            patch("plugin.chatbot.rich_text_paste.render_messages_to_hidden_doc"),
            patch("plugin.chatbot.rich_text_paste.clear_control"),
            patch("plugin.chatbot.rich_text_paste._copy_formatted_from_hidden_doc_to_control", return_value=None),
            patch("plugin.chatbot.rich_text_paste.force_rich_full_reformat"),
            patch("plugin.chatbot.rich_text_paste.scroll_rich_to_tail"),
        ):
            paint_message_items(ctx, control, [("assistant", "<p>Hi</p>")])

        with (
            patch("plugin.chatbot.rich_text_paste.create_hidden_html_writer", return_value=_doc()),
            patch("plugin.chatbot.rich_text_paste.configure_hidden_writer_for_chat"),
            patch("plugin.chatbot.rich_text_paste.render_messages_to_hidden_doc"),
            patch("plugin.chatbot.rich_text_paste._copy_formatted_from_hidden_doc_to_control", return_value=None),
            patch("plugin.chatbot.rich_text_paste.scroll_rich_to_tail"),
            patch("plugin.chatbot.rich_text_paste.get_control_text_length", return_value=0),
        ):
            append_formatted_rows(ctx, control, [("assistant", "<p>Hi</p>")])

        with (
            patch("plugin.chatbot.rich_text_paste.create_hidden_html_writer", return_value=_doc()),
            patch("plugin.chatbot.rich_text_paste.configure_hidden_writer_for_chat"),
            patch("plugin.chatbot.rich_text_paste.append_rich_text_with_span", return_value=(True, "Assistant: Hi")),
            patch("plugin.chatbot.rich_text_paste._copy_formatted_from_hidden_doc_to_control", return_value=None),
            patch("plugin.chatbot.rich_text_paste.get_control_text_length", return_value=0),
            patch("plugin.chatbot.rich_text_paste.ensure_blank_line_after_tail"),
        ):
            append_formatted_row(ctx, control, "<p>Hi</p>", role="assistant")

    exc_records = [r for r in caplog.records if r.exc_info and r.exc_info[0] is RuntimeError]
    assert len(exc_records) == 3


def test_extract_cell_links_from_html():
    html = (
        '<p>See <a href="cell://B2">B2</a> and <a href="writeragent-cell://C3">cell C3</a> '
        'and <a href="cell://Orders!A1">jump</a>.</p>'
    )
    assert extract_cell_links_from_html(html) == [
        ("B2", "B2"),
        ("cell C3", "C3"),
        ("jump", "Orders.A1"),
    ]


def test_cell_links_for_rows():
    rows = [
        ("user", "Check cell A1"),
        ("assistant", '<a href="cell://Sheet1.B2">B2</a> and <a href="cell://C3">C3</a>'),
        ("user", ""),
    ]
    assert cell_links_for_rows(rows) == [
        ("B2", "Sheet1.B2"),
        ("C3", "C3"),
    ]


def test_portion_cell_href():
    p = SimpleNamespace(HyperLinkURL="cell://Sheet1.A1")
    assert portion_cell_href(p) == "cell://Sheet1.A1"
    assert portion_cell_href(None) is None
    p_none = SimpleNamespace()
    assert portion_cell_href(p_none) is None


def test_portion_looks_like_cell_link():
    p = SimpleNamespace(CharUnderline=1)
    assert portion_looks_like_cell_link(p, "A1") is True
    assert portion_looks_like_cell_link(p, "not_cell") is False
    p_no_ul = SimpleNamespace(CharUnderline=0)
    assert portion_looks_like_cell_link(p_no_ul, "A1") is False
