# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
"""Unit tests for plugin.chatbot.rich_text_control."""

import logging
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest


from plugin.chatbot.rich_text_control import (
    _apply_rich_control_geometry,
    is_automatic_char_color,
    append_text_chunk,
    clear_control,
    log_chat_theme,
    reveal_rich_control_caret,
    rollback_rich_insert,
)


class TestRichControlHelpers:
    def test_automatic_char_color(self):
        assert is_automatic_char_color(None)
        assert is_automatic_char_color(-1)
        assert is_automatic_char_color(0xFFFFFFFF)
        assert not is_automatic_char_color(0x2A6099)

    def test_content_bounds_inset(self):
        from plugin.chatbot.rich_text_control import RICH_CONTROL_EDGE_INSET, _content_bounds_for_rich_control

        ps = MagicMock()
        ps.getPosSize.return_value = SimpleNamespace(X=10, Y=20, Width=100, Height=200)
        bx, by, bw, bh = _content_bounds_for_rich_control(ps)
        assert bx == 10 + RICH_CONTROL_EDGE_INSET
        assert by == 20 + RICH_CONTROL_EDGE_INSET
        assert bw == 100 - 2 * RICH_CONTROL_EDGE_INSET
        assert bh == 200 - 2 * RICH_CONTROL_EDGE_INSET

    @pytest.mark.parametrize(
        "ps_size, placeholder_rect, expected_rect",
        [
            pytest.param((4, 16, 142, 110), (10, 30, 400, 350), (10, 30, 400, 350), id="authoritative_placeholder"),
            pytest.param((4, 16, 400, 110), None, (4, 16, 400, 110), id="fallback_ps"),
        ],
    )
    def test_content_bounds_placeholder_and_fallback(self, ps_size, placeholder_rect, expected_rect):
        from plugin.chatbot.rich_text_control import RICH_CONTROL_EDGE_INSET, _content_bounds_for_rich_control

        ps = MagicMock()
        ps.getPosSize.return_value = SimpleNamespace(X=ps_size[0], Y=ps_size[1], Width=ps_size[2], Height=ps_size[3])
        kwargs = {"placeholder_rect": placeholder_rect} if placeholder_rect is not None else {}
        bx, by, bw, bh = _content_bounds_for_rich_control(ps, **kwargs)

        ex, ey, ew, eh = expected_rect
        assert bx == ex + RICH_CONTROL_EDGE_INSET
        assert by == ey + RICH_CONTROL_EDGE_INSET
        assert bw == ew - 2 * RICH_CONTROL_EDGE_INSET
        assert bh == eh - 2 * RICH_CONTROL_EDGE_INSET

    def test_apply_rich_control_geometry_set_pos_size(self):
        """View geometry is setPosSize only. Dialog-model Position/Width/Height are insert-time."""
        model = MagicMock()
        model.PositionX = 36
        model.PositionY = 118
        model.Width = 1043
        model.Height = 94
        rich = MagicMock()
        rich.getModel.return_value = model
        rich.getPosSize.return_value = SimpleNamespace(X=36, Y=118, Width=1043, Height=94)

        changed = _apply_rich_control_geometry(rich, 36, 118, 1043, 300)

        assert changed
        rich.setPosSize.assert_called_once_with(36, 118, 1043, 300, 15)
        rich.getModel.assert_not_called()

    def test_rich_control_model_gets_chat_typography(self):
        from plugin.chatbot.rich_text import ChatTheme
        from plugin.chatbot.rich_text_control import _apply_rich_control_style_defaults_on_model

        class _Model:
            def __init__(self):
                self.props = {}

            def __setattr__(self, name, value):
                if name == "props":
                    object.__setattr__(self, name, value)
                else:
                    self.props[name] = value

        model = _Model()
        with patch("plugin.chatbot.rich_text.get_theme_colors", return_value=(0xD8D9DA, 0x2A6099, 0x1E293B)):
            _apply_rich_control_style_defaults_on_model(model, theme=ChatTheme.resolve(style_window=MagicMock()))
        assert model.props.get("CharFontName") == "Liberation Sans"
        assert model.props.get("BackgroundColor") == 0xD8D9DA
        assert model.props.get("CharBackColor") == 0xD8D9DA
        assert "CharColor" not in model.props
        assert "TextColor" not in model.props

    def test_create_rich_control_peer_pushes_hidden_selection_mode(self):
        """MAC-G21-SELECTALL: push HideInactiveSelection False->True so a never-focused peer enters Hidden mode and avoids Std-mode Invert aborts."""
        from plugin.chatbot.rich_text_control import _create_rich_control_peer

        peer = MagicMock()
        control = MagicMock()
        control.getPeer.return_value = peer
        smgr = MagicMock()
        smgr.createInstanceWithContext.return_value = control
        parent_window = MagicMock()
        parent_window.getPeer.return_value = MagicMock()

        result = _create_rich_control_peer(smgr, MagicMock(), MagicMock(), MagicMock(), parent_window)

        assert result is control
        hide_calls = [
            call.args[1]
            for call in peer.setProperty.call_args_list
            if len(call.args) >= 2 and call.args[0] == "HideInactiveSelection"
        ]
        assert hide_calls == [False, True]

    def test_dialog_embedded_rich_control_pushes_hidden_selection_mode(self):
        """MAC-G21-SELECTALL: dialog-embedded peer also pushes HideInactiveSelection False->True to avoid Std-mode Invert aborts."""
        from plugin.chatbot.rich_text_control import _try_dialog_embedded_rich_control

        peer = MagicMock()
        control = MagicMock()
        control.getPeer.return_value = peer
        dlg_model = MagicMock()
        dlg_model.hasByName.return_value = False
        dlg_model.createInstance.return_value = MagicMock()
        root_window = MagicMock()
        root_window.getModel.return_value = dlg_model
        root_window.getControl.return_value = control

        with patch("plugin.chatbot.rich_text_control._content_bounds_for_rich_control", return_value=(0, 0, 10, 10)), \
             patch("plugin.chatbot.rich_text.get_theme_colors", return_value=(0xD8D9DA, 0x2A6099, 0x1E293B)):
            result = _try_dialog_embedded_rich_control(root_window, MagicMock())

        assert result is control
        hide_calls = [
            call.args[1]
            for call in peer.setProperty.call_args_list
            if len(call.args) >= 2 and call.args[0] == "HideInactiveSelection"
        ]
        assert hide_calls == [False, True]


@contextmanager
def _immediate_focus(_ctx, _restore=None, **_kwargs):
    yield


