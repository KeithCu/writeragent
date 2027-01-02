# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Unit tests for CalcBridge sheet-qualified range resolution."""

from unittest.mock import MagicMock

from plugin.calc.bridge import (
    CalcBridge,
    calc_selection_to_a1,
    filter_agent_sheet_names,
    is_agent_visible_sheet,
)
from plugin.framework.errors import CalcError, UnoObjectError, is_disposal
import pytest
from plugin.tests.testing_utils import DisposedException, mark_calc


def _sheet(name: str) -> MagicMock:
    sheet = MagicMock()
    sheet.getName.return_value = name
    return sheet


def test_resolve_prefix_wins_over_sheet_name():
    doc = MagicMock()
    summary = _sheet("Summary")
    other = _sheet("Other")
    sheets = MagicMock()
    sheets.hasByName.side_effect = lambda n: n in ("Summary", "Other")
    sheets.getByName.side_effect = lambda n: summary if n == "Summary" else other
    sheets.getElementNames.return_value = ("Summary", "Other")
    doc.getSheets.return_value = sheets

    bridge = CalcBridge(doc)
    sheet, address = bridge.resolve("Summary.D4:D6", sheet_name=None)
    assert sheet is summary
    assert address == "D4:D6"


@pytest.mark.parametrize(
    "value, sheet_name, value_2",
    [
        pytest.param("Summary.A1", "Other", "Other", id="test_resolve_conflict_raises"),
        pytest.param("Summary.B4:B6", "Sources", "Sources", id="test_resolve_disagreeing_prefix_and_sheet_name_raises"),
    ],
)
def test_resolve_conflict_raises(value, sheet_name, value_2):
    doc = MagicMock()
    bridge = CalcBridge(doc)
    try:
        bridge.resolve(value, sheet_name=sheet_name)
        assert False, "expected ValueError"
    except ValueError as e:
        assert "Summary" in str(e)
        assert value_2 in str(e)


def test_get_cell_range_honours_sheet_prefix():
    doc = MagicMock()
    data = _sheet("Data")
    active = _sheet("Active")
    sheets = MagicMock()
    sheets.hasByName.side_effect = lambda n: n == "Data"
    sheets.getByName.return_value = data
    sheets.getElementNames.return_value = ("Data", "Active")
    doc.getSheets.return_value = sheets

    bridge = CalcBridge(doc)
    bridge.get_cell_range(active, "Data.A1:B2")
    data.getCellRangeByPosition.assert_called_once_with(0, 0, 1, 1)
    active.getCellRangeByPosition.assert_not_called()

def test_get_sheet_error_lists_available_sheets():
    doc = MagicMock()
    sheets = MagicMock()
    sheets.hasByName.return_value = False
    sheets.getElementNames.return_value = ("Summary", "Sources", "Data")
    doc.getSheets.return_value = sheets

    bridge = CalcBridge(doc)
    with pytest.raises(UnoObjectError) as exc_info:
        bridge.get_sheet("NonExistent")
    assert "No sheet named 'NonExistent'" in str(exc_info.value)
    assert "Available: Summary, Sources, Data" in str(exc_info.value)


def test_resolve_range_or_address_unqualified_name_prefers_sheet_local():
    """A bare name defined in both scopes returns the active sheet's cells.

    Calc shadows a workbook name with the same sheet-local name. Checking
    doc.NamedRanges first returned the global referred cells.
    """
    doc = mark_calc(MagicMock())
    global_cells = object()
    local_cells = object()

    global_named = MagicMock()
    global_named.getReferredCells.return_value = global_cells
    doc.NamedRanges.hasByName.side_effect = lambda name: name == "Total"
    doc.NamedRanges.getByName.return_value = global_named

    active = _sheet("Sheet1")
    local_named = MagicMock()
    local_named.getReferredCells.return_value = local_cells
    active.NamedRanges.hasByName.side_effect = lambda name: name == "Total"
    active.NamedRanges.getByName.return_value = local_named
    doc.getCurrentController.return_value.getActiveSheet.return_value = active

    bridge = CalcBridge(doc)
    assert bridge.resolve_range_or_address("Total") is local_cells
    doc.NamedRanges.getByName.assert_not_called()


