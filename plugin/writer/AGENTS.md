# Writer

Root invariants still apply (tool `uno_services` first, `guard_uno` at
document boundaries, LibrePy-safe helpers in `plugin/doc/text_helpers.py`).

## Entry points

- HTML import / apply-content: `html_import.py` (with `html_insert.py` (insert at beginning, end, caret or selection), `html_block_replace.py` (block-replace plan and recorded/untracked block range replace), `host_para_props.py` (host-paragraph snapshot and restore, direct paragraph property tables), `html_replace.py` (`full_document`, range and header/footer replace entry points), `html_import_styles.py`, `write_report.py` (what a write could not apply and the formatting-outcome warnings), `html_import_prep.py` (XHTML-export anchor and list-label strip, and placeholder tokens before the StarWriter import), `edit_locks.py` (pre-write edit locks and range inventory), `bookmark_restore.py` (bookmark save and restore around imports and recorded replaces), `nbsp_normalize.py` (U+00A0 space-artifact normalization), `image_placeholders.py`, `field_restore.py`, `html_ruby.py`, `format_preserving_replace.py` (plain-text replace that keeps run formatting), `emptied_tables.py` (an empty search replacement that removes a table's last text deletes the table), `paragraph_edges.py` (paragraph-boundary insert cursor and block-write growth over edge line breaks); bare heading-link resolution is in `heading_links.py`); HTML export / `get_content`: `html_export.py` (with `range_copy.py`, `xhtml_style_postprocess.py`)
- Charts / shapes (shared across Writer, Calc, Draw, Impress): `plugin/calc/charts.py`, `plugin/draw/shapes.py`
- Light reads (tracked deletions, heading tree, selection text/range, text slices): `plugin/doc/text_helpers.py`
- Streamed Writer rewrite/append and the streamed-selection refusal: `plugin/writer/streamed_edit.py`; compound undo: `plugin/doc/compound_undo.py`
- Reviewable edits: `edit_review.py` (`EditReviewSession` and change tags), `recorded_edit.py` (review mode, `record_write`, `flag_*`, `run_in_undo_group`), `surgical_replace.py` (`record_preserve_replace` and `edited_context` echo)
- Selection target and insert-at-caret tools: `target_resolver.request_selection_range` / `require_selection_range`, `request_insert_range` for `apply_content` (all pinned at Send in the sidebar, live for MCP)
- Style tools: `styles.py` (list, inspect, create, update, clone, import); `style_apply.py` (apply_style, style_format_text, `target_cursors`, `apply_to_cursors`); `style_copy.py` (direct-property copy; style proxy keep-alive `keep_style_alive` lives in `plugin/doc/text_helpers.py`, which LibrePy ships); `paragraph_style_apply.py` (apply a paragraph style while keeping direct character formatting, and ParagraphFormat redlines); `style_values.py` (schema words and dicts to UNO values, and UNO values back to JSON)
- Search: `search.py` holds the `search` tool, plus the parked `advanced_search` and `get_index_stats`; `search_find.py` holds LibreOffice descriptor search with tracked deletions filtered out, literal and anchor finders, and occurrence lookup; `search_miss.py` holds the not-found response, oversized refusal, anchor-miss messages, and the near-miss hint; `replace_refusals.py` holds refusals and messages for replacing text inside pending tracked changes; `match_location.py` holds where a match sits (table cell, text box, index, note, header/footer, body) and its paragraph text; `search_options.py` holds case, caps and regex validation; `search_normalize.py` holds folding, normalization and regex escaping; `shape_text_search.py` holds shape, text-box and comment text
- Tables: `specialized/tables.py` holds the table tools, and `table_redlines.py` holds the tracked table, row and column deletes, the leading-table deletes for `full_document`, and the pending-insertion and pending-deletion checks that `apply_content` and the table tools share; `table_protection.py` holds `edit_lock` (the one protection guard for sections and table cells) and `raise_if_protected_cells`; `table_grid.py` holds table lookup by name, cell names, direct-parent nesting, and row/column band geometry.

Topic docs: [docs/writer/math-tex.md](../../docs/writer/math-tex.md),
[docs/writer/grammar-checker-plan.md](../../docs/writer/grammar-checker-plan.md),
[docs/writer/specialized-toolsets.md](../../docs/writer/specialized-toolsets.md),
[docs/writer/bibliography-via-indexes.md](../../docs/writer/bibliography-via-indexes.md),
[docs/writer/llm-styles.md](../../docs/writer/llm-styles.md),
[docs/writer/reviewable-agent-edits.md](../../docs/writer/reviewable-agent-edits.md),
[docs/writer/lo-dom-semantic-tree.md](../../docs/writer/lo-dom-semantic-tree.md),
[docs/writer/real-document-corpus.md](../../docs/writer/real-document-corpus.md).
