from collections import Counter
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
import pytest

from plugin.framework.errors import DocumentDisposedError, ToolExecutionError
from plugin.writer.field_restore import (
    _FIELD_TITLE_TO_SERVICE,
    _carried_fields,
    _first_edited_span,
    _insert_restored_field,
    carried_field_counts,
    raise_if_unrestorable_field_spans,
    restore_field_placeholders,
    rewrite_exported_field_spans,
)
from plugin.tests.testing_utils import DisposedException, FakeUnoEnum


def test_rewrite_exported_field_spans_matches_body_xhtml():
    """Body/header XHTML emits titled spans; import must see a token, not a dropped tag."""
    html = (
        '<p>Confidential | <span title="page-number"/> | '
        '<span title="page-count">A</span> '
        '<span title="time">17:41:00</span></p>'
    )
    out = rewrite_exported_field_spans(html, nonce="test1234")
    assert "[[WA-FIELD:test1234:page-number]]" in out
    assert "[[WA-FIELD:test1234:page-count]]" in out
    assert "[[WA-FIELD:test1234:time]]" in out
    assert "title=\"page-number\"" not in out


def test_rewrite_exported_field_spans_leaves_plain_html():
    assert rewrite_exported_field_spans("<p>Hello</p>") == "<p>Hello</p>"
    assert rewrite_exported_field_spans("") == ""


@pytest.mark.parametrize(
    "attrs, expected_body",
    [
        ("", "page-count"),
        (' data-numbering-type="ARABIC"', "page-count"),
        (' data-numbering-type="ROMAN_UPPER"', "page-count|numbering_type=ROMAN_UPPER"),
        (' data-numbering-type="7"', "page-count|numbering_type=PAGE_DESCRIPTOR"),
        (' data-numbering-type="bogus"', "page-count"),
        (' data-subtype="NEXT" data-offset="2"', "page-count"),
    ],
)
def test_rewrite_exported_field_spans_page_count_numbering_type(attrs: str, expected_body: str) -> None:
    html = f'<p><span title="page-count"{attrs}/></p>'
    assert rewrite_exported_field_spans(html, nonce="test1234") == f"<p>[[WA-FIELD:test1234:{expected_body}]]</p>"


@pytest.mark.parametrize(
    "html, expected",
    [
        pytest.param(
            '<p><span title="chapter"/></p>',
            "<p>[[WA-FIELD:test1234:chapter]]</p>",
            id="mapped_title",
        ),
        pytest.param(
            '<p><span title="word-count"/> <span title="character-count"/> <span title="paragraph-count"/> '
            '<span title="table-count"/> <span title="image-count"/> <span title="object-count"/></p>',
            "<p>[[WA-FIELD:test1234:word-count]] [[WA-FIELD:test1234:character-count]] "
            "[[WA-FIELD:test1234:paragraph-count]] [[WA-FIELD:test1234:table-count]] "
            "[[WA-FIELD:test1234:image-count]] [[WA-FIELD:test1234:object-count]]</p>",
            id="mapped_docstat_titles",
        ),
        pytest.param(
            '<p><span title="tooltip">hover</span></p>',
            '<p><span title="tooltip">hover</span></p>',
            id="non_field_title",
        ),
    ],
)
def test_rewrite_exported_field_spans_mapped_and_unmapped(html: str, expected: str) -> None:
    assert rewrite_exported_field_spans(html, nonce="test1234") == expected


@pytest.mark.parametrize(
    "html, expected_titles",
    [
        pytest.param(
            '<p><span title="description"/> <span title="keywords"/></p>',
            ("description", "keywords"),
            id="self_closing_exported_fields",
        ),
        pytest.param(
            '<p><span title="user-defined">Custom Value</span></p>',
            ("user-defined",),
            id="non_empty_exported_field",
        ),
        pytest.param(
            '<P><SPAN TITLE="CREATOR">Alice</SPAN></P>',
            ("creator",),
            id="uppercase_exported_field",
        ),
    ],
)
def test_rewrite_exported_field_spans_refuses_unrestorable_fields(
    html: str, expected_titles: tuple[str, ...]
) -> None:
    with pytest.raises(ToolExecutionError) as exc_info:
        rewrite_exported_field_spans(html, nonce="test1234")
    assert exc_info.value.code == "FIELD_NOT_RESTORED"
    for title in expected_titles:
        assert title in str(exc_info.value)
    assert carried_field_counts(html) == Counter()


def test_raise_if_unrestorable_field_spans():
    assert raise_if_unrestorable_field_spans('<p><span title="page-number"/></p>') is None
    with pytest.raises(ToolExecutionError) as exc_info:
        raise_if_unrestorable_field_spans('<p><span title="description">d</span></p>')
    assert exc_info.value.code == "FIELD_NOT_RESTORED"


def _mock_field_range():
    field = MagicMock()
    model = MagicMock()
    model.createInstance.return_value = field
    text = MagicMock()
    cursor = MagicMock()
    text.createTextCursorByRange.return_value = cursor
    text_range = MagicMock()
    text_range.getText.return_value = text
    return model, text_range, field, text


def test_insert_restored_field_author_fullname_flag():
    """author-name and author-initials share Author; FullName selects the form."""
    model, text_range, field, text = _mock_field_range()
    _insert_restored_field(model, text_range, "author-name")
    model.createInstance.assert_called_once_with("com.sun.star.text.textfield.Author")
    field.setPropertyValue.assert_any_call("FullName", True)

    model, text_range, field, text = _mock_field_range()
    _insert_restored_field(model, text_range, "author-initials")
    model.createInstance.assert_called_once_with("com.sun.star.text.textfield.Author")
    field.setPropertyValue.assert_any_call("FullName", False)


