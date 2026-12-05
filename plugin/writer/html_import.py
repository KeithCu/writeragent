# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""HTML/StarWriter import, replace, and markup routing for Writer documents.

Header/footer apply uses ``replace_xtext_with_html`` (same StarWriter
insert as the body path, pointed at a region ``XText``). It applies
data-lo-style and data-lo-para like a ``full_document`` write.

CJK ruby: StarWriter concatenates ``<rt>`` into the body. ``ruby_placeholders``
swaps each ``<ruby>`` for a ``[[WA-RUBY:…]]`` token before its base;
``_place_ruby`` deletes the token and sets ``RubyText`` on the base run.
Not a text field — do not use ``TextField.Ruby``.
"""

from __future__ import annotations

import contextlib
import difflib
import html as html_lib
import logging
import re
import uuid
from typing import Any, Callable, Iterable, Iterator, Mapping, NamedTuple, Sequence, TypeVar, cast, final

import uno
from com.sun.star.text.ControlCharacter import PARAGRAPH_BREAK  # type: ignore

from plugin.doc.compound_undo import AGENT_EDIT_UNDO_TITLE, UndoStepOrRollback, WriterCompoundUndo
from plugin.doc.temp_files import with_temp_buffer
from plugin.doc.text_helpers import (
    CLEARABLE_PARA_PROPERTIES,
    DeletionState,
    FAILED,
    TrackedDeletions,
    clear_direct_numbering,
    go_right,
    held_redlines,
    iter_elements,
    iter_table_paragraphs,
    language_at_start,
    live_insert_range,
    normalize_linebreaks as _normalize,
    redline_bounds,
    reset_direct_char_formatting,
    reset_properties_to_default,
    set_paragraph_background,
    uniform_font,
    uniform_language,
    writable_char_names,
)
from plugin.framework.constants import HTML_WRITER_FILTER
from plugin.framework.errors import ToolExecutionError, best_effort, make_tool_error, reraise_if_disposed, uno_read, uno_write
from plugin.framework.html_stripper import escape_prose_angle_brackets, html_to_search_text, text_has_real_html_tag
from plugin.framework.i18n import _
from plugin.framework.uno_context import create_property_value, enum_has_more, supports_service, uno_any, uno_same
from . import field_restore, html_import_styles, html_ruby, hyperlink_fixup, image_placeholders, record_changes
from .html_export import strip_html_boilerplate
from .range_copy import attach_bookmark, is_list_rule, iter_paragraph_bookmarks
from .math.html_math_segment import (
    MathSegment,
    html_fragment_contains_mixed_math,
    html_fragment_contains_tex_math,
    math_placeholders,
)
from .math.math_mml_convert import (
    PARA_CENTER,
    convert_latex_to_starmath,
    convert_mathml_to_starmath,
    insert_writer_math_formula,
)
from .math.math_mml_export import is_math_embed
from .table_nesting import raise_if_range_hosts_nested_table

log = logging.getLogger("writeragent.writer")


def _wrap_html_fragment(html_content: str, extra_css: str | None = None) -> str:
    """Wrap an HTML fragment in a full document structure for LO's filter."""
    if not html_content:
        return html_content
    low = html_content.lower()
    has_html = "<html" in low and "</html>" in low
    has_body = "<body" in low and "</body>" in low
    if has_html and has_body:
        return html_content
    head = '<meta charset="UTF-8">'
    if extra_css:
        head = '<meta charset="UTF-8">\n<style>%s</style>' % extra_css
    return '<!DOCTYPE html>\n<html>\n<head>\n%s\n</head>\n<body>\n%s\n</body>\n</html>' % (head, html_content)


def ensure_html_linebreaks(content: str) -> str:
    """Convert newlines to ``<br>``/``<p>`` when content is plain text
    and the active format is HTML, so LO's filter preserves them.

    Do not ``html.unescape`` here. Entry points normalize complete character
    references while keeping ``< > & " '`` escaped, and the StarWriter filter
    decodes entities itself so escaped markup stays literal text.
    """
    if not content:
        return content

    content = escape_prose_angle_brackets(_normalize(content))
    # Vision/Docling export full documents; nesting another wrapper breaks StarWriter import.
    if re.search(r"<!DOCTYPE\s+html|<html[\s>]", content, re.IGNORECASE):
        content = strip_html_boilerplate(content)
    # A block tag or <br> means the content has its own paragraphs; wrapping it in <p> is invalid.
    if html_import_styles.LINEBREAK_MARKUP_RE.search(content):
        return _wrap_html_fragment(content)

    paras = html_import_styles.plain_paragraphs(content)
    out = []
    for p in paras:
        p_html = p.replace("\n", "<br>\n")
        out.append("<p>%s</p>" % p_html)
    return _wrap_html_fragment("\n".join(out))


_ANNOTATION_SPAN_OPEN_RE = re.compile(
    r"""<span\b[^>]*\stitle=(?:"annotation"|'annotation')[^>]*>""",
    re.IGNORECASE,
)
_SPAN_TAG_RE = re.compile(r"<(/?)span\b[^>]*>", re.IGNORECASE)


def _strip_export_annotations(html: str) -> str:
    """Remove XHTML-exported annotation spans (which nest inner ``<span>`` elements).

    ``filter/source/xslt/odf2xhtml/export/common/body.xsl`` wraps each comment in
    ``<span title="annotation">`` with nested ``<span>`` children for author, date, and note.
    """
    if "annotation" not in html.lower():
        return html
    out: list[str] = []
    pos = 0
    while True:
        match = _ANNOTATION_SPAN_OPEN_RE.search(html, pos)
        if match is None:
            out.append(html[pos:])
            return "".join(out)
        out.append(html[pos : match.start()])
        depth = 1
        scan = match.end()
        while depth > 0:
            tag = _SPAN_TAG_RE.search(html, scan)
            if tag is None:
                return "".join(out)
            if tag.group(1):
                depth -= 1
            elif not tag.group(0).endswith("/>"):
                depth += 1
            scan = tag.end()
        pos = scan


def html_to_plain_text(html_string: str) -> str:
    """Convert HTML to plain search text matching LibreOffice paragraph structure.

    Paragraphs, headings, list items, and table elements are separated by newlines;
    line breaks (<br>) emit a newline. Intra-block whitespace collapses to a single space.
    Drops export-only list labels and ruby because they are not part of the paragraph
    text that search and anchors match.
    """
    if not html_string:
        return ""
    # Plain text without markup or entities needs no parsing.
    if "<" not in html_string and "&" not in html_string:
        return html_string.strip()

    stripped = html_ruby.strip_ruby(html_import_styles.strip_export_list_labels(html_string))
    return html_to_search_text(stripped).strip()


def _parked_cursor(cursor: Any) -> Any:
    """A cursor parked at *cursor*'s end, in the same ``XText``.

    Callers must not move *cursor* to the end of the body instead: a mid-document
    insert would orphan later operations at the body end, and a cursor in a frame,
    cell, or header raises an empty RuntimeException on a range in another text.
    HTML import, ``insertString``, and ``insertTextContent`` all leave a cursor
    parked at the insert point AFTER what they insert (while *cursor* itself
    stays BEFORE it), so returning to the parked cursor continues right after
    the imported content in any text.
    """
    return cursor.getText().createTextCursorByRange(cursor.getEnd())


_LINK_TAG_RE = re.compile(r"<(/?)a(?=[\s/>])([^>]*)>", re.IGNORECASE)
_LINK_ATTR_RE = re.compile(r'\s+([\w:-]+)(\s*=\s*(?:"[^"]*"|\'[^\']*\'|[^\s>]+))?')


def _strip_link_anchor_attrs(open_tag: str) -> str:
    return _LINK_ATTR_RE.sub(
        lambda attr: "" if attr.group(1).lower() in ("id", "name") else attr.group(0),
        open_tag,
    )


def _split_nested_links(html: str) -> str:
    """End a link before each link nested in it and reopen it after.

    SwHTMLParser::NewAnchor (sw/source/filter/html/htmlgrin.cxx) ends the open link at the next
    <a>, so the text after a linked picture inside a text link would lose its link.
    """
    cuts: list[tuple[int, str]] = []
    stack: list[tuple[re.Match[str], list[tuple[int, str]]]] = []
    for m in _LINK_TAG_RE.finditer(html):
        if re.search(r'(?:^|[\s"\'])/$', m.group(2)):
            continue
        if not m.group(1):
            stack.append((m, []))
            continue
        if not stack:
            continue
        tag, inner = stack.pop()
        cuts.extend(inner)
        if stack and re.search(r"\shref\s*=", stack[-1][0].group(2), re.IGNORECASE):
            # NewAnchor -> HasStyleOptions / InsertAttrs (htmlgrin.cxx, htmlctxt.cxx) calls
            # InsertBookmark for id/name, so strip them on the reopened tag to avoid duplicate bookmarks.
            reopen = _strip_link_anchor_attrs(stack[-1][0].group(0))
            stack[-1][1].extend([(tag.start(), "</a>"), (m.end(), reopen)])
    if not cuts:
        return html
    cuts.sort(key=lambda item: item[0])
    out: list[str] = []
    pos = 0
    for idx, piece in cuts:
        out.append(html[pos:idx])
        out.append(piece)
        pos = idx
    out.append(html[pos:])
    return "".join(out)


def insert_html_fragment_at_cursor(
    cursor: Any,
    html_fragment: str,
    *,
    extra_css: str | None = None,
    wrap: bool = True,
    advance: bool = False,
) -> None:
    """Import a fragment via the StarWriter HTML filter at *cursor*.

    When *wrap* is True, wraps bare fragments in a full HTML document.
    *extra_css* is injected into ``<head>`` (e.g. sidebar list margins).
    When *advance* is True, moves *cursor* past the imported content.
    """
    html_fragment = html_import_styles.strip_export_list_labels(
        _split_nested_links(escape_prose_angle_brackets(html_fragment))
    )
    prepared = _wrap_html_fragment(html_fragment, extra_css=extra_css) if wrap else html_fragment
    tail = _parked_cursor(cursor) if advance else None
    with with_temp_buffer(prepared) as (_path, file_url):
        filter_name = HTML_WRITER_FILTER
        filter_props = (create_property_value("FilterName", filter_name),)
        try:
            cursor.insertDocumentFromURL(file_url, filter_props)
        except Exception as e:
            reraise_if_disposed(e)
            # Log insertDocumentFromURL failures with filter and URL so mid-script
            # apply paths surface the underlying UNO error.
            log.error(
                "insertDocumentFromURL failed: type=%s str=%r repr=%r filter=%r url=%r",
                type(e).__name__,
                str(e),
                repr(e),
                filter_name,
                file_url,
                exc_info=e,
            )
            # InsertFile (sw/source/core/unocore/unocrsrhelper.cxx) rejects content inside
            # content controls and input fields with "cannot insert file inside ...".
            if str(e).startswith("cannot insert file inside"):
                raise ToolExecutionError(
                    "LibreOffice cannot insert formatted content here (%s). Use plain text without markup "
                    "inside a content control or input field, or edit outside it." % e,
                    code="MARKUP_IN_CONTROL",
                ) from e
            raise ToolExecutionError(
                "LibreOffice could not import the content (%s)." % (str(e) or type(e).__name__),
                code="HTML_IMPORT_FAILED",
            ) from e
    if tail is not None:
        cursor.gotoRange(tail.getStart(), False)


def _math_attempt_entry(
    seg: MathSegment, snippet: str, *, ok: bool, error: str | None = None
) -> dict[str, Any]:
    """Build a math conversion attempt record for structured tool reporting.

    Kind is reported as "mathml" for XML segments and "tex" for TeX runs.
    Errors are attached only when the conversion failed and yielded a non-empty message.
    """
    kind = "mathml" if seg.kind == "math" else "tex"
    entry: dict[str, Any] = {
        "kind": kind,
        "display_block": seg.display_block,
        "snippet": snippet,
        "ok": ok,
    }
    if not ok and error:
        entry["error"] = error
    return entry


_MATH_TOKEN_RE = re.compile(r"\[\[WA-MATH:([a-zA-Z0-9]+):(\d+)\]\]")


def _place_formulas(
    model: Any,
    ctx: Any,
    text_obj: Any,
    formulas: list[MathSegment],
    nonce: str,
) -> list[dict[str, Any]]:
    """Replace ``[[WA-MATH:<nonce>:<i>]]`` placeholders in *text_obj* with Math formulas.

    Must run after style/ruby application and after ``restore_style`` (a style
    write resets a centred display-math paragraph).
    """
    if not formulas:
        return []
    prefix = f"[[WA-MATH:{nonce}:"
    hits = field_restore.find_tokens(text_obj, prefix, _MATH_TOKEN_RE, model=model)
    by_idx = {int(m.group(2)): cur for cur, m in hits}
    # Read before any split, because splitting for one display formula can leave
    # the next one alone in what was a heading.
    alone = {idx for idx, cur in by_idx.items() if _range_covers_whole_paragraphs(cur)}
    attempts: list[dict[str, Any]] = []
    for idx, seg in enumerate(formulas):
        cursor = by_idx.get(idx)
        if cursor is None:
            snippet = seg.text.replace("\n", " ")[:120]
            attempts.append(
                _math_attempt_entry(seg, snippet, ok=False, error=html_import_styles.MATH_POSITION_LOST)
            )
            continue
        if seg.kind == "tex":
            tex_text = html_import_styles.decode_complete_character_references(seg.text)
            snippet = tex_text.replace("\n", " ")[:120]
            res = convert_latex_to_starmath(ctx, tex_text, display_block=seg.display_block)
        else:
            snippet = seg.text.replace("\n", " ")[:120]
            res = convert_mathml_to_starmath(ctx, seg.text)
        cursor.setString("")
        if not (res.ok and res.starmath):
            fallback = "[Math import failed] " + snippet
            cursor.getText().insertString(cursor, fallback, False)
            log.debug("math import failed: %s snippet=%r", res.error_message, snippet)
            attempts.append(_math_attempt_entry(seg, snippet, ok=False, error=res.error_message))
            continue
        if seg.display_block:
            text = cursor.getText()
            if not cursor.isEndOfParagraph():
                text.insertControlCharacter(cursor, PARAGRAPH_BREAK, False)
                cursor.gotoPreviousParagraph(False)
                cursor.gotoEndOfParagraph(False)
            if not cursor.isStartOfParagraph():
                text.insertControlCharacter(cursor, PARAGRAPH_BREAK, False)
            # A split keeps the heading style on a formula at the heading's start (and everywhere in a
            # style that follows itself), which would add an empty-looking entry to the outline. A formula
            # that was the whole heading keeps the style its author chose.
            if idx not in alone and cursor.getPropertyValue("OutlineLevel") > 0:
                cursor.setPropertyValue("ParaStyleName", "Text body")
            cursor.setPropertyValue("ParaAdjust", PARA_CENTER)
        insert_writer_math_formula(model, cursor, res.starmath, display_block=False)
        attempts.append(_math_attempt_entry(seg, snippet, ok=True))
    return attempts


def _insert_start_anchor(text_obj: Any, cursor: Any) -> Any:
    """Cursor one character before the insert point, or ``None`` at the start of the text."""
    anchor = text_obj.createTextCursorByRange(cursor.getStart())
    return anchor if anchor.goLeft(1, False) else None


def _insert_start_from_anchor(text_obj: Any, anchor: Any, cursor: Any) -> Any:
    """Start of the imported content, from the anchor taken before the import."""
    try:
        if anchor is None:
            return text_obj.getStart()
        start = text_obj.createTextCursorByRange(anchor.getStart())
        start.goRight(1, False)
        return start
    except Exception as exc:
        reraise_if_disposed(exc)
        return cursor


def _place_ruby(
    text_obj: Any, spans: list[html_ruby.ImportRubySpan], nonce: str, *, model: Any = None,
) -> None:
    """Paint ``RubyText`` on the base text after each ``[[WA-RUBY:<nonce>:<i>]]`` token."""
    if not spans:
        return
    prefix = html_ruby.ruby_token_prefix(nonce)
    hits = field_restore.find_tokens(text_obj, prefix, html_ruby.RUBY_TOKEN_RE, model=model)
    for cursor, m in hits:
        idx = int(m.group(2))
        if idx >= len(spans):
            continue
        span = spans[idx]
        cursor.setString("")
        if not go_right(cursor, len(span.base), True) or cursor.getString() != span.base:
            log.warning("_place_ruby: base %r did not match at token %d", span.base, idx)
            continue
        cursor.setPropertyValue("RubyText", span.reading)
        cursor.setPropertyValue("RubyPosition", span.position)
        cursor.setPropertyValue("RubyAdjust", span.adjust)
        if span.char_style:
            cursor.setPropertyValue("RubyCharStyleName", span.char_style)
    if len(hits) < len(spans):
        log.warning("_place_ruby: found %d of %d ruby tokens", len(hits), len(spans))


def _clear_empty_paragraph_marks(text_obj: Any, nonce: str, *, model: Any = None) -> None:
    """Clear ``[[WA-EMPTY:<nonce>]]`` tokens that held empty paragraphs and line breaks during import."""
    token = html_import_styles.empty_paragraph_token(nonce)
    for cursor, _m in field_restore.find_tokens(text_obj, token, re.compile(re.escape(token)), model=model):
        cursor.setString("")


def _restore_tab_marks(text_obj: Any, nonce: str, *, model: Any = None) -> None:
    """Restore ``[[WA-TAB:<nonce>]]`` tokens back to literal tab characters."""
    token = html_import_styles.tab_token(nonce)
    for cursor, _m in field_restore.find_tokens(text_obj, token, re.compile(re.escape(token)), model=model):
        cursor.setString("\t")


def _restore_astral_marks(text_obj: Any, nonce: str, *, model: Any = None) -> None:
    """Restore ``[[WA-CHR:<nonce>:<hex>]]`` tokens back to their original astral code points."""
    prefix = html_import_styles.astral_token_prefix(nonce)
    hits = field_restore.find_tokens(text_obj, prefix, html_import_styles.ASTRAL_TOKEN_RE, model=model)
    for cursor, m in hits:
        cursor.setString(chr(int(m.group(2), 16)))


class _SavedBookmark(NamedTuple):
    """Bookmark captured inside a range before it is replaced."""

    name: str
    is_range: bool
    para_index: int
    covers_whole_para: bool
    at_para_start: bool
    covers_whole_range: bool
    outline_level: int = 0
    range_para_count: int = 0


def _existing_bookmark_checker(
    model: Any,
    replaced_names: frozenset[str] = frozenset(),
) -> Callable[[str], bool]:
    """Predicate returning True when *name* exists in *model* outside *replaced_names*.

    Uses ``hasByName`` rather than ``getElementNames`` because ``SwXBookmarks::getElementNames``
    (``sw/source/core/unocore/unocoll.cxx:1584``) omits ``CROSSREF_HEADING_BOOKMARK`` and
    ``CROSSREF_NUMITEM_BOOKMARK``, whereas ``hasByName`` (:1603) checks all bookmark types.
    """
    bookmarks = uno_read(model.getBookmarks, None)

    def _check(name: str) -> bool:
        if not name or name in replaced_names or bookmarks is None:
            return False
        return uno_read(lambda: bookmarks.hasByName(name), False) is True

    return _check


def _collect_para_bookmarks(
    para: Any,
    para_index: int,
    open_ranges: dict[str, tuple[int, int]],
    closed: list[tuple[str, bool, int, int, int, int]],
    state: DeletionState | None = None,
) -> int:
    """Record point and range bookmarks in *para* via ``iter_paragraph_bookmarks``; return length."""
    marks, offset = iter_paragraph_bookmarks(para, state=state)
    for bm in marks:
        if bm.kind == "point":
            closed.append((bm.name, False, para_index, bm.offset, para_index, bm.offset))
        elif bm.kind == "start":
            open_ranges[bm.name] = (para_index, bm.offset)
        else:
            start = open_ranges.pop(bm.name, None)
            if start is not None:
                closed.append((bm.name, True, start[0], start[1], para_index, bm.offset))
    return offset


def _bookmarks_in_range(rng: Any) -> list[_SavedBookmark]:
    """Snapshot bookmarks wholly inside *rng* (body paragraphs and table cells)."""
    enum = uno_read(lambda: rng.createEnumeration(), None)
    if enum is None:
        return []
    # (name, is_range, start_para, start_off, end_para, end_off)
    closed: list[tuple[str, bool, int, int, int, int]] = []
    open_body: dict[str, tuple[int, int]] = {}
    # Bookmark names are unique per document, so matching start/end names belong to the same cell.
    open_cells: dict[str, tuple[int, int]] = {}
    body_state = DeletionState()
    para_lens: list[int] = []
    para_levels: list[int] = []
    for el in iter_elements(enum):
        if supports_service(el, "com.sun.star.text.TextTable"):
            for cell_para, cell_state in iter_table_paragraphs(el):
                _collect_para_bookmarks(cell_para, -1, open_cells, closed, state=cell_state)
            continue
        if not supports_service(el, "com.sun.star.text.Paragraph"):
            continue
        idx = len(para_lens)
        para_lens.append(_collect_para_bookmarks(el, idx, open_body, closed, state=body_state))
        para_levels.append(int(uno_read(lambda: el.getPropertyValue("OutlineLevel"), 0) or 0))

    para_count = len(para_lens)
    saved: list[_SavedBookmark] = []
    seen: set[str] = set()
    for name, is_range, sp, so, ep, eo in closed:
        if name in seen:
            continue
        seen.add(name)
        covers_para = (
            is_range
            and sp >= 0
            and sp == ep
            and so == 0
            and eo == para_lens[sp]
        )
        # Only multi-paragraph ranges span across paragraph-count changes; a single-paragraph
        # bookmark stays attached to one paragraph instead of stretching over added paragraphs.
        covers_range = (
            is_range
            and para_count > 1
            and sp == 0
            and so == 0
            and ep == para_count - 1
            and eo == para_lens[-1]
        )
        saved.append(
            _SavedBookmark(
                name=name,
                is_range=is_range,
                para_index=sp,
                covers_whole_para=covers_para,
                at_para_start=sp >= 0 and so == 0,
                covers_whole_range=covers_range,
                outline_level=para_levels[sp] if 0 <= sp < para_count else 0,
                range_para_count=para_count,
            )
        )
    return saved


def _dispose_bookmarks(model: Any, names: Iterable[str]) -> None:
    """Dispose existing bookmarks in *names* (records undo in the active undo group)."""
    bookmarks = uno_read(model.getBookmarks, None)
    if bookmarks is None:
        return
    for name in names:
        if uno_read(lambda: bookmarks.hasByName(name), False) is True:
            bookmarks.getByName(name).dispose()


def _place_bookmarks(
    model: Any,
    text_obj: Any,
    targets: Sequence[html_import_styles.BookmarkRangeTarget],
    nonce: str,
) -> list[str]:
    """Replace ``[[WA-BM:<nonce>:S/E:<idx>]]`` tokens with range bookmarks; return unplaced names."""
    if not targets:
        return []
    hits = field_restore.find_tokens(
        text_obj,
        html_import_styles.bookmark_token_prefix(nonce),
        html_import_styles.BOOKMARK_TOKEN_RE,
    )
    entries: list[tuple[Any, Any, str, int]] = []
    for cur, m in hits:
        pos = cur.getText().createTextCursorByRange(cur.getStart())
        entries.append((cur, pos, m.group(2), int(m.group(3))))
    # Delete token strings last-to-first so earlier token cursors stay valid while saved
    # collapsed positions (SwUnoCursor) track the shifts automatically.
    for cur, _pos, _kind, _idx in reversed(entries):
        cur.setString("")
    starts: dict[int, Any] = {}
    ends: dict[int, Any] = {}
    for _cur, pos, kind, idx in entries:
        if kind == "S":
            starts[idx] = pos
        else:
            ends[idx] = pos
    placed = 0
    unplaced: list[str] = []
    for target in targets:
        start_pos = starts.get(target.idx)
        end_pos = ends.get(target.idx)
        if start_pos is None or end_pos is None:
            unplaced.append(target.name)
            continue
        bm_text = start_pos.getText()
        if not uno_same(bm_text, end_pos.getText()):
            unplaced.append(target.name)
            continue
        if attach_bookmark(model, bm_text, start_pos, end_pos, target.name):
            placed += 1
        else:
            unplaced.append(target.name)
    if placed:
        best_effort(lambda: model.getTextFields().refresh(), "_place_bookmarks: refresh text fields failed")
    return unplaced


def _pick_matching_para(new_paras: Sequence[Any], outline_level: int) -> Any:
    """Pick the single new paragraph best matching a replaced paragraph's outline level."""
    if outline_level > 0:
        levels = [int(uno_read(lambda: p.getPropertyValue("OutlineLevel"), 0) or 0) for p in new_paras]
        for para, lvl in zip(new_paras, levels):
            if lvl == outline_level:
                return para
        for para, lvl in zip(new_paras, levels):
            if lvl > 0:
                return para
    return new_paras[0]


def _restore_omitted_replaced_bookmarks(
    model: Any,
    text_obj: Any,
    anchor: Any,
    end_cursor: Any,
    saved: Sequence[_SavedBookmark],
) -> None:
    """Restore whole-paragraph, paragraph-start, or whole-range bookmarks from a replaced range if omitted in the new HTML."""
    if not saved:
        return
    bookmarks = uno_read(model.getBookmarks, None)
    if bookmarks is None:
        return
    missing = [b for b in saved if uno_read(lambda: bookmarks.hasByName(b.name), True) is False]
    if not missing:
        return
    start = _insert_start_from_anchor(text_obj, anchor, end_cursor)
    span_cur = text_obj.createTextCursorByRange(start.getStart())
    span_cur.gotoRange(end_cursor.getEnd(), True)
    new_paras = [
        el for el in iter_elements(span_cur.createEnumeration())
        if supports_service(el, "com.sun.star.text.Paragraph")
    ]
    if not new_paras:
        return
    old_para_count = saved[0].range_para_count
    restored = 0
    for bm in missing:
        # Checked first: a whole-range bookmark has para_index 0 and would otherwise fall into the same-count branch and attach nothing.
        if bm.covers_whole_range:
            if attach_bookmark(model, text_obj, new_paras[0].getStart(), new_paras[-1].getEnd(), bm.name):
                restored += 1
        elif len(new_paras) == old_para_count and 0 <= bm.para_index < len(new_paras):
            para = new_paras[bm.para_index]
            if bm.covers_whole_para:
                if attach_bookmark(model, text_obj, para.getStart(), para.getEnd(), bm.name):
                    restored += 1
            elif bm.at_para_start and not bm.is_range:
                if attach_bookmark(model, text_obj, para.getStart(), None, bm.name):
                    restored += 1
        elif (bm.covers_whole_para or (bm.at_para_start and not bm.is_range)) and (
            old_para_count == 1 or bm.para_index == 0
        ):
            para = _pick_matching_para(new_paras, bm.outline_level)
            end_rng = para.getEnd() if bm.covers_whole_para else None
            if attach_bookmark(model, text_obj, para.getStart(), end_rng, bm.name):
                restored += 1
    if restored:
        best_effort(
            lambda: model.getTextFields().refresh(),
            "_restore_omitted_replaced_bookmarks: refresh text fields failed",
        )


class _RecordedRangeBookmark(NamedTuple):
    """Range bookmark overlapping a recorded replace, with its starting paragraph in the range (0 when starting at or before the first replaced paragraph)."""

    name: str
    para_index: int
    outline_level: int
    bookmark: Any


def _struck_bookmark_names(
    saved: Sequence[_SavedBookmark],
    recorded: Sequence[_RecordedRangeBookmark],
) -> frozenset[str]:
    """Bookmark names still sitting on struck text during a recorded replace."""
    return frozenset(b.name for b in saved) | frozenset(b.name for b in recorded)


def _recorded_range_bookmarks(
    model: Any, rng: Any, *, full_text: Any | None = None
) -> list[_RecordedRangeBookmark]:
    """Range bookmarks overlapping *rng* (or all paragraphs of *full_text*) that need extension.

    Text inserted at a bookmark's start or end stays outside it (``SwTextNode::Update``,
    ``sw/source/core/txtnode/ndtxt.cxx``, i#29942), and a recorded deletion covering both ends of a
    bookmark removes it on Accept All (``isDeleteMark``, ``sw/source/core/doc/docbm.cxx``).
    Bookmarks strictly enclosing *rng* already contain the inserted text and are skipped, as are
    point bookmarks, table-cell bookmarks in another ``XText``, and LibreOffice's
    ``__RefHeading__``/``__RefNumPara__`` cross-reference marks (single-paragraph marks that
    multi-paragraph extension would downgrade).
    """
    if full_text is not None:
        text = full_text
        enum = uno_read(lambda: full_text.createEnumeration(), None)
    else:
        text = rng.getText()
        span = text.createTextCursorByRange(rng.getStart())
        span.gotoStartOfParagraph(False)
        span.gotoRange(rng.getEnd(), True)
        span.gotoEndOfParagraph(True)
        enum = span.createEnumeration()
    if enum is None:
        return []
    bookmarks = None
    seen: set[str] = set()
    hits: list[_RecordedRangeBookmark] = []
    para_count = 0
    for el in iter_elements(enum):
        if supports_service(el, "com.sun.star.text.TextTable"):
            continue
        para_idx = para_count
        para_count += 1
        # skip_deleted=False: the marks of a bookmark over struck text sit inside the deletion.
        marks, _length = iter_paragraph_bookmarks(el, skip_deleted=False)
        for mark in marks:
            if mark.kind == "point" or mark.name in seen or mark.name.startswith(_CROSSREF_BOOKMARK_PREFIXES):
                continue
            seen.add(mark.name)
            if bookmarks is None:
                bookmarks = model.getBookmarks()
            if not bookmarks.hasByName(mark.name):
                continue
            bookmark = bookmarks.getByName(mark.name)
            anchor = bookmark.getAnchor()
            if not uno_same(anchor.getText(), text):
                continue
            effective_para_idx = para_idx
            if full_text is None:
                # Skip disjoint/adjacent bookmarks (anchor.end <= rng.start or anchor.start >= rng.end)
                # and bookmarks strictly enclosing rng (already contain the inserted text).
                if text.compareRegionStarts(anchor.getStart(), rng.getEnd()) <= 0:
                    continue
                if text.compareRegionStarts(anchor.getEnd(), rng.getStart()) >= 0:
                    continue
                if text.compareRegionStarts(anchor, rng) > 0 and text.compareRegionEnds(anchor, rng) < 0:
                    continue
                if text.compareRegionStarts(anchor, rng) > 0:
                    effective_para_idx = 0
            level = int(uno_read(lambda: el.getPropertyValue("OutlineLevel"), 0) or 0)
            hits.append(_RecordedRangeBookmark(mark.name, effective_para_idx, level, bookmark))
    return hits


def _extend_bookmarks_over_insert(
    model: Any,
    text: Any,
    recorded: Sequence[_RecordedRangeBookmark],
    added: Any | None,
    *,
    block: bool = False,
    before_struck: Any | None = None,
    partial_first: bool = False,
) -> None:
    """Re-create each bookmark in *recorded* over its struck old text plus the inserted *added* text.

    After a recorded replace the bookmark still covers the struck old text, and *added* lies beside
    it. ``MarkManager::deleteMarks`` (``sw/source/core/doc/docbm.cxx``) moves a bookmark end that
    lies inside a deleted range out of it, so a flush bookmark spanning both texts ends up on the
    new text after Accept All and on the old text after in-session Reject All. A bookmark wholly
    inside or partly overlapping the replaced range survives Accept All over the new text, at the
    cost of widening to the insertion boundary on Reject All when the new text lands after the
    struck text (because one bookmark name cannot occupy two disjoint spans). Across both inline
    and block multi-paragraph replaces, only bookmarks starting on or before the first replaced
    paragraph (``para_index == 0``) are extended: extending a bookmark that starts in a later
    paragraph (*i* > 0) would pull its start back to struck paragraph 0 on Reject All, silently
    redirecting ``SwGetRefField`` (``sw/source/core/fields/reffld.cxx``) to the wrong paragraph.
    For block replaces (*block* True), the new paragraphs sit before the struck ones and the target
    paragraph is matched via ``_pick_matching_para`` (excluding *before_struck* and later, which a
    trailing-table forward merge can put at *added*'s end). A bookmark removed with the agent's own
    pending insertion no longer exists, or its name now belongs to a freshly imported bookmark, and
    is skipped.
    """
    if not recorded or added is None:
        return
    new_paras: list[Any] = []
    if block:
        for el in iter_elements(added.createEnumeration()):
            if supports_service(el, "com.sun.star.text.TextTable"):
                continue
            if before_struck is not None and text.compareRegionStarts(el.getStart(), before_struck.getStart()) <= 0:
                break
            new_paras.append(el)
        if not new_paras:
            return
    bookmarks = model.getBookmarks()
    for bm in recorded:
        if bm.para_index > 0:
            continue
        if not bookmarks.hasByName(bm.name):
            continue
        mark = bookmarks.getByName(bm.name)
        if not uno_same(mark, bm.bookmark):
            # The original was removed with the agent's own pending insertion and the import
            # re-created this name from the incoming HTML, so it already sits where intended.
            continue
        anchor = mark.getAnchor()
        if block and not partial_first:
            target = _pick_matching_para(new_paras, bm.outline_level)
        else:
            target = added
        start = anchor if text.compareRegionStarts(anchor, target) >= 0 else target
        end = anchor if text.compareRegionEnds(anchor, target) <= 0 else target
        if start is anchor and end is anchor:
            continue
        start_pos = text.createTextCursorByRange(start.getStart())
        end_pos = text.createTextCursorByRange(end.getEnd())
        hidden = bool(mark.getPropertyValue("BookmarkHidden"))
        condition = str(mark.getPropertyValue("BookmarkCondition") or "")
        mark.dispose()
        if attach_bookmark(model, text, start_pos, end_pos, bm.name):
            recreated = bookmarks.getByName(bm.name)
            recreated.setPropertyValue("BookmarkHidden", hidden)
            recreated.setPropertyValue("BookmarkCondition", condition)


def _extend_recorded_bookmarks(
    model: Any,
    text: Any,
    recorded: Sequence[_RecordedRangeBookmark],
    anchor: Any,
    end_cursor: Any,
    *,
    block: bool = False,
    before_struck: Any | None = None,
    partial_first: bool = False,
) -> None:
    """Build the inserted span from *anchor* to *end_cursor* and extend *recorded* bookmarks over it."""
    if not recorded:
        return
    added = text.createTextCursorByRange(
        _insert_start_from_anchor(text, anchor, end_cursor).getStart()
    )
    added.gotoRange(end_cursor.getEnd(), True)
    _extend_bookmarks_over_insert(
        model,
        text,
        recorded,
        added,
        block=block,
        before_struck=before_struck,
        partial_first=partial_first,
    )


_SPACE_RUN_RE = re.compile(r"[ \xa0]+")


def nbsp_space_offsets(text: str, *, prev_char: str = "") -> list[int]:
    """Return offsets of U+00A0 in *text* that represent ordinary spaces after StarWriter import.

    ``XMLTextParagraphExport::exportCharacterData`` (``xmloff/source/text/txtparae.cxx:3757``)
    writes the first space of a mid-paragraph run literally as ``' '`` and only the
    2nd+ spaces as ``<text:s/>``, which ``common/body.xsl:40-65`` (``write-breakable-whitespace``)
    emits as ``&#160;`` followed by alternating ``' '`` / ``&#160;``. Only at paragraph
    start (``bPrevCharIsSpace=true``) does an artifact run begin with ``\\xa0``.
    *prev_char* is the character immediately before *text* (``""`` at paragraph start,
    ``" "`` after an ASCII space, or another character mid-paragraph). Requiring an
    offset-0 run with ``prev_char in ("", " ")`` or ``run[0] == ' '`` preserves real NBSPs
    followed by a space (e.g. ``Section 4.\\xa0 The``) and ``text:tab`` runs (``body.xsl:69``).
    Real leading NBSP and ``a \\xa0b`` cannot be distinguished from ``text:s`` in XHTML and
    are an accepted cost.
    """
    if "\xa0" not in text:
        return []
    offsets: list[int] = []
    for m in _SPACE_RUN_RE.finditer(text):
        run = m.group(0)
        if "\xa0" not in run:
            continue
        if (m.start() == 0 and prev_char in ("", " ")) or run[0] == " ":
            run_start = m.start()
            for idx, ch in enumerate(run):
                if ch == "\xa0":
                    offsets.append(run_start + idx)
    return offsets


