# LibreOffice Writer Page API Reference

This document outlines the LibreOffice UNO API components used for advanced page layout in Writer, covering page styles, headers, footers, margins, and columns.

## Overview

In LibreOffice Writer, document layout is primarily controlled through **Page Styles** (`com.sun.star.style.PageStyle`). Unlike simple character or paragraph properties, page layout properties are applied to specific styles, which are then applied to the pages in the document.

The document's style families can be accessed via `doc.getStyleFamilies()`. The family for page styles is `"PageStyles"`.

To copy a page style (direct properties, header/footer content, and floating graphics) call `style_clone(style=..., new_style=..., family="PageStyles")`. That tool lives with the other style tools; the page sub-agent can call it, and `style_list(family="PageStyles")`, without switching domains. It does not assign the new style to a page. `FollowStyle` on the clone stays the clone's own name. That clone copies header and footer flow inside the same document, cloning graphics in place with wrap, margins, and crop and leaving out tracked deletions (including struck tables; a wholly struck region clones as empty). It does not use the XHTML round-trip described below. `page_get_header_footer_text` and `page_set_header_footer_text` still do.

## 1. Page Styles and Dimensions (`com.sun.star.style.PageStyle`)

### Services and Interfaces
- **Service:** `com.sun.star.style.PageStyle`
- **Interfaces:** `com.sun.star.beans.XPropertySet`

### Key Properties (Dimensions in 1/100th mm)
- **`Width`** (`int`): The width of the page.
- **`Height`** (`int`): The height of the page.
- **`IsLandscape`** (`bool`): Indicates if the page orientation is landscape. `page_set_style_properties` sets the `IsLandscape` flag only and does not swap dimensions; pass `width_mm` and `height_mm` to change dimensions (written after the flag).
- **`LeftMargin`**, **`RightMargin`**, **`TopMargin`**, **`BottomMargin`** (`int`): Page margins.
- **`BackColor`** (`int`): Page background color. `page_set_style_properties` accepts hex (`#FF0000`), color names, `rgb()`, `-1`/`transparent`/`none`/`automatic` (no fill), or an integer (written unchanged so transparency in the high byte is preserved).
- Note: `page_set_style_properties` reports `updated` when a later property throws, and those earlier properties stay applied.

### Python Example: Retrieving and Modifying Page Dimensions
```python
style_families = doc.getStyleFamilies()
page_styles = style_families.getByName("PageStyles")
default_style = page_styles.getByName("Standard") # or "Default Style" depending on locale/version

# Get properties
width = default_style.getPropertyValue("Width")
left_margin = default_style.getPropertyValue("LeftMargin")

# Set to Landscape A4
default_style.setPropertyValue("IsLandscape", True)
default_style.setPropertyValue("Width", 29700)  # 297mm
default_style.setPropertyValue("Height", 21000) # 210mm
```

## 2. Headers and Footers

Headers and footers are also controlled via the Page Style properties. Each page style has separate properties for turning headers/footers on and accessing their text objects.

### Key Properties
- **`HeaderIsOn`** / **`FooterIsOn`** (`bool`): Enables or disables the header/footer. `page_set_style_properties` with `header_is_on=false` / `footer_is_on=false` **refuses** if any *independent* matching region still holds text, fields, images, or tables (including content pending a tracked deletion; LibreOffice’s “delete header?” spirit — no silent disable). First/left variants that only *mirror* the shared region (`FirstIsShared` / `HeaderIsShared` / `FooterIsShared` is true) are not counted — Windows can still report leftover `getString()` on `HeaderTextFirst` after the shared header was cleared (GHA 35466498641). F5: disabling the region **clears** its content; the refuse exists so we do not silently wipe. Clear first with `page_set_header_footer_text(region=…, content='')`, then disable. When the region is already off, `content=''` is a no-op and leaves the undo stack alone. Enabling (`true`) is always allowed. There is no force-off flag. The region walkers always raise on a read failure; `page_get_header_footer_text` and the style clone treat an unreadable walk as empty, while the disable guard and `page_replace_header_footer_text` refuse.
- **`HeaderIsShared`** / **`FooterIsShared`** (`bool`): If true, the same header/footer is used for left and right pages.
- **`HeaderText`** / **`FooterText`** (`com.sun.star.text.XText`): The text object representing the header/footer content. This is a full text object, just like the main document body.
- **`HeaderIsDynamicHeight`** / **`FooterIsDynamicHeight`** (`bool`): When true, the region grows with its content. Needed when inserting a logo via `image_insert(target="header"|"footer"|"header_first"|"footer_first")` — without it a taller image keeps the fixed header height and spills into the body. WriterAgent enables this by default for header/footer image inserts (`auto_height`, also on `page_set_header_footer_text`).
- **`HeaderTextLeft`** / **`HeaderTextRight`** / **`FooterTextLeft`** / **`FooterTextRight`**: Used when left and right pages have different headers/footers (i.e., when `HeaderIsShared` is False).
- **`FirstIsShared`** (`bool`): If false, the first page has its own header/footer — the usual setup for a letterhead. Its content then lives in **`HeaderTextFirst`** / **`FooterTextFirst`**, which are separate text objects: `HeaderText` does not reach them.