@pytest.mark.parametrize(
    "span, expected_token",
    [
        (
            '<span title="file-name" data-file-format="NAME"/>',
            "[[WA-FIELD:test1234:file-name|file_format=NAME]]",
        ),
        (
            '<span title="date" data-fixed="true" data-datetime="2020-01-02T00:00:00">1/2/20</span>',
            "[[WA-FIELD:test1234:date|fixed=1|datetime=2020-01-02T00:00:00]]",
        ),
        (
            '<span title="date" data-fixed="true" data-datetime="2024-03-24">3/24/24</span>',
            "[[WA-FIELD:test1234:date|fixed=1|datetime=2024-03-24T00:00:00]]",
        ),
        (
            '<span title="time" data-fixed="true" data-datetime="2024-03-24">14:30:00</span>',
            "[[WA-FIELD:test1234:time|fixed=1]]",
        ),
        (
            '<span title="date" data-fixed="true" data-datetime="bad]|val">1/2/20</span>',
            "[[WA-FIELD:test1234:date|fixed=1]]",
        ),
        (
            '<span title="author-name" data-fixed="true" data-content="Other Person">Other Person</span>',
            "[[WA-FIELD:test1234:author-name|fixed=1|content=Other%20Person]]",
        ),
        (
            '<span title="chapter" data-chapter-format="NAME_NUMBER" data-level="1"/>',
            "[[WA-FIELD:test1234:chapter|chapter_format=NAME_NUMBER|level=1]]",
        ),
        (
            '<span title="chapter" data-level="12"/>',
            "[[WA-FIELD:test1234:chapter]]",
        ),
        (
            '<span title="chapter" data-level="-1"/>',
            "[[WA-FIELD:test1234:chapter]]",
        ),
        (
            '<span title="date" data-number-format="MMMM d, yyyy">November 29, 2026</span>',
            "[[WA-FIELD:test1234:date|number_format=MMMM%20d%2C%20yyyy]]",
        ),
        (
            '<span title="date" data-number-format="TT. MMMM JJJJ" data-number-format-locale="de-DE">29. November 2026</span>',
            "[[WA-FIELD:test1234:date|number_format=TT.%20MMMM%20JJJJ|number_format_locale=de-DE]]",
        ),
        (
            '<span title="time" data-number-format="HH:mm:ss">14:30:00</span>',
            "[[WA-FIELD:test1234:time|number_format=HH%3Amm%3Ass]]",
        ),
        (
            '<span title="title" data-fixed="true" data-content="Annual Report">Annual Report</span>',
            "[[WA-FIELD:test1234:title|fixed=1|content=Annual%20Report]]",
        ),
        (
            '<span title="subject" data-fixed="true" data-content="Q4 Summary">Q4 Summary</span>',
            "[[WA-FIELD:test1234:subject|fixed=1|content=Q4%20Summary]]",
        ),
        (
            '<span title="word-count" data-numbering-type="ROMAN_UPPER"/>',
            "[[WA-FIELD:test1234:word-count|numbering_type=ROMAN_UPPER]]",
        ),
    ],
)
def test_rewrite_exported_field_spans_preserves_header_field_attributes(span: str, expected_token: str) -> None:
    assert rewrite_exported_field_spans(f"<p>{span}</p>", nonce="test1234") == f"<p>{expected_token}</p>"


@pytest.mark.parametrize(
    "span, expected_dropped",
    [
        ('<span title="date" data-fixed="true" data-datetime="2024-03-24T10:00">x</span>', ["2024-03-24T10:00"]),
        ('<span title="date" data-fixed="true" data-datetime="2024-03-24T10:00:00Z">x</span>', ["2024-03-24T10:00:00Z"]),
        ('<span title="date" data-fixed="true" data-datetime="2024-03-24 10:00:00">x</span>', ["2024-03-24 10:00:00"]),
        ('<span title="date" data-fixed="true" data-datetime="20240324">x</span>', ["20240324"]),
        ('<span title="time" data-fixed="true" data-datetime="2024-03-24">14:30:00</span>', ["2024-03-24"]),
        ('<span title="date" data-fixed="true" data-datetime="2024-02-30">x</span>', ["2024-02-30"]),
        ('<span title="date" data-fixed="true" data-datetime="2024-24-03">x</span>', ["2024-24-03"]),
        ('<span title="time" data-fixed="true" data-datetime="2024-03-24T25:61:00">x</span>', ["2024-03-24T25:61:00"]),
        ('<span title="date" data-fixed="true" data-datetime="2024-02-29">2/29/24</span>', []),
        ('<span title="date" data-fixed="true" data-datetime="2024-03-24">3/24/24</span>', []),
        ('<span title="date" data-fixed="true" data-datetime="2024-03-24T00:00:00">3/24/24</span>', []),
    ],
)
def test_rewrite_exported_field_spans_records_dropped_datetimes(span: str, expected_dropped: list[str]) -> None:
    dropped: list[str] = []
    rewrite_exported_field_spans(f"<p>{span}</p>", nonce="test1234", dropped_datetimes=dropped)
    assert dropped == expected_dropped


def test_carried_field_counts_matches_rewritable_spans():
    assert carried_field_counts(
        '<p><span title="page-number">1<span title="page-count">9</span></span></p>'
    ) == Counter({"page-number": 1})
    assert carried_field_counts('<p><span title="page-count">9</p>') == Counter()
    assert carried_field_counts(
        '<p><span title="page-number">1</span> of <span title="page-number">2</span></p>'
    ) == Counter({"page-number": 2})


_FIXED = 'data-fixed="true" data-datetime="2024-12-24T00:00:00" data-number-format="D MMMM YYYY" data-number-format-locale="en-US"'
_DEC = f'<span title="date" {_FIXED}>24 December 2024</span>'
_JAN = _DEC.replace("2024-12-24", "2024-01-01").replace("24 December", "1 January")
_TODAY = '<span title="date">12/25/26</span>'
_DEC_LIVE = '<span title="date">24 December 2024</span>'
_AUTHOR = '<span title="author-name" data-fixed="true" data-content="Old">Old</span>'
_ROMAN = '<span title="page-number" data-numbering-type="ROMAN_UPPER">V</span>'
_PAGE = '<span title="page-number">5</span>'


