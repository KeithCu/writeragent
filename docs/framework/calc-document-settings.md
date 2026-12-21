# Calc document settings block for `=PY()` helpers

**Status:** built. The helpers read the null date, search mode and case, and `TEXT()` reads the locale fields ([text-number-formats.md](../calc/text-number-formats.md)).

The converted-formula helpers (`calc.*` in `plugin/scripting/venv/calc_functions_*.py`) run in the
venv child or the Collabora compute service, where there is no office: `=PY()` passes an empty tool
allowlist (`python_tool_domain=""`, see `plugin/scripting/host_rpc.py`) and the compute service has no
UNO at all (`plugin/scripting/host_tool_call.py`). So today they assume Calc's defaults: en-US text
parsing, the 1899-12-30 null date (`_SERIAL_OFFSET` in `calc_functions_util.py`), case-insensitive
compares. The one exception is the search mode, which the import reads once and bakes into each formula
as `calc.searching(mode, lambda: ...)` (`translate.py` `translate_formula`).

This adds one small **settings block**: the office reads the document's settings through UNO **once per
document**, caches them, and sends the block with every `=PY()` call. Helpers read it from a context
variable. Recalculation makes no UNO calls for it. Settings are assumed not to change while the document
is open; Reset Python Session will drop the cached block so the next call reads it again.

## What the block holds

A plain JSON-safe dict, so it pickles to the LibrePy child and travels as JSON to the compute service.
Every key is optional; a missing key keeps today's default, so an older sender or Collabora (until it
sends the block) behaves exactly as now.

| Key | UNO source (read once) | First consumer |
|-----|------------------------|----------------|
| `null_date` `[y, m, d]` | `doc.getNumberFormatSettings()` `NullDate` (already read in `spill.py`, `inspector.py`) | `serial_to_date` / `date_to_serial` offset |
| `search` `"w"`/`"r"`/`"p"` + `"x"` | existing `pipeline.document_search_mode(doc)` | `search_mode()` |
| `ignore_case` | doc `IgnoreCase` | `compare_cells` (`=`/`<>` on text) |
| `calc_as_shown` | doc `CalcAsShown` | carried only (precision-as-shown later) |
| `locale` `"de-DE"` | the office's locale setting: `ooSetupSystemLocale` in `/org.openoffice.Setup/L10N`, else `SystemLocale` in `/org.openoffice.System/L10N`. Calc's number formatter follows it, not the document's `CharLocale` | TEXT |
| `decimal_sep`, `group_sep`, `date_sep`, `time_sep`, `am`, `pm` | `i18n.LocaleData.getLocaleItem(locale)` | TEXT; VALUE / NUMBERVALUE defaults (follow-up) |
| `second_sep`, `day_name_sep` | the same item: `time100SecSeparator`, `LongDateDayOfWeekSeparator` | TEXT |
| `general`, `true_word`, `false_word`, `quarters`, `quarters_abbr` | `LocaleData.getAllFormats(locale)` index 0; `getReservedWord(locale)` | TEXT |
| `date_order` `"MDY"`/`"DMY"`/`"YMD"` | standard date format string via existing `calc_utils.standard_temporal_format_keys` | DATEVALUE (follow-up) |
| `calendar`, `months`, `months_abbr`, `months_narrow`, `days`, `days_abbr`, `week_start`, `week_min_days` | `LocaleData.getAllCalendars2(locale)` default calendar | TEXT |
| `months_genitive`, `months_partitive` and their `_abbr` | the same calendar, sent only where they differ from `months` ("28. února") | TEXT |
| `currency` | `LocaleData.getAllCurrencies2(locale)` default entry | VALUE (follow-up) |
| `format_currency`, `format_currency_code` | the entry with `UsedInCompatibleFormatCodes` | TEXT |

A new Calc document is case sensitive (`IgnoreCase` false), while the helpers' default with no block
stays case-insensitive, as in Excel and in workbooks imported from it.

Text-to-number conversion (Tools > Options > Calc > Formula) is not a document UNO property
(`ScCalcConfig::meStringConversion`, no entry in `sc/source/ui/unoobj/confuno.cxx`); leave it out of the
first PR and add it from the `org.openoffice.Office.Calc/Formula/Syntax` config once a probe shows
documents follow that value.

