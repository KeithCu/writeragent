# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit guard ensuring every mutating tool and checked enum value has an edit-check Action or LEFT_OUT entry."""

from __future__ import annotations

import random
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from plugin.app import get_tools
from plugin.framework.tool import ToolBase, ToolRegistry
from tests.edit_checks.core import Action, Call
from tests.edit_checks.runner import registered_suites
from tests.edit_checks.writer import ADD_PARAGRAPH, SET_TABLE_CELL, WRITER_ACTIONS, sample_writer_snapshot

_DOC_TYPES = ("writer", "calc", "draw", "impress")

CHECKED_ENUM_PARAMS = frozenset({
    "target",
    "position",
    "action",
    "axis",
    "type",
    "region",
    "kind",
    "anchor",
})

# How many seeds to sample from each Action.make() so random enum choices are observed.
_ACTION_SAMPLE_SEEDS = 20

LeftOutKey = tuple[str, str] | tuple[str, str, str, Any]

# Tools and enum values deliberately excluded from edit-check Actions, with reasons.
# Keys:
#   ("*", tool_name)                        -> excluded across every app that exposes tool_name
#   (doc_type, tool_name)                   -> excluded for that app
#   (doc_type, tool_name, param, enum_val)  -> single enum value excluded for a covered tool
LEFT_OUT: dict[LeftOutKey, str] = {
    # --- Permanent exclusions ("for good") ----------------------------------
    ("*", "delegate_to_subagent"): "delegation tool; has no edit of its own",
    ("*", "document_redo"): "redo control; exercised directly by check_edits",
    ("*", "document_undo"): "undo control; exercised directly by check_edits",
    ("*", "image_extract_structure"): "needs an external vision model",
    ("*", "image_generate"): "needs an external image model",
    ("*", "math_run_symbolic"): "Python symbolic math tool; has no edit of its own",
    ("*", "python_delegate_domains"): "Python delegation tool; has no edit of its own",
    ("*", "python_run_script"): "Python tool; has no edit of its own",
    ("*", "tracking_manage"): "Track Changes is off for now",
    ("*", "tracking_show"): "Track Changes is off for now",
    ("*", "tracking_start"): "Track Changes is off for now",
    ("*", "tracking_stop"): "Track Changes is off for now",
    ("writer", "brainstorming_save_design_spec"): "planning tool; has no edit of its own",
    ("writer", "mail_merge_register_source"): "does not change the open document",
    ("writer", "mail_merge_run"): "does not change the open document",
    ("writer", "writing_plan_write_section"): "planning tool; has no edit of its own",
    # --- Covered tools: remaining enum values ("to do") ---------------------
    ("writer", "apply_content", "target", "beginning"): "to do",
    ("writer", "apply_content", "target", "end"): "to do",
    ("writer", "apply_content", "target", "selection"): "to do",
    ("writer", "apply_content", "target", "full_document"): "to do",
    ("writer", "apply_content", "position", "before"): "to do",
    ("writer", "page_set_header_footer_text", "region", "footer"): "to do",
    ("writer", "page_set_header_footer_text", "region", "header_first"): "to do",
    ("writer", "page_set_header_footer_text", "region", "footer_first"): "to do",
    ("writer", "page_set_header_footer_text", "region", "header_left"): "to do",
    ("writer", "page_set_header_footer_text", "region", "footer_left"): "to do",
    # --- Writer tools without actions yet ("to do") -------------------------
    ("writer", "apply_style"): "to do",
    ("writer", "bookmark_cleanup"): "to do",
    ("writer", "bookmark_create"): "to do",
    ("writer", "bookmark_delete"): "to do",
    ("writer", "bookmark_rename"): "to do",
    ("writer", "chart_delete"): "to do",
    ("writer", "chart_upsert"): "to do",
    ("writer", "comment_delete"): "to do",
    ("writer", "comment_edit"): "to do",
    ("writer", "comment_resolve"): "to do",
    ("writer", "comment_set_workflow"): "to do",
    ("writer", "document_set_properties"): "to do",
    ("writer", "embedded_insert"): "to do",
    ("writer", "field_delete"): "to do",
    ("writer", "field_insert"): "to do",
    ("writer", "field_update_all"): "to do",
    ("writer", "footnote_delete"): "to do",
    ("writer", "footnote_edit"): "to do",
    ("writer", "footnote_insert"): "to do",
    ("writer", "footnote_update_settings"): "to do",
    ("writer", "form_create"): "to do",
    ("writer", "form_create_control"): "to do",
    ("writer", "form_delete_control"): "to do",
    ("writer", "form_edit_control"): "to do",
    ("writer", "form_generate"): "to do",
    ("writer", "frame_delete"): "to do",
    ("writer", "frame_insert"): "to do",
    ("writer", "frame_set_properties"): "to do",
    ("writer", "image_crop_and_highlight"): "to do",
    ("writer", "image_delete"): "to do",
    ("writer", "image_insert"): "to do",
    ("writer", "image_replace"): "to do",
    ("writer", "image_set_properties"): "to do",
    ("writer", "index_add_mark"): "to do",
    ("writer", "index_create"): "to do",
    ("writer", "index_delete_toc_entry"): "to do",
    ("writer", "index_insert_toc_entry"): "to do",
    ("writer", "index_refresh_toc_entry"): "to do",
    ("writer", "index_update_all"): "to do",
    ("writer", "mail_merge_insert_field"): "to do",
    ("writer", "page_insert_break"): "to do",
    ("writer", "page_replace_header_footer_text"): "to do",
    ("writer", "page_set_columns"): "to do",
    ("writer", "page_set_style_properties"): "to do",
    ("writer", "page_set_watermark"): "to do",
    ("writer", "section_create"): "to do",
    ("writer", "section_delete"): "to do",
    ("writer", "section_rename"): "to do",
    ("writer", "section_set_columns"): "to do",
    ("writer", "section_set_margins"): "to do",
    ("writer", "section_set_password"): "to do",
    ("writer", "section_set_protection"): "to do",
    ("writer", "section_set_visibility"): "to do",
    ("writer", "shape_align"): "to do",
    ("writer", "shape_connect"): "to do",
    ("writer", "shape_create_diagram"): "to do",
    ("writer", "shape_delete"): "to do",
    ("writer", "shape_delete_many"): "to do",
    ("writer", "shape_distribute"): "to do",
    ("writer", "shape_group"): "to do",
    ("writer", "shape_ungroup"): "to do",
    ("writer", "shape_upsert"): "to do",
    ("writer", "shape_upsert_many"): "to do",
    ("writer", "style_clone"): "to do",
    ("writer", "style_create"): "to do",
    ("writer", "style_format_text"): "to do",
    ("writer", "style_import"): "to do",
    ("writer", "style_update"): "to do",
    ("writer", "table_delete"): "to do",
    ("writer", "table_insert"): "to do",
    ("writer", "table_manage_structure"): "to do",
    ("writer", "table_merge_cells"): "to do",
    ("writer", "table_split_cell"): "to do",
    # --- Calc tools without actions yet ("to do") ---------------------------
    ("calc", "cell_comment_add"): "to do",
    ("calc", "cell_comment_delete"): "to do",
    ("calc", "chart_delete"): "to do",
    ("calc", "chart_upsert"): "to do",
    ("calc", "conditional_formatting_add"): "to do",
    ("calc", "conditional_formatting_remove"): "to do",
    ("calc", "delete_structure"): "to do",
    ("calc", "document_set_properties"): "to do",
    ("calc", "form_create"): "to do",
    ("calc", "form_create_control"): "to do",
    ("calc", "form_delete_control"): "to do",
    ("calc", "form_edit_control"): "to do",
    ("calc", "form_generate"): "to do",
    ("calc", "image_crop_and_highlight"): "to do",
    ("calc", "image_delete"): "to do",
    ("calc", "image_insert"): "to do",
    ("calc", "image_replace"): "to do",
    ("calc", "image_set_properties"): "to do",
    ("calc", "insert_html"): "to do",
    ("calc", "insert_structure"): "to do",
    ("calc", "merge_cells"): "to do",
    ("calc", "named_range_add"): "to do",
    ("calc", "named_range_create_from_titles"): "to do",
    ("calc", "named_range_delete"): "to do",
    ("calc", "named_range_edit"): "to do",
    ("calc", "pivot_table_create"): "to do",
    ("calc", "pivot_table_delete"): "to do",
    ("calc", "pivot_table_refresh"): "to do",
    ("calc", "replace_cells"): "to do",
    ("calc", "set_style"): "to do",
    ("calc", "shape_align"): "to do",
    ("calc", "shape_connect"): "to do",
    ("calc", "shape_create_diagram"): "to do",
    ("calc", "shape_delete"): "to do",
    ("calc", "shape_delete_many"): "to do",
    ("calc", "shape_distribute"): "to do",
    ("calc", "shape_group"): "to do",
    ("calc", "shape_ungroup"): "to do",
    ("calc", "shape_upsert"): "to do",
    ("calc", "shape_upsert_many"): "to do",
    ("calc", "sheet_apply_filter"): "to do",
    ("calc", "sheet_clear_filter"): "to do",
    ("calc", "sheet_copy"): "to do",
    ("calc", "sheet_create"): "to do",
    ("calc", "sheet_delete"): "to do",
    ("calc", "sheet_hide"): "to do",
    ("calc", "sheet_move"): "to do",
    ("calc", "sheet_protect"): "to do",
    ("calc", "sheet_rename"): "to do",
    ("calc", "sheet_switch"): "to do",
    ("calc", "sort_range"): "to do",
    ("calc", "write_range"): "to do",
    # --- Draw tools without actions yet ("to do") ---------------------------
    ("draw", "apply_ppt_master_native_enhance"): "to do",
    ("draw", "apply_ppt_master_template_fill"): "to do",
    ("draw", "chart_delete"): "to do",
    ("draw", "chart_upsert"): "to do",
    ("draw", "design_apply"): "to do",
    ("draw", "document_set_properties"): "to do",
    ("draw", "export_presentation_project"): "to do",
    ("draw", "form_create"): "to do",
    ("draw", "form_create_control"): "to do",
    ("draw", "form_delete_control"): "to do",
    ("draw", "form_edit_control"): "to do",
    ("draw", "form_generate"): "to do",
    ("draw", "image_crop_and_highlight"): "to do",
    ("draw", "image_delete"): "to do",
    ("draw", "image_insert"): "to do",
    ("draw", "image_replace"): "to do",
    ("draw", "image_set_properties"): "to do",
    ("draw", "math_insert"): "to do",
    ("draw", "page_comment_add"): "to do",
    ("draw", "page_comment_delete"): "to do",
    ("draw", "placeholder_set_text"): "to do",
    ("draw", "shape_align"): "to do",
    ("draw", "shape_connect"): "to do",
    ("draw", "shape_create_diagram"): "to do",
    ("draw", "shape_delete"): "to do",
    ("draw", "shape_delete_many"): "to do",
    ("draw", "shape_distribute"): "to do",
    ("draw", "shape_fill_fields"): "to do",
    ("draw", "shape_group"): "to do",
    ("draw", "shape_ungroup"): "to do",
    ("draw", "shape_upsert"): "to do",
    ("draw", "shape_upsert_many"): "to do",
    ("draw", "slide_add"): "to do",
    ("draw", "slide_delete"): "to do",
    ("draw", "slide_duplicate"): "to do",
    ("draw", "slide_move"): "to do",
    ("draw", "slide_rename"): "to do",
    ("draw", "slide_set_header_footer"): "to do",
    ("draw", "slide_set_layout"): "to do",
    ("draw", "slide_set_master"): "to do",
    ("draw", "slide_set_notes"): "to do",
    ("draw", "slide_set_transition"): "to do",
    ("draw", "table_delete"): "to do",
    ("draw", "table_insert"): "to do",
    ("draw", "table_manage_structure"): "to do",
    ("draw", "table_set_cell"): "to do",
    # --- Impress tools without actions yet ("to do") ------------------------
    ("impress", "apply_ppt_master_native_enhance"): "to do",
    ("impress", "apply_ppt_master_template_fill"): "to do",
    ("impress", "chart_delete"): "to do",
    ("impress", "chart_upsert"): "to do",
    ("impress", "design_apply"): "to do",
    ("impress", "document_set_properties"): "to do",
    ("impress", "export_presentation_project"): "to do",
    ("impress", "form_create"): "to do",
    ("impress", "form_create_control"): "to do",
    ("impress", "form_delete_control"): "to do",
    ("impress", "form_edit_control"): "to do",
    ("impress", "form_generate"): "to do",
    ("impress", "image_crop_and_highlight"): "to do",
    ("impress", "image_delete"): "to do",
    ("impress", "image_insert"): "to do",
    ("impress", "image_replace"): "to do",
    ("impress", "image_set_properties"): "to do",
    ("impress", "math_insert"): "to do",
    ("impress", "page_comment_add"): "to do",
    ("impress", "page_comment_delete"): "to do",
    ("impress", "placeholder_set_text"): "to do",
    ("impress", "shape_align"): "to do",
    ("impress", "shape_connect"): "to do",
    ("impress", "shape_create_diagram"): "to do",
    ("impress", "shape_delete"): "to do",
    ("impress", "shape_delete_many"): "to do",
    ("impress", "shape_distribute"): "to do",
    ("impress", "shape_fill_fields"): "to do",
    ("impress", "shape_group"): "to do",
    ("impress", "shape_ungroup"): "to do",
    ("impress", "shape_upsert"): "to do",
    ("impress", "shape_upsert_many"): "to do",
    ("impress", "slide_add"): "to do",
    ("impress", "slide_delete"): "to do",
    ("impress", "slide_duplicate"): "to do",
    ("impress", "slide_move"): "to do",
    ("impress", "slide_rename"): "to do",
    ("impress", "slide_set_header_footer"): "to do",
    ("impress", "slide_set_layout"): "to do",
    ("impress", "slide_set_master"): "to do",
    ("impress", "slide_set_notes"): "to do",
    ("impress", "slide_set_transition"): "to do",
    ("impress", "table_delete"): "to do",
    ("impress", "table_insert"): "to do",
    ("impress", "table_manage_structure"): "to do",
    ("impress", "table_set_cell"): "to do",
}


