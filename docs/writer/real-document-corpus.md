# Writer Document Corpus UNO Suite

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
