# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2024 John Balis
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.
"""Writer search tools: `search`, plus the parked `advanced_search` and `get_index_stats`."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from plugin.doc.text_helpers import TrackedDeletions, iter_elements, with_view_cursor_left_body_locked
from plugin.framework.doc_type import TEXT_DOCUMENT_SERVICE
from plugin.framework.errors import reraise_if_disposed, uno_read
from plugin.framework.tool import ToolBase, ToolBaseDummy
from plugin.framework.uno_context import uno_same
from plugin.writer import edit_locks
from plugin.writer.match_location import LocationLabeler, enclosing_paragraph_text
from plugin.writer.review_scan import document_has_tracked_deletions
from plugin.writer.search_find import (
    find_replaceable_ranges,
    find_text_ranges,
    iter_descriptor_hits_with_text,
    search_descriptor,
)
from plugin.writer.search_miss import TRACKED_DELETION_HINT
from plugin.writer.search_normalize import prepare_old_content
from plugin.writer.search_options import (
    DEFAULT_SEARCH_RESULTS,
    MAX_SEARCH_HITS,
    MAX_SEARCH_REPLACEMENTS,
    case_sensitive_param,
    invalid_regex_tool_message,
    resolve_case_sensitive,
    search_results_cap_hint,
    validate_icu_regex,
)
from plugin.writer.shape_text_search import (
    iter_comment_hits,
    iter_shape_hits,
    shape_sweep_skip_reason,
)

if TYPE_CHECKING:
    from plugin.framework.tool import ToolContext


log = logging.getLogger("writeragent.writer")

_EDIT_VIA_INDEX = "index row: edit the heading, then update the index"
# Fires when a text-model hit is absent from find_replaceable_ranges: past the
# MAX_SEARCH_REPLACEMENTS (200) cap, dropped by _skip_overlapping, partially
# overlapping a tracked deletion, or altered by prepare_old_content (markup-like
# text or collapsed spaces).
_EDIT_VIA_UNADDRESSABLE = "apply_content with wider old_content"


def _same_range(left: Any, right: Any) -> bool:
    """True when *left* and *right* span the same start and end in the same XText."""
    left_text = uno_read(lambda: left.getText(), None)
    right_text = uno_read(lambda: right.getText(), None)
    if left_text is None or right_text is None:
        return False
    if not uno_read(lambda: uno_same(left_text, right_text), False):
        return False
    return uno_read(
        lambda: left_text.compareRegionStarts(left.getStart(), right.getStart()) == 0
        and left_text.compareRegionStarts(left.getEnd(), right.getEnd()) == 0,
        False,
    )


def _match_occurrence(found: Any, replaceable_ranges: list[Any]) -> int | None:
    """0-based index of *found* in apply_content's replaceable match list, or None."""
    for idx, cand in enumerate(replaceable_ranges):
        if _same_range(found, cand):
            return idx
    return None


def _is_index_match(found: Any, labeler: LocationLabeler) -> bool:
    return labeler.has_indexes and edit_locks.enclosing_index(found) is not None


def _build_text_model_matches(
    doc: Any,
    hits: list[tuple[Any, str, str, str]],
    *,
    use_regex: bool,
    labeler: LocationLabeler,
) -> list[dict[str, Any]]:
    """Attach apply_content edit_args (or edit_via) to returned text-model hits."""
    # Compute apply_content's replaceable range list once per distinct normalized literal text.
    replaceable_by_key: dict[str, list[Any]] = {}
    out: list[dict[str, Any]] = []
    for found, shown, location, context in hits:
        entry: dict[str, Any] = {"text": shown, "location": location, "context": context}
        if _is_index_match(found, labeler):
            entry["edit_args"] = None
            entry["edit_via"] = _EDIT_VIA_INDEX
        elif use_regex:
            entry["edit_args"] = None
        else:
            search_key = prepare_old_content(shown)
            occ: int | None = None
            if search_key:
                if search_key not in replaceable_by_key:
                    try:
                        replaceable_by_key[search_key] = find_replaceable_ranges(
                            doc,
                            search_key,
                            False,
                            True,
                            limit=MAX_SEARCH_REPLACEMENTS,
                        )[0]
                    except Exception as exc:
                        reraise_if_disposed(exc)
                        log.exception("search: find_replaceable_ranges failed for edit_args")
                        replaceable_by_key[search_key] = []
                occ = _match_occurrence(found, replaceable_by_key[search_key])
            if occ is not None:
                entry["edit_args"] = {
                    "old_content": shown,
                    "occurrence": occ,
                    "case_sensitive": True,
                }
            else:
                entry["edit_args"] = None
                entry["edit_via"] = _EDIT_VIA_UNADDRESSABLE
        out.append(entry)
    return out