def normalize_nbsp_text(text: str, *, prev_char: str = "") -> str:
    """Apply ``nbsp_space_offsets`` to plain text *text*, one paragraph per line.

    *prev_char* is the character immediately before the insertion point (``""`` at
    paragraph start, ``" "`` after an ASCII space, or another character mid-paragraph)
    so leading ``\\xa0`` matches ``_normalize_para_nbsp``'s rule.
    """
    if "\xa0" not in text:
        return text
    lines = text.split("\n")
    out: list[str] = []
    for idx, line in enumerate(lines):
        offsets = nbsp_space_offsets(line, prev_char=prev_char if idx == 0 else "")
        if not offsets:
            out.append(line)
            continue
        chars = list(line)
        for pos in offsets:
            chars[pos] = " "
        out.append("".join(chars))
    return "\n".join(out)


def normalize_replaced_nbsp(old_text: str, new_text: str, *, prev_char: str = "") -> str:
    """Normalize echoed ``\\xa0`` artifacts in *new_text* without altering NBSPs already in *old_text*."""
    if "\xa0" not in new_text:
        return new_text
    if "\xa0" not in old_text:
        return normalize_nbsp_text(new_text, prev_char=prev_char)
    out: list[str] = []
    matcher = difflib.SequenceMatcher(None, old_text, new_text, autojunk=False)
    for tag, _i1, _i2, j1, j2 in matcher.get_opcodes():
        seg = new_text[j1:j2]
        if not seg:
            continue
        if tag == "equal" or "\xa0" not in seg:
            out.append(seg)
            continue
        if j1 == 0:
            seg_prev = prev_char
        else:
            last = out[-1][-1] if out else new_text[j1 - 1]
            seg_prev = "" if last == "\n" else last
        out.append(normalize_nbsp_text(seg, prev_char=seg_prev))
    return "".join(out)


def char_before_range(text_range: Any) -> str:
    """Return ``""`` at paragraph start, else the character immediately before *text_range*."""
    try:
        text = text_range.getText()
        cur = text.createTextCursorByRange(text_range.getStart())
        if cur.isStartOfParagraph():
            return ""
        if cur.goLeft(1, True):
            s = cur.getString()
            return s[-1] if s else ""
    except Exception as exc:
        reraise_if_disposed(exc)
    return ""


def _normalize_para_nbsp(
    xtext: Any,
    para: Any,
    *,
    after_bound: Any = None,
    end_bound: Any = None,
    in_delete: bool = False,
) -> None:
    """Replace ordinary-space U+00A0 artifacts in *para* with ASCII spaces."""
    para_text = uno_read(lambda: para.getString(), None)
    if para_text is not None and "\xa0" not in para_text:
        return
    joined, offsets, para_portions = field_restore.paragraph_portion_map(
        para, skip_deleted=True, in_delete=in_delete,
    )
    hit_offsets = nbsp_space_offsets(joined)
    if not hit_offsets:
        return
    for hit in reversed(hit_offsets):
        cur = field_restore.paragraph_match_cursor(
            xtext, offsets, para_portions, hit, 1, expected="\xa0",
        )
        if cur is None:
            continue
        if after_bound is not None and xtext.compareRegionStarts(cur.getStart(), after_bound) >= 0:
            continue
        if end_bound is not None and xtext.compareRegionStarts(cur.getEnd(), end_bound) < 0:
            continue
        cur.setString(" ")


def _normalize_imported_nbsp(
    model: Any,
    text_obj: Any,
    *,
    end: Any = None,
    after_anchor: Any = None,
    deletions: TrackedDeletions | None = None,
    depth: int = 0,
) -> None:
    """Restore ordinary spaces from U+00A0 artifacts in the imported range."""
    if depth >= field_restore.MAX_NESTED_TEXT_DEPTH:
        return
    if deletions is None:
        deletions = TrackedDeletions(model)
    try:
        after_bound = after_anchor.getStart() if after_anchor is not None else None
        end_bound = end.getStart() if end is not None else None
        if after_bound is not None and end_bound is not None:
            range_cur = text_obj.createTextCursorByRange(after_bound)
            range_cur.gotoRange(end_bound, True)
            if range_cur.isCollapsed():
                return
            enum = range_cur.createEnumeration()
        else:
            enum = text_obj.createEnumeration()
        if enum is None:
            return
        for el in iter_elements(enum):
            if el is None:
                break
            if supports_service(el, "com.sun.star.text.TextTable"):
                anchor = uno_read(lambda: el.getAnchor(), None)
                anchor_start = uno_read(lambda: anchor.getStart(), None) if anchor is not None else None
                if anchor_start is not None:
                    if end_bound is not None and text_obj.compareRegionStarts(anchor_start, end_bound) != 1:
                        continue
                    if after_bound is not None and text_obj.compareRegionStarts(anchor_start, after_bound) >= 0:
                        continue
                cell_names: tuple[str, ...] | list[str] = uno_read(lambda: el.getCellNames(), ()) or ()
                for name in cell_names:
                    cell = uno_read(lambda: el.getCellByName(name), None)
                    if cell is not None:
                        _normalize_imported_nbsp(model, cell, deletions=deletions, depth=depth + 1)
                continue
            if end_bound is not None and text_obj.compareRegionStarts(el.getStart(), end_bound) != 1:
                continue
            in_delete = deletions.state_at(el).in_delete if deletions else False
            _normalize_para_nbsp(
                text_obj, el, after_bound=after_bound, end_bound=end_bound, in_delete=in_delete,
            )
    except Exception as exc:
        reraise_if_disposed(exc)
        log.debug("_normalize_imported_nbsp enumeration failed: %s", exc)


def _raise_if_import_tokens_left(text_obj: Any, nonce: str, *, model: Any = None) -> None:
    """Fail loudly if any empty-paragraph, tab, ruby, or field token survived post-import cleanup.

    Runs inside the caller's undo-rollback guard so raising restores the document unchanged
    rather than leaving a placeholder token visible to the user.
    """
    pattern = re.compile(
        rf"\[\[WA-(?:EMPTY|TAB|CHR|RUBY|FIELD):{re.escape(nonce)}(?::[^\]]*)?\]\]"
    )
    leftover = field_restore.first_remaining_token(text_obj, pattern, model=model)
    if leftover is FAILED:
        raise ToolExecutionError("HTML import could not verify that all placeholder tokens were cleared.")
    if isinstance(leftover, str):
        raise ToolExecutionError(f"HTML import left placeholder token {leftover!r} in the document.")


def _finish_html_import(
    model: Any,
    text_obj: Any,
    ruby_spans: list[html_ruby.ImportRubySpan],
    nonce: str,
    *,
    end: Any = None,
    after_anchor: Any = None,
    marked_empty: bool = False,
    marked_tabs: bool = False,
    marked_astral: bool = False,
    bookmark_ranges: Sequence[html_import_styles.BookmarkRangeTarget] = (),
    normalize_nbsp: bool = True,
) -> list[str]:
    """Run post-import ruby, field, empty/tab, astral, bookmark-range, and space restoration.

    Returns names of range bookmarks that could not be placed.
    """
    if marked_astral:
        _restore_astral_marks(text_obj, nonce, model=model)
    _place_ruby(text_obj, ruby_spans, nonce, model=model)
    field_restore.restore_field_placeholders(model, text_obj, nonce=nonce)
    if marked_empty:
        _clear_empty_paragraph_marks(text_obj, nonce, model=model)
    if marked_tabs:
        _restore_tab_marks(text_obj, nonce, model=model)
    unplaced_bms = (
        _place_bookmarks(model, text_obj, bookmark_ranges, nonce)
        if bookmark_ranges
        else []
    )
    if normalize_nbsp:
        _normalize_imported_nbsp(model, text_obj, end=end, after_anchor=after_anchor)
    _raise_if_import_tokens_left(text_obj, nonce, model=model)
    return unplaced_bms


def _table_count(model: Any) -> int | None:
    """Table count from model.getTextTables(). Disposal propagates."""
    # Invariant: uno_read raises DocumentDisposedError, so table verification never reports success on a closed doc.
    tables = uno_read(lambda: model.getTextTables(), None)
    if tables is None:
        return None
    return uno_read(lambda: tables.getCount(), None)


def raise_if_no_table_added(added: int | None) -> None:
    """Raise TABLE_INSERT_FAILED when an import that carried a <table> added none."""
    if added is not None and added <= 0:
        raise ToolExecutionError("Table insert produced no table in document.", code="TABLE_INSERT_FAILED")


def _sections_at(cursor: Any) -> list[Any]:
    """Return the TextSection chain at *cursor* (a cursor, paragraph or table), innermost first."""
    out: list[Any] = []
    section = uno_read(lambda: cursor.getPropertyValue("TextSection"), None)
    while section is not None:
        out.append(section)
        cur_sec: Any = section
        section = uno_read(lambda: cur_sec.getParentSection(), None)
    return out


def enclosing_index(element: Any) -> Any | None:
    """The document index (such as a TOC) holding *element* (a paragraph, table or text range), or None."""
    # DocumentIndex climbs to the enclosing index (SwXTextSection, unosect.cxx
    # WID_SECT_DOCUMENT_INDEX), so the innermost section answers for the whole chain.
    sections = _sections_at(element)
    return sections[0].getPropertyValue("DocumentIndex") if sections else None


def _host_text(text: Any) -> Any:
    """Outermost XText holding *text*: walks ``ParentText`` up through ``SwXCell`` and ``SwXTextFrame``; None for a page-anchored frame.

    (``SwXCell::getPropertyValue`` in ``sw/source/core/unocore/unotbl.cxx`` and
    ``SwXFrame::getPropertyValue`` in ``sw/source/core/unocore/unoframe.cxx``.)
    """
    while text is not None and text.getImplementationName() in ("SwXCell", "SwXTextFrame"):
        text = text.getPropertyValue("ParentText")
    return text


def in_header_footer(text: Any) -> bool:
    """Return True when *text* lives inside a Writer header or footer.

    Walks ``ParentText`` up through table cells and text frames
    (``SwXCell::getPropertyValue`` in ``sw/source/core/unocore/unotbl.cxx`` and
    ``SwXFrame::getPropertyValue`` in ``sw/source/core/unocore/unoframe.cxx``).
    A page-anchored frame has ``ParentText == None`` and counts as body.
    """
    host = _host_text(text)
    return host is not None and host.getImplementationName() == "SwXHeadFootText"


def _iter_body_sections(model: Any) -> Iterator[tuple[str, Any]]:
    """Yield ``(name, section)`` for each text section outside headers and footers.

    A section in a table cell or text frame belongs to the text that holds the
    table or frame anchor (``ParentText`` via ``SwXCell::getPropertyValue`` in
    ``sw/source/core/unocore/unotbl.cxx`` and ``SwXFrame::getPropertyValue``
    in ``sw/source/core/unocore/unoframe.cxx``). A frame anchored to a page
    number has no parent text, so its sections count as body sections. Checking
    the implementation name rather than ``TextSection`` handles table-only body
    sections whose anchor text is ``SwXBodyText``.
    """
    sections = model.getTextSections()
    for name in sections.getElementNames():
        section = sections.getByName(name)
        if not in_header_footer(section.getAnchor().getText()):
            yield name, section


def raise_if_hidden_section(model: Any) -> None:
    """Refuse full_document when the document has any hidden or conditional body section.

    A full read returns hidden section text, and importing that HTML back
    creates a visible section instead. Also ``SwXTextCursor::gotoStart``
    (``sw/source/core/unocore/unoobj.cxx``) skips a leading hidden section,
    leaving it in place while overwriting what follows. Also covers a section
    whose condition currently shows it (``IsVisible=False``), because the
    rewrite would drop the condition and LibreOffice aborts when such a
    section starts the body and is deleted (reproduces in pure UNO: paragraph before
    the section, select all, ``setString("")``).
    """
    hidden_names = [
        name for name, sec in _iter_body_sections(model)
        if not sec.getPropertyValue("IsVisible")
    ]
    if hidden_names:
        names = ", ".join(repr(n) for n in hidden_names)
        raise ToolExecutionError(
            f"Document has hidden or conditional sections ({names}) that target='full_document' would delete, reveal or skip over; "
            "nothing was changed. Edit the text outside them with target='search' (old_content, or anchors that do not span a hidden section). "
            "Only if the user wants them replaced, make them unconditionally visible first with section_set_visibility (visible=true).",
            code="HIDDEN_SECTION",
        )


def raise_if_protected_sections(model: Any) -> None:
    """Refuse full_document when it would delete a protected body section.

    Index sections are left to the DOCUMENT_INDEX refusal in apply_content. A
    read-then-write brings a protected section back unprotected, and Writer
    refuses the same edit by hand (``SwPaM::HasReadonlySel``,
    ``sw/source/core/crsr/pam.cxx``).
    """
    names = [
        name for name, section in _iter_body_sections(model)
        if section.getPropertyValue("IsProtected") and section.getPropertyValue("DocumentIndex") is None
    ]
    if names:
        raise ToolExecutionError(
            "Document has protected section(s) %s and target='full_document' would replace them without their protection; "
            "nothing was changed. Edit the text outside them with target='search' (old_content, or anchors that do not span a protected section). "
            "Only if the user wants the protected text replaced, unprotect it first with section_set_protection."
            % ", ".join(repr(n) for n in names),
            code="PROTECTED_SECTION",
        )


class EditLock(NamedTuple):
    """Why an edit must not happen: error code, what is locked (section name or cell list), model-facing message."""

    code: str
    subject: str
    message: str

    def error(self) -> dict[str, Any]:
        return make_tool_error(self.message, code=self.code)


def append_locked_matches_note(res: dict[str, Any], locks: Sequence[EditLock]) -> None:
    """Append the skipped-locked-matches note to an ok tool response when *locks* is non-empty."""
    if res.get("status") != "ok" or not locks:
        return
    subjects = ", ".join(repr(n) for n in dict.fromkeys(lock.subject for lock in locks))
    if all(lock.code in ("PROTECTED_SECTION", "LINKED_SECTION", "CELLS_PROTECTED") for lock in locks):
        note = f" {len(locks)} more match(es) are in protected or linked content ({subjects}) and were not changed."
    else:
        note = f" {len(locks)} more match(es) could not be replaced ({subjects}) and were not changed."
    res["message"] = res.get("message", "").rstrip() + note


class RangeObject(NamedTuple):
    """One non-text object or section hazard found inside a text range.

    ``kind`` is a stable category for callers:
    - Inline/anchored objects: ``comment``, ``bookmark`` (range bookmark),
      ``point_bookmark`` (collapsed bookmark), ``footnote``, ``field``, ``form_field``,
      ``content_control``, ``frame``, ``chart``, ``shape``, ``image``, ``math``,
      ``reference_mark``, ``index_mark``, ``metadata``, ``ruby``, ``page_break``,
      ``formatted_table``.
    - Always-blocking section hazards: ``index`` (protected index at an endpoint),
      ``protected_section``, ``linked_section`` (at an endpoint).
    - Replace-only section hazards (enforced when ``replacing=True``): ``replace_index``
      (an unprotected index at an endpoint, or any index enclosed by the range),
      ``hidden_section``, ``enclosed_linked_section``, ``section_boundary``,
      ``nested_section`` (plain section whose parent section surrounds the range),
      ``formatted_section`` (under ``full_document=True``, endpoint section with columns or indents),
      ``enclosed_formatted_section`` (wholly enclosed section with columns or indents, refused under
      ``full_document=True`` or ``check_enclosed_formatted_sections=True``).
    - Informational only (recorded in the inventory, does not block on its own):
      ``enclosed_section`` (unprotected, visible, unlinked plain section wholly
      enclosed by the range, including a nested one whose parent is also wholly enclosed).

    ``label`` names the object for tool messages; ``name`` is the underlying
    object/section/field-title name when known.
    """

    kind: str
    label: str
    name: str
    code: str


_TEXT_AND_MARKER_PORTIONS = frozenset(("Text", "SoftPageBreak", "Redline", "LineBreak"))
_FORM_FIELD_PORTIONS = frozenset(("TextFieldStart", "TextFieldSeparator", "TextFieldEnd", "TextFieldStartEnd"))
_EXEMPT_BOOKMARK_NAMES = frozenset(("_GoBack",))
_CROSSREF_BOOKMARK_PREFIXES = ("__RefHeading__", "__RefNumPara__")
_BLOCKING_BREAK_TYPES = frozenset((
    "PAGE_BEFORE",
    "PAGE_AFTER",
    "PAGE_BOTH",
    "COLUMN_BEFORE",
    "COLUMN_AFTER",
    "COLUMN_BOTH",
))
_BREAK_CHECK_PROPS = ("BreakType", "PageDescName", "PageNumberOffset")
_SECTION_LOCK_KINDS = frozenset((
    "index",
    "replace_index",
    "protected_section",
    "hidden_section",
    "linked_section",
    "enclosed_linked_section",
    "section_boundary",
    "nested_section",
    "formatted_section",
    "enclosed_formatted_section",
    "enclosed_section",
))


_HORI_LEFT = 3  # text::HoriOrientation::LEFT (StarWriter HTML import default)
_HORI_FULL = 6  # text::HoriOrientation::FULL (TextTable.initialize default)
_PARA_ADJUST_LEFT = 0
_PARA_ADJUST_START = 5  # SvxAdjust::ParaStart (include/editeng/svxenum.hxx:79)
_IMPORT_DEFAULT_BORDER = 18  # 0.18 mm (~0.5 pt) thin line set by TextTable.initialize


def _direct_break_label(kind_tag: str, val: str) -> str:
    return f"page/column break ({val})" if kind_tag == "break" else f"page-style break ({val!r})"


def _direct_page_break(elem: Any) -> tuple[str, str] | None:
    """Return ``("break", value)`` or ``("page", name)`` when *elem* has a direct break or page style.

    Paragraphs inherit ``BreakType`` and ``PageDescName`` from their style (``SwXParagraph`` reads
    the item set with parent lookup, ``sw/source/core/unocore/unoparagraph.cxx:466``), and
    paragraph styles survive write-back, so only ``DIRECT_VALUE`` is a loss. ``TextTable`` has
    no ``XPropertyState`` and no style-inherited break, so its values are always direct.
    """
    has_state = not supports_service(elem, "com.sun.star.text.TextTable")
    bt_direct = (
        not has_state
        or uno_read(lambda: elem.getPropertyState("BreakType").value, "") == "DIRECT_VALUE"
    )
    if bt_direct:
        bt = uno_read(lambda: elem.getPropertyValue("BreakType").value, "")
        if isinstance(bt, str) and bt in _BLOCKING_BREAK_TYPES:
            return ("break", bt)
    pd_direct = (
        not has_state
        or uno_read(lambda: elem.getPropertyState("PageDescName").value, "") == "DIRECT_VALUE"
    )
    if pd_direct:
        pd = uno_read(lambda: elem.getPropertyValue("PageDescName"), "")
        if isinstance(pd, str) and pd:
            return ("page", pd)
    return None


def _has_border_line(line: Any) -> bool:
    if line is None:
        return False
    outer = uno_read(lambda: line.OuterLineWidth, 0)
    inner = uno_read(lambda: line.InnerLineWidth, 0)
    return (isinstance(outer, int) and outer > _IMPORT_DEFAULT_BORDER) or (
        isinstance(inner, int) and inner > 0
    )


def _uno_prop(obj: Any, prop: str, default: Any) -> Any:
    return uno_read(lambda: obj.getPropertyValue(prop), default)


def _cell_has_formatting(tbl: Any, cell_name: str) -> bool:
    cell = uno_read(lambda: tbl.getCellByName(cell_name), None)
    if cell is None:
        return False
    if uno_read(lambda: cell.getType().value, "") in ("VALUE", "FORMULA"):
        return True
    cell_bc = _uno_prop(cell, "BackColor", -1)
    if isinstance(cell_bc, int) and cell_bc != -1:
        return True
    if any(
        _has_border_line(_uno_prop(cell, bp, None))
        for bp in ("TopBorder", "BottomBorder", "LeftBorder", "RightBorder")
    ):
        return True
    for para in iter_elements(uno_read(lambda: cell.createEnumeration(), None)):
        if supports_service(para, "com.sun.star.text.TextTable"):
            return True
        pstyle = _uno_prop(para, "ParaStyleName", "")
        if isinstance(pstyle, str) and pstyle and pstyle not in ("Table Contents", "Standard"):
            return True
        padj = _uno_prop(para, "ParaAdjust", _PARA_ADJUST_LEFT)
        if isinstance(padj, int) and padj not in (_PARA_ADJUST_LEFT, _PARA_ADJUST_START):
            return True
    return False


def _table_has_formatting(tbl: Any) -> bool:
    """True when *tbl* has formatting or cell types that our HTML write-back drops.

    A table written by our own HTML import (and plain 1-row ``TextTable.initialize`` tables with
    default 0.05pt borders) reads back with ``HoriOrient`` LEFT/FULL, ``Table Contents``/``Standard``
    cell style, ``ParaAdjust`` LEFT/ParaStart, no background/margins/breaks/repeat-header, and
    TEXT/EMPTY cells, so those pass; anything richer loses formatting on write-back.
    """
    if uno_read(lambda: tbl.getPropertyValue("RepeatHeadline"), False) is True:
        return True
    hrc = uno_read(lambda: tbl.getPropertyValue("HeaderRowCount"), 0)
    if isinstance(hrc, int) and hrc > 0:
        return True
    tpl = uno_read(lambda: tbl.getPropertyValue("TableTemplateName"), "")
    if isinstance(tpl, str) and tpl:
        return True
    bc = uno_read(lambda: tbl.getPropertyValue("BackColor"), -1)
    if isinstance(bc, int) and bc != -1:
        return True
    if uno_read(lambda: tbl.getPropertyValue("KeepTogether"), False) is True:
        return True
    if uno_read(lambda: tbl.getPropertyValue("Split"), True) is False:
        return True
    for margin_prop in ("TopMargin", "BottomMargin", "LeftMargin", "RightMargin"):
        margin = uno_read(lambda: tbl.getPropertyValue(margin_prop), 0)
        if isinstance(margin, int) and margin > 0:
            return True
    ho = uno_read(lambda: tbl.getPropertyValue("HoriOrient"), _HORI_FULL)
    if isinstance(ho, int) and ho not in (_HORI_LEFT, _HORI_FULL):
        return True
    tb = uno_read(lambda: tbl.getPropertyValue("TableBorder2"), None)
    if tb is not None:
        default_lines: tuple[Any, ...] = ()
        lines = uno_read(
            lambda: (tb.TopLine, tb.BottomLine, tb.LeftLine, tb.RightLine, tb.HorizontalLine, tb.VerticalLine),
            default_lines,
        )
        if any(_has_border_line(line) for line in lines):
            return True
    cell_names: list[Any] = uno_read(lambda: list(tbl.getCellNames()), [])
    rows = uno_read(lambda: tbl.getRows().getCount(), 0)
    cols = uno_read(lambda: tbl.getColumns().getCount(), 0)
    if isinstance(rows, int) and rows > 0 and (not isinstance(cols, int) or cols <= 0 or len(cell_names) != rows * cols):
        return True
    return any(_cell_has_formatting(tbl, cell_name) for cell_name in cell_names)


def _table_formatting_object(tbl: Any) -> RangeObject | None:
    if not _table_has_formatting(tbl):
        return None
    tbl_name = uno_read(lambda: str(tbl.getName() or ""), "")
    label = f"formatted table {tbl_name!r}" if tbl_name else "formatted table"
    return RangeObject("formatted_table", label, tbl_name, "OBJECT_IN_REPLACE_RANGE")


def _classify_frame_content(obj: Any) -> RangeObject:
    """Classify one UNO object from a ``Frame`` portion or paragraph content enumeration."""
    name = uno_read(lambda: str(obj.getName() or ""), "")
    if supports_service(obj, "com.sun.star.text.TextGraphicObject"):
        label = f"picture {name!r} (Frame)" if name else "picture (Frame)"
        return RangeObject("image", label, name, "OBJECT_IN_REPLACE_RANGE")
    if supports_service(obj, "com.sun.star.text.TextEmbeddedObject"):
        if is_math_embed(obj):
            label = f"formula {name!r} (Frame)" if name else "formula (Frame)"
            return RangeObject("math", label, name, "OBJECT_IN_REPLACE_RANGE")
        label = f"chart or embedded object {name!r} (Frame)" if name else "chart or embedded object (Frame)"
        return RangeObject("chart", label, name, "OBJECT_IN_REPLACE_RANGE")
    if supports_service(obj, "com.sun.star.text.TextFrame"):
        label = f"frame {name!r} (Frame)" if name else "frame (Frame)"
        return RangeObject("frame", label, name, "OBJECT_IN_REPLACE_RANGE")
    if supports_service(obj, "com.sun.star.drawing.Shape"):
        label = f"drawing shape {name!r} (Frame)" if name else "drawing shape (Frame)"
        return RangeObject("shape", label, name, "OBJECT_IN_REPLACE_RANGE")
    label = f"anchored frame {name!r} (Frame)" if name else "anchored frame (Frame)"
    return RangeObject("frame", label, name, "OBJECT_IN_REPLACE_RANGE")


def _classify_portion(portion: Any, kind: str, *, single_paragraph: bool = False) -> list[RangeObject]:
    """Classify one non-text ``TextPortion`` into zero or more ``RangeObject`` entries."""
    if not kind or kind in _TEXT_AND_MARKER_PORTIONS:
        return []
    if kind in ("Annotation", "AnnotationEnd"):
        author = uno_read(lambda: str(portion.getPropertyValue("TextField").getPropertyValue("Author") or ""), "")
        label = f"comment by {author!r} ({kind})" if author else f"comment ({kind})"
        return [RangeObject("comment", label, author, "OBJECT_IN_REPLACE_RANGE")]
    if kind == "Bookmark":
        bm_name = uno_read(lambda: str(portion.getPropertyValue("Bookmark").getName() or ""), "")
        # _mcp_* are WriterAgent's own session-only heading locators (re-created by get_tree).
        # _GoBack is Word's transient last-edit cursor bookmark: DOCX import keeps it as a real
        # bookmark (sw/qa/extras/ooxmlexport/ooxmlexport20.cxx), Word regenerates it, and nothing
        # references it.
        if bm_name.startswith("_mcp_") or bm_name in _EXEMPT_BOOKMARK_NAMES:
            return []
        # CrossRefHeadingBookmark / CrossRefNumItemBookmark survive single-paragraph deletes
        # in Writer (isDeleteMark in sw/source/core/doc/docbm.cxx:1025-1029: bDeleteMark = &rStt != &rEnd).
        if single_paragraph and bm_name.startswith(_CROSSREF_BOOKMARK_PREFIXES):
            return []
        is_collapsed = bool(uno_read(lambda: portion.getPropertyValue("IsCollapsed"), False))
        bm_kind = "point_bookmark" if is_collapsed else "bookmark"
        label = f"bookmark {bm_name!r} (Bookmark)" if bm_name else "bookmark (Bookmark)"
        return [RangeObject(bm_kind, label, bm_name, "OBJECT_IN_REPLACE_RANGE")]
    if kind == "Footnote":
        fn = uno_read(lambda: portion.getPropertyValue("Footnote"), None)
        is_endnote = fn is not None and supports_service(fn, "com.sun.star.text.Endnote")
        label = "endnote (Footnote)" if is_endnote else "footnote or endnote (Footnote)"
        return [RangeObject("footnote", label, "", "OBJECT_IN_REPLACE_RANGE")]
    if kind == "TextField":
        tf = uno_read(lambda: portion.getPropertyValue("TextField"), None)
        title = field_restore.restorable_field_title(tf)
        label = f"field {title!r} (TextField)" if title else "field (TextField)"
        return [RangeObject("field", label, title, "OBJECT_IN_REPLACE_RANGE")]
    if kind in _FORM_FIELD_PORTIONS:
        return [RangeObject("form_field", f"form field ({kind})", "", "OBJECT_IN_REPLACE_RANGE")]
    if kind == "ContentControl":
        return [RangeObject("content_control", "content control (ContentControl)", "", "OBJECT_IN_REPLACE_RANGE")]
    if kind == "ReferenceMark":
        rm_name = uno_read(lambda: str(portion.getPropertyValue("ReferenceMark").getName() or ""), "")
        label = f"reference mark {rm_name!r} (ReferenceMark)" if rm_name else "reference mark (ReferenceMark)"
        return [RangeObject("reference_mark", label, rm_name, "OBJECT_IN_REPLACE_RANGE")]
    if kind == "DocumentIndexMark":
        return [RangeObject("index_mark", "index mark (DocumentIndexMark)", "", "OBJECT_IN_REPLACE_RANGE")]
    if kind == "InContentMetadata":
        return [RangeObject("metadata", "metadata field (InContentMetadata)", "", "OBJECT_IN_REPLACE_RANGE")]
    if kind == "Ruby":
        return [RangeObject("ruby", "ruby annotation (Ruby)", "", "OBJECT_IN_REPLACE_RANGE")]
    if kind == "Frame":
        contents = uno_read(lambda: portion.createContentEnumeration("com.sun.star.text.TextContent"), None)
        objs = [_classify_frame_content(obj) for obj in iter_elements(contents) if obj is not None]
        return objs or [RangeObject("frame", "anchored frame (Frame)", "", "OBJECT_IN_REPLACE_RANGE")]
    return [RangeObject(kind.lower(), f"{kind} ({kind})", "", "OBJECT_IN_REPLACE_RANGE")]


def _inventory_range_sections(doc: Any, text_range: Any) -> list[RangeObject]:
    """List section and document-index hazards touched, crossed, or enclosed by *text_range*.

    The enclosed check compares only sections in *text_range*'s own text
    (``uno_same(anchor.getText(), text)``), so a protected section inside a table cell or
    frame wholly inside a body selection is not caught here.
    """
    if doc is None or uno_read(lambda: doc.getTextSections().hasElements(), False) is not True:
        return []
    start = uno_read(lambda: text_range.getStart(), None)
    end = uno_read(lambda: text_range.getEnd(), None)
    if start is None or end is None:
        return []
    out: list[RangeObject] = []
    seen: set[tuple[str, str]] = set()

    def _add(obj: RangeObject) -> None:
        key = (obj.kind, obj.name)
        if key not in seen:
            seen.add(key)
            out.append(obj)

    def _is_linked(sec: Any) -> bool:
        return bool(
            uno_read(lambda: sec.getPropertyValue("FileLink").FileURL, "")
            or uno_read(lambda: sec.getPropertyValue("DDECommandType"), "")
        )

    def _index_name(doc_idx: Any, fallback: str) -> str:
        return uno_read(lambda: str(doc_idx.getName() or ""), "") or fallback

    def _section_has_layout(sec: Any) -> bool:
        cols = uno_read(lambda: sec.getPropertyValue("TextColumns").getColumnCount(), 0)
        if isinstance(cols, int) and cols > 1:
            return True
        return any(
            isinstance(val, int) and val != 0
            for val in (
                _uno_prop(sec, prop, 0)
                for prop in ("SectionLeftMargin", "SectionRightMargin")
            )
        )

    start_secs = _sections_at(start)
    end_secs = _sections_at(end)
    for section in (*start_secs, *end_secs):
        name = section.getName()
        doc_idx = uno_read(lambda: section.getPropertyValue("DocumentIndex"), None)
        is_prot = bool(uno_read(lambda: section.getPropertyValue("IsProtected"), False))
        # Read IsVisible (WID_SECT_VISIBLE = !IsHidden(), unosect.cxx) rather than
        # IsCurrentlyVisible so conditional sections are also guarded even when currently shown:
        # their condition can flip.
        is_vis = bool(uno_read(lambda: section.getPropertyValue("IsVisible"), True))
        # Kinds that lock every caller (protected, linked) come before hidden_section, which
        # locks only replacements, so a hidden section still reports its stronger lock.
        if is_prot:
            if doc_idx is not None:
                _add(RangeObject("index", f"index {name!r}", name, "PROTECTED_SECTION"))
            else:
                _add(RangeObject("protected_section", f"protected section {name!r}", name, "PROTECTED_SECTION"))
        elif _is_linked(section):
            _add(RangeObject("linked_section", f"linked section {name!r}", name, "LINKED_SECTION"))
        elif not is_vis:
            _add(RangeObject("hidden_section", f"hidden section {name!r}", name, "HIDDEN_SECTION"))
        elif doc_idx is not None:
            idx_name = _index_name(doc_idx, name)
            _add(RangeObject("replace_index", f"index {idx_name!r}", idx_name, "DOCUMENT_INDEX"))
        if _section_has_layout(section):
            _add(RangeObject("formatted_section", f"section {name!r}", name, "SECTION_BOUNDARY"))

    text = uno_read(lambda: text_range.getText(), None)
    if text is None or uno_read(lambda: text.compareRegionStarts(start, end), 0) == 0:
        return out

    start_names = [s.getName() for s in start_secs]
    end_names = [s.getName() for s in end_secs]
    sections = doc.getTextSections()
    for name in sections.getElementNames():
        section = sections.getByName(name)
        anchor = uno_read(lambda: section.getAnchor(), None)
        if anchor is None:
            continue
        if not (
            uno_same(anchor.getText(), text)
            and uno_read(lambda: text.compareRegionStarts(start, anchor) >= 0, False)
            and uno_read(lambda: text.compareRegionEnds(end, anchor) <= 0, False)
        ):
            continue
        doc_idx = uno_read(lambda: section.getPropertyValue("DocumentIndex"), None)
        is_prot = bool(uno_read(lambda: section.getPropertyValue("IsProtected"), False))
        # Same deliberate IsVisible check as above for conditional sections.
        is_vis = bool(uno_read(lambda: section.getPropertyValue("IsVisible"), True))
        # Kinds that lock every caller (protected) come before replace-only hidden_section
        # so a hidden protected section still reports PROTECTED_SECTION.
        if doc_idx is not None:
            idx_name = _index_name(doc_idx, name)
            _add(RangeObject("replace_index", f"index {idx_name!r}", idx_name, "DOCUMENT_INDEX"))
        elif is_prot:
            _add(RangeObject("protected_section", f"protected section {name!r}", name, "PROTECTED_SECTION"))
        elif not is_vis:
            _add(RangeObject("hidden_section", f"hidden section {name!r}", name, "HIDDEN_SECTION"))
        elif _is_linked(section):
            _add(RangeObject("enclosed_linked_section", f"linked section {name!r}", name, "LINKED_SECTION"))
        elif name not in start_names and name not in end_names:
            # A nested plain section whose parent surrounds the range would be deleted while
            # its outer section survives; when its parent is also wholly enclosed (e.g.
            # Select-All over an unprotected body), both stay informational so whole-body
            # replacement still succeeds. Keep layout independent of nested_section so
            # nested_section continues to block search/selection replaces.
            parent = uno_read(lambda: section.getParentSection(), None)
            if parent is not None and uno_read(
                lambda: parent.getName() in start_names and parent.getName() in end_names, False
            ):
                _add(RangeObject("nested_section", f"nested section {name!r}", name, "SECTION_BOUNDARY"))
            else:
                _add(RangeObject("enclosed_section", f"section {name!r}", name, "SECTION_BOUNDARY"))
            if _section_has_layout(section):
                _add(RangeObject("enclosed_formatted_section", f"section {name!r}", name, "SECTION_BOUNDARY"))

    if start_names != end_names:
        reported_names = {
            obj.name for obj in out if obj.kind not in ("formatted_section", "enclosed_formatted_section")
        }
        for sec_name in dict.fromkeys((*start_names, *end_names)):
            if (sec_name in start_names) != (sec_name in end_names) and sec_name not in reported_names:
                _add(RangeObject("section_boundary", f"section {sec_name!r}", sec_name, "SECTION_BOUNDARY"))
    return out


def _range_elements(text_range: Any) -> list[Any]:
    """Return the top-level paragraph/table elements enclosed by *text_range*."""
    text = uno_read(lambda: text_range.getText(), None)
    is_xtext = text is not None and uno_same(text_range, text)
    if not is_xtext and text is not None:
        if uno_read(lambda: text.compareRegionStarts(text_range.getStart(), text_range.getEnd()) == 0, False):
            return []
        # Create a cursor on text_range's own XText so findFirst ranges inside a table cell
        # enumerate the cell's paragraphs rather than the outer TextTable (unoobj2.cxx:597).
        enum_target = uno_read(lambda: text.createTextCursorByRange(text_range), None)
        if enum_target is None:
            enum_target = text_range
    else:
        enum_target = text_range

    enum = uno_read(lambda: enum_target.createEnumeration(), None)
    if enum is None:
        return []
    return list(iter_elements(enum))


def _read_table_name(tbl: Any) -> str:
    return uno_read(lambda: str(tbl.getName() or ""), "")


def _range_table_names(text_range: Any) -> list[str]:
    """Return the names of top-level TextTables enclosed by *text_range* in order."""
    names: list[str] = []
    for elem in _range_elements(text_range):
        if supports_service(elem, "com.sun.star.text.TextTable"):
            name = _read_table_name(elem)
            if name:
                names.append(name)
    return names


def _get_table(tables_obj: Any, name: str) -> Any:
    return uno_read(lambda: tables_obj.getByName(name), None)


