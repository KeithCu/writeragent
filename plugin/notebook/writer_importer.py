# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
"""Import a Jupyter .ipynb into Writer: body text for display, form fields for editable code.

Future work (do not forget — leave these until the matching phase, not drive-bys):

- Markdown ``![](http(s):…)`` is fetched at File → Open in ``_fetch_remote_image``.
  Fetch is still UI-thread and still follows redirects, but each import stops
  after 8 fetches or 4 seconds, whichever comes first (each fetch at most 2s,
  8MB cap). Useful, but opening an untrusted notebook is an attacker-controlled
  GET. Add a config kill-switch when notebook Settings keys land (Phase 4
  ``notebook.enable_interactive``).
- ``_apply_no_spellcheck_for_import`` sets ``zxx`` on Standard / Heading 1/2.
  Safe today because File → Open always targets a fresh doc. Phase 3
  append/merge must use notebook-owned styles so a user's styles keep
  spellcheck.
"""

from __future__ import annotations

import base64
import html as html_lib
import http.client
import logging
import os
import re
import struct
import tempfile
import time
import urllib.request
from types import SimpleNamespace
from typing import Any, final
from urllib.parse import unquote

import uno

from plugin.contrib.nbformat import read_ipynb
from plugin.doc.compound_undo import ControllerLock
from plugin.doc.text_helpers import clear_direct_numbering, iter_elements_limited, keep_style_alive
from plugin.doc.visual_helpers import mm_to_units
from plugin.framework.errors import best_effort, reraise_if_disposed, uno_read
from plugin.framework.url_utils import is_http_url, normalize_file_url, path_from_file_url
from plugin.notebook import notebook_controls
from plugin.notebook.cell_registry import (
    NotebookDocState,
    insert_output_start_bookmark,
    new_code_cell_entry,
    save_notebook_source_path,
    save_registry,
)
from plugin.notebook.layout import (
    CODE_FONT_NAME,
    IMAGE_OMITTED_TEXT,
    OUTPUT_IMAGE_TITLE,
    PARAGRAPH_BREAK,
    STYLE_MD_H1,
    STYLE_MD_H2,
    STYLE_NOTEBOOK_IN,
    STYLE_NOTEBOOK_OUT,
    cap_from_style,
    coerce_notebook_text,
    format_in_prompt,
    insert_code_input_in_flow,
    insert_run_button_in_flow,
    log_shape_add,
    mono_ms,
    page_style,
    prepare_display_text,
    text_area_width_units,
    text_width_from_style,
)
from plugin.writer.images.image_tools import insert_embedded_image, insert_image_at_locator

log = logging.getLogger("writeragent.notebook")

_MAX_OUTPUTS_PER_CELL = 200
_MAX_IMAGE_DECODE_BYTES = 8 * 1024 * 1024
_DEFAULT_IMAGE_HEIGHT_MM = 80
_IMAGE_MIME_SUFFIX = {"image/png": ".png", "image/jpeg": ".jpg", "image/jpg": ".jpg", "image/webp": ".webp", "image/gif": ".gif", "image/svg+xml": ".svg"}
_NOTEBOOK_IN_CHAR_COLOR = 0x307FC1
_HTTP_IMAGE_TIMEOUT_SEC = 2
_MAX_REMOTE_IMAGES = 8
_REMOTE_IMAGE_BUDGET_SEC = 4.0
# Distinct from OUTPUT_IMAGE_TITLE so clear_cell_output never deletes markdown images.
_MARKDOWN_IMAGE_TITLE = "Notebook output"

# Writer paragraph styles (document locale usually provides these English names).
# Markdown ATX uses Heading 1/2. Cells get no Heading 3 "Cell N: …" / Heading 4
# "Output" chrome, because Jupyter has neither.
_STYLE_OUTPUT = "Preformatted Text"
_STYLE_BODY = "Text Body"

_MD_BLOCK_PARA_STYLE = {"h1": STYLE_MD_H1, "h2": STYLE_MD_H2, "pre": _STYLE_BODY}
_NOTEBOOK_IN_CHAR_HEIGHT = 9
_NOTEBOOK_IN_MARGIN_TOP = 200
_NOTEBOOK_IN_MARGIN_BOTTOM = 40

_HTML_STANDALONE_TAG_RE = re.compile(
    r"<(?:br|hr|col|input|source|wbr|embed|area|base|link|meta|param|track)(?:\s[^<>]*)?/?>|<p>|<[a-z][a-z0-9-]*\s+[a-z_:][-\w:.]*\s*=[^<>]*>",
    re.IGNORECASE,
)
_HTML_OPEN_TAG_RE = re.compile(r"<([a-zA-Z][a-zA-Z0-9-]*)(?:\s[^<>]*)?/?>")
_HTML_CLOSE_TAG_RE = re.compile(r"</([a-zA-Z][a-zA-Z0-9-]*)\s*>")
_CODE_PLACEHOLDER_RE = re.compile(r"\x00C(\d+)\x00")
# CommonMark ATX: 1–6 hashes, space, title, optional closing hashes.
_ATX_HEADING_RE = re.compile(r"^(#{1,6})[ \t]+(.*?)(?:[ \t]+#+)?[ \t]*$")
_INLINE_CODE_RE = re.compile(r"`([^`]+)`")
_BOLD_RE = re.compile(r"\*\*(?!\s)(.+?)(?<!\s)\*\*|(?<![A-Za-z0-9])__(?!\s)(.+?)(?<!\s)__(?![A-Za-z0-9])")
_ITALIC_RE = re.compile(r"(?<!\*)\*(?!\*|\s)(.+?)(?<!\s|\*)\*(?!\*)|(?<![A-Za-z0-9_])_(?!_|\s)(.+?)(?<![_\s])_(?![A-Za-z0-9_])")

_MD_DEST = r"(<[^>\n]+>|[^()\s]+(?:\([^()\s]*\)[^()\s]*)*)"
_MD_TITLE = r'(?:[ \t]+(?:"[^"]*"|\'[^\']*\'|\([^)]*\)))?'
_MD_IMAGE_RE = re.compile(rf"!\[([^\]]*)\]\({_MD_DEST}{_MD_TITLE}\)")
# Negative lookbehind so ``![alt](src)`` is not treated as a markdown link.
_MD_LINK_RE = re.compile(rf"(?<!!)\[([^\]]*)\]\({_MD_DEST}{_MD_TITLE}\)")
_MD_IMAGE_LINE_RE = re.compile(rf"^!\[([^\]]*)\]\({_MD_DEST}{_MD_TITLE}\)\s*$")
_MD_LINKED_IMAGE_LINE_RE = re.compile(rf"^\[!\[([^\]]*)\]\({_MD_DEST}{_MD_TITLE}\)\]\({_MD_DEST}{_MD_TITLE}\)\s*$")
_FENCE_OPEN_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})(.*)$")

# Optional indent so nested ``* `` / ``1. `` under a list item are list items,
# not a paragraph that still contains the literal marker (Bourke “help” cell).
_MD_UL_RE = re.compile(r"^([ \t]*)[*+-][ \t]+(.*)$")
_MD_OL_RE = re.compile(r"^([ \t]*)(\d+)[.)][ \t]+(.*)$")
_MD_BQ_RE = re.compile(r"^[ \t]*>[ \t]?(.*)$")
_HTML_IMG_RE = re.compile(r"(?is)<img\b[^>]*?/?>")
_HTML_A_RE = re.compile(r"(?is)<a\b([^>]*)>(.*?)</a>")
_HTML_A_OR_IMG_TAG_RE = re.compile(r"(?is)</?(?:img|a)\b[^>]*?/?>")
_HTML_ATTR_RE = re.compile(r"""(?is)([a-z_:][-a-z0-9_:.]*)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""")
# One-item resumed list: ``<ol start="3"><li>Ask for help…</li></ol>``.
_OL_START_RE = re.compile(r"""(?is)<ol\b[^>]*\bstart\s*=\s*["']?(\d+)""")


# ---------------------------------------------------------------------------
# Document Lifecycle & Paragraph Styles
# ---------------------------------------------------------------------------


def _scroll_view_to_start(doc: Any) -> None:
    """Place the view at the document start (call while controllers are still locked).

    Cells are inserted at the body end, so unlock would paint from the last cell.
    Moving the view cursor first makes the first layout pass start at the top.
    Use a text range, not ``jumpToFirstPage``: page jumps can force layout while locked.
    """
    def scroll() -> None:
        doc.getCurrentController().getViewCursor().gotoRange(doc.getText().getStart(), False)
        log.info("notebook import view_to_start")

    best_effort(scroll, "notebook import view_to_start failed")


@final
class _RemoteImageBudget:
    """Per-import budget for remote image downloads on the UI thread."""

    remaining_count: int
    deadline: float
    _logged_exhausted: bool

    def __init__(self, *, max_images: int = _MAX_REMOTE_IMAGES, budget_sec: float = _REMOTE_IMAGE_BUDGET_SEC) -> None:
        self.remaining_count = max_images
        self.deadline = time.monotonic() + budget_sec
        self._logged_exhausted = False

    def allow(self) -> float | None:
        time_left = self.deadline - time.monotonic()
        if self.remaining_count <= 0 or time_left <= 0:
            if not self._logged_exhausted:
                self._logged_exhausted = True
                log.info("notebook import remote image budget exhausted")
            return None
        self.remaining_count -= 1
        return min(float(_HTTP_IMAGE_TIMEOUT_SEC), time_left)


