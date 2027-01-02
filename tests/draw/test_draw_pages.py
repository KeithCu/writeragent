# WriterAgent — unit tests for core slide lifecycle tools
# SPDX-License-Identifier: GPL-3.0-or-later

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from plugin.draw.bridge import DrawBridge
from plugin.draw.pages import (
    AddSlide,
    DeleteSlide,
    DuplicateSlide,
    GetPresentationInfo,
    ListPages,
    MoveSlide,
    ReadSlideText,
    RenameSlide,
    SetActivePage,
)
from plugin.framework.doc_type import DRAW_DOCUMENT_SERVICE, IMPRESS_DOCUMENT_SERVICE
from plugin.framework.errors import DocumentDisposedError
from plugin.tests.testing_utils import DisposedException


def _ctx():
    return MagicMock()


# A presentation model supports both services; DrawingDocument alone is Draw.
_IMPRESS_SERVICES = frozenset({IMPRESS_DOCUMENT_SERVICE, DRAW_DOCUMENT_SERVICE})


def _impress_ctx():
    ctx = MagicMock()
    ctx.doc.supportsService.side_effect = lambda name: name in _IMPRESS_SERVICES
    return ctx


def _draw_ctx():
    ctx = MagicMock()
    ctx.doc.supportsService.return_value = False
    return ctx


def _add_slide_bridge(page, active_idx=1, page_count=1, landed=None):
    bridge = MagicMock()
    bridge.user_edits_text.return_value = False
    bridge.insert_slide_with_undo.return_value = None
    # create_slide returns the page and the slot it actually occupies.
    if landed is None:
        landed = page_count
    bridge.create_slide.return_value = (page, landed)
    bridge.get_active_page_index.return_value = active_idx
    bridge.get_pages.return_value.getCount.return_value = page_count
    return bridge


def test_add_slide_impress_defaults_to_text_layout():
    ctx = _impress_ctx()
    page = MagicMock()
    page.Layout = 20
    with patch("plugin.draw.pages.DrawBridge") as bridge_cls:
        bridge_cls.return_value = _add_slide_bridge(page, active_idx=1)
        out = AddSlide().execute(ctx, activate=True)
    assert out["status"] == "ok"
    assert out["layout"] == "text"
    assert out["active_page_index"] == 1
    assert "placeholders_hint" in out
    assert page.Layout == 1


def test_add_slide_blank_and_none_escape():
    ctx = _impress_ctx()
    page = MagicMock()
    page.Layout = 20
    with patch("plugin.draw.pages.DrawBridge") as bridge_cls:
        bridge_cls.return_value = _add_slide_bridge(page)
        out = AddSlide().execute(ctx, layout="none", activate=True)
    assert out["status"] == "ok"
    assert out["layout"] == "blank"
    assert page.Layout == 20

    page.Layout = 20
    with patch("plugin.draw.pages.DrawBridge") as bridge_cls:
        bridge_cls.return_value = _add_slide_bridge(page)
        out = AddSlide().execute(ctx, layout="blank", activate=True)
    assert out["layout"] == "blank"
    assert page.Layout == 20


def test_add_slide_draw_ignores_layout():
    ctx = _draw_ctx()
    page = MagicMock()
    page.Layout = 99
    with patch("plugin.draw.pages.DrawBridge") as bridge_cls:
        bridge_cls.return_value = _add_slide_bridge(page, active_idx=0)
        out = AddSlide().execute(ctx, layout="text", activate=True)
    assert out["status"] == "ok"
    assert "layout" not in out
    assert "placeholders_hint" not in out
    assert page.Layout == 99


def test_add_slide_unknown_layout_errors_before_create():
    ctx = _impress_ctx()
    with patch("plugin.draw.pages.DrawBridge") as bridge_cls:
        out = AddSlide().execute(ctx, layout="not_a_layout", activate=True)
    assert out["status"] == "error"
    bridge_cls.return_value.create_slide.assert_not_called()


def test_add_slide_reports_inserted_index_not_stale_active():
    """Impress get_active_page_index can stay 0; report the created page."""
    ctx = _impress_ctx()
    page = MagicMock()
    page.Layout = 20
    with patch("plugin.draw.pages.DrawBridge") as bridge_cls:
        bridge_cls.return_value = _add_slide_bridge(page, active_idx=0, page_count=1)
        out = AddSlide().execute(ctx, activate=True)
    assert out["active_page_index"] == 1
    assert out["layout"] == "text"


def test_add_slide_reports_landed_index_for_page_zero():
    """page=0 must report the slot create_slide actually filled, not a stale active page."""
    ctx = _impress_ctx()
    page = MagicMock()
    page.Layout = 20
    with (
        patch("plugin.draw.pages.DrawBridge") as bridge_cls,
        patch("plugin.draw.pages.inherit_master_from_neighbor", return_value="Designed") as inherit,
    ):
        bridge_cls.return_value = _add_slide_bridge(page, active_idx=2, page_count=3, landed=0)
        out = AddSlide().execute(ctx, page=0, activate=True)
    assert out["active_page_index"] == 0
    assert out["master"] == "Designed"
    assert inherit.call_args[0][2] == 0
    assert inherit.call_args[0][1] is page


def test_delete_slide_refuses_only_page():
    ctx = _ctx()
    page = MagicMock()
    with patch("plugin.draw.pages.DrawBridge") as bridge_cls:
        bridge = bridge_cls.return_value
        pages = bridge.get_pages.return_value
        pages.getCount.return_value = 1
        bridge.resolve_page.return_value = (page, 0)
        out = DeleteSlide().execute(ctx, page=0)
    assert out["status"] == "error"
    assert out["message"] == "Cannot delete the only slide"
    pages.remove.assert_not_called()
    bridge.delete_slide.assert_not_called()


