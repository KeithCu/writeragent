# Writer chapter numbering (`chapter_number`)

Read-only v1: expose Writer’s **Tools → Chapter Numbering** paint label on
heading nodes. This is heading outline numbering — not HTML `<ol>` / `<ul>`
list markers. List numbering stays in [list-numbering.md](list-numbering.md).

Discussion: [github.com/KeithCu/writeragent/discussions/876](https://github.com/KeithCu/writeragent/discussions/876)

## What `writer_tree` emits

`TreeService.build_heading_tree` is a cache around `plugin.doc.text_helpers.build_heading_tree`
(one builder). Heading `text` stores visible text (`get_string_without_tracked_deletions`).
The builder reads paragraph `ListLabelString` for `OutlineLevel > 0` only:

```text
raw = str(para.getPropertyValue("ListLabelString") or "").rstrip(".")
# set chapter_number only when raw is non-empty
```

- **ON** (Suffix `""` or `"."`): nodes carry `chapter_number` (`"1"`, `"1.1"`,
  `"3.1"`). Trailing `.` is stripped so locators stay `chapter_number:3.1`.
- **OFF**: omit the key entirely. Do not emit `""`.
  `NumberingStyleName` can still be `"Outline"` — that is not an on/off signal.
- Heading `text` stays bare. The label is never written into body text.

Do **not** invent a number from outline depth, sibling order, or literal titles
such as `"DOCUMENT 7"`. LibreOffice already has the authoritative label.

## Heading numbers in `get_content`

Full, range, and selection reads replace the LibreOffice XHTML filter's
recounted heading numbers (`filter/source/xslt/odf2xhtml/export/xhtml/body.xsl`,
`calc-heading-number` for outline headings and `text:h` mode `list-item-children`
for list-numbered headings such as Word's `WWNum1` on `Heading 1`) with each
outline paragraph's live `ListLabelString` (both in the heading span text and in
the `a_<label>_<title>` id). Full reads collect live `HeadingLabel` entries from
body and table paragraphs via `html_export._heading_labels` when the exported
XHTML contains heading anchors; range and selection reads collect them during
`_copy_window_to_scratch` (and sync `NumberingStyleName` before `OutlineLevel`
in `range_copy._SYNCED_STYLE_PROPERTIES` so Word-style list-numbered headings
keep their `<hN>` tags in scratch copies) so scratch copies show live labels
rather than empty spans or a restarted recount.

`xhtml_style_postprocess.relabel_export_heading_numbers` matches both outline
anchors (`<hN><a id="a_..."><span>...</span></a>`, `min(OutlineLevel, 6) == N`)
and list-heading anchors (`<hN><span style="display:block;float:...">...</span><a id="a_...">`,
`NumberingLevel + 1 == N`) in document order against the next live heading of
the same kind (`is_list`) whose alphanumeric fold appears in either the anchor's
id title or its visible heading text (LibreOffice writes non-ASCII id characters
as `_`). Unnumbered list headers (`NumberingIsNumber=False`, `text:list-header`)
export through `create-heading-anchor2` and match as `is_list=False`. Anchors
with no body or table counterpart (such as headings inside text frames,
footnotes, or shapes) show an empty span and an `a__<title>` id rather than a
wrong filter recount. An exact fold match is preferred over containment: a
substring-only match yields to an unmatched later exact anchor at the same
level (so an earlier frame heading containing a body title does not steal its
number), and a stray containment-only live entry yields to a later exact live
entry. On a miss, the matcher skips a live entry only when it matches no
remaining anchor (preventing a single stray live heading from stalling every
later heading); an unmatched live entry that matches a later anchor pauses the
pointer until that anchor, so the live walk excludes tracked-deleted text,
struck tables, and empty-fold headings to stay aligned.

On HTML write-back, `html_import_prep.strip_export_heading_numbers` uses the
shared `EXPORT_HEADING_ANCHOR_RE`, `EXPORT_LIST_HEADING_ANCHOR_RE`, and
`export_heading_title_start` helpers to strip both outline and list-heading
relabelled anchors cleanly, leaving native numbering untouched. `heading_links.resolve_heading_links` accepts both
digit and non-digit label prefixes (such as `A.`, `(a)`, and `Article II.`) in
copied `#a_<label>_<title>` fragments while keeping unnumbered `#a__<title>`
fragments exact; when several headings fit a copied `#a_<label>_<title>` id, the
longest heading wins, and a tie stays ambiguous.

## Locators

| Locator | Meaning |
|---------|---------|
| `heading:1.2` | Sibling-ordinal path: 1st H1 → 2nd child. Handled by `TreeService.resolve_writer_locator`. |
| `chapter_number:3.1` | Exact match on the emitted `chapter_number` field. Handled by `TreeService.resolve_writer_locator`. |

`chapter_number:` flatten-matches the field. If Chapter Numbering is off or no
heading has that label, resolve raises a clear error. It does not fall back to
`heading:` ordinals. Both `heading:` and `chapter_number:` route through
`TreeService.resolve_writer_locator`.

## Cache freshness

`TreeService.build_heading_tree` caches per document. `_heading_tree_fingerprint`
is `CharacterCount`. Turning Chapter Numbering **ON/OFF** moves that count
(LibreOffice includes generated outline labels; body `getString()` does not),
so the fingerprint already rebuilds. A same-width rule change (`StartWith` 1→3)
does **not** move `CharacterCount`; freshness then depends on the document
modify listener emitting `document:cache_invalidated`. Covered by
`test_chapter_number_cache_refreshes_on_numbering_toggle_uno`.

TreeService's tree cache is the only navigation cache. ProximityService
flattens the tree it is handed on each call, so a rebuilt tree cannot
leave a stale flat list behind.

## Tests

Enable/disable Chapter Numbering in `@with_native_doc(..., reuse=False)` tests
with typed
`uno.invoke(..., replaceByIndex, uno.Any("[]com.sun.star.beans.PropertyValue", level))`
— see `tests/writer/chapter_numbering_fixtures.py`. `reuse=False` is required:
touched `ChapterNumberingRules` survive leftover Writer wipe and make Heading 2
`NumberingStyleName='Outline'`, which breaks the list-only suite. Do not fold
those fixtures into `tests/writer/test_numbering_lists_uno.py`.

## Post-1.0 / deferred items

- A chapter-numbered heading after a list loses its number on a full write-back (LISTS-05), not traced to a line [3498].
- Drop empty `<hN></hN>` slots from `headings` and `paragraph_count` (HEADINGS-09) [3562]. Chapter number and bookmarks in range reads (HEADINGS-15) [3483]. Check that a heading keeps its `_mcp_` id after a write-back [3513].
- The heading-anchor strip is not applied to header/footer writes or the scripting `insert_content_at_position` path [3234].
- A whitespace-only replacement repaints an outline link although the dry-run preview says it will not [2791].
- List headings at levels 7 to 10 are relabelled on read, but `strip_export_heading_numbers`, `_unwrap_list_heading_anchors` and the `_EXPORT_LIST_LABEL_RE` users handle `h1` to `h6` only, so write-back leaves `a_…` anchors [3772].
- List-numbered headings inside tables show no number on range and selection reads, because `_copy_cell_xtext` does not copy list state [3773].
- The chapter-numbering list-header case still renumbers on `full_document` and only warns `NUMBERING_LOST`; it needs its own read token [4220]. A child style that inherits Outline numbering without its own outline level gets no marker [4218]. Unnumbered Outline headings inside table cells get no marker [4219].
- Counter labels still ignore outline level, so a moved, renumbered heading can warn; number-style changes that keep the same value ("Chapter One" → "Chapter 1") are refused after a move, and ordinary words that begin with a counter character (`第一条件`) are still treated as a label; visit a paragraph once per link (`FU-HEADING-RENAME-4` rows 2336, 2337, 2501, 2502, 2504).