def _get_para_styles(doc: Any) -> Any | None:
    try:
        return doc.getStyleFamilies().getByName("ParagraphStyles")
    except Exception:
        log.debug("notebook import could not get ParagraphStyles", exc_info=True)
        return None


def resolve_para_style(doc: Any, style_name: str | None) -> str | None:
    """Map English style label to a name that exists in this document (locale-safe)."""
    if not style_name:
        return None
    para_styles = doc.getStyleFamilies().getByName("ParagraphStyles")
    if para_styles.hasByName(style_name):
        return style_name
    lower = style_name.lower()
    for name in para_styles.getElementNames():
        if name.lower() == lower:
            return name
    return None


def _no_spellcheck_locale() -> Any:
    """Locale that disables Writer spell/grammar checking (ISO 639-2 ``zxx``)."""
    try:
        loc: Any = uno.createUnoStruct("com.sun.star.lang.Locale")
    except AttributeError:
        # Isolated import tests install a bare ``types.ModuleType("uno")`` stub
        # without ``createUnoStruct``; a namespace with the same attributes suffices.
        return SimpleNamespace(Language="zxx", Country="")
    loc.Language = "zxx"
    loc.Country = ""
    return loc


def _set_prop_map(obj: Any, props: dict[str, Any], fail_fmt: str, *fail_args: Any) -> None:
    for name, val in props.items():
        try:
            obj.setPropertyValue(name, val)
        except Exception:
            log.debug(fail_fmt, name, *fail_args, exc_info=True)


def _locale_props(loc: Any) -> dict[str, Any]:
    return {"CharLocale": loc, "CharLocaleAsian": loc, "CharLocaleComplex": loc}


def _apply_no_spellcheck_for_import(doc: Any) -> None:
    """Notebook bodies are code/markdown — suppress spellcheck for imported content."""
    loc = _no_spellcheck_locale()
    _set_prop_map(doc, _locale_props(loc), "notebook import could not set document %s")
    para_styles = _get_para_styles(doc)
    if para_styles is None:
        return
    # Cell chrome does not write Heading 3 / Heading 4; zxx stays on them because a raw HTML
    # cell can still produce them through StarWriter, and File -> Open is a fresh document.
    for style_name in ("Standard", _STYLE_BODY, STYLE_MD_H1, STYLE_MD_H2, "Heading 3", "Heading 4", _STYLE_OUTPUT, STYLE_NOTEBOOK_IN):
        resolved = resolve_para_style(doc, style_name)
        if not resolved:
            continue
        try:
            style = para_styles.getByName(resolved)
        except Exception:
            log.debug("notebook import could not open style %r", resolved, exc_info=True)
            continue
        _set_prop_map(style, _locale_props(loc), "notebook import could not set %s on %r", resolved)


def _create_import_para_style(doc: Any, para_styles: Any, style_name: str, *, parent_style: str, property_updates: dict[str, Any]) -> bool:
    """Register a paragraph style if missing. Returns True when the style exists afterward."""
    if para_styles.hasByName(style_name):
        return True
    try:
        new_style = doc.createInstance("com.sun.star.style.ParagraphStyle")
        if new_style is None:
            return False
        resolved_parent = resolve_para_style(doc, parent_style) or parent_style
        try:
            new_style.setParentStyle(resolved_parent)
        except Exception:
            log.debug("notebook import parent %r for %r failed", resolved_parent, style_name, exc_info=True)
        _set_prop_map(new_style, property_updates, "notebook import could not set %s on %r", style_name)
        para_styles.insertByName(style_name, new_style)
        keep_style_alive(new_style)
        return True
    except Exception:
        log.debug("notebook import failed to create style %r", style_name, exc_info=True)
        return False


def _ensure_notebook_import_styles(doc: Any) -> str | None:
    """Create notebook In [n]: gutter style once per document; return resolved name.

    Parent is Text Body, not Heading 3, so gutters do not inherit 14 pt or
    large before/after spacing that would open half-empty pages between cells.
    """
    para_styles = _get_para_styles(doc)
    if para_styles is None:
        return None
    parent_body = resolve_para_style(doc, _STYLE_BODY) or _STYLE_BODY

    no_lang = _no_spellcheck_locale()
    property_updates: dict[str, Any] = {
        "ParaAdjust": 0,
        "ParaLeftMargin": -1270,  # Out-dented by 1/2 inch (12.7 mm)
        "ParaTopMargin": _NOTEBOOK_IN_MARGIN_TOP,
        "ParaBottomMargin": _NOTEBOOK_IN_MARGIN_BOTTOM,
        # ParaKeepTogether is Writer's "keep with next paragraph" (there is no
        # ParaKeepWithNext). Leaving it True glues In [n]: onto the tall
        # unsplittable AS_CHARACTER field so Writer moves the whole cell and
        # leaves a half-empty page. ▶ stays on the In row.
        "ParaKeepTogether": False,
        "CharHeight": _NOTEBOOK_IN_CHAR_HEIGHT,
        "CharWeight": 150,
        "CharColor": _NOTEBOOK_IN_CHAR_COLOR,
        **_locale_props(no_lang),
    }

    _create_import_para_style(doc, para_styles, STYLE_NOTEBOOK_IN, parent_style=parent_body, property_updates=property_updates)
    # Re-import into a document that already has this style must still drop the
    # old KeepTogether glue (create-if-missing would leave True in place).
    def drop_keep() -> None:
        if para_styles.hasByName(STYLE_NOTEBOOK_IN):
            existing = para_styles.getByName(STYLE_NOTEBOOK_IN)
            existing.setPropertyValue("ParaKeepTogether", False)

    best_effort(drop_keep, "notebook import could not update In keep properties")
    return resolve_para_style(doc, STYLE_NOTEBOOK_IN)


def output_para_style(doc: Any) -> str | None:
    """Style name for cell stdout: WriterAgent Notebook Output.

    The notebook style is parented on Preformatted Text when that style
    resolves, else on Text Body, so output keeps the size and spacing of
    Preformatted Text. It follows Text Body, so Enter at the end of an
    output paragraph starts a normal paragraph. ``_is_next_cell_boundary``
    already treats non-empty Text Body as the next cell, so a re-run keeps
    that note. Preformatted Text follows itself, and a document may use it
    for other text, so this path does not change that built-in style. If
    the notebook style cannot be created, fall back to Preformatted Text:
    stdout left as Text Body is a cell boundary, and a re-run would stack
    the old stdout.
    """
    para_styles = _get_para_styles(doc)
    if para_styles is None:
        return None
    parent_body = resolve_para_style(doc, _STYLE_BODY) or _STYLE_BODY
    no_lang = _no_spellcheck_locale()
    # FontPitch.FIXED (1): stay monospace if Liberation Mono is not installed.
    _create_import_para_style(
        doc,
        para_styles,
        STYLE_NOTEBOOK_OUT,
        parent_style=resolve_para_style(doc, _STYLE_OUTPUT) or parent_body,
        property_updates={
            "FollowStyle": parent_body,
            "CharFontName": CODE_FONT_NAME,
            "CharFontPitch": 1,
            **_locale_props(no_lang),
        },
    )
    return resolve_para_style(doc, STYLE_NOTEBOOK_OUT) or resolve_para_style(doc, _STYLE_OUTPUT)


# ---------------------------------------------------------------------------
# Document Flow & Paragraph Insertion
# ---------------------------------------------------------------------------


def _doc_body_nonempty(doc: Any) -> bool:
    """True when the document body already contains visible text or shapes.

    ``compareRegionStarts(text.getStart(), text.getEnd())`` is O(1) and sees
    in-flow ``AS_CHARACTER`` graphics, which ``getString()`` omits.
    """
    def nonempty() -> bool:
        text = doc.getText()
        return int(text.compareRegionStarts(text.getStart(), text.getEnd())) != 0

    return uno_read(nonempty, True)


def _cursor_at_end(text: Any) -> Any:
    cursor = text.createTextCursor()
    cursor.gotoEnd(False)
    return cursor


def _cursor_for_append(doc: Any, *, lead_break: bool) -> Any:
    text = doc.getText()
    cursor = _cursor_at_end(text)
    if lead_break and _doc_body_nonempty(doc):
        text.insertControlCharacter(cursor, PARAGRAPH_BREAK, False)
        cursor.gotoEnd(False)
    return cursor


def _append_paragraph_break_at_end(doc: Any) -> None:
    """Insert a paragraph break at body end so following in-flow shapes are not in the previous para."""
    text = doc.getText()
    cursor = _cursor_at_end(text)
    text.insertControlCharacter(cursor, PARAGRAPH_BREAK, False)