def test_delete_slide_removes_page_when_another_remains():
    ctx = _ctx()
    page = MagicMock()
    with patch("plugin.draw.pages.DrawBridge") as bridge_cls:
        bridge = bridge_cls.return_value
        pages = bridge.get_pages.return_value
        pages.getCount.return_value = 2
        bridge.resolve_page.return_value = (page, 1)
        bridge.get_active_page_index.return_value = 0
        out = DeleteSlide().execute(ctx, page=1)
    assert out["status"] == "ok"
    bridge.resolve_page.assert_called_once_with(1)
    bridge.delete_slide.assert_called_once_with(1)
    pages.remove.assert_not_called()
    assert out["active_page_index"] == 0


def test_bridge_duplicate_calls_doc_duplicate():
    source = object()
    copy = object()
    pages = MagicMock()
    pages.getCount.return_value = 2
    pages.getByIndex.return_value = source
    doc = MagicMock()
    doc.getDrawPages.return_value = pages
    doc.duplicate.return_value = copy
    doc.getCurrentController.return_value = None
    bridge = DrawBridge(doc)
    out = bridge.duplicate_slide(0, switch=True)
    doc.duplicate.assert_called_once_with(source)
    assert out is copy


def test_duplicate_slide_ok():
    ctx = _ctx()
    with patch("plugin.draw.pages.DrawBridge") as bridge_cls:
        bridge = bridge_cls.return_value
        bridge.user_edits_text.return_value = False
        bridge.duplicate_slide_with_undo.return_value = None
        bridge.get_pages.return_value.getCount.return_value = 2
        bridge.get_active_page_index.return_value = 1
        bridge.resolve_page.return_value = (MagicMock(), 0)
        with patch("plugin.draw.pages.shape_names", return_value=["Box1"]), patch("plugin.draw.pages.restore_shape_names") as restore, patch("plugin.draw.pages.iter_shape_addresses", return_value=[]):
            out = DuplicateSlide().execute(ctx, page=0, activate=True)
    assert out["status"] == "ok"
    bridge.duplicate_slide.assert_called_once_with(0, switch=True)
    restore.assert_called_once_with(bridge.duplicate_slide.return_value, ["Box1"])
    assert out["active_page_index"] == 1


def test_add_slide_native_path_skips_create_slide():
    ctx = _impress_ctx()
    page = MagicMock()
    page.MasterPage.Name = "Designed"
    with patch("plugin.draw.pages.DrawBridge") as bridge_cls:
        bridge = bridge_cls.return_value
        bridge.user_edits_text.return_value = False
        bridge.insert_slide_with_undo.return_value = (page, 2)
        bridge.set_current_page_index.return_value = True
        out = AddSlide().execute(ctx, page=2, layout="title_only", activate=True)
    assert out["status"] == "ok"
    assert out["layout"] == "title_only"
    assert out["master"] == "Designed"
    assert out["active_page_index"] == 2
    assert "placeholders_hint" in out
    bridge.create_slide.assert_not_called()
    bridge.set_current_page_index.assert_called_once_with(2)


def test_duplicate_slide_native_path_skips_api_duplicate():
    ctx = _ctx()
    copy_page = MagicMock()
    with patch("plugin.draw.pages.DrawBridge") as bridge_cls:
        bridge = bridge_cls.return_value
        bridge.user_edits_text.return_value = False
        bridge.duplicate_slide_with_undo.return_value = copy_page
        bridge.resolve_page.return_value = (MagicMock(), 1)
        with patch("plugin.draw.pages.shape_names", return_value=["Box1"]), patch("plugin.draw.pages.restore_shape_names") as restore, patch("plugin.draw.pages.iter_shape_addresses", return_value=[]):
            out = DuplicateSlide().execute(ctx, page=1, activate=True)
    assert out["status"] == "ok"
    restore.assert_called_once_with(copy_page, ["Box1"])
    assert out["active_page_index"] == 2
    bridge.duplicate_slide.assert_not_called()
    bridge.set_current_page_index.assert_called_once_with(2)


@pytest.mark.parametrize("tool_cls", [DuplicateSlide, SetActivePage])
def test_page_tools_propagate_out_of_range(tool_cls):
    from plugin.framework.errors import ToolExecutionError

    ctx = _ctx()
    with patch("plugin.draw.pages.DrawBridge") as bridge_cls:
        bridge = bridge_cls.return_value
        bridge.resolve_page.side_effect = ToolExecutionError("Page index 5 out of range.")
        with pytest.raises(ToolExecutionError):
            tool_cls().execute(ctx, page=5)
    bridge.set_current_page_index.assert_not_called()


def test_move_slide_failure():
    ctx = _ctx()
    with patch("plugin.draw.pages.DrawBridge") as bridge_cls:
        bridge_cls.return_value.move_slide.return_value = False
        out = MoveSlide().execute(ctx, from_page=0, to_page=2)
    assert out["status"] == "error"


class _FakePages:
    def __init__(self, names: list[str]) -> None:
        self._pages = [SimpleNamespace(Name=name, getCount=lambda: 0) for name in names]

    def getCount(self) -> int:
        return len(self._pages)

    def getByIndex(self, idx: int) -> object:
        return self._pages[idx]


def test_move_slide_ok():
    ctx = _ctx()
    with patch("plugin.draw.pages.DrawBridge") as bridge_cls:
        bridge = bridge_cls.return_value
        bridge.user_edits_text.return_value = False
        bridge.get_pages.return_value = _FakePages(["A", "B"])
        bridge.move_slide.return_value = True
        bridge.last_move_undo_recorded = True
        bridge.get_active_page_index.return_value = 1
        out = MoveSlide().execute(ctx, from_page=0, to_page=1)
    assert out["status"] == "ok"
    assert out["to_page"] == 1
    assert out["pages"] == [{"index": 0, "name": "A", "title": ""}, {"index": 1, "name": "B", "title": ""}]
    assert "warnings" not in out
    bridge.move_slide.assert_called_once_with(0, 1)


