# Draw/Impress Specialized Toolsets

This document describes Draw/Impress tool organization, current implementation status, and roadmap for **WriterAgent**.

> **Note**: Draw and Impress share the same UNO foundation. WriterAgent treats them as a unified domain with presentation-specific extensions.

**Related:** [small-model steal advice (not a SKILL paste)](ppt-master-steal-for-small-models.md) · [LO-first M0′ probe results](impress-lo-first-m0-probe-results.md) (PR #788)

----

## 1. Architecture Overview

Draw/Impress tools follow the same **nested delegation** pattern as Writer:

| Component | Purpose | Location |
|-----------|---------|----------|
| `ToolDrawSpecialBase` | Base class for specialized Draw tools | `plugin/draw/base.py` |
| `specialized_domain` | Domain identifier (e.g., `"charts"`, `"web_research"`, `"forms"`) | Class attribute |
| `tier = "specialized"` | Marks tool for domain-specific sub-agent | Class attribute |
| `delegate_to_subagent` | Gateway tool for delegation | `plugin/doc/specialized_base.py` |
| `uno_services` | Document type filtering | Class attribute |

**Delegation flow:**
```
Main chat → delegate_to_subagent → Sub-agent (filtered tools) → final_answer
```

----

## 2. Current Implementation

### 2.1 Core Tools (tier = "core")

These tools are **always available** to the main agent for Draw/Impress documents:

| Tool | Module | Services | Description |
|------|--------|----------|-------------|
| `slide_list` | `pages.py` | Drawing+Presentation | `{index, name, title}` per slide |
| `slide_add` | `pages.py` | Drawing+Presentation | Add a new page/slide |
| `slide_delete` | `pages.py` | Drawing+Presentation | Delete a page/slide |
| `slide_duplicate` | `pages.py` | Drawing+Presentation | Duplicate a page/slide after the source |
| `slide_move` | `pages.py` | Drawing+Presentation | Reorder slides by index (native `.uno:MovePage*` where available; fallback exchanges neighbors directly, preserves shape geometry across `remove`/`add`, skips internal `AnnotationShape` pins while swapping comments, and records one undo step or warns if undo is unavailable) |
| `slide_rename` | `pages.py` | Drawing+Presentation | Set a unique slide Name (refuses reserved default-label prefixes) |
| `slide_set_active` | `pages.py` | Drawing+Presentation | Switch current view (not a mutation) |
| `slide_read_text` | `pages.py` | Drawing+Presentation | Text from shapes (grouped descendants, tables as TSV) and speaker notes |
| `slide_search` | `pages.py` | Drawing+Presentation | Search shape text and speaker notes across slides |
| `get_deck_info` | `pages.py` | Drawing+Presentation | Metadata: slide count, dimensions, masters |
| `design_list` | `designs.py` | Presentation | Enumerate shipped Impress `.otp` via PathSettings (no hardcoded install prefix). Each entry includes a short `look` vibe string from the template ZIP thumbnail (mood, accent hues, illustrated / graphic chrome). Thumbnails whose width×height exceeds the decoder pixel cap are skipped before one RGB tuple is allocated per pixel (a few-KB 1-bit PNG must not expand into millions of tuples); look then uses the styles.xml / SVG hex fallback. ZIP member reads (thumbnail, styles.xml, Pictures/*.svg) do not trust the declared uncompressed size — a forged ``file_size`` does not bypass the member-byte cap — and 1/2/4-bit grayscale samples are scaled to 0–255 so an all-white thumbnail stays a light background. |
| `design_apply` | `designs.py` | Presentation | Restyle the **open** Impress deck: Hidden `.otp` master clone + assign-all (no system clipboard, no new window). The master matching the deck's aspect ratio and design name is cloned and assigned to every slide; other layout masters are not imported. Re-applies each slide's AutoLayout via `assign_master_page` so master-dependent placeholders (`IsPlaceholderDependent`) move immediately to match `.odp` reopen, while hand-moved placeholders, pictures, tables, charts, deleted placeholders, and blank slides stay untouched. Groups, custom-shape geometry, polygons, rotation, gradient and hatch structs, solid master backgrounds, line and character properties, and pictures are cloned; bitmap fills and presentation style families are not (copying them shares the hidden source pool and aborts LibreOffice). The result may include `clone_warnings` when a property is rejected, an aspect ratio mismatch occurs, or a bitmap fill was not reproduced. The result includes `source_master` and `selection`; a fallback warning names the master when several untitled masters tie. Existing placeholder text stays on current styles; reapplying the same design replaces the previously imported master of that name. Partial slide assignments roll back and report slides updated/restored. When apply succeeds with partial chrome, the message notes how many chrome shapes imported. Hidden in Draw; the guard covers callers that only pass the family label. |
| `shape_get_tree` | `tree.py` | Drawing+Presentation | JSON DOM of shapes and layout; `fillable` blanks + ControlShape value/state |
| `image_get` | `writer/get_image.py` | Text+Drawing+Presentation+Spreadsheet | Vision: embedded graphic or selection on all four; **`page=N` PNG** on Writer/Draw/Impress only (0-based). Complements `shape_get_tree`; does not replace it. |
| `placeholder_list` | `placeholders.py` | Presentation | List placeholder shapes (title, subtitle, body) |
| `placeholder_get_text` | `placeholders.py` | Presentation | Get text from a placeholder |
| `placeholder_set_text` | `placeholders.py` | Presentation | Set text in a placeholder |
| `delegate_to_subagent` | `doc/specialized_base.py` | Drawing+Presentation | Gateway for sub-agent delegation |

### 2.2 Specialized Tools (tier = "specialized")

These are available only via `delegate_to_subagent`:

Core tools use `verb_noun`; specialized tools use `domain_verb` across all apps (see [Writer specialized toolsets](../writer/specialized-toolsets.md)).

| Tool | Domain | Module | Purpose | Services |
|------|--------|--------|---------|---------|
| `shape_get_summary` | `shapes` | `draw/shapes.py` | Summary of shapes on page (`bbox`, `match`, `fields`) | `com.sun.star.text.TextDocument`, `com.sun.star.sheet.SpreadsheetDocument`, `com.sun.star.drawing.DrawingDocument`, `com.sun.star.presentation.PresentationDocument` |
| `shape_count` | `shapes` | `draw/shapes.py` | Count top-level shapes or `match` at any depth | same four document services |
| `shape_upsert` | `shapes` | `draw/shapes.py` | Create or edit shapes (1/100mm); edit by **name** or index; `points`/`polygon`, `origin`, `rotation_origin`, `z`, `flip_h`/`flip_v`, `gradient`, `transparency`, `line_style`, bold/italic, h_align/v_align, wrap_text, corner_radius. `line` and `connector` may have a zero width or height | same four document services |
| `shape_upsert_many` | `shapes` | `draw/shapes.py` | Batch create or edit shapes (omitted from the `shapes` sub-agent `delegate_to_subagent(domain="shapes")`; still offered to the Python second-level inner agent, script API, and MCP `direct_flat` / `direct_discovery` including `tool_find`) | same four document services |
| `shape_fill_fields` | `shapes` | `draw/field_fill.py` | Batch-fill paper-form blanks / ControlShape values by name, index, path_index, or `label_hint` | `com.sun.star.drawing.DrawingDocument`, `com.sun.star.presentation.PresentationDocument` |
| `shape_delete` | `shapes` | `draw/shapes.py` | Delete a shape by page index, dotted path, or **Name** | same four document services |
| `shape_delete_many` | `shapes` | `draw/shapes.py` | Batch delete shapes by indices or `match` | same four document services |
| `shape_connect` | `shapes` | `draw/shapes.py` | Connect two shapes with a connector line | same four document services |
| `shape_group` | `shapes` | `draw/shapes.py` | Group multiple shapes by indices or `match` with optional `name` | same four document services |
| `shape_ungroup` | `shapes` | `draw/shapes.py` | Ungroup a top-level group back into its shapes | same four document services |
| `page_get_info` | `shapes` | `draw/shapes.py` | Paper size, margins, printable area, and optional `fit` box | Writer, Draw, Impress |
| `shape_align` | `shapes` | `draw/shapes.py` | Align shapes to an edge or center (Writer/Calc/Draw/Impress) | same four document services |
| `shape_distribute` | `shapes` | `draw/shapes.py` | Evenly space shapes along an axis (Writer/Calc/Draw/Impress) | same four document services |
| `shape_create_diagram` | `shapes` | `draw/shapes.py` | Batch nodes + connectors (Writer/Calc/Draw/Impress) | same four document services |
| `image_crop_and_highlight`, `image_delete`, `image_download`, `image_generate`, `image_get_info`, `image_insert`, `image_list`, `image_list_nearby_files`, `image_replace`, `image_set_properties` | `images` | `writer/images/images.py` | Same registered names as Writer/Calc; Draw/Impress placement uses millimetres (`page`, `x_mm`, `y_mm`) | same four document services |
| `table_insert` / `table_delete` / `table_list` / `table_get_cells` / `table_set_cell` / `table_manage_structure` | `tables` | `writer/specialized/tables.py` + `draw/tables.py` | Same names as Writer; Draw uses TableShape (Writer-only `table_merge_cells` and `table_split_cell` are not offered on Draw/Impress). `table_manage_structure` copies the adjacent row/column `Size` on insert (limited to the room left on the page, keeping at least LibreOffice's unsized minimum) and syncs `TableShape` `Transformation` so live `getSize()` matches saved `.odp`/`.pptx`/`.odg` reloads. | Drawing+Presentation |
| `slide_get_transition` | `slide_transitions` | `draw/transitions.py` | Get transition effect/speed/duration | Presentation |
| `slide_set_transition` | `slide_transitions` | `draw/transitions.py` | Set transition effect/speed/duration | Presentation |
| `slide_get_layout` | `slide_layouts` | `draw/transitions.py` | Get current slide layout | Presentation |
| `slide_set_layout` | `slide_layouts` | `draw/transitions.py` | Set slide layout by name | Presentation |
| `slide_list_masters` | `slide_masters` | `draw/masters.py` | List all master slides | Drawing+Presentation |
| `slide_get_master` | `slide_masters` | `draw/masters.py` | Get master for a slide | Drawing+Presentation |
| `slide_set_master` | `slide_masters` | `draw/masters.py` | Assign a master to a slide (re-lays out master-dependent placeholders while preserving hand-moved placeholders, pictures, tables, charts, and deleted placeholders) | Drawing+Presentation |
| `slide_get_notes` | `speaker_notes` | `draw/notes.py` | Read speaker notes (Impress) | Presentation |
| `slide_set_notes` | `speaker_notes` | `draw/notes.py` | Set speaker notes (Impress) | Presentation |
| `page_comment_list` | `page_comments` | `draw/comments.py` | List page comments (annotations) | Drawing+Presentation |
| `page_comment_add` | `page_comments` | `draw/comments.py` | Add a page comment | Drawing+Presentation |
| `page_comment_delete` | `page_comments` | `draw/comments.py` | Delete a page comment by index | Drawing+Presentation |
| `slide_get_header_footer` | `headers_footers` | `draw/headers_footers.py` | Read slide/master header and footer settings (Impress) | Presentation |
| `slide_set_header_footer` | `headers_footers` | `draw/headers_footers.py` | Update slide/master header and footer settings (Impress) | Presentation |
| `chart_list`, `chart_get_info`, `chart_upsert`, `chart_delete` | `charts` | `calc/charts.py` | Charts CRUD (four tools) | Drawing+Presentation |
| `form_*` (6 tools) | `forms` | `writer/specialized/forms.py` | Live ControlShape widgets (name-addressable; checkbox/radio State) | Drawing+Presentation+Spreadsheet+Text |
| `math_insert` | `math` | `math_insert.py` | Insert LibreOffice Math (OLE) from LaTeX or MathML | Drawing+Presentation |
| `WebResearchTool` | `web_research` | `web_research.py` | Web search for context (tier `unlisted`; sidebar chat delegate domain only) | All |

> **Not shipped: `transform_document_structure`.** `draw/transform.py` is a
> `ToolBaseDummy` tool (never registered), and `plugin/draw/__init__.py` skips
> the module during tool discovery, so `transform_engine.py` is not imported at
> startup. Do not extend the DSL; deleting or finishing it is a separate change.

**Python domain (two-level).** `delegate_to_subagent(domain="python")` uses the same outer→inner path as Writer: do venv / symbolic work on the python toolset, and call `python_delegate_domains` with `domains` (for example `shapes`, `tables`, `images`) and `task` when those domain tools are required. The inner agent gets `python_run_script` allowlisted to those domains plus every registered tool for those domains (including `shape_upsert_many` when `shapes` is requested). See [Writer specialized toolsets §3.5](../writer/specialized-toolsets.md#35-python-specialized-agent-two-levels).

### 2.3 Unit & Coordinate System

- **Slide Dimensions**: `get_deck_info` reports slide `width`/`height` in **1/100 mm** (e.g. `28000 x 15750` for 16:9), the unit shapes use.
- **Shape Coordinates & Sizes**: Shape tools (`shape_upsert`, `shape_connect`) operate in **$1/100\text{ths}$ of a millimeter** ($1\text{mm} = 100\text{ units}$, $10\text{mm} = 1000\text{ units}$, $100\text{mm} = 10000\text{ units}$).
- **Page/slide index parameters**: Every page/slide index parameter is built by `page_index_param` (`plugin/framework/tool_schema.py`). Optional ones resolved by `DrawBridge.resolve_page` share `DRAW_PAGE_PROPERTY`, and required ones share `DRAW_REQUIRED_PAGE_PROPERTY` (`plugin/draw/base.py`).

### 2.4 math_insert (math domain)

The `math` domain is declared on `ToolDrawMathBase` in `plugin/draw/base.py`, next to the other Draw catalog rows; `DelegateToSubagent.get_parameters` reads the live catalog.

> **Shape size:** `math_insert` does not take width/height arguments. After `Formula` is set, the box comes from the Draw `OLE2Shape` visual area: `VisibleArea` (already 1/100 mm) or the `EmbeddedObject` property’s `XVisualObject.getVisualAreaSize`. Draw does not implement `getEmbeddedObject()` — that method is Writer `TextEmbeddedObject`, and calling it always missed the real size. The length heuristic runs only when those properties report no positive size. An embed map unit that is not a plain length (PIXEL) also falls back to the heuristic, because it needs a DPI the visual object does not report.

----



### 2.5 Historical Proposal: Advanced Impress Layouts (Superseded)

> **Superseded:** Draw/Impress image insertion and generation shipped in [`plugin/writer/images/images.py`](../../plugin/writer/images/images.py) (domain `images`); the pre-implementation sketch below was not implemented as written.

WriterAgent leverages the native Draw/Impress toolset to manage presentation layouts, including centering generated images on slides using explicit shape manipulation. **This layout strategy is derived directly from the explicit shape-handling implementation in LibreAI's `UnoHelper.cpp`.**

#### The Concept
When an AI generates an image for a slide, standard insertion logic often defaults to anchoring it to a generic position. The LibreAI approach, which we have adopted, uses explicit coordinate and dimension management to ensure images are correctly placed and sized within the `DrawingDocumentDrawView`.

#### Implementation (Ported Logic)
We adapt LibreAI's `insertImage` strategy from `UnoHelper.cpp` to create and position a `GraphicObjectShape` explicitly.

```python
def insert_image_into_impress(ctx, doc_model, image_path: str):
    # 1. Get the current Draw Page (Slide)
    controller = doc_model.getCurrentController()
    current_page = controller.getCurrentPage()
    
    # 2. Create the GraphicObjectShape
    factory = doc_model
    shape = factory.createInstance("com.sun.star.drawing.GraphicObjectShape")
    
    # 3. Add to slide
    current_page.add(shape)
    
    # 4. Set Image URL (needs file:/// conversion)
    from com.sun.star.beans import PropertyValue
    file_url = uno.systemPathToFileUrl(image_path)
    shape.setPropertyValue("GraphicURL", file_url)
    
    # 5. Set Layout (LibreAI magic numbers: X:3000, Y:5000, W:14000, H:10500 in 1/100mm)
    from com.sun.star.awt import Point, Size
    shape.setPosition(Point(3000, 5000))
    shape.setSize(Size(14000, 10500))
    
    return True
```

#### FSM Integration
We update the "Generate Image" tool registry (`plugin/framework/tool.py`) to detect the document type:
- **Writer:** Maintains the existing `TextGraphicObject` insertion logic (anchored to text).
- **Impress/Draw:** Delegates to the `insert_image_into_impress` logic, which ignores text anchoring and uses the explicit `setPosition` coordinates to place the image as a standalone shape on the page.

#### UI Updates
The existing sidebar doesn't need new UI elements; the "Insert Image" action dynamically switches behavior based on the document's UNO service, providing a seamless "intelligent" insertion experience regardless of whether the user is in a slide or a document.

**Velocity Advantage:** Python's UNO bindings allow us to translate the shape creation logic almost 1:1 from the C++ source, but with significantly less boilerplate and no need for manual memory management or complex `Reference<>` templates. Estimated dev time: 1-2 hours.

### 2.6 Implementation status

| Domain | Status | Tools | Notes |
|--------|--------|-------|-------|
| **Shapes (specialized)** | ✅ Complete | 14 tools | `shapes`: 13 in `draw/shapes.py` + `shape_fill_fields` in `draw/field_fill.py` (create, edit, delete, batch upsert/delete, connect, group, ungroup, summary, count, align, distribute, diagram, page info, form-field fill) |
| **Pages/Slides (core)** | ✅ Complete | 10 tools | `slide_list`, `slide_add` (inherits assigned master), `slide_delete`, `slide_duplicate`, `slide_move`, `slide_rename`, `slide_set_active`, `slide_read_text`, `slide_search`, `get_deck_info` |
| **Master Slides (specialized)** | ✅ Complete | 3 tools | `slide_masters`: list, get, set |
| **Speaker Notes (specialized)** | ✅ Complete | 2 tools | `speaker_notes`: get, set (Impress only — Draw has no speaker notes) |
| **Page comments (specialized)** | ✅ Complete | 3 tools | `page_comments`: list (cap 100 + offset hint), add, delete (Draw + Impress) |
| **Placeholders (core)** | ✅ Complete | 3 tools | List, get text, set text (Impress only) |
| **Transitions (specialized)** | ✅ Complete | 2 tools | `slide_transitions`: `slide_get_transition`, `slide_set_transition` (Impress only) |
| **Layouts (specialized)** | ✅ Complete | 2 tools | `slide_layouts`: `slide_get_layout`, `slide_set_layout` (Impress only) |
| **Charts (specialized)** | ✅ Complete | 4 tools | `chart_list`, `chart_get_info`, `chart_upsert`, `chart_delete` |
| **Tree Structure (core)** | ✅ Complete | 1 tool | JSON DOM for LLM understanding |
| **Web Research (specialized)** | ✅ Complete | 1 tool | Delegated search |
| **Forms (specialized)** | ✅ ControlShapes + paper-form fill | 6 `form_*` + `shape_fill_fields` | Two problems — see [§3.1](#31-controlshapes-vs-paper-form-fill) |
| **Math (specialized)** | partial | 1 tool (`math_insert`) | LaTeX/MathML → OLE Math on slide; sizing from the OLE visual area, heuristic only for unsupported map units — see [§2.4](#24-math_insert-math-domain) |
| **Animations** | ❌ Missing | — | Slide + shape-level animations |
| **Layers** | ❌ Missing | — | Draw layer management |
| **Slide Show** | ❌ Missing | — | Start, stop, presenter mode |
| **Media (Audio/Video)** | ❌ Missing | — | Insert, control |
| **Custom Shows** | ❌ Missing | — | Non-linear presentation paths |
| **Timings** | ❌ Missing | — | Rehearse, auto-advance |
| **Themes** | ❌ No Theme API | — | M0′: master `XTheme.getColorSet` is a palette hook, **not** apply-design. No list/apply theme wrappers. See [M0′ results](impress-lo-first-m0-probe-results.md). |
| **Templates / design** | ✅ current-doc only | `design_list`, `design_apply` | `design_apply` Hidden-opens the listed `.otp` with `AsTemplate` as a scratch document, **clones** its master into the **open** deck (`createInstance` + add + Size/Position after add; Graphic via `Graphic`), then assigns `page.MasterPage` to every slide. Does **not** open a new presentation (a second Impress window would spawn a fresh sidebar agent). Does **not** use the system clipboard — headed #791 DiaMode Paste pulled desktop junk and imported no master. Start from a blank deck or File→Templates, then `design_list` → `design_apply`. **`design_list` adds a short `look` string** derived from the `.otp` ZIP (`Thumbnails/thumbnail.png`, `Pictures/`, `styles.xml` fallback) so small models can pick dark/tech vs candy/illustrated. Do **not** use `.uno:PresentationLayout` PropertyValues (SDI empty; silent no-op) or DiaMode Copy/Paste. Partial slide assignments roll back and report slides updated/restored. When apply succeeds with partial chrome, the message notes how many chrome shapes imported. The result includes `source_master` and `selection`; a fallback warning names the master when several untitled masters tie. Hidden in Draw; the guard covers callers that only pass the family label. |
| **Headers/Footers (specialized)** | ✅ Complete | 2 tools | `slide_get_header_footer`, `slide_set_header_footer` (Impress only) |
| **Tables** | ✅ | same names as Writer | `table_insert`, `table_delete`, list/get/set, `table_manage_structure` on TableShape |
| **3D Shapes** | ❌ Missing | — | 3D objects and scenes |
| **Guides/Grid** | ❌ Missing | — | Snap settings, custom guides |
| **OCR (specialized)** | ✅ Complete | 1 tool (`image_extract_structure`) | `ExtractStructureFromImage` via `delegate_to_subagent(domain="vision")` on a selected picture; requires the vision venv configured in Settings → Python (otherwise the tool is omitted and the gateway refuses with `VISION_UNAVAILABLE`) |
| **Export** | ❌ Missing | — | PDF, image, video export |
| **Macros** | ❌ Missing | — | Automation scripts |
| **Versioning** | ❌ Missing | — | Document history |

----

## 3. Form fill — ControlShapes vs paper forms

These are **two different problems**. The old “Forms ✅ Complete” row only covered interactive widgets.

| Kind | What it is | How to fill | Do not |
|------|------------|-------------|--------|
| **A. Paper form** | Empty / near-empty TextShapes (and other text-capable boxes) next to labels. Typical when LibreOffice opens a PDF as editable Draw text/shapes. | `get_tree` → `shape_fill_fields` (batch) or `shape_upsert` `action=edit` by **name** | Do not create new ControlShapes unless the user asked. Do not claim PDF/AcroForm fill. |
| **B. Live ControlShapes** | `com.sun.star.drawing.ControlShape` + `com.sun.star.form.component.*` | Shared `form_*` (list/edit/delete by **name** or draw-page index; checkbox/radio `State`) | Index-only addressing — non-controls between widgets shift the draw-page index. |
| **C. PDF AcroForm** | Live PDF form widgets | **Out of scope.** Not a product API. | Do not add AcroForm bindings. |

**Staging fact, not a product claim:** File → Open on a PDF often imports as an editable Draw stand-in. That is harness/eval staging (see [peer messaging §4.7](../chat/peer-messaging.md#47-gmp-staging--not-a-pdf-product)). WriterAgent does **not** edit PDFs and does **not** expose an AcroForm API.

### 3.1 ControlShapes vs paper-form fill

**Slice 1 — paper-form (`plugin/draw/tree.py`, `field_fill.py`, `shapes.py`)**

- `get_tree` marks empty / near-empty text-capable shapes with `fillable=true`, always includes `name` + `geometry` (bbox) on those nodes, and adds `label_hint`: nearest sibling text **to the left** (vertically aligned) or **above** (horizontally aligned). Left wins a distance tie. Slack is 200 units (2 mm) so PDF→Draw imports that barely overlap still match. Heuristic, not a reading-order parser.
- ControlShape nodes include `control.type`, `control.name`, and current `text` / `state` / `selected` so the main agent can see widgets without a forms delegation.
- `shape_upsert` edit accepts **name or index** (integer or dotted path like "2.0.1"). Create can set `Name` so later fills stay stable. An edit of a shape inside a group (by name or dotted index) returns that child's dotted path `index` (e.g. "2.0.1"). `shape_delete` also accepts a dotted index. `shape_fill_fields` still uses `path_index`.
- `shape_fill_fields` (`domain=shapes`) takes `fields: [{name\|index\|path_index\|label_hint, value}, …]` and optional `page`. Resolves via the tree (name-first; `index`/`path_index` disambiguate duplicate names; group children addressable by `path_index`), then `setString` (or ControlShape `Text` / `State`). Missing `value` fails without writing; explicit `null` clears text. Returns per-field ok/fail.

**Slice 2 — live widgets (`plugin/writer/specialized/forms.py`)**

- Descriptions name Writer, Calc, **and Draw/Impress**.
- `form_list_controls` / `form_edit_control` / `form_delete_control` address by **name** (index remains). Optional `page` on Draw/Impress.
- List/edit expose checkbox/radio **State** (0/1/2). Edit `text` stores a date field's `Date` (reported as ISO `date`, also in `shape_get_tree`) and selects a list box item by label or 0-based index (reported as `selected` / `selected_labels`). When `index` is omitted, `name` is the lookup; `new_name` renames. `index` + `name` still means rename (older callers).
- Shared registration stays `ToolWriterFormBase` ∪ `ToolDrawFormBase`. No Draw-only fork.
- `form_create` and `form_generate` return `status: error` (per-field payloads in `details.results`) when any field fails. A finished batch stays `status: ok`. Draw/Impress `form_create` / `form_generate` stack by field `page` (active page if omitted); fields on one page share Y. Calc ignores `page`.
- Calc label and spacer text is appended only to an empty or text cell. A formula or number in the active cell is not passed through `getString()` + `setString()`, which would replace it with literal text.

----

## 4. Service Coverage Notes

### 4.1 `uno_services` Fix Applied ✅

**Completed**: Added `"com.sun.star.presentation.PresentationDocument"` to `uno_services` for core page/summary tools. Shape specialized tools use the four document services from [`SHAPE_TOOL_UNO_SERVICES`](../../plugin/doc/visual_helpers.py) (`shape_upsert`, `shape_delete`, `shape_connect`, `shape_group`, `shape_get_summary`, `shape_align`, `shape_distribute`, `shape_create_diagram`); `shape_fill_fields` stays Draw+Impress only.

Legacy class names in this section (`CreateShape`, `EditShape`, …) map to registered tools: **`shape_upsert`**, **`shape_delete`**, **`shape_connect`**, **`shape_group`** (implementation classes may still be named `ConnectShapes`, `GroupShapes`, `DeleteShape`).

### 4.2 Impress-Only vs Delegated APIs

The following are **Impress-only** (Draw has no equivalent): speaker notes, slide transitions, and Impress slide layouts. Notes, transitions, and layouts are exposed via **`delegate_to_subagent`** (domains `speaker_notes`, `slide_transitions`, `slide_layouts`) and are not on the default main-agent tool list. Slide placeholders are Impress-only and stay on the default list.

**Slide master** tools (`slide_list_masters`, `slide_get_master`, `slide_set_master`) work in both Draw and Impress but are **`slide_masters`** specialized tools—delegate when the user needs master assignment or listing beyond what `get_deck_info` summarizes.

Core **placeholders** remain on the default list (`placeholder_list`, `placeholder_get_text`, `placeholder_set_text`).

> Speaker notes and transition/layout tools use `uno_services = ["com.sun.star.presentation.PresentationDocument"]` only. Master slide tools include both `DrawingDocument` and `PresentationDocument` where applicable.

The Draw/Impress prompt, the delegate enum, and the MCP domain description all come from `catalog_entries_from_base` filtered by the document's probed UNO services. A Draw prompt omits Impress-only tools, domains, and the Impress-only `TOOLS` lines (`IMPRESS_PLACEHOLDER_TOOL_LINE`, `IMPRESS_DESIGN_TOOL_LINE`); detailed placeholder rules live on `placeholder_list` / `placeholder_set_text` rather than a separate `IMPRESS TEXT FILLS` block. Delegating to an Impress-only domain in Draw returns `UNSUPPORTED_DOCUMENT` with `details.available`.

### 4.3 Shared Tools (Draw + Impress + Other Types)

Some tools are implemented in shared modules but work with Draw/Impress:

- **Charts** (`plugin/calc/charts.py`): Chart tools work across all document types that support charts
- **Forms** (`plugin/writer/specialized/forms.py`): Live ControlShape tools inherit from `ToolWriterFormBase` ∪ `ToolDrawFormBase` and work across Writer/Calc/Draw/Impress. Paper-form blanks (empty TextShapes) are a different path — `get_tree` + `shape_fill_fields` / `shape_upsert` — see [§3.1](#31-controlshapes-vs-paper-form-fill).

> This document focuses on Draw/Impress-specific usage of these shared tools.

----

## 5. Roadmap

### 5.1 Priority 1: Fixes (High Impact, Low Effort)

| Task | Effort | Impact | Status |
|------|--------|--------|--------|
| Add `PresentationDocument` to `uno_services` for 9 tools | 1 hour | Unblocks Impress users from core shape/page tools | ✅ **Done** |
| Improve `math_insert` OLE shape sizing (`math_insert.py`) | Medium | Correct default box for formulas without model-supplied width/height | ✅ **Done** — see [§2.4](#24-math_insert-math-domain) |


### 5.2 Priority 2: High-Value Features & Technical Designs

| Feature | UNO Area | User Value | Effort |
|---------|----------|-------------|--------|
| **Batch Diagrams & Flowcharts** | `com.sun.star.drawing` | Single-turn diagram & flowchart creation | ✅ `shape_create_diagram` |
| **Shape Alignment & Distribution** | `com.sun.star.drawing` | Clean, aligned, professional diagram layouts | ✅ `shape_align` / `shape_distribute` |
| **Tables** | TableShape + Model | Insert and edit tables | ✅ `table_insert` + Writer table_* names |
| **Slide Duplicate & Move** | `com.sun.star.drawing.DrawPages` | Reorder, copy, and organize slides | ✅ `slide_duplicate` / `slide_move` / `slide_rename` |
| **Images on slides** | Existing `image_*` tools | Logos and generated images | ✅ `image_insert` (`page`, `x_mm`, `y_mm` in millimetres) |
| **Slide Animations** | `com.sun.star.presentation.Animation*` | Professional presentation builds & entrances | Medium |
| **Slide Show Controls** | `com.sun.star.presentation.Presentation` | Start/stop presentation mode | Low |
| **Layers** | `com.sun.star.drawing.Layer*` | Advanced Draw organization | Medium |

---

#### 5.2.1 Batch Diagrams & Flowcharts (`batch_upsert_shapes` / `shape_create_diagram`)

**Problem:** Generating a 4-step flowchart currently requires 8 sequential tool turns (`shape_upsert` $\times 4$, `shape_connect` $\times 4$).

**Design:** Add a batch creation tool to `domain="shapes"`:
```python
class CreateDiagram(ToolDrawShapeBase):
    name = "shape_create_diagram"
    description = "Create a complete diagram/flowchart with multiple nodes and connectors in a single turn."
    parameters = {
        "type": "object",
        "properties": {
            "page": {"type": "integer", "description": "0-based page index (active page if omitted)"},
            "layout": {"type": "string", "enum": ["horizontal_flow", "vertical_flow", "grid", "custom"], "default": "horizontal_flow"},
            "nodes": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string", "description": "Node identifier for connecting"},
                        "text": {"type": "string", "description": "Text content"},
                        "shape_type": {"type": "string", "default": "rectangle"},
                        "x": {"type": "integer", "description": "X position (1/100mm, optional in auto layouts)"},
                        "y": {"type": "integer", "description": "Y position (1/100mm, optional in auto layouts)"},
                        "width": {"type": "integer", "default": 4000},
                        "height": {"type": "integer", "default": 2000},
                        "fill_color": {"type": "string", "default": "#E8F0FE"},
                    },
                    "required": ["id", "text"]
                }
            },
            "connections": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "from": {"type": "string", "description": "Source node ID"},
                        "to": {"type": "string", "description": "Target node ID"},
                        "line_color": {"type": "string", "default": "#1A73E8"}
                    },
                    "required": ["from", "to"]
                }
            }
        },
        "required": ["nodes"]
    }
```

---

#### 5.2.2 Shape Alignment & Distribution (`shape_align`, `shape_distribute`)

**Problem:** LLM-placed shapes are often slightly misaligned, creating amateurish diagrams.

**Design:** Add alignment tools to `domain="shapes"`:
```python
class AlignShapes(ToolDrawShapeBase):
    name = "shape_align"
    description = "Align multiple shapes to an edge or center axis."
    parameters = {
        "type": "object",
        "properties": {
            "page": {"type": "integer", "description": "0-based page index"},
            "indices": {"type": "array", "items": {"type": "integer"}, "description": "Shape indices to align"},
            "alignment": {
                "type": "string",
                "enum": ["left", "center_horizontal", "right", "top", "center_vertical", "bottom"],
                "description": "Alignment reference axis"
            }
        },
        "required": ["indices", "alignment"]
    }
```
**Implementation:**
- Reads bounding boxes of all target shapes via `getPosition()` / `getSize()`.
- Calculates reference anchor (e.g., minimum $X$ for `left`, average center $X$ for `center_horizontal`).
- Adjusts each shape's position using `setPosition(Point(new_x, new_y))`.

---

#### 5.2.3 Tables (`domain="tables"`)

**Design:** Slide table manipulation uses the specialized table tools in [`plugin/writer/specialized/tables.py`](../../plugin/writer/specialized/tables.py) (`TableInsert`, `TableDelete`, `TableList`, `TableGetCells`, `TableSetCell`, `ManageTableStructure`), which branch on `is_draw(ctx.doc)` (`plugin/framework/doc_type.py`) to delegate to Draw TableShape helpers in [`plugin/draw/tables.py`](../../plugin/draw/tables.py).

**Implementation:**
- `insert_draw_table`: oversized `data` is rejected before any shape is created.
- The grid is grown before `setSize`, so columns and rows share the requested width and height evenly. Growth is one `insertByIndex(index, count)` per axis and the result is verified; cells are then populated via `getCellByPosition(col, row)`.
- The table is built (and cleaned up on failure) under `UndoLock`, then recorded with `add_shape_insert_undo` (`WriterAgent: Insert table`), because `SvxDrawPage::add` records no undo step and grouping LibreOffice's internal sizing steps collapses the table width on redo; undo looks up the shape's current page and z-order, and redo restores the z-order.

---

#### 5.2.4 Slide Lifecycle Operations (`slide_duplicate`, `slide_move`)

**Design:** Expose `DrawBridge.duplicate_slide` and `DrawBridge.move_slide` as first-class core tools in [`plugin/draw/pages.py`](plugin/draw/pages.py):
- `slide_duplicate(page: int, activate: bool = True)`: the copy keeps the source's shape names, except pictures, which get a new `Picture N` name no other shape uses
- `slide_move(from_page: int, to_page: int)` — moves `from_page` to the 0-based `to_page` index and returns `pages` (the final `{index, name, title}` order).
- `slide_rename(page: int, name: str)` — requires a unique name across slides (stripped comparison, including another unnamed slide's `pageN`); if LibreOffice clears the name on store (`SdDrawPage::setName`, localized `STR_PAGE + " "` prefix such as `"Slide 3"`), the tool refuses it (`INVALID_PARAM`) and restores the previous name. When the name changes, a custom `"Rename slide"` undo action restores the previous or new `Name`.
- `slide_set_layout`, `slide_set_transition`, `slide_set_header_footer` (both slide and master), `slide_set_master`, `design_apply`, `placeholder_set_text`, `slide_set_notes`, `table_set_cell`, `apply_ppt_master_native_enhance`, and `slide_add` (including `page=0`) each record one undo step (skipping no-ops). `slide_set_layout` dispatches `.uno:AssignLayout`, `slide_add(page=0)` groups `.uno:InsertPage` plus native or fallback move in `UndoStepOrRollback`, transitions and slide footers use `edit_with_property_undo`, and value/rich-text/master/design edits use `plugin/draw/undo_helpers.py` on top of `compound_undo.add_undo_action` with live re-lookup (so deleted shapes or slides are skipped safely), full EditEngine rich-text snapshot/restore (bold, fields/hyperlinks, bullets), and in-memory master snapshot/recreate for `design_apply` Redo.
- `document_undo`, `document_redo`, `/undo` (`undo_last_agent_edit`), and `slide_delete` (`DrawBridge.delete_slide`) share `SlideSorterGuard` (`plugin/draw/bridge.py`), which switches Impress Slide Sorter view to slide 0 via `show_first_slide_in_sorter` before the UNO edit and restores via `restore_slide_in_sorter` (skipped on disposal). Without this hop, removing any slide while Slide Sorter is on the last slide skips `KeepSlideSorterInSyncWithPageChanges` (`sd/source/ui/view/viewshel.cxx:ViewShell::ImpSidUndo`), lets `CurrentSlideManager::HandleModelChange` (`sd/source/ui/slidesorter/controller/SlsCurrentSlideManager.cxx:252-260`) leave `mpCurrentSlide` null past the new end of the deck, and aborts LibreOffice when `SdUnoSlideView::getCurrentPage` (`sd/source/ui/unoidl/SdUnoSlideView.cxx:129-133`) dereferences it with no null check. `DrawBridge.delete_slide` removes exactly one slide, so it passes `only_on_last=True` to leave other sorter positions alone and afterward restores the previous last slide if an earlier slide was removed or selects the new last slide if the last slide itself was removed (a 2-slide deck stays on slide 0). `document_undo`, `document_redo`, and `/undo` can remove several slides, so they always hop.

`slide_move` first tries LibreOffice's own `.uno:MovePage{First,Up,Down,Last}` dispatch commands (`SlideSorterViewShell` in `sd/source/ui/slidesorter/shell/SlideSorterViewShell.cxx`), which relocate the `SdPage` object itself so shapes, comments, backgrounds, footers, date/time/slide-number settings, `Visible`, speaker notes, transitions, and animations all move intact. Each move wraps its `.uno:MovePage*` sequence in one `WriterCompoundUndo` step (`"Move slide"`) so multi-step moves undo in a single Ctrl+Z. Outside Slide Sorter, it hops `setCurrentPage` through another slide and back to the source twice so the slide/page pane drops any stale or multi-slide selection even when the pane's remembered index already matched the hop slide. On Impress, if the current view does not handle the command (for example when headless or the slide pane is closed), it switches transiently to Slide Sorter (`.uno:DiaMode`), selects the source page, runs the shortest move sequence, verifies the final page order (raising `PageExchangeRollbackError` if an unexpected reorder cannot be undone back to the original order), and restores the previous view mode and active page. The transient Slide Sorter switch is skipped while a VCL drain owner is active (including sidebar chat turns) to avoid nesting VCL event pumps, so those turns rely on the active view (such as the Slide Pane in Normal view) and fall back otherwise. When native move is unavailable (for example headless Draw or a document without a frame), it falls back to cloning the source with `XDrawPageDuplicator.duplicate`, removing the source only after that clone exists, and swapping the clone with neighboring pages until it sits at `to_page`. In the fallback, shapes are moved rather than reconstructed (so groups, graphics, connectors, and charts stay intact) and page name, layout, master, visibility (`Visible`, `IsBackgroundVisible`, `IsBackgroundObjectsVisible`), footer/date/slide-number settings, speaker notes text, transition and sound settings (`TransitionType`/`Subtype`/`Direction`/`FadeColor`, `HighResDuration`, `Change`, `TransitionDuration`, `Sound`, `LoopSound`), and plain-text comments (`createAndInsertAnnotation` with author, initials, date, position, size, and `getString`/`setString` text; character formatting inside comments is not preserved) move along; the fallback does not carry the notes page's own header, footer, date, or number settings, and an unnamed slide (where `pageN` equals `page<Number>`) stays unnamed. Undo entries that hold a page (slide rename, transition, header and footer, and LibreOffice's own layout and header/footer entries) stay with the page object, so after a front insert or move that used the fallback, undoing an earlier one changes the slide now in that position, and a shape or table insert undone before such a front insert is redone onto the slide now in that position. Because the fallback cannot safely copy page `Background` objects or `XAnimationNode` trees, any affected slide that has a custom background or animations refuses the move with `SlideMoveUnsupportedError` (hinting to open the Slide Pane in Normal view or Page Pane in Draw) before mutating the deck. A failed swap is reversed, so a move to index 0 does not leave the deck half-reordered. If a reverse bubble step fails with an error other than disposal or `PageExchangeRollbackError`, `slide_move` raises `PageExchangeRollbackError` and does not return false. False still means every reverse swap finished. `slide_add` and `slide_duplicate` first try LibreOffice's `.uno:InsertPage` (with `WhatLayout`) and `.uno:DuplicatePage` dispatches when the view shows slides (not Notes or Handout) and has a frame, so LibreOffice records a single native `"Insert Slide"` / `"Insert Page"` undo step (and restore the previous page and shape selection outside Slide Sorter). On Impress, `insert_slide_with_undo` resets the slide's and notes page's header/footer, transition, and advance settings that `SdDrawDocument::CreatePage` copies from the preceding slide back to fresh-slide defaults so the result matches `InsertSdPage`. For a front insert (`page=0`), the dispatch inserts after slide 0 and the new slide is then moved to the front inside one `"Insert slide"` step. `slide_duplicate` then gives the copy's shapes the source's names (LibreOffice renames `Box1` to `Box 1`) inside the same undo step. Notes/Handout views and headless/frameless calls fall back to the UNO API path (`create_slide`, or `duplicate_slide` under `UndoLock` so the fallback leaves no stray annotation-rename undo steps). `InsertSdPage` (`sd/source/ui/unoidl/unomodel.cxx`) still inserts **after** `min(count-1, n)`, so a raw `insertNewByIndex(n)` lands at `min(count-1, n)+1` and cannot create a page at index 0. `DrawBridge.create_slide` and `insert_slide_from_master` compensate: they pass the preceding index so a middle insert lands on the requested slot, and a request for index 0 inserts after page 0 (lands at 1) then moves it to index 0 under `UndoLock` (so the move does not leave a partial undo step while `InsertSdPage` itself records none) through the same native-move-then-fallback path as `move_slide` (removing the newly inserted page by handle if the native move cannot restore the slide order, if fallback refuses with `SlideMoveUnsupportedError`, or if the exchange fails and is fully undone). Both return that real index. `slide_add` reports it as `active_page_index` and passes it to master inheritance on the fallback path (the native dispatch inherits the preceding slide's master directly), so `page=0` copies the neighbor's master instead of the new page's own. `slide_add` applies the master and layout before calling `set_current_page_index` when `activate` is true. A failed master or layout on the fallback path still removes the new page and does not switch the view. If `set_current_page_index` returns false, `slide_add` reports the real active index and `view_switch_failed: true`; a live-document failure after insert still removes the new page, and `cleanup_failed: true` in the error details means that removal also failed. Transform `InsertMasterSlide` stores the same returned index as the current slide. Placeholder roles come from `getShapeType()` (`TitleTextShape`, `OutlinerShape`); LibreOffice shapes have no `ClassName` property; untagged text boxes are still not guessed by position.

`slide_move` raises `PageExchangeRollbackError` when an exchange cannot put shapes, comments, or page metadata back (or when a native move or reverse bubble step cannot restore the original slide order). The temporary page stays in the deck only when shape rollback fails; when comment or page metadata rollback fails, the shapes are back and no temporary page remains, though earlier steps of a multi-step move are not undone (so the deck may be partially reordered) and a front insert keeps the new blank slide. The `slide_move` tool returns that message as the tool error. In `SlideCommandEngine.apply`, a failed top-level `UnoCommand` returns error before `SlideCommands`; a command exception returns error with `failed_at`. Earlier successful commands stay in the document under the one `WriterCompoundUndo` step. Speaker notes are copied only when both pages have a notes shape. Non-empty notes on one page and no notes shape on the other abort that exchange, the shapes go back, and `slide_move` returns false. Empty notes on the only side that has a shape stay put. `insert_slide_from_master` removes the new page and raises `Failed to assign master page` when the `MasterPage` write fails. `slide_duplicate` raises `RuntimeError` when `XDrawPageDuplicator.duplicate` returns None and does not change the current page. `slide_set_active` is not a mutation (`is_mutation` is false). It calls `DrawBridge.set_current_page_index`. A false return is the tool error `Failed to set active page.` Disposal is not caught in the tool. `slide_list` returns `[{index, name, title}, ...]` (`index` is 0-based; `title` is the `TitleText` placeholder text or `""`); an unnamed slide reports LibreOffice's 1-based default `pageN` (`sd/source/ui/unoidl/unopage.cxx:getPageApiName`), which shifts when slides move, so `page_entries` marks blank names and `page<index + 1>` with `default_name: True`. `get_draw_context_for_chat` returns the summary as built when it fits in `max_context`. When it does not, the return value is a prefix of `max_context` characters plus a blank line and `[... document truncated ...]`. A shape whose type/position/size cannot be read is listed without the missing fields, and speaker notes are emitted before the shape list so a long shape list cannot truncate them away.

While a text box is open for typing (`DrawBridge.user_edits_text`, which checks that `.uno:ChangeCaseToUpper` is enabled and `controller.getSelection()` is not `None`), `slide_add`, `slide_duplicate`, `slide_move`, and `slide_set_layout` on another slide skip the dispatch command and avoid switching slides, and all four attach `SLIDE_TYPING_WARNING`. `slide_add` and `slide_duplicate` record no undo step in this path and also attach `SLIDE_TYPING_NO_UNDO_WARNING` (`slide_duplicate` adds a third warning when copying the shown slide that the copy may lack text still being typed). `slide_set_layout` still dispatches `.uno:AssignLayout` on the shown slide so `SdPage::SetAutoLayout` does not remove an empty placeholder being edited, attaching only `SLIDE_TYPING_WARNING` there; on another slide it skips dispatch and attaches both `SLIDE_TYPING_WARNING` and `SLIDE_TYPING_NO_UNDO_WARNING`. `slide_move` attaches `_SLIDE_MOVE_NO_UNDO_WARNING` alongside `SLIDE_TYPING_WARNING` only when `last_move_undo_recorded` is false. Before any mutation, `slide_move` (over `from_page..to_page`) and `slide_add` at index 0 (over `0..0`) call `DrawBridge._refuse_exchange_while_editing` and refuse with `USER_IS_TYPING` when the controller page matches no slide (such as Notes view, where `_swap_notes` loses notes text because the edited notes shape ignores the write), when the shown slide falls inside the exchanged range (removing the edited shape closes the edit and can abort LibreOffice on close), or when any slide in the range has a custom background or animations (so the refusal names typing instead of telling the user to open the Slide Pane). `SlideCommandEngine` (`transform_document_structure`) reuses `DrawBridge.user_edits_text` and `assign_layout_with_undo` the same way: while typing, it skips slide switches on success, error, `InsertMasterSlide`, and `DuplicateSlide`, attaches `SLIDE_TYPING_WARNING` on success, preserves `USER_IS_TYPING` only when no earlier step other than a jump was applied, and replaces the bridge's "Nothing was changed" wording when an earlier non-jump step was applied.

`get_draw_context_for_chat` resolves Active Slide/Page Index with `uno_same` (`is`, then `==`). `getCurrentPage()` and `getByIndex()` can be different Python wrappers for one page; bare `is` reported `-1` and the model edited the wrong slide. Shape summary and speaker notes use `active_page is not None`: an empty `XDrawPage` is falsy, and a truthiness check dropped notes on a blank slide.

Speaker notes are the notes-page shape of type `com.sun.star.presentation.NotesShape` (`find_notes_shape`). A header, footer, or date field on that page also implements `getString`/`setString` and can sit ahead of the body. PPT-Master import and native enhance use that lookup. Import still writes the source text when it is empty, because clearing shapes on the slide does not clear the notes page.

---

#### 5.2.5 Images on slides (`image_insert`)

Use the existing Writer/Calc `image_*` tools (`domain="images"`). On Draw/Impress, `image_insert` places a graphic on a page via `_insert_image_to_drawpage`. Position and size are **millimetres** (`page`, `x_mm`, `y_mm`, `width_mm`, `height_mm`). Omitted `x_mm`/`y_mm` centers the image. Do not add a second Draw-only insert tool.

Inserted slide pictures receive a stored `Picture N` name that no other shape in the document uses (under `UndoLock` for embedded inserts, so naming leaves no undo entry that only clears the name). `image_list` stores such a name on each unnamed Draw/Impress picture it reports, under `UndoLock` and with the modified flag put back, so a listed name keeps pointing at the same picture when shapes or slides are deleted, grouped or reordered.

---

### 5.3 Priority 3: Specialized Domains

| Domain | Tools | Use Case |
|--------|-------|---------|
| `shapes` | `shape_upsert`, `shape_delete`, `shape_delete_many`, `shape_get_summary`, `shape_count`, `shape_fill_fields`, `shape_create_diagram`, `shape_align`, `shape_distribute`, `shape_connect`, `shape_group`, `shape_ungroup`, `page_get_info` (`shape_upsert_many` is omitted from the `shapes` sub-agent `delegate_to_subagent(domain="shapes")`; still offered to the Python second-level inner agent, script API, and MCP `direct_flat` / `direct_discovery` including `tool_find`) | Vector graphics, flowcharts, paper-form fill |
| `images` | `image_insert`, `image_list`, `image_delete`, `image_generate` (`source_image='selection'` edits in place) | Images on slides (millimetres) |
| `tables` | `table_insert`, `table_delete`, `table_list`, `table_get_cells`, `table_set_cell`, `table_manage_structure` | Slide tables |
| `animations` | `get_animations`, `set_animations`, `add_animation` | Element entrance/motion builds |
| `slide_transitions` | `slide_get_transition`, `slide_set_transition` | Slide-to-slide advance effects |
| `slide_layouts` | `slide_get_layout`, `slide_set_layout` | Impress slide layouts |
| `slide_masters` | `slide_list_masters`, `slide_get_master`, `slide_set_master` | Presentation templates |
| `speaker_notes` | `slide_get_notes`, `slide_set_notes` | Presenter talking points |
| `page_comments` | `page_comment_list`, `page_comment_add`, `page_comment_delete` | Slide/page sticky notes (annotations) |
| `headers_footers` | `slide_get_header_footer`, `slide_set_header_footer` | Page numbers, dates, footers |
| `charts` | `chart_list`, `chart_get_info`, `chart_upsert`, `chart_delete` | Data visualizations |
| `media` | `insert_audio`, `insert_video`, `control_media` | Multimedia presentations |
| `export` | `export_pdf`, `export_image`, `export_video` | Document output |

### 5.4 Priority 4: Evaluation System Integration

| Task | Effort | Impact |
|------|--------|--------|
| Add `DrawJSONBackend` to prompt optimization | 2-3 hours | Enables Draw/Impress eval without screenshots |
| Extend dataset with Draw/Impress examples | 2 hours | Better model evaluation |
| Add Draw-specific rubrics | 1 hour | Accurate quality assessment |

### 5.5 Priority 5: Future / Nice-to-Have

- **OCR**: Text recognition from inserted images
- **Custom Shows**: Non-linear presentation paths
- **Presenter Console**: Presenter view with notes timer
- **Themes**: Color schemes, font schemes — **no Theme apply API** (M0′). Look = applied `.otp` + master.
- **Templates**: Current-doc restyle is `design_apply`; there is no create-from-template tool.
- **Macros**: Recording and execution
- **Versioning**: Document history and rollback
- **3D Objects**: 3D shape creation and manipulation
- **Guides/Grid**: Custom guides, snap settings

----

## 6. Key UNO Services Reference

### 6.1 Document Services

| Service | Draw | Impress | Purpose |
|---------|------|---------|---------|
| `com.sun.star.drawing.DrawingDocument` | ✅ | ❌ | Vector graphics, diagrams |
| `com.sun.star.presentation.PresentationDocument` | ❌ | ✅ | Slide presentations |

### 6.2 Shape Services

| Service | Purpose |
|---------|---------|
| `com.sun.star.drawing.Shape` | Base shape interface |
| `com.sun.star.drawing.RectangleShape` | Rectangle |
| `com.sun.star.drawing.EllipseShape` | Ellipse/Circle |
| `com.sun.star.drawing.TextShape` | Text box |
| `com.sun.star.drawing.LineShape` | Line |
| `com.sun.star.drawing.ConnectorShape` | Connection line |
| `com.sun.star.drawing.GroupShape` | Grouped shapes |
| `com.sun.star.drawing.CustomShape` | Custom shapes |
| `com.sun.star.drawing.EnhancedCustomShapeEngine` | Complex custom shapes |

### 6.3 Presentation Services

| Service | Purpose |
|---------|---------|
| `com.sun.star.presentation.Slide` | Individual slide |
| `com.sun.star.presentation.MasterPage` | Master slide |
| `com.sun.star.presentation.NotesPage` | Speaker notes page |
| `com.sun.star.presentation.HandoutPage` | Handout page |
| `com.sun.star.presentation.Presentation` | Slide show controller |
| `com.sun.star.presentation.Animation` | Animation effects |
| `com.sun.star.presentation.FadeEffect` | Transition effects |
| `com.sun.star.presentation.AnimationSpeed` | Transition timing |
| `com.sun.star.presentation.SlideLayout` | Layout types |

### 6.4 Drawing Services

| Service | Purpose |
|---------|---------|
| `com.sun.star.drawing.Layer` | Drawing layer |
| `com.sun.star.drawing.LayerManager` | Layer management |
| `com.sun.star.drawing.DrawPage` | Drawing page (Draw: page, Impress: slide) |
| `com.sun.star.drawing.DrawPages` | Collection of pages |
| `com.sun.star.drawing.MasterPages` | Collection of masters |

----

## 7. Testing Notes

- All Draw tools should be tested with both **Draw** and **Impress** documents
- Test with **headless LibreOffice** (some UNO calls behave differently)
- Test with **empty documents**, **single-page**, and **multi-page** scenarios
- Test **shape types**: rectangle, ellipse, text, line, connector, custom
- Test **edge cases**: deleting last slide, grouping all shapes, etc.

**Recommended test additions:**
- `tests/draw/test_draw_uno.py` - Draw/Impress UNO shape and page coverage (tree blanks, name-based `shape_upsert`)
- `tests/draw/test_tree.py` / `tests/draw/test_field_fill.py` - blank detection, label hints, `shape_fill_fields` resolve
- `tests/draw/test_draw_specialized_tiers.py` - Specialized tier registration
- `tests/draw/test_draw_forms_uno.py` - ControlShapes (list/edit by name, checkbox State) + `shape_fill_fields`
- `tests/draw/test_headers_footers.py` - Headers/footers
- `tests/draw/test_designs.py` / `test_designs_uno.py` - PathSettings list, current-doc Metropolis clone+assign
- Ungroup and group in Writer have no UNO test `[3403]`
- `page_get_objects` labels geometry `position_relative_to='anchor'` for rotated box shapes whose x/y come from the `Transformation` centre; add one UNO test with a paragraph-anchored rotated shape on a page other than 1 `[3690]`
- Tests could take the created shape from the tool result instead of refetching it (needs a product change `[3345]`; shape tests outside `tests/draw/` may still refetch without the shared helper `[3362]`). A Draw test for unnamed `shape_upsert_many` creates on a page that already has a `Shape<n>` `[3450]`. Other Draw tests rely on a fixed sleep after tools that create many proxies `[3424]`; "raw close" rename `[3425]`; two Draw `_exec_tool` wrappers `[2617]`; a shared BMP-reading helper if a third test needs one `[3456]`

----

## 8. Architecture Notes

### 8.1 Shared vs Separate Implementation

| Approach | Pros | Cons |
|----------|------|------|
| **Shared tools** (current) | Single implementation, consistent behavior | Need to handle both Draw and Impress quirks |
| **Separate tools** | Optimized for each document type | Code duplication, maintenance burden |

**Current approach**: Shared tools with `uno_services` covering both types.

### 8.2 Writer vs Draw/Impress Shape Differences

When using shape tools in Writer:
- Shapes are anchored to text (`AnchorType`, `AnchorPageNo`)
- Must set `AnchorType` before `page.add()` for visibility
- Custom shapes need `EnhancedCustomShapeGeometry` before anchoring

In Draw/Impress:
- Shapes have absolute positioning
- No anchoring required
- Custom shapes still need engine + `CustomShapeGeometry` **before** `page.add` (post-add Type swap can abort soffice)

The current `create_shape` implementation handles both cases with conditional logic.

### 8.3 Bridge Pattern

The `DrawBridge` class (`plugin/draw/bridge.py`) provides a unified interface for:
- Page/slide management (Draw/Impress `getDrawPages`)
- Shape creation
- Document navigation

For **shape tools**, the same bridge also routes Calc through `getDrawPages()` (one page per sheet), and wraps Writer, which exposes only `getDrawPage()`, as a one-page collection. Slide insert/delete/duplicate still require a real Draw/Impress `XDrawPages`.

This pattern could be extended to other domains.

----

## 9. Future ideas (from Opus prompt review, Nov 2026)

These ideas came out of an Opus review of the Draw and Impress prompts and tools in November 2026. They are recorded here so they are not forgotten. They are not scheduled work. Some are harder, or would be useful later, but they were deferred for the reasons below.

- **Exposing nested tool schemas (review row 3, schema half only).** The structured-result half of this row (status, created and changed shape names, page, counts, warnings) shipped in PR 3562. The deferred half is: optionally let the outer agent see the nested tool schemas of a `shapes` delegation, so it can check arguments instead of writing a prose task and getting prose back. Deferred because exposing nested schemas redesigns delegation.

- **OCR overlap (review row 9).** The prompt requires vision delegation for OCR even though `get_image` already lets the model see the image. The idea is to have `get_image` return OCR text alongside pixels, or to have `get_image` say: for text extraction call vision. Deferred because it overlaps vision/OCR design.

- **Delegation payload rules (review row 10).** Mechanical rules tell the model not to paste document data into `task`, to name a location instead, to pass user text verbatim, and how to word img2img. The idea is to let `delegate` accept structured refs (`page`, `shape_name`, `range`) as fields instead of prose conventions. Deferred because this is an API shape change to delegation.

- **Routing rules (review row 11).** `python` vs `shapes` for computed shapes, `document_research` for any other file, `web_research` for public topics, and never ask where a file is. Routing by keyword is brittle. Keep the user-facing part (never ask the user to upload) in the prompt; let a wrong domain return a redirect error. Deferred as a later routing-error design.

- **Peer protocol (review row 12).** After a peer message, stop tool use; peer work must be delivered via `document_research` `send_peer_result`; a peer result must not be acked. A multi-state protocol is enforced only by model memory. The idea is to have the runtime deliver peer results automatically at turn end and block extra tool calls while waiting. Deferred because it changes the peer-delivery runtime.

Review row 14: `document_undo` now refuses with `UNDO_USER_EDIT` when the document changed after the agent's last recorded edit, or when no agent step is remembered, unless `include_user_edits` is true.

----

## 10. References

- [LibreOffice API Reference — Draw](https://api.libreoffice.org/docs/idl/ref/interfacecom_1_1sun_1_1star_1_1drawing_1_1XDrawPage.html)
- [LibreOffice API Reference — Presentation](https://api.libreoffice.org/docs/idl/ref/interfacecom_1_1star_1_1presentation_1_1XPresentation.html)
- [LibreOffice Draw/Impress UNO Examples](https://wiki.documentfoundation.org/Documentation/DevGuide/Drawings/Tutorial)
- [Writer specialized toolsets](../writer/specialized-toolsets.md) — Architecture reference
- [Peer messaging](../chat/peer-messaging.md) — Writer ↔ Calc ↔ Draw async `peer_send_work / peer_send_result`; Draw is a v1 peer, not a mega-agent tool list
- [AGENTS.md](../../AGENTS.md) — Project overview

---

## Open

- `[feature M many]` Slide and shape animations for Impress (`get_animations`, `set_animations`, `add_animation`). (§ 5.2 Priority 2: High-Value Features & Technical Designs)
- `[feature S many]` Slide show controls to start and stop a presentation. (§ 5.2 Priority 2: High-Value Features & Technical Designs)
- `[feature M few]` Draw layer management tools. (§ 5.2 Priority 2: High-Value Features & Technical Designs)
- `[feature M few]` Insert and control audio and video media on slides. (§ 5.3 Priority 3: Specialized Domains)
- `[feature M many]` Export tools for PDF, image and video output from Draw and Impress. (§ 5.3 Priority 3: Specialized Domains)
- `[feature L few]` Custom shows, timings and rehearse, and a presenter console with a notes timer. (§ 5.5 Priority 5: Future / Nice-to-Have)
- `[feature M few]` Guides and grid control (snap settings, custom guides) and 3D shape creation. (§ 5.5 Priority 5: Future / Nice-to-Have)
- `[eng M few]` Extend prompt optimization with Impress examples and Impress-specific rubrics in `scripts/prompt_optimization/dataset.py` (Draw already has `DrawWorld` in `scripts/prompt_optimization/eval_worlds.py`, `LOBackend` `"draw"` / `get_draw_export()` in `scripts/prompt_optimization/tools_lo.py`, and Draw examples `FLOWCHART_GEN`, `ORG_CHART_GEN`, `SOLAR_SLD_GEN` with rubrics in `scripts/prompt_optimization/dataset.py`). (§ 5.4 Priority 4: Evaluation System Integration)
- `[idea L few]` Let the outer agent see nested tool schemas of a `shapes` delegation to check arguments instead of exchanging prose. (§ 9. Future ideas (from Opus prompt review, Nov 2026))
- `[idea M few]` Return OCR text from `get_image` alongside the pixels so OCR no longer needs a vision delegation. (§ 9. Future ideas (from Opus prompt review, Nov 2026))
- `[idea M few]` Let `delegate` accept structured refs (`page`, `shape_name`, `range`) instead of prose conventions in `task`. (§ 9. Future ideas (from Opus prompt review, Nov 2026))
- `[idea M few]` Replace keyword routing rules with a redirect error returned when a delegation uses the wrong domain. (§ 9. Future ideas (from Opus prompt review, Nov 2026))
- `[idea L few]` Deliver peer results automatically at turn end and block extra tool calls while waiting, instead of relying on model memory for the protocol. (§ 9. Future ideas (from Opus prompt review, Nov 2026))
- `[feature S few]` Draw cannot reach the document-property tools, because the `fields` domain is Writer-only `[4687]`.