def _unglue_last_paragraph(doc: Any) -> None:
    """Clear KeepWithNext on the last body paragraph.

    Built-in Heading 2 (and some HTML list styles) keep-with-next. That glues the
    last markdown paragraph onto the following code cell's unsplittable
    AS_CHARACTER field, so Writer moves the whole block and leaves a page hole.
    Call this immediately before inserting a code cell. In-gutter keep-with-next
    is also off so In+field is not one unsplittable brick. The UNO name for
    keep-with-next is ``ParaKeepTogether``; ``ParaKeepWithNext`` does not exist
    and setting it raises UnknownPropertyException.
    """
    def unglue() -> None:
        cursor = _cursor_at_end(doc.getText())
        cursor.setPropertyValue("ParaKeepTogether", False)

    best_effort(unglue, "notebook import unglue last paragraph failed")


def _style_control_paragraph(doc: Any) -> None:
    """Field-only paragraph: full text-area width, no hanging indent for ▶."""

    def _style() -> None:
        text = doc.getText()
        cursor = _cursor_at_end(text)
        body = resolve_para_style(doc, _STYLE_BODY)
        if body:
            cursor.setPropertyValue("ParaStyleName", body)
        cursor.setPropertyValue("ParaFirstLineIndent", 0)
        cursor.setPropertyValue("ParaLeftMargin", 0)
        cursor.setPropertyValue("ParaTopMargin", 0)
        cursor.setPropertyValue("ParaBottomMargin", 150)
        cursor.setPropertyValue("ParaKeepTogether", False)

    best_effort(_style, "notebook controls paragraph style failed")


def _copy_previous_outer_list(cursor: Any) -> bool:
    """Copy NumberingStyleName + NumberingRules from the nearest level-0 list para."""
    prev = uno_read(lambda: cursor.getText().createTextCursorByRange(cursor), None)
    if prev is None:
        return False
    for _unused in range(32):
        try:
            if not prev.gotoPreviousParagraph(False):
                return False
            style = str(prev.getPropertyValue("NumberingStyleName") or "")
            lowered = style.strip().lower()
            if not lowered or "outline" in lowered:
                continue
            level = int(prev.getPropertyValue("NumberingLevel") or 0)
            if level != 0:
                continue
            rules = prev.getPropertyValue("NumberingRules")
            if rules is None:
                continue
            cursor.setPropertyValue("NumberingStyleName", style)
            cursor.setPropertyValue("NumberingRules", rules)
            return True
        except Exception:
            log.debug("notebook import: previous outer-list paragraph unreadable", exc_info=True)
            continue
    return False


def _promote_para_to_outer_ol(cursor: Any, *, start: int) -> bool:
    """Put *cursor*'s paragraph on the outer ordered list at *start*.

    Keep the list style, force level 0, and restart at N; clearing the style
    drops numbering on a 1-item ``<ol start=N>``, and leaving level 1
    inherits a leftover nested list.
    """
    style = uno_read(lambda: str(cursor.getPropertyValue("NumberingStyleName") or ""), "")
    lowered = style.strip().lower()
    if "outline" in lowered:
        return False
    if not lowered and not _copy_previous_outer_list(cursor):
        return False
    try:
        cursor.setPropertyValue("NumberingLevel", 0)
        cursor.setPropertyValue("NumberingStartValue", int(start))
        cursor.setPropertyValue("ParaIsNumberingRestart", True)
        return True
    except Exception:
        log.debug("notebook import promote outer ol start=%s failed", start, exc_info=True)
        return False


def _last_nonempty_para_cursor(text: Any) -> Any | None:
    cursor = uno_read(lambda: _cursor_at_end(text), None)
    if cursor is None:
        return None
    for _unused in range(16):
        if not _cursor_para_is_empty(cursor):
            return cursor
        try:
            if not cursor.gotoPreviousParagraph(False):
                return None
        except Exception:
            return None
    return None


def paragraph_span(text: Any, cursor: Any) -> Any:
    rng = text.createTextCursorByRange(cursor)
    rng.gotoStartOfParagraph(False)
    rng.gotoEndOfParagraph(True)
    return rng


def _cursor_para_is_empty(cursor: Any) -> bool:
    """True when *cursor*'s paragraph has no visible text (trailing list leftover)."""
    def empty() -> bool:
        rng = paragraph_span(cursor.getText(), cursor)
        raw = rng.getString()
        if raw is None:
            return True
        return isinstance(raw, str) and raw.strip() == ""

    return uno_read(empty, False)


def _append_body_paragraph(doc: Any, content: str, para_style: str | None, *, lead_break: bool) -> None:
    """Append one paragraph to the Writer body (end of document).

    insertString keeps \n; Writer splits paragraphs only on \r
    (SwUnoCursorHelper::DocInsertStringSplitCR).
    """
    if not content and not para_style:
        return
    text = doc.getText()
    cursor = _cursor_for_append(doc, lead_break=lead_break)
    # Always: leftover empty list para must not infect h2/body.
    clear_direct_numbering(cursor)
    resolved = resolve_para_style(doc, para_style)
    if resolved:
        try:
            cursor.setPropertyValue("ParaStyleName", resolved)
        except Exception:
            log.debug("notebook import ParaStyleName %r not applied", resolved)
    text.insertString(cursor, content, False)


def _para_range_has_frame(para_rng: Any) -> bool:
    """True when the paragraph in *para_rng* holds an in-flow ``Frame`` portion.

    ``SwXTextCursor::createEnumeration`` (``sw/source/core/unocore/unoobj.cxx``) yields
    paragraphs, not text portions, so each paragraph must be enumerated for its portions
    before reading ``TextPortionType``.
    """
    paras = uno_read(lambda: para_rng.createEnumeration(), None)
    if not paras:
        return False
    for para in iter_elements_limited(paras, 4):
        portions = uno_read(lambda: para.createEnumeration(), None)
        if not portions:
            continue
        for portion in iter_elements_limited(portions, 64):
            if uno_read(lambda: str(portion.getPropertyValue("TextPortionType") or ""), "") == "Frame":
                return True
    return False


def _trim_trailing_empty_paragraph(doc: Any) -> None:
    def trim() -> None:
        text = doc.getText()
        cursor = _cursor_at_end(text)

        para_rng = paragraph_span(text, cursor)
        if (para_rng.getString() or "").strip() != "":
            return

        style = uno_read(lambda: str(cursor.getPropertyValue("ParaStyleName") or ""), "")
        if "Heading" in style:
            return
        if _para_range_has_frame(para_rng):
            return

        prev = text.createTextCursorByRange(cursor)
        if prev.gotoPreviousParagraph(False):
            prev.gotoEndOfParagraph(False)
            cursor.gotoRange(prev.getEnd(), True)
            cursor.setString("")

    best_effort(trim, "notebook import: trim trailing empty paragraph failed")


# ---------------------------------------------------------------------------
# Markdown & Inline HTML Processing
# ---------------------------------------------------------------------------


def _html_attr(tag_or_attrs: str, name: str) -> str:
    """Read one HTML attribute value (quoted or bare) from a start tag or attr blob."""
    want = name.lower()
    for match in _HTML_ATTR_RE.finditer(tag_or_attrs):
        if match.group(1).lower() != want:
            continue
        raw = next((g for g in match.groups()[1:] if g is not None), "")
        return html_lib.unescape(raw.strip())
    return ""


def _fence_closes(line: str, fence: tuple[str, int]) -> bool:
    fence_char, opener_len = fence
    strip_count = 0
    while strip_count < 3 and strip_count < len(line) and line[strip_count] == " ":
        strip_count += 1
    rem = line[strip_count:]
    return bool(rem) and all(c == fence_char for c in rem) and len(rem) >= opener_len


def _fence_open_match(line: str) -> re.Match[str] | None:
    match = _FENCE_OPEN_RE.match(line)
    # CommonMark forbids backticks in a backtick fence's info string, so
    # lines like ```code``` are inline code rather than fence openers.
    if match and not (match.group(1).startswith("`") and "`" in match.group(2)):
        return match
    return None