def _restore_table_names(
    tables_obj: Any,
    new_names: Sequence[str],
    old_names: Sequence[str],
    existing_names: frozenset[str],
) -> None:
    """Rename newly imported tables back to *old_names* when counts match 1-to-1.

    Tool calls, cross-references, and charts (``ChartTableName``, ``unotbl.cxx:3035-3042``)
    refer to a table by name, whereas HTML import always mints a new ``TableN``. Matching is
    by position in document order, so reordering tables moves the names with the positions.
    """
    if len(new_names) != len(old_names) or not old_names:
        return
    pairs = [
        (cur, target)
        for cur, target in zip(new_names, old_names)
        if cur != target and target not in existing_names
    ]
    if not pairs:
        return
    # Stage every rename through a temporary name so swapped default names (e.g. Table2, Table1)
    # never collide in SwXTextTable::setName (unotbl.cxx:3016-3024).
    staged: list[tuple[str, str, str]] = []
    for cur, target in pairs:
        tmp = f"__wa_tbl_{uuid.uuid4().hex[:8]}"
        tbl = _get_table(tables_obj, cur)
        if tbl is None or not uno_write(lambda: tbl.setName(tmp)):
            continue
        staged.append((tmp, target, cur))
    refused: list[Any] = []
    taken: set[str] = set()
    for tmp, target, _cur in staged:
        tbl = _get_table(tables_obj, tmp)
        if tbl is None:
            continue
        if uno_write(lambda: tbl.setName(target)):
            taken.add(target)
        else:
            refused.append(tbl)
    # SwXTextTable::setName refuses names with '.' or a space (unotbl.cxx:3006-3010),
    # which ODF files and the Table Properties dialog allow, and an earlier target may have
    # taken the refused table's own import name, so assign any remaining free import name
    # instead of leaving the temporary name in the document.
    free = [cur for _tmp, _target, cur in staged if cur not in taken]
    for tbl, name in zip(refused, free):
        uno_write(lambda: tbl.setName(name))


def _inventory_range_portions(
    text_range: Any,
    *,
    recurse_tables: bool = False,
    include_paragraph_anchored: bool = False,
    check_table_formatting: bool = False,
    include_paragraph_breaks: bool = False,
    expected_block_count: int | None = None,
) -> list[RangeObject]:
    """List non-text portions (and optionally paragraph-anchored objects) inside *text_range*."""
    elems = _range_elements(text_range)
    if not elems:
        return []
    single_para = len(elems) == 1 and not supports_service(elems[0], "com.sun.star.text.TextTable")
    count_mismatch = expected_block_count is not None and expected_block_count != len(elems)
    partial_last_keeps_break: bool | None = None
    out: list[RangeObject] = []
    for idx, elem in enumerate(elems):
        if supports_service(elem, "com.sun.star.text.TextTable"):
            if idx > 0:
                # HTML import restores direct breaks on paragraphs (verified post-import by
                # _raise_if_direct_breaks_lost), never on TextTables.
                brk = _direct_page_break(elem)
                if brk is not None:
                    kind_tag, val = brk
                    out.append(
                        RangeObject("page_break", _direct_break_label(kind_tag, val), val, "OBJECT_IN_REPLACE_RANGE")
                    )
            if check_table_formatting:
                tbl_obj = _table_formatting_object(elem)
                if tbl_obj is not None:
                    out.append(tbl_obj)
            if recurse_tables:
                cell_names: list[Any] = uno_read(lambda: list(elem.getCellNames()), [])
                for cell_name in cell_names:
                    cell = uno_read(lambda: elem.getCellByName(cell_name), None)
                    if cell is not None:
                        out.extend(
                            _inventory_range_portions(
                                cell,
                                recurse_tables=True,
                                include_paragraph_anchored=include_paragraph_anchored,
                            )
                        )
            continue
        if idx > 0 and (include_paragraph_breaks or count_mismatch):
            # Inline replacements join every covered paragraph into paragraph 0, and a block
            # replacement whose block count differs from the match cannot pair paragraph 2+
            # (except a partial last paragraph when >= 2 blocks remain and rejoin its tail).
            skip_partial_last = False
            if not include_paragraph_breaks and expected_block_count is not None and expected_block_count >= 2 and idx == len(elems) - 1:
                if partial_last_keeps_break is None:
                    partial_last_keeps_break = not _range_paragraph_edges(text_range)[1]
                skip_partial_last = partial_last_keeps_break
            if not skip_partial_last:
                brk = _direct_page_break(elem)
                if brk is not None:
                    kind_tag, val = brk
                    out.append(
                        RangeObject("page_break", _direct_break_label(kind_tag, val), val, "OBJECT_IN_REPLACE_RANGE")
                    )
        p_enum = uno_read(lambda: elem.createEnumeration(), None)
        for portion in iter_elements(p_enum):
            kind = str(uno_read(lambda: portion.getPropertyValue("TextPortionType"), "") or "")
            if kind and kind not in _TEXT_AND_MARKER_PORTIONS:
                out.extend(_classify_portion(portion, kind, single_paragraph=single_para))
        if include_paragraph_anchored:
            contents = uno_read(
                lambda: elem.createContentEnumeration("com.sun.star.text.TextContent"),
                None,
            )
            for obj in iter_elements(contents):
                if obj is not None:
                    out.append(_classify_frame_content(obj))
    return out


def inventory_range_objects(
    doc: Any,
    text_range: Any,
    *,
    check_sections: bool = True,
    check_portions: bool = True,
    recurse_tables: bool = False,
    include_paragraph_anchored: bool = False,
    check_table_formatting: bool = False,
    include_paragraph_breaks: bool = False,
    expected_block_count: int | None = None,
) -> list[RangeObject]:
    """Return every non-text object and section hazard held by *text_range* in order.

    This is the single inventory owner shared across all Writer replace paths (anchors,
    ``old_content``, regex, selection, ``full_document``, and ``table_set_cell``) and table
    empty-cell checks. Pass ``include_paragraph_anchored=True`` to also list ``AT_PARAGRAPH``
    objects via ``SwXParagraph::createContentEnumeration``. Direct page/column/page-style
    breaks on ``TextTable`` elements are always checked from the second element onward.
    Direct paragraph breaks from the second element onward are included when
    ``include_paragraph_breaks=True`` (inline content that joins paragraphs) or when
    ``expected_block_count`` differs from the range's element count (``all_matches`` block
    pre-skip; ``0`` means no replacement paragraph can be paired when the content has a
    table, so every paragraph break on element 2+ is listed); block writes verify
    paragraph-break restoration post-import via ``_raise_if_direct_breaks_lost``, and
    table-cell callers (``plain_text_blockers``, ``guard_value_or_formula_cell``,
    empty-table-shell checks) rely on Writer ignoring page breaks inside table cells
    (``PageInsertBreak``). Pass ``check_table_formatting=True`` to include formatted tables.
    """
    items: list[RangeObject] = []
    if check_sections:
        items.extend(_inventory_range_sections(doc, text_range))
    if check_portions:
        items.extend(
            _inventory_range_portions(
                text_range,
                recurse_tables=recurse_tables,
                include_paragraph_anchored=include_paragraph_anchored,
                check_table_formatting=check_table_formatting,
                include_paragraph_breaks=include_paragraph_breaks,
                expected_block_count=expected_block_count,
            )
        )
    return items


def _section_lock_from_objects(
    objects: Sequence[RangeObject],
    *,
    replacing: bool,
    full_document: bool = False,
    check_enclosed_formatted_sections: bool = False,
) -> EditLock | None:
    """Turn the first blocking section or index hazard in *objects* into an ``EditLock``.

    When *replacing* is False (formatting, style changes, or non-replace inserts), enclosed
    index and linked sections are skipped: formatting across a linked section is not an edit
    lost on update, and ``ToxHeader``/``ToxContent`` sections are exempt in
    ``SwPaM::HasReadonlySel`` (``sw/source/core/crsr/pam.cxx:837``). When *replacing* is True,
    enclosed index, hidden, linked, and nested sections plus crossed section boundaries are
    all refused because replacing would delete, reveal, sever, or join across them. When
    *full_document* is True, ``section_boundary``/``nested_section`` are skipped (the entire
    body is being replaced) while ``formatted_section`` and ``enclosed_formatted_section``
    (columns or indents) are refused. When *check_enclosed_formatted_sections* is True on a
    non-``full_document`` replace (untracked ``selection``, ``search``, anchor replaces, and
    their ``dry_run`` rows), wholly enclosed sections with columns or indents are also refused
    so replacing cannot drop their layout.
    """
    for obj in objects:
        if obj.kind == "index":
            return EditLock("PROTECTED_SECTION", obj.name, (
                f"The edit falls inside the index {obj.name!r} (such as a table of contents), whose rows "
                "the next index update rebuilds from the headings; nothing was changed. Edit the "
                "heading itself, or change one row with index_refresh_toc_entry, "
                "index_insert_toc_entry or index_delete_toc_entry."))
        if replacing and obj.kind == "replace_index":
            return EditLock("DOCUMENT_INDEX", obj.name, (
                f"The edit spans or encloses the index {obj.name!r} (such as a table of contents), which "
                "replacing would delete or turn into plain text; nothing was changed. Edit text on one "
                "side of the index, or refresh entries with index_refresh_toc_entry or index_update_all."))
        if obj.kind == "protected_section":
            return EditLock("PROTECTED_SECTION", obj.name, (
                f"The edit touches or encloses the protected section {obj.name!r}; nothing was changed. "
                "Only if the user wants that text edited, unprotect it first with section_set_protection."))
        if replacing and obj.kind == "hidden_section":
            return EditLock("HIDDEN_SECTION", obj.name, (
                f"The edit touches or spans the hidden or conditional section {obj.name!r}, which replacing "
                "would delete or reveal; nothing was changed. Narrow the edit so it stays outside that "
                "section, or make it unconditionally visible first with section_set_visibility."))
        if obj.kind == "linked_section" or (replacing and obj.kind == "enclosed_linked_section"):
            return EditLock("LINKED_SECTION", obj.name, (
                f"The edit touches or encloses the section {obj.name!r}, which is linked to another source "
                "and is overwritten from it when the link updates; nothing was changed. Edit text outside "
                "it or tell the user to edit the source."))
        if replacing and not full_document and obj.kind in ("section_boundary", "nested_section"):
            if obj.kind == "nested_section":
                msg = (
                    f"The edit encloses the nested section {obj.name!r}, which replacing would delete; "
                    "nothing was changed. Edit text inside and outside the nested section separately."
                )
            else:
                msg = (
                    f"The edit crosses the boundary of section {obj.name!r}, which replacing would move "
                    "paragraphs into or out of; nothing was changed. Edit text inside and outside the "
                    "section separately."
                )
            return EditLock("SECTION_BOUNDARY", obj.name, msg)
        if full_document and obj.kind in ("formatted_section", "enclosed_formatted_section"):
            return EditLock("SECTION_BOUNDARY", obj.name, (
                f"The document contains section {obj.name!r} with columns or indents, which "
                "target='full_document' cannot rebuild; nothing was changed. Edit text inside or "
                "around the section with target='search' instead."
            ))
        if (
            replacing
            and not full_document
            and check_enclosed_formatted_sections
            and obj.kind == "enclosed_formatted_section"
        ):
            return EditLock("SECTION_BOUNDARY", obj.name, (
                f"The edit encloses section {obj.name!r} with columns or indents, which replacing "
                "would delete; nothing was changed. Edit text inside and outside the section separately."
            ))
    return None


def section_lock(
    doc: Any,
    text_range: Any,
    *,
    replacing: bool = False,
    check_enclosed_formatted_sections: bool = False,
) -> EditLock | None:
    """The lock when *text_range* touches, crosses, or encloses a guarded section or index, else None.

    UNO writes ignore section protection, so an edit there would change text the user locked,
    which Writer refuses by hand. Delegates to ``inventory_range_objects`` (section check only).
    Matches Writer's ``SwPaM::HasReadonlySel`` (``sw/source/core/crsr/pam.cxx:837``): always
    refuses when start or end lies in a protected section (including a protected index) or when
    a non-collapsed range encloses a protected non-index section, and always refuses a file- or
    DDE-linked section at start or end because it is overwritten from its source on update
    (``SwIntrnlSectRefLink::DataChanged``, ``sw/source/core/docnode/section.cxx``). When
    *replacing* is True, also refuses enclosed index, hidden/conditional, linked, and nested
    sections plus non-collapsed ranges that cross a plain section boundary (which Writer's
    ``SwContentNode::CanJoinNext`` would otherwise join across); pass
    *check_enclosed_formatted_sections=True* (untracked ``selection``, ``search``, anchor
    replaces, and their ``dry_run`` rows) to also refuse wholly enclosed sections with columns
    or indents. The enclosed check compares only sections in *text_range*'s own text, so a
    protected section inside a table cell or frame wholly inside a body selection is not
    caught here.
    """
    return _section_lock_from_objects(
        inventory_range_objects(doc, text_range, check_sections=True, check_portions=False),
        replacing=replacing,
        check_enclosed_formatted_sections=check_enclosed_formatted_sections,
    )


_ANCHOR_ID_RE = re.compile(r'<a\b[^>]*?\s(?:id|name)\s*=\s*["\']([^"\']+)["\']', re.IGNORECASE)


def _carried_anchor_ids(content: str) -> frozenset[str]:
    """Bookmark names carried as ``<a id="...">`` / ``<a name="...">`` in replacement HTML.

    ``_ANCHOR_ID_RE`` requires whitespace before ``id``/``name`` so ``data-id`` (which creates
    no bookmark) is excluded.
    """
    if not content or "<a" not in content.lower():
        return frozenset()
    return frozenset(html_lib.unescape(m.group(1)) for m in _ANCHOR_ID_RE.finditer(content))


def _object_lock_message(subject: str, *, code: str, full_document: bool = False) -> str:
    if code == "OBJECT_IN_ANCHOR_RANGE":
        return (
            f"The range from start_anchor through end_anchor contains {subject}; "
            "with Track Changes off, replacing the range would delete it. "
            "Choose anchors that leave that object outside the range, use its dedicated tool, "
            "or ask the user to turn on Track Changes."
        )
    if full_document:
        return (
            f"Cannot replace the document with target='full_document' because it contains {subject}, "
            "which full_document would delete or corrupt; nothing was changed. Edit the surrounding "
            "text with target='search', use the dedicated tool, or ask the user to turn on Track Changes."
        )
    return (
        f"Cannot replace this range because it contains {subject}, which replacing would "
        "delete or corrupt; nothing was changed. Narrow the edit so it stays on one side "
        "of that object, use the dedicated tool, or ask the user to turn on Track Changes."
    )


def range_replace_lock(
    doc: Any,
    ranges: Sequence[Any],
    *,
    content: str = "",
    code: str = "OBJECT_IN_REPLACE_RANGE",
    check_sections: bool = True,
    recurse_tables: bool = False,
    include_paragraph_anchored: bool = False,
    check_table_formatting: bool = False,
    tables: Sequence[Any] = (),
    full_document: bool = False,
    replacing: bool = True,
    newlines_make_blocks: bool = False,
    expected_block_count: int | None = None,
) -> EditLock | None:
    """Return an ``EditLock`` when replacing *ranges* with *content* would destroy a guarded object.

    Uses ``inventory_range_objects`` as the single inventory owner. Section and index locks are
    reported with their dedicated codes (``DOCUMENT_INDEX``, ``HIDDEN_SECTION``,
    ``PROTECTED_SECTION``, ``LINKED_SECTION``, ``SECTION_BOUNDARY``); inline objects, direct
    table breaks, direct paragraph breaks when *content* collapses paragraphs inline or
    *expected_block_count* disagrees with a range's element count, and (when
    ``check_table_formatting=True``) formatted tables that *content* does not carry back are
    refused with *code* naming every distinct object found. Tables in *tables* are checked whole
    for formatting, for callers whose ranges cover only those tables' cells. Fields and formulas
    are matched per instance because import recreates one object per carried span or formula;
    ruby stays a boolean because Writer reports both a start and an end ``Ruby`` portion per
    annotation.
    """
    include_paragraph_breaks = _content_collapses_paragraphs(
        content, newlines_make_blocks=newlines_make_blocks,
    )
    objects: list[RangeObject] = []
    for rng in ranges:
        objects.extend(
            inventory_range_objects(
                doc,
                rng,
                check_sections=check_sections,
                check_portions=True,
                recurse_tables=recurse_tables,
                include_paragraph_anchored=include_paragraph_anchored,
                check_table_formatting=check_table_formatting,
                include_paragraph_breaks=include_paragraph_breaks,
                expected_block_count=expected_block_count,
            )
        )
    for tbl in tables:
        tbl_obj = _table_formatting_object(tbl)
        if tbl_obj is not None:
            objects.append(tbl_obj)
    if not objects:
        return None
    if check_sections:
        sec_lock = _section_lock_from_objects(
            objects,
            replacing=replacing,
            full_document=full_document,
        )
        if sec_lock is not None:
            return sec_lock
    carried_images = image_placeholders.carried_image_names(content, doc)
    carried_frames = image_placeholders.carried_frame_ids(content)
    carried_fields = field_restore.carried_field_counts(content)
    carried_bookmarks = _carried_anchor_ids(content)
    carried_range_bookmarks = (
        frozenset(r.name for r in html_import_styles.prepare_bookmarks_for_import(content, "").ranges)
        if content and "data-lo-bookmark-end" in content.lower()
        else frozenset()
    )
    carried_math = len(math_placeholders(content, "")[1]) if content else 0
    has_ruby = bool(content) and bool(html_ruby.ruby_placeholders(content, "")[1])
    blocked: list[RangeObject] = []
    for obj in objects:
        if obj.kind in _SECTION_LOCK_KINDS:
            continue
        if obj.kind == "image" and obj.name and obj.name in carried_images:
            continue
        if obj.kind in ("frame", "shape") and image_placeholders.carries_frame_object(carried_frames, obj.name):
            continue
        if obj.kind == "field" and obj.name and carried_fields[obj.name] > 0:
            carried_fields[obj.name] -= 1
            continue
        # Point bookmarks survive via <a id="name"/>; range bookmarks survive when
        # <span data-lo-bookmark-end="name"/> is also carried.
        if obj.kind == "point_bookmark" and obj.name and obj.name in carried_bookmarks:
            continue
        if obj.kind == "bookmark" and obj.name and obj.name in carried_range_bookmarks:
            continue
        if obj.kind == "math" and carried_math > 0:
            carried_math -= 1
            continue
        if obj.kind == "ruby" and has_ruby:
            continue
        blocked.append(obj)
    if not blocked:
        return None
    labels = list(dict.fromkeys(obj.label for obj in blocked))
    subject = ", ".join(labels)
    return EditLock(code, subject, _object_lock_message(subject, code=code, full_document=full_document))


def is_value_or_formula_cell(text_obj: Any) -> bool:
    """True when *text_obj* is a Writer table cell holding a numeric value or formula."""
    return uno_read(lambda: text_obj.getType().value, None) in ("VALUE", "FORMULA")


def guard_value_or_formula_cell(
    doc: Any,
    cell: Any,
    *,
    recording: bool,
    cell_label: str = "This cell",
) -> None:
    """Refuse tracked or object-destroying writes to a VALUE/FORMULA cell before any mutation.

    SwXCell::setString clears RES_BOXATR_VALUE and RES_BOXATR_FORMULA (sw_setString, unotbl.cxx),
    so rejecting a tracked change would not restore the formula/value, and an untracked whole-cell
    setString would delete any inline or anchored objects elsewhere in the cell.
    """
    if recording:
        raise ToolExecutionError(
            f"{cell_label} holds a formula or a number value. Writer cannot record replacing it as a "
            "tracked change: rejecting the change would bring back its text as plain text, not the "
            "formula or value, so the cell was not changed. Tell the user; they can edit the cell "
            "themselves.",
            code="CELL_VALUE_NOT_TRACKABLE",
        )
    if (obj_lock := range_replace_lock(doc, [cell], check_sections=False)) is not None:
        raise ToolExecutionError(obj_lock.message, code=obj_lock.code)


def plain_text_blockers(
    doc: Any,
    text_obj: Any,
    *,
    check_paragraphs: bool = True,
    include_paragraph_anchored: bool = True,
) -> list[str]:
    """Return human-readable labels for content in *text_obj* that is more than plain text.

    *include_paragraph_anchored* also lists AT_PARAGRAPH objects (default); pass False when the caller's write keeps them.
    """
    blockers: list[str] = [
        obj.label
        for obj in inventory_range_objects(
            doc,
            text_obj,
            check_sections=False,
            check_portions=True,
            include_paragraph_anchored=include_paragraph_anchored,
        )
    ]
    enum = uno_read(lambda: text_obj.createEnumeration(), None)
    if enum is None:
        return list(dict.fromkeys(blockers))
    para_count = 0
    for elem in iter_elements(enum):
        if supports_service(elem, "com.sun.star.text.TextTable"):
            blockers.append("a nested table")
            continue
        para_count += 1
        if uno_read(lambda: bool(elem.getPropertyValue("NumberingIsNumber")), False):
            blockers.append("list numbering")
        p_enum = uno_read(lambda: elem.createEnumeration(), None)
        if p_enum is None:
            continue
        for portion in iter_elements(p_enum):
            ptype = uno_read(lambda: portion.TextPortionType, "Text")
            if ptype == "LineBreak":
                blockers.append("a line break")
            elif ptype == "Text":
                if uno_read(lambda: bool(portion.getPropertyValue("HyperLinkURL")), False):
                    blockers.append("a hyperlink")
                if uno_read(lambda: bool(portion.getPropertyValue("CharStyleName")), False):
                    blockers.append("a character style")
    if check_paragraphs and para_count > 1:
        blockers.insert(0, "multiple paragraphs")
    return list(dict.fromkeys(blockers))


def pending_change_authors(model: Any, region: Any | None = None) -> list[str]:
    """Authors (first-seen order) of pending Insert/Delete redlines in *region* (a header, footer or
    note XText, with its tables and frames), or, when None, everywhere outside headers and footers."""
    redlines = model.getRedlines()
    authors: list[str] = []
    seen: set[str] = set()
    for rl in held_redlines(redlines):
        if rl.getPropertyValue("RedlineType") not in record_changes.INSERT_DELETE_REDLINES:
            continue
        text, _start, _end = redline_bounds(rl)
        if region is not None:
            if not uno_same(_host_text(text), region):
                continue
        elif in_header_footer(text):
            continue
        author = str(rl.getPropertyValue("RedlineAuthor") or "Unknown Author")
        if author not in seen:
            seen.add(author)
            authors.append(author)
    return authors


_FULL_DOCUMENT_ADVICE = (
    "Edit the text around them with target='search' (old_content, or start_anchor/end_anchor that do not span a tracked change). "
    "To replace the whole document, ask the user to turn on Track Changes or the record/wait review mode first, or to resolve those changes."
)


def raise_if_pending_changes_untracked(
    model: Any,
    region: Any | None = None,
    *,
    rewrite: str = "target='full_document'",
    advice: str = _FULL_DOCUMENT_ADVICE,
) -> None:
    """Refuse an unrecorded whole-text rewrite over pending Insert/Delete redlines.

    Without recording, clearing the text with ``setString("")`` removes every redline in that
    ``XText`` (``DocumentContentOperationsManager::DeleteRangeImplImpl``), whoever made it;
    writing back read text also silently accepts pending insertions. While recording,
    ``PreAppendDeleteRedline`` keeps another author's deletion and ``PreAppendForeignRedline``
    stacks the new deletion on another author's insertion, so nothing is lost. When *region* is
    None (``full_document``), header and footer redlines are untouched and do not count; when
    *region* is a header, footer or note ``XText``, only redlines hosted inside it count. Checks
    the live ``RecordChanges`` state, so record/wait mode (enabled by ``EditReviewSession.__enter__``)
    passes.
    """
    if record_changes.is_recording_changes(model):
        return
    authors = pending_change_authors(model, region)
    if authors:
        names = ", ".join(repr(a) for a in authors)
        subject = "Document" if region is None else "The text"
        raise ToolExecutionError(
            f"{subject} has pending tracked insertions or deletions (by {names}) and Track Changes is off, "
            f"so {rewrite} would remove them without review; nothing was changed. {advice}",
            code="PENDING_TRACKED_CHANGES",
        )


_STAMPED_CHAR_STYLE_PROPS = (
    "CharHeight",
    "CharHeightAsian",
    "CharHeightComplex",
    "CharPosture",
    "CharPostureAsian",
    "CharPostureComplex",
    "CharColor",
    "CharWeight",
    "CharWeightAsian",
    "CharWeightComplex",
    "CharFontName",
    "CharFontNameAsian",
    "CharFontNameComplex",
)

# Direct paragraph properties in SwHTMLParser::CallParser's GetParaAttr item set
# (sw/source/filter/html/swhtml.cxx:586-591: RES_PARATR_BEGIN..RES_PARATR_CONNECT_BORDER
# excluding RES_PARATR_NUMRULE, plus RES_LR_SPACE..RES_UL_SPACE and XATTR_FILL_*).
# CLEARABLE_PARA_PROPERTIES also brings in ParaKeepTogether (RES_KEEP), which sits outside
# GetParaAttr; that is harmless in _STAMPED_STYLE_PROPS because SwHTMLParser never stamps it,
# so _clear_stamped_style_attrs only ever clears values that actually landed as direct overrides.
_STAMPED_PARA_PROPERTIES = CLEARABLE_PARA_PROPERTIES + (
    "ParaLineSpacing",
    "ParaContextMargin",
    "ParaTabStops",
    "ParaWidows",
    "ParaOrphans",
    "ParaIsHyphenation",
    "ParaHyphenationNoCaps",
    "ParaHyphenationNoLastWord",
    "ParaHyphenationMaxLeadingChars",
    "ParaHyphenationMaxTrailingChars",
    "ParaHyphenationCompoundMinLeadingChars",
    "ParaHyphenationCompoundMinTrailingChars",
    "ParaHyphenationMaxHyphens",
    "ParaHyphenationMinWordLength",
    "ParaHyphenationZone",
    "ParaHyphenationZoneAlways",
    "ParaHyphenationZoneColumn",
    "ParaHyphenationZonePage",
    "ParaHyphenationZoneSpread",
    "ParaHyphenationKeep",
    "ParaHyphenationKeepType",
    "ParaHyphenationKeepLine",
    "ParaRegisterModeActive",
    "ParaVertAlignment",
    "SnapToGrid",
    "DropCapFormat",
    "DropCapWholeWord",
    "ParaExpandSingleWord",
    "ParaLastLineAdjust",
    "ParaIsHangingPunctuation",
    "ParaIsCharacterDistance",
    "ParaIsForbiddenRules",
    "ParaIsConnectBorder",
)

# Direct paragraph properties outside swhtml.cxx:586-591 (copied by lcl_CopyStyle,
# DocumentRedlineManager.cxx:433-436, or left on reused host paragraphs).
_NON_STAMPED_PARA_PROPERTIES = (
    "LeftBorder",
    "RightBorder",
    "TopBorder",
    "BottomBorder",
    "LeftBorderDistance",
    "RightBorderDistance",
    "TopBorderDistance",
    "BottomBorderDistance",
    "ParaShadowFormat",
    "OutlineLevel",
    "WritingMode",
    "WritingModeAutomatic",
)

_STAMPED_STYLE_PROPS = _STAMPED_CHAR_STYLE_PROPS + _STAMPED_PARA_PROPERTIES

# All non-break direct paragraph properties dropped on absorb paragraphs and restored
# across block/redline writes.
_ABSORB_PARA_PROPERTIES = _STAMPED_PARA_PROPERTIES + _NON_STAMPED_PARA_PROPERTIES

# Direct paragraph properties a block or header/footer write gives back to each imported
# paragraph that takes an old paragraph's place; PageDescName must precede PageNumberOffset.
_HOST_PARA_PROPERTIES = _ABSORB_PARA_PROPERTIES + (
    "BreakType",
    "PageDescName",
    "PageNumberOffset",
)

# UNO properties that share one Writer SfxPoolItem (RES_UL_SPACE, RES_BOX, RES_PARATR_ADJUST,
# RES_PARATR_DROP, RES_PARATR_HYPHENZONE): resetting or setting one affects its siblings.
_SHARED_ITEM_GROUPS = (
    frozenset({"ParaTopMargin", "ParaBottomMargin", "ParaContextMargin"}),
    frozenset({
        "LeftBorder",
        "RightBorder",
        "TopBorder",
        "BottomBorder",
        "LeftBorderDistance",
        "RightBorderDistance",
        "TopBorderDistance",
        "BottomBorderDistance",
    }),
    frozenset({"ParaAdjust", "ParaLastLineAdjust", "ParaExpandSingleWord"}),
    frozenset({"DropCapFormat", "DropCapWholeWord"}),
    frozenset(n for n in _STAMPED_PARA_PROPERTIES if "Hyphenation" in n),
)


def _supported_para_names(para: Any, names: Sequence[str]) -> tuple[str, ...]:
    """The *names* that *para* has; some hyphenation and typography names exist only on newer LibreOffice."""
    info = para.getPropertySetInfo()
    return tuple(n for n in names if info.hasPropertyByName(n))


def _set_para_prop(target: Any, name: str, value: Any) -> None:
    if name == "ParaTabStops":
        uno.invoke(target, "setPropertyValue", cast("Any", (name, uno_any("[]com.sun.star.style.TabStop", value))))
    else:
        target.setPropertyValue(name, value)


def _reset_para_props_preserving_siblings(
    para: Any,
    to_reset: Sequence[str],
    *,
    should_keep: Callable[[str, Any], bool],
) -> None:
    """Reset *to_reset* on *para* while preserving direct siblings in shared ``SfxPoolItem`` groups."""
    if not to_reset:
        return
    reset_set = set(to_reset)
    saved: list[tuple[str, Any]] = []
    for group in _SHARED_ITEM_GROUPS:
        if not (group & reset_set):
            continue
        siblings = tuple(group - reset_set)
        if not siblings:
            continue
        for sib in _supported_para_names(para, siblings):
            if para.getPropertyState(sib).value == "DIRECT_VALUE":
                val = para.getPropertyValue(sib)
                if should_keep(sib, val):
                    saved.append((sib, val))
    reset_properties_to_default(para, to_reset)
    for sib, val in saved:
        _set_para_prop(para, sib, val)


def _style_chain_direct_names(
    fam: Any,
    style: Any,
    names: Sequence[str],
    element_names: frozenset[str],
) -> set[str]:
    """Subset of *names* explicitly set on *style* or any ancestor style."""
    remaining = list(names)
    found: set[str] = set()
    visited: set[str] = set()
    cur = style
    while cur is not None and remaining:
        states = cur.getPropertyStates(tuple(remaining))
        next_remaining: list[str] = []
        for name, state in zip(remaining, states):
            if state.value == "DIRECT_VALUE":
                found.add(name)
            else:
                next_remaining.append(name)
        remaining = next_remaining
        if not remaining:
            break
        parent = cur.getParentStyle()
        if not parent or parent in visited or parent not in element_names:
            break
        visited.add(parent)
        cur = fam.getByName(parent)
    return found


def _capture_absorb_style_stamp(model: Any, cursor: Any) -> tuple[str | None, dict[str, Any]]:
    """Style name and style-borne attributes ``SwHTMLParser::CallParser`` will stamp onto imported blocks.

    ``SwHTMLParser::CallParser`` / ``SetTextCollAttrs`` (``sw/source/filter/html/swhtml.cxx:570-596``,
    ``:4835-4856``) splits the target node twice and captures ``GetParaAttr`` from the split node's
    style (``FollowStyle`` when splitting at paragraph end, ``ndtxt.cxx:3218-3221``). Any attribute
    set in that style chain whose value differs from an imported block's own style lands as direct
    formatting. Empty absorb paragraphs are already reset to ``Standard`` by
    ``_drop_absorb_paragraph_props``; this post-import guard covers targets where no reset can run
    (non-empty position/partial inserts and documents whose ``Standard`` style sets custom values).
    Direct overrides already present on *cursor* (for example ``target='end'`` or ``keep_layout``)
    are excluded so caller-preserved formatting is untouched.
    """
    def _read() -> tuple[str | None, dict[str, Any]]:
        style_name = cursor.getPropertyValue("ParaStyleName")
        fam = model.getStyleFamilies().getByName("ParagraphStyles")
        element_names = frozenset(fam.getElementNames())
        if not style_name or style_name not in element_names:
            return None, {}
        source_name: str = style_name
        style = fam.getByName(source_name)
        if cursor.isEndOfParagraph():
            follow = style.getPropertyValue("FollowStyle")
            if follow in element_names:
                source_name = follow
                style = fam.getByName(source_name)
        names = _supported_para_names(cursor, _supported_para_names(style, _STAMPED_STYLE_PROPS))
        if not names:
            return None, {}
        candidates = tuple(
            name
            for name, state in zip(names, cursor.getPropertyStates(names))
            if state.value != "DIRECT_VALUE"
        )
        if not candidates:
            return None, {}
        set_in_chain = _style_chain_direct_names(fam, style, candidates, element_names)
        if not set_in_chain:
            return None, {}
        hit_names = tuple(name for name in candidates if name in set_in_chain)
        stamped = dict(zip(hit_names, style.getPropertyValues(hit_names)))
        return source_name, stamped

    empty: tuple[str | None, dict[str, Any]] = (None, {})
    return uno_read(_read, empty)


def _clear_stamped_style_attrs(
    model: Any,
    text_obj: Any,
    start: Any,
    end: Any | None,
    source_style: str | None,
    stamped: Mapping[str, Any],
) -> None:
    """Clear direct formatting that ``SwHTMLParser::SetTextCollAttrs`` stamped from *source_style*.

    Caches per-style differences against *stamped* so paragraphs whose style equals *source_style*
    or inherits the same values are skipped after a single ``ParaStyleName`` check. Accepted edge
    case: an inline block ``style="..."`` (such as ``<p style="margin-top:...">``) on a non-empty
    target whose value happens to match the absorb style's stamped value is also cleared
    (``data-lo-para`` runs afterwards and is unaffected).
    """
    if not stamped:
        return
    fam = uno_read(lambda: model.getStyleFamilies().getByName("ParagraphStyles"), None)
    if fam is None:
        return
    element_names: frozenset[str] = frozenset(uno_read(lambda: fam.getElementNames(), ()))
    if not element_names:
        return
    try:
        walk_cur = text_obj.createTextCursorByRange(start.getStart())
        walk_cur.gotoStartOfParagraph(False)
    except Exception as exc:
        reraise_if_disposed(exc)
        return
    stamped_names = tuple(stamped)
    diff_cache: dict[Any, tuple[tuple[tuple[str, Any], ...], Any]] = {}
    if source_style is not None:
        diff_cache[source_style] = ((), None)
    with record_changes.record_changes(model, False):
        while True:
            try:
                if end is not None and text_obj.compareRegionStarts(walk_cur.getStart(), end) != 1:
                    break
            except Exception as exc:
                reraise_if_disposed(exc)
                break
            p_style_name = uno_read(lambda: walk_cur.getPropertyValue("ParaStyleName"), None)
            if p_style_name in element_names:
                cached = diff_cache.get(p_style_name)
                if cached is None:
                    p_style = fam.getByName(p_style_name)
                    style_vals = p_style.getPropertyValues(stamped_names)
                    diff_props = tuple(
                        (name, stamped[name])
                        for name, s_val in zip(stamped_names, style_vals)
                        if s_val != stamped[name]
                    )
                    diff_cache[p_style_name] = (diff_props, p_style)
                else:
                    diff_props, p_style = cached
                if diff_props:
                    para_cur = text_obj.createTextCursorByRange(walk_cur.getStart())
                    para_cur.gotoEndOfParagraph(True)
                    para = next(iter_elements(para_cur.createEnumeration()), None)
                    if para is not None:
                        diff_names = tuple(name for name, _val in diff_props)
                        direct_diff = tuple(
                            (name, val)
                            for (name, val), st in zip(diff_props, para.getPropertyStates(diff_names))
                            if st.value == "DIRECT_VALUE"
                        )
                        if direct_diff:
                            direct_names = tuple(name for name, _val in direct_diff)
                            to_reset = [
                                name
                                for (name, val), cur_val in zip(
                                    direct_diff, para.getPropertyValues(direct_names)
                                )
                                if cur_val == val
                            ]
                            if to_reset:
                                _reset_para_props_preserving_siblings(
                                    para,
                                    to_reset,
                                    should_keep=lambda sib, val: (
                                        p_style is not None and val != p_style.getPropertyValue(sib)
                                    ),
                                )
            try:
                if not walk_cur.gotoNextParagraph(False):
                    break
            except Exception as exc:
                reraise_if_disposed(exc)
                break