def test_get_sheet_error_omits_leading_underscore_sheets():
    doc = MagicMock()
    sheets = MagicMock()
    sheets.hasByName.return_value = False
    sheets.getElementNames.return_value = (
        "Summary",
        "_foo",
        "__Anonymous_Sheet_DB__0",
        "Data",
    )
    doc.getSheets.return_value = sheets

    bridge = CalcBridge(doc)
    with pytest.raises(UnoObjectError) as exc_info:
        bridge.get_sheet("NonExistent")
    err_msg = str(exc_info.value)
    assert "Available: Summary, Data" in err_msg
    assert "_foo" not in err_msg
    assert "__Anonymous_Sheet_DB__0" not in err_msg
    assert not is_agent_visible_sheet("__Anonymous_Sheet_DB__0")


def test_resolve_range_or_address_disposal_propagates():
    doc = MagicMock()
    doc.getCurrentController.side_effect = DisposedException("disposed")
    doc.getSheets.side_effect = DisposedException("disposed")

    bridge = CalcBridge(doc)
    with pytest.raises(Exception) as exc_info:
        bridge.resolve_range_or_address("Total")
    assert is_disposal(exc_info.value)


def test_resolve_range_or_address_qualified_named_range():
    doc = MagicMock()
    data_sheet = _sheet("Data")
    data_named = MagicMock()
    cells = object()
    data_named.getReferredCells.return_value = cells
    data_sheet.NamedRanges.hasByName.side_effect = lambda n: n == "LocalName"
    data_sheet.NamedRanges.getByName.return_value = data_named

    sheets = MagicMock()
    sheets.hasByName.side_effect = lambda n: n == "Data"
    sheets.getByName.side_effect = lambda n: data_sheet
    doc.getSheets.return_value = sheets

    bridge = CalcBridge(doc)
    assert bridge.resolve_range_or_address("Data.LocalName") is cells
    data_sheet.NamedRanges.getByName.assert_called_once_with("LocalName")


def test_resolve_range_or_address_global_only_named_range():
    doc = mark_calc(MagicMock())
    global_cells = object()
    global_named = MagicMock()
    global_named.getReferredCells.return_value = global_cells
    doc.NamedRanges.hasByName.side_effect = lambda name: name == "GlobalTotal"
    doc.NamedRanges.getByName.return_value = global_named

    active = _sheet("Sheet1")
    active.NamedRanges.hasByName.return_value = False
    doc.getCurrentController.return_value.getActiveSheet.return_value = active

    bridge = CalcBridge(doc)
    assert bridge.resolve_range_or_address("GlobalTotal") is global_cells
    doc.NamedRanges.getByName.assert_called_once_with("GlobalTotal")


def test_resolve_range_or_address_other_visible_sheet_wins():
    doc = mark_calc(MagicMock())
    doc.NamedRanges.hasByName.return_value = False

    active = _sheet("Sheet1")
    active.NamedRanges.hasByName.return_value = False
    doc.getCurrentController.return_value.getActiveSheet.return_value = active

    sheet2 = _sheet("Sheet2")
    sheet2_named = MagicMock()
    sheet2_cells = object()
    sheet2_named.getReferredCells.return_value = sheet2_cells
    sheet2.NamedRanges.hasByName.side_effect = lambda name: name == "OtherTotal"
    sheet2.NamedRanges.getByName.return_value = sheet2_named

    sheets = MagicMock()
    sheets.getCount.return_value = 2
    sheets.getByIndex.side_effect = lambda idx: [active, sheet2][idx]
    sheets.hasByName.side_effect = lambda name: name in ("Sheet1", "Sheet2")
    sheets.getByName.side_effect = lambda name: {"Sheet1": active, "Sheet2": sheet2}[name]
    doc.getSheets.return_value = sheets

    bridge = CalcBridge(doc)
    assert bridge.resolve_range_or_address("OtherTotal") is sheet2_cells
    sheet2.NamedRanges.getByName.assert_called_once_with("OtherTotal")