def _mask_markdown_code(source: str) -> tuple[str, list[str]]:
    """Hide fenced code blocks and inline code spans behind ``\\x00C<n>\\x00`` placeholders.

    Backticks are paired only within a single paragraph (a blank line ends the
    buffer) because CommonMark code spans cannot cross blank lines.
    """
    if not source:
        return source, []
    # Strip NUL bytes up front so input cannot collide with placeholder sentinels.
    work = source.replace("\x00", "")
    placeholders: list[str] = []

    def hold(chunk: str) -> str:
        placeholders.append(chunk)
        return f"\x00C{len(placeholders) - 1}\x00"

    def mask_inline_code(text: str) -> str:
        if "`" not in text:
            return text
        out: list[str] = []
        pos = 0
        plain_start = 0
        n = len(text)
        while pos < n:
            if text[pos] != "`":
                pos += 1
                continue
            end_ticks = pos
            while end_ticks < n and text[end_ticks] == "`":
                end_ticks += 1
            ticks = text[pos:end_ticks]
            close = text.find(ticks, end_ticks)
            # Match a closing run of the exact same backtick length.
            while close != -1:
                after = close + len(ticks)
                if after == n or text[after] != "`":
                    break
                while after < n and text[after] == "`":
                    after += 1
                close = text.find(ticks, after)
            if close != -1:
                if pos > plain_start:
                    out.append(text[plain_start:pos])
                span_end = close + len(ticks)
                out.append(hold(text[pos:span_end]))
                pos = span_end
                plain_start = span_end
            else:
                pos = end_ticks
        if plain_start < n:
            out.append(text[plain_start:])
        return "".join(out)

    out: list[str] = []
    para: list[str] = []
    fence: tuple[str, int] | None = None
    fence_lines: list[str] = []

    def flush_para() -> None:
        if para:
            out.append(mask_inline_code("".join(para)))
            para.clear()

    def flush_fence() -> None:
        if fence_lines:
            out.append(hold("".join(fence_lines)))
            fence_lines.clear()

    for raw_line in work.splitlines(keepends=True):
        line = raw_line.rstrip()
        if fence is not None:
            fence_lines.append(raw_line)
            if _fence_closes(line, fence):
                flush_fence()
                fence = None
            continue
        fence_match = _fence_open_match(line)
        if fence_match:
            flush_para()
            opener = fence_match.group(1)
            fence = (opener[0], len(opener))
            fence_lines.append(raw_line)
            continue
        if not line:
            flush_para()
            out.append(raw_line)
            continue
        para.append(raw_line)
    flush_para()
    flush_fence()
    return "".join(out), placeholders


def _html_img_and_a_to_markdown(source: str) -> str:
    """Turn Jupyter HTML ``<img>`` / ``<a>`` into markdown so mixed cells stay CommonMark.

    Whole-cell StarWriter HTML resolves relative ``<img src>`` against a temp
    file directory and leaves markdown headings and ``**bold**`` raw. Code
    fences and inline code spans are masked first so tags inside code stay
    literal while tags whose text contains inline code still convert.
    """
    if not source or "<" not in source:
        return source

    def repl_img(match: re.Match[str]) -> str:
        src = _html_attr(match.group(0), "src")
        if not src:
            return ""
        alt = _html_attr(match.group(0), "alt")
        return f"![{alt}]({src})"

    def repl_a(match: re.Match[str]) -> str:
        href = _html_attr(match.group(1), "href")
        inner = match.group(2)
        if not href:
            return inner
        stripped = inner.strip()
        # Unwrap HTML <a> around <img> (e.g. a Colab badge) so inline linked
        # images inside a paragraph keep their image syntax; standalone-line
        # ``[![alt](src)](url)`` is handled by ``_MD_LINKED_IMAGE_LINE_RE`` in
        # ``_iter_markdown_blocks``.
        if _MD_IMAGE_LINE_RE.match(stripped) or (stripped.startswith("![") and "](" in stripped):
            return inner
        text = re.sub(r"\s+", " ", stripped)
        if not text:
            return inner
        return f"[{text}]({href})"

    masked, placeholders = _mask_markdown_code(source)
    if "<" not in masked:
        return source
    work = _HTML_IMG_RE.sub(repl_img, masked)
    work = _HTML_A_RE.sub(repl_a, work)
    if not placeholders:
        return work
    return _CODE_PLACEHOLDER_RE.sub(lambda m: placeholders[int(m.group(1))], work)


def _looks_like_html(text: str) -> bool:
    """True when the cell still has HTML other than ``<img>`` / ``<a>``.

    Fenced code blocks and inline code spans are masked first. Comparisons and
    type names outside code, such as ``x<y and a>b`` or ``List<String>``, look
    like a tag but never have a matching close tag; void tags, bare ``<p>``, and
    tags with attributes need none.
    """
    masked, _placeholders = _mask_markdown_code(text)
    stripped = _HTML_A_OR_IMG_TAG_RE.sub(" ", masked)
    if _HTML_STANDALONE_TAG_RE.search(stripped):
        return True
    close_tags = {m.group(1).lower() for m in _HTML_CLOSE_TAG_RE.finditer(stripped)}
    if not close_tags:
        return False
    return any(m.group(1).lower() in close_tags for m in _HTML_OPEN_TAG_RE.finditer(stripped))


def _inline_markdown_to_html(text: str) -> str:
    """Escape *text* and wrap ``code``, **bold**, *italic*, and ``[text](url)`` as HTML."""
    placeholders: list[str] = []

    def hold(html: str) -> str:
        placeholders.append(html)
        return f"\x00H{len(placeholders) - 1}\x00"

    def escape_non_placeholders(s: str) -> str:
        parts: list[str] = []
        last = 0
        for m in re.finditer(r"\x00H\d+\x00", s):
            parts.append(html_lib.escape(s[last : m.start()]))
            parts.append(m.group(0))
            last = m.end()
        parts.append(html_lib.escape(s[last:]))
        return "".join(parts)

    # Strip NUL bytes up front so user input cannot collide with the \x00H<n>\x00 placeholder sentinel.
    work = text.replace("\x00", "")

    def stash_code(match: re.Match[str]) -> str:
        return hold(f"<code>{html_lib.escape(match.group(1))}</code>")

    def stash_tag(tag: str):
        def repl(match: re.Match[str]) -> str:
            inner = match.group(1) if match.group(1) is not None else match.group(2)
            return hold(f"<{tag}>{escape_non_placeholders(inner or '')}</{tag}>")
        return repl

    def apply_emphasis(s: str) -> str:
        s = _BOLD_RE.sub(stash_tag("strong"), s)
        return _ITALIC_RE.sub(stash_tag("em"), s)

    def stash_link(match: re.Match[str]) -> str:
        inner = match.group(1)
        url = _split_markdown_image_src(match.group(2))
        if not url:
            return match.group(0)
        href = html_lib.escape(url, quote=True)
        return hold(f'<a href="{href}">{escape_non_placeholders(apply_emphasis(inner))}</a>')

    # Stash links before emphasis so underscores or asterisks in URLs are never
    # rewritten into HTML tags inside href attributes.
    work = _INLINE_CODE_RE.sub(stash_code, work)
    work = _MD_LINK_RE.sub(stash_link, work)
    work = apply_emphasis(work)
    escaped = escape_non_placeholders(work)

    def restore(match: re.Match[str]) -> str:
        return placeholders[int(match.group(1))]

    result = escaped
    while "\x00H" in result:
        result = re.sub(r"\x00H(\d+)\x00", restore, result)
    return result


def _paragraph_needs_html(text: str) -> bool:
    if "`" in text:
        return True
    return bool(
        "**" in text
        or "__" in text
        or _MD_IMAGE_RE.search(text)
        or _MD_LINK_RE.search(text)
        or _ITALIC_RE.search(text)
    )


def _md_indent_cols(prefix: str) -> int:
    """CommonMark-ish indent width (tabs = 4 columns)."""
    return len(prefix.expandtabs(4))


def _list_block_to_html(items: list[tuple[int, str, int | None, str]]) -> str:
    """Nested ``<ul>``/``<ol start=N>`` from ``(indent, kind, start, text)`` rows."""
    if not items:
        return ""

    def build(index: int, min_indent: int) -> tuple[str, int]:
        parts: list[str] = []
        i = index
        while i < len(items) and items[i][0] >= min_indent:
            indent, kind, start, _text = items[i]
            if kind == "ol" and start is not None and start > 1:
                open_tag = f'<ol start="{start}">'
            else:
                open_tag = f"<{kind}>"
            parts.append(open_tag)
            while i < len(items) and items[i][0] == indent and items[i][1] == kind:
                inner = _inline_markdown_to_html(items[i][3])
                i += 1
                nested = ""
                if i < len(items) and items[i][0] > indent:
                    nested, i = build(i, indent + 1)
                parts.append(f"<li>{inner}{nested}</li>")
            parts.append(f"</{kind}>")
        return "".join(parts), i

    html, _end = build(0, 0)
    return html


def _single_ol_start(html: str) -> int | None:
    """Return *start* when *html* is a one-item ``<ol start="N">`` with N > 1.

    Multi-item lists already get numbering from StarWriter. The 1-item
    ``start=N`` fragment is the one that inherits leftover nested-ul level
    or drops numbering entirely.
    """
    if html.lower().count("<li") != 1:
        return None
    match = _OL_START_RE.search(html)
    if not match:
        return None
    start = int(match.group(1))
    return start if start > 1 else None


