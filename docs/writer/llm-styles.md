# Applying LibreOffice Styles with LLMs

When integrating Large Language Models (LLMs) with LibreOffice using WriterAgent, you can seamlessly apply existing LibreOffice document styles by instructing the AI to output specifically formatted HTML. This avoids the limitations of basic Markdown and gives the LLM full access to the rich styling of your template.

## How It Works

WriterAgent applies LLM-generated formatting by importing HTML fragments through LibreOffice's `HTML (StarWriter)` filter and applying `data-lo-style` tokens over UNO.

StarWriter HTML import ignores `class="Style Name"` on `<p>` and `<span>` (those fall back to `Text body`), so `class` is not mapped to document styles.

### Paragraph Styles

Use `data-lo-style` with the compact style token (the LibreOffice style name with spaces removed, as returned by `get_content`):

```html
<p data-lo-style="MyCustomTheme">This paragraph will take on the 'My Custom Theme' style.</p>
<p data-lo-style="WarningBox">This is an alert box!</p>
```

### Character Styles

StarWriter HTML import does not map `<span class="Style Name">` to LibreOffice character styles; use `apply_style` (with `family="CharacterStyles"`) or `style_format_text` for inline formatting.

### Built-in Styles

Standard HTML tags are also automatically mapped to their LibreOffice equivalents without needing specific class names:
* `<h1>`, `<h2>`, `<h3>` → **Heading 1**, **Heading 2**, **Heading 3**
* `<blockquote>` → **Quotations**
* `<ul>/<li>` → Standard List formatting

## The `data-lo-style` Convention (Agent Read/Write)

Agent writes use `data-lo-style`; reads and writes share this convention:

- **Read:** `get_content` exports via the `XHTML Writer File` filter and post-processes it. Each block (including list-item paragraphs in a full read) carries its named paragraph style as a **compact `data-lo-style` token = the LibreOffice style name with spaces removed** (`Heading 1` → `Heading1`, `Text body` → `Textbody`, `Caption` → `Caption`, `Standard` → `Standard`). Use the tokens exactly as returned. The prompt steers headings to plain `<h1>`–`<h6>` (LibreOffice maps them to Heading 1–6 in `SwHTMLParser::NewHeading`) and `data-lo-style` to other named styles. Inline `style="..."` is reserved *exclusively* for direct character overrides (bold, italic, run colour, small caps as `font-variant:small-caps`, letter case as `text-transform`, and similar). Synthetic autostyle paragraphs (e.g. after an edit, where the StarWriter import bakes extra direct char props into the paragraph) have their real base style name recovered from a paired flat-ODF (`.fodt`) export (the autostyle's `style:parent-style-name`, which the XHTML export flattens away); only a genuinely unresolvable autostyle is emitted without a token. Optional parameter **`include_images`** (default `false`): when false, inline `data:image` base64 and linked picture `src` URLs are blanked; `include_images: true` returns them.
- **`data-lo-para`:** the same FODT sidecar also lists each automatic style's **own** properties — margins, indent, alignment (`text-align:start`/`end` on LibreOffice 26.2+, mapped to `left`/`right` on older versions), line-height, paragraph background (`background-color:`), whole-paragraph highlight/shading (`highlight:`/`char-background:`), paragraph-level font/size/weight/style, underline and letter spacing, and paragraph colour (`fo:color` → `color:`). Those are emitted as `data-lo-para="margin-left:3.25cm; font-size:12pt; color:#ff0000"`. Range and selection reads return tables whole when the range touches them. On write, `text-align`, all four margins, `text-indent`, `line-height`, and `background-color` round-trip on `full_document`, `beginning`, `end`, caret and `position='before'/'after'` block inserts, and header/footer writes (`page_set_header_footer_text`, which also applies `data-lo-style`), as well as whole-paragraph `selection` and `search` replacements (with Track Changes on or off); `highlight` and `char-background` also round-trip on those targets when no imported run in the paragraph carries its own background or highlight (otherwise they arrive in `warnings` so inner runs are not flattened). Paragraph-level `font-family`, `font-size`, `font-weight`, `font-style`, `color`, `letter-spacing`, and `text-decoration` (underline; any underline kind reads and writes as single) are imported as inline CSS on the block, so a span inside keeps its own value; a paragraph in a table cell shows them as inline `style`. Partial replacements and blocks inside `<table>` markup do not apply the rest of `data-lo-para`; what is not applied arrives in `warnings` as `Diagnostic` dicts with `code="PARA_PROPERTY_UNSUPPORTED"`. Character-level colour still appears on spans as inline `style`.
- **Wholly deleted paragraphs:** paragraphs completely covered by a pending tracked deletion are omitted from `get_content` HTML (just like struck runs and struck tables), while deleted paragraph breaks after live content stay joined (matching Accept All so writing back an unchanged read does not restore a deleted break). `document_length` and `scope='range'` offsets still count `\n` breaks for all paragraphs, and `tracked_changes` lists the pending deletions.
  - A paragraph whose text is struck but whose break is not is also omitted, although Accept All leaves it empty.
  - Header/footer reads (`xtext_to_content`) keep blank struck paragraphs. In a struck row, cells without text are not treated as struck.
  - For a deletion ending on a paragraph with only a paragraph-anchored image (`AA / [BB¶<img>] / CC`), the full read omits that paragraph while the range read keeps it (`para.getString()` is empty, while the image remains).
  - In a numbered list with a struck item, full reads omit the struck item while surviving items keep their pre-Accept numbers (e.g. `1.` and `3.` when item 2 is struck); range reads copy the list state of body paragraphs onto the scratch document and likewise omit struck items without splitting the surrounding list. List items inside table cells are the exception: range reads return them as plain `<p>` paragraphs without labels, because `_copy_cell_xtext` does not copy list state.
- **Write:** `apply_content` reads `data-lo-style` back, resolves the compact token to the real LibreOffice `ParaStyleName` (`Heading1` → `Heading 1`), applies the named style first, then layers any inline `style="..."` on top as direct overrides. An inline value counts even when it equals the default of the style the import first gives the paragraph, so `font-size:12pt` in a 17 pt title stays 12 pt. Each top or bottom margin that a block's `style="..."` names arrives, `0` and `0.5cm` included, and the side it leaves out takes the paragraph style's value. A new heading has LibreOffice's own heading style and that style's font size, even next to text with a size set on it; the font and color of that text still carry over. A heading that replaces a heading keeps the size. An empty block before a non-empty one makes no paragraph and takes no style slot. An unknown or ambiguous `data-lo-style` token falls back to `Standard` and emits a `STYLE_NOT_FOUND` or `AMBIGUOUS_NAME` warning (an unknown `data-lo-list` numbering style is likewise skipped with a `STYLE_NOT_FOUND` warning). **Named-style application happens when you rewrite the whole document (`target="full_document"`), on `beginning` / `end` inserts (after absorb prep), on caret and `position='before'/'after'` block inserts, and on `selection` / `search` replacements when the range covers whole paragraphs (with Track Changes on or off).** A selection ending at the next paragraph's start counts as whole paragraphs, and a whole-paragraph replace leaves no blank paragraph with Track Changes on or off, except that a recorded replace with no following paragraph break (end of text, before a table, section edge) leaves one trailing empty paragraph after Accept. Inline content (plain text or inline tags, no newline) that replaces a selection goes in place, in the host paragraph and keeping its paragraph style, with Track Changes on or off. Untracked caret and `position='before'/'after'` inline HTML inserts take the direct character look shared by the characters on either side of the caret (or of the single neighbour at a paragraph edge), matching a plain-text insert. On `target="full_document"`, the success result reports `paragraph_count` and `headings`. Before HTML import, a `full_document` replace drops direct formatting from the paragraph the import starts in and switches it to `Standard`: paragraph properties (margins, indent, alignment, background, keep-together and split, line spacing, contextual spacing, tab stops, the four borders, and direct numbering—keeping style and chapter numbering), direct `Char*` formatting, and the character style, and a post-import guard clears any style-borne character or paragraph attributes (`SwHTMLParser::CallParser`'s `GetParaAttr` set, including alignment, margins, line spacing, background fill, tab stops, widow/orphan, keep/split, and hyphenation) that `SwHTMLParser` stamped from the absorb style. Whole-paragraph `selection`/`search` replaces do the same when the first imported block changes block type or style (headings, multi-item lists, tables, or another `data-lo-style`); only the first block decides, so a later block naming another style does not force the reset, whereas plain text/`<p>` (or same-style) replacements keep the first paragraph's direct paragraph layout (the first paragraph keeps it; each later paragraph takes back the direct paragraph properties of the old paragraph at the same position when the write has as many blocks as it replaced and that block keeps the old style, and clears stamped target properties that the mapped paragraph lacked; header/footer writes use the same restore; the restore does not cover numbering), direct numbering (which is kept directly or restored separately), direct uniform font family/size, and language while resetting bold/color/character-style overrides (explicit `data-lo-para` wins over the kept layout in both modes, and inline paragraph properties in `style="..."` — margins, indent, line height, borders, and page breaks including `break-before: page` / `break-after: page` — win over the kept layout as well for the first block with Track Changes off (use `data-lo-para` when Track Changes is on; top and bottom margins win either way): margins, padding, and indents win only in `cm`, `mm`, `in`, `pt`, `pc`, or `px` (with `em`, `rem`, `%`, or `auto` the paragraph keeps its old value), `border-width` counts only together with `border-style` and padding only together with a border (otherwise the paragraph keeps its old border and spacing), inline CSS never removes an existing page break or page style (so `page-break-before:auto` leaves one in place), a replaced first paragraph keeps its old page break, so a different break belongs on the next paragraph as `page-break-before:always`, and on a later replaced paragraph asking for a different break than the existing one is refused; in multi-`<p>` replacements, only the first paragraph keeps direct numbering). In these whole-paragraph replaces a `<p>` that names no `data-lo-style` keeps the paragraph style of the old paragraph at its position (blocks past the last old paragraph take that one's style), and an `<li>` does the same when the old paragraph was in a list; without this the import would make it `Text body`, which has other spacing than a Word file's `Standard`. `get_content` names no style for paragraphs in table cells, so this is what keeps their look. A `<p>` in place of a heading becomes `Text body`, because the read gives headings an `<h1>`-`<h6>` tag. Imported paragraphs take any reset properties from their own style, from later `data-lo-para`, and from inline `style="..."` (or `lang="..."`). On `full_document`, language is kept only when every old non-table body paragraph shares the same language; bilingual or mixed-language documents do not stamp the first paragraph's language onto later paragraphs (unless the HTML sets `lang`). For whole-paragraph `selection`/`search` replaces, the first character's language is kept. In an untracked inline `search`, anchor, or `selection` replace of part of a paragraph, the new text starts from the character look shared by the replaced text: font, size, colour, highlight, background, shading and small caps always stay, and bold, italic, underline, strikethrough, character style, and superscript/subscript stay when `old_content` and the anchors are plain text. A `selection` has no `old_content`, so it follows the plain-text rule: to swap bold for italic, write `<i style="font-weight:normal">`; `text-decoration:none` and `font-style:normal` turn off underline, strikethrough, and direct italic. Character style and superscript/subscript stay on a `selection` replace (`font-style:normal` removes the italic of an `Emphasis` word while keeping the style name; `<sub>` turns superscript into subscript); use `search` with tagged `old_content` (such as `<em>two</em>` or `<sup>2</sup>`) to drop them. Where the replaced runs differ in one of those properties for the same script, the new text follows the text around it. When `old_content` or an anchor itself has HTML tags, those emphasis properties stay as the neighbouring runs leave them, so `<b>two</b>` replaced with `<i>two</i>` is italic when only part of a paragraph is replaced. What the new HTML says wins, such as another colour or `font-weight:normal`. Plain text next to a differently formatted run does not pick up that neighbour's look. A partial match skips named-style application and emits a structured `Diagnostic` in `warnings` (`STYLE_IGNORED_PARTIAL_MATCH`). For partial matches, the warning includes a `suggested_call` with the complete `apply_style(target='search', ...)` invocation to restyle the host paragraph; models should prefer executing `suggested_call` over re-deriving the call. Inline `style="..."` character overrides are honored on all targets.

