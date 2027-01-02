# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""XHTML/FODT export and image stripping for Writer documents.

Public entries: ``document_to_content`` and ``xtext_to_content``.

CJK ruby: the XHTML filter concatenates ``text:ruby`` children and range copy
drops ``RubyText``. ``inject_ruby_into_html`` restores ``<ruby><rt>`` after
semantic post-process. Apply swaps ``<ruby>`` for placeholders then sets
``RubyText`` on the base run (``html_ruby.ruby_placeholders`` / ``html_import._place_ruby``).
"""

from __future__ import annotations

import logging
import re
import zlib
from contextlib import nullcontext
from dataclasses import dataclass, field
from html import escape as html_escape, unescape as html_unescape
from typing import Any, Callable, Iterable, Iterator, NamedTuple

from plugin.doc.temp_files import with_temp_buffer
from plugin.doc.text_helpers import (
    DeletionState,
    TrackedDeletions,
    body_lead_widths,
    clear_direct_numbering,
    get_string_without_tracked_deletions,
    get_writer_selection_positions,
    go_left,
    go_right,
    is_text_table,
    iter_elements,
    iter_table_paragraphs,
    iter_xtext_paragraphs,
    starts_at_or_after,
    table_visible_text,
    visible_lead_length,
    visible_portions,
    walk_cap_warning,
)
from plugin.framework.constants import HTML_WRITER_FILTER
from plugin.framework.errors import ToolExecutionError, best_effort, reraise_if_disposed, uno_read
from plugin.framework.scratch_writer import (
    close_scratch_document,
    load_scratch_document,
    new_blank_writer,
)
from plugin.framework.uno_context import create_property_value, get_desktop, lo_version_below, supports_service
from plugin.writer.math.math_mml_export import (
    has_visible_non_math_text,
    inject_exported_math_tex,
    is_display_formula_paragraph,
    portion_math_embed,
    substitute_math_placeholders,
)
from . import html_ruby
from . import range_copy
from . import xhtml_style_postprocess as xhtml_post
from .image_placeholders import FRAME_HEAD

log = logging.getLogger("writeragent.writer")

XHTML_FILTER = "XHTML Writer File"
XHTML_EXTENSION = ".xhtml"
FLAT_ODF_FILTER = "OpenDocument Text Flat XML"
FODT_EXTENSION = ".fodt"

PAGE_NUMBER_NUMBERING_TYPE_NAMES: dict[int, str] = {
    0: "CHARS_UPPER_LETTER",
    1: "CHARS_LOWER_LETTER",
    2: "ROMAN_UPPER",
    3: "ROMAN_LOWER",
    4: "ARABIC",
    5: "NUMBER_NONE",
    6: "CHAR_SPECIAL",
    7: "PAGE_DESCRIPTOR",
    8: "BITMAP",
    9: "CHARS_UPPER_LETTER_N",
    10: "CHARS_LOWER_LETTER_N",
    11: "TRANSLITERATION",
    12: "NATIVE_NUMBERING",
    13: "FULLWIDTH_ARABIC",
    14: "CIRCLE_NUMBER",
    64: "ARABIC_ZERO",
}

PAGE_NUMBER_NUMBERING_TYPE_VALS: dict[str, int] = {
    name: val for val, name in PAGE_NUMBER_NUMBERING_TYPE_NAMES.items()
}


def strip_html_boilerplate(html_string: str) -> str:
    """Extract content between ``<body>`` tags if present."""
    if not html_string:
        return html_string
    match = re.search(r"<body[^>]*>(.*?)</body>", html_string, re.DOTALL | re.IGNORECASE)
    if match:
        return match.group(1).strip()
    return html_string


_DATA_URI_IMAGE_RE = re.compile(
    r"data:image/[^\"'\s);>]+;base64,[A-Za-z0-9+/=\s]+",
    re.IGNORECASE,
)
# Picture draw:frame wrappers in raw odf2xhtml output (body.xsl:1077-1128, 1503-1570):
# either self-closing / empty / holding only svg:title text (when no graphic is present),
# or holding an <img> (optionally in <p>) with optional duplicate svg:title text after it.
_PICTURE_WRAPPER_RE = re.compile(
    r'(<(div|span)\b[^>]*\bid="([^"]+)"[^>]*?)'
    r'(?:/>|>(?P<body>\s*(?:(?:<p\b[^>]*>\s*)?(?P<img><img\b[^>]*>)(?:\s*</p>)?[^<]*|[^<]*))</\2>)',
    re.IGNORECASE,
)
_NON_DATA_IMG_SRC_RE = re.compile(r'(\bsrc=")(?!data:)[^"]*(")', re.IGNORECASE)
_STYLE_ATTR_RE = re.compile(r'\bstyle="([^"]*)"', re.IGNORECASE)
_STYLE_DIM_RE = re.compile(r"(?:^|;)\s*((?:height|width)\s*:[^;]+)", re.IGNORECASE)
# The XHTML filter rewrites a fragment such as ``#2.3.4.Title.|outline`` into
# an HTML-safe id. The raw HyperLinkURL is put back on each exported anchor,
# in the order the source portions were copied.
# An <a> right before a picture's frame is the picture's own link only when that
# picture has a HyperLinkURL; otherwise it is a text link that starts with a picture.
_FRAME_IMG_AHEAD = (
    r'(?=[^>]*>(?:%s<(?:div|span)\b[^>]*\bid="(?P<picture>[^"]+)"[^>]*>'
    r"\s*(?:<p\b[^>]*>\s*)?<img\b)?)"
) % FRAME_HEAD
# Skip footnote/endnote internal anchors by their id (filter/source/xslt/odf2xhtml/export/xhtml/body.xsl:3220-3228,
# 3272-3285; xmloff names both footnotes and endnotes ftn<N>, xmloff/source/text/txtftne.cxx:138)
# so cloned notes in scratch docs do not consume text hyperlink URLs while an ordinary link to #ftnN still participates.
_ANCHOR_HREF_RE = re.compile(
    r'(<a\b(?![^>]*\bid="(?:body_)?ftn\d+")[^>]*?\bhref=")([^"]*)(")' + _FRAME_IMG_AHEAD,
    re.IGNORECASE,
)


def strip_embedded_image_data(html: str) -> str:
    """Remove inline ``data:image`` base64 payloads from exported HTML; external URLs unchanged."""
    if not html:
        return html
    return _DATA_URI_IMAGE_RE.sub("", html)


# LibreOffice's XHTML export gives every heading an empty outline anchor, ``<a id="a__…">``,
# named after the heading's text. A picture anchored inside the heading puts its whole base64
# data into that name, so a heading holding one embedded screenshot gets a
# 40-65 KB id (the picture twice: once in the id and once in src), even with
# include_images=false. Nothing in WriterAgent, nor the agent, uses these ids.
# shorten_outline_anchor_ids gives a long id a short, stable name, in the id and in any
# ``href="#…"`` that points to it.
_MAX_OUTLINE_ANCHOR_ID = 200
_LONG_OUTLINE_ANCHOR_RE = re.compile(r'(\b(?:id|href)="#?)(a__[^"]{%d,})(")' % _MAX_OUTLINE_ANCHOR_ID)


def shorten_outline_anchor_ids(html: str) -> str:
    """Replace outline anchor ids longer than ``_MAX_OUTLINE_ANCHOR_ID`` with ``a__<crc32>``."""
    if not html or "a__" not in html:
        return html
    return _LONG_OUTLINE_ANCHOR_RE.sub(lambda m: "%sa__%08x%s" % (m.group(1), zlib.crc32(m.group(2).encode("utf-8")), m.group(3)), html)


def _apply_image_export_options(content: str, *, include_images: bool) -> str:
    content = shorten_outline_anchor_ids(content)
    return content if include_images else strip_embedded_image_data(content)


def _truncate_html(content: str, max_chars: int) -> str:
    """Cut *content* to *max_chars* without ending inside a tag or an entity.

    A plain slice ``content[:max_chars]`` can hand the model an unclosed
    ``<a href="…`` or a trailing ``&nb``. The marker stays so
    get_content can set ``truncated``.
    """
    window = content[:max_chars]
    last_lt = window.rfind("<")
    last_gt = window.rfind(">")
    if last_lt > last_gt:
        window = window[:last_lt]
    amp = window.rfind("&")
    if amp >= 0 and ";" not in window[amp:]:
        window = window[:amp]
    return window + "\n\n[... truncated ...]"


def _has_pending_deletion(doc: Any) -> bool:
    """Same filter as ``TrackedDeletions``; cheaper because it reads no bounds."""
    redlines = uno_read(doc.getRedlines, None)
    if redlines is None or not uno_read(redlines.hasElements, False):
        return False
    return any(
        uno_read(lambda: rl.getPropertyValue("RedlineType"), None) == "Delete"
        for rl in iter_elements(redlines.createEnumeration())
    )


def _store_with_hidden_deletions(doc: Any, file_url: str, props: tuple[Any, ...]) -> None:
    # LO < 25.8 does not hide deletions during flat-ODF/XHTML export (core 7b31fb0c);
    # match 26.2's SwXMLExport::exportDoc by switching to show-insertions-only (1).
    # The display switch moves struck text, so it runs only when a Delete redline is
    # present (the hidden-copy path), avoiding bookmark/style side effects on live docs.
    if not lo_version_below(25, 8) or not _has_pending_deletion(doc):
        doc.storeToURL(file_url, props)
        return
    display = uno_read(lambda: doc.getPropertyValue("RedlineDisplayType"), None)
    if display not in (2, 3):
        doc.storeToURL(file_url, props)
        return
    was_modified_enabled = doc.disableSetModified()
    try:
        doc.setPropertyValue("RedlineDisplayType", 1)
        try:
            doc.storeToURL(file_url, props)
        finally:
            doc.setPropertyValue("RedlineDisplayType", display)
    finally:
        if was_modified_enabled:
            doc.enableSetModified()


def _read_filter_text(
    doc: Any,
    filter_name: str,
    ext: str = ".html",
    *,
    filter_options: str | None = None,
) -> str:
    with with_temp_buffer(ext=ext) as (path, file_url):
        props_list = [create_property_value("FilterName", filter_name)]
        if filter_options is not None:
            props_list.append(create_property_value("FilterOptions", filter_options))
        props = tuple(props_list)
        if filter_name in (FLAT_ODF_FILTER, XHTML_FILTER):
            _store_with_hidden_deletions(doc, file_url, props)
        else:
            doc.storeToURL(file_url, props)
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read()


def _store_flat_odf_showing_changes(model: Any, ctx: Any, file_url: str) -> None:
    """Write *model* to *file_url* as flat ODF without hiding pending deletions.

    Every ODF store hides pending deletions while it runs and shows them again
    afterwards (``SwXMLExport::exportDoc`` in ``xmlexp.cxx`` and
    ``SwXMLWriter::Write_`` in ``wrtxml.cxx``). Showing them again
    (``SwRangeRedline::MoveFromSection``, ``docredln.cxx``) renames bookmarks in
    struck text to ``… Copy 1`` and gives a paragraph struck with its mark the
    next paragraph's style. ``exportDoc`` skips that switch when the info set
    has ``ShowChanges``, so this calls the exporter the flat-ODF filter uses
    (``ODT_FlatXML.xcu``) with that property added; it also skips ``FixZOrder``,
    which would reorder the live draw page; the copy keeps the document's own
    z-order. Deletions are written inline as ``text:change-start/end``, and
    LibreOffice loads them back as the same pending deletions. The export marks
    the document modified, which ``disableSetModified`` prevents.
    """
    smgr = ctx.getServiceManager()
    writer = smgr.createInstanceWithContext("com.sun.star.xml.sax.Writer", ctx)
    # SAXWriter::endDocument closes the stream (sax/source/expatwrap/saxwriter.cxx).
    writer.setOutputStream(
        smgr.createInstanceWithContext("com.sun.star.ucb.SimpleFileAccess", ctx).openFileWrite(file_url)
    )
    info = smgr.createInstanceWithContext("com.sun.star.beans.PropertyBag", ctx)
    # Presence suppresses the switch; True sets the copy's ShowRedlineChanges view setting.
    info.addProperty("ShowChanges", 0, True)
    info.addProperty("BaseURI", 0, file_url)
    exporter = smgr.createInstanceWithArgumentsAndContext(
        "com.sun.star.comp.Writer.XMLOasisExporter", (writer, info), ctx
    )
    exporter.setSourceDocument(model)
    was = model.disableSetModified()
    try:
        if not exporter.filter(()):
            raise ToolExecutionError("Could not read the document (the flat-ODF copy could not be written).")
    finally:
        if was:
            model.enableSetModified()


class _hidden_copy_showing_changes:
    """Context manager yielding a hidden scratch copy of *model* that keeps its pending deletions.

    Implemented as a class rather than ``@contextmanager`` because generator
    ``__exit__`` assigns ``__traceback__`` while unwinding, which pyuno routes
    into the UNO struct (``pyuno/source/module/uno.py:_uno_struct__setattr__``),
    rewriting UNO exceptions (see ``docs/framework/exception-policy.md``).
    """

    def __init__(self, model: Any, ctx: Any) -> None:
        self._model: Any = model
        self._ctx: Any = ctx
        self._temp_buf: with_temp_buffer | None = None
        self._copy: Any = None

    def __enter__(self) -> Any:
        temp_buf = with_temp_buffer(ext=FODT_EXTENSION)
        _path, url = temp_buf.__enter__()
        try:
            _store_flat_odf_showing_changes(self._model, self._ctx, url)
            copy = load_scratch_document(get_desktop(self._ctx), url)
        except Exception as e:
            temp_buf.__exit__(None, None, None)
            reraise_if_disposed(e)
            if isinstance(e, ToolExecutionError):
                raise
            raise ToolExecutionError("Could not read the document (%s)." % _reason(e)) from e
        except BaseException:
            temp_buf.__exit__(None, None, None)
            raise
        if copy is None:
            temp_buf.__exit__(None, None, None)
            raise ToolExecutionError("Could not read the document (no scratch document).")
        self._temp_buf = temp_buf
        self._copy = copy
        return copy

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: Any,
    ) -> None:
        copy = self._copy
        temp_buf = self._temp_buf
        self._copy = None
        self._temp_buf = None
        try:
            if copy is not None:
                best_effort(
                    lambda: close_scratch_document(copy),
                    "_hidden_copy_showing_changes: close copy failed",
                )
        finally:
            if temp_buf is not None:
                temp_buf.__exit__(exc_type, exc, tb)


# Mark every block tag from the legacy StarWriter export so even a single lifted <p> is refused on write-back.
_FALLBACK_BLOCK_TAG_RE = re.compile(
    r"<(p|h[1-6]|li|ol|ul|table|div|blockquote|pre)(?=[\s>/])(?![^>]*\bdata-lo-fallback\b)",
    re.IGNORECASE,
)

# Match either the explicit marker or StarWriter-only signatures inside HTML start tags (e.g. if the marker was stripped
# or from an older read; StarWriter adds -western/-cjk/-ctl script suffixes to classes, which the XHTML read never emits).
# Confining matches to start tags avoids refusing ordinary text that merely names the marker or a class.
_LEGACY_FALLBACK_SIGNATURE_RE = re.compile(
    r"""(?ix)
    <[a-z][^<>]*\sdata-lo-fallback\b
    | <sdfield\b
    | <[a-z][^<>]*\bclass\s*=\s*["'][^"']*\bsd(?:footnote|endnote)(?:anc|sym)\b
    | <[a-z][^<>]*\bclass\s*=\s*["'][^"']*\b(?:western|cjk|ctl)\b
    """
)


def is_legacy_fallback_html(html: str) -> bool:
    """Return True when *html* carries a legacy StarWriter fallback marker or signature."""
    return bool(html and _LEGACY_FALLBACK_SIGNATURE_RE.search(html))


def _mark_legacy_fallback_html(html: str) -> str:
    """Tag block elements from the legacy StarWriter export so apply_content refuses them."""
    if not html:
        return html
    return _FALLBACK_BLOCK_TAG_RE.sub(r'<\1 data-lo-fallback="1"', html)


def _append_starwriter_fallback_warning(
    walk_warnings: list[str] | None, *, deletions: bool = False
) -> None:
    if walk_warnings is None:
        return
    warning = (
        "This content came from the legacy HTML export: it has no style tokens and must not "
        "be written back; use it to read, and edit with target='search' and plain text or "
        "with content taken from smaller scope='range' reads."
    )
    if deletions:
        warning += (
            " Pending tracked deletions are left out; a wholly deleted paragraph shows as "
            "an empty one."
        )
    walk_warnings.append(warning)


def _export_starwriter_html(doc: Any) -> str:
    # EmbedImages inlines graphics as data URLs instead of writing *_html_*.png sidecar files beside the temp HTML.
    html = strip_html_boilerplate(
        _read_filter_text(doc, HTML_WRITER_FILTER, filter_options="EmbedImages")
    )
    return _mark_legacy_fallback_html(html)


def _export_xhtml(doc: Any) -> str:
    """Export *doc* via the XHTML Writer File filter; return the raw XHTML string."""
    return _read_filter_text(doc, XHTML_FILTER, ext=XHTML_EXTENSION)


@dataclass(frozen=True)
class _AutostyleMaps:
    """Sidecar data parsed from one flat-ODF export."""

    parents: dict[str, str] = field(default_factory=dict)
    overrides: dict[str, str] = field(default_factory=dict)
    list_styles: dict[str, str] = field(default_factory=dict)
    outline_numbered_styles: frozenset[str] = frozenset()
    list_restarts: dict[int, int] = field(default_factory=dict)
    bookmark_ranges: dict[str, xhtml_post.BookmarkRangeSpec] = field(default_factory=dict)
    sections: list[str] = field(default_factory=list)
    ambiguous_styles: dict[str, list[str]] = field(default_factory=dict)
    text_line_through: set[str] = field(default_factory=set)
    text_no_line_through: set[str] = field(default_factory=set)
    para_line_through: set[str] = field(default_factory=set)
    text_case: dict[str, str] = field(default_factory=dict)
    para_case: dict[str, str] = field(default_factory=dict)
    text_fonts: dict[str, str] = field(default_factory=dict)
    automatic_color: set[str] = field(default_factory=set)
    colored_paras: set[str] = field(default_factory=set)
    has_ruby: bool | None = None
    has_tabs: bool | None = None
    has_field_nbsp: bool = False
    space_runs: xhtml_post.SpaceRuns | None = None


def _collection_names(getter: Callable[[], Any]) -> tuple[str, ...]:
    coll = uno_read(getter, None)
    if coll is None:
        return ()
    return tuple(uno_read(lambda: coll.getElementNames(), ()))


def _autostyle_maps(
    doc: Any,
    fodt: str | None = None,
    *,
    numbering_styles: tuple[str, ...] | None = None,
    ambiguous_para_css: dict[str, set[str]] | None = None,
    need_sections: bool = False,
    need_space_runs: bool = False,
) -> _AutostyleMaps:
    """Return an ``_AutostyleMaps`` from *doc*'s flat-ODF sidecar.

    Exports *doc* as flat ODF when *fodt* is None; otherwise parses *fodt*.
    ``parents`` (Pn -> base style name) lets the read path recover an autostyle paragraph's real
    style name when the XHTML CSS fingerprint matches nothing. ``overrides`` (Pn -> CSS text) is
    the paragraph's DIRECT formatting, which the flattened XHTML cannot distinguish from inherited
    values. ``list_styles`` (style/Pn -> named UNO NumberingStyleName; an autostyle whose own list
    style is automatic, ``Outline``, or empty maps to ``""``, so it does not inherit its parent's),
    ``outline_numbered_styles`` (named paragraph styles numbered by ``Outline`` or a parent so
    unnumbered headings emit ``data-lo-list-unnumbered="true"``),
    and ``list_restarts`` (body li index -> start value) preserve custom numbering formats and
    continuation vs restart. ``bookmark_ranges`` maps range bookmark names to their end locations
    (since ``xhtml/body.xsl:3307`` drops ``text:bookmark-end``).
    ``sections`` and ``ambiguous_styles`` are populated only when section ids or CSS style suffixes
    collide in the document, to disambiguate them in document order.
    ``has_ruby`` is True when the sidecar contains ``<text:ruby`` (None on failure so the caller
    walks portions); ``has_tabs`` is True when ``<text:tab`` is present (False lets the read
    side keep 8 leading spaces at paragraph start as spaces); ``has_field_nbsp`` is True when
    a literal U+00A0 follows a field in the sidecar (keeping wrapped nbsp after a field span
    instead of normalizing it to a space); ``space_runs`` tells a tab from
    8 spaces elsewhere, and is filled only with *need_space_runs*.

    All fields come from one export. Returns an empty ``_AutostyleMaps()`` on any failure.

    Both scopes report overrides: the range path copies the source paragraphs' direct formatting
    onto the temp document first (see paint_direct_formatting)."""
    def read_maps() -> _AutostyleMaps:
        sidecar = _read_filter_text(doc, FLAT_ODF_FILTER, ext=FODT_EXTENSION) if fodt is None else fodt
        parents, overrides = xhtml_post.parse_fodt_autostyles(sidecar)
        text_lt, text_no_lt = xhtml_post.parse_fodt_text_line_through_sets(sidecar)
        text_case, para_case = xhtml_post.parse_fodt_text_case(sidecar)
        automatic_color, colored_paras = xhtml_post.parse_fodt_automatic_color(sidecar)
        return _AutostyleMaps(
            parents=parents,
            overrides=overrides,
            list_styles=xhtml_post.parse_fodt_list_styles(sidecar, numbering_styles=numbering_styles),
            outline_numbered_styles=xhtml_post.parse_fodt_outline_numbered_styles(sidecar),
            list_restarts=xhtml_post.parse_fodt_list_restarts(sidecar),
            bookmark_ranges=xhtml_post.parse_fodt_bookmark_ranges(sidecar),
            sections=xhtml_post.parse_fodt_section_names(sidecar) if need_sections else [],
            ambiguous_styles=(
                xhtml_post.parse_fodt_ambiguous_para_styles(sidecar, ambiguous_para_css)
                if ambiguous_para_css
                else {}
            ),
            text_line_through=text_lt,
            text_no_line_through=text_no_lt,
            para_line_through=xhtml_post.parse_fodt_para_line_through(sidecar),
            text_case=text_case,
            para_case=para_case,
            text_fonts=xhtml_post.parse_fodt_text_fonts(sidecar),
            automatic_color=automatic_color,
            colored_paras=colored_paras,
            has_ruby="<text:ruby" in sidecar,
            has_tabs="<text:tab" in sidecar,
            has_field_nbsp=xhtml_post.has_field_nbsp(sidecar),
            space_runs=xhtml_post.parse_fodt_space_runs(sidecar) if need_space_runs else None,
        )

    return best_effort(read_maps, "_autostyle_maps: flat-ODF export failed", _AutostyleMaps())


_COPY_PORTION_LIMIT = 50000


def _visible_portions(
    para: Any,
    limit: int = _COPY_PORTION_LIMIT,
    truncated_out: list[str] | None = None,
    state: DeletionState | None = None,
) -> Iterator[Any]:
    """Visible portions for offset paint. Same walk as the text helper.

    Aborts on portion enum / type failure so later runs are not painted at a
    drifted offset. ``get_string_without_tracked_deletions`` continues past a
    bad portion instead — that is the only intentional divergence.

    When the portion walk hits *limit*, log and append ``walk_cap_warning`` to
    *truncated_out* so truncated range reads are visible instead of omitting later
    Char* runs without a signal.
    """
    hit: list[int] = []
    yield from visible_portions(
        para, abort_on_portion_error=True, limit=limit, truncated_out=hit, state=state
    )
    if hit:
        msg = walk_cap_warning("text portions", hit[0], limit)
        log.warning("%s", msg)
        if truncated_out is not None:
            truncated_out.append(msg)


def _hyperlink_urls(portions: list[tuple[Any, str]]) -> list[str]:
    """One URL per hyperlink run of a paragraph, in order.

    The XHTML filter emits one ``<a>`` per run, not per text portion, and it
    rewrites the fragment. A bold split or a preserve-format replace leaves two
    portions with the same URL and one anchor; writing every portion would put
    the extra URL on the next anchor. A portion with no URL separates runs, so
    two copies of the same URL with plain text between them stay two anchors.
    A picture in the scratch copy ends the link run and the filter writes two
    anchors: an empty ``Frame`` portion resets *previous* when its URL differs
    from the surrounding link. The source document reports the text link's URL on
    the ``Frame``, whereas the scratch copy reports ``''``, and that difference
    tells one anchor from two.
    """
    urls = []
    previous = None
    for portion, chunk in portions:
        if not chunk:
            if uno_read(lambda: portion.getPropertyValue("TextPortionType"), "") == "Frame":
                url = uno_read(lambda: portion.getPropertyValue("HyperLinkURL"), "")
                if url != previous:
                    previous = None
            continue
        url = uno_read(lambda: portion.getPropertyValue("HyperLinkURL"), "")
        if not url:
            previous = None
            continue
        if url == previous:
            continue
        urls.append(url)
        previous = url
    return urls


def _picture_urls(doc: Any) -> dict[str, str]:
    """Map exported picture wrapper ids to non-empty ``HyperLinkURL`` values.

    ``create-href`` (``common/body.xsl``) builds ``#a_`` from all descendant text including
    base64 image data, so picture links cannot be paired by count. Keys are built through
    ``build_xhtml_id_map`` so names with spaces or punctuation (e.g. ``Picture 1`` ->
    ``Picture_1``) resolve to their URL, while colliding ids are skipped.
    """
    graphics = doc.getGraphicObjects()
    names = list(graphics.getElementNames())
    by_name: dict[str, str] = {}
    for name in names:
        url = graphics.getByName(name).getPropertyValue("HyperLinkURL")
        if url:
            by_name[name] = url
    if not by_name:
        return {}
    id_map = xhtml_post.build_xhtml_id_map(names)
    return {
        key: by_name[matches[0]]
        for key, matches in id_map.items()
        if len(matches) == 1 and matches[0] in by_name
    }


def _picture_url(match: re.Match[str], picture_urls: dict[str, str]) -> str | None:
    """Return the picture's own ``HyperLinkURL`` when *match* immediately precedes a linked picture wrapper."""
    name = match["picture"]
    return picture_urls.get(html_unescape(name)) if name else None


def _restore_anchor_hrefs(
    content: str,
    urls: list[str],
    anchor_re: re.Pattern[str],
    picture_urls: dict[str, str],
) -> str:
    """Write *urls* back onto exported anchors matching *anchor_re*. The filter does not keep ``|outline``."""
    if not content:
        return content
    remaining = iter(urls)

    def _replace(match: re.Match[str]) -> str:
        url = _picture_url(match, picture_urls) or next(remaining, None)
        if url is None:
            return match.group(0)
        return match.group(1) + html_escape(url, quote=True) + match.group(3)

    return anchor_re.sub(_replace, content)


# In LibreOffice's XSLT export (filter/source/xslt/odf2xhtml/export/common/body.xsl
# template create-href and common/table_of_content.xsl), an "|outline" link is written
# as "#a_" + the link's own visible text, so the heading target is lost. Footnote anchors
# (#ftn0) sit between them in the exported HTML, so only #a_ hrefs are paired with
# only outline URLs, and only when the counts agree. A tracked deletion that splits
# across a hyperlink leaves empty <a href="#a_"/> anchors in the split paragraphs;
# requiring at least one char after #a_ skips them so the count guard still matches.
_EXPORTED_OUTLINE_HREF_RE = re.compile(
    r'(<a\b[^>]*?\bhref=")(#a_[^"]+)(")' + _FRAME_IMG_AHEAD, re.IGNORECASE
)


def _is_outline_url(url: str) -> bool:
    return "|outline" in url or "%7Coutline" in url


def _put_outline_urls(content: str, urls: list[str], picture_urls: dict[str, str]) -> str:
    """Pure: write the outline URLs among *urls* onto exported #a_ anchors, in order; text unchanged on count mismatch."""
    outline_urls = [u for u in urls if _is_outline_url(u)]
    anchor_count = sum(
        1 for m in _EXPORTED_OUTLINE_HREF_RE.finditer(content) if _picture_url(m, picture_urls) is None
    )
    if anchor_count != len(outline_urls):
        log.debug(
            "_put_outline_urls: count mismatch (%d #a_ hrefs vs %d outline URLs); leaving text links unchanged",
            anchor_count,
            len(outline_urls),
        )
        outline_urls = []
    return _restore_anchor_hrefs(content, outline_urls, _EXPORTED_OUTLINE_HREF_RE, picture_urls)


def _body_hyperlink_urls(model: Any) -> list[str]:
    body = model.getText()
    urls: list[str] = []
    for para, state in iter_xtext_paragraphs(body, TrackedDeletions(model).state_at(body)):
        urls.extend(_hyperlink_urls(list(_visible_portions(para, state=state))))
    return urls


def _restore_outline_hrefs(model: Any, content: str) -> str:
    """Full-read counterpart of the range path's _restore_anchor_hrefs.

    Walks only body and table paragraphs; outline links in frames, footnotes, or
    headers make the counts differ, and the guard in ``_put_outline_urls`` then
    leaves text links unchanged. Note that ``iter_xtext_paragraphs`` walks tables
    via ``getCellNames()`` (``lcl_InspectLines`` in
    ``sw/source/core/unocore/unotbl.cxx:567``), which visits sub-cells of an
    old-style split cell before later columns in the same visual row, so
    outline links in such a table can be paired in ``getCellNames()`` order
    rather than export order. A walk failure returns *content* rather than
    raising so a cosmetic restore failure cannot push the whole read onto the
    StarWriter fallback (which would drop every style token).
    """
    if 'href="#a_' not in content:
        return content
    try:
        urls = _body_hyperlink_urls(model)
        picture_urls = _picture_urls(model)
    except Exception as exc:
        reraise_if_disposed(exc)
        log.debug("_restore_outline_hrefs: portion walk failed", exc_info=True)
        return content
    return _put_outline_urls(content, urls, picture_urls)


def _starts_before(text: Any, left: Any, right: Any) -> bool:
    """True when *left* is strictly before *right* (``compareRegionStarts`` == 1)."""
    return text.compareRegionStarts(left, right) == 1


def _ends_after(text: Any, left: Any, right: Any) -> bool:
    """True when *left* ends strictly after *right* (``compareRegionEnds`` == -1)."""
    return text.compareRegionEnds(left, right) == -1


def _element_overlaps(text: Any, element: Any, source: Any) -> bool:
    """True when *element* and *source* share a character.

    SwXText::ComparePositions (sw/source/core/unocore/unotext.cxx) throws only
    when a range is not in this text. The caller's window comes from that same
    text, so a failure means the read cannot place the paragraph, and the
    range read raises instead of guessing.
    """
    return (
        _starts_before(text, element.getStart(), source.getEnd())
        and _ends_after(text, element.getEnd(), source.getStart())
    )


class _TableStartRange(NamedTuple):
    """Range-like value for a selection that starts inside a body table and ends in the body."""

    text: Any
    anchor: Any
    end: Any

    def getText(self) -> Any:
        return self.text

    def getStart(self) -> Any:
        return self.anchor

    def getEnd(self) -> Any:
        return self.end


def _table_start_range(body: Any, start: Any, end: Any) -> _TableStartRange | None:
    """Resolve a table-start/body-end selection to the outer body table's anchor."""
    body.createTextCursorByRange(end)
    last_anchor: Any = None
    for el in iter_elements(body.createEnumeration()):
        if not supports_service(el, "com.sun.star.text.TextTable"):
            continue
        anchor = el.getAnchor()
        if not starts_at_or_after(body, start, anchor):
            break
        last_anchor = anchor
    return _TableStartRange(body, last_anchor, end) if last_anchor is not None else None


def _selection_cursor(model: Any, selection: Any | None = None) -> Any | None:
    """The current selection (or explicit *selection* range) as a cursor in its own text, or None.

    Selection scope builds a cursor in the selection's own XText instead of body
    character offsets, so index/TOC selections do not export a later body paragraph.

    A selection starting in a body table and ending in the body has two forms:
    Ctrl+A (``SwCursorShell::ExtendedSelectAll``, ``sw/source/core/crsr/crsrsh.cxx``)
    gives ``SwXCell`` whose ``createXTextCursorByRangeImpl`` (``unotbl.cxx``) returns
    None for an end outside the cell, and a programmatic ``SwXBodyText`` range whose
    ``start`` is inside a cell causes ``createTextCursorByRange`` to raise (interactive
    Shift+arrow cannot leave a table because ``SwCursor::IsSelOvr`` in
    ``sw/source/core/crsr/swcrsr.cxx`` restores the saved position). Both fall back
    to ``_table_start_range``.
    """
    found = get_writer_selection_positions(model, selection=selection)
    if not found:
        return None
    text, start, end = found

    def select() -> Any:
        if (
            uno_read(lambda: text.createTextCursorByRange(start), None) is None
            or uno_read(lambda: text.createTextCursorByRange(end), None) is None
        ):
            return _table_start_range(model.getText(), start, end)
        cursor = text.createTextCursorByRange(start)
        cursor.gotoRange(end, True)
        return cursor

    return best_effort(select, "_selection_cursor failed")


def _trim_to_source(
    text: Any, element: Any, para_text: str, source: Any, opened: bool
) -> tuple[int, int]:
    """Visible-text window of *element* that lies inside *source*."""
    # getStart/getEnd and region comparisons run on ranges from the same text;
    # any failure raises to the outer handler so the slice does not guess.
    start_inside = _starts_before(text, element.getStart(), source.getStart())
    end_inside = _ends_after(text, element.getEnd(), source.getEnd())
    if not start_inside and not end_inside:
        return 0, len(para_text)
    trim_start = 0
    trim_end = len(para_text)
    if start_inside:
        cur = text.createTextCursorByRange(element.getStart())
        cur.gotoRange(source.getStart(), True)
        trim_start = len(get_string_without_tracked_deletions(cur, DeletionState(opened)))
    if end_inside:
        cur = text.createTextCursorByRange(element.getStart())
        cur.gotoRange(source.getEnd(), True)
        trim_end = len(get_string_without_tracked_deletions(cur, DeletionState(opened)))
    return trim_start, trim_end


# (element, visible para text, tables just before it, opened inside a tracked
# deletion, the request's shared TrackedDeletions) -> (tables inside the window,
# (trim_start, trim_end) in visible coordinates (_visible_portions, tracked
# deletions removed) or None to skip the element). Tables are read whole.
_Window = Callable[[Any, str, "list[Any]", bool, "TrackedDeletions | None"], "tuple[list[Any], tuple[int, int] | None]"]


def _selection_window(text: Any, source: Any) -> tuple[Callable[[Any], bool], _Window]:
    """Window filter and stop predicate for selection-range export."""
    def past_end(el: Any) -> bool:
        return starts_at_or_after(text, el.getStart(), source.getEnd())

    def window(
        el: Any, para_text: str, tables: list[Any], opened: bool, _deletions: TrackedDeletions | None
    ) -> tuple[list[Any], tuple[int, int] | None]:
        # A table has no getStart; its anchor is a point inside its first cell.
        # >= at start is needed because _TableStartRange.getStart() can be the table's own anchor.
        inside = [
            t for t in tables
            if _starts_before(text, t.getAnchor(), source.getEnd())
            and starts_at_or_after(text, t.getAnchor(), source.getStart())
        ]
        if past_end(el) or not _element_overlaps(text, el, source):
            return inside, None
        return inside, _trim_to_source(text, el, para_text, source, opened)

    return past_end, window


def _offset_window(start: int, end: int) -> tuple[Callable[[Any], bool], _Window]:
    """Window filter for character-offset slice export.

    Counts as ``text_helpers._body_blocks`` does: each element is its visible
    text plus one break. Tables are read whole when the range touches them.
    The walk stops once the running offset reaches ``end``, because every later
    element starts at or after ``pos``, so ``window`` could not include it.
    Element and table offsets only grow.
    """
    pos = 0

    def window(
        el: Any, para_text: str, tables: list[Any], opened: bool, deletions: TrackedDeletions | None
    ) -> tuple[list[Any], tuple[int, int] | None]:
        nonlocal pos
        inside = []
        for table in tables:
            table_start = pos
            # Same TrackedDeletions as _body_blocks, so table cells are counted the same way and not re-walked per cell.
            pos += len(table_visible_text(table, opened, deletions=deletions)) + 1
            if table_start < end and pos > start:
                inside.append(table)
        para_start = pos
        para_end = para_start + len(para_text)
        pos = para_end + 1
        if para_end < start or (para_text and para_end == start) or para_start >= end:
            return inside, None
        return inside, (max(0, start - para_start), len(para_text) - max(0, para_end - end))

    return (lambda _el: pos >= end), window


def _copy_formula_runs(
    para: Any,
    portions: list[tuple[Any, str]],
    trim_start: int,
    trim_end: int,
    temp_doc: Any,
    temp_text: Any,
    temp_cursor: Any,
    math_records: list[tuple[str, str, bool]],
    *,
    allow_display: bool = True,
) -> None:
    """Copy formula, graphic, and text runs into *temp_text*, recording placeholders."""
    display_block = allow_display and is_display_formula_paragraph(para, portions)
    cur_offset = 0
    for p, chunk in portions:
        run_len = len(chunk)
        run_start = cur_offset
        run_end = cur_offset + run_len
        cur_offset += run_len
        emb = portion_math_embed(p)
        if emb is not None:
            # A formula portion can be zero-length; keep it when it sits inside the window.
            if run_start < trim_start or run_start > trim_end:
                continue
            slice_text = range_copy.record_math_placeholder(math_records, emb, display_block=display_block)
        elif not chunk and uno_read(lambda: p.getPropertyValue("TextPortionType"), "") == "Frame":
            if trim_start <= run_start <= trim_end:
                range_copy.clone_graphics(p, temp_doc, temp_text, temp_cursor)
            continue
        else:
            if run_end <= trim_start or run_start >= trim_end:
                continue
            s_start = max(0, trim_start - run_start)
            s_end = run_len - max(0, run_end - trim_end)
            slice_text = chunk[s_start:s_end]
        if not slice_text:
            continue
        range_copy.copy_text_run(p, temp_text, temp_cursor, slice_text)


def _seek_offset(
    model: Any, body: Any, start: int, deletions: TrackedDeletions
) -> tuple[Any, int] | None:
    """Paragraph start at or before visible offset *start*, and that paragraph's visible offset.

    Cursor steps are not visible characters (fields expand; dummy characters are dropped),
    so each guess is measured. A pass inside a deletion jumps to that deletion's start, so
    the loop ends. None when the landing's visible offset is 0: that paragraph keeps
    ``TrackedDeletions.state_at``. None also when the lead cannot be measured, and the
    caller walks from the start.
    """
    widths = body_lead_widths(model, body, deletions)
    if widths is None:
        return None
    cur = body.createTextCursor()
    go_right(cur, start, False)
    cur.gotoStartOfParagraph(False)
    pos = visible_lead_length(body, cur.getStart(), widths)
    while True:
        joined = deletions.joining_start(body, cur.getStart())
        if pos <= start and joined is None:
            break
        prev = pos
        if joined is not None:
            # Safe only here: this function returns None unless body_lead_widths returned
            # widths, and hidden_widths does that only when a body cursor opened at every
            # deletion start.
            cur.gotoRange(joined, False)
        else:
            go_left(cur, pos - start, False)
        cur.gotoStartOfParagraph(False)
        pos = visible_lead_length(body, cur.getStart(), widths)
        if pos >= prev:
            return None
    return (cur.getStart(), pos) if pos > 0 else None


def _selection_start(text: Any, source: Any, deletions: TrackedDeletions) -> Any | None:
    """Paragraph where a selection walk can begin, or None to walk the whole text.

    None for a ``_TableStartRange`` and for the text's first paragraph, which keeps
    ``TrackedDeletions.state_at``. A deletion that runs into the selected paragraph
    steps back to a paragraph it does not cover.
    """
    if isinstance(source, _TableStartRange):
        return None
    cur = text.createTextCursorByRange(source.getStart())
    cur.gotoStartOfParagraph(False)
    while deletions.joining_start(text, cur.getStart()) is not None:
        if not cur.gotoPreviousParagraph(False):
            return None
    back = text.createTextCursorByRange(cur.getStart())
    return cur.getStart() if back.goLeft(1, False) else None


def _elements_between(text: Any, start: Any, end: Any) -> Iterator[Any]:
    """Elements of *text* from *start* through *end*.

    A cursor enumeration drops the empty paragraph after a table
    (``SwXParagraphEnumerationImpl::IgnoreLastElement``, ``unoobj2.cxx``). The walk
    flushes a buffered table only when the next paragraph arrives, so that paragraph
    is read from the span's end when the last element was a table.
    """
    span = text.createTextCursorByRange(start)
    span.gotoRange(end, True)
    last = None
    for el in iter_elements(span.createEnumeration()):
        last = el
        yield el
    if last is not None and is_text_table(last):
        tail = text.createTextCursorByRange(span.getEnd())
        yield from iter_elements(tail.createEnumeration())


def _copy_window_to_scratch(
    model: Any,
    temp_doc: Any,
    elements: Iterable[Any],
    deletions: TrackedDeletions,
    state: DeletionState,
    past_end: Callable[[Any], bool],
    window: _Window,
    walk_warnings: list[str] | None,
) -> (
    tuple[
        list[Any],
        list[tuple[str, str, bool]],
        list[xhtml_post.ListParagraphMeta],
        list[xhtml_post.HeadingLabel],
    ]
    | None
):
    """Copy *elements* matching *window* into *temp_doc*.

    *elements* and *state* come from the caller. A jump passes the paragraphs from the
    landing point with a fresh ``DeletionState``; otherwise *elements* is the whole text
    and *state* is ``TrackedDeletions.state_at``.

    Returns (copied_ruby, math_records, list_paragraphs, headings), or None when no element was copied.
    """
    temp_text = temp_doc.getText()
    temp_cursor = temp_text.createTextCursor()
    style_cache: dict[str, Any] = {}
    list_lookup = _ListStyleLookup(model)
    auto_scratch: dict[tuple[str, str], tuple[str, str]] = {}
    copied_list_meta: list[xhtml_post.ListParagraphMeta] = []
    copied_headings: list[xhtml_post.HeadingLabel] = []
    added_any = False
    copied_ruby = []
    math_records: list[tuple[str, str, bool]] = []

    tables: list[Any] = []
    open_bookmarks: dict[str, Any] = {}
    scratch_batch = range_copy.ScratchFieldBatch()
    need_break = False
    prev_in_list = False
    prev_copied_para = False
    host_math_start = 0
    prev_heading_idx: int | None = None

    def _next_scratch_paragraph() -> None:
        nonlocal prev_in_list
        range_copy.begin_next_paragraph(temp_text, temp_cursor)
        if prev_in_list:
            # A paragraph break copies the previous paragraph's direct list attributes.
            clear_direct_numbering(temp_cursor)
            prev_in_list = False

    def _range_before_inserted_text(inserted: str) -> Any:
        cur = temp_text.createTextCursor()
        cur.gotoEnd(False)
        if inserted:
            go_left(cur, len(inserted), False)
        return cur.getStart()

    for el in elements:
        if supports_service(el, "com.sun.star.text.TextTable"):
            tables.append(el)
            continue
        done = past_end(el)
        if done and not tables:
            break

        # Same _visible_portions walk as get_string_without_tracked_deletions so
        # paint offsets match the helper string. Still walk here (not just the
        # helper) because we need the portion objects to copy Char* properties.
        opened, merged = state.begin_paragraph()
        portions = list(_visible_portions(el, truncated_out=walk_warnings, state=state))
        state.end_paragraph(merged)
        para_text = "".join(chunk for _unused, chunk in portions)
        struck = state.strikes_paragraph(el, opened)

        inside, trim = window(el, para_text, tables, opened, deletions)
        if deletions:
            # A table struck by a spanning deletion or by Delete Table is not live content.
            inside = [t for t in inside if not range_copy.table_is_struck(model, t, DeletionState(opened))]
        tables = []
        for table in inside:
            temp_cursor.gotoEnd(False)
            if need_break:
                _next_scratch_paragraph()
            # Range reads with include_images=False emit placeholders named after the clone;
            # keeping the source name (when unused in temp_doc) prevents a later write-back
            # (image_placeholders) from restoring a different picture of that name.
            range_copy.copy_table(
                model,
                table,
                temp_doc,
                temp_text,
                temp_cursor,
                deletions,
                math_records,
                mark_struck=True,
                scratch_batch=scratch_batch,
            )
            for para, table_state in iter_table_paragraphs(table):
                copied_ruby.extend(
                    html_ruby.ruby_spans_in_window(para, 0, len(para.getString()), table_state)
                )
            # range_copy._copy_cell_xtext sets OutlineLevel only on cell paragraphs without a list
            # rule, so any list-rule cell paragraph (numbered or unnumbered entry) exports as <p>
            # without an anchor, and the walk must skip it.
            _walk_table_headings(model, table, deletions, copied_headings, include_list=False)
            need_break = False
            prev_copied_para = False
            prev_heading_idx = None
            added_any = True
        if done:
            break
        if trim is None:
            prev_copied_para = False
            prev_heading_idx = None
            continue
        trim_start, trim_end = trim
        # Paragraphs always have ParaStyleName. Read it only for a paragraph the window keeps.
        style = el.getPropertyValue("ParaStyleName") or ""
        has_formula = any(portion_math_embed(p) is not None for p, _unused in portions)
        para_text = para_text[trim_start:trim_end]
        merging = merged and prev_copied_para
        if merging and struck:
            continue
        # Accept All joins the continuation's text into the host paragraph, so the
        # host's formulas become inline; keeping $$ would make write-back split it again.
        # Formula-only continuations keep the host's flag (same rule as iter_writer_math_objects).
        if merging and has_visible_non_math_text(portions):
            range_copy.demote_display(math_records, host_math_start)
        temp_cursor.gotoEnd(False)
        base_range: Any = None
        if merging:
            if prev_heading_idx is not None and para_text:
                prev_h = copied_headings[prev_heading_idx]
                copied_headings[prev_heading_idx] = xhtml_post.HeadingLabel(
                    prev_h.level, prev_h.label, prev_h.text + para_text, prev_h.is_list
                )
            src_style = None
        else:
            if need_break:
                _next_scratch_paragraph()
            need_break = True
            host_math_start = len(math_records)
            applied = range_copy.apply_temp_para_style(temp_doc, temp_cursor, style, model)
            # Copy list state even on struck paragraphs so DELETED_MARK drops only the struck <li>
            # without splitting the surrounding list or misaligning ListParagraphMeta (matching
            # _list_paragraph_ids on full reads).
            meta = _copy_paragraph_list_state(model, el, temp_doc, temp_cursor, list_lookup, auto_scratch)
            if meta is not None:
                copied_list_meta.append(meta)
            prev_in_list = meta is not None
            found = _outline_label(el)
            if found is not None:
                copied_headings.append(found.to_heading(para_text))
                prev_heading_idx = len(copied_headings) - 1
            else:
                prev_heading_idx = None
            prev_copied_para = not struck
            src_style = range_copy.source_style(model, style, style_cache) if applied else None

        if not has_formula:
            if merging:
                if para_text:
                    temp_text.insertString(temp_cursor, para_text, False)
                base_range = _range_before_inserted_text(para_text)
            else:
                temp_cursor.setString(para_text + xhtml_post.DELETED_MARK if struck else para_text)
            range_copy.paint_direct_formatting(
                el, portions, temp_text, trim_start, trim_end, src_style, base_range=base_range
            )
            if not struck:
                range_copy.clone_paragraph_bookmarks(
                    el,
                    temp_doc,
                    temp_text,
                    trim_start,
                    trim_end,
                    opened_in_delete=opened,
                    open_bookmarks=open_bookmarks,
                    base_range=base_range,
                )
            range_copy.clone_window_objects(
                model,
                el,
                portions,
                temp_doc,
                temp_text,
                trim_start,
                trim_end,
                deletions,
                base_range=base_range,
                scratch_batch=scratch_batch,
            )
        else:
            _copy_formula_runs(
                el, portions, trim_start, trim_end, temp_doc, temp_text, temp_cursor, math_records,
                allow_display=not merging,
            )
            if trim_start == 0:
                range_copy.clone_graphics(el, temp_doc, temp_text, temp_cursor, deletions)

        # RubyText lives on the empty Ruby start mark, not the Text run, so
        # _COPIED_CHAR_PROPERTIES cannot recreate ruby on the temp doc.
        # Collect source spans and rewrite the exported HTML after XHTML.
        copied_ruby.extend(
            html_ruby.ruby_spans_in_window(el, trim_start, trim_end, DeletionState(opened))
        )
        added_any = True

    if not added_any:
        return None
    scratch_batch.finish(temp_doc)
    return (copied_ruby, math_records, copied_list_meta, copied_headings)


def named_list_styles(model: Any, *, num_fam: Any = None) -> frozenset[str]:
    """Return the named ``NumberingStyles`` in *model*, excluding automatic list rules.

    ``getElementNames()`` skips ``IsAutoRule()`` (``sw/source/core/unocore/unostyle.cxx:325``),
    whereas ``hasByName()`` calls ``FindNumRulePtr`` (``sw/source/uibase/app/docstyle.cxx:440``)
    and returns True for automatic rules too.
    """
    if num_fam is None:
        num_fam = uno_read(lambda: model.getStyleFamilies().getByName("NumberingStyles"), None)
    if num_fam is None:
        return frozenset()
    return frozenset(uno_read(lambda: list(num_fam.getElementNames()), []))


class _ListStyleLookup:
    """Lazy cache mapping ``NumberingStyleName`` -> ``(is_named, DefaultListId)``."""

    _model: Any
    _num_styles: Any
    _named_styles: frozenset[str]
    _cache: dict[str, tuple[bool, str | None]]

    def __init__(self, model: Any) -> None:
        self._model = model
        self._num_styles = None
        self._named_styles = frozenset()
        self._cache = {}

    def info(self, num_style: str) -> tuple[bool, str | None]:
        if num_style in self._cache:
            return self._cache[num_style]
        if self._num_styles is None:
            self._num_styles = self._model.getStyleFamilies().getByName("NumberingStyles")
            self._named_styles = named_list_styles(self._model, num_fam=self._num_styles)
        if num_style in self._named_styles:
            rules = self._num_styles.getByName(num_style).getPropertyValue("NumberingRules")
            entry: tuple[bool, str | None] = (True, rules.getPropertyValue("DefaultListId"))
        else:
            entry = (False, None)
        self._cache[num_style] = entry
        return entry

    def reported(self, num_style: str, list_id: Any) -> tuple[str, str | None]:
        is_named, default_id = self.info(num_style)
        reported_style = num_style if is_named else ""
        reported_id = None if not list_id or (is_named and list_id == default_id) else list_id
        return reported_style, reported_id


def _copy_paragraph_list_state(
    model: Any,
    el: Any,
    temp_doc: Any,
    temp_cursor: Any,
    list_lookup: _ListStyleLookup,
    auto_scratch: dict[tuple[str, str], tuple[str, str]],
) -> xhtml_post.ListParagraphMeta | None:
    """Copy *el*'s list numbering or suppression onto *temp_cursor* and return live metadata."""
    num_style = uno_read(lambda: el.getPropertyValue("NumberingStyleName"), "")
    if not range_copy.is_list_rule(num_style):
        # Suppress numbering the scratch paragraph inherits from its style (a list style or a
        # heading style's Outline numbering) so the scratch FODT emits style:list-style-name=""
        # (sw/source/filter/xml/xmlfmte.cxx SwXMLAutoStylePoolP::exportStyleAttributes).
        if num_style == "" and uno_read(lambda: temp_cursor.getPropertyValue("NumberingStyleName"), ""):
            best_effort(
                lambda: temp_cursor.setPropertyValue("NumberingStyleName", ""),
                "copy_list_state: suppress style numbering failed",
            )
        return None

    list_id, level, is_number, is_restart, start_val = uno_read(
        lambda: el.getPropertyValues(
            ("ListId", "NumberingLevel", "NumberingIsNumber", "ParaIsNumberingRestart", "NumberingStartValue")
        ),
        ("", 0, True, False, -1),
    )
    reported_style, reported_id = list_lookup.reported(num_style, list_id)
    level_int = int(level or 0)
    is_num_bool = bool(is_number)
    restart_bool = bool(is_restart)
    start_int = int(start_val) if isinstance(start_val, int) else -1

    def _apply() -> None:
        if reported_style:
            range_copy.sync_numbering_style(model, temp_doc, num_style)
            if reported_id:
                temp_cursor.setPropertyValues(("ListId", "NumberingStyleName"), (reported_id, num_style))
            elif uno_read(lambda: temp_cursor.getPropertyValue("NumberingStyleName"), "") != num_style:
                temp_cursor.setPropertyValue("NumberingStyleName", num_style)
        else:
            key = (num_style, str(list_id or ""))
            cached = auto_scratch.get(key)
            if cached is None:
                dest_rules = temp_doc.createInstance("com.sun.star.text.NumberingRules")
                range_copy.copy_numbering_rules(el.getPropertyValue("NumberingRules"), dest_rules)
                temp_cursor.setPropertyValue("NumberingRules", dest_rules)
                scratch_num, scratch_lid = uno_read(
                    lambda: temp_cursor.getPropertyValues(("NumberingStyleName", "ListId")),
                    ("", ""),
                )
                auto_scratch[key] = (str(scratch_num or ""), str(scratch_lid or ""))
            else:
                scratch_num, scratch_lid = cached
                if scratch_lid and scratch_num:
                    temp_cursor.setPropertyValues(("ListId", "NumberingStyleName"), (scratch_lid, scratch_num))
                elif scratch_num:
                    temp_cursor.setPropertyValue("NumberingStyleName", scratch_num)
        if level_int != int(uno_read(lambda: temp_cursor.getPropertyValue("NumberingLevel"), 0) or 0):
            temp_cursor.setPropertyValue("NumberingLevel", level_int)
        if restart_bool:
            temp_cursor.setPropertyValue("ParaIsNumberingRestart", True)
        if start_int >= 1:
            temp_cursor.setPropertyValue("NumberingStartValue", start_int)
        if not is_num_bool:
            temp_cursor.setPropertyValue("NumberingIsNumber", False)

    best_effort(_apply, "copy_list_state: apply failed")
    # xmloff/source/text/txtparae.cxx:1199 omits text:start-value on the first item of a scratch
    # slice when ParaIsNumberingRestart=True has no explicit NumberingStartValue.
    meta_restart = 1 if (restart_bool and start_int < 1) else None
    return xhtml_post.ListParagraphMeta(reported_style, reported_id, level_int, is_num_bool, meta_restart)


def _list_paragraph_ids(model: Any) -> list[xhtml_post.ListParagraphMeta]:
    """Return live ``ListParagraphMeta`` per body paragraph inside a list.

    Matches ``xmloff/source/text/XMLTextNumRuleInfo.cxx`` (``XMLTextNumRuleInfo::Set``),
    which puts a paragraph inside ``text:list`` when its numbering rule is neither empty
    nor ``"Outline"`` (``sw/source/core/doc/number.cxx:83`` ``SwNumRule::GetOutlineRuleName``).
    Tables are skipped (table lists do not carry ``data-lo-list*``). Paragraphs whose
    preceding break is struck after live content are skipped because FODT export and
    ``expand_tracked_deletions`` keep them merged into their live predecessor. For a named
    list style, a ``ListId`` matching its ``DefaultListId`` is reported as ``None`` because
    setting the style alone places the paragraph in that default list. Automatic list styles
    (not in ``NumberingStyles``) report ``num_style=""`` and always carry their ``ListId`` so
    write-back can rejoin the existing automatic rule without creating a named style.
    """
    lookup = _ListStyleLookup(model)
    body = model.getText()
    deletions = TrackedDeletions(model)
    state = deletions.state_at(body) if deletions else None
    result: list[xhtml_post.ListParagraphMeta] = []
    for el in iter_elements(body.createEnumeration()):
        if not supports_service(el, "com.sun.star.text.Paragraph"):
            continue
        if state is not None:
            _opened, merged = state.begin_paragraph()
            for _unused in visible_portions(el, state=state):
                pass
            state.end_paragraph(merged)
            if merged:
                continue
        num_style, list_id, level, is_number = el.getPropertyValues(
            ("NumberingStyleName", "ListId", "NumberingLevel", "NumberingIsNumber")
        )
        if not range_copy.is_list_rule(num_style):
            continue
        reported_style, reported_id = lookup.reported(num_style, list_id)
        result.append(
            xhtml_post.ListParagraphMeta(
                reported_style,
                reported_id,
                int(level or 0),
                bool(is_number),
            )
        )
    return result


class _OutlineLabel(NamedTuple):
    """Exported heading tag level, live ``ListLabelString``, and list-heading flag for one paragraph."""

    level: int
    label: str
    is_list: bool

    def to_heading(self, text: str) -> xhtml_post.HeadingLabel:
        return xhtml_post.HeadingLabel(self.level, self.label, text, self.is_list)


def _outline_label(para: Any, *, include_list: bool = True) -> _OutlineLabel | None:
    """Return an ``_OutlineLabel`` for an outline paragraph, else ``None``.

    Numbered list headings export via ``body.xsl:2636-2685`` with tag ``<h{NumberingLevel+1}>``
    and a float label span; ``text:list-header`` (``NumberingIsNumber=False``) and non-list
    outline paragraphs export via ``create-heading-anchor2`` with tag ``<h{min(OutlineLevel,6)}>``.
    When ``include_list`` is ``False``, any paragraph with a list rule (numbered or unnumbered
    entry) returns ``None``.
    """
    level = para.getPropertyValue("OutlineLevel")
    if level <= 0:
        return None
    list_rule = range_copy.is_list_rule(para.getPropertyValue("NumberingStyleName"))
    if list_rule and not include_list:
        return None
    label = str(para.getPropertyValue("ListLabelString") or "")
    if list_rule and para.getPropertyValue("NumberingIsNumber"):
        num_level = int(para.getPropertyValue("NumberingLevel") or 0)
        return _OutlineLabel(num_level + 1, label, True)
    return _OutlineLabel(level, label, False)


def _walk_table_headings(
    model: Any,
    table: Any,
    deletions: TrackedDeletions,
    out: list[xhtml_post.HeadingLabel],
    *,
    include_list: bool = True,
) -> None:
    """Append live ``HeadingLabel`` entries from *table*'s cells, skipping nested struck tables.

    When *include_list* is ``False``, skips every list-rule paragraph, numbered or not.
    """
    cell_names: tuple[str, ...] = uno_read(lambda: table.getCellNames(), ()) or ()
    for cell_name in cell_names:
        cell = uno_read(lambda: table.getCellByName(cell_name), None)
        if cell is not None:
            _walk_live_headings(model, cell, deletions, out, include_list=include_list)


def _walk_live_headings(
    model: Any,
    text_obj: Any,
    deletions: TrackedDeletions,
    out: list[xhtml_post.HeadingLabel],
    *,
    include_list: bool = True,
) -> None:
    """Append live ``HeadingLabel`` entries from *text_obj* in export order.

    When *include_list* is ``False``, skips every list-rule paragraph, numbered or not.
    When *deletions* is empty, walks paragraphs without reading portions. With pending
    deletions, checks ``_outline_label`` first so portions are walked only for outline
    paragraphs, seeding each heading and each struck-table check from
    ``deletions.state_at(...)`` instead of walking every non-heading paragraph's portions.
    """
    if not deletions:
        for para, _state in iter_xtext_paragraphs(text_obj, DeletionState()):
            found = _outline_label(para, include_list=include_list)
            if found is not None:
                out.append(found.to_heading(para.getString()))
        return
    enum = uno_read(lambda: text_obj.createEnumeration(), None, object_type="TextRange")
    if enum is None:
        return
    for el in iter_elements(enum):
        if supports_service(el, "com.sun.star.text.TextTable"):
            if range_copy.table_is_struck(model, el, deletions.state_at(el)):
                continue
            _walk_table_headings(model, el, deletions, out, include_list=include_list)
            continue
        found = _outline_label(el, include_list=include_list)
        if found is not None:
            visible = get_string_without_tracked_deletions(el, deletions.state_at(el))
            out.append(found.to_heading(visible))


def _heading_labels(model: Any) -> list[xhtml_post.HeadingLabel]:
    """Return live ``HeadingLabel`` entries for body and table outline paragraphs in export order.

    Walks ``model.getText()`` so body and non-struck table paragraphs appear in export order
    with tracked-deleted text removed. Headings in text frames and footnotes are not walked,
    so their anchors show no number.
    """
    result: list[xhtml_post.HeadingLabel] = []
    _walk_live_headings(model, model.getText(), TrackedDeletions(model), result)
    return result


def _doc_has_tab(doc: Any) -> bool | None:
    """True when any paragraph in *doc* (body, tables, frames, notes, or shapes) contains a tab.

    Called only when the flat-ODF sidecar did not run and the XHTML holds an 8-char
    ``common/body.xsl:69`` run, to guard headings, lists, spans, and bare-span ``tabHandling``.
    A read failure in this walk returns ``None`` so the caller keeps restoring tabs.
    """
    def _text_has_tab(text_obj: Any) -> bool:
        for para, _state in iter_xtext_paragraphs(text_obj, DeletionState()):
            if "\t" in para.getString():
                return True
        return False

    def _scan() -> bool | None:
        if _text_has_tab(doc.getText()):
            return True
        frames = doc.getTextFrames()
        for name in frames.getElementNames():
            if _text_has_tab(frames.getByName(name).getText()):
                return True
        for getter in (doc.getFootnotes, doc.getEndnotes):
            notes = getter()
            for idx in range(notes.getCount()):
                if _text_has_tab(notes.getByIndex(idx).getText()):
                    return True
        page = doc.getDrawPage()
        for idx in range(page.getCount()):
            shape = page.getByIndex(idx)
            if hasattr(shape, "getString") and "\t" in shape.getString():
                return True
        return False

    return uno_read(_scan, None)


def _para_char_bg_kinds(doc: Any) -> list[tuple[bool, str]]:
    """Return ``(is_highlight, '#rrggbb')`` for body paragraphs with direct whole-para ``CharHighlight`` or ``CharBackColor``."""
    def _scan() -> list[tuple[bool, str]]:
        kinds: list[tuple[bool, str]] = []
        for el in iter_elements(doc.getText().createEnumeration()):
            if not supports_service(el, "com.sun.star.text.Paragraph"):
                continue
            hl, bg = el.getPropertyValues(("CharHighlight", "CharBackColor"))
            has_hl = isinstance(hl, int) and hl >= 0
            has_bg = isinstance(bg, int) and bg >= 0
            if not (has_hl or has_bg):
                continue
            # Only direct values emit P* overrides in FODT; style-inherited CharBackColor
            # does not, so recording it would desynchronize _para_char_bg_index.
            # SwXParagraph::getPropertyStates checks only the node's own SwAttrSet
            # (sw/source/core/unocore/unoparagraph.cxx:964).
            hl_state, bg_state = el.getPropertyStates(("CharHighlight", "CharBackColor"))
            if has_hl and hl_state.value == "DIRECT_VALUE":
                kinds.append((True, f"#{hl & 0xFFFFFF:06x}"))
            elif has_bg and bg_state.value == "DIRECT_VALUE":
                kinds.append((False, f"#{bg & 0xFFFFFF:06x}"))
        return kinds

    return uno_read(_scan, [])


def _picture_titles_by_id(doc: Any) -> dict[str, str]:
    """Map unambiguous exported XHTML picture ids to each picture's live ``Title``."""
    def _collect() -> dict[str, str]:
        graphics = doc.getGraphicObjects()
        names = list(graphics.getElementNames())
        if not names:
            return {}
        id_map = xhtml_post.build_xhtml_id_map(names)
        unique_names = {matches[0] for matches in id_map.values() if len(matches) == 1}
        titles = {
            name: str(graphics.getByName(name).getPropertyValue("Title") or "")
            for name in unique_names
        }
        return {
            key: titles[matches[0]]
            for key, matches in id_map.items()
            if len(matches) == 1
        }

    return uno_read(_collect, {})


def _img_size_style_attr(open_tag: str) -> str:
    """Return a `` style="height:…;width:…;"`` attribute copied from *open_tag*, or ``""``."""
    style_match = _STYLE_ATTR_RE.search(open_tag)
    if style_match is None:
        return ""
    dims = [m.group(1).strip() for m in _STYLE_DIM_RE.finditer(style_match.group(1))]
    if not dims:
        return ""
    return f' style="{";".join(dims)};"'


def _normalize_picture_wrappers(xhtml: str, doc: Any, *, include_images: bool) -> str:
    """Normalize exported ``draw:frame`` wrappers for live ``TextGraphicObject`` pictures.

    Always gives an empty or title-only picture wrapper an ``<img alt="…" src=""/>`` so
    post-processing (inline space restoration, link restoration) and write-back placeholders
    treat no-image and titled-no-image pictures the same as normal pictures, including on
    ``include_images=True`` header/footer reads. When *include_images* is False, also blanks
    non-``data:`` ``src`` URLs on live picture wrappers so linked pictures (missing or present)
    round-trip through ``image_placeholders`` instead of importing as duplicate frames.
    Wrappers whose id matches zero or more than one picture are left untouched.
    """
    if not xhtml or 'id="' not in xhtml:
        return xhtml
    picture_titles = _picture_titles_by_id(doc)
    if not picture_titles:
        return xhtml

    def _sub(match: re.Match[str]) -> str:
        raw_id = html_unescape(match.group(3))
        if raw_id not in picture_titles:
            return match.group(0)
        title = picture_titles[raw_id]
        img = match.group("img")
        if img is None:
            body = match.group("body")
            if body is not None and body.strip():
                if not title.strip() or html_unescape(body).strip() != title.strip():
                    return match.group(0)
            open_tag = match.group(1).rstrip()
            tag = match.group(2)
            size_attr = _img_size_style_attr(open_tag)
            return f'{open_tag}><img{size_attr} alt="{html_escape(title, quote=True)}" src=""/></{tag}>'
        if include_images:
            return match.group(0)
        blanked = _NON_DATA_IMG_SRC_RE.sub(r"\1\2", img, count=1)
        if blanked == img:
            return match.group(0)
        body = match.group("body")
        assert body is not None
        return f"{match.group(1)}>{body.replace(img, blanked, 1)}</{match.group(2)}>"

    return _PICTURE_WRAPPER_RE.sub(_sub, xhtml)


def _export_semantic(
    doc: Any,
    *,
    read_ruby: bool,
    fodt: str | None = None,
    live_doc: Any = None,
    name_doc: Any = None,
    list_paragraphs: list[xhtml_post.ListParagraphMeta] | None = None,
    headings: list[xhtml_post.HeadingLabel] | None = None,
    include_images: bool = False,
) -> tuple[str, bool | None]:
    """Export *doc* as XHTML and convert to semantic HTML using flat-ODF autostyles.

    The sidecar is a second full export unless the caller already has *fodt*. It
    runs when there are autostyles to name, when CSS style suffixes or section ids
    collide, or when the caller needs the ruby flag (the full read skips a portion
    walk with it). has_ruby is None when the sidecar did not run, and finish() then
    walks portions itself. *live_doc* is the user's document; non-default lists
    keep their ``ListId`` through the scratch copy (``xml:id`` on the first
    segment, ``text:continue-list`` on later ones, ``txtparae.cxx:1078-1087``
    and ``txtlists.cxx:225-231``), while default-list ids are regenerated, so
    the live walk stays the direct source for list identity, level, and
    unnumbered state. *headings* supplies live ``HeadingLabel`` entries for
    range/selection reads (replacing or clearing the XHTML filter's recounted
    heading numbers); full reads collect them from *live_doc* when heading
    anchors are present.
    *name_doc* supplies the document's real style, section, and bookmark names for
    the filter name map (including unused styles on scratch-copy reads). The
    function raises on export failure, and each caller owns its fallback.
    """
    xhtml = _export_xhtml(doc)
    source = name_doc if name_doc is not None else (live_doc if live_doc is not None else doc)
    xhtml = _normalize_picture_wrappers(xhtml, source, include_images=include_images)
    if headings is None and live_doc is not None and 'id="a_' in xhtml:
        headings = _heading_labels(live_doc)
    if headings is not None:
        xhtml = xhtml_post.relabel_export_heading_numbers(xhtml, headings)
    has_lists = "<ol" in xhtml or "<ul" in xhtml
    paragraph_styles = _collection_names(lambda: source.getStyleFamilies().getByName("ParagraphStyles"))
    numbering_styles = _collection_names(lambda: source.getStyleFamilies().getByName("NumberingStyles"))
    section_names = _collection_names(lambda: source.getTextSections())
    bookmark_names = _collection_names(lambda: source.getBookmarks())
    ambiguous_para_css = (
        xhtml_post.ambiguous_css_style_odf_names(paragraph_styles) if paragraph_styles else {}
    )
    section_collision = bool(section_names) and xhtml_post.has_xhtml_id_collision(section_names)
    may_have_tabs = ("\xa0 " * 4) in xhtml
    # Named list styles, list-restart markers, range bookmark ends, and strikethrough text styles
    # live only in the flat-ODF sidecar (odf2xhtml strips style:list-style-name,
    # text:continue-numbering, text:bookmark-end, and style:text-line-through-style).
    if (
        read_ruby
        or xhtml_post.xhtml_has_paragraph_autostyle(xhtml)
        or xhtml_post.xhtml_has_text_autostyle(xhtml)
        or has_lists
        or xhtml_post.xhtml_has_user_bookmark(xhtml)
        or ambiguous_para_css
        or section_collision
    ):
        maps = _autostyle_maps(
            doc,
            fodt,
            numbering_styles=numbering_styles or None,
            ambiguous_para_css=ambiguous_para_css or None,
            need_sections=section_collision,
            need_space_runs=may_have_tabs,
        )
    else:
        maps = _AutostyleMaps()
    has_tabs = maps.has_tabs
    if has_tabs is None and may_have_tabs:
        has_tabs = _doc_has_tab(doc)
    if list_paragraphs is None and live_doc is not None and has_lists:
        list_paragraphs = _list_paragraph_ids(live_doc)
    # _export_full may pass a scratch copy reloaded from flat-ODF, where CharHighlight was
    # imported as CharBackColor (MID_FLAG_NO_PROPERTY_IMPORT); live_doc still holds CharHighlight.
    # Range reads pass live_doc=None and doc=temp_doc, which copies CharHighlight directly via UNO.
    char_bg_kinds = (
        _para_char_bg_kinds(live_doc if live_doc is not None else doc)
        if any("char-background:" in css for css in maps.overrides.values())
        else None
    )
    return (
        xhtml_post.xhtml_to_semantic_html(
            xhtml,
            maps.parents,
            maps.overrides,
            maps.list_styles,
            list_restarts=maps.list_restarts,
            has_tabs=has_tabs,
            has_field_nbsp=maps.has_field_nbsp,
            space_runs=maps.space_runs,
            list_paragraphs=list_paragraphs,
            bookmark_ranges=maps.bookmark_ranges,
            paragraph_styles=paragraph_styles or None,
            section_names=section_names or None,
            bookmark_names=bookmark_names or None,
            fodt_sections=maps.sections or None,
            fodt_ambiguous_styles=maps.ambiguous_styles or None,
            text_line_through=maps.text_line_through or None,
            text_no_line_through=maps.text_no_line_through or None,
            para_line_through=maps.para_line_through or None,
            text_case=maps.text_case,
            para_case=maps.para_case,
            text_fonts=maps.text_fonts,
            automatic_color=maps.automatic_color,
            colored_paras=maps.colored_paras,
            para_char_bg_kinds=char_bg_kinds or None,
            outline_numbered_styles=maps.outline_numbered_styles or None,
        ),
        maps.has_ruby,
    )


def _range_to_content_via_temp_doc(
    model: Any,
    ctx: Any,
    start: int,
    end: int,
    max_chars: int | None,
    *,
    include_images: bool = False,
    walk_warnings: list[str] | None = None,
    source_range: Any = None,
) -> str:
    """Export a character range, or *source_range* itself, via a hidden temp document.

    *source_range* is the selection. It is copied from that cursor's text, not
    re-found by character offset.
    """
    temp_doc = None
    try:
        # Blank scratch doc: the factory URL honours the user's default template,
        # and this function reads the whole body back (see new_blank_writer).
        temp_doc = new_blank_writer(ctx)
        if not temp_doc:
            # Missing scratch Writer raises ToolExecutionError instead of returning
            # empty content with status ok.
            raise ToolExecutionError(
                "Could not read that part of the document (no scratch document)."
            )

        text = source_range.getText() if source_range is not None else model.getText()
        deletions = TrackedDeletions(model)
        elements: Iterator[Any] | None = None
        if source_range is not None:
            past_end, window = _selection_window(text, source_range)
            first = _selection_start(text, source_range, deletions)
            if first is not None:
                last = text.createTextCursorByRange(source_range.getEnd())
                last.gotoEndOfParagraph(False)
                elements = _elements_between(text, first, last.getEnd())
        else:
            found = _seek_offset(model, text, start, deletions) if start > 0 else None
            base = 0
            if found is not None:
                first, base = found
                elements = _elements_between(text, first, text.getEnd())
            # Offsets after a jump count from *first*, and _offset_window comparisons
            # do not change under that shift.
            past_end, window = _offset_window(start - base, end - base)
        state = DeletionState() if elements is not None else deletions.state_at(text)
        if elements is None:
            elements = iter_elements(text.createEnumeration())
        copied = _copy_window_to_scratch(
            model, temp_doc, elements, deletions, state, past_end, window, walk_warnings,
        )
        if copied is None:
            return ""
        copied_ruby, math_records, copied_list_meta, copied_headings = copied

        try:
            content, _unused_ruby = _export_semantic(
                temp_doc,
                read_ruby=False,
                name_doc=model,
                list_paragraphs=copied_list_meta or None,
                headings=copied_headings,
                include_images=include_images,
            )
        except Exception as e:
            # A closed document must not start a second export.
            reraise_if_disposed(e)
            log.exception("_range_to_content_via_temp_doc (XHTML) failed; falling back to StarWriter")
            # Degraded path: strips the mark and leaves a blank paragraph rather than omitting it.
            content = _export_starwriter_html(temp_doc).replace(xhtml_post.DELETED_MARK, "")
            _append_starwriter_fallback_warning(walk_warnings)
        content = _restore_anchor_hrefs(
            content, _body_hyperlink_urls(temp_doc), _ANCHOR_HREF_RE, _picture_urls(temp_doc)
        )
        content = _apply_image_export_options(content, include_images=include_images)
        content = substitute_math_placeholders(content, math_records, ctx)
        content = html_ruby.inject_ruby_into_html(content, copied_ruby)
        # The scratch copy holds the fields that were exported. A StarWriter fallback
        # has no titled field spans, so the attribute pass leaves that HTML unchanged.
        content = _with_field_attributes(content, temp_doc, temp_doc.getText())
        if max_chars and len(content) > max_chars:
            content = _truncate_html(content, max_chars)
        return content
    except Exception as e:
        # Disposal is not "could not read that part". A ToolExecutionError
        # raised above (missing scratch doc) must not be wrapped again.
        reraise_if_disposed(e)
        if isinstance(e, ToolExecutionError):
            raise
        # Same rule as the full read: a failed read raises with its reason instead of returning ok with empty content.
        raise ToolExecutionError("Could not read that part of the document (%s)." % _reason(e)) from e
    finally:
        if temp_doc is not None:
            best_effort(lambda: close_scratch_document(temp_doc), "_range_to_content_via_temp_doc: close temp doc failed")
            range_copy.release_scratch_style_holds(temp_doc)


def _export_full(
    model: Any,
    ctx: Any,
    deletions: bool,
    live_doc: Any = None,
    name_doc: Any = None,
    *,
    include_images: bool = False,
) -> tuple[str, bool | None]:
    """Export the full document via XHTML, simplifying drawings and expanding deletions/hidden sections first.

    ``SwXMLExport::exportDoc`` hides deletions by joining paragraphs across a
    multi-paragraph deletion and ``odf2xhtml`` drops empty headings/blocks and
    ``text:section[@text:display='none']``, emits bare shape titles/text
    without wrappers, and leaks non-math OLE metadata. When tracked deletions
    leave a wholly struck paragraph (including leading struck blocks of a
    multi-paragraph deletion), any section has ``IsVisible`` false, or bare
    shapes/non-math OLE objects are present, rewrite the flat-ODF sidecar and
    export a hidden copy instead. Deletions with live content before them stay
    joined so write-back does not restore a deleted break. Tables Accept All
    removes are left out of the copy. With pending deletions, *model* is
    already a hidden copy (see ``_hidden_copy_showing_changes``), so the
    flat-ODF and XHTML stores here never touch the user's document.
    """
    struck: list[str] = []
    if deletions:
        # Judged on this document, not on the split copy below: the split copy's
        # struck cells hold marker text, so there they read as live.
        tables = model.getTextTables()
        struck = [
            name for name in tables.getElementNames()
            if range_copy.table_is_struck(model, tables.getByName(name), DeletionState())
        ]
    fodt = _read_filter_text(model, FLAT_ODF_FILTER, ext=FODT_EXTENSION)
    # simplify_drawings must run before expand_tracked_deletions: any draw: tag marks a
    # paragraph live, so a struck paragraph holding only an empty shape would lose its style token.
    readable = xhtml_post.show_hidden_sections(xhtml_post.simplify_drawings(fodt))
    if deletions:
        readable = xhtml_post.expand_tracked_deletions(readable) or readable
    if readable == fodt and not struck:
        return _export_semantic(
            model,
            read_ruby=True,
            fodt=fodt,
            live_doc=live_doc,
            name_doc=name_doc,
            include_images=include_images,
        )
    with with_temp_buffer(readable, ext=FODT_EXTENSION) as (_path, url):
        copy = load_scratch_document(get_desktop(ctx), url)
        if copy is None:
            raise ToolExecutionError("Could not read the document (no scratch document).")
        try:
            copy_tables = copy.getTextTables()
            for name in struck:
                if copy_tables.hasByName(name):  # a nested one goes with its host
                    copy_tables.getByName(name).dispose()
            # The copy's XHTML is read with the copy's own flat ODF, the document it was exported from.
            return _export_semantic(
                copy,
                read_ruby=True,
                live_doc=live_doc,
                name_doc=name_doc,
                include_images=include_images,
            )
        finally:
            best_effort(lambda: close_scratch_document(copy), "_export_full: close copy failed")


def _starwriter_without_deletions(model: Any, ctx: Any) -> str:
    """Legacy StarWriter HTML of a hidden copy that has no pending deletions.

    The StarWriter HTML writer (sw/source/filter/html) has no redline handling, so
    exporting *model* itself prints struck text as live. The copy is loaded from flat
    ODF with leading struck blocks marked and live-lead deleted breaks kept joined
    (expand_tracked_deletions) and the change list removed; a wholly struck paragraph
    keeps its place as an empty one.
    """
    fodt = _read_filter_text(model, FLAT_ODF_FILTER, ext=FODT_EXTENSION)
    readable = xhtml_post.drop_tracked_changes(xhtml_post.expand_tracked_deletions(fodt) or fodt)
    with with_temp_buffer(readable, ext=FODT_EXTENSION) as (_path, url):
        copy = load_scratch_document(get_desktop(ctx), url)
        if copy is None:
            raise ToolExecutionError("Could not read the document (no scratch document).")
        try:
            return _export_starwriter_html(copy).replace(xhtml_post.DELETED_MARK, "")
        finally:
            best_effort(lambda: close_scratch_document(copy), "_starwriter_without_deletions: close copy failed")


def document_to_content(
    model: Any,
    ctx: Any,
    max_chars: int | None = None,
    scope: str = "full",
    range_start: int | None = None,
    range_end: int | None = None,
    *,
    include_images: bool = False,
    walk_warnings: list[str] | None = None,
    selection: Any | None = None,
    name_doc: Any = None,
    fields: list[dict[str, Any]] | None = None,
) -> str:
    """Export a Writer document (or part of it) as HTML.

    Args:
        model: UNO document model.
        ctx: UNO component context.
        max_chars: Approximate HTML character limit.
        scope: ``'full'``, ``'selection'``, or ``'range'``.
        range_start: Character offset start (for scope ``'range'``).
        range_end: Character offset end (for scope ``'range'``).
        include_images: When False (default), strip ``data:image`` base64 payloads and blank linked picture wrapper ``src`` URLs so pictures round-trip through placeholders.
        walk_warnings: List that receives agent-facing notes about capped walks and the StarWriter fallback.
        selection: Explicit text range for scope ``'selection'``; None reads the live view.
        fields: Field properties in export order for the exported text. None walks the exported body.

    Returns:
        Content string.
    """
    def finish(content: str, ruby_flag: bool | None, why: str) -> str:
        content = _apply_image_export_options(content, include_images=include_images)
        content = inject_exported_math_tex(model, ctx, content)
        content = html_ruby.inject_ruby_from_model(model, content, ruby_flag)
        _raise_if_empty_export(model, content, why)
        if max_chars and len(content) > max_chars:
            content = _truncate_html(content, max_chars)
        return content

    if scope in ("selection", "range"):
        if scope == "selection":
            # Copy the selection's own paragraphs: offsets measured from the document start
            # would cost a walk per paragraph on a long file.
            source = _selection_cursor(model, selection=selection)
            if source is None:
                return ""
            start, end = 0, 0
        else:
            source = None
            start = max(0, int(range_start) if range_start is not None else 0)
            end = int(range_end) if range_end is not None else 0
            # No clamp to the document length: the walk below skips paragraphs past the end on its
            # own. CharacterCount is not the document_length space, so clamping to it would cut a
            # read at the end short, and measuring the real length here would walk the whole body
            # a second time per range read.
        return _range_to_content_via_temp_doc(
            model, ctx, start, end, max_chars,
            include_images=include_images, walk_warnings=walk_warnings,
            source_range=source,
        )

    # scope == "full" — preferred: XHTML (+ flat-ODF parent map) -> semantic data-lo-style.
    # A document with pending deletions is read from a hidden copy, because storing
    # the live document would rename bookmarks in struck text and restyle a struck paragraph.
    deletions = bool(TrackedDeletions(model))
    with (_hidden_copy_showing_changes(model, ctx) if deletions else nullcontext(model)) as source:
        xhtml_error: Exception | None = None
        try:
            content, fodt_has_ruby = _export_full(
                source, ctx, deletions, model, name_doc=name_doc, include_images=include_images
            )
            content = _restore_outline_hrefs(model, content)
            # Before truncation, so a capped read still carries attributes on the spans it keeps.
            # The walk uses the live model: TrackedDeletions skips struck fields the export hides.
            content = (
                _inject_header_field_attributes(content, fields)
                if fields is not None
                else _with_field_attributes(content, model, model.getText())
            )
            return finish(content, fodt_has_ruby, "the XHTML export came back empty")
        except Exception as e:
            # A closed document must not start a second export.
            reraise_if_disposed(e)
            xhtml_error = e
            log.exception("document_to_content (full, XHTML) failed; falling back to StarWriter")

        # Fallback: legacy StarWriter export (so reads never hard-fail); a read with
        # pending deletions goes through a copy without them.
        try:
            content = _starwriter_without_deletions(source, ctx) if deletions else _export_starwriter_html(source)
            content = finish(content, None, "the HTML export came back empty")
            _append_starwriter_fallback_warning(walk_warnings, deletions=deletions)
            return content
        except Exception as e:
            # Disposal is not a double export failure.
            reraise_if_disposed(e)
            # If both exports fail, returning "" would make get_content
            # answer status ok with empty content, and neither the agent nor the
            # log reader could tell why. Raise a tool error that names both
            # reasons (a full /tmp, a filter error, ...).
            raise ToolExecutionError(
                "Could not read the document: the XHTML export failed (%s) and the HTML export "
                "failed too (%s)." % (_reason(xhtml_error), _reason(e))) from e


def _reason(error: Exception) -> str:
    """Short text for an export failure: the message, or the exception type when it has none
    (UNO exceptions often have an empty message)."""
    return str(error).strip() or type(error).__name__


def _raise_if_empty_export(model: Any, content: str, why: str) -> None:
    """Raise when an export produced nothing although the document has visible text."""
    if content and content.strip():
        return

    def has_text() -> bool:
        body = model.getText()
        # Skip the portion walk when nothing is struck; body.getString() still excludes table cells.
        deletions = TrackedDeletions(model)
        text = deletions.visible_text(body) if deletions else body.getString()
        return bool(text.strip())

    if uno_read(has_text, True):
        raise ToolExecutionError(why)


_PAGE_NUMBER_SUBTYPE_NAMES: dict[int, str] = {
    0: "PREV",
    1: "CURRENT",
    2: "NEXT",
}
_PAGE_NUMBER_SUBTYPE_VALS: dict[str, int] = {name: val for val, name in _PAGE_NUMBER_SUBTYPE_NAMES.items()}

FILE_FORMAT_NAMES: dict[int, str] = {
    0: "FULL",
    1: "PATH",
    2: "NAME",
    3: "NAME_AND_EXT",
}
FILE_FORMAT_VALS: dict[str, int] = {name: val for val, name in FILE_FORMAT_NAMES.items()}

CHAPTER_FORMAT_NAMES: dict[int, str] = {
    0: "NAME",
    1: "NUMBER",
    2: "NAME_NUMBER",
    3: "NO_PREFIX_SUFFIX",
    4: "DIGIT",
}
CHAPTER_FORMAT_VALS: dict[str, int] = {name: val for val, name in CHAPTER_FORMAT_NAMES.items()}

UNO_DATETIME_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})")


class FieldPropSpec(NamedTuple):
    """Spec for one header-field property across export, tokenise, and restore."""

    uno_name: str
    attr: str
    token_key: str
    kind: str  # "enum_int", "page_subtype", "int", "level", "fixed_text", "fixed_datetime", "number_format"
    default: Any = None
    always_set: bool = False
    names: dict[int, str] | None = None
    vals: dict[str, int] | None = None
    label: str = ""


class HeaderFieldSpec(NamedTuple):
    """Spec for one exported/restorable header field span title."""

    service: str
    props: tuple[FieldPropSpec, ...]
    fixed_flag: tuple[str, bool] | None = None


_NUMBERING_TYPE_SPEC = FieldPropSpec(
    "NumberingType", "data-numbering-type", "numbering_type", "enum_int",
    default="ARABIC", always_set=True,
    names=PAGE_NUMBER_NUMBERING_TYPE_NAMES, vals=PAGE_NUMBER_NUMBERING_TYPE_VALS,
    label="field NumberingType",
)
_PAGE_SUBTYPE_SPEC = FieldPropSpec(
    "SubType", "data-subtype", "subtype", "page_subtype",
    default="CURRENT", always_set=True,
    names=_PAGE_NUMBER_SUBTYPE_NAMES, vals=_PAGE_NUMBER_SUBTYPE_VALS,
    label="PageNumber SubType",
)
_PAGE_OFFSET_SPEC = FieldPropSpec("Offset", "data-offset", "offset", "int", default=0, always_set=True)
_FILE_FORMAT_SPEC = FieldPropSpec(
    "FileFormat", "data-file-format", "file_format", "enum_int",
    default="FULL", names=FILE_FORMAT_NAMES, vals=FILE_FORMAT_VALS,
    label="FileName FileFormat",
)
_CHAPTER_FORMAT_SPEC = FieldPropSpec(
    "ChapterFormat", "data-chapter-format", "chapter_format", "enum_int",
    default="NAME", names=CHAPTER_FORMAT_NAMES, vals=CHAPTER_FORMAT_VALS,
    label="Chapter ChapterFormat",
)
_CHAPTER_LEVEL_SPEC = FieldPropSpec("Level", "data-level", "level", "level", default=0)
_NUMBER_FORMAT_SPEC = FieldPropSpec("NumberFormat", "data-number-format", "number_format", "number_format", default="")
_FIXED_PRESENTATION_SPEC = FieldPropSpec("CurrentPresentation", "data-content", "content", "fixed_text")

HEADER_FIELD_SPECS: dict[str, HeaderFieldSpec] = {
    "page-number": HeaderFieldSpec(
        "com.sun.star.text.textfield.PageNumber",
        (_PAGE_SUBTYPE_SPEC, _PAGE_OFFSET_SPEC, _NUMBERING_TYPE_SPEC),
    ),
    "page-count": HeaderFieldSpec(
        "com.sun.star.text.textfield.PageCount",
        (_NUMBERING_TYPE_SPEC,),
    ),
    "word-count": HeaderFieldSpec(
        "com.sun.star.text.textfield.WordCount",
        (_NUMBERING_TYPE_SPEC,),
    ),
    "character-count": HeaderFieldSpec(
        "com.sun.star.text.textfield.CharacterCount",
        (_NUMBERING_TYPE_SPEC,),
    ),
    "paragraph-count": HeaderFieldSpec(
        "com.sun.star.text.textfield.ParagraphCount",
        (_NUMBERING_TYPE_SPEC,),
    ),
    "table-count": HeaderFieldSpec(
        "com.sun.star.text.textfield.TableCount",
        (_NUMBERING_TYPE_SPEC,),
    ),
    "image-count": HeaderFieldSpec(
        "com.sun.star.text.textfield.GraphicObjectCount",
        (_NUMBERING_TYPE_SPEC,),
    ),
    "object-count": HeaderFieldSpec(
        "com.sun.star.text.textfield.EmbeddedObjectCount",
        (_NUMBERING_TYPE_SPEC,),
    ),
    "file-name": HeaderFieldSpec(
        "com.sun.star.text.textfield.FileName",
        (_FILE_FORMAT_SPEC, _FIXED_PRESENTATION_SPEC),
    ),
    "date": HeaderFieldSpec(
        "com.sun.star.text.textfield.DateTime",
        (FieldPropSpec("DateTimeValue", "data-datetime", "datetime", "fixed_datetime"), _NUMBER_FORMAT_SPEC),
        fixed_flag=("IsDate", True),
    ),
    "time": HeaderFieldSpec(
        "com.sun.star.text.textfield.DateTime",
        (FieldPropSpec("DateTimeValue", "data-datetime", "datetime", "fixed_datetime"), _NUMBER_FORMAT_SPEC),
        fixed_flag=("IsDate", False),
    ),
    "author-name": HeaderFieldSpec(
        "com.sun.star.text.textfield.Author",
        (FieldPropSpec("Content", "data-content", "content", "fixed_text"),),
        fixed_flag=("FullName", True),
    ),
    "author-initials": HeaderFieldSpec(
        "com.sun.star.text.textfield.Author",
        (FieldPropSpec("Content", "data-content", "content", "fixed_text"),),
        fixed_flag=("FullName", False),
    ),
    "chapter": HeaderFieldSpec(
        "com.sun.star.text.textfield.Chapter",
        (_CHAPTER_FORMAT_SPEC, _CHAPTER_LEVEL_SPEC),
    ),
    "title": HeaderFieldSpec(
        "com.sun.star.text.textfield.docinfo.Title",
        (_FIXED_PRESENTATION_SPEC,),
    ),
    "subject": HeaderFieldSpec(
        "com.sun.star.text.textfield.docinfo.Subject",
        (_FIXED_PRESENTATION_SPEC,),
    ),
}

_HEADER_FIELD_SPAN_RE = re.compile(
    r'<span\b(?=[^>]*\btitle=["\'](%s)["\'])[^>]*>' % "|".join(HEADER_FIELD_SPECS),
    re.IGNORECASE,
)


def _enum_token(value: Any, names_by_value: dict[int, str], valid_names: Any, default: str, label: str) -> str:
    if hasattr(value, "value"):
        val = value.value
        if isinstance(val, str) and val in valid_names:
            return val
    elif isinstance(value, int):
        if value in names_by_value:
            return names_by_value[value]
    elif isinstance(value, str):
        u = value.strip().upper()
        if u in valid_names:
            return u
        if u.isdigit() and int(u) in names_by_value:
            return names_by_value[int(u)]
    log.warning("Unknown %s: %r, defaulting to %s", label, value, default)
    return default


def _format_uno_datetime(dt: Any) -> str | None:
    """Format a com.sun.star.util.DateTime struct as YYYY-MM-DDTHH:MM:SS."""
    if dt is None:
        return None
    return f"{dt.Year:04d}-{dt.Month:02d}-{dt.Day:02d}T{dt.Hours:02d}:{dt.Minutes:02d}:{dt.Seconds:02d}"


def header_field_title(field: Any) -> str | None:
    """Return the exported span title for *field*, else None."""
    for title, spec in HEADER_FIELD_SPECS.items():
        if not field.supportsService(spec.service):
            continue
        if spec.fixed_flag is None:
            return title
        flag_name, want = spec.fixed_flag
        if bool(field.getPropertyValue(flag_name)) is want:
            return title
    return None


# NumberFormatIndex.idl:158,212 — SwDateTimeField assigns DATE_SYSTEM_SHORT / TIME_HHMMSS
# when no explicit format is chosen (sw/source/core/fields/flddat.cxx:53,55).
_DEFAULT_DATETIME_FORMAT_INDEX = {"date": 18, "time": 40}


def _format_uno_locale(loc: Any) -> str:
    """Format a com.sun.star.lang.Locale struct as a BCP-47-style tag."""
    lang = (loc.Language or "").strip()
    if not lang:
        return ""
    variant = (loc.Variant or "").strip()
    if lang == "qlt" and variant:
        return variant
    country = (loc.Country or "").strip()
    parts = [lang]
    if country:
        parts.append(country)
    if variant:
        parts.append(variant)
    return "-".join(parts)


def _read_number_format(field: Any, title: str, model: Any) -> tuple[str, str] | None:
    """Return ``(FormatString, locale_tag)`` for non-standard DateTime formats, else None."""
    key = int(field.getPropertyValue("NumberFormat"))
    if not key:
        return None

    def _lookup() -> tuple[str, str] | None:
        nf = model.getNumberFormats()
        fmt_props = nf.getByKey(key)
        loc = fmt_props.getPropertyValue("Locale")
        # Skip the format SwDateTimeField assigns by default (flddat.cxx:53,55) so plain fields emit no attribute.
        std_key = nf.getFormatIndex(_DEFAULT_DATETIME_FORMAT_INDEX[title], loc)
        if key == std_key:
            return None
        fmt_str = fmt_props.getPropertyValue("FormatString")
        if not fmt_str:
            return None
        return (fmt_str, _format_uno_locale(loc))

    return uno_read(_lookup, None)


def _header_field_props(field: Any, title: str, model: Any) -> dict[str, Any]:
    """Read *title* properties from *field* into an export dict."""
    out: dict[str, Any] = {"title": title}
    for prop in HEADER_FIELD_SPECS[title].props:
        if prop.kind in ("fixed_text", "fixed_datetime"):
            is_fixed = bool(field.getPropertyValue("IsFixed"))
            out["IsFixed"] = is_fixed
            if is_fixed:
                val = field.getPropertyValue(prop.uno_name)
                out[prop.uno_name] = _format_uno_datetime(val) if prop.kind == "fixed_datetime" else val
        elif prop.kind == "number_format":
            nf_val = _read_number_format(field, title, model)
            if nf_val is not None:
                out[prop.uno_name] = nf_val
        elif prop.kind in ("int", "level"):
            out[prop.uno_name] = int(field.getPropertyValue(prop.uno_name))
        else:
            out[prop.uno_name] = field.getPropertyValue(prop.uno_name)
    return out


def extract_header_fields(model: Any, text_obj: Any) -> list[dict[str, Any]]:
    """Walk *text_obj* in document order and collect restorable field properties."""
    fields: list[dict[str, Any]] = []
    for para, state in iter_xtext_paragraphs(text_obj, TrackedDeletions(model).state_at(text_obj)):
        # Must skip the same fields as copy_xtext_into_doc, or the title check skips attribute injection.
        for portion, _unused in visible_portions(para, abort_on_portion_error=True, state=state):
            if uno_read(lambda: portion.getPropertyValue("TextPortionType"), "") == "TextField":
                try:
                    tf = portion.getPropertyValue("TextField")
                    title = header_field_title(tf)
                except Exception as e:
                    log.debug("extract_header_fields TextField title read failed: %s", e)
                    continue
                if title is None:
                    continue
                try:
                    fields.append(_header_field_props(tf, title, model))
                except Exception as e:
                    # Keep a title-only placeholder so later fields stay aligned with exported spans.
                    log.debug("extract_header_fields %s property read failed: %s", title, e)
                    fields.append({"title": title})
    return fields


def _inject_header_field_attributes(content: str, fields: list[dict[str, Any]]) -> str:
    """Add data-* attributes for non-default field properties; defaults are omitted."""
    if not content or not fields:
        return content
    spans = list(_HEADER_FIELD_SPAN_RE.finditer(content))
    span_titles = [m.group(1).lower() for m in spans]
    field_titles = [f["title"] for f in fields]
    if span_titles != field_titles:
        # A mismatch means this read's fields lose their properties on write-back.
        log.warning(
            "Field attribute injection skipped: extracted field titles %s, exported spans %s.",
            field_titles, span_titles,
        )
        return content
    out: list[str] = []
    last_end = 0
    for match, props in zip(spans, fields):
        attrs = ""
        title = props["title"]
        for spec in HEADER_FIELD_SPECS[title].props:
            if spec.kind in ("fixed_text", "fixed_datetime"):
                if props.get("IsFixed"):
                    attrs += ' data-fixed="true"'
                    val = props.get(spec.uno_name)
                    if val:
                        attrs += f' {spec.attr}="{html_escape(str(val), quote=True)}"'
                continue
            if spec.uno_name not in props:
                continue
            val = props[spec.uno_name]
            if spec.kind == "number_format":
                fmt_str, loc_tag = val
                if fmt_str:
                    attrs += f' {spec.attr}="{html_escape(fmt_str, quote=True)}"'
                    if loc_tag:
                        attrs += f' data-number-format-locale="{html_escape(loc_tag, quote=True)}"'
            elif spec.kind in ("enum_int", "page_subtype"):
                assert spec.names is not None and spec.vals is not None
                name = _enum_token(val, spec.names, spec.vals, spec.default, spec.label)
                if name != spec.default:
                    attrs += f' {spec.attr}="{name}"'
            elif val != spec.default:
                attrs += f' {spec.attr}="{html_escape(str(val), quote=True)}"'
        out.append(content[last_end:match.start()])
        out.append(xhtml_post.inject_attr(match.group(0), attrs) if attrs else match.group(0))
        last_end = match.end()
    out.append(content[last_end:])
    return "".join(out)


def read_field_span(field: Any, title: str, model: Any) -> str:
    """Return the empty *title* span, with its ``data-*`` attributes, that a read emits for live *field*."""
    return _inject_header_field_attributes(f'<span title="{title}"/>', [_header_field_props(field, title, model)])


def _with_field_attributes(content: str, model: Any, text_obj: Any) -> str:
    """Add data-* field attributes to *content* exported from *text_obj*.

    Walks *text_obj* only when *content* holds a restorable field span; a walk whose
    field titles do not line up with the spans leaves *content* unchanged.
    """
    if not _HEADER_FIELD_SPAN_RE.search(content):
        return content
    return _inject_header_field_attributes(content, extract_header_fields(model, text_obj))


def xtext_to_content(
    text_obj: Any,
    model: Any,
    ctx: Any,
    *,
    include_images: bool = True,
    max_chars: int | None = None,
) -> str:
    """Export an ``XText`` (header, footer, body, cell) via ``document_to_content``.

    Full-document XHTML omits page-style headers/footers, so the region is
    copied into a hidden Writer body's text and run through the same
    XHTML + postprocess stack as ``get_content``.
    """
    extracted_fields = extract_header_fields(model, text_obj)

    temp_doc = new_blank_writer(ctx)
    if not temp_doc:
        # Missing scratch Writer raises ToolExecutionError instead of reporting
        # ok with empty header/footer text.
        raise ToolExecutionError(
            "Could not read the document: no scratch document."
        )
    try:
        math_records: list[tuple[str, str, bool]] = []
        range_copy.copy_xtext_into_doc(model, text_obj, temp_doc, math_records=math_records)
        # Live properties, not a walk of the scratch copy: the copy drops a DateTime
        # NumberFormat, and a second inject here would write the attributes twice.
        content = document_to_content(
            temp_doc,
            ctx,
            max_chars=max_chars,
            scope="full",
            include_images=include_images,
            name_doc=model,
            fields=extracted_fields,
        )
        content = substitute_math_placeholders(content, math_records, ctx)
        return content
    finally:
        best_effort(lambda: close_scratch_document(temp_doc), "xtext_to_content: close temp doc failed")
        range_copy.release_scratch_style_holds(temp_doc)