def _iter_markdown_blocks(source: str) -> list[tuple[str, Any]]:
    """Split CommonMark source into ATX headings, fenced code, lists, quotes, images, paragraphs.

    Not a full CommonMark parser: fenced code (``` and ~~~) is supported;
    GFM tables stay as body text. ``#`` → h1, ``##`` and deeper → h2.
    Nested list markers (indented ``*`` / ``1.``) stay list items. A new
    ``<ol>`` after a nested list keeps markdown numbering via ``start=N``.
    Consecutive ``>`` lines are blockquotes (one leading ``>`` stripped).
    """
    blocks: list[tuple[str, Any]] = []
    para: list[str] = []
    list_items: list[tuple[int, str, int | None, str]] = []
    quote: list[str] = []
    fence: tuple[str, int] | None = None
    fence_lines: list[str] = []
    opener_indent = 0

    def flush_para() -> None:
        if para:
            blocks.append(("p", "\n".join(para)))
            para.clear()

    def flush_list() -> None:
        if list_items:
            blocks.append((list_items[0][1], list(list_items)))
        list_items.clear()

    def flush_quote() -> None:
        if quote:
            blocks.append(("blockquote", "\n".join(quote)))
            quote.clear()

    def flush_all() -> None:
        flush_para()
        flush_list()
        flush_quote()

    def emit_open_fence() -> None:
        body = "\n".join(fence_lines)
        if body.strip():
            blocks.append(("pre", body))

    for raw_line in source.splitlines():
        line = raw_line.rstrip()
        if fence is not None:
            if _fence_closes(line, fence):
                emit_open_fence()
                fence = None
                fence_lines.clear()
                continue
            content_strip = 0
            while content_strip < opener_indent and content_strip < len(line) and line[content_strip] == " ":
                content_strip += 1
            fence_lines.append(line[content_strip:])
            continue

        fence_match = _fence_open_match(line)
        if fence_match:
            flush_all()
            opener = fence_match.group(1)
            fence = (opener[0], len(opener))
            fence_lines = []
            opener_indent = fence_match.start(1)
            continue

        match = _ATX_HEADING_RE.match(line)
        if match:
            flush_all()
            title = match.group(2).strip()
            if title:
                kind = "h1" if len(match.group(1)) <= 1 else "h2"
                blocks.append((kind, title))
            continue
        stripped = line.strip()
        img_line = _MD_IMAGE_LINE_RE.match(stripped) or _MD_LINKED_IMAGE_LINE_RE.match(stripped)
        if img_line:
            flush_all()
            blocks.append(("img", (img_line.group(1), img_line.group(2).strip())))
            continue
        ul_match = _MD_UL_RE.match(line)
        if ul_match:
            flush_para()
            flush_quote()
            list_items.append((_md_indent_cols(ul_match.group(1)), "ul", None, ul_match.group(2)))
            continue
        ol_match = _MD_OL_RE.match(line)
        if ol_match:
            flush_para()
            flush_quote()
            start_n = int(ol_match.group(2))
            list_items.append((_md_indent_cols(ol_match.group(1)), "ol", start_n, ol_match.group(3)))
            continue
        bq_match = _MD_BQ_RE.match(line)
        if bq_match:
            flush_para()
            flush_list()
            quote.append(bq_match.group(1))
            continue
        # Indented continuation line under the active list item (CommonMark list continuation).
        if list_items and line.startswith((" ", "\t")) and _md_indent_cols(line) > list_items[-1][0]:
            indent, kind, start, prev_text = list_items[-1]
            list_items[-1] = (indent, kind, start, prev_text + " " + line.strip())
            continue
        if not line.strip():
            flush_all()
            continue
        flush_list()
        flush_quote()
        para.append(line)
    flush_all()
    if fence is not None:
        emit_open_fence()
    return blocks


def _insert_html_at_body_end(doc: Any, html: str, *, lead_break: bool, exit_list: bool = False) -> bool:
    """Insert an HTML fragment at the document end. Returns False on failure."""
    text = doc.getText()
    cursor = _cursor_for_append(doc, lead_break=lead_break)
    # List HTML: do not pre-clear leftover NumberingRules (a 1-item
    # ``<ol start="N">`` then imports as plain Text body). Do not leave
    # leftover nested-ul NumberingLevel=1 either — that is the same style
    # as ChatGPT bullets, not outer ol start=N. Promote that case to level 0
    # and restart at N. Blockquotes still pre-clear.
    ol_start = _single_ol_start(html)
    if not exit_list:
        clear_direct_numbering(cursor)
    elif ol_start is not None:
        _promote_para_to_outer_ol(cursor, start=ol_start)
    # Weight: defer writer HTML import stack until markdown renders HTML.
    from plugin.writer.html_import import insert_html_fragment_at_cursor

    try:
        insert_html_fragment_at_cursor(cursor, html, model=doc, wrap=True)
        if ol_start is not None:
            target = _last_nonempty_para_cursor(text)
            if target is not None:
                _promote_para_to_outer_ol(target, start=ol_start)
        if exit_list:
            end = _cursor_at_end(text)
            # Only the empty trailing para. Clearing the last <li> would
            # un-number Ask for help when insertDocumentFromURL left no extra para.
            if _cursor_para_is_empty(end):
                clear_direct_numbering(end)
        _trim_trailing_empty_paragraph(doc)
        return True
    except Exception as exc:
        reraise_if_disposed(exc)
        log.exception("notebook import HTML insert failed; falling back to plain text")
        return False


def _append_markdown_cell(doc: Any, source: str, *, lead_break: bool, budget: _RemoteImageBudget, notebook_dir: str | None = None, ctx: Any | None = None, field_w: int | None = None) -> None:
    """Markdown cell: ATX headings, lists, bold/italic, ``[text](url)``, images.

    HTML ``<img>`` / ``<a>`` become markdown first so mixed cells still render
    headings and lists. Whole-cell StarWriter HTML is only for leftover HTML
    (tables, divs). Relative ``<img src>`` resolves against the ``.ipynb``
    directory via ``_embed_markdown_image``, not a temp-file HTML import.
    No ``Cell N: Markdown`` chrome.
    """
    display = prepare_display_text(source)
    if not display:
        return
    display = _html_img_and_a_to_markdown(display)
    if _looks_like_html(display):
        if not _insert_html_at_body_end(doc, display, lead_break=lead_break):
            _append_body_paragraph(doc, display, _STYLE_BODY, lead_break=False)
        return

    def _append_fallback_paragraphs(texts: list[str]) -> None:
        # _insert_html_at_body_end already ran _cursor_for_append with block_lead,
        # so the first fallback paragraph reuses that break instead of adding a blank one.
        for i, text in enumerate(texts):
            _append_body_paragraph(doc, text, _STYLE_BODY, lead_break=i > 0)

    def _embed_or_fallback(src: str, alt: str, lead: bool) -> None:
        if not _embed_markdown_image(doc, src, notebook_dir, ctx=ctx, budget=budget, field_w=field_w):
            fallback = alt or src
            _append_body_paragraph(doc, fallback, _STYLE_BODY, lead_break=lead)

    for i, (kind, payload) in enumerate(_iter_markdown_blocks(display)):
        block_lead = lead_break if i == 0 else True
        if kind in _MD_BLOCK_PARA_STYLE:
            # pre must stay Text Body. notebook_runner treats a preformatted style as
            # stdout, so clear_cell_output would delete the fence on re-run.
            _append_body_paragraph(doc, str(payload), _MD_BLOCK_PARA_STYLE[kind], lead_break=block_lead)
        elif kind in ("ul", "ol"):
            html = _list_block_to_html(payload)
            if not _insert_html_at_body_end(doc, html, lead_break=block_lead, exit_list=True):
                items: list[str] = []
                for item_idx, item in enumerate(payload):
                    _indent, item_kind, start, text = item
                    if start is None:
                        start = item_idx + 1
                    prefix = "• " if item_kind == "ul" else f"{start}. "
                    items.append(prefix + text)
                _append_fallback_paragraphs(items)
        elif kind == "blockquote":
            body = str(payload)
            # Separate multiple paragraphs within blockquotes if present (> \n >).
            b_paras = [p.strip() for p in re.split(r"\n\s*\n", body) if p.strip()]
            parts = b_paras if len(b_paras) > 1 else [body]
            inner = "".join("<p>" + _inline_markdown_to_html(p).replace("\n", "<br/>") + "</p>" for p in parts)
            html = f"<blockquote>{inner}</blockquote>"
            if not _insert_html_at_body_end(doc, html, lead_break=block_lead):
                _append_fallback_paragraphs(b_paras or [body])
        elif kind == "img":
            alt, src = payload
            _embed_or_fallback(src, alt, block_lead)
        else:
            def emit_text(piece: str, lead: bool) -> None:
                if _paragraph_needs_html(piece):
                    html = f"<p>{_inline_markdown_to_html(piece)}</p>"
                    if not _insert_html_at_body_end(doc, html, lead_break=lead):
                        _append_body_paragraph(doc, piece, _STYLE_BODY, lead_break=False)
                else:
                    _append_body_paragraph(doc, piece, _STYLE_BODY, lead_break=lead)

            p_str = str(payload)
            if _MD_IMAGE_RE.search(p_str):
                last_idx = 0
                lead = block_lead
                for match in _MD_IMAGE_RE.finditer(p_str):
                    text_piece = p_str[last_idx : match.start()]
                    if text_piece.strip():
                        emit_text(text_piece, lead)
                        lead = True
                    alt = match.group(1)
                    dest = match.group(2)
                    _embed_or_fallback(dest, alt, lead)
                    lead = True
                    last_idx = match.end()
                tail_piece = p_str[last_idx:]
                if tail_piece.strip():
                    emit_text(tail_piece, lead)
            else:
                emit_text(p_str, block_lead)


# ---------------------------------------------------------------------------
# Image Pipeline
# ---------------------------------------------------------------------------


