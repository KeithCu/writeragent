# Writer list numbering (list-only)

This page locks **multi-level list** numbering after `apply_content`
HTML import. It is **not** Tools → Chapter Numbering (heading outline numbers).
Do not enable `ChapterNumberingRules` to exercise these paths. Chapter /
heading paint labels live on `writer_tree` as optional `chapter_number` —
see [chapter-numbering.md](chapter-numbering.md).

There is **no** `numbering_inspect` tool and no numbering specialized domain.
Tests and debug code read UNO paragraph properties (`NumberingStyleName`,
`NumberingLevel`, `ListId`, `ListLabelString`, `NumberingRules`) and
`get_content` XHTML directly.

## What HTML import does

Nested `<ol>` / `<ul>` via `apply_content` become real Writer lists
(StarWriter `HTML (StarWriter)` import):

| HTML | UNO |
|------|-----|
| Outer `<ol><li>` | `NumberingLevel=0`, shared `ListId` / `NumberingStyleName` |
| Nested `<ol><li>` | `NumberingLevel=1` (then `2`), same `ListId` |
| Body `<p>` after the list | no `NumberingStyleName` / `ListId` / `NumberingRules` |
| Second `<ol>` after that body para | **new** `ListId`, `ListLabelString` starts at `1.` again |

`ParaIsNumberingRestart` stays false on that second list. Restart is a new
list instance, not a restart flag on the first list.

A heading next to the list is only a **boundary**. Default Heading 2 has an
empty `NumberingStyleName` unless chapter numbering is turned on — this
project does not turn it on for these tests.

## Visible labels vs search

- `ListLabelString` and XHTML `Numbering_20_Symbols` spans show `1.` / `2.`.
  Nested levels are **not** hierarchical `1.2.3` with the default imported
  list style.
- Bullets export as `Bullet_20_Symbols` (`•`). `ListLabelString` on the
  bullet paragraph is empty; `NumberingType` at that level is `CHAR_SPECIAL`
  (6). Nested numbered children use `ARABIC` (4) and `1.`.
- Every StarWriter HTML import (`insert_html_fragment_at_cursor`) and plain-text
  derivation (`html_to_plain_text`, used by `old_content`, anchors, dry-run previews,
  and selection search) strips exported `odf2xhtml` list-label spans
  (`display:block;float:(left|right);min-width:...`, covering `Numbering_20_Symbols`,
  `Bullet_20_Symbols`, Word-origin `ListLabel_20_*`, and unclassed label spans),
  `odfLiEnd` markers, and the trailing NBSP that `body.xsl` emits after `odfLiEnd`
  (keeping the NBSP only when `odfLiEnd` directly follows a block start tag for an
  empty item) so read-then-edit matches item text and write-back keeps labels as list
  numbering without adding trailing spaces.
- List-item paragraphs in a full read also carry their `data-lo-style` and
  `data-lo-para` (resolved from the bare paragraph style class `odf2xhtml` emits on
  list `<p>` elements), with `odf2xhtml`'s list-indent `style="margin-(left|right):..."`
  stripped so write-back does not turn list indentation into direct `ParaLeftMargin`.
- Named list styles (such as `Numbering 123`, `Numbering abc`, `List 1`, or
  Word-origin `WWNum*` styles) are carried across read-then-write via `data-lo-list`
  (parsed from the flat-ODF sidecar, skipping automatic `L*` list styles and
  `Outline`) and re-applied as `NumberingStyleName` after HTML import. Interrupted
  lists without `data-lo-list-restart` continue numbering under the list style,
  while `data-lo-list-restart` (from FODT `text:start-value` or a subsequent
  non-continuing `<text:list>`) sets `ParaIsNumberingRestart` (and
  `NumberingStartValue` when greater than 1, or for any restart on an automatic
  list) on both named and automatic lists.
