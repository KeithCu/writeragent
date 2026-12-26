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
from tests.edit_checks.writer import REFUSED_CALL, sample_writer_snapshot_for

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
    ("*", "document_save"): "saves the file; does not edit document content",
    ("*", "document_undo"): "undo control; exercised directly by check_edits",
    ("*", "image_extract_structure"): "needs an external vision model",
    ("*", "image_generate"): "needs an external image model",
    ("*", "math_run_symbolic"): "inserts a Writer formula or writes Calc cells; needs the Python worker",
    ("*", "python_delegate_domains"): "Python delegation tool; has no edit of its own",
    ("*", "python_run_script"): "can insert plots on the active Calc sheet; needs the Python worker",
    ("*", "tracking_manage"): "Track Changes is off for now",
    ("*", "tracking_show"): "Track Changes is off for now",
    ("*", "tracking_start"): "Track Changes is off for now",
    ("*", "tracking_stop"): "Track Changes is off for now",
    ("writer", "brainstorming_save_design_spec"): "inserts through apply_content, which has its own actions",
    ("writer", "mail_merge_register_source"): "does not change the open document",
    ("writer", "mail_merge_run"): "does not change the open document",
    ("writer", "writing_plan_write_section"): "inserts through apply_content, which has its own actions",
    # --- Covered tools: remaining enum values ("to do") ---------------------
    ("writer", "page_replace_header_footer_text", "region", "header"): "to do",
    ("writer", "page_replace_header_footer_text", "region", "header_first"): "to do",
    ("writer", "page_replace_header_footer_text", "region", "footer_first"): "to do",
    ("writer", "page_replace_header_footer_text", "region", "header_left"): "to do",
    ("writer", "page_replace_header_footer_text", "region", "footer_left"): "to do",
    ("writer", "page_set_header_footer_text", "region", "footer"): "to do",
    ("writer", "page_set_header_footer_text", "region", "header_first"): "to do",
    ("writer", "page_set_header_footer_text", "region", "footer_first"): "to do",
    ("writer", "page_set_header_footer_text", "region", "header_left"): "to do",
    ("writer", "page_set_header_footer_text", "region", "footer_left"): "to do",
    # --- Writer tools without actions yet ("to do") -------------------------
    ("writer", "bookmark_cleanup"): "to do",
    ("writer", "bookmark_create"): "to do",
    ("writer", "bookmark_delete"): "to do",
    ("writer", "bookmark_rename"): "to do",
    ("writer", "chart_delete"): "covered by object_actions",
    ("writer", "chart_upsert"): "covered by object_actions",
    ("writer", "comment_delete"): "to do",
    ("writer", "comment_edit"): "to do",
    ("writer", "comment_resolve"): "to do",
    ("writer", "comment_set_workflow"): "to do",
    ("writer", "document_set_properties"): "covered by object_actions",
    ("writer", "embedded_insert"): "covered by object_actions",
    ("writer", "field_delete"): "to do",
    ("writer", "field_insert"): "to do",
    ("writer", "field_update_all"): "to do",
    ("writer", "footnote_delete"): "to do",
    ("writer", "footnote_edit"): "to do",
    ("writer", "footnote_update_settings"): "to do",
    ("writer", "form_create"): "covered by object_actions",
    ("writer", "form_create_control"): "covered by object_actions",
    ("writer", "form_delete_control"): "covered by object_actions",
    ("writer", "form_edit_control"): "covered by object_actions",
    ("writer", "form_generate"): "covered by object_actions",
    ("writer", "frame_delete"): "covered by object_actions",
    ("writer", "frame_insert"): "covered by object_actions",
    ("writer", "frame_set_properties"): "covered by object_actions",
    ("writer", "image_crop_and_highlight"): "covered by object_actions",
    ("writer", "image_delete"): "covered by object_actions",
    ("writer", "image_insert"): "covered by object_actions",
    ("writer", "image_replace"): "covered by object_actions",
    ("writer", "image_set_properties"): "covered by object_actions",
    ("writer", "index_add_mark"): "to do",
    ("writer", "index_create"): "to do",
    ("writer", "index_delete_toc_entry"): "to do",
    ("writer", "index_insert_toc_entry"): "to do",
    ("writer", "index_refresh_toc_entry"): "to do",
    ("writer", "index_update_all"): "to do",
    ("writer", "mail_merge_insert_field"): "to do",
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
    ("writer", "shape_align"): "covered by object_actions",
    ("writer", "shape_connect"): "covered by object_actions",
    ("writer", "shape_create_diagram"): "covered by object_actions",
    ("writer", "shape_delete"): "covered by object_actions",
    ("writer", "shape_delete_many"): "covered by object_actions",
    ("writer", "shape_distribute"): "covered by object_actions",
    ("writer", "shape_group"): "covered by object_actions",
    ("writer", "shape_ungroup"): "covered by object_actions",
    ("writer", "shape_upsert"): "covered by object_actions",
    ("writer", "shape_upsert_many"): "covered by object_actions",
    # --- Calc tools without actions yet ("to do") ---------------------------
    ("calc", "chart_delete"): "covered by object_actions",
    ("calc", "chart_upsert"): "covered by object_actions",
    ("calc", "document_set_properties"): "covered by object_actions",
    ("calc", "form_create"): "covered by object_actions",
    ("calc", "form_create_control"): "covered by object_actions",
    ("calc", "form_delete_control"): "covered by object_actions",
    ("calc", "form_edit_control"): "covered by object_actions",
    ("calc", "form_generate"): "covered by object_actions",
    ("calc", "image_crop_and_highlight"): "covered by object_actions",
    ("calc", "image_delete"): "covered by object_actions",
    ("calc", "image_insert"): "covered by object_actions",
    ("calc", "image_replace"): "covered by object_actions",
    ("calc", "image_set_properties"): "covered by object_actions",
    ("calc", "shape_align"): "covered by object_actions",
    ("calc", "shape_connect"): "covered by object_actions",
    ("calc", "shape_create_diagram"): "covered by object_actions",
    ("calc", "shape_delete"): "covered by object_actions",
    ("calc", "shape_delete_many"): "covered by object_actions",
    ("calc", "shape_distribute"): "covered by object_actions",
    ("calc", "shape_group"): "covered by object_actions",
    ("calc", "shape_ungroup"): "covered by object_actions",
    ("calc", "shape_upsert"): "covered by object_actions",
    ("calc", "shape_upsert_many"): "covered by object_actions",
    # --- Draw tools without actions yet ("to do") ---------------------------
    ("draw", "apply_ppt_master_native_enhance"): "to do",
    ("draw", "apply_ppt_master_template_fill"): "to do",
    ("draw", "chart_delete"): "covered by object_actions",
    ("draw", "chart_upsert"): "covered by object_actions",
    ("draw", "design_apply"): "to do",
    ("draw", "document_set_properties"): "covered by object_actions",
    ("draw", "export_presentation_project"): (
        "requires the external PPT-Master data package (PPT_MASTER_DATA_ROOT), "
        "SVG-to-PPTX build pipeline, and host queue_executor main-thread dispatch"
    ),
    ("draw", "form_create"): "covered by object_actions",
    ("draw", "form_create_control"): "covered by object_actions",
    ("draw", "form_delete_control"): "covered by object_actions",
    ("draw", "form_edit_control"): "covered by object_actions",
    ("draw", "form_generate"): "covered by object_actions",
    ("draw", "image_crop_and_highlight"): "covered by object_actions",
    ("draw", "image_delete"): "covered by object_actions",
    ("draw", "image_insert"): "covered by object_actions",
    ("draw", "image_replace"): "covered by object_actions",
    ("draw", "image_set_properties"): "covered by object_actions",
    ("draw", "math_insert"): "covered by object_actions",
    ("draw", "page_comment_add"): "to do",
    ("draw", "page_comment_delete"): "to do",
    ("draw", "placeholder_set_text"): "to do",
    ("draw", "shape_align"): "covered by object_actions",
    ("draw", "shape_connect"): "covered by object_actions",
    ("draw", "shape_create_diagram"): "covered by object_actions",
    ("draw", "shape_delete"): "covered by object_actions",
    ("draw", "shape_delete_many"): "covered by object_actions",
    ("draw", "shape_distribute"): "covered by object_actions",
    ("draw", "shape_fill_fields"): "covered by object_actions",
    ("draw", "shape_group"): "covered by object_actions",
    ("draw", "shape_ungroup"): "covered by object_actions",
    ("draw", "shape_upsert"): "covered by object_actions",
    ("draw", "shape_upsert_many"): "covered by object_actions",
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
    ("impress", "chart_delete"): "covered by object_actions",
    ("impress", "chart_upsert"): "covered by object_actions",
    ("impress", "design_apply"): "to do",
    ("impress", "document_set_properties"): "covered by object_actions",
    ("impress", "export_presentation_project"): (
        "requires the external PPT-Master data package (PPT_MASTER_DATA_ROOT), "
        "SVG-to-PPTX build pipeline, and host queue_executor main-thread dispatch"
    ),
    ("impress", "form_create"): "covered by object_actions",
    ("impress", "form_create_control"): "covered by object_actions",
    ("impress", "form_delete_control"): "covered by object_actions",
    ("impress", "form_edit_control"): "covered by object_actions",
    ("impress", "form_generate"): "covered by object_actions",
    ("impress", "image_crop_and_highlight"): "covered by object_actions",
    ("impress", "image_delete"): "covered by object_actions",
    ("impress", "image_insert"): "covered by object_actions",
    ("impress", "image_replace"): "covered by object_actions",
    ("impress", "image_set_properties"): "covered by object_actions",
    ("impress", "math_insert"): "covered by object_actions",
    ("impress", "page_comment_add"): "to do",
    ("impress", "page_comment_delete"): "to do",
    ("impress", "placeholder_set_text"): "to do",
    ("impress", "shape_align"): "covered by object_actions",
    ("impress", "shape_connect"): "covered by object_actions",
    ("impress", "shape_create_diagram"): "covered by object_actions",
    ("impress", "shape_delete"): "covered by object_actions",
    ("impress", "shape_delete_many"): "covered by object_actions",
    ("impress", "shape_distribute"): "covered by object_actions",
    ("impress", "shape_fill_fields"): "covered by object_actions",
    ("impress", "shape_group"): "covered by object_actions",
    ("impress", "shape_ungroup"): "covered by object_actions",
    ("impress", "shape_upsert"): "covered by object_actions",
    ("impress", "shape_upsert_many"): "covered by object_actions",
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