class SearchInDocument(ToolBase):
    """Search for text anywhere in a document (body, tables, text boxes) and report where."""

    name: str | None = "search"
    # The bare name "search" has no read-verb prefix or later token, so the name heuristic would class it as mutating.
    is_mutation: bool | None = False
    description: str = (
        "Search for text ANYWHERE in the document using LibreOffice native search — body paragraphs "
        "and headings, table cells, text boxes / frames, floating drawing shapes, page headers/footers, "
        "AND comments (annotations) are all covered. Each match reports WHERE it was found (location, "
        "e.g. \"body\", \"table 'Table1' cell B2\", \"text box 'Frame1'\", \"shape 'Shape 1'\", "
        "\"header (page style 'Standard')\", \"comment by 'Ana'\") plus the surrounding paragraph (or "
        "shape/comment text) for context. "
        "With regex=true, body/table/frame hits use LibreOffice/ICU regex; patterns use ICU syntax "
        "(validated by LibreOffice before searching; e.g. (?<name>...) not (?P<name>...)); shape and "
        "comment sweeps use Python re, so ICU-only syntax such as \\p{Lu} finds nothing there."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "pattern": {"type": "string", "description": "Search string or regex pattern."},
            "regex": {"type": "boolean", "default": False, "description": "Use regular expression (ICU syntax)."},
            "case_sensitive": case_sensitive_param(),
            "max_results": {
                "type": "integer",
                "default": DEFAULT_SEARCH_RESULTS,
                "description": "Maximum results to return. Must be a positive integer.",
            },
            "return_offsets": {"type": "boolean", "default": False, "description": (
                "If true, returns {start, end, text} offsets in get_content's document_length "
                "space, for body paragraphs only (no tables, regex, shapes or comments).")},
        },
        "required": ["pattern"],
    }
    uno_services: list[str] | None = [TEXT_DOCUMENT_SERVICE]
    tier: str = "core"

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        max_results = kwargs["max_results"]
        if max_results < 1:
            return self._tool_error("max_results must be a positive integer.", code="INVALID_PARAM")

        pattern = kwargs["pattern"]
        if not pattern:
            return self._tool_error("pattern is required.", code="INVALID_PARAM")

        use_regex = kwargs["regex"]
        case_sensitive = resolve_case_sensitive(kwargs.get("case_sensitive"))
        return_offsets = kwargs["return_offsets"]

        if return_offsets and use_regex:
            return self._tool_error(
                "return_offsets does not support regex=true; use regex=false or omit return_offsets.",
                code="INVALID_PARAM")
        if return_offsets:
            ranges = find_text_ranges(
                ctx.doc, pattern, limit=max_results, case_sensitive=case_sensitive)
            offsets_result: dict[str, Any] = {
                "status": "ok",
                "ranges": ranges,
                "matched_case_sensitive": case_sensitive,
            }
            if not ranges and document_has_tracked_deletions(ctx.doc):
                offsets_result["note"] = TRACKED_DELETION_HINT.strip()
            return offsets_result

        if use_regex:
            rex_err = validate_icu_regex(ctx.ctx, pattern)
            if rex_err:
                return self._tool_error(invalid_regex_tool_message(rex_err), code="INVALID_REGEX", count=0)

        doc = ctx.doc
        labeler = LocationLabeler(doc)
        deletions = TrackedDeletions(doc)
        try:
            sd = search_descriptor(doc, pattern, use_regex, case_sensitive)
            hits = iter_descriptor_hits_with_text(doc, sd, deletions, literal=not use_regex, with_text=True)
            found, pre_shown = next(hits, (None, None))
        except Exception as exc:
            reraise_if_disposed(exc)
            log.exception("search: createSearchDescriptor / findFirst failed")
            return self._tool_error(
                "search failed: %s" % exc,
                code="SEARCH_FAILED",
                top_level={"matched_case_sensitive": case_sensitive},
            )

        text_hits: list[tuple[Any, str, str, str]] = []

        total_count = 0
        warning = None
        while found is not None and total_count < MAX_SEARCH_HITS:
            try:
                hit_text = found.getString()
                shown = hit_text if pre_shown is None else pre_shown
            except Exception as exc:
                reraise_if_disposed(exc)
                log.exception("search: hit read failed")
                warning = "Text-model search ended early after a hit read failure; count may be incomplete."
                break
            if hit_text == "":
                # Zero-width matches do not advance findNext, so stop the walk and flag truncation.
                warning = "Search stopped on a zero-width match; count may be incomplete."
                break
            total_count += 1
            if len(text_hits) < max_results:
                text_hits.append((
                    found,
                    shown,
                    labeler.describe(found),
                    enclosing_paragraph_text(found, deletions),
                ))
            try:
                found, pre_shown = next(hits, (None, None))
            except Exception as exc:
                reraise_if_disposed(exc)
                log.exception("search: findNext failed")
                warning = "Text-model search ended early after a findNext failure; count may be incomplete."
                break

        matches = _build_text_model_matches(doc, text_hits, use_regex=use_regex, labeler=labeler)

        shape_comment_warning = shape_sweep_skip_reason(pattern, use_regex)
        if shape_comment_warning is None:
            # Floating shapes stay edit_args=None: apply_content's shape fallback
            # (_finish_search_miss) only edits the first shape when nothing in the body
            # matches and review mode is off, ignoring occurrence.
            for extra, edit_via in (
                (iter_shape_hits(doc, pattern, use_regex, case_sensitive), "shape"),
                (iter_comment_hits(doc, pattern, use_regex, case_sensitive), "comment"),
            ):
                for hit, location, context in extra:
                    if total_count >= MAX_SEARCH_HITS:
                        break
                    total_count += 1
                    if len(matches) < max_results:
                        matches.append({
                            "text": hit,
                            "location": location,
                            "context": context,
                            "edit_args": None,
                            "edit_via": edit_via,
                        })
                if total_count >= MAX_SEARCH_HITS:
                    break

        if warning is None and total_count >= MAX_SEARCH_HITS:
            warning = "Search stopped after %d matches; count may be incomplete." % MAX_SEARCH_HITS

        result = {
            "status": "ok",
            "matches": matches,
            "count": total_count,
            "returned": len(matches),
            "matched_case_sensitive": case_sensitive,
        }
        if total_count == 0 and document_has_tracked_deletions(doc):
            result["note"] = TRACKED_DELETION_HINT.strip()

        if warning is not None:
            result["truncated"] = True
            result["warning"] = warning
        elif shape_comment_warning is not None:
            result["warning"] = shape_comment_warning

        returned = len(matches)
        if returned < total_count and warning is None:
            result["hint"] = search_results_cap_hint(returned, total_count)

        return result


