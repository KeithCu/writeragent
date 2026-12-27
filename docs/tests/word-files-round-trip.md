# Word files: read-then-write round trips

If an assistant reads a Word file and writes the same words back, the file should look the same. Three suites check that for Writer's `get_content` and `apply_content`:

| Suite | Runs on | When |
|---|---|---|
| [Real files](#real-files-saved-by-word) | a folder of your own `.docx` files | on demand |
| [Generated documents](#generated-documents) | six Word-style documents built in code | every pull request |
| [Identity suite](#read-then-write-identity-suite) | dozens of small cases, each write path | a short set on every pull request, all of it with `make test-roundtrip` |

[Excel files](excel-files-round-trip.md) have the same check for Calc. [Edit checks](edit-checks.md) judge real edits, where something does change.

## What 125 real Word files showed

On December 22, 2026, the check ran three times over the same 125 files saved by Word, picked at random from 236 public ones (contracts, government forms, training papers, court letters, policies), in LibreOffice 26.8.3. Each run wrote back the whole document and up to six different paragraphs, table cells included.

| Run | Files with a change a reader would see |
|---|---|
| First | 69 of 125 |
| Second, partway through the fixes | about 40 |
| Third, with the first ten fixes | 18 |

Four files were saved with Track Changes on. Their old text rightly stays beside the new, so they don't count. In the first run 98 of the 125 whole-document writes were refused by design, mostly because the file has formatted tables. Nothing changed in those.

### Found and fixed

| What a reader saw | Files | Fix |
|---|---|---|
| A paragraph in a table cell got more space, another line height, sometimes another size or alignment | 35 of the 39 with checked cells | [#4810](https://github.com/KeithCu/writeragent/pull/4810) |
| Text took the size or font of its style: a 12 pt line in a title jumped to 17 pt | 18 | [#4813](https://github.com/KeithCu/writeragent/pull/4813) |
| No paragraph could be changed in a file with a table that text wraps around | 6 | [#4815](https://github.com/KeithCu/writeragent/pull/4815) |
| A blank paragraph at a page break or bookmark was dropped | 6 | [#4819](https://github.com/KeithCu/writeragent/pull/4819) |
| Small caps or all caps were lost | 4 | [#4816](https://github.com/KeithCu/writeragent/pull/4816) |
| Tabs turned into spaces, or doubled | 4 | [#4817](https://github.com/KeithCu/writeragent/pull/4817) |
| The edit landed on an earlier paragraph with almost the same words | 3 | [#4814](https://github.com/KeithCu/writeragent/pull/4814) |

Smaller finds on the way: paragraphs indented by characters ([#4820](https://github.com/KeithCu/writeragent/pull/4820)), black text in a colored heading or link ([#4827](https://github.com/KeithCu/writeragent/pull/4827)), and the look of an opening quotation mark ([#4828](https://github.com/KeithCu/writeragent/pull/4828)).

The third run left three groups of causes. Their fixes were merged on December 24, after the run:

- Fonts of a few words or of a checkbox, a clause number typed into a long heading, and tabs after a line break: [#4863](https://github.com/KeithCu/writeragent/pull/4863).
- More space at the first of several rewritten list items: [#4865](https://github.com/KeithCu/writeragent/pull/4865).
- Bold words under or in a bold heading, and a title's underline that spread to the text below: [#4877](https://github.com/KeithCu/writeragent/pull/4877).

With trial versions of these three, 9 of the 18 files still showed a change. That is the last count; the merged versions were not run over the whole set.

### Left alone

Two of the nine files show a plain-looking link in the usual blue underlined look. The other spots are in one file each: a font on four words, a space in a superscript, the order of two comments at one place, an empty list label in a table cell, normal Chinese text in a bold heading, hidden text that shows, soft hyphens in a signature line, and cross-references that are broken in the Word file itself.

Real Word files also went through the [edit checks](edit-checks.md#what-was-tried-and-what-it-found), which make real changes instead of writing the same text back.

## Real files saved by Word

[`tests/writer/test_word_files_uno.py`](../../tests/writer/test_word_files_uno.py) runs the read-then-write over a folder of your own `.docx` files:

```bash
WRITERAGENT_WORD_FILES=~/word-files make test-uno-full FILTER=tests/writer/test_word_files_uno.py
```

For each file it writes back the whole document, then one paragraph of each kind (style, list, alignment, table cell or body). Each write prints one line: `same`, `hidden` (something changed, but nothing a reader can see), `refused` with the tool's code, `FAILED` with an error the tool did not plan for, or `VISIBLE` with the change. The test fails on the last two. Without the variable it is skipped.

Keep the files out of the repository unless their license allows it. Public sources of everyday documents saved by Word: [goheather/contract-templates](https://github.com/goheather/contract-templates) (contracts and government forms, with a license for each file), [open-agreements](https://github.com/open-agreements/open-agreements) (Common Paper and Bonterms contracts) and [ditap-curriculum-update](https://github.com/usds/ditap-curriculum-update) (US government training papers).

## Generated documents

[`tests/writer/test_corpus_uno.py`](../../tests/writer/test_corpus_uno.py) exercises Writer tools against six generated Word-style (`.docx`) and flat ODF (`.fodt`) documents built by [`tests/writer/corpus_fixture.py`](../../tests/writer/corpus_fixture.py). The `.docx` files are modelled on WordprocessingML rather than saved by Word itself. Six documents run the four checks below; the seventh test reuses the contract builder with `struck_before_heading=True`.

### Documents

| Test | Format | Coverage |
|---|---|---|
| `test_corpus_contract_uno` | `.docx` | Two authors' redlines, numbered justified clauses, merged redlined table, TOC, header logo |
| `test_corpus_row_changes_uno` | `.docx` | Inserted and deleted table rows, format change (`w:rPrChange`), deleted paragraph break |
| `test_corpus_notes_uno` | `.docx` | Footnote, endnote, comment, bookmark cross-reference, content control, insertion |
| `test_corpus_letter_uno` | `.docx` | No tracked changes; letterhead table with logo in the header |
| `test_corpus_sections_uno` | `.fodt` | Protected and hidden text sections |
| `test_corpus_redlined_odf_uno` | `.fodt` | Benchmark contract (small): redlines in a merged table and a three-paragraph deletion |
| `test_corpus_read_keeps_struck_clause_before_heading_uno` | `.docx` | Struck clause with deleted paragraph mark before a heading (asserts body unchanged after `get_content`) |

### Checks per document

1. **Import shape (`_check_import`)**: verifies expected redlines (authors and types), body tables, document indexes, header images, footnotes, endnotes, comments, bookmarks, and section names/flags are present.
2. **Read tools (`_check_reads`)**: runs every registered Writer read tool declaring `TextDocument` (excluding view-moving/folder reads) and asserts all succeed and leave `_state` unchanged.
3. **Unchanged writes (`_check_unchanged_writes`)**: with Track Changes off, writes back `apply_content` (`target="search"`), refuses `apply_content` (`target="full_document"`) with `DOCUMENT_INDEX` when the document has an index or `PENDING_TRACKED_CHANGES` when redlines exist without an index, writes back header/footer and unredlined non-empty table cells, asserting `_state` is unchanged.
4. **Recorded edit + Reject All + save/reload (`_check_recorded_edit`)**: enables `RecordChanges`, applies one edit, asserts new redlines carry the recording author while earlier ones keep their author and type, saves to the document's format and reloads, checks counts match, and verifies `Reject All` matches rejecting on an unedited copy.

### Adding a document or read tool

- **New document**: add a builder and `CorpusDoc` constant in [`tests/writer/corpus_fixture.py`](../../tests/writer/corpus_fixture.py), then add a `@native_test` calling `_check(ctx, YOUR_DOC)` in [`tests/writer/test_corpus_uno.py`](../../tests/writer/test_corpus_uno.py).
- **New read tool**: `_read_calls` pulls from the live tool registry. Tools declaring `TextDocument` with no required parameters run automatically; tools with required parameters fail with `add arguments for read tool <name>` until listed in `_read_calls`'s `arguments` dict.

### Known gaps

- **F1 (live mutation on full `get_content`)**: closed — full reads of documents with pending deletions export a hidden copy written via `XMLOasisExporter` with `ShowChanges=True` (`_store_flat_odf_showing_changes` in `plugin/writer/html_export.py`), skipping the `SetRedlineFlags` hide/show switch on the live document. `test_corpus_read_keeps_struck_clause_before_heading_uno` now asserts the body is unchanged.
- **F2 (`shape_get_summary`)**: closed — `shape_get_summary` lists Writer pictures and frames without geometry.
- **F3 (header write-back with images)**: closed — the 256-character tag limit in `escape_prose_angle_brackets` no longer counts quoted values of real elements, so header logos and data-URI images import.
- **F4 (redlined table cells)**: closed — `table_set_cell` reports `old_text` as the visible text, writing back the visible text changes nothing, and a different text is refused with `MATCH_CROSSES_DELETION` while Track Changes is off.
- **F5 (`full_document` write-back)**: heading-number and list-numbered heading export anchors (`a_…`) are stripped on import, range bookmarks carry `<span data-lo-bookmark-end="…"/>` from the flat-ODF sidecar and restore as ranges via UNO tokens (including TOC `__RefHeading__` targets and scratch-copy range/selection reads), empty-paragraph `\xa0` fillers are preserved via tokens, documents with any index refuse `full_document` with `DOCUMENT_INDEX`, and losing paragraph-level clause numbering emits a `NUMBERING_LOST` warning (the labels themselves still do not round-trip; `_check_unchanged_writes` uses `target="search"` for the unchanged write-back).
- **F6 (empty table cells with pictures)**: closed — `table_set_cell` with `""` on a picture-only cell changes nothing, and new text keeps the picture.
- **F7 (header logo spacing)**: closed — `xhtml_style_postprocess._space_after_inline_frame` converts the `\xa0` after any inline frame wrapper (`</span>`) back to a plain space on read so header logos and body inline images round-trip (a user-typed nbsp immediately after an inline image cannot be told apart and also becomes a space).

## Read-then-write identity suite

[`tests/writer/test_roundtrip_uno.py`](../../tests/writer/test_roundtrip_uno.py) checks that `get_content` followed by `apply_content` leaves a document structurally unchanged across UNO and Word-origin `.docx` fixtures (covering lists, paragraph properties, notes/fields/bookmarks, tables, frames/shapes/Math, page breaks/sections/headers, whitespace/escapes/Unicode/ruby, and headings/TOC). Large slow fixtures (400-clause contract, 600 headings, 2,080 paragraphs) stay out of this suite.

### Helper and entry points

[`tests/writer/roundtrip.py`](../../tests/writer/roundtrip.py) provides `snapshot(doc, *, include_direct=False, wide=True, styles=False)` and two entry points:
- **`assert_roundtrip(ctx, doc, op="full", ...)`**: snapshots *doc*, runs the read-then-write cycle(s) for *op*, and raises `RoundtripMismatchError` with the changed fields and read HTML prefix if anything differs (or if the tool fails/refuses). Returns the number of write-backs run (`0` when *op* does not apply, including documented product guards such as `DOCUMENT_INDEX`, `HIDDEN_SECTION`, and `OBJECT_IN_ANCHOR_RANGE`, where the helper still verifies the document stayed unchanged).
- **`@roundtrip`**: decorator placed under `@with_native_doc("writer")` to assert a `full` round-trip on a feature test's final document state (uses `wide=False`, projecting the wide snapshot down to body-level keys so existing feature tests outside `test_roundtrip_uno.py` keep their body-level contract while full structural gaps remain tracked in `XFAILS`).

### Snapshot fields and normalisations

`snapshot(doc)` records `body`, `notes` (footnotes/endnotes), `note_settings` (footnote and endnote numbering, prefix, suffix, notices, position and style names), `bookmarks` (range vs. point + anchor text), `sections` (visibility, hidden condition, protection, indents, background and columns), `frames` (anchor, placement/wrap/protection/background/alt-text properties and body text), `graphics` (anchor, size, placement/crop/wrap/alt-text/link properties and image identity hash), `embedded` (anchor, CLSID, size, placement/wrap/protection/alt-text properties and chart type/data/titles/look), `shapes` (shape type, name, anchor, size, position, rotation, fill, outline, wrap, alt text, link, protection, ranked stacking order and text), `indexes`, `fields`, `comments` (author, content, parent reply chain, resolved mark, anchor text and range flag), `first_page_style`, `page_styles` (size, margins, columns, background, borders, header/footer geometry and sharing switches, and numbering format), `page_regions` (headers/footers of reachable page styles), `styles` (full style-family definitions when `styles=True`, empty dict by default), `document` (title, subject, keywords, description and custom properties), and `redlines`:
- **Tables**: table name, dimensions, cell names, table properties (`RepeatHeadline`, `HeaderRowCount`, `TableTemplateName`, `Width`, `HoriOrient`, `RelativeWidth`, `IsWidthRelative`, `BreakType`, `PageDescName`, `WritingMode`, `LeftMargin`, `RightMargin`, `TopMargin`, `BottomMargin`, `BackColor`, `BackTransparent`, `KeepTogether`, `Split`, `TableColumnSeparators`, `TableBorder2`), `row_props` (per-row `Height`, `IsAutoHeight`, `SizeType`, `BackColor`, `BackTransparent`, `IsSplitAllowed`), and per-cell properties (`BackColor`, `VertOrient`, `NumberFormat`, borders, formula/value/type) plus recursive cell paragraphs and nested tables.
- **Paragraphs**: `text`, plain paragraph/list properties (`ParaStyleName`, `OutlineLevel`, `NumberingStyleName`, `NumberingLevel`, `ListLabelString`, `NumberingIsNumber`, `ParaIsNumberingRestart`, `NumberingStartValue`), stateful paragraph properties (`ParaAdjust`, margins, `PageDescName`, `BreakType`, `PageNumberOffset`, `ParaTabStops`, `ParaLineSpacing`, `ParaKeepTogether`, `ParaSplit`, `ParaOrphans`, `ParaWidows`, `ParaBackColor`, `WritingMode`, `SnapToGrid`), `section`, `list`, `runs` (merged `Text` portions with Latin, Asian, Complex, locale, highlight, underline, case map, hidden and emphasis properties; paired `Ruby` portions with base text; `Frame`, `Footnote`, `TextField`, `Annotation`, and other non-text portions), and `anchored` content objects.

Normalisations:
- `ListId` is compared by order-of-first-appearance ordinal because write-backs generate new ids.
- Autostyle names (`P1`, `T1`) are omitted, and automatic numbering style names not in `NumberingStyles` (other than `"Outline"`) are normalised to `"<auto>"`.
- `SoftPageBreak` portions are skipped because they depend on layout.
- `uno.Enum` and `uno.Char` values are compared by `.value`, UNO structs are flattened to tuples, `NaN` cell values compare equal, and draw-page/object collections are sorted.
- Regenerated annotation `Name`/`ParentName` ids are omitted in favour of resolving each reply's parent by author and text (`(Author, Content, parent_key)` chain).
- Stacking order (`ZOrder`) is compared as a relative rank among floating shapes rather than raw draw-page indices, because recreating one shape shifts raw indices.
- `HoriOrientPosition` and `VertOrientPosition` on frames, graphics and embedded objects are normalised to `None` unless the object is placed freely (`HoriOrient`/`VertOrient == 0`), because LibreOffice layout writes computed offsets back into non-free orientation slots.
- Direct-vs-inherited property state is excluded by default so restatement does not fail the main check; pass `include_direct=True` to compare `(value, is_direct)` pairs on stateful paragraph and character run properties.

### Operations

- `full` (W1): `get_content()` then `apply_content(target="full_document")`.
- `search` (W2): `get_content()`, lift the host block, then `apply_content(target="search")` sending the lifted block back as both `old_content` and `content` (reports `n/a` on `OBJECT_IN_REPLACE_RANGE`).
- `edit3` (W3): `get_content()`, lift three consecutive blocks around the host paragraph with one word changed in the middle block, then `apply_content(target="search", start_anchor=..., end_anchor=...)`; asserts only that paragraph's text differs.
- `range` (W4): `get_content(scope="range")` on the host paragraph, then `apply_content(target="search")` sending the range read back as both `old_content` and `content` (reports `n/a` on `OBJECT_IN_REPLACE_RANGE`).
- `plain` (W5): plain-text `apply_content(target="search")` replacing one word (and one paragraph with an ASCII-folded needle when applicable); asserts only that text differs.
- `paragraph`, `list`, `span` (W6): selection `get_content(scope="selection")` -> `apply_content(target="selection")` over every non-empty body paragraph, list groups, and cross-paragraph spans (`paragraph` and `span` also run over the redlined DOCX corpus: `CONTRACT`, `ROW_CHANGES`, `NOTES`, and accept documented guard codes including the three redline refusals).
- `header`, `footer`: `page_get_header_footer_text` -> `page_set_header_footer_text` over each non-mirrored active header or footer on reachable page styles.
- `record_*`: Track-Changes-on (`RecordChanges=True`) variant of each operation above, checking text, paragraph style and list label of document, header/footer, note and frame paragraphs after `Accept All` and `Reject All` on ODT-reloaded copies, after `Reject All` in the same session after the ODT save, and after `Reject All` on a never-saved fresh copy, reporting all four outcomes together. An exception LibreOffice raises from the in-session or never-saved Reject All is reported as that outcome's failure. Accept All on a whole-paragraph op (`full`, `search`, `edit3`, `range`, `paragraph`, `list`) allows one leftover empty body paragraph per write-back, directly after the written block in the Accept All baseline (or at the end of the body); `plain`, `span`, header and footer allow none.

### Strict xfail table

Each operation (and `record_*` variant) has one `@native_test` (`test_roundtrip_{full,search,edit3,range,plain,paragraph,list,span,header,footer}_uno` and `test_roundtrip_record_*_uno`) that runs all applicable fixtures and reports all failures together. Known master gaps live in `XFAILS` keyed by `(fixture, op)` to a single finding id or plain-words reason; for `record_*` ops, `XFAILS` covers `Accept All` (and failures before verification), `REJECT_XFAILS` covers `Reject All` after an ODT reload, `SESSION_REJECT_XFAILS` is derived from `REJECT_XFAILS` minus ODT-only marks for `Reject All` in the same session after the ODT save, and `UNSAVED_REJECT_XFAILS` covers `Reject All` on a never-saved fresh copy. Accept All on those whole-paragraph ops allows one leftover empty body paragraph per write-back, directly after the written block in the Accept All baseline (or at the end of the body), so every remaining `record_*` row names one open failure. Each row also names a substring of its failure message, and a failure without it reports WRONG-XFAIL. Expected failures print `XFAIL`, while an unexpected pass (`XPASS`) or a mark sitting on an `n/a` op in any table fails so fix PRs remove resolved rows promptly.

### Visible and hidden changes

A strict comparison also reports changes no reader can see, such as the font size for Arabic text on an English sentence. `visible(snapshot(doc))` keeps only what shows on the page: text, list labels, spacing, alignment, colors, borders, pictures, shapes, charts, link targets, alt text, comments, notes, note settings and field results. It leaves out style names, unused style definitions, document metadata, outline levels, list ids, proofing languages, bookmarks, section names, protection flags and conditions, object names, keep-together and widow rules, and the copies of a character property for scripts the text does not use. Bold or slanted blanks, blanks at the end of a paragraph, and a no-break space in place of a space do not count either. The suite stays strict. When it fails, `RoundtripMismatchError.visible` lists the changes a reader would see.

## Ideas for later

### Open

- `[eng S many]` Run the 125 Word files again: the last count (9 files) used trial versions of the three fixes merged on December 24, and Writer's edit code has changed a lot since.

The two parts below hold a pass by hand that nobody has done yet, and the detailed backlog of the two suites.

### Headed LibreOffice pass on a real contract (brief only, not queued)

Not run as of Nov 28, 2026. Needs a headed LibreOffice with the current WriterAgent master installed, driven over MCP. First written for the Nov 24 audit; steps updated on Nov 28 for master `9bd6a6b49` and for the state the office works in.

#### Document

One real Word-origin contract of 100+ pages (`.docx`, saved by Word), with:

- merged-cell tables
- a TOC and cross-references
- numbered, justified clauses with direct formatting
- a header with a logo, a file-name field and "Page X of Y"
- another author's tracked changes, including a multi-paragraph deletion

Work on a copy. Unless a step says otherwise: the user's own Track Changes is **on** and review mode is **Off** (the default). For each step, note what happened, any error text, timings, and a screenshot if something looks wrong.

#### Steps

1. Full `get_content`, then open Edit > Track Changes > Manage, then close the document. Time the read. Check that bookmarks and the style of struck clauses are unchanged afterwards.
2. Replace one word in a clause that has bold, italic and a link, as a plain search replace. Compare formatting before and after, then Accept. Repeat with Track Changes off.
3. Replace a numbered, justified clause with `<p>` HTML, and another with a multi-item list. Compare numbering, alignment, indents and tabs. Then Accept, Reject and Undo, checking each. Check the next paragraph's page break.
4. Read the header and write the same content back. Check the logo, the file-name field and the page count.
5. In a merged-cell table: `table_set_cell` on a cell with pending changes, then delete a row and a column. Check Manage Changes and that refusals say what to do instead.
6. Replace-all on a term that also occurs inside a tracked deletion and inside another author's insertion. Check the count against what the user sees.
7. `apply_style` and `style_format_text` on a paragraph and on the whole document. Check Manage Changes, the result flags, and that one Undo reverts each.
8. Time `search`, `outline` and a heading rename with the redlines present. Check the TOC and cross-references still point at the right headings.
9. Save as `.docx`, close, reopen, and read again. Check the pending changes and what the review toolbar shows ([reviewable-agent-edits.md](../writer/reviewable-agent-edits.md), re-tag on load).
10. Switch review mode to Record and repeat steps 2, 3 and 5 once.

#### Output

Write the results to `chain-work/AUDIT-HEADED-PASS.results.md`: one section per step with what happened, timings, and any bug found. Do not queue fixes; Keith decides.

### Post-1.0 corpus and round-trip matrix backlog

- More corpus documents: first-page and left headers, landscape sections, text boxes.
- Round-trip suite: compare `roundtrip.snapshot` in the corpus suite's `_check_unchanged_writes` [3386]; opt in the six tests left out [3388]; move the remaining `@roundtrip` users onto `wide=True` and delete the other path [3487]; let xfail rows name the expected diff path [3488]; split the multi-feature Word fixtures by feature [3492]; an identity case for a direct `CharFontName` that matches a default font [3410]; a `full_document` test with a leading table followed by a heading [3596]; raw `RedlineStart` table check at `test_redlined_contract_uno.py:69` [3356].
- Round-trip matrix: flag a `REJECT_XFAILS` mark on a case that fails before verification [3755]; move the pin test to pytest if the conftest mocks allow [3756]; position-probe the `record_search`, `record_range` and corpus `record_paragraph` leftovers on a quiet machine [3968]; make the slot indices robust to accepted paragraph deletions in redlined corpus documents, then remove the `corpus_contract_docx/record_paragraph` row [4018]; rank on visible paragraph text instead of live `getString()` in `_accept_paragraph_index` [4031].
- No test drives the new from-paragraph-start branch with `target="anchor"` (the search test covers the same call site) [3978]; individual (not All) Accept and Reject on the split Delete redline of that shape is untested [3989].
- Add the DOCX reload variant to the round-trip matrix after the upstream fix reaches CI's LibreOffice [4087]; switch the `edit3` `_OLD_NOT_FOUND` rows from `getString()` anchors to "what you read" [4103].
- Re-label `word_content_controls_docx` / `record_paragraph` (session) when upstream fixes the ODT shift [4185]; add a third `execute` to the second-write table test [4205].
- Update `("comments_point_and_range", "record_plain")` mark's reason [4282]; remove ODT-store `reject` / `session` rows when LibreOffice fixes Hide/Show damage [4302]; update `start_value`/`record_full` row with `_REJECT_START_VALUE` [4314]; add a UNO row for range bookmark + comment + Reject on the import-before path [4309].
- Recheck `test_roundtrip_uno.py:1263` comment on `record_span` rows refusing because read HTML carries note markup [4378]; consider a field-kind column in roundtrip `outcome_state` [4380]; UNO test for recorded `full_document` write over the word cap with a field in each affix [4398].