def _tools_for_doc_type(registry: ToolRegistry, doc_type: str) -> dict[str, ToolBase]:
    """Collect every tool registered for *doc_type* across all tiers."""
    return {tool.name: tool for tool in registry.get_tools(doc_type=doc_type, exclude_tiers=()) if tool.name}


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
        reachable = _tools_for_doc_type(registry, doc_type)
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
            saw_any_call = False
            tool_enums = enums_by_app_tool.get((doc_type, action.tool), {})
            for seed in range(_ACTION_SAMPLE_SEEDS):
                action_snap = sample_writer_snapshot_for(action.name) if doc_type == "writer" else snap
                call: Call[Any, Any] | None = action.make(action_snap, random.Random(seed))
                if call is None:
                    continue
                saw_any_call = True
                if call.expect_refused:
                    # Expected-refusal actions are valid, but they do not credit tool or enum coverage.
                    continue
                covered_tools_by_app[doc_type].add(action.tool)
                for param_path, (_vals, default) in tool_enums.items():
                    for val in _extract_param_values(call.args, param_path, default):
                        covered_enums_by_app[doc_type].add((action.tool, param_path, val))
            if not saw_any_call:
                findings.append(f"{doc_type}: Action {action.name!r}.make() returned None on the sample snapshot")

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
        assert _tools_for_doc_type(registry, doc_type), f"No tools found for {doc_type}"
    findings = check_guard(registry, actions_by_app, sample_snaps, LEFT_OUT)
    assert not findings, "Edit-check coverage guard failures:\n" + "\n".join(findings)


