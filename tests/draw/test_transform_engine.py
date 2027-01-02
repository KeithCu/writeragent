# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for Draw/Impress transform engine cursor formatting and typing safety."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import MagicMock, patch

from plugin.draw.bridge import SLIDE_TYPING_WARNING
from plugin.draw.transform import TransformDocumentStructure
from plugin.draw.transform_engine import SlideCommandEngine, _apply_cursor_uno_format
from plugin.framework.errors import ToolExecutionError


class _FakePage:
    def __init__(self, name: str, layout: int = 0) -> None:
        self.Name = name
        self.Layout = layout


class _FakePages:
    def __init__(self, pages: list[_FakePage]) -> None:
        self._pages = pages

    def getCount(self) -> int:
        return len(self._pages)

    def getByIndex(self, idx: int) -> _FakePage:
        return self._pages[idx]


def _make_ctx() -> MagicMock:
    ctx = MagicMock()
    ctx.doc = MagicMock()
    ctx.ctx = MagicMock()
    ctx.active_page_index = 0
    return ctx


def test_apply_cursor_uno_format_color_clears_char_color_theme() -> None:
    props: dict[str, Any] = {"CharColor": 0xED7D31, "CharColorTheme": 4}
    cursor = MagicMock()
    info = MagicMock()
    info.hasPropertyByName.side_effect = lambda name: name in props
    cursor.getPropertySetInfo.return_value = info
    cursor.setPropertyValue.side_effect = props.__setitem__

    assert _apply_cursor_uno_format(cursor, ".uno:Color", {"Color.Color": 0x0000FF}) is True
    assert props["CharColor"] == 0x0000FF
    assert props["CharColorTheme"] == -1


def test_set_layout_uses_assign_layout_with_undo_and_falls_back_when_skipped() -> None:
    page0 = _FakePage("Slide0", layout=0)
    page1 = _FakePage("Slide1", layout=0)
    pages = _FakePages([page0, page1])

    with patch("plugin.draw.transform_engine.DrawBridge") as bridge_cls:
        bridge = bridge_cls.return_value
        bridge.get_pages.return_value = pages
        bridge.get_active_page_index.return_value = 0
        bridge.user_edits_text.return_value = True

        # Shown slide: assign_layout_with_undo succeeds, so direct page.Layout write is skipped.
        bridge.assign_layout_with_undo.return_value = True
        shown_res = SlideCommandEngine(_make_ctx()).apply(
            {"Transforms": {"SlideCommands": [{"ChangeLayoutByName": "title_only"}]}}
        )
        assert shown_res["status"] == "ok"
        assert shown_res["applied"] == ["ChangeLayoutByName:19"]
        assert shown_res["warnings"] == [SLIDE_TYPING_WARNING]
        bridge.assign_layout_with_undo.assert_called_once_with(page0, 0, 19)
        assert page0.Layout == 0
        bridge.set_current_page_index.assert_not_called()

        # Other slide: assign_layout_with_undo returns False, so fallback writes page.Layout.
        bridge.assign_layout_with_undo.reset_mock()
        bridge.assign_layout_with_undo.return_value = False
        other_res = SlideCommandEngine(_make_ctx()).apply(
            {"Transforms": {"SlideCommands": [{"JumpToSlide": 1}, {"ChangeLayoutByName": "title_only"}]}}
        )
        assert other_res["status"] == "ok"
        assert other_res["applied"] == ["JumpToSlide:1", "ChangeLayoutByName:19"]
        assert other_res["warnings"] == [SLIDE_TYPING_WARNING]
        bridge.assign_layout_with_undo.assert_called_once_with(page1, 1, 19)
        assert page1.Layout == 19
        bridge.set_current_page_index.assert_not_called()


