# Writer Document Corpus and Identity UNO Suites

[`tests/writer/test_corpus_uno.py`](../../tests/writer/test_corpus_uno.py) exercises Writer tools against six generated Word-style (`.docx`) and flat ODF (`.fodt`) documents built by [`tests/writer/corpus_fixture.py`](../../tests/writer/corpus_fixture.py). The `.docx` files are modelled on WordprocessingML rather than saved by Word itself. Six documents run the four checks below; the seventh test reuses the contract builder with `struck_before_heading=True`.

## Documents

| Test | Format | Coverage |
|---|---|---|
| `test_corpus_contract_uno` | `.docx` | Two authors' redlines, numbered justified clauses, merged redlined table, TOC, header logo |
| `test_corpus_row_changes_uno` | `.docx` | Inserted and deleted table rows, format change (`w:rPrChange`), deleted paragraph break |
| `test_corpus_notes_uno` | `.docx` | Footnote, endnote, comment, bookmark cross-reference, content control, insertion |
| `test_corpus_letter_uno` | `.docx` | No tracked changes; letterhead table with logo in the header |
| `test_corpus_sections_uno` | `.fodt` | Protected and hidden text sections |
| `test_corpus_redlined_odf_uno` | `.fodt` | Benchmark contract (small): redlines in a merged table and a three-paragraph deletion |
| `test_corpus_read_keeps_struck_clause_before_heading_uno` | `.docx` | Struck clause with deleted paragraph mark before a heading (asserts body unchanged after `get_content`) |

## Checks per document

1. **Import shape (`_check_import`)**: verifies expected redlines (authors and types), body tables, document indexes, header images, footnotes, endnotes, comments, bookmarks, and section names/flags are present.
2. **Read tools (`_check_reads`)**: runs every registered Writer read tool declaring `TextDocument` (excluding view-moving/folder reads) and asserts all succeed and leave `_state` unchanged.
3. **Unchanged writes (`_check_unchanged_writes`)**: with Track Changes off, writes back `apply_content` (`target="search"`), refuses `apply_content` (`target="full_document"`) with `DOCUMENT_INDEX` when the document has an index or `PENDING_TRACKED_CHANGES` when redlines exist without an index, writes back header/footer and unredlined non-empty table cells, asserting `_state` is unchanged.
4. **Recorded edit + Reject All + save/reload (`_check_recorded_edit`)**: enables `RecordChanges`, applies one edit, asserts new redlines carry the recording author while earlier ones keep their author and type, saves to the document's format and reloads, checks counts match, and verifies `Reject All` matches rejecting on an unedited copy.

## Adding a document or read tool

- **New document**: add a builder and `CorpusDoc` constant in [`tests/writer/corpus_fixture.py`](../../tests/writer/corpus_fixture.py), then add a `@native_test` calling `_check(ctx, YOUR_DOC)` in [`tests/writer/test_corpus_uno.py`](../../tests/writer/test_corpus_uno.py).
- **New read tool**: `_read_calls` pulls from the live tool registry. Tools declaring `TextDocument` with no required parameters run automatically; tools with required parameters fail with `add arguments for read tool <name>` until listed in `_read_calls`'s `arguments` dict.

## Known gaps

- **F1 (live mutation on full `get_content`)**: closed — full reads of documents with pending deletions export a hidden copy written via `XMLOasisExporter` with `ShowChanges=True` (`_store_flat_odf_showing_changes` in `plugin/writer/html_export.py`), skipping the `SetRedlineFlags` hide/show switch on the live document. `test_corpus_read_keeps_struck_clause_before_heading_uno` now asserts the body is unchanged.
- **F2 (`shape_get_summary`)**: closed — `shape_get_summary` lists Writer pictures and frames without geometry.
- **F3 (header write-back with images)**: closed — the 256-character tag limit in `escape_prose_angle_brackets` no longer counts quoted values of real elements, so header logos and data-URI images import.
- **F4 (redlined table cells)**: closed — `table_set_cell` reports `old_text` as the visible text, writing back the visible text changes nothing, and a different text is refused with `MATCH_CROSSES_DELETION` while Track Changes is off.
- **F5 (`full_document` write-back)**: heading-number export anchors are stripped on import and empty-paragraph `\xa0` fillers are preserved via tokens, documents with any index refuse `full_document` with `DOCUMENT_INDEX`, and losing paragraph-level clause numbering emits a `NUMBERING_LOST` warning (the labels themselves still do not round-trip; `_check_unchanged_writes` uses `target="search"` for the unchanged write-back).
- **F6 (empty table cells with pictures)**: closed — `table_set_cell` with `""` on a picture-only cell changes nothing, and new text keeps the picture.
- **F7 (header logo spacing)**: closed — `xhtml_style_postprocess._space_after_inline_frame` converts the `\xa0` after any inline frame wrapper (`</span>`) back to a plain space on read so header logos and body inline images round-trip (a user-typed nbsp immediately after an inline image cannot be told apart and also becomes a space).