def test_move_slide_warns_when_undo_was_not_recorded():
    ctx = _ctx()
    with patch("plugin.draw.pages.DrawBridge") as bridge_cls:
        bridge = bridge_cls.return_value
        bridge.user_edits_text.return_value = False
        bridge.get_pages.return_value = _FakePages(["A", "B"])
        bridge.move_slide.return_value = True
        bridge.last_move_undo_recorded = False
        bridge.get_active_page_index.return_value = 1
        out = MoveSlide().execute(ctx, from_page=0, to_page=1)
    assert out["status"] == "ok"
    assert any("undo" in w.lower() for w in out.get("warnings", []))


class _RenameFakePages:
    def __init__(self, pages):
        self._pages = pages

    def getCount(self):
        return len(self._pages)

    def getByIndex(self, idx):
        return self._pages[idx]


def _make_rename_deck(names):
    pages = [SimpleNamespace(Name=n) for n in names]
    fake_pages = _RenameFakePages(pages)

    def _set_name(idx, value):
        pages[idx].Name = f"page{idx + 1}" if value.startswith("Slide ") else value
        return True

    return pages, fake_pages, _set_name


def test_rename_slide_ok():
    ctx = _ctx()
    pages, fake_pages, set_name = _make_rename_deck(["page1", "page2", "page3"])
    with patch("plugin.draw.pages.DrawBridge") as bridge_cls:
        bridge = bridge_cls.return_value
        bridge.get_pages.return_value = fake_pages
        bridge.resolve_page.side_effect = lambda idx: (pages[idx], idx)
        bridge.rename_slide.side_effect = set_name
        bridge.get_active_page_index.return_value = 0
        out = RenameSlide().execute(ctx, page=2, name="Agenda")
    assert out["status"] == "ok"
    assert out["name"] == "Agenda"
    assert pages[2].Name == "Agenda"


@pytest.mark.parametrize("bad_name", ["", "   "])
def test_rename_slide_missing_name(bad_name):
    out = RenameSlide().execute(_ctx(), page=0, name=bad_name)
    assert out["status"] == "error"


@pytest.mark.parametrize("dup_name", ["Intro", " Intro ", "page3"])
def test_rename_slide_rejects_name_used_by_other_slide(dup_name):
    ctx = _ctx()
    pages, fake_pages, set_name = _make_rename_deck(["Intro", "page2", "page3"])
    with patch("plugin.draw.pages.DrawBridge") as bridge_cls:
        bridge = bridge_cls.return_value
        bridge.get_pages.return_value = fake_pages
        bridge.resolve_page.side_effect = lambda idx: (pages[idx], idx)
        bridge.rename_slide.side_effect = set_name
        out = RenameSlide().execute(ctx, page=1, name=dup_name)
    assert out["status"] == "error"
    assert out["code"] == "INVALID_PARAM"
    assert [p.Name for p in pages] == ["Intro", "page2", "page3"]
    bridge.rename_slide.assert_not_called()


def test_rename_slide_reserved_label_keeps_previous_name():
    ctx = _ctx()
    pages, fake_pages, set_name = _make_rename_deck(["page1", "Intro", "page3"])
    with patch("plugin.draw.pages.DrawBridge") as bridge_cls:
        bridge = bridge_cls.return_value
        bridge.get_pages.return_value = fake_pages
        bridge.resolve_page.side_effect = lambda idx: (pages[idx], idx)
        bridge.rename_slide.side_effect = set_name
        out = RenameSlide().execute(ctx, page=1, name="Slide 9")
    assert out["status"] == "error"
    assert out["code"] == "INVALID_PARAM"
    assert pages[1].Name == "Intro"
    assert "Intro" in out["message"]


def test_rename_slide_same_name_ok():
    ctx = _ctx()
    pages, fake_pages, set_name = _make_rename_deck(["page1", "Intro", "page3"])
    with patch("plugin.draw.pages.DrawBridge") as bridge_cls:
        bridge = bridge_cls.return_value
        bridge.get_pages.return_value = fake_pages
        bridge.resolve_page.side_effect = lambda idx: (pages[idx], idx)
        bridge.rename_slide.side_effect = set_name
        bridge.get_active_page_index.return_value = 1
        out = RenameSlide().execute(ctx, page=1, name="Intro")
    assert out["status"] == "ok"
    assert out["name"] == "Intro"
    assert pages[1].Name == "Intro"


def test_move_slide_reports_rollback_message():
    from plugin.draw.bridge import PageExchangeRollbackError

    ctx = _ctx()
    with patch("plugin.draw.pages.DrawBridge") as bridge_cls:
        bridge_cls.return_value.move_slide.side_effect = PageExchangeRollbackError("shapes are on the last slide")
        out = MoveSlide().execute(ctx, from_page=0, to_page=1)
    assert out["status"] == "error"
    assert "shapes are on the last slide" in out["message"]
    assert "Could not move slide" not in out["message"]


def test_move_and_add_slide_report_unsupported_fallback_reason():
    from plugin.draw.bridge import SlideMoveUnsupportedError

    ctx = _ctx()
    msg = "slide 0 has a custom background that the fallback cannot carry over."
    with patch("plugin.draw.pages.DrawBridge") as bridge_cls:
        bridge_cls.return_value.move_slide.side_effect = SlideMoveUnsupportedError(msg)
        out = MoveSlide().execute(ctx, from_page=0, to_page=1)
    assert out["status"] == "error"
    assert "custom background" in out["message"]

    with patch("plugin.draw.pages.DrawBridge") as bridge_cls:
        bridge_cls.return_value.insert_slide_with_undo.return_value = None
        bridge_cls.return_value.create_slide.side_effect = SlideMoveUnsupportedError(msg)
        out_add = AddSlide().execute(ctx, page=0, activate=True)
    assert out_add["status"] == "error"
    assert "custom background" in out_add["message"]