class TestAppendTextChunk:
    def test_append_text_chunk_uses_cursor_insert(self):
        control = MagicMock()
        model = MagicMock()
        cursor = MagicMock()
        model.createTextCursor.return_value = cursor
        control.getModel.return_value = model
        style_window = MagicMock()

        with patch("plugin.chatbot.rich_text.get_theme_colors", return_value=(0, 0, 0x1E293B)), \
             patch("plugin.chatbot.rich_text_control.insert_string_at_rich_cursor") as mock_insert, \
             patch("plugin.chatbot.rich_text_control.reveal_rich_control_caret"), \
             patch("plugin.chatbot.rich_text_control.focus_preserved", _immediate_focus), \
             patch("plugin.chatbot.rich_text_control._select_all_collapsed"):
            append_text_chunk(control, " tail", style_window=style_window)

        cursor.gotoEnd.assert_called_once()
        mock_insert.assert_called_once_with(model, cursor, " tail", 0x1E293B)

    def test_insert_table_header_applies_bold_and_underline(self):
        from plugin.chatbot.rich_text import CHAT_FONT_WEIGHT
        from plugin.chatbot.rich_text_control import insert_string_at_rich_cursor

        model = MagicMock()
        cursor = MagicMock()
        start = MagicMock(name="start")
        end = MagicMock(name="end")
        cursor.getStart.side_effect = [start, end]
        sel = MagicMock()
        model.createTextCursor.return_value = sel

        insert_string_at_rich_cursor(
            model, cursor, "Col A\tCol B", 0x1E293B, bold=True, underline=True,
        )

        model.insertString.assert_called_once_with(cursor, "Col A\tCol B", False)
        assert sel.CharWeight == 150.0
        assert sel.CharUnderline == 1
        assert cursor.CharWeight == CHAT_FONT_WEIGHT
        assert cursor.CharUnderline == 0

    def test_insert_table_body_forces_normal_weight(self):
        from plugin.chatbot.rich_text import CHAT_FONT_WEIGHT
        from plugin.chatbot.rich_text_control import insert_string_at_rich_cursor

        model = MagicMock()
        cursor = MagicMock()
        start = MagicMock(name="start")
        end = MagicMock(name="end")
        cursor.getStart.side_effect = [start, end]
        sel = MagicMock()
        model.createTextCursor.return_value = sel

        insert_string_at_rich_cursor(
            model, cursor, "stream\tplain", 0x1E293B, bold=False, underline=False,
        )

        model.insertString.assert_called_once_with(cursor, "stream\tplain", False)
        assert sel.CharWeight == CHAT_FONT_WEIGHT
        assert sel.CharUnderline == 0
        assert cursor.CharWeight == CHAT_FONT_WEIGHT
        assert cursor.CharUnderline == 0

    def test_reveal_caret_focuses_without_inserting(self):
        control = MagicMock()
        model = MagicMock(Text="hello", ReadOnly=True)
        control.getModel.return_value = model

        with patch("plugin.chatbot.rich_text_control.insert_string_at_rich_cursor") as mock_insert, \
             patch("plugin.chatbot.rich_text_control.process_events_to_idle") as mock_idle, \
             patch("plugin.chatbot.rich_text_control.set_prop") as mock_prop, \
             patch("plugin.chatbot.rich_text_control.focus_preserved", _immediate_focus):
            reveal_rich_control_caret(control, ctx=MagicMock(), reason="unit")

        control.setFocus.assert_called_once()
        mock_insert.assert_not_called()
        mock_idle.assert_called()
        # A forced pump nests an unbounded PE2I inside the drain slice.
        assert "force" not in mock_idle.call_args.kwargs
        assert mock_prop.call_args_list[0].args[1:] == ("ReadOnly", False)
        assert mock_prop.call_args_list[-1].args[1:] == ("ReadOnly", True)

    def test_append_text_chunk_scrolls_tail_not_reveal(self):
        control = MagicMock()
        model = MagicMock()
        cursor = MagicMock()
        model.createTextCursor.return_value = cursor
        control.getModel.return_value = model

        restore = MagicMock()
        with patch("plugin.chatbot.rich_text.get_theme_colors", return_value=(0, 0, 0x1E293B)), \
             patch("plugin.chatbot.rich_text_control.insert_string_at_rich_cursor"), \
             patch("plugin.chatbot.rich_text_control.reveal_rich_control_caret") as mock_reveal, \
             patch("plugin.chatbot.rich_text_control.scroll_rich_to_tail") as mock_scroll, \
             patch("plugin.chatbot.rich_text_control.process_events_to_idle") as mock_idle:
            append_text_chunk(
                control, " tail", style_window=MagicMock(), ctx=MagicMock(), restore_focus=restore,
            )

        mock_idle.assert_called()
        # A forced pump nests an unbounded PE2I inside the drain slice.
        assert "force" not in mock_idle.call_args.kwargs
        mock_scroll.assert_called_once()
        # The only restores per chunk are the pair inside scroll_rich_to_tail
        # (patched out here). A third one after it was a redundant GrabFocus.
        assert mock_scroll.call_args.kwargs["restore_focus"] is restore
        restore.assert_not_called()
        mock_reveal.assert_not_called()
        control.setFocus.assert_not_called()

    def test_append_text_chunk_does_not_pump_vcl_under_drain_owner(self):
        from plugin.framework.async_drain_guard import drain_owner_scope

        control = MagicMock()
        model = MagicMock()
        cursor = MagicMock()
        model.createTextCursor.return_value = cursor
        control.getModel.return_value = model
        toolkit = MagicMock()

        with patch("plugin.chatbot.rich_text.get_theme_colors", return_value=(0, 0, 0x1E293B)), \
             patch("plugin.chatbot.rich_text_control.insert_string_at_rich_cursor"), \
             patch("plugin.chatbot.rich_text_control.scroll_rich_to_tail"), \
             patch("plugin.framework.vcl_pumping.get_toolkit", return_value=toolkit):
            with drain_owner_scope("stream"):
                append_text_chunk(control, " tail", style_window=MagicMock(), ctx=MagicMock())
            toolkit.processEventsToIdle.assert_not_called()

            append_text_chunk(control, " tail", style_window=MagicMock(), ctx=MagicMock())
            toolkit.processEventsToIdle.assert_called()

    def test_scroll_rich_to_tail_dispatches_select_all(self):
        from plugin.chatbot.rich_text_control import scroll_rich_to_tail

        control = MagicMock()
        parent = MagicMock()
        restore = MagicMock()
        parent.attach_mock(restore, "restore")
        with patch("plugin.chatbot.rich_text_control._dispatch_rich_uno", return_value=True) as mock_uno:
            parent.attach_mock(mock_uno, "uno")
            scroll_rich_to_tail(control, restore_focus=restore)
        mock_uno.assert_called_once_with(control, ".uno:SelectAll")
        # Restore focus before and after SelectAll so the selection flash stays hidden.
        assert [c[0] for c in parent.mock_calls] == ["restore", "uno", "restore"]

    def test_scroll_rich_to_tail_is_not_reentrant(self):
        from plugin.chatbot import rich_text_control as rtc

        control = MagicMock()
        calls = {"n": 0}

        def nested(_control, _command):
            calls["n"] += 1
            rtc.scroll_rich_to_tail(control)

        with patch("plugin.chatbot.rich_text_control._dispatch_rich_uno", side_effect=nested):
            rtc.scroll_rich_to_tail(control)

        assert calls["n"] == 1
        assert id(control) not in rtc._IN_SCROLL_TO_TAIL
        assert len(rtc._IN_SCROLL_TO_TAIL) == 0

    def test_scroll_rich_to_tail_nested_different_control_runs(self):
        from plugin.chatbot import rich_text_control as rtc

        ctrl1 = MagicMock()
        ctrl2 = MagicMock()
        calls = []

        def nested(control, _command):
            calls.append(control)
            if control is ctrl1:
                rtc.scroll_rich_to_tail(ctrl2)

        with patch("plugin.chatbot.rich_text_control._dispatch_rich_uno", side_effect=nested):
            rtc.scroll_rich_to_tail(ctrl1)

        assert calls == [ctrl1, ctrl2]
        assert len(rtc._IN_SCROLL_TO_TAIL) == 0

    def test_sync_bounds_scrolls_tail_after_resize_when_transcript_nonempty(self):
        import plugin.chatbot.rich_text_control as rtc
        from plugin.chatbot.rich_text_control import sync_rich_control_bounds

        rich = MagicMock()
        rich.getPosSize.return_value = SimpleNamespace(X=4, Y=16, Width=100, Height=80)
        model = MagicMock(Text="hello from chat")
        rich.getModel.return_value = model
        placeholder = MagicMock()
        placeholder.getPosSize.return_value = SimpleNamespace(X=4, Y=16, Width=200, Height=300)

        with patch("plugin.chatbot.rich_text_control.scroll_rich_to_tail") as mock_scroll, \
             patch.object(rtc.log, "warning") as mock_warn:
            res = sync_rich_control_bounds(rich, None, placeholder)

        mock_scroll.assert_called_once()
        mock_warn.assert_called_once()
        assert "bounds mismatch" in mock_warn.call_args[0][0]
        assert res is rich
        # reveal_caret is the flash path; resize uses Hidden SelectAll like stream.

    def test_sync_bounds_skips_scroll_when_empty(self):
        from plugin.chatbot.rich_text_control import sync_rich_control_bounds

        rich = MagicMock()
        rich.getPosSize.return_value = SimpleNamespace(X=4, Y=16, Width=100, Height=80)
        model = MagicMock(Text="")
        rich.getModel.return_value = model
        placeholder = MagicMock()
        placeholder.getPosSize.return_value = SimpleNamespace(X=4, Y=16, Width=200, Height=300)

        with patch("plugin.chatbot.rich_text_control.scroll_rich_to_tail") as mock_scroll, \
             patch("plugin.chatbot.rich_text_control._try_dialog_embedded_rich_control", return_value=None) as mock_reinsert:
            res = sync_rich_control_bounds(rich, None, placeholder)

        mock_scroll.assert_not_called()
        mock_reinsert.assert_called_once()
        assert res is rich

    def test_sync_bounds_returns_true_when_already_matching(self):
        from plugin.chatbot.rich_text_control import sync_rich_control_bounds

        rich = MagicMock()
        # placeholder rect at (4, 16, 200, 300) -> inset 8 -> (12, 24, 184, 284)
        rich.getPosSize.return_value = SimpleNamespace(X=12, Y=24, Width=184, Height=284)
        rich.getModel.return_value = MagicMock(Text="")
        placeholder = MagicMock()
        placeholder.getPosSize.return_value = SimpleNamespace(X=4, Y=16, Width=200, Height=300)

        with patch("plugin.chatbot.rich_text_control._try_dialog_embedded_rich_control") as mock_reinsert:
            res = sync_rich_control_bounds(rich, None, placeholder)
        rich.setPosSize.assert_not_called()
        mock_reinsert.assert_not_called()
        assert res is rich

    def test_sync_bounds_returns_false_when_inputs_none(self):
        from plugin.chatbot.rich_text_control import sync_rich_control_bounds

        ctrl = MagicMock()
        assert sync_rich_control_bounds(None, None, MagicMock()) is None
        assert sync_rich_control_bounds(ctrl, None, None) is ctrl
        ctrl.getPosSize.assert_not_called()

    def test_clear_control(self):
        control = MagicMock()
        model = MagicMock(Text="old")
        control.getModel.return_value = model
        clear_control(control)
        assert model.Text == ""

    def test_truncate_control_from(self):
        control = MagicMock()
        model = MagicMock(Text="hello world")
        cursor = MagicMock()
        model.createTextCursor.return_value = cursor
        control.getModel.return_value = model
        rollback_rich_insert(control, 5)
        cursor.goRight.assert_called_once_with(5, False)
        cursor.gotoEnd.assert_called_once_with(True)
        cursor.setString.assert_called_once_with("")
        assert model.Text == "hello world"

    def test_truncate_control_from_emoji(self):
        control = MagicMock()
        # "\U0001F600ab" length is 4 in UTF-16
        model = MagicMock(Text="\U0001F600ab")
        cursor = MagicMock()
        model.createTextCursor.return_value = cursor
        control.getModel.return_value = model

        from plugin.chatbot.rich_text_control import get_control_text_length
        assert get_control_text_length(control) == 4

        rollback_rich_insert(control, 2)
        cursor.goRight.assert_called_once_with(2, False)
        cursor.gotoEnd.assert_called_once_with(True)
        cursor.setString.assert_called_once_with("")

    def test_truncate_control_from_chunks_go_right(self):
        control = MagicMock()
        model = MagicMock(Text=" " * 40001)
        cursor = MagicMock()
        # Ensure it returns True so it doesn't break out of the while loop early
        cursor.goRight.return_value = True
        model.createTextCursor.return_value = cursor
        control.getModel.return_value = model
        # rollback_rich_insert bails out if start_len >= len(model.Text)
        # 40000 < 40001 so it proceeds
        rollback_rich_insert(control, 40000)

        from unittest.mock import call
        cursor.goRight.assert_has_calls([
            call(8192, False),
            call(8192, False),
            call(8192, False),
            call(8192, False),
            call(7232, False),
        ])
        cursor.gotoEnd.assert_called_once_with(True)
        cursor.setString.assert_called_once_with("")