## Read-then-write identity suite

[`tests/writer/test_roundtrip_uno.py`](../../tests/writer/test_roundtrip_uno.py) checks that `get_content` followed by `apply_content` leaves a document structurally unchanged.

### Helper and entry points

[`tests/writer/roundtrip.py`](../../tests/writer/roundtrip.py) provides `snapshot(doc)` and two entry points:
- **`assert_roundtrip(ctx, doc, op="full")`**: snapshots *doc*, runs one or more read-then-write cycles for *op*, and raises `AssertionError` with the changed fields and the read HTML prefix if anything differs. Returns the number of write-backs run (0 when *op* does not apply).
- **`@roundtrip`**: decorator placed under `@with_native_doc("writer")` to assert a `full` round-trip on a test's final document state.

### Snapshot fields and normalisations

`snapshot(doc)` records `redlines` (`doc.getRedlines().getCount()`) and `body`:
- **Tables**: cell name and text pairs.
- **Paragraphs**: `text`, paragraph properties (`ParaStyleName`, `ParaAdjust`, `ParaLeftMargin`, `ParaRightMargin`, `ParaFirstLineIndent`, `ParaTopMargin`, `ParaBottomMargin`), list properties (`NumberingStyleName`, `NumberingLevel`, `ListLabelString`, `NumberingIsNumber`, `ParaIsNumberingRestart`), `list` (`ListId` mapped to order-of-first-appearance ordinal, or `None`), `runs` (adjacent `Text` portions with matching character properties merged; `Frame` expanded to object tuples; other non-text portions recorded by `TextPortionType`), and `anchored` content objects.

Normalisations:
- `ListId` is compared by order-of-first-appearance ordinal because write-backs generate new ids.
- Autostyle names (`P1`, `T1`) are not compared; effective paragraph and character properties are compared instead.
- `SoftPageBreak` portions are skipped because they depend on layout.
- `uno.Enum` values are compared by `.value`.

### Operations

- `full`: `get_content()` then `apply_content(target="full_document")`.
- `paragraph`: each non-empty body paragraph selected whole; `get_content(scope="selection")` then `apply_content(target="selection")`.
- `list`: each list (paragraphs sharing a `ListId`, excluding chapter `Outline` numbering) selected from first item to last.
- `span`: one selection from offset 1 of the first non-empty paragraph to 1 character before the end of the last.

### Strict xfail semantics

Each operation has one `@native_test` (`test_roundtrip_{full,paragraph,list,span}_uno`) that runs all cases and reports all failures together. Known master gaps carry strict `xfail` marks (per-case or operation-wide `_OP_XFAIL` for `span`): expected failures print `XFAIL`, while an unexpected pass fails (`XPASS ... remove the mark`) so fixed marks are removed promptly.

### Known-failing behaviours on HEAD

- `LIST_ITEMS`: list items are written back with style `Text body` and a trailing `\xa0`.
- `LIST_SELECTION`: a selection of several list items is written back with only the first item numbered.
- `SPLIT_TAIL`: a selection that ends inside a paragraph splits that paragraph.
- `HEADING_SPACING`: headings are written back with a different top and bottom margin.
- `IMAGE_SPACING`: a paragraph holding an image is written back with a 0.5 cm bottom margin.
- `FRAME_SPLIT`: a paragraph-anchored text frame is written back with an extra paragraph before its anchor.
- `AT_CHAR_SPLIT`: a selected paragraph holding a character-anchored image is written back with an extra empty paragraph.
- `STRIKE`: strikethrough is dropped on read.
- `SUPERSCRIPT`: superscript is dropped on read.
- `TAB`: a tab in unformatted text reads back as a no-break space.
- `PARA_WIDE_CHAR`: formatting over a whole paragraph reads back only in `data-lo-para`, which writes do not apply.
- `DOT_STYLE`: a style name with `.` reads back as a token that resolves to `Standard`.
- `ESCAPED_STYLE`: a style name with a character above U+00FF reads back as an `_XXXX_` token that resolves to `Standard`.
- `NON_ASCII_STYLE`: a style name with non-ASCII letters reads back without `data-lo-style`.
- `IMAGE_IN_ITEM`: a list item holding an image reads back without `data-lo-list` and is written as a new list.
- `ADJACENT_IDS`: adjacent lists with separate list ids are written back as one list.
- `STYLE_NUMBERING`: an item of a numbered paragraph style reads back as a list item without its style.
- `NUMBERING_OFF`: a paragraph whose numbered style has numbering switched off is written back numbered.
