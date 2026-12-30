# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Export Docling / Paddle vision OCR results to HTML for LO import."""

from __future__ import annotations

import functools
import html as html_module
import logging
import os
import re
import sys
from typing import Any

log = logging.getLogger(__name__)

_HEADING_TYPES: frozenset[str] = frozenset({"title", "section_header", "heading", "h1", "h2"})

# Docling inlines h2-h6 with color/margins only; StarWriter needs explicit size/weight.
_LO_HEADING_INLINE: dict[str, str] = {
    "h1": "font-size: 18pt; font-weight: bold;",
    "h2": "font-size: 14pt; font-weight: bold;",
    "h3": "font-size: 12pt; font-weight: bold;",
    "h4": "font-size: 11pt; font-weight: bold;",
    "h5": "font-size: 10pt; font-weight: bold;",
    "h6": "font-size: 10pt; font-weight: bold; font-style: italic;",
}
_HEADING_TAG_RE = re.compile(r"<(h[1-6])(\s[^>]*)?>", re.IGNORECASE)
_PLAIN_P_TAG_RE = re.compile(r"<p(?![^>]*\bstyle\s*=)(\s[^>]*)?>", re.IGNORECASE)

_LO_BODY_PARAGRAPH_INLINE = "font-family: Arial, sans-serif; line-height: 1.6;"

# Minimal stylesheet for vision-built fragments before css-inline hoists rules.
# Cell borders use HTML + inline CSS so StarWriter draws grids even when a
# <style> block is dropped. Header fill matches the post-inline th augment.
_HTML_FRAGMENT_STYLE = """<style>
body { font-family: Arial, sans-serif; line-height: 1.6; }
h2 { font-size: 1.25em; font-weight: bold; margin: 0.75em 0 0.35em; }
p { margin: 0.35em 0; }
table { border-collapse: collapse; margin: 0.5em 0; width: 100%; border: 1px solid #ccc; }
th, td { border: 1px solid #ccc; padding: 6px 8px; text-align: left; }
th { background-color: #f0f0f0; font-weight: bold; }
</style>"""

# StarWriter often ignores stylesheet table rules; HTML border="1" plus these
# inline decls make gridlines and header chrome survive css-inline + import.
_LO_TABLE_INLINE = "border-collapse: collapse; border: 1px solid #ccc;"
_LO_CELL_BORDER_INLINE = "border: 1px solid #ccc;"
_LO_TH_INLINE = "background-color: #f0f0f0; font-weight: bold;"

_TABLE_OPEN_RE = re.compile(r"<table(\s[^>]*)?>", re.IGNORECASE)
_TD_TH_OPEN_RE = re.compile(r"<(td|th)(\s[^>]*)?>", re.IGNORECASE)
_TABLE_BLOCK_RE = re.compile(r"(<table\b[^>]*>)(.*?)(</table>)", re.IGNORECASE | re.DOTALL)
_TR_BLOCK_RE = re.compile(r"<tr\b[^>]*>.*?</tr>", re.IGNORECASE | re.DOTALL)
_MATH_BLOCK_RE = re.compile(r"<math\b[^>]*>.*?</math>", re.IGNORECASE | re.DOTALL)
_TABLE_PREFIX_RE = re.compile(
    r"^(?:\s*(?:<caption>.*?</caption>|<colgroup>.*?</colgroup>|<col\b[^>]*\/?>))+",
    re.IGNORECASE | re.DOTALL,
)
_STYLE_ATTR_RE = re.compile(r"""(?i)\bstyle\s*=\s*(['"])(.*?)\1""")


def _style_has_border_none(attrs: str) -> bool:
    """True for layout-only tables (two-column bbox HTML uses border:none)."""
    match = _STYLE_ATTR_RE.search(attrs)
    return bool(match and re.search(r"(?:^|;)\s*border\s*:\s*none\b", match.group(2), re.IGNORECASE))