class TestRichTextChatWidget:
    def test_rerender_paints_the_message_list(self):
        """The control is redrawn from the list. The stream offset is not a splice point."""
        from plugin.chatbot.rich_text_control import RichTextChatWidget

        widget = RichTextChatWidget(MagicMock(), MagicMock())
        session = MagicMock()
        session.messages = [{"role": "assistant", "content": "<p>Hi</p>"}]

        with patch.object(widget, "paint_session") as mock_paint:
            assert widget.rerender_last_assistant_if_html(session) is True

        mock_paint.assert_called_once_with(session)

    def test_stream_session_appends_only_the_new_text(self):
        """A growing open row appends the difference; the control is not repainted."""
        from plugin.chatbot.rich_text_control import RichTextChatWidget

        widget = RichTextChatWidget(MagicMock(), MagicMock())
        session = MagicMock(history_notice="")
        session.messages = [
            {"role": "user", "content": "q"},
            {"role": "assistant", "content": "Hel", "_open_transcript": True},
        ]
        with patch("plugin.chatbot.rich_text_control.get_control_text_length", return_value=10), \
             patch("plugin.chatbot.rich_text_paste.paint_message_items") as paint, \
             patch("plugin.chatbot.rich_text_paste.plain_append_messages") as plain:
            widget.stream_session(session)
        paint.assert_called_once()
        assert paint.call_args[0][2] == [("user", "q")]
        assert plain.call_args[0][1] == [("assistant", "Hel")]

        session.messages[-1]["content"] = "Hello"
        with patch("plugin.chatbot.rich_text_control.get_control_text_length", return_value=12), \
             patch("plugin.chatbot.rich_text_paste.paint_message_items") as paint, \
             patch("plugin.chatbot.rich_text_paste.plain_fallback_text") as fallback, \
             patch("plugin.chatbot.rich_text_control.append_text_chunk") as chunk, \
             patch("plugin.chatbot.rich_text_control.ChatTheme"):
            widget.stream_session(session)
        paint.assert_not_called()
        fallback.assert_not_called()
        assert chunk.call_args[0][1] == "lo"

    @staticmethod
    def _streaming_widget(shown, formatted_rows, formatted_len):
        """Widget whose control shows *shown*: a formatted prefix, then plain rows."""
        from plugin.chatbot.rich_text_control import RichTextChatWidget

        widget = RichTextChatWidget(MagicMock(), MagicMock())
        widget._shown = list(shown)
        widget._formatted_rows = formatted_rows
        widget._formatted_len = formatted_len
        return widget

    def test_stream_session_rewrites_only_the_plain_tail_when_a_row_is_replaced(self):
        """The committed message replacing the open row cuts at the prefix end; no clear, no paint."""
        widget = self._streaming_widget([("user", "q"), ("assistant", "<think>x</think>Hel")], 1, 10)
        session = MagicMock(history_notice="")
        session.messages = [{"role": "user", "content": "q"}, {"role": "assistant", "content": "Hello"}]
        with patch("plugin.chatbot.rich_text_paste.paint_message_items") as paint, \
             patch("plugin.chatbot.rich_text_control.clear_control") as clear, \
             patch("plugin.chatbot.rich_text_paste.plain_fallback_text", side_effect=lambda t: t), \
             patch("plugin.chatbot.rich_text_control.rollback_rich_insert") as rollback, \
             patch("plugin.chatbot.rich_text_paste.plain_append_messages") as plain:
            widget.stream_session(session)
        paint.assert_not_called()
        clear.assert_not_called()
        rollback.assert_called_once_with(widget.control, 10)
        assert plain.call_args[0][1] == [("assistant", "Hello")]
        assert widget._shown == [("user", "q"), ("assistant", "Hello")]

    def test_stream_session_appends_the_turn_user_row_formatted(self):
        """A user row that opens the turn joins the formatted prefix at the new length."""
        widget = self._streaming_widget([("user", "a"), ("assistant", "b")], 2, 20)
        session = MagicMock(history_notice="")
        session.messages = [
            {"role": "user", "content": "a"},
            {"role": "assistant", "content": "b"},
            {"role": "user", "content": "c"},
        ]
        with patch("plugin.chatbot.rich_text_paste.paint_message_items") as paint, \
             patch("plugin.chatbot.rich_text_paste.append_formatted_row", return_value=True) as rich, \
             patch("plugin.chatbot.rich_text_control.get_control_text_length", return_value=30):
            widget.stream_session(session)
        paint.assert_not_called()
        assert rich.call_args[0][2] == "c"
        assert (widget._formatted_rows, widget._formatted_len) == (3, 30)

    def test_stream_session_repaints_everything_when_the_length_cannot_be_read(self):
        """No control length means no cut offset for the tail: full repaint, as before streaming appended."""
        from plugin.chatbot.rich_text_control import RichTextChatWidget

        widget = RichTextChatWidget(MagicMock(), MagicMock())
        session = MagicMock(history_notice="")
        session.messages = [{"role": "user", "content": "q"}, {"role": "assistant", "content": "Hel"}]
        with patch("plugin.chatbot.rich_text_control.get_control_text_length", return_value=None), \
             patch("plugin.chatbot.rich_text_paste.paint_message_items") as paint, \
             patch("plugin.chatbot.rich_text_paste.plain_append_messages") as plain:
            widget.stream_session(session)
        assert paint.call_args[0][2] == [("user", "q"), ("assistant", "Hel")]
        plain.assert_not_called()
        assert widget._shown is None

    def test_stop_banner_becomes_a_plain_tail_row(self):
        """append_chunk text sits after the formatted prefix; the prefix still matches, so no full repaint."""
        widget = self._streaming_widget([("user", "q")], 1, 10)
        with patch("plugin.chatbot.rich_text_control.append_text_chunk"):
            widget.append_chunk("[Stopped by user]")
        assert widget._formatted_prefix_ok([("user", "q")]) is True
        assert widget._shown == [("user", "q"), ("assistant", "[Stopped by user]")]

    def test_next_send_after_stop_cuts_the_tail_instead_of_repainting(self):
        """The turn after Stop: tail rows rewritten from the prefix end, the control is not wiped."""
        widget = self._streaming_widget([("user", "q"), ("assistant", "par")], 1, 10)
        with patch("plugin.chatbot.rich_text_control.append_text_chunk"):
            widget.append_chunk("\n[Stopped by user]\n")
        session = MagicMock(history_notice="")
        session.messages = [
            {"role": "user", "content": "q"},
            {"role": "assistant", "content": "par"},
            {"role": "assistant", "content": "\n[Stopped by user]\n"},
            {"role": "user", "content": "q2"},
        ]
        with patch("plugin.chatbot.rich_text_paste.paint_message_items") as paint, \
             patch("plugin.chatbot.rich_text_paste.plain_append_messages") as plain, \
             patch("plugin.chatbot.rich_text_control.get_control_text_length", return_value=40):
            widget.stream_session(session)
        paint.assert_not_called()
        # The stop line now shows inside the stopped answer, so the tail is
        # cut at the prefix end and written again (no wipe of the prefix).
        assert plain.call_args[0][1] == [("assistant", "par\n\n[Stopped by user]"), ("user", "q2")]

    def test_greeting_is_part_of_the_formatted_prefix(self):
        """Turn 1 after load: the greeting painted on load stays the prefix; the user row is appended, not repainted."""
        from plugin.chatbot.rich_text_control import RichTextChatWidget

        widget = RichTextChatWidget(MagicMock(), MagicMock())
        session = MagicMock(history_notice="")
        session.messages = []
        with patch("plugin.chatbot.rich_text_control.get_control_text_length", return_value=106), \
             patch("plugin.chatbot.rich_text_paste.paint_message_items") as paint:
            widget.paint_session(session, "Hi there")
        assert paint.call_args[0][2] == [("assistant", "Hi there")]
        session.messages = [{"role": "user", "content": "q"}]
        with patch("plugin.chatbot.rich_text_paste.paint_message_items") as paint, \
             patch("plugin.chatbot.rich_text_paste.append_formatted_row", return_value=True) as rich, \
             patch("plugin.chatbot.rich_text_control.get_control_text_length", return_value=140):
            widget.stream_session(session)
        paint.assert_not_called()
        assert rich.call_args[0][2] == "q"
        assert (widget._formatted_rows, widget._formatted_len) == (2, 140)

    def test_clear_and_greeting_records_the_greeting_prefix(self):
        """After Clear the first send appends under the greeting instead of repainting."""
        from plugin.chatbot.rich_text_control import RichTextChatWidget

        widget = RichTextChatWidget(MagicMock(), MagicMock())
        with patch("plugin.chatbot.rich_text_control.get_control_text_length", return_value=50), \
             patch("plugin.chatbot.rich_text_paste.paint_message_items"):
            widget.clear_and_greeting("Hello")
        assert widget._formatted_prefix_ok([("assistant", "Hello"), ("user", "q")]) is True
        assert widget._greeting == "Hello"

    def test_full_repaint_without_a_greeting_argument_keeps_the_stored_greeting(self):
        """Stop's full repaint (paint_session(session)) draws the same greeting row the diff expects."""
        from plugin.chatbot.rich_text_control import RichTextChatWidget

        widget = RichTextChatWidget(MagicMock(), MagicMock())
        session = MagicMock(history_notice="")
        session.messages = [{"role": "user", "content": "q"}]
        with patch("plugin.chatbot.rich_text_control.get_control_text_length", return_value=10), \
             patch("plugin.chatbot.rich_text_paste.paint_message_items") as paint:
            widget.paint_session(session, "Hi there")
            widget.paint_session(session)
        assert paint.call_args[0][2] == [("assistant", "Hi there"), ("user", "q")]

    def test_paint_session_with_history_notice_after_clear(self):
        """paint_session on a cleared session with a history warning includes the notice row."""
        from plugin.chatbot.chat_session import ChatSession
        from plugin.chatbot.rich_text_control import RichTextChatWidget
        from plugin.framework.errors import WriterAgentException

        with patch("plugin.chatbot.chat_session.get_chat_history", side_effect=WriterAgentException("db down")):
            session = ChatSession(session_id="failed-db")
        session.clear()

        widget = RichTextChatWidget(MagicMock(), MagicMock())
        with patch("plugin.chatbot.rich_text_control.get_control_text_length", return_value=10), \
             patch("plugin.chatbot.rich_text_paste.paint_message_items") as paint:
            widget.paint_session(session, "Welcome")

        assert paint.call_args[0][2] == [("assistant", "Welcome"), ("assistant", session.history_notice)]

    def test_rerender_reformats_before_the_final_scroll(self):
        """One reformat per turn at Ready, then stick to the end."""
        widget = self._streaming_widget([("user", "q"), ("assistant", "Hel")], 1, 10)
        session = MagicMock(history_notice="")
        session.messages = [{"role": "user", "content": "q"}, {"role": "assistant", "content": "Hello"}]
        calls = []
        with patch("plugin.chatbot.rich_text_control.rollback_rich_insert"), \
             patch("plugin.chatbot.rich_text_paste.ensure_blank_line_after_tail"), \
             patch("plugin.chatbot.rich_text_paste.append_formatted_rows"), \
             patch("plugin.chatbot.rich_text_control.force_rich_full_reformat", side_effect=lambda c: calls.append("reformat")), \
             patch("plugin.chatbot.rich_text_control.scroll_rich_to_tail", side_effect=lambda *a, **k: calls.append("scroll")), \
             patch("plugin.chatbot.rich_text_control.get_control_text_length", return_value=20):
            assert widget.rerender_last_assistant_if_html(session) is True
        assert calls == ["reformat", "scroll"]

    def test_rerender_formats_only_this_turns_rows(self):
        """At Ready the plain tail is cut at the prefix end and appended formatted; no full paint."""
        widget = self._streaming_widget([("user", "q"), ("assistant", "Hel")], 1, 10)
        session = MagicMock(history_notice="")
        session.messages = [{"role": "user", "content": "q"}, {"role": "assistant", "content": "<b>Hello</b>"}]
        with patch.object(widget, "paint_session") as full, \
             patch("plugin.chatbot.rich_text_control.rollback_rich_insert") as rollback, \
             patch("plugin.chatbot.rich_text_paste.ensure_blank_line_after_tail"), \
             patch("plugin.chatbot.rich_text_paste.append_formatted_rows") as rich, \
             patch("plugin.chatbot.rich_text_control.force_rich_full_reformat"), \
             patch("plugin.chatbot.rich_text_control.scroll_rich_to_tail"), \
             patch("plugin.chatbot.rich_text_control.get_control_text_length", return_value=25):
            assert widget.rerender_last_assistant_if_html(session) is True
        full.assert_not_called()
        rollback.assert_called_once_with(widget.control, 10)
        assert rich.call_args[0][2] == [("assistant", "<b>Hello</b>")]
        assert (widget._formatted_rows, widget._formatted_len) == (2, 25)

    def test_calc_widget_links_assistant_rows_in_paint(self):
        from plugin.chatbot.rich_text_control import RichTextChatWidget

        widget = RichTextChatWidget(MagicMock(), MagicMock(), cell_link_sheet_names=lambda: ["Sheet1"])
        raw = [("user", "<p>Sheet1.B2</p>"), ("assistant", "<p>Total in Sheet1.B2</p>")]
        with patch("plugin.chatbot.rich_text_paste.paint_message_items") as paint, \
             patch("plugin.chatbot.rich_text_control.get_control_text_length", return_value=40):
            widget._paint_items(raw)
        painted = paint.call_args[0][2]
        assert painted[0] == ("user", "<p>Sheet1.B2</p>")
        assert 'href="cell://Sheet1.B2"' in painted[1][1]
        assert widget._shown == raw

    def test_widget_without_sheet_source_paints_rows_unchanged(self):
        from plugin.chatbot.rich_text_control import RichTextChatWidget

        widget = RichTextChatWidget(MagicMock(), MagicMock())
        raw = [("user", "<p>Sheet1.B2</p>"), ("assistant", "<p>Total in Sheet1.B2</p>")]
        with patch("plugin.chatbot.rich_text_paste.paint_message_items") as paint, \
             patch("plugin.chatbot.rich_text_control.get_control_text_length", return_value=40):
            widget._paint_items(raw)
        assert paint.call_args[0][2] == raw

    def test_calc_widget_links_tail_rows_at_turn_end(self):
        widget = self._streaming_widget([("user", "q"), ("assistant", "See")], 1, 10)
        widget.cell_link_sheet_names = lambda: ["Sheet1"]
        session = MagicMock(history_notice="")
        session.messages = [{"role": "user", "content": "q"}, {"role": "assistant", "content": "<p>See Sheet1.B2</p>"}]
        with patch("plugin.chatbot.rich_text_control.rollback_rich_insert"), \
             patch("plugin.chatbot.rich_text_paste.ensure_blank_line_after_tail"), \
             patch("plugin.chatbot.rich_text_paste.append_formatted_rows") as rich, \
             patch("plugin.chatbot.rich_text_control.force_rich_full_reformat"), \
             patch("plugin.chatbot.rich_text_control.scroll_rich_to_tail"), \
             patch("plugin.chatbot.rich_text_control.get_control_text_length", return_value=25):
            assert widget.rerender_last_assistant_if_html(session) is True
        assert 'cell://Sheet1.B2' in rich.call_args[0][2][0][1]

    def test_rerender_skips_when_there_is_no_assistant_row(self):
        from plugin.chatbot.rich_text_control import RichTextChatWidget

        widget = RichTextChatWidget(MagicMock(), MagicMock())
        session = MagicMock()
        session.messages = [{"role": "user", "content": "hi"}]

        with patch.object(widget, "paint_session") as mock_paint:
            assert widget.rerender_last_assistant_if_html(session) is False

        mock_paint.assert_not_called()

    def test_skip_legacy_assistant_stream_chunk(self):
        from plugin.chatbot.panel import skip_legacy_assistant_stream_chunk

        assert skip_legacy_assistant_stream_chunk(" AI") is False
        assert skip_legacy_assistant_stream_chunk("AI: yes") is False
        assert skip_legacy_assistant_stream_chunk("Here is a real answer with tools.") is False
        assert skip_legacy_assistant_stream_chunk("\nAI: ") is True
        assert skip_legacy_assistant_stream_chunk("AI:") is True
        assert skip_legacy_assistant_stream_chunk("[Using chat model abc]") is False

    def test_render_session_history(self):
        from plugin.chatbot.rich_text_control import RichTextChatWidget

        widget = RichTextChatWidget(MagicMock(), MagicMock())
        session = MagicMock()
        with patch("plugin.chatbot.chat_session.session_history_items", return_value=[("user", "hi")]), \
             patch("plugin.chatbot.rich_text_paste.paint_message_items") as mock_paint:
            widget.paint_session(session, greeting="Hello")
        mock_paint.assert_called_once()
        assert mock_paint.call_args.args[2] == [("user", "hi")]


