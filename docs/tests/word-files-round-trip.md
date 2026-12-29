# Word files: read-then-write round trips

An assistant that reads a Word file and sends the same words back should leave the file looking the same. These tests do exactly that with Writer's two main tools and compare the document before and after. They test WriterAgent's own reading and writing; LibreOffice is taken to be right, so whatever it changes when it opens a `.docx` doesn't count.

| Suite | Documents | When |
|---|---|---|
| [`test_word_files_uno.py`](../../tests/writer/test_word_files_uno.py) | a folder of real `.docx` files | by hand |
| [`test_corpus_uno.py`](../../tests/writer/test_corpus_uno.py) | six Word-style documents built in code | every pull request |
| [`test_roundtrip_uno.py`](../../tests/writer/test_roundtrip_uno.py) | about 80 small documents, one feature each | a short set on every pull request, all of it nightly (`nightly-uno.yml`) and with `make test-roundtrip` |

[Excel files](excel-files-round-trip.md) have the same test for Calc. [Document fuzzing](document-fuzzing.md) makes real edits, where something does change.

## How it works

1. LibreOffice opens a copy of the file, and `get_content` reads the document as HTML. `test_word_files_uno.py` first turns Track Changes off and brings fields and layout up to date, so cross-references and page numbers match before the read and after each write.
2. [`roundtrip.snapshot`](../../tests/writer/roundtrip.py) records the whole document: every paragraph with its style, list label, spacing and runs of formatted text (also inside a content control), tables with their cells and borders, pictures, shapes, frames, charts, headers, footers, notes, comments, fields, bookmarks, sections and page styles. Because `test_word_files_uno.py` takes its snapshot after `get_content`, it does not check changes made by the read itself (such as a chart changing size slightly).
3. `apply_content` writes that same HTML back: the whole document first, then up to eight paragraphs one at a time. They are the first of each kind, by place (body or table cell), style, list, alignment, mix of formatting, and tabs.
4. A second snapshot is compared with the first. `visible` keeps only what a reader can see, so a changed style name or a font for a script the text doesn't use is reported apart from a lost bold. `test_word_files_uno.py` leaves out links from colors to the document's theme.

`test_word_files_uno.py` also writes back each header and footer, and up to 60 table cells of a file, with the tools for those. Each cell is written as its text plus one letter, then as the original text, then compared, and both writes are undone. Cells are written 15 at a time, and one by one when a batch is not `same`. Page numbers count as equal there, because they follow the page that was laid out last.

### The APIs it exercises

| Direction | Tool | What runs underneath |
|---|---|---|
| Read | `get_content` | LibreOffice's XHTML export, then WriterAgent's own pass that puts back what the export leaves out: styles, list numbers, tabs, ruby, bookmarks, and formulas as TeX ([`html_export.py`](../../plugin/writer/html_export.py), [`xhtml_style_postprocess.py`](../../plugin/writer/xhtml_style_postprocess.py), [`math_mml_export.py`](../../plugin/writer/math/math_mml_export.py)) |
| Write | `apply_content` with `target="full_document"` | HTML import into the document, with styles, fields, bookmarks and formulas restored afterwards ([`html_import.py`](../../plugin/writer/html_import.py), [`html_import_styles.py`](../../plugin/writer/html_import_styles.py), [`math_mml_convert.py`](../../plugin/writer/math/math_mml_convert.py)) |
| Write | `apply_content` with `target="search"` | finding the old HTML in the document, then replacing that block and keeping its look ([`html_block_replace.py`](../../plugin/writer/html_block_replace.py), [`format_preserving_replace.py`](../../plugin/writer/format_preserving_replace.py)) |
| Both | `page_get_header_footer_text` and `page_set_header_footer_text` | the header or footer copied into a scratch document and exported from there, then the same HTML import into the region ([`range_copy.py`](../../plugin/writer/range_copy.py), [`html_replace.py`](../../plugin/writer/html_replace.py)) |
| Both | `table_get_cells` and `table_set_cell` | plain text only: the new text is compared with the old and just the changed words are written ([`tables.py`](../../plugin/writer/specialized/tables.py), [`format_preserving_replace.py`](../../plugin/writer/format_preserving_replace.py)) |

The suite of small documents also covers the other ways in and out: reading a range or the selection, replacing between two anchors, plain-text replace, and headers and footers (`page_get_header_footer_text` and `page_set_header_footer_text`). It can run each with Track Changes on, and then compares after Accept All and Reject All too. Its documents include formulas, ruby, right-to-left and Chinese text, content controls, nested tables, numbered headings and a contents list. Gaps that are known and not fixed stand in its `XFAILS` table with a reason, and a gap that closes fails the test until its row is removed.

The six built documents add checks on every read tool (none may change the document) and on one recorded edit, saved, reopened and rejected.

## The Word files