def _merge_style_decls(tag: str, attrs: str, extra: str) -> str:
    """Merge extra CSS declarations into a tag's existing style attribute (or add one)."""
    match = _STYLE_ATTR_RE.search(attrs)
    existing_style = match.group(2) if match else ""
    existing_props = {
        part.split(":", 1)[0].strip().lower()
        for part in existing_style.split(";")
        if ":" in part
    }
    to_add = [
        part.strip()
        for part in extra.split(";")
        if ":" in part and part.split(":", 1)[0].strip().lower() not in existing_props
    ]
    if not to_add:
        return f"<{tag}{attrs}>"

    extra_str = "; ".join(to_add) + ";"
    if match:
        quote = match.group(1)
        merged = f"{existing_style.rstrip('; ')}; {extra_str}" if existing_style.strip() else extra_str
        start, end = match.span()
        new_attrs = f"{attrs[:start]}style={quote}{merged}{quote}{attrs[end:]}"
        return f"<{tag}{new_attrs}>"
    return f'<{tag} style="{extra_str}"{attrs}>'


def augment_lo_heading_styles(html: str) -> str:
    """Merge bold/font-size into heading tags — Docling CSS leaves h2 looking like body text."""

    def _repl(match: re.Match[str]) -> str:
        tag = match.group(1).lower()
        attrs = match.group(2) or ""
        return _merge_style_decls(tag, attrs, _LO_HEADING_INLINE[tag])

    return _HEADING_TAG_RE.sub(_repl, html)


def augment_lo_body_paragraph_styles(html: str) -> str:
    """Add Arial/line-height on bare <p> tags — Docling body lines have no inline styles."""

    def _repl(match: re.Match[str]) -> str:
        attrs = match.group(1) or ""
        return f'<p style="{_LO_BODY_PARAGRAPH_INLINE}"{attrs}>'

    return _PLAIN_P_TAG_RE.sub(_repl, html)


def _extension_root() -> str:
    """Return the extension root directory containing vendor/ and plugin/lib/."""
    return os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))


@functools.cache
def _import_latex2mathml_convert() -> Any | None:
    """latex2mathml is vendored; Docling also depends on it. Missing → leave TeX as-is."""
    try:
        from latex2mathml.converter import convert as latex_to_mathml

        return latex_to_mathml
    except ImportError:
        pass

    root = _extension_root()
    added: list[str] = []
    for extra in (os.path.join(root, "vendor"), os.path.join(root, "plugin", "lib")):
        if os.path.isdir(os.path.join(extra, "latex2mathml")) and extra not in sys.path:
            sys.path.insert(0, extra)
            added.append(extra)
    try:
        from latex2mathml.converter import convert as latex_to_mathml

        return latex_to_mathml
    except ImportError:
        return None
    finally:
        for extra in added:
            if extra in sys.path:
                sys.path.remove(extra)


def _latex_to_math_element(inner: str, *, display_block: bool) -> str | None:
    trimmed = inner.strip()
    if not trimmed:
        return None
    convert_fn = _import_latex2mathml_convert()
    if convert_fn is None:
        return None
    try:
        mathml = convert_fn(trimmed, display="block" if display_block else "inline")
    except Exception as exc:
        log.debug("latex2mathml convert failed: %s", exc, exc_info=True)
        return None
    text = mathml.strip() if isinstance(mathml, str) else ""
    if not text.lower().startswith("<math"):
        return None
    return text


def _looks_like_currency_dollar(s: str, idx: int) -> bool:
    """Skip ``$ 35,934`` / ``$9.00`` so financial tables are not treated as TeX."""
    j = idx + 1
    n = len(s)
    while j < n and s[j] in " \t":
        j += 1
    return j < n and s[j].isdigit()