def _domains_for_doc_type(registry: ToolRegistry, doc_type: str) -> list[str]:
    # Mirrors tests/doc/test_tool_description_reachability.py:_domains_for_doc_type.
    domains = {
        str(getattr(t, "specialized_domain"))
        for t in registry.get_tools(doc_type=doc_type, exclude_tiers=())
        if getattr(t, "specialized_domain", None)
    }
    return sorted(domains)


def _reachable_tools_for_doc_type(registry: ToolRegistry, doc_type: str) -> dict[str, ToolBase]:
    """Collect every tool reachable from *doc_type*'s main list or any base specialized domain."""
    tools: dict[str, ToolBase] = {}
    for tool in registry.get_tools(doc_type=doc_type):
        if tool.name:
            tools[tool.name] = tool
    for domain in _domains_for_doc_type(registry, doc_type):
        for tool in registry.get_tools(doc_type=doc_type, active_domain=domain):
            if tool.name:
                tools[tool.name] = tool
    return tools


def _checked_enums_in_schema(schema: Any, prefix: str = "") -> list[tuple[str, tuple[Any, ...], Any]]:
    """Return ``(param_path, enum_values, default)`` for every checked enum parameter in *schema*."""
    out: list[tuple[str, tuple[Any, ...], Any]] = []
    if not isinstance(schema, dict):
        return out
    props = schema.get("properties")
    if isinstance(props, dict):
        for prop_name, prop_schema in props.items():
            if not isinstance(prop_schema, dict):
                continue
            path = f"{prefix}.{prop_name}" if prefix else prop_name
            if prop_name in CHECKED_ENUM_PARAMS:
                enum_vals = prop_schema.get("enum")
                if isinstance(enum_vals, list):
                    out.append((path, tuple(enum_vals), prop_schema.get("default")))
                items = prop_schema.get("items")
                if isinstance(items, dict) and isinstance(items.get("enum"), list):
                    out.append((f"{path}[]", tuple(items["enum"]), prop_schema.get("default")))
            if "properties" in prop_schema:
                out.extend(_checked_enums_in_schema(prop_schema, path))
            items = prop_schema.get("items")
            if isinstance(items, dict):
                out.extend(_checked_enums_in_schema(items, f"{path}[]"))
    for branch_key in ("anyOf", "oneOf", "allOf"):
        branches = schema.get(branch_key)
        if isinstance(branches, list):
            for branch in branches:
                out.extend(_checked_enums_in_schema(branch, prefix))
    return out


