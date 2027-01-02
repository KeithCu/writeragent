"""Unit tests for DrawBridge chat-context helper (no UNO)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from plugin.draw.bridge import (
    DrawBridge,
    PageExchangeRollbackError,
    SlideMoveUnsupportedError,
    get_draw_context_for_chat,
    shape_has_text,
    shape_text,
)
from plugin.framework.doc_type import DRAW_DOCUMENT_SERVICE, IMPRESS_DOCUMENT_SERVICE
from plugin.framework.errors import DocumentDisposedError, UnoObjectError
from plugin.tests.testing_utils import DisposedException, mark_calc


def _text_shape(text="Hello", x=10, y=20, w=100, h=50, shape_type="com.sun.star.drawing.TextShape"):
    shape = MagicMock()
    shape.getShapeType.return_value = shape_type
    shape.getPosition.return_value = MagicMock(X=x, Y=y)
    shape.getSize.return_value = MagicMock(Width=w, Height=h)
    shape.getString.return_value = text
    shape.getPropertyValue.side_effect = lambda k: 0 if k == "RotateAngle" else None
    return shape


def _chat_ctx(
    shapes,
    *,
    page=None,
    is_impress=False,
    url="file:///tmp/demo.odg",
    max_context=8000,
):
    if page is None:
        page = MagicMock()
    pages = MagicMock()
    pages.getCount.return_value = 1
    pages.getByIndex.return_value = page

    model = MagicMock()
    # An Impress model supports both services; a Draw model only DrawingDocument.
    services = {IMPRESS_DOCUMENT_SERVICE, DRAW_DOCUMENT_SERVICE} if is_impress else {DRAW_DOCUMENT_SERVICE}
    model.supportsService.side_effect = lambda name: name in services
    model.getURL.return_value = url

    bridge = MagicMock()
    bridge.get_pages.return_value = pages
    bridge.get_active_page.return_value = page

    with (
        patch("plugin.draw.bridge.DrawBridge", return_value=bridge),
        patch("plugin.draw.bridge.uno_call", side_effect=lambda fn, _msg: fn()),
        patch("plugin.draw.tree.iter_shape_addresses", return_value=[(addr, shape, None) for addr, shape in shapes]),
    ):
        return get_draw_context_for_chat(model, max_context)


def test_get_draw_context_for_chat_no_draw_page_returns_fallback():
    out = get_draw_context_for_chat(object(), 8000)
    assert "Unable to read Draw/Impress context" in out


def test_get_draw_context_for_chat_summarizes_active_page():
    out = _chat_ctx([("0", _text_shape())])

    assert "Draw Document" in out
    assert "Total Pages: 1" in out
    assert "Hello" in out


def test_get_draw_context_for_chat_keeps_going_when_one_shape_cannot_be_read():
    bad_shape = MagicMock()
    bad_shape.getShapeType.side_effect = UnoObjectError("boom")
    bad_shape.getPosition.side_effect = UnoObjectError("boom")
    bad_shape.getSize.side_effect = UnoObjectError("boom")
    bad_shape.getString.side_effect = UnoObjectError("boom")

    out = _chat_ctx([("0", bad_shape), ("1", _text_shape())])

    assert "Hello" in out
    assert "Unable to read Draw/Impress context" not in out
    assert "- [0] Shape" in out
    assert '- [1] TextShape: pos(10, 20) size(100x50) text: "Hello"' in out


def test_get_draw_context_for_chat_keeps_notes_when_shapes_exceed_budget():
    page = _FalsyPage()
    page.notes = _NotesPage(_NotesShape())

    out = _chat_ctx(
        [("0", _text_shape("H" * 5000))],
        page=page,
        is_impress=True,
        url="file:///tmp/demo.odp",
        max_context=200,
    )

    assert "Speaker Notes:" in out
    assert "Cue the blank slide" in out


def test_get_draw_context_for_chat_truncates_to_max_context():
    out = _chat_ctx([("0", _text_shape("H" * 500))], max_context=80)

    assert out.startswith("Draw Document")
    assert out.endswith("\n\n[... document truncated ...]")
    assert len(out) == 80 + len("\n\n[... document truncated ...]")
    assert "H" * 500 not in out


def test_get_draw_context_for_chat_negative_max_context_is_empty_prefix():
    out = _chat_ctx([("0", _text_shape())], max_context=-5)

    assert out == "\n\n[... document truncated ...]"


class _FalsyPage:
    """Empty XDrawPage: ``__len__`` 0 is falsy, but the page object exists."""

    def __len__(self) -> int:
        return 0

    def getNotesPage(self):
        return self.notes


class _NotesPage:
    def __init__(self, *shapes: object) -> None:
        self._shapes = list(shapes)

    def getCount(self) -> int:
        return len(self._shapes)

    def getByIndex(self, index: int) -> object:
        return self._shapes[index]


class _NotesShape:
    def __init__(self, text: str = "Cue the blank slide") -> None:
        self._text = text

    def getShapeType(self) -> str:
        return "com.sun.star.presentation.NotesShape"

    def getString(self) -> str:
        return self._text

    def setString(self, value: str) -> None:
        self._text = value


def test_get_draw_context_for_chat_blank_page_includes_speaker_notes():
    """A zero-shape slide is falsy in UNO; notes must still reach chat context."""
    page = _FalsyPage()
    page.notes = _NotesPage(_NotesShape())
    assert not page
    assert page is not None

    out = _chat_ctx([], page=page, is_impress=True, url="file:///tmp/blank.odp")

    assert "Impress Presentation" in out
    assert "Shapes on Slide 0:" in out
    assert "Speaker Notes:" in out
    assert "Cue the blank slide" in out


class _FakeDrawPages:
    def __init__(self, n=2):
        self._n = n

    def getCount(self):
        return self._n

    def getByIndex(self, i):
        if i < 0 or i >= self._n:
            raise IndexError(i)
        return object()


def test_draw_bridge_uses_get_draw_pages_when_present():
    page_coll = _FakeDrawPages(3)

    class Doc:
        def getDrawPages(self):
            return page_coll

    bridge = DrawBridge(Doc())
    assert bridge.get_pages() is page_coll
    assert bridge.get_pages().getCount() == 3


def test_draw_bridge_writer_single_draw_page():
    page = object()

    class WriterDoc:
        def getDrawPage(self):
            return page

    bridge = DrawBridge(WriterDoc())
    pages = bridge.get_pages()
    assert pages.getCount() == 1
    assert pages.getByIndex(0) is page


def test_draw_bridge_rejects_document_without_draw_page():
    class Empty:
        pass

    with pytest.raises(RuntimeError, match="no draw page"):
        DrawBridge(Empty())


def test_resolve_page_explicit_zero_beats_active():
    page0 = object()
    pages = MagicMock()
    pages.getCount.return_value = 3
    pages.getByIndex.return_value = page0

    class Doc:
        def getDrawPages(self):
            return pages

    bridge = DrawBridge(Doc())
    page, idx = bridge.resolve_page(0, active_page_index=2)
    assert page is page0
    assert idx == 0
    pages.getByIndex.assert_called_once_with(0)


def test_resolve_page_omitted_uses_active_then_controller():
    page1 = object()
    pages = MagicMock()
    pages.getCount.return_value = 3
    pages.getByIndex.return_value = page1

    class Doc:
        def getDrawPages(self):
            return pages

    bridge = DrawBridge(Doc())
    with patch.object(bridge, "get_active_page_index", return_value=99) as active_idx:
        page, idx = bridge.resolve_page(None, active_page_index=1)
    assert page is page1
    assert idx == 1
    active_idx.assert_not_called()

    pages.getCount.return_value = 5
    with patch.object(bridge, "get_active_page_index", return_value=4) as active_idx:
        page, idx = bridge.resolve_page(None, active_page_index=None)
    assert idx == 4
    active_idx.assert_called_once()


def test_resolve_page_out_of_range():
    from plugin.framework.errors import ToolExecutionError

    pages = MagicMock()
    pages.getCount.return_value = 3

    class Doc:
        def getDrawPages(self):
            return pages

    bridge = DrawBridge(Doc())
    for bad, msg in [(-1, "Page index -1 out of range."), (3, "Page index 3 out of range.")]:
        with pytest.raises(ToolExecutionError) as exc_info:
            bridge.resolve_page(bad)
        assert exc_info.value.code == "TOOL_EXECUTION_ERROR"
        assert str(exc_info.value) == msg

    pages.getCount.return_value = 0
    with pytest.raises(ToolExecutionError) as exc_info:
        bridge.resolve_page(0)
    assert exc_info.value.code == "TOOL_EXECUTION_ERROR"
    assert str(exc_info.value) == "Page index 0 out of range."


def test_resolve_page_bool_and_float_are_out_of_range():
    from plugin.framework.errors import ToolExecutionError

    pages = MagicMock()
    pages.getCount.return_value = 3

    class Doc:
        def getDrawPages(self):
            return pages

    bridge = DrawBridge(Doc())
    with pytest.raises(ToolExecutionError, match="Page index True out of range."):
        bridge.resolve_page(True)
    with pytest.raises(ToolExecutionError, match="Page index 1.5 out of range."):
        bridge.resolve_page(1.5)


def test_resolve_page_disposed_getByIndex_propagates():
    pages = MagicMock()
    pages.getCount.return_value = 1
    pages.getByIndex.side_effect = DisposedException("gone")

    class Doc:
        def getDrawPages(self):
            return pages

    bridge = DrawBridge(Doc())
    with pytest.raises(DisposedException, match="gone"):
        bridge.resolve_page(0)


def test_resolve_page_in_range_runtime_error_propagates():
    pages = MagicMock()
    pages.getCount.return_value = 1
    pages.getByIndex.side_effect = RuntimeError("broken page")

    class Doc:
        def getDrawPages(self):
            return pages

    bridge = DrawBridge(Doc())
    with pytest.raises(RuntimeError, match="broken page"):
        bridge.resolve_page(0)


def test_page_size():
    from plugin.draw.bridge import page_size

    class Page:
        def __init__(self, w, h):
            self.Width = w
            self.Height = h

    assert page_size(Page(100, 200)) == (100, 200)
    assert page_size(Page(0, 200)) is None
    assert page_size(Page(-5, 200)) is None
    assert page_size(Page(True, 200)) is None
    assert page_size(Page(1.5, 200)) is None
    assert page_size(None) is None
    assert page_size(object()) is None
    assert page_size(Page(100, 0)) is None


def test_get_active_page_index_matches_via_uno_same():
    pages = MagicMock()
    pages.getCount.return_value = 2
    first, second = object(), object()
    pages.getByIndex.side_effect = lambda i: (first, second)[i]

    class Doc:
        def getDrawPages(self):
            return pages

    bridge = DrawBridge(Doc())
    with patch.object(bridge, "get_active_page", return_value=second):
        assert bridge.get_active_page_index() == 1


def _notes_view_doc(current_notes_idx: int) -> Any:
    notes_pages = [object(), object(), object()]
    slides = [SimpleNamespace(getNotesPage=lambda n=n: n) for n in notes_pages]
    pages = MagicMock()
    pages.getCount.return_value = len(slides)
    pages.getByIndex.side_effect = lambda i: slides[i]

    props = {"DrawViewMode": SimpleNamespace(value="NOTES")}
    ctrl = MagicMock()
    ctrl.getCurrentPage.return_value = notes_pages[current_notes_idx]
    ctrl.getPropertyValue.side_effect = props.__getitem__

    doc = MagicMock()
    doc.supportsService.return_value = False
    doc.getDrawPages.return_value = pages
    doc.getCurrentController.return_value = ctrl
    return doc


def test_get_active_page_index_matches_notes_page_in_notes_view():
    doc = _notes_view_doc(current_notes_idx=2)
    assert DrawBridge(doc).get_active_page_index() == 2


class _MoveShape:
    def __init__(self, text: str) -> None:
        self._text = text
        self.ShapeType = "com.sun.star.drawing.RectangleShape"
        self.Name = ""
        self.payload: object = None
        self.from_duplicate = False

    def getShapeType(self) -> str:
        return self.ShapeType

    def getString(self) -> str:
        return self._text

    def setString(self, text: str) -> None:
        self._text = text

    def getPosition(self) -> object:
        return type("P", (), {"X": 1, "Y": 2})()

    def setPosition(self, pos: object) -> None:
        return None

    def getSize(self) -> object:
        return type("S", (), {"Width": 3, "Height": 4})()

    def setSize(self, size: object) -> None:
        return None

    def getPropertyValue(self, name: str) -> object:
        if name == "String":
            return self._text
        raise AttributeError(name)

    def setPropertyValue(self, name: str, value: object) -> None:
        if name == "String":
            self._text = str(value)


class _MoveNotesShape:
    def __init__(self, page: _MovePage) -> None:
        self._page = page

    def getShapeType(self) -> str:
        return "com.sun.star.presentation.NotesShape"

    def getString(self) -> str:
        return self._page.notes_text or ""

    def setString(self, text: str) -> None:
        self._page.notes_text = text


class _MoveNotesPage:
    def __init__(self, page: _MovePage) -> None:
        self._shape = _MoveNotesShape(page)

    def getCount(self) -> int:
        return 1

    def getByIndex(self, index: int) -> _MoveNotesShape:
        if index != 0:
            raise IndexError(index)
        return self._shape


class _MovePage:
    def __init__(self, name: str, shapes: list[_MoveShape], notes_text: str | None = None) -> None:
        self.Name = name
        self.shapes = shapes
        self.notes_text = notes_text

    def getNotesPage(self) -> _MoveNotesPage:
        if self.notes_text is None:
            raise AttributeError("No notes page")
        return _MoveNotesPage(self)

    def getCount(self) -> int:
        return len(self.shapes)

    def getByIndex(self, index: int) -> _MoveShape:
        return self.shapes[index]

    def add(self, shape: _MoveShape) -> None:
        self.shapes.append(shape)

    def remove(self, shape: _MoveShape) -> None:
        self.shapes.remove(shape)


class _MovePages:
    def __init__(self, pages: list[_MovePage]) -> None:
        self.pages = pages

    def _new_page(self, shapes: list[_MoveShape], notes_text: str | None = None) -> _MovePage:
        return _MovePage("", shapes, notes_text=notes_text)

    def getCount(self) -> int:
        return len(self.pages)

    def getByIndex(self, index: int) -> _MovePage:
        return self.pages[index]

    def insertNewByIndex(self, index: int) -> _MovePage:
        page = self._new_page([])
        if not self.pages:
            self.pages.append(page)
            return page
        # InsertSdPage inserts after min(count-1, nIndex), never at index 0.
        land = min(len(self.pages) - 1, index) + 1
        self.pages.insert(land, page)
        return page

    def remove(self, page: _MovePage) -> None:
        self.pages.remove(page)


class _MoveDoc:
    def __init__(self, pages: _MovePages) -> None:
        self._pages = pages

    def getDrawPages(self) -> _MovePages:
        return self._pages

    def createInstance(self, shape_type: str) -> _MoveShape:
        return _MoveShape("")

    def duplicate(self, page: _MovePage) -> _MovePage:
        """Same slot as ``SdXImpressDocument::duplicate``: the clone is inserted after *page*."""
        idx = self._pages.pages.index(page)
        clones: list[_MoveShape] = []
        for shape in page.shapes:
            clone = _MoveShape(shape.getString())
            clone.payload = getattr(shape, "payload", None)
            clone.from_duplicate = True
            clones.append(clone)
        copy = self._pages._new_page(clones, notes_text=page.notes_text)
        self._pages.pages.insert(idx + 1, copy)
        return copy


class _SdNamingPage(_MovePage):
    """Fake page matching LibreOffice's default ``pageN`` naming.

    Mirrors ``sd/source/ui/unoidl/unopage.cxx:getPageApiName`` (unnamed slides
    report ``page<Number>``) and ``SdDrawPage::setName`` (writing ``""`` or
    ``page<own Number>`` clears the stored name; any other string is stored as
    a real name).
    """

    def __init__(
        self,
        deck: list[_MovePage],
        real_name: str = "",
        shapes: list[_MoveShape] | None = None,
        notes_text: str | None = None,
    ) -> None:
        self._deck = deck
        self.real_name = real_name
        self.shapes = [] if shapes is None else shapes
        self.notes_text = notes_text

    @property
    def Number(self) -> int:
        return self._deck.index(self) + 1

    @property
    def Name(self) -> str:
        return self.real_name or "page%d" % self.Number

    @Name.setter
    def Name(self, value: str) -> None:
        self.real_name = "" if value in ("", "page%d" % self.Number) else value


class _SdNamingPages(_MovePages):
    def _new_page(self, shapes: list[_MoveShape], notes_text: str | None = None) -> _MovePage:
        return _SdNamingPage(self.pages, "", shapes, notes_text=notes_text)


def test_move_slide_keeps_unnamed_slides_unnamed():
    deck: list[_MovePage] = []
    for real_name in ("", "Named", "", ""):
        deck.append(_SdNamingPage(deck, real_name, [_MoveShape(real_name or "u")]))
    pages = _SdNamingPages(deck)
    bridge = DrawBridge(_MoveDoc(pages))
    assert bridge.move_slide(0, 3) is True
    assert [p.real_name for p in deck] == ["Named", "", "", ""]  # type: ignore[attr-defined]
    assert [p.Name for p in deck] == ["Named", "page2", "page3", "page4"]
    assert bridge.move_slide(0, 2) is True
    assert [p.real_name for p in deck] == ["", "", "Named", ""]  # type: ignore[attr-defined]


def test_create_slide_front_keeps_unnamed_slides_unnamed():
    deck: list[_MovePage] = []
    for real_name in ("", "B"):
        deck.append(_SdNamingPage(deck, real_name, [_MoveShape(real_name or "u")]))
    pages = _SdNamingPages(deck)
    bridge = DrawBridge(_ViewDoc(pages, None))
    _page, idx = bridge.create_slide(0, switch=False)
    assert idx == 0
    assert [p.real_name for p in deck] == ["", "", "B"]  # type: ignore[attr-defined]


def test_move_slide_preserves_original_shapes_without_duplicating():
    rich = _MoveShape("c")
    rich.payload = ("group", 2)
    pages = _MovePages(
        [
            _MovePage("A", [_MoveShape("a")]),
            _MovePage("B", [_MoveShape("b-text")]),
            _MovePage("C", [rich]),
        ]
    )
    bridge = DrawBridge(_MoveDoc(pages))
    assert bridge.move_slide(2, 0) is True
    assert [page.Name for page in pages.pages] == ["C", "A", "B"]
    moved = pages.pages[0].shapes[0]
    assert moved is rich
    assert moved.getString() == "c"
    assert moved.payload == ("group", 2)
    assert bridge.move_slide(0, 2) is True
    assert [page.Name for page in pages.pages] == ["A", "B", "C"]
    assert pages.pages[2].shapes[0] is rich
    assert bridge.move_slide(0, 0) is True
    assert bridge.move_slide(99, 99) is False
    assert [page.Name for page in pages.pages] == ["A", "B", "C"]


def test_move_slide_to_front_restores_order_when_reorder_fails():
    """A failed bubble must not leave shapes parked between other slides."""

    rich = _MoveShape("c")
    rich.payload = ("group", 2)
    pages = _MovePages(
        [
            _MovePage("A", [_MoveShape("a")]),
            _MovePage("B", [_MoveShape("b")]),
            _MovePage("C", [rich]),
        ]
    )
    bridge = DrawBridge(_MoveDoc(pages))
    calls = {"n": 0}
    real_exchange = bridge._exchange_page_contents

    def _flaky(first: object, second: object) -> None:
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("exchange failed")
        real_exchange(first, second)

    bridge._exchange_page_contents = _flaky  # type: ignore[method-assign]
    assert bridge.move_slide(2, 0) is False
    assert [page.Name for page in pages.pages] == ["A", "B", "C"]
    survivor = pages.pages[2].shapes[0]
    assert survivor is rich
    assert survivor.getString() == "c"
    assert survivor.payload == ("group", 2)
    assert len(pages.pages) == 3


def test_move_slide_raises_when_bubble_undo_fails():
    from plugin.draw.bridge import DrawBridge, PageExchangeRollbackError

    rich = _MoveShape("c")
    rich.payload = ("group", 2)
    pages = _MovePages(
        [
            _MovePage("A", [_MoveShape("a")]),
            _MovePage("B", [_MoveShape("b")]),
            _MovePage("C", [rich]),
        ]
    )
    bridge = DrawBridge(_MoveDoc(pages))
    calls = {"n": 0}
    real_exchange = bridge._exchange_page_contents

    def _flaky(first: object, second: object) -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            real_exchange(first, second)
        elif calls["n"] == 2:
            raise RuntimeError("forward failed")
        elif calls["n"] == 3:
            raise RuntimeError("undo failed")

    bridge._exchange_page_contents = _flaky  # type: ignore[method-assign]
    with pytest.raises(PageExchangeRollbackError) as exc_info:
        bridge.move_slide(2, 0)
    msg = str(exc_info.value)
    assert "partially reordered" in msg
    assert "forward failed" in msg
    assert "undo failed" in msg
    assert calls["n"] == 3


def test_move_slide_restores_shapes_when_exchange_fails_midway():
    pages = _MovePages(
        [
            _MovePage("A", [_MoveShape("a")]),
            _MovePage("B", [_MoveShape("b")]),
            _MovePage("C", [_MoveShape("c")]),
        ]
    )
    bridge = DrawBridge(_MoveDoc(pages))
    calls = {"n": 0}
    real_move = bridge._move_shapes

    def _flaky(shapes: list[_MoveShape], src: _MovePage, dest: _MovePage) -> None:
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("shape move failed")
        real_move(shapes, src, dest)

    bridge._move_shapes = _flaky  # type: ignore[method-assign]
    assert bridge.move_slide(2, 0) is False
    assert [page.Name for page in pages.pages] == ["A", "B", "C"]
    assert [page.shapes[0].getString() for page in pages.pages] == ["a", "b", "c"]
    assert len(pages.pages) == 3


class _ViewController:
    def __init__(self, page: _MovePage) -> None:
        self.page = page

    def getCurrentPage(self) -> _MovePage:
        return self.page

    def setCurrentPage(self, page: _MovePage) -> None:
        self.page = page


class _ViewDoc(_MoveDoc):
    def __init__(self, pages: _MovePages, controller: _ViewController | None) -> None:
        super().__init__(pages)
        self._controller = controller

    def getCurrentController(self) -> _ViewController | None:
        return self._controller


def _named_deck(*names: str) -> _MovePages:
    return _MovePages([_MovePage(name, [_MoveShape(name.lower())]) for name in names])


def test_create_slide_places_requested_index_including_zero():
    """insertNewByIndex(n) lands at min(count-1, n)+1. create_slide must not."""

    pages = _named_deck("A", "B")
    bridge = DrawBridge(_ViewDoc(pages, None))
    page, idx = bridge.create_slide(0, switch=False)
    assert idx == 0
    assert page is pages.pages[0]
    assert page.getCount() == 0
    # Previous first slide shifted right, shapes and name intact.
    assert pages.pages[1].Name == "A"
    assert pages.pages[1].shapes[0].getString() == "a"
    assert pages.pages[2].Name == "B"
    assert len(pages.pages) == 3

    pages = _named_deck("A", "B")
    bridge = DrawBridge(_ViewDoc(pages, None))
    page, idx = bridge.create_slide(1, switch=False)
    assert idx == 1
    assert page is pages.pages[1]
    assert page.getCount() == 0
    assert [p.Name for p in pages.pages] == ["A", "", "B"]
    assert pages.pages[0].shapes[0].getString() == "a"
    assert pages.pages[2].shapes[0].getString() == "b"

    pages = _named_deck("A", "B")
    bridge = DrawBridge(_ViewDoc(pages, None))
    _page, idx = bridge.create_slide(None, switch=False)
    assert idx == 2
    assert [p.Name for p in pages.pages] == ["A", "B", ""]
    assert pages.pages[0].shapes[0].getString() == "a"

    pages = _named_deck("A", "B")
    bridge = DrawBridge(_ViewDoc(pages, None))
    _page, idx = bridge.create_slide(9, switch=False)
    assert idx == 2
    assert len(pages.pages) == 3


def test_create_slide_front_insert_keeps_previous_view_when_not_activated():
    pages = _named_deck("A", "B")
    controller = _ViewController(pages.pages[0])
    bridge = DrawBridge(_ViewDoc(pages, controller))
    _page, idx = bridge.create_slide(0, switch=False)
    assert idx == 0
    # The object the controller held now contains the new slide. The view
    # must follow the previous first slide, which moved to index 1.
    assert controller.page is pages.pages[1]
    assert controller.page.Name == "A"

    pages = _named_deck("A", "B")
    controller = _ViewController(pages.pages[0])
    bridge = DrawBridge(_ViewDoc(pages, controller))
    _page, idx = bridge.create_slide(0, switch=True)
    assert idx == 0
    assert controller.page is pages.pages[0]
    assert controller.page.getCount() == 0


def test_create_slide_removes_new_page_when_front_exchange_fails():
    pages = _named_deck("A", "B")
    bridge = DrawBridge(_ViewDoc(pages, None))

    def _boom(first: object, second: object) -> None:
        raise RuntimeError("exchange failed")

    bridge._exchange_page_contents = _boom  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="Failed to place the new slide at index 0"):
        bridge.create_slide(0, switch=False)
    # The new page should have been removed
    assert len(pages.pages) == 2
    assert pages.pages[0].Name == "A"


def test_create_slide_keeps_pages_when_exchange_rollback_fails():
    """Shapes may be parked on page 1 or the temp page; no page is removed."""
    from plugin.draw.bridge import DrawBridge, PageExchangeRollbackError

    pages = _named_deck("A", "B")
    bridge = DrawBridge(_ViewDoc(pages, None))

    def _boom(first: object, second: object) -> None:
        raise PageExchangeRollbackError("rollback failed")

    bridge._exchange_page_contents = _boom  # type: ignore[method-assign]
    with pytest.raises(PageExchangeRollbackError):
        bridge.create_slide(0, switch=False)
    assert len(pages.pages) == 3


def test_insert_slide_from_master_bad_after_index_raises():
    pages = _named_deck("A", "B")
    bridge = DrawBridge(_ViewDoc(pages, None))
    with pytest.raises(ValueError):
        bridge.insert_slide_from_master(after_index="nope")
    assert [p.Name for p in pages.pages] == ["A", "B"]


def test_insert_slide_from_master_lands_after_requested_slide():
    """A middle insert lands at the reported index, not one past it."""

    pages = _named_deck("A", "B", "C")
    bridge = DrawBridge(_ViewDoc(pages, None))
    page, idx = bridge.insert_slide_from_master(after_index=0, switch=False)
    assert idx == 1
    assert page is pages.pages[1]
    assert [p.Name for p in pages.pages] == ["A", "", "B", "C"]
    assert pages.pages[0].shapes[0].getString() == "a"
    assert pages.pages[2].shapes[0].getString() == "b"

    pages = _named_deck("A", "B", "C")
    bridge = DrawBridge(_ViewDoc(pages, None))
    page, idx = bridge.insert_slide_from_master(after_index=1, switch=False)
    assert idx == 2
    assert page is pages.pages[2]
    assert [p.Name for p in pages.pages] == ["A", "B", "", "C"]
    assert pages.pages[3].Name == "C"

    pages = _named_deck("A", "B", "C")
    controller = _ViewController(pages.pages[0])
    bridge = DrawBridge(_ViewDoc(pages, controller))
    _page, idx = bridge.insert_slide_from_master(after_index=2, switch=True)
    assert idx == 3
    assert [p.Name for p in pages.pages] == ["A", "B", "C", ""]
    assert controller.page is pages.pages[3]


class _DistinctPage:
    """Two wrappers for one slide: ``is`` fails, ``==`` succeeds."""

    def __init__(self, key: str) -> None:
        self.key = key

    def __eq__(self, other: object) -> bool:
        return isinstance(other, _DistinctPage) and self.key == other.key


def test_get_draw_context_for_chat_uses_uno_same_when_wrappers_differ():
    """Active Slide Index must not be -1 when PyUNO wrappers are distinct Python objects."""
    first = _DistinctPage("0")
    listed = _DistinctPage("1")
    current = _DistinctPage("1")
    pages = MagicMock()
    pages.getCount.return_value = 2
    pages.getByIndex.side_effect = lambda i: (first, listed)[i]

    model = MagicMock()
    model.supportsService.side_effect = lambda name: name in (IMPRESS_DOCUMENT_SERVICE, DRAW_DOCUMENT_SERVICE)
    model.getURL.return_value = "file:///tmp/deck.odp"

    bridge = MagicMock()
    bridge.get_pages.return_value = pages
    bridge.get_active_page.return_value = current

    with (
        patch("plugin.draw.bridge.DrawBridge", return_value=bridge),
        patch("plugin.draw.bridge.uno_call", side_effect=lambda fn, _msg: fn()),
        patch("plugin.draw.tree.iter_shape_addresses", return_value=[]),
    ):
        out = get_draw_context_for_chat(model, 8000)

    assert "Active Slide Index: 1" in out
    assert "Active Slide Index: -1" not in out


def test_move_slide_raises_when_exchange_rollback_fails():
    from plugin.draw.bridge import DrawBridge, PageExchangeRollbackError

    pages = _named_deck("A", "B")
    bridge = DrawBridge(_MoveDoc(pages))
    with (
        patch.object(bridge, "_move_shapes", side_effect=RuntimeError("shape move failed")),
        patch.object(bridge, "_rollback_exchange", return_value=False),
    ):
        with pytest.raises(PageExchangeRollbackError, match="temporary page"):
            bridge.move_slide(1, 0)
        assert len(pages.pages) == 3


def test_move_slide_reraises_dispose_when_rollback_raises():
    from plugin.draw.bridge import DrawBridge, PageExchangeRollbackError

    pages = _named_deck("A", "B")
    bridge = DrawBridge(_MoveDoc(pages))
    with (
        patch.object(bridge, "_move_shapes", side_effect=RuntimeError("shape move failed")),
        patch.object(bridge, "_rollback_exchange", side_effect=DisposedException("disposed")),
    ):
        with pytest.raises(DisposedException) as exc_info:
            bridge.move_slide(1, 0)
        assert not isinstance(exc_info.value, PageExchangeRollbackError)
        assert len(pages.pages) == 3


def test_move_slide_reraises_dispose_from_the_exchange_itself():
    pages = _named_deck("A", "B")
    bridge = DrawBridge(_MoveDoc(pages))
    with (
        patch.object(bridge, "_move_shapes", side_effect=DisposedException("disposed during move")),
        patch.object(bridge, "_rollback_exchange", return_value=True),
    ):
        with pytest.raises(DisposedException):
            bridge.move_slide(1, 0)
        assert len(pages.pages) == 2


def test_move_slide_rolls_back_when_neighbor_has_no_notes_shape():
    page_a = _MovePage("A", [_MoveShape("a")], notes_text="hello")
    page_b = _MovePage("B", [_MoveShape("b")], notes_text=None)
    pages = _MovePages([page_a, page_b])
    bridge = DrawBridge(_MoveDoc(pages))
    assert bridge.move_slide(0, 1) is False
    assert len(pages.pages) == 2
    assert [p.Name for p in pages.pages] == ["A", "B"]
    assert [p.shapes[0].getString() for p in pages.pages] == ["a", "b"]
    assert pages.pages[0].notes_text == "hello"
    assert pages.pages[1].notes_text is None


def test_move_slide_swaps_notes_when_both_pages_have_a_notes_shape():
    page_a = _MovePage("A", [_MoveShape("a")], notes_text="hello")
    page_b = _MovePage("B", [_MoveShape("b")], notes_text="there")
    pages = _MovePages([page_a, page_b])
    bridge = DrawBridge(_MoveDoc(pages))
    assert bridge.move_slide(0, 1) is True
    assert pages.pages[1].shapes[0].getString() == "a"
    assert pages.pages[1].notes_text == "hello"
    assert pages.pages[0].shapes[0].getString() == "b"
    assert pages.pages[0].notes_text == "there"


def test_move_slide_allows_empty_notes_against_a_missing_notes_shape():
    page_a = _MovePage("A", [_MoveShape("a")], notes_text="")
    page_b = _MovePage("B", [_MoveShape("b")], notes_text=None)
    pages = _MovePages([page_a, page_b])
    bridge = DrawBridge(_MoveDoc(pages))
    assert bridge.move_slide(0, 1) is True
    assert pages.pages[1].shapes[0].getString() == "a"
    assert pages.pages[0].notes_text == ""
    assert pages.pages[1].notes_text is None


def test_set_current_page_index_reraises_dispose():
    pages = _named_deck("A")
    ctrl_disposed = MagicMock()
    ctrl_disposed.setCurrentPage.side_effect = DisposedException("controller disposed")
    doc_disposed = _ViewDoc(pages, ctrl_disposed)
    bridge_disposed = DrawBridge(doc_disposed)
    with pytest.raises(DisposedException):
        bridge_disposed.set_current_page_index(0)

    ctrl_err = MagicMock()
    ctrl_err.setCurrentPage.side_effect = RuntimeError("no view")
    doc_err = _ViewDoc(pages, ctrl_err)
    bridge_err = DrawBridge(doc_err)
    assert bridge_err.set_current_page_index(0) is False


class _RejectMasterPage(_MovePage):
    @property
    def MasterPage(self) -> object:
        return getattr(self, "_master", None)

    @MasterPage.setter
    def MasterPage(self, val: object) -> None:
        raise RuntimeError("master rejected")


class _MasterList:
    def __init__(self, masters: list[object]) -> None:
        self._masters = masters

    def getCount(self) -> int:
        return len(self._masters)

    def getByIndex(self, index: int) -> object:
        return self._masters[index]


def test_insert_slide_from_master_removes_page_when_master_assignment_fails():
    pages = _named_deck("A", "B")

    def _insert_rejecting(index: int) -> _RejectMasterPage:
        page = _RejectMasterPage("", [])
        land = min(len(pages.pages) - 1, index) + 1
        pages.pages.insert(land, page)
        return page

    pages.insertNewByIndex = _insert_rejecting  # type: ignore[method-assign]
    doc = _ViewDoc(pages, None)
    master_obj = type("Master", (), {"Name": "SpecialMaster"})()
    doc.getMasterPages = lambda: _MasterList([master_obj])  # type: ignore[attr-defined]

    bridge = DrawBridge(doc)
    with pytest.raises(RuntimeError, match="Failed to assign master page"):
        bridge.insert_slide_from_master(master_name="SpecialMaster")
    assert len(pages.pages) == 2


def test_insert_slide_from_master_reraises_dispose_without_removing():
    class _DisposeMasterPage(_MovePage):
        @property
        def MasterPage(self) -> object:
            return getattr(self, "_master", None)

        @MasterPage.setter
        def MasterPage(self, val: object) -> None:
            raise DisposedException("disposed during master set")

    pages = _named_deck("A", "B")

    def _insert_disposing(index: int) -> _DisposeMasterPage:
        page = _DisposeMasterPage("", [])
        land = min(len(pages.pages) - 1, index) + 1
        pages.pages.insert(land, page)
        return page

    pages.insertNewByIndex = _insert_disposing  # type: ignore[method-assign]
    doc = _ViewDoc(pages, None)
    master_obj = type("Master", (), {"Name": "SpecialMaster"})()
    doc.getMasterPages = lambda: _MasterList([master_obj])  # type: ignore[attr-defined]

    bridge = DrawBridge(doc)
    with pytest.raises(DisposedException):
        bridge.insert_slide_from_master(master_name="SpecialMaster")
    assert len(pages.pages) == 3


def test_draw_bridge_writer_disposed_get_draw_page_is_not_missing_page():
    doc = MagicMock(spec=["getDrawPage"])
    doc.getDrawPage.side_effect = DisposedException("closed")

    with pytest.raises(DocumentDisposedError) as info:
        DrawBridge(doc)
    assert isinstance(info.value.__cause__, DisposedException)


def test_draw_bridge_disposed_get_draw_pages_is_document_disposed():
    doc = MagicMock(spec=["getDrawPages"])
    doc.getDrawPages.side_effect = DisposedException("closed")

    with pytest.raises(DocumentDisposedError) as info:
        DrawBridge(doc)
    assert isinstance(info.value.__cause__, DisposedException)


def test_draw_bridge_get_draw_page_runtime_exception_is_still_no_page():
    class RuntimeException(Exception):
        pass

    doc = MagicMock(spec=["getDrawPage"])
    doc.getDrawPage.side_effect = RuntimeException("uno")

    with pytest.raises(RuntimeError, match="has no draw page"):
        DrawBridge(doc)


def test_get_active_page_calc_branch_reraises_disposed():
    page = MagicMock()
    pages = MagicMock()
    pages.getCount.return_value = 1
    pages.getByIndex.return_value = page

    doc = mark_calc(MagicMock())
    doc.getDrawPages.return_value = pages
    doc.getCurrentController.side_effect = DisposedException("closed")

    bridge = DrawBridge(doc)
    with pytest.raises(DisposedException):
        bridge.get_active_page()
    with pytest.raises(DisposedException):
        bridge.get_active_page_index()


def test_get_active_page_calc_branch_other_errors_still_fall_through():
    page = MagicMock()
    pages = MagicMock()
    pages.getCount.return_value = 1
    pages.getByIndex.return_value = page

    doc = mark_calc(MagicMock())
    doc.getDrawPages.return_value = pages
    doc.getCurrentController.side_effect = [RuntimeError("no controller"), None]

    bridge = DrawBridge(doc)
    assert bridge.get_active_page() is page


def test_move_slide_swaps_master_when_getPropertyValue_rejects_it():
    class _RejectingMasterPage(_MovePage):
        def __init__(
            self,
            name: str,
            shapes: list[_MoveShape],
            master: object,
            layout: int,
        ) -> None:
            super().__init__(name, shapes)
            self.MasterPage = master
            self.Layout = layout

        def getPropertyValue(self, name: str) -> object:
            if name == "MasterPage":
                raise RuntimeError("UnknownPropertyException: MasterPage")
            if name == "Layout":
                return self.Layout
            raise AttributeError(name)

        def setPropertyValue(self, name: str, value: object) -> None:
            if name == "MasterPage":
                raise RuntimeError("UnknownPropertyException: MasterPage")
            if name == "Layout":
                self.Layout = int(value)  # type: ignore[arg-type]
                return
            setattr(self, name, value)

    class _MasterDoc(_MoveDoc):
        def duplicate(self, page: _MovePage) -> _MovePage:
            idx = self._pages.pages.index(page)
            clones: list[_MoveShape] = []
            for shape in page.shapes:
                clone = _MoveShape(shape.getString())
                clone.payload = getattr(shape, "payload", None)
                clone.from_duplicate = True
                clones.append(clone)
            copy = _RejectingMasterPage(
                "",
                clones,
                master=getattr(page, "MasterPage", None),
                layout=getattr(page, "Layout", 0),
            )
            self._pages.pages.insert(idx + 1, copy)
            return copy

    m_a = object()
    m_b = object()
    page_a = _RejectingMasterPage("A", [_MoveShape("a")], master=m_a, layout=5)
    page_b = _RejectingMasterPage("B", [_MoveShape("b")], master=m_b, layout=9)
    pages = _MovePages([page_a, page_b])
    bridge = DrawBridge(_MasterDoc(pages))

    assert bridge.move_slide(0, 1) is True
    assert len(pages.pages) == 2
    assert pages.pages[0].shapes[0].getString() == "b"
    assert pages.pages[0].MasterPage is m_b
    assert pages.pages[0].Layout == 9
    assert pages.pages[1].shapes[0].getString() == "a"
    assert pages.pages[1].MasterPage is m_a
    assert pages.pages[1].Layout == 5


def test_get_draw_context_for_chat_speaker_notes_disposed():
    mock_page = MagicMock()
    mock_page.getNotesPage.side_effect = DocumentDisposedError("stale")

    with pytest.raises(DocumentDisposedError):
        _chat_ctx([], page=mock_page, is_impress=True, max_context=1000)


def test_get_draw_context_for_chat_includes_slide_dimensions():
    """Slide/page dimensions are exposed in document context for the LLM."""
    mock_page = MagicMock(Width=28000, Height=15750)
    out = _chat_ctx(
        [],
        page=mock_page,
        is_impress=True,
        url="file:///tmp/deck.odp",
        max_context=1000,
    )

    assert "Slide Size: width=28000, height=15750 (1/100 mm)" in out


def test_get_draw_context_for_chat_renders_group_child_path():
    group = MagicMock()
    group.getShapeType.return_value = "com.sun.star.drawing.GroupShape"
    star = _text_shape("star", 100, 200, 300, 400, shape_type="com.sun.star.drawing.CustomShape")

    out = _chat_ctx([("2", group), ("2.0.1", star)])

    assert "- [2] GroupShape" in out
    assert '- [2.0.1] CustomShape: pos(100, 200) size(300x400) text: "star"' in out


def test_notes_text_and_set_notes_text_functions():
    from plugin.draw.bridge import notes_text, set_notes_text

    class _ChromeShape:
        def getShapeType(self):
            return "com.sun.star.presentation.HeaderShape"

    assert notes_text(None) is None
    assert set_notes_text(None, "hello") is False

    slide_no_notes = _FalsyPage()
    slide_no_notes.notes = _NotesPage(_ChromeShape())
    assert notes_text(slide_no_notes) is None
    assert set_notes_text(slide_no_notes, "hello") is False

    shape = _NotesShape("initial")
    slide_with_notes = _FalsyPage()
    slide_with_notes.notes = _NotesPage(_ChromeShape(), shape)
    assert notes_text(slide_with_notes) == "initial"
    assert set_notes_text(slide_with_notes, "updated") is True
    assert notes_text(slide_with_notes) == "updated"


def test_get_active_page_index_follows_calc_active_sheet():
    """On a Calc doc, DrawBridge resolves the active page from controller.ActiveSheet.getDrawPage(), not sheet 0.

    This is the only unit guard for DrawBridge.get_active_page; draw tests patch get_active_page out.
    """
    doc = MagicMock()
    doc.supportsService.return_value = True

    controller = MagicMock()
    doc.getCurrentController.return_value = controller

    sheet0 = MagicMock()
    sheet0.getName.return_value = "Sheet1"
    sheet0_page = MagicMock()
    sheet0.getDrawPage.return_value = sheet0_page

    sheet1 = MagicMock()
    sheet1.getName.return_value = "Sheet2"
    sheet1_page = MagicMock()
    sheet1.getDrawPage.return_value = sheet1_page

    controller.getActiveSheet.return_value = sheet1

    draw_pages = MagicMock()
    draw_pages.getCount.return_value = 2

    def mock_get_by_index(i):
        if i == 0:
            return sheet0_page
        elif i == 1:
            return sheet1_page
        raise IndexError()

    draw_pages.getByIndex.side_effect = mock_get_by_index
    doc.getDrawPages.return_value = draw_pages

    bridge = DrawBridge(doc)
    assert bridge.get_active_page_index() == 1


def test_get_draw_context_for_chat_lists_shape_names():
    shape = MagicMock()
    shape.getShapeType.return_value = "com.sun.star.drawing.RectangleShape"
    shape.Name = "Box"
    shape.getPosition.return_value = MagicMock(X=10, Y=20)
    shape.getSize.return_value = MagicMock(Width=100, Height=50)
    shape.getString.return_value = ""

    out = _chat_ctx([("0", shape)])
    assert '"Box"' in out


def test_page_box_writer_fallback_and_draw_borders():
    from plugin.draw.bridge import page_box
    from plugin.framework.doc_type import DRAW_DOCUMENT_SERVICE, TEXT_DOCUMENT_SERVICE

    writer_doc = MagicMock()
    writer_doc.supportsService.side_effect = lambda s: s == TEXT_DOCUMENT_SERVICE
    vc = MagicMock()
    cur = MagicMock()
    cur.getPropertySetInfo.return_value.hasPropertyByName.return_value = True
    cur.getPropertyValue.return_value = "MissingStyle"
    vc.getText.return_value.createTextCursorByRange.return_value = cur
    writer_doc.getCurrentController.return_value.getViewCursor.return_value = vc

    std_style = MagicMock()
    std_vals = {"IsLandscape": False, "Width": 21000, "Height": 29700, "LeftMargin": 2000, "RightMargin": 2000, "TopMargin": 2000, "BottomMargin": 2000}
    std_style.getPropertyValue.side_effect = lambda k: std_vals[k]
    page_styles = MagicMock()
    page_styles.hasByName.side_effect = lambda n: n == "Standard"
    page_styles.getByName.return_value = std_style
    writer_doc.getStyleFamilies.return_value.getByName.return_value = page_styles

    w_info = page_box(writer_doc)
    assert w_info == {
        "style": "Standard",
        "landscape": False,
        "paper": {"width": 21000, "height": 29700},
        "margins": {"left": 2000, "right": 2000, "top": 2000, "bottom": 2000},
    }

    draw_doc = MagicMock()
    draw_doc.supportsService.side_effect = lambda s: s == DRAW_DOCUMENT_SERVICE
    page = MagicMock()
    page.Width = 28000
    page.Height = 21000
    page_vals = {"BorderLeft": 1000, "BorderRight": 1000, "BorderTop": 500, "BorderBottom": 500}
    page.getPropertyValue.side_effect = lambda k: page_vals[k]

    d_info = page_box(draw_doc, page)
    assert d_info == {
        "landscape": True,
        "paper": {"width": 28000, "height": 21000},
        "margins": {"left": 1000, "right": 1000, "top": 500, "bottom": 500},
    }


def test_printable_size_subtracts_margins_and_clamps_to_zero():
    from plugin.draw.bridge import printable_size

    letter = {
        "paper": {"width": 21590, "height": 27940},
        "margins": {"left": 2540, "right": 2540, "top": 2540, "bottom": 2540},
    }
    assert printable_size(letter) == (16510, 22860)

    oversized = {
        "paper": {"width": 10000, "height": 10000},
        "margins": {"left": 6000, "right": 5000, "top": 7000, "bottom": 4000},
    }
    assert printable_size(oversized) == (0, 0)


def test_get_draw_context_for_chat_reraises_raw_disposed_exception():
    from plugin.doc.document_helpers import get_document_context_for_chat
    from plugin.draw.bridge import get_draw_context_for_chat
    from plugin.framework.doc_type import DRAW_DOCUMENT_SERVICE

    doc = MagicMock()
    doc.supportsService.side_effect = lambda s: s == DRAW_DOCUMENT_SERVICE
    pages = MagicMock()
    pages.getCount.return_value = 1
    doc.getDrawPages.return_value = pages
    ctrl = MagicMock()
    ctrl.getCurrentPage.side_effect = DisposedException("gone")
    doc.getCurrentController.return_value = ctrl

    with pytest.raises(DocumentDisposedError) as exc_info:
        get_draw_context_for_chat(doc, 1000)
    assert isinstance(exc_info.value.__cause__, DisposedException)

    with pytest.raises(DocumentDisposedError) as doc_exc_info:
        get_document_context_for_chat(doc, 1000)
    assert isinstance(doc_exc_info.value.__cause__, DisposedException)


def test_get_active_page_index_reraises_disposed_on_get_number():
    page = MagicMock()
    page.getNumber.side_effect = DisposedException("gone")
    pages = MagicMock()
    pages.getCount.return_value = 1
    pages.getByIndex.return_value = page
    ctrl = MagicMock()
    ctrl.getCurrentPage.return_value = page
    doc = MagicMock()
    doc.getDrawPages.return_value = pages
    doc.getCurrentController.return_value = ctrl

    with pytest.raises(DisposedException):
        DrawBridge(doc).get_active_page_index()


def _shape_with_get_string(return_value: Any = None, side_effect: Any = None) -> MagicMock:
    shape = MagicMock()
    if side_effect is not None:
        shape.getString.side_effect = side_effect
    else:
        shape.getString.return_value = return_value
    return shape


@pytest.mark.parametrize(
    "shape, expected_has_text, expected_text",
    [
        pytest.param(None, False, None, id="none"),
        pytest.param(object(), False, None, id="plain-object"),
        pytest.param(_shape_with_get_string("hello"), True, "hello", id="text"),
        pytest.param(_shape_with_get_string(""), True, "", id="empty"),
        pytest.param(_shape_with_get_string(side_effect=RuntimeError("read failed")), True, None, id="runtime-error"),
    ],
)
def test_shape_has_text_and_shape_text(shape: Any, expected_has_text: bool, expected_text: str | None) -> None:
    assert shape_has_text(shape) is expected_has_text
    assert shape_text(shape) == expected_text


def test_shape_text_reraises_disposed_as_document_disposed_error() -> None:
    shape = _shape_with_get_string(side_effect=DisposedException("gone"))
    with pytest.raises(DocumentDisposedError):
        shape_text(shape)


class _FakeTextRange:
    def __init__(self, text: str = "") -> None:
        self._text = text

    def getString(self) -> str:
        return self._text

    def setString(self, text: str) -> None:
        self._text = text


class _FakeAnnotation:
    def __init__(self, author: str = "", initials: str = "", date_time: Any = None, text: str = "") -> None:
        self.Author = author
        self.Initials = initials
        self.DateTime = date_time
        self.Position = None
        self.Size = None
        self.TextRange = _FakeTextRange(text)


class _FakeEnum:
    def __init__(self, items: list[Any]) -> None:
        self._items = list(items)
        self._idx = 0

    def hasMoreElements(self) -> bool:
        return self._idx < len(self._items)

    def nextElement(self) -> Any:
        item = self._items[self._idx]
        self._idx += 1
        return item


class _FakeAnimContainer:
    def __init__(self, children: list[Any] | None = None) -> None:
        self._children = list(children or [])

    def createEnumeration(self) -> _FakeEnum:
        return _FakeEnum(self._children)


class _RichMovePage(_MovePage):
    def __init__(
        self,
        name: str,
        shapes: list[_MoveShape],
        *,
        props: dict[str, Any] | None = None,
        annotations: list[_FakeAnnotation] | None = None,
        anim_root: Any = None,
    ) -> None:
        super().__init__(name, shapes)
        self.props: dict[str, Any] = {
            "Visible": True,
            "IsFooterVisible": False,
            "FooterText": "",
            "IsPageNumberVisible": False,
            "IsDateTimeVisible": False,
            "IsDateTimeFixed": False,
            "DateTimeText": "",
            "DateTimeFormat": 0,
            "Background": None,
        }
        if props:
            self.props.update(props)
        self.annotations: list[_FakeAnnotation] = list(annotations or [])
        self._anim_root = anim_root if anim_root is not None else _FakeAnimContainer([])

    def getPropertyValue(self, name: str) -> Any:
        if name in self.props:
            return self.props[name]
        raise AttributeError(name)

    def setPropertyValue(self, name: str, value: Any) -> None:
        self.props[name] = value

    def createAnnotationEnumeration(self) -> _FakeEnum:
        return _FakeEnum(self.annotations)

    def createAndInsertAnnotation(self) -> _FakeAnnotation:
        ann = _FakeAnnotation()
        self.annotations.append(ann)
        return ann

    def removeAnnotation(self, ann: _FakeAnnotation) -> None:
        self.annotations.remove(ann)

    def getAnimationNode(self) -> Any:
        return self._anim_root


class _RichMovePages(_MovePages):
    def _new_page(self, shapes: list[_MoveShape], notes_text: str | None = None) -> _RichMovePage:
        return _RichMovePage("", shapes)


class _RichMoveDoc(_MoveDoc):
    def duplicate(self, page: _MovePage) -> _MovePage:
        assert isinstance(page, _RichMovePage)
        idx = self._pages.pages.index(page)
        clones = [_MoveShape(s.getString()) for s in page.shapes]
        anns = [_FakeAnnotation(a.Author, a.Initials, a.DateTime, a.TextRange.getString()) for a in page.annotations]
        copy = _RichMovePage("", clones, props=dict(page.props), annotations=anns, anim_root=page._anim_root)
        self._pages.pages.insert(idx + 1, copy)
        return copy


def test_move_slide_fallback_carries_comments_footer_date_number_and_visible() -> None:
    dt = ("2026-12-25", 9, 15)
    p0 = _RichMovePage(
        "A",
        [_MoveShape("a")],
        props={
            "Visible": False,
            "IsFooterVisible": True,
            "FooterText": "Confidential",
            "IsPageNumberVisible": True,
            "IsDateTimeVisible": True,
            "IsDateTimeFixed": True,
            "DateTimeText": "Dec 25",
            "DateTimeFormat": 2,
        },
        annotations=[_FakeAnnotation("Alice", "AL", dt, "Check slide")],
    )
    p1 = _RichMovePage("B", [_MoveShape("b")], annotations=[_FakeAnnotation("Bob", "BB", None, "Keep on B")])
    p2 = _RichMovePage("C", [_MoveShape("c")])
    pages = _RichMovePages([p0, p1, p2])
    bridge = DrawBridge(_RichMoveDoc(pages))

    assert bridge.move_slide(0, 2) is True
    assert [p.Name for p in pages.pages] == ["B", "C", "A"]

    moved = pages.pages[2]
    assert isinstance(moved, _RichMovePage)
    assert moved.props["Visible"] is False
    assert moved.props["FooterText"] == "Confidential"
    assert moved.props["IsFooterVisible"] is True
    assert moved.props["IsPageNumberVisible"] is True
    assert moved.props["IsDateTimeVisible"] is True
    assert moved.props["IsDateTimeFixed"] is True
    assert moved.props["DateTimeText"] == "Dec 25"
    assert moved.props["DateTimeFormat"] == 2
    assert [(a.Author, a.DateTime, a.TextRange.getString()) for a in moved.annotations] == [
        ("Alice", dt, "Check slide")
    ]

    first = pages.pages[0]
    assert isinstance(first, _RichMovePage)
    assert first.props["Visible"] is True
    assert first.props["FooterText"] == ""
    assert [(a.Author, a.TextRange.getString()) for a in first.annotations] == [("Bob", "Keep on B")]


def test_create_slide_zero_fallback_preserves_existing_comments_footer_and_visible() -> None:
    p0 = _RichMovePage(
        "First",
        [_MoveShape("s0")],
        props={"Visible": False, "IsFooterVisible": True, "FooterText": "Keep footer"},
        annotations=[_FakeAnnotation("Alice", "AL", "2026-12-25", "Keep comment")],
    )
    pages = _RichMovePages([p0])
    bridge = DrawBridge(_RichMoveDoc(pages))

    new_page, idx = bridge.create_slide(0, switch=False)
    assert idx == 0
    assert isinstance(new_page, _RichMovePage)
    assert new_page.annotations == []
    assert new_page.props["FooterText"] == ""
    assert new_page.props["Visible"] is True

    shifted = pages.pages[1]
    assert isinstance(shifted, _RichMovePage)
    assert shifted.Name == "First"
    assert shifted.props["Visible"] is False
    assert shifted.props["FooterText"] == "Keep footer"
    assert [(a.Author, a.TextRange.getString()) for a in shifted.annotations] == [("Alice", "Keep comment")]


def test_move_slide_and_front_insert_fallback_refuse_background_or_animation() -> None:
    from plugin.draw.bridge import SlideMoveUnsupportedError

    bg = MagicMock()
    bg.getPropertyValue.return_value = "SOLID"
    p_bg = _RichMovePage("BG", [_MoveShape("bg")], props={"Background": bg})
    p_plain = _RichMovePage("Plain", [_MoveShape("p")])
    pages = _RichMovePages([p_bg, p_plain])
    bridge = DrawBridge(_RichMoveDoc(pages))

    with pytest.raises(SlideMoveUnsupportedError, match="background"):
        bridge.move_slide(0, 1)
    assert [p.Name for p in pages.pages] == ["BG", "Plain"]

    with pytest.raises(SlideMoveUnsupportedError, match="background"):
        bridge.create_slide(0, switch=False)
    assert [p.Name for p in pages.pages] == ["BG", "Plain"]

    # An empty MainSequence container is not an animation, while a leaf node is.
    p_empty_seq = _RichMovePage("EmptySeq", [_MoveShape("e")], anim_root=_FakeAnimContainer([_FakeAnimContainer([])]))
    p_other = _RichMovePage("Other", [_MoveShape("o")])
    ok_pages = _RichMovePages([p_empty_seq, p_other])
    assert DrawBridge(_RichMoveDoc(ok_pages)).move_slide(0, 1) is True

    p_anim = _RichMovePage("Anim", [_MoveShape("a")], anim_root=_FakeAnimContainer([_FakeAnimContainer([object()])]))
    anim_pages = _RichMovePages([p_anim, _RichMovePage("Plain", [_MoveShape("p")])])
    with pytest.raises(SlideMoveUnsupportedError, match="animations"):
        DrawBridge(_RichMoveDoc(anim_pages)).move_slide(0, 1)
    assert [p.Name for p in anim_pages.pages] == ["Anim", "Plain"]


def test_move_slide_fallback_fails_cleanly_when_comment_read_raises() -> None:
    broken_ann = _FakeAnnotation("Bob", "BB", None, "Keep me")

    def _fail_get_string() -> str:
        raise RuntimeError("unreadable comment")

    broken_ann.TextRange.getString = _fail_get_string  # type: ignore[method-assign]
    p0 = _RichMovePage("A", [_MoveShape("a")])
    p1 = _RichMovePage("B", [_MoveShape("b")], annotations=[broken_ann])
    pages = _RichMovePages([p0, p1])
    bridge = DrawBridge(_RichMoveDoc(pages))

    assert bridge.move_slide(0, 1) is False
    assert [p.Name for p in pages.pages] == ["A", "B"]
    assert pages.pages[1].annotations == [broken_ann]  # type: ignore[attr-defined]
    assert pages.pages[1].annotations[0] is broken_ann  # type: ignore[attr-defined]


def test_move_slide_fallback_fails_cleanly_when_created_comment_text_range_raises() -> None:
    class _BrokenTextRangeAnnotation(_FakeAnnotation):
        @property
        def TextRange(self) -> Any:  # type: ignore[override]
            raise RuntimeError("broken TextRange")

        @TextRange.setter
        def TextRange(self, _value: Any) -> None:
            pass

    created = {"count": 0}
    orig_create = _RichMovePage.createAndInsertAnnotation

    def _create_first_broken(self: _RichMovePage) -> _FakeAnnotation:
        created["count"] += 1
        if created["count"] == 1:
            ann = _BrokenTextRangeAnnotation()
            self.annotations.append(ann)
            return ann
        return orig_create(self)

    p0 = _RichMovePage("A", [_MoveShape("a")])
    p1 = _RichMovePage("B", [_MoveShape("b")], annotations=[_FakeAnnotation("Bob", "BB", None, "Keep on B")])
    pages = _RichMovePages([p0, p1])
    bridge = DrawBridge(_RichMoveDoc(pages))

    with patch.object(_RichMovePage, "createAndInsertAnnotation", _create_first_broken):
        assert bridge.move_slide(0, 1) is False
    assert [p.Name for p in pages.pages] == ["A", "B"]
    b_page = pages.pages[1]
    assert isinstance(b_page, _RichMovePage)
    assert [a.TextRange.getString() for a in b_page.annotations] == ["Keep on B"]


def test_move_slide_fallback_raises_rollback_error_when_comment_restore_fails() -> None:
    p0 = _RichMovePage("A", [_MoveShape("a")], annotations=[_FakeAnnotation("Alice", "AL", None, "Note A")])
    p1 = _RichMovePage("B", [_MoveShape("b")], annotations=[_FakeAnnotation("Bob", "BB", None, "Note B")])

    def _fail_create() -> _FakeAnnotation:
        raise RuntimeError("cannot create annotation on B")

    p1.createAndInsertAnnotation = _fail_create  # type: ignore[method-assign]
    pages = _RichMovePages([p0, p1])
    bridge = DrawBridge(_RichMoveDoc(pages))

    with pytest.raises(PageExchangeRollbackError, match="cannot create annotation on B"):
        bridge.move_slide(0, 1)
    assert len(pages.pages) == 2
    assert [p.Name for p in pages.pages] == ["A", "B"]
    assert [s.getString() for s in pages.pages[0].shapes] == ["a"]
    assert [s.getString() for s in pages.pages[1].shapes] == ["b"]


def test_move_slide_fallback_raises_rollback_error_when_metadata_undo_fails() -> None:
    p0 = _RichMovePage("A", [_MoveShape("a")])
    p1 = _RichMovePage("B", [_MoveShape("b")])
    pages = _RichMovePages([p0, p1])
    bridge = DrawBridge(_RichMoveDoc(pages))
    notes_calls = {"count": 0}

    def _fail_second_notes(_first: Any, _second: Any) -> None:
        notes_calls["count"] += 1
        if notes_calls["count"] == 2:
            raise RuntimeError("notes undo failed")

    with (
        patch.object(bridge, "_swap_annotations", side_effect=RuntimeError("annotations failed")),
        patch.object(bridge, "_swap_notes", side_effect=_fail_second_notes),
        pytest.raises(PageExchangeRollbackError, match="annotations failed"),
    ):
        bridge.move_slide(0, 1)
    assert len(pages.pages) == 2
    assert [p.Name for p in pages.pages] == ["A", "B"]
    assert [s.getString() for s in pages.pages[0].shapes] == ["a"]
    assert [s.getString() for s in pages.pages[1].shapes] == ["b"]


def test_create_slide_front_removes_blank_when_native_move_rollback_fails() -> None:
    pages = _named_deck("A", "B")
    bridge = DrawBridge(_ViewDoc(pages, None))

    with (
        patch.object(bridge, "_try_native_move", side_effect=PageExchangeRollbackError("native order broken")),
        pytest.raises(PageExchangeRollbackError, match="native order broken"),
    ):
        bridge.create_slide(0, switch=False)
    assert [p.Name for p in pages.pages] == ["A", "B"]


def test_create_slide_front_removes_blank_by_handle_when_deck_changes_during_native_move() -> None:
    bg = MagicMock()
    bg.getPropertyValue.return_value = "SOLID"
    p_bg = _RichMovePage("BG", [_MoveShape("bg")], props={"Background": bg})
    p_plain = _RichMovePage("Plain", [_MoveShape("p")])
    pages = _RichMovePages([p_bg, p_plain])
    bridge = DrawBridge(_RichMoveDoc(pages))

    def _insert_user_page_and_decline(_from_idx: int, _to_idx: int) -> bool:
        pages.pages.insert(1, _RichMovePage("User", [_MoveShape("u")]))
        return False

    with (
        patch.object(bridge, "_try_native_move", side_effect=_insert_user_page_and_decline),
        pytest.raises(SlideMoveUnsupportedError, match="background"),
    ):
        bridge.create_slide(0, switch=False)
    assert [p.Name for p in pages.pages] == ["BG", "User", "Plain"]


def test_move_slide_native_dispatch_via_diamode_restores_view_and_moves_page_objects() -> None:
    slide_view_impl = "com.sun.star.comp.sd.SdUnoSlideView"

    pages = _named_deck("A", "B", "C", "D")
    orig_pages = list(pages.pages)

    class _SubCtrl:
        def __init__(self, impl: str) -> None:
            self._impl = impl

        def getImplementationName(self) -> str:
            return self._impl

    class _NativeController(_ViewController):
        def __init__(self, page: _MovePage) -> None:
            super().__init__(page)
            self.impl = "com.sun.star.comp.sd.SdUnoDrawView"
            self.mode = "NOTES"
            self.master = False

        def getFrame(self) -> object:
            return object()

        def getPropertyValue(self, name: str) -> Any:
            if name == "SubController":
                return _SubCtrl(self.impl)
            if name == "DrawViewMode":
                return self.mode
            if name == "IsMasterPageMode":
                return self.master
            raise AttributeError(name)

    class _ImpressNativeDoc(_ViewDoc):
        def supportsService(self, name: str) -> bool:
            return name in (IMPRESS_DOCUMENT_SERVICE, DRAW_DOCUMENT_SERVICE)

    ctrl = _NativeController(pages.pages[1])
    doc = _ImpressNativeDoc(pages, ctrl)
    dispatched: list[str] = []

    def _fake_dispatch(_ctx: Any, controller: _NativeController, cmd: str, _args: tuple[Any, ...] = ()) -> None:
        dispatched.append(cmd)
        if cmd == ".uno:DiaMode":
            controller.impl = slide_view_impl
            return
        if cmd == ".uno:NotesMode":
            controller.impl = "com.sun.star.comp.sd.SdUnoDrawView"
            controller.mode = "NOTES"
            return
        # Simulate headless Normal view: MovePage* only works once DiaMode is active.
        if controller.impl != slide_view_impl:
            return
        idx = pages.pages.index(controller.page)
        if cmd == ".uno:MovePageFirst":
            pages.pages.insert(0, pages.pages.pop(idx))
        elif cmd == ".uno:MovePageLast":
            pages.pages.append(pages.pages.pop(idx))
        elif cmd == ".uno:MovePageUp" and idx > 0:
            pages.pages.insert(idx - 1, pages.pages.pop(idx))
        elif cmd == ".uno:MovePageDown" and idx < len(pages.pages) - 1:
            pages.pages.insert(idx + 1, pages.pages.pop(idx))

    bridge = DrawBridge(doc, ctx=object())
    with (
        patch("plugin.draw.bridge.query_dispatch_state", return_value=SimpleNamespace(IsEnabled=False)),
        patch("plugin.draw.bridge.execute_dispatch", side_effect=_fake_dispatch),
    ):
        assert bridge.move_slide(0, 2) is True

    # Real page objects moved (not content-swapped), view mode and active page restored.
    assert pages.pages == [orig_pages[1], orig_pages[2], orig_pages[0], orig_pages[3]]
    assert ctrl.impl == "com.sun.star.comp.sd.SdUnoDrawView"
    assert ctrl.mode == "NOTES"
    assert ctrl.page is orig_pages[1]
    assert ".uno:DiaMode" in dispatched
    assert dispatched[-1] == ".uno:NotesMode"

    # Front insert also uses the native move path and keeps controller on its previous slide.
    dispatched.clear()
    with (
        patch("plugin.draw.bridge.query_dispatch_state", return_value=SimpleNamespace(IsEnabled=False)),
        patch("plugin.draw.bridge.execute_dispatch", side_effect=_fake_dispatch),
    ):
        new_page, landed = bridge.create_slide(0, switch=False)
    assert landed == 0
    assert pages.pages[0] is new_page
    assert pages.pages[1] is orig_pages[1]
    assert ctrl.page is orig_pages[1]
    assert ".uno:MovePageFirst" in dispatched


def test_move_slide_native_settles_async_diamode_and_skips_when_drain_owned() -> None:
    from plugin.framework import async_drain_guard

    slide_view_impl = "com.sun.star.comp.sd.SdUnoSlideView"
    pages = _named_deck("A", "B", "C")
    orig = list(pages.pages)

    class _SubCtrl:
        def __init__(self, impl: str) -> None:
            self._impl = impl

        def getImplementationName(self) -> str:
            return self._impl

    class _AsyncController(_ViewController):
        def __init__(self, page: _MovePage) -> None:
            super().__init__(page)
            self.impl = "com.sun.star.comp.sd.SdUnoDrawView"
            self.pending_impl: str | None = None

        def getFrame(self) -> object:
            return object()

        def getPropertyValue(self, name: str) -> Any:
            if name == "SubController":
                return _SubCtrl(self.impl)
            if name == "DrawViewMode":
                return "DRAW"
            if name == "IsMasterPageMode":
                return False
            raise AttributeError(name)

    class _ImpressAsyncDoc(_ViewDoc):
        def supportsService(self, name: str) -> bool:
            return name in (IMPRESS_DOCUMENT_SERVICE, DRAW_DOCUMENT_SERVICE)

    ctrl = _AsyncController(pages.pages[0])
    doc = _ImpressAsyncDoc(pages, ctrl)
    dispatched: list[str] = []

    def _fake_dispatch(_ctx: Any, controller: _AsyncController, cmd: str, _args: tuple[Any, ...] = ()) -> None:
        dispatched.append(cmd)
        if cmd == ".uno:DiaMode":
            controller.pending_impl = slide_view_impl
        elif cmd == ".uno:NormalMultiPaneGUI":
            controller.pending_impl = "com.sun.star.comp.sd.SdUnoDrawView"
        elif controller.impl == slide_view_impl and cmd == ".uno:MovePageLast":
            idx = pages.pages.index(controller.page)
            pages.pages.append(pages.pages.pop(idx))

    def _fake_pump(_ctx: Any, *, rounds: int = 1, force: bool = False) -> bool:
        if ctrl.pending_impl is not None:
            ctrl.impl = ctrl.pending_impl
            ctrl.pending_impl = None
        return True

    bridge = DrawBridge(doc, ctx=object())
    with (
        patch("plugin.draw.bridge.query_dispatch_state", return_value=SimpleNamespace(IsEnabled=False)),
        patch("plugin.draw.bridge.execute_dispatch", side_effect=_fake_dispatch),
        patch("plugin.draw.bridge.process_events_to_idle", side_effect=_fake_pump) as pump_mock,
    ):
        assert bridge.move_slide(0, 2) is True
    assert pages.pages == [orig[1], orig[2], orig[0]]
    assert ctrl.impl == "com.sun.star.comp.sd.SdUnoDrawView"
    assert pump_mock.call_count == 2

    # When a VCL drain owner is active, DiaMode is skipped so no unpumped view switch is queued.
    dispatched.clear()
    with (
        async_drain_guard.drain_owner_scope("chat"),
        patch("plugin.draw.bridge.query_dispatch_state", return_value=SimpleNamespace(IsEnabled=False)),
        patch("plugin.draw.bridge.execute_dispatch", side_effect=_fake_dispatch),
        patch("plugin.draw.bridge.process_events_to_idle", side_effect=_fake_pump),
    ):
        assert bridge.move_slide(2, 0) is True
    assert ".uno:DiaMode" not in dispatched
    assert [p.Name for p in pages.pages] == ["A", "B", "C"]


def test_move_slide_native_raises_rollback_error_when_wrong_slide_moved() -> None:
    from plugin.draw.bridge import PageExchangeRollbackError

    slide_view_impl = "com.sun.star.comp.sd.SdUnoSlideView"

    class _SubCtrl:
        def __init__(self, impl: str) -> None:
            self._impl = impl

        def getImplementationName(self) -> str:
            return self._impl

    class _WrongMoveController(_ViewController):
        def __init__(self, page: _MovePage, impl: str) -> None:
            super().__init__(page)
            self.impl = impl

        def getFrame(self) -> object:
            return object()

        def getPropertyValue(self, name: str) -> Any:
            if name == "SubController":
                return _SubCtrl(self.impl)
            if name == "DrawViewMode":
                return "DRAW"
            if name == "IsMasterPageMode":
                return False
            raise AttributeError(name)

    class _ImpressWrongMoveDoc(_ViewDoc):
        def supportsService(self, name: str) -> bool:
            return name in (IMPRESS_DOCUMENT_SERVICE, DRAW_DOCUMENT_SERVICE)

    # Direct view: command moves index 1 instead of source (index 0); undo sees source still at 0.
    pages = _named_deck("A", "B", "C", "D")
    orig_active = pages.pages[3]
    ctrl = _WrongMoveController(orig_active, "com.sun.star.comp.sd.SdUnoDrawView")
    bridge = DrawBridge(_ImpressWrongMoveDoc(pages, ctrl), ctx=object())

    def _move_wrong_slide(_ctx: Any, _controller: Any, cmd: str, _args: tuple[Any, ...] = ()) -> None:
        if cmd == ".uno:MovePageDown":
            pages.pages.insert(2, pages.pages.pop(1))

    with (
        patch("plugin.draw.bridge.query_dispatch_state", return_value=SimpleNamespace(IsEnabled=False)),
        patch("plugin.draw.bridge.execute_dispatch", side_effect=_move_wrong_slide),
        pytest.raises(PageExchangeRollbackError, match="partially reordered"),
    ):
        bridge.move_slide(0, 1)
    assert ctrl.page is orig_active

    # DiaMode route: PageExchangeRollbackError must propagate instead of falling back, and view restores.
    pages2 = _named_deck("A", "B", "C", "D")
    orig_active2 = pages2.pages[3]
    ctrl2 = _WrongMoveController(orig_active2, "com.sun.star.comp.sd.SdUnoDrawView")
    bridge2 = DrawBridge(_ImpressWrongMoveDoc(pages2, ctrl2), ctx=object())

    def _move_wrong_in_diamode(_ctx: Any, controller: _WrongMoveController, cmd: str, _args: tuple[Any, ...] = ()) -> None:
        if cmd == ".uno:DiaMode":
            controller.impl = slide_view_impl
        elif cmd == ".uno:NormalMultiPaneGUI":
            controller.impl = "com.sun.star.comp.sd.SdUnoDrawView"
        elif controller.impl == slide_view_impl and cmd == ".uno:MovePageDown":
            pages2.pages.insert(2, pages2.pages.pop(1))

    with (
        patch("plugin.draw.bridge.query_dispatch_state", return_value=SimpleNamespace(IsEnabled=False)),
        patch("plugin.draw.bridge.execute_dispatch", side_effect=_move_wrong_in_diamode),
        pytest.raises(PageExchangeRollbackError, match="partially reordered"),
    ):
        bridge2.move_slide(0, 1)
    assert ctrl2.impl == "com.sun.star.comp.sd.SdUnoDrawView"
    assert ctrl2.page is orig_active2


def test_move_slide_native_groups_undo_and_front_insert_locks_undo() -> None:
    """Native multi-step move enters one undo context; front insert locks undo so Move slides is not recorded."""
    pages = _named_deck("A", "B", "C", "D")

    class _SubCtrl:
        def getImplementationName(self) -> str:
            return "com.sun.star.comp.sd.SdUnoSlideView"

    class _FakeUndoManager:
        def __init__(self) -> None:
            self.locked = 0
            self.open_contexts: list[tuple[str, int]] = []
            self.stack: list[str] = []

        def isLocked(self) -> bool:
            return self.locked > 0

        def lock(self) -> None:
            self.locked += 1

        def unlock(self) -> None:
            self.locked -= 1

        def getAllUndoActionTitles(self) -> tuple[str, ...]:
            return tuple(reversed(self.stack))

        def enterUndoContext(self, title: str) -> None:
            self.open_contexts.append((title, 0))

        def leaveUndoContext(self) -> None:
            title, count = self.open_contexts.pop()
            if count > 0:
                self.stack.append(title)

        def record_move(self) -> None:
            if self.locked > 0:
                return
            if self.open_contexts:
                title, count = self.open_contexts[-1]
                self.open_contexts[-1] = (title, count + 1)
            else:
                self.stack.append("Move slides")

    class _SorterController(_ViewController):
        def getFrame(self) -> object:
            return object()

        def getPropertyValue(self, name: str) -> Any:
            if name == "SubController":
                return _SubCtrl()
            raise AttributeError(name)

    class _UndoDoc(_ViewDoc):
        def __init__(self, p: _MovePages, c: _SorterController, um: _FakeUndoManager) -> None:
            super().__init__(p, c)
            self._um = um

        def getUndoManager(self) -> _FakeUndoManager:
            return self._um

    um = _FakeUndoManager()
    ctrl = _SorterController(pages.pages[0])
    doc = _UndoDoc(pages, ctrl, um)

    def _fake_dispatch(_ctx: Any, controller: _SorterController, cmd: str, _args: tuple[Any, ...] = ()) -> None:
        idx = pages.pages.index(controller.page)
        if cmd == ".uno:MovePageFirst":
            pages.pages.insert(0, pages.pages.pop(idx))
            um.record_move()
        elif cmd == ".uno:MovePageDown" and idx < len(pages.pages) - 1:
            pages.pages.insert(idx + 1, pages.pages.pop(idx))
            um.record_move()

    bridge = DrawBridge(doc, ctx=object())
    with (
        patch("plugin.draw.bridge.query_dispatch_state", return_value=SimpleNamespace(IsEnabled=False)),
        patch("plugin.draw.bridge.execute_dispatch", side_effect=_fake_dispatch),
    ):
        assert bridge.move_slide(0, 2) is True
    assert um.stack == ["Move slide"]
    assert um.open_contexts == []

    um.stack.clear()
    with (
        patch("plugin.draw.bridge.query_dispatch_state", return_value=SimpleNamespace(IsEnabled=False)),
        patch("plugin.draw.bridge.execute_dispatch", side_effect=_fake_dispatch),
    ):
        _page, landed = bridge.create_slide(0, switch=False)
    assert landed == 0
    assert um.stack == []
    assert um.locked == 0


def test_user_edits_text_skips_dispatches_and_uses_fallback() -> None:
    pages = _named_deck("A", "B", "C")

    class _EditingController(_ViewController):
        def getFrame(self) -> object:
            return object()

        def getSelection(self) -> object:
            return object()

        def select(self, _selection: object) -> None:
            pass

    ctrl = _EditingController(pages.pages[0])
    doc = _ViewDoc(pages, ctrl)
    bridge = DrawBridge(doc, ctx=object())

    with (
        patch(
            "plugin.draw.bridge.query_dispatch_state",
            return_value=SimpleNamespace(IsEnabled=True),
        ) as query_mock,
        patch("plugin.draw.bridge.execute_dispatch") as dispatch_mock,
        patch.object(ctrl, "setCurrentPage", wraps=ctrl.setCurrentPage) as set_page_mock,
    ):
        assert bridge.user_edits_text() is True
        assert bridge.insert_slide_with_undo(1, None) is None
        assert bridge.insert_slide_with_undo(0, None) is None
        assert bridge.duplicate_slide_with_undo(0) is None
        assert bridge.assign_layout_with_undo(pages.pages[1], 1, 1) is False
        dispatch_mock.assert_not_called()

        # move_slide between other slides skips .uno:MovePage* and runs via the fallback exchange.
        assert bridge.move_slide(1, 2) is True
        assert [p.Name for p in pages.pages] == ["A", "C", "B"]

        # On the shown slide, .uno:AssignLayout still runs so page.Layout cannot delete an open placeholder.
        def _apply_layout(_ctx: Any, _controller: Any, cmd: str, _args: tuple[Any, ...] = ()) -> None:
            if cmd == ".uno:AssignLayout":
                pages.pages[0].Layout = 1

        dispatch_mock.side_effect = _apply_layout
        assert bridge.assign_layout_with_undo(pages.pages[0], 0, 1) is True
        dispatch_mock.assert_called_once()
        assert dispatch_mock.call_args.args[2] == ".uno:AssignLayout"

        # create_slide(0) while another slide is shown skips .uno:MovePage* and runs via fallback.
        dispatch_mock.reset_mock()
        ctrl.page = pages.pages[1]
        new_page, landed = bridge.create_slide(0, switch=False)
        assert landed == 0
        assert new_page is pages.pages[0]
        assert [p.Name for p in pages.pages] == ["", "A", "C", "B"]
        assert ctrl.getCurrentPage() is pages.pages[2]
        dispatch_mock.assert_not_called()
        set_page_mock.assert_not_called()

    assert all(call.args[2] == ".uno:ChangeCaseToUpper" for call in query_mock.call_args_list)


def test_user_edits_text_refuses_unsafe_exchanges() -> None:
    from plugin.framework.errors import ToolExecutionError

    class _EditingController(_ViewController):
        def getFrame(self) -> object:
            return object()

        def getSelection(self) -> object:
            return object()

        def select(self, _selection: object) -> None:
            pass

    def _run_case(pages: _MovePages, shown: Any, action: Any, expected_names: list[str]) -> None:
        ctrl = _EditingController(shown)
        bridge = DrawBridge(_ViewDoc(pages, ctrl), ctx=object())
        with (
            patch(
                "plugin.draw.bridge.query_dispatch_state",
                return_value=SimpleNamespace(IsEnabled=True),
            ),
            patch("plugin.draw.bridge.execute_dispatch") as dispatch_mock,
            pytest.raises(ToolExecutionError) as exc_info,
        ):
            action(bridge)
        assert exc_info.value.code == "USER_IS_TYPING"
        assert [p.Name for p in pages.pages] == expected_names
        dispatch_mock.assert_not_called()

    # Shown slide inside move range (both directions) or front insert.
    deck = _named_deck("A", "B", "C")
    _run_case(deck, deck.pages[0], lambda b: b.move_slide(0, 2), ["A", "B", "C"])
    _run_case(deck, deck.pages[0], lambda b: b.move_slide(2, 0), ["A", "B", "C"])
    _run_case(deck, deck.pages[0], lambda b: b.create_slide(0, switch=False), ["A", "B", "C"])

    # Controller page matches no slide (for example Notes view).
    notes_page = _MovePage("Notes", [])
    _run_case(deck, notes_page, lambda b: b.move_slide(1, 2), ["A", "B", "C"])
    _run_case(deck, notes_page, lambda b: b.create_slide(0, switch=False), ["A", "B", "C"])

    # Animation or custom background inside the exchanged range reports USER_IS_TYPING.
    p_anim = _RichMovePage("Anim", [_MoveShape("a")], anim_root=_FakeAnimContainer([_FakeAnimContainer([object()])]))
    anim_pages = _RichMovePages([_RichMovePage("A", [_MoveShape("a0")]), _RichMovePage("B", [_MoveShape("b")]), p_anim])
    _run_case(anim_pages, anim_pages.pages[0], lambda b: b.move_slide(1, 2), ["A", "B", "Anim"])

    bg = MagicMock()
    bg.getPropertyValue.return_value = "SOLID"
    bg_pages = _RichMovePages([_RichMovePage("BG", [_MoveShape("bg")], props={"Background": bg}), _RichMovePage("B", [_MoveShape("b")])])
    _run_case(bg_pages, bg_pages.pages[1], lambda b: b.create_slide(0, switch=False), ["BG", "B"])


def test_user_edits_text_false_without_selection() -> None:
    pages = _named_deck("A", "B")

    class _NoSelectionController(_ViewController):
        def getFrame(self) -> object:
            return object()

        def getSelection(self) -> None:
            return None

    doc = _ViewDoc(pages, _NoSelectionController(pages.pages[0]))
    bridge = DrawBridge(doc, ctx=object())

    with patch(
        "plugin.draw.bridge.query_dispatch_state",
        return_value=SimpleNamespace(IsEnabled=True),
    ) as query_mock:
        assert bridge.user_edits_text() is False

    query_mock.assert_called_once()
    assert query_mock.call_args.args[2] == ".uno:ChangeCaseToUpper"


def test_move_shapes_primes_position_and_size_before_remove() -> None:
    class _CreateSquashShape:
        """Emulates SvxShape::Create applying maPosition/maSize on the first add."""

        def __init__(
            self,
            shape_type: str,
            pos: tuple[int, int],
            size: tuple[int, int],
            *,
            get_pos_offset: tuple[int, int] = (0, 0),
        ) -> None:
            self._type = shape_type
            self._pos = pos
            self._size = size
            # SvxCustomShape::getPosition returns unmirrored top-left while setPosition moves GetLogicRect.
            self._get_pos_offset = get_pos_offset
            # Unprimed wrappers start with SvxShape defaults (0,0) and (100,100).
            self._ma_pos = (0, 0)
            self._ma_size = (100, 100)
            self._created = False

        def getShapeType(self) -> str:
            return self._type

        def getPosition(self) -> SimpleNamespace:
            return SimpleNamespace(X=self._pos[0] + self._get_pos_offset[0], Y=self._pos[1] + self._get_pos_offset[1])

        def setPosition(self, pos: Any) -> None:
            self._pos = (pos.X, pos.Y)
            self._ma_pos = (pos.X, pos.Y)

        def getSize(self) -> tuple[int, int]:
            return self._size

        def setSize(self, size: tuple[int, int]) -> None:
            self._size = size
            self._ma_size = size

        def on_add(self) -> None:
            if not self._created:
                self._created = True
                self._pos = self._ma_pos
                self._size = self._ma_size

    class _CreatePage:
        def __init__(self, shapes: list[_CreateSquashShape], *, fail_on: _CreateSquashShape | None = None) -> None:
            self.shapes = list(shapes)
            self._fail_on = fail_on

        def getCount(self) -> int:
            return len(self.shapes)

        def getByIndex(self, i: int) -> _CreateSquashShape:
            return self.shapes[i]

        def remove(self, shape: _CreateSquashShape) -> None:
            self.shapes.remove(shape)

        def add(self, shape: _CreateSquashShape) -> None:
            if shape is self._fail_on:
                raise RuntimeError("dest rejected shape")
            shape.on_add()
            self.shapes.append(shape)

    line = _CreateSquashShape("com.sun.star.drawing.LineShape", (1000, 1000), (5000, 2500))
    tbl = _CreateSquashShape("com.sun.star.drawing.TableShape", (1000, 2000), (15000, 9000))
    measure = _CreateSquashShape("com.sun.star.drawing.MeasureShape", (14029, 12042), (5258, 2362))
    flipped = _CreateSquashShape(
        "com.sun.star.drawing.CustomShape",
        (3000, 6000),
        (4000, 2000),
        get_pos_offset=(-4000, -2000),
    )
    src = _CreatePage([line, tbl, measure, flipped])
    dest = _CreatePage([])
    doc = MagicMock()
    doc.getDrawPages.return_value = SimpleNamespace(getCount=lambda: 2, getByIndex=lambda i: [src, dest][i])
    bridge = DrawBridge(doc)

    bridge._move_shapes([line, tbl, measure, flipped], src, dest)
    assert (line._pos, line._size) == ((1000, 1000), (5000, 2500))
    assert (tbl._pos, tbl._size) == ((1000, 2000), (15000, 9000))
    assert (measure._pos, measure._size) == ((14029, 12042), (5258, 2362))
    assert (flipped._pos, flipped._size) == ((3000, 6000), (4000, 2000))
    assert flipped._ma_pos == (3000, 6000)

    # Rollback also keeps geometry intact when a later add fails.
    line2 = _CreateSquashShape("com.sun.star.drawing.LineShape", (1000, 1000), (5000, 2500))
    tbl2 = _CreateSquashShape("com.sun.star.drawing.TableShape", (1000, 2000), (15000, 9000))
    fail_shape = _CreateSquashShape("com.sun.star.drawing.PolyLineShape", (11000, 6000), (6000, 3500))
    src2 = _CreatePage([line2, tbl2, fail_shape])
    bad_dest = _CreatePage([], fail_on=fail_shape)
    with pytest.raises(RuntimeError, match="dest rejected shape"):
        bridge._move_shapes([line2, tbl2, fail_shape], src2, bad_dest)
    assert src2.shapes == [fail_shape, line2, tbl2]
    assert (line2._pos, line2._size) == ((1000, 1000), (5000, 2500))
    assert (tbl2._pos, tbl2._size) == ((1000, 2000), (15000, 9000))
    assert (fail_shape._pos, fail_shape._size) == ((11000, 6000), (6000, 3500))


def test_snapshot_shapes_skips_annotation_pins_and_fallback_move_records_one_undo_step() -> None:
    pin = SimpleNamespace(getShapeType=lambda: "com.sun.star.drawing.AnnotationShape")
    box = _MoveShape("box")
    p0 = _MovePage("First", [box, pin])  # type: ignore[list-item]
    p1 = _MovePage("Second", [_MoveShape("other")])
    pages = _MovePages([p0, p1])

    class _RecordingUM:
        def __init__(self, *, locked: bool = False) -> None:
            self._locked = locked
            self.locks = 0
            self.actions: list[Any] = []

        def isLocked(self) -> bool:
            return self._locked or self.locks > 0

        def lock(self) -> None:
            self.locks += 1

        def unlock(self) -> None:
            self.locks -= 1

        def addUndoAction(self, action: Any) -> None:
            self.actions.append(action)

        def getParent(self) -> None:
            return None

    class _UndoMoveDoc(_MoveDoc):
        def __init__(self, pages_obj: _MovePages, um: _RecordingUM) -> None:
            super().__init__(pages_obj)
            self._um = um

        def getUndoManager(self) -> _RecordingUM:
            return self._um

    um = _RecordingUM()
    doc = _UndoMoveDoc(pages, um)
    bridge = DrawBridge(doc)
    assert bridge._snapshot_shapes(p0) == [box]

    assert bridge.move_slide(0, 1) is True
    assert bridge.last_move_undo_recorded is True
    assert [p.Name for p in pages.pages] == ["Second", "First"]
    assert len(um.actions) == 1
    assert um.locks == 0

    um.actions[0].undo()
    assert [p.Name for p in pages.pages] == ["First", "Second"]
    um.actions[0].redo()
    assert [p.Name for p in pages.pages] == ["Second", "First"]

    # Inserting a page changes the slide count; undo must skip instead of shifting the wrong slides.
    pages.pages.insert(0, _MovePage("Inserted", [_MoveShape("extra")]))
    um.actions[0].undo()
    assert [p.Name for p in pages.pages] == ["Inserted", "Second", "First"]

    locked_um = _RecordingUM(locked=True)
    locked_bridge = DrawBridge(_UndoMoveDoc(pages, locked_um))
    assert locked_bridge.move_slide(1, 0) is True
    assert locked_bridge.last_move_undo_recorded is False
    assert locked_um.actions == []


def _sorter_delete_doc(
    names: tuple[str, ...],
    *,
    current_idx: int,
    impl: str = "com.sun.star.comp.sd.SdUnoSlideView",
    remove_error: Exception | None = None,
) -> tuple[Any, Any, Any, list[tuple[str, str]]]:
    events: list[tuple[str, str]] = []
    pages_list = [_MovePage(name, []) for name in names]

    class _RecordingPages:
        def getCount(self) -> int:
            return len(pages_list)

        def getByIndex(self, index: int) -> _MovePage:
            return pages_list[index]

        def remove(self, page: _MovePage) -> None:
            if remove_error is not None:
                events.append(("remove_error", page.Name))
                raise remove_error
            events.append(("remove", page.Name))
            pages_list.remove(page)

    class _SubCtrl:
        def getImplementationName(self) -> str:
            return impl

    class _Ctrl:
        def __init__(self, page: _MovePage) -> None:
            self.page = page

        def getPropertyValue(self, name: str) -> Any:
            if name == "SubController":
                return _SubCtrl()
            raise AttributeError(name)

        def getCurrentPage(self) -> _MovePage:
            return self.page

        def setCurrentPage(self, page: _MovePage) -> None:
            events.append(("set_current", page.Name))
            self.page = page

    pages = _RecordingPages()
    ctrl = _Ctrl(pages_list[current_idx])

    class _Doc:
        def getDrawPages(self) -> _RecordingPages:
            return pages

        def getCurrentController(self) -> _Ctrl:
            return ctrl

    return _Doc(), pages, ctrl, events


def test_delete_slide_in_sorter_moves_off_last_slide_and_selects_new_last() -> None:
    doc, pages, ctrl, events = _sorter_delete_doc(("A", "B", "C"), current_idx=2)
    DrawBridge(doc).delete_slide(2)
    assert [pages.getByIndex(i).Name for i in range(pages.getCount())] == ["A", "B"]
    assert events == [("set_current", "A"), ("remove", "C"), ("set_current", "B")]
    assert ctrl.page.Name == "B"


def test_delete_slide_in_sorter_two_slides_leaves_first_current() -> None:
    doc, pages, ctrl, events = _sorter_delete_doc(("A", "B"), current_idx=1)
    DrawBridge(doc).delete_slide(1)
    assert [pages.getByIndex(i).Name for i in range(pages.getCount())] == ["A"]
    assert events == [("set_current", "A"), ("remove", "B")]
    assert ctrl.page.Name == "A"


def test_delete_slide_in_sorter_earlier_slide_restores_last_slide() -> None:
    doc, pages, ctrl, events = _sorter_delete_doc(("A", "B", "C"), current_idx=2)
    DrawBridge(doc).delete_slide(0)
    assert [pages.getByIndex(i).Name for i in range(pages.getCount())] == ["B", "C"]
    assert events == [("set_current", "A"), ("remove", "A"), ("set_current", "C")]
    assert ctrl.page.Name == "C"


def test_delete_slide_in_sorter_non_last_current_skips_switch() -> None:
    doc, pages, ctrl, events = _sorter_delete_doc(("A", "B", "C"), current_idx=1)
    DrawBridge(doc).delete_slide(2)
    assert [pages.getByIndex(i).Name for i in range(pages.getCount())] == ["A", "B"]
    assert events == [("remove", "C")]
    assert ctrl.page.Name == "B"


def test_delete_slide_in_normal_view_skips_switch() -> None:
    doc, pages, ctrl, events = _sorter_delete_doc(
        ("A", "B", "C"), current_idx=2, impl="com.sun.star.comp.sd.SdUnoDrawView"
    )
    DrawBridge(doc).delete_slide(2)
    assert [pages.getByIndex(i).Name for i in range(pages.getCount())] == ["A", "B"]
    assert events == [("remove", "C")]
    assert ctrl.page.Name == "C"


def test_delete_slide_in_sorter_restores_last_slide_on_remove_error() -> None:
    doc, _pages, ctrl, events = _sorter_delete_doc(
        ("A", "B", "C"), current_idx=2, remove_error=RuntimeError("boom")
    )
    with pytest.raises(RuntimeError, match="boom"):
        DrawBridge(doc).delete_slide(2)
    assert events == [("set_current", "A"), ("remove_error", "C"), ("set_current", "C")]
    assert ctrl.page.Name == "C"


def test_delete_slide_in_sorter_skips_restore_on_disposal() -> None:
    class _DisposedException(Exception):
        pass

    doc, _pages, ctrl, events = _sorter_delete_doc(
        ("A", "B", "C"), current_idx=2, remove_error=_DisposedException("disposed")
    )
    with (
        patch("plugin.draw.bridge.is_disposal", return_value=True),
        pytest.raises(_DisposedException, match="disposed"),
    ):
        DrawBridge(doc).delete_slide(2)
    assert events == [("set_current", "A"), ("remove_error", "C")]
    assert ctrl.page.Name == "A"