def test_add_slide_cleanup_reraises_dispose():
    ctx = _impress_ctx()
    page = MagicMock()
    with (
        patch("plugin.draw.pages.DrawBridge") as bridge_cls,
        patch("plugin.draw.pages.inherit_master_from_neighbor", side_effect=RuntimeError("no master")),
    ):
        bridge = _add_slide_bridge(page)
        bridge.get_pages.return_value.remove.side_effect = DisposedException("doc disposed")
        bridge_cls.return_value = bridge
        with pytest.raises(DisposedException):
            AddSlide().execute(ctx, activate=True)


def test_add_slide_cleanup_still_returns_layout_error_when_remove_fails():
    ctx = _impress_ctx()
    page = MagicMock()
    with (
        patch("plugin.draw.pages.DrawBridge") as bridge_cls,
        patch("plugin.draw.pages.inherit_master_from_neighbor", side_effect=RuntimeError("no master")),
    ):
        bridge = _add_slide_bridge(page)
        bridge.get_pages.return_value.remove.side_effect = RuntimeError("remove failed")
        bridge_cls.return_value = bridge
        out = AddSlide().execute(ctx, activate=True)
    assert out["status"] == "error"
    assert "Failed to set layout or master" in out["message"]
    assert "no master" in out["message"]


def test_set_active_page_delegates_and_is_not_a_mutation():
    tool = SetActivePage()
    assert tool.is_mutation is False
    assert tool.detects_mutation() is False

    ctx = _ctx()
    with patch("plugin.draw.pages.DrawBridge") as bridge_cls:
        bridge = bridge_cls.return_value
        bridge.get_pages.return_value.getCount.return_value = 3
        bridge.set_current_page_index.return_value = True
        out = tool.execute(ctx, page=1)
    assert out["status"] == "ok"
    assert out["active_page_index"] == 1
    bridge.set_current_page_index.assert_called_once_with(1)
    ctx.doc.getCurrentController.assert_not_called()


def test_set_active_page_reraises_dispose():
    ctx = _ctx()
    with patch("plugin.draw.pages.DrawBridge") as bridge_cls:
        bridge = bridge_cls.return_value
        bridge.get_pages.return_value.getCount.return_value = 3
        bridge.set_current_page_index.side_effect = DisposedException("controller disposed")
        with pytest.raises(DisposedException):
            SetActivePage().execute(ctx, page=1)


def test_set_active_page_false_is_tool_error():
    ctx = _ctx()
    with patch("plugin.draw.pages.DrawBridge") as bridge_cls:
        bridge = bridge_cls.return_value
        bridge.get_pages.return_value.getCount.return_value = 3
        bridge.resolve_page.return_value = (MagicMock(), 1)
        bridge.set_current_page_index.return_value = False
        out = SetActivePage().execute(ctx, page=1)
    assert out["status"] == "error"
    assert out["message"] == "Failed to set active page."
    assert "controller does not support" not in out["message"]


def test_add_slide_switches_only_after_layout():
    ctx = _impress_ctx()
    page = MagicMock()
    page.Layout = 20
    with patch("plugin.draw.pages.DrawBridge") as bridge_cls:
        bridge = bridge_cls.return_value
        bridge.user_edits_text.return_value = False
        bridge.insert_slide_with_undo.return_value = None
        bridge.create_slide.return_value = (page, 4)
        bridge.get_pages.return_value.getCount.return_value = 4
        out = AddSlide().execute(ctx, activate=True)
    assert out["status"] == "ok"
    assert out["active_page_index"] == 4
    bridge.create_slide.assert_called_once()
    assert bridge.create_slide.call_args.kwargs.get("switch") is False
    bridge.set_current_page_index.assert_called_once_with(4)
    method_names = [call[0] for call in bridge.method_calls]
    assert method_names.index("create_slide") < method_names.index("set_current_page_index")


def test_add_slide_skips_switch_when_post_insert_fails():
    ctx = _impress_ctx()
    page = MagicMock()
    with (
        patch("plugin.draw.pages.DrawBridge") as bridge_cls,
        patch("plugin.draw.pages.inherit_master_from_neighbor", side_effect=RuntimeError("no master")),
    ):
        bridge = _add_slide_bridge(page)
        bridge_cls.return_value = bridge
        out = AddSlide().execute(ctx, activate=True)
    assert out["status"] == "error"
    assert "Failed to set layout or master" in out["message"]
    assert "no master" in out["message"]
    assert bridge.create_slide.call_args.kwargs.get("switch") is False
    bridge.set_current_page_index.assert_not_called()


def test_add_slide_activate_false_does_not_switch():
    ctx = _impress_ctx()
    page = MagicMock()
    page.Layout = 20
    with patch("plugin.draw.pages.DrawBridge") as bridge_cls:
        bridge = _add_slide_bridge(page, active_idx=2)
        bridge_cls.return_value = bridge
        out = AddSlide().execute(ctx, activate=False)
    assert out["status"] == "ok"
    assert out["active_page_index"] == 2
    bridge.set_current_page_index.assert_not_called()


