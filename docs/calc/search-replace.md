# Calc search and replace

`search_cells` and `replace_cells` live in [`plugin/calc/search.py`](../../plugin/calc/search.py). Shared descriptor setup and used-area helpers are in [`plugin/calc/spreadsheet_search.py`](../../plugin/calc/spreadsheet_search.py). Document research grep uses the same search helper.

## Filtered rows

LibreOffice's search descriptor defaults `SearchFiltered` to false, which skips rows a standard filter hides. `configure_search_descriptor` sets it to true, so both tools and document grep include those rows. Rows hidden by hand were already included.

The regex `^$` is Calc's empty-cell search (`ScDocument::IsEmptyCellSearch` in `sc/source/core/data/documen3.cxx`). LibreOffice reads `SearchFiltered` the other way for that pattern (`ScTable::SearchRangeForEmptyCell` in `sc/source/core/data/table6.cxx`), so `configure_search_descriptor` leaves the flag false for `^$`. `search_cells` then finds blanks in filtered rows. A default `replace_cells` does not fill those blanks.

## Formulas

Calc Find/Replace searches formula text (`SvxSearchCellType::FORMULA` in `sc/source/ui/unoobj/srchuno.cxx`). A hit on a formula cell therefore reports the displayed `value` and the `formula` text.

`replace_cells` leaves formulas unchanged unless `include_formulas` is true. The default path runs `queryContentCells(VALUE|DATETIME|STRING)` on the used area and calls `replaceAll` on that range, so formula text stays as it is. The answer then reports `unchanged_formulas` and the first few `unchanged_formula_cells`.

With `include_formulas` true, replace runs on the whole sheet. Formula errors on every sheet are collected before and after the replace; any cell that shows an error it did not show before is named in a `FORMULAS_NOW_IN_ERROR` warning.