@pytest.mark.parametrize(
    "live, sent, edited",
    [
        (_DEC, _DEC, None),
        (_DEC, _DEC.replace("December", "March"), "24 March 2024"),
        (_DEC, '<span title="date">24 March 2024</span>', "24 March 2024"),
        (_DEC, _DEC.replace("2024-12-24", "2024-03-24").replace("December", "March"), None),
        (_DEC, _DEC.replace("en-US", "de-DE").replace("December", "Dezember"), None),
        (_TODAY, '<span title="date" data-datetime="2024-03-24T00:00:00">03/24/24</span>', "03/24/24"),
        (_TODAY, '<span title="date" data-fixed="true" data-datetime="2024-03-24T00:00:00">03/24/24</span>', None),
        (_ROMAN, _ROMAN.replace("ROMAN_UPPER", "roman_upper").replace(">V", ">VI"), "VI"),
        (_ROMAN, _ROMAN.replace("ROMAN_UPPER", "ARABIC").replace(">V", ">5"), None),
        (_ROMAN, _PAGE.replace(">5", ">VI"), "VI"),
        (_PAGE, _PAGE.replace(">5", ' data-numbering-type="ARABIC">6'), "6"),
        (_JAN + _DEC, _JAN + _DEC.replace("24 December", "1 January"), "1 January 2024"),
        (_JAN + _DEC, _DEC, None),
        (_DEC, _DEC + '<span title="date">1 May 2025</span>', None),
        (_DEC, '<span title="date"/><span title="date">1 May 2025</span>', None),
        (_JAN + _DEC, '<span title="date"/>' + _JAN, None),
        ("", '<span title="date">1 May 2025</span>', None),
        # The import takes a fixed value only from the span itself.
        (_DEC, '<span title="date" data-datetime="2024-03-24T00:00:00">24 March 2024</span>', "24 March 2024"),
        (_DEC, _DEC.replace("2024-12-24T00:00:00", "2024-03").replace("December", "March"), "24 March 2024"),
        (_DEC, _DEC.replace("2024-12-24T00:00:00", "2024-03-24").replace("December", "March"), None),
        (_DEC, _DEC.replace("2024-12-24T00:00:00", "2024-12-24").replace("December", "March"), "24 March 2024"),
        (
            '<span title="time" data-fixed="true" data-datetime="2024-03-24T14:30:00">14:30:00</span>',
            '<span title="time" data-fixed="true" data-datetime="2024-03-24">15:45:00</span>',
            "15:45:00",
        ),
        (
            _DEC.replace("T00:00:00", "T14:30:00"),
            '<span title="date" data-fixed="true" data-datetime="2024-12-24">24 March 2024</span>',
            "24 March 2024",
        ),
        (
            _DEC.replace("T00:00:00", "T14:30:00"),
            '<span title="date" data-fixed="true" data-datetime="2024-12-24">24 December 2024</span><span title="date">12/27/26</span>',
            None,
        ),
        (_DEC, '<span title="date" data-number-format="YYYY-MM-DD">2024-12-24</span>', "2024-12-24"),
        (_DEC, '<span title="date" data-fixed="true" data-number-format="YYYY-MM-DD">2024-12-24</span>', "2024-12-24"),
        (_AUTHOR, '<span title="author-name" data-content="New">New</span>', "New"),
        (_AUTHOR, _AUTHOR.replace("Old", "New"), None),
        (_TODAY, '<span title="date" data-fixed="true">1 May 2025</span>', "1 May 2025"),
        (_TODAY, '<span title="date" data-fixed="true">12/25/26</span>', None),
        (_DEC, _DEC.replace("D MMMM YYYY", "YYYY-MM-DD").replace("24 December 2024", "2024-12-24"), None),
        (_DEC, '<span title="date" data-fixed="false">12/25/26</span>', None),
        (_AUTHOR, '<span title="author-name" data-fixed="true" data-content="">New</span>', "New"),
        # A span that is no exact copy leaves the field that an edited span copies.
        (_DEC, _DEC.replace("December", "March") + _DEC_LIVE, "24 March 2024"),
        (_DEC + _DEC.replace("en-US", "en-GB"), _DEC_LIVE + _DEC.replace("December", "March"), "24 March 2024"),
        (_DEC, _DEC.replace("December", "March") + '<span title="date"/>', "24 March 2024"),
        (_DEC + _JAN, _DEC.replace("December", "March") + '<span title="date"/>', "24 March 2024"),
        (_JAN + _DEC, '<span title="date"/>' + _DEC.replace("December", "March"), "24 March 2024"),
        # A bare span takes the field it copies exactly, not the first one with the same text.
        (_DEC + _DEC_LIVE, _DEC_LIVE + _DEC.replace("December", "March"), "24 March 2024"),
    ],
)
def test_first_edited_span_pairs_each_live_field_once(live: str, sent: str, edited: str | None) -> None:
    found = _first_edited_span(_carried_fields(live), _carried_fields(sent))
    assert (found[1].text if found else None) == edited


def test_restore_field_placeholders_creates_mapped_services():
    """Placeholder search walks every mapped title and inserts that service."""
    created = []
    text_obj = MagicMock()
    text_obj.getString.return_value = "[[WA-FIELD:nonce:page-number]]"

    def create_instance(svc):
        text_obj.getString.return_value = ""
        created.append(svc)
        return MagicMock()

    titles = list(_FIELD_TITLE_TO_SERVICE)
    sd_captured = []

    def make_hit(title):
        rng = MagicMock()
        text_obj.createTextCursorByRange.return_value = MagicMock()
        rng.getText.return_value = text_obj
        rng.getEnd.return_value = MagicMock()
        rng.getString.return_value = f"[[WA-FIELD:nonce:{title}]]"
        return rng

    hits = [make_hit(t) for t in titles]

    def find_first(sd):
        sd_captured.append(sd.SearchString)
        return hits[0]

    def find_next(end, sd):
        hits.pop(0)
        return hits[0] if hits else None

    model = MagicMock()
    model.createInstance.side_effect = create_instance
    model.findFirst.side_effect = find_first
    model.findNext.side_effect = find_next

    restored = restore_field_placeholders(model, text_obj, nonce="nonce")
    assert restored == len(_FIELD_TITLE_TO_SERVICE)
    model.findFirst.assert_called_once()
    assert all(title in sd_captured[0] for title in _FIELD_TITLE_TO_SERVICE)
    assert set(created) == set(_FIELD_TITLE_TO_SERVICE.values())


def test_restore_field_placeholders_scopes_region_with_uno_same():
    """Header field restore must use UNO identity, not bare ``==`` on XText wrappers."""
    from plugin.writer import field_restore as fr

    header = object()
    found = MagicMock()
    found.getText.return_value = object()
    found.getEnd.return_value = MagicMock()
    found.getString.return_value = "[[WA-FIELD:nonce:page-number]]"
    model = MagicMock()
    model.createSearchDescriptor.return_value = MagicMock()
    model.findFirst.return_value = found
    model.findNext.return_value = None

    with (
        patch.object(fr, "uno_same", return_value=True),
        patch.object(fr, "_insert_restored_field", return_value=None) as insert,
    ):
        assert fr.restore_field_placeholders(model, header, nonce="nonce") >= 1
        assert insert.called

    with (
        patch.object(fr, "uno_same", return_value=False),
        patch.object(fr, "_insert_restored_field", return_value=None) as insert,
    ):
        assert fr.restore_field_placeholders(model, header, nonce="nonce") == 0
        insert.assert_not_called()


def test_restore_fields_in_region_without_document_search():
    """A footer on an unused page style is invisible to findFirst. Walk that XText."""
    nonce = "test1234"
    needle = f"[[WA-FIELD:{nonce}:page-number]]"

    class _Portion:
        def getPropertyValue(self, name):
            assert name == "TextPortionType"
            return "Text"

        def getString(self):
            return text.plain

        def getStart(self):
            return "start_sentinel"

    class _Para:
        def createEnumeration(self):
            return FakeUnoEnum([_Portion()])

    class _Text:
        def __init__(self):
            self.plain = "Annex " + needle

        def getString(self):
            return self.plain

        def createEnumeration(self):
            return FakeUnoEnum([_Para()])

        def createTextCursorByRange(self, start):
            cursor = MagicMock()
            cursor.goRight.return_value = True
            cursor.getString.return_value = needle
            return cursor

    text = _Text()
    model = MagicMock()
    model.findFirst.side_effect = AssertionError("findFirst should not run")

    def _inserted(unused_model, unused_cursor, title, *args):
        assert title == "page-number"
        text.plain = "Annex 1"
        return True

    with patch("plugin.writer.field_restore._insert_restored_field", side_effect=_inserted):
        restored = restore_field_placeholders(model, text, nonce=nonce)

    assert restored == 1
    model.findFirst.assert_not_called()

    # Region with no token: findFirst is not called.
    clean_text = _Text()
    clean_text.plain = "Clean region without token"
    assert restore_field_placeholders(model, clean_text, nonce=nonce) == 0
    model.findFirst.assert_not_called()