def test_resolve_range_or_address_hidden_sheet_is_not_fallback():
    doc = mark_calc(MagicMock())
    doc.NamedRanges.hasByName.return_value = False

    active = _sheet("Sheet1")
    active.NamedRanges.hasByName.return_value = False
    doc.getCurrentController.return_value.getActiveSheet.return_value = active

    hidden = _sheet("__Anonymous_Sheet_DB__0")
    hidden_named = MagicMock()
    hidden_named.getReferredCells.return_value = object()
    hidden.NamedRanges.hasByName.side_effect = lambda name: name == "InternalName"
    hidden.NamedRanges.getByName.return_value = hidden_named

    sheets = MagicMock()
    sheets.getCount.return_value = 2
    sheets.getByIndex.side_effect = lambda idx: [active, hidden][idx]
    doc.getSheets.return_value = sheets

    bridge = CalcBridge(doc)
    # Falls through past named-range search to A1 resolve (which raises or uses getCellRangeByName)
    active.getCellRangeByName.return_value = object()
    bridge.resolve_range_or_address("InternalName")
    hidden.NamedRanges.getByName.assert_not_called()


def test_resolve_range_or_address_qualified_missing_does_not_fall_back_to_global():
    doc = MagicMock()
    global_named = MagicMock()
    global_named.getReferredCells.return_value = object()
    doc.NamedRanges.hasByName.side_effect = lambda name: name == "Missing"
    doc.NamedRanges.getByName.return_value = global_named

    data_sheet = _sheet("Data")
    data_sheet.NamedRanges.hasByName.return_value = False

    sheets = MagicMock()
    sheets.hasByName.side_effect = lambda name: name == "Data"
    sheets.getByName.side_effect = lambda name: data_sheet
    sheets.getCount.return_value = 1
    sheets.getByIndex.return_value = data_sheet
    doc.getSheets.return_value = sheets

    bridge = CalcBridge(doc)
    data_sheet.getCellRangeByName.return_value = object()
    bridge.resolve_range_or_address("Data.Missing")
    # Must NOT return or call global named range for "Missing"
    doc.NamedRanges.getByName.assert_not_called()


def test_calc_selection_to_a1_none_or_non_calc():
    assert calc_selection_to_a1(None) is None

    writer_doc = MagicMock()
    writer_doc.supportsService.return_value = False
    assert calc_selection_to_a1(writer_doc) is None


def test_calc_selection_to_a1_no_controller_or_selection():
    calc_doc = mark_calc(MagicMock())
    calc_doc.getCurrentController.return_value = None
    assert calc_selection_to_a1(calc_doc) is None

    controller = MagicMock()
    controller.getSelection.return_value = None
    calc_doc.getCurrentController.return_value = controller
    assert calc_selection_to_a1(calc_doc) is None

    no_addr_selection = MagicMock(spec=[])
    controller.getSelection.return_value = no_addr_selection
    assert calc_selection_to_a1(calc_doc) is None


def test_calc_selection_to_a1_valid():
    calc_doc = mark_calc(MagicMock())
    controller = MagicMock()
    selection = MagicMock()
    addr = MagicMock()
    addr.StartColumn = 0
    addr.StartRow = 0
    addr.EndColumn = 2
    addr.EndRow = 5
    selection.getRangeAddress.return_value = addr
    controller.getSelection.return_value = selection
    active_sheet = _sheet("Sheet1")
    controller.getActiveSheet.return_value = active_sheet
    calc_doc.getCurrentController.return_value = controller
    calc_doc.getSheets.return_value = MagicMock()

    assert calc_selection_to_a1(calc_doc) == "Sheet1.A1:C6"


