# Calc `=PY()` data shapes

**Glossary:** `=PY()` and `=PYTHON()` are the same Calc add-in (`XPythonFunction`). Formulas below use `=PY`; either name works.

This doc is the authoritative **behavior** contract for range arguments: what `data` / `ranges` look like in Python, blank vs NaN, dates, logicals, and multi-range varargs. The author intro (how to write `=PY()`, session modes, spill/matrix) is [hub §6](../enabling_numpy_in_libreoffice.md#6-the-py-calc-function); use this file for the complete range/`data` tables.

Related:

| Doc | Owns |
| --- | --- |
| [Enabling NumPy & Python](../enabling_numpy_in_libreoffice.md) | User guide, session modes, spill/matrix UX, architecture overview |
| [Venv IPC & serialization](../scripting/numpy-serialization.md) | Pickle5 wire, `split_grid`, benchmarks, codec invariants |
| [Microsoft `=PY` design stance](../scripting/ms-py-compatibility.md) | Why Calc keeps explicit `data` args; Excel packages already bind ranges as trailing `_xlws.PY` args that the rewriter maps onto `data` / `ranges` ([§5.8](../scripting/ms-py-compatibility.md#58-ooxml--xlfnpy-import)) |

Code: [`plugin/scripting/calc_range.py`](../../plugin/scripting/calc_range.py), [`plugin/calc/calc_addin_data.py`](../../plugin/calc/calc_addin_data.py), [`plugin/calc/python/addin_values.py`](../../plugin/calc/python/addin_values.py) (`to_calc_compatible`).

## Table of contents

1. [Data handoff and shaping](#data-handoff-and-shaping)
2. [Why CalcRange, not DataFrame by default](#why-calcrange-not-dataframe-by-default)
3. [Multi-range support (varargs)](#multi-range-support-varargs)
4. [Empty cells vs NaN](#empty-cells-vs-nan)
5. [Cell types and logicals](#cell-types-and-logicals)
6. [Dates and datetimes](#dates-and-datetimes)
7. [Pandas egress (DataFrame / Series)](#pandas-egress)
8. [Rectangular shape rules](#rectangular-shape-rules)
9. [Deferred upgrades](#deferred-upgrades)

---

## Data handoff and shaping {#data-handoff-and-shaping}

**Where does `data` come from?** In an IDE, referencing `data` looks like a `NameError`. In `=PY()`, `data` is **injected at runtime** when you pass a range (or cell) as a trailing formula argument.

When you write `=PY(code; range)`, the add-in:

1. Resolves the range in Calc and reads cell values as a **rectangular 2D grid** (orientation preserved).
2. Packs the grid in a `calc_range` wire envelope (`split_grid` is a private transport optimization — see [serialization](../scripting/numpy-serialization.md#strategy-3-split-grid-serialization-detail)).
3. Materializes [`CalcRange`](../../plugin/scripting/calc_range.py) values and injects **`ranges`** (always a `list`) plus polymorphic **`data`** (one arg → that `CalcRange`; two or more → the same list as `ranges`).
4. Runs your script with `data` / `ranges` already bound.

| Range you pass in Calc | Structure of `data` in Python | Example usage |
| --- | --- | --- |
| **Single cell** (e.g. `B1`) | `CalcRange` shape `(1, 1)` — supports arithmetic (`+ - * / // % **`), unary (`+ - abs`), comparisons, scalar coercions (`float`, `int`, `round`), and formatting directly | `data + 3` or `data * 4` (or explicit `data.values[0][0]`) |
| **Row** (e.g. `B1:D1`) | `CalcRange` shape `(1, N)` | `np.mean(data)` (via `__array__`) |
| **Column** (e.g. `B1:B10`) | `CalcRange` shape `(N, 1)` | `np.mean(data)` |
| **2D rectangle** (e.g. `B1:C5`) | `CalcRange` shape `(rows, cols)` | `data.to_pandas()` or `data.to_numpy()` |

Builtin `sum` / `min` / `max` iterate **rows**, not cells (`sum(data)` on a column is `0 + [10] + …` → TypeError). Use `np.sum(data)` / `np.mean(data)` (via `__array__`).

**API (explicit conversions)** — when `data` is a single `CalcRange`:

```python
data.values                                      # exact list[list]; None is a blank. These lists are the range storage — assigning into them mutates the range
data.to_numpy()                                  # no dtype: float64 and NaN blanks when every cell is None or a real number (int/float, not bool); otherwise object and None stays None
data.to_numpy(dtype=...)                         # np.array(data.values, dtype=...) — None is not rewritten first
data.to_pandas()                                 # header_row=0 by default
data.to_pandas(header_row=None)                  # all rows are data; columns col_0…
data.to_pandas(parse_strings=True)               # opt-in currency/percent/date string parsing
data.to_pandas(date_cols=['Date of Birth'])      # parse specific date column(s)
data.to_pandas(date_cols=True)                   # auto-detect and parse all date columns
ranges                                           # always list[CalcRange]; len 1 when one formula arg
```

Returning a **pandas DataFrame** spills/writes with its **column header row** included (a DataFrame with default `0..N` column labels spills without a header row). Returning a list/ndarray writes values only.

**Vectorized lightweight helpers:** Trusted elementwise helpers (e.g. `convert_quantity`, `format_currency`, `format_percent`) accept `data` directly and preserve orientation ($N \times 1$ column in $\to$ $N \times 1$ list out; $1 \times N$ row in $\to$ $1 \times N$ list out; $1 \times 1$ single cell $\to$ scalar).

Payload size cap: `scripting.python_max_data_cells` ([serialization config](../scripting/numpy-serialization.md#subprocess-module-map-and-config)). Host↔venv pipeline: [Current pipeline](../scripting/numpy-serialization.md#current-pipeline-and-costs).

**Gaps vs LibrePythonista (workarounds):** no `collapse` (tighter range or strip `None` in Python); DataFrame conversion is explicit via `data.to_pandas()` — [why that is the default](#why-calcrange-not-dataframe-by-default).

---

## Why CalcRange, not DataFrame by default {#why-calcrange-not-dataframe-by-default}

**Locked for now.** Ingress `data` / `ranges` stay [`CalcRange`](../../plugin/scripting/calc_range.py). Pandas is an **explicit conversion** (`data.to_pandas(…)`) and a **return type** ([pandas egress](#pandas-egress)). Do not inject a DataFrame as `data`. Do not add a Settings flag that switches the injected type.

LibrePythonista’s `lp("A1:B10")` and Excel Python’s `xl(…)` usually hand the script a DataFrame. That is a reasonable default for *their* product (pandas-in-the-sheet). It is the wrong default for *this* one (numpy-in-Calc, with pandas as a door). The two documented happy paths cannot share one DataFrame ingress:

```calc
=PY("np.mean(data)"; A1:A10)
=PY("df = data.to_pandas(); result = float(df['Sales'].mean())"; A1:C10)
```

A sheet range **is** a rectangular grid (`None` blanks, orientation preserved, 1×1 scalar-ish ops). `CalcRange` is that grid plus `__array__` so `np.mean(data)` works. A DataFrame is a grid **plus a header policy**. There is no header policy that serves both formulas.

### Silent breaks if `data` were a DataFrame

| Code | Today (`CalcRange`) | If `data` were a DataFrame |
| --- | --- | --- |
| `np.mean(data)` on `A1:A10` | Mean of the column (`__array__`) | `header_row=0` turns the first cell into a **column name**; `header_row=None` yields `col_0` and a different `mean` shape |
| `data[0]` | First **row** | Column labeled `0`, or `KeyError` |
| `len(data)` | Row count | **Column** count |
| `=PY("data * 4"; B1)` | 1×1 arithmetic | 1×1 DataFrame, not a scalar |
| `data.to_pandas()` | Opt-in, with an explicit header policy | Already a DataFrame — the call is noise or a second conversion |

`to_pandas()` defaults `header_row=0` (first row → names). That is correct for a table and wrong for a numeric column. `header_row=None` is correct for `np.mean` and wrong for `df['Sales']`. LibrePythonista papers over that with `headers=True` **on the call**. We already have the same flag: **type it at the conversion**, not on the ingress object. The Excel rewriter follows that rule: `xl(…, headers=True/False)` → `.to_pandas(…)` / `.to_pandas(header_row=None)`; omitted headers stay bare `data`.

### Other reasons the grid stays the injected type

- **Host stays NumPy/pandas-free.** Pandas is imported only inside `to_pandas()`, in the venv ([`calc_range.py`](../../plugin/scripting/calc_range.py) module doc). Collabora’s compute path is JSON grids. Injecting a DataFrame makes pandas a hard dependency of **every** range eval, including Online and “I only wanted `np.mean`.”
- **Recalc cost.** Every dirty `=PY` would build a DataFrame. Fine once for a table; noisy for a geometric chain of numeric columns ([geometric recalc](geometric-recalc-order.md)).
- **Polymorphic `data`.** One formula arg → that `CalcRange`; two or more → the same list as `ranges`. `data[i]` already means **binding index** on the multi-arg path and **row** on a single `CalcRange`. A DataFrame would add a third reading (column label). Geometric predecessor strip ([§4](geometric-recalc-order.md#4-data-binding--do-not-shadow-data)) assumes the injected value is still a grid list, not a pandas object.

### What to do instead

| Need | Do this |
| --- | --- |
| Table / `df['Sales']` | `df = data.to_pandas()` (or `header_row=None` / `date_cols=…`) |
| Numeric column / numpy | Use `data` (or `data.to_numpy()`) |
| Excel `xl(…, headers=True)` import | Rewriter already emits `.to_pandas()` |
| LibrePythonista `lp("A1:B10")` import (researched, not shipped) | Emit `data.to_pandas(header_row=None)`; `headers=True` → `data.to_pandas()`. Do **not** change global ingress to make that import shorter. |
| Authoring UX | Snippet / Monaco “insert as DataFrame” that writes `df = data.to_pandas()` **and** the range arg — not a second injected type |

A Settings switch “inject DataFrames” would be two dialects, two meanings of `data[i]`, and a split tutorial. File converters (Excel, future LP) rewrite **call sites**; they do not move the ingress type.

---

## Multi-range support (varargs) {#multi-range-support-varargs}

**Status:** Shipped. `ranges` is always a `list[CalcRange]`. `data` is **polymorphic**: one formula arg → that `CalcRange`; two or more → the same list object as `ranges` (`data is ranges`). Wire envelope: [Multi-range wire format](../scripting/numpy-serialization.md#multi-range-wire-format). Chat tools accept a `data_range` that is one address, a comma/semicolon-separated string, or a list of addresses; each range packs as its own `calc_range` in `multi_data`.

`=PY()` accepts **one or more** optional data arguments after `code`. Calc packs trailing arguments into a single `sequence<any>` (UNO varargs).

**IDL (shipped):**

```idl
// extension/idl/XPythonFunction.idl
interface XPythonFunction : com::sun::star::uno::XInterface
{
    any python( [in] string code, [in] sequence< any > data );
};
```

Rebuild after IDL changes: `scripts/rebuild_xprompt_rdb.sh` → [`extension/XPythonFunction.rdb`](../../extension/XPythonFunction.rdb).

| Formula | `data` | `ranges` |
| --- | --- | --- |
| `=PY("…"; A1:A5)` | `CalcRange` for `A1:A5` | `[data]` |
| `=PY("…"; A1:A5; C1:C5)` | same list as `ranges` | `[range0, range1]` |
| `=PY("…"; 5; A1:B1)` | same list as `ranges` | `[1x1 CalcRange (5), CalcRange A1:B1]` |
| `=PY("…"; 5; 6)` | same list as `ranges` | `[1x1 CalcRange (5), 1x1 CalcRange (6)]` |

On Collabora Online the AddIn sends one argument as `data` itself and several as a JSON array; a single cell or literal is a bare value. With Gerrit 21281 (open as of 2026-11-24), a range is always a nested grid `[[…]]`, so each array item becomes its own input and `ranges` matches desktop (`multi_data` envelopes). Merged Online flattens 1×N and N×1 ranges: one such range arrives as one 1×1 input per cell, and two equal-length ones arrive as one 2-D range. Every argument is an input on both products; to pick one element of a list result, index in code, e.g. `result = vals[int(data[1])]`.

- Stock Calc (desktop, and Online without Gerrit 21286, in review as of 2026-11-23): an error cell in a range argument makes the call `Err:504` and Python does not run.
- With 21286: an error cell in a range, or a matrix element holding a Calc error code, arrives as English text (`#DIV/0!`, `#VALUE!`, `#REF!`, `#NUM!`, `#N/A`, `#NAME?`, `#NULL!`, else `Err:<n>`). Two exceptions are a circular reference, which fails the call, and an error in a single-cell or scalar argument, which propagates without calling Python.
- On Online, a plain `NaN` or infinity in a matrix argument is sent as JSON `null`, so Python sees `None`.
- In a result, the compute service sends `NaN`/`Inf` as `null`, which Online shows as an empty cell. That includes `calc.na()`; a token string such as `"#N/A"` would show as text because `anyjson.cxx:jsonResultToAny` maps no error tokens, so a real `#N/A` on Online needs a Collabora change.

**Example — weighted average across regions** (multi-arg: index with `data[i]` or loop `ranges`):

```text
=PY("result = (np.mean(data[0]) + np.mean(data[1])*2 + np.mean(data[2])) / 4"; A1:A10; C1:C10; E1:E10)
```

```python
result = float(np.mean([np.mean(r) for r in ranges]))
```

Under multi-arg, prefer `data[i]` / `ranges[i]` for a single binding — do **not** use bare `data.to_pandas()` (that is for the one-arg `CalcRange` case). On a single `CalcRange`, `data[i]` means **row** `i`, not another formula argument.

---

## Empty cells vs NaN {#empty-cells-vs-nan}

### Locked decision (shipped)

- **No wire-format change** for blank vs NaN provenance. Empty Calc cells and Python/NumPy NaN both use NaN slots in the `split_grid` float64 buffer (or `None` in small/mixed list results).
- **Egress:** every computed `nan` becomes a real Calc error that **cascades** (`#NUM!` / `#VALUE!`). Python `None` maps to an empty cell (`""`).
- **Accepted tradeoff:** a Calc blank that flows through a pure-numeric path becomes `np.nan` in the worker; if you return that NaN, the sheet shows an error (not a silent blank). Matches the spreadsheet model where a missing numeric value taints dependents.
- Production transport: length-prefixed **Pickle5** + `split_grid` (or nested lists below threshold). No JSON on the runtime wire.

Microsoft Python in Excel also collapses empty → `NaN` on ingress and renders computed `np.nan` as `#NUM!` ([microsoft/python-in-excel#38](https://github.com/microsoft/python-in-excel/issues/38)). We match that with an egress-only fix (`to_calc_compatible` no longer collapses NaN → `""`).

### Ingress (Calc → Python)

| Grid type in the venv | Empty Calc cell becomes | Notes |
| --- | --- | --- |
| **Mixed** (any text in range) | `None` in `list` / `list[list]` (inside `CalcRange.values`) | Same as small-list path. Real `float('nan')` in a mixed grid is also `None` — the wire has no blank-vs-NaN bit. |
| **Pure numeric** (≥100 cells, split_grid) | `np.nan` when using `data.to_numpy()` / `__array__` | Use `np.nansum`, `np.nanmean`, or `np.isnan`. Real NaN and blanks are both `np.nan` here. |
| **Small range** (<100 cells, nested list) | `None` in `.values` | May promote to ndarray only if reloaded as clean numeric |

Ingress blanks can poison naive `np.sum` / `np.mean` — prefer `nan*` helpers when blanks should be ignored, or wrap mixed ranges (blanks and text) in `calc.numbers(r)` before calling `np.*`.
 
`to_numpy()` with no `dtype` maps blanks to NaN only when every cell is `None` or a real number (`int` or `float`, not `bool`). Any other grid is an object array and blanks stay `None`. An explicit `dtype` is `np.array(data.values, dtype=dtype)` with no earlier rewrite: `dtype=object` keeps `None`, `dtype=bool` follows NumPy (`None` becomes `False`), `dtype=float` becomes `nan`, and an integer dtype raises `TypeError` when a blank is present. `copy=False` raises `ValueError` because the cells are a Python list.

### Egress (Python → Calc)

- Python `None` → `""` (empty cell).
- `float('nan')` / `np.nan` → raw NaN → cascading error cell (`#NUM!`) on the formula cell and in spill neighbours. `calc.na()`, an `xmatch` miss, omitted `textsplit` padding, `textafter`/`textbefore` miss or empty text, `prob` size mismatch, `take` with a count of 0, empty `tocol`/`torow`, and `vstack`/`hstack`/`expand`/`wrap*` padding return a quiet NaN carrying `ERR_NA` (`0x7FFF`) so they show `#N/A` on the cell and in spill neighbours; `calc.xmatch` bad mode, `choose*` index, `tocol`/`torow` `ignore`, and `wrap*` count return `ILLEGAL_PARAMETER_NAN` (`504`, `Err:504`); `calc.filter` with no match and no `if_empty` returns `NESTED_ARRAY_NAN` (`533`, `Err:533`); `calc.gammadist(0, alpha, beta, 0)` with `alpha < 1`, `averageif`/`averageifs` with no match, and `sln` with `life = 0` return `DIV0_NAN` (`532`, `#DIV/0!`; see the `calc_functions_util` module docstring for the full list); `VALUE_NAN` (`519`, `#VALUE!`) is returned for `textafter`/`textbefore` bad flag or instance, `encodeurl`/`numbervalue` empty text, `find`/`search` miss, empty pattern, or start outside the text (FIND) / past the text (SEARCH), `trimrange` mode, empty `vstack()`/`hstack()`, and the generated-array size cap (`MAX_GENERATED_CELLS`); `ILLEGAL_ARGUMENT_NAN` (`502`, `Err:502`) is returned for `left`, `mid`, `quotient`, `right`, `search`, `substitute`, `gcd`, `lcm`, `value`, `expand` shrink, 2-D `wrap*`, `sequence`/`randarray` sizes and bounds, and the domain checks listed in the `calc_functions_util` module docstring; other NaNs stay `#NUM!`. `calc.isna` covers `#N/A`, `#N/A N/A`, and an `#N/A` payload; `calc.ifna` falls back only for those and the exception types (`ValueError`, `TypeError`, `OverflowError`), and re-raises `InterpreterError`.
- `±inf` → `#NUM!` on the formula cell and in spill neighbours (503), like NaN. **Not a missing-value sentinel.**
- A returned string that is exactly `#VALUE!`, `#NUM!`, `#DIV/0!`, `#N/A`, `#N/A N/A`, `#REF!`, `#NAME?`, `#NULL!`, or a published `Err:<n>` (501–504, 507–525, 530–533, 538–540, case ignored; other numbers stay text) becomes that Calc error on the formula cell (`ISERROR` true). The add-in returns a quiet NaN whose low 32 bits are the `FormulaError` code (519, 503, 532, 32767, 524, 525, 521, or `<n>`).
- An uncaught worker exception becomes one such error on the formula cell (default `#VALUE!`; `#DIV/0!` for `ZeroDivisionError`; `#NUM!` for `OverflowError` / `FloatingPointError`; `#NAME?` for `NameError` / `UnboundLocalError`). The sentence `Code execution failed at line …` is `log.error` and the LibrePy diagnostic, not the cell. Timeout (`VENV_TIMEOUT`, `EXECUTION_TIMEOUT`), missing venv (`VENV_NOT_FOUND`), Stop (`USER_STOPPED`), the size limit, a missing caller, and `#SPILL!` stay text. The worker's `code` decides; the message is not scanned.
- A helper error dict that is the `=PY()` result becomes that same payload-NaN error (default `#VALUE!`, low bits 519). The dict is the `error_result` shape from `plugin/scripting/venv/results.py`: `status` is `"error"`, `code` and `message` are strings, `code` is not blank, and the only other allowed keys are `helper` (non-empty string) and `details` (a dict). `code` selects another Calc error only when it is a token `calc_error_code_for_token` knows or an exception name in `_WORKER_EXC_CODES` (`ZeroDivisionError`, `OverflowError`, `FloatingPointError`, `NameError`, `UnboundLocalError`). The cell does not show the dict. `log.error("=PY() worker failure: %s")` and the LibrePy diagnostic store `helper: code: message` when `helper` is set, otherwise `code: message`. Any other dict stays text (`str(dict)` from `to_calc_compatible`), including `status: "ok"` results and error dicts with extra keys. `analyze_data`, chat, MCP, Run Python Script, and quant/tabular egress still receive the dict.
- `calc.*` helpers report sheet errors by the four conventions in the `calc_functions_util` module docstring; date, finance, rounding and statistics helpers return an input error's own code (`@propagate_errors`, which also unwraps one-cell ranges), while a plain NaN inside a range keeps its per-helper rule. SUMIF(S)/AVERAGEIF(S)/COUNTIF(S)/MAXIFS/MINIFS return a criterion error; SUMIF(S)/AVERAGEIF(S)/MAXIFS/MINIFS and D* return the first matched error, count booleans, and skip a plain NaN among the matched cells as a blank (a coded NaN is the error; MAXIFS/MINIFS return 0.0 when no numeric cell matches, matching `ScMaxIfs_MS` / `ScMinIfs_MS`). Text in a numeric argument of a distribution helper raises and shows `#VALUE!`, as in Calc. Regression helpers (`linest`, `logest`, `trend`, `growth`) return an input error's own code and `Err:502` for text or blank cells and shape mismatches; size mismatches show `Err:504` (`xlookup`, `filter`).
- `calc.*` flag arguments (cumulative, const, ignore_empty, match_end, …) read like Calc's `GetBool`: a one-cell range is that cell, a blank is false, the text `TRUE`/`FALSE` (any case) are booleans, numeric text is its number, and other text is `#VALUE!`. `ipmt`, `ppmt`, and `rate` `type` follows `GetBool` with one extra rule (`±inf` is `#NUM!`), whereas `npf_annuity` (`pmt`, `pv`, `fv`, `nper`) still does not (`int(type) == 1`). FILTER accepts only a one-dimensional numeric include (`> 0`, no text, an error element is the result); a two-dimensional include returns `#VALUE!`; no match returns `if_empty` before the shape check, and a shape mismatch or a one-cell include with a match is `Err:504`.
- **Deliberate financial divergences:** for `rate` near `-1`, when `guess` is omitted, a root within `1e-6` of `-1` is rejected and the default-guess retries look for the true rate; with an explicit guess, or when no retry reaches it, the result is `#NUM!` (Calc shows its `-100%` root). Also `rate`/`irr`/`xirr` non-convergence returns `#NUM!` instead of `Err:523`, `npf_annuity` (`pmt`/`pv`/`fv`/`nper`) uses `int(type) == 1` instead of `GetBool`, and `ipmt`/`ppmt` truncate a fractional `per` to a whole period.
- `argument_error` unwraps a one-cell range the same way, so a plain NaN there is an error and a plain NaN in a wider range is not. AND/OR/XOR, QUOTIENT, VALUE, PEARSON and COVAR treat a plain NaN as a blank only in a multi-cell `CalcRange`; a computed array or a one-cell range keeps that NaN as an error. The array-shaping helpers (`TAKE`, `DROP`, `CHOOSECOLS`, `CHOOSEROWS`, `TOCOL`, `TOROW`, `VSTACK`, `HSTACK`, `EXPAND`, `WRAPCOLS`, `FILTER`, `SORT` and `UNIQUE`) return a range's blanks as blanks. A row, a slice, `.values` or `to_numpy()` of a numeric range of 100 or more cells taken in a script is a plain list or array whose blank is a NaN error for these functions; pass the range itself to keep blanks. PEARSON, CORREL and RSQ return the true correlation when the product of the two variance sums overflows or underflows; Calc shows 0 on overflow and `#NUM!` on underflow (`CalculatePearsonCovar`, `sc/source/core/tool/interpr3.cxx`). Quoted `CalcText` such as `"#N/A"` stays text for `is_coded_error`. `type` of a one-cell range is that cell and of a multi-cell range is 64. A one-cell D* field is that cell (TRUE is a header label, a blank is not the header text `None`). `binomdist`, `critbinom`, `hypgeomdist`, and `poisson` pass counts to scipy as floats, so a count above int64 does not raise. Calc returns a value for `HYPGEOMDIST(1;1;1;1e20)` (K/N = 1e-20) and `CRITBINOM(1e20;0.5;0.5)` (about 5e19); scipy gives NaN for a count this size.
- Spill neighbors: `#N/A` is written as an empty UNO value (`setDataArray` of `None` → `#N/A`). Other error tokens and non-finite values (plain NaN, `±inf`, and any payload that is not a published code as `=#ERR503!`; published payload NaNs with their code) are written as `=#ERRxxx!` formula blocks and cleaned up with the spill when they still hold the bare error literal. Chat, MCP `python_run_script`, and Run Python Script still receive the Python string or the error dict.
- `decimal.Decimal` and `fractions.Fraction` → `float` (precision loss is accepted; Calc only has doubles). Column kind must stay `"float"`, not `"int"` (truncation is not accepted). A text cell earlier in the same grid does not turn a later Decimal or Fraction into text.
- **Int fidelity:** the `split_grid` buffer is float64. Integers outside ±2^53 round on pack and unpack. Account numbers and 64-bit IDs should travel as strings. There is no int64 wire lane (Calc cells are doubles anyway). On egress, an integer that overflows float64 is written as its decimal text; `NaN` is unchanged.
- **Size threshold (mixed `None`):** a Python `None` in a mixed result below `BINARY_MIN_CELLS` stays `None` and spills as a blank. The same `None` at or above the threshold is a NaN hole in `split_grid`. Host unpack keeps that hole as `float('nan')`, so the sheet shows a Calc error. Child unpack of a mixed envelope still restores `None`. The buffer has no separate blank bit; do not collapse host NaN to `None` to hide the threshold.
- For a visible non-error marker, return a string:

```python
val = np.mean(data)
result = "NaN" if (isinstance(val, float) and math.isnan(val)) else val
```

```python
# Ingress
result = np.nansum(data)          # ignores blanks/NaNs
result = np.sum(data)             # poisons on blanks/NaN (returns NaN)

# Egress
result = None                     # empty cell
result = float("nan")             # #NUM! / #VALUE! (cascades)
result = [[1.0, np.nan, 3.0]]     # 1, error, 3
```

**We do not round-trip "real NaN" as a special visible sentinel.** `±inf` is never coerced to empty; it shows `#NUM!`.

### Author / LLM summary

- Blanks on ingress are `np.nan` in numeric arrays — use `np.nansum` / `np.nanmean` when you mean "ignore missing."
- A computed `nan` is a sheet error and poisons dependents. Return a string for a quiet marker.
- A spilled `nan`, `±inf` or `#N/A` neighbour is an error cell, not a numeric NaN. On stock Calc, a later `=PY()` whose [range argument](#multi-range-support-varargs) includes that cell shows `Err:504` and Python does not run; a single-cell argument shows the cell's own error (`#NUM!`, `#N/A`). To leave a gap a later `=PY()` can read, spill `None` (below the size threshold under Egress above) or a text marker.
- `None` is the way to produce a true empty cell on egress.
- Shared helper: `is_missing_value` in [`plugin/scripting/venv/coerce.py`](../../plugin/scripting/venv/coerce.py) (None, `""`, LO error tokens and `Err:<n>` text (`is_error_token`), float/NumPy NaN) — used by dataframe coercion and Excel-parity formula helpers. Criteria helpers (`countif`, `sumif`, the D* functions) compare an error by its text as Calc does, so an error is not blank there, and text criteria with `=`/`<>` compare numbers and booleans by their displayed text (an error criterion cell in D* matches every row). Numeric criteria compare with Calc's `approxEqual`, a boolean cell is `1` or `0` for a numeric criterion, and the text `TRUE`/`FALSE` is `1`/`0`. A numeric criterion does not match numeric text in `countif`/`sumif`/`averageif`; in D* it does (a boolean criterion cell also matches the text `1`/`0`).
- In Python scripts, `calc.matches(val, crit)` and `calc.mask(range_arr, crit)` apply these same Calc criteria rules (for example, `df[calc.mask(df["Sales"], ">10")]`); criteria are always matched in wildcard mode because the venv has no document.

Codec details: [numpy-serialization — Split-Grid encoding](../scripting/numpy-serialization.md#strategy-3-split-grid-serialization-detail).

---

## Cell types and logicals {#cell-types-and-logicals}

What Python sees after UNO unwrap / pack ([`calc_addin_data.py`](../../plugin/calc/calc_addin_data.py)):

| Calc / UNO | In `CalcRange.values` (before NumPy conversion) |
| --- | --- |
| Empty cell / `""` | `None` |
| Number | `int` or `float` |
| Logical constant (`TRUE`/`FALSE` in sheet) | Usually **`1.0`/`0.0`** from the add-in bridge (VALUE cells) |
| UNO boolean (rare on range args) | `bool` |
| Text | `str`, also when it reads `TRUE` or `=TRUE()` |

**Text stays text:** a cell that holds the text `TRUE` arrives as the string `"TRUE"`. A logical value arrives as `1.0` or `0.0`.

**Egress:** Python `True` / `False` map to `1.0` / `0.0` (UNO double) in `to_calc_compatible` and `coerce_spill_value`. Calc's Add-In bridge unpacks doubles and strings; returning doubles preserves truthiness across Calc formulas (e.g. `IF(...)`, filters, matrix operations).

**Bool grids and the 100-cell threshold:** below `BINARY_MIN_CELLS`, child ingest uses `float64` because `bool` is numeric-coercible, so the script sees `1.0`/`0.0`. At or above the threshold, `split_grid` `column_kinds` restores a bool ndarray. Egress maps both to `1.0`/`0.0`. Do not force the small path onto a bool ndarray to "fix" the dtype change.


---

## Dates and datetimes {#dates-and-datetimes}

Calc stores dates as float serials (days since `1899-12-30`). Detecting “is this a date?” requires per-cell `NumberFormat` on the main thread — too slow for range reads — so the bridge **does not** auto-coerce on ingress.

There is **no Settings checkbox** and no worker-side string guesser (`dateparser` / `pd.to_timedelta` on every cell). A former `scripting.python_convert_datetime` option did that; it is removed. Typed dates in `=PY()` / `python_run_script` are opt-in via `to_pandas` below.

LLM/MCP sheet reads are a **different, always-on** path: `read_range` enriches formatted serials to ISO / `PT…` and returns compact **`rows`** by default — [date-time-handling.md](date-time-handling.md). `=PY` / `read_range(include_format_info=False)` still use raw serials from the inspector; that does not mutate `data` in the Python worker.

- **Ingress:** serials arrive as floats (or as strings when the cell holds text). For individual cells, `calc.todate(serial)` converts a whole serial to `datetime.date` and a fractional serial to `datetime.datetime`. `todate` returns a `datetime` for a midnight `datetime64[ns]` (as from pandas) but a `date` for an equal whole serial ("date-like input is returned as is"). Both `calc.todate` and `calc.toserial` return `None` for `None`, blank text, plain `NaN`-like missing values, and `pd.NaT`, propagate coded errors, return `#VALUE!` for multi-cell values, and return `Err:502` for unparseable text or numeric text that is not an ISO date such as `"45306"` (note 8-digit `YYYYMMDD` parses as a date on Python 3.11+). Because `date` and `datetime` cannot be ordered or compared equal to each other in Python, filter out `None` (missing values) and normalize a mixed date/time column (for example with `x if isinstance(x, dt.datetime) else dt.datetime.combine(x, dt.time.min)` when `x is not None`) before sorting or calling `min`/`max`.
- **Convenience coercion in `to_pandas()`:**
  - `data.to_pandas(date_cols=True)` — automatically detects date-like columns by column-name token only (`Date`, `OrderDate`, `datetime`, `year`, and the other tokens in decision 1), not by serial magnitude. A numeric column is converted only when its name matches or the caller passes it in `date_cols`. `Update`, `Runtime`, and `Consolidated` are not dates.
    A selected numeric column uses the same rule as `parse_date_column`. When every non-null value is a finite integer from 1900 through 2200 inclusive, each value becomes 1 January of that year (`2019` → `2019-01-01`, not `1905-07-11`). Any other numeric column is days since `date_origin` (default `1899-12-30`), including a mix of a year-like integer and a real serial. `date_origin` is not applied to the year case. Values in that year window do not by themselves select a column; `Amount` stays numeric unless the caller names it.
  - `data.to_pandas(date_cols=["OrderDate", 1])` — parses specific columns by name or index.
  - `data.to_pandas(date_cols=True, date_origin="1904-01-01")` — for workbooks using a custom `NullDate`.
  - Manual coercion: `pd.to_datetime(df["date_col"], unit="D", origin="1899-12-30")` or `pd.to_datetime(df["date_col"])` for text.
- **Text stays text** by default (`"00123"` remains a string). Opt in with `to_pandas(parse_strings=True)`.
- **Header row is labels.** `parse_strings` does not rewrite it. A Calc number `2024` (stored as `2024.0`) becomes the column name `"2024"`, not `"2024.0"`. A header `"00123"` stays `"00123"`.
- **Mixed columns stay mixed** under `parse_strings`. A column is promoted to numeric or datetime only when every non-null cell parses. One text cell used to NaN out and flip the column to float.
- `header_row` outside `0 .. n_rows-1`, and `index_col` outside the columns that remain after the header row, raise `ValueError`. They are not clamped, and a negative index is not wrapped. An empty grid still returns an empty DataFrame.

### Egress (locked — do not add a datetime wire lane)

`=PY()` never puts first-class datetime objects on the UNO bridge. Conversion happens at the edges:

| Python value | Cell / spill |
| --- | --- |
| `datetime` / `date` / `time` | Naive ISO-8601 string (`YYYY-MM-DD` / `THH:MM:SS`) for formula returns; converted to serial float + `NumberFormat` during deferred spill |
| tz-aware `datetime` / `Timestamp` | **Drop tzinfo**, then naive ISO / serial. Calc does not parse `+HH:MM` or `Z` as dates ([date/time handling](date-time-handling.md)). |
| `pd.Timestamp` | Same as `datetime` (`Timestamp` subclasses it) |
| `np.datetime64` / datetime columns | Converted in the **venv** to stdlib `datetime`, then ISO / serial — **not** Unix-epoch floats from `astype(float64)` |
| `timedelta` / `pd.Timedelta` | Fractional days (`1.5` = 36 hours) with `[HH]:MM:SS` duration formatting during spill |
| `pd.NaT` / `pd.NA` | Empty cell (`""`), same as `None` |

**Deferred spill formatting:** When `=PY()` returns a DataFrame or grid with temporal values that spills via `perform_deferred_spill`, the spilled cells are written as numeric day-serial floats and formatted with the locale's standard date, time, datetime, or `[HH]:MM:SS` duration `NumberFormat` keys from `standard_temporal_format_keys` across coalesced rectangular blocks, enabling native Calc sorting, filtering, and date math. A destination cell that already has a compatible date/time format is kept (`should_preserve_temporal_format`), and unlike the chat write path no template is inherited from the cells above.

**Do not implement** a `split_grid` datetime mask, Calc-serial conversion on the float64 buffer, or Unix-epoch day counts as the `=PY()` date representation. The numeric fast path stays `i`/`u`/`f`/`b` only. Rationale: [Dates on the wire](../scripting/numpy-serialization.md#dates-on-the-wire).

Wire note (large mixed grids): above the `split_grid` threshold, stdlib `datetime` values become ISO strings in the sparse `strings` map.

---

## Pandas egress (DataFrame / Series) {#pandas-egress}

Returning a DataFrame (or named Series) uses the existing `dataframe` envelope (column labels + rectangular body). This is **shipped**. Do not add payload kinds for MultiIndex, Categorical, or empty frames.

| Return | What spills |
| --- | --- |
| DataFrame with rows | Header row + body (`dataframe_to_labeled_grid`) |
| **0-row** DataFrame | **Header only** (column names, no body) |
| DataFrame or named Series holding an image | `"Image inserted"` / `"Images inserted"` (no spill; any result holding an image drops the other values) |
| Named empty Series | Header-only one-column grid |
| Unnamed empty Series | Empty (`""`) |
| MultiIndex **columns** | Flattened labels `A / x` (not `"('A', 'x')"`). Blank and `None` levels are omitted and parts are stripped; a pandas `NaN` level stays the word `nan`; an all-blank tuple name is `value`. |
| MultiIndex **rows** / index | **Dropped** (`itertuples(index=False)`). Call `reset_index()` in the script if the index should appear as a column. |
| Categorical columns | Category **labels** (strings or codes already in the Series), not a special dtype on the wire |
| Iterators (`zip`, `map`, …), dict views, `deque`, pandas `Index` | Spilled as a list; an iterator longer than 1,048,576 items is an error (use `itertools.islice` to take part of it) |
| `pd.Period` / `pd.Interval` (scalar, in an `Index`, `Series`, or `DataFrame`) | Converted to text (`str(val)`); `pd.Period("NaT")` stays empty (`None` / `""`) |

Hierarchical Calc tables, object cards, and “include index by default” are **not** wire-codec work — see [Calc UX backlog](../enabling_numpy_in_libreoffice.md#calc-ux-backlog).

---

## Rectangular shape rules {#rectangular-shape-rules}

- **2D data must be rectangular:** every row the same length. Calc range args always arrive that way; empty cells are `None` in a full-width row, not missing list elements.
- **Jagged nested lists** (tool/LLM payloads) are **unsupported** at pack time: [`_flatten_grid_to_components`](../../plugin/scripting/payload_codec.py) raises `ValueError`. We do not pad short rows on the wire path.
- Orientation is preserved via `ensure_rectangular_2d`: a single row stays `[[a, b, c]]`; a single column stays `[[a], [b], [c]]`; a scalar becomes `[[v]]`. User scripts see this as `CalcRange.shape`, not a flat 1D list.
- A `str` or `bytes` row is one cell. `[['a', 'b'], 'cd']` becomes `[['a', 'b'], ['cd', None]]`, not a row of letters. A flat list of strings (`['ab', 'cd']`) is still one row of two cells.
- `to_pandas()` column labels are unique. A generated `name_1` suffix skips a later header that is already `name_1` (`['a', 'a', 'a_1']` → `a`, `a_1`, `a_1_1`).

---

## Deferred upgrades {#deferred-upgrades}

Not planned unless a real product need appears. **Do not treat the list below as open codec work**, and do not propose new `split_grid` payload kinds for inf / NaN / Decimal / datetime64 / empty DataFrames / MultiIndex — those are covered above.

- Do **not** switch ingress `data` to pandas DataFrame by default — [Why CalcRange](#why-calcrange-not-dataframe-by-default).
- Blank side-channel on `split_grid` + masked-array ingress so pass-through blanks stay empty and `np.mean` auto-ignores Calc blanks (upgrade can be atomic; wire already carries NaN slots).
- Formula parameters: 3rd arg `extras` for recalc deps; `collapse` on conversion; host `lp()` bridge; per-formula `timeout_sec`.
- Range alignment helper for mismatched multi-range shapes before `np.corrcoef` / element-wise math — see [Calc UX backlog](../enabling_numpy_in_libreoffice.md#calc-ux-backlog).


## Open

- `[idea M few]` Blank side-channel on `split_grid` with masked-array ingress so pass-through blanks stay empty and `np.mean` ignores Calc blanks. (§ Deferred upgrades)
- `[feature M few]` Extra `=PY()` formula parameters: a third `extras` argument for recalc dependencies, a `collapse` option on conversion, and a per-formula `timeout_sec`. (§ Deferred upgrades)
- `[feature S few]` Range alignment helper for mismatched multi-range shapes before `np.corrcoef` or element-wise math. (§ Deferred upgrades)
- `[feature M few]` Import LibrePythonista `lp("A1:B10")` calls by rewriting them to `data.to_pandas(header_row=None)`. (§ Why CalcRange, not DataFrame by default)
- `[fidelity M few]` Remaining helper-parity wave in `FU-CALC-HELPERS-9` after the four queued rows: domain and error codes under rows 2315–2319, `CalcRange` values that `IS*`/`XOR`/`IFERROR` treat as the range object, `iferror` swallowing `InterpreterError` and hiding a sandbox refusal, `np.int64` of a `NaN`, `ISEVEN`/`ISODD` of an error, lookup and text-function mismatches, blank-cell `str()` cases, bounding `_cum_payment`'s `np.arange`, and `@propagate_errors` on the remaining distribution helpers (rows 2339, 2340, 2343, 2469–2480, 2506–2509, 2518, minus the queued four).
- `[eng S few]` One home for column-label helpers (`[4554, 4618]`), keeping `0` and `"0"` as the same label on purpose (`[4590]`).
- `[fidelity S few]` Parse 400-digit number strings in grid cells without overflowing to `inf` (`[4595]`), and audit `coerce_int` on overflowing input (`[4596]`).
- `[fidelity S few]` Read `choose(index)` with `whole_number` (`[4580]`), and route `dstdev`, `dvar`, and friends through `variance()` as the one owner (`[4619]`).
- `[fidelity M few]` Calc function parity follow-ups: `TEXTSPLIT` trailing empty piece, delimiter ranges, and error arguments (`[4607]`); `TEXTJOIN` delimiter ranges (`[4608]`); `XNPV` with one cash flow (`[4609]`); one-sample `STDEVA`/`VARA` and constant-data `PEARSON` returning `#DIV/0!` (`[4610]`); `XOR` error order (`[4611]`); `npf_annuity` type rule (`[4612]`); `AMORDEGRC` overflow (`[4613]`); `LINEST` and `TREND` near `1e308` (`[4614]`); `ACCRINT` with a blank basis (`[4615]`).