def test_restore_fields_in_region_two_paragraphs_advances_past_break():
    nonce = "test1234"
    needle = f"[[WA-FIELD:{nonce}:page-number]]"
    para1_text = "First paragraph"
    para2_text = needle

    class _Portion:
        def __init__(self, s):
            self.s = s

        def getPropertyValue(self, name):
            assert name == "TextPortionType"
            return "Text"

        def getString(self):
            return self.s

        def getStart(self):
            return "portion_start"

    class _Para:
        def __init__(self, s):
            self.s = s

        def createEnumeration(self):
            return FakeUnoEnum([_Portion(self.s)])

    go_right_calls = []

    class _Text:
        def __init__(self):
            self.plain = para1_text + "\n" + para2_text

        def getString(self):
            return self.plain

        def createEnumeration(self):
            return FakeUnoEnum([_Para(para1_text), _Para(para2_text)])

        def createTextCursorByRange(self, start):
            cursor = MagicMock()
            def _go_right(count, select):
                go_right_calls.append((count, select))
                return True
            cursor.goRight.side_effect = _go_right
            cursor.getString.return_value = needle
            return cursor

    text = _Text()
    model = MagicMock()
    model.findFirst.side_effect = AssertionError("findFirst should not run")

    def _inserted(unused_model, unused_cursor, title, *args):
        assert title == "page-number"
        text.plain = para1_text + "\n1"
        return True

    with patch("plugin.writer.field_restore._insert_restored_field", side_effect=_inserted):
        restored = restore_field_placeholders(model, text, nonce=nonce)

    assert restored == 1
    assert go_right_calls == [(len(needle), True)]


def test_restore_fields_by_cursor_skips_unreadable_reads():
    from plugin.writer.field_restore import _restore_fields_by_cursor

    nonce = "test1234"
    tok_date = f"[[WA-FIELD:{nonce}:date]]"
    tok_page = f"[[WA-FIELD:{nonce}:page-number]]"
    full_text = f"{tok_date} {tok_page}"

    class _Portion:
        def __init__(self, text, raise_kind=False, raise_string=False):
            self._text = text
            self._raise_kind = raise_kind
            self._raise_string = raise_string

        def getPropertyValue(self, name):
            if self._raise_kind:
                raise RuntimeError("kind failed")
            assert name == "TextPortionType"
            return "Text"

        def getString(self):
            if self._raise_string:
                raise RuntimeError("getString failed")
            return self._text

        def getStart(self):
            return self

    class _Para1:
        def createEnumeration(self):
            raise RuntimeError("para enum failed")

    class _Para2:
        def createEnumeration(self):
            return FakeUnoEnum([
                _Portion("bad", raise_kind=True),
                _Portion(tok_date),
            ])

    class _Para3:
        def createEnumeration(self):
            return FakeUnoEnum([_Portion("bad", raise_string=True)])

    class _Para4:
        def createEnumeration(self):
            return FakeUnoEnum([_Portion(tok_page)])

    class _Text:
        def getString(self):
            return full_text

        def createEnumeration(self):
            return FakeUnoEnum([_Para1(), _Para2(), _Para3(), _Para4()])

        def createTextCursorByRange(self, start):
            c = MagicMock()
            c.getString.return_value = getattr(start, "_text", "")
            return c

    text = _Text()
    model = MagicMock()
    inserted = []

    def fake_insert(unused_model, cur, title, props=None):
        inserted.append(title)
        return True

    with patch("plugin.writer.field_restore._insert_restored_field", side_effect=fake_insert):
        restored = _restore_fields_by_cursor(model, text, nonce=nonce)

    assert restored == 1
    assert inserted == ["page-number"]


def test_restore_fields_by_cursor_portion_disposal_raises():
    from plugin.writer.field_restore import _restore_fields_by_cursor

    nonce = "test1234"
    tok = f"[[WA-FIELD:{nonce}:page-number]]"

    class _Portion:
        def getPropertyValue(self, name):
            raise DisposedException("gone")

        def getString(self):
            return tok

    class _Para:
        def createEnumeration(self):
            return FakeUnoEnum([_Portion()])

    class _Text:
        def getString(self):
            return tok

        def createEnumeration(self):
            return FakeUnoEnum([_Para()])

    text = _Text()
    model = MagicMock()

    with pytest.raises(DocumentDisposedError):
        _restore_fields_by_cursor(model, text, nonce=nonce)


def test_restore_field_placeholders_falls_through_to_find_first_if_token_remains():
    nonce = "test1234"
    needle = f"[[WA-FIELD:{nonce}:page-number]]"
    text = MagicMock()
    text.getString.return_value = "Unresolved " + needle

    model = MagicMock()
    found = MagicMock()
    found.getString.return_value = needle
    found.getText.return_value = text
    found.getEnd.return_value = MagicMock()
    model.findFirst.return_value = found
    model.findNext.return_value = None

    def _clear_token(*_args, **_kwargs):
        text.getString.return_value = "Resolved"
        return True

    with (
        patch("plugin.writer.field_restore._restore_fields_by_cursor", return_value=1),
        patch("plugin.writer.field_restore.uno_same", return_value=True),
        patch("plugin.writer.field_restore._insert_restored_field", side_effect=_clear_token) as insert,
    ):
        restored = restore_field_placeholders(model, text, nonce=nonce)

    assert restored >= 2
    assert model.findFirst.called
    assert insert.called


def test_restore_field_placeholders_raises_when_token_remains_after_find_first():
    nonce = "test1234"
    needle = f"[[WA-FIELD:{nonce}:page-number]]"
    text = MagicMock()
    text.getString.return_value = "Unresolved " + needle

    model = MagicMock()
    model.findFirst.return_value = None

    with (
        patch("plugin.writer.field_restore._restore_fields_by_cursor", return_value=1),
        pytest.raises(ToolExecutionError, match=r"\[\[WA-FIELD:test1234:page-number\]\]"),
    ):
        restore_field_placeholders(model, text, nonce=nonce)


def test_rewrite_exported_field_spans_keeps_page_offset():
    html = '<p><span title="page-number" data-offset="-2" data-subtype="PREV"/></p>'
    out = rewrite_exported_field_spans(html, nonce="test1234")
    assert out.count("[[WA-FIELD:test1234:page-number|subtype=PREV|offset=-2]]") == 1


def test_rewrite_exported_field_spans_nested_titled_span():
    html = '<p><span title="date"><span style="z">a</span>b</span></p>'
    out = rewrite_exported_field_spans(html, nonce="test1234")
    assert out == '<p>[[WA-FIELD:test1234:date]]</p>'