def test_list_pages_returns_index_name_and_title():
    ctx = _ctx()
    title_shape = MagicMock()
    title_shape.Name = ""
    title_shape.getShapeType.return_value = "com.sun.star.presentation.TitleTextShape"
    title_shape.getString.return_value = "Agenda Title"

    p0 = MagicMock()
    p0.Name = "Agenda"
    p0.getCount.return_value = 1
    p0.getByIndex.return_value = title_shape
    p1 = MagicMock()
    p1.Name = ""
    p1.getCount.return_value = 0
    p2 = MagicMock()
    p2.Name = "   "
    p2.getCount.return_value = 0
    p3 = MagicMock()
    p3.Name = "page4"
    p3.getCount.return_value = 0
    pages_mock = MagicMock()
    pages_mock.getCount.return_value = 4
    pages_mock.getByIndex.side_effect = [p0, p1, p2, p3]

    with patch("plugin.draw.pages.DrawBridge") as bridge_cls:
        bridge = bridge_cls.return_value
        bridge.get_pages.return_value = pages_mock
        bridge.get_active_page_index.return_value = 0
        out = ListPages().execute(ctx)
    assert out["status"] == "ok"
    assert out["count"] == 4
    assert out["pages"] == [
        {"index": 0, "name": "Agenda", "title": "Agenda Title"},
        {"index": 1, "name": "", "title": "", "default_name": True},
        {"index": 2, "name": "", "title": "", "default_name": True},
        {"index": 3, "name": "page4", "title": "", "default_name": True},
    ]


def test_list_pages_reraises_dispose_from_name():
    class _DisposedPage:
        @property
        def Name(self) -> str:
            raise DisposedException("page disposed")

    ctx = _ctx()
    pages_mock = MagicMock()
    pages_mock.getCount.return_value = 1
    pages_mock.getByIndex.return_value = _DisposedPage()

    with patch("plugin.draw.pages.DrawBridge") as bridge_cls:
        bridge = bridge_cls.return_value
        bridge.get_pages.return_value = pages_mock
        with pytest.raises(DisposedException):
            ListPages().execute(ctx)


def test_add_slide_reports_actual_active_page_when_switch_fails():
    ctx = _impress_ctx()
    page = MagicMock()
    page.Layout = 20
    with (
        patch("plugin.draw.pages.DrawBridge") as bridge_cls,
        patch("plugin.draw.pages.inherit_master_from_neighbor", return_value=""),
    ):
        bridge = _add_slide_bridge(page, active_idx=1, page_count=4, landed=3)
        bridge.set_current_page_index.return_value = False
        bridge_cls.return_value = bridge
        out = AddSlide().execute(ctx, activate=True)
    assert out["status"] == "ok"
    assert out["active_page_index"] == 1
    assert out["view_switch_failed"] is True


@pytest.mark.parametrize("remove_fails", [False, True], ids=["cleanup-ok", "cleanup-fails"])
def test_add_slide_live_runtime_error_cleanup(remove_fails):
    class RuntimeException(Exception):
        pass

    ctx = _impress_ctx()
    page = MagicMock()
    with (
        patch("plugin.draw.pages.DrawBridge") as bridge_cls,
        patch("plugin.draw.pages.inherit_master_from_neighbor", side_effect=RuntimeException("master write failed")),
    ):
        bridge = _add_slide_bridge(page)
        if remove_fails:
            bridge.get_pages.return_value.remove.side_effect = RuntimeException("remove failed")
        bridge_cls.return_value = bridge
        out = AddSlide().execute(ctx, activate=True)
    assert out["status"] == "error"
    bridge.get_pages.return_value.remove.assert_called_once_with(page)
    if remove_fails:
        assert out["details"]["cleanup_failed"] is True


def test_read_slide_text_returns_shape_text_and_notes():
    ctx = MagicMock()
    ctx.doc.supportsService.return_value = True
    ctx.active_page_index = 0

    s1 = MagicMock()
    s1.Name = "Title"
    s1.getString.return_value = "Hello"
    s1.supportsService.return_value = False
    s1.getShapeType.return_value = "com.sun.star.drawing.TextShape"
    s2 = MagicMock()
    s2.Name = "Empty"
    s2.getString.return_value = "   "
    s2.supportsService.return_value = False
    s2.getShapeType.return_value = "com.sun.star.drawing.TextShape"

    page = MagicMock()
    page.getCount.return_value = 2
    page.getByIndex.side_effect = [s1, s2]

    notes_shape = MagicMock()
    notes_shape.getString.return_value = "Note"

    with (
        patch("plugin.draw.pages.DrawBridge") as bridge_cls,
        patch("plugin.draw.bridge.find_notes_shape", return_value=notes_shape),
    ):
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        out = ReadSlideText().execute(ctx)

    assert out["status"] == "ok"
    assert out["page"] == 0
    assert out["texts"] == [{"index": 0, "text": "Hello", "shape_name": "Title"}]
    assert out["notes"] == "Note"


def test_read_slide_text_skips_failing_shapes():
    ctx = MagicMock()
    ctx.doc.supportsService.return_value = True
    ctx.active_page_index = 0

    s1 = MagicMock()
    s1.getString.side_effect = ValueError("failing shape")
    s1.supportsService.return_value = False
    s1.getShapeType.return_value = "com.sun.star.drawing.TextShape"
    s2 = MagicMock()
    s2.Name = "GoodShape"
    s2.getString.return_value = "Good"
    s2.supportsService.return_value = False
    s2.getShapeType.return_value = "com.sun.star.drawing.TextShape"

    page = MagicMock()
    page.getCount.return_value = 2
    page.getByIndex.side_effect = [s1, s2]

    with (
        patch("plugin.draw.pages.DrawBridge") as bridge_cls,
        patch("plugin.draw.bridge.find_notes_shape", return_value=None),
    ):
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        out = ReadSlideText().execute(ctx)

    assert out["status"] == "ok"
    assert out["texts"] == [{"index": 1, "text": "Good", "shape_name": "GoodShape"}]