class TestRichControlListenerInit:
    def setup_method(self):
        import plugin.chatbot.rich_text_control as rtc

        rtc._CONTROL_INIT_STARTED.clear()

    def teardown_method(self):
        import plugin.chatbot.rich_text_control as rtc

        rtc._CONTROL_INIT_STARTED.clear()

    def test_window_shown_no_peer_does_not_init(self):
        from plugin.chatbot.rich_text_control import RichTextControlListener

        root = MagicMock()
        root.getPeer.return_value = None
        listener = RichTextControlListener(MagicMock(), root, MagicMock(), MagicMock())
        with patch("plugin.framework.queue_executor.main.post") as mock_post, \
             patch.object(listener, "_begin_deferred_init") as mock_begin:
            listener.on_window_shown(MagicMock())
        mock_post.assert_not_called()
        mock_begin.assert_not_called()

    def test_window_shown_with_peer_begins_init(self):
        from plugin.chatbot.rich_text_control import RichTextControlListener

        root = MagicMock()
        root.getPeer.return_value = MagicMock()
        listener = RichTextControlListener(MagicMock(), root, MagicMock(), MagicMock())
        with patch.object(listener, "_begin_deferred_init") as mock_begin:
            listener.on_window_shown(MagicMock())
        mock_begin.assert_called_once()

    def test_duplicate_init_started_skips_window_shown(self):
        import plugin.chatbot.rich_text_control as rtc
        from plugin.chatbot.rich_text_control import RichTextControlListener

        root = MagicMock()
        root.getPeer.return_value = MagicMock()
        rtc._CONTROL_INIT_STARTED.add(id(root))
        listener = RichTextControlListener(MagicMock(), root, MagicMock(), MagicMock())
        with patch("plugin.framework.queue_executor.main.post") as mock_post:
            listener.on_window_shown(MagicMock())
        mock_post.assert_not_called()

    def test_eager_init_with_peer_begins_deferred_init(self):
        from plugin.chatbot.rich_text_control import RichTextControlListener

        root = MagicMock()
        root.getPeer.return_value = MagicMock()
        listener = RichTextControlListener(MagicMock(), root, MagicMock(), MagicMock())
        with patch.object(listener, "_begin_deferred_init") as mock_begin:
            listener.try_eager_init()
        mock_begin.assert_called_once()

    def test_disposing_prunes_control_init_started(self):
        import plugin.chatbot.rich_text_control as rtc
        from plugin.chatbot.rich_text_control import RichTextControlListener

        root = MagicMock()
        rtc._CONTROL_INIT_STARTED.add(id(root))
        listener = RichTextControlListener(MagicMock(), root, MagicMock(), MagicMock())
        listener.disposing(MagicMock())
        assert id(root) not in rtc._CONTROL_INIT_STARTED

    def test_disposing_allows_reinit_on_same_root_id(self):
        import plugin.chatbot.rich_text_control as rtc
        from plugin.chatbot.rich_text_control import RichTextControlListener

        root = MagicMock()
        root.getPeer.return_value = MagicMock()
        first = RichTextControlListener(MagicMock(), root, MagicMock(), MagicMock())
        with patch("plugin.framework.queue_executor.main.post"):
            first._begin_deferred_init()
        assert id(root) in rtc._CONTROL_INIT_STARTED
        first.disposing(MagicMock())
        second = RichTextControlListener(MagicMock(), root, MagicMock(), MagicMock())
        with patch("plugin.framework.queue_executor.main.post") as mock_post:
            second._begin_deferred_init()
        mock_post.assert_called_once()

    def test_disposing_clears_cell_link_spans(self):
        from plugin.calc.navigation import cell_link_registry
        from plugin.chatbot.rich_text_control import RichTextControlListener

        root = MagicMock()
        ctrl = MagicMock()
        listener = RichTextControlListener(MagicMock(), root, MagicMock(), MagicMock())
        listener.rich_control = ctrl
        cell_link_registry.add(ctrl, 0, 5, "A1")
        assert cell_link_registry.lookup(ctrl, 2) == "A1"

        listener.disposing(MagicMock())
        assert cell_link_registry.lookup(ctrl, 2) is None