These variants are exposed as the `region` values of `page_get_header_footer_text` / `page_set_header_footer_text`: `header`, `footer`, `header_first`, `footer_first`, `header_left`, `footer_left`. When the matching `*IsShared` flag is on, the variant mirrors the shared text: get still returns the shared text, while `page_set_header_footer_text` and `page_replace_header_footer_text` skip a mirror and do not write it. `page_get_style_properties` reports `first_is_shared`, and `page_set_style_properties` writes it. `style_get_info(family=PageStyles)` reads through the same `get_page_style_properties` function so the caller does not need a second tool hop. **Turn the header/footer on first** — `FirstIsShared` reads/writes as nothing while `HeaderIsOn` / `FooterIsOn` is false (so `copy_page_style` turns on enabled `HeaderIsOn` / `FooterIsOn` before copying direct properties and region text). The same goes for the header/footer measures (`HeaderHeight`, `HeaderBodyDistance`, `FooterHeight`, `FooterBodyDistance`) and sharing flags (`HeaderIsShared`, `FooterIsShared`): they are void while that header or footer is off, so `page_get_style_properties` reports them as `null`, not as a failure, and `page_set_style_properties` skips those settings with a warning in `warnings` (and refuses only when every setting passed is one that cannot apply; pass `header_is_on=true` / `footer_is_on=true` in the same call, or enable the region first; `first_is_shared` is allowed when either region is on). `page_set_style_properties` also skips properties whose current value already matches the requested one (comparing lengths in Writer's internal twips via `o3tl::convert`) so no-op calls do not clear the undo stack. `image_insert` uses the same names as `target` for `header`, `footer`, `header_first`, and `footer_first`. A first-page letterhead logo needs the header (or footer) on and `first_is_shared=false` set together first so `HeaderTextFirst` is its own text object; otherwise both `page_set_header_footer_text` (skips) and `image_insert` (refuses with `INVALID_PARAM`) avoid writing into the shared region. Shared `target=header` still writes `HeaderText`, which does not reach the first page when `FirstIsShared` is false. `page_set_style_properties`, `page_set_columns`, and `style_clone(family='PageStyles')` attach `PAGE_STYLE_UNDO_CLEARED_WARNING` via `flag_page_style_undo_cleared` when LibreOffice's `SwXPageStyle::SetPropertyValues_Impl` (`DelAllUndoObj`) empties an existing undo stack; a failed `page_set_header_footer_text` or header/footer `image_insert` does the same, while a successful one warns whenever it turned the region on or changed `auto_height` — even if the undo stack was empty — because Ctrl+Z cannot undo that change.

Images in a header/footer must be anchored **`AS_CHARACTER`** (in the text flow). A floating `AT_CHARACTER` image does not contribute to line height, so even with dynamic height the region may not grow. A header/footer `image_insert` loads the picture with `GraphicProvider` before turning the region on, so a missing or undecodable file leaves the region off and the undo stack intact. If the insert fails after the region was turned on, the region is turned back off.

Region membership (is this draw-page shape or search hit in *this* header `XText`?) uses [`uno_same`](../framework/uno-utilities.md) (`is` → `==`). PyUNO often returns distinct Python wrappers for the same UNO object, so bare `is` can miss a letterhead logo in `page_get_header_footer_text` metadata. That is a LibreOffice / PyUNO wrapper issue, not the debug UNO thread proxy. A false miss is still wrong for get/scan; historically it also made a wipe look safe.

### Reading and writing: shared body HTML pipeline

`getString()` cannot represent a letterhead — a logo is an empty line and a page-number field is its rendered digits. `page_get_header_footer_text` therefore exports the region's `XText` through the same XHTML + postprocess stack as `get_content` (`xtext_to_content` in `html_export.py`): copy the region into a hidden Writer body, then `document_to_content`. The copy walks portions (leaving out tracked deletions, joining paragraphs across deletions and keeping blank struck paragraphs as Accept All does while dropping a trailing struck paragraph left by a recorded rewrite, leaving out struck tables whether spanned by a deletion or deleted via Table > Delete Table while recording, and keeping logos that Accept All keeps), inserts each paragraph unformatted and then paints it with `paint_direct_formatting` (a new scratch paragraph starts with default character properties, so a line after a link is not underlined, and every run is compared with the copy after `CharStyleName` and `HyperLinkURL` so a link does not turn blue; `_COPIED_CHAR_PROPERTIES` applies those two names first, so a URL-only link on a field or a joined range read keeps its color and underline; automatic color comes back as black), clones anchored graphics where the portion walk meets them (including inside table cells, leaving out cell logos Accept All removes), and preserves original table and graphic names. The portion copy also copies paragraph styles the scratch document does not already have, so a header or footer custom style name is in the HTML. It does not select the live document: controller selection plus a transferable plus the XHTML export is the pattern that corrupted the heap (see `range_copy.copy_flow_into_xtext`). Fields appear as `<span title="page-number"/>` (and the other restored XHTML titles: `page-count`, `date`, `time`, `chapter`, `author-name`, `author-initials`, `file-name`, `title`, `subject`); `page-number` and `page-count` spans carry `data-numbering-type` when the field is not Arabic (e.g. `PAGE_DESCRIPTOR` for Word's plain `NUMPAGES`), and a span without it is written as Arabic; tables and `<img>` logos are in the HTML. `include_images` defaults to **true** so a letterhead is visible. The result still lists `images` / `fields` / `paragraph_count` as machine-readable extras: `fields`, `images`, and `paragraph_count` describe the region as Accept All would leave it (`fields` covers table cells; struck tables, struck fields, and struck logos are left out, while a struck logo still blocks turning the region off). A closed document reports `DOCUMENT_DISPOSED` from every page tool; `fields` and `images` are omitted, not partial, when the walk cannot be read. The full LibreOffice XHTML `title=` list and the restore subset live in `field_restore.py` next to `_FIELD_TITLE_TO_SERVICE`.

