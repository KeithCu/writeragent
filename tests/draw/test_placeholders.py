# WriterAgent — unit tests for Impress placeholder role matching
# SPDX-License-Identifier: GPL-3.0-or-later

from types import SimpleNamespace
from unittest.mock import patch

from plugin.draw.placeholders import (
    GetPlaceholderText,
    SetPlaceholderText,
    find_placeholder,
    slide_title,
    _list_placeholders,
    _role_from_label,
    _role_miss_error_kwargs,
    _scan_shapes,
)
import pytest
from plugin.tests.testing_utils import DisposedException


class _FakeShape:
    def __init__(self, shape_type=None, name="", text=""):
        self._shape_type = shape_type or ""
        self.Name = name
        self._text = text

    def getShapeType(self):
        return self._shape_type

    def getString(self):
        return self._text


class _FakePage:
    def __init__(self, shapes):
        self._shapes = shapes

    def getCount(self):
        return len(self._shapes)

    def getByIndex(self, index):
        return self._shapes[index]


def test_role_from_label_priority_title_not_body():
    assert _role_from_label("TitleTextShape") == "title"
    assert _role_from_label("com.sun.star.presentation.TitleTextShape") == "title"
    assert _role_from_label("OutlinerShape") == "body"
    assert _role_from_label("OutlineShape") == "body"
    assert _role_from_label("SubTitleShape") == "subtitle"
    assert _role_from_label("SubtitleShape") == "subtitle"
    assert _role_from_label("TextShape") is None


@pytest.mark.parametrize(
    "shape_type, text, shape_type_2, text_2, expected, expected_2",
    [
        # 'text' is a substring of 'titletextshape'; a substring match would return the title as body.
        pytest.param("TitleTextShape", "Title", "OutlinerShape", "Body", 0, 1, id="test_body_does_not_match_title_text_shape"),
        pytest.param("OutlinerShape", "Body", "TitleTextShape", "Title", 1, 0, id="test_role_match_independent_of_shape_order"),
    ],
)
def test_body_does_not_match_title_text_shape(shape_type, text, shape_type_2, text_2, expected, expected_2):
    page = _FakePage(
        [
            _FakeShape(shape_type=shape_type, text=text),
            _FakeShape(shape_type=shape_type_2, text=text_2),
        ]
    )
    _unused_shape, title_idx = find_placeholder(page, "title")
    _unused_body, body_idx = find_placeholder(page, "body")
    assert title_idx == expected
    assert body_idx == expected_2

def test_subtitle_not_classified_as_title():
    """'title' is a substring of 'subtitle'; SubTitle must win."""
    page = _FakePage(
        [
            _FakeShape(shape_type="SubTitleShape", text="Sub"),
            _FakeShape(shape_type="TitleTextShape", text="Title"),
        ]
    )
    _unused_sub, sub_idx = find_placeholder(page, "subtitle")
    _unused_title, title_idx = find_placeholder(page, "title")
    assert sub_idx == 0
    assert title_idx == 1
    assert _list_placeholders(_scan_shapes(page))[0]["role"] == "subtitle"


def test_body_on_title_only_slide_is_not_the_title():
    page = _FakePage([_FakeShape(shape_type="TitleTextShape", text="Only title")])
    assert find_placeholder(page, "body") == (None, None)


def test_list_placeholders_roles_from_class_map():
    page = _FakePage(
        [
            _FakeShape(shape_type="TitleTextShape", text="T"),
            _FakeShape(shape_type="OutlinerShape", text="B"),
        ]
    )
    listed = _list_placeholders(_scan_shapes(page))
    assert [entry.get("role") for entry in listed] == ["title", "body"]


def test_role_from_shape_type_when_class_name_is_missing():
    """Impress layout placeholders expose ShapeType, not ClassName."""

    class _Typed:
        def __init__(self, shape_type: str, text: str) -> None:
            self._type = shape_type
            self._text = text

        def getShapeType(self) -> str:
            return self._type

        def getString(self) -> str:
            return self._text

    page = _FakePage(
        [
            _Typed("com.sun.star.presentation.TitleTextShape", "T"),
            _Typed("com.sun.star.presentation.OutlinerShape", "B"),
        ]
    )
    assert find_placeholder(page, "title")[1] == 0
    assert find_placeholder(page, "body")[1] == 1
    listed = _list_placeholders(_scan_shapes(page))
    assert [entry.get("role") for entry in listed] == ["title", "body"]
    assert "TitleTextShape" in listed[0]["class"]


def test_untagged_text_shapes_are_not_positional_roles():
    page = _FakePage(
        [
            _FakeShape(text="first"),
            _FakeShape(text="second"),
        ]
    )
    assert find_placeholder(page, "title") == (None, None)
    assert find_placeholder(page, "body") == (None, None)
    listed = _list_placeholders(_scan_shapes(page))
    assert "role" not in listed[0]
    assert "role" not in listed[1]