class AdvancedSearch(ToolBaseDummy):
    name: str | None = "advanced_search"
    description: str = "Full-text search with Snowball stemming. Supports boolean queries: AND (default), OR, NOT, NEAR/N. Language auto-detected from document locale. Returns matching paragraphs with context and nearest heading bookmark. Use around_page to restrict results near a specific page."
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": ("Search query. Examples: 'climate change', 'energy AND renewable', 'solar OR wind', 'climate NOT politics', 'ocean NEAR/3 warming'")},
            "max_results": {"type": "integer", "description": "Maximum results to return (default: 20)"},
            "context_paragraphs": {"type": "integer", "description": "Paragraphs of context around each match (default: 1)"},
            "around_page": {"type": "integer", "description": ("Restrict results to paragraphs near this 0-based page index (the user's page 2 is page=1; optional). Enables page numbers in results.")},
            "page_radius": {"type": "integer", "description": ("Page radius for around_page filter (default: 1, meaning +/-1 page)")},
            "include_pages": {"type": "boolean", "description": ("Add 0-based page numbers (the user's page 2 is page=1) to results. Automatic when around_page is set. (default: false)")},
        },
        "required": ["query"],
    }
    uno_services: list[str] | None = [TEXT_DOCUMENT_SERVICE]

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        query = kwargs.get("query")
        if not isinstance(query, str) or not query.strip():
            return self._tool_error("query is required.", code="INVALID_PARAM")

        idx_svc = ctx.services.writer_index
        around_page = kwargs.get("around_page")
        page_radius = kwargs.get("page_radius", 1)
        include_pages = kwargs.get("include_pages", False)

        if around_page is not None:
            include_pages = True

        try:
            result = idx_svc.search_boolean(ctx.doc, query, max_results=kwargs.get("max_results", 20), context_paragraphs=kwargs.get("context_paragraphs", 1))
        except ValueError as e:
            return self._tool_error(str(e), code="INVALID_PARAM")

        if include_pages and result.get("matches"):
            page_map = _build_page_map(ctx.doc)
            for m in result["matches"]:
                pi = m.get("paragraph_index")
                if pi is not None and pi in page_map:
                    m["page"] = page_map[pi]

            if around_page is not None:
                lo = around_page - page_radius
                hi = around_page + page_radius
                before_count = len(result["matches"])
                # Matches without a mapped page cannot be placed near any page.
                result["matches"] = [m for m in result["matches"] if m.get("page") is not None and lo <= m["page"] <= hi]
                result["returned"] = len(result["matches"])
                result["filtered_by_page"] = {"around_page": around_page, "page_radius": page_radius, "before_filter": before_count}

        return {"status": "ok", **result}