`page_set_header_footer_text` imports that HTML into the same `XText` via `replace_xtext_with_html` (`html_replace.py`) — StarWriter `insertDocumentFromURL`. Header and footer writes use the same pre-import prep as `apply_content` (`html_import.prep_import_html`), with math off. The region is cleared including tables (`SwXText.setString("")` when not recording or when the region starts or ends with a table, with explicit table removal first when not recording so the surviving paragraph's style is preserved for table-only writes; otherwise a text cursor clear while recording). Both untracked and recorded clears reset direct paragraph properties, direct character formatting (including direct language), and for non-empty content switch the absorb paragraph's style to `Standard` (with a post-import guard for any style-borne stamp) so leftover character size/weight or custom-style attributes from the old paragraphs do not stamp onto imported blocks (an empty clear keeps the style). When a paragraph keeps its style, direct paragraph properties (such as tab stops, margins, and widow/orphan settings) are restored via `host_paragraphs_from_elements` / `restore_host_para_props`, with explicit `data-lo-para` winning. Equal element counts pair by position; a different count pairs surviving lines by exact text first, then without digits inside a changed block, so adding or removing a header or footer line keeps the other lines' tab stops. When no line survives, the write is new text and no old layout comes back. Blank paragraphs pair only between those matched lines. When the old first line moves, it keeps layout such as tab stops and leaves its page style on the new first paragraph. When recording, any empty helper paragraph before a leading table is merged forward untracked, the import opens a fresh paragraph, any empty split-node paragraph before an imported leading table is dropped untracked, and any empty leftover afterward is dropped. A trailing table keeps its required following paragraph instead of leaving the region ending in a table. When Track Changes is recording on a header or footer whose content originally starts or ends with a table, Reject All leaves at most one blank paragraph at the top (original leading table) and one at the end (original trailing table) across repeated writes, inherent to `SwXText.setString`. Wrapped pictures keep their name, anchor type, placement, wrap, margins, crop, description, and link across writes (`image_placeholders.capture_region_images` / `restore_region_images`); data-less placeholders (`src=""`) are restored by name from the document or refused before anything changes. (While recording Track Changes, if a wrapped `AT_PARAGRAPH` image's paragraph — or an `AT_CHARACTER` image at the end of the last paragraph under a single-paragraph clear — survives the clear, the surviving original is kept and edits to that image's data, alt, or link in the same write are not applied.) The clear, import, and field restoration are wrapped in a document undo context: if any step fails, the action is undone so the previous fields and graphics are restored. If undo cannot be entered or rolled back, it reports a failure. Field spans in `HEADER_FIELD_SPECS` are restored as live UNO fields after import (the HTML filter drops the empty span). That includes fields inside tables in the region. If a field cannot be created or inserted, the write fails. It does not report success with a literal `[[WA-FIELD:…]]` left in the region. Field spans outside `HEADER_FIELD_SPECS` (such as `<span title="description">` or `<span title="user-defined">`) are refused with `FIELD_NOT_RESTORED` (pointing to `page_replace_header_footer_text`) before the region is turned on, its auto height is changed, or anything is cleared, so a refused write leaves the undo history intact. When non-empty content replaces a region holding live fields outside `HEADER_FIELD_SPECS`, `page_set_header_footer_text` attaches a `FIELD_NOT_RESTORED` warning naming those fields and pointing to `page_replace_header_footer_text`. Fields exported as a titled span (DocInfo Description/Custom) can only reach this warning when the content dropped their span, because a kept span is refused. With Track Changes off, User fields and GetReference cross-references (including a STYLEREF running heading) are exported as plain text; when that shown text is unchanged, the write puts the live field back, including a field in a table cell when the table count is unchanged and a STYLEREF switch (`ReferenceFieldFlags`) or language. Formatting in the new HTML wins over a restored field's saved formatting; saved values fill in what the HTML does not set. When the imported font name or underline style equals the saved one, the saved font family, pitch, and underline colour stay, including a font that is not installed. A semi-bold weight, oblique posture, or double strikethrough follow the HTML import, as they do for the plain text beside the field. Other fields exported as plain text (Input, InputUser, conditional-text, hidden-text) still lose the field: their text stays as plain text where the content kept it. With Track Changes off, a content control is put back when its span of the imported text is unchanged and nothing follows it in its paragraph; a control in a table cell is put back only when the table count is unchanged. Its writable properties, including dropdown `ListItems`, lock, and data binding, are copied onto the new control. With Track Changes off, every other control, including an empty one, is named in a `CONTROL_NOT_RESTORED` warning. LibreOffice Undo of a content-control insert leaves the control's end dummy character in the paragraph (`SwTextNode::InsertHint`, `sw/source/core/txtnode/thints.cxx:1601-1617`; `SwTextNode::DeleteAttributes`, `thints.cxx:1869-1875`), so putting back a control that does not end its paragraph would make Redo delete a following character. Restored page-number and other titled fields keep the placeholder run's character size, including `CharInteropGrabBag` and a character style. Header and footer table cells have the HTML import's 499 bottom margin cleared the same way as top-level paragraphs. After Undo then Redo of the write, a cell paragraph that holds a restored content control shows that margin again, from the same LibreOffice Undo bug; the next write clears it. A blank paragraph after a trailing table keeps its direct character size. Plain text is wrapped as a paragraph and still goes through import. `\n`/`\t` escapes expand only outside TeX and MathML, which stay literal text. Get the HTML, edit it, set it back — logos, tables, and fields stay live.

Watermarks, text frames, drawing shapes and charts anchored in the region are not in the HTML, so `page_set_header_footer_text` keeps the live ones. `region_shapes` (`range_copy.py`) returns each of them once, although LibreOffice's draw page lists a header or footer shape once for every page that shows it. It deletes the old text in small steps in front of a temporary last paragraph (`append_guard_paragraph` / `clear_whole_text_keeping_shapes` in `plugin/doc/text_helpers.py`), because LibreOffice deletes anchored shapes with a delete that covers the whole text (`IsDestroyFrameAnchoredAtChar`, `sw/source/core/undo/undobj.cxx`). With Track Changes off, after the import, each kept shape follows its paragraph's surviving text (paired with `host_para_props.pair_hosts_by_text`), keeping its character offset; when no text survives, or when the host line did not pair (still reported as `SHAPES_MOVED`), its original paragraph index is used when that index still exists. A text frame is moved with `attach` (`SwXFrame::attach` in `sw/source/core/unocore/unoframe.cxx`); LibreOffice's redo of `attach` restores the paragraph but not the character offset. A drawing shape is moved with `TextRange`; `SwXShape::setPropertyValue` for `TextRange` in `sw/source/core/unocore/unodraw.cxx` records no undo. The write records Undo and Redo of each such move. Undo must first return the shape to where the import left it, or reversing the import deletes it. Alignment is left unchanged. A `SHAPES_MOVED` warning names each shape whose anchor paragraph still changed, for example when the host paragraph was deleted, did not pair, or was replaced by a table. A shape positioned from the page, such as a watermark, does not move. When a shape would still be lost, the write is undone and refused with `OBJECT_IN_REPLACE_RANGE`: an inline (`AS_CHARACTER`) frame, a shape inside a table cell or between two form fields, or, while Track Changes is recording, a shape in a region with several paragraphs or a table, or one anchored inside the text (Accept All would delete it with the struck text). A region that holds both a content control, in-content metadata or a metadata field and such a shape is refused before anything is touched, because LibreOffice can crash when that object is cleared around the shape. Reject All on text written into an empty header also deletes the shapes anchored there; that is LibreOffice's own behaviour. `content=''` removes these shapes too, so the region can be turned off, and names them in a `SHAPES_REMOVED` warning. An `apply_content` search replace (HTML or plain text) whose match covers the whole text of a header, footer, body, cell or frame (one paragraph or several) adds the same temporary last paragraph (`guard_whole_text` / `drop_guard_paragraph` in `plugin/doc/text_helpers.py`) and clears multi-paragraph spans paragraph by paragraph (`clear_range_keeping_para_objects`), so `AT_PARAGRAPH` frames, text boxes and pictures anchored there stay even on multi-paragraph or empty replacements; on a whole-text HTML replace with Track Changes off, a carried text frame follows its wrapper, each other kept shape follows its paragraph's surviving text (the old position is used only when no text survives), including a shape positioned from the page because that paragraph decides which page it is on, a `SHAPES_MOVED` warning names a shape whose host paragraph did not survive, edited frame wrappers replace the old object rather than leaving duplicates (both on whole-text replaces and on partial HTML search or selection replaces, via `image_placeholders.dispose_rebuilt_frames`), and on a whole multi-paragraph HTML replace floating `AT_PARAGRAPH` pictures whose wrappers were dropped are deleted (and new `<img>` data does not leave a duplicate). A whole text containing a `TextSection` still loses its anchored objects, and while Track Changes is recording the guard is not used. Partial multi-paragraph HTML and anchor `apply_content` search replaces with Track Changes off keep uncarried `AT_PARAGRAPH` text frames and drawing shapes (`CustomShape` text boxes and shapes) through `image_placeholders.keep_placeholder_images(..., unshown_frames_range=...)`, matching the selection path without refusing or emitting a warning-only result (pictures and embedded objects remain unchanged on those HTML replaces; partial plain-text multi-paragraph shrinks and empty deletes use `clear_range_keeping_para_objects` like whole-text replaces, keeping all `AT_PARAGRAPH` objects including floating pictures and embedded objects on the surviving paragraph; frames and shapes in a `.docx` written by LibreOffice reload as `AT_CHARACTER` `CustomShape`s rather than `AT_PARAGRAPH`; when the full read carried the box wrapper, a host HTML replace keeps the live CustomShape, and an untracked search replace refuses with `OBJECT_IN_REPLACE_RANGE` when that box was edited or its wrapper is missing from the content (the box was left out of the read because it was unnamed, a repeated encoded id, or nested in a text frame, or the read was not a full read); recorded replaces drop boxes the content does not carry on Accept All).

With Track Changes off, `page_set_header_footer_text` also preserves each header or footer table's look per property group when the new HTML keeps the same table count and each paired table keeps its rows, columns, and cell names: table and cell borders and border distances, width, alignment (`HoriOrient`, `RelativeWidth`), column widths (`TableColumnSeparators`), table/row/cell background, margins, row heights, table name (except a name with a space or `.`, which `SwXTextTable::setName` refuses in `restore_table_names`), cell `WritingMode`/`IsProtected`, and cell paragraph styles and `ParaAdjust` (kept even when a cell gains or loses paragraphs: unchanged trailing paragraphs keep their own look, and other paragraphs match by position, clamping past the end). Explicit HTML requests win per group: new table, row, or cell backgrounds (`BackColor != -1`, with a table or row colour also clearing old cell fills beneath it), visible cell borders (per visible side, with a requested line also replacing the old line on the neighbouring cell's side of the same edge except in tables with merged cells or separate borders (`CollapsingBorders` false), or all four sides of every cell when the import draws a full grid — visible left, right, and bottom on every cell plus visible top on the first row, as `border='1'` produces), relative `%` table widths (`IsWidthRelative`), table centring (`HoriOrient == CENTER`), non-left cell alignments, top/bottom cell `valign` (`VertOrient != CENTER`), and repeating `<thead>` headers (`HeaderRowCount > 0`) are applied, while border removal, column widths, fixed table widths, `align='left'`, and `valign='middle'` in the HTML are not (so read-back HTML does not clobber the table). Tables containing a nested table or value/formula cells are refused before clearing with `OBJECT_IN_REPLACE_RANGE`; changing the table count or the shape of a formatted or visibly bordered table (`edit_locks.table_has_formatting` or any visible cell border) is undone and refused with `OBJECT_IN_REPLACE_RANGE` (pointing to `table_manage_structure` and `page_replace_header_footer_text`); `content=''` still clears the region.