def test_role_miss_empty_available_is_actionable():
    """C1: available=[] includes hint + suggest_layout so the model can recover."""
    extra = _role_miss_error_kwargs(_scan_shapes(_FakePage([])))
    assert extra["available"] == []
    assert extra["suggest_layout"] == "text"
    assert extra["shape_text_count"] == 0
    assert "hint" in extra
    assert "slide_set_layout" not in extra["hint"]
    assert "fallback_indices" not in extra


def test_role_miss_nonempty_available_stays_simple():
    page = _FakePage([_FakeShape(shape_type="TitleTextShape", text="T")])
    extra = _role_miss_error_kwargs(_scan_shapes(page))
    assert extra["available"]
    assert "suggest_layout" not in extra
    assert "hint" not in extra


def test_role_miss_fallback_indices_for_class_only_shapes():
    """C1 read-only hint when shapes exist but lack getString (not in available)."""

    class _ClassOnly:
        def __init__(self):
            self.Name = "Title"

        def getShapeType(self):
            return "TitleTextShape"

    extra = _role_miss_error_kwargs(_scan_shapes(_FakePage([_ClassOnly()])))
    assert extra["available"] == []
    assert extra["suggest_layout"] == "text"
    assert extra["shape_text_count"] == 0
    assert extra["fallback_indices"] == [{"index": 0, "class": "TitleTextShape", "name": "Title"}]


def test_get_placeholder_text_by_role_returns_index():
    page = _FakePage([
        _FakeShape(shape_type="TitleTextShape", text="Title"),
        _FakeShape(shape_type="OutlinerShape", text="Body")
    ])

    with patch("plugin.draw.placeholders.DrawBridge") as bridge_cls:
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        res = GetPlaceholderText().execute(SimpleNamespace(doc=object(), active_page_index=None), role="body")

    assert res["status"] == "ok"
    assert res["role"] == "body"
    assert res["index"] == 1

    # We should also be able to pass that index to SetPlaceholderText directly
    class _MockShapeWithSetString(_FakeShape):
        def setString(self, text):
            self._text = text

    page2 = _FakePage([
        _MockShapeWithSetString(shape_type="TitleTextShape", text="Title"),
        _MockShapeWithSetString(shape_type="OutlinerShape", text="Body")
    ])
    with patch("plugin.draw.placeholders.DrawBridge") as bridge_cls:
        bridge_cls.return_value.resolve_page.return_value = (page2, 0)
        res2 = SetPlaceholderText().execute(SimpleNamespace(doc=object(), active_page_index=None), text="New Body", index=res["index"])

    assert res2["status"] == "ok"
    assert page2.getByIndex(1).getString() == "New Body"


def test_set_placeholder_text_empty_role_miss_payload():
    page = _FakePage([])
    with patch("plugin.draw.placeholders.DrawBridge") as bridge_cls:
        bridge_cls.return_value.resolve_page.return_value = (page, 2)
        err = SetPlaceholderText().execute(SimpleNamespace(doc=object(), active_page_index=None), text="x", role="title", page=2)
    assert err["status"] == "error"
    details = err["details"]
    assert details["available"] == []
    assert details["suggest_layout"] == "text"
    assert details["shape_text_count"] == 0
    assert "Placeholder 'title' not found on this slide." == err["message"]
    assert err["suggested_call"] == {
        "tool": "delegate_to_subagent",
        "arguments": {"domain": "slide_layouts", "task": "set layout 'text' on page 2"},
    }


def test_set_placeholder_text_nonempty_role_miss_has_no_suggested_call():
    page = _FakePage([_FakeShape(shape_type="TitleTextShape", text="T")])
    with patch("plugin.draw.placeholders.DrawBridge") as bridge_cls:
        bridge_cls.return_value.resolve_page.return_value = (page, 1)
        err = SetPlaceholderText().execute(SimpleNamespace(doc=object(), active_page_index=None), text="x", role="body", page=1)
    assert err["status"] == "error"
    assert err["details"]["available"]
    assert "suggested_call" not in err


def test_name_only_match():
    page = _FakePage([_FakeShape(name="MyTitle", text="T")])
    shape, idx = find_placeholder(page, "title")
    assert idx == 0
    assert shape is not None


def test_class_on_later_shape_beats_name_on_earlier():
    page = _FakePage([
        _FakeShape(name="TitleBox", text="Named Title"),
        _FakeShape(shape_type="TitleTextShape", text="Real Title"),
    ])
    shape, idx = find_placeholder(page, "title")
    assert idx == 1


def test_get_placeholder_miss_has_available_no_details():
    page = _FakePage([_FakeShape(shape_type="TitleTextShape", text="T")])
    with patch("plugin.draw.placeholders.DrawBridge") as bridge_cls:
        bridge_cls.return_value.resolve_page.return_value = (page, 0)
        res = GetPlaceholderText().execute(SimpleNamespace(doc=object(), active_page_index=None), role="body")
    assert res["status"] == "error"
    assert "available" in res["details"]
    assert "hint" not in res["details"]


