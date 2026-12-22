# LibrePy & WriterAgent Python Ecosystem — Feature Menu & Roadmap for Collabora

**Audience:** Collabora Product Managers & Engineers  
**Companion architecture doc:** [Collabora Online and jail-safe execution](numpy-jailsafe.md) (thin C++ hooks + out-of-kit Python compute service)  
**LibrePy technical deep-dive:** [Enabling NumPy & Python in LibreOffice](../enabling_numpy_in_libreoffice.md)

---

## Executive Summary

**`=PY()` is only the tip of the iceberg.** In LibrePy and WriterAgent, that same out-of-process Python runtime powers a broad suite of productivity, scientific, document-automation, and search capabilities across **Calc, Writer, and Draw**. This document serves as a **high-level menu of choices** for Collabora PMs and developers—explaining what exists today, how `=PY()` and its data marshalling work, why `wa.*` exists, and which capabilities fit **Collabora Online** vs. **Collabora Office Classic**. Item **11** is implemented in five stacked open pull requests and is not on `master` yet.

### At-a-Glance Feature Menu

| Capability | Target App | Summary |
|---|---|---|
| **1a. `=PY()` Formula Engine** | Calc | In-cell Python with NumPy/pandas, auto-spill, plot insert, error look-aside, shared/isolated kernels |
| **1b. Python Diagnostic Sidebar** | Calc | Required companion UI: live `=PY()` cell overview, filterable error/traceback & `stdout` look-aside, quick actions |
| **1c. CodeMirror 6 Code Editor** | Calc, Writer, Draw | Required companion UI: browser-native CodeMirror 6 editor for `=PY()` cells and scripts (Jedi completion, theme sync) |
| **2. Excel `xl()` OOXML Interop** | Calc | Bidirectional `.xlsx` `_xlws.PY` / `xl()` conversion on open and save |
| **3. Geometric Recalc Order** | Calc | Opt-in row-major ordering for Shared Kernel `=PY()` cells; proposed dual-layer C++ DAG + inhibit gate for Online |
| **4. Local OCR & Layout Extraction** | Writer, Calc, Draw, Impress | Docling/PaddleOCR extracts text & structured HTML tables from embedded images (`plugin/vision/`) |
| **5. Document Scripts & Scripting API** | Calc, Writer, Draw | Attach scripts to documents (`wa.doc` / `wa.scripts`), run document scripts, and opt-in non-UNO WriterAgent tools (`wa.web`, `wa.image.generate`, …) |
| **6. Trusted Domain Helpers** | Calc, Writer | 40+ curated helpers for EDA, Viz, Forecasting, Optimization, Quant, SymPy, Pint Units, NLP, DuckDB SQL |
| **7. Calc → `=PY()` Conversion & `calc.*`** | Calc | Convert existing spreadsheet formulas to `=PY()`, backed by 250+ Calc-parity helpers (`calc.sumif`, `calc.xlookup`, …) |
| **8. Jupyter `.ipynb` Import & Run** | Writer | `File → Open` `.ipynb` into Writer with editable code fields, in-flow ▶ buttons, and shared kernel |
| **9. `writeragent_api.py` (`wa.*`)** | Calc, Writer, Draw | 36+ Pythonic object proxies (`wa.writer`, `wa.calc`, `wa.chart`, `wa.table`, …) generated from LLM tool schemas |
| **10. Hybrid FTS5 + Embeddings Search** | All (folder) | Local `corpus.db` combining SQLite FTS5 keyword search and `sqlite-vec` semantic search with RRF fusion |
| **11. VBA Functions → Python** *(open PRs, not on master)* | Calc | Five stacked PRs translate eligible workbook VBA functions into Python for `=PY()` and convert the calling cells, so they can run with macros off |
| **12. Excel Python Compatibility** | Calc | State of parity: what runs as-is vs. the long tail of `xl()`, pre-imports, object cards, and co-volatility |

The CodeMirror editor (**1c**), the Python diagnostic sidebar (**1b**), and OCR (**4**) are already working in Collabora Online (patches in progress).

---

## 1a. How `=PY()` Works & How Data Is Massaged

### Execution Model

In LibrePy/WriterAgent, **`=PY(code; [data1; data2; ...])`** (aliased as `=PYTHON()`) runs user Python in an isolated **separate interpreter**—never inside LibreOffice's embedded Python, avoiding C-extension ABI crashes and keeping the `coolkit` jail clean.

- **Collabora Office Classic / Desktop:** A persistent warm subprocess (`PythonWorkerManager`) talks length-prefixed **Pickle5** over pipes to a user venv.
- **Collabora Online / Web Desktop:** A thin C++ AddIn (`libpythoncomputelo.so`) queues volatile `#BUSY!` requests through `coolwsd` via outbound HTTP (`POST /v1/execute`, JSON or `multipart/form-data`) to a containerised **Python Compute Service**.

**Two session modes:**
- **Isolated (default):** Every `=PY()` cell starts from a fresh namespace seeded from the workbook's **Initialization Script** (if set, run once and reused as the starting namespace for each cell); deterministic and side-effect free while still sharing common imports, constants, and helper functions.
- **Shared workbook kernel:** Cells in the same document share one Python namespace (`session_id` scoped per document) so variables and helper functions persist across cells, seeded by the workbook **Initialization Script** when the session initializes and cleared via **Reset Python Session**.

**Key Calc integration features:**
- **Explicit data precedents (no `xl()` runtime callback):** Passing ranges as trailing formula arguments (`=PY("np.mean(data)"; A1:A10)`) keeps Calc's native dirty-tracking and dependency DAG intact. The compute service remains document-blind.
- **Auto-spill & matrices:** Returning a 1D/2D list, NumPy array, or DataFrame spills into neighbouring cells (with `#SPILL!` protection when cells are occupied).
- **Plot & image egress:** Creating `matplotlib` / `seaborn` figures automatically captures them and anchors them to the formula cell, preserving user-adjusted geometry across recalculations. Desktop LibrePy sends SVG (or a 150-dpi PNG for a large plot). The compute service sends the first `images.formats` entry (PNG by default).
- **Error look-aside:** Failing Python cells remain true Calc errors (`#VALUE!`, so `ISERROR`/`IFERROR` keep working) while exposing the Python exception message and trimmed traceback in the status bar / error help UI.