- In a full read (`scope='full'`) whose XHTML contains `<ol` or `<ul`, a live
  body-paragraph walk collects `ListParagraphMeta` (`NumberingStyleName`,
  `ListId`, `NumberingLevel`, `NumberingIsNumber`) (non-default lists keep their
  `ListId` through the scratch copy via `xml:id` on the first segment and
  `text:continue-list` on later ones, `txtparae.cxx:1078-1087` and
  `txtlists.cxx:225-231`; default-list ids are regenerated, so the live walk
  stays the direct source). Range and selection reads copy
  named numbering styles (cloning missing ones and syncing the source definition
  of built-in ones), copy each paragraph style's list style, and copy list state
  and direct numbering suppression onto the scratch document, and pass the
  window's live `ListParagraphMeta` to the XHTML post-processor, so `data-lo-list*`
  tokens survive range and selection reads as well as full reads. List items in
  table cells are the exception: a full read keeps their `<ol>`/`<ul>` without
  tokens, and a range or selection read that copies the table writes every
  list item in it as plain `<p>`. A selection inside one cell does carry the tokens.
  The tokens work as follows:
  - Named-style items outside their style's `DefaultListId` carry `data-lo-list-id`;
    omitting `data-lo-list-id` joins that style's default list, and an unknown
    `data-lo-list-id` starts a new list with that id.
  - Automatic-style list items (toolbar lists, `NumberingRules`, or `<ol>`/`<ul>`
    created by `apply_content`) carry `data-lo-list-id` without `data-lo-list`
    (never converted to a named style). Before a write clears paragraphs,
    `collect_auto_list_rules` snapshots `ListId -> NumberingStyleName` so write-back
    rejoins the existing internal automatic `SwNumRule` and preserves its format,
    bullets, and start value.
  - Nested items (`NumberingLevel > 0`) carry `data-lo-list-level` (0-based, `0..9`),
    so lifting an inner `<ol>`/`<ul>` and writing it back restores `NumberingLevel`
    instead of flattening sub-items to level 0. A table-cell list read omits that
    token, so write-back shifts later items that have no level token by the first
    item's kept level minus the nesting the parsed record already gives that first
    item when the written list is the only same-kind list (`first_block_layout`),
    including when the item count changes. With Track Changes off, an untracked
    rewrite of a pure same-kind list whose item count changes pairs the first
    leading list item with the first old item, the last leading list item with
    the last old item, and every item between them with the style and non-break
    properties all old interior items share (or, with no old interior item, the
    old last item's non-break properties with the old first item's bottom
    margin), stripping break and page-style properties after the first (so
    outer and interior spacing stays intact without moving item-specific
    overrides or affecting non-list paragraphs after the list or tracked edits).
    A level token on the first written
    item means the content states its levels, so a later item no deeper than
    that first item without a token is level 0 and is not shifted; deeper items
    without a token are still shifted.
  - Unnumbered list entries (`NumberingIsNumber=False`, including leading
    `text:list-header` entries) carry `data-lo-list-unnumbered="true"` and restore
    `NumberingIsNumber=False` on write-back. A list paragraph written without
    `data-lo-list-unnumbered` is numbered again — including a search, range, or
    whole-paragraph replace over an unnumbered entry, and an explicit
    `data-lo-list*` paragraph that StarWriter would treat as a continuation inside
    one `<li>`. Because UNO ignores `NumberingIsNumber=True`, the write clears and
    restores the paragraph's list (`NumberingRules=None` → `SwDoc::DelNumRules`),
    leaving a style-linked list paragraph with a direct `NumberingStyleName` of the
    same value; headings whose style is on an Outline level stay unnumbered because
    `DelNumRules` marks them not counted again. An unnumbered non-list paragraph in a
    numbered paragraph style (direct `NumberingStyleName=""`) — whether the style
    uses a named list style or `Outline` (chapter) numbering, such as a Word
    heading with `numId 0` — also emits `data-lo-list-unnumbered="true"` on the
    non-list paragraph across full, range, and selection reads and restores
    `NumberingStyleName=""` on write-back.
  - Table lists stay out of the token model; if the export has extra list items not
    seen by the body walk (such as lists in text frames or footnotes), the live-walk
    attributes are omitted for the whole read, while named/restarted unnumbered
    entries still keep `data-lo-list-unnumbered="true"` (inferred from `<text:list-header>`
    default-mode classes and continuation paragraphs in the same `<li>`) so editing
    them does not renumber the list.
