# PM & Development Plan: Semantic Style Models in HTML

**Status:** v1 **implemented** (read in [`html_export.py`](../../plugin/writer/html_export.py) / write in [`html_import_styles.py`](../../plugin/writer/html_import_styles.py) + [`xhtml_style_postprocess.py`](../../plugin/writer/xhtml_style_postprocess.py)). Post-v1 performance path documented below.

## Problem Statement

Currently, when the agent reads a Writer document via `get_content`, the extension flattens LibreOffice paragraph and character styles into computed inline CSS (e.g., `<p style="font-size: 10pt; font-style: italic">`).

This creates a significant gap in the agent's understanding:
1. **Loss of Semantic Context:** The agent cannot tell that a paragraph uses the `Caption` or `Heading 1` named style. It only sees the final visual properties.
2. **Indistinguishable Overrides:** The agent cannot differentiate between properties inherited from a named style and manual "direct overrides" applied by the user (e.g., highlighting a single word).
3. **Write-Path Degradation:** Because the agent only sees inline styles, it generates inline styles when writing back to the document via `apply_content`. This bypasses LibreOffice's style system and pollutes the document with hardcoded formatting.

While the original proposal to add a `get_paragraph_metadata` tool provides accurate data, it introduces overhead by forcing the agent to make secondary tool calls to inspect the document structure piecemeal.

## Proposed Solution (Product Management)

Instead of a separate diagnostic tool, we will **embed the LibreOffice style model directly into the HTML representation**.

We will achieve **Read/Write Symmetry**:
- **Read:** Paragraphs will include their named style as a custom data attribute (e.g., `<p data-lo-style="Caption">`). Values are **compact tokens with no spaces** (`Heading1`, `Textbody`, `Standard`) so models do not have to juggle LibreOffice spacing quirks. Inline `style="..."` attributes will be reserved *exclusively* for direct formatting overrides.
- **Write:** When the agent generates HTML, it uses the same compact tokens in `data-lo-style`. The extension resolves them back to real UNO `ParaStyleName` values (e.g. `Heading1` → `Heading 1`) before `setPropertyValue`, then applies any inline CSS as direct overrides on top.

**Benefits:**
- **Zero Tool-Call Overhead:** The agent gets the full semantic structure in a single read pass.
- **Native LLM Paradigm:** LLMs excel at understanding HTML where classes/attributes define the theme and inline styles define exceptions.
- **Cleaner Documents:** The agent naturally learns to apply named styles rather than raw formatting.

### End-to-end example (target shape)

**Before (today — StarWriter export):**
```html
<p style="font-size: 14pt; font-weight: bold">This is a <span style="font-weight: bold">bold</span> word.</p>
```

**After read path (XHTML + string post-process):**
```html
<p data-lo-style="Heading1">This is a <span style="font-weight: bold">bold</span> word.</p>
```

**Agent writes the same compact tokens back; write path resolves to UNO `ParaStyleName` + direct Char* overrides.**

---

## Architecture: short-term vs long-term

Two phases solve different problems. **v1** fixes read→write→read idempotency. **Post-v1** fixes cost on large documents.

### Short-term (v1 — implement now)

**Goal:** Correct `data-lo-style` tokens after StarWriter write, without changing the write filter.

| Layer | Choice |
|-------|--------|
| **Read body + char overrides** | `XHTML Writer File` export → [`xhtml_to_semantic_html()`](../../plugin/writer/xhtml_style_postprocess.py) in [`xhtml_style_postprocess.py`](../../plugin/writer/xhtml_style_postprocess.py) |
| **Read autostyle names when XHTML omits them** | Second export: **OpenDocument Text Flat XML** (`.fodt`); [`parse_fodt_autostyles()`](../../plugin/writer/xhtml_style_postprocess.py) builds a **`Pn → parent-style-name`** map; joined to XHTML by matching the `paragraph-Pn` class suffix (order-independent — no block-index alignment) |
| **Write** | Keep `HTML (StarWriter)` import + strip `data-lo-style` + UNO `apply_paragraph_style_preserving_direct_char` (`full_document`, `beginning`/`end` after absorb prep, and whole-paragraph `selection`/`search` replacements with Track Changes on or off; only partial matches skip apply) |

**Why flat ODF:** Probe B showed UNO still has `ParaStyleName = Caption` after write, but XHTML re-export emits autostyle `paragraph-P1` with no `.paragraph-Caption` rule — string-only XHTML post-process cannot recover the token. Flat ODF keeps `style:parent-style-name` on automatic styles; the autostyle name `Pn` is identical in both exports. Probe C ruled out symmetric **XHTML Writer File** import on write (0 body paragraphs inserted on test LO build).

**Entry points (v1):** [`document_to_content()`](../../plugin/writer/html_export.py) calls `_export_xhtml` + `_autostyle_maps`, then `xhtml_to_semantic_html(xhtml, parents)` (callers import export functions from `plugin.writer.html_export`). Write path in [`html_import.py`](../../plugin/writer/html_import.py): `extract_block_lo_styles` → StarWriter import → `apply_block_lo_styles`. Search text uses [`html_to_search_text`](../../plugin/framework/html_stripper.py) in `plugin.framework.html_stripper` (imported by `plugin/writer/html_import.py`), sharing the tag scanner with `escape_prose_angle_brackets`: `script` and `style` bodies drop through their end token as in `HTMLParser::GetNextRawToken` (`</style>`, `</head>`, or `<body>` for style), and `head` ends at a parsed `</head>` or `<body>` tag as in `HTMLParser::FilterToken`; the write path is still StarWriter.

**Write cost:** Consecutive same-target slots without `data-lo-list*` are restyled with one `apply_paragraph_style_preserving_direct_char` call per run, split at tables (cell paragraphs keep their style) and capped at `CAPTURE_PARA_LIMIT` paragraphs per run. Each `data-lo-style` token is resolved once per import call. `restore_host_para_props` writes each paragraph's restored properties with one `setPropertyValues` call (`text_helpers.set_para_props`).

**v1 cost:** Two full `storeToURL` exports on every `get_content(scope=full)` (XHTML + FODT). Acceptable for correctness; **not** the long-doc architecture.

**Explicitly out of scope for v1:**
- Custom full Flat ODF → HTML parser (would duplicate xmloff + odf2xhtml — ~7.5k lines XSL + ~158k lines xmloff; see feasibility notes in maintainer research)
- Symmetric XHTML import on write
- Per-paragraph UNO walk on every full read (see long-term exception below)

### Long-term (post-v1 — large documents)

**Goal:** Paragraph style metadata without serializing the whole document twice.

LibreOffice has **no filter** for “styles only.” Any `storeToURL` path (XHTML, FODT, StarWriter) runs full xmloff serialization. For book-length docs, dual export is wasteful when the agent only needs styles for the slice it is editing.

**Recommended shape:**

1. **Cached UNO paragraph style index** — one `text.createEnumeration()` pass per document revision: top-level block index → compact token via `ParaStyleName` + `compact_lo_style_name()`. Cache invalidated on `document:cache_invalidated` (same pattern as [`TreeService`](../../plugin/writer/tree.py)). Cost: O(paragraphs) RPC, **no filter pipeline**.
2. **Scoped HTML export** — agent uses `get_content(scope=range)` (existing [`_range_to_content_via_temp_doc`](../../plugin/writer/html_export.py) already copies `ParaStyleName` into temp docs, copying missing styles from the source document ancestors first). Merge styles from the index for that para range only.
3. **Navigation first** — `get_tree`, `search`, `nav_list_heading_children` before full reads ([`lo-dom-semantic-tree.md`](lo-dom-semantic-tree.md), [`../chat/multi-document-dev-plan.md`](../chat/multi-document-dev-plan.md)).

**Why UNO index is better than FODT sidecar for scale:** Probe B proved UNO `ParaStyleName` stays correct when XHTML export lies. The sidecar fixes the same gap via export strings (v1 purity bet); UNO is lighter and more authoritative for **paragraph names only**.

**What still needs export (no cheap shortcut):**
- Inline char overrides (`<span style="...">`) — XHTML export or heavy UNO text-portion walk
- Tables, lists, math, frames — agent HTML structure from filters today