def _png_pixel_size(raw: bytes) -> tuple[int, int] | None:
    if len(raw) < 24 or raw[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    w, h = struct.unpack(">II", raw[16:24])
    if w < 1 or h < 1:
        return None
    return w, h


def _jpeg_pixel_size(raw: bytes) -> tuple[int, int] | None:
    """Read SOF width/height so JPEG plots keep aspect ratio when capped."""
    if len(raw) < 4 or raw[:2] != b"\xff\xd8":
        return None
    i = 2
    n = len(raw)
    while i < n:
        if raw[i] != 0xFF:
            return None
        while i < n and raw[i] == 0xFF:
            i += 1
        if i >= n:
            return None
        marker = raw[i]
        # SOF0-SOF15 except non-frame markers DHT (0xC4), JPG (0xC8), DAC (0xCC).
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            if i + 8 > n:
                return None
            h, w = struct.unpack(">HH", raw[i + 4 : i + 8])
            return (w, h) if w >= 1 and h >= 1 else None
        if marker in (0xD9, 0xDA):
            return None
        if marker == 0x01 or 0xD0 <= marker <= 0xD7:
            i += 1
            continue
        if i + 3 > n:
            return None
        length = struct.unpack(">H", raw[i + 1 : i + 3])[0]
        if length < 2:
            return None
        i += 1 + length
    return None


def _svg_tag_px(svg_tag: str, attr: str) -> float | None:
    """Parse a numeric SVG attribute with optional ``px`` unit from a start tag."""
    m = re.search(
        rf"(?<![\w-]){attr}\s*=\s*(?:\"([^\"]*)\"|'([^']*)'|([^\s>\"'/]+))",
        svg_tag,
        flags=re.IGNORECASE,
    )
    if not m:
        return None
    raw_val = next(g for g in m.groups() if g is not None).strip()
    num = re.fullmatch(r"(\d+(?:\.\d*)?|\.\d+)\s*(?:px)?", raw_val, flags=re.IGNORECASE)
    return float(num.group(1)) if num else None


def _svg_pixel_size(raw: bytes) -> tuple[int, int] | None:
    """Read viewBox or root <svg> width/height so SVG badges keep aspect ratio."""
    text = raw.decode("utf-8", errors="ignore")[:4000]
    # Quoted attribute values may contain `>`, so the start tag is matched quote by quote.
    tag_match = re.search(r"""<svg\b(?:[^>"']|"[^"]*"|'[^']*')*>""", text, flags=re.IGNORECASE)
    if not tag_match:
        return None
    svg_tag = tag_match.group(0)
    vb = re.search(
        r"(?<![\w-])viewBox\s*=\s*[\"']?\s*[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:\s*,\s*|\s+)[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:\s*,\s*|\s+)(\d+(?:\.\d*)?|\.\d+)(?:\s*,\s*|\s+)(\d+(?:\.\d*)?|\.\d+)",
        svg_tag,
        flags=re.IGNORECASE,
    )
    if vb:
        vb_w, vb_h = float(vb.group(1)), float(vb.group(2))
        if vb_w >= 1 and vb_h >= 1:
            return int(vb_w), int(vb_h)
    w = _svg_tag_px(svg_tag, "width")
    h = _svg_tag_px(svg_tag, "height")
    if w is not None and h is not None and w >= 1 and h >= 1:
        return int(w), int(h)
    return None


def _webp_pixel_size(raw: bytes) -> tuple[int, int] | None:
    """Canvas size from a RIFF WebP (VP8X, else VP8L, else a VP8 keyframe).

    Container layout is the WebP RIFF spec: VP8X stores width-1 and height-1
    as 24-bit little-endian. Without VP8X, VP8L packs those minus-one sizes in
    14 bits, and a VP8 keyframe stores 14-bit width/height after ``9d 01 2a``.
    """
    if len(raw) < 16 or raw[:4] != b"RIFF" or raw[8:12] != b"WEBP":
        return None
    offset = 12
    vp8: int | None = None
    vp8l: int | None = None
    while offset + 8 <= len(raw) and offset < 512:
        tag = raw[offset : offset + 4]
        size = int.from_bytes(raw[offset + 4 : offset + 8], "little")
        payload = offset + 8
        if tag == b"VP8X" and payload + 10 <= len(raw):
            width = 1 + int.from_bytes(raw[payload + 4 : payload + 7], "little")
            height = 1 + int.from_bytes(raw[payload + 7 : payload + 10], "little")
            if width >= 1 and height >= 1:
                return width, height
        elif tag == b"VP8L" and vp8l is None:
            vp8l = payload
        elif tag == b"VP8 " and vp8 is None:
            vp8 = payload
        step = 8 + size + (size & 1)
        offset += step
    if vp8l is not None and vp8l + 5 <= len(raw) and raw[vp8l] == 0x2F:
        bits = int.from_bytes(raw[vp8l + 1 : vp8l + 5], "little")
        width = (bits & 0x3FFF) + 1
        height = ((bits >> 14) & 0x3FFF) + 1
        if width >= 1 and height >= 1:
            return width, height
    if vp8 is not None and vp8 + 10 <= len(raw) and (raw[vp8] & 1) == 0 and raw[vp8 + 3 : vp8 + 6] == b"\x9d\x01\x2a":
        width = int.from_bytes(raw[vp8 + 6 : vp8 + 8], "little") & 0x3FFF
        height = int.from_bytes(raw[vp8 + 8 : vp8 + 10], "little") & 0x3FFF
        if width >= 1 and height >= 1:
            return width, height
    return None


def _gif_pixel_size(raw: bytes) -> tuple[int, int] | None:
    """Logical screen size from a GIF87a/GIF89a header.

    Width and height are little-endian uint16 at offsets 6 and 8. Without
    them the insert path uses a fixed box and the aspect ratio is wrong.
    """
    if len(raw) < 10 or raw[:6] not in (b"GIF87a", b"GIF89a"):
        return None
    width = int.from_bytes(raw[6:8], "little")
    height = int.from_bytes(raw[8:10], "little")
    if width < 1 or height < 1:
        return None
    return width, height


def _image_mime_from_bytes(raw: bytes, path: str) -> str:
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if len(raw) >= 2 and raw[:2] == b"\xff\xd8":
        return "image/jpeg"
    # Sniff WebP/GIF magic bytes so GraphicProvider receives the real MIME type rather than image/png.
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    if len(raw) >= 6 and raw[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    lower = path.lower()
    head = raw.lstrip()[:256].lower()
    if lower.endswith(".svg") or b"<svg" in head:
        return "image/svg+xml"
    if lower.endswith((".jpg", ".jpeg")):
        return "image/jpeg"
    if lower.endswith(".webp"):
        return "image/webp"
    if lower.endswith(".gif"):
        return "image/gif"
    return "image/png"


_PIXEL_SIZERS = {
    "image/png": _png_pixel_size,
    "image/jpeg": _jpeg_pixel_size,
    "image/jpg": _jpeg_pixel_size,
    "image/webp": _webp_pixel_size,
    "image/gif": _gif_pixel_size,
    "image/svg+xml": _svg_pixel_size,
}


def _display_size_units(raw: bytes, mime: str, *, max_width_mm: float) -> tuple[int, int]:
    cap_mm = float(max_width_mm)
    sizer = _PIXEL_SIZERS.get(mime)
    px = sizer(raw) if sizer is not None else None
    if px is not None:
        px_w, px_h = px
        w_mm = px_w * 25.4 / 96
        h_mm = px_h * 25.4 / 96
        if w_mm > cap_mm:
            scale = cap_mm / w_mm
            w_mm = cap_mm
            h_mm = h_mm * scale
        return mm_to_units(w_mm, h_mm)
    return mm_to_units(cap_mm, _DEFAULT_IMAGE_HEIGHT_MM)


def _notebook_image_payload(data: dict[str, Any]) -> tuple[str, str] | None:
    """Return (mime, base64) for the first supported image bundle in a notebook output."""
    for mime in ("image/png", "image/jpeg", "image/jpg", "image/webp", "image/gif"):
        if mime in data:
            b64 = coerce_notebook_text(data[mime])
            if b64.strip():
                return mime, b64
    return None


def _decode_notebook_image(b64_data: str) -> bytes | None:
    if (len(b64_data) * 3) // 4 > _MAX_IMAGE_DECODE_BYTES:
        log.warning("notebook import skip image decode size=%d max=%d", len(b64_data), _MAX_IMAGE_DECODE_BYTES)
        return None
    try:
        return base64.b64decode(b64_data, validate=False)
    except Exception:
        log.debug("notebook image base64 decode failed", exc_info=True)
        return None


def _insert_image_in_flow(
    doc: Any,
    *,
    raw: bytes,
    mime: str,
    images_before: int,
    title: str,
    ctx: Any | None = None,
    text_cursor: Any | None = None,
    field_w: int | None = None,
) -> bool:
    """Embed notebook image output in document flow (TextGraphicObject).

    Import appends at body end. Live ▶ passes *text_cursor* under the cell so
    plots insert in place instead of at the document end.
    """
    suffix = _IMAGE_MIME_SUFFIX.get(mime, ".png")
    tmp_path = None
    t0 = time.monotonic()
    try:
        with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
            tmp.write(raw)
            tmp_path = tmp.name
        width_units = field_w if field_w is not None else text_area_width_units(doc)
        w_units, h_units = _display_size_units(raw, mime, max_width_mm=width_units / 100.0)
        w_mm = w_units / 100.0
        h_mm = h_units / 100.0
        text = doc.getText()
        if text_cursor is not None:
            cursor = text_cursor
        else:
            cursor = _cursor_at_end(text)
        t_add = time.monotonic()
        if ctx is not None:
            graphic = insert_image_at_locator(ctx, doc, tmp_path, width_mm=w_mm, height_mm=h_mm, title=title, description=mime, text_cursor=cursor)
            if graphic is None:
                raise RuntimeError("insert_image_at_locator returned None")
        else:
            image = insert_embedded_image(
                doc,
                tmp_path,
                width_units=w_units,
                height_units=h_units,
                title=title,
                description=mime,
            )
            text.insertTextContent(cursor, image, False)
            graphic = image
        # AS_CHARACTER already in-flow; pin wrap off so plots do not float beside text.
        _set_prop_map(graphic, {"TextWrap": 0, "SurroundContour": False}, "notebook image wrap property %s not applied")
        log_shape_add(step="image", text_chars=len(raw), shape_h=h_units, shapes_before=images_before, create_ms=mono_ms(t0), add_ms=mono_ms(t_add))
        return True
    except Exception as exc:
        reraise_if_disposed(exc)
        log.exception("Failed to insert notebook image in document flow")
        log_shape_add(step="image", shapes_before=images_before, create_ms=mono_ms(t0), add_ms=0, ok=False)
        return False
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def insert_run_image(doc: Any, payload: dict[str, Any], *, ctx: Any, images_before: int, text_cursor: Any | None = None) -> bool:
    raw = payload.get("data")
    if not isinstance(raw, (bytes, bytearray)):
        return False
    fmt = str(payload.get("format") or "png").lower()
    mime = {
        "svg": "image/svg+xml",
        "jpg": "image/jpeg",
        "jpeg": "image/jpeg",
        "webp": "image/webp",
        "gif": "image/gif",
    }.get(fmt, "image/png")
    return _insert_image_in_flow(doc, raw=bytes(raw), mime=mime, images_before=images_before, title=OUTPUT_IMAGE_TITLE, ctx=ctx, text_cursor=text_cursor)


def _split_markdown_image_src(raw: str) -> str:
    src = raw.strip()
    if not src:
        return ""
    if src.startswith("<"):
        end_idx = src.find(">")
        if end_idx != -1:
            return src[1:end_idx]
    if src[0] in "\"'":
        end_idx = src.find(src[0], 1)
        if end_idx != -1:
            return src[1:end_idx]
    token = src.split()[0].strip("\"'")
    if token.startswith("<") and token.endswith(">"):
        token = token[1:-1]
    return token


def _file_url_to_local_path(src: str) -> str:
    """Convert a file: URL to a local filesystem path with percent-decoding."""
    norm = normalize_file_url(src)
    try:
        return str(uno.fileUrlToSystemPath(norm))
    except Exception:
        log.debug("uno.fileUrlToSystemPath failed for %s", norm, exc_info=True)
        # Stdlib fallback. ty flags url2pathname as deprecated on Windows; this helper also keeps UNC hosts.
        return path_from_file_url(norm) or ""


def _fetch_remote_image(url: str, *, timeout: float) -> bytes | None:
    """Download a reachable http(s) image; None when not reachable or budget exceeded."""
    t0 = time.monotonic()
    sock_timeout = min(1.0, timeout)
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "WriterAgent-notebook-import"})
        chunks: list[bytes] = []
        total_bytes = 0
        with urllib.request.urlopen(req, timeout=sock_timeout) as resp:
            while True:
                if time.monotonic() - t0 > timeout:
                    return None
                chunk = resp.read(64 * 1024)
                if not chunk:
                    break
                chunks.append(chunk)
                total_bytes += len(chunk)
                if total_bytes > _MAX_IMAGE_DECODE_BYTES:
                    return None
            # http.client returns b"" on early EOF for bounded read(amt) instead of
            # raising IncompleteRead, leaving the unread byte count in resp.length.
            if resp.length:
                raise http.client.IncompleteRead(b"".join(chunks), resp.length)
        if not chunks:
            return None
        return b"".join(chunks)
    except Exception as exc:
        # Type name only: urllib quotes the URL, with its query and userinfo, in InvalidURL and ValueError text; the formatter masks the URL.
        log.debug("notebook markdown image URL not reachable: %s (%s)", url, type(exc).__name__)
        return None


