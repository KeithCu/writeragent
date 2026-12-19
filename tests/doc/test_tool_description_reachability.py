# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Lint: tool descriptions must not name tools the caller cannot invoke.

Scans each app's main list and base specialized domains (not sub-domain forms
such as ``python:writer``).
"""

from __future__ import annotations

import re
from typing import Any

from plugin.app import get_tools
from plugin.framework.tool import ToolBase, ToolRegistry

_DOC_TYPES = ("writer", "calc", "draw", "impress")

# Always skipped when scanning descriptions: main-chat delegation helper itself.
_SKIP_TOOL_NAMES = frozenset({"delegate_to_subagent"})

# Tool names that are also ordinary English words or parameter enum values (e.g.
# target='search'). Only flag them when written as a call (`search(`).
_WORD_TOOL_NAMES = frozenset({"search"})

# Legitimate mentions where naming an unreachable tool is accurate and non-misleading
# (analogies, negative contrasts, hedged clauses, cross-app docs, or round-trip contracts).
# Must stay empty of the five cases fixed by WA-API-DESCRIPTION-FIXES.
_ALLOWED: dict[tuple[str, str], str] = {
    ("apply_style", "style_format_text"): "Contrast explaining clear_direct vs style_format_text reset.",
    ("comment_list", "tracking_list"): "Analogy for clamping values below 1.",
    ("deep_research_search_web", "apply_content"): "Hedged: 'only when that tool is in your tool list'.",
    ("form_create_control", "shape_fill_fields"): "Negative contrast for paper-form blanks.",
    ("form_create_control", "shape_upsert"): "Negative contrast for paper-form blanks.",
    ("frame_set_properties", "shape_upsert"): "Negative contrast for Word text boxes.",
    ("get_content", "apply_content"): "Core reader param explains round-trip contract with apply_content.",
    ("image_extract_structure", "image_list"): "Explicitly labeled '(images domain)' as source of image_name.",
    ("image_get", "get_content"): "Cross-app description explicitly qualified 'on Writer/Calc'.",
    ("image_get", "get_sheet_summary"): "Cross-app description explicitly qualified 'on Writer/Calc'.",
    ("image_get", "image_list"): "Cross-app description explicitly qualified 'on Writer/Calc'.",
    ("index_add_mark", "field_insert"): "Negative contrast ('Do not use field_insert').",
    ("page_replace_header_footer_text", "apply_content"): "Analogy to apply_content search-replace.",
    ("page_set_header_footer_text", "apply_content"): "Analogy to StarWriter import used by apply_content.",
    ("peer_send_result", "workflow_finished"): "Peers run inside specialized loops where workflow_finished exists.",
    ("peer_send_work", "workflow_finished"): "Peers run inside specialized loops where workflow_finished exists.",
    ("read_range", "write_range"): "Core reader description contrasts with write_range.",
    ("shape_get_summary", "frame_get_info"): "Explains why Writer frames omit size in this summary.",
    ("shape_get_summary", "image_get_info"): "Explains why Writer pictures omit size in this summary.",
    ("sort_range", "write_range"): "Negative contrast ('not rewrite the block with write_range').",
    ("style_create", "apply_content"): "Explains conditional style behavior on rewrite.",
    ("style_get_info", "page_get_style_properties"): "Analogy describing shared payload shape.",
}

# Known instructive cross-domain mentions tracked as follow-up debt (do not treat
# as approved patterns). Follow-up: reword or add to required_core_tools.
# Must stay empty of the five cases fixed by WA-API-DESCRIPTION-FIXES.
_KNOWN_UNREACHABLE: dict[tuple[str, str], str] = {
    ("comment_add", "comment_list"): "Follow-up: main list lacks comment_list (separate from comment_resolve fix).",
    ("image_crop_and_highlight", "image_get"): "Follow-up: images domain instructs calling image_get.",
    ("image_insert", "page_set_style_properties"): "Follow-up: images domain instructs calling page_set_style_properties.",
    ("image_list", "shape_delete"): "Follow-up: images domain references shape_delete for shape_index.",
    ("python_run_script", "image_insert"): "Follow-up: python domain plot recipe instructs calling image_insert.",
    ("shape_upsert", "page_get_info"): "Follow-up: Calc shapes domain lacks page_get_info.",
    ("shape_upsert", "shape_get_tree"): "Follow-up: Writer/Calc shapes domain lacks shape_get_tree.",
    ("sheet_create", "write_range"): "Follow-up: sheets domain instructs calling write_range after create.",
}

# Matches a delegation clause like:
#   delegate_to_subagent(domain='comments')
#   delegate domain='sheets'
#   in domain='comments'
# Tool names appearing inside the same sentence as a delegation marker are skipped
# when the tool itself is in the main list (where delegation is available).
_DELEGATION_RE = re.compile(
    r"delegate_to_subagent\b|\bdelegate\b|\bdelegat(?:e|ing)\s+to\b|\bdomain\s*=",
    re.IGNORECASE,
)


def _iter_description_texts(tool: ToolBase, doc_type: str) -> list[tuple[str, str]]:
    """Return (field_label, text) pairs for a tool's description and parameter descriptions."""
    out: list[tuple[str, str]] = []
    desc = tool.get_description(doc_type)
    if desc:
        out.append(("description", desc))

    # Walks properties and items only; anyOf/oneOf schemas are not currently scanned.
    def _walk(schema: Any, path: str) -> None:
        if not isinstance(schema, dict):
            return
        props = schema.get("properties")
        if isinstance(props, dict):
            for prop_name, prop_schema in props.items():
                if not isinstance(prop_schema, dict):
                    continue
                pdesc = prop_schema.get("description")
                if isinstance(pdesc, str) and pdesc:
                    out.append((f"param.{prop_name}" if not path else f"{path}.{prop_name}", pdesc))
                _walk(prop_schema, f"{path}.{prop_name}" if path else f"param.{prop_name}")
        items = schema.get("items")
        if isinstance(items, dict):
            _walk(items, f"{path}[]" if path else "items")

    _walk(tool.get_parameters(doc_type), "")
    return out