- With Track Changes on, both whole-paragraph write-backs and partial-range block
  replaces that start mid-paragraph restore every struck paragraph's own style,
  list, level, and restart so pending numbering and a saved `.docx` reload + Reject
  All match the original numbering, and the import target keeps the replaced item's
  level and restart as an untracked write does; an untracked block replace that ends
  inside a list item also keeps that item's level and restart. Saved `.odt` is still
  limited by gap F1
  ([reviewable-agent-edits.md](reviewable-agent-edits.md#post-10--deferred-items)).
- Block inserts next to or after a list (`target='end'`, `target='beginning'`,
  `position='after'`, `position='before'`, and collapsed-selection block inserts)
  clear direct inherited numbering (`clear_direct_numbering`) on inserted paragraphs
  whose source block is not inside `<ol>`/`<ul>`/`<li>`, so appending `<p>`, plain
  text, or headings after a list does not number them while headings keep their
  paragraph style's own numbering (style-linked `NumberingStyleName` or `Outline`
  chapter numbering). Both block and inline HTML inserts at the start of a non-empty
  paragraph also keep that paragraph's numbering restart, start value, uncounted flag,
  and direct `ParaKeepTogether` / `ParaSplit` overrides on the target paragraph
  instead of letting `SwHTMLParser::CallParser`'s split move or clear them, both with
  Track Changes off and while Track Changes is recording (except the uncounted flag
  on block inserts before a paragraph that starts with bold text or a character
  style). With Track Changes off, inline markup at the start of a paragraph (including
  an empty paragraph) also keeps direct `BreakType`, `PageDescName`, and
  `PageNumberOffset` values, while block inserts that add a paragraph still move them
  onto the first added block. An insert before or after a paragraph, or at a caret
  inside text, whose content adds nothing (`<p></p>` or an HTML comment) returns
  before import, so it does not split the host paragraph or add an undo step.
- `search("1.")` and `search("1.2")` return **0**.
  LibreOffice `XSearchable` does not see generated list labels. Search the
  item **text** instead.
- Title-only `apply_content` search replace of that item text keeps
  `NumberingLevel` / `NumberingStyleName` / `ListId` on the paragraph.

`NumberingStyleName` and `ListId` are generated per import. Assert they are
non-empty and equal (or unequal) across items — never pin a literal id.

## Tests

[`tests/writer/test_numbering_lists_uno.py`](../../tests/writer/test_numbering_lists_uno.py)
builds the fixture in-process (`target='full_document'` HTML). It uses the
same `@with_native_doc` pattern as other
`apply_content` Writer UNO suites.

Notebook leftover-list leak checks stay in
[`tests/notebook/test_writer_importer_uno.py`](../../tests/notebook/test_writer_importer_uno.py)
([jupyter-notebook-import.md](jupyter-notebook-import.md)).

## Post-1.0 / deferred items

- A heading imported over a different list inherits that list's restart and level (`FU-WRITER-SMALL-1124F` row 2347).
- A list in a footnote or text frame turns off `data-lo-list*` for the whole read with no warning; the transformer could skip those items instead (LISTS-06, -07) [3367]. `parse_fodt_list_restarts` counts `text:list-item` while `_li_index` counts `<li>`; documents with `text:list-header` were not checked [3366].
- An explicit restart at 1 on a named list whose style starts above 1 is still wrong [3548].
- A selection write drops a paragraph-anchored frame in a list item (FRAMES-08) [3614].
- List write-back: node-level `Char*` is restored as hints, so the list-label font can differ [3726]; `CharComplexColor` theme links per portion [3727].
- `ListAutoFormat` needs a value-based capture and a `[]NamedValue` setter that filters `CharComplexColor` (CHARACTER-06) [3722].
- A search write cannot renumber an unnumbered list entry, because `NumberingIsNumber=True` is a no-op through UNO (`SetCursorPropertyValue`, `FN_UNO_IS_NUMBER`); needs a probe and a test on `ListLabelString` [4170].
- An unnumbered entry whose style is on an Outline level cannot be renumbered; factor the `exit_list` style re-apply into a helper [4319]. Check whether replacing a `Standard` list paragraph with `<p data-lo-list=…>` reads back as `Textbody` on HEAD [4320]. A leading unnumbered entry with no style name is not inferred [4324].
- Warning noise from paragraph-level font properties on Word-origin list items, if it shows up [3371].
