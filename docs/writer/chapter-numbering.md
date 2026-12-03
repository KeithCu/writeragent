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
`calc-heading-number`) with each outline paragraph's live `ListLabelString`
(both in the heading anchor's `<span>` text and in the `a_<num>_<title>` id).
Full reads collect live `HeadingLabel` entries from body and table paragraphs
via `html_export._heading_labels` when the exported XHTML contains heading
anchors; range and selection reads collect them during
`_copy_window_to_scratch` so scratch copies show live labels rather than empty
spans or a default-template recount.

`xhtml_style_postprocess.relabel_export_heading_numbers` matches exported
`<hN><a id="a_..."><span>...</span></a>` anchors in document order against the
next live outline paragraph by checking that `min(OutlineLevel, 6) == N` and
that the live paragraph text's alphanumeric fold appears in either the anchor's
id title or its visible heading text (LibreOffice writes non-ASCII id characters
as `_`). Anchors with no body or table counterpart (such as headings inside text
frames, footnotes, or shapes) show an empty span and an `a__<title>` id rather
than a wrong filter recount. A substring-only match yields to a later exact
match at the same level so an earlier frame heading containing a body title does
not steal its number. On a miss, the matcher skips a live entry only when it
matches no remaining anchor (preventing a single stray live heading from stalling
every later heading); an unmatched live entry that matches a later anchor
pauses the pointer until that anchor, so the live walk excludes tracked-deleted
text, struck tables, empty-fold headings, and list-rule paragraphs to stay
aligned.

On HTML write-back, `html_import_styles.strip_export_heading_numbers` uses the
shared `EXPORT_HEADING_ANCHOR_RE` and `export_heading_title_start` helpers to
strip the relabelled anchor cleanly, leaving the heading's native outline
numbering untouched.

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
