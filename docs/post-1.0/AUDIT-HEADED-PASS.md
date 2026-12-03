# Headed LibreOffice pass on a real contract (brief only, not queued)

Not run as of Nov 28, 2026. Needs a headed LibreOffice with the current WriterAgent master
installed, driven over MCP. First written for the Nov 24 audit; steps updated on Nov 28 for master
`9bd6a6b49` and for the state the office works in. Open bugs it may confirm are tracked in [writer.md](writer.md).

## Document

One real Word-origin contract of 100+ pages (`.docx`, saved by Word), with:

- merged-cell tables
- a TOC and cross-references
- numbered, justified clauses with direct formatting
- a header with a logo, a file-name field and "Page X of Y"
- another author's tracked changes, including a multi-paragraph deletion

Work on a copy. Unless a step says otherwise: the user's own Track Changes is **on** and review
mode is **Off** (the default). For each step, note what happened, any error text, timings, and a
screenshot if something looks wrong.

## Steps

1. Full `get_content`, then open Edit > Track Changes > Manage, then close the document. Time the
   read. Check that bookmarks and the style of struck clauses are unchanged afterwards.
2. Replace one word in a clause that has bold, italic and a link, as a plain search replace.
   Compare formatting before and after, then Accept. Repeat with Track Changes off.
3. Replace a numbered, justified clause with `<p>` HTML, and another with a multi-item list.
   Compare numbering, alignment, indents and tabs. Then Accept, Reject and Undo, checking each.
   Check the next paragraph's page break.
4. Read the header and write the same content back. Check the logo, the file-name field and the
   page count.
5. In a merged-cell table: `table_set_cell` on a cell with pending changes, then delete a row and
   a column. Check Manage Changes and that refusals say what to do instead.
6. Replace-all on a term that also occurs inside a tracked deletion and inside another author's
   insertion. Check the count against what the user sees.
7. `apply_style` and `style_format_text` on a paragraph and on the whole document. Check Manage
   Changes, the result flags, and that one Undo reverts each.
8. Time `search`, `outline` and a heading rename with the redlines present. Check the TOC and
   cross-references still point at the right headings.
9. Save as `.docx`, close, reopen, and read again. Check the pending changes and what the review
   toolbar shows ([writer.md](writer.md), re-tag on load).
10. Switch review mode to Record and repeat steps 2, 3 and 5 once.

## Output

Write the results to `chain-work/AUDIT-HEADED-PASS.results.md`: one section per step with what
happened, timings, and any bug found. Do not queue fixes; Keith decides.