### Data Massaging: Calc ↔ Python

A central design choice in LibrePy is **how spreadsheet data is transformed** as it crosses the boundary between Calc and Python:

```text
Calc Range (UNO/LOKit)
  │  1. Extract rectangular 2D grid (orientation preserved; None = blank)
  │  2. Pack: split_grid (float64 buffer + sparse string map, ≥100 cells) or JSON
  ▼
Python Compute Sandbox
  │  3. Materialize as CalcRange (data = single CalcRange, or list[CalcRange] for varargs)
  │  4. User code runs (np.mean(data), data.to_pandas(), calc.sumif(...), plt.plot(...))
  ▼
Result Egress
     5. Pack scalar / 2D list / DataFrame (with headers) / images[]
     6. Write back to Calc cell, spill range, or anchored GraphicObjectShape
```

1. **Why `CalcRange`, not `DataFrame` by default:**
   Both `=PY("np.mean(data)"; A1:A10)` and `=PY("data * 4"; B1)` need raw numeric/scalar semantics, whereas a `DataFrame` forces a header policy on the first row. `CalcRange` preserves exact sheet orientation:
   - Single cell `(1, 1)` supports direct arithmetic (`data + 3`, `float(data)`).
   - Row `(1, N)`, column `(N, 1)`, and 2D `(R, C)` implement `__array__`, so `np.mean(data)` and `np.sum(data)` work out of the box.
   - Multiple trailing arguments bind `data` as a list (`data[0]`, `data[1]`, …) and always bind `ranges` as `list[CalcRange]`.
2. **Explicit pandas & NumPy doors:**
   - `data.to_numpy()` produces a `float64` array with `NaN` for blanks when numeric, or an `object` array preserving `None` when mixed.
   - `data.to_pandas(header_row=0, parse_strings=False, date_cols=...)` converts tables on demand, with opt-in currency/percent/date parsing.
3. **Dates, blanks, and booleans:**
   - Calc date serials (1899-12-30 epoch) and whole-number years (1900–2200) are normalized into pandas/Python dates cleanly.
   - Blank cells stay `None` in `data.values` and become `NaN` in numeric NumPy arrays; on egress, `None`, `[]`, and `[[]]` map back to empty Calc cells.
4. **High-speed `split_grid` transport (Desktop):**
   - For grids ≥ 100 cells, `payload_codec.py` separates dense `float64` buffers from sparse string dictionaries inside Pickle5 frames, avoiding per-cell object boxing and achieving >20× speedups over JSON on 10k–100k cell ranges. (Online intentionally uses plain JSON / multipart parts in C++ to keep the kit simple.)
5. **The Return Trip (Massaging Python & NumPy Types Back to Calc):**
   Calc and UNO only understand a small set of primitive types (`double`, `string`, 2D `Sequence`s, and `FormulaError`)—they have no native representation for `pd.DataFrame`, `np.float64`, `np.datetime64`, `pd.NA`, or `NaN`/`Inf`. A dedicated two-stage massage pipeline (`to_wire.py` in the worker + `addin_values.py` on the host) translates every Python/NumPy/pandas type cleanly:
   - **Pandas `DataFrame` / `Series`:** Serialized into a rectangular `dataframe` envelope (`dataframe_to_labeled_grid`) that emits the **column header row** followed by the body rows (flattening MultiIndex headers, omitting default `0..N` integer columns, and emitting a header-only row for 0-row DataFrames).
   - **NumPy scalars & `ndarray`s:** `np.int64`, `np.float64`, `np.bool_`, and `ndarray`s are coerced to native `float`/`str` grids (via `split_grid` on desktop or nested JSON in Online) and spilled as values.
   - **Temporal types (`np.datetime64`, `pd.Timestamp`, `datetime`, `timedelta`):** Normalized in the worker to naive stdlib `datetime`/`timedelta` (stripping tzinfo, which Calc cannot parse), then written as Calc day-serial floats with date/duration `NumberFormat`s during spill (or ISO strings for single-cell returns).
   - **Nulls, `NaN`/`Inf`, and booleans:** `None`, `pd.NA`, `pd.NaT`, `[]`, and `[[]]` become empty Calc cells; `NaN`/`Inf` are sanitized to `null` / Calc errors; `True`/`False` map to `1.0`/`0.0` so Calc formulas (`IF`, filters) treat them as logicals.
   - **Open `matplotlib` / `seaborn` figures:** Captured out-of-band in `images[]` and anchored beside/in the formula cell. Desktop LibrePy sends SVG, or a 150-dpi PNG when the SVG is over 1 MiB. The compute service sends the first `images.formats` entry (PNG by default).

---

## 1b. Python Diagnostic Sidebar

The **Calc Python Sidebar** (`LibrePy` deck) is a required companion UI for `=PY()`—independent of full-document scripting (**Section 5**). It gives spreadsheet authors a live overview of all `=PY()` cells in the workbook, a filterable **diagnostic/error list**, and quick actions for **Edit, Run, Init Script, Refresh, and Settings**.

- **Why Online requires it:** In Collabora Online, failing `=PY()` cells must stay true Calc errors (`#VALUE!`) so `ISERROR`/`IFERROR` keep working—which means Python exception messages and tracebacks cannot be written into the cell itself. A browser-side diagnostic sidebar paired with the engine's error look-aside buffer lets authors inspect the full Python error, traceback, and `stdout` for any selected cell without polluting the sheet.

---

## 1c. Code Editing with CodeMirror 6

Multi-line Python formulas are impractical to write inside Calc's single-line formula bar, making an embedded code editor a required companion UI for `=PY()`—again independent of full-document scripting (**Section 5**).

LibrePy defaults to a prebuilt, vendored **CodeMirror 6** frontend (`plugin/contrib/scripting/assets/editor/cm6/`, with Monaco as an optional alternative) inside a shared editor shell (`editor_shell.js`), replacing the heavier Monaco/Rocher dependency ([codemirror-editor-plan.md](codemirror-editor-plan.md)).