def _extract_param_values(args: dict[str, Any], param_path: str, default: Any) -> set[Any]:
    """Read values produced by *args* for *param_path* (falling back to schema *default* when omitted)."""
    segments = param_path.split(".")

    def _walk(node: Any, idx: int) -> set[Any]:
        if not isinstance(node, dict):
            return set()
        seg = segments[idx]
        is_list = seg.endswith("[]")
        key = seg[:-2] if is_list else seg
        if idx == len(segments) - 1:
            if is_list:
                raw = node.get(key)
                if isinstance(raw, list):
                    return set(raw)
                return {default} if default is not None else set()
            if key in node and node[key] is not None:
                return {node[key]}
            return {default} if default is not None else set()
        child = node.get(key)
        if is_list:
            if not isinstance(child, list):
                return set()
            found: set[Any] = set()
            for elem in child:
                found.update(_walk(elem, idx + 1))
            return found
        return _walk(child, idx + 1)

    return _walk(args, 0)


def check_guard(
    registry: ToolRegistry,
    actions_by_app: Mapping[str, Sequence[Action[Any, Any]]],
    sample_snaps: Mapping[str, Callable[[], Any]],
    left_out: Mapping[LeftOutKey, str],
) -> list[str]:
    """Return every coverage or staleness violation for mutating tools and checked enum parameters."""
    findings: list[str] = []

    reachable_by_app: dict[str, dict[str, ToolBase]] = {}
    mutating_by_app: dict[str, dict[str, ToolBase]] = {}
    enums_by_app_tool: dict[tuple[str, str], dict[str, tuple[tuple[Any, ...], Any]]] = {}

    for doc_type in _DOC_TYPES:
        reachable = _reachable_tools_for_doc_type(registry, doc_type)
        reachable_by_app[doc_type] = reachable
        mutating = {name: t for name, t in reachable.items() if t.detects_mutation()}
        mutating_by_app[doc_type] = mutating
        for tool_name, tool in mutating.items():
            enums_by_app_tool[(doc_type, tool_name)] = {
                path: (vals, default) for path, vals, default in _checked_enums_in_schema(tool.get_parameters(doc_type))
            }

    covered_tools_by_app: dict[str, set[str]] = {dt: set() for dt in _DOC_TYPES}
    covered_enums_by_app: dict[str, set[tuple[str, str, Any]]] = {dt: set() for dt in _DOC_TYPES}

    # 1. Inspect every registered Action: verify its tool exists and record covered tools & enum values.
    for doc_type, actions in actions_by_app.items():
        if doc_type not in reachable_by_app:
            findings.append(f"unknown app {doc_type!r} in actions_by_app")
            continue
        reachable = reachable_by_app[doc_type]
        snap_fn = sample_snaps.get(doc_type)
        snap = snap_fn() if snap_fn is not None else None

        for action in actions:
            if action.tool not in reachable:
                findings.append(f"{doc_type}: Action {action.name!r} names unknown tool {action.tool!r}")
                continue
            if snap is None:
                continue
            saw_edit_call = False
            saw_any_call = False
            tool_enums = enums_by_app_tool.get((doc_type, action.tool), {})
            for seed in range(_ACTION_SAMPLE_SEEDS):
                call: Call[Any, Any] | None = action.make(snap, random.Random(seed))
                if call is None:
                    continue
                saw_any_call = True
                if call.expect_refused:
                    continue
                saw_edit_call = True
                covered_tools_by_app[doc_type].add(action.tool)
                for param_path, (_vals, default) in tool_enums.items():
                    for val in _extract_param_values(call.args, param_path, default):
                        covered_enums_by_app[doc_type].add((action.tool, param_path, val))
            if not saw_any_call:
                findings.append(f"{doc_type}: Action {action.name!r}.make() returned None on the sample snapshot")
            elif not saw_edit_call:
                # Expected-refusal actions are valid, but they do not credit tool or enum coverage.
                pass

    # 2. Check every mutating tool and its checked enum values per app.
    for doc_type in _DOC_TYPES:
        covered_tools = covered_tools_by_app[doc_type]
        covered_enums = covered_enums_by_app[doc_type]
        for tool_name in sorted(mutating_by_app[doc_type]):
            whole_left_out = (doc_type, tool_name) in left_out or ("*", tool_name) in left_out
            if tool_name not in covered_tools:
                if not whole_left_out:
                    findings.append(f"{doc_type}: mutating tool {tool_name!r} has no Action and is not in LEFT_OUT")
                continue
            if whole_left_out:
                findings.append(f"{doc_type}: tool {tool_name!r} has an Action; remove it from LEFT_OUT")
            for param_path, (enum_vals, _default) in enums_by_app_tool[(doc_type, tool_name)].items():
                for val in enum_vals:
                    enum_covered = (tool_name, param_path, val) in covered_enums
                    enum_left_out = (
                        (doc_type, tool_name, param_path, val) in left_out
                        or ("*", tool_name, param_path, val) in left_out
                    )
                    if not enum_covered and not enum_left_out:
                        findings.append(
                            f"{doc_type}: {tool_name} {param_path}={val!r} is used by no Action and not in LEFT_OUT"
                        )
                    elif enum_covered and enum_left_out:
                        findings.append(
                            f"{doc_type}: {tool_name} {param_path}={val!r} is covered by an Action; remove it from LEFT_OUT"
                        )

    # 3. Verify every LEFT_OUT entry names an existing mutating tool (and valid enum value) with a reason.
    for key, reason in left_out.items():
        if not isinstance(reason, str) or not reason.strip():
            findings.append(f"LEFT_OUT{key!r} must have a non-empty reason")
        if len(key) == 2:
            scope, tool_name = key
            if scope == "*":
                if not any(tool_name in mutating_by_app[dt] for dt in _DOC_TYPES):
                    findings.append(f"LEFT_OUT entry {key!r} names a tool that no longer exists as a mutating tool")
            elif scope not in _DOC_TYPES:
                findings.append(f"LEFT_OUT entry {key!r} has unknown app scope {scope!r}")
            elif tool_name not in mutating_by_app[scope]:
                findings.append(f"LEFT_OUT entry {key!r} names a tool that no longer exists in {scope}")
        elif len(key) == 4:
            scope, tool_name, param_path, enum_val = key
            scopes = _DOC_TYPES if scope == "*" else (scope,)
            if scope != "*" and scope not in _DOC_TYPES:
                findings.append(f"LEFT_OUT entry {key!r} has unknown app scope {scope!r}")
                continue
            matched_any = False
            for dt in scopes:
                tool_enums = enums_by_app_tool.get((dt, tool_name))
                if tool_enums is None:
                    continue
                if param_path in tool_enums and enum_val in tool_enums[param_path][0]:
                    matched_any = True
            if not matched_any:
                findings.append(
                    f"LEFT_OUT entry {key!r} names a tool, parameter, or enum value that no longer exists"
                )
        else:
            findings.append(f"LEFT_OUT key {key!r} must have 2 or 4 elements")

    return sorted(findings)