def test_rewrite_exported_field_spans_uppercase():
    html = '<P><SPAN TITLE="date"/></P>'
    out = rewrite_exported_field_spans(html, nonce="test1234")
    assert '[[WA-FIELD:test1234:date]]' in out
    assert 'TITLE="date"' not in out


def test_rewrite_exported_field_spans_attr_with_greater_than():
    html = '<p><span title="page-number" data-x="a>b" data-subtype="PREV"/></p>'
    out = rewrite_exported_field_spans(html, nonce="test1234")
    assert out.count('[[WA-FIELD:test1234:page-number|subtype=PREV]]') == 1


def test_rewrite_exported_field_spans_prose_title_no_span():
    prose = 'The title="date" attribute'
    assert rewrite_exported_field_spans(prose, nonce="test1234") == prose


def test_rewrite_exported_field_spans_unclosed_span():
    unclosed = '<p><span title="date">x</p>'
    assert rewrite_exported_field_spans(unclosed, nonce="test1234") == unclosed


def test_insert_restored_field_unknown_title_raises():
    model, text_range, _field, _text = _mock_field_range()
    with pytest.raises(ToolExecutionError, match="not-a-field"):
        _insert_restored_field(model, text_range, "not-a-field")
    model.createInstance.assert_not_called()


def test_insert_restored_field_create_failure_raises():
    model, text_range, _field, text = _mock_field_range()
    model.createInstance.side_effect = RuntimeError("no service")
    with pytest.raises(ToolExecutionError, match="page-number"):
        _insert_restored_field(model, text_range, "page-number")
    text.createTextCursorByRange.assert_not_called()


def test_insert_restored_field_disposal_is_not_a_tool_error():
    model, text_range, _field, text = _mock_field_range()
    model.createInstance.side_effect = DisposedException("gone")
    with pytest.raises(DocumentDisposedError):
        _insert_restored_field(model, text_range, "date")
    text.insertTextContent.assert_not_called()


def test_insert_restored_field_date_property_failure_does_not_insert():
    model, text_range, field, text = _mock_field_range()
    field.setPropertyValue.side_effect = RuntimeError("no IsDate")
    with pytest.raises(ToolExecutionError, match="date"):
        _insert_restored_field(model, text_range, "date")
    text.insertTextContent.assert_not_called()


def test_insert_restored_field_page_number_subtype_failure_does_not_insert():
    model, text_range, field, text = _mock_field_range()
    field.setPropertyValue.side_effect = RuntimeError("SubType failed")
    with pytest.raises(ToolExecutionError, match="page-number"):
        _insert_restored_field(model, text_range, "page-number")
    text.insertTextContent.assert_not_called()


def test_insert_restored_field_property_disposal_raises_document_disposed_error():
    model, text_range, field, text = _mock_field_range()
    field.setPropertyValue.side_effect = DisposedException("disposed")
    with pytest.raises(DocumentDisposedError):
        _insert_restored_field(model, text_range, "date")
    text.insertTextContent.assert_not_called()


def test_insert_restored_field_puts_placeholder_back_when_insert_fails():
    model, text_range, _field, text = _mock_field_range()
    cursor = text.createTextCursorByRange.return_value
    cursor.getString.return_value = "[[WA-FIELD:date]]"
    text.insertTextContent.side_effect = RuntimeError("insert failed")
    with pytest.raises(ToolExecutionError, match="date"):
        _insert_restored_field(model, text_range, "date")
    assert cursor.setString.call_args_list[0].args == ("",)
    assert cursor.setString.call_args_list[-1].args == ("[[WA-FIELD:date]]",)


def test_restore_field_placeholders_search_error_propagates():
    model = MagicMock()
    model.createSearchDescriptor.side_effect = RuntimeError("no search")
    text = MagicMock()
    text.getString.return_value = "[[WA-FIELD:nonce:page-number]]"
    with pytest.raises(RuntimeError, match="no search"):
        restore_field_placeholders(model, text, nonce="nonce")


def test_restore_field_placeholders_find_error_propagates():
    model = MagicMock()
    model.findFirst.side_effect = RuntimeError("find failed")
    text = MagicMock()
    text.getString.return_value = "[[WA-FIELD:nonce:page-number]]"
    with pytest.raises(RuntimeError, match="find failed"):
        restore_field_placeholders(model, text, nonce="nonce")


def test_restore_field_placeholders_ignores_token_with_different_or_missing_nonce():
    """A body string that already contains [[WA-FIELD:page-number]] is left alone when nonce differs."""
    text = MagicMock()
    text.getString.return_value = "Existing [[WA-FIELD:page-number]] and [[WA-FIELD:other:page-number]]"
    model = MagicMock()
    model.createSearchDescriptor.return_value = MagicMock()
    model.findFirst.return_value = None

    with patch("plugin.writer.field_restore._insert_restored_field") as mock_insert:
        restored = restore_field_placeholders(model, text, nonce="thiscall")

    assert restored == 0
    mock_insert.assert_not_called()


def test_restore_field_placeholders_in_table_cell_walk():
    """Descent into table cell restores field tokens inside cell XText."""
    nonce = "test1234"
    tok = f"[[WA-FIELD:{nonce}:page-number]]"

    body = MagicMock()
    body.getString.return_value = ""  # Body getString does not include cell text

    table = MagicMock()
    table.supportsService.side_effect = lambda s: s == "com.sun.star.text.TextTable"
    table.getCellNames.return_value = ("A1",)

    cell = MagicMock()
    cell.getString.return_value = f"Cell with {tok}"

    cursor = MagicMock()
    cursor.getString.return_value = tok
    cell.createTextCursorByRange.return_value = cursor

    class _Portion:
        def getPropertyValue(self, name):
            assert name == "TextPortionType"
            return "Text"

        def getString(self):
            return f"Cell with {tok}"

        def getStart(self):
            return "cell_start"

    class _Para:
        def createEnumeration(self):
            return FakeUnoEnum([_Portion()])

    cell.createEnumeration.side_effect = lambda: FakeUnoEnum([_Para()])
    table.getCellByName.return_value = cell

    body_enum = FakeUnoEnum([table])
    body.createEnumeration.side_effect = lambda: body_enum

    model = MagicMock()
    inserted_cursors = []

    def fake_insert(unused_model, cur, title, props=None):
        inserted_cursors.append(cur)
        cell.getString.return_value = "Cell with 1"
        return True

    with patch("plugin.writer.field_restore._insert_restored_field", side_effect=fake_insert):
        restored = restore_field_placeholders(model, body, nonce=nonce)

    assert restored == 1
    assert inserted_cursors == [cursor]


