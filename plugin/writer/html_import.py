# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""HTML/StarWriter import, replace, and markup routing for Writer documents.

The plain-text replace that keeps run formatting is
``format_preserving_replace.replace_preserving_format``.

CJK ruby: StarWriter concatenates ``<rt>`` into the body. ``ruby_placeholders``
swaps each ``<ruby>`` for a ``[[WA-RUBY:…]]`` token before its base;
``_place_ruby`` deletes the token and sets ``RubyText`` on the base run.
Not a text field — do not use ``TextField.Ruby``.

Edit locks and the range inventory that decides them are in ``edit_locks``;
bookmark save and restore are in ``bookmark_restore``; NBSP-artifact
normalization is in ``nbsp_normalize``; host-paragraph snapshot and restore
(``HostPara``, ``range_host_paragraphs``, ``restore_host_para_props``,
``raise_if_direct_breaks_lost``) and the direct paragraph property tables are
in ``host_para_props``; the insert entry points
(``insert_content_at_position``, ``insert_html_at_cursor``,
``insert_html_after_paragraph``, ``insert_inline_at_cursor``) and
``without_trailing_break`` are in ``html_insert``; the block-replace layer
(``block_range_replace_flags``, ``import_block_range_replace``,
``insert_into_empty_paragraph``, ``lo_style_for_replaced_range``) is in
``html_block_replace``; the ``full_document``, range and header/footer replace
entry points (``replace_full_document``, ``replace_single_range_with_content``,
``replace_xtext_with_html``) are in ``html_replace``; split-author deletion
coloring (``deletion_author_or_noop``) is in ``record_changes``.
"""

from __future__ import annotations

import html as html_mod
import itertools
import logging
import re
import uuid
from typing import Any, Callable, Collection, Iterable, Iterator, Mapping, NamedTuple, Sequence, TypeVar, cast, final

from com.sun.star.text.ControlCharacter import PARAGRAPH_BREAK  # type: ignore

from plugin.doc.compound_undo import AGENT_EDIT_UNDO_TITLE, ControllerLock, UndoStepOrRollback
from plugin.doc.temp_files import with_temp_buffer
from plugin.doc.text_helpers import (
    FAILED,
    SKIP_CHAR_STYLE_NAME_PROPS,
    PARA_FILL_PROPERTIES,
    DeletionState,
    TrackedDeletions,
    cell_paragraphs,
    clear_direct_numbering,
    direct_para_values,
    enumerable_range,
    go_left,
    go_right,
    insert_start_anchor,
    insert_start_from_anchor,
    iter_elements,
    iter_portions,
    iter_xtext_paragraphs,
    keep_style_alive,
    language_at_start,
    normalize_linebreaks as _normalize,
    paragraph_at,
    paragraph_cursor,
    reset_direct_char_formatting,
    reset_properties_to_default,
    set_para_props,
    set_paragraph_background,
    writable_char_names,
)
from plugin.framework.constants import HTML_WRITER_FILTER
from plugin.framework.errors import ToolExecutionError, reraise_if_disposed, uno_read, uno_write
from plugin.framework.html_stripper import (
    HTML_TAG_RE,
    escape_prose_angle_brackets,
    html_to_search_text,
    strip_html_comments_and_raw_bodies,
    text_has_real_html_tag,
)
from plugin.framework.uno_context import create_property_value, supports_service
from . import (
    field_restore,
    html_import_prep,
    html_import_styles,
    html_ruby,
    hyperlink_fixup,
    image_placeholders,
    record_changes,
    write_report,
    xhtml_style_postprocess,
)
from .edit_locks import (
    BREAK_CHECK_PROPS,
    CROSSREF_BOOKMARK_PREFIXES,
    TD_PARA_STYLE,
    direct_page_break,
    in_header_footer,
    portion_only_at_char_frames,
    range_elements,
    range_paragraph_edges,
)
from .host_para_props import (
    ABSORB_PARA_PROPERTIES,
    HOST_PARA_PROPERTIES,
    STAMPED_STYLE_PROPS,
    reset_para_props_preserving_siblings,
    supported_para_names,
)
from .bookmark_restore import (
    PlacedBookmarks,
    existing_bookmark_checker,
    place_bookmarks,
)
from .html_export import strip_html_boilerplate
from .images.image_tools import store_imported_pictures
from .nbsp_normalize import normalize_imported_nbsp
from .range_copy import attach_bookmark, bookmark_portion_kind, is_list_rule, table_is_struck
from .math.html_math_segment import (
    MATH_TOKEN_RE,
    MathSegment,
    html_fragment_contains_tex_math,
    math_placeholders,
    math_token_prefix,
)
from .math.math_mml_convert import (
    PARA_CENTER,
    convert_latex_to_starmath,
    convert_mathml_to_starmath,
    insert_writer_math_formula,
)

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


def ensure_html_linebreaks(content: str, *, close_open_tail: bool = False) -> str:
    """Convert newlines to ``<br>``/``<p>`` when content is plain text
    and the active format is HTML, so LO's filter preserves them.

    Do not ``html.unescape`` here. Entry points normalize complete character
    references while keeping ``< > & " '`` escaped, and the StarWriter filter
    decodes entities itself so escaped markup stays literal text.

    When *close_open_tail* is True (importing before text in the same
    paragraph), append an empty ``<p></p>`` so the markup's last line does not
    swallow the following paragraph.
    """
    if not content:
        return content

    content = escape_prose_angle_brackets(_normalize(content))
    # Vision/Docling export full documents; nesting another wrapper breaks StarWriter import.
    if re.search(r"<!DOCTYPE\s+html|<html[\s>]", content, re.IGNORECASE):
        content = strip_html_boilerplate(content)
    # A block tag or <br> means the content has its own paragraphs; wrapping it in <p> is invalid.
    if html_import_styles.LINEBREAK_MARKUP_RE.search(content):
        # SwHTMLParser::Continue (sw/source/filter/html/swhtml.cxx:821-906) drops an empty
        # trailing split node onto the following paragraph, keeping that paragraph intact; when
        # content finishes with a non-zero content index (loose text or <br>), it instead
        # overwrites the following paragraph's style and attrs and joins it onto the last line.
        # Appending <p></p> closes any open last line and adds no paragraph when the content is
        # already closed. It also gives a last line closed without spacing (such as loose text
        # closed by </div>) the paragraph style's bottom spacing via SwHTMLParser::NewPara ->
        # AddParSpace (swhtml.cxx:3969-3974, 2514-2539).
        if close_open_tail:
            content += "<p></p>"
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
        end = xhtml_style_postprocess.matching_tag_end(html, "span", match.end())
        if end is None:
            return "".join(out)
        pos = end


def html_to_plain_text(html_string: str) -> str:
    """Convert HTML to plain search text matching LibreOffice paragraph structure.

    Paragraphs, headings, list items, and table elements are separated by newlines;
    line breaks (<br>) emit a newline. Intra-block whitespace collapses to a single space.
    Drops export-only list labels and heading numbers, ruby, and text-frame contents
    because none of them are paragraph text that search and anchors match.
    """
    if not html_string:
        return ""
    # Plain text without markup or entities needs no parsing.
    if "<" not in html_string and "&" not in html_string:
        return html_string.strip()

    stripped = html_ruby.strip_ruby(
        html_import_prep.strip_export_list_labels(
            image_placeholders.strip_text_box_frames(
                html_import_prep.strip_export_heading_numbers(html_string)
            )
        )
    )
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


_LINK_TAG_RE = re.compile(r"""<(/?)a(?=[\s/>])((?:"[^"]*"|'[^']*'|[^>"'])*)>""", re.IGNORECASE)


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
            reopen = html_import_prep.strip_named_attrs(stack[-1][0].group(0), ("id", "name"))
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


_HEADING_TAG_RE = re.compile(r"<h([1-6])(?=[\s/>])", re.IGNORECASE)


def _create_heading_styles(model: Any, html: str) -> None:
    """Create the built-in heading styles *html* uses before the import does.

    LibreOffice creates a built-in style when something first needs it. The HTML filter runs in web
    mode (``SwHTMLParser::SwHTMLParser`` sets ``HTML_MODE``, ``sw/source/filter/html/swhtml.cxx``),
    where a new heading style gets the look of a web page and no chapter numbering
    (``lcl_SetHeadline``, ``sw/source/core/doc/DocumentStylePoolManager.cxx``). Reading a property
    creates the style the normal way, and leaves a style the document already has as it is.
    """
    levels = set(_HEADING_TAG_RE.findall(html))
    if levels:
        styles = model.getStyleFamilies().getByName("ParagraphStyles")
        for level in sorted(levels):
            styles.getByName(f"Heading {level}").getPropertyValue("CharHeight")


def _graphic_objects(model: Any) -> list[Any]:
    """Every picture in the Writer document. Picture names can repeat, so they are listed by index."""
    graphics = model.getGraphicObjects()
    return [graphics.getByIndex(i) for i in range(graphics.getCount())]


_INTERNET_LINK_SUFFIX = xhtml_style_postprocess.encode_css_style_suffix("Internet link")


class _LinkStyleTarget(NamedTuple):
    style_suffix: str
    old_target: str


def _unquote_attr(value_part: str) -> str:
    value = value_part.split("=", 1)[1].strip()
    if len(value) >= 2 and value[0] in ('"', "'") and value[-1] == value[0]:
        value = value[1:-1]
    return html_mod.unescape(value)


def _mark_link_styles(html: str) -> tuple[str, dict[str, _LinkStyleTarget]]:
    """Give each ``<a href>`` carrying a non-default ``text-<style>`` class a unique target.

    ``SwHTMLParser::NewAnchor`` (``sw/source/filter/html/htmlgrin.cxx``) builds
    ``SwFormatINetFormat`` from the address and target only and sets no character style from the
    class, so every imported link gets ``Internet link``. Tagging each link with a marker target
    lets ``_restore_link_styles`` put back both the original ``HyperLinkTarget`` and the link's
    own character styles right after import.
    """
    if "text-" not in html or "<a" not in html.lower():
        return html, {}
    nonce = uuid.uuid4().hex[:8]
    marks: dict[str, _LinkStyleTarget] = {}

    def _replace(m: re.Match[str]) -> str:
        attrs = m.group(2)
        if m.group(1) or re.search(r'(?:^|[\s"\'])/$', attrs):
            return m.group(0)
        has_href = False
        style_suffix = ""
        old_target = ""
        seen_target = False
        for attr in html_import_prep.TAG_ATTR_RE.finditer(attrs):
            name = attr.group(1).lower()
            value_part = attr.group(2)
            if name == "href" and value_part is not None:
                has_href = True
            elif name == "class" and value_part is not None and not style_suffix:
                for cls in _unquote_attr(value_part).split():
                    if cls.startswith("text-") and len(cls) > 5:
                        style_suffix = cls[5:]
                        break
            elif name == "target" and not seen_target:
                seen_target = True
                if value_part is not None:
                    old_target = _unquote_attr(value_part)
        if not has_href or not style_suffix or style_suffix == _INTERNET_LINK_SUFFIX:
            return m.group(0)
        marker = f"WA-LINK-{nonce}-{len(marks)}"
        marks[marker] = _LinkStyleTarget(style_suffix=style_suffix, old_target=old_target)
        cleaned = html_import_prep.strip_named_attrs(attrs, ("target",))
        return f'<a{cleaned} target="{marker}">'

    return _LINK_TAG_RE.sub(_replace, html), marks


def _restore_link_styles(
    model: Any,
    marks: Mapping[str, _LinkStyleTarget],
    added_graphics: Sequence[Any],
    imported_range: Any,
) -> None:
    """Restore the original target and character style on links marked by ``_mark_link_styles``.

    Runs right after ``insertDocumentFromURL`` so later style passes see the link's own look
    instead of copying ``Internet link``'s blue and underline as direct formatting. The marker
    target is always removed, even when no character style matches.

    Order:
    1. Added pictures first: LibreOffice copies the link's target onto an ``<img>`` inside it
       (``sw/source/filter/html/htmlgrin.cxx:868-878``). A picture can share its marker with
       adjacent text, so matching a picture does not mark the key as finished.
    2. Walk *imported_range*, then each text frame in the document (a positioned ``<div>``
       becomes a text frame, which the paragraph walk does not enter), until every mark is
       found. Walking these before calling ``findAll`` matters because ``findAll`` skips
       paragraphs without a visible layout frame (hidden headers/footers, unused page styles,
       text under a folded heading), and stopping once all marks are found avoids scanning
       frames or the whole document when the links are already in *imported_range*.
    3. Call ``hyperlink_fixup.linked_ranges`` only for marks still not found in step 2 (a link in
       an imported footnote, or a link that holds only a picture, whose mark step 1 does not count
       as found).
    """
    by_suffix: dict[str, str | None] = {}
    for name in model.getStyleFamilies().getByName("CharacterStyles").getElementNames():
        suffix = xhtml_style_postprocess.encode_css_style_suffix(name)
        by_suffix[suffix] = None if suffix in by_suffix else name

    def _apply(obj: Any, mark: _LinkStyleTarget, *, is_text: bool) -> None:
        obj.setPropertyValue("HyperLinkTarget", mark.old_target)
        if is_text:
            style_name = by_suffix.get(mark.style_suffix)
            if style_name is not None:
                for prop in hyperlink_fixup.LINK_STYLE_PROPS:
                    obj.setPropertyValue(prop, style_name)

    with record_changes.record_changes(model, False):
        for graphic in added_graphics:
            target = uno_read(lambda: graphic.getPropertyValue("HyperLinkTarget"), None)
            mark = marks.get(target) if isinstance(target, str) else None
            if mark is not None:
                _apply(graphic, mark, is_text=False)

        def _frame_texts() -> Iterator[Any]:
            frames = model.getTextFrames()
            for i in range(frames.getCount()):
                yield frames.getByIndex(i).getText()

        found: set[str] = set()
        spans: list[tuple[Any, Any, _LinkStyleTarget]] = []
        for text in itertools.chain([imported_range], _frame_texts()):
            if len(found) == len(marks):
                break
            for para, _state in iter_xtext_paragraphs(text, DeletionState()):
                # Group portions by marker per paragraph: writing per portion splits one link
                # (for example, one with a bold word inside) into separate hyperlink attributes.
                ends: dict[str, tuple[Any, Any]] = {}
                for portion, _kind in iter_portions(para.createEnumeration()):
                    if portion is None:
                        continue
                    target = uno_read(lambda: portion.getPropertyValue("HyperLinkTarget"), None)
                    if isinstance(target, str) and target in marks:
                        first = ends[target][0] if target in ends else portion
                        ends[target] = (first, portion)
                spans.extend((first, last, marks[marker]) for marker, (first, last) in ends.items())
                found.update(ends)
        for first, last, mark in spans:
            rng = first.getText().createTextCursorByRange(first.getStart())
            rng.gotoRange(last.getEnd(), True)
            _apply(rng, mark, is_text=True)

        remaining = {marker: mark for marker, mark in marks.items() if marker not in found}
        if remaining:
            for rng in hyperlink_fixup.linked_ranges(model):
                mark = remaining.get(rng.getPropertyValue("HyperLinkTarget"))
                if mark is not None:
                    _apply(rng, mark, is_text=True)


def insert_html_fragment_at_cursor(
    cursor: Any,
    html_fragment: str,
    *,
    extra_css: str | None = None,
    wrap: bool = True,
    advance: bool = False,
    model: Any = None,
) -> list[str]:
    """Import a fragment via the StarWriter HTML filter at *cursor*.

    When *wrap* is True, wraps bare fragments in a full HTML document.
    *extra_css* is injected into ``<head>`` (e.g. sidebar list margins).
    When *advance* is True, moves *cursor* past the imported content.
    Pass the Writer document as *model* so its new heading styles keep LibreOffice's own look
    (``_create_heading_styles``), links with a non-default ``text-*`` class keep their own
    character style (``_mark_link_styles`` / ``_restore_link_styles``), and the linked pictures
    the import adds are stored (``store_imported_pictures``); the return value holds the addresses
    of the picture files that could not be loaded. The sidebar and Calc callers leave *model* out
    because they do not write into the user's Writer document. The notebook importer passes it for
    the heading styles; its HTML never contains an ``<img>``, so no picture is stored.
    """
    # PyUNO hashes and compares a wrapper by the UNO object it wraps (PyUNO_hash and PyUNO_cmp in
    # pyuno/source/module/pyuno.cxx), so a second wrapper for the same picture is found in the set.
    pictures_before = set(_graphic_objects(model)) if model is not None else set()
    html_fragment = html_import_prep.normalize_css_page_breaks(
        html_import_prep.strip_export_list_labels(
            _split_nested_links(escape_prose_angle_brackets(html_fragment))
        )
    )
    link_marks: dict[str, _LinkStyleTarget] = {}
    if model is not None:
        html_fragment, link_marks = _mark_link_styles(html_fragment)
    prepared = _wrap_html_fragment(html_fragment, extra_css=extra_css) if wrap else html_fragment
    if model is not None:
        _create_heading_styles(model, prepared)
    tail = _parked_cursor(cursor) if (advance or link_marks) else None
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
    if model is None:
        if tail is not None and advance:
            cursor.gotoRange(tail.getStart(), False)
        return []
    added = [p for p in _graphic_objects(model) if p not in pictures_before]
    if link_marks and tail is not None:
        imported = cursor.getText().createTextCursorByRange(cursor.getStart())
        imported.gotoRange(tail.getStart(), True)
        _restore_link_styles(model, link_marks, added, imported)
    if tail is not None and advance:
        cursor.gotoRange(tail.getStart(), False)
    return store_imported_pictures(added, in_header_footer=in_header_footer(cursor.getText()))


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


def place_formulas(
    model: Any,
    ctx: Any,
    text_obj: Any,
    formulas: list[MathSegment],
    nonce: str,
) -> list[dict[str, Any]]:
    """Replace ``[[WA-MATH:<nonce>:<i>]]`` placeholders in *text_obj* with Math formulas.

    Must run after style/ruby application and after ``restore_paragraph_format``,
    which resets direct alignment before writing the saved one back.
    """
    if not formulas:
        return []
    prefix = math_token_prefix(nonce)
    hits = field_restore.find_tokens(text_obj, prefix, MATH_TOKEN_RE, model=model)
    by_idx = {int(m.group(2)): cur for cur, m in hits}
    # Read before any split, because splitting for one display formula can leave
    # the next one alone in what was a heading.
    alone = {idx for idx, cur in by_idx.items() if range_covers_whole_paragraphs(cur)}
    attempts: list[dict[str, Any]] = []
    for idx, seg in enumerate(formulas):
        cursor = by_idx.get(idx)
        if cursor is None:
            snippet = seg.text.replace("\n", " ")[:120]
            attempts.append(
                _math_attempt_entry(seg, snippet, ok=False, error=write_report.MATH_POSITION_LOST)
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


def _place_ruby(
    text_obj: Any, spans: list[html_ruby.ImportRubySpan], nonce: str, *, model: Any,
) -> None:
    """Paint ``RubyText`` on the base text after each ``[[WA-RUBY:<nonce>:<i>]]`` token.

    Tab tokens in a span's reading become literal tabs and held-break tokens are dropped.
    """
    if not spans:
        return
    prefix = html_ruby.ruby_token_prefix(nonce)
    tab_tok = html_import_prep.tab_token(nonce)
    empty_tok = html_import_prep.empty_paragraph_token(nonce)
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
        reading = span.reading.replace(tab_tok, "\t").replace(empty_tok, "")
        cursor.setPropertyValue("RubyText", reading)
        cursor.setPropertyValue("RubyPosition", span.position)
        cursor.setPropertyValue("RubyAdjust", span.adjust)
        if span.char_style:
            cursor.setPropertyValue("RubyCharStyleName", span.char_style)
    if len(hits) < len(spans):
        log.warning("_place_ruby: found %d of %d ruby tokens", len(hits), len(spans))


def _clear_empty_paragraph_marks(text_obj: Any, nonce: str, *, model: Any) -> None:
    """Clear ``[[WA-EMPTY:<nonce>]]`` tokens that held empty paragraphs and line breaks during import."""
    token = html_import_prep.empty_paragraph_token(nonce)
    for cursor, _m in field_restore.find_tokens(text_obj, token, re.compile(re.escape(token)), model=model):
        cursor.setString("")


def _replace_token(cursor: Any, value: str) -> None:
    """Put *value* in place of the token *cursor* spans, with the token's own formatting.

    ``setString`` deletes the token first and then inserts, so at the start of a formatted run the
    new text would take the formatting of the character before it.
    """
    text = cursor.getText()
    rest = len(cursor.getString()) - 1
    inside = text.createTextCursorByRange(cursor.getStart())
    inside.goRight(1, False)
    text.insertString(inside, value, False)
    head = text.createTextCursorByRange(cursor.getStart())
    head.goRight(1, True)
    head.setString("")
    tail = text.createTextCursorByRange(cursor.getEnd())
    tail.goLeft(rest, True)
    tail.setString("")


def _restore_tab_marks(text_obj: Any, nonce: str, *, model: Any) -> None:
    """Restore ``[[WA-TAB:<nonce>]]`` tokens back to literal tab characters."""
    token = html_import_prep.tab_token(nonce)
    for cursor, _m in field_restore.find_tokens(text_obj, token, re.compile(re.escape(token)), model=model):
        _replace_token(cursor, "\t")


# ``CharEscapement`` of a superscript at LibreOffice's automatic height, which Word files have too;
# the negative value is a subscript (DFLT_ESC_AUTO_SUPER, include/editeng/escapementitem.hxx).
_AUTO_ESCAPEMENT = 14000


def _iter_text_runs(span: Any, start: Any = None, end: Any = None) -> Iterator[tuple[Any, Any]]:
    """Yield ``(para, portion)`` for non-empty ``Text`` portions of *span* overlapping [*start*, *end*]."""
    text_obj: Any = span.getText() if (start is not None or end is not None) else None
    for para in iter_elements(span.createEnumeration()):
        if not supports_service(para, "com.sun.star.text.Paragraph"):
            continue
        for portion in iter_elements(para.createEnumeration()):
            if portion.getPropertyValue("TextPortionType") != "Text" or not portion.getString():
                continue
            if start is not None and text_obj.compareRegionEnds(portion, start) != -1:
                continue
            if end is not None and text_obj.compareRegionStarts(portion, end) != 1:
                continue
            yield para, portion


def _set_underline_on_underlined(cursor: Any, kind: int) -> None:
    """Set ``CharUnderline`` to *kind* on the parts of *cursor* that the import left underlined."""
    text_obj = cursor.getText()
    targets: list[Any] = []
    for _para, portion in _iter_text_runs(enumerable_range(cursor), cursor.getStart(), cursor.getEnd()):
        if not portion.getPropertyValue("CharUnderline"):
            continue
        start = cursor.getStart() if text_obj.compareRegionStarts(portion, cursor.getStart()) == 1 else portion.getStart()
        end = cursor.getEnd() if text_obj.compareRegionEnds(portion, cursor.getEnd()) == -1 else portion.getEnd()
        part = text_obj.createTextCursorByRange(start)
        part.gotoRange(end, True)
        targets.append(part)
    for part in targets:
        part.setPropertyValue("CharUnderline", kind)


def _restore_dropped_css(text_obj: Any, nonce: str, *, model: Any) -> None:
    """Restore hidden text, visibility, underline kind, case map, and raised/lowered size from ``[[WA-ESC:...]]`` tokens, then delete them."""
    prefix = html_import_prep.dropped_css_token_prefix(nonce)
    pending: list[tuple[Any, str]] = []
    for cursor, m in field_restore.find_tokens(text_obj, prefix, html_import_prep.DROPPED_CSS_TOKEN_RE, model=model):
        cursor.setString("")
        go_left(cursor, int(m[3]), True)
        pending.append((cursor, m[2]))
    # Apply last-to-first (outermost-to-innermost): nested tokens end after their inner ones,
    # so reversing lets an inner span's plain underline, visibility, kind, or case override its container.
    for cursor, marks in reversed(pending):
        for mark in marks.split(","):
            if mark == "h":
                cursor.setPropertyValue("CharHidden", True)
            elif mark == "v":
                cursor.setPropertyValue("CharHidden", False)
            elif mark == "n":
                cursor.setPropertyValue("CharCaseMap", 0)
            elif mark.startswith("c"):
                cursor.setPropertyValue("CharCaseMap", int(mark[1:]))
            elif mark.startswith("u"):
                _set_underline_on_underlined(cursor, int(mark[1:]))
            elif mark.startswith("e"):
                height = cursor.getPropertyValue("CharEscapement")
                if not height or cursor.getPropertyState("CharEscapement").value == "AMBIGUOUS_VALUE":
                    log.warning("_restore_dropped_css: the raised text did not match its token")
                    continue
                cursor.setPropertyValue("CharEscapement", _AUTO_ESCAPEMENT if height > 0 else -_AUTO_ESCAPEMENT)
                cursor.setPropertyValue("CharEscapementHeight", int(mark[1:]))


def _restore_astral_marks(text_obj: Any, nonce: str, *, model: Any) -> None:
    """Restore ``[[WA-CHR:<nonce>:<hex>]]`` tokens back to their original astral code points."""
    prefix = html_import_prep.astral_token_prefix(nonce)
    hits = field_restore.find_tokens(text_obj, prefix, html_import_prep.ASTRAL_TOKEN_RE, model=model)
    for cursor, m in hits:
        _replace_token(cursor, chr(int(m.group(2), 16)))


def _raise_if_import_tokens_left(text_obj: Any, nonce: str, *, model: Any) -> None:
    """Fail loudly if any ``[[WA-<KIND>:<nonce>…]]`` import token survived post-import cleanup.

    Every kind is matched except math, which ``place_formulas`` resolves after
    ``finish_html_import``, so a new token kind is guarded without being listed here.
    Runs inside the caller's undo-rollback guard, so raising restores the document
    instead of leaving a placeholder visible.
    """
    pattern = re.compile(
        rf"(?!{re.escape(math_token_prefix(nonce))})\[\[WA-[A-Z]+:{re.escape(nonce)}(?::[^\]]*)?\]\]"
    )
    leftover = field_restore.first_remaining_token(text_obj, pattern, model=model)
    if leftover is FAILED:
        raise ToolExecutionError("HTML import could not verify that all placeholder tokens were cleared.")
    if isinstance(leftover, str):
        raise ToolExecutionError(f"HTML import left placeholder token {leftover!r} in the document.")


def finish_html_import(
    model: Any,
    text_obj: Any,
    prepped: PreparedImportHtml,
    *,
    end: Any = None,
    after_anchor: Any = None,
    normalize_nbsp: bool = True,
) -> PlacedBookmarks:
    """Run post-import ruby, field, empty/tab, astral, bookmark-range, and space restoration.

    Returns ``PlacedBookmarks(unplaced, markers)`` from ``place_bookmarks`` (empty when there
    are no range targets).
    """
    nonce = prepped.nonce
    if prepped.marked_astral:
        _restore_astral_marks(text_obj, nonce, model=model)
    _place_ruby(text_obj, prepped.ruby_spans, nonce, model=model)
    if prepped.marked_fields:
        field_restore.restore_field_placeholders(model, text_obj, nonce=nonce)
    if prepped.marked_empty:
        _clear_empty_paragraph_marks(text_obj, nonce, model=model)
    if prepped.marked_tabs:
        _restore_tab_marks(text_obj, nonce, model=model)
    placed_bms = (
        place_bookmarks(model, text_obj, prepped.bookmarks.ranges, nonce)
        if prepped.bookmarks.ranges
        else PlacedBookmarks([], {})
    )
    if prepped.marked_dropped_css:
        # After the bookmarks, whose tokens can stand between the marked text and its own.
        _restore_dropped_css(text_obj, nonce, model=model)
    if normalize_nbsp:
        normalize_imported_nbsp(model, text_obj, end=end, after_anchor=after_anchor)
    _raise_if_import_tokens_left(text_obj, nonce, model=model)
    return placed_bms


def table_count(model: Any) -> int | None:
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


def range_table_names(text_range: Any, *, model: Any = None) -> list[str]:
    """Return the names of top-level TextTables enclosed by *text_range* in order.

    When *model* is given, skip tables that are already pending tracked deletions
    (``table_is_struck`` with the deletion state at the table, matching ``html_export``).
    A recorded write leaves the tables it replaced struck in place, so counting them
    would put more old names than new tables into ``imported_table_pairs``, which then
    pairs nothing.
    """
    tables = [
        elem for elem in range_elements(text_range)
        if supports_service(elem, "com.sun.star.text.TextTable")
    ]
    if not tables:
        return []
    deletions = TrackedDeletions(model) if model is not None else None
    names: list[str] = []
    for tbl in tables:
        if deletions is not None and table_is_struck(model, tbl, deletions.state_at(tbl)):
            continue
        name = uno_read(lambda: str(tbl.getName() or ""), "")
        if name:
            names.append(name)
    return names


def imported_table_pairs(
    text_obj: Any, old_names: Sequence[str], existing_names: frozenset[str]
) -> list[tuple[str, str]]:
    """(new name, replaced name) for each top-level table the import added to *text_obj*, paired by position.

    Returns an empty list unless the import added exactly one table per replaced table.
    """
    new_names = [n for n in range_table_names(text_obj) if n not in existing_names]
    return list(zip(new_names, old_names)) if len(new_names) == len(old_names) else []


def restore_struck_cell_styles(
    model: Any,
    tables_obj: Any,
    pairs: Sequence[tuple[str, str]],
    existing_names: frozenset[str],
) -> None:
    """Restore cell paragraph styles from struck old tables onto newly imported tables.

    The read emits no ``data-lo-style`` inside tables, so HTML import puts every ``<td>``
    paragraph in ``Table Contents``. A recorded replace keeps the replaced table as a tracked
    deletion, so its name is still in *existing_names* and its cells can be read; with Track
    Changes off the old table is already deleted and nothing changes. Styles come back only
    when the new table has the same cell names as the old one and each cell has the same
    number of paragraphs, matched by position (nested tables are skipped); otherwise the
    cells keep ``Table Contents``. Only paragraphs still in ``Table Contents`` change, so a
    ``<th>`` or a heading the content asked for is kept. The writes are untracked, like the
    other post-import fixes, and Reject All removes the new table.
    """
    with ControllerLock(model), record_changes.record_changes(model, False):
        for new_name, old_name in pairs:
            if old_name not in existing_names:
                continue
            old_tbl, new_tbl = tables_obj.getByName(old_name), tables_obj.getByName(new_name)
            cell_names = new_tbl.getCellNames()
            if cell_names != old_tbl.getCellNames():
                continue
            for cell_name in cell_names:
                old_paras = cell_paragraphs(old_tbl.getCellByName(cell_name))
                new_paras = cell_paragraphs(new_tbl.getCellByName(cell_name))
                if len(new_paras) != len(old_paras):
                    continue
                for para, old_para in zip(new_paras, old_paras):
                    style = old_para.getPropertyValue("ParaStyleName")
                    if style != TD_PARA_STYLE and para.getPropertyValue("ParaStyleName") == TD_PARA_STYLE:
                        _set_para_style_preserving_direct_char(model, para, style)


def restore_table_names(
    tables_obj: Any,
    pairs: Sequence[tuple[str, str]],
    existing_names: frozenset[str],
) -> None:
    """Rename newly imported tables back to their replaced names from ``imported_table_pairs``.

    Tool calls, cross-references, and charts (``ChartTableName``, ``unotbl.cxx:3035-3042``)
    refer to a table by name, whereas HTML import always mints a new ``TableN``. Matching is
    by position in document order, so reordering tables moves the names with the positions.
    """
    rename_pairs = [
        (cur, target)
        for cur, target in pairs
        if cur != target and target not in existing_names
    ]
    if not rename_pairs:
        return
    # Stage every rename through a temporary name so swapped default names (e.g. Table2, Table1)
    # never collide in SwXTextTable::setName (unotbl.cxx:3016-3024). Each table object is held
    # across both renames: SwXTextTable::setName renames its frame format in place, so the object
    # stays bound to the table.
    staged: list[tuple[Any, str, str]] = []
    for cur, target in rename_pairs:
        tbl = tables_obj.getByName(cur)
        tmp = f"__wa_tbl_{uuid.uuid4().hex[:8]}"
        if uno_write(lambda: tbl.setName(tmp)):
            staged.append((tbl, target, cur))
    refused: list[Any] = []
    taken: set[str] = set()
    for tbl, target, _cur in staged:
        if uno_write(lambda: tbl.setName(target)):
            taken.add(target)
        else:
            refused.append(tbl)
    # SwXTextTable::setName refuses names with '.' or a space (unotbl.cxx:3006-3010),
    # which ODF files and the Table Properties dialog allow, and an earlier target may have
    # taken the refused table's own import name, so assign any remaining free import name
    # instead of leaving the temporary name in the document.
    free = [cur for _tbl, _target, cur in staged if cur not in taken]
    for tbl, name in zip(refused, free):
        uno_write(lambda: tbl.setName(name))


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


def capture_absorb_style_stamp(model: Any, cursor: Any) -> tuple[str | None, dict[str, Any]]:
    """Style name and style-borne attributes ``SwHTMLParser::CallParser`` will stamp onto imported blocks.

    ``SwHTMLParser::CallParser`` / ``SetTextCollAttrs`` (``sw/source/filter/html/swhtml.cxx:570-596``,
    ``:4835-4856``) splits the target node twice and captures ``GetParaAttr`` from the split node's
    style (``FollowStyle`` when splitting at paragraph end, ``ndtxt.cxx:3218-3221``). Any attribute
    set in that style chain whose value differs from an imported block's own style lands as direct
    formatting. Empty absorb paragraphs are already reset to ``Standard`` by
    ``drop_absorb_paragraph_props``; this post-import guard covers targets where no reset can run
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
        names = supported_para_names(cursor, supported_para_names(style, STAMPED_STYLE_PROPS))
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


# SwHTMLParser::AppendTextNode and SwHTMLParser::AddParSpace (sw/source/filter/html/swhtml.cxx)
# give an imported paragraph whose bottom margin is 0 a direct HTML_PARSPACE bottom margin
# (5 mm, sw/source/filter/html/wrthtml.hxx), which is 499 in 1/100 mm. Writer stores
# RES_UL_SPACE in twips, so any 0.5 cm bottom margin (including inline CSS 0.5cm / 5mm) also
# reads 499; only imported paragraphs are walked for that reason.
_HTML_PARSPACE = 499


def _paragraph_starts(text_obj: Any, start: Any, end: Any | None) -> Iterator[Any]:
    """Yield one cursor per paragraph from *start*'s paragraph up to, not including, *end*'s.

    With ``end=None`` it walks to the end of *text_obj*.
    """
    try:
        walk_cur = text_obj.createTextCursorByRange(start.getStart())
        walk_cur.gotoStartOfParagraph(False)
    except Exception as exc:
        reraise_if_disposed(exc)
        return
    while True:
        try:
            if end is not None and text_obj.compareRegionStarts(walk_cur.getStart(), end) != 1:
                break
        except Exception as exc:
            reraise_if_disposed(exc)
            break
        yield walk_cur
        try:
            if not walk_cur.gotoNextParagraph(False):
                break
        except Exception as exc:
            reraise_if_disposed(exc)
            break


def _clear_one_html_paragraph_space(
    fam: Any, element_names: frozenset[str], para: Any
) -> None:
    if para.getPropertyState("ParaBottomMargin").value != "DIRECT_VALUE":
        return
    p_style_name = uno_read(lambda: para.getPropertyValue("ParaStyleName"), None)
    if p_style_name not in element_names:
        return
    style = fam.getByName(p_style_name)
    if style.getPropertyValue("ParaBottomMargin") == _HTML_PARSPACE:
        return
    reset_para_props_preserving_siblings(
        para,
        ("ParaBottomMargin",),
        should_keep=lambda sib, val: val != style.getPropertyValue(sib),
    )


_HTML_INDENT_PROPS = ("ParaLeftMargin", "ParaRightMargin", "ParaFirstLineIndent")
# The paragraph styles that <h1> to <h6> arrive in.
_HTML_HEADING_STYLES = frozenset(f"Heading {level}" for level in range(1, 7))
# Styles whose direct zero indents the HTML import writes; Text body is the style <p> and <li> arrive in.
_HTML_INDENT_STYLES = _HTML_HEADING_STYLES | {"Text body"}


def _zero_direct_indents(para: Any, props: Sequence[str]) -> frozenset[str]:
    """Return the names in *props* set directly to ``0`` on *para*."""
    return frozenset(
        name for name, val in direct_para_values(para, props).items() if val == 0
    )


def _reset_zero_indents(para: Any, skip: frozenset[str]) -> None:
    """Reset direct zero indents that StarWriter writes onto headings and ``Text body``.

    ``SwHTMLParser::InsertAttrs`` (``sw/source/filter/html/htmlctxt.cxx:611-675``) writes all
    three indent items directly from the HTML context stack (``0, 0, 0`` when no context indent
    is set) for any inline ``style`` attribute, and ``SwHTMLParser::SetTextCollAttrs``
    (``sw/source/filter/html/swhtml.cxx:4858-4895``) does the same when a style's indents differ
    from those defaults. For ``<p>`` without ``class``, ``NewPara``
    (``sw/source/filter/html/swhtml.cxx:4013-4044``) passes no context, so ``Text body``'s
    indents are never loaded. Indents named in *skip* (from inline ``style`` or the import
    target paragraph's own direct zeros) are kept; ``data-lo-para`` indents are written
    afterwards and still win.
    """
    props = tuple(name for name in _HTML_INDENT_PROPS if name not in skip)
    if not props:
        return
    zero = _zero_direct_indents(para, props)
    if zero:
        reset_properties_to_default(para, zero)


def clear_html_paragraph_space(
    model: Any,
    text_obj: Any,
    start: Any,
    end: Any | None,
    records: Sequence[html_import_styles.BlockRecord],
    first_skip: frozenset[str],
) -> None:
    """Reset the 0.5 cm bottom margin and zero indents that LibreOffice's HTML import adds.

    LibreOffice gives an imported paragraph whose style has no bottom margin a direct 499 (0.5 cm)
    ``ParaBottomMargin``; resetting it lets each imported paragraph (for example a Word heading)
    show its style's spacing. Because Writer stores twips, any 0.5 cm bottom margin also reads 499
    and is reset. A direct top margin that differs from the style is kept. For styles in
    ``_HTML_INDENT_STYLES`` (``Heading 1``–``Heading 6`` and ``Text body``), direct zero left,
    right, and first-line indents not declared in *records*' ``inline_para_props`` (nor in
    *first_skip* for the first walked paragraph, carrying the target paragraph's own direct
    zeros) are reset too. ``data-lo-para`` margins and host restores are written afterwards and
    win.
    """
    fam, element_names = _paragraph_style_family(model)
    if not element_names:
        return
    with record_changes.record_changes(model, False):
        for idx, walk_cur in enumerate(_paragraph_starts(text_obj, start, end)):
            is_parspace = walk_cur.getPropertyValue("ParaBottomMargin") == _HTML_PARSPACE
            is_indent_style = walk_cur.getPropertyValue("ParaStyleName") in _HTML_INDENT_STYLES
            if not is_parspace and not is_indent_style:
                continue
            para = paragraph_at(text_obj, walk_cur)
            if para is None:
                continue
            if is_parspace:
                _clear_one_html_paragraph_space(fam, element_names, para)
            if is_indent_style:
                skip = records[idx].inline_para_props if idx < len(records) else frozenset()
                if idx == 0:
                    skip = skip | first_skip
                _reset_zero_indents(para, skip)


def _paragraph_style_family(model: Any) -> tuple[Any, frozenset[str]]:
    """ParagraphStyles family and its names."""
    fam = model.getStyleFamilies().getByName("ParagraphStyles")
    return fam, frozenset(fam.getElementNames())


def clear_html_table_cell_paragraph_space(model: Any, elements: Iterable[Any]) -> None:
    """Reset the HTML import's 499 bottom margin on paragraphs inside tables of *elements*.

    ``_paragraph_starts`` walks only top-level paragraphs, so a header or footer table cell
    would otherwise keep the imported 0.5 cm margin (``SwHTMLParser::AddParSpace``,
    ``sw/source/filter/html/swhtml.cxx``). Nested tables are not walked.
    """
    fam, element_names = _paragraph_style_family(model)
    if not element_names:
        return
    with record_changes.record_changes(model, False):
        for el in elements:
            if not supports_service(el, "com.sun.star.text.TextTable"):
                continue
            for cell_name in el.getCellNames():
                for para in cell_paragraphs(el.getCellByName(cell_name)):
                    if para.getPropertyValue("ParaBottomMargin") == _HTML_PARSPACE:
                        _clear_one_html_paragraph_space(fam, element_names, para)


def _run_char_props(para: Any, names: Sequence[str]) -> list[tuple[Any, dict[str, Any]]]:
    """A cursor over each run of *para* that sets some of *names* itself, with those values.

    Resetting a character property on a paragraph also takes it off the runs in it
    (``SwTextNode::RstTextAttr``). A value on the paragraph alone reads as default on its runs.
    """
    names = tuple(names)
    found: list[tuple[Any, dict[str, Any]]] = []
    for run in iter_elements(para.createEnumeration()) if names else ():
        own = tuple(n for n, st in zip(names, run.getPropertyStates(names)) if st.value == "DIRECT_VALUE")
        if own and run.getString():
            cursor = para.getText().createTextCursorByRange(run)
            found.append((cursor, dict(zip(own, run.getPropertyValues(own)))))
    return found


def clear_stamped_style_attrs(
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
    case: an inline block ``style="..."`` value on a non-empty target that happens to match the
    absorb style's stamped value is also cleared (``data-lo-para`` and top and bottom margins are
    written afterwards and are unaffected).
    """
    if not stamped:
        return
    fam, element_names = _paragraph_style_family(model)
    if not element_names:
        return
    stamped_names = tuple(stamped)
    diff_cache: dict[Any, tuple[tuple[tuple[str, Any], ...], Any]] = {}
    if source_style is not None:
        diff_cache[source_style] = ((), None)
    with record_changes.record_changes(model, False):
        for walk_cur in _paragraph_starts(text_obj, start, end):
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
                    para = paragraph_at(text_obj, walk_cur)
                    if para is not None:
                        diff_names = tuple(name for name, _val in diff_props)
                        to_reset = [
                            name
                            for (name, val), st, cur_val in zip(
                                diff_props,
                                para.getPropertyStates(diff_names),
                                para.getPropertyValues(diff_names),
                            )
                            if st.value == "DIRECT_VALUE" and cur_val == val
                        ]
                        if to_reset:
                            own_runs = _run_char_props(para, [n for n in to_reset if n.startswith("Char")])
                            reset_para_props_preserving_siblings(
                                para,
                                to_reset,
                                should_keep=lambda sib, val: val != p_style.getPropertyValue(sib),
                            )
                            for run, props in own_runs:
                                set_para_props(run, props)


_CHAR_HEIGHT_NAMES = ("CharHeight", "CharHeightAsian", "CharHeightComplex")


def reset_copied_heading_size(
    model: Any,
    text_obj: Any,
    start: Any,
    end: Any,
    records: Sequence[html_import_styles.BlockRecord],
    copied: Mapping[str, Any],
    host_styles: Sequence[html_import_styles.HostStyle | None],
) -> None:
    """Give each imported heading its style's font size instead of the size copied onto it.

    The import sets the size at the insert point, *copied*, directly on every new paragraph
    (``SwHTMLParser::SetTextCollAttrs``, ``sw/source/filter/html/swhtml.cxx``). A size the content
    asks for differs from *copied*, or is marked on its record. Headings are paired in order: as
    many new ones as were replaced (``None`` in *host_styles*) keep the copied size, and any after
    those count as added.
    """
    replaced = sum(host is None for host in host_styles)
    with record_changes.record_changes(model, False):
        for rec, walk_cur in zip(records, _paragraph_starts(text_obj, start, end)):
            if not rec.heading:
                continue
            if replaced:
                replaced -= 1
                continue
            para = paragraph_at(text_obj, walk_cur)
            if para is None:
                continue
            names = [
                name
                for name, state in zip(_CHAR_HEIGHT_NAMES, para.getPropertyStates(_CHAR_HEIGHT_NAMES))
                if state.value == "DIRECT_VALUE" and para.getPropertyValue(name) == copied[name]
            ]
            own_runs = _run_char_props(para, names)
            # A size the heading tag asks for can equal the copied one, and only the paragraph holds it.
            # A size a tag inside asks for is on its run when it differs from the copied one.
            if names and not rec.sized and (own_runs or not rec.sized_inside):
                reset_properties_to_default(para, names)
                for run, props in own_runs:
                    set_para_props(run, props)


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


# Properties that only say something about a colour, keyed to that colour's property.
_COLOR_FLAG_OWNERS = {
    "CharTransparence": "CharColor",
    "CharBackTransparent": "CharBackColor",
    "CharUnderlineHasColor": "CharUnderlineColor",
    "CharOverlineHasColor": "CharOverlineColor",
}


def _drop_orphan_color_flags(props: Mapping[str, Any]) -> dict[str, Any]:
    """*props* without the flags whose colour is not in it.

    Runs that differ in colour can still agree on the flag, and a flag written without its
    colour turns an automatic colour into opaque white.
    """
    return {k: v for k, v in props.items() if k not in _COLOR_FLAG_OWNERS or _COLOR_FLAG_OWNERS[k] in props}


def uniform_direct_char_look(rng: Any) -> tuple[dict[str, Any] | None, frozenset[str]]:
    """Shared direct look of *rng*, plus names that are direct on some run but not shared.

    Uses the same intersection rule as ``_surviving_neighbor_char_props``. Inline
    replaces start the new text from this shared look of the deleted range, so a
    word that is its own run keeps its underline, colour, size and font. A name
    in the mixed set is direct on some deleted run and missing or different on
    another, so the overlay can keep the neighbours' shared value for that group.
    Returns ``(None, frozenset())`` when *rng* holds no text portions (for example
    only a footnote or endnote number): no text was deleted, so there is no look
    to keep and the neighbours' shared look stays untouched.
    """
    span = enumerable_range(rng)
    samples = [_sample_direct_char_props(portion, para=para) for para, portion in _iter_text_runs(span)]
    if not samples:
        return None, frozenset()
    shared = samples[0]
    seen = set(shared)
    for sample in samples[1:]:
        seen.update(sample)
        shared = {k: v for k, v in shared.items() if k in sample and sample[k] == v}
    mixed = frozenset(name for name in seen if name not in shared)
    for k, v in language_at_start(rng).items():
        shared.setdefault(k, v)
    return _drop_orphan_color_flags(shared), mixed


def uniform_direct_char_props(rng: Any) -> dict[str, Any]:
    """The shared look alone, for callers that do not need the mixed names."""
    look = uniform_direct_char_look(rng)[0]
    return language_at_start(rng) if look is None else look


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
    return _drop_orphan_color_flags(shared)


# Direct look that belongs to the replaced run, grouped so a mixed font, colour
# or underline keeps the neighbours' shared value for that group and script.
# Western, Asian and complex-script items are separate in LibreOffice
# (sw/inc/hintids.hxx:215,226,231). Font, size, colour, highlight, background,
# shading and small caps always come from the deleted text. Bold, italic,
# underline, strikethrough, character style and superscript/subscript come from
# it only when old_content and the anchors were plain.
_DELETED_OWN_LOOK = (
    ("CharFont",),
    ("CharHeight",),
    ("CharColor", "CharComplexColor", "CharTransparence"),
    ("CharBack",),
    ("CharHighlight",),
    ("CharCaseMap",),
    ("CharShading",),
)
_DELETED_EMPHASIS_LOOK = (
    ("CharUnderline", "CharWordMode"),
    ("CharWeight",),
    ("CharPosture",),
    ("CharStrikeout",),
    ("CharStyleName",),
    ("CharEscapement", "CharAutoEscapement"),
)


def _look_group_script(
    name: str, groups: Sequence[tuple[str, ...]]
) -> tuple[int, str] | None:
    """The look group and script of *name*, or None when *name* is not in any group.

    Names ending in ``Asian`` or ``Complex`` mix only with the same script.
    ``CharComplexColor`` ends in ``Color``, so it stays with the colours.
    """
    script = "Asian" if name.endswith("Asian") else "Complex" if name.endswith("Complex") else ""
    for index, group in enumerate(groups):
        if any(name.startswith(prefix) for prefix in group):
            return index, script
    return None


def keep_deleted_inline_char_props(
    neighbor_keep: Mapping[str, Any],
    deleted_keep: Mapping[str, Any],
    *,
    keep_deleted_emphasis: bool,
    mixed_names: Collection[str] = (),
) -> dict[str, Any]:
    """Neighbour look, with the deleted range's own character look written over it.

    Properties the new HTML sets stay on the imported runs; this dict is only
    applied where the import left a property at its default. *keep_deleted_emphasis*
    is false when ``old_content`` or an anchor had HTML tags, so ``<b>two</b>`` to
    ``<i>two</i>`` stays italic rather than bold-italic. A group that is mixed on
    the deleted runs for one script keeps the neighbours' shared value for that
    script.
    """
    groups = _DELETED_OWN_LOOK + (_DELETED_EMPHASIS_LOOK if keep_deleted_emphasis else ())
    # CharComplexColor reads never compare equal through PyUNO
    # (docs/writer/html-style-model-plan.md), so two deleted runs always look mixed
    # on that name. Counting it would drop a shared red when only the underline differs.
    mixed = {
        _look_group_script(name, groups) for name in mixed_names if name != "CharComplexColor"
    }
    mixed.add(None)
    kept = {k: v for k, v in neighbor_keep.items() if _look_group_script(k, groups) in mixed}
    kept.update({k: v for k, v in deleted_keep.items() if _look_group_script(k, groups) not in mixed})
    return kept


def _char_style_props(model: Any, style_names: Sequence[str], names: Sequence[str]) -> set[str]:
    """The entries of *names* that any of the character styles *style_names* sets itself.

    Tags such as ``<code>``, ``<strong>`` and ``<em>`` get font, weight or posture from a
    character style, which a text portion's ``getPropertyStates`` does not report as direct.
    Nested tags leave every style on ``CharStyleNames``; ``CharStyleName`` names only the last.
    A text run has names a character style lacks, so each style is asked only for the names
    it has (``SwXStyle::getPropertyStates``, ``sw/source/core/unocore/unostyle.cxx:2641-2642``).
    """
    if not style_names or not names:
        return set()
    found: set[str] = set()
    families = model.getStyleFamilies().getByName("CharacterStyles")
    for style_name in style_names:
        style = families.getByName(style_name)
        keep_style_alive(style)
        info = style.getPropertySetInfo()
        wanted = tuple(name for name in names if info.hasPropertyByName(name))
        found.update(
            name
            for name, state in zip(wanted, style.getPropertyStates(wanted))
            if state.value == "DIRECT_VALUE"
        )
    return found


def _apply_missing_char_props(
    model: Any,
    text_obj: Any,
    start: Any,
    end: Any,
    props: Mapping[str, Any],
    *,
    keep_heading_size: bool = False,
) -> None:
    """Apply host-inherited *props* to imported text portions that carry no direct override for them.

    With *keep_heading_size*, a heading that lies wholly between *start* and *end* takes no size.
    """
    non_lang = {k: v for k, v in props.items() if not k.startswith("CharLocale")}
    # CharColor carries the alpha. Writing CharTransparence too would put the 100 of an automatic
    # colour onto a link's own blue, which DOCX saves as invisible text.
    if "CharColor" in non_lang:
        non_lang.pop("CharTransparence", None)
    if not non_lang:
        return
    try:
        span = text_obj.createTextCursorByRange(start.getStart())
        span.gotoRange(end.getStart(), True)
        if not span.getString():
            return
        prev_para: Any = None
        names: dict[str, Any] = non_lang
        for para, portion in _iter_text_runs(span, start, end):
            if para is not prev_para:
                prev_para = para
                names = non_lang
                if (
                    keep_heading_size
                    and para.getPropertyValue("ParaStyleName") in _HTML_HEADING_STYLES
                    and text_obj.compareRegionStarts(para.getAnchor(), start) != 1
                    and text_obj.compareRegionEnds(para.getAnchor(), end) != -1
                ):
                    names = {name: value for name, value in non_lang.items() if name not in _CHAR_HEIGHT_NAMES}
            # All states are read before any write: several Char* names can share one item,
            # and setting one makes the others direct. The font name, family, charset and
            # pitch are one SvxFontItem (editeng/source/items/textitem.cxx), so writing the
            # family first would leave the name at the paragraph style's font.
            keys = tuple(names)
            states = portion.getPropertyStates(keys)
            # CharStyleNames is void when the text node has no attributes
            # (FN_UNO_CHARFMT_SEQUENCE, sw/source/core/unocore/unocrsrhelper.cxx:744-750).
            # The old text's own style must not win over direct changes made on top of it.
            own_style = names.get("CharStyleName")
            style_props = _char_style_props(
                model,
                tuple(
                    style_name
                    for style_name in (portion.getPropertyValue("CharStyleNames") or ())
                    if style_name != own_style
                ),
                keys,
            )
            # DrawBackBrush paints CharHighlight when it is set and only then CharBackColor
            # (sw/source/core/text/inftxt.cxx:1329-1337). The import leaves CharBackColor
            # direct for a new background and for background-color:transparent.
            skip_highlight = (
                "CharHighlight" in names
                and portion.getPropertyState("CharBackColor").value == "DIRECT_VALUE"
            )
            for name, state in zip(keys, states):
                if name == "CharHighlight" and skip_highlight:
                    continue
                if (
                    state.value != "DIRECT_VALUE"
                    and name not in style_props
                    and portion.getPropertyValue(name) != names[name]
                ):
                    portion.setPropertyValue(name, names[name])
    except Exception as exc:
        reraise_if_disposed(exc)
        log.exception("apply surviving neighbor char props failed")


# LibreOffice Undo bug: https://github.com/KeithCu/EngineBugs/issues/37
def _isolate_marker_char_formatting(model: Any, span: Any, keep: Mapping[str, Any]) -> None:
    """Match *span* to *keep* and clear extra run formatting without losing paragraph ``Char*`` on Undo.

    ``setPropertiesToDefault`` on a partial paragraph calls ``SwTextNode::FormatToTextAttr``
    (``sw/source/core/doc/docfmt.cxx:369-383``). When the paragraph node itself holds direct
    ``Char*`` items (``aCharFormatSetRange``, ``sw/source/core/txtnode/thints.cxx:2575``), that
    helper clears them via ``ClearItemsFromAttrSet`` (``sw/source/core/docnode/node.cxx:1787``)
    without notifying ``SwRegHistory``, so undoing a preceding delete loses the paragraph's font
    and size. In that case, write each differing property directly onto *span* instead of calling
    ``setPropertiesToDefault``: ``"Standard"`` maps to the default character style in every UI
    language (``SwStyleNameMapper::FillUIName``, ``sw/source/core/doc/SwStyleNameMapper.cxx:311-312``),
    which ``SwTextNode::SetAttr`` turns into ``RstTextAttr`` for ``RES_TXTATR_CHARFMT``
    (``sw/source/core/txtnode/thints.cxx:2006-2011``), and other direct run properties take the
    paragraph node, paragraph style, or pool default value. When the paragraph node holds no
    direct ``Char*`` items, ``FormatToTextAttr`` is a no-op and ``reset_direct_char_formatting``
    avoids leaving zero-length autoformat hints at the markers.
    """
    raw_names = writable_char_names(span)
    assert raw_names is not None
    names = tuple(n for n in raw_names if n not in _SKIP_DIRECT_CHAR_PROPS)
    para = next(iter_elements(span.createEnumeration()))
    para_states = para.getPropertyStates(names)
    if not any(st.value == "DIRECT_VALUE" for st in para_states):
        reset_direct_char_formatting(span, keep)
        return

    # Applying a character style removes the direct attributes that style also sets
    # (SwpHints::BuildPortions, sw/source/core/txtnode/thints.cxx:817-853), so a kept style is
    # set even when the markers already have it. Otherwise a direct value from the neighbouring
    # text would stay on top of the style.
    want_style = keep.get("CharStyleName") or "Standard"
    if want_style != "Standard" or span.getPropertyValue("CharStyleName") or span.getPropertyValue("CharStyleNames"):
        span.setPropertyValue("CharStyleName", want_style)

    p_style = model.getStyleFamilies().getByName("ParagraphStyles").getByName(
        span.getPropertyValue("ParaStyleName")
    )
    keep_style_alive(p_style)
    style_info = p_style.getPropertySetInfo()
    span_states = span.getPropertyStates(names)
    defaults = span.getPropertyDefaults(names)

    for name, ss, ps, default_val in zip(names, span_states, para_states, defaults):
        if name == "CharStyleName":
            continue
        if name in keep:
            target = keep[name]
        elif ss.value == "DIRECT_VALUE":
            if ps.value == "DIRECT_VALUE":
                target = para.getPropertyValue(name)
            elif style_info.hasPropertyByName(name):
                target = p_style.getPropertyValue(name)
            else:
                target = default_val
        else:
            continue
        if target is not None and span.getPropertyValue(name) != target:
            span.setPropertyValue(name, target)


@final
class IsolateInlineImportCursor:
    """Bracket *cursor* with two markers matching surviving neighbours so HTML import does not inherit run formatting.

    ``SwTextNode::EraseText`` (``sw/source/core/txtnode/ndtxt.cxx:2905-2926``) keeps an empty
    autoformat hint when a deletion ends on a formatted run, and ``SwHTMLParser::CallParser``
    (``sw/source/filter/html/swhtml.cxx:570-596``) reads ``GetParaAttr`` at the split point,
    spreading bold or italic onto plain text in the imported fragment. Resetting a collapsed
    cursor expands to the surrounding word or URL (``SwDoc::ResetAttrs``,
    ``sw/source/core/doc/docfmt.cxx:280-325``), and resetting a partial paragraph with
    ``setPropertiesToDefault`` loses paragraph-node ``Char*`` attributes across Undo, so a
    2-char non-collapsed selection is matched to the kept direct look by direct property writes
    instead, applied to un-overridden imported runs, and both markers are removed afterward.
    *deleted_keep* is the uniform direct look of the deleted range: a partial-paragraph replace
    writes its own character look over the neighbour intersection, and a deletion that emptied
    the whole paragraph uses it alone with no markers. *deleted_mixed* names properties that
    the deleted runs do not share, so those groups keep the neighbour look for that script.
    *keep_deleted_emphasis* is false when ``old_content`` or an anchor had HTML tags, so bold,
    italic, underline, strikethrough, character style and superscript/subscript then stay with
    the neighbour rule.
    Implemented as a class rather than ``@contextmanager`` because generator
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
        deleted_mixed: Collection[str] = (),
        keep_deleted_emphasis: bool = True,
    ) -> None:
        self._model = model
        self._text_obj = text_obj
        self._cursor = cursor
        self._deleted_keep = deleted_keep
        self._deleted_mixed = deleted_mixed
        self._keep_deleted_emphasis = keep_deleted_emphasis
        self._mode = "noop"
        self._keep: Mapping[str, Any] = {}
        self._left_anchor: Any = None
        self._right_mark: Any = None

    def __enter__(self) -> IsolateInlineImportCursor:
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
            self._left_anchor = insert_start_anchor(self._text_obj, self._cursor)
            reset_direct_char_formatting(self._cursor, self._keep)
            return self
        self._mode = "bracket"
        self._keep = _surviving_neighbor_char_props(self._text_obj, self._cursor)
        if self._deleted_keep is not None:
            self._keep = keep_deleted_inline_char_props(
                self._keep,
                self._deleted_keep,
                keep_deleted_emphasis=self._keep_deleted_emphasis,
                mixed_names=self._deleted_mixed,
            )
        self._left_anchor = insert_start_anchor(self._text_obj, self._cursor)
        self._text_obj.insertString(self._cursor, "\u200b\u200b", False)
        span = self._text_obj.createTextCursorByRange(self._cursor.getEnd())
        span.goLeft(2, True)
        _isolate_marker_char_formatting(self._model, span, self._keep)
        right_mark = self._text_obj.createTextCursorByRange(span.getEnd())
        right_mark.goLeft(1, True)
        self._right_mark = right_mark
        self._cursor.gotoRange(right_mark.getStart(), False)
        return self

    @property
    def keep(self) -> Mapping[str, Any] | None:
        """Direct character properties kept around the cursor in ``"bracket"`` mode, or ``None``."""
        return self._keep if self._mode == "bracket" else None

    @property
    def right_mark(self) -> Any:
        """Range spanning the trailing ``\\u200b`` bracket marker, or ``None``."""
        return self._right_mark

    def __exit__(self, exc_type: Any, _exc: Any, _tb: Any) -> None:
        if self._mode == "empty":
            if exc_type is None:
                start = insert_start_from_anchor(self._text_obj, self._left_anchor, self._cursor)
                _apply_missing_char_props(self._model, self._text_obj, start, self._cursor, self._keep)
            return
        if self._mode != "bracket":
            return
        try:
            if exc_type is None:
                left_pos = insert_start_from_anchor(self._text_obj, self._left_anchor, self._cursor)
                left_end = self._text_obj.createTextCursorByRange(left_pos.getStart())
                if left_end.goRight(1, True) and left_end.getString() == "\u200b":
                    left_end.collapseToEnd()
                    _apply_missing_char_props(
                        self._model,
                        self._text_obj,
                        left_end,
                        self._right_mark,
                        self._keep,
                        keep_heading_size=True,
                    )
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
        left_pos = insert_start_from_anchor(self._text_obj, self._left_anchor, self._cursor)
        left_mark = self._text_obj.createTextCursorByRange(left_pos.getStart())
        if left_mark.goRight(1, True) and left_mark.getString() == "\u200b":
            _remove_marker_keeping_point_bookmarks(self._model, self._text_obj, left_mark)

    def _remove_right_marker(self) -> None:
        if self._right_mark is not None and self._right_mark.getString() == "\u200b":
            _remove_marker_keeping_point_bookmarks(self._model, self._text_obj, self._right_mark)


def _remove_marker_keeping_point_bookmarks(model: Any, text_obj: Any, mark: Any) -> None:
    """Delete a ``\\u200b`` isolation marker without losing point bookmarks at its start.

    ``MarkManager::isDeleteMark`` (``sw/source/core/doc/docbm.cxx:975-1046``) treats a collapsed
    bookmark at the start of a deleted range as inside it. The marker's whole paragraph is read
    because a clipped enumeration shifts right past supplementary-plane characters earlier in
    the paragraph (``lcl_CreatePortions``, ``sw/source/core/unocore/unoportenum.cxx:1361``),
    the same bug ``format_preserving_replace._replace_untracked_astral_clipped`` works around.
    """
    names = [
        portion.getPropertyValue("Bookmark").getName()
        for para in iter_elements(paragraph_cursor(text_obj, mark).createEnumeration())
        for portion, ptype in iter_portions(para.createEnumeration())
        if ptype == "Bookmark"
        and bookmark_portion_kind(portion) == "point"
        and text_obj.compareRegionStarts(portion.getStart(), mark.getStart()) == 0
    ]
    mark.setString("")
    for name in names:
        attach_bookmark(model, text_obj, mark, None, name)


def cursor_in_list(cursor: Any) -> bool:
    """True when *cursor*'s paragraph belongs to a non-Outline numbering rule."""
    return is_list_rule(uno_read(lambda: cursor.getPropertyValue("NumberingStyleName"), ""))


_CSS_CHAR_PROPERTIES = {
    "font-size": "CharHeight",
    "font-family": "CharFontName",
    "font-weight": "CharWeight",
    "font-style": "CharPosture",
    "color": "CharColor",
}


def _inherited_char_names(cursor: Any, html: str) -> frozenset[str]:
    """Character properties an import of *html* copies from *cursor*, where text or paragraph sets them directly.

    A property that *html* sets somewhere is left out: once imported, its value looks the same as a copied one.
    """
    direct: set[str] = set()
    for rng in (cursor, *iter_elements(cursor.createEnumeration())):
        names = tuple(writable_char_names(rng) or ())
        direct.update(name for name, state in zip(names, rng.getPropertyStates(names)) if state.value == "DIRECT_VALUE")
    asked = tuple(prop for css, prop in _CSS_CHAR_PROPERTIES.items() if f"{css}:" in html)
    return frozenset(name for name in direct if not name.startswith(asked))


# Built-in root paragraph style created in SwDoc::SwDoc (sw/source/core/doc/docnew.cxx:238,
# mpDfltTextFormatColl). It has no character formatting of its own (StyleSheetTable::applyDefaults
# in sw/source/writerfilter/dmapper/StyleSheetTable.cxx:2110 puts Word character defaults on
# m_xTextDefaults, only paragraph defaults on this style), so parking a target here keeps
# SwHTMLParser::CallParser (sw/source/filter/html/swhtml.cxx) from stamping character attributes
# onto imported runs. Root-set paragraph defaults are cleared via _root_style_stamp.
_ROOT_PARA_STYLE = "Paragraph style"


def _direct_char_names(para: Any) -> tuple[str, ...]:
    """Character properties of *para* that a paragraph style change has to carry over."""
    return tuple(
        n
        for n in writable_char_names(para) or ()
        if n not in SKIP_CHAR_STYLE_NAME_PROPS
    )


_BOLD_WEIGHT_PROPS = ("CharWeight", "CharWeightAsian", "CharWeightComplex")


def starts_with_char_formatting(cursor: Any) -> bool:
    """True when *cursor* sits at offset 0 of a non-empty paragraph starting with bold or a character style.

    Inserting block HTML directly at offset 0 makes ``SwHTMLParser::CallParser``
    (``sw/source/filter/html/swhtml.cxx:571-595``) copy direct character attributes at offset 0
    into ``m_pTargetCharAttrs`` (stamped onto every imported paragraph by ``SetTextCollAttrs``,
    ``:4835-4856``) and carry a starting character style (such as ``Strong Emphasis``) across
    ``SplitContentNode`` / ``CutText`` (``sw/source/core/txtnode/ndtxt.cxx:642``) onto the first
    imported paragraph. Uniform direct font/size (such as a monospace paragraph) is left alone
    so callers that inherit those keep doing so. Checking both the collapsed cursor (which
    sees run-level formatting even inside a content control or field) and the paragraph (which
    catches direct bold promoted to the paragraph node) covers both cases.
    """
    if not (cursor.isCollapsed() and cursor.isStartOfParagraph() and not cursor.isEndOfParagraph()):
        return False
    char_style = cursor.getPropertyValue("CharStyleName")
    if char_style and char_style != "Default Character Style":
        return True
    para = paragraph_at(cursor.getText(), cursor)
    if para is None:
        return False
    for target in (cursor, para):
        names = supported_para_names(target, _BOLD_WEIGHT_PROPS)
        if names and any(
            st.value == "DIRECT_VALUE" and float(val) > 100.0
            for st, val in zip(target.getPropertyStates(names), target.getPropertyValues(names))
        ):
            return True
    return False


def set_style_keeping_direct(model: Any, cursor: Any, style: str) -> None:
    """Switch *cursor*'s paragraph to *style* while preserving direct character and paragraph attributes.

    Changing ``ParaStyleName`` runs ``lcl_RstAttr`` (``sw/source/core/doc/docfmt.cxx:101``),
    which clears direct character and paragraph formatting on the node; capture and reapply both
    untracked so caller-preserved formatting survives the temporary style switch. It also drops
    a numbering turned off on the paragraph (an empty ``NumberingStyleName``) and the number's
    own formatting (``ListAutoFormat``), which would renumber later paragraphs for good.
    Those two are written back only when the paragraph has content.
    """
    # An import into an empty paragraph starts in it, so its first block would inherit the two.
    has_content = not cursor.isEndOfParagraph()
    para = cast("Any", paragraph_at(cursor.getText(), cursor))  # a cursor is always in a paragraph
    chars = _direct_char_names(para)
    unnumbered = (
        para.getPropertyState("NumberingStyleName").value == "DIRECT_VALUE"
        and not para.getPropertyValue("NumberingStyleName")
    )
    list_format = para.getPropertyValue("ListAutoFormat")
    para_names = supported_para_names(para, (*ABSORB_PARA_PROPERTIES, "ParaInteropGrabBag"))
    kept = direct_para_values(para, (*chars, *para_names))
    # ParaBackColor reads a gradient, hatch, bitmap or transparent fill as one colour; the Fill* names keep it.
    kept.pop("ParaBackColor", None)
    fill = direct_para_values(para, supported_para_names(para, PARA_FILL_PROPERTIES))
    # SvxBoxItem::QueryValue (editeng/source/items/frmitems.cxx) returns None for
    # Char*BorderComplexColor on sides that have no border line, and XFillBitmapItem::QueryValue
    # (MID_BITMAP, svx/source/xoutdev/xattrbmp.cxx:200-209) returns an empty XBitmap (None) for
    # an empty bitmap item; writing None back raises IllegalArgumentException. Drop None entries
    # here because the matching Char*Border property already carries the borderless side.
    kept = {n: v for n, v in kept.items() if v is not None}
    fill = {n: v for n, v in fill.items() if v is not None}
    # Writing a character property on the paragraph also takes it off the runs that override it.
    own_runs = _run_char_props(para, [n for n in chars if n in kept])
    with record_changes.record_changes(model, False):
        cursor.setPropertyValue("ParaStyleName", style)
        set_para_props(para, kept)
        set_para_props(para, fill)
        for run, props in own_runs:
            set_para_props(run, props)
        if has_content and unnumbered:
            para.setPropertyValue("NumberingStyleName", "")
        # Last, so the character writes above cannot restyle the number. LibreOffice's Redo does not
        # repeat this write (SwXTextCursor sets the node attribute directly, unoobj.cxx:566), so
        # Undo then Redo leaves the number plain until the next Undo; that is accepted.
        if has_content and list_format:
            set_para_props(para, {"ListAutoFormat": list_format})


def _use_unstyled_target(model: Any, cursor: Any) -> tuple[str, str] | None:
    """Park the paragraph at *cursor* in ``_ROOT_PARA_STYLE`` when its stamp source sets character formatting.

    ``SwHTMLParser::CallParser`` (``sw/source/filter/html/swhtml.cxx:563-598``) splits the target
    node twice and collects the target's character attributes, including those from its style.
    ``SetTextCollAttrs`` (``swhtml.cxx:4648``, ``:4835-4856``) stamps them onto imported blocks, and
    ``SwpHints::BuildPortions`` (``sw/source/core/txtnode/thints.cxx:894-914``, ``:928-967``) omits
    run formatting that matches those stamped paragraph attributes, so bold content put before a
    bold heading would come out plain. An empty target stamps with the style two ``FollowStyle``
    hops away (``SwTextNode::MakeNewTextNode``, ``sw/source/core/txtnode/ndtxt.cxx:3117``), while a
    target with text keeps its own style.
    Only a collapsed cursor at paragraph start is handled. An empty target that restarts
    numbering is skipped so switching styles does not disturb restart state. Two numbered targets
    with text are skipped too, and bold is lost there, because the style change would damage
    their number: one at another list level than its style's outline level
    (``SwTextNode::ChgTextCollUpdateNum``, ``ndtxt.cxx:1674``), and one with character formatting
    on the whole paragraph plus a character style or link (``SwTextNode::SetAttr``,
    ``sw/source/core/txtnode/thints.cxx:1951``, puts the value back on the runs, not the number).
    Returns ``(host_style, tail_style)`` when parked, where ``tail_style`` is the style to give
    the target back, or ``None``.
    """
    if not cursor.isStartOfParagraph() or not cursor.isCollapsed():
        return None
    empty = cursor.isEndOfParagraph()
    if empty and cursor.getPropertyValue("ParaIsNumberingRestart"):
        return None
    styles = model.getStyleFamilies().getByName("ParagraphStyles")
    host_style = cursor.getPropertyValue("ParaStyleName")
    tail_style = host_style
    for _hop in range(2 if empty else 0):
        tail_style = styles.getByName(tail_style).getPropertyValue("FollowStyle")
    tail = styles.getByName(tail_style)
    if not _style_chain_direct_names(
        styles,
        tail,
        tuple(writable_char_names(tail) or ()),
        frozenset(styles.getElementNames()),
    ):
        return None
    if not empty and cursor.getPropertyValue("NumberingStyleName"):
        outline_level = tail.getPropertyValue("OutlineLevel")
        if outline_level and cursor.getPropertyValue("NumberingLevel") != outline_level - 1:
            return None
        para = cast("Any", paragraph_at(cursor.getText(), cursor))
        if direct_para_values(para, _direct_char_names(para)) and any(
            run.getPropertyValue("CharStyleName") or run.getPropertyValue("HyperLinkURL")
            for run in iter_elements(para.createEnumeration())
        ):
            return None
    set_style_keeping_direct(model, cursor, _ROOT_PARA_STYLE)
    return host_style, tail_style


def _root_style_stamp(model: Any, cursor: Any) -> dict[str, Any]:
    """Direct ``STAMPED_STYLE_PROPS`` set on ``_ROOT_PARA_STYLE`` that *cursor* does not override."""
    root = model.getStyleFamilies().getByName("ParagraphStyles").getByName(_ROOT_PARA_STYLE)
    names = supported_para_names(cursor, supported_para_names(root, STAMPED_STYLE_PROPS))
    states = zip(names, root.getPropertyStates(names), cursor.getPropertyStates(names))
    hit = tuple(
        n
        for n, in_root, on_cursor in states
        if in_root.value == "DIRECT_VALUE" and on_cursor.value != "DIRECT_VALUE"
    )
    return dict(zip(hit, root.getPropertyValues(hit))) if hit else {}


def _restore_unstyled_target(model: Any, text_obj: Any, start: Any, end: Any, style: str) -> None:
    """Restore *style* on any paragraph in [*start*, *end*] still parked in ``_ROOT_PARA_STYLE``."""
    # Chain lazily: _paragraph_starts reuses one mutable cursor across yields.
    for cur in itertools.chain(
        _paragraph_starts(text_obj, start, end),
        (text_obj.createTextCursorByRange(end.getStart()),),
    ):
        if cur.getPropertyValue("ParaStyleName") == _ROOT_PARA_STYLE:
            set_style_keeping_direct(model, cur, style)


_BODY_OPEN_RE = re.compile(r"<body\b[^>]*>", re.IGNORECASE)
_LEADING_WRAPPERS = (
    r"(?:\s|<!--(?:(?!-->)[\s\S])*-->"
    r"|</?(?:div|section|article|main|aside|nav|header|footer|blockquote|center|figure|form|address|span|font|a|b|i|u|em|strong)\b[^>]*>)*"
)
_LEADING_LIST_RE = re.compile(_LEADING_WRAPPERS + r"<(?:ul|ol|menu|li)(?=[\s/>])", re.IGNORECASE)
_LEADING_UNGUARDED_RE = re.compile(_LEADING_WRAPPERS + r"<(?:table|hr)(?=[\s/>])", re.IGNORECASE)
_LIST_ITEM_TAG_RE = re.compile(r"<li(?=[\s/>])", re.IGNORECASE)


def _inject_leading_block_guard(
    html: str,
    marker: str,
    *,
    guard_first_block: bool = False,
    keep_list: bool = False,
) -> str | None:
    """Prepend a sacrificial ``<p>marker</p>`` when *html*'s first block carries paragraph attributes.

    ``SwHTMLParser::Continue`` (``sw/source/filter/html/swhtml.cxx:766-807``) joins the empty
    split node ``m_pSttNdIdx`` onto the first imported paragraph via ``SwTextNode::JoinNext``
    after switching ``m_pSttNdIdx``'s style via ``ChgFormatColl``. When that split node holds
    any direct attribute differing from its style — either inherited from a formatted target
    paragraph or written by ``SwTextNode::ChgTextCollUpdateNum`` (``ndtxt.cxx:1688``,
    ``SetAttrListLevel``) for a heading style — ``SwTextNode::CutImpl``
    (``sw/source/core/txtnode/ndtxt.cxx:2629-2696``) copies only character attributes and drops
    all paragraph attributes of the first imported block (margins, indent, line height, borders,
    page breaks, and list numbering). Putting a non-empty paragraph ahead of the block forces
    StarWriter to open a fresh node for the real first block instead of reusing the joined node,
    while leaving target attributes intact so intended inheritance (such as ``target="end"``
    font continuation) still reaches the imported blocks and ``before``/``beginning`` anchors
    stay untouched.

    Guards a leading list containing ``<li>`` unless *keep_list* is True, or a non-list leading
    block when *guard_first_block* is True (decided once by ``extract_block_lo_styles``) unless
    the body opens with ``<table>`` or ``<hr>`` (tables never join across ``CanJoinNext`` and
    ``<hr>`` makes an empty paragraph that ``sw_GetJoinFlags`` would not keep).
    """
    body = _BODY_OPEN_RE.search(html)
    pos = body.end() if body is not None else 0
    if _LEADING_LIST_RE.match(html, pos) is not None:
        if keep_list or _LIST_ITEM_TAG_RE.search(html, pos) is None:
            return None
        return f"{html[:pos]}<p>{marker}</p>{html[pos:]}"
    if not guard_first_block or _LEADING_UNGUARDED_RE.match(html, pos) is not None:
        return None
    return f"{html[:pos]}<p>{marker}</p>{html[pos:]}"


def _drop_leading_block_guard(
    text_obj: Any,
    start_anchor: Any,
    cursor: Any,
    tail: Any,
    marker: str,
    *,
    keep_list: bool = False,
    keep_old_break: bool = False,
) -> None:
    """Delete the sacrificial leading paragraph added by ``_inject_leading_block_guard``.

    Deleting from offset 0 of the guard to offset 0 of the first imported block keeps that
    block's node and paragraph attributes, but ``sw_JoinText``
    (``sw/source/core/doc/docedt.cxx:385-410``) resets ``RES_BREAK`` and ``RES_PAGEDESC`` on
    the kept node and copies the guard's instead. Any direct break or page style the first
    block imported is therefore saved first and written back afterward so a break asked for
    by the first block survives, and an existing break on the target paragraph stays when the
    first block asked for none. A paragraph holds only one page break that LibreOffice saves
    (ODT export drops ``PAGE_BOTH``, ``XMLFmtBreakBeforePropHdl::exportXML`` and
    ``XMLFmtBreakAfterPropHdl::exportXML`` in ``xmloff/source/style/breakhdl.cxx``), so when
    the two ask for different page breaks, the content's break is written unless
    *keep_old_break* is True (a whole-paragraph replace).

    When *keep_list* is True (for example replacing a list item with ``<p>`` under
    ``keep_layout``), direct list numbering that landed on the guard is restored onto the
    first block if that block has no numbering of its own.
    """
    first = insert_start_from_anchor(text_obj, start_anchor, cursor)
    guard = paragraph_cursor(text_obj, first)
    if guard.getString() != marker:
        raise ToolExecutionError("HTML import could not find the temporary leading block paragraph to remove.")
    brk = text_obj.createTextCursorByRange(guard.getEnd())
    first_break: dict[str, Any] = {}
    guard_num: dict[str, Any] = {}
    if (
        brk.goRight(1, True)
        and brk.getString() in PARAGRAPH_BREAKS
        # Stop at tail so a degenerate import that adds nothing after the guard does not join it
        # into the user's following paragraph.
        and text_obj.compareRegionStarts(brk.getEnd(), tail.getStart()) == 1
    ):
        first_para = paragraph_at(text_obj, brk.getEnd())
        if first_para is not None:
            raw_break = direct_para_values(first_para, ("BreakType", "PageDescName"))
            bt = raw_break.get("BreakType")
            if bt is not None and bt.value != "NONE":
                first_break["BreakType"] = bt
            pd = raw_break.get("PageDescName")
            if isinstance(pd, str) and pd:
                first_break["PageDescName"] = pd
            if keep_list and not first_para.getPropertyValue("NumberingStyleName"):
                guard_num = numbering_format(guard)
        guard.gotoRange(brk.getEnd(), True)
    guard.setString("")
    bt = first_break.get("BreakType")
    if keep_old_break and bt is not None:
        old_bt = guard.getPropertyValue("BreakType").value
        if {bt.value, old_bt} <= {"PAGE_BEFORE", "PAGE_AFTER", "PAGE_BOTH"} and bt.value != old_bt:
            del first_break["BreakType"]
    if first_break:
        set_para_props(guard, first_break)
    if guard_num.get("NumberingStyleName"):
        restore_numbering(guard, guard_num)


_SPLIT_KEEP_PROPS = ("ParaKeepTogether", "ParaSplit")


def capture_split_start_attrs(model: Any, cursor: Any) -> dict[str, Any]:
    """Capture target attributes that ``SwHTMLParser::CallParser`` moves off offset 0.

    Returns ``{}`` when not at a collapsed start of a paragraph. ``SwHTMLParser::CallParser``
    (``sw/source/filter/html/swhtml.cxx:571-574``) splits the target node twice at the insert
    point. ``SwTextNode::SplitContentNode`` and ``SwTextNode::MakeNewTextNode``
    (``sw/source/core/txtnode/ndtxt.cxx:474-476``, ``:3134-3163``, ``:3205-3206``) copy these
    items to the new preceding node and reset or clear them on the original node. Direct
    ``RES_BREAK`` and ``RES_PAGEDESC`` items (``BREAK_CHECK_PROPS``) are captured only when
    Track Changes is not recording, including for an empty paragraph, which an import that
    adds no paragraph (inline markup, or the empty paragraph opened for a bold-start target)
    would otherwise lose; keep, split, and numbering attributes are captured for non-empty
    paragraphs in both recording states because a block insert fills an empty target, so its
    first block should keep them.
    """
    if not cursor.isStartOfParagraph() or not cursor.isCollapsed():
        return {}
    para = next(iter_elements(cursor.createEnumeration()), None)
    target = para if para is not None else cursor
    saved = {} if record_changes.is_recording_changes(model) else direct_para_values(target, BREAK_CHECK_PROPS)
    if cursor.isEndOfParagraph():
        return saved
    for name in _SPLIT_KEEP_PROPS:
        if target.getPropertyState(name).value == "DIRECT_VALUE":
            saved[name] = bool(target.getPropertyValue(name))
    fmt = numbering_format(cursor)
    if fmt.get("NumberingIsNumber") is False:
        saved["NumberingIsNumber"] = False
    if fmt.get("ParaIsNumberingRestart"):
        saved["ParaIsNumberingRestart"] = True
    if "NumberingStartValue" in fmt:
        saved["NumberingStartValue"] = fmt["NumberingStartValue"]
    return saved


def restore_split_start_attrs(
    model: Any,
    text_obj: Any,
    first: Any,
    tail: Any,
    saved: Mapping[str, Any],
    *,
    clear_first: bool,
) -> None:
    """Restore target attributes moved off offset 0 by ``SwHTMLParser::CallParser``'s splits.

    When *clear_first* is True (no sacrificial guard node absorbed the split copies, or
    ``keep_list`` made ``_drop_leading_block_guard`` copy them back from the guard onto the
    first added block) and content was added before *tail*, remove those copies from the first
    imported paragraph so numbering restarts, uncounted flags, and direct keep-with-next /
    keep-lines-together overrides stay on the target paragraph instead of moving to the first
    added block. Each clear checks that the first block still matches the saved value so a
    value that differs from the target's is left alone.

    Direct break and page-style properties (``BREAK_CHECK_PROPS``) are restored on the target
    paragraph only when no paragraph was added before *tail* (inline markup), because an insert
    that adds a paragraph moves the break onto the first added paragraph.
    """
    span = text_obj.createTextCursorByRange(first.getStart())
    span.gotoRange(tail.getStart(), True)
    added_paragraph = not within_one_paragraph(span)
    if clear_first and added_paragraph:
        first_para = paragraph_at(text_obj, first)
        if first_para is not None:
            for name in _SPLIT_KEEP_PROPS:
                if (
                    name in saved
                    and first_para.getPropertyState(name).value == "DIRECT_VALUE"
                    and bool(first_para.getPropertyValue(name)) == saved[name]
                ):
                    first_para.setPropertyToDefault(name)
            if (
                "NumberingStartValue" in saved
                and int(first_para.getPropertyValue("NumberingStartValue")) == saved["NumberingStartValue"]
            ):
                # lcl_SetNodeNumStart (sw/source/core/unocore/unoobj.cxx:314-339) resets the start
                # value for -1 and sets ParaIsNumberingRestart=True, so clear the restart afterwards.
                first_para.setPropertyValue("NumberingStartValue", -1)
                first_para.setPropertyValue("ParaIsNumberingRestart", False)
            elif saved.get("ParaIsNumberingRestart") and bool(first_para.getPropertyValue("ParaIsNumberingRestart")):
                first_para.setPropertyValue("ParaIsNumberingRestart", False)
            if saved.get("NumberingIsNumber") is False and not bool(first_para.getPropertyValue("NumberingIsNumber")):
                first_num = str(first_para.getPropertyValue("NumberingStyleName") or "")
                if first_num == "Outline":
                    # UNO ignores NumberingIsNumber=True for every paragraph
                    # (SwUnoCursorHelper::SetCursorPropertyValue, unoobj.cxx:506-513), and
                    # SwDoc::DelNumRules marks an outline paragraph not counted again; cycling
                    # through _ROOT_PARA_STYLE resets RES_PARATR_LIST_ISCOUNTED.
                    first_style = first_para.getPropertyValue("ParaStyleName")
                    if first_style and first_style != _ROOT_PARA_STYLE:
                        first_cur = text_obj.createTextCursorByRange(first.getStart())
                        set_style_keeping_direct(model, first_cur, _ROOT_PARA_STYLE)
                        set_style_keeping_direct(model, first_cur, first_style)
                elif is_list_rule(first_num):
                    first_cur = text_obj.createTextCursorByRange(first.getStart())
                    html_import_styles.count_in_list(first_cur)
    tail_para = paragraph_at(text_obj, tail)
    if tail_para is not None:
        for name in _SPLIT_KEEP_PROPS:
            if name in saved:
                tail_para.setPropertyValue(name, saved[name])
        if not added_paragraph:
            breaks = {name: saved[name] for name in BREAK_CHECK_PROPS if name in saved}
            if breaks:
                set_para_props(tail_para, breaks)
        restore_numbering(tail_para, saved)


def import_at_unstyled_target(
    model: Any,
    text_obj: Any,
    cursor: Any,
    html: str,
    start_anchor: Any,
    *,
    post_walk: bool,
    guard_leading_block: bool = False,
    guard_first_block: bool = False,
    keep_list: bool = False,
    keep_old_break: bool = False,
) -> tuple[str | None, dict[str, Any], Any | None, list[str]]:
    """Import *html* at *cursor* with the target parked in ``_ROOT_PARA_STYLE``, then restore its style.

    When *guard_leading_block* is True and *cursor* sits at paragraph start, a guardable first
    block is imported behind a temporary paragraph that is removed right afterward so direct
    attributes on the target paragraph (or outline list-level updates on headings) cannot strip
    the first block's paragraph attributes. *guard_first_block* enables the guard for a non-list
    first block with inline paragraph CSS. *keep_list* means the cursor sits in a list the
    content should stay in: leading lists skip the guard, while a guarded non-list first block
    takes back the guard's direct list numbering. *keep_old_break* keeps the target's page break
    when the first block asks for a different one.

    Returns ``(stamp_source, stamped, imported_end, missing_pictures)``: what
    ``clear_stamped_style_attrs`` still has to clear, and a cursor after the import. With
    *post_walk* False, nothing stamped, and no split attributes captured, *cursor* itself
    moves past the import and *imported_end* is None. *missing_pictures* is what
    ``insert_html_fragment_at_cursor`` returned.
    """
    split_saved = capture_split_start_attrs(model, cursor)
    unstyled = _use_unstyled_target(model, cursor)
    stamp_source, stamped = (
        capture_absorb_style_stamp(model, cursor)
        if unstyled is None
        else (None, _root_style_stamp(model, cursor))
    )
    guard_marker: str | None = None
    if guard_leading_block and cursor.isStartOfParagraph():
        candidate = f"[[WA-BLOCK:{uuid.uuid4().hex[:8]}]]"
        guarded = _inject_leading_block_guard(
            html, candidate, guard_first_block=guard_first_block, keep_list=keep_list
        )
        if guarded is not None:
            html = guarded
            guard_marker = candidate
    # Parked at the insert point, this ends up after the imported content (see _parked_cursor).
    imported_end = _parked_cursor(cursor) if post_walk or stamped or split_saved else None
    try:
        missing_pictures = insert_html_fragment_at_cursor(
            cursor, html, wrap=False, advance=imported_end is None, model=model
        )
    except BaseException:
        if unstyled is not None:
            _restore_unstyled_target(model, text_obj, cursor, cursor, unstyled[0])
        raise
    if guard_marker is not None:
        _drop_leading_block_guard(
            text_obj,
            start_anchor,
            cursor,
            imported_end or cursor,
            guard_marker,
            keep_list=keep_list,
            keep_old_break=keep_old_break,
        )
    if unstyled is not None:
        start = insert_start_from_anchor(text_obj, start_anchor, cursor)
        _restore_unstyled_target(
            model,
            text_obj,
            start,
            imported_end or cursor,
            unstyled[1],
        )
    if split_saved:
        restore_split_start_attrs(
            model,
            text_obj,
            insert_start_from_anchor(text_obj, start_anchor, cursor),
            imported_end or cursor,
            split_saved,
            clear_first=guard_marker is None or keep_list,
        )
    return stamp_source, stamped, imported_end, missing_pictures


def insert_mixed_or_plain_html(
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
    host_styles: Sequence[html_import_styles.HostStyle | None] = (),
) -> write_report.WriteReport:
    """HTML import (optional MathML + TeX layer).

    Content that adds nothing (``<p></p>``, an HTML comment, empty wrappers) returns
    immediately so StarWriter never splits the host paragraph.

    data-lo-style, data-lo-list*, and data-lo-para paragraph styling is applied via UNO after
    import when *apply_styles* is True (``full_document``, ``beginning``/``end`` after absorb
    prep, caret and before/after block inserts, and whole-paragraph ``selection``/``search``
    replacements).
    Partial matches pass False (or mask partial edge slots via *skip_first_style* /
    *skip_last_style*) so pre-existing neighbor text is not restyled. We still strip attributes
    for a clean StarWriter import either way. When *exit_list* is True, inserted paragraphs whose
    source block is not inside a list clear numbering inherited from a preceding list item.
    *host_styles* names the styles of the paragraphs being replaced: a block that names no style
    takes the one at its position, where ``SwHTMLParser`` would make it Text body.
    New headings take their style's font size, not the one at the insert point.
    Returns the WriteReport for this import.
    """
    if content_adds_nothing(unescaped_content):
        return write_report.WriteReport(added_content=False)
    prepped = prep_import_html(
        unescaped_content,
        model,
        blocks=True,
        track_lists=exit_list or bool(host_styles),
        replaced_bookmarks=replaced_bookmarks,
        struck_bookmarks=struck_bookmarks,
    )
    extracted = prepped.extracted
    clean = prepped.html
    skipped_paras = extracted.skipped_para
    masked = extracted.edge_indices(skip_first=skip_first_style, skip_last=skip_last_style)
    eff = extracted.masked(masked)
    if host_styles:
        eff = eff._replace(records=html_import_styles.fill_host_styles(eff.records, host_styles))
    has_table = "<table" in clean.lower()
    tables_before = table_count(model) if has_table else None
    tables_obj = model.getTextTables() if has_table and old_table_names else None
    existing_table_names: frozenset[str] = frozenset(tables_obj.getElementNames()) if tables_obj is not None else frozenset()
    styled = bool(apply_styles and eff.has_block_attrs())
    text_obj = cursor.getText()
    inherited_names = _inherited_char_names(cursor, clean) if styled else frozenset()
    if styled and auto_list_rules is None:
        auto_list_rules = html_import_styles.collect_auto_list_rules(
            model, text_obj, prepped.block_html, extracted=extracted
        )
    # Tip: the live cursor (and any cursor parked at the insert point) ends up after the imported
    # content, so anchor one character to the left and step back right after the import.
    start_anchor = insert_start_anchor(text_obj, cursor)
    # Read before the import, which copies this size onto new headings too.
    copied_size: dict[str, Any] | None = (
        dict(zip(_CHAR_HEIGHT_NAMES, cursor.getPropertyValues(_CHAR_HEIGHT_NAMES)))
        if any(r.heading for r in eff.records)
        else None
    )
    # Guard the first imported block when not recording so direct attributes on the target
    # paragraph (or outline list-level writes on headings) cannot drop its layout. When
    # keep_list is True (cursor in a list with exit_list False: same-kind list replace under
    # keep_layout, or a caret in an empty list item via html_block_replace.insert_into_empty_paragraph),
    # leading lists skip the guard while a guarded non-list first block restores the guard's
    # direct list numbering.
    keep_list = cursor_in_list(cursor) and not exit_list
    guard_leading_block = not record_changes.is_recording_changes(model)
    guard_first_block = bool(
        extracted.records and extracted.records[0].filled and extracted.records[0].inline_para_props
    )
    # Read before the import so direct zero indents on the target survive on the first new block.
    target_para = paragraph_at(text_obj, cursor)
    host_zero_indents = (
        _zero_direct_indents(target_para, _HTML_INDENT_PROPS)
        if target_para is not None
        else frozenset()
    )
    stamp_source, stamped, imported_end, missing_pictures = import_at_unstyled_target(
        model,
        text_obj,
        cursor,
        ensure_html_linebreaks(clean, close_open_tail=not cursor.isEndOfParagraph()),
        start_anchor,
        post_walk=styled or exit_list,
        guard_leading_block=guard_leading_block,
        guard_first_block=guard_first_block,
        keep_list=keep_list,
        keep_old_break=bool(host_styles),
    )

    tables_after = table_count(model) if tables_before is not None else None
    tables_added = (
        tables_after - tables_before
        if tables_before is not None and tables_after is not None
        else None
    )
    if tables_obj is not None:
        pairs = imported_table_pairs(text_obj, old_table_names, existing_table_names)
        restore_struck_cell_styles(model, tables_obj, pairs, existing_table_names)
        restore_table_names(tables_obj, pairs, existing_table_names)

    # Measure added_content before disposing the empty paragraph before a leading table:
    # afterwards a UNO cursor steps or skips over the table (SwUnoCursor::IsSelOvr,
    # SwXTextCursor::gotoStart) onto tail, making added_content read False.
    first = insert_start_from_anchor(text_obj, start_anchor, cursor)
    tail = imported_end if imported_end is not None else cursor
    added_content = first is cursor or text_obj.compareRegionStarts(first, tail.getStart()) != 0

    if has_table and added_content:
        if imported_end is not None:
            # Move cursor off the leading empty paragraph before disposing it.
            cursor.gotoRange(imported_end.getStart(), False)
        with record_changes.record_changes(model, False):
            drop_empty_paragraph_before_table(text_obj, first)

    if added_content:
        imported_start = insert_start_from_anchor(text_obj, start_anchor, cursor)
        # On a mid-paragraph insert, SwHTMLParser::CallParser splits the host node
        # (sw/source/filter/html/swhtml.cxx:571-574) and SwHTMLParser::Continue runs
        # JoinNext (:766-805), keeping the head node's own item set so LO never stamps
        # HTML_PARSPACE onto it; skip it so a real 0.5 cm host margin survives.
        space_start = text_obj.createTextCursorByRange(imported_start.getStart())
        at_para_start = uno_read(lambda: space_start.isStartOfParagraph(), True)
        walk_space = at_para_start or uno_read(lambda: space_start.gotoNextParagraph(False), False)
        if walk_space:
            clear_html_paragraph_space(
                model,
                text_obj,
                space_start,
                tail,
                extracted.records if at_para_start else extracted.records[1:],
                host_zero_indents if at_para_start else frozenset(),
            )
        if stamped:
            clear_stamped_style_attrs(model, text_obj, imported_start, tail, stamp_source, stamped)

    failures: list[str] = []
    style_misses: list[write_report.StyleTokenMiss] = []
    if styled or exit_list:
        # Per-paragraph failures are already logged inside apply_block_lo_styles.
        start = insert_start_from_anchor(text_obj, start_anchor, cursor)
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
            inherited_names=inherited_names,
        )
    if copied_size is not None:
        reset_copied_heading_size(
            model,
            text_obj,
            insert_start_from_anchor(text_obj, start_anchor, cursor),
            tail,
            eff.records,
            copied_size,
            host_styles,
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
    placed = finish_html_import(
        model,
        text_obj,
        prepped,
        end=imported_end if imported_end is not None else cursor,
        after_anchor=start_anchor,
        normalize_nbsp=bool(added_content and "\xa0" in clean),
    )
    # Run after styles and ruby so a style write cannot reset a centred display-math paragraph.
    math_entries = place_formulas(model, ctx, text_obj, prepped.formulas, prepped.nonce)
    token_indices = sorted(masked) if (styled and masked) else range(len(extracted.records))
    return write_report.WriteReport(
        unapplied_para=failures,
        style_tokens=list(dict.fromkeys(s for i in token_indices if (s := extracted.records[i].style))),
        list_style_tokens=list(dict.fromkeys(s for i in token_indices if (s := extracted.records[i].list_style))),
        style_misses=style_misses,
        math=math_entries,
        duplicate_bookmarks=prepped.bookmarks.dropped_duplicates,
        unplaced_bookmarks=placed.unplaced,
        bookmark_markers=placed.markers,
        added_content=added_content,
        tables_added=tables_added,
        missing_pictures=missing_pictures,
        dropped_datetimes=prepped.dropped_datetimes,
    )


# LibreOffice SwXTextCursor::getString() returns "\n" on POSIX and "\r\n"
# on Windows (SAL_NEWLINE_STRING) for a single paragraph break.
PARAGRAPH_BREAKS = ("\n", "\r\n")


def select_preceding_break(cursor: Any) -> bool:
    """Select a paragraph break immediately before *cursor*; return True if one was selected."""
    cursor.collapseToStart()
    if not cursor.goLeft(1, True):
        return False
    if cursor.getString() in PARAGRAPH_BREAKS:
        return True
    cursor.collapseToEnd()
    return False


def delete_preceding_break(cursor: Any) -> bool:
    """Delete a paragraph break immediately before *cursor*; return True if one was deleted."""
    if not select_preceding_break(cursor):
        return False
    cursor.setString("")
    return True


def starts_new_page(cursor: Any) -> bool:
    """True when *cursor*'s paragraph carries a direct page or column break or a direct page style."""
    para = next(iter_elements(cursor.createEnumeration()), None)
    return direct_page_break(para if para is not None else cursor) is not None


def preserve_prev_char_values_on_empty(empty_para: Any, prev_para: Any) -> None:
    """Copy *prev_para*'s direct Char* values onto empty *empty_para* before joining.

    When *prev_para* is non-empty, joining it onto an empty paragraph without direct Char*
    hits case 3 of ``SwTextNode::FormatToTextAttr``
    (``sw/source/core/txtnode/thints.cxx:2573-2655``), moving *prev_para*'s paragraph-level
    Char* onto its runs. When *prev_para* is empty, ``sw_JoinText``
    (``sw/source/core/doc/docedt.cxx``, the ``else`` branch of ``if( pTextNd->Len() )``)
    resets its character attributes and copies the joined paragraph's own. Copying
    *prev_para*'s direct Char* onto *empty_para* first hits case 4 in the non-empty case
    and preserves the same values in the empty case, leaving mixed run formatting untouched.
    """
    # Drop None entries: SvxBoxItem::QueryValue (editeng/source/items/frmitems.cxx) returns None
    # for Char*BorderComplexColor on borderless sides, and writing None back raises
    # IllegalArgumentException (the matching Char*Border already carries that side).
    kept_chars = {n: v for n, v in field_restore.direct_char_values(prev_para) if v is not None}
    if kept_chars:
        set_para_props(empty_para, kept_chars)


def drop_leftover_paragraph(
    leftover: Any,
    *,
    merge_forward_after_table: bool,
    model: Any = None,
    first_imported: Any = None,
) -> bool:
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
    (``html_block_replace._replace_whole_paragraphs``), or a recorded header/footer rewrite
    (``html_replace.replace_xtext_with_html``), the paragraph after it is the first
    tracked-deleted paragraph; Accept empties it, so the result matches the
    untracked path. At the end of the text the paragraph stays because a Writer text
    cannot end with a table.

    Trailing content outside a block (``<table>...</table>tail``) takes over the
    paragraph at the insert point and leaves *leftover* at its end. That paragraph
    is not empty, so merging it forward would join the next paragraph onto it.

    Returns True only when *leftover* was kept as the last paragraph of the text
    after a table (``leftover.goRight(1, True)`` failed), and False otherwise.
    """
    at_paragraph_start = leftover.isStartOfParagraph()
    leftover.gotoEndOfParagraph(True)
    if leftover.getString() != "":
        return False
    # A trailing inline (AS_CHARACTER) picture or formula stays in this paragraph and has no
    # text; an AT_CHARACTER object at a replaced paragraph edge (IsDestroyFrameAnchoredAtChar,
    # sw/source/core/undo/undobj.cxx:1690) rides along onto the joined paragraph instead.
    if any(
        paragraph_has_non_text_portion(
            para, ignore_markers=True, ignore_bookmarks=True, ignore_at_char_frames=True,
        )
        for para in iter_elements(leftover.createEnumeration())
    ):
        return False
    crossref_bms: list[str] = []
    if model is not None:
        for para in iter_elements(leftover.createEnumeration()):
            for portion in iter_elements(para.createEnumeration()):
                if str(uno_read(lambda: portion.getPropertyValue("TextPortionType"), "") or "") == "Bookmark":
                    bm_name = uno_read(lambda: str(portion.getPropertyValue("Bookmark").getName() or ""), "")
                    if bm_name.startswith(CROSSREF_BOOKMARK_PREFIXES) and bm_name not in crossref_bms:
                        crossref_bms.append(bm_name)
    # Join the leftover onto the last imported block by deleting that block's break.
    # While recording, the break belongs to our own tracked insertion, so deleting it
    # removes it rather than adding a Delete redline.
    joined = select_preceding_break(leftover)
    if joined:
        if at_paragraph_start:
            text_obj = leftover.getText()
            empty_para = paragraph_at(text_obj, leftover.getEnd())
            prev_para = paragraph_at(text_obj, leftover.getStart())
            if empty_para is not None and prev_para is not None:
                preserve_prev_char_values_on_empty(empty_para, prev_para)
        leftover.setString("")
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
        return False
    # Joining backward keeps bookmarks, whereas merging forward deletes the
    # leftover paragraph and its bookmarks.
    if any(
        paragraph_has_non_text_portion(para, ignore_markers=True)
        for para in iter_elements(leftover.createEnumeration())
    ):
        return False
    if leftover.goRight(1, True):
        following = leftover.getText().createTextCursorByRange(leftover.getEnd())
        if leftover.getString() in PARAGRAPH_BREAKS and not starts_new_page(following):
            leftover.setString("")
        else:
            leftover.collapseToStart()
        return False
    return True


def drop_empty_paragraph_before_table(text_obj: Any, import_start: Any) -> None:
    """Delete the empty paragraph the StarWriter import leaves before a leading table.

    ``SwHTMLParser::CallParser`` (``sw/source/filter/html/swhtml.cxx:571-574``) opens with
    two ``SplitNode`` calls. ``SwHTMLParser::Continue`` (``:766-805``) then runs
    ``JoinNext`` on the opening split node to pull the first imported block into it. It
    cannot join a ``SwTableNode``, so content that starts with a table leaves that node
    empty directly before the table. A UNO text cursor cannot step into the table
    (``SwUnoCursor::IsSelOvr`` in ``sw/source/core/unocore/unocrsr.cxx``), so
    ``goRight(1, True)`` over the empty paragraph selects across the whole table
    and its enumeration lists the table as its own element:
    ``[empty paragraph, table]``. Dispose the empty paragraph only when it holds
    no non-text portion (image, field, bookmark). ``first_para.dispose()`` is
    best-effort: ``DelFullPara`` (``sw/source/core/doc/DocumentContentOperationsManager.cxx``)
    may refuse (e.g. on fieldmark overlap or a lone paragraph in a section) and
    ``SwXParagraph::dispose`` ignores the return value, leaving the paragraph.
    """
    para_cursor = paragraph_cursor(text_obj, import_start)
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


def paragraph_has_non_text_portion(
    para: Any,
    *,
    ignore_markers: bool = False,
    ignore_bookmarks: bool = False,
    ignore_at_char_frames: bool = False,
) -> bool:
    """True when *para* holds an image, field, frame, or other non-text portion (or read fails).

    ``getString()`` is empty for images, fields, frames, and comments, so a paragraph
    holding only one of those would look empty and the import would merge its first block
    into it. When *ignore_markers* is True,
    ``Redline`` and ``SoftPageBreak`` markers are ignored; *ignore_bookmarks* also
    ignores ``Bookmark`` portions (``drop_leftover_paragraph`` joins the paragraph,
    which keeps its bookmarks, whereas ``drop_empty_paragraph_before_table`` disposes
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
        for portion in iter_elements(para.createEnumeration()):
            kind = portion.getPropertyValue("TextPortionType")
            if kind in ignored:
                continue
            if ignore_at_char_frames and kind == "Frame" and portion_only_at_char_frames(portion):
                continue
            return True
    except Exception as exc:
        # Fail safe: an unreadable portion may be a frame, field, or image.
        reraise_if_disposed(exc)
        log.debug("Failed to inspect paragraph portions: %s", exc)
        return True
    return False


class PreparedImportHtml(NamedTuple):
    """Preprocessed HTML and placeholder state ready for StarWriter import."""

    html: str
    block_html: str
    extracted: html_import_styles.ExtractedBlockStyles
    ruby_spans: list[html_ruby.ImportRubySpan]
    formulas: list[MathSegment]
    nonce: str
    marked_empty: bool
    marked_tabs: bool
    marked_astral: bool
    marked_dropped_css: bool
    marked_fields: bool
    bookmarks: html_import_prep.PreparedBookmarks
    dropped_datetimes: list[str]


def prep_import_html(
    html: str,
    model: Any,
    *,
    blocks: bool = False,
    math: bool = True,
    track_lists: bool = False,
    replaced_bookmarks: frozenset[str] = frozenset(),
    struck_bookmarks: frozenset[str] = frozenset(),
) -> PreparedImportHtml:
    """Prepare HTML for StarWriter import by extracting block attributes and placing tokens.

    Runs in one shared order across body, inline, and header/footer writes: exported field
    spans, optional math placeholders, optional empty-paragraph marks and ``data-lo-*`` block
    extraction, literal escape expansion, held line breaks, inline tabs, ruby placeholders,
    astral control characters, and bookmark anchors.

    Ruby placeholders run after the field, empty-paragraph, line-break, and tab token passes
    because ``_place_ruby`` runs first in ``finish_html_import`` and compares each ruby base
    against document text that still holds those tokens.

    The returned ``html`` does not run ``ensure_html_linebreaks``; block callers wrap it
    themselves while inline callers import it raw. ``block_html`` holds the HTML passed to
    ``extract_block_lo_styles`` (with field and empty-paragraph tokens placed and ``data-lo-*``
    intact). When *blocks* is False, ``extracted`` has empty records and skipped-para lists.
    """
    nonce = uuid.uuid4().hex[:8]
    dropped_datetimes: list[str] = []
    prepared = field_restore.rewrite_exported_field_spans(
        html, nonce=nonce, dropped_datetimes=dropped_datetimes
    )
    marked_fields = prepared != html
    formulas: list[MathSegment] = []
    if math:
        prepared, formulas = math_placeholders(prepared, nonce)
    if blocks:
        prepared, marked_empty = html_import_prep.mark_empty_paragraphs(prepared, nonce)
        block_html = prepared
        # Strip data-lo-style, data-lo-para, and data-lo-list* so StarWriter sees clean markup
        # (it drops unknown attributes anyway); callers re-apply formatting via UNO afterwards.
        extracted = html_import_styles.extract_block_lo_styles(prepared, track_lists=track_lists)
        prepared = extracted.html
    else:
        marked_empty = False
        block_html = prepared
        extracted = html_import_styles.ExtractedBlockStyles(prepared, [], [])
    # Expand literal \n and \t before StarWriter import (outside TeX/MathML when math stays
    # literal), then tag dropped CSS (after extract_block_lo_styles moved data-lo-para text
    # formatting to inline CSS) and hold inline tabs and line breaks across import.
    prepared = (
        html_import_styles.expand_escapes(prepared)
        if math
        else html_import_styles.expand_prose_escapes(prepared)
    )
    prepared, marked_dropped_css = html_import_prep.tag_dropped_css(prepared, nonce)
    prepared, held_breaks = html_import_prep.hold_line_breaks(prepared, nonce)
    prepared, held_starts = html_import_prep.hold_run_starts(prepared, nonce)
    prepared, marked_tabs = html_import_prep.mark_inline_tabs(prepared, nonce)
    # Replace <ruby> with a placeholder + base so StarWriter does not concatenate the reading;
    # paint RubyText after import.
    prepared, ruby_spans = html_ruby.ruby_placeholders(prepared, nonce)
    prepared, marked_astral = html_import_prep.mark_astral_control_chars(prepared, nonce)
    prepared_bm = html_import_prep.prepare_bookmarks_for_import(
        prepared,
        nonce,
        is_existing_bookmark=existing_bookmark_checker(model, replaced_bookmarks),
        struck_bookmarks=struck_bookmarks,
    )
    return PreparedImportHtml(
        html=prepared_bm.html,
        block_html=block_html,
        extracted=extracted,
        ruby_spans=ruby_spans,
        formulas=formulas,
        nonce=nonce,
        marked_empty=marked_empty or held_breaks or held_starts,
        marked_tabs=marked_tabs,
        marked_astral=marked_astral,
        marked_dropped_css=marked_dropped_css,
        marked_fields=marked_fields,
        bookmarks=prepared_bm,
        dropped_datetimes=dropped_datetimes,
    )


def _edge_inline_ws(run: str) -> str:
    return "" if ("\n" in run or "\r" in run) else run


def insert_raw_inline_html(
    model: Any,
    text: Any,
    cursor: Any,
    inline_html: str,
    *,
    keep: Mapping[str, Any] | None = None,
) -> list[str]:
    """Import *inline_html* raw at *cursor*, keeping horizontal edge whitespace and leaving *cursor* at the end.

    When *keep* is given, trailing horizontal whitespace is matched to *keep* via
    ``_isolate_marker_char_formatting`` so direct paragraph font and size survive (including
    across Undo) while emphasis from the end of *inline_html* is cleared.

    Returns the picture files that could not be loaded, as ``insert_html_fragment_at_cursor`` does.
    """
    core = inline_html.strip()
    if not core:
        edge = _edge_inline_ws(inline_html)
        if edge:
            text.insertString(cursor, edge, False)
        return []
    # A comment-only fragment adds no text, but CallParser still splits the host paragraph.
    if content_adds_nothing(inline_html):
        return []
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
    split_saved = capture_split_start_attrs(model, cursor)
    tail = _parked_cursor(cursor)
    missing_pictures = insert_html_fragment_at_cursor(cursor, core, wrap=False, model=model)
    if split_saved:
        restore_split_start_attrs(model, text, cursor, tail, split_saved, clear_first=False)
    if text.compareRegionStarts(cursor.getStart(), tail.getStart()) != 0:
        # A range mark collapsed into an emptied paragraph (e.g. the window selection
        # KeepViewSelection holds) or a floating picture added by the import makes
        # SwHTMLParser::Continue (sw/source/filter/html/swhtml.cxx:826-856) see
        # HasCurrentParaBookmarks(true) or HasCurrentParaFlys() and keep the trailing
        # split node empty. Delete that break with RecordChanges off because it belongs
        # to the fresh insertion and a tracked delete of it would join paragraphs on Accept.
        leftover = text.createTextCursorByRange(tail.getStart())
        if leftover.isStartOfParagraph() and leftover.isEndOfParagraph():
            with record_changes.record_changes(model, False):
                drop_leftover_paragraph(
                    leftover,
                    merge_forward_after_table=False,
                    model=model,
                    first_imported=cursor,
                )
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
        anchor = insert_start_anchor(text, cursor)
        text.insertString(cursor, trail, False)
        trail_cur = text.createTextCursorByRange(insert_start_from_anchor(text, anchor, cursor).getStart())
        if trail_cur.goRight(len(trail), True) and trail_cur.getString() == trail:
            # Clear direct char formatting inherited from the end of *core* (e.g. "<b>bold</b> ")
            # without creating a Format redline when RecordChanges is on.
            with record_changes.record_changes(model, False):
                if keep is None:
                    reset_direct_char_formatting(trail_cur)
                else:
                    _isolate_marker_char_formatting(model, trail_cur, keep)
            cursor.gotoRange(trail_cur.getEnd(), False)
    return missing_pictures


def range_covers_whole_paragraphs(text_range: Any) -> bool:
    """Return True if *text_range* starts at paragraph start and ends at paragraph end."""
    at_start, at_end = range_paragraph_edges(text_range)
    return at_start and at_end


def within_one_paragraph(rng: Any) -> bool:
    """Return True when *rng* starts and ends in the same paragraph (a line break does not end one)."""
    text = rng.getText()
    start = text.createTextCursorByRange(rng.getStart())
    end = text.createTextCursorByRange(rng.getEnd())
    start.gotoStartOfParagraph(False)
    end.gotoStartOfParagraph(False)
    return text.compareRegionStarts(start, end) == 0


def import_and_drop_leftover(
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
    host_styles: Sequence[html_import_styles.HostStyle | None] = (),
) -> write_report.WriteReport:
    """Import *content* into an emptied range and drop the leftover empty paragraph.

    ``SwHTMLParser::CallParser`` places every imported block before the emptied
    paragraph, leaving a blank paragraph behind unless dropped.
    """
    text_obj = cursor.getText()
    start_anchor = insert_start_anchor(text_obj, cursor)
    leftover = text_obj.createTextCursorByRange(cursor.getStart())
    report = insert_mixed_or_plain_html(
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
        host_styles=host_styles,
    )
    # The import added nothing (<p></p>): the emptied paragraph is what the content asked for.
    if report.added_content:
        first_imported = insert_start_from_anchor(text_obj, start_anchor, cursor)
        # Untracked: the leftover break is part of the fresh absorb paragraph, and a tracked
        # delete of it joins paragraphs on Accept. When merge_forward_after_table is True and
        # content has a table, the helper merges the leftover forward into the first deleted
        # paragraph, which Accept then empties: the same end state as without recording.
        with record_changes.record_changes(model, False):
            report.kept_table_tail = drop_leftover_paragraph(
                leftover,
                merge_forward_after_table=merge_forward_after_table and "<table" in content.lower(),
                model=model,
                first_imported=first_imported,
            )
    return report


_NUMBERING_PROPS = (
    "NumberingStyleName",
    "NumberingLevel",
    "ParaIsNumberingRestart",
    "NumberingStartValue",
)
_NUMBERING_FORMAT_KEYS = frozenset(("ListId", "NumberingIsNumber", *_NUMBERING_PROPS))

_SKIP_DIRECT_CHAR_PROPS = frozenset({
    "CharAutoStyleName",
    "CharInteropGrabBag",
    "CharStyleNames",
})


def numbering_format(cursor: Any) -> dict[str, Any]:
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


def empty_paragraph_after_table(text_obj: Any) -> Any | None:
    """The empty last paragraph after a table, or ``None``."""
    prev_el: Any = None
    last_el: Any = None
    for el in iter_elements(text_obj.createEnumeration()):
        prev_el = last_el
        last_el = el
    if (
        last_el is not None
        and supports_service(prev_el, "com.sun.star.text.TextTable")
        and supports_service(last_el, "com.sun.star.text.Paragraph")
        and not last_el.getString()
    ):
        return last_el
    return None


def restore_trailing_table_para_style(text_obj: Any, old_style: str | None) -> None:
    """Restore *old_style* on the mandatory empty paragraph left after a trailing table."""
    if not old_style or old_style == "Standard":
        return
    last_el = empty_paragraph_after_table(text_obj)
    if last_el is not None:
        last_el.setPropertyValue("ParaStyleName", old_style)


def paragraph_format(cursor: Any, rng: Any | None = None) -> dict[str, Any]:
    """Capture style, numbering, and direct paragraph (and whole-range char) properties."""
    fmt: dict[str, Any] = {"ParaStyleName": cursor.getPropertyValue("ParaStyleName")}
    fmt.update(numbering_format(cursor))
    para = next(iter_elements(cursor.createEnumeration()), None)
    # Whole-node Char* attributes set across a paragraph report DIRECT_VALUE on SwXParagraph
    # (para) even when a SwXTextRange (rng) reports DEFAULT_VALUE.
    for source in (para, rng):
        if source is None:
            continue
        for name, value in field_restore.direct_char_values(source):
            if name not in _SKIP_DIRECT_CHAR_PROPS and name not in fmt:
                fmt[name] = value
    if para is not None:
        names = supported_para_names(para, HOST_PARA_PROPERTIES)
        if names:
            fmt.update(direct_para_values(para, names))
    return fmt


def restore_numbering(cursor: Any, fmt: Mapping[str, Any]) -> None:
    """Restore saved numbering properties and ``NumberingIsNumber`` on *cursor*'s paragraph."""
    # One setPropertyValues call makes the list change a single undo action. Two separate calls, in
    # either order, also leave the node in the saved list (LibreOffice 24.2 and 26.8).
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

    LibrePy ships this module without paragraph_style_apply.py (not in scripts/librepy_bundle_paths.py).
    paragraph_style_apply.py is WriterAgent-only and imports this module back through target_resolver,
    so the import stays guarded at call time (checked by test_librepy_shipped_function_level_imports_are_safe).
    Under LibrePy the import fails and falls back to setting ``ParaStyleName``, which drops whole-paragraph
    direct ``Char*`` attributes on the restored paragraph.
    """
    try:
        from .paragraph_style_apply import apply_paragraph_style_preserving_direct_char
    except ImportError:
        cursor.setPropertyValue("ParaStyleName", style_name)
        return
    para_cur = paragraph_cursor(cursor.getText(), cursor)
    apply_paragraph_style_preserving_direct_char(model, para_cur, style_name)


def restore_paragraph_format(model: Any, cursor: Any, fmt: dict[str, Any]) -> None:
    """Restore style, direct paragraph properties, and numbering captured by ``paragraph_format``."""
    # SetTextFormatColl (unoobj.cxx:259) resets whole-node direct char attributes; skip when unchanged.
    if cursor.getPropertyValue("ParaStyleName") != fmt["ParaStyleName"]:
        _set_para_style_preserving_direct_char(model, cursor, fmt["ParaStyleName"])
    # Leave matching numbering untouched: clear_direct_numbering runs SwDoc::DelNumRules, which
    # calls SetCountedInList(false) on outline-level paragraph styles (sw/source/core/doc/docnum.cxx:1488-1494),
    # and UNO ignores NumberingIsNumber=True (sw/source/core/unocore/unoobj.cxx:506-512), so
    # tearing down and restoring an unchanged list drops its label.
    saved_num = {k: v for k, v in fmt.items() if k in _NUMBERING_FORMAT_KEYS}
    same_numbering = numbering_format(cursor) == saved_num
    drop_absorb_paragraph_props(cursor, reset_style=False, reset_numbering=not same_numbering)
    para = next(iter_elements(cursor.createEnumeration()), None)
    for name, value in fmt.items():
        if name == "ParaStyleName" or name in _NUMBERING_FORMAT_KEYS or name.startswith("Char"):
            continue
        if name == "ParaBackColor":
            if para is not None:
                set_paragraph_background(para, value)
            continue
        set_para_props(cursor, {name: value})
    if not same_numbering:
        restore_numbering(cursor, fmt)


def drop_absorb_paragraph_props(
    cursor: Any, *, reset_style: bool = True, reset_numbering: bool = True
) -> bool:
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
        names = supported_para_names(para, ABSORB_PARA_PROPERTIES)
        if names:
            direct = [
                name for name, state in zip(names, para.getPropertyStates(names))
                if state.value == "DIRECT_VALUE"
            ]
            if direct:
                reset_properties_to_default(cursor, direct)
    else:
        reset_properties_to_default(cursor, ABSORB_PARA_PROPERTIES)
    if reset_numbering:
        clear_direct_numbering(cursor)
    if reset_style and cursor.getPropertyValue("ParaStyleName") != "Standard":
        cursor.setPropertyValue("ParaStyleName", "Standard")
        return True
    return False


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


# Tags and attributes whose import adds a paragraph, object, field, or bookmark even
# when the fragment has no visible text. A lone ``<li>`` is included: StarWriter
# still opens a list item for it. ``id`` on any element becomes a bookmark
# (``SwHTMLParser::InsertIDOption``, ``sw/source/filter/html/swhtml.cxx:5160-5177``);
# ``name`` does so only on ``<a>``.
_IMPORT_ADDS_MARKUP_RE = re.compile(
    r"<(?:img|table|hr|br|li|math|object|embed|svg|iframe|ruby)\b"
    r"|<[A-Za-z][^>]*\sid\s*="
    r"|<a\b[^>]*\sname\s*="
    r"|<span\b[^>]*\btitle\s*=",
    re.IGNORECASE,
)
_IGNORABLE_IMPORT_WS = frozenset(" \r\n\f\v")


def content_adds_nothing(content: str | None) -> bool:
    """Return True when importing *content* would add no text, paragraph, object, or bookmark.

    StarWriter drops empty blocks such as ``<p></p>``, empty wrappers, HTML comments,
    and ``<script>`` / ``<style>`` bodies, but ``SwHTMLParser::CallParser``
    (``sw/source/filter/html/swhtml.cxx:571-574``) still splits the host paragraph.
    Insert callers skip that import so the document and undo stack stay unchanged.
    Comments and ``<script>`` / ``<style>`` bodies are removed first so a tag or ``$$``
    inside them does not count as content. Remaining prose angle brackets are escaped
    the same way the import path does, so text such as ``<Client>`` is kept. A no-break
    space, tab, list item, line break, table, picture, field, formula, or bookmark still
    counts as content. Spaces around a comment stay content: the inline path writes them
    as text.
    """
    if not content:
        return True
    cleaned = strip_html_comments_and_raw_bodies(content)
    if cleaned == "":
        return True
    escaped = escape_prose_angle_brackets(cleaned)
    if (
        _IMPORT_ADDS_MARKUP_RE.search(escaped)
        or html_fragment_contains_tex_math(escaped)
        or "$$" in escaped
    ):
        return False
    without_tags = HTML_TAG_RE.sub("", escaped)
    if without_tags == escaped:
        return False
    return all(ch in _IGNORABLE_IMPORT_WS for ch in without_tags)


_PLAIN_TAG_RE = re.compile(r"</?(?:p|br)\s*/?>", re.IGNORECASE)


def content_has_formatting_markup(content: str) -> bool:
    """Return ``True`` if *content* has HTML or math markup beyond plain ``<p>`` / ``<br>`` tags."""
    return content_needs_html_import(_PLAIN_TAG_RE.sub("", content))


def plain_text_if_markup(text: str) -> str:
    """Return plain search text if text contains markup, else text unchanged.

    Exported ``[ANNOTATION: ...]`` spans are removed first, so text whose only markup was an
    annotation keeps its newlines and edge spaces instead of going through HTML whitespace rules.
    """
    text = _strip_export_annotations(text)
    if content_has_markup(text):
        return html_to_plain_text(text)
    return text


_T = TypeVar("_T")


def run_writer_mutation_with_optional_review(doc: Any, ctx: Any, apply_fn: Callable[[], _T]) -> tuple[_T, bool]:
    """Run a Writer document mutation and return ``(apply_fn()'s value, recording)``.

    In WriterAgent this delegates to ``recorded_edit.record_write``, where
    *recording* is whether Writer recorded the edit. LibrePy omits
    ``plugin.writer.recorded_edit``, so there the mutation runs inside an
    ``UndoStepOrRollback`` group (rolling back partial writes on failure and
    refusing with ``UNDO_UNAVAILABLE`` when undo is locked) and *recording* is
    the document's own ``RecordChanges`` state after the edit.
    """
    try:
        # Lazy: LibrePy ships without plugin.writer.recorded_edit.
        from plugin.writer.recorded_edit import record_write
    except ImportError:
        with UndoStepOrRollback(doc, AGENT_EDIT_UNDO_TITLE, what="this edit"):
            value = apply_fn()
        return value, record_changes.is_recording_changes(doc)
    return record_write(doc, ctx, apply_fn)