def _sample_direct_char_props(rng: Any, *, para: Any | None = None) -> dict[str, Any]:
    """Language and direct ``Char*`` properties on *rng* (checking both run and paragraph node)."""
    props = language_at_start(rng)
    names = tuple(
        n for n in (writable_char_names(rng) or ()) if n not in _SKIP_DIRECT_CHAR_PROPS
    )
    if not names:
        return props
    if para is None:
        para = next(iter_elements(rng.createEnumeration()), None)
    rng_states = rng.getPropertyStates(names)
    para_states = para.getPropertyStates(names) if para is not None else rng_states
    for name, rs, ps in zip(names, rng_states, para_states):
        if rs.value == "DIRECT_VALUE" or ps.value == "DIRECT_VALUE":
            props[name] = rng.getPropertyValue(name)
    return props


def _uniform_direct_char_props(rng: Any) -> dict[str, Any]:
    """Direct ``Char*`` properties shared across every text run in *rng*, plus start language.

    Uses the same intersection rule as ``_surviving_neighbor_char_props`` for inline
    replaces that delete an entire paragraph (leaving no surviving neighbour to sample):
    paragraph-wide overrides like direct Calibri 11 survive, while run-local bold or
    italic covering only part of the deleted text is dropped.
    """
    span = rng.getText().createTextCursorByRange(rng)
    shared: dict[str, Any] | None = None
    for para in iter_elements(span.createEnumeration()):
        if not supports_service(para, "com.sun.star.text.Paragraph"):
            continue
        for portion in iter_elements(para.createEnumeration()):
            if portion.getPropertyValue("TextPortionType") != "Text" or not portion.getString():
                continue
            sample = _sample_direct_char_props(portion, para=para)
            if shared is None:
                shared = sample
            else:
                shared = {k: v for k, v in shared.items() if k in sample and sample[k] == v}
    if shared is None:
        return language_at_start(rng)
    for k, v in language_at_start(rng).items():
        shared.setdefault(k, v)
    return shared


def _surviving_neighbor_char_props(text_obj: Any, cursor: Any) -> dict[str, Any]:
    """Direct character look shared by the surviving neighbour(s) around *cursor*.

    When both sides of the emptied gap exist in the same paragraph, intersecting their
    direct properties keeps host-wide overrides (such as Word's direct Calibri 11) while
    dropping run-edge bold or italic that belonged to only one side.
    """
    samples: list[dict[str, Any]] = []
    if not uno_read(lambda: cursor.isStartOfParagraph(), True):
        left = text_obj.createTextCursorByRange(cursor.getStart())
        if left.goLeft(1, True):
            samples.append(_sample_direct_char_props(left))
    if not uno_read(lambda: cursor.isEndOfParagraph(), True):
        right = text_obj.createTextCursorByRange(cursor.getEnd())
        if right.goRight(1, True):
            samples.append(_sample_direct_char_props(right))
    if not samples:
        return language_at_start(cursor)
    if len(samples) == 1:
        return samples[0]
    left_p, right_p = samples
    shared = {k: v for k, v in left_p.items() if k in right_p and right_p[k] == v}
    for k, v in language_at_start(cursor).items():
        shared.setdefault(k, v)
    return shared


def _apply_missing_char_props(text_obj: Any, start: Any, end: Any, props: Mapping[str, Any]) -> None:
    """Apply host-inherited *props* to imported text portions that carry no direct override for them."""
    non_lang = {k: v for k, v in props.items() if not k.startswith("CharLocale")}
    if not non_lang:
        return
    try:
        span = text_obj.createTextCursorByRange(start.getStart())
        span.gotoRange(end.getStart(), True)
        if not span.getString():
            return
        for para in iter_elements(span.createEnumeration()):
            if not supports_service(para, "com.sun.star.text.Paragraph"):
                continue
            for portion in iter_elements(para.createEnumeration()):
                if portion.getPropertyValue("TextPortionType") != "Text" or not portion.getString():
                    continue
                if text_obj.compareRegionEnds(portion, start) != -1:
                    continue
                if text_obj.compareRegionStarts(portion, end) != 1:
                    continue
                for name, value in non_lang.items():
                    if (
                        portion.getPropertyState(name).value != "DIRECT_VALUE"
                        and portion.getPropertyValue(name) != value
                    ):
                        portion.setPropertyValue(name, value)
    except Exception as exc:
        reraise_if_disposed(exc)
        log.debug("apply surviving neighbor char props failed: %s", exc)


@final
class _IsolateInlineImportCursor:
    """Bracket *cursor* with two markers matching surviving neighbours so HTML import does not inherit run formatting.

    ``SwTextNode::EraseText`` (``sw/source/core/txtnode/ndtxt.cxx:2905-2926``) keeps an empty
    autoformat hint when a deletion ends on a formatted run, and ``SwHTMLParser::CallParser``
    (``sw/source/filter/html/swhtml.cxx:570-596``) reads ``GetParaAttr`` at the split point,
    spreading bold or italic onto plain text in the imported fragment. Resetting a collapsed
    cursor expands to the surrounding word or URL (``SwDoc::ResetAttrs``,
    ``sw/source/core/doc/docfmt.cxx:280-325``), so a 2-char non-collapsed selection is reset
    to the surviving neighbour's direct look instead, applied to un-overridden imported runs,
    and both markers are removed afterward. When the deletion emptied the whole paragraph,
    *deleted_keep* supplies the uniform direct look captured before clearing and no markers
    are inserted. Implemented as a class rather than ``@contextmanager`` because generator
    context managers rewrite PyUNO exceptions via ``exc.__traceback__``
    (``docs/framework/exception-policy.md``, enforced by
    ``test_no_generator_contextmanager_in_uno_packages``).
    """

    def __init__(
        self,
        model: Any,
        text_obj: Any,
        cursor: Any,
        *,
        deleted_keep: Mapping[str, Any] | None = None,
    ) -> None:
        self._model = model
        self._text_obj = text_obj
        self._cursor = cursor
        self._deleted_keep = deleted_keep
        self._mode = "noop"
        self._keep: Mapping[str, Any] = {}
        self._left_anchor: Any = None
        self._right_mark: Any = None

    def __enter__(self) -> _IsolateInlineImportCursor:
        if record_changes.is_recording_changes(self._model):
            return self
        # Empty paragraph: no surviving neighbours exist for ResetAttrs to expand onto, and
        # inserting/removing \u200b markers would let EraseText promote a whole-paragraph bold/italic
        # run hint onto the paragraph node (turning it into data-lo-para on XHTML export).
        if uno_read(lambda: self._cursor.isStartOfParagraph() and self._cursor.isEndOfParagraph(), False):
            self._mode = "empty"
            self._keep = (
                self._deleted_keep
                if self._deleted_keep is not None
                else language_at_start(self._cursor)
            )
            self._left_anchor = _insert_start_anchor(self._text_obj, self._cursor)
            reset_direct_char_formatting(self._cursor, self._keep)
            return self
        self._mode = "bracket"
        self._keep = _surviving_neighbor_char_props(self._text_obj, self._cursor)
        self._left_anchor = _insert_start_anchor(self._text_obj, self._cursor)
        self._text_obj.insertString(self._cursor, "\u200b\u200b", False)
        span = self._text_obj.createTextCursorByRange(self._cursor.getEnd())
        span.goLeft(2, True)
        reset_direct_char_formatting(span, self._keep)
        right_mark = self._text_obj.createTextCursorByRange(span.getEnd())
        right_mark.goLeft(1, True)
        self._right_mark = right_mark
        self._cursor.gotoRange(right_mark.getStart(), False)
        return self

    @property
    def right_mark(self) -> Any:
        """Range spanning the trailing ``\\u200b`` bracket marker, or ``None``."""
        return self._right_mark

    def __exit__(self, exc_type: Any, _exc: Any, _tb: Any) -> None:
        if self._mode == "empty":
            if exc_type is None:
                start = _insert_start_from_anchor(self._text_obj, self._left_anchor, self._cursor)
                _apply_missing_char_props(self._text_obj, start, self._cursor, self._keep)
            return
        if self._mode != "bracket":
            return
        try:
            if exc_type is None:
                left_pos = _insert_start_from_anchor(self._text_obj, self._left_anchor, self._cursor)
                left_end = self._text_obj.createTextCursorByRange(left_pos.getStart())
                if left_end.goRight(1, True) and left_end.getString() == "\u200b":
                    left_end.collapseToEnd()
                    _apply_missing_char_props(self._text_obj, left_end, self._right_mark, self._keep)
        finally:
            for remove in (self._remove_left_marker, self._remove_right_marker):
                try:
                    remove()
                except Exception:
                    # An active import error must unwind untouched (exception-policy.md);
                    # with no error, raise so the enclosing undo guard rolls the import back rather than leaving a marker.
                    if exc_type is None:
                        raise
                    log.exception("Removing inline import marker failed")

    def _remove_left_marker(self) -> None:
        left_pos = _insert_start_from_anchor(self._text_obj, self._left_anchor, self._cursor)
        left_mark = self._text_obj.createTextCursorByRange(left_pos.getStart())
        if left_mark.goRight(1, True) and left_mark.getString() == "\u200b":
            left_mark.setString("")

    def _remove_right_marker(self) -> None:
        if self._right_mark is not None and self._right_mark.getString() == "\u200b":
            self._right_mark.setString("")


def _cursor_in_list(cursor: Any) -> bool:
    """True when *cursor*'s paragraph belongs to a non-Outline numbering rule."""
    return is_list_rule(uno_read(lambda: cursor.getPropertyValue("NumberingStyleName"), ""))


def _insert_mixed_or_plain_html(
    model: Any,
    ctx: Any,
    cursor: Any,
    unescaped_content: str,
    *,
    apply_styles: bool = True,
    replaced_bookmarks: frozenset[str] = frozenset(),
    struck_bookmarks: frozenset[str] = frozenset(),
    auto_list_rules: dict[str, str] | None = None,
    exit_list: bool = False,
    skip_first_style: bool = False,
    skip_last_style: bool = False,
    old_table_names: Sequence[str] = (),
) -> html_import_styles.WriteReport:
    """HTML import (optional MathML + TeX layer).

    data-lo-style, data-lo-list*, and data-lo-para paragraph styling is applied via UNO after
    import when *apply_styles* is True (``full_document``, ``beginning``/``end`` after absorb
    prep, before/after block inserts, and whole-paragraph ``selection``/``search`` replacements).
    Partial matches pass False (or mask partial edge slots via *skip_first_style* /
    *skip_last_style*) so pre-existing neighbor text is not restyled. We still strip attributes
    for a clean StarWriter import either way. When *exit_list* is True, inserted paragraphs whose
    source block is not inside a list clear numbering inherited from a preceding list item.
    Returns the WriteReport for this import.
    """
    nonce = uuid.uuid4().hex[:8]
    unescaped_content = field_restore.rewrite_exported_field_spans(unescaped_content, nonce=nonce)
    unescaped_content, formulas = math_placeholders(unescaped_content, nonce)
    unescaped_content, marked_empty = html_import_styles.mark_empty_paragraphs(unescaped_content, nonce)
    # Strip data-lo-style, data-lo-para, and data-lo-list* so StarWriter sees clean markup
    # (it drops unknown attributes anyway); we re-apply formatting via UNO afterwards only when
    # apply_styles is True.
    extracted = html_import_styles.extract_block_lo_styles(unescaped_content, track_lists=exit_list)
    clean = extracted.html
    skipped_paras = extracted.skipped_para
    masked = extracted.edge_indices(skip_first=skip_first_style, skip_last=skip_last_style)
    eff = extracted.masked(masked)
    # Expand literal \n and \t before StarWriter import, then hold inline tabs and line breaks across import.
    clean = html_import_styles.expand_escapes(clean)
    clean, held_breaks = html_import_styles.hold_line_breaks(clean, nonce)
    clean, marked_tabs = html_import_styles.mark_inline_tabs(clean, nonce)
    # Replace <ruby> with a placeholder + base so StarWriter does not concatenate reading; paint RubyText after.
    clean, ruby_spans = html_ruby.ruby_placeholders(clean, nonce)
    clean, marked_astral = html_import_styles.mark_astral_control_chars(clean, nonce)
    prepared_bm = html_import_styles.prepare_bookmarks_for_import(
        clean,
        nonce,
        is_existing_bookmark=_existing_bookmark_checker(model, replaced_bookmarks),
        struck_bookmarks=struck_bookmarks,
    )
    clean = prepared_bm.html
    has_table = "<table" in clean.lower()
    tables_before = _table_count(model) if has_table else None
    tables_obj = uno_read(lambda: model.getTextTables(), None) if has_table and old_table_names else None
    existing_table_names: frozenset[str] = (
        frozenset(uno_read(lambda: list(tables_obj.getElementNames()), []))
        if tables_obj is not None
        else frozenset()
    )
    styled = bool(apply_styles and eff.has_block_attrs())
    text_obj = cursor.getText()
    stamp_source, stamped = _capture_absorb_style_stamp(model, cursor)
    need_post_walk = bool(styled or exit_list or stamped)
    if styled and auto_list_rules is None:
        auto_list_rules = html_import_styles.collect_auto_list_rules(
            model, text_obj, unescaped_content, extracted=extracted
        )
    # Parked at the insert point, this ends up after the imported content (see _parked_cursor).
    imported_end = _parked_cursor(cursor) if need_post_walk else None
    # Tip: the live cursor (and any cursor parked at the insert point) ends up after the imported
    # content, so anchor one character to the left and step back right after the import.
    start_anchor = _insert_start_anchor(text_obj, cursor)

    single = ensure_html_linebreaks(clean)
    insert_html_fragment_at_cursor(cursor, single, wrap=False, advance=not need_post_walk)

    tables_after = _table_count(model) if tables_before is not None else None
    tables_added = (
        tables_after - tables_before
        if tables_before is not None and tables_after is not None
        else None
    )
    if tables_obj is not None:
        new_names = [n for n in _range_table_names(text_obj) if n not in existing_table_names]
        _restore_table_names(tables_obj, new_names, old_table_names, existing_table_names)

    # Measure added_content before disposing the empty paragraph before a leading table:
    # afterwards a UNO cursor steps or skips over the table (SwUnoCursor::IsSelOvr,
    # SwXTextCursor::gotoStart) onto tail, making added_content read False.
    first = _insert_start_from_anchor(text_obj, start_anchor, cursor)
    tail = imported_end if imported_end is not None else cursor
    added_content = first is cursor or text_obj.compareRegionStarts(first, tail.getStart()) != 0

    if has_table and added_content:
        if imported_end is not None:
            # Move cursor off the leading empty paragraph before disposing it.
            cursor.gotoRange(imported_end.getStart(), False)
        with record_changes.record_changes(model, False):
            _drop_empty_paragraph_before_table(text_obj, first)

    if stamped and added_content:
        stamp_start = _insert_start_from_anchor(text_obj, start_anchor, cursor)
        _clear_stamped_style_attrs(model, text_obj, stamp_start, imported_end, stamp_source, stamped)

    failures: list[str] = []
    style_misses: list[html_import_styles.StyleTokenMiss] = []
    if styled or exit_list:
        # Per-paragraph failures are already logged inside apply_block_lo_styles.
        start = _insert_start_from_anchor(text_obj, start_anchor, cursor)
        # Unstyled targets apply no paragraph formatting, but exit_list still needs in_list
        # so it does not strip numbering on list items.
        records = (
            eff.records
            if styled
            else [html_import_styles.BlockRecord(in_list=r.in_list) for r in eff.records]
        )
        failures = html_import_styles.apply_block_lo_styles(
            model,
            text_obj,
            start,
            records,
            end=imported_end,
            auto_list_rules=auto_list_rules if styled else None,
            exit_list=exit_list,
            misses_out=style_misses,
        )
    if not styled:
        # This target does not apply paragraph formatting, so every declaration is unapplied.
        failures = html_import_styles.declared_para_names(r.para for r in extracted.records)
    elif masked:
        skipped_paras = [
            *skipped_paras,
            *(p for i in sorted(masked) if (p := extracted.records[i].para)),
        ]
    # Parked cursor lives in this range's XText (which may be a cell, frame,
    # header, or footer, not just the body text) and lands right after the
    # imported content.
    if imported_end is not None:
        cursor.gotoRange(imported_end.getStart(), False)
    # data-lo-para on inline tags and on blocks inside tables is stripped, never applied.
    failures.extend(html_import_styles.declared_para_names(skipped_paras))
    # normalize_character_references already decoded &nbsp;/&#160; to \xa0 upstream.
    unplaced_bms = _finish_html_import(
        model,
        text_obj,
        ruby_spans,
        nonce,
        end=imported_end if imported_end is not None else cursor,
        after_anchor=start_anchor,
        marked_empty=marked_empty or held_breaks,
        marked_tabs=marked_tabs,
        marked_astral=marked_astral,
        bookmark_ranges=prepared_bm.ranges,
        normalize_nbsp=bool(added_content and "\xa0" in clean),
    )
    # Run after styles and ruby so a style write cannot reset a centred display-math paragraph.
    math_entries = _place_formulas(model, ctx, text_obj, formulas, nonce)
    token_indices = sorted(masked) if (styled and masked) else range(len(extracted.records))
    return html_import_styles.WriteReport(
        unapplied_para=failures,
        style_tokens=list(dict.fromkeys(s for i in token_indices if (s := extracted.records[i].style))),
        list_style_tokens=list(dict.fromkeys(s for i in token_indices if (s := extracted.records[i].list_style))),
        style_misses=style_misses,
        math=math_entries,
        duplicate_bookmarks=prepared_bm.dropped_duplicates,
        unplaced_bookmarks=unplaced_bms,
        added_content=added_content,
        tables_added=tables_added,
    )


def insert_html_at_cursor(
    model: Any,
    ctx: Any,
    cursor: Any,
    unescaped_content: str,
    *,
    apply_styles: bool = True,
    exit_list: bool = False,
) -> html_import_styles.WriteReport:
    """Insert HTML or plain text at *cursor* (public API for tools)."""
    should_exit = bool(exit_list and _cursor_in_list(cursor))
    with image_placeholders.keep_placeholder_images(model, unescaped_content, ctx=ctx) as content:
        return _insert_mixed_or_plain_html(
            model, ctx, cursor, content, apply_styles=apply_styles, exit_list=should_exit
        )


# LibreOffice SwXTextCursor::getString() returns "\n" on POSIX and "\r\n"
# on Windows (SAL_NEWLINE_STRING) for a single paragraph break.
_PARAGRAPH_BREAKS = ("\n", "\r\n")


def _delete_preceding_break(cursor: Any) -> bool:
    """Delete a paragraph break immediately before *cursor*; return True if one was deleted."""
    cursor.collapseToStart()
    if not cursor.goLeft(1, True):
        return False
    if cursor.getString() in _PARAGRAPH_BREAKS:
        cursor.setString("")
        return True
    cursor.collapseToEnd()
    return False


def _starts_new_page(cursor: Any) -> bool:
    """True when *cursor*'s paragraph carries a direct page or column break or a direct page style."""
    para = next(iter_elements(cursor.createEnumeration()), None)
    return _direct_page_break(para if para is not None else cursor) is not None


def _drop_leftover_paragraph(
    leftover: Any,
    *,
    merge_forward_after_table: bool,
    model: Any = None,
    first_imported: Any = None,
) -> None:
    """Drop the empty paragraph *leftover* left at the import point.

    ``SwHTMLParser::CallParser`` (``sw/source/filter/html/swhtml.cxx``) puts every
    imported block before the paragraph at the insert point, so that paragraph is
    left over empty. Deleting the preceding break joins it onto the last block,
    which keeps that block's style.

    Right after a table, ``goLeft(1)`` spans the table (``SwUnoCursor::IsSelOvr`` in
    ``sw/source/core/unocore/unocrsr.cxx``), so no break is deleted. With
    *merge_forward_after_table*, the empty paragraph is merged into the paragraph
    after it unless *leftover* holds a bookmark (joining backward keeps bookmarks,
    whereas merging forward deletes the leftover paragraph and its bookmarks) or the
    following paragraph carries a direct page/column break or direct page style
    (which merging forward would drop). When merged, the following paragraph keeps
    its own style (``sw_GetJoinFlags`` in ``sw/source/core/doc/docedt.cxx``: a
    deletion starting at offset 0 keeps the end node). In a review-mode
    full-document replace, a recorded whole-paragraph replace
    (``_replace_whole_paragraphs``), or a recorded header/footer rewrite
    (``replace_xtext_with_html``), the paragraph after it is the first
    tracked-deleted paragraph; Accept empties it, so the result matches the
    untracked path. At the end of the text the paragraph stays because a Writer text
    cannot end with a table.

    Trailing content outside a block (``<table>...</table>tail``) takes over the
    paragraph at the insert point and leaves *leftover* at its end. That paragraph
    is not empty, so merging it forward would join the next paragraph onto it.
    """
    at_paragraph_start = leftover.isStartOfParagraph()
    leftover.gotoEndOfParagraph(True)
    if leftover.getString() != "":
        return
    # A trailing inline (AS_CHARACTER) picture or formula stays in this paragraph and has no
    # text; an AT_CHARACTER object at a replaced paragraph edge (IsDestroyFrameAnchoredAtChar,
    # sw/source/core/undo/undobj.cxx:1690) rides along onto the joined paragraph instead.
    if any(
        paragraph_has_non_text_portion(
            para, ignore_markers=True, ignore_bookmarks=True, ignore_at_char_frames=True,
        )
        for para in iter_elements(leftover.createEnumeration())
    ):
        return
    crossref_bms: list[str] = []
    if model is not None:
        for para in iter_elements(leftover.createEnumeration()):
            for portion in iter_elements(para.createEnumeration()):
                if str(uno_read(lambda: portion.getPropertyValue("TextPortionType"), "") or "") == "Bookmark":
                    bm_name = uno_read(lambda: str(portion.getPropertyValue("Bookmark").getName() or ""), "")
                    if bm_name.startswith(_CROSSREF_BOOKMARK_PREFIXES) and bm_name not in crossref_bms:
                        crossref_bms.append(bm_name)
    # Join the leftover onto the last imported block by deleting that block's break.
    # While recording, the break belongs to our own tracked insertion, so deleting it
    # removes it rather than adding a Delete redline.
    joined = _delete_preceding_break(leftover)
    if joined and crossref_bms and model is not None:
        # Deleting the preceding break spans two paragraphs, so Writer's isDeleteMark
        # (sw/source/core/doc/docbm.cxx:1025-1029) drops CrossRefHeadingBookmark /
        # CrossRefNumItemBookmark from the empty leftover paragraph; re-anchor them at
        # offset 0 of the first imported paragraph so existing GetReference fields keep
        # pointing at the heading even when the replacement HTML adds trailing blocks.
        bms = uno_read(lambda: model.getBookmarks(), None)
        if bms is not None:
            target_cur = leftover.getText().createTextCursorByRange(
                first_imported.getStart() if first_imported is not None else leftover.getStart()
            )
            target_cur.gotoStartOfParagraph(False)
            for bm_name in crossref_bms:
                if not uno_read(lambda: bms.hasByName(bm_name), True):
                    bm = model.createInstance("com.sun.star.text.Bookmark")
                    bm.setName(bm_name)
                    leftover.getText().insertTextContent(target_cur, bm, False)
    if joined or not merge_forward_after_table or not at_paragraph_start:
        return
    # Joining backward keeps bookmarks, whereas merging forward deletes the
    # leftover paragraph and its bookmarks.
    if any(
        paragraph_has_non_text_portion(para, ignore_markers=True)
        for para in iter_elements(leftover.createEnumeration())
    ):
        return
    if leftover.goRight(1, True):
        following = leftover.getText().createTextCursorByRange(leftover.getEnd())
        if leftover.getString() in _PARAGRAPH_BREAKS and not _starts_new_page(following):
            leftover.setString("")
        else:
            leftover.collapseToStart()


def insert_html_after_paragraph(
    model: Any,
    ctx: Any,
    text_obj: Any,
    cursor: Any,
    content: str,
    *,
    apply_styles: bool = False,
) -> html_import_styles.WriteReport:
    """Import block *content* as new paragraphs immediately after *cursor*'s paragraph.

    In LibreOffice ``SwHTMLParser::CallParser`` (``sw/source/filter/html/swhtml.cxx``),
    importing into an existing paragraph calls ``SplitNode`` twice at the insert point
    and then ``pTextNode->JoinNext()`` on the first imported paragraph, which merges
    the first block onto the text before *cursor*. Importing at the start of an empty
    paragraph avoids that merge, so this moves *cursor* to the end of its paragraph,
    inserts a paragraph break to open an empty paragraph, imports at its start, and
    drops the trailing leftover paragraph (merging forward when *content* contains a
    table). Any empty paragraph StarWriter leaves before a leading table is removed by
    ``_insert_mixed_or_plain_html``.

    When *apply_styles* is True, block ``data-lo-style`` and ``data-lo-para`` are safe
    here because the import goes into a fresh empty paragraph and never merges.
    """
    cursor.gotoEndOfParagraph(False)
    text_obj.insertControlCharacter(cursor, PARAGRAPH_BREAK, False)
    # The import puts every block (each with its own break) BEFORE that paragraph,
    # which is then left over empty. This cursor stays at its start through the
    # import (checked live, also with a table next and at the end of the text).
    leftover = text_obj.createTextCursorByRange(cursor.getStart())
    report = insert_html_at_cursor(
        model, ctx, cursor, content, apply_styles=apply_styles, exit_list=True
    )
    _drop_leftover_paragraph(leftover, merge_forward_after_table="<table" in content.lower())
    return report


def _drop_empty_paragraph_before_table(text_obj: Any, import_start: Any) -> None:
    """Delete the empty paragraph the StarWriter import leaves before a leading table.

    ``SwHTMLParser::CallParser`` (``sw/source/filter/html/swhtml.cxx``) opens with
    two ``SplitNode`` calls and ``JoinNext``/``JoinPrev`` the opening block onto
    the imported content; it cannot join across a ``SwTableNode``, so content
    that starts with a table leaves the split node empty directly before the
    table. A UNO text cursor cannot step into the table
    (``SwUnoCursor::IsSelOvr`` in ``sw/source/core/unocore/unocrsr.cxx``), so
    ``goRight(1, True)`` over the empty paragraph selects across the whole table
    and its enumeration lists the table as its own element:
    ``[empty paragraph, table]``. Dispose the empty paragraph only when it holds
    no non-text portion (image, field, bookmark). ``first_para.dispose()`` is
    best-effort: ``DelFullPara`` (``sw/source/core/doc/DocumentContentOperationsManager.cxx``)
    may refuse (e.g. on fieldmark overlap or a lone paragraph in a section) and
    ``SwXParagraph::dispose`` ignores the return value, leaving the paragraph.
    """
    para_cursor = text_obj.createTextCursorByRange(import_start.getStart())
    para_cursor.gotoStartOfParagraph(False)
    para_cursor.gotoEndOfParagraph(True)
    if para_cursor.getString() != "":
        return
    if not para_cursor.goRight(1, True):
        return
    enum = iter_elements(para_cursor.createEnumeration())
    first_para = next(enum, None)
    next_elem = next(enum, None)
    if first_para is None or next_elem is None:
        return
    if not supports_service(next_elem, "com.sun.star.text.TextTable"):
        return
    # Redline and SoftPageBreak portions carry no content. A bookmark does count here:
    # dispose() would delete it.
    if paragraph_has_non_text_portion(first_para, ignore_markers=True):
        return
    first_para.dispose()


def _portion_only_at_char_frames(portion: Any) -> bool:
    """True when a Frame portion holds at least one anchored object and every one is AT_CHARACTER."""
    contents = portion.createContentEnumeration("com.sun.star.text.TextContent")
    saw_any = False
    for obj in iter_elements(contents):
        saw_any = True
        if obj.getPropertyValue("AnchorType").value != "AT_CHARACTER":
            return False
    return saw_any


def non_text_portion_type(
    para: Any,
    *,
    ignore_markers: bool = False,
    ignore_bookmarks: bool = False,
    ignore_at_char_frames: bool = False,
) -> str | None:
    """First non-text ``TextPortionType`` in *para*, ``"unreadable"`` on read failure, or ``None``.

    ``getString()`` is empty for images, fields, frames, and comments, so a paragraph
    holding only one of those would look empty and the import would merge its first block
    into it. When *ignore_markers* is True,
    ``Redline`` and ``SoftPageBreak`` markers are ignored; *ignore_bookmarks* also
    ignores ``Bookmark`` portions (``_drop_leftover_paragraph`` joins the paragraph,
    which keeps its bookmarks, whereas ``_drop_empty_paragraph_before_table`` disposes
    the paragraph and must keep user bookmarks); *ignore_at_char_frames* ignores
    ``Frame`` portions whose anchored objects are all ``AT_CHARACTER`` (joining
    backward moves them onto the preceding paragraph, whereas ``AS_CHARACTER`` objects
    stay in their own paragraph). ``ReferenceMark`` and ``DocumentIndexMark`` always
    count as content.
    """
    ignored: tuple[str, ...] = ("Text",)
    if ignore_markers:
        ignored += ("Redline", "SoftPageBreak")
    if ignore_bookmarks:
        ignored += ("Bookmark",)
    try:
        portions = para.createEnumeration()
        for portion in iter_elements(portions):
            kind = portion.getPropertyValue("TextPortionType")
            if kind in ignored:
                continue
            if ignore_at_char_frames and kind == "Frame" and _portion_only_at_char_frames(portion):
                continue
            return str(kind)
    except Exception as exc:
        # Fail safe: an unreadable portion may be a frame, field, or image.
        reraise_if_disposed(exc)
        log.debug("Failed to inspect paragraph portions: %s", exc)
        return "unreadable"
    return None


def paragraph_has_non_text_portion(
    para: Any,
    *,
    ignore_markers: bool = False,
    ignore_bookmarks: bool = False,
    ignore_at_char_frames: bool = False,
) -> bool:
    """True when *para* holds an image, field, frame, or other non-text portion."""
    return non_text_portion_type(
        para,
        ignore_markers=ignore_markers,
        ignore_bookmarks=ignore_bookmarks,
        ignore_at_char_frames=ignore_at_char_frames,
    ) is not None


def _cursor_paragraph_has_content(cursor: Any) -> bool:
    """True if the paragraph containing *cursor* has any text (spaces included) or a non-text portion."""
    def has_content() -> bool:
        text_obj = cursor.getText()
        para = text_obj.createTextCursorByRange(cursor.getStart())
        para.gotoStartOfParagraph(False)
        para.gotoEndOfParagraph(True)
        # A cursor enumerates paragraphs; the portions are one level down.
        return para.getString() != "" or any(
            paragraph_has_non_text_portion(p, ignore_markers=True)
            for p in iter_elements(para.createEnumeration())
        )

    # Fail safe: treat as non-empty so end-path prep still runs.
    return uno_read(has_content, True)


def _open_absorb_paragraph_at_end(
    text: Any, cursor: Any, *, recording: bool
) -> None:
    """Place *cursor* in a paragraph safe for styled HTML import (``apply_styles=True``) at document end.

    StarWriter HTML import behavior (verified with headed/native UNO probes):

    - **Paragraph start** (``target=beginning`` after ``gotoStart``): the first block does **not**
      merge into existing text, so the beginning path needs no prep.
    - **Paragraph end** (``target=end``) when the absorb paragraph has content: the first
      imported ``<p>`` *merges* into that paragraph, so applying ``data-lo-style`` would restyle
      neighbor text. Insert ``PARAGRAPH_BREAK`` first; LibreOffice leaves the cursor in the new
      empty trailing paragraph, which the import then absorbs. The opened paragraph inherits the
      previous paragraph's direct font (weight, size, colour) on purpose, so appended text
      continues it. While recording a break is always opened, because absorbing an empty last
      paragraph would leave it in the import's style after Reject.
    - **Empty absorb paragraph** (blank doc / already-empty trailing, when not recording): merge
      is harmless — no prep. ``caret`` and ``beginning`` in an empty paragraph are handled by
      the caller in both modes.

    ``selection`` / ``search`` are not handled here: whole-paragraph block
    selections go through ``_replace_whole_paragraphs``, other non-collapsed
    selections are cleared by ``setString`` before import, a collapsed caret goes
    through ``_insert_at_caret``, and search replaces handle their own boundaries.
    """
    if not recording and not _cursor_paragraph_has_content(cursor):
        return
    # A failed break must not continue. The import would merge into the
    # neighbor paragraph and data-lo-style would restyle that text.
    text.insertControlCharacter(cursor, PARAGRAPH_BREAK, False)


class _PreparedInlineHtml(NamedTuple):
    """Preprocessed inline HTML and placeholder state for raw StarWriter import."""

    html: str
    ruby_spans: list[html_ruby.ImportRubySpan]
    formulas: list[MathSegment]
    nonce: str
    marked_tabs: bool
    marked_astral: bool
    held_breaks: bool
    bookmarks: html_import_styles.PreparedBookmarks


def _prep_inline_html(
    html: str,
    model: Any,
    *,
    replaced_bookmarks: frozenset[str] = frozenset(),
    struck_bookmarks: frozenset[str] = frozenset(),
) -> _PreparedInlineHtml:
    nonce = uuid.uuid4().hex[:8]
    inline_html = field_restore.rewrite_exported_field_spans(html, nonce=nonce)
    inline_html, formulas = math_placeholders(inline_html, nonce)
    inline_html = html_import_styles.expand_escapes(inline_html)
    inline_html, held_breaks = html_import_styles.hold_line_breaks(inline_html, nonce)
    inline_html, marked_tabs = html_import_styles.mark_inline_tabs(inline_html, nonce)
    inline_html, ruby_spans = html_ruby.ruby_placeholders(inline_html, nonce)
    inline_html, marked_astral = html_import_styles.mark_astral_control_chars(inline_html, nonce)
    prepared_bm = html_import_styles.prepare_bookmarks_for_import(
        inline_html,
        nonce,
        is_existing_bookmark=_existing_bookmark_checker(model, replaced_bookmarks),
        struck_bookmarks=struck_bookmarks,
    )
    return _PreparedInlineHtml(
        html=prepared_bm.html,
        ruby_spans=ruby_spans,
        formulas=formulas,
        nonce=nonce,
        marked_tabs=marked_tabs,
        marked_astral=marked_astral,
        held_breaks=held_breaks,
        bookmarks=prepared_bm,
    )


def _edge_inline_ws(run: str) -> str:
    return "" if ("\n" in run or "\r" in run) else run


def _insert_raw_inline_html(model: Any, text: Any, cursor: Any, inline_html: str) -> None:
    """Import *inline_html* raw at *cursor*, keeping horizontal edge whitespace and leaving *cursor* at the end."""
    core = inline_html.strip()
    if not core:
        edge = _edge_inline_ws(inline_html)
        if edge:
            text.insertString(cursor, edge, False)
        return
    # The HTML import drops whitespace at the edges of a fragment, so "<b>muito</b> " would lose
    # its trailing space and fuse with the next word. Put horizontal edge whitespace in as text;
    # runs containing CR/LF are dropped as the HTML filter did, avoiding line breaks or splits.
    lead = _edge_inline_ws(inline_html[: len(inline_html) - len(inline_html.lstrip())])
    trail = _edge_inline_ws(inline_html[len(inline_html.rstrip()):])
    if lead:
        text.insertString(cursor, lead, False)
    # SwHTMLParser::NextToken skips unknown start tags (like <mark>, <abbr>, <time>) before
    # <body> as header metadata; prefixing <body> exits header mode without adding a paragraph.
    if not core.lower().startswith("<body"):
        core = f"<body>{core}"
    # The HTML import leaves cursor before and tail after what it inserted. If both are at the
    # same position while core has visible text, the parser dropped the fragment (e.g. <title>,
    # handled by sw/source/filter/html/swhtml.cxx SwHTMLParser::NextToken case HtmlTokenId::TITLE_ON,
    # which collects text into m_sTitle via m_bInTitle and discards it when not IsNewDoc()).
    # Raising lets the caller's undo group roll back any text a replace already deleted.
    tail = _parked_cursor(cursor)
    insert_html_fragment_at_cursor(cursor, core, wrap=False)
    inserted_nothing = text.compareRegionStarts(cursor.getStart(), tail.getStart()) == 0
    cursor.gotoRange(tail.getStart(), False)
    if inserted_nothing and html_to_plain_text(core):
        raise ToolExecutionError(
            "LibreOffice's HTML import inserted nothing for this content, so it was not written. "
            "It may use a tag the import drops with its text, such as <title>; write the text "
            'plainly or with inline tags such as <b>, <i>, <u> or <span style="...">.',
            code="HTML_IMPORT_FAILED",
        )
    if trail:
        anchor = _insert_start_anchor(text, cursor)
        text.insertString(cursor, trail, False)
        trail_cur = (
            text.createTextCursor()
            if anchor is None
            else text.createTextCursorByRange(anchor.getStart())
        )
        if anchor is None:
            trail_cur.gotoStart(False)
        else:
            trail_cur.goRight(1, False)
        if trail_cur.goRight(len(trail), True) and trail_cur.getString() == trail:
            # Clear direct char formatting inherited from the end of *core* (e.g. "<b>bold</b> ")
            # without creating a Format redline when RecordChanges is on.
            with record_changes.record_changes(model, False):
                reset_direct_char_formatting(trail_cur)
            cursor.gotoRange(trail_cur.getEnd(), False)