def test_read_slide_text_reraises_dispose():
    ctx = MagicMock()
    ctx.doc.supportsService.return_value = True
    ctx.active_page_index = 0

    shape = MagicMock()
    shape.getString.side_effect = DisposedException("shape disposed")
    shape.supportsService.return_value = False
    shape.getShapeType.return_value = "com.sun.star.drawing.TextShape"

    page = MagicMock()
    page.getCount.return_value = 1
    page.getByIndex.return_value = shape

    with (
        patch("plugin.draw.pages.DrawBridge") as bridge_cls,
        patch("plugin.draw.bridge.find_notes_shape", return_value=None),
    ):
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        with pytest.raises(DocumentDisposedError):
            ReadSlideText().execute(ctx)


def test_get_presentation_info_reports_deck():
    doc = MagicMock()
    doc.supportsService.side_effect = lambda name: name in _IMPRESS_SERVICES

    first_page = MagicMock()
    first_page.Width = 33867
    first_page.Height = 19050

    draw_pages = MagicMock()
    draw_pages.getCount.return_value = 2
    draw_pages.getByIndex.return_value = first_page
    doc.getDrawPages.return_value = draw_pages

    master_page = MagicMock()
    master_page.Name = "Default"

    master_pages = MagicMock()
    master_pages.getCount.return_value = 1
    master_pages.getByIndex.return_value = master_page
    doc.getMasterPages.return_value = master_pages

    ctx = MagicMock()
    ctx.doc = doc
    ctx.active_page_index = None

    with patch("plugin.draw.pages.DrawBridge") as bridge_cls:
        bridge_cls.return_value.active_or_ctx_index.return_value = 1
        out = GetPresentationInfo().execute(ctx)

    assert out["slide_count"] == 2
    assert out["width"] == 33867
    assert out["height"] == 19050
    assert out["master_slides"] == ["Default"]
    assert out["is_impress"] is True


def _non_table_shape_mock(**kwargs):
    shape = MagicMock(**kwargs)
    shape.supportsService.return_value = False
    shape.getShapeType.return_value = "com.sun.star.drawing.TextShape"
    return shape


def test_read_slide_text_group_child_and_table():
    child = _non_table_shape_mock()
    child.Name = ""
    child.getString.return_value = "Child text"

    group = MagicMock()
    group.getShapeType.return_value = "com.sun.star.drawing.GroupShape"
    group.getString.return_value = "Group container"
    group.getCount.return_value = 1
    group.getByIndex.return_value = child
    group.supportsService.return_value = False

    table = MagicMock()
    table.Name = "DataTable"
    table.getShapeType.return_value = "com.sun.star.drawing.TableShape"
    table.supportsService.return_value = True

    page = MagicMock()
    page.getCount.return_value = 2
    page.getByIndex.side_effect = lambda i: group if i == 0 else table

    ctx = MagicMock()
    ctx.doc = MagicMock()
    ctx.active_page_index = 0

    with (
        patch("plugin.draw.pages.DrawBridge") as bridge_cls,
        patch("plugin.draw.bridge.find_notes_shape", return_value=None),
        patch("plugin.draw.pages.table_cells_for_shape", side_effect=lambda shape: [["A", "B"], ["1", "2"]] if getattr(shape, "Name", None) == "DataTable" else None),
    ):
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        out = ReadSlideText().execute(ctx)

    assert out["status"] == "ok"
    assert out["texts"] == [
        {"index": "0.0", "text": "Child text", "shape_name": ""},
        {"index": 1, "text": "A\tB\n1\t2", "shape_name": "DataTable"},
    ]


def test_search_slides_page_and_shape_name():
    from plugin.draw.pages import SearchSlides

    page = MagicMock()
    with patch("plugin.draw.pages.iter_shape_text_units", return_value=[(0, "Title", "Hello world")]):
        with patch("plugin.draw.pages.DrawBridge") as bridge_cls, patch(
            "plugin.draw.pages.notes_text", return_value="Note line"
        ):
            pages = MagicMock()
            pages.getCount.return_value = 1
            pages.getByIndex.return_value = page
            bridge_cls.return_value.get_pages.return_value = pages
            ctx = MagicMock()
            ctx.doc = MagicMock()
            out = SearchSlides().execute(ctx, pattern="o", regex=False, max_results=50)
    assert out["status"] == "ok"
    assert out["matched_case_sensitive"] is False
    shape_hits = [m for m in out["matches"] if m.get("shape_name") == "Title"]
    assert shape_hits[0]["page"] == 0
    assert shape_hits[0]["text"] == "o"
    notes_hits = [m for m in out["matches"] if m.get("shape_name") == "Notes"]
    assert notes_hits and notes_hits[0]["text"] == "o"

    # Explicit case_sensitive=True
    with patch("plugin.draw.pages.iter_shape_text_units", return_value=[(0, "Title", "Hello world")]):
        with patch("plugin.draw.pages.DrawBridge") as bridge_cls, patch(
            "plugin.draw.pages.notes_text", return_value="Note line"
        ):
            bridge_cls.return_value.get_pages.return_value = pages
            out_cs = SearchSlides().execute(ctx, pattern="H", case_sensitive=True, regex=False, max_results=50)
    assert out_cs["status"] == "ok"
    assert out_cs["matched_case_sensitive"] is True


def test_search_slides_cap_hint():
    from plugin.draw.pages import SearchSlides

    units = [(0, "S", "hit")] * 5
    with patch("plugin.draw.pages.iter_shape_text_units", return_value=units), patch(
        "plugin.draw.pages.DrawBridge"
    ) as bridge_cls, patch("plugin.draw.pages.notes_text", return_value=None):
        pages = MagicMock()
        pages.getCount.return_value = 1
        pages.getByIndex.return_value = MagicMock()
        bridge_cls.return_value.get_pages.return_value = pages
        ctx = MagicMock()
        ctx.doc = MagicMock()
        out = SearchSlides().execute(ctx, pattern="hit", regex=False, max_results=2)
    assert out["returned"] == 2
    assert out["count"] == 5
    assert out["hint"] == "Showing 2 of 5. Narrow the query. This tool has no offset."


