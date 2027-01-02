# Reviewable Agent Edits

When review mode is on, supported agent edit paths land as **native LibreOffice tracked changes
(redlines)** the user can accept or reject; on the blocking path the agent also learns the
per-change outcome. Review is Writer-only.

See **Current scope** below for which paths record vs block today.

## Configuration

Settings live on the **Doc** tab in WriterAgent Settings ([`plugin/doc/module.yaml`](../../plugin/doc/module.yaml)).

| Key | Default | Meaning |
|-----|---------|---------|
| `doc.agent_edit_review_mode` | `off` | **Off** — direct edits. **Record** — tracked changes you accept/reject yourself. **Wait** — same as Record, and `apply_content` blocks (on chat/MCP worker thread) until you review. |
| `doc.edit_review_timeout` | `900` (seconds) | Max time `apply_content` blocks when mode is **Wait**. Internal — not shown in Settings; set in `writeragent.json` if you need to change it. |

> [!NOTE]
> The two original boolean configuration flags (`writer.track_changes_reviewable` and `writer.require_edit_review`) have been consolidated into the single dropdown setting `doc.agent_edit_review_mode`.
> The timeout setting `doc.edit_review_timeout` is now an internal-only configuration value and is hidden from the Settings UI dialog.

`review_recording_enabled()` returns true when mode is **record** or **wait**.
`edit_review_wait_seconds()` returns the timeout when mode is **wait**, else `0`.

Use `get_agent_edit_review_mode()` for the raw mode string (`off` / `record` / `wait`).

## Current scope

What is implemented today (not every Writer mutation tool):