def _live_registry_and_suites() -> tuple[ToolRegistry, dict[str, Sequence[Action[Any, Any]]], dict[str, Callable[[], Any]]]:
    registry = get_tools()
    assert registry.tool_names, "Tool registry is empty (run `make manifest` first)."
    suites = registered_suites()
    actions_by_app = {s.doc_type: s.actions for s in suites}
    sample_snaps = {s.doc_type: s.sample_snapshot for s in suites}
    return registry, actions_by_app, sample_snaps


def test_edit_checks_guard_covers_all_mutating_tools_and_enums() -> None:
    """Every mutating tool and checked enum value per app has an Action or LEFT_OUT line, with no stale names."""
    registry, actions_by_app, sample_snaps = _live_registry_and_suites()
    for doc_type in _DOC_TYPES:
        assert _domains_for_doc_type(registry, doc_type), f"No domains found for {doc_type}"
    findings = check_guard(registry, actions_by_app, sample_snaps, LEFT_OUT)
    assert not findings, "Edit-check coverage guard failures:\n" + "\n".join(findings)


def test_edit_checks_guard_fails_when_an_action_is_removed() -> None:
    """Removing any single action covering a tool or enum value makes the guard fail immediately."""
    registry, actions_by_app, sample_snaps = _live_registry_and_suites()

    # Removing SET_TABLE_CELL leaves table_set_cell uncovered on Writer.
    without_table_cell = {
        **actions_by_app,
        "writer": tuple(a for a in WRITER_ACTIONS if a is not SET_TABLE_CELL),
    }
    findings_tool = check_guard(registry, without_table_cell, sample_snaps, LEFT_OUT)
    assert any("table_set_cell" in msg and "has no Action" in msg for msg in findings_tool), findings_tool

    # Removing ADD_PARAGRAPH leaves apply_content position='after' uncovered on Writer.
    without_add_para = {
        **actions_by_app,
        "writer": tuple(a for a in WRITER_ACTIONS if a is not ADD_PARAGRAPH),
    }
    findings_enum = check_guard(registry, without_add_para, sample_snaps, LEFT_OUT)
    assert any("apply_content" in msg and "position='after'" in msg for msg in findings_enum), findings_enum