def insert_inline_at_cursor(
    model: Any,
    ctx: Any,
    cursor: Any,
    content: str,
    *,
    duplicate_bookmarks_out: list[str] | None = None,
    unplaced_bookmarks_out: list[str] | None = None,
    struck_bookmarks: frozenset[str] = frozenset(),
) -> list[dict[str, Any]]:
    """Insert inline *content* at a collapsed *cursor* without splitting its paragraph.

    ``insert_html_at_cursor`` routes plain text through ``ensure_html_linebreaks``, which
    wraps it in ``<p>``: imported mid-paragraph, that ``<p>`` splits the host paragraph in
    two, so inserting "bem " before a word would leave "... bem" / "inteiro." as two paragraphs.
    Plain text goes in with ``insertString``; inline markup is imported RAW (no ``<p>``),
    the same way ``replace_single_range_with_content`` handles inline replacements.
    """
    with image_placeholders.keep_placeholder_images(model, content, ctx=ctx) as swapped:
        # insertString writes literal text without an HTML parser, so decode complete
        # character references here while leaving incomplete ones like "&sect 2o" untouched.
        if not content_needs_html_import(swapped):
            plain = html_import_styles.decode_complete_character_references(swapped)
            if "\xa0" in plain:
                plain = normalize_nbsp_text(plain, prev_char=char_before_range(cursor))
            cursor.getText().insertString(cursor, plain, False)
            return []
        prepped = _prep_inline_html(swapped, model, struck_bookmarks=struck_bookmarks)
        if duplicate_bookmarks_out is not None and prepped.bookmarks.dropped_duplicates:
            duplicate_bookmarks_out.extend(prepped.bookmarks.dropped_duplicates)
        text = cursor.getText()
        start_anchor = _insert_start_anchor(text, cursor)
        _insert_raw_inline_html(model, text, cursor, prepped.html)
        # normalize_character_references already decoded &nbsp;/&#160; to \xa0 upstream.
        unplaced_bms = _finish_html_import(
            model,
            text,
            prepped.ruby_spans,
            prepped.nonce,
            end=cursor,
            after_anchor=start_anchor,
            marked_empty=prepped.held_breaks,
            marked_tabs=prepped.marked_tabs,
            marked_astral=prepped.marked_astral,
            bookmark_ranges=prepped.bookmarks.ranges,
            normalize_nbsp="\xa0" in prepped.html,
        )
        if unplaced_bookmarks_out is not None and unplaced_bms:
            unplaced_bookmarks_out.extend(unplaced_bms)
        return _place_formulas(model, ctx, text, prepped.formulas, prepped.nonce)


def _range_paragraph_edges(text_range: Any) -> tuple[bool, bool]:
    """Return ``(at_para_start, at_para_end)`` for *text_range*."""
    text = text_range.getText()
    start = text.createTextCursorByRange(text_range.getStart())
    end = text.createTextCursorByRange(text_range.getEnd())
    return bool(start.isStartOfParagraph()), bool(end.isEndOfParagraph())


def _range_covers_whole_paragraphs(text_range: Any) -> bool:
    """Return True if *text_range* starts at paragraph start and ends at paragraph end."""
    at_start, at_end = _range_paragraph_edges(text_range)
    return at_start and at_end


def _within_one_paragraph(rng: Any) -> bool:
    """Return True when *rng* starts and ends in the same paragraph (a line break does not end one)."""
    text = rng.getText()
    start = text.createTextCursorByRange(rng.getStart())
    end = text.createTextCursorByRange(rng.getEnd())
    start.gotoStartOfParagraph(False)
    end.gotoStartOfParagraph(False)
    return text.compareRegionStarts(start, end) == 0


def without_trailing_break(rng: Any, *, trim_boundary_breaks: bool = False) -> Any:
    """Trim boundary paragraph breaks from a non-collapsed paragraph selection.

    Shift+Down or a drag past the line end leaves the selection ending at the
    next paragraph's start, whereas ``SwWrtShell::SelPara``
    (``sw/source/uibase/wrtsh/select.cxx``) stops at the paragraph end without
    the break. Without trimming that break, the range counts as partial and
    skips block styles (or deletes/strikes the break).

    When *trim_boundary_breaks* is True (block writes to a selection), also trim
    a break sitting right at either boundary even when only one edge hits a
    break—for instance a span selection inset past a one-character first
    paragraph (which starts after that character, at ``isEndOfParagraph()``,
    and would otherwise delete or strike the paragraph break before the second
    paragraph) or ending at the start of a one-character last paragraph.

    Directly after a table the crossed text is the whole table, and at the
    start of the text ``goLeft`` returns False. Neither is a lone ``"\\n"``, so
    *rng* is returned unchanged. The caller passes only a non-collapsed range.
    When both trims meet inside one empty paragraph, the result is that
    paragraph's collapsed start, so the block write replaces the empty
    paragraph instead of joining its neighbours.
    """
    text = rng.getText()
    start = text.createTextCursorByRange(rng.getStart())
    end = text.createTextCursorByRange(rng.getEnd())
    trimmed_start = False
    if trim_boundary_breaks and start.isEndOfParagraph() and not start.isStartOfParagraph():
        if start.goRight(1, True) and start.getString() in _PARAGRAPH_BREAKS:
            start.collapseToEnd()
            trimmed_start = True
        else:
            start.collapseToStart()
    trimmed_end = False
    if end.isStartOfParagraph() and (trim_boundary_breaks or start.isStartOfParagraph()):
        if end.goLeft(1, True) and end.getString() in _PARAGRAPH_BREAKS:
            end.collapseToStart()
            trimmed_end = True
        else:
            end.collapseToEnd()
    if not (trimmed_start or trimmed_end):
        return rng
    if not trim_boundary_breaks or text.compareRegionStarts(start, end) == 1 or (
        start.isStartOfParagraph() and text.compareRegionStarts(start, end) == 0
    ):
        start.gotoRange(end.getStart(), True)
        return start
    return rng


def _content_ends_with_table(content: str) -> bool:
    """True when *content* ends with ``</table>`` (ignoring wrapper close tags, comments, and whitespace)."""
    return bool(
        re.search(
            r"</table>(?:\s|<!--[\s\S]*?-->|</(?:div|body|html|section|article|main|aside)>)*$",
            content,
            re.IGNORECASE,
        )
    )


def _import_and_drop_leftover(
    model: Any,
    ctx: Any,
    cursor: Any,
    content: str,
    *,
    apply_styles: bool = True,
    merge_forward_after_table: bool = True,
    replaced_bookmarks: frozenset[str] = frozenset(),
    struck_bookmarks: frozenset[str] = frozenset(),
    auto_list_rules: dict[str, str] | None = None,
    exit_list: bool = False,
    old_table_names: Sequence[str] = (),
) -> html_import_styles.WriteReport:
    """Import *content* into an emptied range and drop the leftover empty paragraph.

    ``SwHTMLParser::CallParser`` places every imported block before the emptied
    paragraph, leaving a blank paragraph behind unless dropped.
    """
    text_obj = cursor.getText()
    start_anchor = _insert_start_anchor(text_obj, cursor)
    leftover = text_obj.createTextCursorByRange(cursor.getStart())
    report = _insert_mixed_or_plain_html(
        model,
        ctx,
        cursor,
        content,
        apply_styles=apply_styles,
        replaced_bookmarks=replaced_bookmarks,
        struck_bookmarks=struck_bookmarks,
        auto_list_rules=auto_list_rules,
        exit_list=exit_list,
        old_table_names=old_table_names,
    )
    # The import added nothing (<p></p>): the emptied paragraph is what the content asked for.
    if report.added_content:
        first_imported = _insert_start_from_anchor(text_obj, start_anchor, cursor)
        # Untracked: the leftover break is part of the fresh absorb paragraph, and a tracked
        # delete of it joins paragraphs on Accept. When merge_forward_after_table is True and
        # content has a table, the helper merges the leftover forward into the first deleted
        # paragraph, which Accept then empties: the same end state as without recording.
        with record_changes.record_changes(model, False):
            _drop_leftover_paragraph(
                leftover,
                merge_forward_after_table=merge_forward_after_table and "<table" in content.lower(),
                model=model,
                first_imported=first_imported,
            )
    return report


def _direct_list_tag(cursor: Any) -> str | None:
    """``"ol"`` or ``"ul"`` when *cursor*'s paragraph is in a list set directly on it, else None."""
    para = next(iter_elements(cursor.createEnumeration()), None)
    if (
        para is None
        or not para.getPropertyValue("NumberingIsNumber")
        or para.getPropertyState("NumberingStyleName").value != "DIRECT_VALUE"
    ):
        return None
    return "ol" if para.getPropertyValue("ListLabelString") else "ul"


class _HostPara(NamedTuple):
    """Paragraph style and direct paragraph properties of one paragraph a block write replaces."""

    style: str
    props: dict[str, Any]


def _direct_para_values(para: Any, names: Sequence[str]) -> dict[str, Any]:
    """Direct values of *names* on *para*; a solid fill is stored once under ``ParaBackColor``.

    Every name must exist on *para*: ``getPropertyStates`` rejects the whole batch otherwise.
    """
    names = tuple(names)
    direct = tuple(n for n, st in zip(names, para.getPropertyStates(names)) if st.value == "DIRECT_VALUE")
    kept = dict(zip(direct, para.getPropertyValues(direct))) if direct else {}
    # A direct solid fill lives in XATTR_FILL* (see set_paragraph_background) and is stored once
    # under ParaBackColor; a style-inherited fill is not captured.
    if "ParaBackColor" in kept and para.getPropertyValue("FillStyle").value == "SOLID":
        kept["ParaBackColor"] = para.getPropertyValue("FillColor")
    return kept


def _host_paragraphs_from_elements(elements: Iterable[Any]) -> tuple[_HostPara | None, ...]:
    """Style and direct paragraph properties for each element in *elements*; None for a table."""
    hosts: list[_HostPara | None] = []
    names: tuple[str, ...] = ()
    for el in elements:
        if not supports_service(el, "com.sun.star.text.Paragraph"):
            hosts.append(None)
            continue
        if not names:
            names = _supported_para_names(el, _HOST_PARA_PROPERTIES)
        hosts.append(_HostPara(el.getPropertyValue("ParaStyleName"), _direct_para_values(el, names)))
    return tuple(hosts)


def _host_paragraphs(rng: Any) -> tuple[_HostPara | None, ...]:
    """Style and direct paragraph properties of each element *rng* covers, in order; None for a table.

    The cursor is made on *rng*'s own text so that a range inside a table cell enumerates the
    cell's paragraphs, not the outer table (same reason as in ``_inventory_range_portions``).
    """
    return _host_paragraphs_from_elements(
        iter_elements(rng.getText().createTextCursorByRange(rng).createEnumeration())
    )


def _elements_in_span(text_obj: Any, anchor: Any, cursor: Any) -> list[Any]:
    """Top-level elements between *anchor* (or *text_obj* start) and *cursor*'s end."""
    start = _insert_start_from_anchor(text_obj, anchor, cursor)
    span = text_obj.createTextCursorByRange(start.getStart())
    span.gotoRange(cursor.getEnd(), True)
    return list(iter_elements(span.createEnumeration()))


def _elements_before_leftover(text_obj: Any, leftover: Any) -> list[Any]:
    """Top-level elements of *text_obj* imported before *leftover*, never crossing into struck content."""
    elems: list[Any] = []
    bound = leftover.getStart()
    for el in iter_elements(text_obj.createEnumeration()):
        if not supports_service(el, "com.sun.star.text.Paragraph"):
            elems.append(el)
            continue
        cmp = text_obj.compareRegionStarts(el.getStart(), bound)
        if cmp == -1:
            break
        if cmp == 0:
            if el.getString() or paragraph_has_non_text_portion(
                el, ignore_markers=True, ignore_bookmarks=True, ignore_at_char_frames=True
            ):
                elems.append(el)
            break
        elems.append(el)
        if text_obj.compareRegionStarts(el.getEnd(), bound) <= 0:
            break
    return elems


def _restore_host_para_props(
    model: Any,
    new_elems: Iterable[Any],
    hosts: Sequence[_HostPara | None],
    content: str,
    *,
    stamped: Mapping[str, Any],
    host_reused: bool,
    foreign_stamp: bool = False,
) -> None:
    """Restore saved direct paragraph properties onto *new_elems* and clear stamped values.

    *hosts* comes from ``_host_paragraphs`` / ``_host_paragraphs_from_elements`` before the
    write. Callers supply the bounded imported elements in *new_elems*. When the import made
    exactly ``len(hosts)`` elements, element *k* takes ``hosts[k]``. Otherwise, when
    *host_reused* is true, only ``hosts[0]`` is used; when *foreign_stamp* is true and
    *stamped* is non-empty (an untracked partial write starting at a paragraph start, where
    ``sw_GetJoinFlags`` kept the end paragraph and stamped its attributes onto earlier blocks),
    each non-partial imported paragraph is paired with ``hosts[0]`` so foreign attributes are
    cleared and the first host's layout is restored.

    A paragraph whose style differs from the old paragraph's does not regain the old
    paragraph's properties, though stamped attributes it did not ask for are still cleared.
    A name set by that block's ``data-lo-para`` wins. A name the new paragraph already holds
    directly is kept when its value differs from *stamped*; *stamped* holds the import
    target's direct attributes, which ``SwHTMLParser::SetTextCollAttrs``
    (``sw/source/filter/html/swhtml.cxx:4835-4856``) puts on every imported paragraph, so
    only a value different from *stamped* came from the content, while a stamped value absent
    from the mapped host is reset to default.

    States are read once per paragraph because shared ``SfxPoolItem`` groups (such as
    ``RES_UL_SPACE`` and ``RES_BOX``) couple several UNO names; resetting a stamped name
    preserves direct siblings and writes back any host sibling in the same group. Writes are
    untracked: a recorded write keeps the struck old paragraphs, and Reject restores them.
    """
    if not any(hosts) and not stamped:
        return
    elems = list(new_elems)
    if len(elems) == len(hosts):
        pairs: list[tuple[Any, _HostPara | None]] = list(zip(elems, hosts))
    elif host_reused:
        pairs = list(zip(elems[:1], hosts[:1]))
    elif foreign_stamp and stamped and hosts:
        lo = 1 if hosts[0] is None else 0
        hi = len(elems) - 1 if hosts[-1] is None else len(elems)
        if lo >= hi:
            return
        fallback = hosts[0] if hosts[0] is not None else _HostPara("", {})
        pairs = [
            (el, fallback if lo <= idx < hi else None)
            for idx, el in enumerate(elems)
        ]
    else:
        return
    block_paras = [r.para for r in html_import_styles.extract_block_lo_styles(content).records]
    with record_changes.record_changes(model, False):
        para_idx = -1
        for para, host in pairs:
            if not supports_service(para, "com.sun.star.text.Paragraph"):
                continue
            para_idx += 1
            if host is None:
                continue
            same_style = para.getPropertyValue("ParaStyleName") == host.style
            target_props = host.props if same_style else {}
            if not target_props and not stamped:
                continue
            css = block_paras[para_idx] if para_idx < len(block_paras) else None
            explicit_uno = (
                {u for u, _unused in html_import_styles.parse_data_lo_para(css)[0].values()}
                if css
                else set()
            )
            check_names = tuple(dict.fromkeys((*target_props, *stamped)))
            current = _direct_para_values(para, check_names)
            to_reset = [
                name
                for name, stamp_val in stamped.items()
                if name not in target_props
                and name not in explicit_uno
                and name in current
                and current[name] == stamp_val
            ]
            reset_set = set(to_reset)
            if to_reset:
                _reset_para_props_preserving_siblings(
                    para,
                    to_reset,
                    should_keep=lambda sib, val: (
                        sib not in target_props and (sib in explicit_uno or val != stamped.get(sib))
                    ),
                )
            shared_with_touched = {
                p for g in _SHARED_ITEM_GROUPS if g & (explicit_uno | reset_set) for p in g
            }
            for name, value in target_props.items():
                if name in explicit_uno:
                    continue
                if name not in shared_with_touched and name in current and (
                    current[name] == value or current[name] != stamped.get(name)
                ):
                    continue
                if name == "ParaBackColor":
                    set_paragraph_background(para, value)
                else:
                    _set_para_prop(para, name, value)


def _content_collapses_paragraphs(content: str, *, newlines_make_blocks: bool) -> bool:
    """True when *content* replaces a range inline and therefore joins covered paragraphs into one.

    Inline writes collapse every covered paragraph onto paragraph 0, so a direct break or page
    style on paragraph 2 or later can never survive and is refused pre-import by
    ``range_replace_lock``. Matches ``replace_single_range_with_content``'s ``inline_preserve``
    when *newlines_make_blocks* is False (search/anchor paths) and ``content_is_block`` when
    *newlines_make_blocks* is True (selection/full_document paths), evaluated on raw *content*
    before image-placeholder swap and character-reference normalization (neither of which adds
    or removes block markup).
    """
    if not content:
        return True
    if content_has_block_markup(content):
        return False
    if newlines_make_blocks:
        return not content_is_block(content)
    return not (html_fragment_contains_mixed_math(content) and content_is_block(content))


def _direct_para_breaks(props: Mapping[str, Any]) -> list[tuple[str, str, int | None]]:
    """Direct break and page-style entries from a ``_direct_para_values`` mapping.

    Only positive ``PageNumberOffset`` values are tracked (0 and None are treated as no restart,
    matching ``_direct_page_break`` and ``page.py``; an explicit restart at page 0 in
    LibreOffice 7+ is not distinguished from no restart).
    """
    out: list[tuple[str, str, int | None]] = []
    bt = props.get("BreakType")
    if bt is not None:
        bt_val = bt.value
        if isinstance(bt_val, str) and bt_val in _BLOCKING_BREAK_TYPES:
            out.append(("break", bt_val, None))
    pd = props.get("PageDescName")
    if isinstance(pd, str) and pd:
        raw_off = props.get("PageNumberOffset")
        off = raw_off if isinstance(raw_off, int) and raw_off > 0 else None
        out.append(("page", pd, off))
    return out


def _raise_if_direct_breaks_lost(
    hosts: Sequence[_HostPara | None],
    new_elems: Sequence[Any] | Callable[[], Sequence[Any]],
    *,
    partial_last: bool = False,
    code: str = "OBJECT_IN_REPLACE_RANGE",
    full_document: bool = False,
) -> None:
    """Raise inside the write's undo group when an untracked replace drops a direct break or page style on paragraph 2+.

    *hosts* is the pre-clear element snapshot; index 0 keeps its host paragraph's break and
    page style, so indices ``1..len(hosts)-1`` are checked against *new_elems*. When
    *partial_last* is true, the last replaced paragraph's surviving tail is rejoined onto
    ``new_elems[-1]`` whenever at least two elements remain, so ``hosts[-1]`` maps to
    ``new_elems[-1]`` even when the total element count changed. Callers run this inside the
    write's undo group so raising rolls the edit back cleanly.
    """
    expected = [
        (idx, brks)
        for idx in range(1, len(hosts))
        if (host := hosts[idx]) is not None and (brks := _direct_para_breaks(host.props))
    ]
    if not expected:
        return
    elems = list(new_elems) if isinstance(new_elems, Sequence) else list(new_elems())
    same_count = len(elems) == len(hosts)
    lost_labels: list[str] = []
    for idx, wanted in expected:
        if same_count:
            target = elems[idx]
        elif partial_last and idx == len(hosts) - 1 and len(elems) >= 2:
            target = elems[-1]
        else:
            target = None
        if target is not None and supports_service(target, "com.sun.star.text.Paragraph"):
            actual = set(_direct_para_breaks(_direct_para_values(target, _BREAK_CHECK_PROPS)))
        else:
            actual = set()
        for kind_tag, val, off in wanted:
            if (kind_tag, val, off) not in actual:
                lost_labels.append(_direct_break_label(kind_tag, val))
    if lost_labels:
        subject = ", ".join(dict.fromkeys(lost_labels))
        raise ToolExecutionError(
            _object_lock_message(subject, code=code, full_document=full_document),
            code=code,
        )


_NUMBERING_PROPS = (
    "NumberingStyleName",
    "NumberingLevel",
    "ParaIsNumberingRestart",
    "NumberingStartValue",
)

_SKIP_DIRECT_CHAR_PROPS = frozenset({
    "CharAutoStyleName",
    "CharInteropGrabBag",
    "CharStyleNames",
})


def _numbering_format(cursor: Any) -> dict[str, Any]:
    """Capture numbering properties on *cursor*'s paragraph.

    ``NumberingStyleName`` and its ``ListId`` are kept only when set directly.
    ``NumberingLevel``, ``ParaIsNumberingRestart``, ``NumberingStartValue``
    (when non-negative), and ``NumberingIsNumber`` are kept by value for list
    paragraphs because ``lcl_SwXParagraph_getPropertyState``
    (``sw/source/core/unocore/unoparagraph.cxx``) reports ``DEFAULT_VALUE`` for
    these non-pool properties on a paragraph object while a cursor reports
    ``DIRECT_VALUE`` on every list paragraph.
    """
    fmt: dict[str, Any] = {}
    para = next(iter_elements(cursor.createEnumeration()), None)
    target = para if para is not None else cursor
    if target.getPropertyState("NumberingStyleName").value == "DIRECT_VALUE":
        fmt["NumberingStyleName"] = target.getPropertyValue("NumberingStyleName")
        list_id = target.getPropertyValue("ListId")
        if list_id:
            fmt["ListId"] = list_id
    if target.getPropertyValue("NumberingStyleName") or target.getPropertyValue("ListId"):
        fmt["NumberingIsNumber"] = bool(target.getPropertyValue("NumberingIsNumber"))
        fmt["NumberingLevel"] = int(target.getPropertyValue("NumberingLevel"))
        fmt["ParaIsNumberingRestart"] = bool(target.getPropertyValue("ParaIsNumberingRestart"))
        # IsNodeNumStart (sw/source/core/unocore/unocrsrhelper.cxx) returns -1 when no start value is set.
        start = int(target.getPropertyValue("NumberingStartValue"))
        if start >= 0:
            fmt["NumberingStartValue"] = start
    return fmt


def _direct_uniform_font(rng: Any) -> dict[str, Any]:
    """Direct-only subset of ``uniform_font(rng)`` so style-inherited fonts are not stamped."""
    para = next(iter_elements(rng.createEnumeration()), None)
    sources = (para, rng) if para is not None else (rng,)
    return {
        name: value
        for name, value in uniform_font(rng).items()
        if any(src.getPropertyState(name).value == "DIRECT_VALUE" for src in sources)
    }


def _restore_style_numbering_restart(
    model: Any,
    text_obj: Any,
    num_style: str,
    fmt: Mapping[str, Any],
) -> None:
    """Restore a captured style/chapter numbering restart on the first paragraph after any leading tables.

    Only style/chapter numbering (inherited, not set directly: ``NumberingStyleName`` absent
    from *fmt*) is handled; direct list numbering is not transferred because the replacement
    HTML declares its own lists via ``data-lo-list*``. Leading tables are skipped because
    ``delete_leading_tables`` leaves struck tables in the body while recording, and paragraphs
    that already have ``ParaIsNumberingRestart`` set are skipped so an explicit
    ``data-lo-list-restart`` (or the old paragraph's own restart) is not overwritten.
    """
    if "NumberingStyleName" in fmt or not fmt.get("ParaIsNumberingRestart"):
        return
    first = next(
        (
            el for el in iter_elements(text_obj.createEnumeration())
            if not supports_service(el, "com.sun.star.text.TextTable")
        ),
        None,
    )
    if (
        first is None
        or not supports_service(first, "com.sun.star.text.Paragraph")
        or str(first.getPropertyValue("NumberingStyleName") or "") != num_style
        or bool(first.getPropertyValue("ParaIsNumberingRestart"))
    ):
        return
    with record_changes.record_changes(model, False):
        _restore_numbering(
            first,
            {k: fmt[k] for k in ("ParaIsNumberingRestart", "NumberingStartValue") if k in fmt},
        )


def _restore_trailing_table_para_style(text_obj: Any, old_style: str | None) -> None:
    """Restore *old_style* on the mandatory empty paragraph left after a trailing table."""
    if not old_style or old_style == "Standard":
        return
    prev_el: Any = None
    last_el: Any = None
    for el in iter_elements(text_obj.createEnumeration()):
        prev_el = last_el
        last_el = el
    if (
        last_el is not None
        and supports_service(prev_el, "com.sun.star.text.TextTable")
        and not last_el.getString()
    ):
        last_el.setPropertyValue("ParaStyleName", old_style)


def _uniform_body_language(text: Any) -> dict[str, Any]:
    """Return the body's shared language when every non-table paragraph agrees, else ``{}``.

    Monolingual documents (for example a Portuguese contract under an en-US default) keep their
    language across a full rewrite, whereas bilingual or mixed-language documents do not stamp the
    first paragraph's language onto later paragraphs.
    """
    shared: dict[str, Any] | None = None
    first_any: dict[str, Any] | None = None
    for el in iter_elements(text.createEnumeration()):
        if supports_service(el, "com.sun.star.text.TextTable"):
            continue
        para_lang = uniform_language(el)
        if first_any is None:
            first_any = {} if any(v is None for v in para_lang.values()) else para_lang
        if not el.getString():
            continue
        if any(v is None for v in para_lang.values()):
            return {}
        if shared is None:
            shared = para_lang
        elif para_lang != shared:
            return {}
    return shared if shared is not None else (first_any or {})


def _paragraph_format(cursor: Any, rng: Any | None = None) -> dict[str, Any]:
    """Capture style, numbering, and direct paragraph (and whole-range char) properties."""
    fmt: dict[str, Any] = {"ParaStyleName": cursor.getPropertyValue("ParaStyleName")}
    fmt.update(_numbering_format(cursor))
    para = next(iter_elements(cursor.createEnumeration()), None)
    # Whole-node Char* attributes set across a paragraph report DIRECT_VALUE on SwXParagraph
    # (para) even when a SwXTextRange (rng) reports DEFAULT_VALUE.
    for source in (para, rng):
        if source is None:
            continue
        char_names = tuple(
            n for n in (writable_char_names(source) or ())
            if n not in _SKIP_DIRECT_CHAR_PROPS and n not in fmt
        )
        if char_names:
            for name, state in zip(char_names, source.getPropertyStates(char_names)):
                if state.value == "DIRECT_VALUE":
                    fmt[name] = source.getPropertyValue(name)
    if para is not None:
        names = _supported_para_names(para, _HOST_PARA_PROPERTIES)
        if names:
            fmt.update(_direct_para_values(para, names))
    return fmt


def _restore_numbering(cursor: Any, fmt: Mapping[str, Any]) -> None:
    """Restore saved numbering properties and ``NumberingIsNumber`` on *cursor*'s paragraph."""
    # FN_UNO_LIST_ID -> SwTextNode::SetListId (sw/source/core/unocore/unoobj.cxx:497-504) runs inside
    # SetPropertyValues before the RES_PARATR_NUMRULE item set is applied (:1979-1993), so passing both
    # in one call makes the node join the saved list rather than the rule's default list.
    if "NumberingStyleName" in fmt and "ListId" in fmt:
        cursor.setPropertyValues(("ListId", "NumberingStyleName"), (fmt["ListId"], fmt["NumberingStyleName"]))
    elif "NumberingStyleName" in fmt:
        cursor.setPropertyValue("NumberingStyleName", fmt["NumberingStyleName"])
    # Writing only real differences keeps a level-0, non-restarted paragraph free of new direct list items.
    for name in _NUMBERING_PROPS:
        if name != "NumberingStyleName" and name in fmt and cursor.getPropertyValue(name) != fmt[name]:
            cursor.setPropertyValue(name, fmt[name])
    # Only False has an effect in LibreOffice (SwXTextCursor::setPropertyValue,
    # sw/source/core/unocore/unoobj.cxx:506, calls SetCountedInList(false), which
    # writes RES_PARATR_LIST_ISCOUNTED=false), so fmt only records it for list paragraphs.
    if "NumberingIsNumber" in fmt:
        cursor.setPropertyValue("NumberingIsNumber", fmt["NumberingIsNumber"])


def _set_para_style_preserving_direct_char(model: Any, cursor: Any, style_name: str) -> None:
    """Apply *style_name* across *cursor*'s paragraph while keeping whole-paragraph direct Char* attrs.

    LibrePy ships this module without styles.py (scripts/librepy_bundle_paths.py), and
    styles.py imports this module back through edit_review, so the import stays guarded at
    call time (checked by test_librepy_shipped_function_level_imports_are_safe). Under LibrePy
    the import fails and falls back to setting ``ParaStyleName``, which drops whole-paragraph
    direct ``Char*`` attributes on the restored paragraph.
    """
    try:
        from .styles import apply_paragraph_style_preserving_direct_char
    except ImportError:
        cursor.setPropertyValue("ParaStyleName", style_name)
        return
    para_cur = cursor.getText().createTextCursorByRange(cursor.getStart())
    para_cur.gotoStartOfParagraph(False)
    para_cur.gotoEndOfParagraph(True)
    apply_paragraph_style_preserving_direct_char(model, para_cur, style_name)


def _restore_paragraph_format(model: Any, cursor: Any, fmt: dict[str, Any]) -> None:
    """Restore style, direct paragraph properties, and numbering captured by ``_paragraph_format``."""
    # SetTextFormatColl (unoobj.cxx:259) resets whole-node direct char attributes; skip when unchanged.
    if cursor.getPropertyValue("ParaStyleName") != fmt["ParaStyleName"]:
        _set_para_style_preserving_direct_char(model, cursor, fmt["ParaStyleName"])
    _drop_absorb_paragraph_props(cursor, reset_style=False)
    para = next(iter_elements(cursor.createEnumeration()), None)
    for name, value in fmt.items():
        if (
            name == "ParaStyleName"
            or name == "ListId"
            or name == "NumberingIsNumber"
            or name in _NUMBERING_PROPS
            or name.startswith("Char")
        ):
            continue
        if name == "ParaBackColor":
            if para is not None:
                set_paragraph_background(para, value)
            continue
        _set_para_prop(cursor, name, value)
    _restore_numbering(cursor, fmt)


def _range_paragraphs(rng: Any) -> list[Any]:
    """Return paragraphs of *rng* in order, skipping text tables.

    Enumerates a cursor on *rng*'s own text so a range inside a table cell
    yields the cell's paragraphs rather than the outer table.
    """
    return [
        el
        for el in iter_elements(rng.getText().createTextCursorByRange(rng).createEnumeration())
        if not supports_service(el, "com.sun.star.text.TextTable")
    ]


def _apply_char_items(cursor: Any, char_items: Sequence[tuple[str, Any]]) -> None:
    """Write ``Char*`` property pairs onto *cursor*, falling back per item on error."""
    names = tuple(n for n, _val in char_items)
    values = tuple(v for _name, v in char_items)
    try:
        cursor.setPropertyValues(names, values)
    except Exception as exc:
        reraise_if_disposed(exc)
        for name, value in char_items:
            try:
                cursor.setPropertyValue(name, value)
            except Exception as item_exc:
                reraise_if_disposed(item_exc)
                log.debug("restore char prop %s failed", name, exc_info=True)


def _snapshot_struck_paragraphs(
    text_obj: Any,
    rng: Any,
    *,
    skip_first: bool = False,
    first_fmt: dict[str, Any] | None = None,
) -> tuple[tuple[Any, dict[str, Any]], ...]:
    """Snapshot ``(SwXParagraph, fmt)`` pairs for struck paragraphs that ``lcl_CopyStyle`` will overwrite."""
    paras = _range_paragraphs(rng)
    if skip_first:
        paras = paras[1:]
    if not paras:
        return ()
    return tuple(
        (
            p,
            first_fmt
            if idx == 0 and first_fmt is not None
            else _paragraph_format(text_obj.createTextCursorByRange(p.getStart())),
        )
        for idx, p in enumerate(paras)
    )


def _restore_struck_paragraphs(
    model: Any,
    text_obj: Any,
    struck: Any,
    snapshots: Sequence[tuple[Any, dict[str, Any]]],
    *,
    skip_first: bool = False,
) -> None:
    """Restore each surviving struck paragraph's style, direct properties, numbering, and lost ``Char*``.

    When a recorded deletion starts inside a paragraph and crosses at least one
    paragraph break, ``DocumentRedlineManager::AppendRedline`` invokes
    ``lcl_CopyStyle`` (tdf#119571, ``sw/source/core/doc/DocumentRedlineManager.cxx``)
    on every subsequent non-table paragraph in the deleted range. An in-session
    Reject undoes the copy from the redline's extra data, whereas a saved file
    stores the copied attributes. ``lcl_CopyStyle`` drops whole-node ``Char*``
    attributes via ``SetTextFormatColl`` only when the struck paragraph's style
    differs from the source paragraph's, and
    ``_set_para_style_preserving_direct_char`` keeps only what is on the node
    now, so the ``Char*`` values captured before the delete are written back
    here only where the node lost them. On non-empty paragraphs they are applied
    only onto portions without their own value for that property, so inline
    overrides such as a single coloured word survive.

    Runs untracked (``record_changes(model, False)``) so restoring the struck
    paragraphs does not add a Format redline over the Delete redline. Matches
    each snapshot back to the surviving post-clear paragraphs by paragraph start
    position (skipping any snapshot whose ``SwTextNode`` was physically removed
    by ``PreAppendDeleteRedline``'s Insert case, where ``SwXParagraph::hasElements``
    in ``sw/source/core/unocore/unoparagraph.cxx:1253-1256`` returns False) so
    disappearing pending insertions never shift later formats onto the wrong
    paragraph.
    """
    if not snapshots:
        return
    live_paras = _range_paragraphs(struck)
    if skip_first:
        live_paras = live_paras[1:]
    if not live_paras:
        return
    live_starts = [p.getStart() for p in live_paras]
    pairs: list[tuple[Any, dict[str, Any]]] = []
    live_idx = 0
    for orig_para, fmt in snapshots:
        if not orig_para.hasElements():
            continue
        orig_start = orig_para.getStart()
        while live_idx < len(live_paras):
            cmp = text_obj.compareRegionStarts(orig_start, live_starts[live_idx])
            if cmp == 0:
                pairs.append((live_paras[live_idx], fmt))
                live_idx += 1
                break
            if cmp > 0:
                break
            live_idx += 1
    if not pairs:
        return
    with record_changes.record_changes(model, False):
        for para, fmt in pairs:
            _restore_paragraph_format(model, text_obj.createTextCursorByRange(para.getStart()), fmt)
            para_val = {
                n: cur
                for n, v in fmt.items()
                if n.startswith("Char") and (cur := para.getPropertyValue(n)) != v
            }
            if not para_val:
                continue
            char_items = [(n, fmt[n]) for n in para_val]
            if not para.getString():
                _apply_char_items(text_obj.createTextCursorByRange(para), char_items)
                continue
            for portion in iter_elements(para.createEnumeration()):
                if not portion.getString():
                    continue
                # Object-valued Char* (e.g. CharComplexColor) never compares equal across pyuno
                # reads, so it is skipped here rather than resetting theme colours to automatic.
                portion_items = [
                    (n, v) for n, v in char_items if portion.getPropertyValue(n) == para_val[n]
                ]
                if portion_items:
                    _apply_char_items(text_obj.createTextCursorByRange(portion), portion_items)


def _deletion_shape(
    model: Any,
    text_obj: Any,
    rng: Any,
    *,
    ends_with_table: bool = False,
    prefer_following: bool = False,
) -> tuple[str, Any]:
    """Choose ``('previous' | 'following' | 'text', doomed_range)`` for a recorded whole-paragraph deletion."""
    if not ends_with_table and not prefer_following:
        prev = text_obj.createTextCursorByRange(rng.getStart())
        if prev.goLeft(1, True) and prev.getString() in _PARAGRAPH_BREAKS:
            # SwRangeRedline::HasValidRange (sw/source/core/doc/docredln.cxx) rejects a deletion whose ends lie in different sections.
            same_section = (
                [s.getName() for s in _sections_at(prev.getStart())]
                == [s.getName() for s in _sections_at(rng.getStart())]
            )
            if same_section and not record_changes.has_redline_covering(model, prev):
                doomed = text_obj.createTextCursorByRange(prev.getStart())
                doomed.gotoRange(rng.getEnd(), True)
                return "previous", doomed
    following = text_obj.createTextCursorByRange(rng.getEnd())
    if following.goRight(1, True) and following.getString() in _PARAGRAPH_BREAKS:
        following_para = text_obj.createTextCursorByRange(following.getEnd())
        # SwRangeRedline::HasValidRange (sw/source/core/doc/docredln.cxx) rejects a deletion whose ends lie in different sections.
        same_section = (
            [s.getName() for s in _sections_at(rng.getEnd())]
            == [s.getName() for s in _sections_at(following.getEnd())]
        )
        if same_section and not _starts_new_page(following_para) and not record_changes.has_redline_overlapping(model, rng):
            doomed = text_obj.createTextCursorByRange(rng.getStart())
            doomed.gotoRange(following.getEnd(), True)
            return "following", doomed
    return "text", rng