def test_edit_checks_guard_fails_when_an_action_is_removed() -> None:
    """Removing a sole-cover action for a tool or enum value fails the guard; removing a refused action does not."""
    registry, actions_by_app, sample_snaps = _live_registry_and_suites()

    # Removing any sole-cover editing action on Writer or Calc triggers a guard finding.
    for app_name, action_name, expected_needle in (
        ("writer", "merge a block of cells", "table_merge_cells"),
        ("writer", "replace the full document starting with a paragraph", "target='full_document'"),
        ("writer", "apply a paragraph style at the beginning", "target='beginning'"),
        ("writer", "add a footnote", "footnote_insert"),
        ("calc", "clear_filter", "sheet_clear_filter"),
    ):
        drop = (
            {a.name for a in actions_by_app[app_name] if a.name.startswith("replace the full document")}
            if action_name.startswith("replace the full document")
            else {action_name}
        )
        trimmed = {
            **actions_by_app,
            app_name: tuple(a for a in actions_by_app[app_name] if a.name not in drop),
        }
        findings = check_guard(registry, trimmed, sample_snaps, LEFT_OUT)
        assert any(expected_needle in msg for msg in findings), (
            f"removing {app_name}/{action_name!r} did not flag {expected_needle!r}: {findings}"
        )

    without_refused = {
        **actions_by_app,
        "writer": tuple(a for a in actions_by_app["writer"] if a is not REFUSED_CALL),
    }
    assert check_guard(registry, without_refused, sample_snaps, LEFT_OUT) == []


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
        {**actions_by_app, "writer": (*actions_by_app["writer"], ghost_action)},
        sample_snaps,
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