The header and footer tools, the margin and column tools in the same file, and `image_insert` with a header or footer `target`, take an optional page style. When the caller omits it, they use `Standard` if a page uses that style (`isInUse()`), otherwise the style of the document's first page (`PageStyleName` of the first body element that has one: a paragraph, or a cursor in cell `A1` of a leading table). The result carries `style_name`, so the caller sees which style was used. A named style is used even when no page uses it; the header and footer tools and `image_insert` then put a `note` on the result saying that no page uses this style, so nothing shows, and listing the styles pages do use.

The write changes one page style. When the style written is in use and other page styles also lay out pages of the document (`isInUse()`), the result has a `note` naming those other styles.

`page_replace_header_footer_text` changes one substring in place (`old_content` / `content`, one pair per call, same shape as `apply_content` search-replace). It walks the region's paragraphs and table cells in reading order via `iter_xtext_paragraphs` (also reading content controls and metadata, while skipping struck text, so `occurrence` counts live matches only, including matches inside cells and nested tables) and selects with `goRight` from the `Text` portion holding the match's first character, on that portion's own `XText` so a cell match is edited in the cell. `all_matches` skips protected cells and number or formula cells and reports them; a single match there is refused. Protected cells use the same `CELLS_PROTECTED` message as the table tools. Number and formula cells are left for `table_set_cell`. It writes each match with the body's `record_preserve_replace` (`surgical_replace.py`), last match first, which narrows the write to the changed words, so unchanged words keep their formatting and links. Rewriting most of a match that mixes formats returns a warning, because the formatting may have shifted onto other words or been flattened. That function's refusals (`OBJECT_IN_REPLACE_RANGE`, for example emptying a whole bookmarked word) apply here too. When every match already reads as asked, the answer is `replaced_count: 0` with "No change needed". A page-number field and an `AT_PARAGRAPH` or `AS_CHARACTER` graphic stay; a match that runs across a control edge is refused. Call it again for a second change. It does not turn the region on. A `_first` or `_left` region that only mirrors the shared header or footer is skipped; edit `header` or `footer` instead. An image anchored `AT_CHARACTER` inside the match is refused, because a replace over that range can drop it. With Track Changes off, a match inside another author's pending tracked insertion is refused with `MATCH_IN_PENDING_INSERTION` and nothing is written, for one match or many. While changes are recorded, a cell match inside another author's pending table or row insertion is refused with `CELL_IN_PENDING_INSERTION` and nothing is written. With Track Changes off, replacing text in a cell recalculates Writer table formulas that read that cell, including on Undo and Redo. With undo locked it refuses with `UNDO_UNAVAILABLE` and writes nothing, for one match or many. Failures report `UNDO_UNAVAILABLE`, `ROLLBACK_FAILED`, or `UNDO_CONTEXT_LEAK`. Use `page_set_header_footer_text` when the whole region should be replaced.