def _replace_whole_paragraphs(
    model: Any,
    ctx: Any,
    rng: Any,
    content: str,
    *,
    apply_styles: bool,
    hosts: Sequence[_HostPara | None],
    old_table_names: Sequence[str] = (),
    break_error_code: str = "OBJECT_IN_REPLACE_RANGE",
) -> html_import_styles.WriteReport:
    """Replace whole-paragraph *rng* with block *content*, recorded or not.

    ``SwHTMLParser::CallParser`` (``sw/source/filter/html/swhtml.cxx``) places
    every imported block before the target paragraph. While recording, we choose
    one of three deletion shapes:

    1. ``"previous"`` (preferred): strike the preceding paragraph break plus
       the old text (``¶old``) when a live, untracked break precedes *rng* in
       the same section, *content* does not end with a table (a trailing
       table leaves a leftover empty paragraph after it that
       ``_drop_leftover_paragraph`` must merge forward into the struck
       paragraph rather than into a live follower), and *rng* carries no range
       bookmark to preserve (spanning ``"previous"`` leaves the bookmark start
       at the preceding paragraph's end on Accept All, making ``GetReference``
       empty). Because the deletion starts mid-paragraph, the join on Accept
       keeps the predecessor and leaves the follower untouched, and it survives
       ODF ``SwXMLExport`` hide/show of deletions. Because
       ``DocumentRedlineManager::AppendRedline``
       (``sw/source/core/doc/DocumentRedlineManager.cxx``) copies the
       predecessor's style and direct paragraph attributes onto every struck
       paragraph (and resets whole-node character attributes via
       ``SetTextFormatColl``), and ``CallParser`` captures the import target's
       ``GetParaAttr``, we restore every struck paragraph's own style, direct
       properties, numbering (level and restart included), and whole-paragraph
       character properties untracked, then split at the end of the struck text
       into a fresh paragraph for the import—leaving the struck text first and
       the new blocks after while pending.
    2. ``"following"`` (first-paragraph / trailing-table / range-bookmark fallback):
       strike ``old¶`` when ``"previous"`` is unavailable, *content* ends with a
       table, or *rng* carries a range bookmark to preserve, the follower is in
       the same section and does not start a new page, and no pending redline
       overlaps *rng*, then open the fresh paragraph before the struck text.
    3. ``"text"``: strike only *rng* when neither break is safe; one empty
       paragraph remains after Accept (for a text's first paragraph before a
       table, section edge, or document end), and it keeps its numbering.

    After splitting, ``_restore_numbering`` restores numbering, level, restart,
    and ``NumberingIsNumber`` untracked on the first struck paragraph under
    ``"following"`` and ``"text"`` (and on the import target when
    ``keep_layout`` is True), countering ``SwTextNode::MakeNewTextNode``
    (``sw/source/core/txtnode/ndtxt.cxx``) forcing ``SetCountedInList(true)`` and
    resetting restart flags on the tail. ``keep_layout`` preserves layout and
    uniform font when the first imported block is plain ``<p>``/text for the
    same paragraph, while headings, lists, and differently styled blocks reset
    layout. When the first paragraph keeps its layout, it gets its saved direct
    paragraph properties back, and each later paragraph gets back the properties
    of the old paragraph at the same position under the rules of
    ``_restore_host_para_props``. The leftover synthetic paragraph is dropped
    untracked because that break is our own new insertion.
    """
    text_obj = rng.getText()
    auto_list_rules = html_import_styles.collect_auto_list_rules(model, text_obj, content)
    cursor = text_obj.createTextCursorByRange(rng.getStart())
    doomed = rng
    recording = record_changes.is_recording_changes(model)
    host_style = cursor.getPropertyValue("ParaStyleName")
    keep_layout = html_import_styles.first_block_keeps_layout(
        content, host_style, _direct_list_tag(cursor)
    )
    kept_char = language_at_start(rng)
    if keep_layout:
        kept_char |= _direct_uniform_font(text_obj.createTextCursorByRange(rng))
    shape = "text"
    end_cur = text_obj.createTextCursorByRange(rng.getEnd())
    fmt: dict[str, Any] = {}
    struck_fmts: tuple[tuple[Any, dict[str, Any]], ...] = ()
    extend_bms: list[_RecordedRangeBookmark] = []
    if recording:
        fmt = _paragraph_format(cursor, rng)
        extend_bms = _recorded_range_bookmarks(model, rng)
        # A trailing table leaves a leftover empty paragraph after it that _drop_leftover_paragraph
        # merges forward into the next paragraph; that follower must be the struck paragraph, not a live one.
        # A range bookmark to preserve also needs the new block before the struck one so Accept All
        # keeps the bookmark start on the new paragraph (SwGetRefField reads from the start node).
        shape, doomed = _deletion_shape(
            model,
            text_obj,
            rng,
            ends_with_table=_content_ends_with_table(content),
            prefer_following=any(b.para_index == 0 for b in extend_bms),
        )
        if shape == "previous":
            struck_fmts = _snapshot_struck_paragraphs(text_obj, rng, first_fmt=fmt)
    else:
        # Before the delete: on the emptied paragraph this reset cannot be undone, and
        # Undo would bring the old text back without its font, size and language.
        reset_direct_char_formatting(text_obj.createTextCursorByRange(rng), kept_char)
    saved_bookmarks = _bookmarks_in_range(rng)
    replaced_bm_names = frozenset() if recording else frozenset(b.name for b in saved_bookmarks)
    struck_bm_names = _struck_bookmark_names(saved_bookmarks, extend_bms) if recording else frozenset()
    with _deletion_author(model, doomed, strict=True):
        doomed.setString("")
    if not recording and replaced_bm_names:
        # Dispose point bookmarks and cross-reference heading bookmarks that survived setString("")
        # on the emptied paragraph so re-importing the same name never mints "... Copy 1".
        _dispose_bookmarks(model, replaced_bm_names)
    struck_first: Any = None
    if recording:
        if shape == "previous":
            struck = text_obj.createTextCursorByRange(cursor.getStart())
            struck.gotoRange(end_cur.getStart(), True)
            # Untracked inside _restore_struck_paragraphs so restoring does not add a Format
            # redline over the Delete redline: the deletion starts at the predecessor's end, so
            # AppendRedline (tdf#119571, DocumentRedlineManager.cxx) restyled every struck
            # paragraph from it, and CallParser reads GetParaAttr from the import target.
            _restore_struck_paragraphs(model, text_obj, struck, struck_fmts)
            text_obj.insertControlCharacter(end_cur, PARAGRAPH_BREAK, False)
            cursor = end_cur
            with record_changes.record_changes(model, False):
                if not keep_layout:
                    _drop_absorb_paragraph_props(cursor)
                else:
                    _restore_numbering(cursor, fmt)
                reset_direct_char_formatting(cursor, kept_char)
        else:
            text_obj.insertControlCharacter(cursor, PARAGRAPH_BREAK, False)
            cursor.goLeft(1, False)
            struck_first = text_obj.createTextCursorByRange(cursor.getStart())
            struck_first.gotoNextParagraph(False)
            # Untracked: the fresh paragraph copies the struck paragraph's formatting, and a
            # recorded reset would add a Format redline. The struck paragraph keeps its own for Reject.
            with record_changes.record_changes(model, False):
                _restore_numbering(struck_first, fmt)
                if not keep_layout:
                    _drop_absorb_paragraph_props(cursor)
                else:
                    _restore_numbering(cursor, fmt)
                reset_direct_char_formatting(cursor, kept_char)
    elif not keep_layout:
        if _drop_absorb_paragraph_props(cursor) and kept_char:
            # SetTextFormatColl resets whole-node direct Char* on the emptied paragraph; put kept_char back.
            for name, value in kept_char.items():
                if cursor.getPropertyValue(name) != value:
                    cursor.setPropertyValue(name, value)
    anchor = _insert_start_anchor(text_obj, cursor)
    if recording and shape == "previous":
        para = next(iter_elements(cursor.createEnumeration()), None)
        if para is not None and para.getPropertyValue("ParaStyleName") != host_style:
            # Splitting into a different follow style (e.g. Heading 1 -> Text body) leaves the
            # old style's CharHeight as direct formatting; SwXParagraph::setPropertyToDefault
            # (unoparagraph.cxx) clears it via SwDoc::ResetAttrs (docfmt.cxx).
            with record_changes.record_changes(model, False):
                para.setPropertyToDefault("CharHeight")
    report = _import_and_drop_leftover(
        model,
        ctx,
        cursor,
        content,
        apply_styles=apply_styles,
        replaced_bookmarks=replaced_bm_names,
        struck_bookmarks=struck_bm_names,
        auto_list_rules=auto_list_rules,
        old_table_names=old_table_names,
    )
    first_host = hosts[0] if hosts else None
    whole_hosts = hosts if keep_layout and apply_styles else (None, *hosts[1:])
    whole_stamped = first_host.props if keep_layout and first_host is not None else {}
    new_elems: list[Any] | None = None
    if any(whole_hosts) or whole_stamped:
        new_elems = _elements_in_span(text_obj, anchor, cursor)
        _restore_host_para_props(
            model,
            new_elems,
            whole_hosts,
            content,
            stamped=whole_stamped,
            host_reused=True,
        )
    if not recording:
        _raise_if_direct_breaks_lost(
            hosts,
            (lambda: _elements_in_span(text_obj, anchor, cursor)) if new_elems is None else new_elems,
            code=break_error_code,
        )
    if recording and extend_bms and report.added_content:
        _extend_recorded_bookmarks(
            model, text_obj, extend_bms, anchor, cursor, block=True, before_struck=struck_first
        )
    elif not recording and saved_bookmarks:
        _restore_omitted_replaced_bookmarks(model, text_obj, anchor, cursor, saved_bookmarks)
    return report


def _lo_style_for_replaced_range(
    content: str,
    text_range: Any,
    *,
    edges: tuple[bool, bool] | None = None,
) -> tuple[bool, html_import_styles.StyleSkipCode | None]:
    """Determine whether to apply block data-lo-style, data-lo-list*, or data-lo-para on a replaced range.

    Whole-paragraph selections apply all block attributes. Partial selections mask the partial
    first/last block so pre-existing neighbor text is not restyled, apply attributes on any
    strictly-inner whole blocks, and return ``"STYLE_IGNORED_PARTIAL_MATCH"`` when a masked edge
    block carried an attribute.
    """
    if not content or (
        "data-lo-style" not in content
        and "data-lo-para" not in content
        and "data-lo-list" not in content
    ):
        return False, None
    extracted = html_import_styles.extract_block_lo_styles(content)
    if not extracted.has_block_attrs():
        return False, None
    at_start, at_end = edges if edges is not None else _range_paragraph_edges(text_range)
    if at_start and at_end:
        return True, None
    if _within_one_paragraph(text_range):
        return False, "STYLE_IGNORED_PARTIAL_MATCH"
    masked = extracted.edge_indices(skip_first=not at_start, skip_last=not at_end)
    has_unmasked = extracted.masked(masked).has_block_attrs()
    has_masked = any(extracted.block_has_attrs(i) for i in masked)
    return has_unmasked, "STYLE_IGNORED_PARTIAL_MATCH" if has_masked else None


def _insert_inline(
    model: Any,
    ctx: Any,
    cursor: Any,
    content: str,
    *,
    struck_bookmarks: frozenset[str] = frozenset(),
) -> html_import_styles.WriteReport:
    """Insert inline *content* at *cursor* without splitting its host paragraph.

    Inline inserts never apply ``data-lo-para`` properties, so any requested names
    are reported as unapplied on the returned ``WriteReport``.
    """
    dropped_bms: list[str] = []
    unplaced_bms: list[str] = []
    math_entries = insert_inline_at_cursor(
        model,
        ctx,
        cursor,
        content,
        duplicate_bookmarks_out=dropped_bms,
        unplaced_bookmarks_out=unplaced_bms,
        struck_bookmarks=struck_bookmarks,
    )
    return html_import_styles.WriteReport(
        unapplied_para=html_import_styles.unapplied_para_names_for_content(content),
        math=math_entries,
        duplicate_bookmarks=dropped_bms,
        unplaced_bookmarks=unplaced_bms,
    )


def _insert_at_caret(
    model: Any,
    ctx: Any,
    cursor: Any,
    content: str,
    apply_styles: bool,
) -> html_import_styles.WriteReport:
    """Insert *content* at a collapsed *cursor* without splitting its paragraph.

    - Empty paragraph (when not recording): only non-block content reaches this branch,
      where importing at the start of an empty paragraph neither merges nor splits.
    - Inline content (no block markup and no real newline): insert inline via
      ``insert_inline_at_cursor`` so the host paragraph is not split by ``<p>`` wrapping.
    - Block content at paragraph start: ``_insert_mixed_or_plain_html`` already places new
      blocks before the paragraph without merging.
    - Block content mid-paragraph or at paragraph end: move to after the paragraph via
      ``insert_html_after_paragraph``, marking ``snapped_to_paragraph`` when the caret
      was mid-paragraph.
    """
    if cursor.isStartOfParagraph() and cursor.isEndOfParagraph():
        return _insert_mixed_or_plain_html(model, ctx, cursor, content, apply_styles=apply_styles)
    if not content_is_block(content):
        return _insert_inline(model, ctx, cursor, content)
    if cursor.isStartOfParagraph():
        return _insert_mixed_or_plain_html(
            model, ctx, cursor, content, apply_styles=apply_styles, exit_list=_cursor_in_list(cursor)
        )
    snapped = not cursor.isEndOfParagraph()
    report = insert_html_after_paragraph(
        model,
        ctx,
        cursor.getText(),
        cursor,
        content,
    )
    report.snapped_to_paragraph = snapped
    return report


def _should_insert_into_empty_paragraph(
    cursor: Any, content: str, *, recording: bool
) -> bool:
    """Return True when *cursor* sits in an empty paragraph that should open or absorb a line."""
    return (
        cursor.isStartOfParagraph()
        and cursor.isEndOfParagraph()
        and (recording or content_is_block(content))
    )


def _insert_into_empty_paragraph(
    model: Any,
    ctx: Any,
    cursor: Any,
    content: str,
    *,
    apply_styles: bool,
    recording: bool,
) -> html_import_styles.WriteReport:
    """Import *content* into an empty paragraph, opening a fresh paragraph when recording."""
    # Recording: the import would reuse the empty paragraph's node, and Reject's join keeps that
    # node with the imported style (sw_GetJoinFlags, docedt.cxx), so the content goes
    # into a fresh paragraph after it. After a trailing table the leftover stays: merged
    # into a non-empty follower, Reject would join the empty paragraph into that follower
    # and lose it.
    if recording:
        cursor.getText().insertControlCharacter(cursor, PARAGRAPH_BREAK, False)
    # Not recording: the content takes the empty line; the leftover would otherwise
    # stay behind in the follow style of the paragraph
    # (SwTextNode::MakeNewTextNode, ndtxt.cxx).
    return _import_and_drop_leftover(
        model,
        ctx,
        cursor,
        content,
        apply_styles=apply_styles,
        merge_forward_after_table=not recording,
    )


def _resolve_selection_range(model: Any, selection: Any | None) -> tuple[Any, Any, Any]:
    """Return ``(rng, rng_text, cursor_at_start)`` for *selection* or the live view cursor."""
    # Explicit selection (such as a pinned Send-time cursor) skips the live view read.
    if selection is not None:
        rng = selection
    else:
        controller = uno_read(lambda: model.getCurrentController(), None)
        rng = live_insert_range(controller)[0]
    # None: the view has no caret (Print Preview). SwXTextViewCursor::getText
    # (sw/source/uibase/uno/unotxvw.cxx) raises when an object is selected.
    rng_text = uno_read(lambda: rng.getText(), None) if rng is not None else None
    if rng is None or rng_text is None:
        raise ToolExecutionError(
            "The selection is not text: a floating image, shape, frame or object, several objects, "
            "or a block of cells is selected, or the view has no caret (Print Preview). Nothing was "
            "changed. Select text with set_selection, use target='search' with old_content "
            "(position='after' inserts next to it), or use table_set_cell for cells.",
            code="SELECTION_NOT_TEXT",
        )
    cursor = rng_text.createTextCursorByRange(rng.getStart())
    # SwXCell::createXTextCursorByRangeImpl (sw/source/core/unocore/unotbl.cxx)
    # returns null when an endpoint sits outside the cell's text; a null cursor
    # cannot be inserted at.
    if cursor is None or rng_text.createTextCursorByRange(rng.getEnd()) is None:
        raise ToolExecutionError(
            "The selection starts in a table and ends outside it; nothing was "
            "changed. Use target='full_document' if the whole document is "
            "selected, otherwise target='search' with old_content.",
            code="SELECTION_SPANS_TABLE",
        )
    return rng, rng_text, cursor


class _BlockReplacePlan(NamedTuple):
    """Pre-clear style and tail-preservation plan for replacing a text range with block HTML."""

    apply_styles: bool
    whole_paragraphs: bool
    note: html_import_styles.StyleSkipCode | None
    skip_first_style: bool = False
    skip_last_style: bool = False
    end_fmt: dict[str, Any] | None = None
    auto_list_rules: dict[str, str] | None = None
    hosts: tuple[_HostPara | None, ...] = ()
    recorded_bookmarks: tuple[_RecordedRangeBookmark, ...] = ()
    struck_bookmarks: frozenset[str] = frozenset()
    struck_fmts: tuple[tuple[Any, dict[str, Any]], ...] = ()


def _block_range_replace_flags(
    model: Any, rng: Any, content: str
) -> _BlockReplacePlan:
    """Compute replacement flags and pre-clear tail formatting, and snapshot every covered paragraph.

    Read these before *rng* is cleared. When ``whole_paragraphs`` is False the caller empties
    *rng* itself, through the range and deletion author it uses for its own deletions.
    """
    at_start, at_end = _range_paragraph_edges(rng)
    apply_styles, note = _lo_style_for_replaced_range(content, rng, edges=(at_start, at_end))
    whole_paragraphs = at_start and at_end
    hosts = _host_paragraphs(rng)
    if whole_paragraphs:
        return _BlockReplacePlan(apply_styles, True, note, hosts=hosts)
    skip_first, skip_last = not at_start, not at_end
    recording = record_changes.is_recording_changes(model)
    text_obj = rng.getText()
    # Capture the end paragraph's full pre-clear format for both untracked and recorded tail
    # rejoins: untracked delete joins across it, and recorded HTML import splits it through
    # SwTextNode::MakeNewTextNode (ndtxt.cxx:3135-3163), which strips RES_KEEP, RES_PARATR_SPLIT,
    # RES_BREAK, and RES_PAGEDESC from the tail node (and on selection writes the import lands
    # before the struck text, so the node after the import cursor is not the end paragraph).
    # _paragraph_format captures BreakType/PageDescName/PageNumberOffset via _HOST_PARA_PROPERTIES
    # so the rejoined tail keeps its break/page style; untracked writes verify restoration via
    # _raise_if_direct_breaks_lost inside the undo group and roll back if any break is lost.
    end_fmt = (
        _paragraph_format(text_obj.createTextCursorByRange(rng.getEnd()))
        if skip_last
        else None
    )
    auto_list_rules = (
        html_import_styles.collect_auto_list_rules(model, text_obj, content)
        if apply_styles
        else None
    )
    if recording:
        rec_bms = tuple(_recorded_range_bookmarks(model, rng))
        struck_bms = _struck_bookmark_names(_bookmarks_in_range(rng), rec_bms)
        # When a recorded deletion starts mid-paragraph and spans paragraphs, AppendRedline
        # (tdf#119571, DocumentRedlineManager.cxx) runs lcl_CopyStyle from the first paragraph
        # onto every subsequent non-table paragraph in rng; snapshot them so
        # _import_block_range_replace can restore them untracked after the caller's clear.
        struck_fmts = (
            _snapshot_struck_paragraphs(text_obj, rng, skip_first=True)
            if skip_first
            else ()
        )
    else:
        rec_bms = ()
        struck_bms = frozenset()
        struck_fmts = ()
    return _BlockReplacePlan(
        apply_styles,
        False,
        note,
        skip_first,
        skip_last,
        end_fmt,
        auto_list_rules,
        hosts,
        rec_bms,
        struck_bms,
        struck_fmts,
    )


def _rejoin_recorded_tail(
    model: Any,
    text_obj: Any,
    tail: Any,
    *,
    copy_format: bool,
    end_fmt: dict[str, Any] | None,
    first_anchor: Any,
    reject_keeps_merged: bool,
    distinct_start_host: bool,
) -> None:
    """Join the host paragraph's tail onto the last imported block of a recorded partial block write.

    ``SwHTMLParser::CallParser`` (sw/source/filter/html/swhtml.cxx) ends block HTML with a paragraph
    break, so *tail* (the import cursor, which the import leaves right after the imported content)
    starts a new paragraph and Accept All would keep the tail split off. That break lies inside the
    agent's own pending insertion, and a deletion by the insertion's author inside it removes the text
    instead of recording a Delete (``DocumentRedlineManager::PreAppendDeleteRedline``, Insert case,
    sw/source/core/doc/DocumentRedlineManager.cxx). The join keeps the last imported paragraph and drops
    the joined-away paragraph's attributes (``sw_GetJoinFlags``, sw/source/core/doc/docedt.cxx). When
    *copy_format* is true (the replaced range ended inside a paragraph), *end_fmt* (captured before
    the clear and split) is restored onto the merged paragraph untracked so Accept All keeps the end
    paragraph's style and direct properties—unless *reject_keeps_merged* is true (multi-paragraph
    selection from a paragraph start, where Reject All keeps the merged node as the original start
    paragraph) or *distinct_start_host* is true and the merged paragraph is still the first imported
    paragraph (single-block mid-paragraph replace), in which case the joined-away paragraph's own
    format is restored instead. When the replaced range ended at the paragraph end (*copy_format* is
    false), the last imported block keeps its own format, matching the untracked path.
    """
    after = text_obj.createTextCursorByRange(tail.getStart())
    if not after.isStartOfParagraph():
        return
    after_fmt = _paragraph_format(after) if copy_format else None
    if not _delete_preceding_break(after) or not copy_format:
        return
    use_after_fmt = reject_keeps_merged or end_fmt is None
    if not use_after_fmt and distinct_start_host:
        first_para = text_obj.createTextCursorByRange(
            _insert_start_from_anchor(text_obj, first_anchor, after).getStart()
        )
        first_para.gotoStartOfParagraph(False)
        after_para = text_obj.createTextCursorByRange(after.getStart())
        after_para.gotoStartOfParagraph(False)
        use_after_fmt = text_obj.compareRegionStarts(first_para, after_para) == 0
    fmt = after_fmt if use_after_fmt else end_fmt
    if fmt is None:
        return
    with record_changes.record_changes(model, False):
        _restore_paragraph_format(model, after, fmt)


def _import_block_range_replace(
    model: Any,
    ctx: Any,
    rng: Any,
    cursor: Any,
    content: str,
    plan: _BlockReplacePlan,
    *,
    old_table_names: Sequence[str] = (),
    break_error_code: str = "OBJECT_IN_REPLACE_RANGE",
) -> html_import_styles.WriteReport:
    """Import block/mixed *content* into *rng* after ``_block_range_replace_flags`` and the caller's clear."""
    if plan.whole_paragraphs:
        report = _replace_whole_paragraphs(
            model,
            ctx,
            rng,
            content,
            apply_styles=plan.apply_styles,
            hosts=plan.hosts,
            old_table_names=old_table_names,
            break_error_code=break_error_code,
        )
    else:
        text_obj = cursor.getText()
        recording = record_changes.is_recording_changes(model)
        after_struck = recording and text_obj.compareRegionStarts(cursor.getStart(), rng.getStart()) != 0
        if plan.struck_fmts:
            # Untracked inside _restore_struck_paragraphs so restoring does not add a Format
            # redline over the Delete redline: the deletion started mid-paragraph and spanned
            # paragraphs, so AppendRedline (tdf#119571, DocumentRedlineManager.cxx) restyled
            # every subsequent non-table paragraph in rng from the first paragraph.
            _restore_struck_paragraphs(model, text_obj, rng, plan.struck_fmts, skip_first=True)
        first_anchor = _insert_start_anchor(text_obj, cursor)
        target = _host_paragraphs(cursor)[0]
        tail_pos: Any = None
        with _IsolateInlineImportCursor(model, text_obj, cursor) as iso:
            report = _insert_mixed_or_plain_html(
                model,
                ctx,
                cursor,
                content,
                apply_styles=plan.apply_styles,
                struck_bookmarks=plan.struck_bookmarks,
                auto_list_rules=plan.auto_list_rules,
                exit_list=_cursor_in_list(cursor),
                skip_first_style=plan.skip_first_style,
                skip_last_style=plan.skip_last_style,
                old_table_names=old_table_names,
            )
            # SwHTMLParser::CallParser (sw/source/filter/html/swhtml.cxx) ends block HTML with a
            # paragraph break, pushing the host paragraph's surviving tail onto a new paragraph.
            # Untracked, right_mark marks the tail and deleting that break rejoins it, restoring
            # the tail's pre-clear format below. While recording, _IsolateInlineImportCursor does
            # nothing, and _rejoin_recorded_tail joins at the import cursor and restores the end
            # paragraph's pre-clear format whenever Reject All does not rely on the joined-away node.
            if iso.right_mark is not None and report.added_content:
                if uno_read(lambda: iso.right_mark.isStartOfParagraph(), False):
                    _delete_preceding_break(text_obj.createTextCursorByRange(iso.right_mark.getStart()))
                if plan.end_fmt is not None:
                    tail_pos = text_obj.createTextCursorByRange(iso.right_mark.getEnd())
            elif report.added_content and recording:
                # On a multi-paragraph selection from a paragraph start, Reject All drops
                # paragraph 0 (empty at offset 0) and keeps the merged node as the original
                # start paragraph (sw_GetJoinFlags), so the merged node must keep its own format.
                reject_keeps_merged = (
                    not after_struck and not plan.skip_first_style and len(plan.hosts) > 1
                )
                _rejoin_recorded_tail(
                    model,
                    text_obj,
                    cursor,
                    copy_format=plan.skip_last_style,
                    end_fmt=plan.end_fmt,
                    first_anchor=first_anchor,
                    reject_keeps_merged=reject_keeps_merged,
                    distinct_start_host=not after_struck and len(plan.hosts) > 1,
                )
        # Rejoining the tail leaves the merged last paragraph with the imported block's format, so
        # restore the tail's original style, direct properties, and numbering (ListId, level, restart)
        # like a paste. Skip when the tail stayed in the first imported paragraph (single-paragraph
        # replace keeps the leading host paragraph). While recording, tail_pos is None and
        # _rejoin_recorded_tail handles the restore above.
        if plan.end_fmt is not None and tail_pos is not None:
            first_para = text_obj.createTextCursorByRange(
                _insert_start_from_anchor(text_obj, first_anchor, cursor).getStart()
            )
            first_para.gotoStartOfParagraph(False)
            tail_para = text_obj.createTextCursorByRange(tail_pos.getStart())
            tail_para.gotoStartOfParagraph(False)
            if text_obj.compareRegionStarts(first_para, tail_para) != 0:
                _restore_paragraph_format(model, tail_para, plan.end_fmt)
        # A partial edge keeps the host's head or the rejoined tail, which the code above
        # handles; when a recorded write inserted after the struck text, slot 0 shares the last
        # struck paragraph that Reject All relies on, so leave slot 0 untouched too. Every other
        # fully-covered paragraph gets its old direct properties back and clears stamped target
        # attributes; stamped is read from the paragraph the import lands in, which holds the end
        # paragraph's attributes when an untracked write starts at a paragraph start
        # (sw_GetJoinFlags, sw/source/core/doc/docedt.cxx).
        if len(plan.hosts) > 1:
            partial_hosts = (
                None if (plan.skip_first_style or after_struck) else plan.hosts[0],
                *plan.hosts[1:-1],
                None if plan.skip_last_style else plan.hosts[-1],
            )
            partial_stamped = target.props if target is not None else {}
            new_elems: list[Any] | None = None
            if any(partial_hosts) or partial_stamped:
                new_elems = _elements_in_span(text_obj, first_anchor, cursor)
                _restore_host_para_props(
                    model,
                    new_elems,
                    partial_hosts,
                    content,
                    stamped=partial_stamped,
                    host_reused=False,
                    foreign_stamp=not recording and not plan.skip_first_style,
                )
            if not recording:
                _raise_if_direct_breaks_lost(
                    plan.hosts,
                    (lambda: _elements_in_span(text_obj, first_anchor, cursor)) if new_elems is None else new_elems,
                    partial_last=plan.skip_last_style,
                    code=break_error_code,
                )
        if plan.recorded_bookmarks and report.added_content:
            _extend_recorded_bookmarks(
                model,
                text_obj,
                plan.recorded_bookmarks,
                first_anchor,
                cursor,
                block=len(plan.hosts) > 1,
                partial_first=plan.skip_first_style,
            )
    if plan.note:
        report.style_skips.append(plan.note)
    return report


def _insert_at_end(
    model: Any,
    ctx: Any,
    content: str,
    *,
    recording: bool,
) -> html_import_styles.WriteReport:
    """Insert *content* at the end of the document body."""
    text = model.getText()
    cursor = text.createTextCursor()
    cursor.gotoEnd(False)
    # Honor data-lo-style after absorb prep (see _open_absorb_paragraph_at_end);
    # _import_and_drop_leftover defaults to apply_styles=True. Clear inherited list
    # numbering on appended non-list blocks when the document ends in a list item.
    _open_absorb_paragraph_at_end(text, cursor, recording=recording)
    return _import_and_drop_leftover(
        model, ctx, cursor, content, exit_list=_cursor_in_list(cursor)
    )


def _insert_at_beginning(
    model: Any,
    ctx: Any,
    content: str,
    *,
    recording: bool,
) -> html_import_styles.WriteReport:
    """Insert *content* at the beginning of the document body."""
    text = model.getText()
    cursor = text.createTextCursor()
    cursor.gotoStart(False)
    if _should_insert_into_empty_paragraph(cursor, content, recording=recording):
        return _insert_into_empty_paragraph(
            model, ctx, cursor, content, apply_styles=True, recording=recording
        )
    return _insert_mixed_or_plain_html(
        model, ctx, cursor, content, apply_styles=True, exit_list=_cursor_in_list(cursor)
    )


def _insert_at_selection(
    model: Any,
    ctx: Any,
    content: str,
    selection: Any | None,
    *,
    recording: bool,
) -> html_import_styles.WriteReport:
    """Insert or replace *content* at the resolved text selection or caret."""
    rng, rng_text, cursor = _resolve_selection_range(model, selection)
    # A collapsed range is the user's caret.
    caret = rng_text.compareRegionStarts(rng.getStart(), rng.getEnd()) == 0
    raise_if_range_hosts_nested_table(rng)
    if caret:
        styled, note = _lo_style_for_replaced_range(content, rng)
        rng.setString("")
        if _should_insert_into_empty_paragraph(cursor, content, recording=recording):
            report = _insert_into_empty_paragraph(
                model, ctx, cursor, content, apply_styles=styled, recording=recording
            )
        else:
            report = _insert_at_caret(model, ctx, cursor, content, styled)
        if note:
            report.style_skips.append(note)
        return report

    is_block = content_is_block(content)
    # Trim a lone trailing break (Shift+Down), plus any break sitting at a block-selection edge so
    # an inset start/end past a one-character paragraph counts as whole-paragraph instead of deleting
    # or striking that paragraph break.
    rng = without_trailing_break(rng, trim_boundary_breaks=is_block)
    # Inline content (plain text or inline tags, no newline)
    # replaces the selection in place, like typing over it. Otherwise
    # ensure_html_linebreaks wraps it in <p>, which splits the host
    # paragraph on import (SwHTMLParser::CallParser in
    # sw/source/filter/html/swhtml.cxx).
    if not is_block:
        styled, note = _lo_style_for_replaced_range(content, rng)
        if recording:
            extend_bms = _recorded_range_bookmarks(model, rng)
            struck_bms = _struck_bookmark_names(_bookmarks_in_range(rng), extend_bms)
        else:
            extend_bms = []
            struck_bms = frozenset()
        if recording and _within_one_paragraph(rng):
            # Insert after the struck text so plain text inherits its character
            # formatting. Multi-paragraph ranges keep inserting at the start so
            # Accept keeps the first paragraph's style rather than the last's
            # (sw_GetJoinFlags in sw/source/core/doc/docedt.cxx).
            cursor = rng.getText().createTextCursorByRange(rng.getEnd())
        deleted_keep = (
            _uniform_direct_char_props(rng)
            if not recording and content_needs_html_import(content) and _range_covers_whole_paragraphs(rng)
            else None
        )
        rng.setString("")
        start_anchor = _insert_start_anchor(cursor.getText(), cursor) if extend_bms else None
        if content_needs_html_import(content):
            with _IsolateInlineImportCursor(model, cursor.getText(), cursor, deleted_keep=deleted_keep):
                report = _insert_inline(model, ctx, cursor, content, struck_bookmarks=struck_bms)
        else:
            report = _insert_inline(model, ctx, cursor, content, struck_bookmarks=struck_bms)
        if extend_bms and content:
            _extend_recorded_bookmarks(model, cursor.getText(), extend_bms, start_anchor, cursor)
        if note:
            report.style_skips.append(note)
        return report

    cursor = rng_text.createTextCursorByRange(rng.getStart())
    # Whole-paragraph block selections go through _replace_whole_paragraphs.
    plan = _block_range_replace_flags(model, rng, content)
    # Skip enumeration when content has no <table>.
    old_table_names = _range_table_names(rng) if "<table" in content.lower() else []
    if not plan.whole_paragraphs:
        rng.setString("")
    return _import_block_range_replace(
        model, ctx, rng, cursor, content, plan, old_table_names=old_table_names
    )


def insert_content_at_position(
    model: Any,
    ctx: Any,
    content: str,
    position: str,
    *,
    selection: Any | None = None,
) -> html_import_styles.WriteReport:
    """Insert formatted content at *position* (``'beginning'``, ``'end'``, or ``'selection'``).

    The whole insert runs as one undo step and is rolled back on failure, unless an outer
    undo group is open, which then owns the rollback; with undo locked it raises
    ``UNDO_UNAVAILABLE`` and inserts nothing.
    When ``position == 'selection'`` and the insert point is a collapsed caret (or a single
    selected as-character object, which counts as a caret just after it), inline
    content is inserted at the caret without splitting its paragraph, and block content
    is placed as new paragraphs after the caret's paragraph (or before it when at
    paragraph start), setting ``snapped_to_paragraph`` on the returned report if the
    caret was mid-paragraph. When recording, an insert at a caret in an empty paragraph
    or at ``'beginning'`` when the first paragraph is empty opens a fresh paragraph after
    the empty one so Reject restores its style and direct formatting; when not recording,
    block content at an empty paragraph replaces that paragraph instead of leaving an
    empty trailing line. When the selection is non-collapsed and *content* is inline
    (no block markup, no real newline), it replaces the selection in place, keeping the
    host paragraph and its style with Track Changes on or off. Pass *selection* to act
    on an explicit text range (such as a pinned Send-time selection) instead of reading
    the live view.

    Returns the WriteReport for this insert. ``style_skips`` gets the skip code only
    for ``'selection'`` when a ``data-lo-style`` attribute could not be applied due to a
    partial match.
    """
    replaced_range = None
    if position == "selection":
        rng, rng_text, _cursor = _resolve_selection_range(model, selection)
        if rng_text.compareRegionStarts(rng.getStart(), rng.getEnd()) != 0:
            replaced_range = without_trailing_break(rng)
    with (
        UndoStepOrRollback(model, _("WriterAgent: Insert result"), what="this insert"),
        image_placeholders.keep_placeholder_images(
            model, content, ctx=ctx, target_range=replaced_range,
        ) as swapped,
    ):
        prepared = html_import_styles.normalize_character_references(swapped)
        recording = record_changes.is_recording_changes(model)
        if position == "end":
            return _insert_at_end(model, ctx, prepared, recording=recording)
        if position == "beginning":
            return _insert_at_beginning(model, ctx, prepared, recording=recording)
        if position == "selection":
            return _insert_at_selection(model, ctx, prepared, selection, recording=recording)
        raise ToolExecutionError("Unknown position: %s" % position)