def test_search_slides_counts_remaining_hits_in_boundary_shape_and_notes():
    from plugin.draw.pages import SearchSlides

    units = [(0, "S0", "hit hit hit"), (1, "S1", "hit hit")]
    with patch("plugin.draw.pages.iter_shape_text_units", return_value=units), patch(
        "plugin.draw.pages.DrawBridge"
    ) as bridge_cls, patch("plugin.draw.pages.notes_text", return_value="hit hit"):
        pages = MagicMock()
        pages.getCount.return_value = 1
        pages.getByIndex.return_value = MagicMock()
        bridge_cls.return_value.get_pages.return_value = pages
        ctx = MagicMock()
        ctx.doc = MagicMock()
        out = SearchSlides().execute(ctx, pattern="hit", regex=False, max_results=2)
    assert len(out["matches"]) == 2
    assert out["returned"] == 2
    assert out["count"] == 7
    assert out["hint"] == "Showing 2 of 7. Narrow the query. This tool has no offset."

    with patch("plugin.draw.pages.iter_shape_text_units", return_value=[]), patch(
        "plugin.draw.pages.DrawBridge"
    ) as bridge_cls, patch("plugin.draw.pages.notes_text", return_value="hit hit hit"):
        pages = MagicMock()
        pages.getCount.return_value = 1
        pages.getByIndex.return_value = MagicMock()
        bridge_cls.return_value.get_pages.return_value = pages
        out_notes = SearchSlides().execute(ctx, pattern="hit", regex=False, max_results=1)
    assert len(out_notes["matches"]) == 1
    assert out_notes["returned"] == 1
    assert out_notes["count"] == 3


def test_search_slides_rejects_bad_regex_and_empty_pattern():
    from plugin.draw.pages import SearchSlides

    ctx = MagicMock()
    ctx.doc = MagicMock()
    empty = SearchSlides().execute(ctx, pattern="", regex=False, max_results=50)
    assert empty["status"] == "error"
    bad = SearchSlides().execute(ctx, pattern="[", regex=True, max_results=50)
    assert bad["status"] == "error"
    assert bad.get("code") == "INVALID_REGEX"


def test_schema_defaults_match_omitted_behavior():
    from plugin.draw.pages import AddSlide, DuplicateSlide, SearchSlides
    from plugin.framework.tool import prepare_tool_call

    prep_ctx = SimpleNamespace(doc_type="impress", caller=None)

    add_tool = AddSlide()
    assert add_tool.parameters is not None
    add_props = add_tool.parameters["properties"]
    with patch("plugin.draw.pages.DrawBridge") as bridge_cls, patch(
        "plugin.draw.pages.is_impress", return_value=True
    ), patch("plugin.draw.pages.inherit_master_from_neighbor", return_value=""), patch(
        "plugin.draw.pages.apply_slide_layout", side_effect=lambda _p, layout: layout
    ):
        bridge = bridge_cls.return_value
        bridge.user_edits_text.return_value = False
        bridge.insert_slide_with_undo.return_value = None
        bridge.create_slide.return_value = (MagicMock(), 1)
        bridge.set_current_page_index.return_value = True
        bridge.get_active_page_index.return_value = 1
        ctx = MagicMock()
        ctx.doc = MagicMock()
        omitted = add_tool.execute(ctx, activate=add_props["activate"]["default"])
        explicit = add_tool.execute(
            ctx,
            activate=add_props["activate"]["default"],
            layout=add_props["layout"]["default"],
        )
    assert omitted == explicit

    dup_tool = DuplicateSlide()
    assert dup_tool.parameters is not None
    dup_props = dup_tool.parameters["properties"]
    omitted_dup_prep = prepare_tool_call(dup_tool, prep_ctx, "slide_duplicate", {"page": 0})
    assert omitted_dup_prep.error is None
    with patch("plugin.draw.pages.DrawBridge") as bridge_cls:
        bridge = bridge_cls.return_value
        bridge.user_edits_text.return_value = False
        bridge.duplicate_slide_with_undo.return_value = None
        bridge.get_active_page_index.return_value = 0
        bridge.resolve_page.return_value = (MagicMock(), 0)
        ctx = MagicMock()
        ctx.doc = MagicMock()
        omitted_dup = dup_tool.execute(ctx, **omitted_dup_prep.kwargs)
        explicit_dup = dup_tool.execute(ctx, page=0, activate=dup_props["activate"]["default"])
    assert omitted_dup == explicit_dup
    assert explicit_dup["active_page_index"] == 1

    search_tool = SearchSlides()
    assert search_tool.parameters is not None
    search_props = search_tool.parameters["properties"]
    omitted_search_prep = prepare_tool_call(search_tool, prep_ctx, "slide_search", {"pattern": "hit"})
    assert omitted_search_prep.error is None
    units = [(0, "S", "hit")] * 25
    with patch("plugin.draw.pages.iter_shape_text_units", return_value=units), patch(
        "plugin.draw.pages.DrawBridge"
    ) as bridge_cls, patch("plugin.draw.pages.notes_text", return_value=None):
        pages = MagicMock()
        pages.getCount.return_value = 1
        pages.getByIndex.return_value = MagicMock()
        bridge_cls.return_value.get_pages.return_value = pages
        ctx = MagicMock()
        ctx.doc = MagicMock()
        omitted_search = search_tool.execute(ctx, **omitted_search_prep.kwargs)
        explicit_search = search_tool.execute(
            ctx,
            pattern="hit",
            regex=search_props["regex"]["default"],
            case_sensitive=search_props["case_sensitive"]["default"],
            max_results=search_props["max_results"]["default"],
        )
    assert omitted_search == explicit_search
    assert explicit_search["returned"] == search_props["max_results"]["default"]