def _convert_tex_in_text(text: str) -> str:
    """Scan and convert TeX math within a single text run."""
    if not ("$" in text or r"\(" in text or r"\[" in text):
        return text
    # $$ / \[ / \( share one scan. Single $...$ stays separate.
    delims = (("$$", "$$", True), ("\\[", "\\]", True), ("\\(", "\\)", False))
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        for opener, closer, display_block in delims:
            if not text.startswith(opener, i):
                continue
            close_at = text.find(closer, i + len(opener))
            if close_at != -1:
                inner = text[i + len(opener) : close_at]
                mathml = _latex_to_math_element(
                    html_module.unescape(inner), display_block=display_block
                )
                if mathml is not None:
                    out.append(mathml)
                    i = close_at + len(closer)
                    break
            # A failed $$ emits both dollars so the second cannot pair as $...$.
            out.append(opener)
            i += len(opener)
            break
        else:
            ch = text[i]
            if ch == "$" and not _looks_like_currency_dollar(text, i):
                close_at = text.find("$", i + 1)
                if close_at != -1 and close_at > i + 1:
                    inner = text[i + 1 : close_at]
                    unescaped = html_module.unescape(inner)
                    if (
                        unescaped
                        and not unescaped[0].isspace()
                        and not unescaped[-1].isspace()
                        and ("\\" in unescaped or "^" in unescaped or re.search(r"_[{\\A-Za-z]", unescaped))
                    ):
                        # Keep shell paths like PATH=$HOME_DIR/bin:$PATH as text.
                        # The check is ASCII because shell variable names are ASCII,
                        # and the dollar is escaped so Writer's import scan leaves it alone.
                        if re.match(r"[A-Za-z0-9_{]", text[close_at + 1 :]):
                            out.append("&#36;")
                            i += 1
                            continue
                        mathml = _latex_to_math_element(unescaped, display_block=False)
                        if mathml is not None:
                            out.append(mathml)
                            i = close_at + 1
                            continue
            out.append(ch)
            i += 1
    return "".join(out)


def _replace_tex_outside_tags(s: str) -> str:
    """Turn ``$$…$$`` / ``\\[…\\]`` / ``\\(…\\)`` (and conservative ``$…$``) into ``<math>``."""
    # Match delimiters inside text runs only. Matching across tags swallows
    # markup, and TeX entities must be unescaped before MathML conversion.
    # Skip runs inside <code> and <pre>.
    tokens = re.split(r"(<[^>]*>)", s)
    out: list[str] = []
    in_code = 0
    for token in tokens:
        if not token:
            continue
        if token.startswith("<") and token.endswith(">"):
            out.append(token)
            tag_match = re.match(r"^<\s*(/)?\s*(code|pre)\b", token, re.IGNORECASE)
            if tag_match and not token.endswith("/>"):
                if tag_match.group(1):
                    in_code = max(0, in_code - 1)
                else:
                    in_code += 1
            continue

        if in_code > 0:
            out.append(token)
        else:
            out.append(_convert_tex_in_text(token))

    return "".join(out)


def convert_latex_delimiters_to_mathml(html: str) -> str:
    """Replace leftover Docling TeX delimiters with MathML for native LO Math objects.

    Docling's HTML serializer already sets ``formula_to_mathml=True``, but formula
    items that fail conversion (or TeX that landed in a ``<p>``) still use
    ``$$…$$``. Host ``insert_html_at_cursor`` maps ``<math display="block">`` to
    editable LibreOffice Math embeds. Leave original text if latex2mathml is
    missing or a fragment does not convert.
    """
    if not ("$" in html or r"\(" in html or r"\[" in html):
        return html
    if _import_latex2mathml_convert() is None:
        return html
    parts: list[str] = []
    pos = 0
    for math_match in _MATH_BLOCK_RE.finditer(html):
        parts.append(_replace_tex_outside_tags(html[pos : math_match.start()]))
        parts.append(math_match.group(0))
        pos = math_match.end()
    parts.append(_replace_tex_outside_tags(html[pos:]))
    return "".join(parts)


def _promote_first_header_row(inner: str) -> str:
    """Move the first ``<th>`` row into ``<thead>`` so Writer can repeat header rows.

    Keep leading ``<caption>`` / ``<colgroup>`` / ``<col>``. Rewrite only when the
    rows sit in a single optional ``<tbody>``; an existing ``<thead>``, a
    ``<tfoot>``, or another ``<tbody>`` is left unchanged so bodies are not nested.
    """
    if re.search(r"<thead\b", inner, flags=re.IGNORECASE):
        return inner
    tr_match = _TR_BLOCK_RE.search(inner)
    if tr_match is None or not re.search(r"<th\b", tr_match.group(0), flags=re.IGNORECASE):
        return inner
    first = re.sub(r"(</?)td\b", r"\1th", tr_match.group(0), flags=re.IGNORECASE)
    prefix_match = _TABLE_PREFIX_RE.match(inner[: tr_match.start()])
    prefix_end = prefix_match.end() if prefix_match else 0
    before_rest = inner[prefix_end : tr_match.start()].strip()
    opened = bool(re.match(r"(?is)^<tbody\b[^>]*>$", before_rest))
    if before_rest and not opened:
        return inner
    after = inner[tr_match.end() :].strip()
    closed = bool(re.search(r"(?is)</tbody\s*>$", after))
    if opened != closed:
        return inner
    body = re.sub(r"(?is)</tbody\s*>$", "", after).strip() if closed else after
    if re.search(r"(?is)<(?:tbody|tfoot|thead)\b", body):
        return inner
    prefix = prefix_match.group(0) if prefix_match else ""
    thead = f"<thead>{first}</thead>"
    return f"{prefix}{thead}<tbody>{body}</tbody>" if body else f"{prefix}{thead}"


