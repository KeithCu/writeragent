# Post-1.0: Writer

Deferred Writer items from the Nov 24 (`1124f`) and Nov 28–30 triage rounds. For the full Track Changes probe run and open-status table, see [TRACK-CHANGES-CORRECTNESS.md](TRACK-CHANGES-CORRECTNESS.md).

## Track Changes: stacked and unusual shapes

- After a DOCX, DOC, or RTF reload, agent changes are guarded by author but missing from the review toolbar, popup, and Reject All; re-tag on load [2893]. First in line if the office starts using Record mode. The bulk-refusal wording waits on it [2914].
- Format and `ParagraphFormat` redlines from the style tools stay untagged, so the review UI does not list them [2894]. Only `apply_content` detects an accepted `ParagraphFormat` redline [2972].
- A table-only insert is untagged, and an untagged table-row redline makes inline resolves refuse [2895].
- Deletions stacked on another author's insertion stay untagged by design and hold a Wait `pending` until resolved in Manage [2896, 2991].
- `tracking_manage` on a user's Delete stacked on an agent Insert resolves the agent layer too [2898].
- Tables: a column delete over another author's inserted row strikes its anchor cell [2956]; a one-column struck table can be resolved row by row [2957]; `get_content` shows a struck row as an empty row and exports the U+200D row anchor [2959, 2900].
- An HTML replace at the start of the agent's own pending insertion still strikes [3010]. A failed second-half tag leaves a half-tagged edit [2950].
- Leftovers after Accept: the text-only deletion shape keeps the paragraph's number [2912]; a header or footer rewrite leaves an empty paragraph [2928, STYLES-09]; a non-empty `full_document` replace leaves one trailing empty paragraph [2795]; an identical `full_document` replace under user recording leaves a zero-length Insert [3012].
- Outside the recorded block-replace promise: the ODT store hides and re-shows every redline on the live document (`SwXMLWriter::Write_` in `wrtxml.cxx`, `DocumentRedlineManager::SetRedlineFlags` -> `SwRangeRedline::Hide` / `Show`). After it, Reject All truncates cross-references on span writes (`_REJECT_XREF_TRUNC` rows) and shifts per-paragraph style and list state, both live and after reload (a DOCX store does not do this); ODT reload also drops direct character properties on struck paragraphs and frames and Word text boxes (`_REJECT_WORD_SHAPES`, FRAMES-08 rows; objects anchored on the paragraph before a whole-paragraph write are kept since DN8). (Block-write `_REJECT_XREF` rows show "Error: Reference source not found" on any Reject All because the clipped `_Ref` bookmark sits inside the insertion and `isDeleteMark` deletes it; see the cross-reference bullet in `docs/writer/reviewable-agent-edits.md`.) The matrix's never-saved outcome passes those `_REJECT_XREF_TRUNC` and per-paragraph style/list shift rows, except `word_content_controls_docx` `record_paragraph`, which also loses its `_Ref` cross-reference on any Reject All (`_REJECT_XREF`); the shift is a LibreOffice ODT-store redline Hide/Show issue (reproduced with plain UNO calls: Record on, delete one whole paragraph with its mark, store as ODT, Reject All, and the paragraph takes the next paragraph's style). Reject All of a recorded block write over a paragraph with a legacy text form field aborts LibreOffice after any ODF export (AutoRecovery included) due to a LibreOffice issue; so does rejecting just the inserted paragraph from Manage Changes or the context menu's Reject Change, which LibreOffice runs by table index. WriterAgent's own review buttons survive Reject All only because PyUNO converts the exception, and `tracking_manage reject` and the inline review buttons reject a selected range, which works.
  - `_REJECT_ODT_STRUCK_PARA`: ODT reload adds an empty struck paragraph on documents with content controls or fieldmarks (`SwRangeRedline::MoveToSection` / `MoveFromSection` in `docredln.cxx`, `XMLRedlineExport::ExportChangedRegion` `MergeLastPara`).
  - `_REJECT_WORD_SHAPES`: text-box copies lose their shape link on Reject after ODT reload.
  - `_REJECT_TABLE_SPLIT`: a cleanup edit inside a new table cell splits the Insert redline per section (`DocumentRedlineManager::DeleteRedline` on `SwComparePosition::Inside`, then `SwRedlineTable::InsertWithValidRanges` / `sw::GetAllValidRanges` because `SwRangeRedline::HasValidRange` fails across section nodes) and Reject All leaves the paragraph before the table (`lcl_RejectRedline` `DeleteAndJoin`, `sw_GetJoinFlags` joins nothing).
  - `word_bidi_docx` span: the same per-paragraph split (split site in `SwReader::Read` not yet traced) keeps a new table after Reject when inserted paragraphs differ in style (`lcl_setRowNotTracked` never runs, so `lcl_DeleteTrackedTableRow` empties the cells).
  - `word_sections_docx` span: Reject joins move `PageDescName` (`sw_JoinText` in `docedt.cxx` copies `RES_PAGEDESC` onto the kept node; `SwTextNode::MakeNewTextNode` strips it from a split tail).
  - `word_content_controls_docx` recorded edit3: the write is no longer refused inside the control; Reject All leaves an empty paragraph before the block content-control paragraph.
  - `letter_docx` header: a new table with a picture cell stays (`lcl_DeleteTrackedTableRow` needs `SwTableLine::IsEmpty`, and `SwTableBox::IsEmpty` is a single text node of length 0).