def _read_image_capped(path: str) -> bytes | None:
    with open(path, "rb") as fh:
        raw = fh.read(_MAX_IMAGE_DECODE_BYTES + 1)
    if not raw or len(raw) > _MAX_IMAGE_DECODE_BYTES:
        return None
    return raw


def _resolve_markdown_image(src: str, notebook_dir: str | None, *, budget: _RemoteImageBudget) -> tuple[bytes, str] | None:
    """Return (raw, hint) when *src* is a reachable image; None on miss."""
    cleaned = _split_markdown_image_src(src)
    if not cleaned:
        return None
    if is_http_url(cleaned):
        timeout = budget.allow()
        if timeout is None:
            return None
        raw = _fetch_remote_image(cleaned, timeout=timeout)
        if raw is not None:
            return (raw, cleaned.split("?", 1)[0])
        return None
    if cleaned.lower().startswith("file:"):
        candidates = [_file_url_to_local_path(cleaned)]
    else:
        unquoted = unquote(cleaned)
        candidates = []
        if notebook_dir and not os.path.isabs(unquoted):
            candidates.append(os.path.normpath(os.path.join(notebook_dir, unquoted)))
        candidates.append(unquoted)
    for path in candidates:
        if os.path.isfile(path):
            raw = _read_image_capped(path)
            return (raw, path) if raw is not None else None
    return None


def _embed_markdown_image(doc: Any, src: str, notebook_dir: str | None, *, budget: _RemoteImageBudget, ctx: Any | None = None, field_w: int | None = None) -> bool:
    try:
        resolved = _resolve_markdown_image(src, notebook_dir, budget=budget)
    except Exception:
        log.debug("notebook markdown image embed failed src=%s", src, exc_info=True)
        return False
    if resolved is None:
        return False
    raw, hint = resolved
    mime = _image_mime_from_bytes(raw, hint)
    if _doc_body_nonempty(doc):
        _append_paragraph_break_at_end(doc)
    # Clear direct numbering inherited from a preceding list paragraph (same as _append_body_paragraph).
    clear_direct_numbering(_cursor_at_end(doc.getText()))
    # Markdown images are document content and must not carry OUTPUT_IMAGE_TITLE.
    return _insert_image_in_flow(doc, raw=raw, mime=mime, images_before=0, title=_MARKDOWN_IMAGE_TITLE, ctx=ctx, field_w=field_w)


# ---------------------------------------------------------------------------
# Output Text & Interleaving
# ---------------------------------------------------------------------------


def strip_ansi(text: str) -> str:
    return re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", text)


def collapse_cr(text: str) -> str:
    """Normalize CRLF to LF and collapse carriage-return overwrites within each line."""
    return "\n".join(line.rstrip("\r").split("\r")[-1] for line in text.split("\n"))


def _mime_plain(data: Any) -> str:
    if not isinstance(data, dict):
        return str(data) if data is not None else ""
    if "text/plain" in data:
        plain = data["text/plain"]
        return plain if isinstance(plain, str) else "".join(plain)
    if "text/markdown" in data:
        md = data["text/markdown"]
        return md if isinstance(md, str) else "".join(md)
    for key in sorted(data.keys()):
        if key.startswith("text/") and key not in ("text/html", "text/latex"):
            val = data[key]
            return val if isinstance(val, str) else "".join(val)
    return ""


def format_output_text(output: Any, execution_count: Any | None = None) -> str:
    """Turn one nbformat output object into plain text for the document body.

    Stream/print text has no ``Out [n]:`` prefix (Jupyter puts that only on
    ``execute_result`` / last-line values).
    """
    output_type = output.get("output_type", "")
    if output_type == "stream":
        text = coerce_notebook_text(output.get("text", ""))
        return collapse_cr(strip_ansi(text))
    if output_type == "error":
        tb = output.get("traceback", "")
        if isinstance(tb, list):
            tb = "\n".join(tb)
        tb_str = str(tb)
        if not tb_str.strip():
            ename = str(output.get("ename", "") or "").strip()
            evalue = str(output.get("evalue", "") or "").strip()
            parts = [p for p in (ename, evalue) if p]
            tb_str = ": ".join(parts)
        return collapse_cr(strip_ansi(tb_str))
    if output_type in ("execute_result", "display_data"):
        data = output.get("data", {})
        if isinstance(data, dict):
            if _notebook_image_payload(data) is not None:
                return ""
            plain = _mime_plain(data)
            if plain:
                plain_clean = collapse_cr(strip_ansi(plain))
                if output_type == "execute_result" and execution_count is not None:
                    return f"Out [{execution_count}]: {plain_clean}"
                return plain_clean
            mime_types = ", ".join(sorted(data.keys()))
            return f"[non-text output: {mime_types}]"
    return str(output)