def test_find_named_range_range_with_colon_skips_uno():
    doc = MagicMock()
    doc.getSheets.side_effect = AssertionError("no sheet scan")
    doc.getCurrentController.side_effect = AssertionError("no controller")
    bridge = CalcBridge(doc)
    assert bridge.find_named_range("A1:B2") is None
    assert bridge.find_named_range("Sheet1.A1:B2") is None
    assert bridge.find_named_range("Bob's list.A1:B2") is None
    assert bridge.find_named_range("v1.2.A1:B2") is None


def test_find_named_range_beyond_xfd_name_still_found():
    doc = mark_calc(MagicMock())
    doc.NamedRanges.hasByName.side_effect = lambda n: n == "TAX2024"
    global_named = MagicMock()
    doc.NamedRanges.getByName.return_value = global_named
    active = _sheet("Sheet1")
    active.NamedRanges.hasByName.return_value = False
    doc.getCurrentController.return_value.getActiveSheet.return_value = active
    sheets = MagicMock()
    sheets.getCount.return_value = 0
    sheets.hasByName.return_value = False
    doc.getSheets.return_value = sheets

    hit = CalcBridge(doc).find_named_range("TAX2024")
    assert hit is not None
    assert hit.scope == "global"
    assert hit.named_range is global_named


def test_get_active_sheet_not_a_spreadsheet_raises_uno_object_error():
    bridge = CalcBridge(MagicMock(spec=[]))
    with pytest.raises(UnoObjectError, match="Active document is not a spreadsheet"):
        bridge.get_active_sheet()

    writer_doc = MagicMock()
    writer_doc.supportsService.side_effect = lambda s: s == "com.sun.star.text.TextDocument"
    with pytest.raises(UnoObjectError, match="Active document is not a spreadsheet"):
        CalcBridge(writer_doc).get_active_sheet()


def test_get_active_sheet_missing_sheet_raises_uno_object_error():
    doc = mark_calc(MagicMock())
    doc.getCurrentController.return_value.getActiveSheet.return_value = None
    bridge = CalcBridge(doc)
    with pytest.raises(UnoObjectError, match="No active sheet found"):
        bridge.get_active_sheet()


def test_resolve_range_or_address_named_expression_falls_through():
    doc = mark_calc(MagicMock())
    named = MagicMock()
    named.getReferredCells.return_value = None
    doc.NamedRanges.hasByName.side_effect = lambda n: n == "Total"
    doc.NamedRanges.getByName.return_value = named

    active = _sheet("Sheet1")
    active.NamedRanges.hasByName.return_value = False
    doc.getCurrentController.return_value.getActiveSheet.return_value = active
    sheets = MagicMock()
    sheets.getCount.return_value = 0
    doc.getSheets.return_value = sheets

    sentinel = object()
    active.getCellRangeByName.return_value = sentinel

    assert CalcBridge(doc).resolve_range_or_address("Total") is sentinel


def test_resolve_range_or_address_unknown_sheet_prefix_on_range_raises():
    doc = MagicMock()
    sheets = MagicMock()
    sheets.hasByName.return_value = False
    sheets.getElementNames.return_value = ("Sheet1",)
    doc.getSheets.return_value = sheets

    with pytest.raises(UnoObjectError) as exc_info:
        CalcBridge(doc).resolve_range_or_address("NoSuch.A1:B2")
    assert "No sheet named 'NoSuch'" in str(exc_info.value)


def test_filter_agent_sheet_names_empty_and_hidden_only():
    assert filter_agent_sheet_names([]) == []
    assert filter_agent_sheet_names(["_a", "__Anonymous_Sheet_DB__0"]) == []


