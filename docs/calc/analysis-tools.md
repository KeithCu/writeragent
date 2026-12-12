# Calc Analysis Tools (Trusted Helpers, Goal Seek, and Solver)

This document describes the specialized tools for performing analysis in LibreOffice Calc.

**Chat (2026):** Calc hides `analysis` and `python` (`CALC_HIDDEN_SPECIALIZED_DOMAINS`). Main chat runs Python only as **`=PY()`** via `write_range` into an empty cell outside the data range (no in-place overwrite). Classes below remain for tests and Run Python Script helpers. They are `ToolBaseDummy` (not registered as chat or MCP tools).

Previously, tools lived under the **`analysis`** specialized domain (`delegate_to_subagent(domain="analysis", task=…)`):

| Task type | Tool |
|-----------|------|
| Stats, cleaning, regression, clustering, Monte Carlo on tabular data | `analyze_data` |
| Single-variable what-if on live formulas | `calc_goal_seek` |
| Constrained optimization on formula cells | `calc_solver` |

See [specialized-toolsets.md](specialized-toolsets.md) for delegation mechanics and [Analysis Sub-Agent](analysis-sub-agent.md) for the broader plan. DuckDB SQL support (through Phase D + honesty polish):
- `sql_query_folder` for folder files (CSV/Parquet/JSON direct + .xlsx/.ods via LO import) and/or live ranges.
- Use `tables` with a **stable identity**: `{sheet: "Sales"}` (used range), `{named_range: "SalesData"}` (named or database range), or frozen `{range: "Sales.A1:F500"}`. Sibling sheet: `files={"sales": "budget.xlsx#Sales"}` (dict key is the SQL table). See [duckdb-dev-plan.md § Table source identity](duckdb-dev-plan.md#table-source-identity).
- `data_range` is still frozen A1 → table `data`.
- Available in analysis domain chat or Run Python Script → SQL Helpers.
- Shared kernel: `session_duckdb()` / in-cell `query_folder_sql` reuse one catalog until Reset. Chat tools stay per-request.
- **Row cap:** results longer than **200 rows** (`MAX_TABLE_ROWS`) set `truncated=true`, `total_rows`, `row_cap`, plus a `warning` / `flags` / `message` and `tables[0].truncated`. RPS writes the analysis-style “(showing first rows; N total)” note. This is not the full result — add `LIMIT` or aggregate.
- **Firewall:** `COPY` / `EXPORT` / `ATTACH` / `DETACH` / `INSTALL` / `FORCE INSTALL` / `LOAD` / `SET` / `RESET` / `UPDATE EXTENSIONS` and path or URI escapes fail with `READONLY_VIOLATION`. `E'…'` escape strings fail with `READONLY_VIOLATION`. Persistent sessions with a known document folder set `allowed_directories` to that folder and then turn off external access. Inside `=PY()` / Run Python Script the folder is the host-bound document folder and a cell's folder argument is ignored. Calc Run Python Script binds the saved document's folder. In-memory `CREATE` / `UPDATE` / register stay allowed. Prefer `run_sql` / `session_duckdb()` from `=PY()`. `run_sql(sql)` returns the honesty dict; pass `files` or `preloaded` for an uncapped DataFrame. Raw `import duckdb` is unguarded.
- **Ingress:** preloaded sheet/office grids fail loud at `scripting.python_max_data_cells` (table name + cell count), same as `=PY()`.
Full plan and status: [duckdb-dev-plan.md](duckdb-dev-plan.md).

**Threading:** The analysis sub-agent runs on a background worker. Tools marked `is_async` (including `analyze_data`) marshal every Calc UNO touch through `main.call` / `main.run` inside the tool body — primary analysis reads, optional sheet writes, **`auto_plot` viz data reads**, and chart insert — while only the venv IPC runs on the worker.

---

## 1. Trusted data analysis (`analyze_data`)

Runs curated numpy/pandas/scipy helpers in the user venv via a fixed RPC stub (not LLM-submitted code). Prefer this over inventing pandas code.

### Tool: `analyze_data`

**Arguments:**

* `helper` (required): Helper name — `describe_data`, `kpi_summary`, `detect_outliers`, `quick_stats`, `format_currency`, `format_percent`, `clean_and_prepare`, `pivot_aggregate`, `group_summary`, `compare_periods`, `correlation_matrix`, `run_regression`, `cluster_numeric`, `monte_carlo`
* `params`: Helper-specific parameters (object)
* `data_range`: A1 range to read from the sheet (e.g. `Sheet1.A1:D20`)
* `output_range`: Optional anchor cell to write a formatted multi-cell report (Calc only). Sheet prefixes match other Calc refs (`Sheet1.B2`, `'Q1.Sales'!B2`). A range writes from its start cell (`Sheet1.A1:C10` starts at A1); `$` locks are ignored. `forecast_data` and `optimize_data` use this same anchor: the parsed sheet is passed into the shared tabular writer, and `CalcBridge.resolve` opens that sheet.
* `data`: 2D array alternative accepted by `execute` only (scripts/tests); the tool schema does not advertise it — use `data_range`.
* `headers`: First row is column names (default `true`)
* `task_hint`: Optional string echoed in result context

**Returns:** Compact JSON with `status`, `helper`, `metrics`, `tables`, `flags`, etc. See [analysis-sub-agent.md](analysis-sub-agent.md) for the full result contract.

`compare_periods` uses the Calc serial and year rules in [numpy-domains.md](../scripting/numpy-domains.md). `isolation_forest` reports outlier rows only (`per_column` is empty). `pivot_aggregate` and `group_summary` reject an unknown `aggfunc` with `INVALID_PARAM`. A missing pivot group is 0 only for `sum`, `count`, `prod`, and `nunique`; other aggregations leave the cell empty. Multi-level headers are joined with `_`. `min_abs` below 0 is `INVALID_PARAM`. `run_regression` drops non-finite rows. Missing scikit-learn is `MISSING_PACKAGE` for `isolation_forest` and `cluster_numeric`.

**Example:** "Describe the sales table in A1:C50."

```
helper: describe_data
data_range: Sheet1.A1:C50
```

---

## 1b. Run Python Script — Analysis Helpers (manual Calc UX)

The same 14 trusted helpers are available as **read-only pre-built scripts** in **Tools → Run Python Script…** when a Calc document is open.

1. Open **Run Python Script…**
2. In the script picker, choose **Analysis Helpers →** e.g. `[Analysis] describe_data`
3. Set the **Data** range in the toolbar (prefilled from your current selection)
4. Edit `params={...}` in the script header if needed (e.g. column names for `kpi_summary`)
5. Click **Run** — results are written as a multi-cell report starting at the selection anchor (metrics, flags, tables)

Built-in helpers use the same trusted `run_analysis` path as `analyze_data` (not arbitrary sandbox code). Use **Save As** and leave **Attach to this document** unchecked to copy a helper into My Scripts. Built-in rows cannot be saved or deleted in place.

See [../enabling_numpy_in_libreoffice.md](../enabling_numpy_in_libreoffice.md) for venv setup.

### Demo workbook

Manual QA fixture: [`tests/fixtures/numpy_domains_demo.ods`](../../tests/fixtures/numpy_domains_demo.ods) (see [`numpy_domains_demo.README.md`](../../tests/fixtures/numpy_domains_demo.README.md)). The **analysis** and **goal_seek_solver** sheets exercise all 14 `analyze_data` helpers plus native Goal Seek/Solver with sample grids, `=PYTHON()` spot checks, Run Python Script hints, and chat prompts. Regenerate: `python scripts/generate_numpy_domains_demo_spreadsheet.py`.

---

## 2. Goal Seek

Goal Seek finds the value of a single variable that results in a specific target value for a formula.

### Tool: `calc_goal_seek`

**Arguments:**

* `formula_cell`: The address of the cell containing the formula (e.g., "Sheet1.B1").
* `variable_cell`: The address of the cell containing the variable to adjust (e.g., "Sheet1.A1").
* `target_value`: The desired result of the formula (float).
* `apply_result`: (Optional, default: `true`) Whether to automatically apply the found result to the variable cell.

**Returns:**

* `result`: The value found for the variable cell.
* `divergence`: The difference between the target and the actual result achieved.

---

## 3. Solver

The Solver is used for more complex optimization problems involving multiple variables and constraints.

### Tool: `calc_solver`

**Arguments:**

* `objective_cell`: The cell address of the objective function.
* `variables`: A list of cell addresses that the solver can change.
* `maximize`: (Optional, default: `true`) Whether to maximize (`true`) or minimize (`false`) the objective.
* `constraints`: A list of constraint objects:
    * `left`: Cell address for the left side of the constraint.
    * `operator`: One of `"EQUAL"`, `"GREATER_EQUAL"`, `"LESS_EQUAL"`.
    * `right`: A constant value or a cell address (as a string or float).
* `engine`: (Optional) The specific solver engine to use (e.g., `"com.sun.star.sheet.SolverLinear"`).

**Returns:**

* `success`: Whether a solution was found.
* `result_value`: The final value of the objective cell.
* `solution`: A list of values for the variables in the same order as provided.

---

## 4. Implementation Details

- **`analyze_data` / `forecast_data` / `optimize_data` / `plot_data`**: Host reads range via `CellInspector` → `plugin.scripting.helper_domain.run_domain` → warm venv worker. In the `analysis` domain or the tool's own domain, passing raw `data` is refused with `INVALID_PARAM`.
- **Goal Seek**: Uses the `com.sun.star.sheet.XGoalSeek` interface on the Spreadsheet Document model. An unresolvable cell address raises `INVALID_PARAM`.
- **Solver**:
    - **Engine selection (`pick_solver`)**: Tries the caller-named `engine` (unless generic), then native linear engines (`SolverLinear`, `CoinMPSolver`, `LpsolveSolver`) by name, then `ServiceManager.createContentEnumeration("com.sun.star.sheet.Solver")` (skipping Java NLP factory names so no JVM starts), and finally the generic `com.sun.star.sheet.Solver` service. Java NLP engines (DEPS, SCO) are used only when explicitly named.
    - **Address validation**: An unresolvable objective, variable, or constraint cell address raises `INVALID_PARAM`.

## 5. Environment Notes

- **Headless Mode**: Evolutionary/NLP solvers often require an active controller/frame. WriterAgent prioritizes native linear solvers in headless tests.
- **Goal Seek Accuracy**: Returns both `result` and `divergence`; non-zero divergence means the target was approached but not met exactly.
- **Venv**: `analyze_data` requires a configured user Python venv with the scientific stack (see [../enabling_numpy_in_libreoffice.md](../enabling_numpy_in_libreoffice.md)).

### Required venv packages (analysis helpers)

Install into the venv pointed at by `scripting.python_venv_path`:

```bash
uv pip install numpy pandas scipy scikit-learn statsmodels fg-data-profiling pandas-montecarlo
```

Settings → Python **Test** lists **Data Analysis / EDA Libraries** and suggests this command when any package is missing. Helpers return `MISSING_PACKAGE` (not a degraded fallback) if a required library is absent.

## 6. Example Usage

### analyze_data
"Summarize outliers in the sales data range."

```
helper: detect_outliers
data_range: Sheet1.A1:C50
params: {"method": "iqr"}
```

### Goal Seek
"Find what value in A1 makes B1 (which is A1*A1) equal to 100."

```
formula_cell: Sheet1.B1
variable_cell: Sheet1.A1
target_value: 100.0
```

### Solver
"Maximize C1 (Profit) by changing A1 and B1, subject to A1+B1 <= 10."

```
objective_cell: Sheet1.C1
variables: ["Sheet1.A1", "Sheet1.B1"]
constraints: [{"left": "Sheet1.D1", "operator": "LESS_EQUAL", "right": 10.0}]
```