### Python Example: Enabling and Writing to a Header
```python
# Prefer the page tools: get returns HTML, set imports it back.
# page_get_header_footer_text(region="header")
# page_set_header_footer_text(region="header", content="<p>My Document Header</p>")

# Low-level UNO equivalent of enabling the region (the tool does this):
default_style.setPropertyValue("HeaderIsOn", True)
header_text = default_style.getPropertyValue("HeaderText")
# Write via replace_xtext_with_html / page_set so logos, tables, and fields stay live.
```

## 3. Columns (`com.sun.star.text.TextColumns`)

Columns can be applied to Page Styles, Sections, or Text Frames. They are managed using the `com.sun.star.text.TextColumns` service.

### Services and Interfaces
- **Service:** `com.sun.star.text.TextColumns`
- **Struct:** `com.sun.star.text.TextColumn`
- **Interface:** `com.sun.star.text.XTextColumns`

### Key Properties & Methods
- `XTextColumns.getColumnCount()`: Returns the number of columns.
- `XTextColumns.setColumnCount(short)`: Sets the number of columns.
- `XTextColumns.getColumns()`: Returns a tuple of `TextColumn` structs.
- `XTextColumns.setColumns(tuple)`: Applies the configuration defined by a tuple of `TextColumn` structs.

### The `TextColumn` Struct
Each column configuration is represented by a `TextColumn` struct:
- **`Width`** (`int`): Relative width of the column (`page_get_columns` returns `width_unit: "relative"`).
- **`LeftMargin`** (`int`): Spacing to the left of the column (1/100th mm; reported in mm).
- **`RightMargin`** (`int`): Spacing to the right of the column (1/100th mm; reported in mm).

