# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""The calls ``mcp_typing_check`` makes: one or more for every MCP tool.

``FIXTURE`` builds the document of each kind once. ``EDITS`` must change that
document, ``KEEPS`` must leave it as it is. A tool that MCP lists and that is
in none of ``EDITS``, ``KEEPS`` and ``LEFT_OUT`` fails the check, so a new tool
can't be forgotten. ``KNOWN`` holds LibreOffice's own bugs: they are printed, but
don't fail the check.

In arguments, ``@OUT@`` is a folder for files, ``@EXT@`` the native
extension, ``@PNG@`` a small picture like one of the user's (Writer gets a link
to it) and ``@TEMP_PNG@`` one in the temp folder (always embedded),
``@IMAGE@``, ``@TABLE@`` and ``@COMMENT@`` the names LibreOffice gave to the
picture, the table and the comment of the fixture.
"""

from __future__ import annotations

from typing import Any

Call = tuple[str, dict[str, Any]]

# The user types in the empty second paragraph in front of this text, in cell A3 of the first sheet, or in the shape USER. The program makes these places before it runs FIXTURE.
WRITER_HTML = "<h1>Alpha heading</h1><p>alpha text</p><h2>Bravo heading</h2><p>bravo text</p><p>charlie text</p><p>delta text</p><p>echo text</p><p>foxtrot text</p><p>golf text</p>"


def _at(text: str, **more: Any) -> dict[str, Any]:
    return {"target": "search", "old_content": text, **more}


def _box(name: str, x: int, y: int, **more: Any) -> dict[str, Any]:
    return {"action": "create", "shape_type": "rectangle", "name": name, "x": x, "y": y, "width": 1500, "height": 900, **more}


_ROWS = {"headers": ["a", "b"], "rows": [["x", 1], ["y", 2]]}

# Shapes, pictures and form controls work in all four kinds.
_VISUAL_FIXTURE: list[Call] = [
    ("shape_upsert", _box("S1", 1000, 9000, text="one")),
    ("shape_upsert", _box("S2", 4000, 9500)),
    ("shape_upsert", _box("S3", 9000, 10600)),
    ("shape_upsert", _box("G1", 1000, 12000)),
    ("shape_upsert", _box("G2", 4000, 12000)),
    ("shape_group", {"indices": ["G1", "G2"], "name": "GROUP"}),
    ("form_create_control", {"control": "text", "name": "CTL", "label": "Name"}),
]
_VISUAL_EDITS: list[Call] = [
    ("shape_upsert", _box("NEW", 1000, 14000, text="new")),
    ("shape_upsert", {"action": "edit", "name": "S1", "text": "changed", "fill_color": "red"}),
    ("shape_upsert_many", {"shapes": [_box("N1", 1000, 14000), _box("N2", 4000, 14000)]}),
    ("shape_align", {"indices": ["S1", "S2"], "alignment": "top"}),
    ("shape_distribute", {"indices": ["S1", "S2", "S3"], "axis": "vertical"}),
    ("shape_connect", {"start": "S1", "end": "S2"}),
    ("shape_create_diagram", {"layout": "horizontal_flow", "nodes": [{"id": "a", "text": "A"}, {"id": "b", "text": "B"}], "connections": [{"from": "a", "to": "b"}]}),
    ("shape_group", {"indices": ["S1", "S2"], "name": "GNEW"}),
    ("shape_ungroup", {"name": "GROUP"}),
    ("shape_delete", {"name": "S3"}),
    ("shape_delete_many", {"indices": ["S1", "S2"]}),
    ("image_set_properties", {"name": "@IMAGE@", "width_mm": 20, "height_mm": 20}),
    ("image_replace", {"name": "@IMAGE@", "path": "@PNG@", "width_mm": 15}),
    ("image_crop_and_highlight", {"name": "@IMAGE@", "crop_box": [2, 2, 10, 10]}),
    ("image_delete", {"name": "@IMAGE@"}),
    ("chart_upsert", {"name": "CHART", "title": "Changed"}),
    ("chart_delete", {"name": "CHART"}),
    ("form_create_control", {"control": "checkbox", "name": "NEWCTL", "label": "Yes"}),
    ("form_create", {"fields": [{"control": "text", "name": "F1", "label": "One"}, {"control": "checkbox", "name": "F2", "label": "Two"}]}),
    ("form_edit_control", {"name": "CTL", "text": "filled"}),
    ("form_delete_control", {"name": "CTL"}),
    ("document_set_properties", {"subject": "a subject"}),
]
_VISUAL_KEEPS: list[Call] = [
    ("shape_count", {}),
    ("shape_get_summary", {}),
    ("image_list", {}),
    ("image_get_info", {"name": "@IMAGE@"}),
    ("image_get", {"image": "@IMAGE@"}),
    ("image_list_nearby_files", {}),
    ("chart_list", {}),
    ("chart_get_info", {"name": "CHART"}),
    ("form_list_controls", {}),
    ("document_list_open", {}),
    ("document_get_properties", {}),
    ("document_export", {"path": "@OUT@/export.pdf"}),
    ("manual_read", {}),
    ("memory_upsert", {"key": "color", "content": "blue"}),
    ("python_run_script", {"code": "result = 1 + 1"}),
    ("research_list_nearby_files", {}),
]

_WRITER_FIXTURE: list[Call] = [
    ("style_update", {"style": "Heading 1", "family": "ParagraphStyles", "property_updates": {"CharHeight": 40}}),
    ("document_export", {"path": "@OUT@/styles.odt"}),
    ("style_update", {"style": "Heading 1", "family": "ParagraphStyles", "property_updates": {"CharHeight": 18}}),
    ("apply_content", {"content": [WRITER_HTML], "target": "end"}),
    ("apply_content", {"content": ["<table><tr><td>c1</td><td>c2</td></tr><tr><td>c3</td><td>c4</td></tr></table><p>hotel text</p>"], "target": "end"}),
    ("section_create", {"name": "SEC", "locator": "heading_text:Bravo heading"}),
    ("index_create", {"kind": "toc", **_at("foxtrot text")}),
    ("comment_add", {"content": "a comment", "search": "charlie"}),
    ("comment_set_workflow", {"content": "status: running"}),
    ("footnote_insert", {"note": "footnote", "text": "a note", "insert_after": "delta"}),
    ("frame_insert", {"name": "FRAME", "text": "framed", "width_mm": 30, "height_mm": 10, **_at("echo text")}),
    ("field_insert", {"field": "PageNumber", **_at("golf text")}),
    ("page_set_header_footer_text", {"region": "header", "content": "head line"}),
    ("image_insert", {"path": "@TEMP_PNG@", "locator": "heading_text:Alpha heading"}),
    ("chart_upsert", {"name": "CHART", "chart_type": "column", **_ROWS}),
    ("bookmark_create", {"name": "MARK"}),
]
_WRITER_EDITS: list[Call] = [
    ("apply_content", {"content": ["added line"], "target": "end"}),
    ("apply_content", {"content": ["<h2>top</h2><p>line</p>"], "target": "beginning"}),
    ("apply_content", {"content": ["ALPHA"], **_at("alpha text")}),
    ("apply_content", {"content": ["<p>before</p><table><tr><td>1</td></tr></table>"], **_at("bravo text", position="before")}),
    ("apply_style", {"style": "Heading 3", "family": "ParagraphStyles", **_at("alpha text")}),
    ("style_format_text", {"properties": {"CharWeight": 150}, **_at("alpha")}),
    ("style_update", {"style": "Heading 1", "family": "ParagraphStyles", "property_updates": {"CharHeight": 30}}),
    ("style_clone", {"style": "Heading 1", "new_style": "Copied", "family": "ParagraphStyles"}),
    ("style_create", {"style": "NewStyle", "family": "ParagraphStyles"}),
    ("style_import", {"path": "@OUT@/styles.odt", "overwrite": True}),
    ("bookmark_create", {"name": "NEWMARK"}),
    ("bookmark_rename", {"old_name": "MARK", "new_name": "MARK2"}),
    ("bookmark_delete", {"name": "MARK"}),
    ("comment_add", {"content": "new comment", "search": "alpha text"}),
    ("comment_edit", {"name": "@COMMENT@", "content": "other words"}),
    ("comment_resolve", {"name": "@COMMENT@", "resolution": "done"}),
    ("comment_delete", {"name": "@COMMENT@"}),
    ("comment_set_workflow", {"content": "status: paused"}),
    ("embedded_insert", {"object_type": "spreadsheet", "data": [["a", 1]], **_at("alpha text")}),
    ("field_insert", {"field": "PageCount", **_at("alpha text")}),
    ("field_delete", {"ids": [1]}),
    ("mail_merge_insert_field", {"column_name": "Name", "data_source_name": "Src", "table_name": "T", **_at("alpha text")}),
    ("footnote_insert", {"note": "endnote", "text": "end note", "insert_after": "alpha"}),
    ("footnote_edit", {"note": "footnote", "index": 0, "text": "other note"}),
    ("footnote_delete", {"note": "footnote", "index": 0}),
    ("footnote_update_settings", {"note": "footnote", "properties": {"Prefix": "["}}),
    ("frame_insert", {"name": "FRAME2", "text": "two", "width_mm": 30, "height_mm": 10, **_at("alpha text")}),
    ("frame_set_properties", {"name": "FRAME", "width_mm": 50}),
    ("frame_delete", {"name": "FRAME"}),
    ("image_insert", {"path": "@PNG@", "locator": "heading_text:Bravo heading"}),
    ("index_create", {"kind": "alphabetical", **_at("alpha text")}),
    ("index_add_mark", {"text": "alpha", **_at("alpha text")}),
    ("index_insert_toc_entry", {"content": "New entry", "position": "end"}),
    ("index_refresh_toc_entry", {"old_content": "Bravo", "content": "BRAVO"}),
    ("index_delete_toc_entry", {"old_content": "Bravo"}),
    ("page_insert_break", {"before_text": "alpha text"}),
    ("page_set_columns", {"column_count": 2}),
    ("page_set_header_footer_text", {"region": "footer", "content": "<b>foot</b>"}),
    ("page_replace_header_footer_text", {"region": "header", "old_content": "head", "content": "HEAD"}),
    ("page_set_style_properties", {"left_margin_mm": 30}),
    ("page_set_watermark", {"text": "DRAFT"}),
    ("section_create", {"name": "SEC2", "locator": "heading_text:Alpha heading"}),
    ("section_rename", {"name": "SEC", "new_name": "SEC3"}),
    ("section_set_columns", {"name": "SEC", "column_count": 2}),
    ("section_set_margins", {"name": "SEC", "left_mm": 5}),
    ("section_set_password", {"name": "SEC", "password": "pw"}),
    ("section_set_protection", {"name": "SEC", "protected": True}),
    ("section_set_visibility", {"name": "SEC", "visible": False}),
    ("section_delete", {"name": "SEC"}),
    ("table_insert", {"rows": 2, "columns": 2}),
    ("table_insert", {"rows": 2, "columns": 2, "parent": "@TABLE@", "cell": "B2"}),
    ("table_set_cell", {"name": "@TABLE@", "cell": "A1", "text": "set"}),
    ("table_manage_structure", {"action": "insert", "axis": "row", "name": "@TABLE@", "index": 1}),
    ("table_merge_cells", {"name": "@TABLE@", "cell_range": "A1:B1"}),
    ("table_split_cell", {"name": "@TABLE@", "cell": "A2", "direction": "columns", "parts": 2}),
    ("table_delete", {"name": "@TABLE@"}),
    ("math_run_symbolic", {"helper": "latex_to_math_object", "params": {"latex": "x^2"}}),
]
_WRITER_KEEPS: list[Call] = [
    ("style_list", {}),
    ("get_content", {"scope": "full"}),
    ("get_content", {"scope": "selection"}),
    ("get_tree", {}),
    ("search", {"pattern": "charlie"}),
    ("bookmark_list", {}),
    ("bookmark_get", {"name": "MARK"}),
    ("bookmark_resolve", {"name": "MARK"}),
    ("bookmark_cleanup", {}),
    ("comment_list", {}),
    ("comment_check_stop", {}),
    ("comment_get_workflow", {}),
    ("comment_scan_tasks", {}),
    ("field_list", {}),
    ("field_update_all", {}),
    ("footnote_list", {"note": "footnote"}),
    ("footnote_get_settings", {"note": "footnote"}),
    ("frame_list", {}),
    ("frame_get_info", {"name": "FRAME"}),
    ("index_list", {}),
    ("index_update_all", {}),
    ("index_list_cites", {}),
    ("index_list_toc_entries", {}),
    ("mail_merge_list_fields", {}),
    ("mail_merge_list_sources", {}),
    ("nav_get_heading", {"locator": "paragraph:3", "direction": "next"}),
    ("nav_get_surroundings", {"locator": "paragraph:3"}),
    ("nav_list_heading_children", {"locator": "heading_text:Alpha heading"}),
    ("page_get_columns", {}),
    ("page_get_header_footer_text", {"region": "header"}),
    ("page_get_objects", {"page": 0}),
    ("page_get_style_properties", {}),
    ("page_get_watermark", {}),
    ("section_list", {}),
    ("section_get_info", {"name": "SEC"}),
    ("section_read", {"name": "SEC"}),
    ("style_get_info", {"style": "Heading 1", "family": "ParagraphStyles"}),
    ("table_list", {}),
    ("table_get_cells", {"name": "@TABLE@"}),
    ("tracking_list", {}),
    ("document_save", {"path": "@OUT@/saved@EXT@"}),
]

_CALC_FIXTURE: list[Call] = [
    ("write_range", {"range": ["C1:E5"], "values": [["name", "amount", "kind"], ["w", 5, "p"], ["v", 3, "q"], ["u", 9, "p"], ["t", 1, "q"]]}),
    ("write_range", {"range": ["C30"], "values": [["last row"]]}),
    ("write_range", {"range": ["M1"], "values": [["last column"]]}),
    ("sheet_create", {"sheet": "Second"}),
    ("sheet_create", {"sheet": "Third"}),
    ("write_range", {"range": ["Third.A1:B3"], "values": [["k", "n"], ["a", 1], ["b", 5]]}),
    ("sheet_apply_filter", {"range": "Third.A1:B3", "has_header": True, "criteria": [{"field": 1, "operator": "greater", "value": 2, "is_numeric": True}]}),
    ("cell_comment_add", {"cell": "D2", "text": "a comment"}),
    ("named_range_add", {"name": "RNG", "content": "$Sheet1.$D$2:$D$5"}),
    ("conditional_formatting_add", {"range": "D2:D5", "operator": "GREATER", "formula1": "3", "bold": True}),
    ("chart_upsert", {"name": "CHART", "chart_type": "column", "data_range": "C1:D5"}),
    ("pivot_table_create", {"name": "PIVOT", "source_range": "C1:E5", "destination_cell": "A1", "destination_sheet": "Second", "row_fields": ["kind"], "data_fields": ["amount"]}),
    ("image_insert", {"path": "@TEMP_PNG@"}),
]
_CALC_EDITS: list[Call] = [
    ("write_range", {"range": ["C12"], "values": [["added"]]}),
    ("write_range", {"range": ["G2:H3"], "values": [[1, 2], ["=D2+1", "x"]]}),
    ("insert_html", {"cell": "C14", "html": "<b>rich</b> text"}),
    ("set_style", {"range": ["C2:D3"], "bold": True, "bg_color": "yellow"}),
    ("merge_cells", {"range": "G5:H6"}),
    ("sort_range", {"range": "C1:E5", "sort_column": 1, "has_header": True}),
    ("replace_cells", {"search": "name", "replace": "NAME"}),
    ("insert_structure", {"structure_type": "rows", "start": 20}),
    ("insert_structure", {"structure_type": "columns", "start": "G"}),
    ("insert_structure", {"structure_type": "rows", "start": 1}),
    ("insert_structure", {"structure_type": "columns", "start": "A"}),
    ("delete_structure", {"structure_type": "rows", "start": 5, "confirm": True}),
    ("delete_structure", {"structure_type": "rows", "start": 1, "confirm": True}),
    ("cell_comment_add", {"cell": "C5", "text": "new comment"}),
    ("cell_comment_delete", {"cell": "D2"}),
    ("conditional_formatting_add", {"range": "C1:C5", "operator": "EQUAL", "formula1": '"w"', "bg_color": "red"}),
    ("conditional_formatting_remove", {"range": "D2:D5"}),
    ("named_range_add", {"name": "Rate_two", "content": "$Sheet1.$C$1"}),
    ("named_range_create_from_titles", {"range": "C1:E5", "border": "top"}),
    ("named_range_edit", {"name": "RNG", "new_name": "Rate_three"}),
    ("named_range_delete", {"name": "RNG"}),
    ("pivot_table_create", {"name": "PIVOT2", "source_range": "C1:E5", "destination_cell": "S1", "row_fields": ["name"], "data_fields": ["amount"]}),
    ("pivot_table_delete", {"name": "PIVOT"}),
    ("sheet_create", {"sheet": "New"}),
    ("sheet_create", {"sheet": "NewFirst", "position": 0}),
    ("sheet_copy", {"source": "Second", "new_name": "Copy"}),
    ("sheet_rename", {"old_name": "Second", "new_name": "Other"}),
    ("sheet_move", {"sheet": "Second", "position": 0}),
    ("sheet_hide", {"sheet": "Second"}),
    ("sheet_protect", {"sheet": "Second", "protect": True}),
    ("sheet_delete", {"sheet": "Third"}),
    ("sheet_clear_filter", {"range": "Third.A1:B3"}),
    ("sheet_apply_filter", {"range": "C1:E5", "has_header": True, "criteria": [{"field": 1, "operator": "greater", "value": 2, "is_numeric": True}]}),
    ("image_insert", {"path": "@PNG@", "width_mm": 12}),
    ("chart_upsert", {"name": "CHART2", "chart_type": "bar", "data_range": "C1:D5"}),
]
_CALC_KEEPS: list[Call] = [
    ("style_list", {}),
    ("read_range", {"range": ["C1:E5"]}),
    ("get_sheet_summary", {}),
    ("detect_errors", {}),
    ("evaluate_formula", {"formula": "=SUM(D2:D5)"}),
    ("search_cells", {"pattern": "w"}),
    ("list_functions", {"filter": "SUM"}),
    ("cell_comment_list", {}),
    ("conditional_formatting_list", {}),
    ("named_range_list", {}),
    ("named_range_get_info", {"name": "RNG"}),
    ("pivot_table_list", {}),
    ("pivot_table_refresh", {"name": "PIVOT"}),
    ("sheet_list", {}),
    ("sheet_get_filter", {"range": "C1:E5"}),
    ("tracking_list", {}),
    ("document_save", {"path": "@OUT@/saved@EXT@"}),
]

_DRAW_FIXTURE: list[Call] = [
    ("slide_add", {"page": 1, "activate": False}),
    ("page_comment_add", {"text": "a comment", "page": 0}),
    ("image_insert", {"path": "@PNG@", "page": 0, "x_mm": 150, "y_mm": 100}),
    ("chart_upsert", {"name": "CHART", "page": 0, "chart_type": "column", **_ROWS}),
    ("table_insert", {"rows": 2, "columns": 2, "page": 0, "x": 15000, "y": 1000, "width": 5000, "height": 2000}),
]
_DRAW_EDITS: list[Call] = [
    ("image_insert", {"path": "@PNG@"}),
    ("image_insert", {"path": "@PNG@", "page": 0, "x_mm": 120, "y_mm": 100}),
    ("math_insert", {"formula_type": "latex", "formula": "x^2", "page": 0, "x": 12000, "y": 12000}),
    ("page_comment_add", {"text": "new comment", "page": 0}),
    ("page_comment_delete", {"index": 0, "page": 0}),
    ("shape_fill_fields", {"page": 0, "fields": [{"name": "S2", "value": "filled"}]}),
    ("slide_add", {"page": 2}),
    ("slide_add", {"page": 0}),
    ("slide_duplicate", {"page": 1}),
    ("slide_delete", {"page": 1}),
    ("slide_move", {"from_page": 1, "to_page": 0}),
    ("slide_rename", {"page": 1, "name": "Renamed"}),
    ("table_insert", {"rows": 2, "columns": 2, "page": 0}),
    ("table_set_cell", {"name": "@TABLE@", "cell": "A1", "text": "set", "page": 0}),
    ("table_manage_structure", {"action": "insert", "axis": "row", "name": "@TABLE@", "index": 1, "page": 0}),
    ("table_delete", {"name": "@TABLE@", "page": 0}),
]
_DRAW_KEEPS: list[Call] = [
    ("get_deck_info", {}),
    ("page_comment_list", {}),
    ("shape_get_tree", {"page": 0}),
    ("slide_get_master", {"page": 0}),
    ("slide_list", {}),
    ("slide_list_masters", {}),
    ("slide_read_text", {"page": 0}),
    ("slide_search", {"pattern": "one"}),
    ("table_list", {}),
    ("table_get_cells", {"name": "@TABLE@", "page": 0}),
    ("document_save", {"path": "@OUT@/saved@EXT@"}),
]
_IMPRESS_EDITS: list[Call] = [
    ("placeholder_set_text", {"role": "title", "text": "A title", "page": 1}),
    ("slide_set_layout", {"page": 1, "layout": "title_only"}),
    ("slide_set_notes", {"page": 0, "text": "some notes"}),
    ("slide_set_transition", {"page": 0, "effect": "dissolve"}),
    ("slide_set_header_footer", {"page": 0, "footer": "a footer"}),
    ("slide_set_master", {"page": 1, "master": "Default"}),
    ("design_apply", {"design": "Metropolis"}),
]
_IMPRESS_KEEPS: list[Call] = [
    ("design_list", {}),
    ("placeholder_list", {"page": 1}),
    ("placeholder_get_text", {"role": "title", "page": 1}),
    ("slide_get_layout", {"page": 0}),
    ("slide_get_notes", {"page": 0}),
    ("slide_get_transition", {"page": 0}),
    ("slide_get_header_footer", {"page": 0}),
    ("document_export", {"path": "@OUT@/export.odp"}),
]

_PAGE_KEEPS: list[Call] = [("image_get", {"page": 0}), ("page_get_info", {})]

FIXTURE: dict[str, list[Call]] = {"writer": _WRITER_FIXTURE + _VISUAL_FIXTURE, "calc": _CALC_FIXTURE + _VISUAL_FIXTURE, "draw": _DRAW_FIXTURE + _VISUAL_FIXTURE, "impress": _DRAW_FIXTURE + _VISUAL_FIXTURE}
EDITS: dict[str, list[Call]] = {"writer": _WRITER_EDITS + _VISUAL_EDITS, "calc": _CALC_EDITS + _VISUAL_EDITS, "draw": _DRAW_EDITS + _VISUAL_EDITS, "impress": _DRAW_EDITS + _IMPRESS_EDITS + _VISUAL_EDITS}
KEEPS: dict[str, list[Call]] = {
    "writer": _WRITER_KEEPS + _PAGE_KEEPS + _VISUAL_KEEPS,
    "calc": _CALC_KEEPS + _VISUAL_KEEPS,
    "draw": _DRAW_KEEPS + [("slide_set_master", {"page": 1, "master": "Default"})] + _PAGE_KEEPS + _VISUAL_KEEPS,
    "impress": _DRAW_KEEPS + _IMPRESS_KEEPS + _PAGE_KEEPS + _VISUAL_KEEPS,
}

# Undo and Redo need an edit of the agent first. It comes after the user's first
# letters: an agent may only take back what is newer than the user's own steps.
_EDIT_FIRST: dict[str, Call] = {"writer": ("apply_content", {"content": ["agent line"], "target": "end"}), "calc": ("write_range", {"range": ["F9"], "values": [["agent"]]}), "draw": ("shape_upsert", _box("AGENT", 1000, 14000)), "impress": ("shape_upsert", _box("AGENT", 1000, 14000))}
BEFORE: dict[str, dict[str, list[Call]]] = {kind: {"document_undo": [edit], "document_redo": [edit, ("document_undo", {})]} for kind, edit in _EDIT_FIRST.items()}
for _kind in BEFORE:
    KEEPS[_kind].append(("document_undo", {}))
    EDITS[_kind].append(("document_redo", {}))

_MODEL = "needs a model"
_VIEW = "moves the user's view on purpose"
# A "kind:tool" key leaves that tool out for that kind only.
LEFT_OUT: dict[str, str] = {
    "delegate_to_subagent": _MODEL,
    "python_delegate_domains": _MODEL,
    "research_delegate_read": _MODEL,
    "form_generate": _MODEL,
    "image_generate": _MODEL,
    "image_download": "needs the network and touches no document",
    "document_open": "opens a new window in front on purpose",
    "set_selection": _VIEW,
    "nav_goto_page": _VIEW,
    "sheet_switch": _VIEW,
    "slide_set_active": _VIEW,
    "tracking_start": "Track Changes stays off here",
    "tracking_stop": "Track Changes stays off here",
    "tracking_show": "Track Changes stays off here",
    "tracking_manage": "Track Changes stays off here",
    "sql_query_folder": "needs DuckDB, and only reads",
    "image_extract_structure": "needs OCR",
    "research_grep_nearby_files": "only reads other files",
    "research_search_nearby_files": "needs the embeddings setting, and only reads",
    "mail_merge_register_source": "needs a database and changes LibreOffice's settings",
    "mail_merge_run": "needs a database",
    "calc:math_run_symbolic": "writes at the selected cell, which holds the user's word here; test_symbolic_tool.py tests the refusal while typing",
}

_TYPING = ("cursor", "selection")
_ENTRY = "LibreOffice ends or misplaces an open cell entry"
_MOVES_A3 = (
    ("insert_structure", (("structure_type", "rows"), ("start", 1))),
    ("insert_structure", (("structure_type", "columns"), ("start", "A"))),
    ("delete_structure", (("structure_type", "rows"), ("start", 1))),
)
# Keys are (kind, tool, mode), or (kind, tool, mode, ((arg, value), ...)) when
# only calls matching those arguments hit the bug. Modes are cursor, selection,
# cells (Calc only) and background.
KnownKey = tuple[str, str, str] | tuple[str, str, str, tuple[tuple[str, Any], ...]]
KNOWN: dict[KnownKey, str] = {
    **{("calc", tool, mode): _ENTRY + " when a sheet comes in front" for tool in ("sheet_create", "sheet_move") for mode in _TYPING},
    **{("calc", tool, mode, match): _ENTRY + " when cell A3 moves" for tool, match in _MOVES_A3 for mode in _TYPING},
    **{("calc", tool, "background"): "LibreOffice's Undo in a spreadsheet works in the view of the one in front" for tool in ("document_undo", "document_redo")},
    **{(kind, "page_comment_add", mode): "LibreOffice ends an open text edit when a page gets a comment" for kind in ("draw", "impress") for mode in _TYPING},
    **{(kind, "document_export", "selection"): "LibreOffice's PDF export drops the selection in a text box" for kind in ("draw", "impress")},
}