def _domains_for_doc_type(registry: ToolRegistry, doc_type: str) -> list[str]:
    # Matches plugin/framework/tool.py:_is_specialized_domain_tool: some tools
    # (document_research, deep_research, brainstorming, writing_plan, peer) set
    # specialized_domain directly on ToolBase subclasses, not ToolSpecialBase.
    domains = {
        str(getattr(t, "specialized_domain"))
        for t in registry.get_tools(doc_type=doc_type, exclude_tiers=())
        if getattr(t, "specialized_domain", None)
    }
    return sorted(domains)


def _toolsets_for_doc_type(registry: ToolRegistry, doc_type: str) -> list[tuple[str, list[ToolBase]]]:
    toolsets: list[tuple[str, list[ToolBase]]] = [
        (f"{doc_type}:main", registry.get_tools(doc_type=doc_type)),
    ]
    for domain in _domains_for_doc_type(registry, doc_type):
        toolsets.append(
            (f"{doc_type}:domain={domain}", registry.get_tools(doc_type=doc_type, active_domain=domain))
        )
    return toolsets


def _split_sentences(text: str) -> list[str]:
    return re.split(r"(?<=[.!?])\s+|\n+", text)


def _find_unreachable_mentions(registry: ToolRegistry) -> list[str]:
    all_names = sorted(
        (n for n in registry.tool_names if n not in _SKIP_TOOL_NAMES),
        key=len,
        reverse=True,
    )
    name_re = re.compile(r"\b(" + "|".join(re.escape(n) for n in all_names) + r")\b")

    findings: list[str] = []
    seen: set[tuple[str, str, str, str]] = set()
    for doc_type in _DOC_TYPES:
        for toolset_label, tools in _toolsets_for_doc_type(registry, doc_type):
            available = {t.name for t in tools if t.name}
            is_main = toolset_label.endswith(":main")
            for tool in tools:
                if not tool.name:
                    continue
                for field, text in _iter_description_texts(tool, doc_type):
                    for sentence in _split_sentences(text):
                        if is_main and _DELEGATION_RE.search(sentence):
                            continue
                        for match in name_re.finditer(sentence):
                            named = match.group(1)
                            if named in _WORD_TOOL_NAMES and sentence[match.end():match.end() + 1] != "(":
                                continue
                            if named == tool.name or named in available:
                                continue
                            if (tool.name, named) in _ALLOWED or (tool.name, named) in _KNOWN_UNREACHABLE:
                                continue
                            key = (toolset_label, tool.name, field, named)
                            if key not in seen:
                                seen.add(key)
                                findings.append(
                                    f"{toolset_label} tool {tool.name!r} ({field}) names unreachable tool {named!r}"
                                )
    return sorted(findings)


def test_tool_descriptions_only_name_reachable_tools() -> None:
    registry = get_tools()
    assert registry.tool_names, "Tool registry is empty (run `make manifest` first)."
    for doc_type in _DOC_TYPES:
        assert _domains_for_doc_type(registry, doc_type), f"No domains found for {doc_type}"
    findings = _find_unreachable_mentions(registry)
    assert not findings, (
        "Tool descriptions name tools unreachable in the caller's toolset:\n"
        + "\n".join(findings)
    )
