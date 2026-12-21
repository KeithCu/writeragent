# TEXT() number formats in Python

**Status:** built. `plugin/scripting/venv/number_format.py` is a port of LibreOffice's number formatter; `calc.fmt` (what the spreadsheet import writes for `TEXT()`) uses it.

`=PY()` code runs where there is no office (the venv child, the Collabora compute service), so a converted `TEXT(A1;"#,##0.00")` cannot ask Calc to format. The port does it in Python, with no UNO call during a recalculation.

## How it works

The module follows the C++ sources, and its names point back to them:

| Part | LibreOffice source |
|------|--------------------|
| `_Scanner`: split a section into symbols, find its type, settle each symbol | `svl/source/numbers/zforscan.cxx` (`Symbol_Division`, `ScanType`, `FinalScan`) |
| `NumberFormat`: the `;` sections, conditions, colors, `[$-409]` | `svl/source/numbers/zformat.cxx` (`SvNumberformat` constructor) |
| `_NumberWriter`, `_write_datetime`: the text of a value | `zformat.cxx` (`GetOutputString` and the `ImpGet...Output` functions) |
| Number text and rounding | `sal/rtl/math.cxx`, `strtmpl.hxx`; `tools::Time::GetClock` |
| `_guess`: English or local code | `zforlist.cxx` (`GetPreviewStringGuess`) |
| `format_value`: the entry point | `sc/source/core/tool/interpr1.cxx` (`ScInterpreter::ScText`) |

`format_value(value, code, loc, null_day)` returns the text, or `None` when Calc rejects the code (Err:502). It raises `UnsupportedFormat` for a code that needs data the port does not carry. The module uses the standard library only.

### Locale

Separators, month and day names, AM/PM, quarters and the currency come from the [document settings block](../framework/calc-document-settings.md) as a `FormatLocale`. Without a block the en-US values apply.

Calc's formatter follows the office's **locale setting**, not the document's language, so the block carries that locale. In an office with another locale than en-US, a code may be English or local (`YYYY-MM-DD` and `JJJJ-MM-TT`). Calc tries English first and takes the code as a local one when it also reads, differently, as such. `_guess` does the same, with Calc's own surprises: with a German locale `[Red]0` is an error, because the color is `[ROT]` there. `[$-409]` changes the names only: `TEXT(1.5;"[$-409]0.0")` is `02` with that locale, in Calc too.

## What is covered

All number, percent, currency, scientific, fraction, date, time, text and BOOLEAN codes; up to four sections with conditions; colors (read, then ignored); `_x` and `*x`; thousands scaling; `[H]`; `General` anywhere in a code; `[$€-407]` symbols; Julian dates before 15 October 1582; the month cases of Slavic languages; lakh grouping.

## What is not

`UnsupportedFormat`; a literal code of this kind keeps the formula native on import, and at run time `calc.fmt` gives #VALUE!:

- native numerals and spelled-out numbers (`[NatNum1]`, `[DBNum1]`, `[NatNum12 cardinal]`)
- other calendars and eras (`[~jewish]`, `G`, `E`, `R`, `AAA`), and every date code in fa-IR, the one locale whose default calendar is not Gregorian
- the names of a third language (`[$-407]MMMM` where the locale is en-US)

Known differences, all in codes no sheet is likely to have: a `$` between date parts next to a letter that is also a keyword, blanks alone in the text section, `[` alone, `"TRUE";"TRUE";"FALSE"` in a locale with other words for them. A cell whose own number format names a language uses that language in Calc; the port uses the locale setting.

## Tests

- `tests/scripting/test_number_format.py`: expected texts taken from LibreOffice 26.8, for en-US, German, Czech and Hindi.
- `tests/calc/python/test_doc_settings_uno.py`: `test_text_formats_match_calc` compares the port with `TEXT()` in the running office.
- When the port changes, compare a large set of codes with a live Calc: put values and codes in two columns, `=TEXT(A1;B1)` in a third, and run `format_value` over the same pairs. The port was checked this way with 46,000 pairs in en-US and 5,900 in each of 15 other locales (random codes and those of `svl/qa/unit/svl.cxx`).