Setting `spacing_mm=0` in `page_set_columns` explicitly writes the inner margins to `0`, clearing any previous gap; omitting `spacing_mm` keeps the current column gap. `page_set_columns` accepts `column_count` 1–99 (matching the Columns dialog's 99-slot arrays) and `spacing_mm` as a finite number ≥ 0, and rejects anything else with `INVALID_PARAM` before touching the style.

### Python Example: Setting 2 Columns on a Page Style
```python
# Get current columns object
columns = default_style.getPropertyValue("TextColumns")

# Set to 2 columns
columns.setColumnCount(2)

# To add spacing (e.g., 5mm) between columns:
cols = list(columns.getColumns())
# First column right margin
cols[0].RightMargin = 250 # 2.5mm
# Second column left margin
cols[1].LeftMargin = 250 # 2.5mm

# Apply back
columns.setColumns(tuple(cols))
default_style.setPropertyValue("TextColumns", columns)
```

## 4. Paragraph and Page Breaks

While not strictly layout, forcing content onto a new page is often part of layout manipulation.

### Key Property
- **`BreakType`** (`com.sun.star.style.BreakType` enum): Applied to a paragraph to force a break before or after.
  - `PAGE_BEFORE`, `PAGE_AFTER`, `COLUMN_BEFORE`, `COLUMN_AFTER`, `NONE`.
- `page_insert_break(after_text=...)` puts the break on the element that follows the anchor's paragraph. When that is a table, `BreakType`, `PageDescName` and `PageNumberOffset` are set on the table itself (`gotoNextParagraph` would step over it), and the result message says the table starts the new page. A table that is a pending tracked deletion is skipped, and the break goes on the next live table or paragraph.
- A page break inside a table cell is rejected with an error and does not set `BreakType`.
- `page_insert_break` refuses a target paragraph or following table inside a protected or linked section (`PROTECTED_SECTION` / `LINKED_SECTION`). It accepts a paragraph inside an index (the index's own default protection does not block it, though a protected or linked section around the index still does), and LibreOffice keeps the break across updates only on the index's first paragraph.
- **`PageDescName`** (string): page style to use from this paragraph onward. `page_insert_break(page_style=...)` writes the name `resolve_page_style` accepted. An unknown name is an error and does not set `BreakType`. Setting `PageDescName` also requests a page break ([ParagraphProperties](https://api.libreoffice.org/docs/idl/ref/servicecom_1_1sun_1_1star_1_1style_1_1ParagraphProperties.html)); the tool still sets `BreakType` to `PAGE_BEFORE`.
- **`PageNumberOffset`** (short): new page number at that break. `page_insert_break(restart_page_number=N)` writes it only when `page_style` is set, and only for an integer `N` from 1 to 32767. Omitted means the current sequence continues. `0` is not written. `PageStyleName` is read-only and is not set.

### Python Example: Forcing a Page Break Before a Paragraph
```python
from com.sun.star.style.BreakType import PAGE_BEFORE

cursor = doc.getText().createTextCursor()
# ... move cursor to the paragraph that should start the new page ...
cursor.setPropertyValue("BreakType", PAGE_BEFORE)
cursor.setPropertyValue("PageDescName", "Annex")
cursor.setPropertyValue("PageNumberOffset", 1)
```

## 5. Comprehensive PageStyle Properties

A complete dump of all available properties for `com.sun.star.style.PageStyle`. Most are `long` measurements in 1/100th mm, `boolean`, `string`, or specific enum/struct types.

### Page Dimensions and Margins
* `Width`, `Height` (long): Absolute page size.
* `IsLandscape` (boolean): Page orientation.
* `LeftMargin`, `RightMargin`, `TopMargin`, `BottomMargin` (long): Distance from page edge to content.
* `GutterMargin` (long): Additional space for binding.

### Background and Fill Properties
Used to set the background color or image of the page itself.
* `BackColor` (long), `BackTransparent` (boolean)
* `FillStyle` (com.sun.star.drawing.FillStyle)
* `FillColor`, `FillColor2` (long)
* `FillBitmapURL`, `FillGradientName`, etc.

### Header/Footer
* `HeaderIsOn` / `FooterIsOn` (boolean): Master toggle.
* `HeaderIsShared` / `FooterIsShared` (boolean): If left and right pages share the same header.
* `HeaderHeight` / `FooterHeight` (long): Absolute height.
* `HeaderBodyDistance` / `FooterBodyDistance` (long): Spacing between header/footer and main text.
* `HeaderIsDynamicHeight` / `FooterIsDynamicHeight` (boolean): Auto-grow header/footer height.
* `HeaderText`, `HeaderTextLeft`, `HeaderTextRight` (com.sun.star.text.XText): The text objects for headers.
* Header/Footer backgrounds (`HeaderBackColor`, `HeaderFillStyle`, etc.) and borders (`HeaderLeftBorder`, etc.).

### Borders
* `TopBorder`, `BottomBorder`, `LeftBorder`, `RightBorder` (com.sun.star.table.BorderLine)
* `BorderDistance` (long): Distance from text to borders.

### Footnotes
Properties defining how footnotes are displayed at the bottom of the page.
* `FootnoteHeight` (long): Max height of footnote area.
* `FootnoteLineWeight` (short), `FootnoteLineStyle` (byte), `FootnoteLineColor` (long)
* `FootnoteLineRelativeWidth` (byte): Width as percentage of text area width.
* `FootnoteLineDistance` (long): Distance from text area.
* `FootnoteLineTextDistance` (long): Distance from separator line to footnote text.

### Grid (Asian Typography)
* `GridBaseHeight`, `GridBaseWidth` (long)
* `GridDisplay`, `GridSnapToChars` (boolean)
* `GridMode` (short)

### Miscellaneous
* `NumberingType` (short): Page numbering format (e.g., 0=CHARS_UPPER_LETTER, 1=CHARS_LOWER_LETTER, 2=ROMAN_UPPER, 3=ROMAN_LOWER, 4=ARABIC).
* `PageStyleLayout` (short): 0=ALL, 1=LEFT, 2=RIGHT, 3=MIRRORED.
* `RegisterParagraphStyle` (string): Register-true (line up lines of text on both sides of a page).

---

## 6. Watermarks

Text watermarks are driven through LibreOffice's own `.uno:Watermark` command (`plugin/writer/watermark.py`, `page` domain):

* **`page_get_watermark`**: Queries `.uno:Watermark` status (`SwDocShell::StateStyleSheet` → `SwEditShell::GetWatermark`) via `URLTransformer.parseStrict` (`SfxBaseController::queryDispatch` requires `.uno:` protocol) and a synchronous `XStatusListener` (`SfxDispatchController_Impl::addStatusListener` in `sfx2/source/control/unoctitm.cxx`). Returns `watermark` (`{"text", "font", "angle", "transparency", "color"}` with `angle` normalized via `% 360` because `edfcol.cxx` `lcl_GetAngle` returns `360` for `0°`, or `null` when `Text` is empty) and `picture_watermark` (whether any draw-page shape's name starts with `WordPictureWatermark`, `oox/source/export/vmlexport.cxx` `IsWaterMarkShape`).
* **`page_set_watermark`**: Validates inputs (`text`, `font`, `angle` `0..359`, `transparency` `0..100`, `color`), reads the current state so omitted fields preserve existing values (or LibreOffice defaults: `Liberation Sans`, `45`, `50`, `#c0c0c0` from `SfxWatermarkItem` in `sfx2/source/doc/watermarkitem.cxx`), dispatches `.uno:Watermark` (`SwDocShell::Execute` case `SID_WATERMARK` → `SwWrtShell::SetWatermark`), verifies the state changed, and disposes any `WordPictureWatermark*` shapes so DOCX export does not show both text and picture watermarks; on a verified removal (`text == ""`), it also disposes any `PowerPlusWaterMarkObject*` shapes still on the draw page and, when there was a watermark to remove, includes a `warning` that Undo will not restore it because LibreOffice clears the undo history; otherwise, when prior undo steps were cleared by the dispatch, attaches `PAGE_STYLE_UNDO_CLEARED_WARNING` via `flag_page_style_undo_cleared`; on a verified non-empty set, it copies the new text and look into any `PowerPlusWaterMarkObject*` shapes in inactive headers. Returns `style_unreviewed: true`.

### LibreOffice behaviour and quirks

* **Shape & DOCX/ODT round-trip**: `lcl_placeWatermarkInHeader` (`sw/source/core/edit/edfcol.cxx`) inserts a `fontwork-plain-text` shape named `PowerPlusWaterMarkObject…` anchored `AT_CHARACTER` in the header (`THROUGH` wrap, `Opaque=False`). Font size is fitted automatically to one line. VML export (`vmlexport.cxx`) round-trips text, font, angle, and color; transparency may drift by 1 on some values due to VML opacity rounding (50 round-trips exactly).
* **Headers forced on**: `SwEditShell::SetWatermark` turns on `HeaderIsOn` for every page style when setting a watermark; removal skips styles whose header is off and leaves on the headers that are on (`sw/source/core/edit/edfcol.cxx`).
* **Undo stack cleared**: `SwXPageStyle::SetPropertyValues_Impl` (`sw/source/core/unocore/unostyle.cxx`) calls `DelAllUndoObj()` on every page-style property write (`i64460`), so setting a watermark, or removing one from headers that are on, clears the undo history and cannot be wrapped in `WriterCompoundUndo`. When removal also disposes leftover copies, the tool clears the history itself (unless an undo context is open, in which case only a header-on dispatch marks the stack to clear on close; with every header off the deletions stay in that group), because each dispose records an undo entry (it does not lock undo, because with every header off the stack is not emptied and deleting frames unrecorded would leave dangling entries). Removing when every header is off and no copy exists leaves the history alone. Deleting a Word picture watermark stays undoable. `page_set_header_footer_text` and the header/footer `image_insert` write the region's on flag and auto height only when they differ, so writing into a header that is already set up keeps the history.
* **Read-only documents**: `SID_WATERMARK` has `ReadOnlyDoc = FALSE`. Both tools check `IsEnabled` and return `UNSUPPORTED` when disabled or when no controller/frame exists.
* **Inactive Word headers**: Word files can carry first-page and even-page headers that are switched off; LibreOffice keeps them as stashed formats (`SwPageDesc::StashFrameFormat`) that `SwXPageStyle::GetPropertyValues_Impl` (`unostyle.cxx`) falls back to the master header for while shared, so `SwEditShell::SetWatermark` cannot reach them. Stashed headers are written on DOCX export (`MSWordExportBase::SectionProperties` in `wrtw8sty.cxx`) and restored on unshare (`SwDoc::ChgPageDesc` in `docdesc.cxx`). `page_set_watermark(text="")` clears them by disposing remaining `PowerPlusWaterMarkObject*` shapes on the draw page and then clearing the undo history; setting non-empty text updates those copies in place, recognised by `getAnchor().getText()` being `None` (`sw/source/core/unocore/unoobj2.cxx` `sw::CreateParentXText`). An inactive header without a watermark does not get one, and the updated copy takes its size from an active copy, which may belong to a page style of another size.