def _deletion_author(model: Any, doomed: Any, *, strict: bool) -> Any:
    """WriterAgent split-author coloring for deleting *doomed*; no-op when ``review_authors`` is omitted (LibrePy).

    *strict* is for a deletion followed by new content where *doomed* was; see
    ``review_authors.deletion_author``.
    """
    try:
        from .review_authors import deletion_author
    except ImportError:
        return contextlib.nullcontext()
    return deletion_author(model, doomed, strict=strict)


def _drop_absorb_paragraph_props(cursor: Any, *, reset_style: bool = True) -> bool:
    """Drop direct paragraph formatting, direct numbering, and (by default) paragraph style on *cursor*.

    In LibreOffice's HTML parser (``SwHTMLParser::CallParser`` and ``SetTextCollAttrs``
    in ``sw/source/filter/html/swhtml.cxx:570-596``, ``:4835-4856``), ``GetParaAttr``
    captures both direct paragraph attributes (``RES_PARATR_BEGIN`` through
    ``RES_PARATR_CONNECT_BORDER``, excluding ``RES_PARATR_NUMRULE``, plus ``RES_LR_SPACE``
    and ``RES_UL_SPACE``, ``sw/inc/hintids.hxx``) and style-borne attributes from the
    paragraph's follow style. Switching an empty absorb paragraph to ``Standard`` when
    *reset_style* is True prevents a custom starting style's size, slant, colour, or
    alignment from landing as direct formatting on following imported paragraphs. Direct
    borders (``RES_BOX``) and ``NumberingStyleName`` (``RES_PARATR_NUMRULE``) sit outside
    the stamped range and otherwise remain on the reused first paragraph. Callers reset
    character formatting separately because untracked whole-paragraph replaces must do that
    before deleting the old text so Undo restores it. Returns True when ``ParaStyleName``
    was switched to ``Standard``.
    """
    # Callers pass a collapsed absorb cursor, so checking DIRECT_VALUE on its single
    # paragraph covers the target without resetting default or version-optional properties.
    para = next(iter_elements(cursor.createEnumeration()), None)
    if para is not None:
        names = _supported_para_names(para, _ABSORB_PARA_PROPERTIES)
        if names:
            direct = [
                name for name, state in zip(names, para.getPropertyStates(names))
                if state.value == "DIRECT_VALUE"
            ]
            if direct:
                reset_properties_to_default(cursor, direct)
    else:
        reset_properties_to_default(cursor, _ABSORB_PARA_PROPERTIES)
    clear_direct_numbering(cursor)
    if reset_style and cursor.getPropertyValue("ParaStyleName") != "Standard":
        cursor.setPropertyValue("ParaStyleName", "Standard")
        return True
    return False


def replace_full_document(
    model: Any,
    ctx: Any,
    content: str,
    *,
    kept_images: tuple[str, list[Any]] | None = None,
    leading_table_names: Sequence[str] = (),
) -> html_import_styles.WriteReport:
    """Clear the document and insert *content*.

    Leading tables outside sections are out of reach of the body cursor
    (``SwXTextCursor::gotoStart`` steps past them), so ``_edit_full_document``
    deletes them first with ``delete_leading_tables``; tables inside a leading
    section go with the section.
    """
    with image_placeholders.keep_placeholder_images(
        model, content, ctx=ctx, full_document=True, pre_swapped=kept_images,
    ) as swapped:
        content = html_import_styles.normalize_character_references(swapped)

        text = model.getText()
        auto_list_rules = html_import_styles.collect_auto_list_rules(model, text, content)
        cursor = text.createTextCursor()
        recording = record_changes.is_recording_changes(model)
        cursor.gotoStart(False)
        # Keep the document's language only when every non-table body paragraph agrees
        # (monolingual docs); drop it for bilingual or mixed-language docs so the first
        # paragraph's language is not stamped onto later paragraphs.
        language = _uniform_body_language(text)
        # Leading tables outside sections are already deleted or struck (delete_leading_tables).
        # A table inside a section counts as the start: gotoStart would step past that section.
        first = next(
            (
                el for el in iter_elements(text.createEnumeration())
                if not supports_service(el, "com.sun.star.text.TextTable") or _sections_at(el)
            ),
            None,
        )
        leading = _sections_at(first)
        has_content = bool(content.strip())
        ends_with_table = has_content and _content_ends_with_table(content)
        cursor.gotoEnd(False)
        old_trailing_style = (
            uno_read(lambda: cursor.getPropertyValue("ParaStyleName"), None)
            if ends_with_table and not recording
            else None
        )
        trailing = _sections_at(cursor) if recording else []
        # Snapshot before the untracked leading/trailing paragraphs below so the element count matches the old body.
        whole_body = text.createTextCursor()
        whole_body.gotoEnd(True)
        hosts = _host_paragraphs(whole_body)
        extend_bms = _recorded_range_bookmarks(model, whole_body, full_text=text) if recording else []
        # The deletion has to start and end outside any section: a section is removed only when it is
        # enclosed whole, and SwRangeRedline::HasValidRange (sw/source/core/doc/docredln.cxx) rejects a
        # recorded deletion whose ends lie in different sections, so nothing or only part is struck.
        # Only a recorded deletion needs the trailing paragraph because an untracked delete joins
        # across section boundaries (SwContentNode::CanJoinNext, node.cxx). Untracked, because
        # LibreOffice cannot track a paragraph next to a section boundary; Reject keeps these
        # paragraphs. Created inline: a held SwXParagraph breaks later enumeration
        # (SwXParagraph::attachToText).
        with record_changes.record_changes(model, False):
            if leading and first is not None:
                page_style = first.getPropertyValue("PageDescName")
                page_number = first.getPropertyValue("PageNumberOffset")
                text.insertTextContentBefore(model.createInstance("com.sun.star.text.Paragraph"), leading[-1])
                if page_style:
                    cursor.gotoStart(False)
                    cursor.setPropertyValue("PageDescName", page_style)
                    cursor.setPropertyValue("PageNumberOffset", page_number)
            if trailing:
                text.insertTextContentAfter(model.createInstance("com.sun.star.text.Paragraph"), trailing[-1])
        cursor.gotoStart(False)
        # Capture before _drop_absorb_paragraph_props resets paragraph 1 to Standard;
        # NumberingStyleName is read separately because _numbering_format omits non-direct style names.
        heading_num_style = str(cursor.getPropertyValue("NumberingStyleName") or "")
        heading_num_fmt = _numbering_format(cursor)
        one_paragraph = not text.createTextCursorByRange(cursor).gotoNextParagraph(False)
        cursor.gotoEnd(True)
        # When the body is empty (either blank or only struck leading tables), an insert ending at
        # offset 0 of the empty node makes sw_GetJoinFlags keep the first imported node on Reject;
        # place it in a fresh paragraph after the empty one (leaving one leading empty paragraph on Accept).
        if recording and one_paragraph and cursor.getString() == "":
            return _insert_into_empty_paragraph(model, ctx, cursor, content, apply_styles=True, recording=True)
        # A reset on an emptied paragraph cannot be undone exactly (SwUndoResetAttr::UndoImpl,
        # sw/source/core/undo/unattr.cxx, calls DontExpandFormat, which turns paragraph attributes
        # into text attributes via FormatToTextAttr), so Undo would bring a lone paragraph back
        # without its font, size and language. Undo restores several paragraphs with their own
        # formatting, and resetting a long document first doubles the delete time.
        reset_first = one_paragraph and not recording
        if reset_first:
            reset_direct_char_formatting(cursor, language)
        saved_bookmarks = _bookmarks_in_range(cursor)
        # Skip enumeration when content has no <table>.
        old_table_names = (
            [*leading_table_names, *_range_table_names(text)]
            if "<table" in content.lower()
            else []
        )
        replaced_bm_names = frozenset() if recording else frozenset(b.name for b in saved_bookmarks)
        struck_bm_names = _struck_bookmark_names(saved_bookmarks, extend_bms) if recording else frozenset()
        with _deletion_author(model, cursor, strict=True):  # author the deletion distinctly (split by-author coloring)
            cursor.setString("")
        if not recording and replaced_bm_names:
            _dispose_bookmarks(model, replaced_bm_names)
        cursor.gotoStart(False)
        struck_first: Any = None
        if recording:
            # In review mode the deleted text stays in place, and an import at
            # its start takes the character formatting of the first old
            # paragraph as direct formatting -- a document opening with an 18pt
            # bold heading comes back 18pt bold throughout (reproduced live;
            # the data-lo-style pass then keeps it as a "hand-set" override).
            # Import into a fresh empty paragraph opened before the deleted
            # text, then drop that paragraph if it is left over empty
            # (`_drop_leftover_paragraph`).
            text.insertControlCharacter(cursor, PARAGRAPH_BREAK, False)
            cursor.goLeft(1, False)
            if extend_bms:
                struck_first = text.createTextCursorByRange(cursor.getStart())
                struck_first.gotoNextParagraph(False)
        # Untracked: the fresh paragraph is new, so a recorded reset would add a FORMAT redline; the
        # struck text below keeps its direct props for Reject. Character formatting and style
        # attributes left on the paragraph would become direct formatting on every imported paragraph.
        with record_changes.record_changes(model, False):
            style_changed = _drop_absorb_paragraph_props(cursor, reset_style=has_content)
            if not reset_first or style_changed:
                reset_direct_char_formatting(cursor, language)
        anchor = _insert_start_anchor(text, cursor)
        report = _import_and_drop_leftover(
            model,
            ctx,
            cursor,
            content,
            replaced_bookmarks=replaced_bm_names,
            struck_bookmarks=struck_bm_names,
            auto_list_rules=auto_list_rules,
            old_table_names=old_table_names,
        )
        # _drop_absorb_paragraph_props already cleared the target, so nothing was stamped.
        new_elems: list[Any] | None = None
        if any(hosts):
            new_elems = _elements_in_span(text, anchor, cursor)
            _restore_host_para_props(
                model,
                new_elems,
                hosts,
                content,
                stamped={},
                host_reused=False,
            )
        if not recording:
            _raise_if_direct_breaks_lost(
                hosts,
                (lambda: _elements_in_span(text, anchor, cursor)) if new_elems is None else new_elems,
                full_document=True,
            )
        if recording and extend_bms and report.added_content:
            _extend_recorded_bookmarks(
                model, text, extend_bms, anchor, cursor, block=True, before_struck=struck_first
            )
        _restore_trailing_table_para_style(text, old_trailing_style)
        _restore_style_numbering_restart(model, text, heading_num_style, heading_num_fmt)
        return report


def replace_single_range_with_content(
    model: Any,
    text_range: Any,
    content: str,
    ctx: Any,
    *,
    break_error_code: str = "OBJECT_IN_REPLACE_RANGE",
) -> html_import_styles.WriteReport:
    """Replace the given text range with rendered *content* (HTML path).

    Returns the WriteReport for this replacement.
    """
    with image_placeholders.keep_placeholder_images(
        model, content, ctx=ctx, target_range=text_range,
    ) as swapped:
        prepared = html_import_styles.normalize_character_references(swapped)
        text_obj = text_range.getText()

        # Detect a table-cell target up front (the cursor's TextTable property is set inside a cell).
        # Block/rich HTML import into a cell's nested XText can raise an empty RuntimeException; this
        # flag turns that opaque failure into a clear, actionable message below.
        in_table_cell = uno_read(lambda: text_obj.createTextCursorByRange(text_range.getStart()).getPropertyValue("TextTable") is not None, False)

        # Preserve the target paragraph style for INLINE replacements. The StarWriter
        # HTML import resets the paragraph to a default body style, silently demoting
        # headings (e.g. "Heading 3" -> "Text body"). Inline content (including inline
        # math unless content_is_block is True — one token import would wrap it in <p>
        # and split the host paragraph) is inserted without jumping to the document end
        # so we can reapply the original paragraph style across the inserted range.
        inline_preserve = not (
            content_has_block_markup(prepared)
            or (html_fragment_contains_mixed_math(prepared) and content_is_block(prepared))
        )
        saved_style = None
        if inline_preserve:
            saved_style = uno_read(lambda: text_obj.createTextCursorByRange(text_range.getStart()).getPropertyValue("ParaStyleName"), None)

        cursor = text_obj.createTextCursorByRange(text_range)

        # setString on a host cell wipes nested TextTables — same refuse as table_set_cell.
        raise_if_range_hosts_nested_table(text_range)

        if saved_style is not None:
            # Imported at call time: styles.py is WriterAgent-only (not in scripts/librepy_bundle_paths.py) and imports this module back through edit_review.
            from .styles import apply_paragraph_style_preserving_direct_char
            recording = record_changes.is_recording_changes(model)
            saved_bms = _bookmarks_in_range(text_range)
            extend_bms = _recorded_range_bookmarks(model, text_range) if recording else []
            replaced_bm_names = frozenset() if recording else frozenset(b.name for b in saved_bms)
            struck_bm_names = _struck_bookmark_names(saved_bms, extend_bms) if recording else frozenset()
            deleted_keep = (
                _uniform_direct_char_props(cursor)
                if not recording and _range_covers_whole_paragraphs(cursor)
                else None
            )
            with _deletion_author(model, cursor, strict=True):  # author the deletion distinctly (split by-author coloring)
                cursor.setString("")
            prepped = _prep_inline_html(
                prepared,
                model,
                replaced_bookmarks=replaced_bm_names,
                struck_bookmarks=struck_bm_names,
            )
            # Only dispose surviving bookmarks that the replacement HTML actually recreates, so a
            # point bookmark at a mid-paragraph range end (kept by MarkManager::isDeleteMark,
            # sw/source/core/doc/docbm.cxx:994-995) survives when the new HTML omits its anchor.
            if not recording and replaced_bm_names:
                to_dispose = replaced_bm_names & prepped.bookmarks.claimed
                if to_dispose:
                    _dispose_bookmarks(model, to_dispose)
            # While recording, the cursor still spans the struck text, and InsertFile
            # (SwUnoCursorHelper::InsertFile, sw/source/core/unocore/unocrsrhelper.cxx) runs
            # DeleteAndJoin on a selection before it reads the file. That second recorded deletion
            # over a struck paragraph mark makes one Undo drop the next list item out of its list.
            cursor.collapseToEnd()
            anchor = text_obj.createTextCursorByRange(cursor.getStart())
            # Insert the inline fragment RAW (do not route through ensure_html_linebreaks:
            # it does not recognise <span> as HTML and would wrap it in <p>, creating an
            # extra body paragraph). _insert_raw_inline_html leaves cursor after the import,
            # so anchor (parked at the insert point) can end up after it too; [anchor, cursor]
            # still lies in the host paragraph, and apply_paragraph_style_preserving_direct_char
            # expands to whole paragraphs.
            start_anchor = _insert_start_anchor(text_obj, cursor)
            with _IsolateInlineImportCursor(model, text_obj, cursor, deleted_keep=deleted_keep):
                _insert_raw_inline_html(model, text_obj, cursor, prepped.html)
            # normalize_character_references already decoded &nbsp;/&#160; to \xa0 upstream.
            unplaced_bms = _finish_html_import(
                model,
                text_obj,
                prepped.ruby_spans,
                prepped.nonce,
                end=cursor,
                after_anchor=start_anchor,
                marked_empty=prepped.held_breaks,
                marked_tabs=prepped.marked_tabs,
                marked_astral=prepped.marked_astral,
                bookmark_ranges=prepped.bookmarks.ranges,
                normalize_nbsp="\xa0" in prepped.html,
            )
            # Re-apply the saved paragraph style (the HTML import can demote Heading -> body).
            # Skip it while Track Changes is recording: setString("") above leaves the old text in
            # place as a tracked DELETE, and re-applying a paragraph style across [anchor, cursor]
            # spans that struck text, converting its DELETE redline into a FORMAT redline -- so
            # accepting the change would keep BOTH the old and new text. The inline import does not
            # demote the style here, so skipping the restore keeps a clean Delete + Insert pair.
            if not recording:
                def restore_style() -> None:
                    restore = text_obj.createTextCursorByRange(anchor.getStart())
                    restore.gotoRange(cursor.getEnd(), True)
                    apply_paragraph_style_preserving_direct_char(model, restore, saved_style)

                best_effort(restore_style, "replace_single_range_with_content: could not restore ParaStyleName")
            # Run after restore_style so a style write cannot reset a centred display-math paragraph.
            math_entries = _place_formulas(model, ctx, text_obj, prepped.formulas, prepped.nonce)
            if extend_bms:
                # The inline import lands after the struck text, outside a bookmark that ends there.
                _extend_recorded_bookmarks(model, text_obj, extend_bms, start_anchor, cursor)
            # Inline content has no blocks, so data-lo-para exists only on stripped inline tags.
            skipped = html_import_styles.extract_block_lo_styles(prepared).skipped_para
            return html_import_styles.WriteReport(
                unapplied_para=html_import_styles.declared_para_names(skipped),
                math=math_entries,
                duplicate_bookmarks=prepped.bookmarks.dropped_duplicates,
                unplaced_bookmarks=unplaced_bms,
            )

        # Shared by search and selection block replaces via _import_block_range_replace:
        # whole-paragraph ranges apply all data-lo-* attributes whether recording or not; partial
        # multi-paragraph ranges mask partial edge blocks and apply data-lo-* on inner whole blocks
        # (and, when not recording, rejoin the tail onto the last imported block with end_fmt).
        if inline_preserve:
            # Reached only if ParaStyleName could not be read; carry hosts so this fallback
            # behaves like a normal partial plan for both host-property restore and break checks.
            plan = _BlockReplacePlan(False, False, None, hosts=_host_paragraphs(text_range))
        else:
            plan = _block_range_replace_flags(model, text_range, prepared)
        if not plan.whole_paragraphs:
            with _deletion_author(model, cursor, strict=True):  # author the deletion distinctly (split by-author coloring)
                cursor.setString("")
            # Same as the inline path above, plus _insert_start_anchor must anchor past
            # the struck text so data-lo-style lands on the imported paragraphs.
            cursor.collapseToEnd()
        try:
            return _import_block_range_replace(
                model,
                ctx,
                text_range,
                cursor,
                prepared,
                plan,
                break_error_code=break_error_code,
            )
        except Exception as e:
            reraise_if_disposed(e)
            if isinstance(e, ToolExecutionError) and e.code in (
                "MARKUP_IN_CONTROL",
                "OBJECT_IN_REPLACE_RANGE",
                "OBJECT_IN_ANCHOR_RANGE",
            ):
                raise
            # Block/rich HTML into a table cell can raise an empty RuntimeException from the StarWriter
            # HTML import (nested-XText cursor mapping). Surface a clear, actionable message instead of
            # the opaque error; the atomic wrapper rolls back the partial edit either way.
            if in_table_cell and content_has_block_markup(prepared):
                raise ToolExecutionError(
                    "Rich/block HTML can't be inserted inside a table cell yet (the LibreOffice HTML "
                    "import mishandles nested cell text). Use plain text or inline tags only inside "
                    "table cells, or place block/rich content outside the table.",
                    code="TABLE_BLOCK_IN_CELL",
                ) from e
            raise


def _clear_region(
    model: Any, text_obj: Any, *, reset_style: bool = True
) -> tuple[Any, Any, str | None]:
    """Clear *text_obj* and return ``(import_cursor, leftover_cursor, old_style)``.

    When *text_obj* starts or ends with a table, a text cursor cannot span it, so
    ``SwXText::setString`` (``sw/source/core/unocore/unotext.cxx``) is used. It
    appends empty helper paragraphs at the very start and very end of the text
    whenever it holds any table or section, so a leading helper exists even when
    only the last element is a table. While recording, that leading helper is
    merged forward (never ``dispose()``d, because a later Undo aborts LibreOffice)
    and an empty fresh paragraph is opened for the import. Both untracked and
    recorded paths clear direct paragraph properties, direct character formatting,
    and (when *reset_style* is True) switch the absorb paragraph to ``Standard``
    via ``_drop_absorb_paragraph_props`` so leftover formatting from the old last
    paragraph or a custom style does not stamp imported blocks. *old_style* is the
    surviving paragraph's style before clearing when untracked, so a table-ending
    write can restore it on the mandatory trailing empty paragraph.
    """
    elements = list(iter_elements(text_obj.createEnumeration()))
    tables = [supports_service(el, "com.sun.star.text.TextTable") for el in elements]
    table_edge = bool(tables and (tables[0] or tables[-1]))
    recording = record_changes.is_recording_changes(model)
    one_paragraph = len(elements) == 1 and not tables[0]
    old_style: str | None = None
    if not recording:
        # Explicit table removal keeps the remaining paragraph's style, whereas
        # SwXText::setString alone resets it to Standard.
        for el, is_table in zip(elements, tables):
            if is_table:
                text_obj.removeTextContent(el)
        if one_paragraph:
            # Reset before setString("") so Undo restores the lone paragraph's character formatting.
            whole = text_obj.createTextCursor()
            whole.gotoStart(False)
            whole.gotoEnd(True)
            reset_direct_char_formatting(whole, {})
    if not recording or table_edge:
        text_obj.setString("")
    else:
        # Cursor clear avoids SwXText::setString's helper paragraphs when text_obj both
        # starts and ends with a paragraph, so Reject All restores the structure without extras.
        doomed = text_obj.createTextCursor()
        doomed.gotoStart(False)
        doomed.gotoEnd(True)
        doomed.setString("")
    # Create after clearing: createTextCursor() on a table-only region raises "no text available".
    cursor = text_obj.createTextCursor()
    cursor.gotoStart(False)
    if not recording:
        old_style = uno_read(lambda: cursor.getPropertyValue("ParaStyleName"), None)
        _drop_absorb_paragraph_props(cursor, reset_style=reset_style)
        if not one_paragraph:
            reset_direct_char_formatting(cursor, {})
        return cursor, None, old_style
    if table_edge:
        with record_changes.record_changes(model, False):
            _merge_empty_paragraph_forward(cursor)
        cursor.gotoStart(False)
    text_obj.insertControlCharacter(cursor, PARAGRAPH_BREAK, False)
    cursor.goLeft(1, False)
    with record_changes.record_changes(model, False):
        _drop_absorb_paragraph_props(cursor, reset_style=reset_style)
        reset_direct_char_formatting(cursor, {})
    return cursor, text_obj.createTextCursorByRange(cursor.getStart()), None


def _merge_empty_paragraph_forward(cursor: Any) -> None:
    """Merge an empty paragraph at *cursor* into the following paragraph.

    Joining two empty paragraphs keeps the first one's style (``sw_GetJoinFlags``
    in ``sw/source/core/doc/docedt.cxx``), so copy the next paragraph's style first.
    """
    para = cursor.getText().createTextCursorByRange(cursor)
    para.gotoEndOfParagraph(True)
    if para.getString():
        return
    if cursor.goRight(1, True) and cursor.getString() in _PARAGRAPH_BREAKS:
        following = cursor.getText().createTextCursorByRange(cursor.getEnd())
        para.setPropertyValue("ParaStyleName", following.getPropertyValue("ParaStyleName"))
        cursor.setString("")


def replace_xtext_with_html(
    text_obj: Any, html: str, *, model: Any
) -> html_import_styles.WriteReport:
    """Clear *text_obj* and import *html* via the shared StarWriter path.

    Field spans from ``document_to_content`` / ``xtext_to_content`` are
    restored as live fields after import. *model* is the owning document
    (needed to create fields, enter the undo context, and find placeholders).

    data-lo-style and data-lo-para are stripped before the import and applied
    afterwards, the same way as a ``full_document`` write.
    Returns the WriteReport for this import.

    The clear and import are protected by a document undo context: any
    failure rolls back to the previous state, preserving graphics and fields.
    """
    nonce = uuid.uuid4().hex[:8]
    recording = record_changes.is_recording_changes(model)
    saved_bms = _bookmarks_in_range(text_obj)
    extend_bms = _recorded_range_bookmarks(model, text_obj, full_text=text_obj) if recording else []
    replaced_bm_names = frozenset() if recording else frozenset(b.name for b in saved_bms)
    struck_bm_names = _struck_bookmark_names(saved_bms, extend_bms) if recording else frozenset()
    html, region_images = image_placeholders.capture_region_images(model, text_obj, html)
    html = html_import_styles.normalize_character_references(html)
    html = html_import_styles.expand_prose_escapes(html)
    html, ruby_spans = html_ruby.ruby_placeholders(html, nonce)
    rewritten = field_restore.rewrite_exported_field_spans(html, nonce=nonce)
    rewritten, marked_empty = html_import_styles.mark_empty_paragraphs(rewritten, nonce)
    extracted = html_import_styles.extract_block_lo_styles(rewritten)
    auto_list_rules = html_import_styles.collect_auto_list_rules(
        model, text_obj, html, extracted=extracted
    )
    clean, held_breaks = html_import_styles.hold_line_breaks(extracted.html, nonce)
    clean, marked_tabs = html_import_styles.mark_inline_tabs(clean, nonce)
    clean, marked_astral = html_import_styles.mark_astral_control_chars(clean, nonce)
    prepared_bm = html_import_styles.prepare_bookmarks_for_import(
        clean,
        nonce,
        is_existing_bookmark=_existing_bookmark_checker(model, replaced_bm_names),
        struck_bookmarks=struck_bm_names,
    )
    clean = prepared_bm.html
    prepared = ensure_html_linebreaks(clean)
    # data-lo-para on inline tags and on blocks inside tables is stripped, never applied.
    report = html_import_styles.WriteReport(
        unapplied_para=html_import_styles.declared_para_names(extracted.skipped_para),
        style_tokens=list(dict.fromkeys(r.style for r in extracted.records if r.style)),
        list_style_tokens=list(dict.fromkeys(r.list_style for r in extracted.records if r.list_style)),
        duplicate_bookmarks=prepared_bm.dropped_duplicates,
    )
    # Imported at call time: edit_review imports this module at its top, so a module-level
    # import is a cycle. LibrePy does not ship edit_review, and only page.py's header/footer
    # write reaches this function.
    from .edit_review import next_agent_edit_undo_title

    title = next_agent_edit_undo_title()

    def mutate() -> None:
        hosts = _host_paragraphs_from_elements(iter_elements(text_obj.createEnumeration()))
        cursor, leftover, old_style = _clear_region(model, text_obj, reset_style=bool(prepared.strip()))
        if not recording and replaced_bm_names:
            _dispose_bookmarks(model, replaced_bm_names)
        has_table = "<table" in prepared.lower()
        tables_before = _table_count(model) if has_table else None
        stamp_source, stamped = _capture_absorb_style_stamp(model, cursor)
        insert_html_fragment_at_cursor(
            cursor, prepared, wrap=False,
        )
        if tables_before is not None:
            tables_after = _table_count(model)
            raise_if_no_table_added(
                tables_after - tables_before if tables_after is not None else None
            )
        if has_table:
            with record_changes.record_changes(model, False):
                _drop_empty_paragraph_before_table(text_obj, text_obj.getStart())
        if stamped:
            _clear_stamped_style_attrs(model, text_obj, text_obj.getStart(), leftover, stamp_source, stamped)
        if extracted.has_block_attrs():
            # While recording, *leftover* bounds the walk before the struck old paragraphs so
            # untracked styling cannot overrun onto them if StarWriter emits fewer blocks than slots.
            report.unapplied_para.extend(html_import_styles.apply_block_lo_styles(
                model,
                text_obj,
                text_obj.getStart(),
                extracted.records,
                end=leftover,
                auto_list_rules=auto_list_rules,
                misses_out=report.style_misses,
            ))
        # normalize_character_references already decoded &nbsp;/&#160; to \xa0 upstream.
        report.unplaced_bookmarks.extend(_finish_html_import(
            model,
            text_obj,
            ruby_spans,
            nonce,
            end=leftover,
            marked_empty=marked_empty or held_breaks,
            marked_tabs=marked_tabs,
            marked_astral=marked_astral,
            bookmark_ranges=prepared_bm.ranges,
            normalize_nbsp="\xa0" in prepared,
        ))
        if leftover is not None:
            struck_first: Any = None
            if extend_bms and prepared.strip():
                struck_first = text_obj.createTextCursorByRange(leftover.getStart())
                if not struck_first.gotoNextParagraph(False):
                    struck_first = None
            if any(hosts) and prepared.strip():
                # Bound the restore before *leftover* (and before _drop_leftover_paragraph merges
                # forward after a trailing table) so struck old paragraphs are never included.
                _restore_host_para_props(
                    model,
                    _elements_before_leftover(text_obj, leftover),
                    hosts,
                    rewritten,
                    stamped={},
                    host_reused=False,
                )
            # merge_forward_after_table=True is right even without a table: empty content
            # merges the fresh paragraph into the struck text.
            with record_changes.record_changes(model, False):
                _drop_leftover_paragraph(leftover, merge_forward_after_table=True)
            if extend_bms and prepared.strip():
                _extend_recorded_bookmarks(
                    model, text_obj, extend_bms, None, leftover, block=True, before_struck=struck_first
                )

        # Issue #1424: HTML import can leave a trailing empty paragraph.
        # If there is more than one paragraph and the last one is entirely empty, remove it.
        try:
            enum = text_obj.createEnumeration()
            prev: Any = None
            last: Any = None
            count = 0
            for elem in iter_elements(enum):
                prev = last
                last = elem
                count += 1
            # A Writer text must not end with a table; keep the trailing paragraph when prev is one.
            if count > 1 and last is not None and not supports_service(prev, "com.sun.star.text.TextTable"):
                if not last.getString():
                    if not paragraph_has_non_text_portion(last):
                        # To actually remove the trailing break, select from the end of the previous paragraph
                        # to the end of the document, and set String to empty.
                        c = text_obj.createTextCursorByRange(prev)
                        c.gotoEndOfParagraph(False)
                        c.gotoRange(last.getEnd(), True)
                        c.setString("")
            elif old_style:
                _restore_trailing_table_para_style(text_obj, old_style)
        except Exception as e:
            reraise_if_disposed(e)
            log.debug("Failed to inspect trailing paragraph: %s", e)
        if leftover is None and any(hosts) and prepared.strip():
            # Run after trailing-empty-paragraph cleanup so element counts match hosts.
            _restore_host_para_props(
                model,
                iter_elements(text_obj.createEnumeration()),
                hosts,
                rewritten,
                stamped={},
                host_reused=False,
            )
        # Restore last, after trailing-paragraph cleanup: the inline copy's Frame portion
        # is what keeps a logo-only last paragraph from being removed above.
        image_placeholders.restore_region_images(model, region_images)

    with UndoStepOrRollback(model, title, what="this header or footer rewrite"):
        mutate()
    return report


def content_has_markup(content: str | None) -> bool:
    """Return ``True`` if *content* appears to contain HTML or math markup."""
    if not content:
        return False

    if text_has_real_html_tag(content):
        return True
    return "$$" in content or r"\(" in content or r"\[" in content or "<math" in content.lower()


def content_needs_html_import(content: str | None) -> bool:
    """Return ``True`` if *content* needs the StarWriter HTML import path.

    Unlike :func:`content_has_markup`, this includes complete guarded single-dollar
    TeX math ($...$), which must take the import path to become an embedded Math
    object while plain-text guards (such as TOC entries) still accept it.
    """
    return content_has_markup(content) or (content is not None and html_fragment_contains_tex_math(content))


def plain_text_if_markup(text: str) -> str:
    """Return plain search text if text contains markup, else text unchanged.

    Exported ``[ANNOTATION: ...]`` spans are removed first, so text whose only markup was an
    annotation keeps its newlines and edge spaces instead of going through HTML whitespace rules.
    """
    text = _strip_export_annotations(text)
    if content_has_markup(text):
        return html_to_plain_text(text)
    return text


def content_has_block_markup(content: str | None) -> bool:
    """Return ``True`` if *content* contains block-level HTML (paragraph-defining)."""
    if not content:
        return False
    return bool(html_import_styles.BLOCK_MARKUP_RE.search(content))


def content_is_block(content: str | None) -> bool:
    """Return ``True`` if *content* should be placed as separate paragraphs.

    Content is block-level when it contains block HTML tags or a real newline in
    prose (newlines inside TeX math do not count, while literal ``\\n`` in math
    prose does because it becomes a paragraph). Only real newlines make plain
    content without math a block.
    """
    if not content:
        return False
    prose, formulas = math_placeholders(content, "")
    return content_has_block_markup(content) or "\n" in (
        html_import_styles.expand_escapes(prose) if formulas else content
    )


def _text_runs(target_range: Any, *, beside_objects: bool = False) -> list[Any]:
    """Non-empty text portions in *target_range*, or [] when it holds anything but text.

    A break between paragraphs is in no run, so a range over several paragraphs adds up to
    less than its string. ``Redline`` boundary portions are skipped so recorded replaces
    across another author's change still keep formatting. *beside_objects* also skips
    ``Frame`` portions (anchored pictures, frames and shapes). A range enumeration is
    clipped to the range (``SwXTextCursor::createEnumeration``,
    ``sw/source/core/unocore/unoobj.cxx``), so text outside it is never a run.
    """
    runs: list[Any] = []
    try:
        for para in iter_elements(target_range.createEnumeration()):
            for portion in iter_elements(para.createEnumeration()):
                kind = portion.getPropertyValue("TextPortionType")
                if kind == "Redline":
                    continue
                if beside_objects and kind == "Frame":
                    continue
                if kind not in ("Text", "SoftPageBreak"):
                    return []
                if portion.getString():
                    runs.append(portion)
    except Exception as exc:
        reraise_if_disposed(exc)
        return []
    return runs


_ADVANCE_FAILED_MSG = "Could not replace that text in place (the selection did not advance)."


def _advance(cur: Any, n: int, expand: bool = False) -> None:
    if not go_right(cur, n, expand):
        raise ToolExecutionError(_ADVANCE_FAILED_MSG)


def _link_run_start(text: Any, added: Any, url: str) -> Any:
    """Return the start of the contiguous *url* run ending at *added*, or ``added.getStart()``."""
    anchor = added.getStart()
    cur = text.createTextCursorByRange(anchor)
    cur.gotoStartOfParagraph(False)
    cur.gotoEndOfParagraph(True)
    para = cur.createEnumeration().nextElement()
    link_start = None
    portions = para.createEnumeration()
    while enum_has_more(portions):
        portion = portions.nextElement()
        if text.compareRegionStarts(portion.getStart(), anchor) <= 0:
            break
        if portion.getPropertyValue("TextPortionType") != "Text":
            link_start = None
            continue
        if not portion.getString():
            continue
        if (portion.getPropertyValue("HyperLinkURL") or "") == url:
            if link_start is None:
                link_start = portion.getStart()
        else:
            link_start = None
    return link_start if link_start is not None else anchor


def _keep_link(text: Any, added: Any, url: str, props: dict[str, Any]) -> None:
    """Restore *url* on *added* if insertion dropped it.

    Text inserted at a link's end takes no link (``SwTextNode::Update``,
    ``sw/source/core/txtnode/ndtxt.cxx``, the ``*pEnd == nChangePos`` branch skips
    ``DontExpand`` hints). Writing from the start of the existing link run replaces the
    hint instead of splitting it ("may replace existing RES_TXTATR_INETFMT at overlap",
    ``sw/source/core/txtnode/thints.cxx``).
    """
    if (added.getPropertyValue("HyperLinkURL") or "") == url:
        return
    if not url:
        hyperlink_fixup.write_link(added, "", {})
        return
    target = text.createTextCursorByRange(_link_run_start(text, added, url))
    target.gotoRange(added.getEnd(), True)
    hyperlink_fixup.write_link(target, url, props)


def _replace_run_text(text: Any, main_cursor: Any, old: str, new: str, *, inside_run: bool) -> None:
    """Replace *old* with *new* inside one run of equal formatting.

    *inside_run* means *main_cursor* is past that run's first character. New text goes in
    before the old text is deleted, at a point with run characters on both sides, so it
    takes all the run's formatting (``SwTextNode::InsertText`` in
    ``sw/source/core/txtnode/ndtxt.cxx`` extends attributes that end at the insert point
    unless DontExpand, and attributes that start there only at paragraph start). A lone
    break is replaced in one step, because the point after it may be the next paragraph.
    Text inserted at a link's end takes no link (``SwTextNode::Update``, ``ndtxt.cxx``,
    the ``*pEnd == nChangePos`` branch skips ``DontExpand`` hints), so ``_keep_link``
    writes the URL back over the link run.
    """
    doomed = text.createTextCursorByRange(main_cursor)
    _advance(doomed, len(old), True)  # fails before anything is written
    if not new or old == "\n":
        doomed.setString(new)
        main_cursor.gotoRange(doomed.getEnd(), False)
        return
    url = doomed.getPropertyValue("HyperLinkURL") or ""
    props = hyperlink_fixup.read_link_props(doomed) if url else {}
    added = text.createTextCursorByRange(main_cursor)
    kept_first = 0 if inside_run else 1
    if kept_first:
        _advance(added, 1)
    text.insertString(added, new, True)  # absorb: added now spans the new text
    _keep_link(text, added, url, props)
    tail = text.createTextCursorByRange(added.getEnd())
    if len(old) > kept_first:
        _advance(tail, len(old) - kept_first, True)
        tail.setString("")
    if kept_first:
        head = text.createTextCursorByRange(main_cursor)
        head.gotoRange(added.getStart(), True)
        head.setString("")
    main_cursor.gotoRange(tail.getEnd(), False)