def test_restore_field_placeholders_find_first_fallback_accepts_cell_hit_in_body():
    """When the walk does not restore a cell token, findFirst fallback accepts cell hit if text_obj is body."""
    nonce = "test1234"
    tok = f"[[WA-FIELD:{nonce}:page-number]]"

    body = MagicMock()
    body.getString.return_value = ""

    table = MagicMock()
    table.supportsService.side_effect = lambda s: s == "com.sun.star.text.TextTable"
    table.getCellNames.return_value = ("A1",)

    cell = MagicMock()
    cell.getString.return_value = tok
    table.getCellByName.return_value = cell

    body.createEnumeration.side_effect = lambda: FakeUnoEnum([table])

    model = MagicMock()
    model.getText.return_value = body

    found = MagicMock()
    found.getText.return_value = cell  # Hit is in cell XText, distinct from body
    found.getString.return_value = tok
    found.getEnd.return_value = MagicMock()

    model.findFirst.return_value = found
    model.findNext.return_value = None

    def fake_insert(unused_model, cur, title, props=None):
        cell.getString.return_value = "1"
        return True

    with (
        patch("plugin.writer.field_restore._restore_fields_by_cursor", return_value=0),
        patch("plugin.writer.field_restore._insert_restored_field", side_effect=fake_insert) as mock_insert,
    ):
        restored = restore_field_placeholders(model, body, nonce=nonce)

    assert restored == 1
    mock_insert.assert_called_once()


def test_restore_field_placeholders_remaining_cell_token_raises_tool_execution_error():
    """When a cell token remains after findFirst returns None, ToolExecutionError is raised with the token."""
    nonce = "test1234"
    tok = f"[[WA-FIELD:{nonce}:page-number]]"

    body = MagicMock()
    body.getString.return_value = ""

    table = MagicMock()
    table.supportsService.side_effect = lambda s: s == "com.sun.star.text.TextTable"
    table.getCellNames.return_value = ("A1",)

    cell = MagicMock()
    cell.getString.return_value = f"Cell with {tok}"
    table.getCellByName.return_value = cell

    body.createEnumeration.side_effect = lambda: FakeUnoEnum([table])

    model = MagicMock()
    model.getText.return_value = body
    model.findFirst.return_value = None

    with (
        patch("plugin.writer.field_restore._restore_fields_by_cursor", return_value=0),
        pytest.raises(ToolExecutionError, match=r"\[\[WA-FIELD:test1234:page-number\]\]"),
    ):
        restore_field_placeholders(model, body, nonce=nonce)


def test_find_tokens_prefilter_skips_non_matching_paragraphs_and_walks_unreadable():
    import re
    from plugin.writer.field_restore import find_tokens

    prefix = "[[WA-MATH:n1:"
    token_re = re.compile(r"\[\[WA-MATH:([a-zA-Z0-9]+):(\d+)\]\]")

    para_skip = MagicMock()
    para_skip.getString.return_value = "plain paragraph without token"

    para_unreadable = MagicMock()
    para_unreadable.getString.side_effect = RuntimeError("table has no getString")
    portion = MagicMock()
    portion.getPropertyValue.return_value = "Text"
    portion.getString.return_value = "[[WA-MATH:n1:0]]"
    para_unreadable.createEnumeration.return_value = FakeUnoEnum([portion])

    xtext = MagicMock()
    xtext.getString.return_value = "[[WA-MATH:n1:0]]"
    xtext.createEnumeration.return_value = FakeUnoEnum([para_skip, para_unreadable])
    cur = MagicMock()
    cur.goRight.return_value = True
    cur.getString.return_value = "[[WA-MATH:n1:0]]"
    xtext.createTextCursorByRange.return_value = cur

    hits = find_tokens(xtext, prefix, token_re, model=None)
    assert len(hits) == 1
    para_skip.createEnumeration.assert_not_called()
    para_unreadable.createEnumeration.assert_called_once()


def test_find_tokens_joins_soft_page_break_and_stops_at_text_field():
    import re
    from plugin.writer.field_restore import find_tokens

    prefix = "[[WA-MATH:n1:"
    token_re = re.compile(r"\[\[WA-MATH:([a-zA-Z0-9]+):(\d+)\]\]")

    def _portion(kind, text, start_marker=None):
        p = MagicMock()
        p.getPropertyValue.return_value = kind
        p.getString.return_value = text
        p.getStart.return_value = start_marker
        return p

    # Token 0 split across Text + SoftPageBreak + Text with leading prose "ab"
    p1 = _portion("Text", "ab[[WA-", "START_P1")
    p_spb = _portion("SoftPageBreak", "")
    p2 = _portion("Text", "MATH:n1:0]]", "START_P2")
    # Token 1 interrupted by a TextField must not match
    p3 = _portion("Text", "[[WA-MATH:", "START_P3")
    p_field = _portion("TextField", "1")
    p4 = _portion("Text", "n1:1]]", "START_P4")

    para = MagicMock()
    para.getString.return_value = "ab[[WA-MATH:n1:0]][[WA-MATH:1n1:1]]"
    para.createEnumeration.return_value = FakeUnoEnum([p1, p_spb, p2, p3, p_field, p4])

    xtext = MagicMock()
    xtext.getString.return_value = "ab[[WA-MATH:n1:0]][[WA-MATH:1n1:1]]"
    xtext.createEnumeration.return_value = FakeUnoEnum([para])

    cur = MagicMock()
    cur.goRight.return_value = True
    cur.getString.return_value = "[[WA-MATH:n1:0]]"
    xtext.createTextCursorByRange.return_value = cur

    hits = find_tokens(xtext, prefix, token_re, model=None)
    assert len(hits) == 1
    assert hits[0][1].group(0) == "[[WA-MATH:n1:0]]"
    xtext.createTextCursorByRange.assert_called_once_with("START_P1")
    assert cur.goRight.call_args_list[0].args == (2, False)
    assert cur.goRight.call_args_list[1].args == (16, True)


def test_find_tokens_finds_token_nested_in_content_control():
    import re
    from plugin.writer.field_restore import find_tokens
    from tests.testing_utils import FakeUnoPara, FakeUnoPortion

    prefix = "[[WA-FIELD:n2:"
    token_re = re.compile(r"\[\[WA-FIELD:n2:[^\]]+\]\]")
    inner_text = FakeUnoPortion("Text", "[[WA-FIELD:n2:page-number]]")
    setattr(inner_text, "getStart", lambda: "NESTED_START")
    cc = FakeUnoPortion("ContentControl", "[[WA-FIELD:n2:page-number]]", inner=[inner_text])
    para = FakeUnoPara([cc])

    xtext = MagicMock()
    xtext.getString.return_value = "[[WA-FIELD:n2:page-number]]"
    xtext.createEnumeration.return_value = FakeUnoEnum([para])
    cur = MagicMock()
    cur.goRight.return_value = True
    cur.getString.return_value = "[[WA-FIELD:n2:page-number]]"
    xtext.createTextCursorByRange.return_value = cur

    hits = find_tokens(xtext, prefix, token_re, model=None)
    assert len(hits) == 1
    xtext.createTextCursorByRange.assert_called_once_with("NESTED_START")


