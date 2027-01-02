# Jupyter Notebook Import & Interactive Execution (`.ipynb`)

Back to the [core NumPy and Python guide](../enabling_numpy_in_libreoffice.md).

WriterAgent and LibrePy can **read** Jupyter notebooks (nbformat v4) and **import** them into an open LibreOffice Writer document. Imported code cells are editable **form TextFields**; you can **run** them with the in-document **▶** button against a **shared Python kernel** per document (`notebook:…` session — same venv worker as LibrePy/WriterAgent scripting, not a Jupyter server).

## UI — where Run All / Run From Here / Stop appear

These three commands are **notebook chrome**, not Writer chrome. They must not pollute menus or toolbars for every Writer file.

| Surface | When it appears |
|---------|-----------------|
| **In-document ▶** | Every imported code cell (unchanged). Ordinary Writer docs never have these buttons. |
| **Sidebar hamburger** | Writer **and** `has_notebook_registry(doc)` is true (`WriterAgentNotebookJson` with at least one code cell). Items sit directly below **Reset Python Session**. |
| **LibrePy / WriterAgent menubar** | **Never.** Addons.xcu `Context=TextDocument` is every Writer document — too wide. |
| **WriterAgent toolbar** | **Never.** Same reason. |
| **Calc / Draw / Impress / ordinary Writer** | **Never** — no menu, toolbar, or hamburger entries. |

Addons.xcu cannot gate on a user-defined document property, so there is no native-menu hide path that stays off ordinary Writer. The hamburger already builds its list in Python and is the existing overflow menu — not a second menu system.

---

## Executive Summary & Application Scope

| Capability | Target App | Architecture | Reference Doc |
|------------|------------|--------------|---------------|
| **Jupyter Notebook (`.ipynb`)** | **Writer** | Flowing text document, in-flow code `TextField`s, ▶ push buttons, `notebook:…` shared venv kernel | **This document** |
| **Formula Python (`=PY()`)** | **Calc** | In-cell spreadsheet formula execution, native Calc dependency DAG | [`../enabling_numpy_in_libreoffice.md`](../enabling_numpy_in_libreoffice.md) |
| **Convert Sheet to Python** | **Calc** | Translates Calc formulas into `=PY()` | [`../calc/spreadsheet-to-python-import.md`](../calc/spreadsheet-to-python-import.md) |

> [!NOTE]
> **Why Writer for `.ipynb` notebooks?**
> Jupyter notebooks are linear, flow-based document structures consisting of rich Markdown text, headings, figures, and code cells. LibreOffice Writer's document flow and form control model (`ControlShape`, `TextField`) naturally mirror notebook cell layouts. In Calc, spreadsheet models are grid-based; Python integration there centers on `=PY()` formulas and sheet-to-Python translation rather than importing `.ipynb` notebook flows.

---

## Table of Contents

