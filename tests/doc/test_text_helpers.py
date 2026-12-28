import ast
import os
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from plugin.doc.text_helpers import (
    DeletionState,
    visible_portions,
    apply_chapter_number,
    chapter_number_from_para,
    clone_text_range,
    find_heading_by_chapter_number,
    get_document_directory,
    get_document_path,
    get_selection_text,
    get_string_without_tracked_deletions,
    normalize_linebreaks,
    textfield_service_name,
)
from plugin.framework.errors import DocumentDisposedError
from plugin.tests.testing_utils import DisposedException, FakeUnoEnum, mark_calc


class _LabelPara:
    def __init__(self, label=None, explode=False):
        self._label = label
        self._explode = explode

    def getPropertyValue(self, name):
        if self._explode:
            raise RuntimeError("property gone")
        if name == "ListLabelString":
            return self._label
        raise KeyError(name)


def test_chapter_number_from_para_normalizes_suffix_and_omits_empty():
    """Locked emit: rstrip('.') so Suffix='' and Suffix='.' share chapter_number:3.1."""
    assert chapter_number_from_para(_LabelPara("3.1")) == "3.1"
    assert chapter_number_from_para(_LabelPara("3.1.")) == "3.1"
    assert chapter_number_from_para(_LabelPara("1.")) == "1"
    assert chapter_number_from_para(_LabelPara("")) is None
    assert chapter_number_from_para(_LabelPara(None)) is None
    assert chapter_number_from_para(_LabelPara(".")) is None
    assert chapter_number_from_para(_LabelPara(explode=True)) is None


def test_apply_chapter_number_omits_key_when_off():
    on = {}
    apply_chapter_number(on, _LabelPara("1.2."))
    assert on == {"chapter_number": "1.2"}
    off = {}
    apply_chapter_number(off, _LabelPara(""))
    assert "chapter_number" not in off


def test_find_heading_by_chapter_number_exact_field_not_ordinal():
    tree = {
        "level": 0,
        "text": "root",
        "para_index": -1,
        "children": [
            {
                "level": 1,
                "text": "DOCUMENT 7",
                "para_index": 0,
                "children": [
                    {
                        "level": 2,
                        "text": "Geographical situation",
                        "para_index": 1,
                        "children": [],
                        "body_paragraphs": 0,
                        "chapter_number": "3.1",
                    },
                ],
                "body_paragraphs": 0,
                "chapter_number": "3",
            },
        ],
        "body_paragraphs": 0,
    }
    found = find_heading_by_chapter_number(tree, "3.1.")
    assert found is not None and found["text"] == "Geographical situation"
    assert find_heading_by_chapter_number(tree, "1.1") is None
    assert find_heading_by_chapter_number(tree, "7") is None
    assert find_heading_by_chapter_number(tree, "") is None


def test_clone_text_range_uses_range_own_xtext():
    """Must not clone through the body XText — that fails inside table cells."""
    own = MagicMock()
    cloned = MagicMock(name="cloned")
    own.createTextCursorByRange.return_value = cloned
    rng = MagicMock()
    rng.getText.return_value = own
    body = MagicMock()
    body.createTextCursorByRange.side_effect = RuntimeError(
        "End of content node doesn't have the proper start node"
    )
    assert clone_text_range(rng) is cloned
    own.createTextCursorByRange.assert_called_once_with(rng)
    body.createTextCursorByRange.assert_not_called()


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("hello\r\nworld", "hello\nworld"),
        ("hello\n\rworld", "hello\nworld"),
        ("hello\rworld", "hello\nworld"),
        ("Line 1\nLine 2", "Line 1\nLine 2"),
        ("A\r\nB\rC\n\rD\nE", "A\nB\nC\nD\nE"),
        ("\r\n\r\n", "\n\n"),
        ("\n\r\n\r", "\n\n"),
        ("\r\r", "\n\n"),
        ("", ""),
        (None, ""),
    ],
)
def test_normalize_linebreaks(raw, expected):
    assert normalize_linebreaks(raw) == expected


def test_get_document_path_repairs_legacy_file_url_and_rejects_non_file():
    def to_system_path(url):
        assert url.startswith("file://")
        return url[len("file://") :]

    with patch("plugin.doc.text_helpers.uno.fileUrlToSystemPath", side_effect=to_system_path):
        model = MagicMock()
        model.getURL.return_value = "file:/tmp/legacy.odt"
        assert get_document_path(model) == "/tmp/legacy.odt"

        model.getURL.return_value = "file:///tmp/ok.odt"
        assert get_document_path(model) == "/tmp/ok.odt"

        model.getURL.return_value = ""
        assert get_document_path(model) is None

        model.getURL.return_value = "private:factory/swriter"
        assert get_document_path(model) is None


def test_get_document_directory():
    with tempfile.TemporaryDirectory() as tmp:
        report = os.path.join(tmp, "report.odt")
        with open(report, "wb"):
            pass
        model = MagicMock()
        with patch("plugin.doc.text_helpers.get_document_path", return_value=report):
            assert get_document_directory(model) == tmp


class _Portion:
    def __init__(self, text="", portion_type="Text", redline_type=None, is_start=True):
        self._text = text
        self._portion_type = portion_type
        self._redline_type = redline_type
        self._is_start = is_start

    def getPropertyValue(self, name):
        if name == "TextPortionType":
            return self._portion_type
        if name == "RedlineType":
            return self._redline_type
        if name == "IsStart":
            return self._is_start
        if name == "IsCollapsed":
            return False
        raise Exception(name)

    def getString(self):
        return self._text


class _Paragraph:
    def __init__(self, portions, fallback_text="", contents=()):
        self._portions = portions
        self._fallback_text = fallback_text
        self._contents = contents

    def createEnumeration(self):
        return FakeUnoEnum(self._portions)

    def createContentEnumeration(self, _service):
        if callable(self._contents):
            return self._contents()
        return FakeUnoEnum(self._contents)

    def getString(self):
        return self._fallback_text


class _TextRange:
    def __init__(self, paragraphs, fallback_text=""):
        self._paragraphs = paragraphs
        self._fallback_text = fallback_text

    def createEnumeration(self):
        return FakeUnoEnum(self._paragraphs)

    def getString(self):
        return self._fallback_text


def test_get_string_without_tracked_deletions_skips_deleted_portions():
    text_range = _TextRange(
        [
            _Paragraph(
                [
                    _Portion("Keep "),
                    _Portion(portion_type="Redline", redline_type="Delete", is_start=True),
                    _Portion("remove me"),
                    _Portion(portion_type="Redline", redline_type="Delete", is_start=False),
                    _Portion("text"),
                ],
                fallback_text="Keep remove metext",
            ),
            _Paragraph([_Portion("Next line")], fallback_text="Next line"),
        ],
        fallback_text="Keep remove metext\nNext line",
    )

    assert get_string_without_tracked_deletions(text_range) == "Keep text\nNext line"


def test_get_string_without_tracked_deletions_leading_end_marker_keeps_text():
    para = _Paragraph(
        [
            _Portion(portion_type="Redline", redline_type="Delete", is_start=False),
            _Portion("Keep after"),
        ],
        fallback_text="Keep after",
    )
    assert get_string_without_tracked_deletions(para) == "Keep after"


class _ParagraphService(_Paragraph):
    def supportsService(self, name):
        return name == "com.sun.star.text.Paragraph"


def test_get_string_without_tracked_deletions_paragraph_no_mid_newline():
    """A paragraph's children are portions (e.g. a bold run), not paragraphs."""
    para = _Paragraph(
        [
            _Portion("Paragraph "),
            _Portion("with n"),
            _Portion("ormal and bold text"),
        ],
        fallback_text="Paragraph with normal and bold text",
    )

    got = get_string_without_tracked_deletions(para)
    assert got == "Paragraph with normal and bold text"
    assert "\n" not in got
    assert got == "".join(chunk for _unused, chunk in visible_portions(para))


def test_get_string_without_tracked_deletions_paragraph_service():
    para = _ParagraphService(
        [_Portion("Hello "), _Portion("bold")],
        fallback_text="Hello bold",
    )
    assert get_string_without_tracked_deletions(para) == "Hello bold"


class _Shape:
    def __init__(self, text: str = "alpha\nbeta"):
        self._text = text

    def supportsService(self, name: str) -> bool:
        return name == "com.sun.star.drawing.Shape"

    def getString(self) -> str:
        return self._text

    def createEnumeration(self):
        raise AssertionError("must not enumerate")


class _ShapeIntService(_Shape):
    def supportsService(self, name: str) -> int:
        return 1 if name == "com.sun.star.drawing.Shape" else 0


def test_get_string_without_tracked_deletions_draw_shape_uses_getstring():
    shape = _Shape("alpha\nbeta")
    assert get_string_without_tracked_deletions(shape) == "alpha\nbeta"

    shape_int = _ShapeIntService("gamma")
    assert get_string_without_tracked_deletions(shape_int) == "gamma"


def test_visible_portions_helper_continues_paint_aborts():
    """Paint stops on a bad portion (offset drift); the helper continues."""

    class _BoomEnum:
        def __init__(self, items):
            self._items = list(items)
            self._idx = 0

        def hasMoreElements(self):
            return self._idx < len(self._items)

        def nextElement(self):
            item = self._items[self._idx]
            self._idx += 1
            if item == "boom":
                raise RuntimeError("portion gone")
            return item

    class _BoomPara:
        def createEnumeration(self):
            return _BoomEnum(["boom", _Portion("later")])

    para = _BoomPara()
    assert list(visible_portions(para, abort_on_portion_error=True)) == []
    assert "".join(chunk for _unused, chunk in visible_portions(para)) == "later"


def test_visible_portions_truncated_out_when_cap_hit():
    para = _Paragraph([_Portion("a"), _Portion("b"), _Portion("c")])
    hit = []
    chunks = [chunk for _unused, chunk in visible_portions(para, limit=2, truncated_out=hit)]
    assert chunks == ["a", "b"]
    assert hit == [2]
    exhausted = []
    assert [c for _u, c in visible_portions(para, limit=3, truncated_out=exhausted)] == ["a", "b", "c"]
    assert exhausted == []


def test_visible_portions_shared_deletion_state_skips_middle_paragraph():
    p1 = _Paragraph([_Portion("keep "), _Portion(portion_type="Redline", redline_type="Delete", is_start=True), _Portion("del1")])
    p2 = _Paragraph([_Portion("middle deleted")])
    p3 = _Paragraph([_Portion("del3"), _Portion(portion_type="Redline", redline_type="Delete", is_start=False), _Portion(" after")])

    state = DeletionState()
    assert [c for _u, c in visible_portions(p1, state=state)] == ["keep "]
    assert [c for _u, c in visible_portions(p2, state=state)] == []
    assert [c for _u, c in visible_portions(p3, state=state)] == [" after"]

    # Without state, p2 has no markers and yields its text unchanged.
    assert [c for _u, c in visible_portions(p2)] == ["middle deleted"]


