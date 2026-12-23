# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Export LibreOffice Math objects to MathML and LaTeX.

Inverse of ``math_mml_convert`` (TeX/MathML → StarMath). Canonical in-document
form stays StarMath; TeX is a serialization for chat and tools.

LibreOffice MathML filter name: ``MathML XML (Math)`` (Help: MathML 2.0 / .mml).
"""

from __future__ import annotations

import logging
import os
import re
import tempfile
from dataclasses import dataclass, replace
from html import escape as _html_escape, unescape as _html_unescape
from typing import Any, Iterable, Iterator, Literal

from plugin.doc.text_helpers import (
    DeletionState,
    TrackedDeletions,
    iter_elements,
    iter_xtext_paragraphs,
    visible_portions,
)
from plugin.framework.errors import best_effort, reraise_if_disposed, uno_read
from plugin.framework.scratch_writer import close_scratch_document, load_scratch_document
from plugin.framework.uno_context import (
    create_property_value,
    get_desktop,
    uno_same,
)
from plugin.framework.url_utils import path_to_file_url
from plugin.writer.math.math_mml_convert import (
    MATH_CLSID,
    MATH_ROOT_RE,
    PARA_CENTER,
    exception_message,
    math_root,
)
from plugin.writer.xhtml_style_postprocess import build_xhtml_id_map

log = logging.getLogger("writeragent.writer")

# API FilterName for File > Save As > MathML 2.0 (.mml). See LO Help convertfilters.
MATHML_EXPORT_FILTER = "MathML XML (Math)"
_MATH_FACTORY_URL = "private:factory/smath"

OBJECT_REPLACEMENT = "\ufffc"
_MATH_CLSID_NORM = MATH_CLSID.lower()

# XHTML export of a Math frame keeps only draw:name as id
# (filter/source/xslt/odf2xhtml/export/xhtml/body.xsl;
# filter/source/xslt/odf2xhtml/export/common/body.xsl @draw:name | @text:id | @xml:id).
_WRAPPER_ID_RE = re.compile(r'<(?:span|div)\b[^>]*\bid="([^"]+)"[^>]*>', re.IGNORECASE)
# filter/source/xslt/odf2xhtml/export/xhtml/body.xsl:1074-1076 emits a comment flanked by
# newlines before an inline draw:frame span; StarWriter import turns those newlines into a space.
_MATH_FRAME_COMMENT_RE = re.compile(r"\n?<!--Next 'span' is a draw:frame\. -->\n?$")


@dataclass(frozen=True)
class MathExportResult:
    ok: bool
    latex: str | None
    error_message: str | None


@dataclass(frozen=True)
class WriterMathHit:
    """One Writer formula object in document order."""

    starmath: str
    display_block: bool
    embed_name: str | None = None


def convert_mathml_to_latex(mathml_fragment: str) -> MathExportResult:
    """Presentation MathML string → LaTeX via vendored ``mathml-to-latex``. No UNO."""
    if not mathml_fragment:
        return MathExportResult(False, None, "empty_mathml")
    root = math_root(mathml_fragment)
    if not root:
        return MathExportResult(False, None, "not_math_root")
    # mathml-to-latex is a vendor package copied into plugin/lib at build time; a missing
    # copy is reported as mathml_to_latex_import instead of failing this module's import.
    try:
        from mathml_to_latex import MathMLToLaTeX
    except ImportError as exc:
        return MathExportResult(False, None, f"mathml_to_latex_import:{exc}")
    try:
        latex = MathMLToLaTeX.convert(root)
    except Exception as exc:
        log.debug("mathml-to-latex convert failed: %s", exc, exc_info=True)
        return MathExportResult(False, None, exception_message(exc))
    if not isinstance(latex, str) or not latex.strip():
        return MathExportResult(False, None, "mathml_to_latex_empty_output")
    return MathExportResult(True, latex.strip(), None)


class MathExportBatch:
    """Reuses one hidden Math document across formulas in a single export run."""

    def __init__(self, ctx: Any) -> None:
        self.ctx: Any = ctx
        self._doc: Any = None
        self._temp_path: str | None = None
        self._cache: dict[str, MathExportResult] = {}

    def __enter__(self) -> MathExportBatch:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: Any,
    ) -> Literal[False]:
        self.close()
        return False

    def _ensure_doc(self) -> Any:
        if self._doc is None:
            desktop = get_desktop(self.ctx)
            if desktop is None:
                return None
            self._doc = load_scratch_document(desktop, _MATH_FACTORY_URL)
            if self._doc is not None:
                fd, path = tempfile.mkstemp(suffix=".mml", prefix="writeragent-math-export-", text=False)
                os.close(fd)
                self._temp_path = path
        return self._doc

    def convert_starmath_to_latex(self, starmath: str) -> MathExportResult:
        key = starmath.strip()
        cached = self._cache.get(key)
        if cached is None:
            cached = self._convert_uncached(key)
            self._cache[key] = cached
        return cached

    def _convert_uncached(self, starmath: str) -> MathExportResult:
        if not starmath:
            return MathExportResult(False, None, "empty_starmath")
        doc = self._ensure_doc()
        if doc is None or not self._temp_path:
            return MathExportResult(False, None, "smath_factory_returned_none")
        try:
            # Formula is a plain property on the Math model (starmath/source/unomodel.cxx
            # SmModel::_setPropertyValues HANDLE_FORMULA).
            doc.setPropertyValue("Formula", starmath)
            props = (
                create_property_value("FilterName", MATHML_EXPORT_FILTER),
                create_property_value("Overwrite", True),
            )
            doc.storeToURL(path_to_file_url(self._temp_path), props)
            with open(self._temp_path, "r", encoding="utf-8", errors="replace") as f:
                raw = f.read()
            mml = math_root(raw)
            if not mml:
                return MathExportResult(False, None, "empty_mathml_export")
            return convert_mathml_to_latex(mml)
        except Exception as exc:
            log.debug("math batch convert failed: %s", exc)
            return MathExportResult(False, None, exception_message(exc))

    def close(self) -> None:
        doc = self._doc
        path = self._temp_path
        self._doc = None
        self._temp_path = None
        if doc is not None:
            best_effort(lambda: close_scratch_document(doc), "math export: hidden Math document close failed")
        if path:
            best_effort(lambda: os.unlink(path), "math export: temp .mml unlink failed")


def convert_starmath_to_latex(ctx: Any, starmath: str) -> MathExportResult:
    """StarMath → MathML (LO) → LaTeX (``mathml-to-latex``)."""
    with MathExportBatch(ctx) as b:
        return b.convert_starmath_to_latex(starmath)


def _inline_dollar_unsafe(inner: str, prev_char: str, next_char: str) -> bool:
    """True when ``$inner$`` between *prev_char* and *next_char* would be rejected as currency or a bad closer."""
    return (
        prev_char.isalnum()
        or next_char.isdigit()
        or not inner
        or inner[0].isspace()
        or inner[0].isdigit()
        or inner[0] in ".,"
    )


def wrap_latex_delimiters(
    latex: str,
    *,
    display_block: bool,
    prev_char: str = "",
    next_char: str = "",
) -> str:
    """Wrap TeX for ``apply_content`` / chat (``$…$``, ``\\(…\\)``, or ``$$…$$``)."""
    inner = latex.strip()
    if inner.startswith("$$") and inner.endswith("$$"):
        return inner
    if inner.startswith("$") and inner.endswith("$") and not inner.startswith("$$"):
        if not display_block and not _inline_dollar_unsafe(inner[1:-1], prev_char, next_char):
            return inner
        inner = inner[1:-1].strip()
    if display_block:
        return f"$${inner}$$"
    if _inline_dollar_unsafe(inner, prev_char, next_char):
        return f"\\({inner}\\)"
    return f"${inner}$"


def _failure_markup(error: str | None, starmath: str) -> str:
    """Non-TeX failure marker: valid HTML, so StarMath is never mistaken for TeX."""
    reason = (error or "math_export_failed").strip()[:120]
    snippet = starmath.strip()[:200]
    return (
        f'<span data-math-export-error="{_html_escape(reason)}">'
        f"{_html_escape(snippet)}</span>"
    )


def _formula_replacement(
    result: MathExportResult,
    starmath: str,
    *,
    display_block: bool,
    prev_char: str = "",
    next_char: str = "",
) -> str:
    """TeX when the export worked, otherwise a non-TeX marker."""
    if result.ok and result.latex:
        return wrap_latex_delimiters(
            result.latex,
            display_block=display_block,
            prev_char=prev_char,
            next_char=next_char,
        )
    return _failure_markup(result.error_message, starmath)


def is_display_math_paragraph(para: Any) -> bool:
    """True when *para* is centered, matching what display-block formula import sets."""
    return uno_read(lambda: para.getPropertyValue("ParaAdjust"), None) == PARA_CENTER


def is_display_formula_paragraph(para: Any) -> bool:
    """True when *para* is a centered formula-only paragraph.

    Matches what display-block import creates and what the read side reports as ``$$...$$``.
    Keep this rule in step with its read-side copies in ``_math_hits_in_paragraph``,
    ``html_export._copy_formula_runs`` and ``range_copy._copy_visible_portions``; this helper
    serves restore.
    """
    if not is_display_math_paragraph(para):
        return False
    portions = list(visible_portions(para))
    return any(portion_math_embed(p) is not None for p, _chunk in portions) and not has_visible_non_math_text(
        portions
    )


def iter_writer_math_objects(model: Any) -> list[WriterMathHit]:
    """Return Math embeds in document order.

    Hits in a paragraph joined across a live-lead deleted break are inline,
    matching Accept All.
    """
    text = model.getText()
    hits: list[WriterMathHit] = []
    host_start = 0
    for para, state in iter_xtext_paragraphs(text, TrackedDeletions(model).state_at(text)):
        _opened, merged = state.begin_paragraph()
        para_hits, has_text = _math_hits_in_paragraph(para, state, allow_display=not merged)
        state.end_paragraph(merged)
        if not merged:
            host_start = len(hits)
        elif has_text:
            # Keeping $$ on a joined paragraph would make write-back split it again (same rule as range_copy.demote_display).
            hits[host_start:] = [replace(h, display_block=False) for h in hits[host_start:]]
        hits.extend(para_hits)
    return hits


def inject_math_tex_into_html(model: Any, ctx: Any, html: str) -> str:
    """Replace XHTML ``<math>`` from Writer Math OLE with delimited TeX.

    ``XHTML Writer File`` inlines Presentation MathML (measured on quadratic.odt).
    TeX is converted from the ``<math>`` already in the XHTML; the OLE walk only
    supplies the block/inline flag plus the StarMath fallback.
    """
    if not html:
        return html
    math_matches = list(MATH_ROOT_RE.finditer(html))
    if not math_matches:
        return html

    # Display flag + StarMath fallback only: no ctx, so the walk cannot export a hidden Math doc.
    hits = list(iter_writer_math_objects(model))
    order_pairing = len(hits) == len(math_matches)
    if not order_pairing:
        log.warning(
            "inject_math_tex_into_html: Math OLE count %d != <math> count %d",
            len(hits),
            len(math_matches),
        )

    hit_by_name = {h.embed_name: h for h in hits if h.embed_name}
    id_map = build_xhtml_id_map(hit_by_name)
    wrappers = list(_WRAPPER_ID_RE.finditer(html))
    next_wrapper = 0

    parts: list[str] = []
    pos = 0
    failures = 0
    with MathExportBatch(ctx) as batch:
        for index, match in enumerate(math_matches):
            while next_wrapper < len(wrappers) and wrappers[next_wrapper].start() < match.start():
                next_wrapper += 1
            wrapper = wrappers[next_wrapper - 1] if next_wrapper else None
            hit: WriterMathHit | None = None
            # The gap check keeps an earlier formula's wrapper from claiming this <math>.
            direct_wrapper = wrapper is not None and "<" not in html[wrapper.end() : match.start()]
            if direct_wrapper and wrapper is not None:
                # id_map holds the 26.8+ sanitize-id, legacy translate() and exact forms of each
                # name, so the wrapper id is looked up as written. html.unescape undoes attribute
                # escaping of chars legacy keeps (e.g. "). Popping from hit_by_name stops a hit
                # from pairing twice.
                names = id_map.get(_html_unescape(wrapper.group(1)), ())
                name = next((n for n in names if n in hit_by_name), None)
                hit = hit_by_name.pop(name) if name else None
            if hit is None and order_pairing:
                hit = hits[index]
            display_block = bool(hit and hit.display_block)
            res = convert_mathml_to_latex(match.group(0))
            if not res.ok and hit is not None and hit.starmath:
                res = batch.convert_starmath_to_latex(hit.starmath)
            if not res.ok:
                failures += 1
            if direct_wrapper and wrapper is not None and wrapper.start() >= pos:
                parts.append(_MATH_FRAME_COMMENT_RE.sub("", html[pos : wrapper.start()]))
                parts.append(html[wrapper.start() : match.start()])
            else:
                parts.append(html[pos : match.start()])
            prev_char = html[match.start() - 1] if match.start() > 0 else ""
            # filter/source/xslt/odf2xhtml/export/xhtml/body.xsl:1086 appends one trailing
            # ASCII space inside the math frame <span>; drop it so round-trips do not add spaces.
            next_pos = match.end() + 1 if html.startswith(" </span>", match.end()) else match.end()
            next_char = html[next_pos] if next_pos < len(html) else ""
            parts.append(
                _formula_replacement(
                    res,
                    hit.starmath if hit else "",
                    display_block=display_block,
                    prev_char=prev_char,
                    next_char=next_char,
                )
            )
            pos = next_pos
    parts.append(html[pos:])
    if failures:
        log.warning(
            "inject_math_tex_into_html: %d formula(s) could not be exported to TeX", failures
        )
    return "".join(parts)


def _replace_math_target(
    content: str,
    target: str,
    res: MathExportResult,
    starmath: str,
    *,
    display_block: bool,
) -> str:
    if target not in content:
        return content
    out: list[str] = []
    pos = 0
    step = len(target)
    while True:
        idx = content.find(target, pos)
        if idx < 0:
            out.append(content[pos:])
            return "".join(out)
        end = idx + step
        out.append(content[pos:idx])
        out.append(
            _formula_replacement(
                res,
                starmath,
                display_block=display_block,
                prev_char=content[idx - 1] if idx > 0 else "",
                next_char=content[end] if end < len(content) else "",
            )
        )
        pos = end


def substitute_math_placeholders(
    content: str,
    math_records: list[tuple[str, str, bool]],
    ctx: Any,
) -> str:
    """Replace private-use formula placeholders with delimited TeX."""
    if not math_records or not content:
        return content

    with MathExportBatch(ctx) as batch:
        for placeholder, starmath, display_block in math_records:
            res = batch.convert_starmath_to_latex(starmath)
            code = ord(placeholder)
            for target in (placeholder, f"&#x{code:x};", f"&#x{code:X};", f"&#{code};"):
                content = _replace_math_target(
                    content, target, res, starmath, display_block=display_block
                )
    return content


def inject_exported_math_tex(model: Any, ctx: Any, content: str) -> str:
    """Replace formula OLE holes with delimited TeX for the model/chat.

    Failures stay as <span data-math-export-error="…"> StarMath (never $…$).
    """
    if not content or model is None or ctx is None:
        return content
    try:
        return inject_math_tex_into_html(model, ctx, content)
    except Exception as exc:
        reraise_if_disposed(exc)
        log.exception("inject_exported_math_tex failed")
        return content


def _iter_named_embeds(doc: Any) -> Iterator[tuple[str, Any]]:
    container = uno_read(lambda: doc.getEmbeddedObjects(), None)
    if container is None:
        return
    names: list[Any] = uno_read(lambda: list(container.getElementNames()), [])
    for name in names:
        obj = uno_read(lambda: container.getByName(name), None)
        if obj is not None:
            yield name, obj


def selected_math_embeds(doc: Any) -> list[Any]:
    """Math ``TextEmbeddedObject``s in the current selection (document order)."""
    found: list[Any] = []

    def _add(obj: Any) -> None:
        if obj is None or not is_math_embed(obj):
            return
        if any(uno_same(obj, existing) for existing in found):
            return
        found.append(obj)

    sel = uno_read(lambda: doc.getCurrentSelection(), None)
    if sel is None:
        return []

    _add(sel)
    embed_objects = [obj for _name, obj in _iter_named_embeds(doc) if is_math_embed(obj)]

    # A single selected OLE frame or table cursor has no getCount (unotxvw.cxx SwXTextView::getSelection).
    for i in range(uno_read(lambda: sel.getCount(), 0)):
        el = uno_read(lambda: sel.getByIndex(i), None)
        if el is None:
            continue
        _add(el)
        if hasattr(el, "getStart"):
            for obj in _math_embeds_in_text_range(el, embed_objects):
                _add(obj)
    if hasattr(sel, "getStart"):
        for obj in _math_embeds_in_text_range(sel, embed_objects):
            _add(obj)
    return found


def math_embed_name(embed: Any) -> str | None:
    # SwXFrame::getName (sw/source/core/unocore/unoframe.cxx) is present on every TextEmbeddedObject.
    return uno_read(lambda: str(embed.getName() or "").strip(), "") or None


def resolve_math_embed_name(doc: Any, embed: Any) -> str | None:
    """Stable ``getEmbeddedObjects()`` name for *embed*, or None."""
    named = math_embed_name(embed)
    if named:
        return named
    for name, obj in _iter_named_embeds(doc):
        if uno_same(obj, embed):
            return name
    return None


def lookup_math_embed(doc: Any, name: str) -> Any | None:
    if not name:
        return None

    def _find() -> Any | None:
        container = doc.getEmbeddedObjects()
        if not container.hasByName(name):
            return None
        return container.getByName(name)

    obj = uno_read(_find, None)
    return obj if is_math_embed(obj) else None


def _math_embeds_in_text_range(range_obj: Any, embed_objects: list[Any]) -> list[Any]:
    """Math embeds whose anchors fall inside *range_obj*."""
    bounds = uno_read(
        lambda: (range_obj.getText(), range_obj.getStart(), range_obj.getEnd()),
        None,
    )
    if bounds is None or any(x is None for x in bounds):
        return []
    text, sel_start, sel_end = bounds

    found: list[Any] = []
    for obj in embed_objects:
        # SwXTextRange arguments compare by node order (SwXText::compareRegionStarts,
        # sw/source/core/unocore/unotext.cxx); header, footer, frame and footnote anchors
        # sort before the body, so they fall outside a body selection.
        def _inside() -> bool:
            a = obj.getAnchor().getStart()
            return text.compareRegionStarts(sel_start, a) >= 0 and text.compareRegionStarts(a, sel_end) >= 0

        if uno_read(_inside, False):
            found.append(obj)
    return found


def is_math_embed(obj: Any) -> bool:
    # A non-frame object raises AttributeError; uno_read treats it as not an embed.
    return uno_read(lambda: str(obj.CLSID or ""), "").lower() == _MATH_CLSID_NORM


def has_visible_non_math_text(portions: Iterable[tuple[Any, str]]) -> bool:
    """True when a visible portion holds non-whitespace text that is not a formula object."""
    return any(
        chunk.strip() and chunk != OBJECT_REPLACEMENT and portion_math_embed(p) is None
        for p, chunk in portions
    )


def portion_math_embed(portion: Any) -> Any | None:
    """Return the Math TextEmbeddedObject from a text portion, or None.

    Text portions have no property naming the embedded object
    (``SwUnoPropertyMapProvider::GetTextPortionExtensionPropertyMap``, sw/source/core/unocore/unomap1.cxx).
    Writer exposes an as-character object only through the Frame portion's content enumeration
    (sw/source/core/unocore/unoport.cxx SwXTextPortion::createContentEnumeration). Text portions
    enumerate objects anchored nearby too, so only a Frame portion counts (otherwise the text
    before a formula is lost).
    """
    if uno_read(lambda: str(portion.getPropertyValue("TextPortionType") or ""), "") != "Frame":
        return None
    enum = uno_read(
        lambda: portion.createContentEnumeration("com.sun.star.text.TextContent"),
        None,
    )
    for obj in iter_elements(enum):
        if obj is not None and is_math_embed(obj):
            return obj
    return None


def read_starmath(embed: Any) -> str:
    """Read the StarMath formula string from a Math embedded object.

    Formula lives on the Math model, not the Writer frame. getEmbeddedObject()
    returns null for an unloadable OLE (sw/source/core/unocore/unoframe.cxx
    SwXTextEmbeddedObject::getEmbeddedObject).
    """
    return uno_read(lambda: str(embed.getEmbeddedObject().Formula or "").strip(), "")


def _math_hits_in_paragraph(
    para: Any,
    state: DeletionState,
    *,
    allow_display: bool = True,
) -> tuple[list[WriterMathHit], bool]:
    portions = list(visible_portions(para, state=state))
    embeds: list[Any] = []
    for portion, _chunk in portions:
        emb = portion_math_embed(portion)
        if emb is not None:
            # Writer can report one as-character object in two portions; count it once.
            if not any(uno_same(emb, seen) for seen in embeds):
                embeds.append(emb)

    non_ws_text = has_visible_non_math_text(portions)
    display_block = allow_display and bool(embeds) and not non_ws_text and is_display_math_paragraph(para)
    hits = [
        WriterMathHit(
            starmath=read_starmath(emb),
            display_block=display_block,
            embed_name=math_embed_name(emb),
        )
        for emb in embeds
    ]
    return hits, non_ws_text