- A recorded selection replace now deletes through a forward cursor (Point at the end), so unsaved `.uno:RejectAllTrackedChanges` after a cross-table `span` write no longer crashes (`test_recorded_selection_replace_across_table_rejects` in `tests/writer/test_html_insert_uno.py`). The direction-dependent null dereference in LibreOffice (`SwRedlineExtraData_FormatColl::Reject`) and the restyle of the paragraph right after a table remain upstream bugs.
- Counted open Accept All failures on a recorded block write: frames are renamed or dropped. The `fields_date_page_user` recorded rows now pass except `record_span` (the inline/partial path).
- Recorded Accept/Reject comparison also checks paragraph style and list label. Counted new failures: per-paragraph Reject shift (29), a restarted list's start value (4), the paragraph after a list gaining a number (10), CONT-02 rows that fail only after an ODT save (16), table cells restyled as Table Contents on Accept (11), and other list and heading rows (15: 9 Accept, 6 Reject). `list_in_cell_frame_footnote` is not among them: a recorded span write over its footnote is refused, and a recorded paragraph write rejects back to the original style and list label.
- Reject on a list item below the top level resets its level; LibreOffice's UI does the same [2539, 2793].
- `record_changes(doc, False)` succeeds under redline protection [2978]. Native Accept/Reject undo titles are recognised in English only [2980].
- Hidden markup: two portion walks without the collapsed-marker check [2923]; `ShowChanges` is forced on and not restored [2933].
- Streamed selection: an abort rolls back the user's typing too [2937]; the slash whole-document rewrite refuses any table or tracked change, so watch how often contracts hit it [2938].
- Grammar language detection adds an undo step and can touch another author's pending text (setting off by default) [2943].
- Undo: `comment_add` and `shape_upsert` create take two steps [2987]; chart, index-update, and formula groups do not roll back on a midway failure [2988]; no `WriterAgent` undo group around `tracking_manage` [2993].
- `index_create` while recording moves one character into another author's deletion, so it still refuses [2779].
- Linked `image_insert` with review Off lands at the paragraph end; the fix is a design choice [2997].
- STYLES-11: tracked and untracked replaces format new text differently in two untraced cases [2927].
- Scripting, vision, and units inserts return no `tracked` flag [2751]. The style tools still toggle recording themselves instead of using `record_write` [2774].
- `bookmark_*` and `section_create` report no tracked state; check first whether LibreOffice records them at all [3034]. Vision partial or cancelled results carry no tracked note [3035].
- `set_host_paragraphs` drops host-paragraph run formatting, and recorded nested-host writes skip `refuse_edit_over_pending_insertion` [3049].
- The header/footer path of `replace_xtext_with_html` returns success on `UNDO_CONTEXT_LEAK` (needs a failed `leaveUndoContext`) [3056].
- Paragraph `apply_style` and `Para*` Format redlines over a paragraph holding a foreign deletion were not probed [3061].
- A leading table holding another author's pending row insertion is not refused under `full_document` [3231].
- Map a sub-edit that starts exactly at the agent's own struck text to after it; today it falls back to the whole block [3227].
- Locked-undo refusals on end/beginning inserts, non-heading selection inserts, and insert-next-to-match enter the review session first, so they flip `ShowChanges` in Record/Wait [3221]. Refused Record/Wait edits still turn Show Changes on because the session is entered before `record_mutation` refuses [3279].
- `table_set_cell`'s Format check decides "recorded" before the session opens; it matters only if the session fails to turn recording on [3200].
- Accept can drop a frame when a recorded whole-text search match is the anchor (type 0 or 4) (`FU-REVIEW-FLAGS-3` rows 2354 / 2168).
- Redo still drops the review tag; re-tag if a practical hook exists (`FU-REVIEW-FLAGS-3` rows 2355 / 2180).
- `math_run_symbolic` records in Record/Wait but still has no pending-review note for the model (`FU-RECORD-STYLE-7`).
- A recorded search-replace of a heading with display math leaves the struck heading in place, so Accept All can leave an empty Heading 1 (`FU-RECORD-EDGES-4`). Needs its own design.
- Inserting display math at the start of a heading can drop a direct page break, or leave an empty heading above the formula (`FU-RECORD-EDGES-4`).
- Optional: `set_selection` reporting `contains_tracked_deletion` [2887].
- ADDRESSING-06 with Track Changes on: recorded `search`, `range`, `paragraph`, `span`, `full` and `edit3` writes over a commented paragraph are not refused. Accept All leaves a range comment as a point comment (`_RECORD_COMMENT_POINT`); after a DOCX save, Accept All still deletes a range comment because LibreOffice's exporter puts `<w:commentRangeEnd/>` inside `<w:del>`. Comments in a table cell of a struck block and in header/footer writes are not covered. With Track Changes off, `search` and `range` refuse with `OBJECT_IN_REPLACE_RANGE`, and the matrix checks the document is unchanged.
- After a DOCX reload, Reject All of a whole-paragraph recorded write (not `full_document`) over a paragraph holding a range comment leaves one extra empty paragraph (the comment itself restores cleanly); root cause is in LibreOffice's DOCX export/import.
- A recorded whole-paragraph write that strikes the paragraph's own break (`"following"`) over a comment restyles the following paragraph with the struck paragraph's style while pending and after Accept All (tdf#119571 `lcl_CopyStyle` in `AppendRedline`).

## Reads

- Empty cells of a struck row stay unmarked (`FU-STRUCK-READS-2` row 2332; 2345 is the same case).
- A deletion that ends on an `AT_PARAGRAPH` image is marked only in full reads (`FU-STRUCK-READS-2`).
- `table_visible_text` still treats a Delete-Table'd table as blank cells (`FU-STRUCK-READS-2`).
- `table_is_struck` ignores a live untracked image in an already struck table (`FU-STRUCK-READS-2`).
- TOC entry previews and `apply_content`'s `original_preview` are still raw `getString()` (`FU-READS-STRUCK-5` [2580, 2794]; `apply_content` dry_run and comment anchors are fixed).
- `text_of` returns raw text for a range spanning a table whose only deletion is in a cell [2800].
- Search `context` omits MetadataField text (`FU-READS-STRUCK-5`).
- Ctrl+A with a leading table still reads only the table (`FU-READS-STRUCK-5`).
- Astral text before a range that starts inside an Input or MetadataField is the leftover limit of the last fix (`FU-READS-STRUCK-5`).
- Search: a partly struck native hit takes an `occurrence` index without containing the needle [2592]; a phrase across a struck paragraph break, a user regex across a deletion, and soft hyphens are stated limits [2581]; header replace misses a phrase across a deletion [2952]; `insert_at_target` searches can still land inside an index [2953].
- The footnote label reaches the model as part of the selection text [2908].
- More than about 380 items of one list style: `get_content` falls back to legacy HTML with no style tokens (warned). Likely on long numbered contracts; the real fix is upstream [2560]. The fallback keeps wholly struck tables as empty shells [2761].
- Body reads carry no numbering attribute for page-count fields [2558]; range reads carry no list structure [2696]; the space after a header logo returns as a no-break space [2729].
- Snapshot and `get_content` show a struck multi-paragraph block differently [2690]; whether a paragraph struck without its break reads as a live blank [2691].
- Header cell reads do not join partly struck paragraphs (`FU-HEADER-TABLES-6`).
- Range and selection reads still hide an `AT_CHARACTER` logo at a deletion's end (`FU-HEADER-TABLES-6`).
- A live blank header paragraph round-trips as `\xa0` (`FU-HEADER-TABLES-6`).
- Text in `draw:custom-shape` / `draw:g` never appears in full reads (`FU-WRITE-MARKUP-3`).
- Header, footer, and range reads skip `simplify_drawings`, so bare shapes or OLE may still leak there (`FU-WRITE-MARKUP-3`).
- Chart series / `embedded_edit` stubs (row 2464) only if they stay a small read-side fix (`FU-WRITE-MARKUP-3`).
- Body and range reads carry `data-*` field attributes [3098, 3196]. Still open: a field in a frame or footnote skips injection for the whole read; range/selection reads drop a DateTime `NumberFormat` (`range_copy.copy_field_into`). Other XSL field titles (`creation-date`, `keywords`, `sender-*`, etc.) round-trip as static text; extend `HEADER_FIELD_SPECS` when a real document needs them [3197].
- A numbering round trip (for example a `data-lo-list` token) so clause labels survive a `full_document` write-back [3233].
- A real leading U+00A0 cannot be told apart from a `text:s` artifact in the XHTML; a read-side marker before the XSLT would be the only lossless fix [3301].
- `StreamingHTMLStripper` emits long data-URI tags as text in streamed chat; it also feeds `content_has_markup` [3076].
- Skip the portion walk in `_visible_blocks` for documents with no Delete redlines, after a UNO equivalence test [3133]. `_deletion_shape` can run two prefix scans [3138].

## Writes

- Paragraph-background properties can lose their values on save, the same way the already-fixed property did (`FU-WRITER-SMALL-1124F` row 2324).
- A heading imported over a different list inherits that list's restart and level (`FU-WRITER-SMALL-1124F` row 2347).
- Images in table cells are cloned without the `removes_anchored` filter (`FU-STRUCK-READS-2`).
- Summary `paragraph_count` nit on the import path (`FU-STRUCK-READS-2` row 2331); `paragraph_count` also counts dropped slots [2682].
- Restore the selection pin after a rolled-back edit (`FU-CARET-INSERT-2`).
- `chart_upsert(position="cursor")` silently goes to the document end when the range is in a cell, frame, or header (`FU-CARET-INSERT-2`).
- Wording nits in `FU-CARET-INSERT-2`: chart "view cursor", footnote "insertion point" (rows 2389, 2390).
- A failed insert inside `record_mutation` can stay partly written (`FU-RECORD-STYLE-7`, after #3942).
- Track-delete the leftover empty paragraph when the next paragraph can support it (`FU-RECORD-STYLE-7`).
- Group the 6–7 undo steps of display math when recording is off (`FU-RECORD-STYLE-7`).
- Header and footer writes still do not turn TeX and MathML into formula objects (`FU-RECORD-EDGES-4`).
- Recorded header writes still leave blank paragraphs on Reject All or Accept All (`FU-HEADER-TABLES-6`).
- Untracked header writes can carry leftover direct formatting (`FU-HEADER-TABLES-6`).
- `page_replace_header_footer_text` does not search content-control text (`FU-HEADER-TABLES-6`).
- A paragraph whose only pre-deletion content is an `AT_CHARACTER` frame is treated as live for style choice (`FU-HEADER-TABLES-6`).
- Search header labels miss matches in a header table cell or frame (`FU-HEADER-TABLES-6`).
- Put an embedded object back on write, or drop its wrapper marker when the object survives, instead of refusing (`FU-WRITE-MARKUP-3`).
- A text-frame or bare-shape wrapper write-back can split the host paragraph and shift following styles (`FU-WRITE-MARKUP-3`).
- Check the header unlinked-inline picture URL if #3988 did not already close it (`FU-WRITE-MARKUP-3`).
- `math_mml_export._xhtml_id` misses OLE names with `-` or non-ASCII (`FU-CONTENT-CONTROL-3`).
- `full_document` can lose a leading plain section or rename sections (`FU-CONTENT-CONTROL-3`).
- Pass error codes through `form_generate`, and keep a useful step on `rich_html` import failures (`FU-CONTENT-CONTROL-3`).
- Unify the leftover `goRight` in `find_tokens` while that file is open (`FU-CONTENT-CONTROL-3`).
- "Nothing landed" can be untrue: fixed undo titles on a full stack of the same title [2528]; clearing a stack that was already empty [2542]; `_finish_search_miss` ignores it [2525].
- `all_matches` counts matches whose text was already identical in `replaced_count` [3309].
- An MCP edit during an Extend/Edit Selection stream joins the stream's undo step [2529].
- A tall cell with text plus a comment or image gets the "copy the text" advice and loses the object [2552]. A frame anchored in a protected cell is not seen by the host walk [2608].
- `apply_style` with `full_document` skips a leading table [2595].
- Import: loose text after a child block takes no style slot [2681].
- Content controls: direct-format capture in `paragraph_style_apply.py` walks top-level portions only [2692]; a link replacement starting inside an Input field [2701]; offsets widened to a whole field [2694, not confirmed].
- A whitespace-only replacement repaints an outline link although the dry-run preview says it will not [2791].
- `footnote_insert` into a frame, header, or footnote gives LibreOffice's raw error [2901].
- Profiles stuck on "WriterAgent" from old crashes get a log warning only [2754].
- `office_author` picks the name order from `get_lo_locale(ctx)`, but LibreOffice decides it from the UI language; matters only when the two differ [3310].
- "Save a copy" (`document_file_tools.py:227`) stores the live document with an ODF filter, so it has the same damage as the user's own Save while deletions are pending [3083].
- The heading-anchor strip is not applied to header/footer writes or the scripting `insert_content_at_position` path [3234].
- A protected section inside a cell or frame that a body selection encloses (documented in `section_lock`) [3149]. A depth cap on `sections_at` [3150].
- `section_lock`'s enclosure wording reads slightly off for `section_create` and the style tools [3238].
- Plain `WriterCompoundUndo.__exit__` only logs a failed leave [3243]. A body that locks the undo manager without unlocking leaks the context with no exception [3244].
- Each header get or set opens a hidden scratch Writer, about 1 s on Windows [3071].
- `get_page_count`'s preview fallback returns 0 on Windows in Print Preview; needs a Windows probe [3169].
- Switch `held_redlines` to the SolarMutex-guarded `getByIndex` after migrating about 106 `createEnumeration` fakes [3186].
- Tidy only: `UndoLock` and Calc's `undo_lock` near-twins [2554]; `_split_paragraphs` could ask `state_at` [2649]; the cold `get_tree` double walk, about 0.2 s on 300 pages [2640].
- A8 [3967]: the Word-heading and frame bottom margin (`ParaBottomMargin: 0 -> 499`) masks the `word_legal_headings_docx` paragraph row. HEADINGS-04 (direct outline level) is fixed and checked by `para_direct_props`. FRAMES-07 (paragraph-anchored frame kept on full write) is fixed and checked by `test_roundtrip_full_keeps_paragraph_anchored_frame_uno`.

## Specialized tools: rich footnote and table-cell edits

- `footnote_edit` now preserves direct character formatting via `record_preserve_replace`, while still refusing notes with fields, links, character styles, or several paragraphs (and untracked whole-note rewrites that would remap mixed formatting); `table_set_cell` is unchanged and still refuses multi-paragraph or `\n`-splitting rich cells. Do proper rich editing for the remaining refused cases instead of refusing: keep paragraphs, fields, links, and merged cells, likely through the same write path `apply_content` uses. Fable writer edge-case review 2026-11-30, R15 (`TABLES-06`, `SPECIALIZED-04` / `NOTES-11`) and decision D10; see `~/Desktop/Python/wa-reviews/writer-edge-cases-2026-11-30/TRIAGE-chief.md`.

## Not confirmed by reading

- An unreproduced `SalAbort` at a tracked column delete in a hidden-loaded HTML document [2535].
- The selection pin collapsing after a rolled-back edit [2583].
- A linked `image_insert` replacing a selected picture [2594].
- A recorded replace wholly inside a pending insertion losing its link [2623].
- A selected as-character object inside a tracked deletion [2700].
- The intermittent soffice exit during the benchmark; #4092's redline-wrapper race is the likely cause [2576, 2718, 3008]. The product's own redline walks still use `nextElement`, which is exposed only over the remote bridge (tests and the eval harness) [2872].

## Measurements and corpus

- Time a Word-origin version of the benchmark fixture [2563]; refresh the "one list style" row [2763]; a longer picture-read run to tell a cache from a leak [2719]; schedule the benchmark nightly [2730]; the `eval-ab` and bench run for the reworded review rules [2770].
- Pin the pending display of a whole-paragraph replace, a Wait outcome for touching matches, and a read under display type 3 [2920, 2917, 2935].
- Confirm the corpus header write-back still passes with the unrecorded-write guard [2932].
- A UNO test for a redline endpoint on a section node, the `TextSection` branch of `_redline_comparable`; first probe how to get one [3269].