The real files are everyday documents saved by Microsoft Word, from seven public GitHub repositories. Files were left out if Word hadn't saved them last, if they had the same content as another, or if they had fewer than 8 paragraphs or 30 words. That leaves 227:

| Repository | Files | What they are |
|---|---|---|
| [goheather/contract-templates](https://github.com/goheather/contract-templates) | 108 | contracts, agreements and government forms |
| [usds/ditap-curriculum-update](https://github.com/usds/ditap-curriculum-update) | 38 | US government training papers |
| [SuffolkLITLab/template_docxs](https://github.com/SuffolkLITLab/template_docxs) | 25 | tenants' letters and forms, for repairs, leases and deposits |
| [open-agreements/open-agreements](https://github.com/open-agreements/open-agreements) | 24 | standard contracts (Common Paper, Bonterms) |
| [sayu-gtss/ISO-27001-2022-Toolkit](https://github.com/sayu-gtss/ISO-27001-2022-Toolkit) | 11 | security policies |
| [usds/techfar-hub](https://github.com/usds/techfar-hub) | 11 | procurement guides and templates |
| [GBLS/docassemble-MAEvictionDefense](https://github.com/GBLS/docassemble-MAEvictionDefense) | 10 | tenants' court papers |

What is in them: numbered or bulleted lists (148 files), tables (134), links (113), headers (107), several sections (83), fields such as page numbers (69), pictures (51), content controls (30), a contents list (25), comments (15), text boxes (11), footnotes (8), tracked changes (4) and formulas (3). A typical file has 128 paragraphs, and the longest has 13,000.

On December 27, 2026, in LibreOffice 26.8.3, all of them ran but the two longest, whose 13,000 paragraphs take too long to write back at once. 22 of 225 files (10%) showed a change a reader could see, nearly always in one spot: the size of a single blank, a link that turned blue and underlined, a double underline that became single. Those 22 and 20 of the others were run again after the test's handling of page numbers was changed, and each gave the same answer. On December 22, 125 files picked at random from nearly the same set ran while the problems found were being fixed; more than half showed a change at first, and 9 (7%) after the last fixes, with a test that still counted lost theme links and out-of-date fields as changes. Things the runs found that small made-up documents had missed:

- a paragraph in a table cell that came back with other spacing
- words that took the size of their style instead of their own
- lost small caps, tabs and blank paragraphs
- an edit that landed on another paragraph with almost the same words
- words that came back struck out, because a compare tool had left its "deleted" style under them

Writing the whole document back is refused for most real files, on purpose, because they have formatted tables that a rewrite could damage. The paragraph writes are the ones that say the most.

## Headers, footers and table cells

The first runs over the real files wrote back body text and a few cells. On December 28, 2026, the parts that Word files use most beside it had a run of their own on the same files, plus four more, in LibreOffice 26.8.3 with Track Changes off. The first run and the third are now part of `test_word_files_uno.py`. The edits came from throwaway scripts that are not in the repository.

| Run | Size |
|---|---|
| Each header and footer read and written back (`page_get_header_footer_text`, `page_set_header_footer_text`), then Undo | 624 in 226 files, 445 of them with content |
| Table cell paragraphs written back with `apply_content`, one of each kind, then Undo | 667 in 131 files |
| Cells written back with their own text (`table_get_cells`, `table_set_cell`), up to 60 in a file | 5,400 in 138 files. That write was a no-op: `table_set_cell` leaves a cell alone when it already holds the text. |
| One edit at a time, then Undo: a word, a line, a new text, bold or a color in a cell or header, rows and columns added and deleted | 1,050 in 137 files |
| Chains of 10 and 20 of the same edits, then saved as `.docx` and opened again, then undone step by step | 227 chains of up to 10, one a file, and 135 of up to 20 on files of up to 400 paragraphs: 3,900 edits, because files with few cells and no header end a chain early |
| Bold, italic, another word or more words on text that is a run of its own | 2,600 in 139 files |

The edits took their target anywhere in the file. What should come out was worked out from the snapshot before each edit, so damage beside the edit shows as well as a wrong result.

Writing back unchanged hurt more often in headers than in the body: 32 of 158 files with something in a header or footer showed a change. Things these runs found:

- lines after a link that came back underlined
- a header line that lost its tab stops when another line was added
- words added in a cell that took the look of Word's paragraph mark, such as bold or a yellow background
- a word that lost its underline, color or size when it was made bold, because the new word took its look from the words beside it
- sub-items of a list in a cell that moved up a level
- a footer written to a page style that no page uses

What to know for the next run:

- **Single edits found nearly everything.** The chains of 10 and 20 added LibreOffice's own bugs and mistakes in tried fixes. What mattered was the target: a word at the edge of a run, a list that starts one level down, a cell whose look stands on the paragraph.
- **Documents built in code miss what Word puts in.** Formatting on the paragraph mark, a font on every style and section page styles (`Converted1`) only came with real files. A tiny `.docx` written in the test shows the first.
- **Tried fixes ran on the same files.** That caught one that was right for the bug and wrong for other cells.
- **False alarms:** page numbers in headers, a header's shapes (listed once for each page that is laid out), a chart's missing subtitle that becomes an empty one, and column widths that differ by a hundredth of a millimeter after saving.

On December 28, 2026, in LibreOffice 26.8.3, a throwaway probe wrote each of seven cells as its text plus one letter, then the original, compared, and undid both. Plain text, bold text, two paragraphs, leading and trailing blanks, a tab, a sentence, and a paragraph with a line break all came back the same, and the line-break paragraph stayed one paragraph. When a cell's last run is one character, adding a letter gives that character the look of Word's paragraph mark (`w:pPr/w:rPr`). A Word cell whose runs were bold `Filled` and plain `4`, with a bold paragraph mark, came back as one bold `Filled4`; Undo restored it. That rewrite is a `known` line in the test: the last run was one character and only that character's look changed. The same happens for a cell holding just `A` with a bold mark. `Filled4` without a paragraph-mark look stays `same`. Number and formula cells compared `hidden` after the original was written back, and Undo restored them.

## Run it on your own files

```bash
WRITERAGENT_WORD_FILES=~/word-files make test-uno-full FILTER=tests/writer/test_word_files_uno.py
```

| Outcome | Meaning |
|---|---|
| `same` | Nothing changed. |
| `hidden` | Something changed, but nothing a reader can see. |
| `refused` | The tool turned the write down with a planned code, and nothing changed. A header or footer which reads as empty but holds a field, watermark, frame or shape is also counted here, and is not written, because writing the empty read back would remove those objects. |
| `known` | The last run was one character and only that character's look changed. The line gives that reason and what the compare saw. |
| `VISIBLE` | A reader would see a change; the line says what. |
| `FAILED` | An error the tool did not plan for. |

The test fails on `VISIBLE` and `FAILED`. A field that shows the time, or a count of characters, can change by itself between the two snapshots, so a `VISIBLE` line about only such a field is a false alarm. Only copies are opened. Keep the files out of the repository unless their license allows it.

**Adding to the other suites.** A new small document is a `Case` in `test_roundtrip_uno.py`. A new built document is a builder in [`corpus_fixture.py`](../../tests/writer/corpus_fixture.py) and a test that calls `_check`. `@roundtrip` on any Writer test adds a whole-document round trip of the document it ends with.

## Ideas for later

Other pairs of tools that read something and write it back. None is as complex as the HTML with its formulas.

| Pair | Worth a round trip? |
|---|---|
| Formulas alone: TeX in, Writer formula, TeX out | **Yes.** Both directions are WriterAgent's own conversion, only 3 of the real files have formulas, and thousands of public TeX formulas could run without a document around them. |
| Slide text and speaker notes (`placeholder_get_text` / `placeholder_set_text`, `slide_get_notes` / `slide_set_notes`) on real PowerPoint files | **Yes.** They pass plain text, so formatting inside the text is what could get lost. |
| Settings: page style, paragraph style, notes, picture, frame, section, slide transition and slide footer, each with a tool that reads and one that sets | **Maybe, as one small test** that sends back every value the reader gives. The risk is rounding and units. |
| Comments, footnotes, bookmarks and document properties | **Hardly.** Short plain text with little to lose, and the fuzzer already edits them. |
| Shapes (`shape_get_summary`, `shape_upsert`) | **Hardly.** Position and size only; the fuzzer compares every shape after an edit. |

### Open

- `[fidelity S many]` A single blank changes size on a Word file round trip.
- `[eng S few]` `get_content` changes the size of a chart a little; find out where, and check reads on the real files.
- `[eng M many]` Round trips for formulas alone (TeX to a Writer formula and back) over a public set of TeX formulas.
- `[eng M many]` Edits on the real files that aim at the edges: the first and last word of a run, a list item one level down, a paragraph with a checkbox, the text beside a field. The fuzzer's `--files` picks its targets at random and seldom hits them.
- `[eng S many]` Text boxes, footnotes and content controls on the real files, written back with their own tools.
- `[fidelity S few]` A floating shape in a header of several lines hangs on the last line after a rewrite. The tool says so in a warning; it could go back to its own line.
- `[fidelity S few]` `table_manage_structure` says ok when a column is added next to a very narrow one and LibreOffice, finding no room, adds nothing.
- `[fidelity S few]` After a header is written, the blank after a page number is a no-break space, so a search for the words around it can miss.
- `[eng M many]` The same test for slide text and speaker notes over a folder of real PowerPoint files.
- `[eng S few]` One test that sends every value a settings reader returns (page style, paragraph style, notes, picture, frame, slide) to its setter and expects no change.
- `[eng S few]` More built documents: first-page and left headers, landscape sections and text boxes.
