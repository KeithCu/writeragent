# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for plain-text format-preserving replace."""

import difflib
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from plugin.tests.testing_utils import FakeUnoEnum, FakeUnoPara, mock_portion


def test_text_runs_redline_handling():
    from plugin.writer.format_preserving_replace import _text_runs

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

    assert [r.getString() for r in _text_runs(rng)[0]] == ["a", "b"]


def test_text_runs_beside_objects_points_after_first_at_character_object():
    from plugin.writer.format_preserving_replace import _text_runs

    def _frame(anchor: str | None) -> MagicMock:
        if anchor is None:
            return mock_portion("Frame", contents=[])
        obj = MagicMock()
        obj.getPropertyValue.side_effect = lambda k: SimpleNamespace(value=anchor) if k == "AnchorType" else None
        return mock_portion("Frame", contents=[obj])

    def _range(*paras: FakeUnoPara) -> MagicMock:
        rng = MagicMock()
        rng.createEnumeration.side_effect = lambda: FakeUnoEnum(list(paras))
        return rng

    two_at = _range(
        FakeUnoPara([
            mock_portion("Text", "ab"),
            _frame("AT_CHARACTER"),
            mock_portion("Text", "cd"),
            _frame("AT_CHARACTER"),
            mock_portion("Text", "ef"),
        ])
    )
    runs, after = _text_runs(two_at, beside_objects=True)
    assert [r.getString() for r in runs] == ["ab", "cd", "ef"]
    assert after == 0

    as_only = _range(FakeUnoPara([mock_portion("Text", "ab"), _frame("AS_CHARACTER"), mock_portion("Text", "cd")]))
    runs, after = _text_runs(as_only, beside_objects=True)
    assert [r.getString() for r in runs] == ["ab", "cd"]
    assert after is None

    at_start = _range(FakeUnoPara([_frame("AT_CHARACTER"), mock_portion("Text", "ab")]))
    runs, after = _text_runs(at_start, beside_objects=True)
    assert [r.getString() for r in runs] == ["ab"]
    assert after is None

    at_end = _range(FakeUnoPara([mock_portion("Text", "ab"), _frame("AT_CHARACTER")]))
    runs, after = _text_runs(at_end, beside_objects=True)
    assert [r.getString() for r in runs] == ["ab"]
    assert after is None

    two_paras = _range(
        FakeUnoPara([mock_portion("Text", "ab"), _frame("AT_CHARACTER")]),
        FakeUnoPara([mock_portion("Text", "cd")]),
    )
    runs, after = _text_runs(two_paras, beside_objects=True)
    assert [r.getString() for r in runs] == ["ab", "cd"]
    assert after is None

    assert _text_runs(two_at, beside_objects=False) == ([], None)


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

    import plugin.writer.format_preserving_replace as fmt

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

    import plugin.writer.format_preserving_replace as fmt

    text = _FakeText()
    target = _FakeRange(text)
    with patch("plugin.writer.record_changes.is_recording_changes", return_value=True):
        fmt.replace_preserving_format(object(), target, "NEW TEXT")  # in_undo_context defaults to False

    assert text.cursor.getString() == "NEW TEXT"  # single atomic replace
    assert text.inserts == []                     # no delete-then-insert two-step at all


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
    from plugin.writer import format_preserving_replace as hi, record_changes

    cursor = _FakeReplaceCursor(go_right_fn=go_right_fn)
    text = _FakeReplaceText(cursor)
    with patch.object(record_changes, "is_recording_changes", return_value=False):
        with pytest.raises(ToolExecutionError, match="did not advance"):
            hi.replace_preserving_format(MagicMock(), _FakeReplaceRange(text, old_str), new_str)
    assert cursor.writes == []
    assert text.inserts == []


def test_replace_preserving_format_equal_string_is_noop():
    from unittest.mock import MagicMock, patch
    from plugin.writer import format_preserving_replace as hi, record_changes

    text = _FakeReplaceText()
    with patch.object(record_changes, "is_recording_changes", return_value=False):
        wrote = hi.replace_preserving_format(MagicMock(), _FakeReplaceRange(text, "IDENTICAL"), "IDENTICAL")

    assert wrote is False
    assert text.cursor.moves == []
    assert text.cursor.writes == []


def test_parse_paragraph_tracks_bookmarks_without_creating_barriers():
    from plugin.writer.format_preserving_replace import _parse_paragraph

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
    from plugin.writer.format_preserving_replace import _common_affix_lengths

    assert _common_affix_lengths("abcXdef", "abcYdef") == (3, 3)
    assert _common_affix_lengths("aaa", "aaaa") == (3, 0)
    assert _common_affix_lengths("", "x") == (0, 0)