def test_edit_checks_guard_fails_for_stale_action_and_left_out_entries() -> None:
    """An Action or LEFT_OUT entry naming a deleted tool or bad enum value fails the guard."""
    registry, actions_by_app, sample_snaps = _live_registry_and_suites()

    ghost_action = Action(
        name="ghost_edit",
        tool="nonexistent_tool_xyz",
        area="ghost",
        make=lambda _v, _r: Call(args={}, allowed=None, landed=lambda _b, _a: True),
    )
    findings_action = check_guard(
        registry,
        {**actions_by_app, "writer": (*WRITER_ACTIONS, ghost_action)},
        {"writer": sample_writer_snapshot},
        LEFT_OUT,
    )
    assert any("nonexistent_tool_xyz" in msg and "unknown tool" in msg for msg in findings_action), findings_action

    stale_left_out: dict[LeftOutKey, str] = {
        **LEFT_OUT,
        ("writer", "deleted_tool_abc"): "stale",
        ("writer", "apply_content", "target", "nowhere"): "stale enum",
    }
    findings_left_out = check_guard(registry, actions_by_app, sample_snaps, stale_left_out)
    assert any("deleted_tool_abc" in msg for msg in findings_left_out), findings_left_out
    assert any("'nowhere'" in msg for msg in findings_left_out), findings_left_out