def test_sheet_or_active_by_name():
    sheet2 = _sheet("Sheet2")
    sheets = MagicMock()
    sheets.hasByName.return_value = True
    sheets.getByName.return_value = sheet2
    doc = MagicMock()
    doc.getSheets.return_value = sheets

    assert CalcBridge(doc).sheet_or_active("Sheet2") is sheet2
    sheets.getByName.assert_called_once_with("Sheet2")


def test_sheet_or_active_missing_name_lists_available():
    sheets = MagicMock()
    sheets.hasByName.return_value = False
    sheets.getElementNames.return_value = ("Sheet1", "Sheet2")
    doc = MagicMock()
    doc.getSheets.return_value = sheets

    with pytest.raises(UnoObjectError, match="No sheet named 'NonExistent'"):
        CalcBridge(doc).sheet_or_active("NonExistent")


def test_sheet_or_active_empty_name_is_active_sheet():
    active = _sheet("Sheet1")
    doc = mark_calc(MagicMock())
    doc.getCurrentController.return_value.getActiveSheet.return_value = active

    bridge = CalcBridge(doc)
    assert bridge.sheet_or_active(None) is active
    assert bridge.sheet_or_active("") is active


def test_resolve_cell_single_cell_named_range_returns_owning_sheet():
    active = _sheet("Sheet1")
    data_sheet = _sheet("Data")
    addr = MagicMock(StartColumn=3, EndColumn=3, StartRow=4, EndRow=4)
    cells = MagicMock()
    cells.getRangeAddress.return_value = addr
    cells.getSpreadsheet.return_value = data_sheet
    named = MagicMock()
    named.getReferredCells.return_value = cells

    active.NamedRanges.hasByName.side_effect = lambda n: n == "Note"
    active.NamedRanges.getByName.return_value = named

    doc = mark_calc(MagicMock())
    doc.getCurrentController.return_value.getActiveSheet.return_value = active
    sheets = MagicMock()
    sheets.hasByName.return_value = False
    doc.getSheets.return_value = sheets

    assert CalcBridge(doc).resolve_cell("Note") == (data_sheet, 3, 4)


def test_resolve_cell_multi_cell_named_range_raises():
    active = _sheet("Sheet1")
    addr = MagicMock(StartColumn=0, EndColumn=1, StartRow=0, EndRow=2)
    cells = MagicMock()
    cells.getRangeAddress.return_value = addr
    named = MagicMock()
    named.getReferredCells.return_value = cells

    active.NamedRanges.hasByName.side_effect = lambda n: n == "Block"
    active.NamedRanges.getByName.return_value = named

    doc = mark_calc(MagicMock())
    doc.getCurrentController.return_value.getActiveSheet.return_value = active
    sheets = MagicMock()
    sheets.hasByName.return_value = False
    doc.getSheets.return_value = sheets

    with pytest.raises(CalcError, match="A1:B3") as exc_info:
        CalcBridge(doc).resolve_cell("Block")
    assert exc_info.value.code == "INVALID_PARAM"


def test_resolve_cell_a1_uses_sheet_name_default():
    active = _sheet("Sheet1")
    active.NamedRanges.hasByName.return_value = False
    data = _sheet("Data")
    data.NamedRanges.hasByName.return_value = False

    doc = mark_calc(MagicMock())
    doc.NamedRanges.hasByName.return_value = False
    doc.getCurrentController.return_value.getActiveSheet.return_value = active
    sheets = MagicMock()
    sheets.hasByName.side_effect = lambda n: n == "Data"
    sheets.getByName.side_effect = lambda n: data
    sheets.getCount.return_value = 0
    doc.getSheets.return_value = sheets

    assert CalcBridge(doc).resolve_cell("B3", "Data") == (data, 1, 2)