def test_apply_skips_view_switch_while_typing_on_success_and_error() -> None:
    pages_list = [_FakePage("Slide0"), _FakePage("Slide1")]
    pages = _FakePages(pages_list)

    with patch("plugin.draw.transform_engine.DrawBridge") as bridge_cls:
        bridge = bridge_cls.return_value
        bridge.get_pages.return_value = pages
        bridge.get_active_page_index.return_value = 0

        def _insert_master(**_kwargs: Any) -> tuple[_FakePage, int]:
            p = _FakePage("Inserted")
            pages_list.insert(1, p)
            return p, 1

        def _duplicate(idx: int, switch: bool = True) -> _FakePage:
            p = _FakePage("Dup")
            pages_list.insert(idx + 1, p)
            return p

        bridge.insert_slide_from_master.side_effect = _insert_master
        bridge.duplicate_slide.side_effect = _duplicate

        # While typing: no switch on insert, duplicate, ok return, or error paths.
        bridge.user_edits_text.return_value = True
        ok_res = SlideCommandEngine(_make_ctx()).apply(
            {"Transforms": {"SlideCommands": [{"InsertMasterSlide": 0}, {"DuplicateSlide": 1}]}}
        )
        assert ok_res["status"] == "ok"
        assert ok_res["warnings"] == [SLIDE_TYPING_WARNING]
        assert bridge.insert_slide_from_master.call_args.kwargs["switch"] is False
        assert bridge.duplicate_slide.call_args.kwargs["switch"] is False
        bridge.set_current_page_index.assert_not_called()

        err_res = SlideCommandEngine(_make_ctx()).apply(
            {"Transforms": {"SlideCommands": [{"DeleteSlide": 99}]}}
        )
        assert err_res["status"] == "error"
        assert err_res["failed_at"] == 0
        bridge.set_current_page_index.assert_not_called()

        bridge.rename_slide.side_effect = RuntimeError("boom")
        exc_res = SlideCommandEngine(_make_ctx()).apply(
            {"Transforms": {"SlideCommands": [{"RenameSlide": "X"}]}}
        )
        assert exc_res["status"] == "error"
        assert exc_res["failed_at"] == 0
        assert exc_res["message"] == "RenameSlide failed: boom"
        assert "code" not in exc_res
        bridge.set_current_page_index.assert_not_called()

        # Not typing: view switches normally.
        bridge.user_edits_text.return_value = False
        bridge.insert_slide_from_master.reset_mock()
        bridge.duplicate_slide.reset_mock()
        normal_res = SlideCommandEngine(_make_ctx()).apply(
            {"Transforms": {"SlideCommands": [{"InsertMasterSlide": 0}, {"DuplicateSlide": 1}]}}
        )
        assert normal_res["status"] == "ok"
        assert normal_res["warnings"] == []
        assert bridge.insert_slide_from_master.call_args.kwargs["switch"] is True
        assert bridge.duplicate_slide.call_args.kwargs["switch"] is True
        bridge.set_current_page_index.assert_called_once_with(2)


def test_move_slide_typing_refusal_wording_and_code_depend_on_applied() -> None:
    pages = _FakePages([_FakePage("A"), _FakePage("B")])
    bridge_msg = (
        "The user is typing in a text box. Nothing was changed; try again in a moment, "
        "or ask the user to click an empty part of the slide."
    )

    with patch("plugin.draw.transform_engine.DrawBridge") as bridge_cls:
        bridge = bridge_cls.return_value
        bridge.get_pages.return_value = pages
        bridge.get_active_page_index.return_value = 0
        bridge.user_edits_text.return_value = True
        bridge.rename_slide.return_value = True
        bridge.move_slide.side_effect = ToolExecutionError(bridge_msg, code="USER_IS_TYPING")

        # First step: nothing changed yet -> keep USER_IS_TYPING and bridge wording.
        first_res = TransformDocumentStructure().execute(
            _make_ctx(),
            transform=json.dumps({"Transforms": {"SlideCommands": [{"MoveSlide.0": 1}]}}),
        )
        assert first_res["status"] == "error"
        assert first_res["code"] == "USER_IS_TYPING"
        assert "Nothing was changed" in first_res["message"]
        assert first_res["details"]["applied"] == []
        assert first_res["details"]["failed_at"] == 0
        bridge.set_current_page_index.assert_not_called()

        # JumpToSlide only moves the engine's slide index -> still USER_IS_TYPING and "Nothing was changed".
        jump_res = TransformDocumentStructure().execute(
            _make_ctx(),
            transform=json.dumps({"Transforms": {"SlideCommands": [{"JumpToSlide": 1}, {"MoveSlide": 0}]}}),
        )
        assert jump_res["status"] == "error"
        assert jump_res["code"] == "USER_IS_TYPING"
        assert "Nothing was changed" in jump_res["message"]
        assert jump_res["details"]["applied"] == ["JumpToSlide:1"]
        assert jump_res["details"]["failed_at"] == 1
        bridge.set_current_page_index.assert_not_called()

        # After an earlier step: must not claim nothing was changed or return USER_IS_TYPING.
        later_res = TransformDocumentStructure().execute(
            _make_ctx(),
            transform=json.dumps(
                {"Transforms": {"SlideCommands": [{"RenameSlide": "Renamed"}, {"MoveSlide.0": 1}]}}
            ),
        )
        assert later_res["status"] == "error"
        assert later_res["code"] == "TOOL_EXECUTION_ERROR"
        assert "Nothing was changed" not in later_res["message"]
        assert all("Nothing was changed" not in w for w in later_res["details"]["warnings"])
        assert later_res["details"]["applied"] == ["RenameSlide:Renamed"]
        assert later_res["details"]["failed_at"] == 1
        bridge.set_current_page_index.assert_not_called()

        # Text edit opened after the initial snapshot: USER_IS_TYPING must still skip view switch.
        bridge.user_edits_text.return_value = False
        late_edit_res = TransformDocumentStructure().execute(
            _make_ctx(),
            transform=json.dumps({"Transforms": {"SlideCommands": [{"MoveSlide.0": 1}]}}),
        )
        assert late_edit_res["status"] == "error"
        assert late_edit_res["code"] == "USER_IS_TYPING"
        bridge.set_current_page_index.assert_not_called()