def test_find_tokens_walks_document_text_frames_and_nested_frame_tables():
    import re
    from plugin.writer import field_restore
    from tests.testing_utils import FakeUnoPara, FakeUnoPortion

    token = "[[WA-EMPTY:abcd1234]]"
    token_re = re.compile(re.escape(token))

    body = MagicMock()
    body.getString.return_value = "Body only"
    body.createEnumeration.return_value = FakeUnoEnum([])

    frame_portion = FakeUnoPortion("Text", token)
    setattr(frame_portion, "getStart", lambda: "FRAME_START")
    frame_para = FakeUnoPara([frame_portion])
    frame_para.getString = lambda: token

    cell_portion = FakeUnoPortion("Text", token)
    setattr(cell_portion, "getStart", lambda: "CELL_START")
    cell_para = FakeUnoPara([cell_portion])
    cell_para.getString = lambda: token
    cell = MagicMock()
    cell.getString.return_value = token
    cell.createEnumeration.side_effect = lambda: FakeUnoEnum([cell_para])
    cell_cur = MagicMock()
    cell_cur.goRight.return_value = True
    cell_cur.getString.return_value = token
    cell.createTextCursorByRange.return_value = cell_cur

    table = MagicMock()
    table.supportsService.side_effect = lambda svc: svc == "com.sun.star.text.TextTable"
    table.getCellNames.return_value = ("A1",)
    table.getCellByName.return_value = cell

    frame_text = MagicMock()
    frame_text.getString.return_value = token
    frame_text.createEnumeration.side_effect = lambda: FakeUnoEnum([frame_para, table])
    frame_cur = MagicMock()
    frame_cur.goRight.return_value = True
    frame_cur.getString.return_value = token
    frame_text.createTextCursorByRange.return_value = frame_cur

    frame = MagicMock()
    frame.getText.return_value = frame_text
    model = MagicMock()
    model.getTextFrames().getElementNames.return_value = ("Box1",)
    model.getTextFrames().getByName.return_value = frame

    with patch.object(field_restore, "uno_same", side_effect=lambda a, b: a is b):
        hits = field_restore.find_tokens(body, token, token_re, model=model)
    assert len(hits) == 2
    assert hits[0][0] is frame_cur
    assert hits[1][0] is cell_cur

    # Passing frame_text directly as text_obj must not visit it twice.
    with patch.object(field_restore, "uno_same", side_effect=lambda a, b: a is b):
        direct_hits = field_restore.find_tokens(frame_text, token, token_re, model=model)
    assert len(direct_hits) == 2

    # Passing a cell inside a frame's table must not revisit that cell via the frame walk.
    with patch.object(field_restore, "uno_same", side_effect=lambda a, b: a is b):
        cell_hits = field_restore.find_tokens(cell, token, token_re, model=model)
    assert [h[0] for h in cell_hits] == [cell_cur, frame_cur]


def test_insert_restored_field_resolves_number_format():
    import uno

    model, text_range, field, _text = _mock_field_range()
    char_locale = uno.createUnoStruct("com.sun.star.lang.Locale")
    char_locale.Language = "en"
    char_locale.Country = "US"
    nf = MagicMock()
    nf.queryKey.return_value = -1
    nf.addNew.return_value = 10041
    model.getNumberFormats.return_value = nf
    model.getPropertyValue.return_value = char_locale

    _insert_restored_field(model, text_range, "date", {"number_format": "MMMM%20d%2C%20yyyy"})

    nf.queryKey.assert_called_once_with("MMMM d, yyyy", char_locale, False)
    nf.addNew.assert_called_once_with("MMMM d, yyyy", char_locale)
    field.setPropertyValue.assert_any_call("IsDate", True)
    field.setPropertyValue.assert_any_call("NumberFormat", 10041)

    # Explicit locale overrides CharLocale.
    nf.reset_mock()
    nf.queryKey.return_value = 10099
    _insert_restored_field(
        model,
        text_range,
        "date",
        {"number_format": "TT.%20MMMM%20JJJJ", "number_format_locale": "de-DE"},
    )
    passed_locale = nf.queryKey.call_args.args[1]
    assert (passed_locale.Language, passed_locale.Country) == ("de", "DE")
    field.setPropertyValue.assert_any_call("NumberFormat", 10099)

    # BCP-47 tags with script subtag map to Language="qlt", Variant=tag.
    nf.reset_mock()
    nf.queryKey.return_value = 10100
    _insert_restored_field(
        model,
        text_range,
        "date",
        {"number_format": "DD.%20MMMM%20YYYY", "number_format_locale": "sr-Latn-RS"},
    )
    qlt_locale = nf.queryKey.call_args.args[1]
    assert (qlt_locale.Language, qlt_locale.Country, qlt_locale.Variant) == ("qlt", "", "sr-Latn-RS")


def test_kept_field_offsets_unchanged_with_nbsp_separator():
    from plugin.writer.field_restore import _kept_field_offsets

    old = "HOST client Acme Ltd end."
    new = "HOSTx client Acme Ltd\xa0end."
    span = (old.index("Acme Ltd"), old.index("Acme Ltd") + len("Acme Ltd"))
    assert _kept_field_offsets(old, [span], new) == [new.index("Acme Ltd")]


def test_kept_field_offsets_edited_word_or_inner_separator_returns_none():
    from plugin.writer.field_restore import _kept_field_offsets

    old = "client Acme Ltd end."
    span = (old.index("Acme Ltd"), old.index("Acme Ltd") + len("Acme Ltd"))
    assert _kept_field_offsets(old, [span], "client Acme Ltdx end.") == [None]
    assert _kept_field_offsets(old, [span], "client Beta Inc end.") == [None]
    assert _kept_field_offsets(old, [span], "client Acme  Ltd end.") == [None]


def test_kept_field_offsets_inserted_prefix_shifts_offset():
    from plugin.writer.field_restore import _kept_field_offsets

    old = "client Acme Ltd end."
    new = "Note: client Acme Ltd\xa0end."
    span = (old.index("Acme Ltd"), old.index("Acme Ltd") + len("Acme Ltd"))
    assert _kept_field_offsets(old, [span], new) == [new.index("Acme Ltd")]