class TestControlTextLength:
    def test_exception_returns_none(self):
        from plugin.chatbot.rich_text_control import get_control_text_length, rollback_rich_insert

        control = MagicMock()
        control.getModel.side_effect = RuntimeError("disposed")
        assert get_control_text_length(control) is None

        control.getModel.reset_mock()
        rollback_rich_insert(control, None)
        # Unknown length must not ask the model for a cursor (that is "delete from the start").
        control.getModel.assert_not_called()

    def test_missing_model_returns_none(self):
        from plugin.chatbot.rich_text_control import get_control_text_length

        control = MagicMock()
        control.getModel.return_value = None
        assert get_control_text_length(control) is None

    def test_empty_model_returns_zero(self):
        from plugin.chatbot.rich_text_control import get_control_text_length

        control = MagicMock()
        control.getModel.return_value = MagicMock(Text="")
        assert get_control_text_length(control) == 0


def test_widget_replace_control():
    from plugin.chatbot.rich_text_control import RichTextChatWidget

    old_ctrl = MagicMock()
    widget = RichTextChatWidget(MagicMock(), old_ctrl)
    widget._shown = [("u", "hello")]
    widget._formatted_rows = 1
    widget._formatted_len = 5

    new_ctrl = MagicMock()
    with patch("plugin.calc.navigation.cell_link_registry.clear") as mock_clear:
        widget.replace_control(new_ctrl)
        mock_clear.assert_called_once_with(old_ctrl)

    assert widget.control is new_ctrl
    assert widget._shown is None
    assert widget._formatted_rows == 0
    assert widget._formatted_len is None

    # Second replace with same object does not clear again
    with patch("plugin.calc.navigation.cell_link_registry.clear") as mock_clear2:
        widget.replace_control(new_ctrl)
        mock_clear2.assert_not_called()