def test_shape_type_exact_map_title_not_body_and_plain_text_has_no_role():
    class _Typed(_FakeShape):
        def __init__(self, shape_type, text):
            super().__init__(text=text)
            self._shape_type = shape_type

        def getShapeType(self):
            return self._shape_type

    page = _FakePage([
        _Typed("com.sun.star.presentation.TitleTextShape", "T"),
        _Typed("com.sun.star.drawing.TextShape", "plain"),
    ])
    assert find_placeholder(page, "title")[1] == 0
    assert find_placeholder(page, "body") == (None, None)
    listed = _list_placeholders(_scan_shapes(page))
    assert listed[0]["class"] == "TitleTextShape"
    assert "role" not in listed[1]


def test_scan_skips_shape_whose_property_raises():
    class _BadName:
        @property
        def Name(self):
            raise RuntimeError("boom")

        def getString(self):
            return "bad"

    page = _FakePage([_BadName(), _FakeShape(shape_type="TitleTextShape", text="T")])
    listed = _list_placeholders(_scan_shapes(page))
    # The bad Name only loses the name; the shape is still listed, next to the good one.
    assert [entry["text"] for entry in listed] == ["bad", "T"]
    assert listed[1]["role"] == "title"


def test_scan_skips_shape_whose_get_string_raises():
    class _BadText(_FakeShape):
        def getString(self):
            raise RuntimeError("boom")

    page = _FakePage([_BadText(shape_type="TitleTextShape"), _FakeShape(shape_type="OutlinerShape", text="B")])
    assert [entry["role"] for entry in _list_placeholders(_scan_shapes(page))] == ["body"]


def test_scan_re_raises_disposal_from_shape_property():
    class _Disposed:
        @property
        def Name(self):
            raise DisposedException("gone")

        def getString(self):
            return ""

    page = _FakePage([_Disposed()])
    from plugin.framework.errors import DocumentDisposedError

    with pytest.raises(DocumentDisposedError):
        _list_placeholders(_scan_shapes(page))


def test_get_and_set_role_miss_payloads_match_on_empty_page():
    ctx = SimpleNamespace(doc=object(), active_page_index=0)
    with patch("plugin.draw.placeholders.DrawBridge") as bridge_cls:
        bridge_cls.return_value.resolve_page.return_value = (_FakePage([]), 0)
        got = GetPlaceholderText().execute(ctx, role="title")
        want = SetPlaceholderText().execute(ctx, text="x", role="title")
    assert got["message"] == want["message"]
    assert got["details"] == want["details"]
    assert got["details"]["suggest_layout"] == "text"
    assert "suggested_call" not in got
    assert want["suggested_call"] == {
        "tool": "delegate_to_subagent",
        "arguments": {"domain": "slide_layouts", "task": "set layout 'text' on page 0"},
    }


def test_slide_title_reads_text_handles_missing_and_reraises_disposal():
    from plugin.framework.errors import DocumentDisposedError

    assert slide_title(_FakePage([_FakeShape(shape_type="TitleTextShape", text="Deck Title")])) == "Deck Title"
    assert slide_title(_FakePage([])) == ""

    class _NoGetString:
        def getShapeType(self):
            return "TitleTextShape"

    assert slide_title(_FakePage([_NoGetString()])) == ""

    class _DisposedText:
        def getShapeType(self):
            return "TitleTextShape"

        def getString(self):
            raise DisposedException("gone")

    with pytest.raises(DocumentDisposedError):
        slide_title(_FakePage([_DisposedText()]))

    class _ExplodingText:
        def getShapeType(self):
            return "TitleTextShape"

        def getString(self):
            raise RuntimeError("read failed")

    assert slide_title(_FakePage([_ExplodingText()])) == ""


def test_get_placeholder_text_returns_error_on_get_string_failure():
    from plugin.framework.errors import DocumentDisposedError

    class _FailingText(_FakeShape):
        def getString(self):
            raise RuntimeError("boom")

    class _DisposedText(_FakeShape):
        def getString(self):
            raise DisposedException("gone")

    ctx = SimpleNamespace(doc=object(), active_page_index=0)
    with patch("plugin.draw.placeholders.DrawBridge") as bridge_cls:
        bridge_cls.return_value.resolve_page.return_value = (_FakePage([_FailingText(shape_type="TitleTextShape")]), 0)
        res = GetPlaceholderText().execute(ctx, role="title")
    assert res["status"] == "error"
    assert res["message"] == "Shape has no text."

    with patch("plugin.draw.placeholders.DrawBridge") as bridge_cls:
        bridge_cls.return_value.resolve_page.return_value = (_FakePage([_DisposedText(shape_type="TitleTextShape")]), 0)
        with pytest.raises(DocumentDisposedError):
            GetPlaceholderText().execute(ctx, role="title")