def test_kept_field_offsets_over_word_cap_keeps_prefix_and_suffix_fields():
    from plugin.writer.field_restore import _kept_field_offsets

    old_mid = " ".join(f"a{i}" for i in range(2100))
    new_mid = " ".join(f"b{i}" for i in range(2100))
    old = f"client Acme Ltd {old_mid} tail Beta Inc end."
    new = f"client Acme Ltd {new_mid} more tail Beta Inc end."
    spans = [
        (old.index("Acme Ltd"), old.index("Acme Ltd") + len("Acme Ltd")),
        (old.index("Beta Inc"), old.index("Beta Inc") + len("Beta Inc")),
        (old.index("a5"), old.index("a5") + len("a5")),
    ]
    assert _kept_field_offsets(old, spans, new) == [new.index("Acme Ltd"), new.index("Beta Inc"), None]

    new_nbsp = f"client Acme Ltd\xa0{new_mid} more tail Beta Inc\xa0end."
    assert _kept_field_offsets(old, spans, new_nbsp) == [new_nbsp.index("Acme Ltd"), new_nbsp.index("Beta Inc"), None]

    old_two = f"client Acme Ltd and Foo Bar {old_mid} tail Beta Inc end."
    new_two = f"client Acme Ltd\xa0and Foo Bar\xa0{new_mid} more tail Beta Inc\xa0end."
    spans_two = [
        (old_two.index("Acme Ltd"), old_two.index("Acme Ltd") + len("Acme Ltd")),
        (old_two.index("Foo Bar"), old_two.index("Foo Bar") + len("Foo Bar")),
        (old_two.index("Beta Inc"), old_two.index("Beta Inc") + len("Beta Inc")),
    ]
    assert _kept_field_offsets(old_two, spans_two, new_two) == [
        new_two.index("Acme Ltd"),
        new_two.index("Foo Bar"),
        new_two.index("Beta Inc"),
    ]

    old_prefix = f"client Acme Ltd {old_mid}"
    prefix_span = (old_prefix.index("Acme Ltd"), old_prefix.index("Acme Ltd") + len("Acme Ltd"))
    assert _kept_field_offsets(old_prefix, [prefix_span], f"client Acme Ltdx {new_mid}") == [None]
    assert _kept_field_offsets(old_prefix, [prefix_span], f"client Acme  Ltd {new_mid}") == [None]


def test_paragraph_portion_map_field_text_and_deleted_mask():
    from plugin.writer.field_restore import paragraph_portion_map

    def _portion(kind: str, text: str = "", *, field_pres: str = "", redline_type: str = "", is_start: bool = False):
        p = MagicMock()
        fld = MagicMock()
        fld.getPresentation.return_value = field_pres
        props = {
            "TextPortionType": kind,
            "TextField": fld,
            "RedlineType": redline_type,
            "IsCollapsed": False,
            "IsStart": is_start,
        }
        p.getPropertyValue.side_effect = props.__getitem__
        p.getString.return_value = text
        return p

    p_pre = _portion("Text", "client ")
    p_live_fld = _portion("TextField", field_pres="Acme Ltd")
    p_del_start = _portion("Redline", redline_type="Delete", is_start=True)
    p_del_fld = _portion("TextField", field_pres="OldCo")
    p_del_end = _portion("Redline", redline_type="Delete", is_start=False)
    p_tail = _portion("Text", " end")

    para = MagicMock()
    para.createEnumeration.side_effect = lambda: FakeUnoEnum(
        [p_pre, p_live_fld, p_del_start, p_del_fld, p_del_end, p_tail]
    )

    joined_default, offsets_default, _portions_default = paragraph_portion_map(para, skip_deleted=True)
    assert joined_default == "client \x00\x00 end"
    assert offsets_default == [0, 7, 8, 9]

    live_fields: list[tuple[int, object, str]] = []
    joined_text, offsets_text, _portions_text = paragraph_portion_map(
        para, skip_deleted=True, field_text=True, fields_out=live_fields
    )
    assert joined_text == "client Acme Ltd\x00\x00\x00\x00\x00 end"
    assert offsets_text == [0, 7, 15, 20]
    assert len(live_fields) == 1
    assert live_fields[0][0] == 7
    assert live_fields[0][2] == "Acme Ltd"


def test_replace_span_after_end_rolls_back_when_delete_cursor_fails():
    from plugin.writer.field_restore import _replace_span_after_end

    text_obj = MagicMock()
    span = MagicMock()
    span.getStart.return_value = "START"
    span.getEnd.return_value = "END"
    end_cur = MagicMock()
    drop_cur = MagicMock()
    drop_cur.goRight.return_value = False
    text_obj.createTextCursorByRange.side_effect = lambda r: end_cur if r == "END" else drop_cur

    rolled_back = []
    ok = _replace_span_after_end(text_obj, span, 8, lambda _cur: lambda: rolled_back.append(True))

    assert ok is False
    assert rolled_back == [True]
    drop_cur.setString.assert_not_called()


def _presentation_mismatch_setup():
    from plugin.writer import field_restore

    old_field = MagicMock()
    old = field_restore.RangeFields("HOST fee $1,000.00 due.", ((9, old_field, "$1,000.00"),))

    portion = MagicMock()
    portion.getPropertyValue.return_value = "Text"
    portion.getString.return_value = "HOSTx fee $1,000.00 due."
    portion.getStart.return_value = "P_START"
    para = MagicMock()
    para.supportsService.return_value = False
    para.createEnumeration.return_value = FakeUnoEnum([portion])

    span_cur = MagicMock()
    span_cur.goRight.return_value = True
    span_cur.getString.return_value = "$1,000.00"
    span_cur.getStart.return_value = "SPAN_START"
    span_cur.getEnd.return_value = "SPAN_END"
    end_cur = MagicMock()
    drop_cur = MagicMock()

    text_obj = MagicMock()
    text_obj.createTextCursorByRange.side_effect = (
        lambda r: span_cur if r == "P_START" else (end_cur if r == "SPAN_END" else drop_cur)
    )

    mismatched_copy = MagicMock()
    mismatched_copy.getPresentation.return_value = "1000"

    def _fake_copy(_model, _text, _cur, _src, *, created_out=None, **_kwargs):
        if created_out is not None:
            created_out.append(mismatched_copy)
        return True

    return SimpleNamespace(
        field_restore=field_restore,
        old=old,
        para=para,
        text_obj=text_obj,
        drop_cur=drop_cur,
        mismatched_copy=mismatched_copy,
        fake_copy=_fake_copy,
    )


def test_restore_flattened_fields_backs_out_on_presentation_mismatch():
    case = _presentation_mismatch_setup()

    with patch.object(case.field_restore, "copy_field_into", side_effect=case.fake_copy):
        case.field_restore.restore_flattened_fields(MagicMock(), case.text_obj, case.old, [case.para])

    case.text_obj.removeTextContent.assert_called_once_with(case.mismatched_copy)
    case.drop_cur.setString.assert_not_called()


def test_restore_flattened_fields_raises_when_copy_removal_fails():
    case = _presentation_mismatch_setup()
    case.text_obj.removeTextContent.side_effect = RuntimeError("remove failed")

    with patch.object(case.field_restore, "copy_field_into", side_effect=case.fake_copy):
        with pytest.raises(RuntimeError, match="remove failed"):
            case.field_restore.restore_flattened_fields(MagicMock(), case.text_obj, case.old, [case.para])

    case.drop_cur.setString.assert_not_called()