def test_plan_paragraph_edits_aligns_across_objects_and_refuses_crossing():
    from plugin.framework.errors import ToolExecutionError
    from plugin.writer.format_preserving_replace import _parse_paragraph, _plan_paragraph_edits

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
    from plugin.writer.format_preserving_replace import _parse_paragraph, _plan_paragraph_edits

    toc_bm = MagicMock()
    toc_bm.getName.return_value = "_Toc12345"
    parsed = _parse_paragraph(
        MagicMock(),
        [
            mock_portion("Bookmark", "", Bookmark=toc_bm, IsCollapsed=False, IsStart=True),
            mock_portion("Text", "Section 1: "),
            mock_portion("Text", "IMPORTANT"),
            mock_portion("Text", " terms apply"),
            mock_portion("Bookmark", "", Bookmark=toc_bm, IsCollapsed=False, IsStart=False),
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
            mock_portion("Text", "Section 1: "),
            mock_portion("Bookmark", "", Bookmark=ref_bm, IsCollapsed=False, IsStart=True),
            mock_portion("Text", "IMPORTANT"),
            mock_portion("Bookmark", "", Bookmark=ref_bm, IsCollapsed=False, IsStart=False),
            mock_portion("Text", " terms apply"),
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
    from plugin.writer.format_preserving_replace import _parse_paragraph, _plan_paragraph_edits

    # Point bookmark at the start of a deleted word inside a multi-edit rewrite refuses because
    # its own delete opcode would remove the mark, matching that deletion sent alone.
    point_bm = MagicMock()
    point_bm.getName.return_value = "_Hlk100"
    parsed_point = _parse_paragraph(
        MagicMock(),
        [
            mock_portion("Text", "The "),
            mock_portion("Bookmark", "", Bookmark=point_bm, IsCollapsed=True, IsStart=True),
            mock_portion("Text", "big dog runs"),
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
            mock_portion("Bookmark", "", Bookmark=toc_bm, IsCollapsed=False, IsStart=True),
            mock_portion("Text", "The big dog runs"),
            mock_portion("Bookmark", "", Bookmark=toc_bm, IsCollapsed=False, IsStart=False),
        ],
        ends_at_para_end=True,
    )
    plan = _plan_paragraph_edits(parsed_toc, "The dog runs fast")
    assert len(plan.ops) == 2
    reconstructed = plan.parsed.text
    for op in plan.ops:
        reconstructed = reconstructed[: op.i1] + op.new_sub + reconstructed[op.i2 :]
    assert reconstructed == "The dog runs fast"


def test_pair_replace_block_matches_similar_paragraphs_across_drop_and_insert():
    from plugin.writer.format_preserving_replace import _pair_replace_block

    # Dropping a heading while editing the following body pairs the body with itself.
    assert _pair_replace_block(["Scope", "This applies to X."], ["This applies to Y."]) == [(1, 0)]
    # Inserting a new line before an edited body pairs the body with itself.
    assert _pair_replace_block(["This applies to X."], ["New Heading", "This applies to Y."]) == [(0, 1)]


def test_pair_replace_block_uses_quick_ratio_above_char_cap(monkeypatch):
    from plugin.writer.format_preserving_replace import _PAIR_EXACT_RATIO_MAX_CHARS, _pair_replace_block

    orig_ratio = difflib.SequenceMatcher.ratio

    def guarded_ratio(self):
        if len(self.a) + len(self.b) > _PAIR_EXACT_RATIO_MAX_CHARS:
            raise AssertionError("SequenceMatcher.ratio called above char cap")
        return orig_ratio(self)

    monkeypatch.setattr(difflib.SequenceMatcher, "ratio", guarded_ratio)
    body = "The party agrees to deliver the goods on time. " * 64  # ~3,000 chars
    assert len(body) > _PAIR_EXACT_RATIO_MAX_CHARS
    assert _pair_replace_block(["Scope", body], [body[:-1] + "Y"]) == [(1, 0)]


@pytest.mark.parametrize(
    ("para_texts", "new_text", "expected"),
    [
        pytest.param(
            ["Title one", "The clause body says hello.", "Sub heading"],
            "Title One\nThe clause body says goodbye.\nSub Heading",
            ({0: "Title One", 1: "The clause body says goodbye.", 2: "Sub Heading"}, set(), {}),
            id="all_three_edited",
        ),
        pytest.param(
            ["Title one", "The clause body says hello.", "Sub heading"],
            "Title one\nThe clause body says goodbye.\nSub heading",
            ({1: "The clause body says goodbye."}, set(), {}),
            id="only_middle_changed",
        ),
        pytest.param(
            ["Scope", "This applies to X."],
            "This applies to Y.",
            ({1: "This applies to Y."}, {0}, {}),
            id="dropped_heading_pairs_body",
        ),
        pytest.param(
            ["First", "Second"],
            "First\nNEW\nSecond",
            ({}, set(), {1: ["NEW"]}),
            id="inserted_line",
        ),
        pytest.param(
            ["Acme Ltd\n1 Main St", "Body one."],
            "Beta Ltd\n2 Oak Ave\nBody two.",
            ({0: "Beta Ltd\n2 Oak Ave", 1: "Body two."}, set(), {}),
            id="manual_break_same_count",
        ),
        pytest.param(
            ["Acme Ltd\n1 Main St", "Body one."],
            "Beta Ltd\nBody one.",
            None,
            id="manual_break_changed_count",
        ),
    ],
)
def test_pair_paragraphs(para_texts, new_text, expected):
    from plugin.writer.format_preserving_replace import _ParaPairing, _pair_paragraphs

    got = _pair_paragraphs(para_texts, new_text)
    if expected is None:
        assert got is None
    else:
        assert got == _ParaPairing(*expected)


def test_replace_preserving_format_atomic_when_split_author_false_even_in_undo_context():
    # Configurable coloring: split_author=False forces the SINGLE atomic setString (one author -> one
    # color) even INSIDE an open undo context, where split_author=True (the default) would use the
    # two-step delete+insert for split-author coloring. The two-step is gated on BOTH flags, so turning
    # coloring off collapses every recorded replace — surgical or whole-block — to one color, still
    # all-or-nothing.
    from unittest.mock import patch

    import plugin.writer.format_preserving_replace as fmt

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

    import plugin.writer.format_preserving_replace as fmt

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


def test_check_bookmark_edit_hazard_point_bookmark_and_clipped_range():
    from plugin.framework.errors import ToolExecutionError
    from plugin.writer import format_preserving_replace

    parsed = format_preserving_replace._ParsedPara(
        para=MagicMock(),
        portions=[],
        text="abcd",
        segments=[],
        barriers=[],
        bookmarks=(format_preserving_replace._BookmarkSpan("bookmark 'BM' (Bookmark)", 2, 2),),
        ends_at_para_end=False,
    )
    for rep in ("X", "XY"):
        with pytest.raises(ToolExecutionError) as exc_info:
            format_preserving_replace._check_bookmark_edit_hazard(parsed, 0, 4, rep)
        assert exc_info.value.code == "OBJECT_IN_REPLACE_RANGE"
    format_preserving_replace._check_bookmark_edit_hazard(parsed, 0, 4, "XYZ")
    format_preserving_replace._check_bookmark_edit_hazard(parsed, 0, 4, "WXYZ")

    bm_obj = MagicMock()
    bm_obj.getName.return_value = "BM"
    clipped_parsed = format_preserving_replace._parse_paragraph(
        MagicMock(),
        [
            mock_portion("Bookmark", "", Bookmark=bm_obj, IsCollapsed=False, IsStart=True),
            mock_portion("Text", "c"),
        ],
        ends_at_para_end=False,
    )
    assert len(clipped_parsed.bookmarks) == 1
    assert clipped_parsed.bookmarks[0].whole is False
    format_preserving_replace._check_bookmark_edit_hazard(clipped_parsed, 0, 1, "")

    whole_parsed = format_preserving_replace._parse_paragraph(
        MagicMock(),
        [
            mock_portion("Bookmark", "", Bookmark=bm_obj, IsCollapsed=False, IsStart=True),
            mock_portion("Text", "cde"),
            mock_portion("Bookmark", "", Bookmark=bm_obj, IsCollapsed=False, IsStart=False),
        ],
        ends_at_para_end=False,
    )
    with pytest.raises(ToolExecutionError) as exc_info:
        format_preserving_replace._check_bookmark_edit_hazard(whole_parsed, 0, 3, "")
    assert exc_info.value.code == "OBJECT_IN_REPLACE_RANGE"


_AMBIGUOUS = "AMBIGUOUS_LINE_BREAK"


@pytest.mark.parametrize(
    ("old_text", "para_breaks", "new_text", "expected"),
    [
        pytest.param("a\none\ntwo", {1, 5}, "a\none\nTWO", "a\rone\rTWO", id="edit_last_line"),
        pytest.param("a\none\ntwo", {1, 5}, "a\none\nTWO\nthree", "a\rone\rTWO\rthree", id="insert_paragraph"),
        pytest.param("a\none\ntwo", {1, 5}, "a one two", "a one two", id="collapse_to_one_line"),
        pytest.param("a\nx\none\ntwo", {3, 7}, "a\nx\none\nTWO\nnew", "a\nx\rone\rTWO\rnew", id="keep_leading_line_break"),
        pytest.param("a\nx\none\ntwo", {3, 7}, "a\ny\none\ntwo", "a\ny\rone\rtwo", id="edit_inside_line_break"),
        pytest.param("a\nx\none", {3}, "a x one", "a x one", id="collapse_line_break_paragraph"),
        pytest.param("same\nsame\nsame", {4, 9}, "same\nsame", "same\rsame", id="drop_repeated_line"),
        pytest.param("a\nb", set(), "a\nb\nc", "a\nb\nc", id="one_paragraph_keeps_line_breaks"),
        pytest.param("a\nx\none\ntwo", {3, 7}, "A\nB\nC\none\ntwo", _AMBIGUOUS, id="ambiguous_line_count"),
        pytest.param("Acme\n1 Main\nB1\nB2", {11, 14}, "Acme\nB1\nB2", _AMBIGUOUS, id="delete_line_after_manual_break"),
        pytest.param("a\nx\none\ntwo", {3, 7}, "a\none\ntwo", _AMBIGUOUS, id="delete_soft_line"),
        pytest.param("a\nx\none", {3}, "a\nb\nx\none", _AMBIGUOUS, id="insert_beside_mixed_breaks"),
        pytest.param("a\nx\ny\nz\none", {7}, "a\nx\nb\ny\nz\none", _AMBIGUOUS, id="insert_between_line_breaks"),
    ],
)
def test_mark_paragraph_breaks(old_text: str, para_breaks: set[int], new_text: str, expected: str) -> None:
    from plugin.framework.errors import ToolExecutionError
    from plugin.writer.format_preserving_replace import _mark_paragraph_breaks

    if expected == _AMBIGUOUS:
        with pytest.raises(ToolExecutionError) as exc_info:
            _mark_paragraph_breaks(old_text, para_breaks, new_text)
        assert exc_info.value.code == _AMBIGUOUS
        return
    assert _mark_paragraph_breaks(old_text, para_breaks, new_text) == expected


def test_paragraph_break_offsets_reads_each_paragraph_once() -> None:
    """Paragraph-break offsets come from one read of each paragraph's own span.

    Characters read stay within the clipped string, which fails if a span is read from
    the range start through every later paragraph end. No wall-clock assert.
    """
    from plugin.writer.format_preserving_replace import _paragraph_break_offsets

    para_count = 40
    clip = 3
    manual_para = 5
    parts = ["abcdefghij"] * para_count
    parts[manual_para] = "abcd\nfghij"
    full = "\n".join(parts)
    starts: list[int] = []
    ends: list[int] = []
    pos = 0
    for idx, part in enumerate(parts):
        starts.append(pos)
        pos += len(part)
        ends.append(pos)
        if idx != para_count - 1:
            pos += 1

    class _Para:
        def __init__(self, start: int, end: int) -> None:
            self._start = start
            self._end = end

        def getStart(self) -> int:
            return self._start

        def getEnd(self) -> int:
            return self._end

    class _Cursor:
        def __init__(self, owner: "_Text", start: int, end: int) -> None:
            self._owner = owner
            self._start = start
            self._end = end

        def gotoRange(self, end: int, expand: bool) -> None:
            if expand:
                self._end = end

        def getString(self) -> str:
            chunk = self._owner.full[self._start : self._end]
            self._owner.chars_read += len(chunk)
            return chunk

        def createEnumeration(self) -> FakeUnoEnum:
            return FakeUnoEnum(self._owner.paras)

    class _Text:
        def __init__(self, body: str, paras: list[_Para]) -> None:
            self.full = body
            self.paras = paras
            self.chars_read = 0

        def createTextCursorByRange(self, anchor: object) -> _Cursor:
            if isinstance(anchor, int):
                return _Cursor(self, anchor, anchor)
            start = anchor.getStart()
            end = anchor.getEnd()
            return _Cursor(self, start, end)

    class _Range:
        def __init__(self, owner: _Text, start: int, end: int) -> None:
            self._owner = owner
            self._start = start
            self._end = end

        def getText(self) -> _Text:
            return self._owner

        def getStart(self) -> int:
            return self._start

        def getEnd(self) -> int:
            return self._end

    paras = [_Para(starts[i], ends[i]) for i in range(para_count)]
    text = _Text(full, paras)
    clipped = full[clip:]
    manual_at = starts[manual_para] + parts[manual_para].index("\n") - clip
    expected = {i for i, ch in enumerate(clipped) if ch == "\n"} - {manual_at}
    assert _paragraph_break_offsets(text, _Range(text, clip, len(full))) == expected
    assert text.chars_read <= len(clipped)


def test_plan_paragraph_edits_dooms_whole_note_number():
    """With a doomed list, covering a whole footnote number dooms it; partial edits and other barriers still refuse."""
    from plugin.framework.errors import ToolExecutionError
    from plugin.writer.format_preserving_replace import _parse_paragraph, _plan_paragraph_edits

    fn_portion = _FakeReplacePortion("10", "Footnote")
    p_fn = _parse_paragraph(
        object(),
        [
            _FakeReplacePortion("Price per unit", "Text"),
            fn_portion,
            _FakeReplacePortion(" (EUR)", "Text"),
        ],
    )

    doomed: list[object] = []
    plan = _plan_paragraph_edits(p_fn, "Price per unit (EUR)", doomed)
    assert doomed == [fn_portion]
    assert plan.ops == []

    # Partial edit of the note number ("10" -> "1") or insertion inside it still refuses.
    for bad in ("Price per unit1 (EUR)", "Price per unit1x0 (EUR)"):
        partial_doomed: list[object] = []
        with pytest.raises(ToolExecutionError, match="Footnote") as exc_info:
            _plan_paragraph_edits(p_fn, bad, partial_doomed)
        assert exc_info.value.code == "OBJECT_IN_REPLACE_RANGE"
        assert partial_doomed == []

    # Another barrier in the paragraph still refuses even when doomed is provided.
    p_field = _parse_paragraph(
        object(),
        [
            _FakeReplacePortion("Under Clause ", "Text"),
            _FakeReplacePortion("12.3", "TextField"),
            _FakeReplacePortion(" within ten days.", "Text"),
        ],
    )
    with pytest.raises(ToolExecutionError, match="TextField") as exc_info:
        _plan_paragraph_edits(p_field, "Under Clause 99.9 within ten days.", [])
    assert exc_info.value.code == "OBJECT_IN_REPLACE_RANGE"

    # A span covering both a Footnote and a TextField refuses naming the TextField.
    p_both = _parse_paragraph(
        object(),
        [
            _FakeReplacePortion("Alpha ", "Text"),
            _FakeReplacePortion("1", "Footnote"),
            _FakeReplacePortion(" ", "Text"),
            _FakeReplacePortion("12.3", "TextField"),
            _FakeReplacePortion(" omega.", "Text"),
        ],
    )
    both_doomed: list[object] = []
    with pytest.raises(ToolExecutionError, match="TextField") as exc_info:
        _plan_paragraph_edits(p_both, "Alpha omega.", both_doomed)
    assert exc_info.value.code == "OBJECT_IN_REPLACE_RANGE"
    assert both_doomed == []


def test_relabel_kept_notes_maps_renumbered_offsets():
    """Renumbered kept notes splice their new anchor strings into new_text right-to-left; unmapped notes stay untouched."""
    from plugin.writer.format_preserving_replace import _relabel_kept_notes

    class _FakeNote:
        def __init__(self, label: str) -> None:
            self._label = label

        def getAnchor(self) -> SimpleNamespace:
            return SimpleNamespace(getString=lambda: self._label)

    old = "Alpha1 clause and Beta2 clause."
    new = "Alpha clause and Beta2 clause."
    assert _relabel_kept_notes(old, new, [(old.index("2"), "2", _FakeNote("1"))]) == "Alpha clause and Beta1 clause."

    # Label length changes across two paragraphs splice cleanly from right to left.
    old_multi = "First1 item.\nSecond10 item and Third11 item."
    new_multi = "First item.\nSecond10 revised and Third11 item."
    kept_multi = [
        (old_multi.index("10"), "10", _FakeNote("9")),
        (old_multi.index("11"), "11", _FakeNote("10")),
    ]
    assert (
        _relabel_kept_notes(old_multi, new_multi, kept_multi)
        == "First item.\nSecond9 revised and Third10 item."
    )

    # Unchanged label or a note whose old span did not map returns new_text unchanged.
    assert _relabel_kept_notes(old, new, [(old.index("2"), "2", _FakeNote("2"))]) == new
    assert _relabel_kept_notes(old, "Alpha clause and Beta clause.", [(old.index("2"), "2", _FakeNote("1"))]) == (
        "Alpha clause and Beta clause."
    )


def test_parse_paragraph_counts_form_field_by_shown_or_range_width():
    """_parse_paragraph counts a TextFieldStartEnd glyph by default and as zero with field_glyphs=False."""
    from plugin.writer.format_preserving_replace import _parse_paragraph

    portions = [
        _FakeReplacePortion("Deliver the ", "Text"),
        _FakeReplacePortion("☐", "TextFieldStartEnd"),
        _FakeReplacePortion(" Goods now.", "Text"),
    ]

    shown = _parse_paragraph(object(), portions)
    assert shown.text == "Deliver the ☐ Goods now."
    assert len(shown.barriers) == 1
    assert (shown.barriers[0].kind, shown.barriers[0].start, shown.barriers[0].end) == ("TextFieldStartEnd", 12, 13)

    zero = _parse_paragraph(object(), portions, field_glyphs=False)
    assert zero.text == "Deliver the  Goods now."
    assert len(zero.barriers) == 1
    assert (zero.barriers[0].kind, zero.barriers[0].start, zero.barriers[0].end) == ("TextFieldStartEnd", 12, 12)


def test_plan_paragraph_edits_zero_width_form_field():
    """A zero-width TextFieldStartEnd keeps edits on either side and refuses text written at or across its offset."""
    from plugin.framework.errors import ToolExecutionError
    from plugin.writer.format_preserving_replace import _parse_paragraph, _plan_paragraph_edits

    parsed = _parse_paragraph(
        object(),
        [
            _FakeReplacePortion("Deliver the ", "Text"),
            _FakeReplacePortion("☐", "TextFieldStartEnd"),
            _FakeReplacePortion(" Goods now.", "Text"),
        ],
        field_glyphs=False,
    )

    plan_left = _plan_paragraph_edits(parsed, "Send the  Goods now.")
    assert plan_left.ops
    assert all(op.segment is parsed.segments[0] for op in plan_left.ops)

    plan_right = _plan_paragraph_edits(parsed, "Deliver the  Items now.")
    assert plan_right.ops
    assert all(op.segment is parsed.segments[1] for op in plan_right.ops)

    for bad in ("Deliver the ☒ Goods now.", "Deliver the X Goods now.", "Deliver a Products now."):
        with pytest.raises(ToolExecutionError) as exc_info:
            _plan_paragraph_edits(parsed, bad)
        assert exc_info.value.code == "OBJECT_IN_REPLACE_RANGE", bad

    # A drop-down whose chosen entry is empty is zero-width on the default parse too, and writing at its offset refuses.
    empty_dropdown = _parse_paragraph(
        object(),
        [
            _FakeReplacePortion("Deliver the ", "Text"),
            _FakeReplacePortion("", "TextFieldStartEnd"),
            _FakeReplacePortion(" Goods now.", "Text"),
        ],
    )
    with pytest.raises(ToolExecutionError) as exc_info:
        _plan_paragraph_edits(empty_dropdown, "Deliver the Yes Goods now.")
    assert exc_info.value.code == "OBJECT_IN_REPLACE_RANGE"

    # A paragraph holding only a zero-width checkbox or drop-down refuses inserts instead of taking the empty-text shortcut.
    field_only = _parse_paragraph(
        object(),
        [_FakeReplacePortion("☐", "TextFieldStartEnd")],
        field_glyphs=False,
    )
    with pytest.raises(ToolExecutionError) as exc_info:
        _plan_paragraph_edits(field_only, "X")
    assert exc_info.value.code == "OBJECT_IN_REPLACE_RANGE"


def _field_barriers(*portions: _FakeReplacePortion):
    from plugin.writer.format_preserving_replace import _joined_barriers, _parse_paragraph

    parsed = _parse_paragraph(object(), list(portions))
    return parsed.text, _joined_barriers([parsed], "TextFieldStartEnd")


def test_field_gap_texts_assigns_edits_to_the_gap_beside_each_field():
    from plugin.writer.format_preserving_replace import _field_gap_texts

    joined, fields = _field_barriers(
        _FakeReplacePortion("☐", "TextFieldStartEnd"),
        _FakeReplacePortion(" Yes", "Text"),
    )
    assert _field_gap_texts(joined, fields, "Answer: ☐ Yes") == ["Answer: ", " Yes"]
    assert _field_gap_texts(joined, fields, "☐X Yes") == ["", "X Yes"]

    joined_mid, fields_mid = _field_barriers(
        _FakeReplacePortion("Deliver the ", "Text"),
        _FakeReplacePortion("☐", "TextFieldStartEnd"),
        _FakeReplacePortion(" Goods now.", "Text"),
    )
    assert _field_gap_texts(joined_mid, fields_mid, "Send the ☐ Goods today.") == [
        "Send the ",
        " Goods today.",
    ]

    joined_two, fields_two = _field_barriers(
        _FakeReplacePortion("☐", "TextFieldStartEnd"),
        _FakeReplacePortion(" Yes ", "Text"),
        _FakeReplacePortion("☐", "TextFieldStartEnd"),
        _FakeReplacePortion(" No", "Text"),
    )
    assert _field_gap_texts(joined_two, fields_two, "☐ Yes, ☐ No!") == ["", " Yes, ", " No!"]

    joined_dd, fields_dd = _field_barriers(
        _FakeReplacePortion("Deliver the ", "Text"),
        _FakeReplacePortion("Yes", "TextFieldStartEnd"),
        _FakeReplacePortion(" Goods now.", "Text"),
    )
    assert _field_gap_texts(joined_dd, fields_dd, "Send the Yes Goods today.") == [
        "Send the ",
        " Goods today.",
    ]


def test_field_gap_texts_returns_none_when_a_field_is_left_out_or_changed():
    from plugin.writer.format_preserving_replace import _field_gap_texts

    joined_box, fields_box = _field_barriers(
        _FakeReplacePortion("Deliver the ", "Text"),
        _FakeReplacePortion("☐", "TextFieldStartEnd"),
        _FakeReplacePortion(" Goods now.", "Text"),
    )
    assert _field_gap_texts(joined_box, fields_box, "Deliver the  Goods now.") is None
    assert _field_gap_texts(joined_box, fields_box, "Deliver the X Goods now.") is None

    joined_dd, fields_dd = _field_barriers(
        _FakeReplacePortion("Deliver the ", "Text"),
        _FakeReplacePortion("Yes", "TextFieldStartEnd"),
        _FakeReplacePortion(" Goods now.", "Text"),
    )
    assert _field_gap_texts(joined_dd, fields_dd, "Deliver the No Goods now.") is None

    joined_empty, fields_empty = _field_barriers(
        _FakeReplacePortion("Deliver the ", "Text"),
        _FakeReplacePortion("", "TextFieldStartEnd"),
        _FakeReplacePortion(" Goods now.", "Text"),
    )
    assert _field_gap_texts(joined_empty, fields_empty, "Deliver the Yes Goods now.") is None


def test_field_gap_texts_refuses_ballot_box_over_checkbox():
    from plugin.framework.errors import ToolExecutionError
    from plugin.writer.format_preserving_replace import _field_gap_texts

    cases = [
        ([_FakeReplacePortion("☐", "TextFieldStartEnd"), _FakeReplacePortion(" Yes", "Text")], "☒ Yes"),
        ([_FakeReplacePortion("☐", "TextFieldStartEnd")], "☒"),
        ([_FakeReplacePortion("☒", "TextFieldStartEnd")], "☐"),
        ([_FakeReplacePortion("☐", "TextFieldStartEnd"), _FakeReplacePortion(" Yes", "Text")], "☑ Yes"),
    ]
    for portions, new_text in cases:
        joined, fields = _field_barriers(*portions)
        with pytest.raises(ToolExecutionError) as exc_info:
            _field_gap_texts(joined, fields, new_text)
        assert exc_info.value.code == "OBJECT_IN_REPLACE_RANGE", (joined, new_text)


def test_field_gap_texts_refuses_ballot_box_when_fields_cannot_be_anchored():
    from plugin.framework.errors import ToolExecutionError
    from plugin.writer.format_preserving_replace import _ObjectBarrier, _field_gap_texts

    cases = [
        (
            [
                _FakeReplacePortion("☐", "TextFieldStartEnd"),
                _FakeReplacePortion(" Yes ", "Text"),
                _FakeReplacePortion("☐", "TextFieldStartEnd"),
                _FakeReplacePortion(" No", "Text"),
            ],
            "☐ Yes, No",
        ),
        (
            [_FakeReplacePortion("☐", "TextFieldStartEnd"), _FakeReplacePortion(" Hello", "Text")],
            "☑ Hello ☐",
        ),
        (
            [
                _FakeReplacePortion("☐", "TextFieldStartEnd"),
                _FakeReplacePortion(" a ", "Text"),
                _FakeReplacePortion("☒", "TextFieldStartEnd"),
                _FakeReplacePortion(" b", "Text"),
            ],
            "☒ a ☐ b",
        ),
        (
            [_FakeReplacePortion("☐", "TextFieldStartEnd"), _FakeReplacePortion(" Yes\nNo", "Text")],
            "Yes\n☐ No",
        ),
        (
            [_FakeReplacePortion("☐", "TextFieldStartEnd"), _FakeReplacePortion(" Hello", "Text")],
            "Hello ☐ ☐",
        ),
    ]
    for portions, new_text in cases:
        joined, fields = _field_barriers(*portions)
        with pytest.raises(ToolExecutionError) as exc_info:
            _field_gap_texts(joined, fields, new_text)
        assert exc_info.value.code == "OBJECT_IN_REPLACE_RANGE", (joined, new_text)

    # When a non-checkbox field is hit while a checkbox is echoed, the refusal names the hit field.
    mixed_fields = [
        _ObjectBarrier("TextFieldStartEnd", "form field 'Check1'", object(), 0, 1),
        _ObjectBarrier("TextFieldStartEnd", "form field 'Drop1'", object(), 8, 11),
    ]
    with pytest.raises(ToolExecutionError) as exc_info:
        _field_gap_texts("☐ Agree Yes", mixed_fields, "☐ Agree No")
    assert exc_info.value.code == "OBJECT_IN_REPLACE_RANGE"
    assert "Drop1" in str(exc_info.value)

    joined_lit, fields_lit = _field_barriers(
        _FakeReplacePortion("☐", "TextFieldStartEnd"),
        _FakeReplacePortion(" x ☐", "Text"),
    )
    assert _field_gap_texts(joined_lit, fields_lit, " x ☐") is None

    none_cases = [
        (
            [
                _FakeReplacePortion("Pick ", "Text"),
                _FakeReplacePortion("Yes", "TextFieldStartEnd"),
                _FakeReplacePortion(" now", "Text"),
            ],
            "Yesterday Pick now",
        ),
        (
            [
                _FakeReplacePortion("Pick ", "Text"),
                _FakeReplacePortion("Yes", "TextFieldStartEnd"),
                _FakeReplacePortion(" today", "Text"),
            ],
            "Pick todayYes",
        ),
        (
            [_FakeReplacePortion("Yes", "TextFieldStartEnd"), _FakeReplacePortion(" Hello world", "Text")],
            "Hello Yes world Yes",
        ),
        (
            [
                _FakeReplacePortion("Pick ", "Text"),
                _FakeReplacePortion("Yes", "TextFieldStartEnd"),
                _FakeReplacePortion(" now.", "Text"),
            ],
            "Pick No now. Yes please",
        ),
    ]
    for portions, new_text in none_cases:
        joined, fields = _field_barriers(*portions)
        assert _field_gap_texts(joined, fields, new_text) is None, (joined, new_text)


def test_field_gap_texts_anchors_fields_when_words_move_across_them():
    from plugin.writer.format_preserving_replace import _field_gap_texts

    cases = [
        (
            [_FakeReplacePortion("☐", "TextFieldStartEnd"), _FakeReplacePortion(" Hello world", "Text")],
            "Hello ☐ world",
            ["Hello ", " world"],
        ),
        (
            [
                _FakeReplacePortion("Yes ", "Text"),
                _FakeReplacePortion("☐", "TextFieldStartEnd"),
                _FakeReplacePortion(" No", "Text"),
            ],
            "No ☐ Yes",
            ["No ", " Yes"],
        ),
        (
            [
                _FakeReplacePortion("Deliver ", "Text"),
                _FakeReplacePortion("☐", "TextFieldStartEnd"),
                _FakeReplacePortion(" Goods", "Text"),
            ],
            "Goods ☐ Deliver",
            ["Goods ", " Deliver"],
        ),
        (
            [
                _FakeReplacePortion("☐", "TextFieldStartEnd"),
                _FakeReplacePortion(" a ", "Text"),
                _FakeReplacePortion("☒", "TextFieldStartEnd"),
                _FakeReplacePortion(" b", "Text"),
            ],
            "a ☐ b ☒",
            ["a ", " b ", ""],
        ),
        (
            [_FakeReplacePortion("☐", "TextFieldStartEnd"), _FakeReplacePortion(" Yes\nNo", "Text")],
            "Yes ☐\nNo",
            ["Yes ", "\nNo"],
        ),
        (
            [
                _FakeReplacePortion("Pick ", "Text"),
                _FakeReplacePortion("Yes", "TextFieldStartEnd"),
                _FakeReplacePortion(" now", "Text"),
            ],
            "Yes Pick now",
            ["", " Pick now"],
        ),
    ]
    for portions, new_text, expected in cases:
        joined, fields = _field_barriers(*portions)
        assert _field_gap_texts(joined, fields, new_text) == expected, (joined, new_text)


def test_field_gap_texts_refuses_spans_crossing_both_ends_of_range_bookmark():
    from plugin.framework.errors import ToolExecutionError
    from plugin.writer.format_preserving_replace import _BookmarkSpan, _field_gap_texts

    joined, fields = _field_barriers(
        _FakeReplacePortion("abcdef ", "Text"),
        _FakeReplacePortion("☐", "TextFieldStartEnd"),
        _FakeReplacePortion(" ghijkl", "Text"),
    )
    whole_bm = [_BookmarkSpan("bookmark BM", 3, 12)]
    with pytest.raises(ToolExecutionError) as exc_info:
        _field_gap_texts(joined, fields, "abXYef ☐ ghZWkl", bookmarks=whole_bm)
    assert exc_info.value.code == "OBJECT_IN_REPLACE_RANGE"

    assert _field_gap_texts(joined, fields, "abXYef ☐ ghijkl", bookmarks=whole_bm) == [
        "abXYef ",
        " ghijkl",
    ]
    partial_bm = [_BookmarkSpan("bookmark BM", 3, 12, whole=False)]
    assert _field_gap_texts(joined, fields, "abXYef ☐ ghZWkl", bookmarks=partial_bm) == [
        "abXYef ",
        " ghZWkl",
    ]

    joined_move, fields_move = _field_barriers(
        _FakeReplacePortion("Deliver ", "Text"),
        _FakeReplacePortion("☐", "TextFieldStartEnd"),
        _FakeReplacePortion(" Goods", "Text"),
    )
    with pytest.raises(ToolExecutionError) as exc_info:
        _field_gap_texts(
            joined_move,
            fields_move,
            "Goods ☐ Deliver",
            bookmarks=[_BookmarkSpan("bookmark BM", 5, 12)],
        )
    assert exc_info.value.code == "OBJECT_IN_REPLACE_RANGE"
    assert _field_gap_texts(
        joined_move,
        fields_move,
        "Goods ☐ Deliver",
        bookmarks=[_BookmarkSpan("bookmark BM", 0, 15)],
    ) == ["Goods ", " Deliver"]


def test_moves_run_formatting_compares_looks_per_segment():
    from plugin.writer.format_preserving_replace import (
        _RUN_LOOK_PROPS,
        _ParsedPara,
        _TextSegment,
        _moves_run_formatting,
    )

    class _FakeRun:
        def __init__(self, look: tuple[object, ...]) -> None:
            self._look = look

        def getPropertyValues(self, names: tuple[str, ...]) -> tuple[object, ...]:
            assert tuple(names) == _RUN_LOOK_PROPS
            return self._look

    def _seg(*looks: tuple[object, ...]) -> _TextSegment:
        runs = [_FakeRun(look) for look in looks]
        return _TextSegment(runs, [(i, i + 1) for i in range(len(runs))], 0, len(runs))

    def _para(*segs: _TextSegment) -> _ParsedPara:
        return _ParsedPara(object(), [], "", list(segs), [])

    look_a = ("0", None, "", "", "", "Visited Internet Link", "Internet link")
    look_b = ("7f5de003c210", None, "", "", "", "Visited Internet Link", "Internet link")

    assert _moves_run_formatting([_para(_seg(look_a, look_a))]) is False
    assert _moves_run_formatting([_para(_seg(look_a, look_b))]) is True
    assert _moves_run_formatting([_para(_seg(look_a), _seg(look_b))]) is False
    assert _moves_run_formatting([_para(_seg(look_a)), _para(_seg(look_a))]) is True


def test_raise_if_struck_note_kept_ignores_form_field_glyphs(monkeypatch):
    """raise_if_struck_note_kept matches range.getString() offsets so a form-field glyph does not look like a kept note."""
    from plugin.framework.errors import ToolExecutionError
    from plugin.writer import format_preserving_replace as fmt

    for glyph, note_num in (("☐", "1"), ("Yes", "10")):
        portions = [
            _FakeReplacePortion("Agree ", "Text"),
            _FakeReplacePortion(glyph, "TextFieldStartEnd"),
            _FakeReplacePortion(" to terms", "Text"),
            _FakeReplacePortion(note_num, "Footnote"),
        ]
        text = _FakeReplaceText()
        target = _FakeReplaceRange(text, f"Agree  to terms{note_num}", [_FakeReplacePara(portions)])
        monkeypatch.setattr(fmt, "note_labels_in", lambda _m, _r, n=note_num: [f"footnote {n}"])

        fmt.raise_if_struck_note_kept(object(), text, target, "Revised clause")

        with pytest.raises(ToolExecutionError) as exc_info:
            fmt.raise_if_struck_note_kept(object(), text, target, f"Revised clause{note_num}")
        assert exc_info.value.code == "OBJECT_IN_REPLACE_RANGE", (glyph, note_num)

        if len(note_num) > 1:
            with pytest.raises(ToolExecutionError) as exc_info:
                fmt.raise_if_struck_note_kept(object(), text, target, f"Revised clause{note_num[0]}")
            assert exc_info.value.code == "OBJECT_IN_REPLACE_RANGE", (glyph, note_num)


def test_replace_untracked_astral_clipped_edits_changed_spans_and_guards_hidden_objects():
    """When an astral char clips the first portion, edit changed spans in reverse while guarding hidden barriers/bookmarks."""
    from unittest.mock import MagicMock
    from plugin.framework.errors import ToolExecutionError
    from plugin.writer import format_preserving_replace as fmt

    def _run_case(
        prefix: str,
        old_text: str,
        new_text: str,
        clipped_portions: list[_FakeReplacePortion],
        full_portions: list[_FakeReplacePortion],
        full_string: str,
    ) -> tuple[list[tuple[list[tuple[int, bool]], str]], int]:
        ops: list[tuple[list[tuple[int, bool]], str]] = []
        before_calls = 0

        class _Cursor:
            def __init__(self, kind: str, paras: list[_FakeReplacePara] | None = None) -> None:
                self._kind = kind
                self._paras = paras if paras is not None else [_FakeReplacePara(full_portions)]
                self.moves: list[tuple[int, bool]] = []

            def getText(self) -> object:
                return text

            def getStart(self) -> object:
                return object()

            def gotoStartOfParagraph(self, _expand: bool) -> bool:
                return True

            def gotoEndOfParagraph(self, _expand: bool) -> bool:
                return True

            def getString(self) -> str:
                return prefix if self._kind == "prefix" else full_string

            def getEnd(self) -> object:
                return object()

            def goRight(self, n: int, expand: bool) -> bool:
                self.moves.append((n, expand))
                return True

            def setString(self, value: str) -> None:
                ops.append((list(self.moves), value))

            def createEnumeration(self) -> FakeUnoEnum:
                return FakeUnoEnum(self._paras)

        class _Text:
            def __init__(self) -> None:
                self._start_calls = 0

            def createTextCursorByRange(self, ref: object) -> _Cursor:
                if ref is target_start:
                    self._start_calls += 1
                    if self._start_calls == 1:
                        return _Cursor("prefix")
                    if self._start_calls == 2:
                        return _Cursor("full")
                    return _Cursor("span")
                if isinstance(ref, _Target):
                    return _Cursor("clipped", [_FakeReplacePara(clipped_portions)])
                return _Cursor("full")

        target_start = object()
        target_end = object()
        text = _Text()

        class _Target:
            def getText(self) -> object:
                return text

            def getStart(self) -> object:
                return target_start

            def getEnd(self) -> object:
                return target_end

            def getString(self) -> str:
                return old_text

            def createEnumeration(self) -> FakeUnoEnum:
                return FakeUnoEnum([_FakeReplacePara(clipped_portions)])

        def _before() -> None:
            nonlocal before_calls
            before_calls += 1

        fmt._replace_untracked(text, _Target(), old_text, new_text, before_write=_before)
        return ops, before_calls

    # Single astral char clips "b" off "brave cat"; edits run last-to-first.
    ops, before_calls = _run_case(
        "\U0001f680 ",
        "brave cat",
        "kind dog",
        [_FakeReplacePortion("rave cat", "Text")],
        [_FakeReplacePortion("\U0001f680 brave cat", "Text")],
        "\U0001f680 brave cat",
    )
    assert before_calls == 1
    assert ops == [
        ([(6, False), (3, True)], "dog"),
        ([(5, True)], "kind"),
    ]

    # Non-astral prefix mismatch still refuses.
    with pytest.raises(ToolExecutionError, match="did not advance"):
        _run_case(
            "\u2705 ",
            "brave",
            "kind",
            [_FakeReplacePortion("rave", "Text")],
            [_FakeReplacePortion("\u2705 brave", "Text")],
            "\u2705 brave",
        )

    # Mismatch that does not match the tail of old_text still refuses.
    with pytest.raises(ToolExecutionError, match="did not advance"):
        _run_case(
            "\U0001f680 ",
            "brave",
            "kind",
            [_FakeReplacePortion("ravX", "Text")],
            [_FakeReplacePortion("\U0001f680 brave", "Text")],
            "\U0001f680 brave",
        )

    # Footnote hidden in the skipped first char raises OBJECT_IN_REPLACE_RANGE instead of deleting it.
    note_portion = _FakeReplacePortion("1", "Footnote")
    note_portion.getPropertyValue = lambda name: "Footnote" if name == "TextPortionType" else MagicMock()
    with pytest.raises(ToolExecutionError) as exc_info:
        _run_case(
            "\U0001f680 ",
            "1 brave",
            "kind",
            [_FakeReplacePortion(" brave", "Text")],
            [
                _FakeReplacePortion("\U0001f680 ", "Text"),
                note_portion,
                _FakeReplacePortion(" brave", "Text"),
            ],
            "\U0001f680 1 brave",
        )
    assert exc_info.value.code == "OBJECT_IN_REPLACE_RANGE"

    # Bookmark edge inside the target range still refuses.
    bm_obj = MagicMock()
    bm_obj.getName.return_value = "bm1"

    def _bm_portion(*, is_start: bool) -> _FakeReplacePortion:
        p = _FakeReplacePortion("", "Bookmark")
        props = {
            "TextPortionType": "Bookmark",
            "IsStart": is_start,
            "IsCollapsed": False,
            "Bookmark": bm_obj,
        }
        p.getPropertyValue = props.get  # type: ignore[method-assign]
        return p

    with pytest.raises(ToolExecutionError, match="did not advance"):
        _run_case(
            "\U0001f680 ",
            "brave",
            "kind",
            [_FakeReplacePortion("rave", "Text")],
            [
                _FakeReplacePortion("\U0001f680 ", "Text"),
                _bm_portion(is_start=True),
                _FakeReplacePortion("brave", "Text"),
                _bm_portion(is_start=False),
            ],
            "\U0001f680 brave",
        )