_HARMLESS_MARKER_PORTIONS = frozenset(("SoftPageBreak", "Bookmark", "Redline"))
_TEXT_HIDING_PORTIONS = frozenset(("ContentControl", "InContentMetadata"))


def _object_in_replace_error(label: str) -> ToolExecutionError:
    return ToolExecutionError(
        f"Cannot replace text across a {label} in place without deleting or corrupting it; "
        "narrow the edit so it stays on one side of that object, or use the dedicated tool.",
        code="OBJECT_IN_REPLACE_RANGE",
    )


class _TextSegment(NamedTuple):
    runs: list[Any]
    offsets: list[tuple[int, int]]
    start: int
    end: int


class _ObjectBarrier(NamedTuple):
    kind: str
    label: str
    portion: Any
    start: int
    end: int


class _BookmarkSpan(NamedTuple):
    label: str
    start: int
    end: int
    whole: bool = True  # False when one end lies outside this clipped paragraph


class _ParsedPara(NamedTuple):
    para: Any
    portions: list[Any]
    text: str
    segments: list[_TextSegment]
    barriers: list[_ObjectBarrier]
    has_bookmarks: bool = False
    point_bookmark_offsets: frozenset[int] = frozenset()
    range_bookmark_ends: frozenset[int] = frozenset()
    bookmarks: tuple[_BookmarkSpan, ...] = ()
    ends_at_para_end: bool = False


class _SpanOp(NamedTuple):
    segment: _TextSegment | None
    anchor: Any | None
    i1: int
    i2: int
    new_sub: str


class _ParaPlan(NamedTuple):
    parsed: _ParsedPara
    ops: list[_SpanOp]


def _parse_paragraph(
    para: Any, portions: list[Any], *, ends_at_para_end: bool = False
) -> _ParsedPara:
    """Partition *portions* of one clipped paragraph into editable Text segments and object barriers."""
    segments: list[_TextSegment] = []
    barriers: list[_ObjectBarrier] = []
    parts: list[str] = []
    offset = 0
    cur_runs: list[Any] = []
    cur_offsets: list[tuple[int, int]] = []
    cur_start = 0
    has_bookmarks = False
    point_bms: set[int] = set()
    range_bm_ends: set[int] = set()
    bookmarks: list[_BookmarkSpan] = []
    open_bms: dict[str, tuple[str, int]] = {}

    def _flush() -> None:
        nonlocal cur_runs, cur_offsets
        if cur_runs:
            segments.append(_TextSegment(cur_runs, cur_offsets, cur_start, offset))
            cur_runs = []
            cur_offsets = []

    for portion in portions:
        kind = str(portion.getPropertyValue("TextPortionType") or "")
        ptext = _normalize(portion.getString())
        if kind == "Text":
            if ptext:
                if not cur_runs:
                    cur_start = offset
                cur_runs.append(portion)
                cur_offsets.append((offset, offset + len(ptext)))
                parts.append(ptext)
                offset += len(ptext)
        elif kind in _HARMLESS_MARKER_PORTIONS:
            # Zero-length marks (0 chars in getString(), 0 cursor steps in goRight)
            # leave adjacent Text portions in one contiguous editable segment.
            if kind == "Bookmark":
                has_bookmarks = True
                is_collapsed = bool(uno_read(lambda: portion.getPropertyValue("IsCollapsed"), False))
                is_start = bool(uno_read(lambda: portion.getPropertyValue("IsStart"), True))
                if is_collapsed:
                    point_bms.add(offset)
                elif not is_start:
                    range_bm_ends.add(offset)
                classified = _classify_portion(portion, kind, single_paragraph=True)
                if classified:
                    bm_obj = classified[0]
                    if is_collapsed:
                        bookmarks.append(_BookmarkSpan(bm_obj.label, offset, offset))
                    elif is_start:
                        open_bms[bm_obj.name] = (bm_obj.label, offset)
                    else:
                        if bm_obj.name in open_bms:
                            label, start_off = open_bms.pop(bm_obj.name)
                            bookmarks.append(_BookmarkSpan(label, start_off, offset))
                        else:
                            bookmarks.append(_BookmarkSpan(bm_obj.label, offset, offset, whole=False))
            continue
        else:
            _flush()
            # SwFormatLineBreak (TextPortionType == "LineBreak") reports "" from
            # SwXTextPortion::getString() while SwASC_AttrIter::OutAttr
            # (sw/source/filter/ascii/ascatr.cxx:151) emits "\n" in range.getString().
            if kind == "LineBreak" and not ptext:
                ptext = "\n"
            if kind == "LineBreak":
                label = "line break (LineBreak)"
            else:
                classified = _classify_portion(portion, kind, single_paragraph=True)
                label = classified[0].label if classified else kind
            barriers.append(_ObjectBarrier(kind, label, portion, offset, offset + len(ptext)))
            if ptext:
                parts.append(ptext)
                offset += len(ptext)
    for label, start_off in open_bms.values():
        bookmarks.append(_BookmarkSpan(label, start_off, offset, whole=False))
    _flush()
    return _ParsedPara(
        para,
        portions,
        "".join(parts),
        segments,
        barriers,
        has_bookmarks,
        frozenset(point_bms),
        frozenset(range_bm_ends),
        tuple(bookmarks),
        ends_at_para_end,
    )


def _check_bookmark_edit_hazard(parsed: _ParsedPara, i1: int, i2: int, new_sub: str) -> None:
    """Refuse a plain-text edit span that deletes or strictly crosses over a bookmark.

    Point bookmarks follow Writer's half-open deletion rule (``isDeleteMark``,
    ``lcl_GreaterThan`` / ``lcl_Lower`` in ``sw/source/core/doc/docbm.cxx:61-83, 994-995``):
    ``i1 <= bm.start < i2`` deletes the mark, while ``bm.start == i2`` survives unless ``i2``
    is the paragraph end (``parsed.ends_at_para_end`` and ``i2 == len(parsed.text)``). A mark
    at offset ``b`` survives a non-empty replacement only when the run starting at ``b`` still
    gets replacement text (``b - i1 < len(new_sub)``).
    """
    end_is_para_end = parsed.ends_at_para_end and i2 == len(parsed.text)
    for bm in parsed.bookmarks:
        # Partial spans have their other end outside this clip: port enumeration includes marks at
        # both clip edges (unoportenum.cxx:599-607), so an in-clip edit only shrinks the bookmark.
        if not bm.whole:
            continue
        if bm.start == bm.end:
            if i1 < i2 and (
                (i1 <= bm.start < i2 and bm.start - i1 >= len(new_sub))
                or (not new_sub and end_is_para_end and bm.start == i2)
            ):
                raise _object_in_replace_error(bm.label)
        else:
            if not new_sub and i1 <= bm.start and bm.end <= i2:
                raise _object_in_replace_error(bm.label)
            if i1 < bm.start and bm.end < i2:
                raise _object_in_replace_error(bm.label)


def _enumerate_parsed_paragraphs(text: Any, target_range: Any) -> list[_ParsedPara] | None:
    """Enumerate clipped paragraphs and portions of *target_range*, or None if unreadable.

    Enumerates a cursor created on *text* (``target_range.getText()``) rather than
    *target_range* directly: ``SwXTextDocument::findFirst`` inside a table cell returns a
    range whose ``createEnumeration`` yields the outer ``TextTable`` instead of the cell's
    paragraph (``SwXParagraphEnumerationImpl::NextElement_Impl``, ``unoobj2.cxx:597``).
    """
    parsed: list[_ParsedPara] = []
    try:
        cursor = text.createTextCursorByRange(target_range)
        elems = list(iter_elements(cursor.createEnumeration()))
        last_at_end = uno_read(
            lambda: bool(text.createTextCursorByRange(target_range.getEnd()).isEndOfParagraph()), False
        )
        for idx, elem in enumerate(elems):
            if supports_service(elem, "com.sun.star.text.TextTable"):
                raise _object_in_replace_error("TextTable")
            portions = list(iter_elements(elem.createEnumeration()))
            at_end = True if idx < len(elems) - 1 else last_at_end
            parsed.append(_parse_paragraph(elem, portions, ends_at_para_end=at_end))
    except ToolExecutionError:
        raise
    except Exception as exc:
        reraise_if_disposed(exc)
        return None
    return parsed or None


def _common_affix_lengths(old: str, new: str) -> tuple[int, int]:
    """Return ``(prefix, suffix)`` character counts shared by *old* and *new* without overlap."""
    old_len = len(old)
    new_len = len(new)
    limit = min(old_len, new_len)
    cp = 0
    while cp < limit and old[cp] == new[cp]:
        cp += 1
    cs = 0
    while cs < limit - cp and old[old_len - 1 - cs] == new[new_len - 1 - cs]:
        cs += 1
    return cp, cs


def _plan_paragraph_edits(parsed: _ParsedPara, new_text: str) -> _ParaPlan:
    """Plan untracked edits for one paragraph without mutating the document.

    Raises ``ToolExecutionError`` (``OBJECT_IN_REPLACE_RANGE``) naming the non-text
    portion if any changed span crosses or modifies a non-text object barrier.
    """
    old_text = parsed.text
    if old_text == new_text:
        return _ParaPlan(parsed, [])
    if not old_text:
        anchor = parsed.portions[0].getStart() if parsed.portions else parsed.para.getStart()
        return _ParaPlan(parsed, [_SpanOp(None, anchor, 0, 0, new_text)])
    if not parsed.barriers and not parsed.has_bookmarks:
        # Plain paragraph without bookmarks or object barriers: map runs by position in one span.
        # Bookmarked paragraphs go through SequenceMatcher below so separate edits stay separate
        # ops and do not shift inline formatting across unchanged text.
        return _ParaPlan(parsed, [_SpanOp(parsed.segments[0], None, 0, len(old_text), new_text)])

    # Trim common prefix/suffix first so unchanged runs around a range bookmark stay
    # untouched and edits inside the bookmark keep its full extent.
    cp, cs = _common_affix_lengths(old_text, new_text)
    old_mid = old_text[cp : len(old_text) - cs]
    new_mid = new_text[cp : len(new_text) - cs]
    ops: list[_SpanOp] = []
    matcher = difflib.SequenceMatcher(None, old_mid, new_mid, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        i1 += cp
        i2 += cp
        j1 += cp
        j2 += cp
        new_sub = new_text[j1:j2]
        for barrier in parsed.barriers:
            if barrier.end > barrier.start:
                if (i1 < barrier.end and barrier.start < i2) or (i1 == i2 and barrier.start < i1 < barrier.end):
                    raise _object_in_replace_error(barrier.label)
            elif i1 < barrier.start < i2:
                raise _object_in_replace_error(barrier.label)
        # Per-op hazard checks refuse a rewrite whose own deletion would remove a mark, matching that deletion sent alone.
        _check_bookmark_edit_hazard(parsed, i1, i2, new_sub)
        if i1 < i2:
            owner = next((s for s in parsed.segments if s.start <= i1 and i2 <= s.end), None)
            if owner is None:
                raise _object_in_replace_error(parsed.barriers[0].label)
            ops.append(_SpanOp(owner, None, i1, i2, new_sub))
        else:
            owner = next((s for s in parsed.segments if s.start <= i1 <= s.end), None)
            if owner is not None:
                ops.append(_SpanOp(owner, None, i1, i2, new_sub))
            else:
                after_b = next((b for b in parsed.barriers if b.end == i1), None)
                if after_b is not None:
                    anchor = after_b.portion.getEnd()
                else:
                    before_b = next((b for b in parsed.barriers if b.start == i1), parsed.barriers[0])
                    anchor = before_b.portion.getStart()
                ops.append(_SpanOp(None, anchor, i1, i2, new_sub))
    # SequenceMatcher can split a wholesale rewrite on accidental matches inside a range bookmark;
    # refuse when the resulting ops strictly cross both of its ends.
    for bm in parsed.bookmarks:
        if (
            bm.whole
            and bm.start < bm.end
            and any(op.i1 < bm.start < op.i2 for op in ops)
            and any(op.i1 < bm.end < op.i2 for op in ops)
        ):
            raise _object_in_replace_error(bm.label)
    ops.reverse()
    return _ParaPlan(parsed, ops)


def _apply_span_op(
    text: Any,
    old_text: str,
    op: _SpanOp,
    *,
    point_bookmark_offsets: frozenset[int] = frozenset(),
    range_bookmark_ends: frozenset[int] = frozenset(),
) -> None:
    """Apply one planned edit inside a contiguous Text segment (or at a collapsed anchor)."""
    if op.segment is None:
        cur = text.createTextCursorByRange(op.anchor)
        text.insertString(cur, op.new_sub, False)
        return

    runs = op.segment.runs
    run_offsets = op.segment.offsets
    i1, i2, new_sub = op.i1, op.i2, op.new_sub

    if i1 == i2:
        if i1 > run_offsets[0][0]:
            idx = next(k for k, (rs, re_) in enumerate(run_offsets) if rs < i1 <= re_)
            r_start, r_end = run_offsets[idx]
            local_pos = i1 - r_start
            cur = text.createTextCursorByRange(runs[idx].getStart())
            near_point_bm = not point_bookmark_offsets.isdisjoint((i1 - 1, i1))
            url = runs[idx].getPropertyValue("HyperLinkURL") or ""
            at_link_end = i1 == r_end and bool(url)
            at_range_end = i1 == r_end and i1 in range_bookmark_ends and i1 < len(old_text)
            is_punct_end = bool(new_sub) and not new_sub[0].isalnum() and (at_link_end or at_range_end)
            if near_point_bm or is_punct_end:
                # Bare insertString keeps a collapsed mark at i1 in front of the new text
                # (SwTextNode::Update, sw/source/core/txtnode/ndtxt.cxx:1504-1540, i#29942) and
                # avoids deleting a neighbour character at i1 - 1 or i1 (isDeleteMark,
                # docbm.cxx:975-995). At a link end or interior range-bookmark end, punctuation
                # or whitespace stays outside the mark, while a letter or digit continues a
                # link via _keep_link (known gap: an alnum continuation at a range-bookmark
                # end next to a point mark also stays outside the range mark).
                _advance(cur, local_pos)
                if at_link_end and new_sub and new_sub[0].isalnum():
                    props = hyperlink_fixup.read_link_props(runs[idx])
                    text.insertString(cur, new_sub, True)
                    _keep_link(text, cur, url, props)
                else:
                    text.insertString(cur, new_sub, False)
                return
            if local_pos > 1:
                _advance(cur, local_pos - 1)
            prev_ch = old_text[i1 - 1]
            _replace_run_text(text, cur, prev_ch, prev_ch + new_sub, inside_run=local_pos > 1)
        else:
            cur = text.createTextCursorByRange(runs[0].getStart())
            if i1 in point_bookmark_offsets:
                text.insertString(cur, new_sub, False)
                return
            first_ch = old_text[i1]
            _replace_run_text(text, cur, first_ch, new_sub + first_ch, inside_run=False)
        return

    first = next(k for k, (_start, re_) in enumerate(run_offsets) if re_ > i1)
    last = max(k for k, (rs, _end) in enumerate(run_offsets) if rs < i2)
    main_cursor = text.createTextCursorByRange(runs[first].getStart())
    for idx in range(first, last + 1):
        r_start, r_end = run_offsets[idx]
        seg_start = max(r_start, i1)
        seg_end = min(r_end, i2)
        rel = seg_start - i1
        seg_len = seg_end - seg_start
        # The last overlapping run absorbs any extra replacement length, keeping its formatting.
        rep = new_sub[rel : rel + seg_len] if idx < last else new_sub[rel:]
        old_seg = old_text[seg_start:seg_end]
        if seg_start > r_start:
            _advance(main_cursor, seg_start - r_start)
        if old_seg == rep:
            _advance(main_cursor, seg_len)
        else:
            p, s = _common_affix_lengths(old_seg, rep)
            if p == seg_len and not s and not rep[seg_len].isalnum() and runs[idx].getPropertyValue("HyperLinkURL"):
                _advance(main_cursor, seg_len)
                text.insertString(main_cursor, rep[seg_len:], False)
            else:
                if p + s == seg_len:
                    if p:
                        p -= 1
                    else:
                        s -= 1
                if p:
                    _advance(main_cursor, p)
                # MarkManager::deleteMarks (sw/source/core/doc/docbm.cxx:994-995) deletes a point
                # bookmark when a deletion starts at its exact offset. Inserting at the mark first
                # (inside_run=True) keeps the mark before the inserted text and shifts the old text
                # strictly past it before deletion.
                at_point_bm = (seg_start + p) in point_bookmark_offsets
                _replace_run_text(
                    text,
                    main_cursor,
                    old_seg[p : seg_len - s],
                    rep[p : len(rep) - s],
                    inside_run=(seg_start + p > r_start) or at_point_bm,
                )
                if s:
                    _advance(main_cursor, s)
        if idx < last and r_end > seg_end:
            _advance(main_cursor, r_end - seg_end)


def _apply_para_plan(text: Any, plan: _ParaPlan) -> None:
    for op in plan.ops:
        _apply_span_op(
            text,
            plan.parsed.text,
            op,
            point_bookmark_offsets=plan.parsed.point_bookmark_offsets,
            range_bookmark_ends=plan.parsed.range_bookmark_ends,
        )


def _pair_replace_block(old_slice: list[str], new_slice: list[str]) -> list[tuple[int, int]]:
    """Order-preserving max-similarity pairing of ``min(len(old_slice), len(new_slice))`` items.

    Keeps an edited body paragraph paired with itself (preserving its paragraph style) when
    a neighbouring heading or paragraph is dropped or inserted inside the same replace block.
    """
    m, n = len(old_slice), len(new_slice)
    if m == n or m * n > 100:
        return [(idx, idx) for idx in range(min(m, n))]
    swapped = n > m
    longer, shorter = (new_slice, old_slice) if swapped else (old_slice, new_slice)
    L, S = len(longer), len(shorter)
    # dp[a][b]: best total similarity matching shorter[:b] into longer[:a] (b <= a).
    dp: list[list[float]] = [[-1.0] * (S + 1) for _row in range(L + 1)]
    take: list[list[bool]] = [[False] * (S + 1) for _row in range(L + 1)]
    for a in range(L + 1):
        dp[a][0] = 0.0
    for a in range(1, L + 1):
        for b in range(1, min(a, S) + 1):
            ratio = difflib.SequenceMatcher(None, longer[a - 1], shorter[b - 1], autojunk=False).ratio()
            best_match = dp[a - 1][b - 1] + ratio
            best_skip = dp[a - 1][b] if a > b else -1.0
            if best_match >= best_skip:
                dp[a][b] = best_match
                take[a][b] = True
            else:
                dp[a][b] = best_skip
    pairs: list[tuple[int, int]] = []
    a, b = L, S
    while b > 0:
        if take[a][b]:
            pairs.append((b - 1, a - 1) if swapped else (a - 1, b - 1))
            a -= 1
            b -= 1
        else:
            a -= 1
    pairs.reverse()
    return pairs


def _replace_untracked_multi_para(
    text: Any, target_range: Any, parsed_paras: list[_ParsedPara], new_text: str
) -> None:
    """Replace a multi-paragraph range untracked, keeping paragraph breaks, styles, and objects."""
    count = len(parsed_paras)
    if not new_text:
        for p in parsed_paras:
            if p.barriers:
                raise _object_in_replace_error(p.barriers[0].label)
            if p.bookmarks:
                raise _object_in_replace_error(p.bookmarks[0].label)
        text.createTextCursorByRange(target_range).setString("")
        return

    para_texts = [p.text for p in parsed_paras]
    line_counts = [t.count("\n") + 1 for t in para_texts]
    new_lines = new_text.split("\n")

    # Trim unchanged leading and trailing paragraphs first (matching each paragraph's own
    # embedded soft breaks verbatim) so an untouched paragraph containing Shift+Enter breaks
    # does not block merging or splitting later paragraphs.
    lead_p = 0
    lead_l = 0
    while lead_p < count:
        sub = para_texts[lead_p].split("\n")
        if new_lines[lead_l : lead_l + len(sub)] == sub:
            lead_p += 1
            lead_l += len(sub)
        else:
            break
    trail_p = 0
    trail_l = 0
    while lead_p + trail_p < count:
        sub = para_texts[count - 1 - trail_p].split("\n")
        rem_end = len(new_lines) - trail_l
        if rem_end - len(sub) >= lead_l and new_lines[rem_end - len(sub) : rem_end] == sub:
            trail_p += 1
            trail_l += len(sub)
        else:
            break

    mid_start = lead_p
    mid_end = count - trail_p
    mid_paras = parsed_paras[mid_start:mid_end]
    mid_new = new_lines[lead_l : len(new_lines) - trail_l]

    if any("\n" in p.text for p in mid_paras):
        # Both paragraph breaks and manual line breaks (Shift+Enter) serialize as "\n" in
        # plain text, so paragraph boundaries are ambiguous inside a paragraph that holds a
        # manual line break. The positional plan handles equal total line counts; changed
        # counts raise AMBIGUOUS_LINE_BREAK.
        if sum(line_counts) == len(new_lines):
            plans: list[_ParaPlan] = []
            off = 0
            for p, lc in zip(parsed_paras, line_counts):
                target_str = "\n".join(new_lines[off : off + lc])
                off += lc
                plans.append(_plan_paragraph_edits(p, target_str))
            for plan in reversed(plans):
                _apply_para_plan(text, plan)
            return
        raise ToolExecutionError(
            "Cannot replace across these paragraphs because one of them contains a manual "
            "line break and the line count changed, so paragraph boundaries are ambiguous; "
            "edit one paragraph at a time or use HTML blocks.",
            code="AMBIGUOUS_LINE_BREAK",
        )

    old_mid = [p.text for p in mid_paras]
    edits: dict[int, _ParaPlan] = {}
    deletes: set[int] = set()
    inserts_before: dict[int, list[str]] = {}

    matcher = difflib.SequenceMatcher(None, old_mid, mid_new, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        if tag == "delete":
            deletes.update(range(mid_start + i1, mid_start + i2))
        elif tag == "insert":
            inserts_before.setdefault(mid_start + i1, []).extend(mid_new[j1:j2])
        else:  # replace
            pairs = _pair_replace_block(old_mid[i1:i2], mid_new[j1:j2])
            matched_old = {a for a, _b in pairs}
            for a in range(i2 - i1):
                if a not in matched_old:
                    deletes.add(mid_start + i1 + a)
            next_new = 0
            for a, b in pairs:
                if b > next_new:
                    inserts_before.setdefault(mid_start + i1 + a, []).extend(
                        mid_new[j1 + next_new : j1 + b]
                    )
                edits[mid_start + i1 + a] = _plan_paragraph_edits(
                    parsed_paras[mid_start + i1 + a], mid_new[j1 + b]
                )
                next_new = b + 1
            if next_new < j2 - j1:
                inserts_before.setdefault(mid_start + i2, []).extend(
                    mid_new[j1 + next_new : j2]
                )

    # Pre-flight validate every deleted paragraph before any mutation.
    for idx in sorted(deletes):
        if parsed_paras[idx].barriers:
            raise _object_in_replace_error(parsed_paras[idx].barriers[0].label)
        if parsed_paras[idx].bookmarks:
            raise _object_in_replace_error(parsed_paras[idx].bookmarks[0].label)

    def _clipped_start(i: int) -> Any:
        return target_range.getStart() if i == 0 else parsed_paras[i].para.getStart()

    def _clipped_end(i: int) -> Any:
        return target_range.getEnd() if i == count - 1 else parsed_paras[i].para.getEnd()

    # 1. Insert new paragraphs first (reverse boundary order) while existing clipped ends are intact.
    for pos in sorted(inserts_before, reverse=True):
        lines = inserts_before[pos]
        if pos > 0:
            ins_cur = text.createTextCursorByRange(_clipped_end(pos - 1))
            for line in lines:
                text.insertControlCharacter(ins_cur, PARAGRAPH_BREAK, False)
                if line:
                    text.insertString(ins_cur, line, False)
        else:
            ins_cur = text.createTextCursorByRange(_clipped_start(0))
            for line in lines:
                if line:
                    text.insertString(ins_cur, line, False)
                text.insertControlCharacter(ins_cur, PARAGRAPH_BREAK, False)

    # 2. Apply in-place edits on surviving paragraphs (reverse order).
    for idx in sorted(edits, reverse=True):
        _apply_para_plan(text, edits[idx])

    # 3. Delete removed paragraphs in contiguous runs (reverse order).
    sorted_deletes = sorted(deletes)
    runs_to_delete: list[tuple[int, int]] = []
    for idx in sorted_deletes:
        if runs_to_delete and idx == runs_to_delete[-1][1] + 1:
            runs_to_delete[-1] = (runs_to_delete[-1][0], idx)
        else:
            runs_to_delete.append((idx, idx))
    for d_start, d_end in reversed(runs_to_delete):
        if d_start > 0:
            del_cur = text.createTextCursorByRange(_clipped_end(d_start - 1))
            del_cur.gotoRange(_clipped_end(d_end), True)
        else:
            del_cur = text.createTextCursorByRange(_clipped_start(0))
            del_cur.gotoRange(_clipped_start(d_end + 1), True)
        del_cur.setString("")


def whole_replace_keeps_formatting(target_range: Any) -> bool:
    """True when a whole-range ``replace_preserving_format`` of *target_range* keeps its character formatting.

    True when the range is empty (no runs to lose) or one text run. Recorded, the new text goes
    in once after the longest run, so over several runs the bold, italic or link of the other
    runs is gone after Accept; untracked, ``_replace_untracked`` maps the old runs onto the new
    text by position for a paragraph without bookmarks or object barriers, so a changed length
    moves every later run boundary. Runs split by another author's redline marks also count as
    several, so this can under-report.
    """
    if not target_range.getString():
        return True
    return len(_text_runs(target_range)) == 1


def _replace_runs_beside_objects(
    model: Any, text: Any, runs: list[Any], new_text: str, author_deletion: bool
) -> Any | None:
    """Recorded replace of the text *runs* around as-character objects, keeping the objects.

    Striking the whole range would also strike each object's anchor character, so Accept All
    would delete the picture. Each run is struck on its own instead; a recorded deletion leaves
    the struck text in place, so the insert point taken first still lies after the longest
    run, whose formatting the new text takes. The author is decided once for the span from the
    first run to the last, strictly when new text goes in after the deletion (as in the two-step
    path of ``_replace_recorded``). Returns a cursor selecting the new text, or None when
    *new_text* is empty.
    """
    cursors = [text.createTextCursorByRange(run) for run in runs]
    longest = max(cursors, key=lambda cur: len(cur.getString()))
    point = text.createTextCursorByRange(longest.getEnd())
    span = text.createTextCursorByRange(cursors[0].getStart())
    span.gotoRange(cursors[-1].getEnd(), True)
    with _deletion_author(model, span, strict=bool(new_text)) if author_deletion else contextlib.nullcontext():
        for cur in cursors:
            cur.setString("")
    if new_text:
        text.insertString(point, new_text, True)
        return point
    return None


def _replace_recorded(
    model: Any, text: Any, target_range: Any, old_text: str, new_text: str, author_deletion: bool
) -> Any | None:
    """Return a cursor selecting the inserted text, or None when nothing was inserted."""
    if not old_text:
        # Nothing to strike (an empty cell, or one holding only a picture): a whole-range
        # replace would strike the picture's anchor, so insert at the start as the untracked path
        # does. A range with no text keeps its paragraph breaks too.
        text.insertString(text.createTextCursorByRange(target_range.getStart()), new_text, False)
        return None
    # Track Changes: run-by-run redlines scramble the edit, so insert the new text once after
    # the longest run (leaving the deletion in two parts when that run is not last).
    cursor = text.createTextCursorByRange(target_range)
    runs = _text_runs(target_range)
    lengths = [len(run.getString()) for run in runs]
    if new_text and runs and sum(lengths) == len(old_text):
        # Text inserted at a run's end takes that run's formatting (SwTextNode::InsertText, ndtxt.cxx).
        # The longest run stands for a mixed range.
        longest = lengths.index(max(lengths))
        split = sum(lengths[: longest + 1])
        # "" when the range is only partly linked or spans several links: the new text gets no link.
        url = cursor.getPropertyValue("HyperLinkURL") or ""
        props = hyperlink_fixup.read_link_props(runs[longest]) if url else {}
        added = text.createTextCursorByRange(target_range.getStart())
        _advance(added, split)
        text.insertString(added, new_text, True)  # insert first: a failure never leaves a bare deletion
        try:
            if (added.getPropertyValue("HyperLinkURL") or "") != url:
                with record_changes.record_changes(model, False):
                    _keep_link(text, added, url, props)
            tail = text.createTextCursorByRange(added.getEnd())
            if len(old_text) > split:
                _advance(tail, len(old_text) - split, True)
            head = text.createTextCursorByRange(target_range.getStart())  # target_range may have grown
            head.gotoRange(added.getStart(), True)
            # The author is decided on the old text together with the new text: only when the new text
            # joined an earlier insertion does one insertion cover the whole span, and only then may the
            # old text leave it outright (see review_authors.deletion_author).
            span = text.createTextCursorByRange(head.getStart())
            span.gotoRange(tail.getEnd(), True)
            with _deletion_author(model, span, strict=False) if author_deletion else contextlib.nullcontext():
                if len(old_text) > split:
                    tail.setString("")
                head.setString("")
        except Exception:
            best_effort(lambda: added.setString(""), "replace_preserving_format: could not take back the insertion")
            raise
        return added
    beside = [] if runs else _text_runs(target_range, beside_objects=True)
    if beside:
        return _replace_runs_beside_objects(model, text, beside, new_text, author_deletion)
    if not author_deletion:
        # Single atomic path. Taken when split-author coloring is OFF, OR when the caller has NOT
        # opened an undo context around this edit -- in which case a delete-then-insert could NOT be
        # rolled back if the insert failed. Use the SINGLE atomic setString (one UNO action: it
        # records the whole tracked replace -- Delete+Insert, or Delete-only when new_text is "" --
        # or changes nothing; never a partial deletion). Whether an undo manager merely EXISTS is
        # irrelevant -- only an actually-open rollback context makes the two-step safe.
        # Trade-off on this path: the deletion and insertion share one author (one color).
        cursor.setString(new_text)
        return cursor if new_text else None
    # split_author AND in_undo_context: the caller GUARANTEES this runs inside an open undo context
    # that will roll back a failed delete+insert, so use the two-step that preserves split-author
    # deletion coloring. The restore on insert-failure is a best-effort extra net (the caller's
    # context rollback also cleans up).
    original = cursor.getString()
    with _deletion_author(model, cursor, strict=bool(new_text)):  # author the deletion distinctly (split by-author coloring)
        cursor.setString("")
    if new_text:
        try:
            added = text.createTextCursorByRange(cursor.getStart())
            text.insertString(added, new_text, True)
            return added
        except Exception:
            try:
                text.insertString(cursor, original, False)
            except Exception:
                log.warning(
                    "replace_preserving_format: insert failed AND restore failed; range may be left partial",
                    exc_info=True,
                )
            raise
    return None


def _replace_untracked(text: Any, target_range: Any, old_text: str, new_text: str) -> None:
    """Replace *old_text* with *new_text* in *target_range* without Track Changes.

    Walks clipped paragraphs and text portions so cursor steps never drift across comments,
    fields, footnotes, inline frames, or paragraph breaks. Non-text portions outside the
    changed span are left untouched; any edit that would cross or overwrite a non-text
    portion is refused with ``OBJECT_IN_REPLACE_RANGE`` naming that portion.
    """
    if not old_text:
        cursor = text.createTextCursorByRange(target_range.getStart())
        text.insertString(cursor, new_text, False)
        return

    # Do not pump processEvents inside this edit. A queued tool or a keystroke
    # would run on the main thread, inside the caller's undo context.
    parsed_paras = _enumerate_parsed_paragraphs(text, target_range)
    if not parsed_paras:
        raise ToolExecutionError(_ADVANCE_FAILED_MSG)

    joined = "\n".join(p.text for p in parsed_paras)
    if joined != old_text:
        # A _TEXT_HIDING_PORTIONS entry whose getString() omits text present in range.getString()
        # makes offsets diverge.
        barriers = [b for p in parsed_paras for b in p.barriers]
        if barriers:
            chosen = next((b for b in barriers if b.kind in _TEXT_HIDING_PORTIONS), barriers[0])
            raise _object_in_replace_error(chosen.label)
        raise ToolExecutionError(_ADVANCE_FAILED_MSG)

    if len(parsed_paras) == 1:
        only = parsed_paras[0]
        plan = _plan_paragraph_edits(only, new_text)
        _apply_para_plan(text, plan)
        return

    _replace_untracked_multi_para(text, target_range, parsed_paras, new_text)


def replace_preserving_format(
    model: Any,
    target_range: Any,
    new_text: str,
    in_undo_context: bool = False,
    split_author: bool = True,
) -> bool:
    """Replace text in *target_range* with *new_text* run by run, preserving formatting.

    Untracked new text takes the run's formatting (bold, italic, font, color, link, etc.).
    Recorded single-paragraph plain replaces insert after the longest run so the new text
    inherits its formatting, and carry the common link only when the whole range shares one URL.

    Cursors are created on ``target_range.getText()`` (the cell, frame, or body
    ``XText`` that owns the range), not ``model.getText()``. The range must lie
    entirely within that text object.

    Refuses a host cell that contains a nested TextTable (setString / whole-range
    replace would delete it — use table_set_cell).

    When recording tracked changes, single-paragraph plain-text ranges insert the new text
    after the longest run first, then delete the old text in one or two parts (regardless of
    ``in_undo_context``). For deletions, fields, and multi-paragraph ranges, *split_author*
    selects the rendering: ``True`` (default) authors the deletion and insertion separately so
    LibreOffice's by-author coloring shows removed vs new text in two distinct colors;
    ``False`` records the whole replace as a single atomic op authored once (one color).
    The split-author two-step is only safe inside an open undo context (``in_undo_context``)
    that can roll back a half-applied edit, so it is used only when BOTH ``split_author`` and
    ``in_undo_context`` hold; otherwise the atomic single-op path keeps those edits
    all-or-nothing.

    Returns False when *new_text* already equals the range text, so nothing was written.
    """
    # Use the range's OWN text object, not the document body. When target_range
    # lives inside a table cell, model.getText() (the body) is the wrong XText and
    # createTextCursorByRange() raises "End of content node doesn't have the proper
    # start node". target_range.getText() resolves to the cell (or body) correctly,
    # matching the markup path which already uses found.getText().
    raise_if_range_hosts_nested_table(target_range)
    text = target_range.getText()
    old_text = _normalize(target_range.getString())
    new_text = _normalize(new_text)
    if "\xa0" in new_text:
        new_text = normalize_replaced_nbsp(old_text, new_text, prev_char=char_before_range(target_range))

    if new_text == old_text:
        return False

    # One replace is several UNO actions; group them so one Ctrl+Z reverts it.
    with WriterCompoundUndo(model, _("WriterAgent: Replace text")):
        if record_changes.is_recording_changes(model):
            extend_bms = _recorded_range_bookmarks(model, target_range)
            added = _replace_recorded(model, text, target_range, old_text, new_text, split_author and in_undo_context)
            _extend_bookmarks_over_insert(model, text, extend_bms, added)
        else:
            _replace_untracked(text, target_range, old_text, new_text)
    return True


_T = TypeVar("_T")


def run_writer_mutation_with_optional_review(doc: Any, ctx: Any, apply_fn: Callable[[], _T]) -> tuple[_T, bool]:
    """Run a Writer document mutation and return ``(apply_fn()'s value, recording)``.

    In WriterAgent this delegates to ``edit_review.record_write``, where
    *recording* is whether Writer recorded the edit. LibrePy omits
    ``plugin.writer.edit_review``, so there the mutation runs inside an
    ``UndoStepOrRollback`` group (rolling back partial writes on failure and
    refusing with ``UNDO_UNAVAILABLE`` when undo is locked) and *recording* is
    the document's own ``RecordChanges`` state after the edit.
    """
    try:
        # Lazy: LibrePy ships without plugin.writer.edit_review.
        from plugin.writer.edit_review import record_write
    except ImportError:
        with UndoStepOrRollback(doc, AGENT_EDIT_UNDO_TITLE, what="this edit"):
            value = apply_fn()
        return value, record_changes.is_recording_changes(doc)
    return record_write(doc, ctx, apply_fn)
