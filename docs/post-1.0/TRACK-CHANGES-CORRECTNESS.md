# Track Changes correctness, end to end

Research run of 2026-11-27 on master `a72e55c54`, LibreOffice 26.8.3.1. Eleven agents each took one
area, wrote throwaway `@native_test` probes and ran them in an isolated LibreOffice
(`uno-probe.sh`). Every finding below has a kept probe file that reproduces it. Nothing in the
repository was changed.

Evidence: `~/Desktop/Python/wa-reviews/track-changes-2026-11-27/` holds one report per area
(`reports/*.md`, with repro, observed output, cause and fix direction per finding, plus a matrix of
what held), every probe and its output (`probes/<area>/`), and the shared brief.

## Status on Nov 28, 2026 (master `9bd6a6b49`)

PRs #4109 to #4124 worked through this report in the suggested order: the three crashes, the
one-line fixes, the refusals, author identity, the whole-paragraph deletion shape, flags and undo
grouping. The sections below are kept as the record of what was found, not as open work.

The findings were not re-probed after the fixes. From reading master and the follow-up notes of
those PRs, these are still open or were documented instead of fixed:

| Finding | What is left | Where it is tracked |
|---|---|---|
| READS-04, F1 (LISTS-04, CONT-02) | A full `get_content` still stores the live document | DO-NOW A5 (resolved/removed) |
| TEXT-06, TEXT-03 | Plain replaces move or drop formatting outside Record/Wait | DO-NOW A3 (resolved/removed) |
| LISTS-02 | Reject All joins two paragraphs (review Off, user recording) | DO-NOW A6 (resolved/removed) |
| STYLES-01 | `full_document` formatting over pending deletions | DO-NOW A2 (resolved/removed) |
| CONT-03, STYLES-04 | Format redline lost on `full_document` and `selection` replaces | DO-NOW A2 (resolved/removed) |
| TABLES-03 | `full_document` over another author's pending leading table | DO-NOW A1 (resolved/removed) |
| TEXT-05 | Comments, as-character images and index marks in a replaced range | DO-NOW, probe first |
| LISTS-07 | Second edit inside the agent's own inserted paragraph | DO-NOW, probe first |
| INV-12 | MCP clients and sub-agents do not get the review rules | DO-NOW decision D2 |
| RESOLVE-03, SESSION-06, CONT-08 | Review UI after a DOCX reload (the guards are fixed) | [writer.md](writer.md) |
| RESOLVE-04, INV-03, STYLES-06, TABLES-06 | Format and table-only redlines untagged in the review UI | [writer.md](writer.md) |
| TABLES-07, TABLES-14 | `get_content` shows a struck row as empty and exports the row anchor | [writer.md](writer.md) |
| TABLES-10, TEXT-08, STYLES-11, STYLES-09, LISTS-10, OBJECTS-09, STREAMED-06, READS-12, READS-14, INV-11, TEXT-02 (HTML at the insertion start), TEXT-07 | Edge cases, decisions and documented limits | [writer.md](writer.md) |
| RESOLVE-02 and the three crash paths | Upstream reports, none filed yet | [upstream-and-collabora.md](upstream-and-collabora.md) |

## What was checked

Each edit path ran in three recording states: review mode Record; review Off while the user's own
Track Changes records; and Record with another author's ("Alice") redlines in or next to the edited
text. The invariants:

| | Invariant |
|---|---|
| R | Reject All after an agent edit returns the document to its pre-edit state (text, styles, list state, tables, objects, other authors' redlines). |
| A | Accept All gives the same document as the same edit made untracked. |
| F | Result flags are true; every agent redline is tagged; no user redline is tagged, merged, split or resolved as a side effect. |
| S | Recording state, author name, selection are restored; one Undo removes the edit; no `wa_review_*` bookmark leaks. |
| V | Reads never hand struck text to the model as live text, and positions from a read still address the same text in the write. |
| O | Wait mode reports what the user actually did. |
| C | No crash, hang or escaped exception. |

## Summary

142 findings as reported: 34 S1, 48 S2, 37 S3, 23 S4. About 27 are the same defect seen from two or
three areas, so roughly 115 are distinct. S1 means text or structure wrong after Accept or Reject, a
user redline destroyed, or a crash.

The common case is sound. A single agent edit on ordinary body text, in a document with no other
pending change at that spot, held R, A, F and S in all three states across well over a thousand
scenarios. The failures cluster in a few places:

1. **Three ways to crash LibreOffice**, two of them in Wait mode on ordinary user actions.
2. **Edit Selection and Extend Selection** damage any selection that is not plain text in one paragraph.
3. **The whole-paragraph replace** strikes the paragraph together with the following paragraph
   break. That one shape is behind eight findings.
4. **Unrecorded writes** on five paths erase another author's pending redlines with no refusal.
5. **Agent identity is the redline comment only**, so anything that loses or never gets the comment
   (DOCX round trip, Format redlines, table-only inserts) drops out of the review UI and becomes
   resolvable by the model.
6. **Hidden markup** (`tracking_show(show=false)`) breaks the reads and the single-change resolve.
7. **A second edit on top of a pending one** (the agent's own, or another author's tracked row,
   table, Format or ParagraphFormat change) often cannot be rejected cleanly.

I verified five headline findings myself: both Wait-mode crashes (reran the kept probes: LibreOffice
exits 134 both times), and, with my own probe (`probes/verify/test_tcverify_uno.py`), the lost page
break, the lost replacements on touching matches, and the regex replace across a deletion. I also
read the cited lines for the streamed-selection and `document_is_disposed` findings. The other
findings stand on the reporting agent's probe.

## What held

- `apply_content` search replace (plain, inline markup, multi-paragraph, all matches, case-folded,
  regex), anchors, every insert position, `full_document`, surgical splits including the 0.6
  threshold and the 40-run cap, emoji, combining marks, RTL, tabs, soft breaks, numbered headings and
  block-type changes: R, A, F, S hold in all three states, including edits inside, straddling and
  next to Alice's insertions and deletions.
- The literal `target="search"` path refuses or records across deletions exactly as documented in
  all 51 cases, and does not refuse a match that is merely next to a deletion.
- Every tool the scope table lists as recorded (footnotes, fields, images, frames, embedded objects,
  index marks, mail-merge fields, forms, math, charts) round-trips at every tested position; no
  placeholder character or bookmark is left behind.
- With markup shown, single-change accept and reject never resolved the wrong change, never touched
  a user redline, and one Undo restored everything. `tracking_manage` by index hit the right redline
  in body, cells, footnotes and headers.
- Wait outcomes and `final_text` are right for every ordinary shape and in every text container.
  The call returns promptly once the user resolves.
- `RecordChanges` and the office author name are restored on every path, including exceptions.
- ODT and FODT save/reload keep tags, authors and comments.
- A six-edit chain on one sentence in Record mode rejects and accepts correctly.

## Findings by root cause

IDs point into the per-area reports. "LO" marks behaviour stock LibreOffice shows too; WriterAgent
either triggers it or should guard.

### 1. Crashes

| ID | What | Cause | Fix direction |
|---|---|---|---|
| SESSION-01 | Closing the document while `apply_content` waits for review kills LibreOffice (4 of 4, and my rerun). | `document_is_disposed` (`plugin/framework/errors.py:579`) calls `getImplementationName()`, which never throws for a closed Writer model. The wait loop (`edit_review.py:895-900`) then calls `getRedlines()`; `SwXTextDocument::getSwRedlines` (`unotxdoc.cxx:2381`) dereferences the null doc shell. | Probe with a call that goes through `SfxModelGuard` (`getURL()` or `isModified()`). One change protects every caller of the helper. The doc claims a clean `complete=False` here. |
| SESSION-02 | In Wait mode, after the user accepts or rejects a replace, one Ctrl+Z kills LibreOffice (5 of 5, and my rerun). | `cleanup()` removes the anchor bookmark under the undo lock after the resolve; the Accept's undo action still references it and `SwHistoryBookmark::SetInDoc` (`rolbck.cxx:668`) reads a null mark. Record mode is safe. A plain-UNO control aborts the same way. | Do not delete, under the undo lock, a bookmark an undo action may reference. Either anchor with a text cursor kept on the `ChangeRecord`, or leave the bookmark when the user resolved and sweep later (section 9 needs that sweep anyway). |
| STREAMED-07 (LO) | A stream chunk written into the selection after the document closed aborts LibreOffice. | `_write_stream_chunk` (`edit_review.py:1409`) calls `setString` with no liveness check. Whether the product can deliver a late chunk is not traced. | Set a flag from the existing dispose listener and return early in `append_chunk`. |

One more abort happened once inside `get_content`'s redline enumeration on the contract `.docx` and
did not reproduce in six reruns (lists report, Leads). It may be the test-pipe release race that
`tests/writer/doc_builders.py` documents.

All three are stock LibreOffice faults reachable through plain UNO, so they are also worth reporting
upstream (`getSwRedlines` has no guard; `SwHistoryBookmark::SetInDoc` asserts instead of checking).

### 2. Edit Selection and Extend Selection (`WriterStreamedRewriteSession`, `WriterStreamedAppendSession`)

Both sessions clear or rewrite the real selection with recording off (`edit_review.py:1556`,
`:1654`) and later write a plain-text copy back (`:1492`) before recording. The recorded Delete
therefore covers a flattened copy, and Extend rewrites text it promises never to touch.

| ID | What |
|---|---|
| STREAMED-01 | Edit over a paragraph mark: Reject returns one paragraph with line breaks; styles, list levels and cell paragraphs are gone. A selection that only includes the trailing paragraph mark is enough. |
| STREAMED-02 | Footnotes, fields, inline frames and images, bookmarks, comments, hyperlinks and character formatting in the selection are destroyed untracked; a footnote leaves a literal "1". |
| STREAMED-03 | Extend rewrites the selection on every chunk in every mode, including review Off with recording off: paragraphs merge, formatting and objects are lost, no redline covers it. |
| STREAMED-04 | A selection reaching into a table, and the slash whole-document rewrite of a document with a table, delete the table untracked. |
| STREAMED-05 | Another author's Format redline inside the selection is removed silently (only Insert and Delete block). |
| STREAMED-08, -09, -10, -13, -15, -16 | Slash rewrite with review Off collapses paragraphs into one; scaffold-only model output deletes the selection; the user's typing during a stream is untracked because recording is off for the whole stream; turning Record on mid-stream gets turned off again; accepted formatting differs from the untracked run; Redo after abort restores half-streamed text. |

Plain single-paragraph Edit and Extend hold. Fix direction (the agent's probe
`test_misc2_uno.py::test_fix_feasibility_undo_then_tracked_replace_uno` shows it round-trips): at
`finish`, roll back the compound undo to get the true original, then do one recorded replace on the
range. For Extend, never write the selection: insert at a cursor at its end. Until then, refuse
selections that span a paragraph mark, a table, or hold a non-text portion or any redline.

### 3. The whole-paragraph replace strikes `old¶`

`_replace_whole_paragraphs` (`plugin/writer/html_import.py:1166-1170`) extends the tracked deletion
over the following paragraph break and inserts the new blocks before it.

| ID | What |
|---|---|
| TEXT-01, CONT-01 | After Accept, the next paragraph loses its page break, column break or page style (`sw_JoinText`, `docedt.cxx:388`). Confirmed: `breaks=['NONE','PAGE_BEFORE']` untracked, `['NONE','NONE']` recorded and accepted. |
| LISTS-01 (LO) | When the replaced paragraph holds another author's pending redline, the next untouched paragraph is restyled (body text becomes Heading 2, a paragraph joins the list) and Accept All keeps it. |
| LISTS-02 | Review Off, user recording: a pending inserted paragraph followed by an agent replace of the next one. Reject All joins two paragraphs ("Para one.Para two."). The user's own typing is enough to set it up. |
| LISTS-03 | Replacing the second paragraph of a list item makes the struck original a numbered item that survives Reject. |
| LISTS-04, CONT-02, READS-04 (LO) | Known gap F1 is not only an import case. After any ODF save, or the agent's own full `get_content`, Reject All restores the replaced paragraph with the next paragraph's style, and bookmarks inside struck text are renamed or removed. WriterAgent's replace creates the triggering shape every time. |
| LISTS-07, LISTS-10, TABLES-13, TABLES-19 | Extra empty numbered item after a second edit; leftover empty paragraph keeps its number; trailing paragraph left as `Heading 1` or `Standard`. |

`probes/containers/test_min_k_uno.py::test_k2_deletion_shapes_vs_odf_store_uno` shows two other
deletion shapes survive the ODF store: `¶old` (previous paragraph's mark plus the text) and text
only. This needs one design pass rather than eight patches; see decision D2.

### 4. Unrecorded writes erase pending redlines

`full_document` refuses with `PENDING_TRACKED_CHANGES` and literal search refuses with
`MATCH_CROSSES_DELETION`. These paths have no such guard:

| ID | Path | Result |
|---|---|---|
| READS-01 | `apply_content target=search regex=true`, Track Changes off | Alice's deletion redline is gone. `apply_document_content.py:1600` exempts regex; the doc says it refuses. Confirmed. Fix: drop `and not params.regex`. |
| READS-02 | `apply_content target=selection` after `set_selection` | Same loss; `_edit_selection` never calls `crossing_match_error`. |
| READS-03, CONT-05, STYLES-02 | `page_set_header_footer_text` (also in Record mode when the document is not recording) and `footnote_edit` | Writing back exactly what the read returned erases the pending redlines; Reject All cannot restore. Fixed: `page_set_header_footer_text` refuses `PENDING_TRACKED_CHANGES` when the write is not recorded and records it in Record/Wait (#4116); `page_replace_header_footer_text` records in Record/Wait (#4116) and, when the write is not recorded, refuses `MATCH_IN_PENDING_INSERTION` over another author's pending insertion (this PR; struck text never matches); `footnote_edit` refuses `MATCH_CROSSES_DELETION` / `MATCH_IN_PENDING_INSERTION` only where the written words overlap a pending change (#4383). |
| STYLES-01 (LO) | `style_format_text` / character `apply_style` with `target="selection"` or `"full_document"` over a pending deletion | A Format redline stacks on the deletion and Accept All keeps the struck text. Only `target="search"` is guarded (`styles.py:1623-1684`). |
| TEXT-05 | anchor-range replace | Silently deletes a footnote or field between the anchors. |

Fix direction: one shared guard ("this range or text holds pending Insert/Delete redlines and the
write is not recorded") used by all of them, and run the header/footer writes through
`record_write` so Record mode records them.

### 5. Edits on top of someone's pending structure

| ID | What | Fix direction |
|---|---|---|
| TABLES-01 | `table_set_cell` replaces the U+200D that marks a tracked row insertion; Reject All then keeps the row. A person typing in the cell does not cause it. | Keep a leading U+200D that is a pending Insert. |
| TABLES-02 | A refused `table_delete` (`TABLE_DELETE_NOT_TRACKABLE`) has already dispatched; the rollback loses the table's Insert redline and Reject All leaves an empty table. | Fixed: `delete_writer_table` refuses a pending table, any pending row insertion, or a nested table that is or holds a pending insertion (#4414) before `.uno:DeleteTable` (#4114); `delete_band_tracked` (`table_redlines.py`) refuses a pending table, plus that row for `.uno:DeleteRows` (#4114) or any pending row for `.uno:DeleteColumns` (#4414). |
| TABLES-03, CONT-04 (LO) | Deleting, or editing a cell of, a table or row another author inserted returns `ok, tracked`; Reject All leaves an empty shell. The doc's "pending insertion refuses" holds only for the same author. | Same pre-check for any author; refuse. |
| READS-06, TABLES-07 | A struck row reads as empty cells; writing into it makes Accept All keep the row. | Report `deleted_rows` in the table reads; refuse the write. |
| CONT-03, STYLES-04 (LO) | A recorded replace over text carrying a pending Format redline deletes that redline; Reject All keeps the formatting. | Check `redline_spans` before the replace; refuse for another author, warn for the agent's own. |
| STYLES-03 (LO) | Any recorded agent text edit silently accepts the paragraph's `ParagraphFormat` redline (tdf#119019); Reject All keeps the style change. The doc mentions this only for typing. | Detect with `_has_paragraph_format_redline` before and after; warn and set `style_unreviewed`. |
| TEXT-02, LISTS-05, SESSION-05 (LO) | The agent edits inside its own pending insertion. The deletion is authored `WriterAgent (deletions)`, so it stacks on the `WriterAgent` insertion and splits it. Reject All then restyles the next paragraph or leaves an item in the wrong list, and the Wait outcome is wrong both ways. With one author it is correct. | When the deleted range lies wholly inside a pending agent insertion, skip `deletion_author_or_noop()`. |
| SESSION-03 | `all_matches` over three or more touching matches loses replacements on Accept All ("Pay 1000", 0→9, gives "Pay 199"). Confirmed. Reject and the untracked edit are right. | Fixed in #4120. The direction first written here (bound the strike to `len(old_text)`) cannot work: `old_text` is read from the already-grown range, and the trigger was the review-anchor bookmark that #4109 removed. |
| TABLES-04, TABLES-08 | Tracked `table_set_cell` deletes an as-character picture in the cell on Accept; a formula or number cell is not restored by Reject or Undo. | Split the deletion around non-text portions; refuse or warn on formula cells while recording. |
| OBJECTS-03 | `clone_heading_block` copies another author's pending insertion as ordinary text that survives Reject All, and leaves 15 to 18 undo steps. | Run the insert loop through `record_write` in one compound undo. |
| RESOLVE-02 (LO) | Undo then Redo of rejecting a Delete stacked on an Insert leaves plain text that survives Reject All. | Not fixable here; document it. |

### 6. Agent identity is the comment token only

| ID | What |
|---|---|
| RESOLVE-03, SESSION-06, CONT-08 | A `.docx`, `.doc` or `.rtf` save and reload drops every `wa-review` token (the formats have no comment on a tracked change). The review toolbar finds nothing, and the model's `tracking_manage accept_all` succeeds on its own pending edits. The author names survive. |
| RESOLVE-04, INV-03, STYLES-06 | Format and ParagraphFormat redlines from `apply_style` and `style_format_text` are never tagged. The tool says "pending the user's review", the toolbar says "No agent changes to review", Reject all skips them, and the model can resolve them. |
| TABLES-06 | A table-only insert is untagged. |
| TABLES-10 | WriterAgent's Reject all leaves the agent's stacked deletion of Alice's inserted cell text in place and reports nothing pending. |
| RESOLVE-05 | The model-side guard (`tracking.py:409`, `:464`) checks only the token. |
| SESSION-08, CONT-07 | An edit in the same clock second as an untagged agent redline is left half-tagged (`review_scan.py:266`); in `all_matches`, one stacked delete leaves later ordinary deletions untagged. |
| SESSION-10 | A user redline with a token-shaped comment is resolved by "reject all agent changes". |

Fix direction: treat the two agent author names as a second identity. The smallest step makes the
guards author-aware; the fuller one re-tags untagged agent-authored redlines on load and tags Format
redlines the way `tag_side_effects` does. See decision D3.

### 7. Hidden markup

`tracking_show(show=false)` sets `RedlineDisplayType` 1, which collapses each Delete redline in the
model. The View menu toggle is layout-only and does not trigger any of this.

| ID | What | Fix direction |
|---|---|---|
| READS-05, INV-06 | Every portion-walk read stops at the first deletion: the chat context for the contract `.docx` reads "Document length: 97 characters"; `search return_offsets` returns nothing. | In `DeletionState.apply_marker`, skip a marker whose `IsCollapsed` is true. |
| RESOLVE-01 | Accepting or rejecting one agent replace resolves only its Insert half and says "Could not resolve this change here"; a following Accept all loses the word ("The  brown fox"), Reject all gives "quickfast". | At the top of the resolve functions, set display type 2 and re-scan first. |
| RESOLVE-08 | `tracking_manage` by index mostly fails, with misleading errors, and turns markup back on silently. | Same. |
| INV-10 | `tracking_stop` / `tracking_start` / `tracking_show` change the user's own recording and display with no guard or note; one error message tells the model to. | Warn or refuse when pending changes exist; reword the message. |

### 8. What the model reads

| ID | What | Fix direction |
|---|---|---|
| INV-01, LISTS-06 | `get_content` splits a paragraph or list item in two at every tracked deletion that has a comment, which is every Record/Wait deletion the agent makes, and shifts later list numbers by one. | `_deleted_blocks` (`xhtml_style_postprocess.py:577-630`) counts the comment's `<text:p>` inside `<office:change-info>`; strip that element first. |
| TEXT-04, READS-07, CONT-06, INV-02 | `edited_context` is raw `getString()`: "Third3rd", `100250200` for a fee cell. | `paragraph_window_text` (`edit_review.py:1020-1046`) should use the deletion-skipping read the same module already has. |
| READS-08, -09, -10 | `index_list_toc_entries` lists a struck entry; the search shape sweep and chat-context object lines show struck text in frames; footnotes and fields whose anchor is struck are listed as live. | Use `TrackedDeletions` in each. |
| TABLES-14 | LibreOffice's U+200D row markers reach the model as cell text. | Strip in `_cell_text`. |
| CONT-09 | `apply_content target="search"` edits TOC entries and protected or linked sections; renaming the heading "Definitions" in the corpus contract lands in the TOC. | Drop hits inside an index; refuse protected or linked sections. |
| OBJECTS-08 (LO) | A TOC built with pending heading changes has a blank row for a struck heading and bakes in pending insertions, with no warning. | Warn. |
| CONT-13, RESOLVE-09, READS-13 | Footnote and endnote matches and redlines are labelled `body`. | Add the branch in `describe_match_location`. |
| READS-12, -14 | Minor disagreements between reads on wholly struck paragraphs. | |

### 9. Tools that skip the review session, and flags that are not true

| ID | What |
|---|---|
| OBJECTS-01, INV-04, READS-11, OBJECTS-13 | In Record mode, `field_delete`, the three TOC-entry tools, `clone_heading_block`, the comment tools, table row/column insert, `shape_upsert` edit and `image_crop_and_highlight` change content with no redline and no flag. The doc says `index_delete_toc_entry` is recorded; three agents found it is not. |
| OBJECTS-02, INV-05, CONT-10, STYLES-09, TABLES-09 | While the user records with review Off, several tools leave tracked changes but report a plain "deleted" or omit `tracked` / `pending_review`. |
| INV-09, STREAMED-11 | A Run Python Script plot result and the LaTeX dialog insert are untracked in Record mode. |
| STREAMED-06 | Grammar language detection writes `CharLocale` while recording and turns another author's pending insertion into a Format redline (setting off by default). |
| TEXT-03 | The result says "(formatting preserved)" while a recorded whole-block plain replace strips bold, italic and links after Accept: always with review Off plus user recording, and in Record mode when the paragraph holds a redline, field or footnote or the change is over the 0.6 threshold. |
| STYLES-05, -07, -08 | Changing a hyperlink's URL returns `tracked: true` but Reject removes the link; the documented foreign-insertion limitation is not flagged; paragraph style then whole-paragraph character change loses run formatting on Reject with no flag (intermittent: 8 of 8 in two probe processes, 0 of 7 in two others). |
| TABLES-05, -12, -17, OBJECTS-14 | `table_set_cell` with text equal to the struck text returns ok and writes nothing; `CELLS_PROTECTED` is enforced by two tools only; deleting an already struck row returns `tracked: true`; `footnote_edit` with text and label returns `tracked: false` for a tagged change. |

### 10. Wait outcomes, session state, undo

| ID | What | Fix direction |
|---|---|---|
| SESSION-04 | Wait reports `accepted` with `complete: true` for a change still pending or undone (Undo then Redo, an edited change comment, Undo of a deletion). | In `_outcome`, compare the anchored text when the anchor exists, not only "token gone". |
| SESSION-09 (LO) | A change-protected document blocks the wait for the full timeout. | Read `RedlineProtectionKey` before waiting. |
| SESSION-07, CONT-11, INV-08, OBJECTS-15 | `wa_review_*` bookmarks are saved into the file during a Wait, pile up, show in `bookmark_list`, and can be renamed or deleted by the bookmark tools. The doc says they are cleaned. | Strip in the existing `_BookmarkSaveListener`; reserve the prefix; sweep stale ones. |
| INV-07 | `search` is classed as mutating (no `is_mutation`, and the name heuristic misses the bare name), so over MCP it queues behind a waiting review and fails with HTTP 429 after 30 s. | `is_mutation = False`. |
| INV-11 | `document_undo` can undo the user's Reject and put the agent's change back. | Check the top undo title. |
| TABLES-11, OBJECTS-11 | Any UNO exception inside a review session reaches the agent as "Couldn't convert <traceback object…> to a UNO type", because `record_changes` is a generator context manager. | Make it a small class with `__enter__` / `__exit__`. |
| RESOLVE-07 | After a single inline resolve the selection stays on the resolved text; the next keystroke replaces it. | `KeepViewSelection`, as `tracking_manage` has. |
| OBJECTS-04 | `image_insert` of a user file while recording leaves the picture selected; single-change reject then fails. May be partly a hidden-window artifact. | Deselect before restoring. |
| RESOLVE-06 | Accept all / Reject all is quadratic once one user redline exists: 80 changes took 27 s over the test pipe (no in-process timing). | Skip sibling rows in `_classify_span_conflicts`. |
| OBJECTS-05, -06, TABLES-15, CONT-12, STREAMED-12, LISTS-08, LISTS-09, STYLES-10, TEXT-07 | Undo: `image_insert target="header"` wipes the undo stack; `chart_upsert`, `table_insert` with data, `footnote_insert` and math insert take several steps when no review session supplies the group; `NumberingLevel` cannot be undone; an empty Insert redline survives Undo after `full_document` under user recording (not traced). | One `WriterCompoundUndo` per tool in every mode. |
| TEXT-06 | Not an undo finding: `_replace_untracked` maps new text onto the old formatting runs by character position. | Run `split_change` for untracked replaces too. |

### 11. Doc corrections

`docs/writer/reviewable-agent-edits.md` is wrong or narrower than the behaviour in these places
(INV-12, RESOLVE-10, STREAMED-17, TEXT-09, LISTS-10, TABLES-19, OBJECTS-12, OBJECTS-13, SESSION-11,
and the DOC parts above): closing during a wait does not return cleanly; leftover bookmarks are not
removed before a resolve; `index_delete_toc_entry` and math dialog insert are not recorded in Record
mode; regex replace does not refuse across deletions; the same-author limit on "pending insertion
refuses"; `doc.agent_edit_split_author_colors=false` is ignored by whole-paragraph and full-document
replaces; property tools are unlisted; `full_document` leaves one empty paragraph after Accept.

## Decisions

| | Question | Recommendation |
|---|---|---|
| D1 | Fix the three crash paths before anything else? | Yes. SESSION-01 is one line in a shared helper; SESSION-02 needs the anchor change; STREAMED-07 is a flag. Each needs a UNO test (close during wait; resolve then Undo). |
| D2 | Which deletion shape should the whole-paragraph replace use? | Run one design probe over `old¶`, `¶old` and text-only against the eight cases in section 3 and the ODF store, then pick per case. Text-only (the documented "one empty paragraph after Accept" path) is the safe default when the follower starts a page, has a different style or list state, or the paragraph holds another author's redline. |
| D3 | Add author names as a second agent identity? | Yes. It closes the DOCX round trip and the untagged Format, table and stacked redlines for the guards in one step. Re-tagging on load can follow. |
| D4 | Edit / Extend Selection: refuse non-simple selections now, or rewrite first? | Refuse now (paragraph mark, table, non-text portion, any redline), then move to rollback plus one recorded replace. Extend should stop writing the selection in every mode; that part is a bug with review Off too. |
| D5 | One shared "unrecorded write over pending redlines" guard? | Yes, for regex search, selection, header/footer, footnote and selection/full-document formatting. |
| D6 | Should the model be able to hide markup or switch the user's recording? | Keep the tools, make reads and resolves correct under display type 1 (two small fixes), and warn when pending changes exist. |
| D7 | Keep the separate deletion author? | Keep it, but use the insertion author when deleting inside the agent's own pending insertion. That removes TEXT-02, LISTS-05 and SESSION-05. |
| D8 | Report the LibreOffice faults upstream? | Yes: `getSwRedlines` on a closed document, `SwHistoryBookmark::SetInDoc` null mark, `setString` on a disposed range, Redo of a rejected stacked Delete, and the ODF store mutating struck paragraphs (F1). |

## Suggested order

1. Crashes (section 1).
2. One-line and near one-line fixes with high value: `regex` guard (READS-01), `apply_marker`
   collapsed markers (READS-05), `<office:change-info>` strip (INV-01), `edited_context`
   (TEXT-04), `search` `is_mutation` (INV-07), `record_changes` as a class (TABLES-11), touching
   matches (SESSION-03).
3. Refusals that stop damage: streamed selections (D4), the shared unrecorded-write guard (D5),
   tables and rows with pending insertions or deletions (section 5).
4. Identity (D3) and tagging of Format redlines.
5. The whole-paragraph deletion shape (D2).
6. Flags, undo grouping and the doc.

## Limits

- LibreOffice 26.8.3.1 only. The 24.8 fallback path (paragraph-wide resolve) was read, not run.
- Probes drive LibreOffice over the test pipe in a hidden window. Toolbar visibility, the click
  popup and real mouse selection were not exercised; timings are pipe timings.
- Wait mode ran with the test code acting as the user. The MCP gate under a real HTTP wait, an MCP
  client disconnecting mid-wait and the sidebar Stop button during a wait are code-read leads only.
- Not reached: `image_generate`, `form_generate` (need a provider), the notebook runner's writes,
  `style_import`, lists in headers and frames, endnotes, PDF export with hidden markup, the 300-page
  fixture, documents with undo disabled, and most "user records with review Off" cells for the
  resolve paths.
- STYLES-08 is intermittent between probe processes and its trigger is not found. TEXT-07,
  LISTS-08, TABLES-13 and INV-06's exact line are not traced.
- Severity and "LO" classification are each agent's judgement; duplicates across areas were merged
  by me from the reports, not by rerunning.

## Index of findings

| ID | Sev | Whose | Finding | Report |
|---|---|---|---|---|
| TEXT-01 | S1 | WA | A recorded whole-paragraph block replace removes the page break, column break or page style of the *next* paragraph when the user accepts it. | `text.md` |
| TEXT-02 | S1 | LO | After the agent edits a word inside a paragraph it inserted earlier (still pending), Reject All leaves the next original paragraph with the inserted paragraph's style. A heading becomes body text. | `text.md` |
| LISTS-01 | S1 | LO | A recorded whole-paragraph replace of a paragraph that holds another author's pending insertion or deletion restyles the next, untouched paragraph, and Accept All keeps that. | `lists.md` |
| LISTS-02 | S1 | WA | With review Off and the user recording, a whole-paragraph replace of the paragraph right after a pending inserted paragraph by the same author makes Reject All join two paragraphs. | `lists.md` |
| LISTS-03 | S1 | WA | Replacing the second paragraph of a list item (an uncounted list paragraph) with `<p>` turns the struck original into a numbered item, and Reject All leaves the extra number. | `lists.md` |
| LISTS-04 | S1 | LO | A full `get_content` after any recorded whole-paragraph replace or delete restyles the struck original to the next paragraph's style and list state; Reject All then returns a wrong document. This is known gap F1, but it is triggered by WriterAgent's own edit shape, not only by an imported struck clause before a heading. | `lists.md` |
| LISTS-05 | S1 | LO | In Record mode, a second agent edit that deletes the whole text of a list item the agent inserted earlier makes Reject All leave the original item in the inserted list (numbering restarts). | `lists.md` |
| TABLES-01 | S1 | WA | `table_set_cell` deletes the invisible U+200D that marks a tracked row insertion, so Reject All no longer removes that row. | `tables.md` |
| TABLES-02 | S1 | WA | A refused `table_delete` on a table that is a pending insertion is not a no-op: it breaks the insertion, and Reject All then leaves an empty table. Fixed in #4114 (refused before dispatch). | `tables.md` |
| TABLES-03 | S1 | LO | `table_delete` and row delete on a table or row that another author inserted as a tracked change return success, and Reject All then leaves an empty table or row. | `tables.md` |
| READS-01 | S1 | WA | With Track Changes off, `apply_content target=search regex=true` replaces a match that spans another author's pending deletion and the deletion is gone. | `reads.md` |
| READS-02 | S1 | WA | With Track Changes off, `apply_content target=selection` over a selection that contains a pending deletion removes the deletion; nothing refuses it. | `reads.md` |
| READS-03 | S1 | WA | Unrecorded whole-text rewrites of a header/footer or a footnote erase the pending redlines in it, even when the model writes back exactly what the read returned. Fixed: headers/footers in #4116, `footnote_edit` per written range in #4383. | `reads.md` |
| READS-04 | S1 | LO | A full `get_content` (a read) changes the document when it holds pending deletions: bookmarks inside struck text are renamed or removed, and a struck heading loses its heading style. Reject All does not bring them back. | `reads.md` |
| SESSION-01 | S1 | LO | Closing the document while `apply_content` waits for review crashes LibreOffice. | `session.md` |
| SESSION-02 | S1 | LO | After the user accepts or rejects a replace during a Wait review, one Undo crashes LibreOffice. | `session.md` |
| SESSION-03 | S1 | WA | In Record or Wait mode, `all_matches` over three or more touching matches loses replacements on Accept. | `session.md` |
| RESOLVE-01 | S1 | WA | With deletions hidden (`RedlineDisplayType` 1, which `tracking_show(show=false)` sets), accepting or rejecting one agent replace resolves only its Insert half, says "Could not resolve this change here", and a following Accept all or Reject all then loses or duplicates the word. | `inline.md` |
| RESOLVE-02 | S1 | LO | Undo then Redo of rejecting a Delete that is stacked on an Insert drops the Insert redline; the word becomes plain text and survives Reject All. | `inline.md` |
| STREAMED-01 | S1 | WA | Edit Selection on a selection that crosses a paragraph mark: Reject gives back one paragraph with line breaks, and the paragraph styles, list levels and cell paragraphs are gone. | `streamed.md` |
| STREAMED-02 | S1 | WA | Edit Selection destroys footnotes, fields, inline frames/images, bookmarks, comments, hyperlinks and character formatting inside the selection untracked; Reject does not bring them back. | `streamed.md` |
| STREAMED-03 | S1 | WA | Extend Selection rewrites the user's selected text untracked in every mode, including review Off with recording off: paragraphs are merged, formatting and objects in the selection are lost, and no redline covers it. | `streamed.md` |
| STREAMED-04 | S1 | WA | A selection that reaches into a table, and the slash rewrite of a whole document that contains a table, delete the table untracked; Reject returns its cell text as one paragraph. | `streamed.md` |
| STREAMED-05 | S1 | WA | A Format (attribute) redline by another author inside the selection is removed without a trace by Edit Selection and by Extend Selection. | `streamed.md` |
| STREAMED-06 | S1 | WA+LO | Grammar sentence-language detection writes `CharLocale` into the document; while the user records, this adds Format redlines under the user's name and turns another author's pending insertion into a Format redline, so Reject All keeps the inserted text. | `streamed.md` |
| STREAMED-07 | S1 | LO | Writing a stream chunk into the selection range after the document has closed aborts LibreOffice (exit 134). | `streamed.md` |
| STYLES-01 | S1 | LO | Character formatting with `target="selection"` or `"full_document"` over a pending tracked deletion destroys the deletion: Accept All keeps the struck text. | `styles.md` |
| STYLES-02 | S1 | WA | `page_set_header_footer_text` and `page_replace_header_footer_text` in Record mode (and in Off with recording off) write untracked over another author's pending changes in the header. Fixed: Record/Wait in #4116; unrecorded replace over another author's pending insertion refused (this PR). | `styles.md` |
| STYLES-03 | S1 | LO | Any recorded agent text edit silently accepts the `ParagraphFormat` redline of the paragraph it touches; Reject All then keeps the style change, and no result says so. | `styles.md` |
| CONT-01 | S1 | LO | A tracked whole-paragraph replace, once accepted, removes the page break (or page-style switch) of the next paragraph. | `containers.md` |
| CONT-02 | S1 | LO | After any ODF save, or after the agent's own full `get_content`, Reject All restores a replaced paragraph with the style of the paragraph that follows it. | `containers.md` |
| CONT-03 | S1 | LO | An agent edit over text that carries another author's pending Format redline deletes that redline, so their formatting change can no longer be rejected. | `containers.md` |
| CONT-04 | S1 | LO | Editing a cell in a table row that another author inserted as a tracked change makes Reject All leave that row behind, empty. | `containers.md` |
| CONT-05 | S1 | WA | `page_set_header_footer_text` (whenever the write is not recorded) and `footnote_edit` (review Off, not recording) silently erase other authors' pending tracked changes in that header or note. Fixed: headers/footers in #4116, `footnote_edit` per written range in #4383. | `containers.md` |
| TEXT-03 | S2 | WA | The result says "(formatting preserved)" while a recorded whole-block plain replace strips every bold, italic and hyperlink in the matched text once accepted. | `text.md` |
| TEXT-04 | S2 | WA | `edited_context` shows struck text glued to the new text, with nothing marking which part is deleted. | `text.md` |
| TEXT-05 | S2 | WA | A `start_anchor`/`end_anchor` replace deletes a footnote or field that sits between the anchors and reports plain success. | `text.md` |
| LISTS-06 | S2 | WA | `get_content` splits a paragraph or list item in two at every tracked deletion that has a comment, which is every Record/Wait deletion WriterAgent makes; in a numbered list each one also shifts all later numbers by one. | `lists.md` |
| LISTS-07 | S2 | WA | A second edit on a paragraph whose following paragraph break is already struck leaves an extra empty numbered item after Accept All. | `lists.md` |
| TABLES-04 | S2 | WA | While recording, `table_set_cell` on a cell that holds an as-character picture puts the picture inside the tracked deletion; Accept All deletes it. | `tables.md` |
| TABLES-05 | S2 | WA | While recording, `table_set_cell` with text equal to the cell's struck text reports success and writes nothing. | `tables.md` |
| TABLES-06 | S2 | WA | A table inserted where the redline holds no body text is left untagged: the result says "pending review", WriterAgent's review UI sees no agent change, and the agent's own `tracking_manage reject_all` succeeds. | `tables.md` |
| TABLES-07 | S2 | WA+LO | Reads show a pending-deleted row or table as ordinary empty cells; the agent can write into it, and Accept All then keeps the "deleted" row or table as a husk. | `tables.md` |
| TABLES-08 | S2 | LO | While recording, `table_set_cell` on a formula or number cell cannot be rejected or undone: the text comes back, the formula or value does not. | `tables.md` |
| TABLES-09 | S2 | WA | Row and column inserts are never reported: in Record mode they are not recorded and carry no warning; while the user records, LibreOffice records them and the result still says nothing. | `tables.md` |
| TABLES-10 | S2 | WA | WriterAgent's "Reject all" on a tracked `table_delete` leaves the agent's deletion of Alice's inserted cell text in place, untagged, and reports nothing pending. | `tables.md` |
| READS-05 | S2 | WA | After `tracking_show(show=false)` every portion-walk read stops at the first pending deletion: the model is shown a document that ends there. | `reads.md` |
| READS-06 | S2 | LO | A table row pending deletion reads as an ordinary empty row, and a recorded `table_set_cell` into it cancels the row deletion on Accept All. | `reads.md` |
| READS-07 | S2 | WA | `edited_context` returns raw text: struck text (the agent's own and other authors') is glued to live text with no mark. | `reads.md` |
| READS-08 | S2 | WA | `index_list_toc_entries` lists a TOC entry that is a pending deletion as a live entry, while the TOC edit tools and `get_content` treat it as gone. | `reads.md` |
| READS-09 | S2 | WA | Text inside a text frame (and the paragraph an object is anchored in) reaches the model with struck text as live text through the search shape sweep and the chat-context object list. | `reads.md` |
| READS-10 | S2 | WA | A footnote (or field) whose anchor lies inside a pending deletion is listed and exported as live. | `reads.md` |
| READS-11 | S2 | DOC | In Record mode with the document not recording, `index_delete_toc_entry` deletes the entry untracked and the result carries no `tracked`, `pending_review` or warning. | `reads.md` |
| SESSION-04 | S2 | WA | Wait mode reports `accepted` with `complete: true` for a change that is still pending or was undone. | `session.md` |
| SESSION-05 | S2 | WA | A replace inside the agent's own earlier pending insertion gets a wrong outcome both ways. | `session.md` |
| SESSION-06 | S2 | WA | After a DOCX save and reload the agent changes lose their tokens, and the agent can then accept its own edits. | `session.md` |
| RESOLVE-03 | S2 | WA | A DOCX save and reload drops every `wa-review` tag: pending agent changes are no longer recognised, the review UI finds nothing, and `tracking_manage accept_all` by the model succeeds. | `inline.md` |
| RESOLVE-04 | S2 | WA | Format and ParagraphFormat redlines from `apply_style` and `style_format_text` in Record mode carry no token: the tool says "pending the user's review — do not accept or reject it yourself", the review toolbar says "No agent changes to review", Accept all / Reject all skip them, and the model can resolve them. | `inline.md` |
| RESOLVE-05 | S2 | WA | The model-side guard is keyed only on the token, so any agent redline that ends up untagged can be accepted or rejected by the model while the tool result told it not to. | `inline.md` |
| STREAMED-08 | S2 | WA | The slash rewrite of multi-paragraph text with review Off and recording off turns all paragraphs into one paragraph with line breaks; with recording on it produces real paragraphs. | `streamed.md` |
| STREAMED-09 | S2 | WA | When the model's whole output is stripped as scaffolding (for example only `END OF DOCUMENT`), the selection is deleted; with review Off and recording off the deletion is untracked. | `streamed.md` |
| STREAMED-10 | S2 | WA | While tokens stream, the user's own Track Changes recording is off for the whole document, so anything the user types elsewhere during the stream is not tracked. | `streamed.md` |
| STREAMED-11 | S2 | WA | "Insert LaTeX Math" from the dialog is not recorded in review Record mode (the doc's scope table says math formula insert is). | `streamed.md` |
| STYLES-04 | S2 | LO | A recorded `apply_content` replace over text that carries a pending Format redline drops that redline; Reject All then keeps the formatting. | `styles.md` |
| STYLES-05 | S2 | LO | Changing the URL of an existing hyperlink with `style_format_text` while recording returns `tracked: true`, but Reject All removes the link instead of restoring the old target. | `styles.md` |
| STYLES-06 | S2 | WA | Format and `ParagraphFormat` redlines made by `style_format_text` and `apply_style` in Record mode carry no `wa-review` tag, so WriterAgent's own review toolbar and its "Reject all" do not see them. | `styles.md` |
| STYLES-07 | S2 | WA | Formatting across another author's pending insertion (a documented limitation) is not flagged in the result, although the tool already detects the overlap. | `styles.md` |
| STYLES-08 | S2 | WA | `apply_style` (paragraph) followed by a whole-paragraph character change loses the paragraph's direct character formatting on Reject All without the documented `style_unreviewed`, when the paragraph has more than one run. | `styles.md` |
| OBJECTS-01 | S2 | WA | In Record mode, six content-changing tools edit the document with no redline and no `tracked: false` warning. | `objects.md` |
| OBJECTS-02 | S2 | WA | While the user records with review Off, `field_delete`, `comment_delete` and `index_delete_toc_entry` report a plain "deleted" although the item is only struck and still in the document. | `objects.md` |
| OBJECTS-03 | S2 | WA | `clone_heading_block` copies another author's pending insertion into the clone as ordinary text, so it survives Reject All. | `objects.md` |
| OBJECTS-04 | S2 | WA | In Record mode (and while the user records), `image_insert` of a user file leaves the new picture selected, so the caret is gone and WriterAgent's own per-change review calls fail with "couldn't read … reliably". | `objects.md` |
| CONT-06 | S2 | WA | `edited_context` in every `apply_content` result is read with a raw `getString()`, so it shows struck text as live text glued to the new text. | `containers.md` |
| CONT-07 | S2 | WA | In one `all_matches` call, a first match that stacks on another author's insertion leaves the deletions of all later, ordinary matches untagged. | `containers.md` |
| CONT-08 | S2 | WA | A .docx, .doc or .rtf save and reload drops every `wa-review` token; the agent's pending edits become ordinary changes and the agent may then accept them itself. | `containers.md` |
| CONT-09 | S2 | WA | `apply_content target="search"` edits a table-of-contents entry, a protected section and a linked section without any note; a heading rename can land in the TOC instead of the heading. | `containers.md` |
| CONT-10 | S2 | WA | When the user's own Track Changes records a header or footer write (review Off), `page_replace_header_footer_text` and `page_set_header_footer_text` do not report `tracked` or `pending_review`. | `containers.md` |
| INV-01 | S2 | WA | `get_content` shows a paragraph as two paragraphs wherever a tracked deletion in it has a comment, which is every deletion the agent records in Record or Wait mode. | `inventory.md` |
| INV-02 | S2 | WA | `edited_context` in the `apply_content` result hands the model struck and inserted text glued together with no marking. | `inventory.md` |
| INV-03 | S2 | WA | Format and ParagraphFormat redlines the agent records in Record mode carry no `wa-review` tag, so the inline review UI does not list them and the agent can accept or reject them itself. | `inventory.md` |
| INV-04 | S2 | WA | In Record mode, several tools change document content directly, leave no redline, and return no flag or warning. | `inventory.md` |
| INV-06 | S2 | WA | While tracked-change markup is hidden (`RedlineDisplayType` 1, what `tracking_show(show=false)` sets), offset-based reads lose everything after the first tracked deletion. | `inventory.md` |
| TEXT-06 | S3 | WA | With recording off, a whole-paragraph plain replace shifts every later bold, italic and hyperlink boundary by the length difference of the changed word. | `text.md` |
| TEXT-07 | S3 | WA | With the user's own recording on and review Off, a `full_document` replace whose content repeats the old paragraphs leaves an empty Insert redline that one Undo does not remove. | `text.md` |
| LISTS-08 | S3 | WA | One Undo of a recorded inline replace that spans two list items drops the last item out of its list. | `lists.md` |
| LISTS-09 | S3 | LO | `style_format_text` with `NumberingLevel`, `NumberingIsNumber` or `ParaIsNumberingRestart` cannot be undone, and with review Off the result says nothing. | `lists.md` |
| TABLES-11 | S3 | WA | Inside a review session any UNO exception is replaced by `Couldn't convert <traceback object ...> to a UNO type`, so the tool error loses its cause. | `tables.md` |
| TABLES-12 | S3 | WA | `CELLS_PROTECTED` is enforced by `table_set_cell` and `table_delete` only; other paths change protected cells, tracked or not. | `tables.md` |
| TABLES-13 | S3 | WA | `full_document` on a document that is only a table: Reject All leaves the trailing empty paragraph as `Heading 1`. | `tables.md` |
| TABLES-14 | S3 | LO | LibreOffice's U+200D row and column markers reach the model as cell text, and one Undo of a tracked delete leaves them behind. | `tables.md` |
| TABLES-15 | S3 | WA | With review Off, `table_insert` with `data` takes one Undo per filled cell plus one for the table. | `tables.md` |
| TABLES-16 | S3 | LO | `tracking_manage accept/reject index=N` on one cell of another author's tracked row deletion resolves that cell only. | `tables.md` |
| SESSION-07 | S3 | WA | `wa_review_*` bookmarks reach saved files and are never cleaned up; the doc says they are. | `session.md` |
| SESSION-08 | S3 | WA | An agent edit made in the same clock second as an older untagged `WriterAgent` redline is left untagged or half-tagged. | `session.md` |
| SESSION-09 | S3 | LO | In a change-protected document a Wait cannot be resolved and blocks for the full timeout. | `session.md` |
| RESOLVE-06 | S3 | WA | Accept all / Reject all is quadratic in the number of agent changes as soon as the document holds one user redline. | `inline.md` |
| RESOLVE-07 | S3 | WA | After a single resolve the view selection stays on the resolved text, so the next keystroke replaces it. | `inline.md` |
| RESOLVE-08 | S3 | WA | `tracking_manage` accept or reject by index fails for most redlines after `tracking_show(show=false)`, with misleading errors, and silently turns the markup back on. | `inline.md` |
| STREAMED-12 | S3 | WA | Math formula insert takes two to six undo steps when the edit is not inside a review session. | `streamed.md` |
| STREAMED-13 | S3 | WA | If the user turns Record on while a rewrite streams, `finish` turns it off again and leaves an untagged agent deletion plus a stray user deletion. | `streamed.md` |
| STREAMED-14 | S3 | WA | An OCR insert with "delete image after insert" cannot be rejected through WriterAgent's resolve-all when a user redline exists elsewhere: it reports `NO_OP` and nothing changes. | `streamed.md` |
| STREAMED-15 | S3 | WA | Accepting a tracked Edit Selection can give different character formatting from the untracked run. | `streamed.md` |
| STYLES-09 | S3 | WA | Header/footer text writes while the document records: Accept All leaves an extra empty paragraph, the result carries no `tracked` / `pending_review`, and in Record mode the redlines are the user's, untagged, while the result says `style_unreviewed`. | `styles.md` |
| STYLES-10 | S3 | LO | `style_format_text` with `NumberingLevel` cannot be undone with Ctrl+Z. | `styles.md` |
| OBJECTS-05 | S3 | LO | `image_insert target="header"` empties the whole undo stack, so neither the insert nor the user's earlier edits can be undone. | `objects.md` |
| OBJECTS-06 | S3 | WA | Several tools leave more than one undo step; for `chart_upsert` the first Ctrl+Z does nothing visible. | `objects.md` |
| OBJECTS-07 | S3 | LO | `comment_delete` while the user records: Reject All brings the comment back without its anchored text range. | `objects.md` |
| OBJECTS-08 | S3 | LO | `index_create` and `index_update_all` build the table of contents from the "accept all" view of the headings and say nothing about it. | `objects.md` |
| OBJECTS-09 | S3 | WA | With review Off and no recording, `image_insert` of a user file puts the picture at the end of the paragraph, not at the caret; while recording it goes to the caret. | `objects.md` |
| OBJECTS-10 | S3 | LO | A comment the agent adds on text that is a pending insertion (its own or another author's) stays as an orphan point comment when that insertion is rejected. | `objects.md` |
| CONT-11 | S3 | WA | `wa_review_*` anchor bookmarks are written into the saved file when the user saves during a Wait-mode review, pile up across sessions, are shown by `bookmark_list`, and nothing ever removes them; the doc says leftovers are removed before Accept/Reject. | `containers.md` |
| CONT-12 | S3 | WA | `footnote_insert` takes two Undo steps when review is Off. | `containers.md` |
| CONT-13 | S3 | WA | `tracking_list` and `search` label a change or match inside a footnote or endnote as `body`. | `containers.md` |
| INV-05 | S3 | WA | With review Off while the user records, several tools leave tracked changes but the result has no `tracked` / `pending_review`, which the prompt promises "whenever LibreOffice recorded it". | `inventory.md` |
| INV-07 | S3 | WA | The read-only `search` tool is classed as mutating, so over MCP it queues on the per-document gate that a waiting review holds, and fails with HTTP 429 after 30 s. | `inventory.md` |
| INV-08 | S3 | WA | During a Wait-mode review the `wa_review_*` anchor bookmarks are ordinary document content: a save writes them into the file, and `bookmark_list` shows them. | `inventory.md` |
| INV-09 | S3 | WA | A plot result from Run Python Script is inserted into a Writer document untracked in Record mode. | `inventory.md` |
| INV-10 | S3 | WA | The agent can switch the user's own Track Changes recording off or on, and hide the markup, with no guard and no note in the result; one error message tells it to. | `inventory.md` |
| INV-11 | S3 | WA | `document_undo` can undo the user's Reject of an agent change, which puts the agent's change back as pending. | `inventory.md` |
| TEXT-08 | S4 | WA | An inline `target="selection"` replace authors its deletion as `WriterAgent`, not `WriterAgent (deletions)`. | `text.md` |
| TEXT-09 | S4 | DOC | Three doc statements are narrower than the behaviour. | `text.md` |
| LISTS-10 | S4 | DOC | The empty paragraph that a recorded whole-paragraph replace leaves after Accept is a numbered or bulleted list item when the replaced paragraph was one, and `full_document` leaves one too, which the doc does not say. | `lists.md` |
| TABLES-17 | S4 | WA | Deleting a row or table that is already struck returns `tracked: true` and "marked for deletion" although nothing new was recorded. | `tables.md` |
| TABLES-18 | S4 | WA | A refused `apply_content` that would put a table into a cell leaves the view cursor in that cell. | `tables.md` |
| TABLES-19 | S4 | DOC | After Accept All, every recorded `full_document` replace leaves one extra empty `Standard` paragraph at the end. | `tables.md` |
| READS-12 | S4 | WA | The reads disagree on how a wholly struck paragraph and a struck paragraph mark look, and text copied from `get_content` across one does not match. | `reads.md` |
| READS-13 | S4 | WA | `search` labels a hit inside a footnote as `location: "body"`. | `reads.md` |
| READS-14 | S4 | WA | `page_replace_header_footer_text` does not find a phrase that runs across a pending deletion in the header, although `search` reports that phrase there. | `reads.md` |
| SESSION-10 | S4 | WA | A user redline whose comment is exactly token-shaped is resolved by "reject all agent changes". | `session.md` |
| SESSION-11 | S4 | DOC | `doc.agent_edit_split_author_colors=false` is ignored by whole-paragraph and full-document replaces. | `session.md` |
| SESSION-12 | S4 | WA | Text typed by the user right against the accepted insertion is not reflected in the outcome. | `session.md` |
| RESOLVE-09 | S4 | WA | `tracking_list` labels a redline inside a footnote as `body`. | `inline.md` |
| RESOLVE-10 | S4 | DOC | The doc says leftover `wa_review_*` bookmarks are removed before an Accept or Reject is dispatched; no such code exists in the inline review path. | `inline.md` |
| STREAMED-16 | S4 | WA | After `abort_and_restore` of a rewrite, Redo is available and brings back the half-streamed text untracked with the selection deleted. | `streamed.md` |
| STREAMED-17 | S4 | DOC | Small differences from the doc. | `streamed.md` |
| STYLES-11 | S4 | WA | Tracked and untracked replaces give different formatting for the new text in three places. | `styles.md` |
| OBJECTS-11 | S4 | WA | A UNO exception that leaves an edit made in Record mode reaches the agent as "Couldn't convert <traceback object …> to a UNO type". | `objects.md` |
| OBJECTS-12 | S4 | DOC | Property tools change objects with no flag in any recording state, and the doc does not list them. | `objects.md` |
| OBJECTS-13 | S4 | DOC | The doc says "`index_delete_toc_entry` is recorded" (scope table and "Known paths"); it is recorded only when the user's own Track Changes is on. | `objects.md` |
| OBJECTS-14 | S4 | WA | `footnote_edit` with both `text` and `label` returns `tracked: false` although the text change is a tagged tracked change. | `objects.md` |
| OBJECTS-15 | S4 | WA | The bookmark tools list, rename and delete `wa_review_*` anchor bookmarks. | `objects.md` |
| INV-12 | S4 | DOC | Doc and prompt statements that do not match the code. | `inventory.md` |