## Where each part goes (reusing what is there)

1. **Read and cache (office side).** New `plugin/calc/python/doc_settings.py`, one function
   `calc_settings_for(doc, state)` that fills `WorkbookState.calc_settings` (new field, `None` until read)
   and returns it. `WorkbookState` is already the per-document cache with the right lifetime (cleared on
   unload, rekeyed on reload). It is called:
   - from the open-event handler in `workbook_lifecycle.py` on `OnLoadFinished` and `OnNew` (`OnCreate`
     comes before a load sets the settings), so the read normally happens before any recalc;
   - from `build_cell_context` in `function.py` on the UI thread when the state has no block yet (a
     document that recalculates while loading). These are read-only property gets.
   - Off the UI thread `build_cell_context` uses `WorkbookState.known(doc)` (no UNO) and sends the cached
     block when that lookup finds the state. `known()` matches the document object itself, so a call
     whose document proxy was never seen on the UI thread (a recalculation driven over the UNO bridge
     from another process) gets Calc's defaults, as it gets no init script today.
2. **Carry it.** One new optional field `calc_settings: dict | None` on `SandboxRequest`
   (`sandbox_request.py`). `wire()` / `from_wire()` already walk the fields, so the LibrePy pipe needs no
   other change. `function.py` passes it beside `init_kwargs` into `run_code_in_user_venv`, which hands it to
   `ExecRequest`.
3. **Compute service.** `formula_worker.py` copies an optional `calc_settings` object from the request
   (JSON peel and multipart `meta`) into the same `SandboxRequest` field. Collabora's AddIn can fill it
   later from `ScDocument` directly (`GetDocOptions()`, `ScGlobal::getLocaleData()`), with no UNO; until
   then the service uses the defaults, as now.
4. **Read it in the helpers.** New stdlib-only `plugin/scripting/venv/doc_settings.py`: a frozen
   `DocSettings` dataclass whose defaults are today's hard-coded values, `DocSettings.from_wire(dict)`
   (ignores unknown keys), one `ContextVar`, and `doc_settings()`. `run_sandboxed_code` sets the variable
   next to `_CURRENT_SANDBOX_SCOPED_DIR`, so the timeout path's `copy_context()` carries it too. Being
   stdlib-only keeps plain scripts from importing NumPy for it.

## What it replaces

- `_SEARCH_MODE` in `calc_functions_util.py` goes; `search_mode()` reads `doc_settings().search`, and
  `calc.searching(mode, f)` stays as a per-formula override that swaps in a copy with that mode. Already
  converted sheets keep working. The import keeps emitting `calc.searching` for non-default documents
  until Collabora sends the block, so those sheets stay right there too.
- `_SERIAL_OFFSET` becomes a property of `DocSettings` (derived from `null_date`).
- `compare_cells` casefolds only when `ignore_case` is true (Calc's default stays true).

## Tests

- `tests/scripting/test_doc_settings.py` (and `test_calc_functions_util.py` for the helpers): defaults equal today's constants; `from_wire` keeps known keys
  and ignores the rest; a 1904 null date moves `serial_to_date` by 1462 days; `calc.searching` overrides and
  restores; `ignore_case=False` makes `"a" = "A"` false.
- `tests/scripting/test_sandbox_request.py`: `calc_settings` survives `wire()`/`from_wire()`.
- Compute service: a request with `calc_settings` reaches `run_sandboxed_code` (`tests/compute_service/`).
- UNO (`tests/calc/python/test_doc_settings_uno.py`): the block's month name is what `TEXT()` shows,
  the de-DE and cs-CZ data have their separators, names and currency, and the port matches `TEXT()`; a saved 1904 workbook's block makes a converted `YEAR(A1)`
  match Calc's, and a second call reuses the cached block.
- The 58 workbooks in the converter test set: match counts must not drop.
- Overhead: time 1,000 `=PY()` recalcs with and without the block (expect a dict of about 1 KB per call
  and no UNO calls after the first).

## Follow-ups (separate PRs)

Locale consumers one at a time (VALUE/NUMBERVALUE separators, DATEVALUE order), text-to-number
conversion, precision as shown.