def test_deferred_init_failure_clears_init_flags():
    import plugin.chatbot.rich_text_control as rtc
    from plugin.chatbot.rich_text_control import RichTextControlListener

    rtc._CONTROL_INIT_STARTED.clear()
    root = MagicMock()
    listener = RichTextControlListener(MagicMock(), root, MagicMock(), MagicMock())
    with patch("plugin.framework.queue_executor.main.post"):
        listener._begin_deferred_init()
    assert listener.initialized is True
    assert id(root) in rtc._CONTROL_INIT_STARTED

    with patch("plugin.chatbot.rich_text_control.create_sidebar_rich_text_control", return_value=None):
        listener._deferred_init()

    assert listener.initialized is False
    assert id(root) not in rtc._CONTROL_INIT_STARTED


def test_debug_env_active_follows_is_dev_build_when_dev_guard_off(monkeypatch) -> None:
    from plugin.chatbot.rich_text_control import debug_env_active

    monkeypatch.setattr("plugin.framework.thread_guard.DEV_GUARD", False, raising=False)
    monkeypatch.delenv("WRITERAGENT_TESTING", raising=False)
    assert debug_env_active() is False
    monkeypatch.setenv("WRITERAGENT_TESTING", "1")
    assert debug_env_active() is True


class _PadModel:
    """Rich model fake: records pad insert/remove around SelectAll."""

    def __init__(self, log):
        self.log = log

    def createTextCursor(self):  # noqa: N802 -- UNO name
        model = self

        class _Cursor:
            def __init__(self):
                self.selected = 0

            def gotoEnd(self, _expand):  # noqa: N802
                pass

            def goLeft(self, n, expand):  # noqa: N802
                if expand:
                    self.selected = n

            def setString(self, text):  # noqa: N802
                model.log.append(("remove_pad", self.selected, text))

            def setPropertyValue(self, name, _value):  # noqa: N802
                model.log.append(("pad_prop", name))

        return _Cursor()

    def insertControlCharacter(self, _cursor, _char, _absorb):  # noqa: N802
        self.log.append(("add_pad",))