def promote_table_header_rows(html: str) -> str:
    """Wrap the first header row of each data table in ``<thead>`` (skip layout tables)."""

    def _repl(match: re.Match[str]) -> str:
        open_tag, inner, close_tag = match.group(1), match.group(2), match.group(3)
        if _style_has_border_none(open_tag):
            return match.group(0)
        return f"{open_tag}{_promote_first_header_row(inner)}{close_tag}"

    return _TABLE_BLOCK_RE.sub(_repl, html)


def augment_lo_table_styles(html: str) -> str:
    """Force visible gridlines and distinct ``<th>`` chrome for StarWriter import."""

    def _table_repl(match: re.Match[str]) -> str:
        attrs = match.group(1) or ""
        if _style_has_border_none(attrs):
            return match.group(0)
        attrs = re.sub(
            r"""\bborder\s*=\s*(['"]?)0\1""",
            'border="1"',
            attrs,
            count=1,
            flags=re.IGNORECASE,
        )
        if not re.search(r"\bborder\s*=", attrs, flags=re.IGNORECASE):
            attrs = f' border="1"{attrs}'
        return _merge_style_decls("table", attrs, _LO_TABLE_INLINE)

    def _cell_repl(match: re.Match[str]) -> str:
        tag = match.group(1).lower()
        attrs = match.group(2) or ""
        if _style_has_border_none(attrs):
            return match.group(0)
        extra = _LO_CELL_BORDER_INLINE
        if tag == "th":
            extra = f"{extra} {_LO_TH_INLINE}"
        return _merge_style_decls(tag, attrs, extra)

    with_tables = _TABLE_OPEN_RE.sub(_table_repl, html)
    return _TD_TH_OPEN_RE.sub(_cell_repl, with_tables)


def prepare_html_for_lo_import(html: str) -> str:
    """Inline CSS so LibreOffice HTML (StarWriter) import keeps typography."""
    try:
        import css_inline
    except ImportError as exc:
        raise ImportError(
            f"No module named 'css_inline' in {sys.executable}. "
            f"Install in your Settings → Python venv: {sys.executable} -m pip install css-inline"
        ) from exc

    if not html.strip():
        return html
    inlined = css_inline.inline(html.strip())
    with_headings = augment_lo_heading_styles(inlined)
    with_body = augment_lo_body_paragraph_styles(with_headings)
    with_math = convert_latex_delimiters_to_mathml(with_body)
    with_thead = promote_table_header_rows(with_math)
    return augment_lo_table_styles(with_thead)


def finalize_fragment(parts: list[str]) -> str:
    body = "\n".join(part for part in parts if part)
    if not body.strip():
        return ""
    wrapped = (
        "<!DOCTYPE html><html><head><meta charset=\"UTF-8\">"
        f"{_HTML_FRAGMENT_STYLE}</head><body>{body}</body></html>"
    )
    return prepare_html_for_lo_import(wrapped)


def blocks_from_vision_result(result: dict[str, Any]) -> list[dict[str, Any]]:
    blocks = result.get("blocks")
    if isinstance(blocks, list) and blocks:
        return [block for block in blocks if isinstance(block, dict)]
    regions = result.get("regions")
    if not isinstance(regions, list):
        return []
    out: list[dict[str, Any]] = []
    for region in regions:
        if not isinstance(region, dict):
            continue
        text = str(region.get("text") or "").strip()
        if not text:
            continue
        out.append({"type": "text", "text": text, "box": region.get("box") or [0, 0, 0, 0]})
    return out


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        return int(val)
    except (ValueError, TypeError):
        return default