def test_text_helpers_import_does_not_load_calc_analyzer():
    """LibrePy-style import: text_helpers must not pull SheetAnalyzer / CalcBridge."""
    import subprocess
    import sys
    from pathlib import Path

    repo_root = str(Path(__file__).resolve().parents[2])
    code = (
        "import sys, types\n"
        "if 'pyuno' not in sys.modules:\n"
        "    _mod = types.ModuleType('pyuno')\n"
        "    _mod.getComponentContext = lambda: None\n"
        "    sys.modules['pyuno'] = _mod\n"
        "import plugin.doc.text_helpers\n"
        "assert 'plugin.calc.analyzer' not in sys.modules\n"
        "assert 'plugin.calc.bridge' not in sys.modules\n"
        "assert 'plugin.doc.document_helpers' not in sys.modules\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=repo_root,
        capture_output=True,
        text=True,
        env={**__import__("os").environ, "PYTHONPATH": repo_root},
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_get_document_length_is_the_visible_writer_text():
    """A body with no form field and no leading table is measured by one getString(), LF-normalised."""
    from plugin.doc import text_helpers

    para = MagicMock()
    para.supportsService.return_value = False
    body = MagicMock()
    body.createEnumeration.return_value = FakeUnoEnum([para])
    body.createTextCursor.return_value.getString.return_value = "ab\r\ncd\r\nef"
    model = MagicMock()
    model.getText.return_value = body
    model.getTextFields.return_value.createEnumeration.return_value = FakeUnoEnum([])
    model.getRedlines.return_value.hasElements.return_value = False
    with patch.object(text_helpers._doc_type, "get_document_type", return_value=text_helpers._doc_type.DocumentType.WRITER):
        # "ab\ncd\nef" is 8. A portion walk of this paragraph mock would be 0.
        assert text_helpers.get_document_length(model) == 8


def test_visible_body_range_rejects_table_offset_and_clamps_end():
    from plugin.doc.text_helpers import visible_body_range
    from plugin.framework.errors import ToolExecutionError

    table = _FakeTable({"A1": _TextRange([_Paragraph([_Portion("Cell")])])})
    port_start = MagicMock()
    portion = _Portion("After")
    portion.getStart = lambda: port_start  # type: ignore[attr-defined]
    para = _Paragraph([portion])
    para.getStart = lambda: "p_start"  # type: ignore[attr-defined]
    para.getEnd = lambda: "p_end"  # type: ignore[attr-defined]
    body = MagicMock()
    port_start.getText.return_value = body
    body.createEnumeration.side_effect = lambda: _TextRange([table, para]).createEnumeration()
    body.getEnd.return_value = "doc_end"
    model = MagicMock()
    model.getText.return_value = body

    with pytest.raises(ToolExecutionError, match="offsets 0 to 4") as exc_info:
        visible_body_range(model, 2, 7)
    assert exc_info.value.code == "INVALID_PARAM"

    assert visible_body_range(model, 10, 20) is None

    got = visible_body_range(model, 5, 10**6)
    assert got is not None
    assert got.start == 5
    assert got.end == 10
    assert got.text == "After"


def test_visible_body_range_early_walk_stop_ends_at_last_para():
    from plugin.doc.text_helpers import visible_body_range

    class _BoomEnum:
        def __init__(self, first):
            self._first = first
            self._n = 0

        def hasMoreElements(self):
            return self._n < 2

        def nextElement(self):
            self._n += 1
            if self._n == 1:
                return self._first
            raise RuntimeError("enum broke")

    port_start = MagicMock()
    portion = _Portion("Keep")
    portion.getStart = lambda: port_start  # type: ignore[attr-defined]
    para = _Paragraph([portion])
    para.getStart = lambda: "p1_start"  # type: ignore[attr-defined]
    para.getEnd = lambda: "p1_end"  # type: ignore[attr-defined]
    cursor = MagicMock()
    body = MagicMock()
    port_start.getText.return_value = body
    body.createEnumeration.return_value = _BoomEnum(para)
    body.createTextCursorByRange.return_value = cursor
    model = MagicMock()
    model.getText.return_value = body

    got = visible_body_range(model, 1, 100)
    assert got is not None
    assert got.text == "eep"
    cursor.gotoRange.assert_called_once_with("p1_end", True)
    body.getEnd.assert_not_called()


def test_visible_body_range_short_go_right_raises():
    from plugin.doc.text_helpers import visible_body_range
    from plugin.framework.errors import ToolExecutionError

    port_start = MagicMock()
    portion = _Portion("Hello")
    portion.getStart = lambda: port_start  # type: ignore[attr-defined]
    para = _Paragraph([portion])
    cursor = MagicMock()
    cursor.goRight.return_value = False
    body = MagicMock()
    port_start.getText.return_value = body
    body.createEnumeration.return_value = _TextRange([para]).createEnumeration()
    body.createTextCursorByRange.return_value = cursor
    model = MagicMock()
    model.getText.return_value = body

    with pytest.raises(ToolExecutionError, match="offset 2"):
        visible_body_range(model, 2, 4)


def test_get_document_length_propagates_disposal():
    from plugin.framework.errors import DocumentDisposedError
    from plugin.doc import text_helpers

    model = MagicMock()
    model.getText.side_effect = DisposedException("closed")
    with pytest.raises(DocumentDisposedError):
        text_helpers.get_document_length(model)


def test_build_heading_tree_propagates_disposal_and_uno_error():
    from plugin.framework.errors import DocumentDisposedError, UnoObjectError
    from plugin.doc.text_helpers import build_heading_tree

    closed = MagicMock()
    closed.getText.side_effect = DocumentDisposedError("closed", object_type="Document")
    with pytest.raises(DocumentDisposedError):
        build_heading_tree(closed)

    broken = MagicMock()
    broken.getText.side_effect = RuntimeError("boom")
    with pytest.raises(UnoObjectError):
        build_heading_tree(broken)


def test_with_view_cursor_does_not_jump_when_clone_fails():
    from plugin.doc.text_helpers import with_view_cursor_left_body_locked

    doc = MagicMock()
    vc = MagicMock()
    vc.getText.side_effect = RuntimeError("cannot clone")
    seen = []
    result = with_view_cursor_left_body_locked(doc, vc, lambda: seen.append("ran") or "ok")
    assert result == "ok"
    assert seen == ["ran"]
    vc.gotoRange.assert_not_called()
    doc.lockControllers.assert_not_called()
    doc.getText.assert_not_called()


def test_with_view_cursor_respects_existing_controller_lock():
    from plugin.doc.text_helpers import with_view_cursor_left_body_locked

    doc = MagicMock()
    doc.hasControllersLocked.return_value = True
    vc = MagicMock()
    result = with_view_cursor_left_body_locked(doc, vc, lambda: "ok")
    assert result == "ok"
    doc.lockControllers.assert_not_called()
    doc.unlockControllers.assert_not_called()


def test_visible_text_midwalk_failure_keeps_deletion_free_prefix():
    from plugin.doc.text_helpers import get_string_without_tracked_deletions

    class _BoomEnum:
        def __init__(self):
            self._n = 0

        def hasMoreElements(self):
            return self._n < 2

        def nextElement(self):
            self._n += 1
            if self._n == 1:
                return _Paragraph([_Portion("Keep ")], fallback_text="Keep DELETED")
            raise RuntimeError("enum broke")

    class _BoomRange:
        def createEnumeration(self):
            return _BoomEnum()

        def getString(self):
            return "Keep DELETED"

    got = get_string_without_tracked_deletions(_BoomRange())
    assert got == "Keep "
    assert "DELETED" not in got

def _make_selection_range(*, compare: int = 0, is_shape: bool = False) -> MagicMock:
    rng = MagicMock()
    rng.getStart.return_value = MagicMock()
    rng.getEnd.return_value = MagicMock()
    rng.getText.return_value.compareRegionStarts.return_value = compare
    if is_shape:
        rng.supportsService.side_effect = lambda s: s == "com.sun.star.drawing.Shape"
    return rng


def _make_selection_ctrl(*ranges: MagicMock) -> MagicMock:
    sel = MagicMock()
    sel.getCount.return_value = len(ranges)
    sel.getByIndex.side_effect = lambda i: ranges[i]
    ctrl = MagicMock()
    ctrl.getSelection.return_value = sel
    return ctrl


def test_selected_text_range_none_controller():
    from plugin.doc.text_helpers import selected_text_range

    assert selected_text_range(None) is None


def test_selected_text_range_skips_collapsed_index0():
    from plugin.doc.text_helpers import selected_text_range

    rng0 = _make_selection_range(compare=0)
    rng1 = _make_selection_range(compare=-1)
    assert selected_text_range(_make_selection_ctrl(rng0, rng1)) is rng1


def test_selected_text_range_all_collapsed_returns_first():
    from plugin.doc.text_helpers import selected_text_range

    rng0 = _make_selection_range(compare=0)
    rng1 = _make_selection_range(compare=0)
    assert selected_text_range(_make_selection_ctrl(rng0, rng1)) is rng0


def test_selected_text_range_shape_service_returns_none():
    from plugin.doc.text_helpers import selected_text_range

    shape_rng = _make_selection_range(is_shape=True)
    assert selected_text_range(_make_selection_ctrl(shape_rng)) is None


def test_selected_text_range_disposed_raises():
    from plugin.doc.text_helpers import selected_text_range

    ctrl = MagicMock()
    ctrl.getSelection.side_effect = DisposedException("closed")

    with pytest.raises(DocumentDisposedError):
        selected_text_range(ctrl)


class _FakeTable:
    def __init__(self, cells=None, raise_names=False):
        self._cells = cells or {}
        self._raise_names = raise_names

    def supportsService(self, name):
        return name == "com.sun.star.text.TextTable"

    def getCellNames(self):
        if self._raise_names:
            raise RuntimeError("table destroyed")
        return list(self._cells.keys())

    def getCellByName(self, name):
        return self._cells.get(name)


def test_get_string_without_tracked_deletions_table_cells():
    table = _FakeTable({
        "A1": _TextRange([_Paragraph([_Portion("A1")], fallback_text="A1")]),
        "B1": _TextRange([_Paragraph([_Portion("B1")], fallback_text="B1")]),
    })
    rng = _TextRange([
        _Paragraph([_Portion("Before")], fallback_text="Before"),
        table,
        _Paragraph([_Portion("After")], fallback_text="After"),
    ])
    assert get_string_without_tracked_deletions(rng) == "Before\nA1\nB1\nAfter"


def test_get_string_without_tracked_deletions_table_cell_redline():
    table = _FakeTable({
        "A1": _TextRange([
            _Paragraph([
                _Portion("A1 "),
                _Portion(portion_type="Redline", redline_type="Delete", is_start=True),
                _Portion("hidden"),
                _Portion(portion_type="Redline", redline_type="Delete", is_start=False),
                _Portion("cell"),
            ], fallback_text="A1 cell"),
        ]),
        "B1": _TextRange([_Paragraph([_Portion("B1")], fallback_text="B1")]),
    })
    rng = _TextRange([
        _Paragraph([_Portion("Before")], fallback_text="Before"),
        table,
        _Paragraph([_Portion("After")], fallback_text="After"),
    ])
    assert get_string_without_tracked_deletions(rng) == "Before\nA1 cell\nB1\nAfter"


def test_get_string_without_tracked_deletions_nested_table():
    subtable = _FakeTable({
        "SubA": _TextRange([_Paragraph([_Portion("SubA")], fallback_text="SubA")]),
        "SubB": _TextRange([_Paragraph([_Portion("SubB")], fallback_text="SubB")]),
    })
    table = _FakeTable({
        "A1": _TextRange([subtable]),
        "B1": _TextRange([_Paragraph([_Portion("B1")], fallback_text="B1")]),
    })
    rng = _TextRange([
        _Paragraph([_Portion("Before")], fallback_text="Before"),
        table,
        _Paragraph([_Portion("After")], fallback_text="After"),
    ])
    assert get_string_without_tracked_deletions(rng) == "Before\nSubA\nSubB\nB1\nAfter"


def test_get_string_without_tracked_deletions_table_error_returns_empty():
    broken_table = _FakeTable(raise_names=True)
    rng = _TextRange([
        _Paragraph([_Portion("Before")], fallback_text="Before"),
        broken_table,
        _Paragraph([_Portion("After")], fallback_text="After"),
    ])
    assert get_string_without_tracked_deletions(rng) == "Before\n\nAfter"


def test_read_visible_body_hides_deletion_across_paragraphs_and_table():
    from plugin.doc.text_helpers import read_visible_body

    table = _FakeTable({
        "A1": _TextRange([_Paragraph([_Portion("CellGone")])]),
    })
    body = MagicMock()
    body.createEnumeration.return_value = _TextRange([
        _Paragraph([
            _Portion("Keep "),
            _Portion(portion_type="Redline", redline_type="Delete", is_start=True),
            _Portion("gone"),
        ]),
        table,
        _Paragraph([
            _Portion("also gone"),
            _Portion(portion_type="Redline", redline_type="Delete", is_start=False),
            _Portion("After"),
        ]),
    ]).createEnumeration()
    model = MagicMock()
    model.getText.return_value = body
    text, offsets, struck = read_visible_body(model)
    assert text == "Keep \n\nAfter"
    assert offsets == []
    assert struck == []


def test_read_visible_body_position_in_other_text_is_none():
    from plugin.doc.text_helpers import read_visible_body

    body = MagicMock()
    body.createEnumeration.return_value = _TextRange([_Paragraph([_Portion("Hello")])]).createEnumeration()
    other = MagicMock()
    pos = MagicMock()
    pos.getText.return_value = other
    model = MagicMock()
    model.getText.return_value = body
    text, offsets, struck = read_visible_body(model, [pos])
    assert text == "Hello"
    assert offsets == [None]
    assert struck == []


def test_read_visible_body_position_not_reached_is_none():
    from plugin.doc.text_helpers import read_visible_body

    para = _Paragraph([_Portion("Hello")])
    para.getEnd = lambda: "para_end"  # type: ignore[attr-defined]
    body = MagicMock()
    body.createEnumeration.return_value = _TextRange([para]).createEnumeration()
    body.compareRegionStarts.return_value = 1
    pos = MagicMock()
    pos.getText.return_value = body
    model = MagicMock()
    model.getText.return_value = body
    text, offsets, struck = read_visible_body(model, [pos])
    assert text == "Hello"
    assert offsets == [None]
    assert struck == []


def test_read_visible_body_disposed():
    from plugin.doc.text_helpers import read_visible_body

    model = MagicMock()
    model.getText.side_effect = DocumentDisposedError("stale")
    with pytest.raises(DocumentDisposedError):
        read_visible_body(model)


def test_read_visible_body_measure_failure_returns_none_and_full_text():
    from plugin.doc.text_helpers import read_visible_body

    para = _Paragraph([_Portion("Hello world")])
    para.getStart = lambda: "para_start"  # type: ignore[attr-defined]
    para.getEnd = lambda: "para_end"  # type: ignore[attr-defined]
    body = MagicMock()
    body.createEnumeration.return_value = _TextRange([para]).createEnumeration()
    body.compareRegionStarts.return_value = 0
    body.createTextCursorByRange.side_effect = RuntimeError("cursor failed")
    pos = MagicMock()
    pos.getText.return_value = body
    model = MagicMock()
    model.getText.return_value = body

    text, offsets, struck = read_visible_body(model, [pos])
    assert text == "Hello world"
    assert offsets == [None]
    assert struck == []


@pytest.mark.parametrize(
    "paragraphs, expected_text, expected_struck",
    [
        pytest.param(
            [
                _Paragraph([_Portion("AA")]),
                _Paragraph([
                    _Portion(portion_type="Redline", redline_type="Delete", is_start=True),
                    _Portion("BB"),
                    _Portion(portion_type="Redline", redline_type="Delete", is_start=False),
                ], fallback_text="BB"),
                _Paragraph([_Portion("CC")]),
            ],
            "AA\n\nCC",
            [3],
            id="whole_paragraph",
        ),
        pytest.param(
            [
                _Paragraph([_Portion("AA")]),
                _Paragraph([
                    _Portion(portion_type="Redline", redline_type="Delete", is_start=True),
                    _Portion("BB"),
                ], fallback_text="BB"),
                _Paragraph([
                    _Portion(portion_type="Redline", redline_type="Delete", is_start=False),
                ], fallback_text=""),
                _Paragraph([_Portion("CC")]),
            ],
            "AA\n\n\nCC",
            [3],
            id="whole_paragraph_plus_real_blank",
        ),
        pytest.param(
            [
                _Paragraph([_Portion("AA")]),
                _Paragraph([
                    _Portion("BB"),
                    _Portion(portion_type="Redline", redline_type="Delete", is_start=True),
                ], fallback_text="BB"),
                _Paragraph([
                    _Portion(portion_type="Redline", redline_type="Delete", is_start=False),
                ], fallback_text=""),
                _Paragraph([_Portion("CC")]),
            ],
            "AA\nBB\n\nCC",
            [6],
            id="backspace_on_blank",
        ),
        pytest.param(
            [
                _Paragraph([_Portion("AA")]),
                _Paragraph([
                    _Portion("B"),
                    _Portion(portion_type="Redline", redline_type="Delete", is_start=True),
                    _Portion("B"),
                    _Portion(portion_type="Redline", redline_type="Delete", is_start=False),
                ], fallback_text="BB"),
                _Paragraph([_Portion("CC")]),
            ],
            "AA\nB\nCC",
            [],
            id="partial_deletion",
        ),
        pytest.param(
            [
                _Paragraph([_Portion("AA")]),
                _Paragraph([
                    _Portion(portion_type="Redline", redline_type="Delete", is_start=True),
                    _Portion("BB"),
                    _Portion(portion_type="Redline", redline_type="Delete", is_start=False),
                    _Portion("", portion_type="Frame"),
                ], fallback_text="BB"),
                _Paragraph([_Portion("CC")]),
            ],
            "AA\n\nCC",
            [],
            id="live_frame_in_deleted_line",
        ),
        pytest.param(
            [
                _Paragraph([_Portion("AA")]),
                _Paragraph([
                    _Portion(portion_type="Redline", redline_type="Delete", is_start=True),
                    _Portion("BB"),
                    _Portion(portion_type="Redline", redline_type="Delete", is_start=False),
                ], fallback_text="BB", contents=[MagicMock()]),
                _Paragraph([_Portion("CC")]),
            ],
            "AA\n\nCC",
            [],
            id="live_para_anchored_content",
        ),
        pytest.param(
            [
                _Paragraph([_Portion("AA")]),
                _Paragraph([
                    _Portion(portion_type="Redline", redline_type="Delete", is_start=True),
                    _Portion("BB"),
                    _Portion(portion_type="Redline", redline_type="Delete", is_start=False),
                ], fallback_text="BB", contents=MagicMock(side_effect=RuntimeError("enum failed"))),
                _Paragraph([_Portion("CC")]),
            ],
            "AA\n\nCC",
            [3],
            id="content_enum_error_marks_and_continues",
        ),
        pytest.param(
            [
                _Paragraph([
                    _Portion(portion_type="Redline", redline_type="Delete", is_start=True),
                    _Portion("AA"),
                ], fallback_text="AA"),
                _Paragraph([_Portion("BB")], fallback_text="BB", contents=[MagicMock()]),
                _Paragraph([
                    _Portion("CC"),
                    _Portion(portion_type="Redline", redline_type="Delete", is_start=False),
                ], fallback_text="CC"),
            ],
            "\n\n",
            [0, 1, 2],
            id="middle_of_deletion_ignores_anchored_content",
        ),
    ],
)
def test_read_visible_body_struck_offsets(paragraphs, expected_text, expected_struck):
    from plugin.doc.text_helpers import get_string_without_tracked_deletions, read_visible_body

    body = MagicMock()
    body.createEnumeration.return_value = _TextRange(paragraphs).createEnumeration()
    model = MagicMock()
    model.getText.return_value = body
    text, offsets, struck = read_visible_body(model)
    assert text == expected_text
    assert offsets == []
    assert struck == expected_struck
    assert text == get_string_without_tracked_deletions(_TextRange(paragraphs))


def test_get_document_length_non_writer_is_zero():
    from plugin.doc import text_helpers

    model = MagicMock()
    with patch.object(text_helpers._doc_type, "get_document_type", return_value=text_helpers._doc_type.DocumentType.CALC):
        assert text_helpers.get_document_length(model) == 0
    model.getText.assert_not_called()


def test_iter_elements_limited_leaves_enum_when_cap_hit():
    """Capped walks must not consume past the limit before record_walk_cap checks."""
    from plugin.doc.text_helpers import iter_elements_limited

    enum = MagicMock()
    rest = ["a", "b", "c"]
    enum.hasMoreElements.side_effect = lambda: bool(rest)
    enum.nextElement.side_effect = lambda: rest.pop(0)
    seen = 0
    for _item in iter_elements_limited(enum, 1):
        seen += 1
    assert seen == 1
    assert enum.hasMoreElements() is True


def test_iter_held_redlines_caps_holds_and_releases_on_break():
    from plugin.doc.text_helpers import iter_held_redlines

    released: list[int] = []

    class _Item:
        def __init__(self, idx: int) -> None:
            self._idx = idx

        def __del__(self) -> None:
            released.append(self._idx)

    class _Enum:
        def __init__(self) -> None:
            self._next = 0

        def hasMoreElements(self) -> bool:
            return self._next < 3

        def nextElement(self) -> _Item:
            item = _Item(self._next)
            self._next += 1
            return item

    class _Redlines:
        def getCount(self) -> int:
            return 3

        def createEnumeration(self) -> _Enum:
            return _Enum()

    # Holds yielded items until the generator closes, and respects explicit count cap.
    gen = iter_held_redlines(_Redlines(), count=2)
    first = next(gen)
    second = next(gen)
    del first, second
    assert released == []
    assert list(gen) == []
    assert released == [0, 1]

    # Breaking out of the loop closes the generator and releases the held list.
    released.clear()
    for _item in iter_held_redlines(_Redlines()):
        break
    del _item
    assert released == [0]


def test_starts_at_or_after():
    from plugin.doc.text_helpers import starts_at_or_after

    text = MagicMock()
    left = MagicMock()
    right = MagicMock()

    # None text -> False
    assert starts_at_or_after(None, left, right) is False

    # 1: left starts before right -> False
    text.compareRegionStarts.return_value = 1
    assert starts_at_or_after(text, left, right) is False

    # 0: left starts at right -> True
    text.compareRegionStarts.return_value = 0
    assert starts_at_or_after(text, left, right) is True

    # -1: left starts after right -> True
    text.compareRegionStarts.return_value = -1
    assert starts_at_or_after(text, left, right) is True

    # Exception during compare -> False
    text.compareRegionStarts.side_effect = RuntimeError("UNO error")
    assert starts_at_or_after(text, left, right) is False


def test_iter_elements_stops_for_magicmock():
    """`if not enum.hasMoreElements()` never stops on MagicMock (truthy mock)."""
    from plugin.doc.text_helpers import iter_elements

    assert list(iter_elements(MagicMock())) == []

    class _UnoTrue:
        def __init__(self):
            self.calls = 0

        def hasMoreElements(self):
            return self.calls == 0

        def nextElement(self):
            self.calls += 1
            return "elem"

    class _UnoFalse:
        def hasMoreElements(self):
            return False

        def nextElement(self):
            return "elem"

    assert list(iter_elements(_UnoTrue())) == ["elem"]
    assert list(iter_elements(_UnoFalse())) == []


def test_enum_hit_walk_cap_and_warning_are_honest():
    from plugin.doc import text_helpers as fmt

    more = MagicMock()
    more.hasMoreElements.return_value = True
    done = MagicMock()
    done.hasMoreElements.return_value = False

    assert fmt.record_walk_cap(more, 50, 50, "text portions") is True
    assert fmt.record_walk_cap(more, 49, 50, "text portions") is False
    assert fmt.record_walk_cap(done, 50, 50, "text portions") is False
    dest = []
    assert fmt.record_walk_cap(more, 50, 50, "text portions", dest) is True
    assert len(dest) == 1
    assert fmt.record_walk_cap(done, 50, 50, "text portions", dest) is False
    assert len(dest) == 1


def test_go_right_chunks_large_moves():
    from plugin.doc.text_helpers import go_right

    class _Cursor:
        def __init__(self):
            self.go_right_calls = []

        def goRight(self, count, expand):
            self.go_right_calls.append((count, expand))
            return True

    cursor = _Cursor()
    assert go_right(cursor, 40000, False) is True
    pre_len = sum(count for count, expand in cursor.go_right_calls)
    assert pre_len > 32767, f"pre_len {pre_len} was not large enough"
    assert all(count <= 8192 for count, expand in cursor.go_right_calls)


def test_keep_view_selection_restores_single_range_not_container():
    from plugin.doc.text_helpers import KeepViewSelection

    class _FakeText:
        def __init__(self, cmp_result: int) -> None:
            self._cmp = cmp_result

        def compareRegionStarts(self, start, end) -> int:
            return self._cmp

    class _FakeRange:
        def __init__(self, cmp_result: int) -> None:
            self._text = _FakeText(cmp_result)

        def getText(self) -> _FakeText:
            return self._text

        def getStart(self) -> str:
            return "start"

        def getEnd(self) -> str:
            return "end"

    class _FakeRanges:
        def __init__(self, items, is_text_ranges: bool = True) -> None:
            self._items = items
            self._is_text_ranges = is_text_ranges

        def supportsService(self, name: str) -> bool:
            return self._is_text_ranges and name == "com.sun.star.text.TextRanges"

        def getCount(self) -> int:
            return len(self._items)

        def getByIndex(self, idx: int):
            return self._items[idx]

    class _FakeController:
        def __init__(self, selection) -> None:
            self._selection = selection
            self.selected = []

        def getSelection(self):
            return self._selection

        def select(self, target) -> bool:
            self.selected.append(target)
            return True

    # Single non-collapsed range -> restored via the range itself, not the container.
    non_collapsed = _FakeRange(1)
    single_container = _FakeRanges([non_collapsed])
    ctrl = _FakeController(single_container)
    with KeepViewSelection(ctrl):
        pass
    assert ctrl.selected == [non_collapsed]

    # Collapsed range -> restored via the container.
    collapsed_container = _FakeRanges([_FakeRange(0)])
    ctrl_collapsed = _FakeController(collapsed_container)
    with KeepViewSelection(ctrl_collapsed):
        pass
    assert ctrl_collapsed.selected == [collapsed_container]

    # Multi-range selection -> restored via the container.
    multi_container = _FakeRanges([_FakeRange(1), _FakeRange(1)])
    ctrl_multi = _FakeController(multi_container)
    with KeepViewSelection(ctrl_multi):
        pass
    assert ctrl_multi.selected == [multi_container]

    # Non-TextRanges selection (e.g., frame or shape) -> restored via the object itself.
    frame_obj = _FakeRanges([], is_text_ranges=False)
    ctrl_frame = _FakeController(frame_obj)
    with KeepViewSelection(ctrl_frame):
        pass
    assert ctrl_frame.selected == [frame_obj]

    # None controller is a no-op.
    with KeepViewSelection(None):
        pass


def test_keep_view_selection_restore_errors():
    from plugin.doc.text_helpers import KeepViewSelection

    class _Controller:
        def __init__(self, select_exc: Exception) -> None:
            self._select_exc = select_exc
            self._sel = object()

        def getSelection(self):
            return self._sel

        def select(self, target) -> None:
            raise self._select_exc

    # Disposal during restore propagates.
    with pytest.raises(DisposedException):
        with KeepViewSelection(_Controller(DisposedException("gone"))):
            pass

    # Non-disposal restore failure is swallowed and does not mask a body exception.
    class _BodyError(RuntimeError):
        pass

    with pytest.raises(_BodyError):
        with KeepViewSelection(_Controller(RuntimeError("select failed"))):
            raise _BodyError("body failed")

    # Non-disposal restore failure is swallowed on a normal exit.
    with KeepViewSelection(_Controller(RuntimeError("select failed"))):
        pass


def test_live_selection_range_and_snapshot():
    from plugin.doc.text_helpers import (
        get_writer_selection_positions,
        live_selection_range,
        selection_cursor_snapshot,
    )
    from plugin.framework.errors import DocumentDisposedError

    # Selection range wins over view cursor.
    sel_rng = MagicMock()
    controller = MagicMock()
    with patch("plugin.doc.text_helpers.selected_text_range", return_value=sel_rng):
        assert live_selection_range(controller) is sel_rng
    controller.getViewCursor.assert_not_called()

    # Falls back to view cursor when selected_text_range returns None.
    vc = MagicMock()
    controller.getViewCursor.return_value = vc
    with patch("plugin.doc.text_helpers.selected_text_range", return_value=None):
        assert live_selection_range(controller) is vc

    # Both raising non-disposal errors yields None; disposal re-raises.
    bad_ctrl = MagicMock()
    bad_ctrl.getViewCursor.side_effect = RuntimeError("no view")
    with patch("plugin.doc.text_helpers.selected_text_range", side_effect=RuntimeError("no sel")):
        assert live_selection_range(bad_ctrl) is None
    with patch("plugin.doc.text_helpers.selected_text_range", side_effect=DisposedException("gone")):
        with pytest.raises(DocumentDisposedError):
            live_selection_range(bad_ctrl)

    # selection_cursor_snapshot clones the range, and returns None when getText() raises (frame case).
    doc = MagicMock()
    doc.getCurrentController.return_value = controller
    cloned = MagicMock()
    sel_rng.getText.return_value.createTextCursorByRange.return_value = cloned
    with patch("plugin.doc.text_helpers.selected_text_range", return_value=sel_rng):
        assert selection_cursor_snapshot(doc) is cloned

    frame_rng = MagicMock()
    frame_rng.getText.side_effect = RuntimeError("no text selection")
    with patch("plugin.doc.text_helpers.selected_text_range", return_value=frame_rng):
        assert selection_cursor_snapshot(doc) is None

    # Explicit selection= skips model.getCurrentController().
    model = MagicMock()
    explicit_rng = MagicMock()
    pos = get_writer_selection_positions(model, selection=explicit_rng)
    assert pos == (explicit_rng.getText.return_value, explicit_rng.getStart.return_value, explicit_rng.getEnd.return_value)
    model.getCurrentController.assert_not_called()


def test_live_insert_range_fallback_and_disposal():
    from plugin.doc.text_helpers import live_insert_range
    from plugin.framework.errors import DocumentDisposedError

    sel_rng = MagicMock()
    controller = MagicMock()
    controller.getSelection.return_value = sel_rng
    sel_rng.supportsService.return_value = True
    with patch("plugin.doc.text_helpers.live_selection_range", return_value=sel_rng) as mock_live:
        assert live_insert_range(controller) == (sel_rng, False)
        mock_live.assert_called_once_with(controller)

    disposed_ctrl = MagicMock()
    disposed_ctrl.getSelection.side_effect = DisposedException("gone")
    with pytest.raises(DocumentDisposedError):
        live_insert_range(disposed_ctrl)


class _FakePageViewCursor:
    def __init__(self, page_count: int) -> None:
        self.page_count = page_count
        self.page = 1
        self.jump_calls: list[int] = []

    def jumpToPage(self, target: int) -> bool:
        if target > 0x7FFF or target < -0x8000:
            raise ValueError("VALUE is out of range!")
        self.jump_calls.append(target)
        # Matches SwRootFrame::SetCurrPage: valid 1..count lands there; anything else lands on last page.
        self.page = target if 1 <= target <= self.page_count else self.page_count
        return True

    def jumpToLastPage(self) -> bool:
        self.page = self.page_count
        return True

    def getPage(self) -> int:
        return self.page


def test_jump_view_cursor_to_page_lands_on_lo_page():
    from plugin.doc.text_helpers import jump_view_cursor_to_page

    vc = _FakePageViewCursor(3)
    assert jump_view_cursor_to_page(vc, 0) is None
    assert vc.getPage() == 1
    assert jump_view_cursor_to_page(vc, 2) is None
    assert vc.getPage() == 3


def test_jump_view_cursor_to_page_missing_page_returns_count():
    from plugin.doc.text_helpers import jump_view_cursor_to_page

    vc = _FakePageViewCursor(3)
    assert jump_view_cursor_to_page(vc, 3) == 3
    assert vc.getPage() == 3
    assert jump_view_cursor_to_page(vc, -1) == 3
    assert vc.getPage() == 3
    vc.jump_calls.clear()
    assert jump_view_cursor_to_page(vc, 40000) == 3
    assert vc.jump_calls == []


class _DeletionFakeTable:
    def __init__(self, cells):
        self._cells = cells

    def supportsService(self, name):
        return name == "com.sun.star.text.TextTable"

    def getCellNames(self):
        return tuple(self._cells.keys())

    def getCellByName(self, name):
        return self._cells[name]


class _DeletionFakeRange:
    def __init__(self, elements):
        self._elements = elements

    def supportsService(self, name):
        return False

    def createEnumeration(self):
        return FakeUnoEnum(self._elements)


def test_deletion_state_across_three_paragraphs():
    from plugin.doc.text_helpers import DeletionState
    from tests.testing_utils import FakeUnoPara, FakeUnoPortion

    p1 = FakeUnoPara([
        FakeUnoPortion("Text", "Start "),
        FakeUnoPortion("Redline", redline_type="Delete", is_start=True),
        FakeUnoPortion("Text", "gone1"),
    ])
    p2 = FakeUnoPara([FakeUnoPortion("Text", "gone2")])
    p3 = FakeUnoPara([
        FakeUnoPortion("Text", "gone3 "),
        FakeUnoPortion("Redline", redline_type="Delete", is_start=False),
        FakeUnoPortion("Text", "Tail"),
    ])
    state = DeletionState()
    assert get_string_without_tracked_deletions(p1, state) == "Start "
    assert state.in_delete is True
    assert get_string_without_tracked_deletions(p2, state) == ""
    assert state.in_delete is True
    assert get_string_without_tracked_deletions(p3, state) == "Tail"
    assert state.in_delete is False


def test_collapsed_deletion_marker_does_not_hide_following_paragraphs():
    """With deletions hidden a Delete shows one collapsed start marker and no end marker."""
    from plugin.doc.text_helpers import DeletionState
    from tests.testing_utils import FakeUnoPara, FakeUnoPortion

    p1 = FakeUnoPara([
        FakeUnoPortion("Text", "Alpha "),
        FakeUnoPortion("Redline", redline_type="Delete", is_start=True, collapsed=True),
        FakeUnoPortion("Text", "three."),
    ])
    p2 = FakeUnoPara([FakeUnoPortion("Text", "Beta four.")])
    state = DeletionState()
    assert get_string_without_tracked_deletions(p1, state) == "Alpha three."
    assert get_string_without_tracked_deletions(p2, state) == "Beta four."
    assert state.saw_delete is True


def test_struck_table_in_multi_paragraph_range_reads_empty():
    from tests.testing_utils import FakeUnoPara, FakeUnoPortion

    p1 = FakeUnoPara([
        FakeUnoPortion("Text", "Keep "),
        FakeUnoPortion("Redline", redline_type="Delete", is_start=True),
    ])
    table = _DeletionFakeTable({"A1": _DeletionFakeRange([FakeUnoPara([FakeUnoPortion("Text", "cellA")])])})
    p2 = FakeUnoPara([
        FakeUnoPortion("Redline", redline_type="Delete", is_start=False),
        FakeUnoPortion("Text", "End"),
    ])
    rng = _DeletionFakeRange([p1, table, p2])
    assert get_string_without_tracked_deletions(rng) == "Keep \n\nEnd"


def test_visible_portions_cap_hit_resets_open_deletion_state():
    from plugin.doc.text_helpers import DeletionState
    from tests.testing_utils import FakeUnoPara, FakeUnoPortion

    p1 = FakeUnoPara([
        FakeUnoPortion("Redline", redline_type="Delete", is_start=True),
        FakeUnoPortion("Text", "gone"),
    ])
    p2 = FakeUnoPara([FakeUnoPortion("Text", "Next")])
    state = DeletionState()
    truncated: list[int] = []
    assert list(visible_portions(p1, limit=1, truncated_out=truncated, state=state)) == []
    assert truncated == [1]
    assert state.in_delete is False
    assert [c for _p, c in visible_portions(p2, state=state)] == ["Next"]


def test_paragraph_deletion_flags_no_redlines_and_with_redlines():
    from plugin.doc.text_helpers import paragraph_deletion_flags
    from tests.testing_utils import FakeUnoPara, FakeUnoPortion

    p1 = FakeUnoPara([
        FakeUnoPortion("Text", "A"),
        FakeUnoPortion("Redline", redline_type="Delete", is_start=True),
    ])
    p2 = FakeUnoPara([FakeUnoPortion("Text", "B")])
    p3 = FakeUnoPara([
        FakeUnoPortion("Redline", redline_type="Delete", is_start=False),
        FakeUnoPortion("Text", "C"),
    ])

    no_rl_model = MagicMock()
    no_rl_model.getRedlines.return_value.hasElements.return_value = False
    assert paragraph_deletion_flags(no_rl_model, [p1, p2, p3]) == [False, False, False]

    rl_model = MagicMock()
    rl_model.getRedlines.return_value.hasElements.return_value = True
    assert paragraph_deletion_flags(rl_model, [p1, p2, p3]) == [False, True, True]


def test_tracked_deletions_state_at_and_overlaps():
    from plugin.doc.text_helpers import TrackedDeletions

    class _Pos:
        def __init__(self, idx):
            self.idx = idx

        def getStart(self):
            return self

        def getEnd(self):
            return self

        def createEnumeration(self):
            return FakeUnoEnum([])

        def getText(self):
            return text

    class _Text:
        def compareRegionStarts(self, a, b):
            a = a.getStart()
            b = b.getStart()
            if not isinstance(a, _Pos) or not isinstance(b, _Pos):
                raise RuntimeError("not comparable")
            return 1 if a.idx < b.idx else (0 if a.idx == b.idx else -1)

        def compareRegionEnds(self, a, b):
            a = a.getEnd()
            b = b.getEnd()
            if not isinstance(a, _Pos) or not isinstance(b, _Pos):
                raise RuntimeError("not comparable")
            return 1 if a.idx < b.idx else (0 if a.idx == b.idx else -1)

    text = _Text()

    class _Range:
        def __init__(self, start, end):
            self._start = _Pos(start)
            self._end = _Pos(end)

        def getStart(self):
            return self._start

        def getEnd(self):
            return self._end

        def getText(self):
            return text

        def createEnumeration(self):
            return FakeUnoEnum([])

    class _Table:
        def __init__(self, anchor_idx):
            self._anchor = _Pos(anchor_idx)

        def supportsService(self, svc):
            return svc == "com.sun.star.text.TextTable"

        def getAnchor(self):
            return self._anchor

    class _RL:
        def __init__(self, kind, start, end):
            self._kind = kind
            self._start = start
            self._end = end

        def getPropertyValue(self, name):
            if name == "RedlineType":
                return self._kind
            if name == "RedlineStart":
                return self._start
            if name == "RedlineEnd":
                return self._end
            raise KeyError(name)

    rl_doc = MagicMock()
    rl_doc.getRedlines.return_value.hasElements.return_value = True
    rl_doc.getRedlines.return_value.createEnumeration.return_value = FakeUnoEnum([
        _RL("Delete", _Table(2), _Pos(5)),
    ])
    td = TrackedDeletions(rl_doc)
    assert bool(td) is True

    # Half-open [2, 5): at start (2) and inside (3) are in_delete; at end (5) and after (6) are not.
    assert td.state_at(_Pos(2)).in_delete is True
    assert td.state_at(_Pos(3)).in_delete is True
    assert td.state_at(_Pos(5)).in_delete is False
    assert td.state_at(_Pos(6)).in_delete is False
    assert td.state_at(_Table(2)).in_delete is True
    assert td.state_at(_Table(5)).in_delete is False

    # Not comparable -> not inside.
    assert td.state_at(MagicMock(getStart=lambda: "bad", createEnumeration=lambda: FakeUnoEnum([]))).in_delete is False

    # overlaps: [2, 5) half-open.
    assert td.overlaps(_Range(2, 5)) is True
    assert td.overlaps(_Range(3, 4)) is True
    assert td.overlaps(_Range(1, 3)) is True
    assert td.overlaps(_Range(4, 6)) is True
    assert td.overlaps(_Range(0, 2)) is False
    assert td.overlaps(_Range(5, 7)) is False
    assert td.overlaps(MagicMock()) is False


class _FakeXText:
    def __init__(self):
        self.compares = 0

    def compareRegionStarts(self, a, b):
        self.compares += 1
        a_start = a.getStart()
        b_start = b.getStart()
        if getattr(a_start, "text", None) is not self or getattr(b_start, "text", None) is not self:
            raise RuntimeError("not comparable")
        return 1 if a_start.idx < b_start.idx else (0 if a_start.idx == b_start.idx else -1)


class _FakePos:
    def __init__(self, text, idx):
        self.text = text
        self.idx = idx

    def getStart(self):
        return self

    def getEnd(self):
        return self

    def getText(self):
        return self.text

    def createEnumeration(self):
        return FakeUnoEnum([])


class _FakeSpan:
    def __init__(self, text, start, end):
        self.text = text
        self.start = _FakePos(text, start)
        self.end = _FakePos(text, end)

    def getText(self):
        return self.text

    def getStart(self):
        return self.start

    def getEnd(self):
        return self.end

    def createEnumeration(self):
        return FakeUnoEnum([])


class _FakeDeleteRedline:
    def __init__(self, span):
        self._span = span

    def getPropertyValue(self, name):
        if name == "RedlineType":
            return "Delete"
        if name == "RedlineStart":
            return self._span.start
        if name == "RedlineEnd":
            return self._span.end
        raise KeyError(name)


def test_hidden_widths_refuses_a_deletion_whose_start_is_not_a_text_node():
    """A table-node anchor cannot open a body cursor, so the one-call lead is refused.

    ``createXTextCursorByRangeImpl`` throws ``Invalid text range`` when the point is not a
    text node (``SwXBodyText``, ``unotext.cxx``). ``redline_bounds`` has already turned a
    table start into that anchor.
    """
    from plugin.doc.text_helpers import TrackedDeletions

    body = MagicMock()
    body.createTextCursorByRange.side_effect = RuntimeError("Invalid text range")

    class _Anchor:
        def getText(self):
            return body

    class _Table:
        def supportsService(self, name):
            return name == "com.sun.star.text.TextTable"

        def getAnchor(self):
            return _Anchor()

    class _End:
        def getText(self):
            return body

    class _Redline:
        def getPropertyValue(self, name):
            if name == "RedlineType":
                return "Delete"
            if name == "RedlineStart":
                return _Table()
            if name == "RedlineEnd":
                return _End()
            raise KeyError(name)

    doc = MagicMock()
    redlines = doc.getRedlines.return_value
    redlines.hasElements.return_value = True
    redlines.getCount.return_value = 1
    redlines.createEnumeration.return_value = FakeUnoEnum([_Redline()])
    assert TrackedDeletions(doc).hidden_widths(body) is None


def test_hidden_widths_refuses_a_delete_whose_end_is_not_a_text_node():
    """A Delete whose end has no ``getText`` leaves the scan incomplete, so the one-call lead is refused.

    ``SwXRedline::getPropertyValue`` returns an ``SwXTextSection``, an ``SwXTextTable``, or null
    for ``RedlineEnd`` on a non-text node (``unoredline.cxx``). ``redline_bounds`` then calls
    ``end.getText()``. A failed read must not look like a document with no deletions: that
    would count the dropped characters as visible.
    """
    from plugin.doc.text_helpers import TrackedDeletions

    class _End:
        pass

    class _Redline:
        def getPropertyValue(self, name):
            if name == "RedlineType":
                return "Delete"
            if name == "RedlineStart":
                return object()
            if name == "RedlineEnd":
                return _End()
            raise KeyError(name)

    doc = MagicMock()
    redlines = doc.getRedlines.return_value
    redlines.hasElements.return_value = True
    redlines.getCount.return_value = 1
    redlines.createEnumeration.return_value = FakeUnoEnum([_Redline()])
    assert TrackedDeletions(doc).hidden_widths(MagicMock()) is None


def test_hidden_widths_keeps_an_empty_lead_for_a_format_redline():
    """A readable Format redline is not a deletion, so the scan stays complete and the lead is empty."""
    from plugin.doc.text_helpers import TrackedDeletions

    class _Point:
        def getText(self):
            return MagicMock()

    class _Redline:
        def getPropertyValue(self, name):
            if name == "RedlineType":
                return "Format"
            if name == "RedlineStart":
                return _Point()
            if name == "RedlineEnd":
                return _Point()
            raise KeyError(name)

    doc = MagicMock()
    redlines = doc.getRedlines.return_value
    redlines.hasElements.return_value = True
    redlines.getCount.return_value = 1
    redlines.createEnumeration.return_value = FakeUnoEnum([_Redline()])
    assert TrackedDeletions(doc).hidden_widths(MagicMock()) == []


def _build_tracked_deletions(deletions):
    from plugin.doc.text_helpers import TrackedDeletions

    rl_doc = MagicMock()
    rl_doc.getRedlines.return_value.hasElements.return_value = True
    rl_doc.getRedlines.return_value.getCount.return_value = len(deletions)
    rl_doc.getRedlines.return_value.createEnumeration.return_value = FakeUnoEnum(
        [_FakeDeleteRedline(_FakeSpan(t, s, e)) for t, s, e in deletions]
    )
    return TrackedDeletions(rl_doc)


def test_tracked_deletions_hold_every_redline_until_the_scan_ends():
    from plugin.doc.text_helpers import TrackedDeletions

    text = _FakeXText()
    released: list[bool] = []
    seen: list[bool] = []

    class _TrackedDelete(_FakeDeleteRedline):
        def __del__(self):
            released.append(True)

    class _CheckingDelete(_FakeDeleteRedline):
        def getPropertyValue(self, name):
            if name == "RedlineType":
                seen.append(bool(released))
            return super().getPropertyValue(name)

    class _StreamingEnum:
        def __init__(self):
            self._step = 0

        def hasMoreElements(self):
            return self._step < 2

        def nextElement(self):
            self._step += 1
            if self._step == 1:
                return _TrackedDelete(_FakeSpan(text, 1, 2))
            return _CheckingDelete(_FakeSpan(text, 3, 4))

    class _StreamingRedlines:
        def hasElements(self):
            return True

        def getCount(self):
            return 2

        def createEnumeration(self):
            return _StreamingEnum()

    class _StreamingDoc:
        def getRedlines(self):
            return _StreamingRedlines()

    td = TrackedDeletions(_StreamingDoc())
    assert seen == [False]
    assert bool(td)


def test_tracked_deletions_match_a_linear_scan():
    t1, t2 = _FakeXText(), _FakeXText()
    deletions = [
        (t1, 2, 4),
        (t1, 4, 6),
        (t2, 0, 3),
        (t1, 9, 20),
        (t1, 11, 13),
        (t1, 12, 12),
        (t1, 25, 27),
        (t1, 15, 16),
        (t2, 8, 9),
    ]
    td = _build_tracked_deletions(deletions)

    for text in (t1, t2):
        for a in range(30):
            assert td.state_at(_FakePos(text, a)).in_delete is any(
                dt is text and s <= a < e for dt, s, e in deletions
            )
            for b in range(a, 30):
                assert td.overlaps(_FakeSpan(text, a, b)) is any(
                    dt is text and s < b and a < e for dt, s, e in deletions
                )


def test_tracked_deletions_overlaps_does_not_scan_every_deletion():
    """Binary search keeps overlaps() O(log N) so 3,788-hit searches do not take 20 s."""
    t1 = _FakeXText()
    td = _build_tracked_deletions([(t1, 10 * i, 10 * i + 3) for i in range(1000)])
    t1.compares = 0

    assert td.overlaps(_FakeSpan(t1, 5005, 5008)) is False
    assert td.overlaps(_FakeSpan(t1, 5001, 5002)) is True
    assert t1.compares < 40


def test_same_text():
    from plugin.doc.text_helpers import same_text
    from plugin.framework.errors import DocumentDisposedError

    class _ProxyText:
        def __init__(self, key):
            self.key = key

        def __eq__(self, other):
            return isinstance(other, _ProxyText) and self.key == other.key

    class _Range:
        def __init__(self, text, *, exc=None):
            self._text = text
            self._exc = exc

        def getText(self):
            if self._exc is not None:
                raise self._exc
            return self._text

    body = _ProxyText("body")
    body_alias = _ProxyText("body")
    header = _ProxyText("header")

    assert same_text(body, _Range(body)) is True
    assert same_text(body, _Range(body_alias), _Range(body)) is True
    assert same_text(body, _Range(body), _Range(header)) is False
    assert same_text(body, _Range(header)) is False
    assert same_text(None, _Range(None)) is False
    assert same_text(body, None) is False
    assert same_text(body, _Range(None)) is False
    assert same_text(body, _Range(body, exc=RuntimeError("stale"))) is False
    with pytest.raises(DocumentDisposedError):
        same_text(body, _Range(body, exc=DisposedException("gone")))

    # Table anchors return None from getText() and are checked against text's own bounds.
    class _BoundedText:
        def __init__(self, lo, hi, *, first_table=None):
            self._lo = lo
            self._hi = hi
            self._first_table = first_table

        def createEnumeration(self):
            return FakeUnoEnum([self._first_table] if self._first_table is not None else [])

        def getStart(self):
            return self._lo

        def getEnd(self):
            return self._hi

        def compareRegionStarts(self, a, b):
            av = a.pos if hasattr(a, "pos") else a
            bv = b.pos if hasattr(b, "pos") else b
            return 1 if av < bv else (0 if av == bv else -1)

        def compareRegionEnds(self, a, b):
            return self.compareRegionStarts(a, b)

    class _AnchorInText:
        def __init__(self, pos, text=None):
            self.pos = pos
            self._text = text

        def getText(self):
            return self._text

    class _LeadingTable:
        def __init__(self, anchor):
            self._anchor = anchor

        def supportsService(self, name):
            return name == "com.sun.star.text.TextTable"

        def getAnchor(self):
            return self._anchor

    bounded = _BoundedText(10, 50)
    cell_text = _ProxyText("cell")
    assert same_text(bounded, _AnchorInText(25, None)) is True
    assert same_text(bounded, _AnchorInText(2, None)) is False
    assert same_text(bounded, _AnchorInText(60, None)) is False
    # Cell-like range: distinct XText that sits within bounded's [lo, hi] counts as same text.
    assert same_text(bounded, _AnchorInText(25, cell_text)) is True
    assert same_text(bounded, _AnchorInText(2, header)) is False
    assert same_text(bounded, _AnchorInText(60, header)) is False

    lead_anchor = _AnchorInText(8, None)
    leading = _BoundedText(10, 50, first_table=_LeadingTable(lead_anchor))
    assert same_text(leading, lead_anchor) is True
    assert same_text(leading, _AnchorInText(2, None)) is False


def test_bounds_cover():
    from plugin.doc.text_helpers import bounds_cover
    from plugin.framework.errors import DocumentDisposedError

    class _Text:
        def compareRegionStarts(self, a, b):
            if b.tag == "disposed":
                raise DisposedException("gone")
            if b.tag == "raise":
                raise RuntimeError("foreign")
            return 1 if a < b.lo else (0 if a == b.lo else -1)

        def compareRegionEnds(self, a, b):
            return 1 if a.hi < b else (0 if a.hi == b else -1)

    class _Range:
        def __init__(self, text, lo=0, hi=0, *, tag=None):
            self._text = text
            self.lo = lo
            self.hi = hi
            self.tag = tag

        def getText(self):
            return self._text

    text = _Text()
    other_text = _Text()
    bounds = (text, 5, 10)
    assert bounds_cover(bounds, _Range(text, 6, 9)) is True
    assert bounds_cover(bounds, _Range(text, 5, 10)) is True
    assert bounds_cover(bounds, _Range(text, 6, 9), strict=True) is True
    assert bounds_cover(bounds, _Range(text, 5, 10), strict=True) is False
    assert bounds_cover(bounds, _Range(text, 4, 10)) is False
    assert bounds_cover(bounds, _Range(text, 5, 11)) is False
    assert bounds_cover(bounds, _Range(text, tag="raise")) is False
    # A range in another XText returns False even when compareRegionStarts would not raise.
    assert bounds_cover(bounds, _Range(other_text, 6, 9)) is False
    with pytest.raises(DocumentDisposedError):
        bounds_cover(bounds, _Range(text, tag="disposed"))


def test_tracked_deletions_removes_anchored_ignores_foreign_text():
    from types import SimpleNamespace

    class _NodeOrderText:
        def compareRegionStarts(self, a, b):
            return 1 if a.idx < b.idx else (0 if a.idx == b.idx else -1)

        def compareRegionEnds(self, a, b):
            return 1 if a.idx < b.idx else (0 if a.idx == b.idx else -1)

    def _shape(anchor, kind):
        s = MagicMock()
        s.getAnchor.return_value = anchor
        s.getPropertyValue.return_value = SimpleNamespace(value=kind)
        return s

    body = _NodeOrderText()
    header = _NodeOrderText()
    td = _build_tracked_deletions([(body, 0, 20)])
    same_anchor = _FakePos(body, 5)
    foreign_anchor = _FakePos(header, 5)

    assert td.removes_anchored(_shape(same_anchor, "AS_CHARACTER")) is True
    assert td.removes_anchored(_shape(same_anchor, "AT_CHARACTER")) is True
    assert td.removes_anchored(_shape(foreign_anchor, "AS_CHARACTER")) is False
    assert td.removes_anchored(_shape(foreign_anchor, "AT_CHARACTER")) is False
    assert td.removes_anchored(_shape(foreign_anchor, "AT_PARAGRAPH")) is False


def test_visible_portions_resets_state_when_enumeration_fails():
    from plugin.doc.text_helpers import DeletionState

    para = MagicMock()
    para.createEnumeration.side_effect = RuntimeError("no enum")
    state = DeletionState(in_delete=True)
    assert list(visible_portions(para, state=state)) == []
    assert state.in_delete is False


def test_iter_xtext_paragraphs_cell_states_and_struck_table():
    from plugin.doc.text_helpers import DeletionState, iter_xtext_paragraphs
    from tests.testing_utils import FakeUnoPara, FakeUnoPortion

    p1 = FakeUnoPara([
        FakeUnoPortion("Text", "Keep "),
        FakeUnoPortion("Redline", redline_type="Delete", is_start=True),
    ])
    struck_table = _DeletionFakeTable({"A1": _DeletionFakeRange([FakeUnoPara([FakeUnoPortion("Text", "hidden")])])})
    p2 = FakeUnoPara([
        FakeUnoPortion("Redline", redline_type="Delete", is_start=False),
        FakeUnoPortion("Text", "Mid"),
    ])
    live_table = _DeletionFakeTable({"A1": _DeletionFakeRange([FakeUnoPara([FakeUnoPortion("Text", "cell")])])})
    root = _DeletionFakeRange([p1, struck_table, p2, live_table])

    collected = []
    for para, st in iter_xtext_paragraphs(root, DeletionState()):
        collected.append(("".join(c for _p, c in visible_portions(para, state=st)), st.in_delete))
    assert collected == [("Keep ", True), ("Mid", False), ("cell", False)]


def test_build_heading_tree_drops_struck_heading_and_keeps_empty_live_heading():
    from plugin.doc.text_helpers import build_heading_tree
    from tests.testing_utils import FakeUnoPara, FakeUnoPortion

    h1 = FakeUnoPara([FakeUnoPortion("Text", "Live 1")], OutlineLevel=1)
    h_struck = FakeUnoPara([
        FakeUnoPortion("Redline", redline_type="Delete", is_start=True),
        FakeUnoPortion("Text", "Gone Heading"),
        FakeUnoPortion("Redline", redline_type="Delete", is_start=False),
    ], OutlineLevel=2)
    h_empty = FakeUnoPara([FakeUnoPortion("Text", "")], OutlineLevel=2)
    h2 = FakeUnoPara([FakeUnoPortion("Text", "Live 2")], OutlineLevel=1)

    body = MagicMock()
    body.createEnumeration.return_value = FakeUnoEnum([h1, h_struck, h_empty, h2])
    model = MagicMock()
    model.getText.return_value = body
    model.getRedlines.return_value.hasElements.return_value = False

    tree = build_heading_tree(model)
    assert [c["text"] for c in tree["children"]] == ["Live 1", "Live 2"]
    assert tree["children"][0]["body_paragraphs"] == 1  # h_struck counted as body
    assert [c["text"] for c in tree["children"][0]["children"]] == [""]
    assert tree["children"][1]["para_index"] == 3


def test_build_heading_tree_drops_heading_inside_multi_paragraph_deletion():
    from plugin.doc.text_helpers import build_heading_tree
    from tests.testing_utils import FakeUnoPara, FakeUnoPortion

    h_live = FakeUnoPara([FakeUnoPortion("Text", "Live 1")], OutlineLevel=1)
    p_start = FakeUnoPara([
        FakeUnoPortion("Text", "Keep "),
        FakeUnoPortion("Redline", redline_type="Delete", is_start=True),
        FakeUnoPortion("Text", "struck start"),
    ], OutlineLevel=0)
    h_mid = FakeUnoPara([FakeUnoPortion("Text", "Struck Heading")], OutlineLevel=2)
    p_end = FakeUnoPara([
        FakeUnoPortion("Text", "struck end "),
        FakeUnoPortion("Redline", redline_type="Delete", is_start=False),
        FakeUnoPortion("Text", "tail"),
    ], OutlineLevel=0)
    h_after = FakeUnoPara([FakeUnoPortion("Text", "Live 2")], OutlineLevel=1)

    body = MagicMock()
    body.createEnumeration.return_value = FakeUnoEnum([h_live, p_start, h_mid, p_end, h_after])
    model = MagicMock()
    model.getText.return_value = body
    model.getRedlines.return_value.hasElements.return_value = True
    model.getRedlines.return_value.createEnumeration.side_effect = lambda: FakeUnoEnum([])

    tree = build_heading_tree(model)
    assert [c["text"] for c in tree["children"]] == ["Live 1", "Live 2"]
    assert tree["children"][0]["body_paragraphs"] == 3
    assert tree["children"][0]["children"] == []
    assert tree["children"][1]["para_index"] == 4


def test_fake_uno_portion_redline_property_gates():
    from tests.testing_utils import FakeUnoPortion

    text_portion = FakeUnoPortion("Text", "hi")
    assert text_portion.getPropertyValue("IsStart") is None
    with pytest.raises(KeyError):
        text_portion.getPropertyValue("RedlineType")

    redline_portion = FakeUnoPortion("Redline", redline_type="Delete", is_start=True)
    assert redline_portion.getPropertyValue("IsStart") is True
    assert redline_portion.getPropertyValue("RedlineType") == "Delete"


def test_build_heading_tree_keeps_unseen_live_headings():
    from plugin.doc.text_helpers import build_heading_tree
    from tests.testing_utils import FakeUnoPara, FakeUnoPortion

    class _RawTextPara(FakeUnoPara):
        def __init__(self, portions, raw_text: str, **props):
            super().__init__(portions, **props)
            self._raw_text = raw_text

        def getString(self) -> str:
            return self._raw_text

    class _UnenumerablePara(FakeUnoPara):
        def getString(self) -> str:
            return "Unreadable"

        def createEnumeration(self):
            raise RuntimeError("unenumerable")

    h_ctl = _RawTextPara(
        [FakeUnoPortion("ContentControl", inner=[FakeUnoPortion("Text", "Ctl Heading")])],
        "Ctl Heading",
        OutlineLevel=1,
    )
    h_meta = _RawTextPara(
        [FakeUnoPortion("TextField", inner=[FakeUnoPortion("Text", "Meta Heading")])],
        "Meta Heading",
        OutlineLevel=1,
    )
    h_bad = _UnenumerablePara([], OutlineLevel=1)
    h_next = FakeUnoPara([FakeUnoPortion("Text", "After")], OutlineLevel=1)

    body = MagicMock()
    body.createEnumeration.return_value = FakeUnoEnum([h_ctl, h_meta, h_bad, h_next])
    model = MagicMock()
    model.getText.return_value = body
    model.getRedlines.return_value.hasElements.return_value = False

    tree = build_heading_tree(model)
    assert [(c["text"], c["para_index"]) for c in tree["children"]] == [
        ("Ctl Heading", 0),
        ("Meta Heading", 1),
        ("", 2),
        ("After", 3),
    ]


def test_visible_portions_flattens_nested_content_control_and_redlines():
    from plugin.doc.text_helpers import DeletionState, visible_portions
    from tests.testing_utils import FakeUnoPara, FakeUnoPortion

    inner_ctl = FakeUnoPortion(
        "ContentControl",
        inner=[
            FakeUnoPortion("Text", "ab"),
            FakeUnoPortion("Redline", redline_type="Delete", is_start=True),
            FakeUnoPortion("Text", "cd"),
        ],
    )
    outer_ctl = FakeUnoPortion(
        "ContentControl",
        inner=[FakeUnoPortion("Text", "xx "), inner_ctl],
    )
    para = FakeUnoPara([
        outer_ctl,
        FakeUnoPortion("Text", "ef"),
        FakeUnoPortion("Redline", redline_type="Delete", is_start=False),
        FakeUnoPortion("Text", " yy"),
    ])
    state = DeletionState()
    assert [c for _p, c in visible_portions(para, state=state)] == ["xx ", "ab", " yy"]
    assert state.in_delete is False


def test_visible_portions_limit_counts_inner_portions():
    from plugin.doc.text_helpers import DeletionState, visible_portions
    from tests.testing_utils import FakeUnoPara, FakeUnoPortion

    para = FakeUnoPara([
        FakeUnoPortion("ContentControl", inner=[FakeUnoPortion("Text", "a"), FakeUnoPortion("Text", "b")]),
        FakeUnoPortion("Text", "c"),
    ])
    truncated: list[int] = []
    chunks = [c for _p, c in visible_portions(para, limit=1, truncated_out=truncated, state=DeletionState())]
    assert chunks == ["a"]
    assert truncated == [1]


def test_visible_portions_abort_on_unreadable_inner_portion():
    from plugin.doc.text_helpers import DeletionState, visible_portions
    from tests.testing_utils import FakeUnoPara, FakeUnoPortion

    class _BadTypePortion(FakeUnoPortion):
        def getPropertyValue(self, name: str):
            raise RuntimeError("unreadable")

    para = FakeUnoPara([
        FakeUnoPortion(
            "ContentControl",
            inner=[FakeUnoPortion("Text", "a"), _BadTypePortion("Text", "b"), FakeUnoPortion("Text", "c")],
        ),
    ])
    chunks = [c for _p, c in visible_portions(para, abort_on_portion_error=True, state=DeletionState())]
    assert chunks == ["a"]


def test_visible_portions_unreadable_container_enum_respects_abort():
    from plugin.doc.text_helpers import DeletionState, iter_portions, visible_portions
    from tests.testing_utils import FakeUnoPara, FakeUnoPortion

    class _BadContainerPortion(FakeUnoPortion):
        def getPropertyValue(self, name: str):
            if name == "ContentControl":
                raise RuntimeError("broken container")
            return super().getPropertyValue(name)

    para = FakeUnoPara([
        FakeUnoPortion("Text", "before "),
        FakeUnoPortion("Redline", redline_type="Delete", is_start=True),
        _BadContainerPortion("ContentControl", ""),
        FakeUnoPortion("Text", "after"),
    ])
    abort_state = DeletionState()
    assert [c for _p, c in visible_portions(para, abort_on_portion_error=True, state=abort_state)] == ["before "]
    assert abort_state.in_delete is False

    skip_state = DeletionState()
    assert [c for _p, c in visible_portions(para, abort_on_portion_error=False, state=skip_state)] == ["before "]
    p_ok = FakeUnoPortion("Text", "a")
    bad = _BadContainerPortion("ContentControl", "")
    p_b = FakeUnoPortion("Text", "b")
    assert list(iter_portions(FakeUnoEnum([p_ok, bad, p_b]))) == [
        (p_ok, "Text"),
        (bad, None),
        (p_b, "Text"),
    ]


def test_iter_portions_next_element_error_and_disposal():
    import pytest
    from plugin.doc.text_helpers import iter_portions
    from plugin.framework.errors import DocumentDisposedError
    from tests.testing_utils import FakeUnoPortion

    class _FlakyEnum:
        def __init__(self, fail_with: Exception):
            self._step = 0
            self._fail_with = fail_with

        def hasMoreElements(self) -> bool:
            return self._step < 2

        def nextElement(self):
            self._step += 1
            if self._step == 1:
                raise self._fail_with
            return FakeUnoPortion("Text", "ok")

    items = list(iter_portions(_FlakyEnum(RuntimeError("transient"))))
    assert items[0] == (None, None)
    assert items[1][1] == "Text"

    class _DisposedError(Exception):
        pass

    _DisposedError.__name__ = "DisposedException"
    with pytest.raises(DocumentDisposedError):
        list(iter_portions(_FlakyEnum(_DisposedError("gone"))))


def test_visible_portions_metadata_field_with_redline_and_nested():
    from plugin.doc.text_helpers import DeletionState, visible_portions
    from tests.testing_utils import FakeUnoPara, FakeUnoPortion

    nested_meta = FakeUnoPortion("TextField", inner=[FakeUnoPortion("Text", "R")])
    outer_meta = FakeUnoPortion(
        "TextField",
        inner=[
            FakeUnoPortion("Text", "C"),
            FakeUnoPortion("Redline", redline_type="Delete", is_start=True),
            FakeUnoPortion("Text", "T"),
            FakeUnoPortion("Redline", redline_type="Delete", is_start=False),
            nested_meta,
            FakeUnoPortion("Text", "L"),
        ],
    )
    para = FakeUnoPara([FakeUnoPortion("Text", "xx "), outer_meta, FakeUnoPortion("Text", " yy")])
    assert [c for _p, c in visible_portions(para, state=DeletionState())] == ["xx ", "C", "R", "L", " yy"]


def test_live_paragraph_text_returns_none_when_metadata_text_struck():
    from plugin.doc.text_helpers import live_paragraph_text
    from tests.testing_utils import FakeUnoPara, FakeUnoPortion

    class _RawPara(FakeUnoPara):
        def getString(self) -> str:
            return "CTRL"

    para = _RawPara([
        FakeUnoPortion(
            "TextField",
            inner=[
                FakeUnoPortion("Redline", redline_type="Delete", is_start=True),
                FakeUnoPortion("Text", "CTRL"),
                FakeUnoPortion("Redline", redline_type="Delete", is_start=False),
            ],
        )
    ])
    assert live_paragraph_text(para, False) is None


def test_visible_point_in_paragraph():
    from plugin.doc.text_helpers import visible_point_in_paragraph
    from tests.testing_utils import FakeUnoPara, FakeUnoPortion

    class _Point:
        def __init__(self, label: str) -> None:
            self.label = label
            self.steps = 0

    class _Cursor:
        def __init__(self, point: _Point) -> None:
            self.label = point.label
            self.steps = point.steps

        def goRight(self, n: int, _expand: bool) -> bool:
            self.steps += n
            return True

    class _PosPortion(FakeUnoPortion):
        def __init__(self, ptype: str, text: str = "", *, start: str = "", end: str = "", **kw):
            super().__init__(ptype, text, **kw)
            self._start = _Point(start)
            self._end = _Point(end)

        def getStart(self) -> _Point:
            return self._start

        def getEnd(self) -> _Point:
            return self._end

    class _PosPara(FakeUnoPara):
        def __init__(self, portions):
            super().__init__(portions)
            self._start = _Point("para_start")
            self._end = _Point("para_end")

        def getStart(self) -> _Point:
            return self._start

        def getEnd(self) -> _Point:
            return self._end

    p_text1 = _PosPortion("Text", "Line ", start="t1_start", end="t1_end")
    p_del_s = _PosPortion("Redline", redline_type="Delete", is_start=True)
    p_struck = _PosPortion("Text", "OLD ", start="del_start", end="del_end")
    p_del_e = _PosPortion("Redline", redline_type="Delete", is_start=False)
    p_text3 = _PosPortion("Text", "2 match More", start="t3_start", end="t3_end")
    para = _PosPara([p_text1, p_del_s, p_struck, p_del_e, p_text3])

    fake_text = MagicMock()
    fake_text.createTextCursorByRange.side_effect = lambda pt: _Cursor(pt)
    for pt in (p_text1._start, p_text1._end, p_text3._start, p_text3._end, para._start, para._end):
        pt.getText = lambda ft=fake_text: ft  # type: ignore[attr-defined]

    pos_12, off_12 = visible_point_in_paragraph(para, 12, opened=False, at_end=True)
    assert (pos_12.label, pos_12.steps, off_12) == ("t3_start", 7, 12)

    pos_5_end, off_5_end = visible_point_in_paragraph(para, 5, opened=False, at_end=True)
    assert (pos_5_end.label, pos_5_end.steps, off_5_end) == ("t1_start", 5, 5)

    pos_5_start, off_5_start = visible_point_in_paragraph(para, 5, opened=False, at_end=False)
    assert (pos_5_start.label, pos_5_start.steps, off_5_start) == ("t3_start", 0, 5)

    field_p = _PosPortion("TextField", "Ann Lee", start="f_start", end="f_end")
    field_para = _PosPara([field_p])
    assert visible_point_in_paragraph(field_para, 3, opened=False, at_end=False)[0].label == "f_start"
    assert visible_point_in_paragraph(field_para, 3, opened=False, at_end=False)[1] == 0
    assert visible_point_in_paragraph(field_para, 3, opened=False, at_end=True)[0].label == "f_end"
    assert visible_point_in_paragraph(field_para, 3, opened=False, at_end=True)[1] == 7

    assert visible_point_in_paragraph(para, 999, opened=False, at_end=True)[0].label == "para_end"


def test_get_selection_text_writer_none_and_disposal():
    from plugin.doc.text_helpers import get_selection_text
    from plugin.framework.errors import DocumentDisposedError

    model = MagicMock()
    model.supportsService.side_effect = lambda svc: svc == "com.sun.star.text.TextDocument"
    controller = MagicMock()
    model.getCurrentController.return_value = controller

    with patch("plugin.doc.text_helpers.selected_text_range", return_value=None):
        assert get_selection_text(model) is None

    with patch("plugin.doc.text_helpers.selected_text_range", return_value=MagicMock()):
        with patch("plugin.doc.text_helpers.visible_range_text", side_effect=DocumentDisposedError("gone")):
            with pytest.raises(DocumentDisposedError):
                get_selection_text(model)


def test_get_selection_text_raw_disposed_propagates():
    class _DisposedSelection:
        def __getattr__(self, name):
            raise DisposedException("selection gone")

    calc_model = mark_calc(MagicMock())
    calc_controller = MagicMock()
    calc_controller.getSelection.return_value = _DisposedSelection()
    calc_model.getCurrentController.return_value = calc_controller

    with pytest.raises(DocumentDisposedError):
        get_selection_text(calc_model)

    writer_model = MagicMock()
    writer_model.supportsService.side_effect = lambda svc: svc == "com.sun.star.text.TextDocument"
    writer_controller = MagicMock()
    writer_controller.getSelection.return_value = _DisposedSelection()
    writer_model.getCurrentController.return_value = writer_controller

    with pytest.raises(DocumentDisposedError):
        get_selection_text(writer_model)


class _MultiStatesCursor:
    """Range that supports XMultiPropertyStates (the normal LibreOffice text cursor)."""

    def __init__(self):
        self.cleared = None

    def setPropertiesToDefault(self, names):
        self.cleared = tuple(names)


class _SingleStateCursor:
    """Range without the multi variant — exercises the one-at-a-time fallback."""

    def __init__(self, unsupported=()):
        self.cleared = []
        self._unsupported = set(unsupported)

    def setPropertyToDefault(self, name):
        if name in self._unsupported:
            raise RuntimeError("unsupported property: %s" % name)
        self.cleared.append(name)


def test_clear_direct_paragraph_properties_uses_multi_variant():
    from plugin.doc import text_helpers as th

    cursor = _MultiStatesCursor()
    cleared = th.reset_properties_to_default(cursor, th.CLEARABLE_PARA_PROPERTIES)

    assert cursor.cleared == th.CLEARABLE_PARA_PROPERTIES
    assert cleared == list(th.CLEARABLE_PARA_PROPERTIES)


def test_clear_direct_paragraph_properties_falls_back_one_at_a_time():
    from plugin.doc import text_helpers as th

    cursor = _SingleStateCursor(unsupported={"ParaSplit"})
    cleared = th.reset_properties_to_default(cursor, th.CLEARABLE_PARA_PROPERTIES)

    assert "ParaLeftMargin" in cleared and "ParaFirstLineIndent" in cleared
    assert "ParaSplit" not in cleared  # reported honestly as not cleared


def test_reset_properties_to_default_is_a_noop_on_empty_names():
    from plugin.doc import text_helpers as th

    cursor = _MultiStatesCursor()
    assert th.reset_properties_to_default(cursor, ()) == []
    assert cursor.cleared is None  # never call UNO with an empty set


def test_reset_properties_to_default_takes_the_caller_s_names():
    """The clear is scoped by the caller — only the passed property names are reset."""
    from plugin.doc import text_helpers as th

    names = ("CharFontName", "CharFontNameAsian", "CharFontNameComplex", "CharHeight")
    cursor = _MultiStatesCursor()
    th.reset_properties_to_default(cursor, names)

    assert cursor.cleared == names


@pytest.mark.parametrize(("state_value", "expected_calls"), [("DIRECT_VALUE", 1), ("DEFAULT_VALUE", 0)])
def test_clear_direct_numbering_clears_direct_only(state_value, expected_calls):
    from plugin.doc.text_helpers import clear_direct_numbering

    para = MagicMock()
    para.getPropertyState.return_value = MagicMock(value=state_value)
    cursor = MagicMock()
    cursor.createEnumeration.return_value = FakeUnoEnum([para])

    clear_direct_numbering(cursor)

    if expected_calls:
        cursor.setPropertyValue.assert_called_once_with("NumberingRules", None)
    else:
        cursor.setPropertyValue.assert_not_called()


def test_reset_direct_char_formatting_reads_language_from_start():
    from plugin.doc.text_helpers import reset_direct_char_formatting

    def _prop(name, attrs=0):
        p = MagicMock()
        p.Name = name
        p.Attributes = attrs
        return p

    info = MagicMock()
    info.getProperties.return_value = [_prop("CharWeight"), _prop("CharLocale"), _prop("ParaAdjust")]

    start_langs = {"CharLocale": "pt-PT", "CharLocaleAsian": "ja-JP", "CharLocaleComplex": "ar-SA"}
    at_start = MagicMock()
    at_start.getPropertyValue.side_effect = lambda name: start_langs[name]

    cursor_vals = {"CharLocale": None, "CharLocaleAsian": None, "CharLocaleComplex": None}

    def _cursor_get(name):
        return cursor_vals[name]

    def _cursor_set(name, val):
        assert val is not None
        cursor_vals[name] = val

    cursor = MagicMock()
    cursor.getPropertySetInfo.return_value = info
    cursor.getPropertyValue.side_effect = _cursor_get
    cursor.setPropertyValue.side_effect = _cursor_set
    cursor.getText.return_value.createTextCursorByRange.return_value = at_start

    reset_direct_char_formatting(cursor)

    cursor.setPropertiesToDefault.assert_called_once_with(("CharWeight", "CharLocale"))
    assert cursor_vals == start_langs


def test_strikes_paragraph_false_when_anchored_content_present():
    from plugin.doc.text_helpers import DeletionState, visible_portions

    def _marker(is_start: bool):
        p = MagicMock()
        p.getPropertyValue.side_effect = lambda name: (
            "Redline" if name == "TextPortionType"
            else ("Delete" if name == "RedlineType" else is_start)
        )
        return p

    def _text(s: str):
        p = MagicMock()
        p.getPropertyValue.side_effect = lambda name: "Text" if name == "TextPortionType" else None
        p.getString.return_value = s
        return p

    portions = [_marker(True), _text("struck"), _marker(False)]
    p_enum = MagicMock()
    p_enum.hasMoreElements.side_effect = [True, True, True, False]
    p_enum.nextElement.side_effect = portions

    content_enum = MagicMock()
    content_enum.hasMoreElements.return_value = True

    para = MagicMock()
    para.createEnumeration.return_value = p_enum
    para.createContentEnumeration.return_value = content_enum
    para.getString.return_value = "struck"

    state = DeletionState()
    list(visible_portions(para, state=state))
    assert state.strikes_paragraph(para, False) is False
def test_reset_direct_char_formatting_uses_given_language():
    from plugin.doc.text_helpers import reset_direct_char_formatting

    def _prop(name, attrs=0):
        p = MagicMock()
        p.Name = name
        p.Attributes = attrs
        return p

    info = MagicMock()
    info.getProperties.return_value = [_prop("CharWeight"), _prop("CharLocale")]

    at_start = MagicMock()
    at_start.getPropertyValue.side_effect = lambda name: {"CharLocale": "en-US", "CharLocaleAsian": "", "CharLocaleComplex": ""}[name]

    cursor_vals = {"CharLocale": None, "CharLocaleAsian": None, "CharLocaleComplex": None}

    def _cursor_set(name, val):
        cursor_vals[name] = val

    cursor = MagicMock()
    cursor.getPropertySetInfo.return_value = info
    cursor.getPropertyValue.side_effect = lambda name: cursor_vals[name]
    cursor.setPropertyValue.side_effect = _cursor_set
    cursor.getText.return_value.createTextCursorByRange.return_value = at_start

    given = {"CharLocale": "fr-FR", "CharLocaleAsian": "zh-CN", "CharLocaleComplex": "he-IL"}
    reset_direct_char_formatting(cursor, given)

    assert cursor_vals == given
    at_start.getPropertyValue.assert_not_called()


def test_strikes_paragraph_tracks_struck_inline_frame_only():
    from plugin.doc.text_helpers import DeletionState, visible_portions

    def _marker(is_start: bool):
        p = MagicMock()
        p.getPropertyValue.side_effect = lambda name: (
            "Redline" if name == "TextPortionType"
            else ("Delete" if name == "RedlineType" else is_start)
        )
        return p

    def _frame():
        p = MagicMock()
        p.getPropertyValue.side_effect = lambda name: "Frame" if name == "TextPortionType" else None
        p.getString.return_value = ""
        return p

    def _run(portions, *, opened: bool) -> bool:
        p_enum = MagicMock()
        p_enum.hasMoreElements.side_effect = [True] * len(portions) + [False]
        p_enum.nextElement.side_effect = portions
        para = MagicMock()
        para.createEnumeration.return_value = p_enum
        para.createContentEnumeration.return_value.hasMoreElements.return_value = False
        para.getString.return_value = ""
        state = DeletionState(in_delete=opened)
        list(visible_portions(para, state=state))
        return state.strikes_paragraph(para, opened)

    # [Frame, end marker] inside an open deletion: inline image is struck.
    assert _run([_frame(), _marker(False)], opened=True) is True
    # [end marker, Frame]: inline image is live.
    assert _run([_marker(False), _frame()], opened=True) is False


def test_visible_portions_yields_kept_frame_inside_deletion():
    from plugin.doc.text_helpers import DeletionState, visible_portions

    def _marker(is_start: bool):
        p = MagicMock()
        p.getPropertyValue.side_effect = lambda name: (
            "Redline" if name == "TextPortionType"
            else ("Delete" if name == "RedlineType" else (False if name == "IsCollapsed" else is_start))
        )
        return p

    kept_frame = MagicMock()
    kept_frame.getPropertyValue.side_effect = lambda name: "Frame" if name == "TextPortionType" else None
    removed_frame = MagicMock()
    removed_frame.getPropertyValue.side_effect = lambda name: "Frame" if name == "TextPortionType" else None

    portions = [_marker(True), kept_frame, removed_frame, _marker(False)]
    p_enum = MagicMock()
    p_enum.hasMoreElements.side_effect = [True] * len(portions) + [False]
    p_enum.nextElement.side_effect = portions

    para = MagicMock()
    para.createEnumeration.return_value = p_enum
    para.createContentEnumeration.return_value.hasMoreElements.return_value = False

    deletions = MagicMock()
    deletions.keeps_frame.side_effect = lambda portion: portion is kept_frame

    state = DeletionState()
    got = list(visible_portions(para, state=state, deletions=deletions))
    assert got == [(kept_frame, "")]
    assert state.para_live is True
    assert state.para_frame is True
    assert state.strikes_paragraph(para, False) is False


@pytest.mark.parametrize(
    "names, expected",
    [
        # SwXTextField: provider name, its textfield. spelling, TextContent.
        (
            ("com.sun.star.text.TextField.DocInfo.Title", "com.sun.star.text.textfield.docinfo.Title", "com.sun.star.text.TextContent"),
            "com.sun.star.text.textfield.docinfo.Title",
        ),
        # editeng fields (Calc, Draw) report the capital-T TextField service only.
        (("com.sun.star.text.TextField", "com.sun.star.text.TextContent"), ""),
    ],
)
def test_textfield_service_name(names, expected):
    field = MagicMock()
    field.getSupportedServiceNames.return_value = names
    assert textfield_service_name(field) == expected


def test_tracked_deletions_text_of_normalizes_crlf():
    from plugin.doc.text_helpers import TrackedDeletions

    doc = MagicMock()
    doc.getRedlines.return_value.hasElements.return_value = False
    text_range = MagicMock()
    text_range.getString.return_value = "First line\r\nSecond line\rThird line"

    assert TrackedDeletions(doc).text_of(text_range) == "First line\nSecond line\nThird line"


def test_redline_endpoints_swaps_reversed_on_lo_below_26_2():
    from plugin.doc.text_helpers import redline_endpoints

    text = MagicMock()
    text.compareRegionStarts.side_effect = lambda a, b: -1 if a is end_anchor else 1
    start = MagicMock()
    start.getText.return_value = text
    start.supportsService.return_value = False
    end_anchor = MagicMock()
    end_anchor.getText.return_value = text
    end_table = MagicMock()
    end_table.supportsService.side_effect = lambda s: s == "com.sun.star.text.TextTable"
    end_table.getAnchor.return_value = end_anchor

    rl = MagicMock()
    rl.getPropertyValue.side_effect = lambda p: end_table if p == "RedlineStart" else start

    with patch("plugin.doc.text_helpers.lo_version_below", return_value=True):
        got_start, got_end = redline_endpoints(rl)
    assert got_start is start
    assert got_end is end_table

    with patch("plugin.doc.text_helpers.lo_version_below", return_value=False):
        got_start, got_end = redline_endpoints(rl)
    assert got_start is end_table
    assert got_end is start


_REDLINE_ENDPOINT_PROPS = frozenset({"RedlineStart", "RedlineEnd"})
ROOT = Path(__file__).resolve().parents[2]


def _find_redline_endpoint_reads(tree: ast.AST, rel: str) -> list[str]:
    """Return ``rel:lineno:scope`` for any RedlineStart/RedlineEnd read outside redline_endpoints.

    LO < 26.2 can return the pair reversed and endpoints can be SwXTextTable/SwXTextSection,
    so callers must read via ``redline_endpoints`` / ``redline_bounds``.
    """
    offenders: list[str] = []

    def _visit(node: ast.AST, scope: list[str]) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                _visit(child, [*scope, child.name])
                continue
            is_prop_const = (
                isinstance(child, ast.Constant)
                and isinstance(child.value, str)
                and child.value in _REDLINE_ENDPOINT_PROPS
            )
            is_prop_attr = isinstance(child, ast.Attribute) and child.attr in _REDLINE_ENDPOINT_PROPS
            if is_prop_const or is_prop_attr:
                allowed = rel == "plugin/doc/text_helpers.py" and bool(scope) and scope[0] == "redline_endpoints"
                if not allowed:
                    qual = ".".join(scope) or "<module>"
                    offenders.append(f"{rel}:{child.lineno}:{qual}")
            _visit(child, scope)

    _visit(tree, [])
    return offenders


def test_redline_endpoints_only_reader_in_plugin():
    offenders: list[str] = []
    for path in sorted((ROOT / "plugin").rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        if rel.startswith(("plugin/contrib/", "plugin/lib/")):
            continue
        source = path.read_text(encoding="utf-8")
        if not any(prop in source for prop in _REDLINE_ENDPOINT_PROPS):
            continue
        offenders.extend(_find_redline_endpoint_reads(ast.parse(source, filename=rel), rel))
    assert offenders == [], (
        "Read RedlineStart/RedlineEnd through plugin.doc.text_helpers.redline_endpoints "
        f"(LO < 26.2 can return the pair reversed, and endpoints can be tables/sections): {offenders}"
    )


def test_find_redline_endpoint_reads_catches_outside_redline_endpoints():
    bad_src = (
        'PROP = "RedlineStart"\n'
        "def f(rl):\n"
        '    return rl.getPropertyValue("RedlineEnd"), rl.RedlineStart\n'
    )
    hits = _find_redline_endpoint_reads(ast.parse(bad_src), "plugin/writer/tracking.py")
    assert len(hits) == 3

    good_src = (
        "def redline_endpoints(rl):\n"
        '    return rl.getPropertyValue("RedlineStart"), rl.getPropertyValue("RedlineEnd")\n'
    )
    assert _find_redline_endpoint_reads(ast.parse(good_src), "plugin/doc/text_helpers.py") == []
    assert len(_find_redline_endpoint_reads(ast.parse(good_src), "plugin/writer/tracking.py")) == 2


def test_deletion_state_begin_end_paragraph_tracks_live_lead_merge():
    from plugin.doc.text_helpers import DeletionState, visible_portions
    from tests.testing_utils import FakeUnoPara, FakeUnoPortion

    # 1. Leading wholly struck paragraph (lead_live=False) does not merge the next paragraph.
    state = DeletionState()
    p_del = FakeUnoPara([FakeUnoPortion("Redline", redline_type="Delete", is_start=True), FakeUnoPortion("Text", "gone")])
    p_next = FakeUnoPara([FakeUnoPortion("Redline", redline_type="Delete", is_start=False), FakeUnoPortion("Text", "keep")])
    opened0, merged0 = state.begin_paragraph()
    assert (opened0, merged0) == (False, False)
    list(visible_portions(p_del, state=state))
    state.end_paragraph(merged0)
    opened1, merged1 = state.begin_paragraph()
    assert (opened1, merged1) == (True, False)
    list(visible_portions(p_next, state=state))
    state.end_paragraph(merged1)

    # 2. Live-lead deletion merges the continuation, and a chained second deletion in that
    #    continuation with no intervening live text preserves lead_live for the third paragraph.
    p_host = FakeUnoPara([FakeUnoPortion("Text", "host"), FakeUnoPortion("Redline", redline_type="Delete", is_start=True), FakeUnoPortion("Text", "d1")])
    p_chain = FakeUnoPara([
        FakeUnoPortion("Redline", redline_type="Delete", is_start=False),
        FakeUnoPortion("Redline", redline_type="Delete", is_start=True),
        FakeUnoPortion("Text", "d2"),
    ])
    p_tail = FakeUnoPara([FakeUnoPortion("Redline", redline_type="Delete", is_start=False), FakeUnoPortion("Text", "tail")])

    opened_h, merged_h = state.begin_paragraph()
    assert (opened_h, merged_h) == (False, False)
    list(visible_portions(p_host, state=state))
    state.end_paragraph(merged_h)

    opened_c, merged_c = state.begin_paragraph()
    assert (opened_c, merged_c) == (True, True)
    list(visible_portions(p_chain, state=state))
    state.end_paragraph(merged_c)

    opened_t, merged_t = state.begin_paragraph()
    assert (opened_t, merged_t) == (True, True)
    assert [chunk for _p, chunk in visible_portions(p_tail, state=state)] == ["tail"]
    state.end_paragraph(merged_t)


def test_go_left_steps_in_chunks():
    from plugin.doc.text_helpers import _GO_RIGHT_CHUNK, go_left

    cursor = MagicMock()
    cursor.goLeft.return_value = True
    assert go_left(cursor, _GO_RIGHT_CHUNK + 5, False) is True
    assert [c.args for c in cursor.goLeft.call_args_list] == [(_GO_RIGHT_CHUNK, False), (5, False)]


def test_open_enumeration_absent_vs_failed():
    from plugin.doc.text_helpers import FAILED, open_enumeration

    class _NoEnum:
        pass

    class _Raises:
        def createEnumeration(self):
            raise RuntimeError("range has no mark (table?)")

    class _Closed:
        def createEnumeration(self):
            raise DisposedException("closed")

    assert open_enumeration(_NoEnum()) is None
    assert open_enumeration(_Raises()) is FAILED
    with pytest.raises(DocumentDisposedError):
        open_enumeration(_Closed())


def _failing_enum_range(exc: Exception) -> MagicMock:
    class _FailingEnum:
        def hasMoreElements(self):
            raise exc

    text_range = MagicMock()
    text_range.getText.return_value.compareRegionStarts.return_value = 0
    text_range.createEnumeration.return_value = _FailingEnum()
    return text_range


def test_range_contains_table_closed_document_raises():
    from plugin.doc.text_helpers import range_contains_table

    text_range = _failing_enum_range(DisposedException("closed"))
    with pytest.raises(DocumentDisposedError):
        range_contains_table(text_range)


def test_range_contains_table_walk_failure_refuses():
    from plugin.doc.text_helpers import range_contains_table

    text_range = _failing_enum_range(RuntimeError("broken"))
    assert range_contains_table(text_range) is True


@pytest.mark.parametrize(
    ("name", "value", "expected"),
    [
        ("CharComplexColor", MagicMock(), True),
        ("CharBottomBorderComplexColor", None, False),
        ("CharColor", -1, False),
        ("CharLocale", MagicMock(), False),
    ],
)
def test_char_value_compares_by_identity(name, value, expected):
    from plugin.doc.text_helpers import char_value_compares_by_identity

    assert char_value_compares_by_identity(name, value) is expected


class _MiniPara:
    def __init__(self, text: str, *, style: str = "Standard", anchored: bool = False) -> None:
        self.text = text
        self.style = style
        self.anchored = anchored
        self.owner = None

    def supportsService(self, svc: str) -> bool:
        return svc == "com.sun.star.text.Paragraph"

    def createContentEnumeration(self, _svc: str) -> FakeUnoEnum:
        return FakeUnoEnum([object()] if self.anchored else [])

    def getPropertyValue(self, name: str) -> str:
        assert name == "ParaStyleName"
        return self.style

    def setPropertyValue(self, name: str, value: str) -> None:
        assert name == "ParaStyleName"
        self.style = value

    def getStart(self):
        return (self, 0)

    def getEnd(self):
        return (self, len(self.text))

    def dispose(self) -> None:
        if self.owner is not None:
            self.owner.paras.remove(self)


class _MiniText:
    """In-memory multi-paragraph XText fake enforcing IsSelectFrameAnchoredAtPara deletion rules."""

    def __init__(self, paras: list[_MiniPara]) -> None:
        self.paras = paras
        for p in paras:
            p.owner = self
        self.ops: list[str] = []

    def _index_of(self, para: _MiniPara) -> int:
        return self.paras.index(para)

    def _resolve(self, pos) -> tuple[int, int]:
        if isinstance(pos, _MiniCursor):
            return pos.start
        para, off = pos
        return (self._index_of(para), off)

    def getStart(self):
        return (self.paras[0], 0)

    def getEnd(self):
        return (self.paras[-1], len(self.paras[-1].text))

    def compareRegionStarts(self, a, b) -> int:
        pa, pb = self._resolve(a), self._resolve(b)
        return 1 if pa < pb else (0 if pa == pb else -1)

    def createEnumeration(self) -> FakeUnoEnum:
        return FakeUnoEnum(list(self.paras))

    def createTextCursorByRange(self, rng):
        if isinstance(rng, _MiniCursor):
            return _MiniCursor(self, rng.start, rng.end)
        if isinstance(rng, tuple):
            pos = self._resolve(rng)
            return _MiniCursor(self, pos, pos)
        return _MiniCursor(self, self._resolve(rng.getStart()), self._resolve(rng.getEnd()))

    def insertControlCharacter(self, pos, _ctrl: int, _absorb: bool) -> None:
        p_idx, off = self._resolve(pos)
        para = self.paras[p_idx]
        tail_style = "Text body" if para.style == "Heading 1" else para.style
        if off == 0:
            # Splitting at offset 0 switches the surviving node to FollowStyle.
            new_para = _MiniPara("", style=para.style, anchored=False)
            new_para.owner = self
            para.style = tail_style
            self.paras.insert(p_idx, new_para)
        else:
            new_para = _MiniPara(para.text[off:], style=tail_style, anchored=False)
            new_para.owner = self
            para.text = para.text[:off]
            self.paras.insert(p_idx + 1, new_para)
        self.ops.append(f"break@{p_idx}:{off}")

    def delete_span(self, start: tuple[int, int], end: tuple[int, int]) -> None:
        s_p, s_o = start
        e_p, e_o = end
        if start == end:
            return
        self.ops.append(f"del@{s_p}:{s_o}-{e_p}:{e_o}")
        at_sec_start = s_p == 0 and s_o == 0
        at_sec_end = e_p == len(self.paras) - 1 and e_o == len(self.paras[-1].text)
        not_backspace = not (s_p + 1 == e_p and e_o == 0 and s_o == len(self.paras[s_p].text))
        for idx in range(s_p, e_p + 1):
            p = self.paras[idx]
            left = (s_p < idx) or (
                s_p == idx and ((s_p != e_p and s_o == 0 and not_backspace) or (at_sec_start and at_sec_end))
            )
            right = (idx < e_p) or (
                idx == e_p and ((e_p != s_p and e_o == len(p.text) and not_backspace) or (at_sec_end and at_sec_start))
            )
            if left and right:
                p.anchored = False
        if s_p == e_p:
            p = self.paras[s_p]
            p.text = p.text[:s_o] + p.text[e_o:]
        else:
            kept_anchor = any(self.paras[i].anchored for i in range(s_p, e_p + 1))
            self.paras[s_p].text = self.paras[s_p].text[:s_o] + self.paras[e_p].text[e_o:]
            self.paras[s_p].anchored = kept_anchor
            del self.paras[s_p + 1 : e_p + 1]


class _MiniCursor:
    def __init__(self, text: _MiniText, start: tuple[int, int], end: tuple[int, int]) -> None:
        self._text = text
        self._start_ref = (text.paras[start[0]], start[1])
        self._end_ref = (text.paras[end[0]], end[1])

    @property
    def start(self) -> tuple[int, int]:
        return (self._text._index_of(self._start_ref[0]), self._start_ref[1])

    @start.setter
    def start(self, pos: tuple[int, int]) -> None:
        self._start_ref = (self._text.paras[pos[0]], pos[1])

    @property
    def end(self) -> tuple[int, int]:
        return (self._text._index_of(self._end_ref[0]), self._end_ref[1])

    @end.setter
    def end(self, pos: tuple[int, int]) -> None:
        self._end_ref = (self._text.paras[pos[0]], pos[1])

    def getText(self) -> _MiniText:
        return self._text

    def getStart(self):
        return self._start_ref

    def getEnd(self):
        return self._end_ref

    def isCollapsed(self) -> bool:
        return self.start == self.end

    def gotoStartOfParagraph(self, expand: bool) -> bool:
        pos = (self.start[0], 0)
        self.start = pos
        if not expand:
            self.end = pos
        return True

    def gotoEndOfParagraph(self, expand: bool) -> bool:
        p_idx = self.end[0]
        pos = (p_idx, len(self._text.paras[p_idx].text))
        self.end = pos
        if not expand:
            self.start = pos
        return True

    def gotoRange(self, other, expand: bool) -> None:
        pos = self._text._resolve(other.getEnd() if isinstance(other, _MiniCursor) else other)
        if expand:
            self.end = pos
        else:
            self.start = self.end = pos

    def goLeft(self, n: int, expand: bool) -> bool:
        assert n == 1
        p_idx, off = self.start
        if off > 0:
            new_pos = (p_idx, off - 1)
        elif p_idx > 0:
            new_pos = (p_idx - 1, len(self._text.paras[p_idx - 1].text))
        else:
            return False
        self.start = new_pos
        if not expand:
            self.end = new_pos
        return True

    def goRight(self, n: int, expand: bool) -> bool:
        assert n == 1
        p_idx, off = self.end
        if off < len(self._text.paras[p_idx].text):
            new_pos = (p_idx, off + 1)
        elif p_idx + 1 < len(self._text.paras):
            new_pos = (p_idx + 1, 0)
        else:
            return False
        self.end = new_pos
        if not expand:
            self.start = new_pos
        return True

    def setString(self, value: str) -> None:
        assert value == ""
        self._text.delete_span(self.start, self.end)
        self.end = self.start

    def createEnumeration(self) -> FakeUnoEnum:
        return FakeUnoEnum(self._text.paras[self.start[0] : self.end[0] + 1])


def test_guard_whole_text_and_clear_keeping_para_objects():
    from plugin.doc.text_helpers import (
        clear_range_keeping_para_objects,
        drop_guard_paragraph,
        guard_whole_text,
    )

    # Whole multi-paragraph text with AT_PARAGRAPH object on first paragraph: guard + clear keeps it.
    text = _MiniText([_MiniPara("Line1", anchored=True), _MiniPara("Line2")])
    whole = _MiniCursor(text, (0, 0), (1, 5))
    clamped, guard = guard_whole_text(text, whole)
    assert guard is not None
    assert clamped.start == (0, 0) and clamped.end == (1, 5)
    clear_range_keeping_para_objects(text, clamped)
    # Guard paragraph holds the last slot; dropping it on an empty text keeps the object.
    drop_guard_paragraph(text, guard)
    assert len(text.paras) == 1
    assert text.paras[0].text == ""
    assert text.paras[0].anchored is True

    # Whole one-paragraph Heading 1 text emptied to "" keeps both the object and Heading 1 style.
    solo = _MiniText([_MiniPara("Heading", style="Heading 1", anchored=True)])
    solo_rng = _MiniCursor(solo, (0, 0), (0, 7))
    solo_clamped, solo_guard = guard_whole_text(solo, solo_rng)
    assert solo_guard is not None
    solo_clamped.setString("")
    drop_guard_paragraph(solo, solo_guard)
    assert len(solo.paras) == 1
    assert solo.paras[0].anchored is True
    assert solo.paras[0].style == "Heading 1"

    # Without an AT_PARAGRAPH object or on a partial range, guard_whole_text returns None.
    plain = _MiniText([_MiniPara("Line1"), _MiniPara("Line2")])
    assert guard_whole_text(plain, _MiniCursor(plain, (0, 0), (1, 5)))[1] is None
    anchored_partial = _MiniText([_MiniPara("Line1", anchored=True), _MiniPara("Line2")])
    assert guard_whole_text(anchored_partial, _MiniCursor(anchored_partial, (0, 0), (0, 5)))[1] is None