def test_resolve_range_or_address_bare_range_uses_sheet_name():
    active = _sheet("Sheet1")
    data = _sheet("Data")
    sentinel = object()
    data.getCellRangeByPosition.return_value = sentinel

    doc = mark_calc(MagicMock())
    doc.getCurrentController.return_value.getActiveSheet.return_value = active
    sheets = MagicMock()
    sheets.hasByName.side_effect = lambda n: n == "Data"
    sheets.getByName.side_effect = lambda n: data
    doc.getSheets.return_value = sheets

    assert CalcBridge(doc).resolve_range_or_address("A1:B2", sheet_name="Data") is sentinel
    data.getCellRangeByPosition.assert_called_once_with(0, 0, 1, 1)
    active.getCellRangeByPosition.assert_not_called()


def test_resolve_range_or_address_named_range_ignores_sheet_name():
    active = _sheet("Sheet1")
    active.NamedRanges.hasByName.return_value = False
    cells = object()
    named = MagicMock()
    named.getReferredCells.return_value = cells

    doc = mark_calc(MagicMock())
    doc.NamedRanges.hasByName.side_effect = lambda n: n == "Totals"
    doc.NamedRanges.getByName.return_value = named
    doc.getCurrentController.return_value.getActiveSheet.return_value = active
    sheets = MagicMock()
    sheets.hasByName.return_value = False
    doc.getSheets.return_value = sheets

    assert CalcBridge(doc).resolve_range_or_address("Totals", sheet_name="Data") is cells


def test_resolve_range_or_address_prefixed_range_wins_over_sheet_name():
    active = _sheet("Sheet1")
    data = _sheet("Data")
    sentinel = object()
    data.getCellRangeByPosition.return_value = sentinel

    doc = mark_calc(MagicMock())
    doc.getCurrentController.return_value.getActiveSheet.return_value = active
    sheets = MagicMock()
    sheets.hasByName.side_effect = lambda n: n == "Data"
    sheets.getByName.side_effect = lambda n: data
    doc.getSheets.return_value = sheets

    assert CalcBridge(doc).resolve_range_or_address("Data.A1:B2", sheet_name="Sheet1") is sentinel
    data.getCellRangeByPosition.assert_called_once_with(0, 0, 1, 1)


def _named_sheets_doc(*names: str, active: str) -> tuple[MagicMock, dict[str, MagicMock]]:
    """Calc doc with the given sheet names; each sheet has empty NamedRanges."""
    doc = mark_calc(MagicMock())
    doc.NamedRanges.hasByName.return_value = False
    by_name: dict[str, MagicMock] = {}
    ordered: list[MagicMock] = []
    for name in names:
        sheet = _sheet(name)
        sheet.NamedRanges.hasByName.return_value = False
        sheet.getCellByPosition.return_value = object()
        sheet.getCellRangeByPosition.return_value = object()
        sheet.getCellRangeByName.side_effect = RuntimeError("no such range")
        by_name[name] = sheet
        ordered.append(sheet)
    doc.getCurrentController.return_value.getActiveSheet.return_value = by_name[active]
    sheets = MagicMock()
    sheets.hasByName.side_effect = lambda n: n in by_name
    sheets.getByName.side_effect = lambda n: by_name[n]
    sheets.getElementNames.return_value = names
    sheets.getCount.return_value = len(names)
    sheets.getByIndex.side_effect = lambda i: ordered[i]
    doc.getSheets.return_value = sheets
    return doc, by_name


def test_resolve_q1_cell_when_sheet_is_named_q1():
    doc, by_name = _named_sheets_doc("Summary", "Q1", active="Summary")
    summary = by_name["Summary"]
    cell = object()
    summary.getCellByPosition.return_value = cell
    bridge = CalcBridge(doc)
    assert bridge.resolve_range_or_address("Q1") is cell
    summary.getCellByPosition.assert_called_with(16, 0)
    assert bridge.resolve_cell("Q1") == (summary, 16, 0)
    assert bridge.resolve_range_or_address("q1") is cell
    assert bridge.resolve_cell("$Q1") == (summary, 16, 0)