class TestSelectAllCollapsedAndFocusSkip:
    """Stick-to-bottom must not leave All() behind, and must not run while the user is in the transcript."""

    def _control(self, log):
        control = MagicMock()
        control.getModel.return_value = _PadModel(log)
        return control

    def test_select_all_runs_between_pad_insert_and_remove(self):
        from plugin.chatbot import rich_text_control as rtc

        log = []
        control = self._control(log)

        def uno(_control, command):
            log.append(("dispatch", command))
            return True

        with patch("plugin.chatbot.rich_text_control._dispatch_rich_uno", side_effect=uno):
            rtc.scroll_rich_to_tail(control)
        steps = [e[0] for e in log if e[0] != "pad_prop"]
        # The end PaM of All() sits in the pad; deleting its node collapses the view selection.
        assert steps == ["add_pad", "dispatch", "remove_pad"]
        assert ("remove_pad", 1, "") in log
        # Pad height is a paragraph property only: a char attribute would stick to the next chunk.
        assert {e[1] for e in log if e[0] == "pad_prop"} <= {"ParaLineSpacing", "ParaTopMargin", "ParaBottomMargin"}

    def test_pad_removed_even_if_dispatch_raises(self):
        from plugin.chatbot import rich_text_control as rtc

        log = []
        control = self._control(log)
        with patch("plugin.chatbot.rich_text_control._dispatch_rich_uno", side_effect=RuntimeError("boom")):
            try:
                rtc._select_all_collapsed(control)
            except RuntimeError:
                pass
        assert [e[0] for e in log if e[0] != "pad_prop"] == ["add_pad", "remove_pad"]

    def test_no_pad_without_text_model(self):
        from plugin.chatbot import rich_text_control as rtc

        control = MagicMock()
        control.getModel.return_value = None
        with patch("plugin.chatbot.rich_text_control._dispatch_rich_uno", return_value=True) as d:
            rtc.scroll_rich_to_tail(control)
        d.assert_called_once_with(control, ".uno:SelectAll")

    def test_focused_transcript_skips_select_all_and_restore(self):
        # User is clicking/selecting in the transcript: keep their selection, do not pull focus to Ask.
        from plugin.chatbot import rich_text_control as rtc

        control = self._control([])
        tracker = rtc.RichFocusTracker(control)
        rtc._FOCUS_TRACKERS[id(control)] = tracker
        restore = MagicMock()
        try:
            tracker.focus_gained()
            with patch("plugin.chatbot.rich_text_control._dispatch_rich_uno") as d:
                rtc.scroll_rich_to_tail(control, restore_focus=restore)
            d.assert_not_called()
            restore.assert_not_called()

            with patch("plugin.chatbot.rich_text_control.collapse_rich_selection_keep_view"):
                tracker.focus_lost()
            with patch("plugin.chatbot.rich_text_control._dispatch_rich_uno", return_value=True) as d:
                rtc.scroll_rich_to_tail(control, restore_focus=restore)
            d.assert_called_once_with(control, ".uno:SelectAll")
        finally:
            rtc._FOCUS_TRACKERS.pop(id(control), None)

    def test_press_calls_on_press_and_dispose_unregisters(self):
        from plugin.chatbot import rich_text_control as rtc

        control = MagicMock()
        on_press = MagicMock()
        tracker = rtc.attach_rich_focus_tracker(control, on_press)
        try:
            assert tracker is not None
            assert rtc.attach_rich_focus_tracker(control, on_press) is tracker
            tracker.mouse_pressed()
            on_press.assert_called_once_with()
            tracker.focus_gained()
            tracker.disposed()
            assert not tracker.has_focus
            assert id(control) not in rtc._FOCUS_TRACKERS
        finally:
            rtc._FOCUS_TRACKERS.pop(id(control), None)


