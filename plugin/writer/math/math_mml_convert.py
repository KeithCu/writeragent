# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Convert MathML fragments to LibreOffice StarMath using the Office MathML importer."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any

from com.sun.star.text.ControlCharacter import PARAGRAPH_BREAK  # type: ignore
from com.sun.star.text.TextContentAnchorType import AS_CHARACTER

from plugin.doc.compound_undo import WriterCompoundUndo
from plugin.doc.temp_files import with_temp_buffer
from plugin.framework.errors import best_effort
from plugin.framework.i18n import _
from plugin.framework.scratch_writer import close_scratch_document, load_scratch_document
from plugin.framework.uno_context import get_desktop
from plugin.writer.record_changes import insert_recorded_content

log = logging.getLogger("writeragent.writer")


# SO3_SM_CLASSID_60 (include/comphelper/classids.hxx).
MATH_CLSID = "078B7ABA-54FC-457F-8551-6147e776a997"

# com.sun.star.style.ParagraphAdjust (CENTER=3)
PARA_CENTER = 3


@dataclass(frozen=True)
class MathConversionResult:
    ok: bool
    starmath: str | None
    error_message: str | None


MATH_ROOT_RE = re.compile(r"(?is)<math[\s>][\s\S]*?</math>")

_MATHML_NS = "http://www.w3.org/1998/Math/MathML"
# Quoted attribute values may hold ">".
_MATH_OPEN_TAG_RE = re.compile(r"<math((?:\"[^\"]*\"|'[^']*'|[^'\">])*)>")
_DEFAULT_XMLNS_RE = re.compile(r"\sxmlns\s*=\s*(?:\"[^\"]*\"|'[^']*')")


def _with_mathml_namespace(root: str) -> str:
    """Set the MathML default namespace on the <math> root.

    HTML treats <math> as MathML whatever xmlns says, but LibreOffice's importer skips children
    outside that namespace (XML_ELEMENT(MATH, ...) in starmath/source/mathml/mathmlimport.cxx)
    and returns an empty formula. Prefixed declarations such as xmlns:xlink stay.
    """
    return _MATH_OPEN_TAG_RE.sub(
        lambda m: '<math xmlns="%s"%s>' % (_MATHML_NS, _DEFAULT_XMLNS_RE.sub("", m.group(1))),
        root,
        count=1,
    )


def math_root(fragment: str) -> str | None:
    """Extract a <math>...</math> root element from MathML markup."""
    m = MATH_ROOT_RE.search(fragment)
    return m.group(0) if m else None


def exception_message(exc: Exception) -> str:
    """Non-empty diagnostic for UNO / latex2mathml failures (some bridges return ``str(exc)==''``).

    Kept distinct from plugin.framework.errors.resolve_exception_message because
    exception_message always carries the exception type, which names the failing
    layer (latex2mathml, mathml-to-latex, UNO filter).
    """
    name = type(exc).__name__
    raw = getattr(exc, "Message", None) or str(exc)
    text = raw.strip() if isinstance(raw, str) else ""
    return f"{name}: {text}" if text else name


def collapse_starmath_newline_tokens_for_writer_embed(starmath: str) -> str:
    """Remove StarMath ``newline`` keywords so Writer can paint the formula.

    LibreOffice's MathML importer builds a root ``SmTableNode`` (lines as rows;
    see ``starmath/source/mathml/mathmlimport.cxx`` → ``SmXMLDocContext_Impl``).
    When that tree is turned back into text, ``SmNodeToTextVisitor`` inserts the
    StarMath **operator** spelled ``newline`` between rows (``visitors.cxx``).

    That token is legitimate in standalone LibreOffice Math, but **embedded**
    formulas in Writer often draw each ``newline`` node as a missing-glyph
    placeholder (``?``) on the page, while the Math editor still shows the word
    ``newline`` in the command text. Users never authored ``<mtable>``; this
    comes entirely from LO's internal representation, not from WriterAgent.

    For our HTML→Math insert path we only need single-line, in-flow formulas, so
    we collapse each ``newline`` token (and surrounding whitespace) to a single
    space and normalize runs of spaces.
    """
    s = re.sub(r"\s*\bnewline\b\s*", " ", starmath)
    s = re.sub(r" {2,}", " ", s).strip()
    return s