def test_resolve_database_range_sales_when_sheet_is_named_sales():
    doc, by_name = _named_sheets_doc("Summary", "Sales", active="Summary")
    db_range = object()
    by_name["Summary"].getCellRangeByName.side_effect = None
    by_name["Summary"].getCellRangeByName.return_value = db_range
    assert CalcBridge(doc).resolve_range_or_address("Sales") is db_range


@pytest.mark.parametrize(
    "spelling",
    ["Bob's list.B1", "'Bob's list'.B1", "Bob's list!B1"],
)
def test_resolve_range_or_address_apostrophe_sheet_cell(spelling: str):
    doc, by_name = _named_sheets_doc("Sheet1", "Bob's list", active="Sheet1")
    bobs = by_name["Bob's list"]
    cell = object()
    bobs.getCellByPosition.return_value = cell
    assert CalcBridge(doc).resolve_range_or_address(spelling) is cell
    bobs.getCellByPosition.assert_called_with(1, 0)


def test_resolve_range_or_address_apostrophe_sheet_range():
    doc, by_name = _named_sheets_doc("Sheet1", "Bob's list", active="Sheet1")
    bobs = by_name["Bob's list"]
    rng = object()
    bobs.getCellRangeByPosition.return_value = rng
    assert CalcBridge(doc).resolve_range_or_address("Bob's list.B1:C3") is rng
    bobs.getCellRangeByPosition.assert_called_once_with(1, 0, 2, 2)


def test_resolve_range_or_address_known_sheet_range_spellings():
    doc, by_name = _named_sheets_doc("Sheet1", "Bob's list", "v1.2", active="Sheet1")
    sheet1 = by_name["Sheet1"]
    bobs = by_name["Bob's list"]
    dotted = by_name["v1.2"]
    rng = object()
    sheet1.getCellRangeByPosition.return_value = rng
    bobs.getCellRangeByPosition.return_value = rng
    dotted.getCellRangeByPosition.return_value = rng
    bridge = CalcBridge(doc)
    assert bridge.resolve_range_or_address("v1.2.A1:B5") is rng
    dotted.getCellRangeByPosition.assert_called_with(0, 0, 1, 4)
    assert bridge.resolve_range_or_address("Sheet1.A1:Sheet1.B5") is rng
    sheet1.getCellRangeByPosition.assert_called_with(0, 0, 1, 4)
    assert bridge.resolve_range_or_address("v1.2.A1:v1.2.B5") is rng
    dotted.getCellRangeByPosition.assert_called_with(0, 0, 1, 4)
    assert bridge.resolve_range_or_address("Bob's list.A1:Bob's list.B5") is rng
    bobs.getCellRangeByPosition.assert_called_with(0, 0, 1, 4)
    with pytest.raises((UnoObjectError, CalcError)):
        bridge.resolve_range_or_address("Sheet1.A1:v1.2.B5")


def test_resolve_sheet_local_name_with_undoubled_apostrophe_prefix():
    doc, by_name = _named_sheets_doc("Sheet1", "Bob's list", active="Sheet1")
    bobs = by_name["Bob's list"]
    cells = object()
    named = MagicMock()
    named.getReferredCells.return_value = cells
    bobs.NamedRanges.hasByName.side_effect = lambda n: n == "MyName"
    bobs.NamedRanges.getByName.return_value = named
    bridge = CalcBridge(doc)
    assert bridge.resolve_range_or_address("Bob's list.MyName") is cells
    addr = MagicMock(StartColumn=1, EndColumn=1, StartRow=0, EndRow=0)
    cells_obj = MagicMock()
    cells_obj.getRangeAddress.return_value = addr
    cells_obj.getSpreadsheet.return_value = bobs
    named.getReferredCells.return_value = cells_obj
    assert bridge.resolve_cell("Bob's list.MyName") == (bobs, 1, 0)