**Optional later:** dedicated `get_paragraph_styles` tool; add `ParaStyleName` to heading nodes in the tree’s single enumeration pass.

**Migration:** Once a cached UNO paragraph-style index is proven on range reads, drop the second full FODT export on `scope=full` (or gate FODT to fallback-only when the index and XHTML disagree).

---

## Rejected Alternative: Hybrid Model-Walk (v1 full read)

A contributor explored reading `ParaStyleName` from the UNO model in lockstep with XHTML body blocks (one `getPropertyValue` per paragraph) to recover real style names when the export emits autostyle classes like `paragraph-P1` instead of `paragraph-Standard`.

**We reject per-paragraph UNO walks paired with every full `get_content` in v1** because:
- v1 bet is export-string normalization (XHTML + sidecar), not mixing UNO RPC with HTML block alignment on every read.
- Lockstep model-walk + XHTML body blocks reintroduces ordering fragility (tables, frames, lists).

**Long-term exception:** a **cached** UNO style index (one enumeration per doc revision, not per tool call) is the planned replacement for the FODT sidecar on large documents — see [Architecture: short-term vs long-term](#architecture-short-term-vs-long-term). That is not “walk the model for every paragraph on every read”; it is amortized metadata.

**v1 read path:** XHTML export + `xhtml_to_semantic_html` + optional FODT `Pn → parent` map for autostyle name recovery. Write path maps compact tokens back to UNO via the document style list.

---

## LO Export Naming Quirks

The same paragraph style appears under different names depending on where you look:

| Source | Example | Notes |
|--------|---------|-------|
| UNO `ParaStyleName` / `setPropertyValue` | `Heading 1` | Real style name in LibreOffice |
| Agent `data-lo-style` | `Heading1` | Compact token — **no spaces** |
| XHTML class suffix | `Heading_20_1` | ODF URL encoding (`_20_` → space before compacting) |
| XHTML autostyle class | `P1` | Synthetic automatic style; **not** a style name |

For round-trip, `data-lo-style` carries the **compact token** (`Heading1`), not the CSS class suffix and not the spaced UNO name. The extension translates compact ↔ UNO at the boundary.

---

## Phase 0: XHTML export shapes (background)

Probe fixtures: [`tests/writer/test_xhtml_style_postprocess.py`](../../tests/writer/test_xhtml_style_postprocess.py) (`REFERENCE_XHTML`). UNO coverage: [`tests/writer/test_content_style_model_uno.py`](../../tests/writer/test_content_style_model_uno.py).

See **Phase 0: Filter probe** at the bottom of this doc for the active probe workflow and decision gate.

### Observed behavior

| Case | Typical XHTML body class | `<style>` block | Post-process outcome |
|------|--------------------------|-----------------|----------------------|
| Default body (`Standard`) | `paragraph-Standard` **or** `paragraph-P1` (LO/version dependent) | Named and/or autostyle rules | Decode → compact → `data-lo-style="Standard"`, or fingerprint/omit for `P1` |
| `Heading 1` | `paragraph-Heading_20_1` | Named rule present | Decode → compact → `data-lo-style="Heading1"` |
| `Text body`, `Caption` | `paragraph-Text_20_body`, `paragraph-Caption`, etc. | Named rule present | Decode suffix → compact → `data-lo-style` (e.g. `Textbody`, `Caption`) |
| Char override (e.g. bold word) | `text-T1` on `<span>` | `.text-T1 { font-weight: bold; }` | Inline `style="font-weight: bold"` on span |
| Mixed doc | Mix of above per paragraph | Both `paragraph-*` and `text-*` rules | Per-paragraph rules below |
| Trailing empty paragraph | Extra `<p class="paragraph-Standard">&nbsp;</p>` | — | Filter empty/`&nbsp;`-only `<p>` from agent-facing output (optional but recommended) |

**Important:** Contributor probe saw `paragraph-P1` for `Standard`; WriterAgent dev LO export saw `paragraph-Standard` directly. **Implementation must handle both** — do not assume one LO behavior.

**Autostyle name recovery via flat ODF (implemented).** After an edit, the StarWriter HTML import bakes extra direct char props into the paragraph, so on re-export it is an autostyle (`paragraph-Pn`) whose CSS matches no named rule — the XHTML fingerprint then can't recover the name (the write→read round-trip would drop the token). Fix (two filters): export the document ALSO as flat ODF (`OpenDocument Text Flat XML`), which keeps `<style:style style:name="Pn" style:parent-style-name="...">`; the automatic style name `Pn` is identical to the XHTML `paragraph-Pn` class suffix, so a string-only `Pn → parent` map recovers the real style name (no model walk, no order alignment). The CSS fingerprint stays as a fallback when no FODT map is available.

### Autostyle decision table (locked from probe)

| Condition | String-only rule |
|-----------|------------------|
| Class suffix matches an encoded real style name in `ParagraphStyles` (including `_borderStart/_borderSides/_borderEnd` suffixes and non-ASCII names) | Look up the real name via `encode_css_style_suffix` → `data-lo-style` (exact name when compact form collides, else `compact_lo_style_name`) |
| Class is `paragraph-P*` and CSS matches **exactly one** named `paragraph-*` rule in the same export | Map to that rule's compact name |
| Class is `paragraph-P*` and no unique CSS match | **Omit** `data-lo-style`; write path treats missing attribute as default body style |
| Multiple named rules share the same CSS as the autostyle | Omit + debug log |

---

## Phase 1: Update the Read Path (`get_content`)

*Target files:* [`plugin/writer/html_export.py`](../../plugin/writer/html_export.py), new [`plugin/writer/xhtml_style_postprocess.py`](../../plugin/writer/xhtml_style_postprocess.py) (pure string/CSS — no UNO).

**Pipeline (order matters):**

1. **Export (read path only):** Switch `document_to_content()` / `_range_to_content_via_temp_doc()` from `HTML (StarWriter)` to `XHTML Writer File`. Keep `HTML (StarWriter)` for **import** until Phase 2 applies styles via UNO after insert.

1b. **Embedded and linked images (optional):** XHTML export inlines embedded graphics as `data:image/...;base64,...`. `get_content` accepts **`include_images`** (default `false`); when false, [`_normalize_picture_wrappers()`](../../plugin/writer/html_export.py) blanks linked picture wrapper `src` URLs before post-processing (and fills empty or title-only picture wrappers on every read) so each wrapper's `id` carries the picture through a write-back, and [`strip_embedded_image_data()`](../../plugin/writer/html_export.py) removes base64 payloads after post-processing. Pass `include_images: true` to include embedded bytes and linked picture URLs. Either way, [`shorten_outline_anchor_ids()`](../../plugin/writer/html_export.py) renames LibreOffice's heading outline anchors (`<a id="a__…">`) longer than 200 characters to `a__<crc32>`, together with any `href="#…"` that points to them. The export names those anchors after the heading text, and a picture anchored in the heading put its whole base64 into the id (40-65 KB per heading). On full reads (`scope="full"`), [`_restore_outline_hrefs()`](../../plugin/writer/html_export.py) writes each outline link's stored `#…|outline` URL back over the export's `#a_<link text>` href (picture links by picture name, text links when the counts agree).

2. **Parse `<style>` block:** Build `class → declaration` map for `.text-*` and `.paragraph-*`. Normalize whitespace for fingerprint comparison.

3. **Inline char autostyles:** Replace `class="text-T1"` (and other `text-*`) with `style="..."` from the map. Remove empty `class` on spans.

4. **Resolve named classes & XHTML ids via the filter name map:** Instead of regex-decoding filter escapes, encode the document's real UNO names (`ParagraphStyles`, `NumberingStyles`, `TextSections`, `Bookmarks`, `GraphicObjects`) with the LibreOffice filter rules (`encode_odf_style_name`, `encode_css_style_suffix`, `encode_xhtml_id`) and look exported suffixes/ids up in those maps. Colliding compact tokens (e.g. `Heading 1` beside literal `Heading1`) emit the exact UNO name so both round-trip; a data-less image placeholder (`src=""`) whose id matches more than one picture (e.g. `Pic 1` beside `Pic_1`) refuses cleanly instead of swapping pictures, whereas an image carrying its own data is inserted as a new image.

   ```python
   def encode_odf_style_name(name: str) -> str: ...  # mirrors xmluconv.cxx encodeStyleName
   def encode_css_style_suffix(name: str) -> str: ... # + body.xsl translate()
   def encode_xhtml_id(name: str) -> str: ...         # mirrors common/body.xsl sanitize-id + a_

   def compact_lo_style_name(uno_name: str) -> str:
       """Agent-facing token: no spaces (Heading 1 → Heading1)."""
       return uno_name.replace(" ", "")
   ```

   | XHTML class suffix | UNO name (internal) | `data-lo-style` |
   |--------------------|---------------------|-----------------|
   | `Standard` | `Standard` | `Standard` |
   | `Heading_20_1` | `Heading 1` | `Heading1` |
   | `Text_20_body` | `Text body` | `Textbody` |
   | `Caption` | `Caption` | `Caption` |
   | `P1` | — | See [Autostyle decision table](#autostyle-decision-table-locked-from-probe) |

5. **Transform paragraph tags:** For each paragraph block (`<p>`, `<h1>`–`<h6>`, `<li>`, `<blockquote>`, `<pre>`) with `class="paragraph-…"`: emit `data-lo-style="…"`, strip `paragraph-*` from `class`, drop empty `class`. NOTE: `<div>` is treated as a **transparent container** (not a styleable block) on both read and write — on write a plain `<div>` is not its own paragraph, so counting it as a style slot desyncs the positional apply. Exception: LibreOffice exports a paragraph that holds a frame (an image or text box) as `<div class="paragraph-X">`; that div IS one paragraph, so the read path gives it `data-lo-style` and the write path counts a `<div data-lo-style>` as a slot. An image comes back without data (`<div|span ... id="Name"><img src=""/></...>`); a text frame, text-bearing drawing shape, or floating formula comes back in its `draw:frame` wrapper (with `@draw:name` translated to an XHTML `id`, e.g. `Text Box 1` → `Text_Box_1`). `keep_placeholder_images` (`image_placeholders.py`) resolves frame, shape, and formula wrappers by translated ID (disambiguating repeated names by the replaced range, or leaving ambiguous wrappers unswapped; per-page layout copies of shapes in headers, footers, or repeated table heading rows count once), swaps unchanged wrappers (plain text plus formatting/style tag, ordered text-run, and `img` wrapper-id/`src` skeleton — where a blank written `src` matches the live picture for that wrapper id — and formula text, along with their height/`clear:both` divs) for markers before import (dropping unchanged page-anchored wrappers outright, while leaving wrappers whose inner text, formatting, pictures, or formula was edited to import normally), keeps and re-anchors surviving originals from the replaced range without duplicating them even across multi-paragraph rewrites, pastes a captured UNO transferable (or copies the picture) when the edit removed the original or copied a frame from outside the replaced range (refusing under Track Changes when copying a surviving frame into an existing paragraph not covered by an `Insert` redline, so Reject All cannot leave an un-rejectable copy behind), and fails closed if a deleted kept frame could not be captured (`could not be captured for restore`) or has no view controller (`Document view controller unavailable to restore kept frame`), or if content has an image it cannot keep. A non-collapsed `selection` write or partial multi-paragraph HTML/anchor `search` replace spanning two or more paragraphs with Track Changes off also keeps the `AT_PARAGRAPH` text frames and drawing shapes (`CustomShape` text boxes and shapes) anchored in the replaced paragraphs that the content does not carry (selection and range reads never include text frames or drawing shapes, and full reads omit custom shapes that are unnamed, share an encoded XHTML id, or sit inside a text frame, as well as other drawing shapes with no text): each kept frame or shape is pasted back (restoring each manual `HoriOrientPosition`/`VertOrientPosition` axis whose orientation is `NONE`) or re-anchored (for drifted drawing shapes, by moving the original shape through its `TextRange` property with an undo entry for Redo, so connectors stay glued and z-order is kept) onto the written paragraph in the same position when the written element count matches, and otherwise onto the first written paragraph or the next paragraph when the write leaves no paragraph in the region, such as a table-only rewrite; a paragraph that a block write only touches at its edge (selection starting at that paragraph's end or ending at its start) keeps its frames where they are, and objects the view cannot select, as well as pictures and embedded objects, are unchanged (whole-text HTML search replaces continue to use `guard_whole_text` / `clear_range_keeping_para_objects`, plain-text multi-paragraph shrinks and empty deletes always clear stepwise with `clear_range_keeping_para_objects` so all `AT_PARAGRAPH` objects including floating pictures and embedded objects stay on the surviving paragraph, and frames or shapes in a `.docx` written by LibreOffice reload as `AT_CHARACTER` `CustomShape`s rather than `AT_PARAGRAPH`; when the full read carried the box wrapper, a host HTML replace keeps the live CustomShape, and an untracked search replace refuses with `OBJECT_IN_REPLACE_RANGE` when that box was edited or its wrapper is missing from the content (the box was left out of the read because it was unnamed, a repeated encoded id, or nested in a text frame, or the read was not a full read); recorded replaces drop boxes the content does not carry on Accept All). While Track Changes is recording, any `selection` or range replace (`target_range` / `unshown_frames_range`) also carries uncarried `AT_PARAGRAPH` text frames and drawing shapes on paragraphs covered whole by the range by injecting temporary write-side markers (`wa<nonce>sfr<k>`) into the matching new block (using `html_import_styles.block_slot_insert_offsets`, clamped to the last block, or into the first table cell's first paragraph when the content is table-only, and shifted to paragraph end by `_move_at_paragraph_markers`) so `_restore_image_placeholders` pastes a copy inside the write's `Insert` redline when `_deleted_by_the_edit` sees Accept All would delete the original (recorded `full_document` has no `target_range` and relies on full-read frame wrappers). Any remaining `draw:text-box` div (such as a newly authored or edited frame) is skipped by `_BlockLoStyleExtractor` like `<table>` so frame paragraphs do not steal body slots, and `field_restore.find_tokens` / `field_restore.first_remaining_token` walk `model.getTextFrames()` (with an end-of-import check in `finish_html_import` running under undo rollback). The end-of-import check matches every `[[WA-<KIND>:<nonce>…]]` token except math (placed afterwards by `place_formulas`), and `model` is required on both walkers so tokens inside frames are reached.

6. **Strip boilerplate:** Existing `strip_html_boilerplate()` returns `<body>` inner HTML only.

7. **Optional:** Drop empty trailing paragraphs (`&nbsp;` / whitespace-only) so the agent does not see ghost blocks.

### Phase 1b: Flat ODF autostyle parent map (v1 idempotency fix — implemented)

After probe C failed, v1 adds a second export on every read (full document and range-via-temp-doc):

1. **Second export:** Same document via filter `OpenDocument Text Flat XML` ([`_autostyle_maps()`](../../plugin/writer/html_export.py)). With pending deletions, both the flat-ODF and XHTML exports run on a hidden copy written by [`_store_flat_odf_showing_changes()`](../../plugin/writer/html_export.py) so the live document is never switched. Full reads decide from this flat-ODF export whether to rewrite and reload a hidden copy: [`simplify_drawings()`](../../plugin/writer/xhtml_style_postprocess.py) turns bare shapes with text into text frames and drops non-math OLE objects so only their preview image appears, [`show_hidden_sections()`](../../plugin/writer/xhtml_style_postprocess.py) reveals hidden sections, and [`expand_tracked_deletions()`](../../plugin/writer/xhtml_style_postprocess.py) expands tracked deletions. When no copy is needed, the map is parsed from the supplied sidecar; a failed flat-ODF export on a full read falls back to StarWriter. StarWriter fallback reads (full and range) mark every block tag with `data-lo-fallback="1"` and add an agent warning. [`is_legacy_fallback_html()`](../../plugin/writer/html_export.py) recognises that marker or StarWriter-only signatures inside a tag (`<sdfield>`, `sdfootnoteanc`/`sym` classes, `-western`/`-cjk`/`-ctl` classes), and `apply_content` refuses such HTML with `INVALID_PARAM` because the import cannot map those shapes back.
2. **Parse map:** [`parse_fodt_autostyles()`](../../plugin/writer/xhtml_style_postprocess.py) scans `style:style` elements with `style:family="paragraph"`; for automatic names matching `P\d+`, record `Pn → style:parent-style-name` (ODF-encoded parent names decoded at use).
3. **Join to XHTML:** In `_paragraph_token()`, when the block class is `paragraph-Pn`, look up `Pn` in the map and emit `compact_lo_style_name(decode(parent))`. **No block-index walk** — the join is by autostyle name only, so tables and nested structure cannot desync it.
4. **Fallback:** On range reads and on the hidden copy, if FODT export fails, map is `{}` and CSS fingerprint matching applies (same as pre-1b). If still ambiguous, omit `data-lo-style`.

FODT fixes probe B (write→read style **name** recovery). It does **not** replace XHTML for body markup or char overrides, and does **not** recover whole-paragraph direct overrides (see [v1 limitations](#v1-limitations-shipped)).

---

## Phase 2: Update the Write Path (`apply_content`)

*Target file:* [`plugin/writer/html_import.py`](../../plugin/writer/html_import.py) + [`plugin/writer/html_import_styles.py`](../../plugin/writer/html_import_styles.py)

StarWriter HTML import does not understand `data-lo-style`. Write path:

1. **Collect:** Scan block elements for `data-lo-style="…"` **in document order**; build a list of compact tokens (one entry per block tag, `None` when attribute absent). A block's first child block (`<blockquote><p>`, `<li><p>`) is the same Writer paragraph: it shares the parent's slot and its own style wins; later sibling blocks get their own slots. Counting both desynced every later style.

2. **Strip:** Remove `data-lo-style` attributes from HTML before `insertDocumentFromURL` (StarWriter filter unchanged).

3. **Import:** Existing HTML import path (`insert_mixed_or_plain_html`, etc.).

4. **Resolve & apply:** Only the imported paragraphs are styled: a cursor parked at the insert point ends up after the import, and the apply stops at the first paragraph that does not start before it. Leftover tokens used to style the text after the import — in review mode the old text a `full_document` had just deleted, whose Delete then became a Format change that "Accept all" kept. For each compact token, resolve to UNO `ParaStyleName` via document paragraph style list (exact match first, then match where `compact_lo_style_name(style_name) == token`). Call `apply_paragraph_style_preserving_direct_char(doc, cursor, uno_name)`. Reuse this helper — it already preserves direct Char* overrides when changing `ParaStyleName`. The apply is skipped when the paragraph's current `ParaStyleName` already equals the resolved name; re-applying only re-reads every portion.

5. **Overrides:** Inline `style="..."` on spans continues to map to direct character formatting (StarWriter import + preserve helper).

6. **Fallback:** Unknown style name → `Standard` (or skip apply and log).

**Review mode (`full_document`):** the deleted text stays in place, and an import at its start takes the first old paragraph's character formatting as direct formatting (an 18pt bold opening heading spread over the whole document). `replace_full_document` therefore opens an empty paragraph before the deleted text, imports there, and drops that paragraph if it is left over empty; after a trailing table the leftover is merged forward into the first deleted paragraph because stepping left would span the table (`SwCursor::IsSelOvr`). When the document opens or ends with a section, an untracked paragraph is inserted before the outermost leading section (carrying its page style and offset) or after the outermost trailing section so the recorded deletion starts and ends outside any section (`SwRangeRedline::HasValidRange`) and Accept removes those sections whole; Reject keeps those empty paragraphs. The fresh paragraph inherits direct `Para*` from the split (or, over a leading section, from the paragraph inserted before the section), so the reset runs on that absorb paragraph only; the deleted paragraph is not cleared. The reset clears direct `Char*` formatting (keeping the shared body language only when every non-table paragraph agrees, so monolingual documents keep their language while bilingual documents do not stamp the first paragraph's language onto later paragraphs), character styles, direct numbering (preserving chapter-numbering restarts for the same numbering rule), and switches the absorb paragraph's style to `Standard` via `drop_absorb_paragraph_props` so style-borne size/slant/colour/alignment do not stamp onto following blocks; a post-import guard (`clear_stamped_style_attrs`) also removes any remaining style-borne stamp (for example when `Standard` itself is customized or on non-empty targets). Without Track Changes, the paragraph, style, and numbering reset always runs on the one paragraph `setString("")` leaves; only the character reset moves before `setString("")` when the body is a single paragraph so Undo restores the old formatting, whereas with several paragraphs it runs after (because resetting a long document first doubles the delete cost), and `import_and_drop_leftover` drops the leftover empty paragraph. Whole-paragraph `search` and `selection` replaces (`_replace_whole_paragraphs`) keep the target paragraph's direct paragraph layout, direct numbering, direct uniform font family/size, and language when the first imported block is plain text/`<p>`, a same-kind list that is the only list in the content when every replaced paragraph is a non-heading list item or that list has a single item, or names the host's own style (except that a same-kind list followed by another list in the content still resets layout), while resetting direct `Char*` overrides such as bold/color; whether the absorb paragraph is reset (layout, style, and numbering via `drop_absorb_paragraph_props`) is decided by the first block alone (`html_import_styles.first_block_layout`), so when the first block qualifies, the first paragraph keeps its style and `restore_host_para_props` puts back its saved direct paragraph properties (`host_para_props.HOST_PARA_PROPERTIES`), with explicit `data-lo-para` winning. When layout is kept for a same-kind list, later items of that list also take the first item's `ListId` and `NumberingStyleName` so they stay in the same list instead of keeping `SwHTMLParser`'s automatic rule; an item naming another list in `data-lo-list-id`, or one whose bullet or number would change kind, keeps its imported list. A table-cell list read omits `data-lo-list-level`, so later items that have no level token are shifted by the first item's kept level minus the nesting the parsed record already gives that first item. A level token on the first item means the content states its levels, so an item no deeper than it without a token is level 0 and is not shifted; deeper items without a token are still shifted. On whole-paragraph replaces, `full_document`, header/footer writes (`replace_xtext_with_html`), and every paragraph a partial replace covers fully, each imported paragraph gets back the direct paragraph properties of the old paragraph at the same position (layout, tab stops, keep/split and widow/orphan settings, hyphenation, outline level, Asian typography, borders, page break, and page style, all driven from one shared `host_para_props` (`_STAMPED_PARA_PROPERTIES` / `ABSORB_PARA_PROPERTIES` / `HOST_PARA_PROPERTIES`) table) when the write made as many elements as it replaced and that paragraph kept its old style; a direct value equal to the paragraph style's own value is treated as not asked for by the content (clearing one property of a shared `SfxPoolItem` leaves its siblings direct at the style's value), so the old paragraph's value is still restored. Elements are counted from the first imported one, so an imported leading table takes the first old paragraph's slot, at the start of the document, after an old table, or mid-document (`elements_before_import` / `elements_in_span`). On whole-paragraph and partial writes (untracked or recorded), when the counts differ, the first imported paragraph takes the first old paragraph's properties. Every later paragraph is unmapped: it loses the stamped target attributes it did not ask for and shows its paragraph style's own values. An explicit `data-lo-para` still wins, and a partial write's rejoined tail keeps the end paragraph's format. A centered formula-only paragraph keeps its `ParaAdjust`, like a `data-lo-para` name. `full_document` and header/footer writes clear the region first and restore nothing on a count mismatch. Stamped direct attributes from the import target that the mapped host lacked are reset to default while preserving shared-item siblings and explicit `data-lo-para` overrides. Direct numbering is kept because it is never cleared when untracked or is restored by `restore_numbering` when recording (`restore_host_para_props` does not restore it), and style attributes stamped onto later blocks (all `GetParaAttr` paragraph attributes plus character style properties) are removed by `clear_stamped_style_attrs`. The HTML import creates a missing built-in style in web mode, so `insert_html_fragment_at_cursor` creates the `Heading N` styles the content's `<hN>` tags use before importing into the user's document. It also copies the direct font size at the insert point onto every new paragraph; `reset_copied_heading_size` removes it from new headings. A heading that replaces a heading keeps it: headings are paired in order, so as many new headings as the replace removed (`None` in `_host_styles`) keep it and any after those count as added. So does a heading after content that makes a paragraph without a block record (such as text before the first block), where the record can't be matched to its paragraph. After every block import, `clear_html_paragraph_space` resets the direct 0.5 cm bottom margin that `SwHTMLParser::AppendTextNode` / `AddParSpace` give a paragraph whose style has no bottom margin (Word headings), so imported paragraphs show their style's spacing; only imported paragraphs are walked (skipping a mid-paragraph host head) because Writer stores twips, so any 0.5 cm bottom margin also reads 499 and is reset; explicit `data-lo-para`, inline `style` top and bottom margins, and host restores are written afterwards and win. For `Heading 1`–`Heading 6` and `Text body`, it also resets direct zero left, right, and first-line indents written by StarWriter (`SwHTMLParser::InsertAttrs`, `SetTextCollAttrs`), while keeping indents declared in inline `style` (`inline_para_props`), the target paragraph's own direct zeros on the first imported paragraph, and anything written afterwards by `data-lo-para` or host restores. Headings, a second list, tables, and differently styled blocks reset direct paragraph formatting, style, and numbering just like `full_document` (via `drop_absorb_paragraph_props`). In a multi-`<p>` replacement on a directly numbered clause, only the first paragraph keeps the direct numbering rule (because `SwHTMLParser::SetTextCollAttrs` stamps `RES_PARATR_*` onto later paragraphs, not `RES_PARATR_NUMRULE`). When Track Changes is off, the character reset runs before deleting (so Undo restores character formatting) and any layout reset runs on the emptied paragraph; when recording, both run untracked on the fresh paragraph.

**Unstyled import target (`import_at_unstyled_target`):** `SwHTMLParser::CallParser` splits the target paragraph twice and `SetTextCollAttrs` stamps every character and paragraph attribute from the follow-of-follow style (`SwTextNode::MakeNewTextNode`) that differs from an imported block's own style; once a character attribute lands on the paragraph node, `SwpHints::BuildPortions` omits matching run hints so `clear_stamped_style_attrs` cannot separate explicit inline spans (such as `font-weight:normal` inside a bold heading) from the stamp, and properties outside `STAMPED_STYLE_PROPS` (underline, case map) leak onto later paragraphs. A target with text, with the cursor at its start (content put before a heading or title), has the same problem: the import begins in that paragraph and leaves out formatting its style already has, so bold in the new blocks is lost. When the cursor is collapsed at paragraph start and the style chain below sets any character property, `import_at_unstyled_target` (used by `insert_mixed_or_plain_html` and by header and footer writes in `replace_xtext_with_html`) temporarily parks the target in LibreOffice's built-in root style `"Paragraph style"` (`SwDoc::SwDoc`, `mpDfltTextFormatColl`) while preserving direct character and paragraph attributes (including gradient, hatch, bitmap — tile size excepted — and percentage-transparency backgrounds) untracked (`set_style_keeping_direct`). That root style carries no character formatting (Word `StyleSheetTable::applyDefaults` writes only paragraph defaults onto it), so nothing character-level is stamped; any direct root-style paragraph defaults not overridden on the cursor are captured by `_root_style_stamp` and cleared by `clear_stamped_style_attrs`. The style chain checked is the follow-of-follow style for an empty target (skipped when it restarts numbering) and the paragraph's own style for a target with text. Afterward, `_restore_unstyled_target` restores any paragraph still in `"Paragraph style"` to that style (or back to the host style if the import raises). A paragraph style change drops character formatting set on the whole paragraph, so `set_style_keeping_direct` writes it back on the paragraph and then each run's own values. It also drops a number turned off on the paragraph (an empty `NumberingStyleName`, Word `numId` 0) and the number's own formatting (`ListAutoFormat`), so both are written back for a target with text; without them later headings and clauses are renumbered, or a number loses its bold, size or colour, and Reject All cannot restore either. An empty target does not get them back, because the import starts in it and its first block would inherit them. When a replaced paragraph had numbering off, `restore_host_para_props` writes `NumberingStyleName` `""` back onto the imported paragraph in the same position if it kept that paragraph's style and the content did not ask for a list. LibreOffice's Redo of such a write does not bring `ListAutoFormat` back. Two numbered targets with text are not parked, and keep losing bold, because the style change damages their number: one at another list level than its style's outline level, and one with character formatting on the whole paragraph plus a character style or link.

**Hook points:** Named-style application runs on `replace_full_document` and on `insert_content_at_position` for `beginning` / `end` (after absorb prep so neighbor text is not restyled — `end` drops the leftover paragraph, absorbs an empty last paragraph when not recording, and keeps the previous paragraph's direct font; caret or `beginning` in an empty paragraph while recording opens a paragraph after it so Reject restores the empty paragraph's style, and when not recording block content at an empty paragraph takes its place; see UNO-verified notes in `html_insert._open_absorb_paragraph_at_end`), as well as whole-paragraph `selection` and `search` (`replace_single_range_with_content`) replacements with Track Changes on or off. A failed paragraph break at `end` raises; the import does not continue into the neighbor paragraph. Partial matches (not starting and ending on paragraph boundaries) skip style application and warn with `apply_style(target='search', old_content=...)`.

---

## Direct formatting on read

An autostyle's XHTML rule is flattened — base style and override merged, with no rule emitted for
the base at all — so the XHTML alone cannot say which values were hand-set. The flat-ODF sidecar
already exported for the `Pn -> parent` map holds the automatic style's **own** properties, which
are exactly the direct overrides. `parse_fodt_autostyles()` reads them from that
same export (no extra `storeToURL`) and `_rewrite_block` emits them as `data-lo-para`, e.g.
`<p data-lo-style="Standard" data-lo-para="margin-left:3.25cm; font-size:12pt">`.

Geometry (margins, indent, alignment, line height), the paragraph-level font, and paragraph
colour (`fo:color` → `color`) are reported: a `.docx` reused as a model carries its font as a
whole-paragraph override, which is what makes an applied style look like it did nothing.
Run colour also appears on spans as inline `style`. Nothing is reported when the sidecar is
unavailable, rather than guessing from the flattened CSS.

The range read reports it too. `_range_to_content_via_temp_doc` carries the source paragraph's
direct `Para*` names in `range_copy._COPIED_PARA_PROPERTIES` (margins, indent, alignment,
line height, background) and the paragraph-level character names in
`range_copy._PARA_LEVEL_CHAR_PROPERTIES` (`CharFontName`, `CharHeight`, `CharWeight`,
`CharPosture`, `CharColor`, `CharBackColor`, `CharHighlight`, `CharUnderline`, `CharKerning`) onto the copied paragraph before
any run exists, so range and selection reads report them in `data-lo-para` like the full read.
Each text portion's run-only `Char*` is painted onto its run only where it differs from the
paragraph style. Paragraph-level `Char*` is then compared with the copy of that run, so a link
(with a character style or only a URL) does not keep the Internet-link blue and underline.
`begin_next_paragraph` resets the copied character properties on the new scratch paragraph, so
a paragraph that follows a link does not inherit that link's character style.
A paragraph style missing from the scratch document is copied from the source, ancestors first,
and an existing scratch name is left alone. `FollowStyle` is set only when that name is already in the
scratch family. A failed copy leaves the factory style and paints direct properties. The comparison
that decides direct formatting is still the source style object.
The property list covers every property written from `data-lo-para`, and a unit test pins this.
A range slice that crosses a bold run therefore reads back with the bold in place.

On **write**, `data-lo-para` is applied after the named style: `text-align`, all four margins, `text-indent`, `line-height`, and `background-color` round-trip on `full_document`, `beginning`, `end`, `position='before'/'after'` block inserts, and header/footer writes (`page_set_header_footer_text`, which also applies `data-lo-style`), as well as whole-paragraph `selection` and `search` replacements (with Track Changes on or off); `highlight` (`CharHighlight`) and `char-background` (`CharBackColor`) also round-trip on those targets when no imported run in the paragraph carries its own background or highlight (otherwise they arrive in `warnings`); whole-paragraph highlight inside text frames reads as `char-background`. A block's own `align=` or CSS `text-align` is applied again after the import on the first block and on restyled blocks. Each line of a `<pre>` is its own paragraph and its own slot. Paragraph-level `font-family`, `font-size`, `font-weight`, `font-style`, `color`, `letter-spacing`, and `text-decoration` (`PARA_TEXT_NAMES` in `xhtml_style_postprocess.py`) are imported as inline CSS on the block, so a bold or coloured span inside keeps its own value. `text-decoration` only ever reads `underline`: HTML import takes one underline kind, so a double or wavy underline comes back single. A unit test pins every read name to a writer or to that set. A paragraph in a table cell shows those as inline `style` instead; table cells and partial replacements do not apply the rest of the attribute.
To make a style win over hand-set values, `apply_style` takes `clear_direct`
(`none` | `style_props` | `all`). **Default is `style_props`**: house font name + size win
(via `STYLE_GOVERNED_CHAR_PROPERTIES` + `reset_properties_to_default`), bold/italic/colour stay,
and `CLEARABLE_PARA_PROPERTIES` (indents/alignment) are cleared so the style shows. `none` is an
explicit opt-in that keeps a hand-set font (historical “masking Times” behaviour). `all` is
Ctrl+M-ish and is refused on `target='full_document'` (that would flatten emphasis across the
whole document). With `clear_direct='none'` the result still echoes `preserved_char_overrides`.
**Re-applying a style does not keep a quote indent** — LibreOffice drops direct `Para*`
(margins/alignment) when `ParaStyleName` is set, even on `none`.

## v1 limitations (shipped)

These are intentional trade-offs in v1. Tests document the behavior ([`test_xhtml_style_postprocess.py`](../../tests/writer/test_xhtml_style_postprocess.py), [`test_content_style_model_uno.py`](../../tests/writer/test_content_style_model_uno.py)).

| Limitation | v1 behavior | Workaround for agents/users | Post-v1 direction |
|------------|-------------|----------------------------|-------------------|
| **Whole-paragraph direct overrides** (margins, indent, alignment, line-height, paragraph-level font, para colour) | **Read** reports them in `data-lo-para` from the FODT automatic style, including `color:` when `fo:color` is set (see [Direct formatting on read](#direct-formatting-on-read)). On **write**, `text-align`, all four margins, `text-indent`, `line-height`, `background-color`, and (when no inner run carries its own background) `highlight` / `char-background` round-trip on `full_document`, `beginning`, `end`, `position='before'/'after'` block inserts, and header/footer writes (`page_set_header_footer_text`, which also applies `data-lo-style`), as well as whole-paragraph `selection` and `search` replacements (with Track Changes on or off). Paragraph-level `font-family`, `font-size`, `font-weight`, `font-style`, and `color` are imported as inline CSS on the block, and a paragraph in a table cell shows them as inline `style`. Table cells and partial replacements do not apply the rest of `data-lo-para`. Run colour also appears on spans. | DO: read `data-lo-para` to tell an indented or coloured quote from body text. `apply_style` defaults to `clear_direct='style_props'` so house font/size and style indents show (bold/italic stay). Pass `clear_direct='none'` only to keep a hand-set font. Re-applying a style does **not** keep a quote indent — LO drops direct `Para*` | table cells |
| **Table cell paragraph styles** | `paragraph-*` stripped inside `<table>`; no `data-lo-style` on cell blocks (a recorded `full_document`, selection, or header/footer replace restores each `<td>` paragraph's style from the struck table it replaces when the replace adds one table per replaced table, the table keeps the same cells, and each cell keeps its paragraph count) | `apply_style` on cell text; don't rely on agent HTML for table styling | Table-aware style index or cell-level tokens |
| **Partial edits** (`beginning` / `end`) | Content inserted; `data-lo-style` **applied** after absorb prep (beginning: LO inserts before current para; end: `PARAGRAPH_BREAK` into empty trailing when absorb para has text) | Prefer `beginning`/`end` for styled append/prepend; `apply_style` to restyle existing text | — |
| **Partial edits** (`search` / `selection`) | Content inserted; `data-lo-style` applied when range covers whole paragraphs (with Track Changes on or off); partial matches skip style and warn | `apply_style` to restyle partial matches | — |
| **Dual export cost** | Full reads run both XHTML and Flat ODF exports (and when pending tracked deletions cross a paragraph break or wholly strike a paragraph, or when a section has `IsVisible` false, rewrite Flat ODF and reload a hidden scratch document before XHTML export). Range and selection exports skip Flat ODF when slice XHTML has no `paragraph-P<n>` class | `scope=range`, `get_tree`, `search` before full reads | Cached UNO paragraph-style index; drop FODT on `scope=full` |
| **Token collision** (two UNO names compact to same token, e.g. `Heading 1` + literal `Heading1`) | Read emits exact UNO names when a compact token collides across `ParagraphStyles`; write resolves exact name first, and falls back to `Standard` with an `AMBIGUOUS_NAME` warning only when a compact token has no exact match and >1 compact candidates (e.g. `AB` for `A B` + `A  B`); when the read omitted the token (both names in use), the rewrite gives `Text body` | Use tokens exactly as returned | Resolved via filter name map |
| **Unresolvable autostyle** (no FODT map, ambiguous fingerprint) | No `data-lo-style`; write treats as default body | Accept as Standard on rewrite | UNO `ParaStyleName` index as authoritative fallback |
| **XHTML export failure** | Falls back to legacy StarWriter HTML (inline CSS, no tokens; full fallback hides pending deletions via a copy without tracked changes; full, range, and selection reads all warn on fallback, and range reads are only safe for write-back when they come back without the warning) | — | Log/monitor; same as pre-v1 read |
| **Symmetric XHTML write** | Not supported (probe C: 0 body paragraphs on test LO) | Always StarWriter import + UNO style apply | Unlikely to revisit |
| **CJK ruby (furigana)** | **Read** rewrites glued/dropped ruby to `<ruby>…<rt>…</rt></ruby>`. **Write** strips `<rt>` then sets `RubyText` on the base ([ruby.md](ruby.md)). | Search still sees base only. | — |

---

## Phase 3: Testing & Documentation

1. **Unit tests (pytest):** [`tests/writer/test_xhtml_style_postprocess.py`](../../tests/writer/test_xhtml_style_postprocess.py) — decode/compact, CSS map, char inline, autostyle fingerprint, FODT parent recovery, collision, whole-para override limitation.
2. **UNO tests:** [`tests/writer/test_content_style_model_uno.py`](../../tests/writer/test_content_style_model_uno.py) — read tokens, write resolution, round-trip, FODT write→read, partial-edit non-corruption, math+style.
3. **Prompts:** `WRITER_APPLY_DOCUMENT_HTML_RULES` in [`plugin/framework/prompts.py`](../../plugin/framework/prompts.py) — agent reads/writes compact `data-lo-style` tokens (no spaces: `Heading1`, `Textbody`); inline `style` for overrides only.
4. **Docs:** [`llm-styles.md`](llm-styles.md) — `data-lo-style` is the agent-facing convention; legacy `class="Style Name"` via StarWriter remains for non-agent HTML.
5. **`get_paragraph_metadata`:** Keep as optional `specialized` tier only if needed for debugging; not required for core read/write.

---

## Phase 4: Long-term — UNO style index (post-v1)

*Target files:* planned new helper (e.g. `plugin/writer/paragraph_style_index.py`, not yet implemented), [`plugin/writer/html_export.py`](../../plugin/writer/html_export.py), optional [`plugin/writer/tree.py`](../../plugin/writer/tree.py).

1. **Build index:** Single enumeration of top-level text content; record `ParaStyleName` per block index; compact tokens; cache per doc key until invalidation.
2. **Merge on read:** `xhtml_to_semantic_html` (or caller) fills `data-lo-style` from index when XHTML omits; use index alone for range reads instead of second full FODT export.
3. **Drop dual full export:** Remove or gate FODT parent map to fallback-only once index + round-trip UNO tests pass on probe B.
4. **Agent workflow:** Document preferring `scope=range` + tree/search on large docs; optional `get_paragraph_styles` if split metadata tool is needed.

---

## Implementation Details

### Compact style tokens (agent ↔ UNO)

- **Read:** `data-lo-style="Heading1"` — space-free unless two styles compact to the same token.
- **Write:** resolve compact token against `ParagraphStyles` in the target document; apply the matched UNO name.
- **Collision rule:** if two paragraph styles in `ParagraphStyles` compact to the same space-free token (even if one is unused), **read** emits their exact UNO names instead of the colliding compact form; **write** checks exact match first, then unique compact match, falling back to `Standard` only for an ambiguous compact token with no exact match. Prompt: use tokens exactly as returned by `get_content`.

### Localization

On localized LibreOffice, built-in UNO style names remain English (`Heading 1`, `Text body`), while `DisplayName` holds the localized UI name (`Überschrift 1`). Compact tokens drop spaces from the UNO name on read; write resolves against the same document's style list. Round-trip stays consistent within one LO instance.

### Unsupported styles

If `apply_content` cannot resolve a compact `data-lo-style` token to a document style, fall back to `Standard`.

### Performance

**v1:** Two `storeToURL` exports on full read (XHTML + Flat ODF sidecar) + in-memory string/CSS/XML parsing; UNO `setPropertyValue` / `apply_paragraph_style_preserving_direct_char` on the write path.

**Long-term:** One XHTML export per read **slice** + cached UNO style index (one enumeration per doc revision). Prefer `scope=range` and navigation tools over `scope=full` on large documents. Chat sidebar uses plain-text excerpts ([`get_document_context_for_chat`](../../plugin/doc/document_helpers.py)), not styled HTML export. Why we did **not** put `document_to_content` in every send (start/end 4k, tracked deletions, cost), and how to revisit it: [math-tex.md — Chat DOCUMENT CONTENT](math-tex.md#chat-document-content-does-not-inline-math-ole-on-purpose).

| Source | Paragraph styles | Char overrides | Body HTML | Scales with doc size |
|--------|------------------|----------------|-------------|----------------------|
| UNO `ParaStyleName` index | Yes (authoritative) | No | No | O(paragraphs) once per revision |
| Flat ODF parent map (v1) | Yes (`Pn → parent` for autostyles) | No | No | Full serialization |
| XHTML Writer File | Sometimes (autostyle gap) | Yes | Yes | Full serialization |

---

## Design Approval Checklist

v1 checklist (done):

- [x] Read path: XHTML export + `xhtml_to_semantic_html` + FODT `Pn → parent` map (Phase 1b)
- [x] Autostyle: decode named classes + CSS fingerprint + FODT fill + omit when still unresolvable
- [x] Write path: strip `data-lo-style`, StarWriter import, apply styles via `apply_paragraph_style_preserving_direct_char` (`full_document` only)
- [x] Agent prompt documents compact `data-lo-style` tokens (no spaces) vs inline `style`
- [x] Write path resolves compact tokens → UNO `ParaStyleName` via style list lookup (ambiguous → `Standard`)
- [x] Unit + UNO round-trip tests (probe B: `Caption` recovers after write→read via FODT)
- [x] Write path stays on StarWriter import (probe C failed for XHTML import)

---

## Phase 0: Filter probe (before idempotency fix)

Historical decision gate (pre-v1). Shipped pipeline: [`xhtml_to_semantic_html()`](../../plugin/writer/xhtml_style_postprocess.py), [`parse_fodt_autostyles()`](../../plugin/writer/xhtml_style_postprocess.py), [`compact_lo_style_name()`](../../plugin/writer/xhtml_style_postprocess.py).

**Tests:**

| File | Role |
|------|------|
| [`tests/writer/test_xhtml_style_postprocess.py`](../../tests/writer/test_xhtml_style_postprocess.py) | pytest fixtures (no LibreOffice) |
| [`tests/writer/test_content_style_model_uno.py`](../../tests/writer/test_content_style_model_uno.py) | UNO round-trip, FODT recovery, partial-edit safety |

**Run:** `pytest tests/writer/test_xhtml_style_postprocess.py` and `make test` (UNO tests need `soffice`).

### Probe scenarios

| ID | Setup | Assert |
|----|--------|--------|
| A | Native `Caption` paragraph → XHTML export | `data_lo_style="Caption"`, resolution `named_class` |
| B | Write via **StarWriter** import + UNO apply → XHTML re-read | UNO still `Caption`; analysis shows token loss / autostyle (documents the wall) |
| C | Write via **XHTML Writer File** import + UNO apply → XHTML re-read | **Decision probe:** token still `Caption`? |
| D | Native `Heading 1` + char bold → XHTML | text-* rules present; postprocess inlines char override |

### Decision gate (resolved)

Probe C **failed** (XHTML import did not insert body paragraphs on maintainer LO build). **Chosen v1 fix:** Flat ODF `Pn → parent` map on read (Phase 1b). **Write path unchanged:** StarWriter + UNO style apply.

Do not implement symmetric XHTML write and sidecar as parallel full solutions in v1.

### Probe results

| Probe | Outcome | Notes |
|-------|---------|-------|
| A — native `Caption` → XHTML read | Pass | `named_class`, token `Caption`, class `paragraph-Caption` |
| B — StarWriter write → XHTML re-read | Fixed in v1 | UNO still `Caption`; export `paragraph-P1`; FODT parent map recovers `Caption` token on re-read |
| C — XHTML import write → re-read | Fail | 0 body paragraphs inserted; symmetric XHTML write rejected |
| D — `Heading 1` + bold | Pass | `Heading1` token; char `text-T*` inlined to span `style` |

Run locally: `pytest tests/writer/test_xhtml_style_postprocess.py` and UNO tests in [`tests/writer/test_content_style_model_uno.py`](../../tests/writer/test_content_style_model_uno.py) via `make test`.

## Open

- `[eng M many]` Cached UNO paragraph-style index (one enumeration per document revision) to fill `data-lo-style` on range reads and replace the second full Flat ODF export on large documents. (§ Phase 4: Long-term — UNO style index (post-v1))
- `[eng S few]` Drop or gate the Flat ODF parent-map export to fallback-only once the UNO style index passes round-trip tests. (§ Long-term (post-v1 — large documents))
- `[feature S few]` Dedicated `get_paragraph_styles` tool or `ParaStyleName` on heading nodes in the tree enumeration. (§ Long-term (post-v1 — large documents))
- `[fidelity M many]` Table cell paragraph styles through a table-aware style index or cell-level tokens, since `data-lo-style` is stripped inside tables today. (§ v1 limitations (shipped))
- `[fidelity S few]` Per-document disambiguation when two UNO paragraph style names compact to the same token. (§ v1 limitations (shipped))
- **Reads, fields, and fallback paths (post-1.0):**
  - Body reads carry no numbering attribute for page-count fields [2558]; the space after a header logo returns as a no-break space [2729].
  - Text in `draw:g` never appears in full reads (`FU-WRITE-MARKUP-3`); `draw:custom-shape` with text is rewritten as a text frame on full reads. Header, footer, and range reads skip `simplify_drawings`, so bare shapes or OLE may still leak there (`FU-WRITE-MARKUP-3`).
  - Body and range reads carry `data-*` field attributes [3098, 3196], but a field in a frame or footnote skips injection for the whole read [3938], and range/selection reads drop a DateTime `NumberFormat` (`range_copy._copy_field_into` / `copy_field_into`) [3197, 3937]. Other XSL field titles (`creation-date`, `keywords`, `sender-*`, etc.) round-trip as static text; extend `HEADER_FIELD_SPECS` when a real document needs them [3197].
  - A real leading U+00A0 cannot be told apart from a `text:s` artifact in the XHTML (a read-side marker before the XSLT would be the only lossless fix) [3301]; emit a sidecar-confirmed U+00A0 as `&#160;` (WHITESPACE-07) [3519]; join list items with a blank line when no item has block markup (WHITESPACE-09) [3563].
  - `StreamingHTMLStripper` emits long data-URI tags as text in streamed chat and also feeds `content_has_markup` [3076].
  - Past 50,000 portions in one paragraph, the rest of its text is missing and the warning speaks of formatting (FALLBACKS-11) [3479].
  - A range or selection XHTML failure may still fall back to legacy HTML with no warning; check after #4273 [3478]. Header and footer reads call `document_to_content` without `walk_warnings` [3574]. A bare inline `<img>` lifted from a fallback read is not refused [3542]. The truncation hint suggests `scope='range'` inside a table that is read whole [3480].
  - Reference marks named `Foo Bar` read as sanitized `#Foo_Bar` links, so a write-back links to nothing (NOTES-07) [3496]. A digit-led bookmark reference whose text equals the bookmark name is read as an outline link and blocks outline URL restores [3545]. Astral letters in style names may encode differently from the filter [3495].
  - Range reads: sequence-target anchors and the `text-Internet_20_link` class on cross-references, notes and fields in `_copy_formula_runs` [3491]; bookmarks in formula paragraphs and copied table cells are not cloned [3555]; SetExpression `NumberFormat` is mostly shadowed by `NumberingType` [3490]. Header and footer reads emit point anchors only [3510].
  - Prefer `ParaConditionalStyleName` on read (PARAGRAPH-10) [3566]. Resolve `DisplayName` in the shared style-name resolver (SCRIPTS-09) [3565] and in `resolve_paragraph_style_token` [3749]. `style_get_info` could mark inherited values [3579].
  - Run-level highlight still imports as `CharBackColor` (CHARACTER-05) [3607]; whole-paragraph `CharHighlight` in a text frame reads as `char-background` [3622].
  - The CHARACTER-08 language fix waits on reads that emit `lang` per block and span [3557].
  - Strikethrough: class collisions between named character styles [3648]; `style:default-style` line-through is not in the parent walk [3649]; an automatic style with line-through `none` under a struck parent is struck after write-back [3674].
  - XHTML export: `createTabIndent` might emit exponent notation that the strict pattern rejects (unverified) [4690].
- **Writes, paragraph properties, and theme colours (post-1.0):**
  - Paragraph-background properties can lose their values on save (`FU-WRITER-SMALL-1124F` row 2324).
  - Summary `paragraph_count` nit on the import path (`FU-STRUCK-READS-2` row 2331); `paragraph_count` also counts dropped slots [2682]. Loose text after a child block takes no style slot on import [2681].
  - Content controls: direct-format capture in `paragraph_style_apply.py` walks top-level portions only [2692] (flattening shared with `iter_portions` / `_inventory_range_portions` would close it [4007]); a link replacement starting inside an Input field [2701]; offsets widened to a whole field [2694, not confirmed].
  - `apply_style` with `full_document` skips a leading table [2595].
  - Fold the positional and trimmed single-paragraph plans into one, once a formatting test pins run boundaries [3470]. Plain paragraphs that reach `_whole()` (more sub-edits than `agent_edit_max_surgical_runs`, or non-surgical diff) still map runs by position and can shift bold [3768]; `_whole()`'s `FORMATTING_REMAPPED` should come from what the planner did, not from a run count (over-reports for bookmarked and barrier paragraphs) [3769].
  - A manual line break inside a multi-paragraph needle gets the hint but does not match (ADDRESSING-12 `br-chain`) [3504]. Add the number of paragraphs replaced to the anchor result [3502]. `apply_style`, `format_text` and `page_insert_break` keep edge spaces in their ranges [3526].
  - Final-sigma folding in `_lower_with_origins` [3543]. A second fold of the miss haystack, about 0.7 s at the 2M-character cap [3544].
  - Partial-selection shapes behind CHARACTER-09; check what is left after #4282 [3558]. Lone surrogates on Python 3.12 and older and on Windows were not probed [3464].
  - PARAGRAPH-12 / TABLES-12 (style of plain-text and tokenless blocks) and PARAGRAPH-13 (range reads report a different `data-lo-para`) are separate root causes [3724]. `("word_legal_headings_docx", "paragraph")` is still xfail; the single-selection failure on that fixture was not traced [3725].
  - In a reordered `full_document` with an equal paragraph count, direct breaks follow the position, not the text [3731].
  - Inline `<iframe>` becomes a floating frame; `<script>` and `<style>` with text insert nothing [3748]. A write whose content is only `<script>` or `<style>` succeeds as a no-op; whether to refuse is Keith's choice [4521].
  - Memoize `similar_names` per style token and trim the paragraph reads in `_note_or_field_inside` [3753].
  - A direct `FillStyle=SOLID` whose `FillColor` is inherited reads `ParaBackColor` as not direct, so the property capture misses it [3836].
  - Consensus rule if users report un-justified added clauses on Word-origin contracts: an unmapped paragraph keeps a stamped value only when every replaced paragraph held that same direct value [3988].
  - Raw-HTML `align` equal to the host's stamp on unmapped paragraphs, and `block_paras` index drift after a display formula splits a mixed paragraph [4004].
  - Carry a run's own `*ComplexColor` alongside a captured scalar colour override, so Word theme colours keep their theme link through a restyle [3994]. `*ComplexColor` values never compare equal through PyUNO, so `_restore_struck_paragraphs` always re-applies them [4072], the intersections in `uniform_direct_char_props` and `_surviving_neighbor_char_props` drop them with two or more samples [4073], and `_apply_missing_char_props` always writes them [4074]; probe the "resetting theme colours to automatic" claim from #4306 before changing any of the three [4075].
  - `WritingMode` reset through UNO is a no-op (`lcl_RstAttr` keeps `RES_FRAMEDIR`, tdf#151857); probe once and document it or drop it from the reset lists [4064]. The CJK/CTL `AddParSpace` branch is not cleared; check whether a matrix row shows it [4077].
  - An empty old paragraph that gets text still collapses styles [4294].
  - DOCX fidelity gaps from the matrix probe: name the DOCX exception at `reviewable-agent-edits.md:519` once decision E2 is made [4085]; ruby text repeated, `\u200b\u200b` beside anchored objects, page field `i`, frames becoming shapes [4086].
  - Speed (after #4399): batch `data-lo-para` writes in `_apply_para_props` [4122]; capture only paragraph-level `Char*`, probe first [4124]; `ControllerLock` around `apply_block_lo_styles` off the main thread [4125]; batch per-name writes in `_restore_paragraph_format` [4126]; parse the written HTML once [4127].
  - `range_fields` builds a full `TrackedDeletions` on every recorded inline or partial write; check for a User or GetReference field first or share one per write if profiling shows it matters [4426].
  - Search scanner against LibreOffice's parser: a style body also ends at `</head>` or `<body>` [4520]; end tokens with junk after the name [4583]; `</style1>` [4584]; `FRAMESET_ON` clears the header flag [4585]; head-text handling is Keith's choice [4586].
  - Empty-block detection does not match StarWriter on either path; a fix changes the default path, so Keith should choose [4766].
  - `restore_host_para_props` parses the content a second time; it could take the records [4768].
  - Compute "is block" once on normalised content in `_edit_selection` and `insert_content_at_position` [4719]; `keep_placeholder_images` may misjudge a frame in the boundary paragraph [4743].
  - `style_format_text` with `target='full_document'` skips a leading table even though the tool says it covers tables (`FU-WRITER-SMALL-1124F` row 2325).
  - HTML import still shifts later paragraph styles when a nested list item shares a slot or when `<hr>` takes no slot (`filled` is never set because `handle_data` does not call super) (`FU-STRUCK-READS-2` rows 2329, 2330, 2344).
  - Upstream LibreOffice: `ShortenString` splits a surrogate pair in undo titles (ADDRESSING-16, WHITESPACE-19) [3465]; StarWriter HTML import deletes astral U+x0000 to U+x001F characters (`HTMLParser::ScanText`, WHITESPACE-12) [3517].