class _Acc:
    """Accessible node: a context with a role and children."""

    def __init__(self, role, children=()):
        self.role, self.children = role, list(children)

    def getAccessibleContext(self):
        return self

    def getAccessibleRole(self):
        return self.role

    def getAccessibleChildCount(self):
        return len(self.children)

    def getAccessibleChild(self, i):
        return self.children[i]


class _AccBar(_Acc):
    """Scroll bar node with an XAccessibleValue."""

    def __init__(self, role, value, log):
        super().__init__(role)
        self.value, self.log = value, log

    def getCurrentValue(self):
        return self.value

    def setCurrentValue(self, v):
        self.log.append(("set_scroll", v))
        self.value = v
        return True


class TestCollapseStaleSelection:
    """Leaving the transcript collapses the hidden user selection without scrolling it."""

    def test_finds_nested_scroll_bar(self):
        from plugin.chatbot import rich_text_control as rtc

        bar = _AccBar(rtc._ACC_ROLE_SCROLL_BAR, 7, [])
        root = _Acc(0, [_Acc(1), _Acc(2, [_Acc(3), bar])])
        assert rtc._rich_vscroll_accessible(root) is bar
        assert rtc._rich_vscroll_accessible(_Acc(0, [_Acc(1)])) is None

    def test_focus_lost_collapses_and_restores_scroll(self):
        from plugin.chatbot import rich_text_control as rtc

        log = []
        bar = _AccBar(rtc._ACC_ROLE_SCROLL_BAR, 40, log)
        control = MagicMock()
        control.getAccessibleContext.return_value = _Acc(0, [bar])
        tracker = rtc.RichFocusTracker(control)
        tracker.focus_gained()

        def collapse(_control):
            log.append(("collapse",))
            bar.value = 102  # SelectAll's ShowCursor scrolls to the end

        with patch("plugin.chatbot.rich_text_control._select_all_collapsed", side_effect=collapse):
            tracker.focus_lost()
        assert not tracker.has_focus
        assert log == [("collapse",), ("set_scroll", 40)]
        assert bar.value == 40

    def test_collapse_skipped_inside_scroll_to_tail(self):
        from plugin.chatbot import rich_text_control as rtc

        control = MagicMock()
        rtc._IN_SCROLL_TO_TAIL.add(id(control))
        try:
            with patch("plugin.chatbot.rich_text_control._select_all_collapsed") as sel:
                rtc.collapse_rich_selection_keep_view(control)
            sel.assert_not_called()
        finally:
            rtc._IN_SCROLL_TO_TAIL.discard(id(control))

    def test_collapse_without_scroll_bar_still_collapses(self):
        from plugin.chatbot import rich_text_control as rtc

        control = MagicMock()
        with patch("plugin.chatbot.rich_text_control._rich_vscroll_accessible", return_value=None), patch("plugin.chatbot.rich_text_control._select_all_collapsed") as sel:
            rtc.collapse_rich_selection_keep_view(control)
        sel.assert_called_once_with(control)
        assert id(control) not in rtc._IN_SCROLL_TO_TAIL


def test_insert_after_tagged_cell_link_clears_the_tag():
    """EditEngine stretches the link tag over text inserted right after it; the insert clears it."""

    from plugin.calc.navigation import CELL_LINK_FONT_PREFIX
    from plugin.chatbot.rich_text_control import _follows_cell_link, insert_string_at_rich_cursor

    model = MagicMock()
    probe = model.createTextCursor.return_value
    probe.goLeft.return_value = True
    probe.getPropertyValue.return_value = CELL_LINK_FONT_PREFIX + "Sheet2.B3"
    assert _follows_cell_link(model, MagicMock()) is True

    cursor = MagicMock()
    with patch("plugin.chatbot.rich_text_control.mark_cell_link_range") as mark:
        insert_string_at_rich_cursor(model, cursor, " after", None)
    mark.assert_called_once_with(probe, None)

    probe.getPropertyValue.return_value = ""
    assert _follows_cell_link(model, MagicMock()) is False
    with patch("plugin.chatbot.rich_text_control.mark_cell_link_range") as mark:
        insert_string_at_rich_cursor(model, cursor, " plain", None)
    mark.assert_not_called()

    probe.goLeft.return_value = False  # insert at the very start of the control
    assert _follows_cell_link(model, MagicMock()) is False


class TestLogChatTheme:
    def test_log_chat_theme_emits_debug_record_with_colors(self, caplog):
        control = MagicMock()
        control.getModel.return_value = SimpleNamespace(BackgroundColor=0x1C1C1C)
        style_window = SimpleNamespace(
            StyleSettings=SimpleNamespace(FieldColor=0xFFFFFF, DialogColor=0xEFF0F1),
        )

        with caplog.at_level(logging.DEBUG, logger="plugin.chatbot.rich_text_control"):
            log_chat_theme("paint", control, style_window)

        records = [r for r in caplog.records if "chat theme paint:" in r.getMessage()]
        assert len(records) == 1
        msg = records[0].getMessage()
        assert "is_dark=False" in msg
        assert "bg_color=0x" in msg
        assert "FieldColor=0xFFFFFF" in msg
        assert "DialogColor=0xEFF0F1" in msg
        assert "model.BackgroundColor=0x1C1C1C" in msg

    def test_log_chat_theme_missing_style_settings_does_not_raise(self, caplog):
        class _BrokenStyleWindow:
            @property
            def StyleSettings(self):
                raise RuntimeError("UNO disposed")

        control = MagicMock()
        control.getModel.side_effect = RuntimeError("no model")

        with caplog.at_level(logging.DEBUG, logger="plugin.chatbot.rich_text_control"):
            log_chat_theme("create", control, _BrokenStyleWindow())
            log_chat_theme("paint", control, None)

        create_records = [r for r in caplog.records if "chat theme create:" in r.getMessage()]
        assert len(create_records) == 1
        assert "FieldColor=None" in create_records[0].getMessage()
        assert "DialogColor=None" in create_records[0].getMessage()
        assert "model.BackgroundColor=None" in create_records[0].getMessage()

        paint_records = [r for r in caplog.records if "chat theme paint:" in r.getMessage()]
        assert len(paint_records) == 1
        assert "FieldColor=None DialogColor=None" in paint_records[0].getMessage()

    def test_log_chat_theme_silent_at_default_level(self, caplog):
        control = MagicMock()
        control.getModel.return_value = SimpleNamespace(BackgroundColor=0xFFFFFF)

        with caplog.at_level(logging.INFO, logger="plugin.chatbot.rich_text_control"):
            log_chat_theme("paint", control, None)

        assert not [r for r in caplog.records if "chat theme" in r.getMessage()]