def _html_table_from_columns_rows(
    columns: list[Any] | None,
    rows: list[list[Any]] | None,
    spans: list[dict[str, Any]] | None = None,
) -> str:
    col_list = list(columns) if columns else []
    row_lists = [list(row) for row in (rows or []) if isinstance(row, list)]
    if not col_list and not row_lists:
        return ""
    grid = [col_list] if col_list else []
    grid.extend(row_lists)

    num_rows = len(grid)
    num_cols = max(len(r) for r in grid)
    if num_cols == 0:
        return ""

    # Pad ragged rows to the computed grid width so short rows do not shift
    # cells under the wrong header columns when emitted.
    for row in grid:
        if len(row) < num_cols:
            row.extend([""] * (num_cols - len(row)))

    # Parse rowspan/colspan with a safe int and clamp to the grid. Raw values
    # raise TypeError/ValueError, and an unbounded span loops the grid.
    covered: set[tuple[int, int]] = set()
    span_at: dict[tuple[int, int], tuple[int, int]] = {}
    for span in spans if isinstance(spans, list) else ():
        if not isinstance(span, dict):
            continue
        origin_row = _safe_int(span.get("row"), 0)
        origin_col = _safe_int(span.get("col"), 0)
        if origin_row < 0 or origin_row >= num_rows or origin_col < 0 or origin_col >= num_cols:
            continue
        raw_rowspan = _safe_int(span.get("rowspan"), 1)
        raw_colspan = _safe_int(span.get("colspan"), 1)
        rowspan = max(1, min(raw_rowspan, num_rows - origin_row))
        colspan = max(1, min(raw_colspan, num_cols - origin_col))
        if (origin_row, origin_col) in covered:
            continue
        if rowspan > 1 or colspan > 1:
            span_at[(origin_row, origin_col)] = (rowspan, colspan)
            for rr in range(origin_row, origin_row + rowspan):
                for cc in range(origin_col, origin_col + colspan):
                    if (rr, cc) != (origin_row, origin_col):
                        covered.add((rr, cc))

    lines = ['<table border="1">']
    header_is_th = bool(col_list)
    body_opened = False
    for r_idx, row in enumerate(grid):
        tag = "th" if r_idx == 0 and header_is_th else "td"
        if r_idx == 0 and header_is_th:
            lines.append("<thead>")
        elif not body_opened:
            lines.append("<tbody>")
            body_opened = True
        lines.append("<tr>")
        for c_idx, cell in enumerate(row):
            if (r_idx, c_idx) in covered:
                continue
            rowspan, colspan = span_at.get((r_idx, c_idx), (1, 1))
            attrs = ""
            if rowspan > 1:
                attrs += f' rowspan="{rowspan}"'
            if colspan > 1:
                attrs += f' colspan="{colspan}"'
            lines.append(f"<{tag}{attrs}>{html_module.escape(str(cell))}</{tag}>")
        lines.append("</tr>")
        if r_idx == 0 and header_is_th:
            lines.append("</thead>")
    if body_opened:
        lines.append("</tbody>")
    lines.append("</table>")
    return "".join(lines)


def block_to_html(block: dict[str, Any]) -> str:
    """Render one OCR block dict as a heading or paragraph HTML fragment."""
    block_type = str(block.get("type") or "text").strip().lower()
    text = html_module.escape(str(block.get("text") or "").strip())
    if not text:
        return ""
    if block_type in _HEADING_TYPES:
        return f"<h2>{text}</h2>"
    return f"<p>{text}</p>"


def tables_to_html(tables: list[dict[str, Any]] | None) -> list[str]:
    """Convert parsed tables into HTML table elements.

    Appends a truncation note paragraph to mark rows dropped by MAX_TABLE_ROWS.
    """
    if not isinstance(tables, list):
        return []
    out: list[str] = []
    for table in tables:
        if not isinstance(table, dict):
            continue
        table_html = _html_table_from_columns_rows(
            table.get("columns"),
            table.get("rows"),
            table.get("spans"),
        )
        if table_html:
            if table.get("truncated"):
                total = table.get("total_rows")
                note = (
                    f"(showing first rows; {html_module.escape(str(total))} total)"
                    if total is not None
                    else "(truncated)"
                )
                table_html = f"{table_html}<p>{note}</p>"
            out.append(table_html)
    return out