```html
<!-- What get_content returns, and what the agent should write back: -->
<p data-lo-style="Heading1">Section title</p>
<p data-lo-style="Standard">A normal paragraph with a <span style="font-weight: bold">bold</span> word.</p>
```

Use the tokens exactly as returned by `get_content` (no spaces). This keeps documents using named styles instead of accreting raw inline formatting.

### v1 limitations and workarounds

Full design notes: [html-style-model-plan.md](html-style-model-plan.md#v1-limitations-shipped).

| Situation | What v1 does | What to do instead |
|-----------|--------------|-------------------|
| Whole-paragraph alignment, colour, or margins (not a named style) | Reported on **read** via `data-lo-para` (FODT automatic style; includes `color:` when `fo:color` is set). On **write**, `text-align`, all four margins, `text-indent`, `line-height`, `background-color`, and (when no inner run carries its own background) `highlight` / `char-background` round-trip on `full_document`, `beginning`, `end`, caret and `position='before'/'after'` block inserts, and header/footer writes (`page_set_header_footer_text`, which also applies `data-lo-style`), as well as whole-paragraph `selection` and `search` replacements (with Track Changes on or off). Paragraph-level `font-family`, `font-size`, `font-weight`, `font-style`, `color`, `letter-spacing`, and `text-decoration` (underline; any underline kind reads and writes as single) are imported as inline CSS on the block, and a paragraph in a table cell shows them as inline `style`. Table cells and partial replacements do not apply the rest of `data-lo-para`. Re-applying a style does **not** keep a quote indent (LibreOffice drops direct `Para*`) | DO: read `data-lo-para` to tell an indented or coloured quote from body text. `apply_style` defaults to house font/size winning (`clear_direct='style_props'`, including Asian/Complex slots); pass `clear_direct='none'` only to keep a hand-set font, or delegate `domain='styles'` with `style_format_text` (`reset=['CharFontName', ...]`) for a font-only reset; use inline `style` on **spans** for character-level exceptions. A warning with `capture_incomplete=True` means later runs were not read back, so the override dict may be short. A warning without it means some captured overrides could not be re-applied (the style still applied). |
| Change font, size, weight, colour, alignment or spacing of a run, a selection or the whole document without a named style | Direct `Char*` / `Para*` overrides shadow paragraph and character styles; `apply_style` (`clear_direct='style_props'`) clears size and paragraph layout too | Delegate `domain='styles'`, `style_format_text` (`properties` to set, `reset` to hand back to the style; `Para*` names cover whole paragraphs; `full_document` includes tables at the start of the document) |
| Styling content you insert at `search` / `selection` (partial matches) | `data-lo-style` is **not** applied (would restyle adjacent text) | The tool result returns a `Diagnostic` in `warnings` (`STYLE_IGNORED_PARTIAL_MATCH` with `suggested_call` when it is safe to replay (never for `target='selection'`)); prefer executing `suggested_call` to restyle |
| Table cell paragraph styles | Not exposed in agent HTML | Use `apply_style` on the cell text |
| Styling when undo is disabled (leftover `XUndoManager.lock()` from a macro or extension, `Undo/Steps` = 0, or no view) | `apply_style` and `style_format_text` refuse with `UNDO_UNAVAILABLE`, because an unrecorded style change cannot be undone | Save, close, and reopen the document; ensure `Undo/Steps` in LibreOffice's Expert Configuration is at least 1 |
| Protected or linked sections and protected table cells | `apply_style` and `style_format_text` refuse via `edit_lock` (`PROTECTED_SECTION`, `LINKED_SECTION`, `CELLS_PROTECTED`) on `selection`, `beginning`, `end`, and single `search` matches; `all_matches` skips locked matches and appends a note (refusing only when every match is locked). `target='full_document'` is exempted so whole-document styling still works when a document opens or closes with a protected TOC | Style outside the locked region with `target='search'`, or have the user unprotect it first |
| Large documents | Every full read exports twice (XHTML + flat ODF) | Prefer `scope=range`, `get_tree`, and `search` before `scope=full` |
| Generated list labels (`1.`, `•`) | XHTML keeps `Numbering_20_Symbols` / `Bullet_20_Symbols`; nested levels display as `1.` not `1.2.3`. `search("1.")` does not hit those labels | Search item **text**. List-only (not chapter numbering): [list-numbering.md](list-numbering.md) |
| Leading NBSP, space+NBSP, or whitespace-only paragraphs | XHTML exports `<text:s/>` and empty blocks with the same `&#160;` bytes as a real U+00A0, so on HTML write-back a leading NBSP or `a \xa0b` becomes an ordinary space and a single-space or NBSP-only paragraph becomes empty (ordinary leading spaces, multiple spaces, tabs, manual line breaks (also one that ends a paragraph, a paragraph holding only a line break, and a space after a line break), and trailing empty paragraphs round-trip; existing `\n`, `\t`, `\(` and `\[` are read as `&#92;` so write-back keeps them literal) | Keep mid-word NBSPs (which round-trip unchanged); avoid relying on a lone NBSP or space-only paragraph as layout |

**Post-v1:** a cached UNO paragraph-style index should remove the second full export on large docs and improve autostyle resolution. See the plan doc “Long-term” section.

## Strategies for Prompting

To reliably get the LLM to use your styles, you need to provide it with instructions and the names of the styles available in the current document. 

### 1. Dynamic Discovery via Tools

In newer versions of WriterAgent, the LLM has access to a `style_list()` tool. Calling `style_list()` with no family returns family names; pass `family="ParagraphStyles"`, `"CharacterStyles"`, or `"PageStyles"` to list styles in that family. You can instruct the agent in your prompt to first call this tool to learn what styles are available before writing its HTML formatting.

Note: `No Character Style` in the character styles list is only the `apply_style` clear token. Inspect and edit the root character style object as `Standard`.

**Pros:**
* Always accurate and up-to-date with whatever document the user is currently editing.
* Requires no manual configuration by the user when they switch between documents with different templates.

**Cons:**
* Requires an extra conversational roundtrip (tool call + tool response) before the LLM begins generating the content, which can introduce latency.
* Consumes additional tokens for the tool execution.

### 2. Providing Styles as Context

Another approach is to proactively inject the list of available document styles directly into the system prompt or context window sent to the LLM on every request.

**Pros:**
* **Saves a Roundtrip:** The LLM immediately has the styles it needs, removing the latency of a tool call.
* **Guarantees Awareness:** The LLM is less likely to hallucinate style names because the valid list is explicitly provided upfront.

**Cons:**
* **Context Token Usage:** Pushing the full list of styles (which can be quite long, depending on the template) into every prompt consumes context tokens. This might be inefficient for long documents or templates with dozens of custom styles.
* **Potential Clutter:** Built-in LibreOffice documents often contain many default styles that the user has no intention of using. Sending *all* of them might confuse the LLM or result in it choosing obscure defaults over user-created ones.

### The Hybrid Approach (Recommended)

A balanced solution is to use proactive context injection, but **filter the list of styles provided**. 

Instead of sending every available style, WriterAgent could:
1. Only inject styles that are currently *in use* within the document.
2. Only inject custom (user-defined) styles, excluding built-in LibreOffice defaults (`Standard`, `Heading 1`, etc.).
3. Allow the user to define a specific subset of "preferred styles" in their Settings that always get injected.

If the LLM needs a style outside of this injected "shortlist", it can rely on the dynamic `style_list()` tool as a fallback. 

## Example System Prompt Instruction

> *"When writing paragraphs, use `data-lo-style` tokens (e.g., `<p data-lo-style="WarningBox">`) matching the compact tokens in your context. Available preferred paragraph styles include: 'Warning Box' (`WarningBox`), 'Aside' (`Aside`), 'Code Block' (`CodeBlock`), and 'Appendix' (`Appendix`). For character styles or inline formatting, use `apply_style` or `style_format_text`."*

## Editing Styles Dynamically

WriterAgent also provides tools for the LLM to inspect and modify existing document styles directly.

### The `style_create` Tool

The LLM can create new styles from scratch, allowing for document-wide consistent formatting updates. This tool supports standard Paragraph and Character styles, as well as **Conditional Paragraph Styles**. `style_create` validates rules and properties before insertion; if any property or conditional rule is invalid, it returns `failed_properties` and does not insert the style into the document. Providing `conditional_rules` for a character style is an error.

**Tool Parameters:**
* `style_name`: The name of the new style.
* `family`: `ParagraphStyles` or `CharacterStyles`.
* `parent_style`: (Optional) The style to inherit from.
* `property_updates`: Initial font, margin, and color settings.
* `conditional_rules`: (Optional, ParagraphStyles only) Map contexts like `Table` or `Header` to other styles.

**Struct-valued properties** (`style_create`, `style_update`, and read by `style_get_info`): `ParaLineSpacing`, the border
properties (`Left/Right/Top/BottomBorder` and the `Char*` ones), `DropCapFormat` take an **object of
fields**, and `ParaTabStops` a **list** of them — e.g. `{"ParaLineSpacing": {"Mode": "prop",
"Height": 150}}` is 1.5 lines (`Mode` is `prop` / `minimum` / `leading` / `fix`; `Height` is a percent
for `prop`, 1/100 mm otherwise). `style_get_info` returns these struct properties as the same objects `style_update` accepts.
`CharPosture` is `0=None`, `1=Oblique`, `2=Italic`; `style_get_info` returns that integer.

### The `style_clone` Tool

Clones an existing style under a new name. `family` is `ParagraphStyles` (default), `CharacterStyles`, or `PageStyles`.

Paragraph and character clones share the source parent and copy only properties that style sets directly. Paragraph clones also copy `FollowStyle`. Each value is written with its UNO sequence type (`text_helpers.set_para_props`), so tab stops and the interop grab bags that hold Word theme fonts and colors are kept. A page clone copies direct page properties (not `FollowStyle` — a new page style already points at itself), then the header and footer content, including fields, and floating graphics anchored in those regions. Header and footer flow is copied inside the same document (paragraphs, tables, direct character and paragraph properties, and fields, including a page-number field's SubType, Offset, and NumberingType). The clone does not open a second Writer and does not export XHTML. Floating graphics are cloned in place with wrap, margins, and crop. The new style is not applied to a page. Apply that clone with `page_insert_break(page_style=<new name>, restart_page_number=1)` on the paragraph that should start the annex (or another integer from 1 to 32767). Omit `restart_page_number` to keep the current page sequence. The page sub-agent can call `style_list` and `style_clone` without switching to the styles domain.

**Tool Parameters:**
* `style`: Source style name.
* `new_style`: Name of the new style. Must not already exist.
* `family`: `ParagraphStyles`, `CharacterStyles`, or `PageStyles`.

### The `style_import` Tool

If the user has a preferred template file (.ott or .odt), the agent can import all its styles at once to ensure branding consistency. Styles load through the document's style families (`XStyleLoader` on `SwXStyleFamilies`): `overwrite=false` adds only missing styles, and `overwrite=true` replaces same-named styles. Only `.odt` and `.ott` files are accepted, and at least one style category must be enabled. Non-page imports run under `UndoLock` so LibreOffice does not record a no-op "Insert file" undo step; the result always warns that Undo does not revert imported styles. It also notes when loading page styles cleared earlier undo history. When overwriting page styles removes header or footer content, it names the page style, region, and what was lost: shortened text (table cells included), picture or other object names, or a table. A lost table is reported when the region holds fewer table cells than before. Pictures and objects are told apart by name, kind and size; for an axis with a relative size, or one that follows it, the relative size is compared instead of the laid-out size, so a margin change alone is not a loss. The height of a frame with automatic height and no minimum is not compared, because it is not saved.

**Tool Parameters:**
* `path`: Absolute filesystem path to an existing template file.
* `overwrite`: Whether to replace existing styles.
* `load_paragraph_styles`: (Default: True) Import text styles.
* `load_page_styles`: Import page layouts.
* *(Doc gap `FU-UNO-IMPORTS-3`: document `load_frame_styles` and `load_numbering_styles` parameters here.)*

### Setting Colors and Properties

When updating styles, the LLM sets underlying **LibreOffice UNO API properties**. The `style_update` and `style_create` tools support hex colors (like `#FF0000` or `FF0000`) and the values `-1`, `"automatic"`, or `"transparent"` for automatic or no fill (which are kept distinct from 24-bit RGB and not passed through `parse_color_to_uno_int`). Border `Color` fields accept the same forms. `ParaBackColor` is written as the UNO property `ParaBackColor` (hex, integer, or `-1` / `automatic` / `transparent`); on `style_format_text`, `ParaBackColor` sets each touched paragraph's `FillColor` and `FillStyle` directly so it persists on save and beats a style fill, and `transparent` / `-1` / `automatic` sets `FillStyle=NONE` to hide a style fill. `ParaAdjust` is `left` / `center` / `right` / `justify` — not `0/1/2/3` (those integers are hostile: `1` is right, `2` is justify). Reads may return `start` / `end` on LibreOffice 26.2+, and those words are accepted back on write (mapped to `left` / `right` on older LibreOffice). A misspelled style name gets a close-name hint. `before` / `after` echo the keys that were set. If `CharFontName` is not installed, the result warns that LibreOffice will substitute.

**Key Color Properties (CharacterStyles and ParagraphStyles):**
* `CharColor`: The main text color. Setting `CharColor` via `style_update`, `style_create`, or `style_format_text` also clears `CharColorTheme` (`-1`, batched into `setPropertyValues` in `style_format_text` and via `clear_complex_color` on styles) unless `CharColorTheme` is explicitly provided, so saved `.docx` files do not keep a stale `w:themeColor` attribute.
* `CharBackColor`: The background (highlight) color of the text.
* `CharUnderlineColor`: The color of the text underline.
* `ParaBackColor`: The paragraph background color.

**Example Tool Call:**
```json
{
  "style_name": "Heading 1",
  "family": "ParagraphStyles",
  "property_updates": {
    "CharColor": "#0055A4",
    "CharPosture": 2,
    "ParaBackColor": "transparent",
    "CharWeight": 150,
    "ParaTopMargin": 500,
    "ParaAdjust": "center"
  }
}
```

By leveraging `style_update`, the LLM can act as a fully autonomous designer, adjusting typography, spacing, and brand colors without the user having to manually edit LibreOffice style templates.