@pytest.mark.parametrize(
    ("query", "expected_sheet"),
    [
        ("Bob's list.MyName", "Bob's list"),
        ("'Bob's list'.MyName", "Bob's list"),
        ("Bob's list!MyName", "Bob's list"),
        ("'Bob''s list'.MyName", "Bob's list"),
        ("bob's list.MyName", "Bob's list"),
        ("v1.2.MyName", "v1.2"),
        ("'v1.2'.MyName", "v1.2"),
    ],
)
def test_find_named_range_apostrophe_and_dotted_sheet_prefixes(query: str, expected_sheet: str):
    doc, by_name = _named_sheets_doc("Sheet1", "Bob's list", "v1", "v1.2", active="Sheet1")
    bobs_nr = MagicMock()
    dotted_nr = MagicMock()
    v1_nr = MagicMock()
    global_nr = MagicMock()
    doc.NamedRanges.hasByName.side_effect = lambda n: n == "MyName"
    doc.NamedRanges.getByName.return_value = global_nr
    by_name["Bob's list"].NamedRanges.hasByName.side_effect = lambda n: n == "MyName"
    by_name["Bob's list"].NamedRanges.getByName.return_value = bobs_nr
    by_name["v1"].NamedRanges.hasByName.side_effect = lambda n: n == "MyName"
    by_name["v1"].NamedRanges.getByName.return_value = v1_nr
    by_name["v1.2"].NamedRanges.hasByName.side_effect = lambda n: n == "MyName"
    by_name["v1.2"].NamedRanges.getByName.return_value = dotted_nr

    hit = CalcBridge(doc).find_named_range(query)
    assert hit is not None
    assert hit.scope == expected_sheet
    assert hit.named_range is (bobs_nr if expected_sheet == "Bob's list" else dotted_nr)


def test_find_named_range_missing_on_dotted_sheet_does_not_fall_back():
    doc, by_name = _named_sheets_doc("Sheet1", "v1", "v1.2", active="Sheet1")
    doc.NamedRanges.hasByName.side_effect = lambda n: n == "MyName"
    doc.NamedRanges.getByName.return_value = MagicMock()
    by_name["v1"].NamedRanges.hasByName.side_effect = lambda n: n == "MyName"
    by_name["v1"].NamedRanges.getByName.return_value = MagicMock()
    by_name["v1.2"].NamedRanges.hasByName.return_value = False

    assert CalcBridge(doc).find_named_range("v1.2.MyName") is None


def test_unreadable_range_keeps_parser_reason_and_fixed_example():
    doc, _by_name = _named_sheets_doc("Sheet1", "Bob's list", active="Sheet1")
    bridge = CalcBridge(doc)
    with pytest.raises(CalcError) as inverted:
        bridge.resolve_range_or_address("B5:A1")
    assert inverted.value.code == "INVALID_PARAM"
    assert "start cell must be top-left" in str(inverted.value)
    assert "'Bob''s list'.B1" in str(inverted.value)
    with pytest.raises(CalcError) as mistyped:
        bridge.resolve_range_or_address("Sheet1.NoSuch")
    assert "'Bob''s list'.B1" in str(mistyped.value)
    assert str(mistyped.value).count("Sheet1.NoSuch") == 1


def test_column_past_xfd_is_unreadable_range():
    doc, _by_name = _named_sheets_doc("Sheet1", "Bob's list", active="Sheet1")
    bridge = CalcBridge(doc)
    for ref in ("XFE1", "A1:XFE5"):
        with pytest.raises(CalcError) as exc_info:
            bridge.resolve_range_or_address(ref)
        assert exc_info.value.code == "INVALID_PARAM"
        assert "Could not read range" in str(exc_info.value)
        assert "IndexOutOfBounds" not in str(exc_info.value)


def test_unreadable_range_on_internal_only_sheet_is_invalid_param():
    doc, _by_name = _named_sheets_doc("_data", active="_data")
    bridge = CalcBridge(doc)
    for ref in ("NoSuch", "B5:A1"):
        with pytest.raises(CalcError) as exc_info:
            bridge.resolve_range_or_address(ref)
        assert exc_info.value.code == "INVALID_PARAM"