- **Edit Python in Cell…:** Extracts a cell's `=PY("…")` code (or follows a code-cell reference like `=PY($A$1; B1:C10)`), provides Jedi autocompletion, and saves back cleanly in one undo step.
- **Why it fits Online:** Collabora Online's browser UI can host CodeMirror 6 directly inside a sidebar or panel (keystrokes stay in the browser, theme follows Online's `darkmodechanged`, and Run writes `=PY("…")` to the active cell)—no `pywebview` or kit-side editor needed.

---

## 2. Excel `.xlsx` Python (`xl()`) Bidirectional Interop

Microsoft Excel's Python integration stores scripts in `pythonScripts.xml` and uses `_xlws.PY(index, returnType, deps...)` with runtime `xl("A1:C100", headers=True)` callbacks.

WriterAgent's **OOXML rewriter** (`plugin/calc/excel_py_convert/`) bridges this cleanly without needing a live `xl()` callback inside the compute sandbox:
- **On open:** Rewrites `_xlws.PY` / `xl()` references into native `=PY(code; A1:C100)` formulas with real Calc precedents (`xl("%P2%", headers=True)`), placing scripts >1,000 characters in visible `py_code_<Sheet>` banks.
- **On save:** Exports back to native Excel `_xlws.PY` + `pythonScripts.xml` format for round-trip fidelity.

---

## 3. Geometric Recalc Order (Experimental)

> **Design record:** [Geometric Recalc Order](../calc/geometric-recalc-order.md) (desktop implementation landed; Collabora/core architecture proposed).

In **Shared Kernel** mode, `=PY()` cells share one Python namespace per workbook—but Calc's dependency DAG only guarantees execution order when a downstream cell explicitly references an upstream cell. Without that edge, a vertical pipeline (`A1: df = load()`, `A2: df = clean(df)`) can evaluate out of order.

