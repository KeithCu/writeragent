# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Writer document reads and report insert for text analytics (LibreOffice host only)."""

from __future__ import annotations

import logging
from typing import Any

from plugin.doc.text_helpers import (
    TrackedDeletions,
    build_heading_tree,
    get_selection_text,
    get_string_without_tracked_deletions,
    iter_elements,
    iter_heading_nodes,
    selected_text_range,
    visible_range_text,
)
from plugin.framework.config import get_config
from plugin.framework.doc_type import is_writer
from plugin.framework.errors import ToolExecutionError, reraise_if_disposed
from plugin.scripting.text_analytics import (
    text_analytics_payload_error,
    text_analytics_report_html,
    text_analytics_result_payload,
)
from plugin.writer.html_import import run_writer_mutation_with_optional_review
from plugin.writer.html_insert import insert_content_at_position

log = logging.getLogger(__name__)

_PREAMBLE_TITLE = "Introduction / preamble"


def resolve_text_analytics_document_inputs(
    doc: Any,
    helper: str | None,
    *,
    scope: str = "whole",
) -> tuple[str | list[str], dict[str, Any]]:
    """Resolve Writer document text and RPC context for a text analytics helper.

    When *helper* is ``"sentiment"``, also populates ``context["model"]`` from
    the configured ``text_analytics_sentiment_model`` when non-empty.

    :param scope: Text resolution scope. ``"selection"`` extracts text from the
        first selection range only (via ``get_selection_text``) for every helper
        without section splitting; it returns ``""`` on failure and does not fall
        back to full document text. ``"whole"`` (or any other value) extracts
        sections for ``topics`` and ``sentiment``, and flat document text for other helpers.
    """
    name = str(helper or "full").strip() or "full"
    if scope == "selection":
        text: str | list[str] = get_selection_text(doc) or ""
    elif name in ("topics", "sentiment"):
        text = _get_writer_sections(doc)
    else:
        text = _get_writer_text(doc)
    context: dict[str, Any] = {}
    lang = get_doc_language(doc)
    if lang:
        context["lang"] = lang
    if name == "sentiment":
        model = get_config("text_analytics_sentiment_model")
        if model:
            context["model"] = model
    return text, context


def _get_writer_text(doc: Any) -> str:
    """Best-effort extraction of document text for analysis (no tracked deletions)."""
    try:
        text = doc.getText()
        # getString() is omitted so tracked deletions do not leak into analysis text.
        return visible_range_text(doc, text)
    except Exception as exc:
        reraise_if_disposed(exc)
        log.debug("text analytics: writer text extraction failed", exc_info=True)
        return ""


def _get_writer_sections(doc: Any) -> list[str]:
    """Return document split into section texts (heading + following body).

    Uses heading tree + paragraph walk for topic modeling "by section".
    Falls back to single full-text element when headings are absent.
    """
    def _fallback() -> list[str]:
        full = _get_writer_text(doc)
        return [full] if full.strip() else []

    try:
        tree = build_heading_tree(doc)
        # If no real headings, just return the whole doc as one "section".
        if not tree.get("children"):
            return _fallback()

        # Walk the document paragraphs once, associating body with the active heading.
        text_obj = doc.getText()
        enum = text_obj.createEnumeration()
        sections: list[str] = []
        current_title = _PREAMBLE_TITLE
        current_parts: list[str] = []
        heading_text_by_para = {n.get("para_index"): n.get("text", "") for n in iter_heading_nodes(tree) if n.get("text")}

        # Heading paragraphs become section titles only, not body lines, so topic/sentiment models do not double-count headings.
        def _flush() -> None:
            body = "\n".join(current_parts).strip()
            if body:
                sections.append(f"{current_title}\n{body}" if current_title else body)
            elif current_title and current_title != _PREAMBLE_TITLE:
                sections.append(current_title)

        state = TrackedDeletions(doc).state_at(text_obj)
        para_index = 0
        for el in iter_elements(enum):
            try:
                if el.supportsService("com.sun.star.text.Paragraph"):
                    ptext = get_string_without_tracked_deletions(el, state)
                    if para_index in heading_text_by_para:
                        # Flush previous section
                        _flush()
                        current_title = ptext.strip() or heading_text_by_para[para_index]
                        current_parts = []
                    elif ptext.strip():
                        current_parts.append(ptext)
            except Exception as exc:
                # Propagate disposal during the paragraph walk instead of skipping silently.
                reraise_if_disposed(exc)
                log.debug("text analytics: skipped paragraph %s", para_index, exc_info=True)
            para_index += 1

        _flush()

        # Drop sections of 20 characters or fewer (a bare heading is not enough text to model).
        sections = [s.strip() for s in sections if len(s.strip()) > 20]
        if sections:
            return sections
        return _fallback()
    except Exception as exc:
        # reraise_if_disposed runs before flat-text fallback so a closed document does not masquerade as empty sections.
        reraise_if_disposed(exc)
        log.debug("text analytics: section extraction failed", exc_info=True)
        # Safe fallback to flat text
        return _fallback()


def _lang_of(obj: Any, where: str) -> str | None:
    for prop in ("CharLocale", "CharLocaleAsian", "CharLocaleComplex"):
        try:
            loc = obj.getPropertyValue(prop)
            if loc.Language:
                lang = str(loc.Language).strip().lower()[:2]
                if lang and lang != "zxx":
                    return lang
        except Exception:
            log.debug("text analytics: %s locale %s unreadable", where, prop, exc_info=True)
    return None


def get_doc_language(doc: Any) -> str | None:
    """Try to read the document or paragraph CharLocale language code (e.g. 'en').

    Used by the dialog and runner to bias spaCy model selection for better accuracy.
    """
    lang = _lang_of(doc, "doc")
    if lang:
        return lang
    try:
        controller = doc.getCurrentController()
        sel = controller.getSelection()
        if sel and hasattr(sel, "getByIndex"):
            return _lang_of(sel.getByIndex(0), "selection")
    except Exception:
        log.debug("text analytics: selection locale probe failed", exc_info=True)
    return None


def insert_text_analytics_result_into_doc(ctx: Any, doc: Any, result: dict[str, Any]) -> int:
    """Insert a compact HTML report for the text analytics result (Writer)."""
    if not is_writer(doc):
        raise ToolExecutionError("Text analytics insert requires a Writer document.", code="TEXT_ANALYTICS_ERROR")

    if result.get("status") != "ok":
        raise ToolExecutionError(
            str(result.get("message") or "Text analytics failed."),
            code="TEXT_ANALYTICS_ERROR",
            details={"result": result},
        )

    html = text_analytics_report_html(result)
    if not html:
        data = text_analytics_result_payload(result)
        err = text_analytics_payload_error(data) or text_analytics_payload_error(result) or "Nothing to insert."
        raise ToolExecutionError(err, code="TEXT_ANALYTICS_ERROR", details={"result": result})

    html = "<h4>Text Analytics</h4>" + html

    # Position after selection/caret
    try:
        controller = doc.getCurrentController()
        vc = controller.getViewCursor()
        rng = selected_text_range(controller)
        if rng is not None:
            end = rng.getEnd()
            vc.gotoRange(end, False)
        controller.select(vc)
    except Exception:
        log.debug("text analytics: could not move caret to selection end", exc_info=True)

    run_writer_mutation_with_optional_review(
        doc,
        ctx,
        lambda: insert_content_at_position(doc, ctx, html, "selection"),
    )
    return 1