def _build_page_map(doc: Any) -> dict[int, int]:
    """Build a mapping of paragraph_index to 0-based page index.

    The map is rebuilt on every call: a document changes between calls. Uses
    with_view_cursor_left_body_locked to ensure controllers are unlocked before
    restoring the view cursor.
    """
    try:
        controller = doc.getCurrentController()
        vc = controller.getViewCursor()
    except Exception as exc:
        reraise_if_disposed(exc)
        log.exception("advanced_search: could not read the view cursor")
        return {}

    def _walk() -> dict[int, int]:
        page_map: dict[int, int] = {}
        try:
            text = doc.getText()
            enum = text.createEnumeration()
            idx = 0
            for para in iter_elements(enum):
                try:
                    vc.gotoRange(para.getStart(), False)
                    lo_page = vc.getPage()
                    # 0 = unset/not laid out; LibreOffice pages are 1-based.
                    if lo_page > 0:
                        page_map[idx] = lo_page - 1
                except Exception as exc:
                    reraise_if_disposed(exc)
                    log.debug("advanced_search: page lookup failed for paragraph %s", idx, exc_info=True)
                idx += 1
        except Exception as exc:
            reraise_if_disposed(exc)
            log.exception("advanced_search: page map walk failed")
        return page_map

    return with_view_cursor_left_body_locked(doc, vc, _walk)


class GetIndexStats(ToolBaseDummy):
    name: str | None = "get_index_stats"
    description: str = "Get search index statistics: paragraph count, unique stems, language, build time, and top 20 most frequent stems."
    parameters: dict[str, Any] | None = {"type": "object", "properties": {}, "required": []}
    uno_services: list[str] | None = [TEXT_DOCUMENT_SERVICE]

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        idx_svc = ctx.services.writer_index
        result = idx_svc.get_index_stats(ctx.doc)
        return {"status": "ok", **result}