- **Desktop LibrePy:** An opt-in flag (`scripting.python_geometric_recalc_order`, default off) discovers `=PY()` cells per sheet in **row-major order** and auto-attaches only the **previous** cell as a trailing formula precedent (`; A1`), with deferred undo-isolated repair on insert/delete/move and eval-time stripping via a workbook `UDProp` / in-memory index. It preserves partial recalc (no Excel-style co-volatility).
- **How Collabora might implement it in Core / Online:** Rewriting formula text does not translate directly to LibreOffice Core / Collabora Online because:
  1. `getPy` is **asynchronous** (`XVolatileResult` returning `#BUSY!`), so a DAG edge alone orders `Interpret()` calls without serializing HTTP requests.
  2. Appending unique `;A1`, `;A2` arguments shatters `CompileXML` shared formula groups (`mxGroup`).
  3. Deferred `SetFormula` writes pollute LOKit's collaborative undo stack.

  Instead, [geometric-recalc-order.md §13](../calc/geometric-recalc-order.md#12-collabora--libreoffice-core-living-sketch-not-final) proposes a **Dual-Layer Architecture** in `engine/sc/` (no IDL change):
  - **Engine Recalc DAG (`ScGeometricRecalcManager`):** Owned by `ScDocument` (following `ScMacroManager`), registering row-major `getPy`/`getPython` predecessor listeners without mutating formula strings, with symmetric cleanup in `~ScFormulaCell()` and `EndListeningTo()`.
  - **Inhibit Gate in `sc/`:** If cell B's `Interpret()` runs while its predecessor A is still in `g_aPending`, return cached `#BUSY!` without emitting HTTP; when A completes, `TrackFormulas` dirties B so B emits once with fresh data. *(Note: `g_aParamCache` in `bridge.cxx` currently keys on `(code, data)` only and `anyjson.cxx` hardcodes `"mode": "isolated"`—both must be updated for shared-kernel per-cell sequencing.)*

---

## 4. Local OCR & Document Layout Extraction (`plugin/vision/`)

> See [Image Recognition Design](../images/recognition.md) for full details.

Local OCR and document-structure extraction turns embedded scans, screenshots, and table photos into editable Writer content or Calc cells—without putting heavy ML/OCR runtimes inside LibreOffice or the `coolkit` jail.

### How It Works

```text
Selected Image in Document (Writer / Calc / Draw / Impress)
  │  1. Host (UNO) exports embedded graphic to raw image bytes + reads anchor/dimensions
  ▼
Out-of-Process Venv (plugin/vision/venv/)
  │  2. Docling (primary: layout + OCR + tables) or PaddleOCR (lightweight fallback)
  │  3. Normalizes output into plain text / Markdown (extract_text)
  │     or styled HTML with inline CSS via css_inline (extract_structure)
  ▼
Document Egress (Host)
     4. Writer: inserts HTML at text cursor via StarWriter HTML filter
     5. Calc: inserts rich HTML into the cell below the graphic anchor
        (Draw / Impress currently return extracted text)
```

- **Zero kit-jail exposure:** LibreOffice only handles graphics I/O (exporting image bytes and inserting the resulting HTML/text). All OCR models (**Docling** with RapidOCR/ONNX Runtime, **PaddleOCR**, and optional **Ultralytics** detection) run inside the isolated Python worker.
- **Two main helpers:** `extract_text` (raw text/Markdown) and `extract_structure` (full layout, headings, and multi-column tables preserved as styled HTML).

---

## 5. Document-Attached Scripts, Script Libraries & Scripting API

Separately from `=PY()` and its required editor/sidebar UI (**1a–1c**), Collabora can choose whether to expose **document-level scripting**—storing Python scripts inside documents, calling them as reusable libraries, and running scripts against the active document via `wa.*` (**Section 9**).

### Storing & Calling Scripts

- **Document-Attached Scripts (`This Document`) & User Scripts (`My Scripts`):** Scripts can be saved inside a document's `UserDefinedProperties` (traveling with the `.ods`/`.odt`/`.odp`) or in the user's local library.
- **Named Script Libraries (`wa.scripts.<Name>` / `wa.doc.<Name>`):** Functions defined in saved scripts can be imported and called directly inside `=PY()` formulas or other scripts, giving teams reusable, versioned workbook and document logic.
- **Calc Workbook Initialization Script:** A per-workbook script stored in document properties—ideal for defining custom functions, constants, and imports used across `=PY()` cells. It runs once to seed the starting namespace in both **isolated** and **shared** session modes. *(Collabora Online already has a Gerrit patchset in progress: https://gerrit.collaboraoffice.com/c/online/+/21287.)* 
- **Run Python Script…:** Runs ad-hoc or saved scripts against the active Writer, Calc, or Draw document for multi-step automation that does not belong inside a single cell formula.

### What the Scripting API Exposes Today (Including Non-UNO WriterAgent Features)

For document manipulation over the out-of-process boundary, scripts call the `wa.*` proxy API (`writeragent_api.py`, detailed in **Section 9**). Because `wa.*` is generated from WriterAgent's tool schemas, **today it also exposes several non-UNO, WriterAgent-powered capabilities** alongside direct document operations:

- **Web research (`wa.web.research`):** Runs WriterAgent's web-research workflow from Python and returns synthesized findings and citations.
- **AI image generation & web image fetch (`wa.image.generate`, `wa.image.download`):** Generates images from a prompt or downloads remote images directly into the document, alongside local vision/OCR helpers (`wa.image.extract_structure`, `wa.image.crop_and_highlight`).
- **Folder-wide DuckDB SQL (`wa.sql.query_folder`):** Queries sibling CSV, Parquet, XLSX, and ODS files in the active document's folder via DuckDB.
- **Symbolic math (`wa.math.run_symbolic`):** Runs SymPy symbolic evaluation through the compute worker.
- **Curated design presets (`wa.design.list`, `wa.design.apply`):** Applies WriterAgent's built-in slide and document design themes.
- **Agent memory, review workflows & help (`wa.memory.upsert`, `wa.comment.scan_tasks` / `set_workflow`, `wa.manual.read`, `wa.tool.find`):** Persists notes across sessions, drives comment-based review workflows, and inspects built-in docs/tools.

**Menu choice / gating:** None of these non-UNO capabilities are mandatory. Because host RPC is gated by a tool-domain allowlist (`DOMAIN_TOOLS` in `plugin/scripting/host_rpc.py`), a Collabora deployment can cleanly choose any tier.
---

## 6. Trusted Scientific & Analysis Helpers

Rather than forcing users or AI assistants to write 50 lines of boilerplate every time, LibrePy bundles **reviewed, trusted helper modules** inside the scientific venv ([numpy-domains.md](numpy-domains.md)). They accept Calc ranges or Writer text, run against the full C-extension stack, and return compact tables or images.

In Collabora Online, these are straightforward to support because they run **entirely inside the compute container** once admin-baked packages are present.

### Shipped Helper Catalog (by Domain)

The number in parentheses after each helper is the lines of code of each function. It leaves out shared helpers, such as turning a Calc grid into a DataFrame, validating parameters, and packing the result, so the code a user would otherwise write could be longer than the number shown.

| Domain | Required Stack | Helper Functions (lines of code) |
|---|---|---|
| **Analysis / EDA** (`analysis.py`) | `numpy`, `pandas`, `scipy`, `scikit-learn`, `statsmodels`, `fg-data-profiling`, `pandas-montecarlo` | `describe_data` (61), `kpi_summary` (31), `detect_outliers` (74), `quick_stats` (61), `format_currency` (8), `format_percent` (7), `clean_and_prepare` (59), `pivot_aggregate` (46), `group_summary` (30), `compare_periods` (48), `correlation_matrix` (40), `run_regression` (79), `cluster_numeric` (78), `monte_carlo` (59) |
| **Visualization** (`viz.py`) | `matplotlib`, `seaborn` | `quick_plot` (35), `plot_data` (56), `correlation_heatmap` (41), `time_series_plot` (84) |
| **Forecasting** (`forecast.py`) | `statsmodels` | `forecast_time_series` (126), `decompose_time_series` (57), `anomaly_detection_time_series` (74) |
| **Optimization & OR** (`optimize.py`) | `scipy` | `optimize_portfolio` (104), `linear_programming` (103), `solve_scheduling_problem` (63) |
| **Quant Finance** (`quant.py`) | `yfinance`, `pandas_ta` | `fetch_historical_data` (43), `technical_analysis` (58), `portfolio_tearsheet` (68), `efficient_frontier` (74) |
| **Symbolic Math** (`symbolic.py`) | `sympy` | `solve_equation` (37), `symbolic_simplify` (5), `integrate` (22), `differentiate` (6), `latex_to_math_object` (10) *(all five also go through a shared 29-line safe expression parser)* |
| **Units** (`units.py`) | `pint` | `convert_quantity` (22), `parse_quantity` (12), `check_dimensionality` (34) |
| **Text / NLP** (`text_analytics.py`) | `spacy`, `textdescriptives`, `transformers` | `full` (23), `readability` (11), `entities` (5), `key_phrases` (16), `topics` (59), `sentiment` (61) *(plus 22 shared lines that load the language model)* |
| **DuckDB SQL** (`duckdb_sql.py`) | `duckdb` | `run_sql` (27), `session_duckdb` (3), `query_folder_sql` (23) *(plus a shared 74-line executor; read-only firewall, live Calc ranges + sibling CSV/Parquet/XLSX/ODS joins, 200-row cap)* |

### What One Call Replaces

Each of these is a single call on a Calc range. The line counts are the same ones as in the table.

- **`forecast_time_series(data, periods=12, model="auto")` (126):** Reads a date column and a value column, works out the season length, and tries Holt-Winters, then ARIMA(1,1,1), then a moving average if the earlier models fail. It returns the forecast rows with prediction intervals and a flag naming the model it used.
- **`linear_programming(data, c_col=..., a_cols=..., b_col=..., maximize=True)` (103):** Builds the cost vector, constraint matrix, and bounds from named sheet columns and solves with SciPy. The user never touches `scipy.optimize.linprog` or its sign conventions.
- **`time_series_plot(data, date_col=..., value_col=..., forecast_col=..., lower_col=..., upper_col=...)` (84):** Draws history, forecast, and the shaded interval band in one figure, which then lands on the sheet as an image.
- **`run_regression(data, target="Sales")` (79):** Drops unusable rows, fits an ordinary least squares model with statsmodels, and returns coefficients and fit statistics as a table.
- **`detect_outliers(data, method="iqr")` (74):** Counts outliers per numeric column by IQR or z-score, or flags whole rows with an isolation forest.
- **`compare_periods(data, date_col="Date", value_col="Sales", period="Y")` (48):** Parses Calc date serials correctly, groups by period, and returns the change between periods.

A few helpers are short on purpose (`format_currency`, `symbolic_simplify`, `differentiate`). Their value is consistent input handling and error reporting, not saved typing.

---

## 7. Calc → `=PY()` Spreadsheet Conversion & `calc.*` Parity Library

For users who prefer Python over nested Calc formulas—or teams migrating complex workbooks—WriterAgent includes two complementary pieces:

1. **Convert Sheet to Python (`plugin/calc/spreadsheet_import/`):**
   - **Menu:** `WriterAgent → Convert Sheet to Python…` (converts the active sheet or current selection onto a new `PythonImport` sheet, leaving the original intact for side-by-side verification).
   - **Behavior:** Preserves all constant values, text, dates, and formatting verbatim while deterministically translating standard Calc formulas into `=PY(…)` calls wired to the same cell precedents.
   - **Auditability:** Generates a conversion report detailing converted, skipped, and `TODO` cells.
   - **Safety net:** With the dialog's Verify option on (the default), the importer recalculates and compares every converted cell with Calc's own value. A cell whose number differs by more than 1e-9, whose text differs, or that shows an error where Calc shows a value (or the reverse) gets its native formula back. Verify does not tell one error from another, so a cell that gives #VALUE! where Calc gives #N/A stays converted.
2. **`calc.*` Formula-Parity Helpers (`plugin/scripting/calc_functions.py`):**
   - A library of **300+ Calc/Excel-compatible functions** (`calc.sumif`, `calc.countifs`, `calc.xlookup`, `calc.vlookup`, `calc.index`, `calc.pmt`, `calc.npv`, `calc.workday`, etc.) auto-imported as `calc` inside the Python venv.
   - Keeps converted `=PY()` formulas concise and readable, and gives Python-first spreadsheet authors familiar spreadsheet semantics without re-implementing Excel edge cases.

### Current Status (December 2026)

These figures come from 58 public workbooks: five real financial models (Swiss DCF, LBO and FSA templates, an SBA 7(a) acquisition model and a Packt project-finance model) and test files of LibreOffice, Gnumeric, Apache POI, pycel and the `formulas` project. Each workbook was opened in LibreOffice 26.8, converted, and every converted cell compared with Calc's value.

| | Converted cells | Match Calc | Rate |
| :--- | ---: | ---: | ---: |
| All 58 workbooks | 9,462 | 9,123 | 96.4% |
| Five real financial models | 3,587 | 3,585 | 99.94% |

- **What converts:** arithmetic, comparisons, logical functions, lookups (honoring the document's regex, wildcard and whole-cell settings), dates, rounding, text functions and `SUM`, with Calc's rules for blanks, text, booleans and errors. On the real models, all but 106 function cells convert.
- **What stays native, on purpose:** some formulas whose answer depends on whether a single referenced cell is empty, because `=PY()` receives an empty cell as `0`. `""` comparisons, `&`/`CONCAT` and `ISNUMBER` on one cell now convert: the cell is passed as the one-cell range `A1:A1`, whose empty cell arrives empty, and `ISBLANK` of one cell inside a formula passes Calc's own `ISBLANK(A1)`. Still native are `ISTEXT` of one cell, `=ISBLANK(A1)` alone, a named single cell in these tests, and a formula that would pass more than three `ISBLANK` flags. The same goes for a reference passed straight to `ISERROR`/`IFERROR` (an error in it stops `=PY()` before Python runs), direct text arguments to `SUM`, and the remaining unsupported functions. These keep their Calc formula, so they stay correct when inputs change later.
- **Main remaining gaps (mostly in function test files, rare in real models):**
  - aggregates (`AVERAGE`, `MAX`, `COUNT`…) over blanks, text and booleans
  - complex-number functions printing 17 digits where Calc prints 15
  - an error inside a range argument (Calc gives Err:504 before Python runs)
  - `TEXT()` format codes and `INDEX` edge cases
  - array formulas and sorted lookups with wildcards
  - float differences above verify's 1e-9 tolerance (for example one `SUM` in the Packt model), which verify flags so the cell stays native

---

## 8. Jupyter Notebook (`.ipynb`) Import & Execution in Writer

Jupyter notebooks are linear, flow-based documents—making **LibreOffice Writer** a much more natural host than a spreadsheet grid ([jupyter-notebook-import.md](../writer/jupyter-notebook-import.md)).

- **Native `File → Open` filter (`plugin/notebook/`):** Opens `.ipynb` (nbformat v4) files directly as Writer documents—rendering Markdown headings, lists, blockquotes, links, and inline images into native Writer styles.
- **Interactive code cells:** Code cells become editable Writer `TextField`s with an in-flow **▶** Run button right beside each cell, plus **Run All**, **Run From Here**, and **Stop** controls.
- **Shared kernel:** All cells in the document share a per-document `notebook:…` Python session, writing stdout, tracebacks, and rich image outputs (`image/png`, `image/svg+xml`, etc.) directly below the executed cell.

---

## 9. Document Automation API (`writeragent_api.py` / `wa.*`)

**Why a new API is required:** Because NumPy and the scientific stack run in a **separate Python process** (a local user venv on desktop, or the out-of-kit Compute Service container in Online), LibreOffice's existing in-process **PyUNO** APIs (`XTextDocument`, etc.) do not exist in the NumPy process so cannot be exposed to user scripts.

**Where this API came from:** Rather than inventing a second document model from scratch, `plugin/scripting/writeragent_api.py` (`import writeragent as wa`) is **auto-generated from the tool schemas that WriterAgent exposes to LLMs** (`scripts/generate_tool_proxies.py`). Because LLM tools are already designed as coarse-grained, JSON/dict-friendly, document-intent operations (e.g. `wa.calc.write_range`, `wa.chart.upsert`, `wa.table.create`) rather than chatty UNO property calls, they map cleanly onto an out-of-process RPC pipe—and give Python developers a much friendlier, Pythonic API than raw UNO.

*(Note: `wa.*` document mutation is intentionally disabled inside `=PY()` formula recalculation so formulas remain pure and deterministic. In Collabora Online, `wa.*` calls would route through `coolwsd`/kit document commands rather than desktop UNO.)*

### Available `wa.*` Namespaces

| Category | Namespaces | Example Capabilities |
|---|---|---|
| **Core Apps** | `wa.writer`, `wa.calc`, `wa.draw`, `wa.document` | Read/write ranges, evaluate formulas, insert HTML/content, search & replace, document metadata |
| **Navigation & Layout** | `wa.nav`, `wa.page`, `wa.slide`, `wa.sheet` | Go to page, heading children, add/delete/rename sheets & slides, page setup |
| **Writer Structure** | `wa.table`, `wa.section`, `wa.frame`, `wa.bookmark`, `wa.style`, `wa.field`, `wa.footnote`, `wa.index`, `wa.mail_merge` | Create/style tables, manage bookmarks, TOC/bibliography entries, mail merge runs |
| **Calc Objects** | `wa.named_range`, `wa.pivot_table`, `wa.conditional_formatting`, `wa.cell_comment`, `wa.sql` | Create named ranges from titles, build pivot tables, conditional formatting rules, cell notes |
| **Visuals & Math** | `wa.chart`, `wa.image`, `wa.shape`, `wa.math`, `wa.color` | Upsert native LO charts, insert/resize images & shapes, insert math formulas, colour math (`lerp`, `ramp`) |
| **Review & Forms** | `wa.comment`, `wa.page_comment`, `wa.tracking`, `wa.form`, `wa.placeholder`, `wa.embedded` | List/resolve comments, track changes, form controls, embedded objects |
| **Utilities & WriterAgent Extras *(opt-in)*** | `wa.design`, `wa.manual`, `wa.memory`, `wa.tool`, `wa.web` | Design presets, built-in manual/help, persistent memory, tool lookup, web research (see **Section 5** for non-UNO gating) |

---

## 10. Cross-File Search: Hybrid FTS5 + Embeddings

Beyond Python execution, WriterAgent includes a local **Cross-File Search** engine (`plugin/embeddings/`, [embeddings.md](../embeddings.md)) that indexes sibling documents in the active file's folder (`.odt`, `.ods`, `.odp`, `.docx`, `.xlsx`, `.pptx`, legacy `.doc`/`.xls`/`.ppt`, `.csv`, `.md`, `.txt`, `.rtf`):

- **Hybrid retrieval:** Stores chunked text in a folder-local `corpus.db` combining **SQLite FTS5** (BM25 keyword search) and **`sqlite-vec`** (384-dim `sentence-transformers` embeddings), merged via **Reciprocal Rank Fusion (RRF)** with optional cross-encoder reranking.
- **Surfaces:** Exposes a **Search Nearby Files…** dialog for users and powers AI document-research workflows without opening every file in the directory.

---

## 11. VBA Functions → Python

<a id="11-vba-functions--python-not-implemented"></a>

> **Status:** Not on `master`. Five stacked open pull requests implement the basics, from reading a workbook's VBA functions through converting the cells that call them. The plan on `master` is still the original design record: [vba-functions-to-python-plan.md](../calc/vba-functions-to-python-plan.md). The measurements below are the ones recorded on the stack tip, in the [plan on #4803](https://github.com/KeithCu/writeragent/blob/claude/vba-worksheet-functions/docs/calc/vba-functions-to-python-plan.md).

Some Excel workbooks carry their own functions, written in VBA and called from cells like built-in ones. This item translates those functions into Python that `=PY()` can call. It is the companion to **Section 7**, which converts Calc's built-in formulas but not functions people wrote themselves.

### On `master` today

`master` has the plan and the `=PY()` runtime. It has no VBA reader, translator, or conversion menu. A cell such as `=Commission(B2)` still depends on VBA.

| Where | `=Commission(B2)` |
|---|---|
| **Excel** | Works in a macro-enabled workbook |
| **LibreOffice and Collabora Office Classic** | LibreOffice runs many VBA functions itself when macros are allowed. With macros disabled, a recalculated cell shows `#MACRO?` |
| **Collabora Online** | Macros are off by default (`enable_macros_execution` in `coolwsd.xml`), so the function does not run |
| **Convert Sheet to Python (Section 7)** | Reports an unsupported function and leaves the formula as it is |

The Python half already runs on `master`: with a hand-written initialization script, the `=PY()` sandbox gives the same answers as LibreOffice running the VBA (960 for 12,000 and 500 for 10,000). What `master` lacks is the translator and the menu that rewrites the cells.

### Open pull requests awaiting merge

The five pull requests are stacked. Each later PR contains the earlier ones, so merging the tip ([#4803](https://github.com/KeithCu/writeragent/pull/4803)) brings the whole feature. Merging them in order onto current `master` was clean on a local throwaway branch. [#4801](https://github.com/KeithCu/writeragent/pull/4801) also contains [#4800](https://github.com/KeithCu/writeragent/pull/4800), a separate `=PY()` fill-down locator fix found while measuring converted VBA columns. All five PRs currently target `master` and report mergeable. GitHub CI (typecheck, pytest, and the three UNO shards) passed on each current head.

| PR | What it adds |
|---|---|
| [#4779](https://github.com/KeithCu/writeragent/pull/4779) | Reads VBA functions from an open workbook (`survey(doc)`), lists the cells that call each one, and names what stops conversion, with the line and the word. No menu item. |
| [#4799](https://github.com/KeithCu/writeragent/pull/4799) | Translates a qualifying function into readable Python, plus the standard-library helper `plugin/scripting/vba.py`. Still no menu, and no cell is changed. |
| [#4801](https://github.com/KeithCu/writeragent/pull/4801) | Adds **Convert VBA Functions to Python…**. It compares answers in a hidden copy, then writes the initialization script and rewrites the cells in one undo step. |
| [#4802](https://github.com/KeithCu/writeragent/pull/4802) | Translates functions that only read the range they are given (`For Each c In rng`, `rng(i)`, `rng.Cells(i, 1).Value`, `rng.Rows.Count`). |
| [#4803](https://github.com/KeithCu/writeragent/pull/4803) | Translates the four Excel worksheet functions real files use most: `NormSDist`, `Ln`, `Max`, and `IsNumber`. |

### What the combined stack does

A workbook has this function in a macro module, and a cell calls it with `=Commission(B2)`:

```vba
Function Commission(sales)
  If sales > 10000 Then
    Commission = sales * 0.08
  Else
    Commission = sales * 0.05
  End If
End Function
```

The translator writes this function into the workbook's Initialization Script (**Section 5**), and the cell becomes `=PY("commission(data)"; B2)`:

```python
import writeragent.scripting.vba as vba

def commission(sales):
    sales = vba.number(sales)
    if sales > 10000:
        return sales * 0.08
    else:
        return sales * 0.05
```

- **Read:** LibreOffice already puts `.xlsm`, `.xlsb`, and `.xls` module text in `doc.BasicLibraries`, including with macros off. The parser reads 1,933 of 1,933 functions in the Enron spreadsheets. In the public collections it refuses 89 of 2,241: 86 contain `#If`, which is refused on purpose, and three do not compile in VBA either.
- **Translate:** Each argument is converted once (`vba.number(sales)`), then the body uses plain Python. A helper stands only where Python would quietly give another answer (`-7 Mod 3` is -1 in VBA and 2 in Python). Whatever cannot be translated for certain is refused, with the line and the word.
- **Convert:** The menu lists every function, the ones that can be converted and how many cells gave the right answer, and the ones that stay VBA with the reason. Convert writes the functions into the initialization script and rewrites the cells of functions that were not refused. A cell with no saved or displayed answer to compare with is counted as unchecked and can still convert. One mismatched answer keeps that function as VBA, and so do the functions that call it. A nested call such as `=IF(C2>0;ROUND(TaxBand(B2*12;"x");2);0)` becomes `=IF(C2>0;ROUND(PY("tax_band(data[0], data[1])"; B2*12; "x");2);0)`.
- **Ranges:** A function that only reads the range it was given starts with `r = vba.cells(r)`. Reading past the end of that range is an error, because VBA would read the neighbouring cells and `=PY()` does not have them.
- **Four worksheet functions:** `Application.NormSDist(h)` becomes `statistics.NormalDist().cdf(h)`, `Ln` becomes `math.log`, `Max` of calculated numbers becomes `max`, and `IsNumber` becomes `type(x) in (int, float)`. `Max` of a whole range, or of an argument passed on as it is, stays VBA.

The helper module ships in WriterAgent, LibrePy, and the compute bundle. The menu item ships in WriterAgent first.

### Measured coverage on the stack tip

These figures are the ones recorded on [#4803](https://github.com/KeithCu/writeragent/pull/4803) and in the plan on that branch. They were not remeasured for this docs change.

| Compared with | Result |
|---|---|
| Public functions that qualify | 363 of 621 translated (58%). After [#4802](https://github.com/KeithCu/writeragent/pull/4802) it was 344 of 601 (57%). An earlier 344 of 541 (64%) mixed two counting methods. |
| Enron cells that call a VBA function | Functions behind 206,000 of 268,000 cells (77%). After range support it was 168,000 (63%). Functions that only take single values stand behind 107,000. |
| Excel's saved answers in the Enron `.xls` files | 32,496 of 32,501 cells equal, in type and value; 19 functions. The other five read cells with a currency format. |
| Enron cells that call `NormSDist` | 100 cells: 10 errors in both, and 90 numbers that differ from Excel's saved answer by less than 0.000001. With Excel's 7-digit `NORMSDIST` formula in place of the exact one, 87 of the 90 differ by less than 1E-9, and the other 3 by less than 1E-8. |
| 61 public `.xlsm` files through the menu item's code | 75 of 75 changed cells equal Excel's answers, in 14 files. |
| LibreOffice Basic on generated inputs | 322 functions: 273 equal on every input, 45 differ only in whether there is an error, and 4 differ in a value where Basic does not do what Microsoft documents. |
| Same Python in both `=PY()` engines and in plain Python | 1,520 of 1,520 calls equal. |
| Speed | 1,200 cells take about 9 seconds to check and 9 to change. The plan puts that at about 7 milliseconds per converted call. |

Review on the stack included ten findings on [#4799](https://github.com/KeithCu/writeragent/pull/4799), all fixed with tests, plus later CodeRabbit and conversion-review fixes on the cell, range, and worksheet-function PRs. Known leftovers recorded on those PRs: a call such as `=F(5)` for a function that wants a range is an error in Excel and gives a value here; dates and logical values that come from an expression such as `A2+1` are noticed only when there is an answer to compare with.

- **Why it fits Online:** The translated function runs in the Python Compute Service like any other `=PY()` code, so the workbook can calculate with macros still off. It depends on the Initialization Script reaching the service, which is the patchset mentioned in **Section 5**.
- **On the desktop** the gain is smaller, because users who allow macros can already run these functions.

### Scope

- **In the open PRs:** Functions whose result depends only on their arguments, constants, and other such functions. That includes loops, `Select Case`, one-dimensional arrays, a range argument that is only read, and the four worksheet functions above.
- **Left alone, and named in the report:** Macros and functions that work on Excel itself, such as reading other cells that were not passed in, formatting, opening files, or showing dialogs. Also out: `On Error Resume Next`, answers that change between runs (`Rnd`, `Now`), array formulas, protected sheets, and a workbook whose date base is not 1899-12-30.
- **How much value-only functions cover, from the original survey:** Of 780 different functions in three public VBA collections on GitHub, 280 (36%) only take values and return one, counting the functions they call. In a fourth, a library written for use in cells, it is 261 of 390 (67%). In one company's 20,893 Excel files from 2000 to 2002, cells call 109 different functions of their own, and 22 only take values. Those 22 stand behind 107,000 of the 268,000 calling cells. Most of the others look things up on other sheets.

### How results are checked

The converter tries everything in a hidden copy of the workbook. The answers there are compared with the ones Excel saved in the file, or else with what the cells show now. A cell with no answer to compare with is reported as unchecked and does not by itself keep the function as VBA. If one cell differs, that function stays VBA, and so does every function that calls it. LibreOffice Basic is a second check for the test suite: in about 40 of 199 small tests, Basic did something else than Microsoft documents (`-2 ^ 2` gives 4, and Microsoft documents -4). So the answers Excel saved in the workbook come first.

A cell also stays as it is when VBA and Python would see its arguments differently, such as a logical value (VBA counts `True` as -1) or a date used as text. With macros off, a cell that keeps calling VBA is never rewritten, because rewriting a precedent would lose the answer it still shows. The report names cells that would lose their answer when a precedent is converted.

### What remains unimplemented

The plan stops after the four worksheet functions until it is decided what comes next. Still unbuilt:

- **More of the language (plan PRs 5 to 7):** `ParamArray`, arrays in a `Variant`, two dimensions, the `Mid` statement, `IsMissing`, omitted arguments; then `Option Compare Text`, `On Error GoTo`, and `CVErr`; then `Format` with a fixed code. In the Enron files, everything in those three PRs together would add about 6,000 cells to the 206,000.
- **More worksheet functions:** the next names in public code are `Match`, `Min`, `Substitute`, `Transpose`, `Sum`, and `Average`, mostly on a whole range.
- **Reading cells or sheets that were not passed in:** this unlocks the most remaining functions and is the hard one, because Calc would not know to recalculate when those cells change. After the four worksheet functions, 33,900 of the 62,000 Enron cells that stay VBA need it.
- **Collabora Online:** converted workbooks still need the initialization script to reach the Python Compute Service.
- **LibrePy menu:** the helper ships there so converted workbooks can run; the menu item is WriterAgent-only unless it is wanted later.
- **Demand today:** in the 2000–2002 company files, 623 (3%) hold a VBA function and 260 (1.2%) call one from a cell. Files from Collabora customers would show how that looks now.
- **A few answers only Excel can settle:** `Round(2.675, 2)`, some `IsNumeric` forms, and a cell number with decimals such as `r(2.5)`. Until then the translator refuses or gives an error.

---

## 12. Excel Python Compatibility: What Works Today vs. the Long Tail

A common question is: *"How much massaging does an existing Excel `=PY()` script need to run in LibrePy / Collabora?"* Standard Python, NumPy, pandas, and Matplotlib code generally runs untouched, and our OOXML rewriter handles static `xl()` calls—but true 100% Excel parity has a **long tail** of subtle differences ([ms-py-compatibility.md](ms-py-compatibility.md)).

### What Works Out of the Box (or via Automatic Rewrite)

- **Core scientific Python:** Standard `numpy`, `pandas`, `matplotlib`, `scipy`, and `sympy` code runs identically. LibrePy's sandbox pre-imports `np`, `pd`, `plt`, `sp`, `st` (`scipy.stats`), `math`, `dt` (`datetime`), `re`, `random`, `statistics`, `collections`, `itertools`, `json`, and `csv`.
- **Static `xl("A1:C10", headers=True)` calls:** On `.xlsx` import, `plugin/calc/excel_py_convert/` rewrites `_xlws.PY` + `%Pn%` placeholders into `=PY(code; ranges)` and binds `xl("%Pn%", headers=...)` at runtime (`plugin/scripting/excel_xl.py`). `headers=True` returns a `pd.DataFrame` with row 0 as columns; `headers=False` returns a `pd.DataFrame` with integer columns.
- **Jupyter-style return & plots:** Returning the last expression (and capturing open `matplotlib` figures) matches Excel's default cell egress.

### The Long Tail Requiring Massaging or Workarounds

1. **Additional Excel pre-imports & `excel` module helpers:**
   - Excel's default Initialization pane pre-imports **`seaborn as sns`** and **`statsmodels as sm`** (neither is in LibrePy's `AUTO_IMPORTS` today, so Excel scripts using `sns` or `sm` without an explicit `import` need an `import` line or Workbook Init Script).
   - Excel exposes an **`excel`** runtime module (e.g., `excel.set_xl_array_conversion(...)`, `excel.ScriptText`) and Python-card formatting helpers that have no equivalent in LibrePy.
2. **`xl()` container & reference semantics:**
   - **Single-cell vs. range return types:** In Excel, `xl("A1")` returns a Python scalar (`int`, `float`, `str`, `bool`, `None`) while `xl("A1:C10")` *always* returns a `pd.DataFrame`. In LibrePy, `xl("%P2%")` without `headers=` returns a `CalcRange` (which supports NumPy `__array__` and scalar arithmetic, but is not a `pd.DataFrame` unless `headers=True`/`False` is passed or `.to_pandas()` is called).
   - **Structured Table refs & dynamic `xl()`:** Structured Excel Table selectors (`Table1[#All]`, `Table1[Sales]`, `Table1[#Headers]`) only have partial coverage compared to plain A1 ranges, and dynamic `xl(var)` / `xl(f"A{n}")` (unsupported in Excel's own product path) are rejected by the AST rewriter.
   - **Error & rich cell values:** Excel error values (`#N/A`, `#REF!`) or rich linked data types inside referenced cells can marshal differently than standard numbers/strings.
3. **Python Object Cards (`returnType=1`) vs. Excel Values (`returnType=0`):**
   - Excel lets a cell store an opaque live Python object (`[PY]` card—e.g. a `DataFrame`, `Figure`, or `dict`) that downstream `=PY()` cells read via `xl("A1")`, or toggle to *Excel Value* to spill. LibrePy always materializes cell outputs to Calc values, spills, or images (objects persist in Shared Kernel variables, not as typed cell cards).
4. **Co-volatility & implicit global ordering:**
   - Excel re-runs **all** `=PY()` cells in row-major order whenever any `=PY()` cell dirties, and alternates Excel↔Python passes. LibrePy uses Calc's DAG (plus opt-in **Geometric Recalc Order**). Excel workbooks that mutate shared globals across cells *without* `xl()` references between them require Shared Kernel + Geometric Recalc Order (or explicit `data` refs).
5. **Cloud vs. local/container environment:**
   - Excel runs a fixed Anaconda cloud image; LibrePy runs in a user venv or Collabora's Compute Service container, so package versions (e.g., pandas 1.x vs. 2.x APIs) and optional packages (`yfinance`, `scikit-learn`, `statsmodels`) depend on the target environment.
