# Candidate `calc.*` helpers for `=PY()` scripts

Status and backlog notes (originally researched 2026-12-14; updated through step 7 / #4662).

**Question.** WriterAgent ships 338 `calc.*` helpers that give `=PY()` scripts Calc's own formula semantics (`calc.sumif`, `calc.xlookup`, `calc.networkdays`, …). Which helpers are still missing, which of them are worth building, and which should come next?

**Short answer.**

1. **The remaining gaps fall into a few groups:** step 8 Excel 2010 dotted names with new behaviour (`NORM.DIST`, `T.DIST`, `PERCENTILE.EXC`, …), financial functions (`VDB`, `PRICE`, `YIELD`, `TBILL*`), lambda-style helpers (`BYROW`, `BYCOL`, `MAP`, `REDUCE`, `SCAN`, `MAKEARRAY`), and date add-in functions (`DAYSINMONTH`, `EASTERSUNDAY`, …).
2. **The plain aggregates stay out on purpose.** `calc.sum`, `calc.average`, `calc.count`, `calc.median`, `calc.stdev` and the rest were left out because matching Calc in every case is tricky, and `math` / NumPy already cover them (section 3.1). `calc.numbers(*args)` cleans a mixed range so `np.*` works on it, and `MAXIFS` / `MINIFS` now ship alongside the existing `sumifs` family.
3. **Several inline emitters in `translate.py` gave wrong answers** (for example `QUOTIENT(-7;2)` and `RIGHT(text;0)`, section 5); step 1 (#4656) routed those through `calc.*` helpers.
4. **About 25 more names are not worth doing** because they need the document, the network or cell metadata (`INDIRECT`, `CELL`, `WEBSERVICE`, …), or because Python already does the job better (`LAMBDA`, `LET`, `FORECAST.ETS.*` parity).

5. **A December 2026 search found little new to add** (section 3.10). LibreOffice 26.2 and 26.8 added no worksheet functions. Excel's trim references (`A1:.E10`) are now supported in the importer, which passes the plain range and wraps it in `calc.trimrange`; Excel's new `HAS` / `HASANY` / `HASALL` are a **Later**, and `FLATTEN` and `IMPORTCSV` are a **Skip**.

The ranked shortlist is in [section 6](#6-ranked-shortlist).

## Table of contents

1. [What exists today](#1-what-exists-today)
2. [How this list was built](#2-how-this-list-was-built)
3. [Candidates by group](#3-candidates-by-group)
4. [Not worth doing](#4-not-worth-doing)
5. [Inline emitters that differ from Calc](#5-inline-emitters-that-differ-from-calc)
6. [Ranked shortlist](#6-ranked-shortlist)
7. [Notes for whoever builds these](#7-notes-for-whoever-builds-these)

**Effort scale used below.** **S** is an alias or a thin wrapper over an existing helper, `numpy`, `scipy.stats` or `numpy_financial` (an hour or less with tests). **M** is new logic with Calc edge cases to pin (error codes, blank and text handling, argument coercion), about half a day. **L** is a large table or an iterative algorithm whose results must match Calc's own code (`sc/source/core/tool/interpr*.cxx` or `scaddins/`), a day or more.

## 1. What exists today

`plugin/scripting/venv/calc_functions_*.py` (split alphabetically on purpose) export 338 names through `HELPER_NAMES`. The sandbox binds them as `calc` whenever a formula mentions it ([spreadsheet import §6](../calc/spreadsheet-to-python-import.md#calc-calc-parity-helpers-spreadsheet-import)). By group (pre-stack baseline; steps 1–7 add 67 helpers across these groups):

| Group | Helpers | Examples |
|-------|--------:|----------|
| Math & statistics | 78 | `normdist`, `percentrank`, `trimmean`, `ttest`, `large`, `mround` |
| Engineering & complex | 43 | `im*` (26), `bessel*`, `bit*`, `base`, `decimal`, `erf` |
| Financial | 40 | `pmt`, `xirr`, `accrint`, `coup*`, `oddfprice`, `yieldmat` |
| Lookup, array & matrix | 23 | `xlookup`, `index`, `filter`, `sort`, `unique`, `linest`, `mmult` |
| Text | 23 | `textsplit`, `textjoin`, `regex`, `numbervalue`, `fmt`, `py_str` |
| Date & time | 17 | `networkdays_intl`, `workday`, `yearfrac`, `datedif`, `eomonth` |
| Information & logical | 16 | `iferror`, `isblank`, `isnumber`, `type`, `xor` |
| Database | 12 | `dsum`, `dget`, … (all twelve) |
| Conditional aggregates | 10 | `sumif(s)`, `countif(s)`, `averageif(s)`, `subtotal`, `aggregate` |

Another ~60 Calc functions have no helper because [`translate.py`](../../plugin/calc/spreadsheet_import/translate.py) emits inline `np` / `math` / string code for them (`AVERAGE`, `ROUND`, `MEDIAN`, `STDEV`, `HOUR`, …; `AVERAGE`, `MEDIAN`, `STDEV`, and `VAR` wrap ranges in `calc.numbers`). A script author writing by hand has no dedicated aggregate helper: the inline code exists only inside generated formulas.

Related helpers that live outside `calc.*` and should not be duplicated: unit conversion in the Units domain (`plugin/scripting/venv/units.py`, Pint), forecasting in the Forecast domain (`forecast_time_series`, Holt-Winters / ARIMA), and grouping in the Analysis domain (`pivot_aggregate`, `group_summary`). See [numpy-domains.md](../scripting/numpy-domains.md).

`calc.*` ships only in the WriterAgent OXT. It is excluded from LibrePy (`LIBREPY_CALC_FUNCTIONS_EXCLUDES` in `scripts/librepy_bundle_paths.py`) and from the Collabora compute bundle (`scripts/build_compute_bundle.py`), so nothing below changes Collabora today.

## 2. How this list was built

- **Every LibreOffice function name.** `RID_STRLIST_FUNCTION_NAMES_ENGLISH` and the ODFF list in LibreOffice master [`formula/inc/core_resource.hrc`](https://github.com/LibreOffice/core/blob/master/formula/inc/core_resource.hrc) (444 function names), plus the add-in functions registered in `scaddins/source/analysis`, `scaddins/source/datefunc` and `scaddins/source/pricing`. Each name was checked against `HELPER_NAMES` and the `FUNCTION_EMITTERS` table; what remains is the candidate pool.
- **Release timing.** The array-shaping functions (`CHOOSECOLS`, `DROP`, `EXPAND`, `HSTACK`, `TAKE`, `TOCOL`, `TOROW`, `VSTACK`, `WRAPCOLS`, `WRAPROWS`, plus `TEXTSPLIT` / `TEXTBEFORE` / `TEXTAFTER`) are new in [LibreOffice 25.8](https://whatsnew.libreoffice.org/25.8/). `SEQUENCE`, `RANDARRAY` and `LET` came in 24.8 with `XLOOKUP` and `FILTER`. Master also has opcodes for `LAMBDA`, `MAP`, `REDUCE`, `SCAN`, `BYROW`, `BYCOL` and `MAKEARRAY`; I did not confirm which release ships them.
- **Excel-only functions** that turn up in `.xlsx` files LibreOffice opens (`GROUPBY`, `PIVOTBY`, `REGEXEXTRACT`, `TRIMRANGE`, `PERCENTOF`, …). LibreOffice shows these cells as errors, so a helper only helps when the importer or a script author uses it.
- **What `=PY()` authors reach for** that is not a Calc function: date serial conversion, reusing Calc criteria strings, and ignoring blanks and text in mixed ranges ([py-data-shapes](../calc/py-data-shapes.md) explains why `data` stays a `CalcRange`, so these come up constantly).
- **The existing inline emitters**, read against Calc's documented behaviour, with each Python-side claim in section 5 checked in an interpreter.

## 3. Candidates by group

Verdicts: **Next** (in the shortlist), **Do** (worth building after the shortlist), **Later** (real but low demand), **Skip** (section 4 explains).

### 3.1 Plain aggregates (left out on purpose)

`SUM`, `AVERAGE`, `COUNT`, `COUNTA`, `COUNTBLANK`, `MAX`, `MIN`, `PRODUCT`, `MEDIAN`, `STDEV(P)`, `VAR(P)`, `PERCENTILE`, `CORREL` and `COVAR` have no helper, and that was a deliberate choice: matching Calc's rules for text, blanks, logicals and errors in every case is tricky, and `sum`, `math.fsum`, `statistics` and `np.sum` / `np.nanmean` / `np.percentile` / `np.corrcoef` / `np.cov` already do the arithmetic. This list keeps that decision and does not propose them again.

What the history shows (no PR or issue discusses it; these were direct commits on 9 June 2026):

- `2a0481304` ("better calc -> python conversion") added a `calc_sum(*parts)` helper to `plugin/scripting/calc_functions.py`, a Calc-style `SUM` that skipped blanks and coerced each cell with `n`, and had the importer emit `xl.calc_sum(*data)`.
- `619b08813`, four minutes later, deleted `calc_sum`, switched the importer tests to expect `UNSUPPORTED_FUNCTION`, and left the comment that is still in `FUNCTION_EMITTERS`: "SUM: not translated — keep native =SUM(); inline np.sum(data) is lexer-safe but blank/text semantics differ from Calc." The commit message is about range clipping and gives no other reason.
- `AVERAGE`, `MAX`, `MIN`, `PRODUCT`, `MEDIAN` and the rest never had helpers; the importer has emitted inline NumPy for them since it was first added (`e22d411e2`, 8 June 2026).
- The accepted path for scripts is in [py-data-shapes](../calc/py-data-shapes.md): `np.sum(data)` / `np.mean(data)`, and the `nan*` forms when blanks should be ignored.
- #4019 (`7ce8484eb`, 25 November) added the rule in `plugin/scripting/AGENTS.md` that a Calc parity change needs a failing importer cell or a user report, which keeps this kind of work from growing without a concrete case.

What still matters is the input: a range with a blank or a text cell makes `np.mean` return NaN or raise. Two small things cover that without owning each aggregate's edge cases:

| Helper | What it does | Why | Effort | Verdict |
|--------|--------------|-----|:------:|---------|
| `numbers(*args)` (see 3.9) | Flat float array of the numeric cells of one or more ranges, blanks and text dropped | `np.mean(calc.numbers(data))` then works on a mixed range; `extract_numeric_array` already does this privately | S | **Shipped** |
| `maxifs(max_r, crit_r1, crit1, …)`, `minifs(…)` | Max / min of cells that meet every criterion | Not a plain aggregate: ships alongside `sumifs` / `averageifs` using `multi_criteria_mask` | S | **Shipped** |

A one-line tip in the `=PY()` docs ("use `calc.numbers(r)` before `np.*` when a range may hold blanks or text") would cover most of what a Calc-semantics `sum` would have given script authors.

### 3.2 Excel 2010 dotted names (mostly aliases)

`.xlsx` files use these names and LibreOffice supports all of them. About half are exact aliases of a helper that exists; the rest add a `cumulative` flag, switch to the left tail, or are a new method. Python names would use underscores, as `networkdays_intl` does (`norm_dist`, `t_inv_2t`).

The importer does not need a helper for a name that only renames an older function: `_EXCEL_2010_NAMES` in `translate.py` sends `STDEV.S`, `VAR.P`, `NORM.DIST`, `T.TEST` and the like to the older function's emitter.

| Helper | Maps to | Effort | Verdict |
|--------|---------|:------:|---------|
| `binom_inv`, `chisq_dist_rt`, `chisq_inv_rt`, `confidence_norm`, `erf_precise`, `erfc_precise`, `f_dist_rt`, `f_inv_rt`, `forecast_linear`, `gammaln_precise`, `norm_inv`, `norm_s_inv`, `percentrank_inc`, `quartile_inc`, `rank_eq`, `t_inv_2t`, `z_test` | Pure aliases of `critbinom`, `chidist`, `chiinv`, `confidence`, `erf` (one argument), `erfc`, `fdist`, `finv`, `forecast`, `gammaln`, `norminv`, `normsinv`, `percentrank`, `quartile`, `rank`, `tinv`, `ztest` | S (one line each) | **Shipped** |
| `mode_sngl` | Like `mode`, but breaks ties by first occurrence in the input (`ScModalValue_MS(true)`) instead of lowest value | S | **Shipped** |
| `percentile_inc`, `stdev_s`, `stdev_p`, `var_s`, `var_p`, `covariance_p`, `covariance_s` | Would alias the plain aggregates, which stay out (3.1); `np.percentile`, `np.std(ddof=…)`, `np.var(ddof=…)` and `np.cov(…, ddof=…)` cover them | — | **Skip** |
| `norm_dist`, `norm_s_dist`, `lognorm_dist`, `expon_dist`, `gamma_dist`, `weibull_dist`, `poisson_dist`, `binom_dist`, `negbinom_dist`, `hypgeom_dist` | Existing helper plus a required `cumulative` flag (today's `negbinomdist` and `hypgeomdist` helpers take no cumulative argument) | S | **Do** |
| `beta_dist`, `beta_inv`, `gamma_inv`, `lognorm_inv` | `BETA.DIST` puts `cumulative` fourth, before the bounds, unlike `BETADIST`; the rest are aliases | S | **Do** |
| `t_dist`, `t_dist_rt`, `t_dist_2t`, `t_inv`, `chisq_dist`, `chisq_inv`, `f_dist`, `f_inv` | Left-tail forms (with a density option) that the legacy names do not have | S–M | **Do** |
| `chisq_test`, `f_test`, `t_test` (and legacy `chitest`, `ftest`) | Chi-square and F tests are missing; `t_test` aliases `ttest` | S (`scipy.stats`) | **Do** |
| `percentile_exc`, `quartile_exc`, `percentrank_exc`, `rank_avg`, `mode_mult`, `confidence_t`, `skew_p` (Calc `SKEWP`) | New methods: exclusive percentile, averaged ties, every mode as a column, t-based interval, population skew | M (pin interpolation and error cases) | **Do** |
| `ceiling_math`, `ceiling_precise`, `iso_ceiling`, `ceiling_xcl`, `floor_math`, `floor_precise`, `floor_xcl` | Excel's rounding variants, sign and mode rules differ per name | M | **Do** (with a Calc-mode `ceiling` / `floor`) |

### 3.3 Array shaping (LibreOffice 24.8 and 25.8)

All are short NumPy over a 2-D grid. They matter because new workbooks use them, and the importer now translates these array-shaping helpers.

| Helper | What it does | Effort | Verdict |
|--------|--------------|:------:|---------|
| `vstack(*arrays)`, `hstack(*arrays)` | Stack ranges, padding short ones with `#N/A` as Calc does | S | **Shipped** |
| `take(a, rows, cols=None)`, `drop(a, rows, cols=None)` | First / last N rows or columns (negative counts from the end) | S | **Shipped** |
| `choosecols(a, *idx)`, `chooserows(a, *idx)` | Pick columns / rows by 1-based or negative index | S | **Shipped** |
| `tocol(a, ignore=0, by_col=False)`, `torow(…)` | Flatten, optionally skipping blanks and errors | S | **Shipped** |
| `wraprows(v, n, pad=#N/A)`, `wrapcols(…)`, `expand(a, rows, cols, pad)` | Reshape a vector, or pad an array | S | **Shipped** |
| `sequence(rows, cols=1, start=1, step=1)`, `randarray(rows, cols, lo, hi, whole)` | Generated arrays | S | **Shipped** |

### 3.4 Lambda-style helpers (Python callables)

In a script these take a Python function instead of `LAMBDA(...)`. They are short loops, but they give translated workbooks and Excel-minded authors a familiar shape.

| Helper | What it does | Effort | Verdict |
|--------|--------------|:------:|---------|
| `byrow(a, fn)`, `bycol(a, fn)` | One result per row / column | S | **Do** |
| `map(fn, *arrays)` (named `map_` if shadowing `builtins.map` inside the module is a problem) | Element-wise apply over same-shape arrays | S | **Do** |
| `reduce(init, a, fn)`, `scan(init, a, fn)` | Fold / running fold in row-major order | S | **Do** |
| `makearray(rows, cols, fn)` | Build an array from `fn(r, c)` | S | **Do** |
| `lambda_`, `let`, `isomitted` | Python already has these | — | **Skip** |

### 3.5 Engineering and number bases

| Helper | What it does | Effort | Verdict |
|--------|--------------|:------:|---------|
| `bin2dec`, `bin2hex`, `bin2oct`, `dec2bin`, `dec2hex`, `dec2oct`, `hex2bin`, `hex2dec`, `hex2oct`, `oct2bin`, `oct2dec`, `oct2hex` | Analysis add-in base conversions: 10-digit two's complement for negatives, optional `places`, `Err:502` past 10 digits | M for the first (shared rules), S for the other eleven | **Shipped** |
| `roman(n, mode=0)` | Arabic to Roman, with Calc's five simplification modes (`ARABIC` exists) | M | **Do** |
| `convert(value, from_unit, to_unit)` | Analysis add-in `CONVERT` | L: Calc's unit table and prefix rules (`scaddins/source/analysis/analysishelper.cxx`, `ConvertDataList`) differ from Pint's names. The Units domain already converts units for scripts | **Later** (only for importer parity) |
| `fourier(a, grouped_by_cols, inverse=False, polar=False, min_mag=0)` | Calc's `FOURIER` over `np.fft` | M (output layout) | **Later** |

### 3.6 Financial gaps

Ten financial rows remain "Not started" in the [import inventory](../calc/spreadsheet-to-python-import.md#812-master-function-inventory-goal) (`ppmt`, `rate`, `sln`, `syd`, `pduration`, `rri` now ship).

| Helper | What it does | Effort | Verdict |
|--------|--------------|:------:|---------|
| `ppmt(rate, per, nper, pv, fv=0, type=0)`, `rate(nper, pmt, pv, fv=0, type=0, guess (omitted: 0.1 with Calc's retries))` | Principal part of a payment; interest rate by iteration | S (`npf_result("ppmt", …)` and `npf_result("rate", …)`) | **Shipped** |
| `sln`, `syd`, `pduration`, `rri` | Straight-line and sum-of-years depreciation, periods to reach a value, equivalent rate | S (closed form) | **Shipped** |
| `vdb(cost, salvage, life, start, end, factor=2, no_switch=False)` | Declining balance with a switch to straight line, fractional periods | M (port `ScVDB` logic) | **Do** |
| `price`, `yield_`, `pricedisc`, `pricemat`, `received` | Bond price and yield (yield is iterative) | M, reuses `coupon_schedule` | **Do** |
| `tbilleq`, `tbillprice`, `tbillyield` | Treasury bill formulas | S | **Do** |
| `oddlyield` | Odd last-period yield (iterative) | M | **Later** |

### 3.7 Other LibreOffice math, statistics and date functions

| Helper | What it does | Effort | Verdict |
|--------|--------------|:------:|---------|
| `roundsig(value, digits)` | Round to significant digits (LibreOffice only) | S (`round_sig` already in `calc_functions_util.py`) | **Shipped** |
| `sumx2my2`, `sumx2py2`, `sumxmy2` | Paired sums of squares | S | **Do** |
| `phi(x)`, `permutationa(n, k)`, `b(trials, p, s1, s2=None)` (`BINOM.DIST.RANGE`) | Normal density, permutations with repetition, binomial range | S | **Do** |
| `daysinmonth`, `daysinyear`, `isleapyear`, `weeksinyear`, `weeks(s, e, mode)`, `months(s, e, mode)`, `years(s, e, mode)` | Date add-in functions | S each | **Do** |
| `eastersunday(year)` | Easter date serial | S | **Do** |
| `errortype(v)`, `error_type(v)` | Calc error number (502, …) and Excel's 1–8 code | S (`nan_error_code` exists) | **Do** |
| `color(r, g, b, alpha=0)` | Packed colour integer for `CharColor` etc. | S | **Later** |
| `neg(x)`, `rawsubtract(*args)`, `rand_nv`, `randbetween_nv` | Trivial in Python; `rawsubtract` skips Calc's approx rounding | S | **Later** (importer only) |
| `arraytotext(a, fmt=0)`, `valuetotext(v, fmt=0)` | Text form of an array or value | S | **Later** |
| `rot13(text)` | Add-in `ROT13` (the inventory lists it as N/A) | S | **Later** |
| `bahttext(n)` | Thai baht in words | M | **Later** |
| `findb`, `leftb`, `lenb`, `midb`, `replaceb`, `rightb`, `searchb` | Byte-counting variants for double-width text. None exist today, and the importer reports `UNSUPPORTED_FUNCTION` for them, so those cells stay native Calc formulas. Calc's "byte" is not a UTF-8 byte: `ByteLen` in `sc/source/core/tool/interpr1.cxx` counts 2 for a character in a CJK or full-width Unicode block and 1 for anything else, adds a Japanese-locale rule for `\` and `€`, and turns half of a split double-width character into a space; 26.2.3 also fixed emoji and other non-BMP characters (tdf#171165). Mostly used in old Japanese, Chinese and Korean sheets, and Excel counts bytes only when a double-byte language is set for editing. Wait for a failing importer cell or a user report, per the parity rule | M (block table, locale rule, split-character rule) | **Later** |
| `opt_barrier`, `opt_touch`, `opt_prob_hit`, `opt_prob_inmoney` | Pricing add-in option formulas | M | **Later** |

### 3.8 Excel 365 functions LibreOffice does not have

| Helper | What it does | Effort | Verdict |
|--------|--------------|:------:|---------|
| `regextest(text, pattern, case=0)`, `regexextract(text, pattern, mode=0, case=0)`, `regexreplace(text, pattern, repl, occurrence=0, case=0)` | Excel's regex trio | S over `calc.regex` / `re` | **Do** (lets the importer rescue `_xlfn.REGEX*` cells) |
| `trimrange(a, rows=3, cols=3)` | Drop blank leading / trailing rows and columns | S | **Shipped** (also a script convenience, see 3.9) |
| `percentof(subset, total)` | Share of a total | S | **Later** |
| `groupby`, `pivotby` | Grouped aggregation | M–L to match Excel's output layout | **Skip**: near-duplicate of Analysis `pivot_aggregate` / `group_summary` and of pandas `groupby` |

### 3.9 Script-author conveniences (not Calc functions)

These are the helpers that make hand-written `=PY()` code shorter. Several already exist privately in `calc_functions_util.py` and only need a public name and a docstring.

| Helper | What it does | Why | Effort | Verdict |
|--------|--------------|-----|:------:|---------|
| `todate(serial)`, `toserial(date_or_datetime)` | Calc serial ↔ `datetime.date` / `datetime` | Serials arrive as floats ([py-data-shapes § Dates](../calc/py-data-shapes.md#dates-and-datetimes)); everyone writes `dt.date(1899, 12, 30) + dt.timedelta(...)` by hand. `serial_to_date` / `date_to_serial` exist (date only; add the time fraction) | S | **Shipped** |
| `matches(value, criterion)`, `mask(range, criterion)` | Calc criteria (`">10"`, `"<>"`, `"ab*"`; every criteria helper is wildcard-only today) as a predicate or a boolean array | Reuse SUMIF-style criteria in pandas filters and loops. `match_criteria` / `multi_criteria_mask` exist | S | **Shipped** |
| `numbers(*args)` | Flat float array of the numeric cells, with Calc's rules for text, booleans and blanks | Lets scripts clean a mixed range before `np.*`, and gives the importer a safe input for its inline `np.median` / `np.std` / `np.var` / `np.mean` emitters (section 5) | S | **Shipped** |
| `align(a, b)` | Drop rows where either paired range is blank or text | Backlog item in [py-data-shapes § Deferred upgrades](../calc/py-data-shapes.md#deferred-upgrades). `clean_paired_arrays` exists | S | **Do** |
| `col_letter(n)`, `col_index("AB")` | Column number ↔ letters | Small but asked-for in scripts that build addresses; `address` covers full references only | S | **Later** |
| `err("DIV0")` or constants such as `calc.DIV0` | Return a chosen Calc error | Already possible by returning the string `"#DIV/0!"` ([py-data-shapes § Egress](../calc/py-data-shapes.md#egress-python--calc)); only a readability gain | S | **Later** |

### 3.10 Found in a December 2026 web search

A second pass over what LibreOffice and Excel shipped or previewed in 2025 and 2026, checked against `master` and the open step PRs (#4656–#4662).

- **LibreOffice 25.8** added 14 functions ([what's new](https://whatsnew.libreoffice.org/25.8/)). `TEXTBEFORE`, `TEXTAFTER` and `TEXTSPLIT` are already helpers on `master`; the other 11 (`CHOOSECOLS` … `WRAPROWS`) are in #4659.
- **LibreOffice 26.2 and 26.8** added no new worksheet functions that I could find ([26.2](https://whatsnew.libreoffice.org/26.2/), [26.8](https://www.omgubuntu.co.uk/2026/08/libreoffice-268-released)). 26.8's Shuffle is a menu command, not a function. The Calc section of the full 26.2 release notes (read 15 December 2026) confirms no new functions; its one function change is a 26.2.3 fix that makes the byte functions such as `FINDB` and `LEFTB` handle characters outside the Basic Multilingual Plane, like emoji (tdf#171165).
- **Excel** added trim references, the list-in-a-cell functions and file import:

| Item | What it is | Effort | Verdict |
|------|------------|:------:|---------|
| Trim references `A1:.E10`, `A1.:E10`, `A1.:.E10`, `A:.A` | Excel's shorthand for `TRIMRANGE(range, 2, 2)`, `(…, 1, 1)` and `(…, 3, 3)` ([TRIMRANGE](https://support.microsoft.com/en-us/Excel/trimrange-function)). Not a helper. The translator (`_split_trim_ref` in `translate.py`) strips the dots, records the plain range, and emits `np.asarray(calc.trimrange(data, r, c), dtype='object')` with `(2, 2)`, `(1, 1)`, or `(3, 3)`; whole-column and whole-row forms (`A:.A`, `1.:.3`) are clipped like any axis ref; other dot placements and `ROW`/`COLUMN` of a trim reference stay native | S (one helper in the translator) | **Done**: Calc shows `#NAME?` for these formulas, so the Verify option (on by default) has no oracle and restores the Calc formula as `VERIFY_MISMATCH`; untick Verify to keep the converted `=PY` cell (confirmed in Calc with `uno-probe.sh`) |
| `has(array, value)`, `hasany(array, values)`, `hasall(array, values)` | Whole-item membership tests for Excel's new lists in a cell ([announcement, 24 September 2026](https://techcommunity.microsoft.com/blog/excelblog/excel-now-supports-multiple-values-in-a-single-cell/4549756), [syntax](https://www.xelplus.com/excel-lists-in-cells/)) | S (`in` and sets over a flattened range) | **Later**: Insiders preview only, and Python's `in` / `set` already do it in scripts. Worth adding once it ships and an imported file uses it |
| `flatten(array, pad_value, levels)` | Spreads lists held in cells into the grid | — | **Skip**: Calc has no list or array inside a cell, so there is nothing to flatten; `tocol` (#4659) covers flattening a range |
| `importcsv(path, …)`, `importtext(path, …)` | Read a CSV or text file, local path or URL, as a spilled array ([IMPORTCSV](https://support.microsoft.com/en-us/excel/importcsv-function)) | — | **Skip**: a script can already call `pandas.read_csv` on a local path (pandas file I/O is library-level and not gated by `scripting.python_allow_files`, per [the sandbox notes](../enabling_numpy_in_libreoffice.md)), and a URL is network access. A helper would add nothing |

- **Python in Excel and pandas / polars.** Nothing new that maps to a `calc.*` helper. `data.to_pandas()` already covers the DataFrame door ([py-data-shapes](../calc/py-data-shapes.md)). A `to_polars()` would be a `CalcRange` method and a new dependency, not a helper, so it is out of scope here.

## 4. Not worth doing

| Names | Why not |
|-------|---------|
| `SUM`, `AVERAGE`, `COUNT`, `COUNTA`, `COUNTBLANK`, `MAX`, `MIN`, `PRODUCT`, `MEDIAN`, `STDEV(P)`, `VAR(P)`, `PERCENTILE`, `CORREL`, `COVAR` and their dotted aliases (`STDEV.S`, `VAR.P`, `COVARIANCE.S`, `PERCENTILE.INC`, …) | Left out on purpose: matching Calc in every case is tricky, and `math` / NumPy already cover them (3.1). `calc.numbers` handles the mixed-range input |
| `CELL`, `INFO`, `CURRENT`, `FORMULA`, `ISFORMULA`, `ISREF`, `SHEET`, `SHEETS`, `STYLE` | Need cell metadata or the document. The venv sees only values, and `=PY()` recalc runs with `python_tool_domain=""`, so no document RPC is available |
| `INDIRECT`, `OFFSET`, `GETPIVOTDATA`, `TABLE` / `MULTIPLE.OPERATIONS`, `MULTIRANGE` | Dynamic references or sheet structures; they would break Calc's dependency tracking, which relies on explicit `data` arguments |
| `HYPERLINK`, `DDE`, `WEBSERVICE`, `FILTERXML` | Cell presentation, external links, or network access, which the sandbox blocks unless the user turns on `scripting.python_allow_network`; a script that has network access can call `requests` directly. `FILTERXML` is pure but rare, and Python's `xml.etree` is a better tool |
| `LET`, `LAMBDA`, `ISOMITTED` | Python has variables and functions. `LET` is translator work, not a helper |
| `FORECAST.ETS.*` (seven names) | Matching Calc's own triple exponential smoothing (`sc/source/core/tool/interpr8.cxx`) is L effort for little use. The Forecast domain already gives scripts Holt-Winters and ARIMA |
| `CONVERT_OOO`, `WEEKNUM_OOO`, legacy `LEGACY.*` spellings | Compatibility spellings that resolve to functions covered elsewhere |
| `GOALSEEK` | In Python, `scipy.optimize.brentq` on a function is clearer; the Calc form takes cell references the venv cannot recalc |
| `IMAGE`, `STOCKHISTORY`, `TRANSLATE`, `DETECTLANGUAGE`, `COPILOT`, `CUBE*` (Excel) | Network or host features with no LibreOffice counterpart |

## 5. Inline emitters that differ from Calc

These are the inline-emitter parity bugs fixed in step 1 (#4656) by routing through `calc.*` helpers or `calc.numbers(...)` (shipped in step 1: `calc.quotient`, `right`, `trim`, `find`, `search`, `substitute`, `value`, `numbers`, `gcd`, `lcm`; `COVAR` `bias=True`). Each row lists the failing importer cell that motivated the fix (`plugin/scripting/AGENTS.md`) and the Calc behaviour confirmed against LibreOffice.

| Function | Inline code | Problem | Probe cell |
|----------|-------------|---------|------------|
| `QUOTIENT` | `a // b` | Python floors; Calc truncates toward zero. `-7 // 2` is `-4`, `QUOTIENT(-7;2)` is `-3` | `=QUOTIENT(-7;2)` |
| `RIGHT` | `s[-n:]` | `s[-0:]` is the whole string, so `RIGHT("abc";0)` returns `"abc"` instead of `""` | `=RIGHT("abc";0)` |
| `COVAR` | `np.cov(a, b)[0, 1]` | `np.cov` divides by n−1 (sample); `COVAR` is the population covariance. For `{1,2,3,4}` and `{2,4,5,9}` it gives 3.667 instead of 2.75 | `=COVAR(A1:A4;B1:B4)` with A1:A4 = 1, 2, 3, 4 and B1:B4 = 2, 4, 5, 9 (array literals do not reach the emitter, because the translator has no emitter for `ARRAY` nodes) |
| `TRIM` | `str.strip()` | Calc also collapses runs of inner spaces to one | `=TRIM("a   b")` |
| `FIND`, `SEARCH` | `str.find(...) + 1` | A miss returns 0 instead of `#VALUE!`; the start position argument is accepted and ignored; `SEARCH` ignores wildcards and regular expressions | `=FIND("z";"abc")`, `=FIND("a";"aba";2)` |
| `SUBSTITUTE` | `str.replace` | The fourth argument (which occurrence) is accepted and ignored | `=SUBSTITUTE("a-a-a";"-";"+";2)` |
| `MEDIAN`, `STDEV`, `STDEVP`, `VAR`, `VARP`, `AVERAGE` | `np.median`, `np.std`, `np.var`, `np.mean` | NaN or an exception as soon as one cell in the range is blank; Calc skips it | `=MEDIAN(A1:A3)` with A2 empty |
| `GCD`, `LCM` | `math.gcd`, `math.lcm` | Raise `TypeError` on a non-integer float such as `12.5`, which shows `#VALUE!`; check what Calc returns | `=GCD(12.5;5)` |
| `VALUE` | `np.asarray(x, dtype=float)` | Fails on text Calc accepts, such as `"1,234"` or a date string | `=VALUE("1,234")` |

The aggregate rows did not need new aggregates. For `MEDIAN`, `STDEV`, `VAR` and `AVERAGE`, the emitters keep their NumPy call and wrap each range in `calc.numbers(...)`. For `COVAR`, the emitter passes `bias=True` to `np.cov`, which is the population form. `calc.quotient`, `calc.right`, `calc.trim`, `calc.find` / `calc.search`, `calc.substitute`, `calc.gcd` / `calc.lcm` and `calc.value` now cover the rest. Analysis add-in names also import (`COM.SUN.STAR.SHEET.ADDIN.ANALYSIS.GET` is stripped in #4656), with two exceptions: #4662 keys the add-in `DURATION` by its full prefixed name (`COM.SUN.STAR.SHEET.ADDIN.ANALYSIS.GETDURATION`) so it does not collide with built-in `DURATION` (`PDURATION`), and the 10 variants in `_NATIVE_DOUBLE_ADDINS` (`ISEVEN`, `ISODD`, `GCD`, `LCM`, `WEEKNUM`, `NETWORKDAYS`, `EFFECT`, `NOMINAL`, `CUMIPMT`, `CUMPRINC`) are rejected before prefix stripping so they stay native Calc.

**Documentation drift (fixed).** The earlier drift in [Spreadsheet import §8.12](../calc/spreadsheet-to-python-import.md#812-master-function-inventory-goal) (`YIELD`, `ISFORMULA`, `ISREF`, and helper counts) is now fixed; `HELPER_NAMES` has 338 helpers (`and_`, `or_` and `logical` came later, for the importer's `AND`/`OR`; `compare`, `arith_cells`, `cellwise`, `min_or_zero`, `max_or_zero` and `power_cells` for empty cells in ranges).

## 6. Ranked shortlist

Ordered by value per hour, with shared work grouped so each step is one pull request.

| # | What | Count | Effort | Why first |
|---|------|------:|:------:|-----------|
| 1 | Inline emitter fixes: `quotient`, `right`, `trim`, `find`, `search`, `substitute`, `value`, plus `numbers` for the `MEDIAN` / `STDEV` / `VAR` / `AVERAGE` emitters and `bias=True` for `COVAR` | 8 | S–M | **Shipped** (#4656; fixed wrong answers in converted sheets, section 5) |
| 2 | `maxifs`, `minifs` | 2 | S | **Shipped** (#4657; common partner of the shipped `sumifs` family, using `multi_criteria_mask`) |
| 3 | Pure dotted aliases (3.2 first row) | 18 | S | **Shipped** (#4658; one line each for `.xlsx` statistical formulas) |
| 4 | Array shaping: `vstack`, `hstack`, `take`, `drop`, `choosecols`, `chooserows`, `tocol`, `torow`, `wraprows`, `wrapcols`, `expand`, `sequence`, `randarray`, `trimrange` | 14 | S each | **Shipped** (#4659; LibreOffice 24.8 / 25.8 functions) |
| 5 | Script conveniences: `todate`, `toserial`, `matches`, `mask`, `roundsig` | 5 | S | **Shipped** (#4660; promotes existing private code for hand-written `=PY()`) |
| 6 | Base conversions (12) | 12 | M then S | **Shipped** (#4661; engineering sheets with one shared rule set) |
| 7 | Financial: `ppmt`, `rate`, `sln`, `syd`, `pduration`, `rri` | 6 | S | **Shipped** (#4662; `npf_result` covers the first two) |
| 8 | Dotted names with new behaviour (`*_dist` with `cumulative`, left-tail `t` / `chisq` / `f`, `*_exc`, `rank_avg`, `mode_mult`, `confidence_t`, tests) | ~25 | S–M | Finishes the Excel 2010 set |
| 9 | Lambda-style helpers and the date add-in functions | 13 | S | Cheap; lower demand |
| 10 | Importer support for Excel trim references (`A1:.E10` and friends) through `calc.trimrange` | 0 new helpers | S–M | **Shipped** |

Steps 1–7 and 10 are **Shipped** (#4656–#4662), 329 helpers; steps 8–9 add about 38 more. The plain aggregates and their aliases stay out, as decided (3.1). Everything marked **Later** or **Skip** can wait for a user report.

## 7. Notes for whoever builds these

- **Where code goes.** New helpers go in the alphabetical `venv/calc_functions_*.py` file for their name and in that file's `__all__`; `HELPER_NAMES` picks them up. Do not merge the split files (`plugin/scripting/AGENTS.md`).
- **Names.** Lower case, dots become underscores (`networkdays_intl` is the precedent). Names that collide with Python keywords or builtins need a decision first: `map` (step 9) shadows a builtin inside the module but is fine as `calc.map` from scripts (the module already defines `filter` and `sort` this way); `yield` and `lambda` are keywords and need a trailing underscore.
- **Builtins inside the modules.** The helper modules call bare `sum`, `max`, `min` and `map` about 30 times (for example `subtotal` in `calc_functions_n_s.py` counts with `sum(1 for …)`). The plain aggregates staying out keeps `sum`, `max` and `min` safe, but adding `calc.map` in the same module would silently send the bare `map` calls to the new helper. Change them to `builtins.map` in that pull request, as `calc_functions_a_c.py` already does for `builtins.complex`, and do the same for any later name that collides.
- **Semantics owner.** Reuse the shared rules in `calc_functions_util.py` (`propagate_errors`, `extract_numeric_array`, `collect_a_values`, `variance`, `match_criteria`) rather than re-deciding blank and error handling per helper, and cite the `interpr*.cxx` function for each Calc rule.
- **Tests.** Behaviour goes in the module-matched `tests/scripting/test_calc_functions_<range>.py` file (AGENTS.md); new translator rows go in `tests/calc/test_spreadsheet_import_translate.py`, and `test_calc_helper_name_and_arity_contracts` checks every emitter against `HELPER_NAMES`. Aliases need only one case each that would fail if the alias pointed at the wrong helper.
- **Optional imports.** Distribution helpers use `scipy_stats()` and financial ones `npf_result`, both loaded on first use, so `calc` still imports without SciPy or `numpy_financial`. Keep that pattern.
- **Inventory doc.** Update [spreadsheet-to-python-import.md §8.12](../calc/spreadsheet-to-python-import.md#812-master-function-inventory-goal) as rows ship, and fix the drift noted in section 5. That doc still says extra function coverage is unscheduled; this research is the request that revives it.
- **Follow-ups.**
  - The `*IFS` family returns Excel's `#VALUE!` where Calc shows `Err:502` (shape) or `Err:511` (arity), and `sumifs` with no criteria pairs returns `0.0` where Calc is `Err:511`: open decision for Keith, not a defect of this stack.
  - `FIND`/`SEARCH` broadcasting and the `REPT`/`REPLACE` count rule, and `MAX`/`MIN`/`PRODUCT`/`CORREL` on raw ranges: not done in this stack.