| Path | Records redlines | Blocks until reviewed | Returns `review` outcomes |
|------|------------------|----------------------|---------------------------|
| `apply_content` (chat/MCP worker thread; `writing_plan_write_section` and `brainstorming_save_design_spec` write the same way) | Yes | Yes, when wait enabled | Yes (plain replaces report `FLATTENED_WARNING`, `REMAPPED_WARNING`, or `CELL_RESET_WARNING` via `write_report.apply_formatting_outcome` when run formatting could not be kept; edits in a number or formula cell convert it to plain text when Track Changes is off and refuse with `CELL_VALUE_NOT_TRACKABLE` while recording, because rejecting cannot restore the formula or value; such edits also refuse with `RICH_CONTENT_NOT_SUPPORTED` when the result would not be plain text, and with `MATCH_CROSSES_DELETION` / `MATCH_IN_PENDING_INSERTION` / `MATCH_CROSSES_FORMAT_CHANGE` when Track Changes is off and the cell holds a pending change) |
| `apply_content` (main thread, e.g. debug tests) | Yes | No (UI would freeze) | No |
| Extend / edit selection (menu + sidebar) | Yes | No | No |
| Vision / `python_runner` (text results and Run Python Script plot pictures) / units / text-analytics / symbolic-math Writer insert, "Insert LaTeX Math" dialog insert | Yes (`math_run_symbolic` and `image_extract_structure` Writer inserts return `tracked: true` and `pending_review: true` when Writer recorded them, including partial and cancelled OCR runs that end in an error after a recorded insert, and the user's own recording with review Off; dialog inserts report to the user and carry no flag; editing an existing formula from the dialog is not recorded) | No | No |
| `table_delete`, `table_manage_structure` (row/column insert and delete), `table_split_cell` into rows | Yes (row and column inserts and a split into rows go through `record_write` and return `tracked: true` and `pending_review: true` when LibreOffice recorded them; Accept leaves a U+200D in each new cell, as LibreOffice's own Insert Rows does; deleting a row or table that a pending tracked deletion already strikes returns `pending_review: true` and an "already marked for deletion" message without `tracked`; single-cell and multi-cell deletes are anchored as one agent change; both tracked and untracked `table_delete` and row/column deletes refuse with `CELLS_PROTECTED` when the table or band has, or the table is nested in, a protected cell; row deletes refuse a row where a non-empty cell spanning multiple rows starts, both tracked and untracked; a tracked row delete also refuses when an empty spanning cell is the row's first or last cell, because LibreOffice would strike the rows it spans; column deletes refuse any column covered by a wider merged cell, both tracked and untracked; tracked `table_delete` returns `tracked: true` and `pending_review: true`) | No | No |
| `table_set_cell` | Yes while the document is recording and in Record/Wait (`tracked: true` and `pending_review: true` when Writer recorded it, with `review_mode` only in Record/Wait; plain single-paragraph and multi-paragraph cells go through `record_preserve_replace` so surgical word edits keep direct formatting and neighbouring deletions — in Record/Wait, each changed line or sub-edit plus any appended/trimmed lines is recorded as its own reviewable change, matching `apply_content` — and whole-cell rewrites over several runs or value/formula resets report `FLATTENED_WARNING`, `REMAPPED_WARNING`, or `CELL_RESET_WARNING` via `write_report.apply_formatting_outcome`; refuses `CELLS_PROTECTED`, `RICH_CONTENT_NOT_SUPPORTED` for multi-paragraph or `\n`-splitting cells that hold more than plain text such as objects, hyperlinks, character styles, or list numbering (a checkbox or drop-down is kept in place instead; a multi-line write refuses `OBJECT_IN_REPLACE_RANGE` when it would strike one while recording, drop a line holding one, or, while recording, add lines after a last line whose checkbox or drop-down is pending deletion, because LibreOffice's Accept/Reject All throw `std::out_of_range` after an ODF export when a line is added after a struck form-field paragraph), `MATCH_CROSSES_DELETION` for a cell in a row pending deletion and, while Track Changes is off, when the written words overlap a pending deletion, `MATCH_IN_PENDING_INSERTION` while Track Changes is off when the written words overlap another author's pending insertion or any cell in a pending row insertion with a foreign `Insert` author — own and office-user rows stay editable, `CELL_IN_PENDING_INSERTION` while recording for a cell holding another author's pending insertion of its table or row, `OBJECT_IN_REPLACE_RANGE` while recording for a whole-cell rewrite that keeps or partly edits a footnote or endnote number (or hits a note nested in a content control or metadata field), `MATCH_CROSSES_FORMAT_CHANGE` in every recording state over another author's pending `Format` redline, `CELL_VALUE_NOT_TRACKABLE` for a formula or number cell while recording, and `CELL_TEXT_IS_PENDING_DELETION` on both single- and multi-line writes, before anything is written, when any differing line's raw text already equals its requested line; for a cell hosting nested tables, the unrecorded deletion and insertion checks, the recorded `CELL_IN_PENDING_INSERTION` check, and the recorded kept-note `OBJECT_IN_REPLACE_RANGE` check inspect only its host paragraphs; `apply_content` on a match in a protected cell, or in a table nested in one, refuses with `CELLS_PROTECTED` too) | No | No |
| `style_format_text` | Yes for `properties` and recordable `reset` (`Char*` via Format redline on non-collapsed targets, `Para*` / `NumberingStyleName` via `ParagraphFormat` redline; `Char*` at a caret, headings, list items, empty paragraphs, `BreakType`, `WritingMode`, `PageDescName`, `NumberingLevel`, `CharAutoStyleName`, `CharInteropGrabBag`, and `Char*` border complex-colour resets are not tracked and report `style_unreviewed`; in Record/Wait the redlines of one call are tagged as one agent change, markup is shown, and they appear in the review toolbar and popup; with review Off while the user records, a tracked result carries `tracked: true` and `pending_review: true` without `review_mode`; recorded `full_document` formats only text outside pending deletions and refuses `MATCH_CROSSES_DELETION` when everything is struck; refuses `MATCH_CROSSES_DELETION` when `target="search"` or a non-collapsed `target="selection"` overlaps a pending deletion while recording, and `all_matches` counts skipped crossing matches in the message) | No | No |
| `apply_style` (paragraphs) | Yes while the document is recording and in Record/Wait (`ParagraphFormat` redline via `makeRedline`, authored `WriterAgent` in Record/Wait or office user when Off; in Record/Wait the redlines of one call are tagged as one agent change, markup is shown, and they appear in the review toolbar and popup; with review Off while the user records, a tracked result carries `tracked: true` and `pending_review: true` without `review_mode`) | No | No |
| `apply_style` (character) | Yes in Record/Wait or while the document is recording (Format redline on non-collapsed targets; a caret target is not tracked and reports `style_unreviewed`; in Record/Wait the redlines of one call are tagged as one agent change, markup is shown, and they appear in the review toolbar and popup; with review Off while the user records, a tracked result carries `tracked: true` and `pending_review: true` without `review_mode`; recorded `full_document` formats only text outside pending deletions and refuses `MATCH_CROSSES_DELETION` when everything is struck; refuses `MATCH_CROSSES_DELETION` when `target="search"` or a non-collapsed `target="selection"` overlaps a pending deletion while recording, and `all_matches` counts skipped crossing matches in the message) | No | No |
| `image_insert`, `image_generate`, `image_delete`, `shape_delete` (Writer `TextGraphicObject`), OCR `delete_image_after_insert` | Yes (both while the document is recording and in Record/Wait via `record_write`; embedded `image_insert` and `AS_CHARACTER` frames while recording use `insert_recorded_content` with frame content unrecorded; `image_insert target=header/footer` flags `style_unreviewed` when it turns the region on or changes `auto_height`; `image_insert` and `image_generate` inserts return `tracked: true` and `pending_review: true` whenever Writer recorded the insert, including the user's own recording with review Off, and tracked deletes return `tracked: true` and `pending_review: true`) | No | No |
| `footnote_insert`, `footnote_edit`, `footnote_delete` | Yes (in Record/Wait and while the document is recording: `footnote_insert` and `footnote_delete` go through `record_write`, while `footnote_edit` runs text writes through `record_preserve_replace` and label changes in the same undo group; results carry `tracked: true` and `pending_review: true` when LibreOffice recorded the write; a custom-mark `label` change is not recorded by LibreOffice and adds a warning, with `tracked: false` when only the label changed; `footnote_edit` text writes replace only the changed words so direct fonts, sizes, and italics stay, treat unchanged text as a no-op, refuse `RICH_CONTENT_NOT_SUPPORTED` for a note holding an object such as a field (a checkbox or drop-down is kept in place instead, as for `table_set_cell`, and a recorded rewrite that would strike one refuses `OBJECT_IN_REPLACE_RANGE`) or a bookmark (other than exempt ones like Word's `_GoBack`), a link, a character style (except the leading space or tab Word styles as the note number, which is kept, and words written after it get the note-number style reset, as do `apply_content` search/anchor replaces in a note unless the note already holds a styled word), a line break, list numbering, or several paragraphs, refuse `RICH_CONTENT_NOT_SUPPORTED` and roll back via `write_report.raise_if_formatting_remapped` when, with Track Changes off, a rewrite of most of a multi-run note whose runs are formatted differently (runs split only by tracked-change or bookmark marks count as one) would remap its formatting, allow a recorded whole-note replacement over several runs with `FLATTENED_WARNING` via `write_report.apply_formatting_outcome`, refuse `MATCH_CROSSES_DELETION` or `MATCH_IN_PENDING_INSERTION` while Track Changes is off when the written words overlap a pending deletion or another author's pending insertion, and refuse `MATCH_CROSSES_FORMAT_CHANGE` in every recording state when the words they write overlap another author's pending `Format` redline, checked at the write and rolled back with the undo group) | No | No |
| `field_delete`, `index_refresh_toc_entry`, `index_insert_toc_entry`, `index_delete_toc_entry` | Yes (in Record/Wait and while the document is recording via `record_write`; `tracked: true` and `pending_review: true` when LibreOffice recorded the write; a recorded delete says the field or entry is marked for deletion and stays until the user resolves it; a field inside the agent's own pending insertion is removed outright) | No | No |
| `page_set_header_footer_text`, `page_replace_header_footer_text` | Yes (in Record/Wait and while the document is recording via `record_write`; results carry `tracked: true` and `pending_review: true` when LibreOffice recorded the write; `page_set_header_footer_text` also flags `style_unreviewed` when turning the region on or changing `auto_height`, and refuses `PENDING_TRACKED_CHANGES` while Track Changes is off and the region holds pending insertions or deletions) | No | No |
| Comment tools (`comment_add` and replies, `comment_delete`, `comment_resolve`, `comment_edit`) | No in Record/Wait (`tracked: false` plus a warning). While the user records with review Off, LibreOffice records a comment add, reply or delete and the result says `tracked: true`, `pending_review: true` (a delete stays listed, marked for deletion); editing or resolving a comment is never recorded and warns | No | No |
| `chart_upsert` (Writer), `frame_insert` (`AS_CHARACTER`), `embedded_insert` (Writer), `table_insert`, `field_insert`, `index_add_mark`, `mail_merge_insert_field`, `form_create`, `form_create_control`, `form_generate` (Writer), math formula insert (`apply_content` math and the LaTeX dialog) | Yes while recording and in Record/Wait (for `frame_insert`, inline records in Record/Wait and its search-match deletion is recorded for every anchor type; `insert_recorded_content` wraps inline objects and Input fields in recorded placeholders; `table_insert`, `field_insert`, `index_add_mark` and `mail_merge_insert_field` return `tracked: true` and `pending_review: true` when LibreOffice recorded the insert, the same as `frame_insert` inline and `embedded_insert`) | No | No |
| Style tools and page layout (`page_set_style_properties`, `page_set_columns`, `page_set_watermark`) | No (`style_unreviewed: true`, also when the user is recording with review Off; `page_insert_break` is not in this set) | No | No |
| `section_create` | No (inserted untracked so `SwDoc::InsertSwSection` does not mark the wrapped text as a tracked insertion; flags `style_unreviewed: true`; refuses with `SECTION_IN_TRACKED_CHANGE` when a pending Insert or Delete redline spans past both ends) | No | No |
| `frame_delete`, `chart_delete`, `shape_delete` (non-picture), `form_delete_control`, `shape_upsert` (create; drawing-shape edit), `shape_connect`, `diagram_create`, `table_merge_cells`, `table_split_cell` into columns, `image_crop_and_highlight`, `frame_insert` (non-inline; with `target="search"`, also returns `pending_review: true` when the replaced text is a pending tracked deletion), `image_replace` / `image_generate` (in-place replace), `index_create`, `index_update_all` | No (`tracked: false` with a `warning` when recording or review is on; `index_create` refuses with `INDEX_IN_TRACKED_CHANGE` if it would split a pending tracked change, and while the document is recording or in Record/Wait its `target='search'` deletion is recorded — tagged as an agent change only in Record/Wait — and the result carries `pending_review: true` while the index itself is not tracked; `index_update_all` refuses with `INDEX_HAS_TRACKED_CHANGES` if any index holds pending insertions or deletions). A `shape_upsert` edit of a Writer `TextFrame` that LibreOffice records (text Insert/Delete or Format redlines) returns `tracked: true` and `pending_review: true`; a frame edit that records nothing, such as fill, still reports `tracked: false`; a mixed edit that records the text and also changes fill, line, or name returns `tracked: true` plus the untracked warning. `shape_upsert_many` reports the same flags from its items: `tracked: true` when any item recorded a change, plus the untracked warning when any item was not recorded | No | No |
| `clone_heading_block` | Yes (in Record/Wait and while the document is recording via `record_write`, whose `record_mutation` makes it one Ctrl+Z step; the result carries `tracked: true` and `pending_review: true` when LibreOffice recorded the clone; struck text is left out of the copy; when nothing records the clone, pending insertions are copied as ordinary text and the result carries a warning naming their authors) | No | No |
| Other Writer tools: property tools (`frame_set_properties`, `image_set_properties`, `footnote_update_settings`, `form_edit_control`, `shape_align`, `shape_group`, `document_set_properties`, the bookmark tools), `page_insert_break` | No (no flag in any recording state; `document_set_properties` also changes what a Title or Subject field in the body shows) | No | No |

Search matches (literal and regex), `start_anchor`/`end_anchor` ranges (including chained multi-paragraph matches), and non-collapsed `target="selection"` replacements that overlap a pending tracked deletion are refused with `MATCH_CROSSES_DELETION` when the edit is not recorded on `apply_content` replace, `insert_at_target` replacements, `index_refresh_toc_entry`, and `table_set_cell` (including host paragraphs of a cell hosting nested tables); while recording (Record/Wait or Track Changes > Record), LibreOffice keeps the other author's deletion as its own redline beside the new change. Unrecorded `apply_content` search/regex/selection/anchor replaces (with `all_matches` skipping and `dry_run` tagging `edit_refused`), `insert_at_target` replacements, `index_refresh_toc_entry`, and `table_set_cell` (including host paragraphs of a nested host, or any cell of a pending row insertion with a foreign `Insert` author; own and office-user rows are not refused) also refuse `MATCH_IN_PENDING_INSERTION` when overlapping a pending insertion not made by WriterAgent, because an untracked replace deletes inserted text and splits new text out of the insertion (or keeps the inserted row) so Reject All keeps it. Unrecorded replaces across all six paths (`apply_content` anchors, `old_content`, regex, non-collapsed `selection`, `full_document`, and `table_set_cell`) share one range inventory (`edit_locks.inventory_range_objects` / `range_replace_lock`) and refuse when the replace would delete or corrupt an unpreserved comment, bookmark (excluding transient `_mcp_*` locators), field, form field, content control, anchored frame, drawing shape, chart/embedded object, or uncarried picture/math/ruby (`OBJECT_IN_ANCHOR_RANGE` on anchors, `OBJECT_IN_REPLACE_RANGE` elsewhere; each removed field and formula needs its own carried span or formula), naming the object(s). In both modes, plain-text writes through `record_preserve_replace` (`table_set_cell`, plain `apply_content` search, and `footnote_edit`; `footnote_edit` still refuses a note holding a text form field with `RICH_CONTENT_NOT_SUPPORTED`) whose text shows every checkbox and drop-down (as `table_get_cells` and `footnote_list` read it: `☐`, `☒`, or the chosen entry) — either in place or with words moved across it — write only the changed text around them, keeping the fields without typing a glyph or duplicating a drop-down entry; moved words anchor each field only when every field's shown text is non-empty, absent from the old gaps, found once in field order in its own paragraph without gluing letters or digits onto an alphanumeric entry, and the new gaps add no ballot glyph. New text that writes a ballot box (`☐`/`☑`/`☒`) over a checkbox's glyph, or keeps a ballot glyph beyond literal ones while a field cannot be anchored, refuses `OBJECT_IN_REPLACE_RANGE` in both modes, and with Track Changes off a write around shown fields also refuses `OBJECT_IN_REPLACE_RANGE` when its changes cross both ends of a range bookmark. When the new text leaves them out, Track Changes off counts them as zero width and refuses text written at a field (including in a field-only cell or paragraph), text that shows some fields and omits others, and changed entries, while recorded mode writes text typed at a field beside it, unchanged. `page_set_header_footer_text` refuses `PENDING_TRACKED_CHANGES` while Track Changes is off and the header or footer region holds pending insertions or deletions. `index_create target="search"` refuses whether recording is on or not, and `apply_style` (character styles) / `style_format_text` with `target="search"`, a non-collapsed `target="selection"`, or `target="full_document"` (when every character is struck) refuse only while recording or in review mode.

For footnotes and endnotes with Track Changes off, `apply_content` plain search/regex (including `all_matches` and `dry_run`) deletes a note whose number the new text drops while keeping one whose number it keeps, and HTML `apply_content` search/regex, anchors, and non-collapsed `selection` delete a covered note unless `content` carries read note link markup (`ftnN`/`body_ftnN` in `id`/`href`, which import would turn into body text); plain-text anchor and `selection` replaces, `full_document`, `table_set_cell`, and number/formula cell resets still refuse notes. When an unrecorded replace deletes notes, the result lists them in `deleted_notes` (`footnote 1`, `endnote i`: the kind and the number the read showed, read before the delete) and adds a `NOTES_DELETED` warning (`write_report.attach_write_report`). While recording, `apply_content` follows the same note rules without emitting `deleted_notes` (Reject restores struck notes): HTML search/regex, anchors, and non-collapsed `selection` over a note strike it as a tracked deletion unless `content` carries read note link markup (`ftnN`/`body_ftnN`, which refuses `OBJECT_IN_ANCHOR_RANGE` on anchors and `OBJECT_IN_REPLACE_RANGE` elsewhere; `all_matches` skips locked matches and `dry_run` tags `edit_refused`), while plain-text anchor and `selection` content and `full_document` (including leading-table cells and notes inside content controls, in-content metadata, or metadata fields) still refuse via `edit_locks.recorded_replace_lock`; plain search/regex keeps a note whose number stays in place (surgically for single-paragraph edits, including glued words trimmed at the note's edge) and strikes one whose number is dropped, refusing `OBJECT_IN_REPLACE_RANGE` at write time when a recorded strike would lose a kept or partly edited number (or a note nested in a content control or metadata field inside a paragraph the new text keeps and edits; a paragraph the replacement removes entirely is struck with any notes in it, nested ones included); recorded `table_set_cell` follows the same rule, keeping a note whose number stays in place when the edit can be recorded word by word around it, striking a note whose number the new text drops (Accept deletes it, Reject restores it), and refusing `OBJECT_IN_REPLACE_RANGE` before writing when a whole-cell strike would lose a kept or partly edited number or a note nested in a content control or metadata field; a nested host's paragraphs are always struck whole, so a note there is struck when the new text drops its number (Accept deletes it, Reject restores it), and the write refuses `OBJECT_IN_REPLACE_RANGE` when the new text keeps or partly edits the number; and recorded `insert_at_target` `target="search"` replacements (`field_insert`, `mail_merge_insert_field`, `embedded_insert`, `frame_insert`) and `index_create target="search"` strike a covered note as a tracked deletion. While recording, `edit_locks.recorded_replace_lock` also refuses any `apply_content` non-collapsed `selection`, `full_document`, HTML `target="search"` literal or regex match (`OBJECT_IN_REPLACE_RANGE`; `all_matches` skips locked matches and `dry_run` tags `edit_refused`), or `start_anchor`/`end_anchor` range (`OBJECT_IN_ANCHOR_RANGE`) holding an uncarried inline (`AS_CHARACTER`) or character-anchored (`AT_CHARACTER`) text frame because Accept All would delete it; surgical plain-text `target="search"` replaces keep those frames in place, and recorded `insert_at_target`/`index_create` replacements do not run the frame lock (matching Track Changes off).

Any `apply_content` replace (search match, anchor range, non-collapsed `target="selection"`, `target="full_document"` covering the body and its tables including leading tables, or value/formula whole-cell reset, whether recorded or with Track Changes off; `dry_run` tags `edit_refused`), `insert_at_target` replace, `index_refresh_toc_entry`, `table_set_cell`, or `footnote_edit` that overlaps another author's pending `Format` redline is refused with `MATCH_CROSSES_FORMAT_CHANGE` by the single owner `replace_refusals.format_change_check` (with `all_matches`, those matches are skipped and the message counts them, as for matches across a deletion): replacing over a pending `Format` redline deletes or trims it while recording (`DocumentRedlineManager::PreAppendDeleteRedline`, `case RedlineType::Format`) and deletes or splits it when untracked (`DocumentContentOperationsManager::DeleteRangeImplImpl` / `InsertString`), so the other author's formatting could no longer be rejected. Over the agent's own `Format` redline `apply_content`, `table_set_cell`, and `footnote_edit` go ahead with `style_unreviewed: true` and a warning, because Reject All then keeps that formatting (`table_set_cell` and `footnote_edit` check only the ranges written, through `replace_refusals.FormatChangeGuard`; whole-cell writes (nested hosts, number/formula cells, trimmed paragraphs) check everything they write). Any recorded `apply_content` edit that makes LibreOffice accept a pending `ParagraphFormat` redline (tdf#119019, see Limitations) gets the same flag and a warning.

`apply_content target="search"` (in every mode, with Track Changes on or off) leaves out matches inside a document index such as a TOC, so `occurrence` counts and the first match skip index rows: an index row repeats its heading, the next index update rebuilds it, and renaming a heading would otherwise land in the TOC. `apply_style`, `style_format_text`, `comment_add`, footnote and page-break anchors, and the `target="search"` insert tools skip index rows too; the anchor and insert tools answer `DOCUMENT_INDEX` when the text exists only in an index, and `set_selection` selects the index text in that case. For `apply_content`, `apply_style` and `style_format_text`, text that exists only in an index, such as its title, is a miss (`OLD_CONTENT_NOT_FOUND`); the search does not go on to body text in another case. An `old_content` copied as an HTML block (`<p>E-mail:</p>`) takes the first match that fills a whole paragraph, and the first match when none does; with `occurrence`, `all_matches` or plain text every match counts in document order. When matches of a multi-line `old_content` overlap or repeat (soft-break and paragraph-chain matches sharing text), only the leftmost counts, as in LibreOffice's Find All. A match (or `start_anchor`/`end_anchor` range) that starts or ends in a protected section is refused with `PROTECTED_SECTION` (for a protected index, the message points at the heading and the TOC-entry tools), and one in a file- or DDE-linked section with `LINKED_SECTION`; with `all_matches` those matches are skipped and named in the message, as crossing matches are, and `dry_run` tags those rows with `edit_refused`. `search` still lists index rows, labelled `index '<name>'`, so the model can tell them from the occurrences `apply_content` counts. An insert at `target="end"` (`apply_content`, `index_create` and the other insert tools) into a body whose last content is an index or protected section first adds an empty paragraph after it and writes there, and `target="beginning"` does the same before one that comes first, moving a page style, page number or page break set directly on it to the new paragraph (one that comes from its paragraph style stays) (`open_edge_paragraph`, `edit_locks.py`); it is part of the call's one undo step. When a linked section surrounds that index or protected section, the paragraph goes outside the linked section too. While changes are recorded nothing is added, because LibreOffice does not record that paragraph, so the call is refused with `PROTECTED_SECTION` when that index or section is protected. `index_create` and `index_update_all` add a `warning` when the document holds pending insertions or deletions, because LibreOffice builds index entries as if every change were accepted (`SwTOXPara::GetText_Impl`, `sw/source/core/tox/txmsrt.cxx`).

Reads leave struck text out: `edited_context` reads as after Accept (pending insertions in, pending deletions out, `string_skipping_redline`); `index_list_toc_entries` omits a wholly struck entry; the `search` shape sweep skips text frames, which the text-model search already covers; the chat-context object lines read frame text and anchor excerpts without deletions; `footnote_list` and `field_list` mark a note or field inside a pending deletion with `pending_deletion: true`; and `search` / `tracking_list` label footnote and endnote locations as `footnote N` / `endnote N`.

Extend / Edit Selection stop when the selection contains, touches, or lies inside any tracked change (Insert, Delete, Format, ParagraphFormat, table changes), or includes a table; the slash whole-document rewrite refuses when the document holds any tracked change or a table. `WriterStreamedRewriteSession` and `WriterStreamedAppendSession` ([`plugin/writer/streamed_edit.py`](../../plugin/writer/streamed_edit.py)) raise before the undo context and before any write, and the menu shows a message. The redlines and tables stay as they are. In Record/Wait and while the user records, Edit Selection strikes the selection as one tracked deletion when the first replacement chunk arrives and streams the new text in front of it; Reject restores paragraphs, styles, list levels, cell paragraphs, and inline objects. With Track Changes off it clears the range and streams in place at that same point. Empty, thinking-only, or scaffold-only model output leaves the document unchanged and records nothing. A run that sent no text, or only thinking, keeps what the user typed meanwhile. A scaffold-only run is undone as one step together with anything typed meanwhile. A selection edited before the first chunk is refused and kept. Whitespace the model actually sent is kept. The user's own Record stays on during a stream and their typing is recorded; a stream that started with recording off finishes untracked even if Record is turned on meanwhile. `\n` in model output becomes a line break and `\r\n` a paragraph break plus line break; output identical to the selection still records an Insert and Delete pair; the view selection is collapsed afterwards.

Extend/Edit read `extend_selection_system_prompt` / `edit_selection_system_prompt` from `writeragent.json`; `additional_instructions` stays the chat prompt (the shared Edit dialog still saves its Extra instructions there for Calc and Settings, but Writer does not use it as its system prompt).

`table_delete` refuses via `edit_lock` (`CELLS_PROTECTED` / `PROTECTED_SECTION`) when the table has, or is nested in, a protected cell or sits in a protected section
(whether or not changes are recorded). It cannot use `removeTextContent` under tracking: Writer
records nothing for it (nor for removing every row), so the table would vanish unreviewable. It
places the caret in a non-nested
cell, confirms via the view cursor that it landed in the target table (refusing with
`TABLE_DELETE_NOT_TRACKABLE` if the table is hidden so it cannot strike another table), and
dispatches `.uno:DeleteTable`, which Writer records as a tracked deletion inside an
`UndoStepOrRollback` guard. A table that is itself a pending tracked insertion or holds a pending
tracked row insertion, or a row that is a pending tracked insertion — by any author, the agent's
own `table_insert` included — is refused with `TABLE_DELETE_NOT_TRACKABLE` before anything is
dispatched: a table counts when an Insert redline starts at it or covers its anchor, a row when its
`HasTextChangesOnly` is false and one of its cells holds an Insert redline. The same holds for a
row or column delete inside a pending-insertion table. A column delete is also refused in a table
that holds a pending row insertion, and a table delete when a table nested in it, at any depth, is
a pending insertion or holds a pending row insertion. Rejecting any deletion inside a tracked row
clears the row's tracking (`lcl_RemoveTrackingOfTableRow`), so Reject All would keep it empty.
Deleting it anyway loses the insertion: for the same author
LibreOffice takes the text back and the rollback's Undo returns it as per-cell insertions, and for
another author the deletions stack on the cell text while the table or row insertion itself is dropped,
so either way Reject All leaves an empty table or row. If LibreOffice records nothing for another
reason (e.g. a protected merged cell reaching into the band) it also refuses with `TABLE_BAND_NOT_DELETED` / `TABLE_DELETE_NOT_TRACKABLE` (table and row/column deletes in a protected section refuse `PROTECTED_SECTION` via `edit_lock` before any dispatch). `EditReviewSession.record_mutation` anchors multi-cell `table_delete` and row/column deletes in the
first cell that changes, and `inline_review` resolves them one cell at a time in a single compound
undo step. Writer anchors each **empty** row with a U+200D but records no redline for it, so the
tool deletes those anchors with tracking on — without that, Accept All left the empty rows behind as
a table. Rejecting keeps the anchor in the empty cell, as LibreOffice's own Delete Table does.
Tracked rows: `table_get_cells` and `table_list` report `deleted_rows` (0-based) for rows pending
deletion (`HasTextChangesOnly` false and every cell's text struck), whose cells read empty, and
`table_set_cell` refuses to write into them in every recording state, because any live text keeps the
row on Accept All (`SwTableLine::UpdateTextChangesOnly`, `sw/source/core/table/swtable.cxx`). A
recorded `table_set_cell` in the first cell of a tracked inserted row keeps the row's U+200D, whose
Insert redline is what lets Reject All remove the row, and reads leave a leading U+200D out of the cell
text. A recorded multi-line `table_set_cell` compares each line's visible text, leaves unchanged lines alone when only another author's pending deletion makes their raw text differ, routes changed lines through `record_preserve_replace` so neighbouring pending deletions stay untouched, and raises `CELL_TEXT_IS_PENDING_DELETION` before anything is written when any differing line's raw text already equals its requested line. A recorded `table_set_cell` or `apply_content` replace (one match or `all_matches`) over another
author's text in a table or row that is a pending insertion is refused with `CELL_IN_PENDING_INSERTION`
before anything is written (`refuse_edit_over_pending_insertion`): the deletion stacks on that insertion
and splits it, so Reject All would keep an empty table or row (also for Word row insertions, `w:ins` in
`w:trPr`). An empty cell, the text after the kept U+200D, and the agent's own freshly inserted table
stay writable; another author's insertion that starts at a table node is read through
`redline_bounds`, so it does not make the agent's own table look foreign. A recorded plain-text replace
(`replace_preserving_format`, so `table_set_cell` and plain `apply_content` alike) strikes the text
runs one by one around an as-character or at-character picture, frame or shape. At the first
at-character object the new text goes in between the two struck runs, because Writer would otherwise
join them into one deletion that Accept All empties together with the object. It inserts at the start
when the range holds no text, so Accept All keeps the object. An empty replacement, a second
at-character object at another point in the range, and anchor-range writes (HTML import) still lose
an at-character object on Accept. That second-object limit applies only to the whole-block fallback
(`replace_preserving_format`); a recorded surgical edit whose changed words stay between frames keeps
every frame in place without touching its anchor, except when it deletes text next to an at-character
frame whose other side is already struck, in which case it takes the whole-block path so Writer does
not join the two deletions across the frame anchor. Across paragraphs, changed paragraphs are paired as
with Track Changes off: unchanged paragraphs are untouched, each edited paragraph is recorded word by
word like a one-paragraph edit (a paragraph whose change touches a point bookmark, deletes text
covering a range bookmark, or crosses a bookmark interior; one holding another
non-text portion; one crossing a pending change; one over the run limit or diff threshold; or one
whose change inserts at the paragraph start is struck whole with new text after the struck text) so
Accept All keeps its paragraph style and inner bookmarks, removed paragraphs are struck with their
break, and new paragraphs are tracked insertions (a paragraph added after a heading takes the
heading's Next Style). A recorded write reports `FLATTENED_WARNING` whenever a range it strikes
whole holds several runs: a whole block, a paired paragraph that could not be edited word by word,
or a single word-level edit whose old text spans several runs; other edits add no warning. On both the
recorded and untracked paths, very long paragraph pairs (over 2,000 combined characters) pair by
character content (`quick_ratio()`) rather than exact sequence matching to bound main-thread time. An
empty replacement, an empty old paragraph that gets text, a removed first paragraph holding an
overlapping range bookmark, a changed or removed paragraph starting inside an own pending insertion
(the agent's author in Record/Wait, or the user's own pending insertion, by profile name, with user
recording; any author's when the profile holds no name or initials, via `starts_in_own_insertion`), a
range containing a `TextTable`, and an ambiguous Shift+Enter line-count change still fall back to a
whole-range strike (which inserts paragraph breaks as paragraph breaks, or refuses with
`AMBIGUOUS_LINE_BREAK`).
Formula and number cells are refused while recording:
`SwXCell::setString` (`sw_setString`, `unotbl.cxx`) clears the formula and value with no redline and
no undo action, so Reject All would bring back only the text. `tracking_manage accept|reject index=N`
refuses one cell of a tracked row insertion or deletion whose other cells hold their own redlines:
resolving one cell resets the row's `HasTextChangesOnly` and leaves the rest of the row as plain text
changes; the user resolves the row in Manage.
A tracked row insertion also leaves the anchor in the new row's first cell, and it stays after
Accept. `table_get_cells` (and `table_set_cell`'s `old_text`) read a cell that holds only the
anchor as empty; `get_content` still exports it as the cell's text. So `table_set_cell` with
empty text on such a cell returns `ok` and changes nothing, in every mode: the anchor is what
LibreOffice tracks the row by, and removing it would drop the row's redline.
`apply_content` uses that same delete (including the `CELLS_PROTECTED` check) when an empty replacement is the last content left in the table, inside the edit's existing review session. Clearing one cell while another cell still holds text or any non-text object (picture, frame, shape, chart, field, note, comment, bookmark, or control, including `AT_PARAGRAPH` objects) stays a text edit.

Blocking wait applies only to **`apply_content`** from a **background thread** (sidebar
chat worker or MCP HTTP thread). The main thread never block-waits so the user can click accept/reject.

The edit runs on the main thread in `_do_edit`. Checks finish before `EditReviewSession` is
constructed. Wait mode keeps the returned session to poll `wait_for_review`; the session holds
no document state that needs releasing when an edit raises or completes.

## How a change is tracked

`plugin/writer/review_scan.py` owns fail-closed `getRedlines()` enumeration and `wa-review:` token helpers. `plugin/writer/edit_review.py` owns the session via `EditReviewSession` and change tagging; `plugin/writer/recorded_edit.py` owns review-mode readers, `record_write`, `flag_*`, and `run_in_undo_group`; `plugin/writer/surgical_replace.py` owns `record_preserve_replace` and the `edited_context` echo:

* `record_mutation()` snapshots the document's redline identifiers, runs the edit, and tags every
  **new** redline's `RedlineComment` with a per-change token `wa-review:<session>:<n>`. Only an exact
  `wa-review:<session>:<n>` comment (no whitespace, no extra colons, numeric `<n>`) on a redline
  authored by `WriterAgent` or `WriterAgent (deletions)` counts as an agent token; a user comment
  that merely starts with `wa-review:` or a token-shaped comment on another author's redline does not.
  `<n>` is the session's per-attempt counter, not the number of registered changes, so a tag left
  behind on an unregistered edit cannot be the token of the next registered change.
* Tagging is **fail-closed**: if the pre- or post-edit redline scan is incomplete, the edit still
  applies but its redlines are **not** tagged — they stay untagged (treated as the user's own) so
  Accept/Reject All never touches a misclassified user redline; an unreadable `RedlineDateTime` or
  `RedlineSuccessorData` also makes tagging refuse (fail closed).
* The **split-piece rule** skips any new-identifier redline whose `(type, author, date, comment)`
  matches an old redline, because splitting an existing insertion creates a tail piece with a new
  identifier and the old metadata. Exception: an untagged agent-authored redline dated within the
  last 10 s belongs to the current edit rather than an older split piece, so a new edit in the same
  clock second as an untagged agent redline is still tagged completely.
* Completion is a reliable empty intersection of redline comments with tokens on **registered**
  changes — **not** "zero redlines in the document", and **not** "every `wa-review:<session>:`
  comment is gone". A tag left behind when the change was not registered (tagging failed, or the
  missing-anchor clear left the token) does not keep `wait_for_review` blocked. `<n>` is the
  session's per-attempt counter, not the number of registered changes, so a tag left behind on an
  unregistered edit cannot be the token of the next registered change. An incomplete
  scan still fail-closes. The user's own pre-existing redlines never block or confuse it.
* Each change is anchored by a text cursor spanning its **change's own redline span** (not the
  whole paragraph; for a change spanning several texts such as table cells, the first text that
  changes), so several changes in one paragraph each get a correct outcome and `final_text` preview.
  Cursors follow edits and never enter undo history, so nothing is removed after review (undo after
  a resolve finds nothing missing, and nothing reaches saved files). Text typed directly after a
  pending change joins the cursor and reports `modified`. Undoing an adjacent resolved change can
  also re-insert text at another pending change's cursor end, so that change reports `modified`.
  Bookkeeping writes use `UndoLock` (`compound_undo.py`), which leaves a document with undo off untouched.
* Tracking is forced on for the duration even if the user didn't have it on, and their prior
  `RecordChanges` state is restored afterward. Markup is forced **visible** (`ShowChanges = True`)
  so a reviewable change is never left invisible.
* Insertions are authored `WriterAgent` and deletions `WriterAgent (deletions)`, so LibreOffice's
  by-author coloring renders new vs removed text in two distinct colors. A deletion that lies
  wholly inside one pending `WriterAgent` insertion keeps the `WriterAgent` author
  (`review_authors.deletion_author`), so LibreOffice removes the text from that insertion outright.
  A `WriterAgent (deletions)` deletion would stack on the insertion and split it, and Reject All
  would then leave the inserted paragraph's style or list on the next original paragraph. Text is
  removed outright only when the replacement joins that insertion: the run-by-run replace checks
  the old and new text together after inserting, and a replace that deletes first requires the
  insertion to extend past both ends of the deleted text. At an insertion's edge LibreOffice keeps
  the new text as a separate Insert (`SwRedlineData::CanCombine` fails on the `wa-review:` comment),
  so the old text is struck as before and rejecting the new change brings it back. An edit folded
  into the insertion leaves no new redline: it gets no review fields (an `apply_content` search or
  anchor replace says so in its message), and a Wait call returns at once.
* Crash recovery for the office author:
  * The user's real name is saved to `<profile>/user/config/writeragent_office_author.json` before
    the first swap, and whenever that name changes.
  * At startup, WriterAgent writes it back if the profile name is still `WriterAgent` or
    `WriterAgent (deletions)` with an empty surname.
  * A profile stuck before this fix (no file) is left alone, with a warning in the log.
* Format redlines recorded by `style_format_text` and character `apply_style` in record/wait mode
  get `WriterAgent` as the author from the review session unless the target overlaps an insertion
  by someone else (`EditReviewSession(format_ranges=...)`), so formatting the agent's own pending
  insertion folds into it and keeps it rejectable (`PreAppendFormatRedline` in
  `DocumentRedlineManager.cxx`). When the target overlaps a pending insertion by another author, the
  office author stays so rejecting does not keep the other author's text. `ParagraphFormat` redlines
  recorded by `style_format_text` and paragraph `apply_style` are authored `WriterAgent` in
  record/wait mode (they never fold into an insertion).
* Secondary link-target updates after a heading rename (`EditReviewSession.tag_side_effects`,
  including `target='selection'` and streamed Extend/Edit Selection) are
  recorded as tracked Delete + Insert of the link text, tagged with an agent token so Accept/Reject
  resolves them, and omitted from `ChangeRecord` so `wait_for_review` neither waits for them nor
  reports them in `review.changes`. Both the link deletion and insertion are authored
  `WriterAgent` (not `WriterAgent (deletions)`). When the user records changes with review off,
  the link redlines are still authored `WriterAgent` so they do not merge with the user's own
  redlines across a paragraph mark.
* A recorded plain-text, inline, or block replace (`<p>`, `<h1>`, lists, partial blocks,
  `full_document`, headers/footers, and selection replaces) whose replaced range overlaps a range
  bookmark without strictly lying inside it (for example a Word `_Ref…` heading or clause target,
  or an inner bookmark inside a rewritten clause) re-creates that bookmark so the new text
  stays inside it (`bookmark_restore.extend_bookmarks_over_insert`), because LibreOffice never
  grows a bookmark over text inserted at its edge and deletes a bookmark wholly inside a tracked
  deletion on Accept All. For whole-paragraph block replaces carrying a range bookmark on the
  first replaced paragraph, `_replace_whole_paragraphs` prefers the `"following"` deletion shape
  (new paragraph before the struck one, falling back to `"text"`), except when the struck text
  keeps a comment anchor or the predecessor ends in the recording author's own pending insertion,
  where it takes `"previous"` and opens the import at the predecessor's end (or `"text"` when
  no preceding break is usable), so Accept All leaves the
  bookmark on the new paragraph (or on the write's marker span), ending at its end, when the
  old mark ended in the struck paragraph. Ending on the struck paragraph would leave the mark
  holding a paragraph break, and Word's REF field would split the referring paragraph. When
  the write carries a complete `<a id>` / `data-lo-bookmark-end` marker pair for a range
  bookmark still sitting on struck text, `extend_bookmarks_over_insert` uses that marker span
  as the target regardless of paragraph counts: a later-paragraph bookmark moves wholly onto
  the marker span, and a first-paragraph bookmark lands on the marker span when it precedes a
  struck end (Accept All keeps the exact reference, while Reject All deletes the bookmark and
  shows "Error: Reference source not found", per Keith 2026-12-06 option a) or joins the marker
  span with its struck old extent only when the new text follows it (such as an inline write
  inside one paragraph, keeping in-session Reject All exact). A repeat of an honoured struck
  bookmark id in the same write is stripped with `BOOKMARK_DUPLICATE_IGNORED`. Without a
  complete marker pair (including plain-text recorded replaces), the clip in
  `extend_bookmarks_over_insert` limits a first-paragraph mark to the one new paragraph matched
  by outline level, including a recorded `full_document` write, rather than the whole new body;
  for block writes, a later-paragraph bookmark falls back to the new paragraph at the same
  position (or onto the only new paragraph), so Accept All keeps the reference working and
  Reject All shows "Error: Reference source not found". Inline writes, whole-range plain writes
  without a marker pair, and removed paragraphs of a paired plain write leave a surviving
  later-paragraph bookmark on struck original or
  other-author text, and block writes whose new paragraph count differs from the old one and is
  more than one do the same: lost on Accept All, exact on Reject All (never an empty bookmark in
  paragraph 0). A paired plain multi-paragraph write treats a bookmark inside a changed paragraph
  like a one-paragraph replace (kept on Accept All, widened to the struck text's end on Reject All);
  in Record/Wait and with user recording under a named profile this also holds inside another
  author's pending insertion, except Reject All removes the bookmark together with that rejected
  insertion instead of widening it (when the user profile holds no name or initials, any author's
  pending insertion takes the whole-range fallback). When a surviving
  later-paragraph bookmark lay inside the agent's own pending insertion before the write (struck,
  or left unstruck when the match lies strictly inside that insertion), however, an inline or
  whole-range plain write without a marker pair joins it to the new text (clipped to the new text
  when the new text comes first before a struck end, or spanning both when it comes after or the
  mark stays unstruck): Accept All keeps the reference on the new text, and Reject All deletes the
  bookmark with that insertion (except when the match starts mid-paragraph and stacks a deletion at
  the insertion edge so the new text lands strictly inside the insertion, where Reject All leaves
  an empty bookmark at the restored paragraph's end; rejecting only the follow-up when the new text
  comes first also deletes the bookmark instead of returning it to the old pending text; another
  author's pending insertion keeps the struck-text rule for inline and whole-range plain writes).
  This is checked by `test_recorded_search_followup_over_own_insertion_keeps_later_bookmark_uno`.
  A bookmark whose end has visible text before it in its paragraph (whitespace included) keeps that
  end. When the new text follows the struck bookmark, the mark still spans both and in-session
  Reject All restores the old text. When the bookmark ends on the new paragraph or marker span only,
  Reject All deletes it and the reference reports a missing target. Keith 2026-12-06 (option a)
  keeps this Accept All clip on every rewrite, the same for all spans (`full_document` and
  search alike), and accepts that Reject All of a recorded rewrite drops the `_Ref` bookmark.
  Earlier E1/D1 wording that Reject All leaves the bookmark on the insertion boundary is wrong
  for this clip case. A bookmark wholly inside or partly overlapping the replaced text survives
  Accept All over the new text, at the cost of widening to the insertion edge on Reject All
  when the new text lands after the struck text (because one bookmark name cannot occupy two
  disjoint spans). A recorded partial write that starts at a paragraph start imports at the end
  paragraph's start, so that layout counts as new text landing after the struck text
  (`test_recorded_partial_write_from_para_start_bookmark_on_first_para_uno`). Any later recorded
  write (block, inline, or plain) that removes the pending insertion holding the bookmark puts
  the bookmark back on its new text, so Accept All still keeps the reference. LibreOffice's own
  `__RefHeading__`/`__RefNumPara__` marks are left alone.

**Agent identity:** `tracking_manage` refuses any redline authored by `WriterAgent` or
`WriterAgent (deletions)` in every review mode, tagged or not. This covers DOCX/DOC/RTF reloads
(which drop the comment on a tracked change), a style format stacked on another author's insertion,
table-only inserts, a deletion stacked on another author's insertion, and an agent change whose
comment the user edited. Those untagged redlines are not in the review toolbar, popup, or Reject
all; resolve them in *Edit ▸ Track Changes ▸ Manage*. A user whose office name is exactly
`WriterAgent` or `WriterAgent (deletions)` is treated as the agent by `tracking_manage`. RTF
stores header and footnote change authors as `0`, which loses the identity.

### Surgical word-level edits

Small edits in long paragraphs use **surgical** per-word sub-edits in every mode (untracked,
user recording, Record/Wait) instead of one whole-block replace
([`plugin/writer/word_diff_split.py`](../../plugin/writer/word_diff_split.py); the split decision is
made in `record_preserve_replace` in
[`plugin/writer/surgical_replace.py`](../../plugin/writer/surgical_replace.py), called from
[`plugin/writer/apply_document_content.py`](../../plugin/writer/apply_document_content.py)).
With Track Changes off, each sub-edit is an untracked in-place replace, so bold, italic and link
boundaries outside the changed words do not move:

* A word-level diff splits the replace into several tight Delete+Insert pairs (or untracked in-place
  sub-edits when Track Changes is off) — one reviewable change per sub-edit when recording — when the
  changed-word fraction is below a threshold (default **0.6**).
  Identical `old` and `new` produce no sub-edits and no redline, including when the selection is longer than the 4000-word cap; when no hyperlink was updated either, the tool replies with `"No change needed (visible text is already identical)."` and `replaced_count: 0`. That cap applies to the whole word list only when it fits; when it does not, the common word prefix and suffix are removed first, and only a middle that is still over 4000 words becomes one whole-block edit.
* The diff runs on the block as the model saw it (pending deletions omitted) and maps sub-edit offsets
  back to the live paragraph; a block that holds another author's pending change stays surgical as
  long as no sub-edit shares a character with that change (except, while recording, a sub-edit
  inside, across the edge of, or covering another author's pending insertion, where LibreOffice
  stacks the deletion on the overlapped part and splits the insertion at the sub-edit's edges so
  Accept All and Reject All work as expected, and rejecting the agent's two changes restores the
  insertion in one piece—both in session and after a DOCX round trip; rejecting only the
  counterparty's visible piece leaves the part the agent struck pending under the agent's
  deletion, and Reject All then removes it) and no sub-edit contains struck text (abutting a foreign change stays surgical
  because LibreOffice keeps different authors' adjacent redlines separate). While recording, fields,
  cross-references, comments, frames, footnote and endnote anchors, form fields, and bookmarks (Word
  `_Ref`/`_Toc` targets included) stay in place as fixed points and only the words between them are
  struck, and text or punctuation glued to a field or note number (such as a comma after a
  cross-reference or a word before a footnote anchor) is struck alone because a sub-edit whose
  unchanged head or tail runs across a fixed portion is cut at the portion's edge before the segment
  and pending-change checks run—so a comma beside a cross-reference that is itself a pending
  insertion is still struck alone and Accept All keeps the field. An edit that still crosses or
  overwrites a fixed portion after cutting (such as changing text on both sides of a field, e.g.
  `"(3.2)"` to `"[3.2]"`), touches a point bookmark, or deletes text covering a range bookmark
  (replacing or deleting the first or last word of a `_Ref`/`_Toc`/`__RefHeading__` target, or
  adding text at either end of it, stays word-level, and a bookmark exactly over a replaced word
  then covers the new word), appends after
  a field that ends the
  replaced range, deletes text next to a zero-width fixed point whose other side is already
  struck, or hits several paragraphs, a content control or ruby (Reject All after an ODT reload or
  export changes them), (when untracked) any non-bookmark object, or is a pure insertion at the
  start of a plain-text paragraph (no field, comment, frame, note, fieldmark or bookmark,
  including a zero-width comment or empty field at either edge) whose previous paragraph ends in
  the recording author's own pending insertion, still takes the whole-block path. A recorded
  `table_set_cell` beside a note therefore keeps the note on Accept All when only the words beside
  it change (`test_recorded_table_set_cell_beside_footnote_keeps_note_uno`), while
  a whole-cell rewrite that keeps its number refuses
  (`test_recorded_table_set_cell_whole_rewrite_over_note_uno`).
* In both modes, text added right before a range bookmark's start or right after its end stays
  outside it, as when a user types there (`SwTextNode::Update`, i#29942), so every cross-reference
  to it keeps its text, and Reject All leaves the mark unchanged. Punctuation glued to a bookmarked
  word (`Goods` → `Goods, Inc.`) is written as an insertion after the word, so it also stays
  outside. Letters, digits or combining marks that continue the word (`Goods` → `Goodsx`,
  `कम` → `कमा`) replace the word, and the bookmark covers the new word. A `__RefHeading__`
  cross-reference always shows the whole heading paragraph (`SwGetRefFieldType::FindAnchor`), so
  text added at either end of a heading appears in it. An edit that falls back to the whole-block
  path (over the diff threshold, or several paragraphs) still replaces the whole hit, and a
  bookmark over it then covers the new text (`test_text_added_at_bookmark_edge_stays_outside_uno`).
* Pre-flight offset checks and right-to-left apply avoid UNO position drift; grouped undo context
  rolls back on failure. While recording, a search hit inside a table cell is split word by word
  like a body hit (it is read through a cursor on the cell's text); with Track Changes off a cell
  hit is still one whole-block replace, reported ``kept`` when its text looks the same throughout
  (covered by
  ``test_recorded_cell_search_hit_strikes_only_changed_words_uno`` and
  ``test_recorded_one_word_cell_hit_inserts_after_struck_word_uno``). HTML writes on a cell hit
  snapshot bookmarks from that cell's text only (``bookmark_restore.bookmarks_in_range``). So with
  Track Changes off, a whole-paragraph block write keeps bookmarks in other cells and in other
  paragraphs of the cell, and an ``<a id>`` naming one of them is dropped with
  ``BOOKMARK_DUPLICATE_IGNORED``
  (``test_untracked_cell_search_write_keeps_bookmarks_elsewhere_in_table_uno``).
* HTML/import paths use atomic delete-then-import so review mode never leaves a bare deletion
  stranded mid-import. A single-paragraph plain replace (`replace_preserving_format`) inserts the new
  text after the longest run so the new text inherits that run's formatting, and carries the common
  link only when the whole range shares one URL. Whole-paragraph block replaces
  (whether Track Changes is recording or not)
  are owned by `_replace_whole_paragraphs`, which while recording chooses one of three deletion shapes:
  (1) when an untracked paragraph break precedes the range in the same section, either the struck
  text keeps a comment anchor or the preceding paragraph anchors no `AT_PARAGRAPH` object (frame,
  picture, shape, or embedded object—ODT save hides deletions via `SwXMLWriter::Write_` and restores
  them with `SwMoveFlags::ALLFLYS` in `SwRangeRedline::MoveFromSection`, which would carry those
  objects onto the struck paragraph when the deletion starts at the predecessor's end, whereas a
  kept comment opens the import paragraph there first),
  the replacement does not end with a table (a trailing table leaves a leftover empty paragraph
  that `drop_leftover_paragraph` must merge forward into the struck paragraph rather than a live
  follower), and either the struck text keeps a comment anchor or the range carries no range
  bookmark to preserve, it deletes that break plus the
  old text (`¶old`), restores the struck paragraph's style, direct properties, numbering, and
  whole-range character properties untracked, and opens the import paragraph after the struck text
  (leaving struck text first, then new blocks while pending), or at the predecessor's end before
  the struck break when the struck text keeps a comment anchor, holds a legacy form field, or the
  predecessor ends in the recording author's own pending insertion
  (see Reject All below), leaving new blocks first while pending so Accept All appends any kept
  comments to the end of the last new paragraph; (2) when the struck text keeps no comment anchor
  and ``"previous"`` is unavailable, the preceding paragraph anchors an `AT_PARAGRAPH` object,
  the replacement ends with a table, or the range carries a range bookmark, the
  follower is in the same section and does not start a new page, and no pending redline overlaps
  the paragraph, it falls back to deleting across the following break (`old¶`) and imports before
  the struck text. ``"following"`` is not used for an anchored predecessor or a range bookmark
  when the predecessor ends in the recording author's own pending insertion; that write opens the
  import at the predecessor's end. (3) otherwise (including when the struck text keeps a comment anchor and
  ``"previous"`` is unavailable or the replacement ends with a table) it deletes only the
  text, leaving one empty paragraph (holding any kept comments and keeping its numbering) after Accept. In all cases, direct
  numbering and `NumberingIsNumber` are restored untracked after the split (for `"following"` and
  `"text"`, and on the import target when keeping layout), direct character formatting is reset on
  the import target (and direct paragraph formatting and numbering too when the replacement changes block
  type or style, while keeping layout and uniform font for plain `<p>` replacements), and the leftover
  synthetic paragraph is dropped untracked. Post-import block styling (`apply_block_lo_styles`) also runs
  untracked so setting whole-paragraph `CharHighlight`/`CharBackColor` on a newly inserted paragraph does
  not stack a `Format` redline over its `Insert` redline (whose Reject would otherwise drop only the
  format and double the text), and `AT_PARAGRAPH` kept-frame markers (`image_placeholders.py`) are placed
  at the end of their host paragraph so clearing the marker does not split the `Insert` redline at
  offset 0 and leave the pasted frame attached to the preceding paragraph on Reject All. While
  recording, whole-paragraph, `full_document`, anchor-range, inline-selection, plain-selection, and
  partial block recorded writes also restore unchanged User fields and `GetReference`
  cross-references (`field_restore.restore_flattened_fields`), replacing the XHTML export's trailing
  nbsp with an ordinary space when the original had a space. Anchor-range, inline-selection,
  plain-selection, and partial block writes compare only the imported span (`imported_span`) against
  the replaced range, including inline writes inside a table cell. Unchanged text is matched by a
  word diff (`word_diff_split.split_change`): a field stays static text when a word of its shown
  text, a separator inside it, or punctuation joined to its first or last word changed, or when it
  sits in a table that a block write re-imports (a post-import cell edit splits the write's Insert
  redline per section via `SwRedlineTable::InsertWithValidRanges`, `docredln.cxx`). A field in a
  reordered paragraph stays live when its words are matched. When the changed middle exceeds the
  4000-word cap, only fields whose words lie inside the unchanged leading or trailing words are
  kept. The pre-write snapshot (`field_restore.range_fields`) leaves out fields already struck by
  an earlier pending deletion; for a range starting mid-paragraph, it reads that state at the range
  start, so a field after the end of a deletion that began in an earlier paragraph is still
  restored. A recorded partial block replace (search match, anchor range or selection starting or ending inside a paragraph) deletes the paragraph break the HTML import ends with. That break is inside the agent's own insertion, so it leaves outright. When the replaced range ends inside a paragraph, the replace restores the end paragraph's pre-clear format (`end_fmt`, including direct paragraph properties that `SplitNode` would otherwise drop) onto the merged paragraph untracked; when the range ends at the paragraph end, the last new paragraph keeps its own format. A recorded partial write starting at a paragraph start imports at the start of the range's last paragraph, so the struck text shows as two Deletes around the insertion, Accept keeps the end paragraph's format on the tail and the first paragraph's layout on the first new paragraph, and Reject keeps both originals. Accept All keeps the tail on the last new paragraph, as with Track Changes off, and Reject All restores the original paragraphs and formats. In `full_document` replace, an empty body (either blank
  or only struck leading tables) imports after its empty paragraph (leaving one leading empty
  paragraph after Accept and keeping it `Standard` on Reject), while non-empty bodies delete and open
  a fresh paragraph before the struck text, leaving one trailing empty paragraph after Accept; any
  synthetic leftover paragraph opened before the import is also dropped untracked (`RecordChanges`
  temporarily off) via `drop_leftover_paragraph` — merging forward after a trailing table — so
  the paragraph break is not a tracked delete, keeping separate paragraphs intact without word
  concatenation. An inline rewrite that empties a paragraph while a range mark sits in it (window
  selection held by `KeepViewSelection`) or that adds a floating picture drops the import's leftover
  empty paragraph through `drop_leftover_paragraph` with `RecordChanges` off, and with nothing
  imported for visible text it is refused with `HTML_IMPORT_FAILED` and rolled back as before. Before a leading table, `insert_mixed_or_plain_html` is the single owner that
  disposes the empty split-node paragraph untracked via `drop_empty_paragraph_before_table`
  across all body write paths, while `insert_html_after_paragraph` owns only the trailing
  leftover. A change starting at a table has no text range for per-change inline resolution and
  resolves through Accept/Reject All or Manage. `TABLE_INSERT_FAILED` checks run inside the edit's
  undo group, so a failed table insert rolls the edit back. `full_document` refuses any hidden
  or conditional section (`HIDDEN_SECTION`) or protected non-index section (`PROTECTED_SECTION`)
  outside headers and footers and the tables and frames in them (a read-then-write would reveal
  hidden text or drop section protection), any document index (`DOCUMENT_INDEX`, since `full_document` would flatten it into plain text), any leading table that is another author's pending insertion while recording (`TABLE_DELETE_NOT_TRACKABLE`), as well as pending tracked insertions or deletions by
  anyone while Track Changes is off (`PENDING_TRACKED_CHANGES`; an untracked rewrite erases them
  unreviewed, whereas recorded rewrites keep other authors' deletions and stack on their insertions),
  and while Track Changes is off also refuses direct page, column or page-style breaks on tables
  after the first block (inline replacements across paragraphs with a direct break or page style
  on paragraph 2+ are refused pre-import, so `dry_run` tags `edit_refused` and `all_matches` skips
  them per match; `all_matches` also pre-skips block replacements whose block count disagrees with
  a break-bearing match and pre-skips every break-bearing match when the replacement contains a
  table; block replacements restore paragraph breaks and verify inside the write's
  undo group, rolling the edit back with `OBJECT_IN_REPLACE_RANGE` or `OBJECT_IN_ANCHOR_RANGE` if
  any direct break, page style, or positive page-number offset was not restored — in `all_matches`,
  a same-count style-change break-loss rolls back the whole batch atomically because LibreOffice
  cannot undo inside an open compound undo context; the first block's break and page style are kept.
  When a `full_document` rewrite changes the paragraph count, a later paragraph's break is kept if
  its line survives with the same style, or if it falls in a changed run that has as many new lines
  as old ones and at least one other line survives; otherwise the write is refused)
  and formatted tables
  (formulas or values, header rows, borders, backgrounds, margins, alignment), including leading
  tables (`OBJECT_IN_REPLACE_RANGE`), plus sections with columns or indents (`SECTION_BOUNDARY`),
  and places new content outside a leading non-index section
  (while recording, a paragraph is added untracked before a leading section and after a
  trailing one so Accept removes those sections whole; Reject leaves those empty paragraphs). `selection`
  refuses a range starting in a table and ending outside it (`SELECTION_SPANS_TABLE`), an enclosed
  formatted table (`OBJECT_IN_REPLACE_RANGE`) or wholly enclosed section with columns or indents
  (`SECTION_BOUNDARY`) while Track Changes is off (matching `full_document`), a floating object,
  several objects, a cell block, or a view with no caret such as Print Preview (`SELECTION_NOT_TEXT`);
  one selected as-character object inserts right after it (or after its paragraph for block content).
  With Track Changes off, `search` and `start_anchor`/`end_anchor` replaces also refuse a range
  that wholly encloses a section with columns or indents (`SECTION_BOUNDARY`); `all_matches`
  skips such matches.

Optional internal configuration keys (set in `writeragent.json`, no Settings UI; read on every replace, out-of-range values are repaired to the default on load):

| Key | Default | Meaning |
|-----|---------|---------|
| `doc.agent_edit_diff_threshold` | `0.6` | Max changed-word fraction (0–1) before a plain replace falls back to one whole-block replace instead of word-level edits |
| `doc.agent_edit_max_surgical_runs` | `40` | Cap on sub-edits per replace |
| `doc.agent_edit_split_author_colors` | `true` | Set `false` to disable the separate deletion author on every recorded agent edit (surgical, whole-block, HTML block, `full_document`) |

## Outcomes

After review (or timeout) each change reports one of:

| `outcome` | Meaning |
|-----------|---------|
| `accepted` | The anchored text now matches the proposed form. |
| `rejected` | The anchored text now matches the original form. |
| `modified` | The user edited the area during review — the agent must not assume either text survived. |
| `pending` | Still unresolved at timeout (`complete: false`), or the pending scan was unreliable. A change whose token is gone while an agent-authored Insert or Delete redline with no `wa-review` token touches its anchor (Undo then Redo, or an edited change comment) is still `pending`, and the wait keeps going until the user resolves it (`_pending_without_token`). Another author's redline, and untagged agent Format or ParagraphFormat redlines, never count. An untagged part of the same edit (a deletion stacked on another author's insertion) keeps the change `pending` until the user resolves that part in Edit > Track Changes > Manage. |

Each change entry also includes `final_text` (preview of the anchored region after review). It is
the anchored span, not the word the user sees. Text typed right after a pending change joins the
span; after Undo then Redo, Redo puts the inserted text back next to the span rather than in it,
so that change can report `modified` once resolved.

A tracked change disappears on **both** accept and reject, so the outcome is derived by comparing
the anchored region against the pre-computed accept-form and reject-form, not by reading the
redline afterward. Both forms drop a paragraph break inside a removed run (matching Writer's
`DeleteAndJoin`), so a change across paragraphs compares against the joined paragraph Writer leaves.

If a portion read fails while building that accept-form or reject-form, the accumulated skipped prefix is used (without falling back to the raw string which could glue deleted text).

## Tool response shape

When blocking wait is active, `apply_content` (chat sidebar and MCP on a worker thread)
returns this schema:

```json
{
  "status": "ok",
  "review": {
    "complete": true,
    "timed_out": false,
    "changes": [
      { "id": "wa-review:ab12cd34:0", "outcome": "accepted",
        "original_preview": "…", "proposed_preview": "…", "final_text": "…" }
    ]
  }
}
```

On timeout: `"complete": false, "timed_out": true`, pending entries report `outcome: "pending"`,
and the tool message asks the agent to have the user finish reviewing before continuing.

When the document's tracked changes are password-protected (Edit > Track Changes > Protect,
`RedlineProtectionKey`), LibreOffice disables every Accept and Reject (`SwView::GetState`,
`sw/source/uibase/uiview/viewstat.cxx`), so `wait_for_review` returns at once with
`"complete": false, "timed_out": false, "changes_protected": true` and every change `pending`, and
the tool message asks the user to remove the protection. It checks on every poll, so protecting the
document during a wait ends the wait the same way.

Outside a blocking wait, `flag_tracked` / `flag_untracked` in
[`plugin/writer/recorded_edit.py`](../../plugin/writer/recorded_edit.py) are the single reporting owner for
`tracked`, `pending_review`, and `review_mode`: `tracked`, `pending_review`, and the do-not-resolve
note follow what was recorded in any mode (including Off while the user records), while `review_mode`
appears only while the mode is Record/Wait. `apply_content` decides via
`EditReviewSession.left_tracked_changes` in every mode.
A change counts even when it is untagged — for example, a deletion stacked on the user's pending
insertion. A replacement equal to the match gets no review fields. Text that LibreOffice merges
into an earlier pending agent insertion also leaves no new key, and the call that made that
insertion already reported it. In Wait mode, a call that
registered no change returns at once and carries the same fields only if it left an untagged redline.

## MCP vs sidebar

The review rules reach the sidebar prompt, the `review-modes` manual topic (MCP and the agent backend) and Writer sub-agents from one constant (`WRITER_REVIEW_MODES_RULES`); in delegate mode, MCP reaches `tracking_manage` only through that sub-agent. Writer `ok` results from `tracking_list` and `tracking_manage` also carry `REVIEW_RULE_NOTE`, so direct-mode MCP clients that never pull the manual still see the rule.

Both shells run the same `EditReviewSession.wait_for_review()`:

* **MCP** marks the mutating tool `long_running` so the call blocks on the HTTP thread (one
  request, one response — the response comes back after review). The per-document mutation gate
  stays held while waiting, so a concurrent mutating call on the same document queues behind it.
* **Sidebar** sets `is_async()` on the mutating tool so the chat worker thread blocks without
  freezing the drain loop; a `status_callback` shows "Review the agent's changes…".

In both, every document read/cleanup during the wait is marshalled to the main thread, which stays
free for the user's accept/reject clicks.

### Toggling review on/off mid-run

The chat loop reads the async-tool set once per send and MCP reads `long_running` per call, so
`doc.agent_edit_review_mode` can change between that decision and execution. In the sidebar every
tool runs on a worker thread (`tool_loop_actions.py`), where `apply_content.is_async()` is always
true, so the snapshot does not decide anything there; `execute()` marshals the edit to the main
thread either way. Turning review **on** mid-round simply means the in-flight edit runs without a
wait that round.

## Inline review UI

Reviewing through *Edit ▸ Track Changes ▸ Manage* is heavy, and the native UI exposes a replace's
Delete and Insert as two independent rows. WriterAgent adds:

1. **Inline resolve** — [`plugin/writer/inline_review.py`](../../plugin/writer/inline_review.py),
   wired by [`change_context_menu.py`](../../plugin/writer/change_context_menu.py) /
   [`review_click_popup.py`](../../plugin/writer/review_click_popup.py): left-click popup, right-click
   menu, accept/reject-all. The context menu interceptor is registered once per view (UNO identity, not Python `==`) and removed on `OnUnload`, so closed documents do not leak. Scratch documents are skipped (view registration is deferred via `run_after_scratch_loads` so `is_scratch_document` sees the registered `RuntimeUID`).
2. **Review toolbar** — [`plugin/writer/review_view_attachment.py`](../../plugin/writer/review_view_attachment.py)
   (`refresh_review_toolbar`, dock-once): **WriterAgent Review** toolbar (◀ Prev, Next ▶, Accept all, Reject all) appears while pending
   agent changes exist; hidden when the count drops to zero. Toolbar visibility uses
   `agent_change_presence(model, stop_at_first=True)`: if the scan is unreliable, visibility is left
   unchanged. Menu actions `review_prev` / `review_next` call `goto_adjacent_agent_change`. Counting
   follows the count-without-previews rule: `agent_change_presence` returns the distinct-token
   count on agent-authored redlines without reading text previews with `XTextCursor.getString()`. The toolbar's per-document
   modify listener (`review_view_attachment.schedule_toolbar_refresh` → `refresh_review_toolbar`) queues recount per burst with `main.post`, which runs on a later main-loop
   turn so it does not walk redlines inside the modify notification. The listener makes no UNO
   call per keystroke; the queued run looks up the LayoutManager and skips the recount while the
   toolbar is hidden.

The inline review UI lists and resolves only redlines that carry a `wa-review` token and an agent author.

Resolving selects each change to dispatch on it; `resolve_change_at_cursor` and
`resolve_all_with_feedback` put the user's own selection back afterwards (`KeepViewSelection`, as
`tracking_manage` does), so the next keystroke does not replace the resolved text. When the user's
selection is a cell selection in a table the resolve deletes, the selection is not put back, because
LibreOffice cannot select a table cursor whose table is gone.

### Exact-bounds resolve (modern LibreOffice)

On LibreOffice **≥ 25.04**, selecting a change's **exact** Delete+Insert bounds and dispatching
`.uno:AcceptTrackedChange` / `.uno:RejectTrackedChange` resolves **only that change**. Several
agent changes in the same paragraph can be accepted/rejected individually. Pre-dispatch overlap
checks refuse when a **user** redline or another **agent** change overlaps the exact span;
post-dispatch safety requires that no foreign `redline_identity_key` count dropped (the same rule
as `tracking_manage`).

Single-change resolve returns an honest `ResolveStatus`:
* `RESOLVED`: Success message ("Change accepted." / "Change rejected.").
* `REFUSED_SIBLING`: Attempts to resolve overlapping agent changes together as a group.
* `REFUSED_FOREIGN`, `NOT_ELIGIBLE`: Refusal hint directing to *Edit ▸ Track Changes ▸ Manage*.
* `NO_OP`: Reports that nothing was changed ("Nothing was changed. Resolve remaining changes from Edit > Track Changes > Manage.").
* `UNRELIABLE`: Reports unreadability and that nothing changed.
* `PARTIAL`: Reported with `ok=False` ("Started resolving changes but couldn't confirm the result -- some may have been resolved. Please review remaining changes in Edit > Track Changes > Manage."). Only returned after a dispatch was attempted and follow-up scan could not confirm the result. The document is left in its partially resolved state rather than attempting undo.

When the only thing in the way is other **agent** changes (e.g. the agent deleted a word from a
sentence it had inserted earlier, stacking a Delete on its own Insert), the click resolves that
whole overlapping group together instead of refusing (`_resolve_overlapping_agent_changes`). A user
redline in the group still refuses. Reject undoes a stacked Delete one layer per dispatch, so the
dispatch repeats over what is left of the group while each pass makes progress; success is claimed
only when exactly the group is gone. Multi-dispatch resolves (overlapping groups and mixed resolve-all
loops) are wrapped in a compound undo context so undo restores all resolved edits together in one step.

In bulk resolve (`resolve_all_agent_changes`), changes are attempted paragraph-wide first so clean paragraphs clear sibling agent changes in one dispatch. The paragraph check compares only the user's redlines against each span (`_classify_span_conflicts` skips other agent changes when the caller does not ask about them), so one pass costs the number of user redlines, not the number of agent changes. When a user redline in the paragraph triggers `REFUSED_FOREIGN`, bulk resolve retries with exact bounds. Overlapping user redlines -- including any user redline with only whitespace between it and the agent span -- still refuse; a gap containing any other character still resolves on the exact retry. If an exact dispatch proves to be a no-op, further exact retries are disabled for the remainder of that run.

On older builds where exact-bounds dispatch is a no-op, inline resolve falls back to a
paragraph-wide selection (which resolves every redline in range) and refuses when foreign or
sibling changes share those paragraphs.

All safety scans are **fail-closed**: incomplete redline enumeration never backs a success claim;
resolve-all returns user-facing messages when verification fails.

### Hidden markup (`RedlineDisplayType` 1 or 3)

`tracking_show(show=false)` sets `RedlineDisplayType` 1. That is a model-level hide
(`SwXTextDocument::setPropertyValue`, `WID_DOC_REDLINE_DISPLAY` → `SetRedlineFlags`): LibreOffice
moves each Delete's text out of the paragraph, so the redline has no span and its portion walk shows
one collapsed start marker with no end marker (`lcl_FillRedlineArray`, `unoportenum.cxx`). The
View ▸ Track Changes ▸ Show toggle is layout-only and leaves the type at 2.

* **Reads:** `DeletionState.apply_marker` skips a collapsed marker, so every portion-walk read
  (chat context, `search return_offsets`, `get_content` ranges, surroundings) sees the same visible
  text as with markup shown.
* **Resolves:** a selection over a replace covers only its visible half, and Writer switches to
  type 2 before resolving (`DocumentRedlineManager::AcceptRedline` / `RejectRedline`), so it would
  resolve only that half. Inline resolve, resolve-all and `tracking_manage` therefore run inside
  `review_scan.RedlinesShown`: they set type 2, read the redlines again, resolve, and put the user's
  type back. The "nothing to resolve here" answers (cursor off any change, no agent changes) come
  first, so they never toggle the display. `tracking_manage` finds the change at the listed index
  again by its identity key, because showing deletions resorts the redline table.
* **Navigation:** Next/Previous and the click popup cannot land on an agent change that is only a
  deletion while deletions are hidden, because it has no span; a replace is reached through its
  insertion.
* **Toggles:** `tracking_start`, `tracking_stop` and `tracking_show` change the user's own
  settings; when the document holds pending tracked changes their result carries a `warning`
  telling the model to say what it changed.

### When the user records changes and agent review is Off

When the user turns on Track Changes > Record while agent review is Off, operations that Writer cannot natively record are either flagged (`style_unreviewed: true`) or left undone with a reason:

* **Character and paragraph resets (`style_format_text` `reset`):** `SwDoc::ResetAttrs` (`docfmt.cxx`) has no redline branch, so `style_format_text` writes each recordable `Char*` property's pool default (`_recordable_reset_values`, or `"Standard"` for `CharStyleName`) before resetting it; `lcl_SetRedline` (`DocumentContentOperationsManager.cxx`) records the old attributes in a Format redline, and the reset drops the temporary value. Recordable `Para*` and `NumberingStyleName` changes (set or reset) record a `ParagraphFormat` redline via `makeRedline` after the character write; headings, list items, empty paragraphs, `BreakType`, `WritingMode`, `PageDescName`, `NumberingLevel`, `CharAutoStyleName`, `CharInteropGrabBag`, and `Char*` border complex-colour resets cannot be recorded this way and set `style_unreviewed`.
* **Picture deletes (`image_delete`, OCR `delete_image_after_insert`):** `SwXFrame::dispose` leaves no redline, so `delete_graphic` selects a `TextGraphicObject` and dispatches `.uno:Delete` (`SwWrtShell::DelRight`, Graphic case). Pictures Writer cannot record (drawing-shape `GraphicObjectShape`s, `ContentProtected` pictures, or documents with no view) fail closed: `image_delete` raises `IMAGE_DELETE_NOT_TRACKABLE` and OCR keeps the image (`"image_kept"`, listed in `kept_images_delete_not_trackable` on the agent result). Rejecting a non-as-character picture delete leaves a U+200D anchor pair (`delete.cxx`) where Writer moved the anchor to the character.
* **Paragraph `apply_style` (`SwUnoCursorHelper::makeRedline`):** `apply_paragraph_style_preserving_direct_char` temporarily turns recording off during the write so the `Char*` restore does not create `Format` redlines whose Reject drops the run's formatting, then records one `ParagraphFormat` redline per changed non-empty paragraph (authored `WriterAgent` in Record/Wait, or the current office user when review is Off) carrying `ParaStyleName`, direct paragraph properties, and `NumberingRules`. If the paragraph already has a `ParagraphFormat` redline, no second one is added so Reject restores the state before both changes.
* **Known paths that still bypass recording:** `frame_delete`, `chart_delete`, `shape_delete` (non-picture; a group member's delete also has no undo step and always warns), `form_delete_control`, `shape_upsert` (create), `shape_connect`, `diagram_create`, non-inline `frame_insert`, picture replace (`image_replace` and in-place `image_generate`), and `index_update_all` (these return `tracked: false` with a `warning` when recording or review is on; `index_update_all` refuses with `INDEX_HAS_TRACKED_CHANGES` when any index holds pending insertions or deletions), the comment tools in Record/Wait, `shape_upsert` (drawing-shape edit and non-text properties of a `TextFrame`; a Writer `TextFrame` text or character-format edit reports `tracked: true` when LibreOffice recorded redlines), `table_merge_cells`, `table_split_cell` into columns and `image_crop_and_highlight` (all of these warn the same way), and, with no flag, the property tools (`frame_set_properties`, `image_set_properties`, `footnote_update_settings`, `form_edit_control`, `shape_align`, `shape_group`, `document_set_properties`, bookmark tools), table formatting, page break, removing a hyperlink, and the streamed sessions' failure fallback, which keeps the generated text untracked (`WriterStreamedAppendSession.abort_and_restore` now collapses the partial continuation via `finish()`).

### Recorded block replace: the v1 promise

A recorded whole-paragraph replace (`search`, selection, or `full_document`) promises the following for Accept All / Reject All (*Edit ▸ Track Changes*, `.uno:AcceptAllTrackedChanges` / `.uno:RejectAllTrackedChanges`). After a DOCX/DOC/RTF reload the WriterAgent Review toolbar's Reject all does not list these changes [2893].

* **Accept All** gives the same document as the untracked edit, except the documented empty body paragraph (one per write-back: the text-only deletion shape, or a non-empty `full_document` replace with no following paragraph break). The `record_*` matrix in `tests/writer/test_roundtrip_uno.py` checks text, paragraph style, list label and comments after an ODT save and reload and allows that one leftover empty body paragraph per write-back, directly after the written block in the Accept All baseline (or at the end of the body), on Accept for whole-paragraph ops (`full`, `search`, `edit3`, `range`, `paragraph`, `list`). `plain`, `span`, header and footer allow none.
* **Table cell styles on recorded replaces:** a recorded `full_document`, selection, or header/footer replace gives each new table's `<td>` paragraphs the paragraph style of the same cell in the struck table it replaces when the replace adds one table per replaced table, the table keeps the same cells, and each cell keeps its paragraph count (`restore_struck_cell_styles`); a table whose rows, columns, or cell paragraph counts changed comes back `Table Contents`. With Track Changes off, body replaces (`full_document`, selection, and search) still leave cells as `Table Contents`; header and footer rewrites keep cell paragraph styles and alignment when the table keeps its rows and columns (see [page-api-reference.md](page-api-reference.md)). On `full_document`, tables that are already pending tracked deletions are left out of the pairing, so a second Record/Wait `full_document` write over the same table and a recorded write over a document starting with a table both keep cell styles; a write where the agent's earlier table is taken back outright (same-author delete) still gives `Table Contents`.
* **Reject All** restores text, paragraph style and numbering, in the same session and after a DOCX round trip, except the untracked empty paragraph a recorded `full_document` replace adds before a leading section or after a trailing one (see `full_document` above), and one empty paragraph left after a DOCX reload by a whole-paragraph recorded write (not `full_document`) over a paragraph holding a range comment. `test_recorded_clause_rewrite_rejects_after_docx_reload_uno` rejects a recorded `<p>` rewrite of one numbered clause and checks text, paragraph style, alignment and list labels both ways. `test_recorded_block_selection_from_paragraph_start_rejects_to_original_style_uno` checks that Reject All restores the host paragraph style. The `record_*` matrix checks Reject All on the live document after its ODT save (`SESSION_REJECT_XFAILS`), after an ODT reload (`REJECT_XFAILS`), and on a never-saved fresh copy (`UNSAVED_REJECT_XFAILS`). CONT-02 rows, Word text boxes (`_REJECT_WORD_SHAPES`), and the content-control struck paragraph (`_REJECT_ODT_STRUCK_PARA` / `_REJECT_ODT_CC_EDIT3`) fail only after an ODT reload. Per-paragraph shift, `_REJECT_XREF_TRUNC`, next-paragraph-numbered and list-join rows fail after an ODT save, live and reloaded, but not unsaved; the `word_content_controls_docx` `record_paragraph` shift row also loses its `_Ref` cross-reference on any Reject All (`_REJECT_XREF`, unsaved included) and fails after reload on the struck paragraph instead (`_REJECT_ODT_STRUCK_PARA`). A restarted start value, a table split, the bidi table, the letter header table, and block-write `_REJECT_XREF` fail on any Reject All, unsaved included (while block-write `_REJECT_XREF` rows fall under the documented `_Ref` bookmark cost in the next bullet); the redlined contract's `record_paragraph` row fails only on live Reject All after an ODT save. A whole-paragraph recorded write over a paragraph holding a legacy form field (text field, checkbox or drop-down) puts the new blocks before the struck text while pending, as with a kept comment: after any ODF export (AutoRecovery included), LibreOffice's Accept All, Reject All and single-change Reject throw `std::out_of_range` (soffice aborts from its own UI) when a tracked insertion starts at the end of a struck form-field paragraph. `test_recorded_whole_paragraph_write_over_form_field_survives_odf_export_uno` checks Reject All, Accept All and rejecting just the new paragraph after an ODT export; the same LibreOffice bug still hits a user who strikes such a paragraph by hand and types after it.
* **Cross-reference targets:** when a recorded HTML write carries a complete `<a id>` / `data-lo-bookmark-end` marker pair for a range bookmark on struck text, the bookmark lands on that marker span regardless of paragraph counts: a later-paragraph bookmark moves wholly onto the marker span, and a first-paragraph bookmark lands on the marker span when it precedes a struck end (Accept All keeps the reference, and Reject All deletes the bookmark and shows "Error: Reference source not found", per Keith 2026-12-06 option a) or joins the struck extent only when the new text follows it (such as an inline write inside one paragraph, keeping Reject All exact). A marker pair that lands inside a table cell or text frame of the new content is ignored, and the no-marker rules below apply. When the write carries no complete marker pair, a range bookmark on the first replaced paragraph survives Accept All (clipped to the outline-matched new paragraph when it precedes a struck end, with the same Reject All deletion), and for block writes a bookmark starting on a later replaced paragraph falls back to the new paragraph at the same position (or onto the only new paragraph), while inline writes, whole-range plain writes, and removed paragraphs of a paired plain write leave a surviving later-paragraph bookmark on struck original or other-author text and block writes whose new paragraph count differs from the old one and is more than one do the same (lost on Accept All, exact on Reject All). A paired plain multi-paragraph write treats a bookmark inside a changed paragraph like a one-paragraph replace (kept on Accept All, widened to the struck text's end on Reject All); in Record/Wait and with user recording under a named profile this also holds inside another author's pending insertion, except Reject All removes the bookmark together with that rejected insertion instead of widening it (when the user profile holds no name or initials, any author's pending insertion takes the whole-range fallback). When a surviving later-paragraph bookmark lay inside the agent's own pending insertion before an inline or whole-range plain write without a marker pair (struck, or left unstruck when the match lies strictly inside that insertion), it joins the new text instead: Accept All keeps the reference, and Reject All removes it with that insertion (leaving an empty bookmark at the restored paragraph's end only when a stacked deletion starts mid-paragraph so the new text lands strictly inside the insertion; rejecting only the follow-up when the new text comes first also deletes the bookmark; another author's pending insertion keeps the struck-text rule for inline and whole-range plain writes). Any later recorded write that removes the pending insertion holding the bookmark puts the bookmark back on its new text, so Accept All still keeps the reference. `test_recorded_block_replace_keeps_cross_reference_target_uno`, `test_recorded_write_moves_later_paragraph_cross_reference_target_uno`, `test_recorded_search_followup_over_own_insertion_keeps_later_bookmark_uno`, and `test_recorded_write_honours_bookmark_markers_uno` check this. See the range-bookmark bullet under [How a change is tracked](#how-a-change-is-tracked).
* **Comments:** recorded replaces (search, anchors, selection, `full_document`, plain or HTML) strike only the text on each side of a comment's anchor character (`record_changes.strike_keeping_comments`), because a recorded deletion containing that character drops the comment's range (`DocumentContentOperationsManager::DeleteAndJoinWithRedlineImpl`, `sw/source/core/doc/DocumentContentOperationsManager.cxx`, tdf#111524) and Accept All then deletes the comment. While pending, the comment keeps its range on the struck text. Reject All restores the comment and its range exactly in the same session, after an ODT reload and after a DOCX reload; Undo restores them in the same session. Accept All keeps the comment as a point where the struck text was: beside the new text for inline and whole-block plain writes, at the end of the last new paragraph for whole-paragraph writes that strike the preceding paragraph break (the new blocks then come before the struck text while pending, including when a range bookmark sits on the first replaced paragraph), in an empty paragraph where the struck paragraph was, when the preceding break cannot be struck or the new content ends with a table (the following paragraph keeps its own style and direct formatting), and in the trailing paragraph after the new text for `full_document`. When a plain recorded write stays surgical (changed words leave the comment's range start and anchor character outside every sub-edit), nothing around the comment is struck and Accept All keeps its range. After a DOCX save, Accept All still deletes a range comment whose anchor was struck because LibreOffice's exporter (`MSWordExportBase::OutputTextNode`, `sw/source/filter/ww8/wrtw8nds.cxx`, `AppendAnnotationMarks` excluding the run end) writes `<w:commentRangeEnd/>`/`<w:commentReference/>` inside the following `<w:del>`. Comments in a table cell of a struck block, and header/footer writes, are not covered. `_RECORD_COMMENT_POINT` rows, `test_recorded_writes_keep_comments_uno`, and `test_recorded_commented_write_keeps_follower_style_uno` check this.
* Everything else on struck paragraphs is best effort: ODF reload cases, direct character properties, frames and text boxes, a new table inserted together with paragraphs of differing styles, and the paragraph directly before a new table (detailed below under [Post-1.0 / deferred items](#post-10--deferred-items)).

Each remaining `XFAILS`, `REJECT_XFAILS`, or `SESSION_REJECT_XFAILS`-only `record_*` row is one counted open failure.

### Limitations

* **Most style and page layout changes are not reviewable.** `style_update`, `style_create`, `style_clone`,
  `style_import`, `section_*`, `page_set_style_properties`, `page_set_columns`, and `page_set_watermark` apply directly and return
  `style_unreviewed: true` when review recording is active (and, except for character and paragraph `apply_style`, when the user has Track Changes > Record on with review Off); the agent is prompted to tell the user which change they cannot accept/reject like a text edit (they don't produce redlines). `page_insert_break` is not in that set. `page_set_header_footer_text` records text writes through `record_write`, and `page_replace_header_footer_text` through `record_preserve_replace` in one review session (both `tracked: true`, `pending_review: true`), and only region enable / `auto_height` is flagged `style_unreviewed`. `section_create` inserts untracked so Reject does not delete the wrapped text, and refuses with `SECTION_IN_TRACKED_CHANGE` when a pending Insert or Delete redline spans past both ends.
* **Paragraph `apply_style` tracking limits:**
  * Cleared character formatting (`clear_direct="style_props"` or `"all"`) is not restored on Reject and sets `style_unreviewed: true`.
  * List levels, and numbers under an outline-numbered heading style, are not restored on Reject and set `style_unreviewed: true`. Unlike `apply_style`, `style_format_text` leaves list items and headings without a `ParagraphFormat` redline (reported `style_unreviewed`): its change is a direct property, so skipping costs only that property's Reject, whereas `apply_style`'s redline is the only Reject for the style change.
  * Empty paragraphs get no `ParagraphFormat` redline (flagged only when no paragraph in the target was recorded).
  * Undo leaves the `ParagraphFormat` redline in place (matching LibreOffice's UI), and it keeps its agent tag, so it stays in the review toolbar until the user resolves it. Direct paragraph formatting set after such an undo is not restored on Reject, because the next change reuses the stale redline. Rejecting the leftover redline on a list paragraph resets its level (LibreOffice's UI loses the number too).
  * Rejecting a `Format` redline over a whole paragraph drops that paragraph's direct formatting (`RejectRedline` → `ResetAttrs`). A whole-paragraph character change recorded *after* a `ParagraphFormat` redline therefore loses the restored margins on Reject All; `apply_style` and `style_format_text` detect this redline order and set `style_unreviewed: true` with a warning (this can over-report paragraphs that had no direct formatting, because revert properties are not readable through UNO). A paragraph with several runs gets one Format redline per run; they count when together they cover the paragraph, because Reject All was seen to drop the runs' own character formatting there too (not in every LibreOffice process).
  * ODT save drops `ParagraphFormat` redlines while DOCX keeps them.
  * Any recorded text change in a paragraph (the user typing, or an agent edit) accepts its `ParagraphFormat` redline, whoever made it (tdf#119019: `DocumentContentOperationsManager::InsertString` and `DeleteAndJoinWithRedlineImpl` call `AcceptRedlineParagraphFormatting`), so Reject All keeps the style change. `apply_content` detects a `ParagraphFormat` redline that its edit made disappear (`EditReviewSession.accepted_paragraph_formats`, which counts redlines per author, date and comment so one of several same-dated paragraph changes is still noticed) and returns `style_unreviewed: true` with a warning; other tools do not check.
  * A second style change on the same paragraph reuses the first redline and its author, so Reject undoes both changes.
  * Reject restores the direct paragraph properties listed in `REVERT_PARA_PROPERTIES` (`paragraph_style_apply.py`). Any other hand-set one (for example `DropCapCharStyleName`, `FillBitmapSizeX/Y`) is dropped by `lcl_RejectRedline`'s `ResetAttrs`; the result sets `style_unreviewed: true` and the warning names it. Import metadata (`ParaInteropGrabBag`, `ParRsid`, foreign XML attributes) is dropped without a warning.
* **Recorded inserts at an empty paragraph:** When recording is on, inserting at a caret in an empty paragraph, at `beginning` when the first paragraph is empty, or at `end` when the last paragraph is empty places the imported content after that empty paragraph (so Reject restores the paragraph's style and direct formatting); content ending in a table keeps one extra empty paragraph after the table. The whole insert is one Ctrl+Z step.
* **One Ctrl+Z per edit in every review mode:** `EditReviewSession.record_mutation` opens one undo
  group per logical change whether or not a review session is active, so footnote, table, form
  control, image and Run Python Script inserts are one step with review Off too. The `apply_content`
  inserts (beginning, end, before/after a match, and a selection insert that renames no heading) are
  just `record_mutation`'s group, so Edit > Undo shows "WriterAgent edit". Writes that group several
  steps (full_document, search replace, a heading-renaming selection insert) show a numbered
  "WriterAgent edit#N". With undo locked,
  `record_mutation` refuses with `UNDO_UNAVAILABLE` before the edit runs. When the edit raises,
  that group is undone while it is still the newest step; a helper's own rollback nested inside it could
  not run, because `XUndoManager.undo` refuses while a context is open. A grouped write that raises
  on failure uses `UndoStepOrRollback`, or `run_in_undo_group` when it must also drop the review
  session's records on rollback (the surgical and whole-block replaces in `record_preserve_replace`);
  `commit_or_rollback` is for callers that inspect its `UndoOutcome`. Writes made outside
  `record_mutation` group themselves: the Writer `chart_upsert` insert, including the bounded wait for
  the chart model (Writer can add a "Change style" step for the object while it starts, and a keystroke
  typed during that wait joins the step too), `index_update_all`, and the formula insert (`insert_writer_math_formula`, also
  used by the LaTeX dialog). `comment_add` and `shape_upsert` create still take two steps.
* **Page-style writes clear the undo history:** every page-style property write empties the document's
  undo stack (`SwXPageStyle::SetPropertyValues_Impl`, `unostyle.cxx`, i64460). `image_insert` into a
  header or footer turns the region and its auto height on only when they are off, and its result
  carries a `warning` when it had to; `page_set_header_footer_text` writes `HeaderIsOn` / `FooterIsOn`
  only when the region is off, and auto height only when it differs.
* **List level and number state cannot be undone:** `style_format_text` with `NumberingLevel` or
  `NumberingIsNumber` warns in every mode that Ctrl+Z will not restore it, because
  `SwUnoCursorHelper::SetCursorPropertyValue` (`unoobj.cxx`) writes both straight to the text node
  without an undo action.
* **Identical `full_document` replace under the user's own recording:** with review Off and the user
  recording, a `full_document` replace whose text equals the old text leaves a zero-length Insert
  redline that one Undo does not remove. `SwRedlineTable::Insert` runs move detection on every new
  redline while undo is on, and `SwRedlineTable::isMovedImpl` (`docredln.cxx`) pairs a same-author
  Insert and Delete with the same trimmed text as a tracked move. A throwaway probe (not kept in the repo) shows the imported Insert
  and the struck Delete both reporting `RedlineMovedID` 2, while the empty paragraph opened for the
  import keeps its own zero-length Insert with `RedlineMovedID` 0; after one Undo the text is back
  and only that zero-length Insert remains. Record mode is not affected, because the deletion has
  its own author.
* **Undo of a recorded replace:** While recording, Undo (not Reject) of a `full_document` or whole-paragraph replace loses direct character formatting when whole-paragraph direct formatting is combined with a character style at the paragraph start, because `SwUndoSplitNode::UndoImpl` restores only text hints; the alternatives tried lose other formatting on Undo (a first-word-bold paragraph comes back all bold). Reject restores it.
* **Formatting across a foreign pending insertion** (or across both the user's and the agent's) still
  lets LibreOffice turn one of them into a Format redline; rejecting then keeps that text.
  `style_format_text` and character `apply_style` check for this before the write
  (`format_overlaps_foreign_insertion`) and return `style_unreviewed: true` with a warning.
* **Changing the target of an existing hyperlink** while recording leaves a Format redline whose
  Reject removes the link (`lcl_SetRedline` does not save `RES_TXTATR_INETFMT`), so
  `style_format_text` lists the `HyperLink*` names as not recorded and sets `style_unreviewed: true`.
  Adding a link to plain text is recorded normally.
* **Whole-block plain replaces over differently formatted runs do not claim "(formatting preserved)".** When the
  surgical split does not run (a sub-edit touches another author's pending change—other than a
  recorded sub-edit overlapping a pending insertion—or struck text, a
  recorded sub-edit crosses a field, comment, frame or footnote/endnote, the paragraph holds an
  untracked non-bookmark object, or the change exceeds `doc.agent_edit_diff_threshold`), a
  recorded fallback gives the new text one run's formatting and the result message says what is gone
  after Accept, while an untracked fallback over differently formatted runs keeps run boundaries at
  their old positions and drops the "(formatting preserved)" claim (`_moves_run_formatting`; an
  object between runs no longer counts as a formatting change).
* **Grammar language detection** (`doc.grammar_proofreader_detect_language`) writes `CharLocale`
  with recording suspended, so it never adds a Format redline or changes another author's insertion.
* **Extend selection** streams the continuation at a cursor after the selection and never writes the selection; at the end it removes the untracked continuation and inserts it once as a recorded insertion.
* **`ShowChanges` is forced on** during review and is not restored afterward; the user must toggle
  display back manually if they had it off. Do not treat that as a missing restore bug in the wait loop.
* **A linked `image_insert` with review Off and no recording lands at the paragraph end**, while the
  recorded insert lands at the caret, so Accept of the recorded insert differs from the untracked one.
  Only `.uno:InsertGraphic` can link a picture; outside recording it anchors to the character at the
  caret (the user's default anchor; `SwWrtShell::InsertGraphic` forces as-character only while
  recording, `wrtsh1.cxx`), and the later switch to as-character re-anchors from the layout position
  (`SwXFrame::setPropertyValue` → `sw_ChkAndSetNewAnchor`, `unoframe.cxx`, `fefly1.cxx`), which
  `attach()` beforehand does not change. Deferred: keep the character anchor for linked pictures, or
  insert them embedded at the cursor.
* **Closing the document during wait** returns ``complete=False``, ``timed_out=False``, every
  change ``pending`` with ``final_text=""`` (not a full-timeout spin). A change that never gets an
  anchor is **not** registered as a reviewable agent edit.
* **Closing during a streamed Edit/Extend selection** drops queued chunks, and ``finish()`` raises
  ``DocumentDisposedError``.
* **Toolbar fast-travel** skips changes whose bounds cannot be read (`_change_bounds` fails); the
  pending counter may still include them. Stops with unreadable bounds are omitted from Next/Previous;
  a change with bounds in another text object is visited in redline-table order.
* **Second window, same document:** toolbar visibility is per-window; a rare stale toolbar can appear
  in a secondary window (documented in `review_view_attachment.refresh_review_toolbar`).
* **`frame_insert target="search"` whole-body match (anchor 0 or 4):** when a recorded match spans
  an entire text (body, cell, or frame), Accept also removes the frame (`undobj.cxx`:
  `IsSelectFrameAnchoredAtPara` / `IsDestroyFrameAnchoredAtChar`).
* **Undo then Redo of a review-session edit (or while recording with review Off):** Redo brings the redline back untagged and splits an
  `Unknown Author` Insert piece (`RedlineComment` is not an undoable action). A wait still reports
  the change `pending` (see the outcome table), but inline review and the toolbar no longer see it
  as an agent change.
* **`document_undo` and the caret:** LibreOffice moves the cursor to the undone change. `document_undo` and `document_redo` put the Writer caret back with `KeepViewSelection`. On Calc they refuse with `USER_IS_TYPING` while a cell entry is open, including a formula entry while the user points into another frozen pane, then restore the prior sheet, selection, and cursor with `PreserveCalcView`. A cell or range is restored by saved address so an undo that shifts rows or columns does not move the user's selection.
* **`document_undo` and the user's edits:** the registry remembers, per document, the undo titles after the agent's last mutating tool and how many steps at the top are the agent's (`plugin/doc/agent_undo.py`, separate from the `/undo` record). For async tools only the edit step on the UI thread is recorded. `document_undo` goes on only when the current titles equal that list, and undoes at most those own steps. When the list differs, it refuses with `UNDO_USER_EDIT` and changes nothing. `include_user_edits` skips that check. When `compute_undo_steps` cannot measure a stack change, nothing is remembered and the next undo refuses. After a `document_redo` that redid at least one step, the record is dropped.
* **`document_undo` and the user's review:** the tool refuses with `UNDO_USER_REVIEW` when the next
  undo step is an Accept or Reject of a tracked change, because undoing a Reject would put the
  agent's change back as pending. `tracking_manage` dispatches the same native command, so the
  refusal also covers a resolve the agent made through it. It matches WriterAgent's own `Resolve agent changes` step and LibreOffice's
  English `Accept change: ` / `Reject change: ` titles (`STR_ACCEPT_REDLINE`, `STR_REJECT_REDLINE`,
  `sw/inc/strings.hrc`); in another UI language a native Accept or Reject is not recognised.
* **HTML replace of the first words of the agent's own pending inserted paragraph:** content
  with markup (for example `<b>…</b>`) is imported after the old words are deleted, so it lands on
  the insertion's start edge and stays a separate Insert. The rest of the earlier insertion then
  starts mid-paragraph and ends with the paragraph break, and Reject All leaves the next original
  paragraph in the inserted paragraph's style (`sw_GetJoinFlags`, `sw/source/core/doc/docedt.cxx`,
  joins backwards only from offset 0). Rejecting the new change first brings the old words back
  and leaves one insertion, after which Reject All is right. Removing the old words outright
  instead gives the same Reject All result and also loses them when only the new change is
  rejected, so they are struck. A plain-text replace of the same words joins the insertion and is
  not affected. A UNO test pins this entry.
* **Unrecorded `clone_heading_block`:** with nothing recording, the clone is the accept-all view of
  the block, as LibreOffice's own copy and paste is (`SwFEShell::Copy` in `sw/source/core/frmedt/fecopy.cxx`
  sets `RedlineFlags::DeleteRedlines` on the clipboard document, and `lcl_DeleteRedlines` in
  `DocumentContentOperationsManager.cxx` then removes only struck text): pending insertions become ordinary text in
  the copy and stay when those insertions are later rejected, and struck text is missing from it when
  those deletions are rejected.
* **Undo then Redo of rejecting a stacked Delete:** rejecting a Delete that sits on an Insert
  (for example the user's deletion inside the agent's pending insertion), then Undo and Redo,
  drops the Insert redline as well. The text becomes ordinary text and survives Reject All. This is
  stock LibreOffice (`SwUndoRejectRedline::RedoRedlineImpl`, `sw/source/core/undo/unredln.cxx`,
  runs `RejectRedline` again with a different result) and cannot be fixed in WriterAgent. Resolving
  the whole agent change at once (`_resolve_overlapping_agent_changes`) is not affected.
* **Comments:** the comment tools are not recorded in Record/Wait. When the user records changes,
  `comment_delete` is recorded, but Reject brings the comment back without the text range it
  spanned (LibreOffice records only the deletion of the comment's field character,
  `SwTextField::DeleteTextField` in `sw/source/core/txtnode/atrfld.cxx`); the result carries a
  warning. A comment added on text that is a pending tracked insertion stays behind as a point
  comment when that insertion is rejected; `comment_add` warns.
* **Recorded selection replace across a table:** rejecting a recorded selection replace that starts
  mid-paragraph and crosses a table gives the paragraph right after the table the style of the
  paragraph before the table. LibreOffice does the same for the user's own deletion
  (`SwRedlineExtraData_FormatColl::Reject`).
* **Insertion that ends a paragraph just before an own pending insertion:** With Track Changes on
  and review Off, an insertion that ends a paragraph (an appended phrase, or a last word replaced),
  recorded right before the recording author's own pending insertion at the next paragraph's start,
  still makes Reject All join the two paragraphs. ``DocumentRedlineManager::PreAppendInsertRedline``
  (``sw/source/core/doc/DocumentRedlineManager.cxx``) merges that new insertion across the untracked
  break when ``IsPrevPos`` holds. A pure append has nowhere else to go, so no deletion-shape change
  can keep the break. A recorded pure insertion at the start of a paragraph that holds a field,
  comment, frame, note, fieldmark or bookmark (including a zero-width comment or empty field at
  either edge), made while the previous paragraph ends in the recording author's own uncommented
  pending insertion, stays surgical, so Reject All joins the two
  paragraphs (``PreAppendInsertRedline``). A recorded whole-paragraph write whose content ends in a
  table, made after such an insertion, still uses ``"following"``/``"text"`` and joins the same way.

## Ways to improve

Follow-ups and polish, roughly by priority.

### Wait and recording coverage

If "Wait for Edit Review" should mean the agent pauses until the user resolves **every** agent
edit, not just sidebar/MCP `apply_content`:

* Wire `EditReviewSession.wait_for_review()` (or equivalent) into extend/edit selection, vision
  insert, `python_runner` Writer insert, and the units / text-analytics / symbolic-math Writer
  inserts — today those paths record but return immediately.
* Decide whether other mutation tools (comments, images, page ops, clone heading, …) should go
  through `record_mutation` or stay direct with explicit flags like styles. Single-mutation
  tools go through `record_write` (`insert_at_target` for targeted inserts, `run_in_review_session`
  for multi-change sessions, which also returns `(value, recording)`).

If the product intent stays scoped to `apply_content`, keep settings and docs aligned
with that (as in **Current scope** above).

### Streamed selection polish

`WriterStreamedRewriteSession` / `WriterStreamedAppendSession` ([`streamed_edit.py`](../../plugin/writer/streamed_edit.py))
collapse to one redline but do not use `deletion_author()` on the delete half of a rewrite. Match
the `record_changes.py` split-author helper (`deletion_author_or_noop`) so by-author coloring distinguishes insertions and deletions.

### Inline review polish

* **Post-dispatch verification failure:** exact-bounds resolve may return failure after the
  document has already changed; consider user messaging or undo recovery.
* **Toolbar navigation:** include changes with unreadable bounds (paragraph-level fallback).
* **Click popup:** the popup opens only for a plain click that leaves a collapsed caret (drags,
  Shift-click and word-select do not open it), and the click never changes the selection, so
  dismissing it cannot leave the agent change selected.

### Review session behavior

* Restore the user's prior **`ShowChanges`** after `EditReviewSession` / streamed session cleanup, or document permanently forcing markup visible as intentional.

### Tests

* Add an end-to-end UNO test: `apply_content` on a **background thread** with
  mode **wait**, user accepts/rejects, tool returns a `review` payload with outcomes.
* Cover `edit_review_timeout: 0` with mode **wait** (immediate return with pending changes).

### Release hygiene

* Run **`make extract-strings`** for new `_()` strings in the review toolbar and context menu
  ([`locales/writeragent.pot`](../../locales/writeragent.pot)).

## Post-1.0 / deferred items

### From Track Changes correctness audit

* `TABLES-16` (LO): `tracking_manage` accept/reject `index=N` on one cell of another author's tracked row deletion resolves that cell only.
* `TABLES-18`: A refused `apply_content` that would put a table into a cell leaves the view cursor in that cell.
* `SESSION-12`: Text typed by the user right against an accepted insertion is not reflected in the Wait outcome.

### Track Changes: stacked, unusual shapes, and `record_*` matrix failures

* **DOCX/DOC/RTF reload:** First in line if the office starts using Record mode; the bulk-refusal wording waits on re-tagging on load [2914].
* **Untagged redlines and stacked edits:**
  * Format and `ParagraphFormat` redlines from the style tools stay untagged, so the review UI does not list them [2894]. Only `apply_content` detects an accepted `ParagraphFormat` redline [2972].
  * A table-only insert is untagged, and an untagged table-row redline makes inline resolves refuse [2895].
  * Deletions stacked on another author's insertion stay untagged by design and hold a Wait `pending` until resolved in Manage [2896, 2991]. The review-mode stacked agent Delete stays untagged (`review_scan._stacked_on_someone_else`), so a bulk agent Reject leaves it struck [4461]. Rejecting only a counterparty's visible piece leaves the agent's stacked Delete pending (LibreOffice `PushData` stacking) [4496].
  * `tracking_manage` on a user's Delete stacked on an agent Insert resolves the agent layer too [2898].
  * Tables: a column delete over another author's inserted row strikes its anchor cell [2956]; a one-column struck table can be resolved row by row [2957]; `get_content` shows a struck row as an empty row and exports the U+200D row anchor [2959, 2900].
  * An HTML replace at the start of the agent's own pending insertion still strikes [3010]. A failed second-half tag leaves a half-tagged edit [2950]. Map a sub-edit that starts exactly at the agent's own struck text to after it; today it falls back to the whole block [3227].
  * Leftovers after Accept: the text-only deletion shape keeps the paragraph's number [2912]; a header or footer rewrite leaves an empty paragraph [2928, STYLES-09]; a recorded HTML block replace ending at the document end leaves an extra empty paragraph [4050] (same family as [2795]); the trailing empty paragraph left in a cell after Accept of a whole-paragraph block write [4437].
* **`record_*` matrix open failures (ODT/DOCX/unsaved):**
  * `_REJECT_ODT_STRUCK_PARA`: ODT reload adds an empty struck paragraph on documents with content controls or fieldmarks (`SwRangeRedline::MoveToSection` / `MoveFromSection` in `docredln.cxx`, `XMLRedlineExport::ExportChangedRegion` `MergeLastPara`).
  * `_REJECT_WORD_SHAPES`: text-box copies lose their shape link on Reject after ODT reload.
  * `_REJECT_TABLE_SPLIT`: a cleanup edit inside a new table cell splits the Insert redline per section (`DocumentRedlineManager::DeleteRedline` on `SwComparePosition::Inside`, then `SwRedlineTable::InsertWithValidRanges` / `sw::GetAllValidRanges` because `SwRangeRedline::HasValidRange` fails across section nodes) and Reject All leaves the paragraph before the table (`lcl_RejectRedline` `DeleteAndJoin`, `sw_GetJoinFlags` joins nothing).
  * `word_bidi_docx` span: the same per-paragraph split (split site in `SwReader::Read` not yet traced; `writer.md:19` [4195]) keeps a new table after Reject when inserted paragraphs differ in style (`lcl_setRowNotTracked` never runs, so `lcl_DeleteTrackedTableRow` empties the cells).
  * `word_sections_docx` span: Reject joins move `PageDescName` (`sw_JoinText` in `docedt.cxx` copies `RES_PAGEDESC` onto the kept node; `SwTextNode::MakeNewTextNode` strips it from a split tail).
  * `word_content_controls_docx` recorded edit3: the write is no longer refused inside the control; Reject All leaves an empty paragraph before the block content-control paragraph.
  * `letter_docx` header: a new table with a picture cell stays (`lcl_DeleteTrackedTableRow` needs `SwTableLine::IsEmpty`, and `SwTableBox::IsEmpty` is a single text node of length 0).
  * Counted open Accept All failures on a recorded block write: frames are renamed or dropped. The `fields_date_page_user` recorded rows now all pass.
  * Recorded Accept/Reject comparison also checks paragraph style and list label. Counted new failures: per-paragraph Reject shift (29), a restarted list's start value (4), the paragraph after a list gaining a number (10), CONT-02 rows that fail only after an ODT save (16), table cells restyled as Table Contents on Accept (11), and other list and heading rows (15: 9 Accept, 6 Reject). `list_in_cell_frame_footnote` is not among them: a recorded span write over its footnote is refused, and a recorded paragraph write rejects back to the original style and list label.
  * A recorded selection replace now deletes through a forward cursor (Point at the end), so unsaved `.uno:RejectAllTrackedChanges` after a cross-table `span` write no longer crashes (`test_recorded_selection_replace_across_table_rejects` in `tests/writer/test_html_insert_uno.py`); the direction-dependent null dereference in LibreOffice (`SwRedlineExtraData_FormatColl::Reject`) and the restyle of the paragraph right after a table remain upstream bugs.
  * Pasted frame copies made while recording keep their content but get new names, and the originals are gone after Reject All (`SwDoc::SetFlyName` makes a same-name copy impossible while the struck original exists, so these stay as xfails unless names turn out to matter) [3952]. Accept All renames a pasted frame copy [3536].
  * Probe Accept of just the Insert, and Accept All, on the form-field shape after an ODF export, and drive the Manage Changes dialog itself [4351].

### Review session, guards, and undo

* `record_changes(doc, False)` succeeds under redline protection [2978].
* Hidden markup: two portion walks without the collapsed-marker check [2923].
* Streamed selection: an abort rolls back the user's typing too [2937]; the slash whole-document rewrite refuses any table or tracked change, so watch how often contracts hit it [2938].
* Undo: no `WriterAgent` undo group around `tracking_manage` [2993]. Plain `WriterCompoundUndo.__exit__` only logs a failed leave [3243]; a body that locks the undo manager without unlocking leaks the context with no exception [3244].
* `index_create` while recording moves one character into another author's deletion, so it still refuses [2779].
* Scripting, vision, and units inserts return no `tracked` flag [2751]; vision partial or cancelled results carry no tracked note [3035]. The style tools still toggle recording themselves instead of using `record_write` [2774]. `bookmark_*` and `section_create` report no tracked state; check first whether LibreOffice records them at all [3034].
* `set_host_paragraphs` drops host-paragraph run formatting, and recorded nested-host writes skip `refuse_edit_over_pending_insertion` [3049].
* The header/footer path of `replace_xtext_with_html` returns success on `UNDO_CONTEXT_LEAK` (needs a failed `leaveUndoContext`) [3056].
* Paragraph `apply_style` and `Para*` Format redlines over a paragraph holding a foreign deletion were not probed [3061].
* A leading table holding another author's pending row insertion is not refused under `full_document` [3231].
* Locked-undo refusals on end/beginning inserts, non-heading selection inserts, and insert-next-to-match enter the review session first, so they flip `ShowChanges` in Record/Wait [3221]. Refused Record/Wait edits still turn Show Changes on because the session is entered before `record_mutation` refuses [3279].
* `table_set_cell`'s Format check decides "recorded" before the session opens; it matters only if the session fails to turn recording on [3200].
* Redo still drops the review tag; re-tag if a practical hook exists (`FU-REVIEW-FLAGS-3` rows 2355 / 2180).
* Optional: `set_selection` reporting `contains_tracked_deletion` [2887].
* "Nothing landed" can be untrue: fixed undo titles on a full stack of the same title [2528]; clearing a stack that was already empty [2542]; `_finish_search_miss` ignores it [2525]. `all_matches` counts matches whose text was already identical in `replaced_count` [3309].
* An MCP edit during an Extend/Edit Selection stream joins the stream's undo step [2529].
* Profiles stuck on "WriterAgent" from old crashes get a log warning only [2754]. `office_author` picks the name order from `get_lo_locale(ctx)`, but LibreOffice decides it from the UI language; matters only when the two differ [3310]. `office_author`'s English "Unknown Author" fallback is wrong under a non-English UI with an empty profile, and its initials are stripped while `GetID()` is not [4344]. `review_authors.set_office_author` leaves `_state.last` set outside a session; only tests call it that way [4345].
* "Save a copy" (`document_file_tools.py:227`) stores the live document with an ODF filter, so it has the same damage as the user's own Save while deletions are pending [3083].
* A UNO test for a redline endpoint on a section node, the `TextSection` branch of `_redline_comparable`; first probe how to get one [3269].
* A recorded selection from a paragraph start across paragraphs gives the tail the first paragraph's format on Accept, because Reject correctness wins [3667].
* Recorded edits inside a hyperlink lose the link on the changed words; fixing it in `replace_preserving_format` would let `footnote_edit` and `table_set_cell` stop refusing links [3695].
* Comments edited while recording lose line breaks on docx save; suspending recording for the swap is unproven on redlined documents [3650]. Wrap the `CommentWorkflowSet` create branch in the same transaction [3679]; no test covers the rollback path [3680]; if the reply-thread test fails, the replacement may need to take over `ParaIdParent` [3661]. `full_document` with comments gives the trailing paragraph the first commented paragraph's style after Accept [4288]. The new path moves a range comment's start or end to the end of the last new paragraph; the docs say only "kept as a point" [4310].
* The `FORMATTING_REMAPPED` refusal in `footnote_edit` runs after the write and rolls back, which loses the Redo stack [3712]. Late post-import refusals clear Redo and may evict the oldest Undo step (shared with every post-import rollback in `compound_undo.py`, deferred by design) [3861].
* Selection-path recorded multi-paragraph writes still insert at the struck start; decide whether search and selection should insert in one consistent place [3802].
* Selection writes do not refuse enclosed column or indent sections (PAGE-06) [3846]; the recorded selection case is not covered by #4340's refusal either, and whether Accept All then drops the section is unknown [3850]. Not probed: a from-start range whose first paragraphs are inside a section and whose end paragraph is outside it [3979].
* `FOREIGN_FORMAT_CHANGE_MESSAGE` says "another author's" even when the redline is the office user's own earlier tracked formatting [3777].
* A non-`ToolExecutionError` from the run step of `_outline_undo` (such as a UNO `RuntimeException` during the HTML replace) is still reported as "Outline hyperlink update failed" [3771].
* A clearer error when a pinned selection's table was removed by a mid-turn Reject All [4054].
* The split-author restore in `_replace_recorded` re-inserts with line breaks if the insert fails [4172]. `_paragraph_break_offsets` would meet a table if a recorded plain replace range could span one; confirm the locks refuse it [4241]. Audit other callers that reuse `state.in_delete` as an entry flag [4247].
* `_clear_pending` can reset another live document's dock flag in `release_document`'s "same key, different model" case [4684].
* With recording on, a nested-host cell whose text keeps a footnote number has no agent edit path after #4476; surgical edits scoped to `host_paragraphs` would give it one [4517].
* The recorded echo beside a form field replaces the whole gap instead of inserting word by word (correct under Accept/Reject, but coarser) [4557].
* Block writes that end with a table, right after an own pending insertion, still use the `"following"`/`"text"` shape and join on Reject All [4422].

### Recorded word-level edits, bookmarks, and formatting diagnostics

* More recorded edits that could stay word-level: appending after a field that ends the found range ("…Section 3.2" to "…Section 3.2."), needing a zero-length edge segment and a probe beside an at-character frame [4337]; text changed on both sides of a field ("(3.2)" to "[3.2]") [4338]; frame and comment-range-start edits (probe first) [4395].
* A search-scoped replace that starts at a frame anchor may join two same-author deletions across the anchor; probe through the search tool flow [4311]. A foreign author's deletion beside a comment anchor sends the edit whole-block; an author test would keep it surgical [4312].
* A recorded sub-edit whose old text spans a redline boundary between runs with the same formatting reports `FORMATTING_FLATTENED`, because `_text_runs` counts portions [4495]. `FORMATTING_FLATTENED` also over-reports for a recorded multi-paragraph empty replacement [4390], and a single-format paragraph split by a mid-word at-character frame [4396].
* `remapped` is still over-reported: decide it per planned op, not per segment [4497]; apply the look rule to multi-paragraph untracked writes [4498]; runs that differ only by RSID but are split by a redline mark [4499].
* Bookmarks in recorded replaces:
  * Point bookmarks at the start of a recorded replace are not carried [3702]; `attach_bookmark` could copy `BookmarkHidden` and `BookmarkCondition` [3703].
  * A range-bookmark end with a point mark next to it and alphanumeric continuation: the replace path would need to insert in place without deleting `i1 - 1` [3791].
  * Partly overlapping bookmarks still widen on in-session Reject All (inserting before the struck text was deferred) [3833].
  * `replace_xtext_with_html` prepares bookmarks before `_clear_region`, so a struck bookmark name whose original that clear removes is still stripped on header and footer rewrites [3832].
  * A recorded selection write widens a bookmark that covers exactly the first replaced paragraph by one paragraph break on Reject All; Reject could clamp it [3963] (same optional clamp for recorded from-start partial writes [4093]).
  * A bookmark that starts on old paragraph `i > 0` and spans several old paragraphs is shrunk to new paragraph `i` only [3975].
  * A bookmark over several whole replaced paragraphs is clipped to one outline-matched paragraph [4108]. An as-character image or empty field as the only live content before the end still clips [4133]. Struck point bookmarks: a lone `<a id>` is stripped [4139]. The "previous" shape and single-paragraph inline writes start the bookmark at the struck text, so a marker later in the new text widens it on Accept [4140]. A UNO case for `replace_full_document` with a marker pair [4141]. Re-attach when a follow-up's new paragraph count differs from the replaced count [4161].
  * A match starting inside the agent's pending paragraph leaves an empty bookmark on Reject All [4216].
  * A bookmark inside a changed paragraph widens on Reject All [4295]; which paragraph keeps a later-paragraph bookmark depends on the `difflib` best match [4308].
  * Whole-block recorded writes widen a partial range bookmark on Reject (probe T7: `_Ref1` became "The Seller shall deliver the Goods to" instead of "the Goods to") [4366].
  * Bookmark-edge case `DN14-A5` leaves whole-block: a deletion whose two edges belong to different marks [4489].

### Struck-text reads and search across deletions

* Empty cells of a struck row stay unmarked (`FU-STRUCK-READS-2` row 2332; 2345 is the same case).
* A deletion that ends on an `AT_PARAGRAPH` image is marked only in full reads (`FU-STRUCK-READS-2`).
* `table_visible_text` still treats a Delete-Table'd table as blank cells (`FU-STRUCK-READS-2`). `table_is_struck` ignores a live untracked image in an already struck table (`FU-STRUCK-READS-2`).
* TOC entry previews and `apply_content`'s `original_preview` are still raw `getString()` (`FU-READS-STRUCK-5` [2580, 2794]). `text_of` returns raw text for a range spanning a table whose only deletion is in a cell [2800].
* Search `context` omits MetadataField text (`FU-READS-STRUCK-5`). Ctrl+A with a leading table still reads only the table (`FU-READS-STRUCK-5`). Astral text before a range that starts inside an Input or MetadataField is the leftover limit of the last fix (`FU-READS-STRUCK-5`).
* Search: a partly struck native hit takes an `occurrence` index without containing the needle [2592]; a phrase across a struck paragraph break, a user regex across a deletion, and soft hyphens are stated limits [2581]; header replace misses a phrase across a deletion [2952]; `insert_at_target` searches can still land inside an index [2953].
* Snapshot and `get_content` show a struck multi-paragraph block differently [2690]; whether a paragraph struck without its break reads as a live blank [2691].
* Skip the portion walk in `_visible_blocks` for documents with no Delete redlines, after a UNO equivalence test [3133]; `_deletion_shape` can run two prefix scans [3138].
* If the ADDRESSING-12 visible-paragraph fallback (`st-rt-xfail-address`) is revived, its source should join through `_merge_in_search_order` with dedup, not run as a last fallback [3644].
* Drop a merged hit that starts before the previous hit ends, to match LibreOffice's resume-from-`getEnd()` rule [3645]. `_iter_chain_matches` can yield the same chain range twice when the anchor line occurs twice in one soft-break paragraph [3659].
* Filter `MATCH_CROSSES_DELETION` hits before `_skip_overlapping`, if an `all_matches` edit is reported skipping a clean match [3678].
* A block whose read has a space after `<br/>` cannot be used as `old_content` (WHITESPACE-02 family); it fails safely with `OLD_CONTENT_NOT_FOUND` [3739].
* Edge-space context for a plain `old_content` that begins or ends with a space beside a line break [3927].
* Let range reads jump on documents whose deletions are in table cells, by counting cell deletion widths [3917]. Count check-box and drop-down form fields in the one-call length [3918]. `get_document_length` falls back to `read_visible_body`, which scans the redlines a second time [3984].
* `redline_bounds` converts a table start to its anchor but leaves a section start as is; any caller that builds a cursor from a deletion start is exposed [3932].
* Search and needles: a `<br/>` at a paragraph edge inside a multi-block needle still misses (needs a rule for edge breaks) [4048]; a paragraph-anchored frame's text is in a list item's read block and so in the needle [4100]; a trailing space before an as-character image is doubled on a block write from the read block [4101]; range reads of paragraphs with notes append the note bodies (four rows stay `_OLD_NOT_FOUND`) [4206]; a needle covering part of a paragraph across a field, cross-reference or content control still misses (needs object-edge checks) [4207]; the whole-paragraph fallback walks top-level body paragraphs only and `find_text_ranges` does not match across fields [4211]; a plain needle that copies a frame's text cannot have it stripped [4212]; the fallback ignores entity-decoded and NFC/NFD variants [4235]; with `all_matches`/`occurrence`, an identical paragraph that only the fallback would find is not counted [4236]; recorded anchors over a fieldmark, then Reject All, leave `…end.and` [4210]; find a needle that runs across a deletion in visible-text search (`FU-READS-STRUCK-5` row 2386).
* From `FOLLOWUPS-PROPOSAL-1124f.md`:
  * Tracked `table_delete` on a protected cell fails with a generic error while untracked deletes through protection; use one rule and refuse in both paths (`FU-WRITER-SMALL-1124F` row 2323).
  * `FU-REVIEW-FLAGS-3` (rows 2357, 2358, 2371): gate `images.py` and `styles.py` so they do not annotate on mode alone, let `pending` drive the flag when the mode is switched off mid-call, and share the `tracked` / `pending_review` helper.
  * `FU-RECORD-STYLE-7` (row 2424): replace #3942's undo-title special case with the exact landed/empty rule from the undo stack (`after == inside` vs `after == inside[1:]`), and drive `nothing_landed` from that.
  * `FU-CONTENT-CONTROL-3` (rows 2487–2493, 2520, 2521, 2327): other deletions covering a leading hidden conditional section (including a select-all replace) can still abort LibreOffice (reproduced with pure UNO); search offsets drop Input-field hits; region scans and several portion walkers still see only top-level fields.
* Bookmark-edge tests: share one edge-case table between the bookmark-edge test and its DOCX-reload sibling [4483]; a Writer-origin `__RefHeading___Toc*` bookmark saved to DOCX is not covered [4484]; a paired-paragraph edit with mid-paragraph edges at both ends [4493].

### Upstream LibreOffice faults (not yet filed)

* `getSwRedlines` on a closed document, `SwHistoryBookmark::SetInDoc` null mark, and `setString` on a disposed range [2891].
* The ODF store mutating struck paragraphs (F1) and `MoveFromSection` [2911, 2756]. `SwRangeRedline::MoveFromSection` restyles a paragraph struck with its mark and renames bookmarks in struck text on any ODF save [3082]. A saved `.odt` rejects struck list items into a separate list (`SwRangeRedline::MoveFromSection`) [3715].
* Redo of a rejected stacked Delete [2973].
* `~SwXRedline` and `SwXRedlineEnumeration` without the SolarMutex [2641, 2873].
* ODF save hide and show of Delete redlines (`SwRangeRedline::MoveFromSection` with `ALLFLYS`) moves the previous paragraph's paragraph-anchored objects onto a struck paragraph (`[4039]`, repro `/tmp/DN8-FRAMES-ACCEPT-scratch/test_prevshape2_uno.py`; `[4373]`, probe output under "Root cause R3" in `wa-reviews/fable-structural/apps/chain-work/DN8-FRAMES-ACCEPT.plan.out.md`).
* `DocumentRedlineManager::PreAppendInsertRedline` (`IsPrevPos`) merges an own Insert at offset 0 (or after a paragraph ending in an own insertion) across an untracked break, so Reject All joins the two paragraphs (`[4038]`, repro A1 in `/tmp/DN8-FRAMES-SHAPE-scratch/test_merge_uno.py`; `[4424]`, #4461 works around the "after" direction).
* The 15 CONT-02 matrix rows (ODF export hide and show of Delete redlines) belong to the upstream report planned as D8 in `TRACK-CHANGES-CORRECTNESS.md` [3961]. ODT store Hide/Show: Record on, delete one whole paragraph with its mark, `storeToURL` ODT, Reject All, and the paragraph takes the next paragraph's style (`[4144]`, repro `~/Desktop/Python/wa-reviews/probe-repros/DN10-PROBE-REJECT-NOSAVE-scratch/test_pure2_hide_show_uno.py` [4182]).
* DOCX export writes a `bookmarkEnd` that sits at offset 0 of a paragraph into that paragraph, so Word's REF field includes a paragraph mark (`487-dn8-probe.md` §5, DO-NOW A6; `[4090]`, `_REJECT_XREF` rows should XPASS once fixed [4163]).
* DOCX export writes `w:moveFrom`/`w:moveTo` on paragraph marks outside a move range (`DocxAttributeOutput::StartRedline`/`EndRedline`; tdf#165059 left it open), and import drops such marks (`DomainMapper::sprmWithProps`, `CheckParaMarkerRedline`); repro `/tmp/DN9-PROBE-DOCX-EMPTY-PARAS-scratch/test_move_minimal_uno.py` [4083]. After a recorded per-paragraph write, DOCX store, reload and Reject All add empty paragraphs on 16 of 30 fixtures [4183].
* `SwDoc::TextToTable` (`ndtbl.cxx`) `SplitRedline` drops the tracked paragraph mark before an imported table, DOCX only [4084].
* Unsaved Reject All crash after a backward recorded selection delete, plus the restyle of the paragraph after the table (#4412 works around it) [4194].
* DOCX export writes a range comment's `commentRangeEnd`/`commentReference` inside the following `w:del` (`MSWordExportBase::OutputTextNode`), so Accept All after a reload deletes the comment [4199]; root-cause the extra empty paragraph after a DOCX reload and Reject All of a block write over a range comment [4244].
* Writer aborts on Reject All after any ODF export (ODT save or AutoRecovery backup) when a tracked deletion of a paragraph holding a legacy text form field is followed by a tracked insertion at its end (draft report in `wa-reviews/fable-structural/apps/chain-work/DN11-PROBE-CC-REJECT.plan.out.md`, probes in `wa-reviews/probe-repros/DN11-PROBE-CC-REJECT-scratch/`) [4269]; also happens through `RejectRedline(nPos)` [4350].
* A recorded edit right after a content control loses the struck word on Reject All after an ODT reload; reproduce with plain UNO calls first [4383].
* Use-after-free: `SwRangeRedline::Hide` → `DelCopyOfSection` deletes fly formats with undo off that `SwUndoInsLayFormat` still references (insert frame, record tracked deletion of anchor paragraph, save as ODT, undo twice; `chain-work/DN14-A1.plan.out.md`, DO-NOW-1212 D1) [4485].