def _output_image_payload(output: Any) -> tuple[str, str] | None:
    output_type = output.get("output_type", "")
    if output_type not in ("display_data", "execute_result"):
        return None
    data = output.get("data", {})
    if isinstance(data, dict):
        return _notebook_image_payload(data)
    return None


def _format_outputs_for_body(outputs: list[Any], cell_index: int, execution_count: Any | None = None) -> list[tuple[str, Any]]:
    """Interleave text and image outputs in notebook order.

    Walk each output once and flush consecutive text before an image so
    ``[display image, print(...)]`` keeps its notebook order. Caps at
    ``_MAX_OUTPUTS_PER_CELL``.

    Returns ``segments``. Each segment is
    ``("text", joined_str)`` or ``("image", (mime, b64))``.
    """
    out_list = outputs or []
    if len(out_list) > _MAX_OUTPUTS_PER_CELL:
        log.warning("notebook import cell=%d truncating outputs %d -> %d", cell_index, len(out_list), _MAX_OUTPUTS_PER_CELL)
        out_list = out_list[:_MAX_OUTPUTS_PER_CELL]
    segments: list[tuple[str, Any]] = []
    text_parts: list[str] = []

    def flush_text() -> None:
        if text_parts:
            segments.append(("text", "\n\n".join(text_parts)))
            text_parts.clear()

    for output in out_list:
        payload = _output_image_payload(output)
        if payload is not None:
            flush_text()
            segments.append(("image", payload))
        else:
            text = format_output_text(output, execution_count)
            if text.strip():
                text_parts.append(text)
    flush_text()
    return segments


# ---------------------------------------------------------------------------
# Main Import Entry Point
# ---------------------------------------------------------------------------


def import_ipynb_to_writer(doc: Any, path: str, ctx: Any | None = None) -> dict[str, Any]:
    """Read *path* (.ipynb): body text for markdown/raw/outputs; in-flow field for code."""
    run_t0 = time.monotonic()
    log.info("notebook import start path=%s", path)

    nb = read_ipynb(path)

    _apply_no_spellcheck_for_import(doc)

    stats = {
        "cells": 0,
        "markdown": 0,
        "code": 0,
        "shapes": 0,
        "images": 0,
    }

    notebook_in = _ensure_notebook_import_styles(doc)
    # Re-import replaces the whole registry (merge UX is Phase 3).
    registry_state = NotebookDocState(source_path=path)
    budget = _RemoteImageBudget()
    # Hidden-document import would need a second Writer, a content copy, and a form controller
    # that often does not exist until the doc is shown; locking XModel controllers on the live
    # doc gives the same effect (no scroll-to-end, no per-cell LayoutIdle).
    with ControllerLock(doc):
        _import_cells(
            doc,
            nb,
            stats,
            ctx=ctx,
            notebook_in=notebook_in,
            registry_state=registry_state,
            notebook_dir=os.path.dirname(os.path.abspath(path)) if path else None,
            budget=budget,
        )
        _scroll_view_to_start(doc)
    if registry_state.code_cells:
        save_registry(doc, registry_state)
        save_notebook_source_path(doc, path)
        notebook_controls.ensure_form_design_mode_off(doc)
        # Do not processEventsToIdle here: LayoutIdle livelocks on large
        # in-flow form documents. Wire ▶ without waiting for full layout;
        # XContainerListener catches views as they appear.
        if ctx is not None:
            notebook_controls.wire_all_notebook_run_buttons(ctx, doc)

    total_ms = mono_ms(run_t0)
    log.info("notebook import complete stats=%s total_ms=%d controls=%d avg_cell_ms=%d", stats, total_ms, stats["shapes"], total_ms // max(1, stats["cells"]))
    return stats


def _import_cells(
    doc: Any,
    nb: Any,
    stats: dict[str, int],
    ctx: Any | None = None,
    *,
    registry_state: NotebookDocState,
    budget: _RemoteImageBudget,
    notebook_in: str | None = None,
    notebook_dir: str | None = None,
) -> None:
    output_style = output_para_style(doc)
    page_style_obj = page_style(doc)
    field_w = text_width_from_style(page_style_obj)
    cap = cap_from_style(page_style_obj)
    first_cell = True
    for idx, cell in enumerate(nb.cells):
        stats["cells"] += 1
        cell_type = getattr(cell, "cell_type", "raw")
        source = coerce_notebook_text(getattr(cell, "source", "") or "")
        outputs = list(getattr(cell, "outputs", []) or []) if cell_type == "code" else []
        ec = getattr(cell, "execution_count", None) if cell_type == "code" else None

        log.debug("notebook import cell start index=%d type=%s source_chars=%d output_count=%d controls=%d", idx, cell_type, len(source), len(outputs), stats["shapes"])

        lead = not first_cell
        first_cell = False

        try:
            if cell_type == "markdown":
                stats["markdown"] += 1
                _append_markdown_cell(doc, source, lead_break=lead, notebook_dir=notebook_dir, ctx=ctx, budget=budget, field_w=field_w)
            elif cell_type == "code":
                # Previous markdown (Heading 2 keep-with-next, HTML lists) must not
                # glue onto this cell's unsplittable field.
                _unglue_last_paragraph(doc)
                title = format_in_prompt(ec)
                _append_body_paragraph(doc, title, notebook_in, lead_break=lead)
                # Pin keep-with-next (ParaKeepTogether) off on the gutter
                # paragraph too so In+field is not one unsplittable brick.
                _unglue_last_paragraph(doc)
                field_name = f"nb_cell_{idx}_code"
                entry = new_code_cell_entry(idx, ec, field_name)
                # ▶ on the In [n]: row so it is not AS_CHARACTER-stacked under the
                # tall field. update_in_prompt rewrites leading Text only (stops at Frame).
                insert_run_button_in_flow(doc, cell_id=entry.cell_id, controls_before=stats["shapes"])
                stats["shapes"] += 1
                _append_paragraph_break_at_end(doc)
                _style_control_paragraph(doc)
                stats["code"] += 1
                insert_code_input_in_flow(doc, name=field_name, source=source, controls_before=stats["shapes"], field_w=field_w, cap=cap)
                stats["shapes"] += 1
                # Invisible output bookmark at the end of the field paragraph — not a
                # visible "Output" heading. A bookmark inside "Output" leaked as "/" .
                bm_name = entry.output_start_bookmark
                if not insert_output_start_bookmark(doc, bm_name):
                    # A saved name with no bookmark would make later runs look for
                    # an anchor that does not exist and append output in the wrong
                    # place. Drop the claim; the runner then uses the code-field
                    # paragraph instead.
                    log.warning("notebook import: output bookmark %r was not inserted for cell %d", bm_name, idx)
                    entry.output_start_bookmark = ""
                registry_state.code_cells.append(entry)
                # Interleave in notebook order so [display image, print(...)] keeps image-then-print order.
                segments = _format_outputs_for_body(outputs, idx, execution_count=ec)
                for kind, payload in segments:
                    if kind == "text":
                        display = prepare_display_text(payload)
                        if display:
                            _append_body_paragraph(doc, display, output_style, lead_break=True)
                    else:
                        _append_paragraph_break_at_end(doc)
                        # PARAGRAPH_BREAK at the end of an output paragraph
                        # applies FollowStyle (Text Body). Restyle so the image
                        # paragraph stays output: text typed beside the picture
                        # in Text Body would make the paragraph a cell boundary
                        # and leave the old picture in place.
                        if output_style:
                            cursor = _cursor_at_end(doc.getText())
                            best_effort(
                                lambda: cursor.setPropertyValue("ParaStyleName", output_style),
                                "notebook import could not style output image paragraph",
                            )
                        mime, b64 = payload
                        raw = _decode_notebook_image(b64)
                        if raw and _insert_image_in_flow(doc, raw=raw, mime=mime, images_before=stats["images"], title=OUTPUT_IMAGE_TITLE, ctx=ctx, field_w=field_w):
                            stats["images"] += 1
                        else:
                            # Decode or insert failed. Style the placeholder as
                            # output so clear_cell_output removes it on the next
                            # rerun (Text Body would stop clearing as a cell
                            # boundary). Markdown images already fall back to alt text.
                            log.warning("notebook import cell=%d image not inserted mime=%s", idx, mime)
                            _append_body_paragraph(doc, IMAGE_OMITTED_TEXT, output_style, lead_break=False)
            else:
                display = prepare_display_text(source)
                if display:
                    _append_body_paragraph(doc, display, _STYLE_BODY, lead_break=lead)
        except Exception as exc:
            # Per-cell failures log and continue; disposal still aborts via filter().
            reraise_if_disposed(exc)
            log.exception("notebook import cell %d failed; importing the remaining cells", idx)
            _append_body_paragraph(
                doc,
                "[Notebook cell %d could not be imported]" % idx,
                _STYLE_BODY,
                lead_break=True,
            )