def convert_latex_to_starmath(ctx: Any, latex: str, *, display_block: bool = False) -> MathConversionResult:
    """Convert LaTeX to StarMath via ``latex2mathml`` then :func:`convert_mathml_to_starmath`."""
    trimmed = latex.strip()
    if not trimmed:
        return MathConversionResult(False, None, "empty_latex")
    # latex2mathml is a vendor package copied into plugin/lib at build time; a missing
    # copy is reported as latex2mathml_import instead of failing this module's import.
    try:
        from latex2mathml.converter import convert as latex2mathml_convert
    except ImportError as exc:
        return MathConversionResult(False, None, f"latex2mathml_import:{exc}")
    display_mode = "block" if display_block else "inline"
    try:
        mathml = latex2mathml_convert(trimmed, display=display_mode)
    except Exception as exc:
        log.debug("latex2mathml convert failed: %s", exc, exc_info=True)
        return MathConversionResult(False, None, exception_message(exc))
    mathml_stripped = mathml.strip()
    if not mathml_stripped:
        return MathConversionResult(False, None, "latex2mathml_empty_output")
    return convert_mathml_to_starmath(ctx, mathml_stripped)


def convert_mathml_to_starmath(ctx: Any, mathml_fragment: str) -> MathConversionResult:
    """Load a MathML document in LibreOffice Math and read the ``Formula`` string.

    *mathml_fragment* should be a well-formed ``<math>...</math>`` subtree (may
    include an XML declaration — not required).
    """
    if not mathml_fragment:
        return MathConversionResult(False, None, "empty_mathml")
    root = math_root(mathml_fragment)
    if not root:
        return MathConversionResult(False, None, "not_math_root")

    payload = '<?xml version="1.0" encoding="UTF-8"?>\n' + _with_mathml_namespace(root)
    try:
        with with_temp_buffer(content=payload, ext=".mml") as (_path, url):
            desktop = get_desktop(ctx)
            doc = load_scratch_document(desktop, url)
            if doc is None:
                return MathConversionResult(False, None, "load_returned_none")
            try:
                formula = doc.getPropertyValue("Formula").strip()
                if not formula:
                    return MathConversionResult(
                        False,
                        None,
                        "empty_formula_property: LibreOffice Math opened the file but returned no formula text (unsupported or invalid MathML for this build).",
                    )
                return MathConversionResult(
                    True,
                    collapse_starmath_newline_tokens_for_writer_embed(formula),
                    None,
                )
            finally:
                best_effort(lambda: close_scratch_document(doc), "math doc close")
    except Exception as exc:
        log.debug("convert_mathml_to_starmath failed: %s", exc, exc_info=True)
        return MathConversionResult(False, None, exception_message(exc))


def insert_writer_math_formula(model: Any, cursor: Any, starmath: str, *, display_block: bool) -> None:
    """Insert a Writer formula object at *cursor* and leave the cursor after it.

    *display_block*: surround the object with paragraph breaks so it occupies
    its own paragraph (display-style math); the formula paragraph is centered
    and the following paragraph keeps its previous alignment.
    """
    # The cursor's own text: a formula in a frame, cell or header goes into that text, not the body.
    text = cursor.getText()
    # The break below copies this value into the new paragraph; restore it after
    # the second break so the text after the formula keeps its own alignment.
    para_adjust = cursor.getPropertyValue("ParaAdjust") if display_block else None
    # The breaks, alignment writes, object insert and formula write are separate undo actions;
    # group them so one Ctrl+Z removes the formula in every review mode.
    with WriterCompoundUndo(model, _("WriterAgent: Insert formula")):
        # insertControlCharacter already advances past the display-block paragraph break;
        # an extra goRight(1) mid-paragraph consumes the next character and splits the
        # following run ("AAA|BBB" → "AAA" / "B[F]" / "BB" instead of "AAA" / "[F]" / "BBB").
        if display_block:
            text.insertControlCharacter(cursor, PARAGRAPH_BREAK, False)
            cursor.setPropertyValue("ParaAdjust", PARA_CENTER)

        embed = model.createInstance("com.sun.star.text.TextEmbeddedObject")
        embed.CLSID = MATH_CLSID
        embed.AnchorType = AS_CHARACTER
        insert_recorded_content(model, text, cursor, embed)

        inner = embed.getEmbeddedObject()
        inner.Formula = starmath

        if display_block:
            text.insertControlCharacter(cursor, PARAGRAPH_BREAK, False)
            cursor.setPropertyValue("ParaAdjust", para_adjust)


def _math_inner(embed: Any) -> Any:
    return embed.getEmbeddedObject()


def replace_writer_math_formula(embed: Any, starmath: str) -> None:
    """Set StarMath on an existing Writer formula object.

    Must not insert a second embed or paragraph breaks: doing that while the
    OLE is selected is a native LibreOffice crash (no Python traceback).
    """
    clean = starmath.strip()
    if not clean:
        raise ValueError("empty_starmath")
    inner = _math_inner(embed)
    if inner is None or not hasattr(inner, "Formula"):
        raise ValueError("not_a_formula_object")
    inner.Formula = clean