1. [UI — where Run All / Run From Here / Stop appear](#ui--where-run-all--run-from-here--stop-appear)
2. [Shipped vs Deferred](#shipped-vs-deferred)
3. [How to Use](#how-to-use)
4. [Run a Code Cell](#run-a-code-cell)
5. [Document Layout (per notebook cell)](#document-layout-per-notebook-cell)
6. [Architecture & Execution Flow](#architecture--execution-flow)
7. [Interactive Development Roadmap (Phases 0–6)](#interactive-development-roadmap-phases-06)
8. [Limits and Stats](#limits-and-stats)
9. [Debugging Import and Run](#debugging-import-and-run)
10. [Implementation & PyUNO Lessons](#implementation--pyuno-lessons)
11. [Developer Reference & Module Map](#developer-reference--module-map)

---

## Shipped vs Deferred

| Shipped (2026-08) | Deferred |
|-------------------|----------|
| **Vendored nbformat v4 read** — [`plugin/contrib/nbformat/`](../../plugin/contrib/nbformat/): `read_ipynb(path)`, `reads(json_string)` → `NotebookNode` with `rejoin_lines` | **nbformat v3** upgrade path |
| **File → Open** — native `.ipynb` import filter ([`import_filter.py`](../../plugin/notebook/import_filter.py)); TypeDetection registry | Append-into-open-document menu (Phase 3) |
| **Import engine** — [`writer_importer.py`](../../plugin/notebook/writer_importer.py): ATX `#`/`##` headings, fenced code (``` and ~~~, Text Body, line breaks inside one paragraph), `* `/`- ` lists (nested + `<ol start=N>`), `>` blockquotes, `**bold**` / `*italic*`, `[text](url)` hyperlinks, HTML `<img>`/`<a>`, in-flow code fields, output text + images; `zxx` spellcheck-off locale; leftover list `NumberingRules` cleared after HTML list insert | GFM tables, hover-only play, collapsible cells |
| **Notebook registry (Phase 0)** — [`cell_registry.py`](../../plugin/notebook/cell_registry.py): `WriterAgentNotebookJson`, stable `cell_id` (UUID), output bookmarks `nb_out_*`, `WriterAgentNotebookSourcePath` | Export back to `.ipynb` (Phase 5 roadmap) |
| **Run code cell (Phase 1)** — in-flow ▶ **push** button + [`notebook_controls.py`](../../plugin/notebook/notebook_controls.py) + [`notebook_runner.py`](../../plugin/notebook/notebook_runner.py); shared `notebook:…` kernel; re-run **replaces** output (`setString("")`); no VCL pump during execute (LayoutIdle livelock) | Cell CRUD, sidebar (Phases 3–4 roadmap) |
| **Run All / Run From Here / Stop (Phase 2)** — sidebar hamburger only, and only when `has_notebook_registry(doc)` is true (Writer with at least one code cell; not ordinary Writer / Calc / Draw; not menubar or review toolbar); registry-order sequence; drain **between** cells only; Stop skips the remainder (busy guard does not block Stop). ▶ is wired once per document. Chat **Stop** also skips the remainder when a chat drain owns that Run All | — |
| **Control lookup** — [`form_lookup.py`](../../plugin/notebook/form_lookup.py) indexes `ControlShape` models on the document draw page (required for wiring ▶ buttons) | Batched background image decode |
| **Reset Python Session** — clears an existing `notebook:…` worker session for a Writer document that has a registry, sets the execution counter to 1, and does not create a worker session or `WriterAgentPythonSessionId` when none exists ([`session_manager.py`](../../plugin/scripting/session_manager.py)) | `notebook.enable_interactive` / Settings UI keys |
| **Output images** — `image/png`, `image/jpeg`, `image/webp`, `image/gif` in `display_data` / `execute_result`, and markdown images whose bytes are WebP or GIF | JSON schema validation (`fastjsonschema`), `traitlets`, `jupyter_core` |
| **Tests** — [`tests/contrib/test_nbformat_read.py`](../../tests/contrib/test_nbformat_read.py), [`tests/notebook/`](../../tests/notebook/) (pytest) including [`tests/notebook/test_import_filter.py`](../../tests/notebook/test_import_filter.py), plus live Writer smoke [`tests/notebook/test_writer_importer_uno.py`](../../tests/notebook/test_writer_importer_uno.py), [`tests/notebook/test_notebook_runner_uno.py`](../../tests/notebook/test_notebook_runner_uno.py), [`tests/notebook/test_notebook_controls_uno.py`](../../tests/notebook/test_notebook_controls_uno.py), and [`tests/notebook/test_import_filter_uno.py`](../../tests/notebook/test_import_filter_uno.py) | Pixel-click FilePicker (optional manual) |

---

## How to Use

**File → Open** — **File → Open…**, desktop double-click, Open Recent, or `soffice notebook.ipynb` creates a new Writer document and imports the notebook (no FilePicker, no completion dialog). There is no menu entry to append into an already-open document.

Click **▶** beside any code cell to execute it. Each notebook document is wired once: a later view or load event does not attach a second ▶ listener. On an imported notebook, the sidebar hamburger lists **Run All** (every code cell in registry order), **Run From Here** (from the code cell at or after the view cursor), and **Stop** (skip cells that have not started). The cell already running finishes: that wait does not pump the UI, so the Stop click is handled between cells. While a chat send owns the UI, the chat **Stop** button skips the same not-yet-started cells. Those three hamburger items do **not** appear on ordinary Writer documents, Calc, Draw, the menubar, or the review toolbar.

---

## Run a Code Cell

| Action | Behavior & Rules |
|--------|------------------|
| **Run one cell** | Click the in-flow **▶** push button immediately preceding the code `TextField`. |
| **Run All** | Sidebar hamburger **Run All** on a notebook document only (`WriterAgentNotebookJson` with at least one code cell). Executes code cells in `state.code_cells` order. Empty fields are skipped. A missing code field is logged and skipped. A traceback is written under the failing cell and the batch continues (Jupyter). |
| **Run From Here** | Sidebar hamburger **Run From Here** on a notebook document only. Starts at the code cell at or after the current selection (code field, `nb_out_*` bookmark, or table cell). Selection before the first code cell is the same as Run All. |
| **Stop** | Sidebar hamburger **Stop** on a notebook document only, and the chat **Stop** button while a chat send owns the UI. Skips code cells that have not started in a Run All / Run From Here sequence. When the frame (or active document, when no frame is given) resolves to a document with a `RuntimeUID`, Stop signals only that document's run. The cell already executing runs until the worker returns: both Stop buttons share that UI thread, and the wait does not pump events (`pump_idle=False`, LayoutIdle). Between cells, hamburger Stop is delivered by `flush_ui_idle` when no drain owns the pump. A chat-owned Run All uses `pump_ui_idle` instead: `flush_ui_idle` does not pump while that drain is active, and chat Stop latches send cancellation rather than the notebook flag. A ▶ during Run All is skipped (`busy`); Stop is not blocked by that guard between cells. |
| **Shared variables** | All code cells in the document share one `notebook:…` Python namespace (like a Jupyter kernel). Variables assigned in earlier cells are available in later cells. |
| **Execution count** | Resets to 1 on document load or **Reset Python Session**. Each execution (including re-clicks and errors) increments the counter by 1 (`In [n]`). |
| **Reset kernel** | **LibrePy / WriterAgent → Reset Python Session** clears an existing notebook kernel and sets the counter to 1, and a notebook that has never run does not gain a worker session. |
| **Errors** | Tracebacks appear in **WriterAgent Notebook Output** directly under the code field. Single-cell execution errors do not trigger popups. |
| **Sandbox AST policy** | User code runs in the user venv via `venv_worker.py` and is subject to standard WriterAgent AST safety rules. |

---

## Document Layout (per notebook cell)

Each imported cell is styled to mimic Jupyter notebook structure without raw layout chrome:

| Cell Type | Structure in Writer |
|-----------|---------------------|
| **Markdown** | Rendered CommonMark: ATX `#` → Heading 1, `##+` → Heading 2; lists as Writer bullet styles; blockquotes; inline bold/italics/code; hyperlinks; embedded images. |
| **Code (Gutter)** | **`WriterAgent Notebook In`** style — `In [n]:` prompt with the small ▶ button (`nb_run_{hex}`) on that same paragraph. |
| **Code (Body)** | In-flow `TextField` (`nb_cell_{index}_code`, Liberation Mono, light gray fill, hairline border) followed by invisible bookmark `nb_out_{hex}`. A code field taller than the page body keeps that cap and turns on `VScroll`. |
| **Outputs** | Stream outputs and tracebacks rendered in **WriterAgent Notebook Output** (monospace, parented on Preformatted Text when that style exists, else Text Body) directly below the field. That style's following style is Text Body, so Enter after an output starts a normal paragraph; Preformatted Text is left unchanged. If the notebook output style cannot be created, import and re-run fall back to Preformatted Text so the paragraph is not Text Body — Text Body is a cell boundary, and a re-run would otherwise leave the old stdout in place. Output-styled paragraphs are cleared even when their text starts with `In [n]:`. A re-run removes output down to the first note or table (including a table directly after the code field), groups clearing, output insertion, and the `In [n]:` update into one Undo step, and keeps the note, the table, and everything below them. Re-running replaces existing stdout and output images without duplicating paragraphs: each output image sits in its own paragraph below the cell's text output (with one blank line before the next cell or table), and only images titled `Notebook cell output` (or whose `Description` begins with `Notebook cell output` after `.docx` export merges `Title` into `Description`, tdf#148952) are cleared so markdown images are left in place. Output images from documents imported before this change share the markdown image title, so they are left in place; clearing stops at them, so any stdout below them in that cell also stays, and reimporting the notebook gives a clean slate. A plot that fails to decode or insert, on import or on rerun, becomes an output-styled paragraph `[image output omitted]` that the next rerun clears, rather than a blank line. One cell that throws does not abort the import: a Text Body paragraph `[Notebook cell N could not be imported]` is written and later cells still import. A closed document still aborts the import. |

---

## Architecture & Execution Flow

```mermaid
flowchart TB
    subgraph ui [Writer UI main thread]
        Btn["▶ Push button XActionListener"]
        Registry[WriterAgentNotebookJson]
        Lookup[form_lookup draw page index]
        Importer[writer_importer output + zxx locale]
    end
    subgraph host [Host Python]
        Runner[notebook_runner.py]
        SM[notebook_session_id]
        Controls[notebook_controls wire_all]
    end
    subgraph child [venv worker]
        Harness[worker_harness]
        Sandbox[venv_sandbox session cache]
    end
    Btn --> Runner
    Controls --> Lookup
    Controls --> Btn
    Runner --> Registry
    Runner --> SM
    SM -->|session_id notebook:doc| Runner
    Runner -->|run_code_in_user_venv| Harness
    Harness --> Sandbox
    Runner -->|stdout result images| Importer
```

---

## Interactive Development Roadmap (Phases 0–6)

### Phase 0: Document Notebook Model — **Shipped**
- Document-level registry (`WriterAgentNotebookJson` in `UserDefinedProperties`).
- Per-cell metadata (`cell_id` UUID, `output_start_bookmark`, `execution_count`).
- Kernel `notebook:…` session lifecycle integration in `session_manager.py`.

### Phase 1: Single Cell Execution — **Shipped**
- In-flow ▶ push buttons (`nb_run_{hex}`) with `XActionListener` attached via form controller.
- Code field retrieval (`read_code_from_field`), execution via `run_blocking_in_thread(..., pump_idle=False)` (no `processEventsToIdle` during the wait — LayoutIdle livelock).
- Per-document re-entrancy guard so a second ▶ cannot interleave registry/output mutation.
- In-place output clearing (`clear_cell_output`) and replacement without paragraph leakage. A table under a cell stays when the cell is run again.

### Phase 2: Run All, Run From Here, Stop — **Shipped**
- Chrome: hamburger items only, and only when `has_notebook_registry(doc)` is true (Writer with at least one code cell). Not on the LibrePy / WriterAgent menubar, not on the WriterAgent toolbar, not on ordinary Writer / Calc / Draw.
- **Run All** executes code cells in sequence with UI event drains **between** cells — never `processEventsToIdle` during `execute_code` (same `LayoutIdle` livelock as post-import flush on notebooks with many in-flow form controls).
- **Run From Here** execution from current selection.
- **Stop** sets a per-document flag checked between cells (after `flush_ui_idle`). It does not abort the cell whose `execute_code` wait is already on the UI thread: that wait does not pump VCL (`pump_idle=False`), so the hamburger click is not dispatched until the worker returns. In `[n]` / outputs update for the cell that finished. Remaining cells do not start.

### Phase 3: Cell CRUD & Re-import Merge — **Planned**
- Interactive addition, deletion, and reordering of code and markdown cells.
- Re-import dialog offering overwrite vs. merge choices.
- Do **not** mutate Standard / Heading 1/2 to `zxx` on append/merge — use notebook-owned styles so the user's document keeps spellcheck. (`_apply_no_spellcheck_for_import` is safe only because File → Open targets a fresh doc.)

### Phase 4: Notebook Sidebar & Controls — **Planned**
- Dedicated sidebar panel listing notebook outline, cell status, clear outputs, and kernel status.

### Phase 5: Export to `.ipynb` — **Planned**
- Serializer walking document cell registry and text fields to generate valid `.ipynb` nbformat v4 files.

### Phase 6: In-Kernel Host RPC Proxy — **Shipped**

Notebook code cells call [`run_code_in_user_venv`](../../plugin/notebook/notebook_runner.py) (no `python_tool_domain` restriction); [`host_rpc.py`](../../plugin/scripting/host_rpc.py) treats `None` domain as unrestricted host RPC (re-entry guard only).

---

## Limits and Stats

| Metric | Limit / Default |
|--------|-----------------|
| Code-cell source | Full text stored in form field (height capped, VScroll enabled) |
| Markdown, raw text, and output | 50,000 chars (truncated with warning marker) |
| Max outputs per code cell | 200 outputs |
| Max embedded image size | 8 MiB decoded (base64 is capped by decoded size, about 4/3 of the character length) |
| Execution timeout | `scripting.python_exec_timeout` (default 10s) |
| Markdown remote images | Up to 8 http(s) fetches per import and 4 seconds total, each fetch at most 2 seconds, chunked so a slow server cannot run past that fetch's slice of the budget; redirects still followed; no settings kill-switch yet (Phase 4, still noted in [`writer_importer.py`](../../plugin/notebook/writer_importer.py)). |

---

## Debugging Import and Run

Log messages are written to `writeragent_debug.log` next to `writeragent.json`.

```bash
tail -f ~/.config/libreoffice/4/user/writeragent_debug.log
```

Useful log indicators:
- `notebook import start` / `complete`
- `notebook import attach_form_listener elapsed_ms=… attached_views=… code_cells=…`
- `notebook controls: no form controller container; ▶ clicks will not run (N code cells)` (logged once per document if container not yet realized)
- `notebook run cell index=… field=nb_cell_… status=ok`

Native test suite execution:
```bash
# Live Writer import & execution smoke test
.venv/bin/python plugin/testing_runner.py tests/notebook/test_writer_importer_uno.py

# Live ▶ push button click & action listener test
.venv/bin/python plugin/testing_runner.py tests/notebook/test_notebook_runner_uno.py
```

---

## Implementation & PyUNO Lessons

- **QueryInterface:** Always use `uno.getTypeByName(...)` (for example `com.sun.star.awt.XButton` and `com.sun.star.view.XFormLayerAccess` in [`notebook_controls.py`](../../plugin/notebook/notebook_controls.py)) rather than raw IDL class imports.
- **Control Lookup:** Look up form controls via `doc.getDrawPage()` rather than iterating body `TextPortionType == "Frame"`.
- **Wire Timing:** Attach a single form-level `XActionListener` on the form controller container after import; do not query control views per button click. Detach queries `com.sun.star.awt.XButton` the same way attach does, and one disposed control does not skip the remaining buttons. `prune_dead_listeners` drops a listener only when it is still registered and its RuntimeUID document is gone; an `id:` key (no RuntimeUID) stays until OnUnload or `on_disposing`.
- **Paragraph Mutations:** Never use `setString()` on paragraph ranges containing `AS_CHARACTER` controls, as this deletes the form shapes. Rewrite text portions specifically. A Writer text cursor’s `createEnumeration()` yields paragraphs; text portions come from that paragraph’s `createEnumeration()` (`TextPortionType`).
- **Spellcheck:** Set locale to `zxx` (no linguistic content) on imported notebook paragraphs to prevent spellcheck squiggles on code blocks.
- **HTML list insert:** StarWriter `insertDocumentFromURL` leaves `NumberingRules` on the last list item; a following paragraph break inherits that leftover (often nested-ul `NumberingLevel=1`). Do **not** pre-clear numbering on the list insertion cursor — a 1-item `<ol start="N">` then imports as plain text. For that 1-item fragment, promote the merge para to outer-list `NumberingLevel=0` and restart at N (same style as the previous level-0 `<ol>`). After list insert, clear leftover numbering only on an empty trailing paragraph (`exit_list=True`). Always clear on body/h2/blockquote/markdown-image insertion so those blocks are not leftover bullets.
- **Markdown HTML detection:** `_html_img_and_a_to_markdown` and `_looks_like_html` mask fenced code blocks and single-paragraph inline code spans behind placeholders first, so `<img>` / `<a>` inside code stay literal and an `<a>` whose label contains inline code still converts. Outside code, `_looks_like_html` treats void tags, bare `<p>`, open tags with attributes (`<tag attr=…>`), and tags with a matching close tag as HTML, keeping comparisons and type names such as `x<y and a>b` or `List<String>` on the markdown path.

---

## Native File Import Filter Registration (`.ipynb` via UNO)

`.ipynb` is registered as a native LibreOffice file import filter.

**How to Use:**
- Open `.ipynb` files via **File → Open...**, desktop double-click, Open Recent, or CLI (`soffice notebook.ipynb`). This creates a new Writer document and imports the notebook contents with no FilePicker and no completion message box.
- Open Recent works because LibreOffice records the `.ipynb` URL and detects the file type by extension upon reopening (saving as `.odt` creates a separate recent item).

### 1. PyUNO Import Filter Component (`plugin/notebook/import_filter.py`)

A lightweight UNO component implementing `XFilter`, `XImporter`, `XServiceInfo`, and `XExtendedFilterDetection`. LibreOffice calls `filter()` on a Dummy-N thread while the main thread waits. Do not call `@main_thread_only` helpers from that path. Document identity in that path uses `get_runtime_uid`. Do not marshal back to the main thread from the filter (host already waiting; deadlock #402).

```python
import logging
import os
import sys

# --- Minimal stdlib-only bootstrap ---
_this = os.path.abspath(__file__)
for __ in range(3):  # plugin/notebook/import_filter.py → plugin/notebook/ → plugin/ → extension root
    _this = os.path.dirname(_this)
if _this not in sys.path:
    sys.path.insert(0, _this)

from plugin.framework.uno_bootstrap import ensure_plugin_on_path

ensure_plugin_on_path(__file__, levels_up=3, also_add_plugin_dir=True, also_add_lib=True, also_add_vendor=True)

import uno
import unohelper
from com.sun.star.document import XFilter, XImporter, XExtendedFilterDetection
from com.sun.star.lang import XServiceInfo

log = logging.getLogger("writeragent.notebook")

IMPL_NAME = "org.extension.writeragent.JupyterNotebookImportFilter"
_SUPPORTED_SERVICE_NAMES = (
    "com.sun.star.document.ImportFilter",
    "com.sun.star.document.ExtendedTypeDetection",
)


def _url_from_descriptor(descriptor):
    for prop in descriptor:
        if prop.Name == "URL":
            return str(prop.Value or "")
    return ""

class JupyterNotebookImportFilter(unohelper.Base, XFilter, XImporter, XServiceInfo, XExtendedFilterDetection):
    def __init__(self, ctx):
        self.ctx = ctx
        self.target_doc = None

    # XExtendedFilterDetection: returns (type_name, descriptor)
    def detect(self, Descriptor):
        descriptor = tuple(Descriptor or ())
        file_url = _url_from_descriptor(descriptor)
        type_name = "writer_WriterAgent_Jupyter_Notebook" if file_url.lower().endswith(".ipynb") else ""
        return type_name, descriptor

    # XImporter: LibreOffice sets the newly instantiated target Writer document
    def setTargetDocument(self, Document):
        self.target_doc = Document

    # XFilter: Triggered on File -> Open / double-click
    def filter(self, aDescriptor):
        try:
            file_url = _url_from_descriptor(aDescriptor)
            if not file_url or not self.target_doc:
                return False

            # Weight: keep ExtendedTypeDetection probes light until filter() actually imports.
            from plugin.notebook.writer_importer import import_ipynb_to_writer

            file_path = uno.fileUrlToSystemPath(file_url)
            import_ipynb_to_writer(self.target_doc, file_path, ctx=self.ctx)
            return True
        except Exception:
            log.exception("Failed to import notebook")
            return False
        finally:
            self.target_doc = None

    def cancel(self):
        pass

    # XServiceInfo
    def getImplementationName(self):
        return IMPL_NAME
    def supportsService(self, ServiceName):
        return ServiceName in self.getSupportedServiceNames()
    def getSupportedServiceNames(self):
        return _SUPPORTED_SERVICE_NAMES

g_ImplementationHelper = unohelper.ImplementationHelper()
g_ImplementationHelper.addImplementation(JupyterNotebookImportFilter, IMPL_NAME, _SUPPORTED_SERVICE_NAMES)
```

### 2. Registry Configurations (`.xcu`)

- **`TypeDetection/Types.xcu`**: Registers file extension `ipynb` and MIME type `application/x-ipynb+json`.
- **`TypeDetection/Filters.xcu`**: Maps `writer_WriterAgent_Jupyter_Notebook` to `com.sun.star.text.TextDocument` and FilterService `org.extension.writeragent.JupyterNotebookImportFilter` with flags `IMPORT ALIEN 3RDPARTYFILTER`.
- **`TypeDetection/Misc.xcu`**: Registers `org.extension.writeragent.JupyterNotebookImportFilter` under `DetectServices` for `writer_WriterAgent_Jupyter_Notebook`.
- **`META-INF/manifest.xml`**: Registers `plugin/notebook/import_filter.py` and the TypeDetection `.xcu` files as active extension entries (generated from `scripts/manifest_registry.py`). Checkout sources live under `extension/registry/...`; the OXT / `make release` tree remaps that prefix to `registry/...`.

---

## Developer Reference & Module Map

| Module | Location | Purpose |
|--------|----------|---------|
| `cell_registry.py` | [`plugin/notebook/cell_registry.py`](../../plugin/notebook/cell_registry.py) | Document registry serialization, cell UUIDs, bookmarks, execution counter; one bad cell is skipped and logged; unknown version yields no registry |
| `writer_importer.py` | [`plugin/notebook/writer_importer.py`](../../plugin/notebook/writer_importer.py) | Core import loop, nbformat processing, Writer DOM insertion |
| `import_filter.py` | [`plugin/notebook/import_filter.py`](../../plugin/notebook/import_filter.py) | Native File Open XFilter + XImporter + XExtendedFilterDetection (no FilePicker / no completion msgbox) |
| `layout.py` | [`plugin/notebook/layout.py`](../../plugin/notebook/layout.py) | Form control creation, layout sizing/styling, `In [n]:` prompt formatting (`format_in_prompt`), and document key helpers |
| `notebook_controls.py` | [`plugin/notebook/notebook_controls.py`](../../plugin/notebook/notebook_controls.py) | ▶ button wiring and PyUNO listener management |
| `notebook_runner.py` | [`plugin/notebook/notebook_runner.py`](../../plugin/notebook/notebook_runner.py) | Single-cell ▶, Run All / Run From Here / Stop, output replacement, kernel venv execution |
| `form_lookup.py` | [`plugin/notebook/form_lookup.py`](../../plugin/notebook/form_lookup.py) | Draw page indexer: control models/shapes by name (`getAnchor`), field code reading (`read_code_from_field`); Run All, Run From Here, and a single ▶ build one draw-page index for that call |

Entry Points:
- [`plugin/menu_handlers.py`](../../plugin/menu_handlers.py) (called from [`plugin/main.py`](../../plugin/main.py) / [`plugin/main_core.py`](../../plugin/main_core.py)): `register_common_handlers` registers `notebook.run_all` / `run_from_here` / `stop` action handlers and calls `install_office_hooks` to bootstrap listener wiring. ▶ runs through `XActionListener` (`run_cell_for_doc_hex`), not a per-cell protocol URL.
- [`plugin/scripting/session_manager.py`](../../plugin/scripting/session_manager.py): `notebook_session_id` management and **Reset Python Session** implementation.

## Open

- `[feature L few]` Cell CRUD (add, delete, reorder code and markdown cells) and a re-import dialog offering overwrite versus merge, using notebook-owned styles instead of mutating Standard or Heading styles. (§ Phase 3: Cell CRUD & Re-import Merge)
- `[feature M few]` Append-into-open-document menu for importing a notebook into an existing Writer document. (§ Shipped vs Deferred)
- `[feature M few]` Notebook sidebar panel listing outline, cell status, clear outputs and kernel status. (§ Phase 4: Notebook Sidebar & Controls)
- `[feature M few]` Export back to `.ipynb` by walking the cell registry and text fields into valid nbformat v4. (§ Phase 5: Export to `.ipynb`)
- `[fidelity S few]` GFM table import in markdown cells. (§ Shipped vs Deferred)
- `[fidelity S few]` Hover-only play control and collapsible cells. (§ Shipped vs Deferred)
- `[eng S few]` Batched background image decode during notebook import. (§ Shipped vs Deferred)
- `[eng S few]` `notebook.enable_interactive` setting and Settings UI keys. (§ Shipped vs Deferred)
- `[fidelity S few]` nbformat v3 upgrade path on read. (§ Shipped vs Deferred)
- `[idea S few]` JSON schema validation (`fastjsonschema`) with `traitlets` and `jupyter_core` for notebook reads. (§ Shipped vs Deferred)
- `[fidelity S few]` `_enter_paragraph_after_break` overshoots into the next paragraph, and stdout can land inside an adjacent markdown image's paragraph and stack on re-run [4634].
- `[fidelity S few]` Triple-backtick inline code shows stray backticks [4630]; NUL characters in paragraphs that skip the inline path [4631].
- `[eng S few]` Output images: migrate old documents to `OUTPUT_IMAGE_TITLE` (Keith's call) [4635]; alt text as Title [4636]; a copied output image is deleted on the next clear [4642]; the no-field reanchor branch [4665].
- `[eng S few]` Import: an orphan run button when the code field insert fails [4675]; a `getattr` fallback in `_trim_trailing_empty_paragraph` [4676]; content appears twice when a step after the HTML insert raises [4677].