def test_add_slide_unknown_layout_matches_set_slide_layout_error():
    from plugin.draw.transitions import SetSlideLayout

    ctx = _ctx()
    with patch("plugin.draw.pages.DrawBridge") as add_bridge, patch(
        "plugin.draw.pages.is_impress", return_value=True
    ), patch("plugin.draw.transitions.DrawBridge"):
        add_out = AddSlide().execute(ctx, activate=True, layout="blnk")
        set_out = SetSlideLayout().execute(ctx, layout="blnk", page=0)
    assert add_out == set_out
    assert add_out["status"] == "error"
    assert add_out["message"] == "Unknown layout: blnk"
    add_bridge.return_value.create_slide.assert_not_called()


def test_move_slide_warns_both_when_typing_and_no_undo():
    from plugin.draw.bridge import SLIDE_TYPING_WARNING
    from plugin.draw.pages import _SLIDE_MOVE_NO_UNDO_WARNING

    ctx = _ctx()
    with patch("plugin.draw.pages.DrawBridge") as bridge_cls:
        bridge = bridge_cls.return_value
        bridge.user_edits_text.return_value = True
        bridge.get_pages.return_value = _FakePages(["A", "B"])
        bridge.move_slide.return_value = True
        bridge.last_move_undo_recorded = False
        bridge.get_active_page_index.return_value = 0
        out = MoveSlide().execute(ctx, from_page=0, to_page=1)
    assert out["status"] == "ok"
    assert out["warnings"] == [SLIDE_TYPING_WARNING, _SLIDE_MOVE_NO_UNDO_WARNING]


def test_slide_tools_proceed_and_warn_while_editing():
    from plugin.draw.bridge import SLIDE_TYPING_NO_UNDO_WARNING, SLIDE_TYPING_WARNING

    class _EmptyPage:
        def __init__(self, name: str = "") -> None:
            self.Name = name
            self.Layout = 20

        def getCount(self) -> int:
            return 0

        def getPropertyValue(self, name: str) -> int:
            if name == "Layout":
                return self.Layout
            raise RuntimeError(name)

        def setPropertyValue(self, name: str, value: int) -> None:
            if name == "Layout":
                self.Layout = value

    class _TypingPages:
        def __init__(self, names: list[str]) -> None:
            self._pages = [_EmptyPage(n) for n in names]

        def getCount(self) -> int:
            return len(self._pages)

        def getByIndex(self, idx: int) -> _EmptyPage:
            return self._pages[idx]

        def insertNewByIndex(self, idx: int) -> _EmptyPage:
            page = _EmptyPage()
            pos = min(len(self._pages) - 1, idx) + 1 if self._pages else 0
            self._pages.insert(pos, page)
            return page

        def remove(self, page: _EmptyPage) -> None:
            self._pages.remove(page)

    ctx = _draw_ctx()
    pages = _TypingPages(["A", "B", "C"])
    ctrl = MagicMock()
    ctrl.getFrame.return_value = object()
    ctrl.getSelection.return_value = object()
    ctrl.getCurrentPage.return_value = pages.getByIndex(0)
    ctx.doc.getDrawPages.return_value = pages
    ctx.doc.getCurrentController.return_value = ctrl
    ctx.doc.duplicate.side_effect = lambda src: pages._pages.insert(pages._pages.index(src) + 1, _EmptyPage(src.Name)) or pages._pages[pages._pages.index(src) + 1]

    with (
        patch("plugin.draw.bridge.query_dispatch_state", return_value=SimpleNamespace(IsEnabled=True)),
        patch("plugin.draw.bridge.execute_dispatch") as dispatch_mock,
    ):
        noop_move_out = MoveSlide().execute(ctx, from_page=0, to_page=0)
        move_out = MoveSlide().execute(ctx, from_page=1, to_page=2)
        add_out = AddSlide().execute(ctx, activate=True)
        dup_out = DuplicateSlide().execute(ctx, page=0, activate=True)
        other_out = DuplicateSlide().execute(ctx, page=2, activate=True)
        # Switch to slide 1 so front insert does not touch the shown slide.
        ctrl.getCurrentPage.return_value = pages.getByIndex(1)
        front_out = AddSlide().execute(ctx, page=0, activate=True)
        ctrl.setCurrentPage.assert_not_called()
        dispatch_mock.assert_not_called()

    assert noop_move_out["status"] == "ok"
    assert noop_move_out["warnings"] == [SLIDE_TYPING_WARNING]
    assert move_out["status"] == "ok"
    assert [p["name"] for p in move_out["pages"]] == ["A", "C", "B"]
    assert move_out["warnings"] == [SLIDE_TYPING_WARNING]
    assert add_out["status"] == "ok"
    assert add_out["warnings"] == [SLIDE_TYPING_WARNING, SLIDE_TYPING_NO_UNDO_WARNING]
    assert front_out["status"] == "ok"
    assert front_out["warnings"] == [SLIDE_TYPING_WARNING, SLIDE_TYPING_NO_UNDO_WARNING]
    assert dup_out["status"] == "ok"
    assert len(dup_out["warnings"]) == 3
    assert dup_out["warnings"][:2] == add_out["warnings"]
    assert other_out["status"] == "ok"
    assert other_out["warnings"] == [SLIDE_TYPING_WARNING, SLIDE_TYPING_NO_UNDO_WARNING]
