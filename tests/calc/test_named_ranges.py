# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.
"""Unit tests for Calc named range tools and flag parsing."""

import sys
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch
import pytest

from com.sun.star.table.CellContentType import EMPTY
from com.sun.star.uno import RuntimeException

from plugin.framework.errors import UnoObjectError
from plugin.tests.testing_utils import FakeUndoManager, mark_calc
from plugin.calc.formula_dialect import (
    GROUP_ARRAY_SEPARATORS,
    GROUP_SPECIAL,
    SPECIAL_BAD,
    XL_ENGLISH,
)
from plugin.calc.named_ranges import (
    _defined_name_error,
    _extract_range_info,
    _format_flags,
    _parse_base_address,
    _parse_flags,
    _resolve_container,
)
from plugin.framework.tool import prepare_tool_call
from tests.calc.tool_lookup import calc_tool


def _doc_with_sheet_names(*names: str) -> MagicMock:
    by_name = {}
    sheet_objs = []
    for idx, name in enumerate(names):
        sheet = MagicMock()
        sheet.getName.return_value = name
        addr = MagicMock()
        addr.Sheet = idx
        sheet.getRangeAddress.return_value = addr
        sheet_objs.append(sheet)
        by_name[name] = sheet
    sheets = MagicMock()
    sheets.getCount.return_value = len(sheet_objs)
    sheets.getByIndex.side_effect = lambda idx: sheet_objs[idx]
    sheets.hasByName.side_effect = lambda n: n in by_name
    sheets.getByName.side_effect = lambda n: by_name[n]
    sheets.getElementNames.return_value = names
    doc = mark_calc(MagicMock())
    doc.getSheets.return_value = sheets
    return doc


class _RecordingCellAddress:
    """CellAddress stand-in that keeps the fields the parser passes.

    The full suite imports ``tests/framework/test_errors.py``, which replaces
    ``sys.modules['com.sun.star.table']`` with a MagicMock. ``CellAddress(Sheet=1)``
    then returns a mock whose ``.Sheet`` is not 1, so a correct index looked
    like a failure.
    """

    def __init__(self, Sheet: int = 0, Column: int = 0, Row: int = 0) -> None:
        self.Sheet = Sheet
        self.Column = Column
        self.Row = Row


def test_named_range_unknown_sheet_prefix_errors(monkeypatch):
    # An unknown prefix must be an error; leaving the default sheet (0) would
    # anchor a relative name on the wrong sheet.
    table = sys.modules.get("com.sun.star.table")
    if table is None:
        table = MagicMock()
        monkeypatch.setitem(sys.modules, "com.sun.star.table", table)
    monkeypatch.setattr(table, "CellAddress", _RecordingCellAddress, raising=False)

    doc = _doc_with_sheet_names("Sheet1", "Data")

    with pytest.raises(UnoObjectError, match="No sheet named 'Nope'. Available: Sheet1, Data"):
        _parse_base_address(doc, "Nope.B2")
    with pytest.raises(UnoObjectError, match="No sheet named 'Missing Sheet'. Available: Sheet1, Data"):
        _parse_base_address(doc, "'Missing Sheet'!A1")

    pos = _parse_base_address(doc, "Data.B2")
    assert pos.Sheet == 1
    assert (pos.Column, pos.Row) == (1, 1)

    bobs = _doc_with_sheet_names("Sheet1", "Bob's list")
    apostrophe = _parse_base_address(bobs, "Bob's list.B2")
    assert apostrophe.Sheet == 1
    assert (apostrophe.Column, apostrophe.Row) == (1, 1)
    quoted = _parse_base_address(bobs, "'Bob's list'.B2")
    assert quoted.Sheet == 1
    dotted = _doc_with_sheet_names("Sheet1", "v1.2")
    dotted_pos = _parse_base_address(dotted, "v1.2.B2")
    assert dotted_pos.Sheet == 1
    assert (dotted_pos.Column, dotted_pos.Row) == (1, 1)

    sheet4 = MagicMock()
    sheet4.getRangeAddress.return_value = MagicMock(Sheet=4)
    bare = _parse_base_address(doc, "C3", sheet_obj=sheet4)
    assert bare.Sheet == 4
    assert (bare.Column, bare.Row) == (2, 2)


def test_parse_flags_and_format_flags():
    """Verify NamedRangeFlag parsing and formatting."""
    # None or empty
    assert _parse_flags(None) == 0
    assert _parse_flags([]) == 0
    assert _parse_flags("") == 0

    # Int passthrough
    assert _parse_flags(3) == 3

    # String parsing
    assert _parse_flags("print_area") == 2
    assert _parse_flags("filter_criteria, print_area") == 3
    assert _parse_flags(["column_header", "row_header"]) == 12

    # Roundtrip formatting
    assert _format_flags(0) == []
    assert _format_flags(2) == ["print_area"]
    assert set(_format_flags(3)) == {"filter_criteria", "print_area"}
    assert set(_format_flags(12)) == {"column_header", "row_header"}


def test_parse_flags_rejects_unknown_and_out_of_mask():
    for bad in ("printarea", ["printarea"], 16, -1, "16", 4 | 8 | 16):
        with pytest.raises(ValueError):
            _parse_flags(bad)
    assert _parse_flags(0) == 0
    assert _parse_flags("1,4,8") == 13


def test_resolve_container_global_and_sheet():
    """Verify _resolve_container routes to doc.NamedRanges or sheet.NamedRanges."""
    doc = MagicMock()
    global_nr = MagicMock()
    doc.NamedRanges = global_nr

    # Global scope
    container, scope_name, sheet = _resolve_container(doc, "global")
    assert container == global_nr
    assert scope_name == "global"
    assert sheet is None

    container, scope_name, sheet = _resolve_container(doc, None)
    assert container == global_nr
    assert scope_name == "global"

    # Sheet-specific scope
    sheet_obj = MagicMock()
    sheet_nr = MagicMock()
    sheet_obj.NamedRanges = sheet_nr
    sheet_obj.getName.return_value = "Sheet2"

    sheets = MagicMock()
    sheets.hasByName.side_effect = lambda name: name == "Sheet2"
    sheets.getByName.return_value = sheet_obj
    doc.getSheets.return_value = sheets

    container, scope_name, sheet = _resolve_container(doc, "Sheet2")
    assert container == sheet_nr
    assert scope_name == "Sheet2"
    assert sheet == sheet_obj

    # Non-existent sheet
    with pytest.raises(UnoObjectError, match="No sheet named 'NonExistentSheet'"):
        _resolve_container(doc, "NonExistentSheet")


def test_extract_range_info():
    """Verify _extract_range_info properly formats metadata and referred cells."""
    nr = MagicMock()
    nr.getName.return_value = "SalesData"
    nr.getContent.return_value = "$Sheet1.$A$1:$B$10"
    nr.getType.return_value = 2  # print_area

    pos = MagicMock()
    pos.Sheet = 0
    pos.Column = 0
    pos.Row = 0
    nr.getReferencePosition.return_value = pos

    cells = MagicMock()
    addr = MagicMock()
    addr.Sheet = 0
    addr.StartColumn = 0
    addr.StartRow = 0
    addr.EndColumn = 1
    addr.EndRow = 9
    cells.getRangeAddress.return_value = addr
    nr.getReferredCells.return_value = cells

    doc = MagicMock()
    sheet0 = MagicMock()
    sheet0.getName.return_value = "Sheet1"
    doc.getSheets.return_value.getByIndex.return_value = sheet0

    info = _extract_range_info(nr, "global", doc)
    assert info["name"] == "SalesData"
    assert info["scope"] == "global"
    assert info["content"] == "$Sheet1.$A$1:$B$10"
    assert info["flags"] == ["print_area"]
    assert info["base_position"]["address"] == "A1"
    assert info["referred_range"]["address"] == "A1:B10"
    assert info["referred_range"]["rows"] == 10
    assert info["referred_range"]["columns"] == 2


def test_named_range_tools_error_handling():
    """Verify that all named range tools return _tool_error on failures."""
    doc = mark_calc(MagicMock())
    named_ranges = MagicMock()
    doc.NamedRanges = named_ranges
    named_ranges.hasByName.return_value = False
    doc.getSheets.return_value.hasByName.return_value = False
    doc.getSheets.return_value.getCount.return_value = 0
    doc.getCurrentController.return_value.getActiveSheet.return_value.NamedRanges.hasByName.return_value = False

    ctx = MagicMock()
    ctx.doc = doc

    # 1. GetInfo not found
    res_info = calc_tool("named_range_get_info").execute_safe(ctx, name="NonExistent")
    assert res_info["status"] == "error"
    assert res_info["code"] == "NAMED_RANGE_NOT_FOUND"
    assert "named_range_list" in res_info["details"]["hint"]

    # 2. Add duplicate
    named_ranges.hasByName.return_value = True
    tool_add = calc_tool("named_range_add")
    res_add = tool_add.execute_safe(ctx, name="ExistingRange", content="A1", scope="global", base_cell="A1")
    assert res_add["status"] == "error"
    assert res_add["code"] == "NAMED_RANGE_EXISTS"

    # 3. Edit not found
    named_ranges.hasByName.return_value = False
    tool_edit = calc_tool("named_range_edit")
    res_edit = tool_edit.execute_safe(ctx, name="NonExistent", content="B1")
    assert res_edit["status"] == "error"
    assert res_edit["code"] == "NAMED_RANGE_NOT_FOUND"

    # 4. Edit rename collision
    named_ranges.hasByName.side_effect = lambda name: name in ("RangeA", "RangeB")
    named_ranges.getByName.side_effect = {"RangeA": _nr("RangeA", "A1"), "RangeB": _nr("RangeB", "B1")}.__getitem__
    res_edit_coll = tool_edit.execute_safe(ctx, name="RangeA", new_name="RangeB")
    assert res_edit_coll["status"] == "error"
    assert res_edit_coll["code"] == "NAMED_RANGE_EXISTS"

    # 5. Delete not found
    named_ranges.hasByName.side_effect = None
    named_ranges.hasByName.return_value = False
    res_del = calc_tool("named_range_delete").execute_safe(ctx, name="NonExistent")
    assert res_del["status"] == "error"
    assert res_del["code"] == "NAMED_RANGE_NOT_FOUND"

    # 6. CreateFromTitles invalid border (rejected by schema validator; uppercase enum coerces)
    tool_titles = calc_tool("named_range_create_from_titles")
    prep = prepare_tool_call(
        tool_titles,
        SimpleNamespace(doc_type="calc"),
        "named_range_create_from_titles",
        {"range": ["A1:B5"], "border": "invalid_border"},
    )
    assert prep.error is not None
    assert prep.error["code"] == "VALIDATION_ERROR"

    coerced = prepare_tool_call(
        tool_titles,
        SimpleNamespace(doc_type="calc"),
        "named_range_create_from_titles",
        {"range": ["A1:B5"], "border": "TOP"},
    )
    assert coerced.error is None
    assert coerced.kwargs["border"] == "top"

    # 7. CreateFromTitles missing range
    res_titles = tool_titles.execute_safe(ctx, range=[])
    assert res_titles["status"] == "error"
    assert res_titles["code"] == "INVALID_PARAM"

    # 8. Add invalid base_cell
    named_ranges.hasByName.side_effect = None
    named_ranges.hasByName.return_value = False
    res_add_invalid_base = tool_add.execute_safe(ctx, name="NewRange", content="A1", scope="global", base_cell="invalid!")
    assert res_add_invalid_base["status"] == "error"
    assert res_add_invalid_base["code"] == "INVALID_BASE_CELL"


def test_named_range_create_from_titles_maps_border():
    from com.sun.star.sheet.Border import LEFT, TOP

    doc = mark_calc(MagicMock())
    named_ranges = MagicMock()
    doc.NamedRanges = named_ranges
    sheet_mock = MagicMock()
    range_mock = MagicMock()
    range_addr = MagicMock(Sheet=0, StartColumn=0, StartRow=0, EndColumn=1, EndRow=5)
    range_mock.getRangeAddress.return_value = range_addr
    sheet_mock.getCellRangeByPosition.return_value = range_mock

    sheets_mock = MagicMock()
    sheets_mock.hasByName.return_value = False
    sheets_mock.getByIndex.return_value = sheet_mock
    doc.getSheets.return_value = sheets_mock
    doc.getCurrentController.return_value.getActiveSheet.return_value = sheet_mock
    ctx = MagicMock()
    ctx.doc = doc

    tool = calc_tool("named_range_create_from_titles")
    res_left = tool.execute_safe(ctx, range=["A1:B5"], border="left", scope="global")
    assert res_left["status"] == "ok"
    named_ranges.addNewFromTitles.assert_called_with(range_addr, LEFT)

    prep_default = prepare_tool_call(tool, SimpleNamespace(doc_type="calc"), "named_range_create_from_titles", {"range": ["A1:B5"]})
    assert prep_default.error is None
    res_default = tool.execute_safe(ctx, **prep_default.kwargs)
    assert res_default["status"] == "ok"
    named_ranges.addNewFromTitles.assert_called_with(range_addr, TOP)


def test_defined_name_matches_calc_is_name_valid():
    """ScRangeData::IsNameValid rejects cell refs, dots, leading digits, and spaces."""
    for illegal in ("A1", "a1", "AA10", "Q1", "R1C1", "RC", "C1", "R2", "Sales.2026", "1abc", "My Range", "", "A1:B2", "$A$1", "XFD1", "Sales?"):
        assert _defined_name_error(illegal), illegal
    assert "cell" in (_defined_name_error("A1") or "").lower()
    assert "underscore" in (_defined_name_error("Sales.2026") or "").lower()
    assert "underscore" in (_defined_name_error("1abc") or "").lower()
    for legal in ("TaxRate", "_Hidden", "Sales_2026", "Q1Sales", "DATA1", "R2D2", "Ångström", "XFE1"):
        assert _defined_name_error(legal) is None, legal


def _nr(name: str, content: str) -> MagicMock:
    nr = MagicMock()
    nr.getName.return_value = name
    nr.getContent.return_value = content
    nr.getType.return_value = 0
    nr.getReferencePosition.return_value = MagicMock(Sheet=0, Column=0, Row=0)
    nr.getReferredCells.return_value = None
    return nr


def _named_container(items: dict[str, MagicMock]) -> MagicMock:
    container = MagicMock()
    container.getElementNames.return_value = list(items)
    container.hasByName.side_effect = lambda n: n in items
    container.getByName.side_effect = lambda n: items[n]
    return container


def _probe_cell() -> MagicMock:
    cell = MagicMock()
    cell.getType.return_value = EMPTY
    cell.getError.return_value = 0
    cell.getFormula.return_value = ""
    cell.getString.return_value = ""
    cell.getValue.return_value = 0.0
    return cell


def _attach_formula_parser(doc: MagicMock, unread: dict[str, list[str]] | None = None) -> None:
    """Stand-in FormulaParser and mapper: *unread* maps content to bad parts."""
    unread = unread or {}
    parser = MagicMock()

    def parse_formula(text: str, _pos: Any) -> list[MagicMock]:
        parts = unread.get(text)
        if parts:
            tokens = []
            for part in parts:
                token = MagicMock()
                token.OpCode = 14
                token.Data = part
                tokens.append(token)
            return tokens
        token = MagicMock()
        token.OpCode = 0
        token.Data = None
        return [token]

    parser.parseFormula.side_effect = parse_formula

    mapper = MagicMock()

    def get_mappings(lang: int, group: int) -> list[Any]:
        if lang == XL_ENGLISH and group == GROUP_SPECIAL:
            entries = []
            for _idx in range(SPECIAL_BAD + 1):
                entry = MagicMock()
                entry.Token.OpCode = 14
                entries.append(entry)
            return entries
        if lang == XL_ENGLISH and group == GROUP_ARRAY_SEPARATORS:
            seps = []
            for name, opcode in (("{", 25), ("}", 26), (";", 27), (",", 28)):
                entry = MagicMock()
                entry.Name = name
                entry.Token.OpCode = opcode
                seps.append(entry)
            return seps
        entry = MagicMock()
        entry.Name = "API"
        entry.Token.OpCode = 1
        return [entry]

    mapper.getAvailableMappings.side_effect = get_mappings

    def create_instance(service: str) -> Any:
        if service == "com.sun.star.sheet.FormulaParser":
            return parser
        if service == "com.sun.star.sheet.FormulaOpCodeMapper":
            return mapper
        return MagicMock()

    doc.createInstance.side_effect = create_instance


def _sheet(name: str, items: dict[str, MagicMock]) -> MagicMock:
    sheet = MagicMock()
    sheet.getName.return_value = name
    sheet.NamedRanges = _named_container(items)
    sheet.getCellByPosition.return_value = _probe_cell()
    sheet.isProtected.return_value = False
    return sheet


def _workbook(active_name: str, sheets: list[MagicMock], global_items: dict[str, MagicMock]) -> MagicMock:
    doc = mark_calc(MagicMock())
    doc.NamedRanges = _named_container(global_items)
    by_name = {sheet.getName(): sheet for sheet in sheets}
    sheets_obj = MagicMock()
    sheets_obj.getCount.return_value = len(sheets)
    sheets_obj.getByIndex.side_effect = lambda i: sheets[i]
    sheets_obj.hasByName.side_effect = lambda n: n in by_name
    sheets_obj.getByName.side_effect = lambda n: by_name[n]
    sheets_obj.getElementNames.return_value = tuple(by_name)
    doc.getSheets.return_value = sheets_obj
    doc.getCurrentController.return_value.getActiveSheet.return_value = by_name[active_name]
    doc.getUndoManager.return_value = FakeUndoManager()
    doc.RecordChanges = False
    _attach_formula_parser(doc)
    ctx = MagicMock()
    ctx.doc = doc
    return ctx


def test_edit_rejects_illegal_rename_before_mutation():
    """Illegal new names never reach setName, and earlier fields stay unchanged."""
    nr = _nr("TaxRate", "$Sheet1.$A$1")
    ctx = _workbook("Sheet1", [_sheet("Sheet1", {})], {"TaxRate": nr})
    tool = calc_tool("named_range_edit")
    res = tool.execute_safe(ctx, name="TaxRate", new_name="A1", content="$Sheet1.$B$1")
    assert res["status"] == "error"
    assert res["code"] == "INVALID_NAME"
    nr.setName.assert_not_called()
    nr.setContent.assert_not_called()

    res_space = tool.execute_safe(ctx, name="TaxRate", new_name="Sales 2026", content="$Sheet1.$B$1")
    assert res_space["code"] == "INVALID_NAME"
    nr.setContent.assert_not_called()

    res_base = tool.execute_safe(ctx, name="TaxRate", new_name="TaxRate2", base_cell="invalid!")
    assert res_base["code"] == "INVALID_BASE_CELL"
    nr.setName.assert_not_called()


def test_edit_renames_before_other_fields():
    """setName runs first before content and type setters."""
    nr = _nr("TaxRate", "$Sheet1.$A$1")
    ctx = _workbook("Sheet1", [_sheet("Sheet1", {})], {"TaxRate": nr})
    order: list[tuple[str, str]] = []
    nr.setName.side_effect = lambda new: order.append(("name", new))
    nr.setContent.side_effect = lambda content: order.append(("content", content))
    nr.setType.side_effect = lambda mask: order.append(("type", str(mask)))

    res = calc_tool("named_range_edit").execute_safe(ctx, name="TaxRate", new_name="TaxRate2", content="$Sheet1.$B$1", flags=["print_area"])
    assert res["status"] == "ok"
    assert [step[0] for step in order] == ["name", "content", "type"]
    assert order[0] == ("name", "TaxRate2")


@pytest.mark.parametrize(
    ("fail_setter", "extra_kwargs", "expected_prior"),
    [
        ("setContent", {}, [("setName", ["TaxRate2"])]),
        ("setType", {"flags": ["print_area"]}, [("setName", ["TaxRate2"]), ("setContent", ["$Sheet1.$B$1"])]),
        (
            "setReferencePosition",
            {"flags": ["print_area"], "base_cell": "A1"},
            [("setName", ["TaxRate2"]), ("setContent", ["$Sheet1.$B$1"]), ("setType", [2])],
        ),
    ],
)
def test_edit_undoes_earlier_setters_when_a_later_setter_fails(fail_setter, extra_kwargs, expected_prior):
    """The undo bracket rolls back every earlier setter in a single undo."""
    nr = _nr("TaxRate", "$Sheet1.$A$1")
    ctx = _workbook("Sheet1", [_sheet("Sheet1", {})], {"TaxRate": nr})
    fake = ctx.doc.getUndoManager.return_value
    getattr(nr, fail_setter).side_effect = RuntimeException(f"{fail_setter} rejected", None)
    res = calc_tool("named_range_edit").execute_safe(ctx, name="TaxRate", new_name="TaxRate2", content="$Sheet1.$B$1", **extra_kwargs)
    assert res["status"] == "error"
    assert res["code"] == "TOOL_EXECUTION_ERROR"
    for setter_name, expected_args in expected_prior:
        assert [call.args[0] for call in getattr(nr, setter_name).call_args_list] == expected_args
    assert fake.undone == 1
    assert fake.entered == ["WriterAgent: Edit named range"]


def test_unqualified_name_prefers_sheet_local_shadow():
    """A bare name on a sheet with a local same-spelled range targets the local one."""
    local = _nr("Total", "local")
    glob = _nr("Total", "global")
    sheet = _sheet("Sheet1", {"Total": local})
    ctx = _workbook("Sheet1", [sheet], {"Total": glob})

    info = calc_tool("named_range_get_info").execute_safe(ctx, name="Total")
    assert info["status"] == "ok"
    assert info["result"]["scope"] == "Sheet1"
    assert info["result"]["content"] == "local"

    forced = calc_tool("named_range_get_info").execute_safe(ctx, name="Total", scope="global")
    assert forced["result"]["scope"] == "global"
    assert forced["result"]["content"] == "global"

    edit = calc_tool("named_range_edit").execute_safe(ctx, name="Total", content="$Sheet1.$C$1")
    assert edit["status"] == "ok"
    local.setContent.assert_called_once_with("$Sheet1.$C$1")
    glob.setContent.assert_not_called()

    glob_edit = calc_tool("named_range_edit").execute_safe(ctx, name="Total", scope="global", content="$Sheet1.$D$1")
    assert glob_edit["status"] == "ok"
    glob.setContent.assert_called_once_with("$Sheet1.$D$1")

    deleted = calc_tool("named_range_delete").execute_safe(ctx, name="Total")
    sheet.NamedRanges.removeByName.assert_called_once_with("Total")
    ctx.doc.NamedRanges.removeByName.assert_not_called()
    assert deleted["status"] == "ok"

    deleted_global = calc_tool("named_range_delete").execute_safe(ctx, name="Total", scope="global")
    ctx.doc.NamedRanges.removeByName.assert_called_once_with("Total")
    assert deleted_global["status"] == "ok"


def test_list_all_and_get_info_skip_hidden_sheets():
    """scope=all and the unqualified fallback omit _-prefixed generated sheets."""
    visible = _nr("Visible", "v")
    hidden = _nr("Secret", "s")
    other = _nr("Other", "o")
    anon = _nr("Anon", "a")
    sheet1 = _sheet("Sheet1", {"Visible": visible})
    hidden_sheet = _sheet("_hidden", {"Secret": hidden})
    anon_sheet = _sheet("__Anonymous_Sheet_DB__0", {"Anon": anon})
    sheet2 = _sheet("Sheet2", {"Other": other})
    ctx = _workbook("Sheet1", [sheet1, hidden_sheet, anon_sheet, sheet2], {"Global": _nr("Global", "g")})

    listed = calc_tool("named_range_list").execute_safe(ctx, scope="all")
    assert listed["status"] == "ok"
    found = {(item["scope"], item["name"]) for item in listed["result"]}
    assert found == {("global", "Global"), ("Sheet1", "Visible"), ("Sheet2", "Other")}

    missing = calc_tool("named_range_get_info").execute_safe(ctx, name="Secret")
    assert missing["status"] == "error"
    assert missing["code"] == "NAMED_RANGE_NOT_FOUND"

    explicit = calc_tool("named_range_get_info").execute_safe(ctx, name="Secret", scope="_hidden")
    assert explicit["status"] == "ok"
    assert explicit["result"]["scope"] == "_hidden"
    assert explicit["result"]["content"] == "s"

    fallback = calc_tool("named_range_get_info").execute_safe(ctx, name="Other")
    assert fallback["status"] == "ok"
    assert fallback["result"]["scope"] == "Sheet2"


def test_get_info_bare_sheet_qualified_name_resolves_sheet_scope():
    """NamedRangeGetInfo on 'Data.LocalName' with no scope returns the Data sheet's range."""
    local = _nr("LocalName", "$Data.$A$1")
    data_sheet = _sheet("Data", {"LocalName": local})
    sheet1 = _sheet("Sheet1", {})
    ctx = _workbook("Sheet1", [sheet1, data_sheet], {})

    info = calc_tool("named_range_get_info").execute_safe(ctx, name="Data.LocalName")
    assert info["status"] == "ok"
    assert info["result"]["scope"] == "Data"
    assert info["result"]["name"] == "LocalName"
    assert info["result"]["content"] == "$Data.$A$1"


def test_edit_and_delete_resolve_sheet_qualified_name():
    """Edit and delete resolve 'Data.LocalName' to the Data sheet and operate with bare name."""
    local = _nr("LocalName", "$Data.$A$1")
    data_sheet = _sheet("Data", {"LocalName": local})
    sheet1 = _sheet("Sheet1", {})
    ctx = _workbook("Sheet1", [sheet1, data_sheet], {})

    res_edit = calc_tool("named_range_edit").execute_safe(ctx, name="Data.LocalName", content="$Data.$B$1")
    assert res_edit["status"] == "ok"
    local.setContent.assert_called_once_with("$Data.$B$1")

    res_del = calc_tool("named_range_delete").execute_safe(ctx, name="Data.LocalName")
    assert res_del["status"] == "ok"
    data_sheet.NamedRanges.removeByName.assert_called_once_with("LocalName")


def test_add_validates_name_and_flags():
    """NamedRangeAdd validates name and flags before container lookup or mutation."""
    doc = MagicMock()
    named_ranges = MagicMock()
    doc.NamedRanges = named_ranges
    ctx = MagicMock()
    ctx.doc = doc

    tool = calc_tool("named_range_add")
    res_bad_name = tool.execute_safe(ctx, name="A1", content="$Sheet1.$A$1", scope="global", base_cell="A1")
    assert res_bad_name["status"] == "error"
    assert res_bad_name["code"] == "INVALID_NAME"
    named_ranges.addNewByName.assert_not_called()

    res_bad_flag = tool.execute_safe(ctx, name="TaxRate", content="$Sheet1.$A$1", scope="global", base_cell="A1", flags=["printarea"])
    assert res_bad_flag["status"] == "error"
    assert res_bad_flag["code"] == "INVALID_FLAGS"
    named_ranges.addNewByName.assert_not_called()


def test_edit_rejects_unknown_flags_before_mutation():
    """NamedRangeEdit validates flags before setName or setContent mutations."""
    nr = _nr("TaxRate", "$Sheet1.$A$1")
    ctx = _workbook("Sheet1", [_sheet("Sheet1", {})], {"TaxRate": nr})
    tool = calc_tool("named_range_edit")
    res = tool.execute_safe(ctx, name="TaxRate", new_name="TaxRate2", flags=["printarea"])
    assert res["status"] == "error"
    assert res["code"] == "INVALID_FLAGS"
    nr.setName.assert_not_called()
    nr.setContent.assert_not_called()


def test_named_range_tools_missing_sheet_is_uno_object_error():
    ctx = _workbook("Sheet1", [_sheet("Sheet1", {})], {})
    ctx.doc.getSheets.return_value.getElementNames.return_value = ("Sheet1",)

    res_info = calc_tool("named_range_get_info").execute_safe(ctx, name="X", scope="Nope")
    assert res_info["status"] == "error"
    assert res_info["code"] == "UNO_OBJECT_ERROR"
    assert "Available: Sheet1" in res_info["message"]
    assert "sheet_list" in res_info["details"]["hint"]

    res_add = calc_tool("named_range_add").execute_safe(ctx, name="X", content="A1", scope="global", base_cell="Nope.B2")
    assert res_add["status"] == "error"
    assert res_add["code"] == "UNO_OBJECT_ERROR"
    assert "Available: Sheet1" in res_add["message"]
    assert "sheet_list" in res_add["details"]["hint"]
    ctx.doc.NamedRanges.addNewByName.assert_not_called()


def test_named_range_create_from_titles_two_ranges_is_invalid_param():
    ctx = _workbook("Sheet1", [_sheet("Sheet1", {})], {})
    res = calc_tool("named_range_create_from_titles").execute_safe(ctx, range=["A1:B2", "C1:D2"])
    assert res["status"] == "error"
    assert res["code"] == "INVALID_PARAM"
    ctx.doc.NamedRanges.addNewFromTitles.assert_not_called()


def test_named_range_delete_refuses_when_formulas_break_until_confirm():
    nr = _nr("TaxRate", "0.1")
    ctx = _workbook("Sheet1", [_sheet("Sheet1", {})], {"TaxRate": nr})

    with patch("plugin.calc.named_ranges.refs_to_named_range", return_value=([("Sheet1", 1, 0)], [])):
        refused = calc_tool("named_range_delete").execute_safe(ctx, name="TaxRate")
    assert refused["status"] == "error"
    assert refused["code"] == "REFS_WOULD_BREAK"
    assert refused["details"]["refs_broken"] == 1
    assert refused["details"]["broken_cells"] == ["Sheet1.B1"]
    assert refused["details"]["name"] == "TaxRate"
    assert refused["details"]["scope"] == "global"
    assert "#NAME?" in refused["message"]
    assert "confirm=true" in refused["message"]
    ctx.doc.NamedRanges.removeByName.assert_not_called()

    with patch("plugin.calc.named_ranges.refs_to_named_range", return_value=([("Sheet1", 1, 0)], [])):
        confirmed = calc_tool("named_range_delete").execute_safe(ctx, name="TaxRate", confirm=True)
    assert confirmed["status"] == "ok"
    assert confirmed["refs_broken"] == 1
    assert confirmed["broken_cells"] == ["Sheet1.B1"]
    assert confirmed["warnings"][0]["code"] == "REFS_BROKEN"
    ctx.doc.NamedRanges.removeByName.assert_called_once_with("TaxRate")

    # Deleting a sheet-local name that shadows a global one rebinds rather than showing #NAME?.
    local_nr = _nr("MyRate", "0.5")
    sheet1 = _sheet("Sheet1", {"MyRate": local_nr})
    sheet1.getRangeAddress.return_value = SimpleNamespace(Sheet=0)
    ctx_shadow = _workbook("Sheet1", [sheet1], {"MyRate": _nr("MyRate", "0.1")})
    with patch("plugin.calc.named_ranges.refs_to_named_range", return_value=([("Sheet1", 0, 0)], [])):
        shadow_refused = calc_tool("named_range_delete").execute_safe(ctx_shadow, name="MyRate", scope="Sheet1")
    assert shadow_refused["status"] == "error"
    assert shadow_refused["code"] == "REFS_WOULD_BREAK"
    assert shadow_refused["details"]["broken_cells"] == ["Sheet1.A1"]
    sheet1.NamedRanges.removeByName.assert_not_called()


def test_edit_rename_refuses_shadow_conflicts():
    nr = _nr("Qty", "$Sales.$A$1")
    sales = _sheet("Sales", {"LocalRate": _nr("LocalRate", "$Sales.$B$1")})
    sales.getRangeAddress.return_value = SimpleNamespace(Sheet=0)
    summary = _sheet("Summary", {"Amount": _nr("Amount", "$Summary.$A$1")})
    summary.getRangeAddress.return_value = SimpleNamespace(Sheet=1)
    global_rate = _nr("GlobalRate", "$Sales.$C$1")
    ctx = _workbook("Sales", [sales, summary], {"Qty": nr, "GlobalRate": global_rate})

    # Global rename shadowed by an existing local name on any sheet.
    res_global = calc_tool("named_range_edit").execute_safe(ctx, name="Qty", new_name="Amount", scope="global")
    assert res_global["status"] == "error"
    assert res_global["code"] == "INVALID_PARAM"
    assert "shadow" in res_global["message"]
    nr.setName.assert_not_called()

    # Sheet-local rename onto a global name's spelling.
    local_rate = sales.NamedRanges.getByName("LocalRate")
    res_local = calc_tool("named_range_edit").execute_safe(
        ctx, name="LocalRate", new_name="GlobalRate", scope="Sales"
    )
    assert res_local["status"] == "error"
    assert res_local["code"] == "INVALID_PARAM"
    assert "shadow" in res_local["message"]
    local_rate.setName.assert_not_called()


def test_edit_allows_case_only_rename():
    """Case-only rename succeeds despite LibreOffice's case-insensitive hasByName."""

    def _ci_container(items: dict[str, MagicMock]) -> MagicMock:
        # Use .lower() so Straße and Strasse stay distinct like a locale where they differ;
        # return a proxy with the requested spelling sharing getPropertyValue and setName
        # to mirror ScNamedRangesObj::getByName.
        folded = {k.lower(): v for k, v in items.items()}
        container = MagicMock()
        container.getElementNames.return_value = list(items)
        container.hasByName.side_effect = lambda n: n.lower() in folded

        def _get(n: str) -> MagicMock:
            entry = folded[n.lower()]
            proxy = _nr(n, entry.getContent())
            proxy.getPropertyValue = entry.getPropertyValue
            proxy.setName = entry.setName
            return proxy

        container.getByName.side_effect = _get
        return container

    qty = _nr("Qty", "$Sales.$A$1")
    amount = _nr("Amount", "$Sales.$A$2")
    strasse_sharp = _nr("Straße", "$Sales.$A$3")
    strasse_ss = _nr("Strasse", "$Sales.$A$4")
    local_qty = _nr("Qty", "$Sales.$B$1")
    sales = _sheet("Sales", {})
    sales.NamedRanges = _ci_container({"Qty": local_qty})
    sales.getRangeAddress.return_value = SimpleNamespace(Sheet=0)
    ctx = _workbook("Sales", [sales], {})
    ctx.doc.NamedRanges = _ci_container(
        {"Qty": qty, "Amount": amount, "Straße": strasse_sharp, "Strasse": strasse_ss}
    )
    tool = calc_tool("named_range_edit")

    # Exact same spelling and case is a no-op.
    res_same = tool.execute_safe(ctx, name="Qty", new_name="Qty", scope="global")
    assert res_same["status"] == "ok"
    qty.setName.assert_not_called()

    # Case-only rename calls setName even when the same spelling exists in another scope.
    res_case = tool.execute_safe(ctx, name="Qty", new_name="QTY", scope="global")
    assert res_case["status"] == "ok"
    assert "QTY" in res_case["message"]
    qty.setName.assert_called_once_with("QTY")
    local_qty.setName.assert_not_called()

    # A real case-insensitive collision with a different name is still refused.
    res_coll = tool.execute_safe(ctx, name="Qty", new_name="AMOUNT", scope="global")
    assert res_coll["status"] == "error"
    assert res_coll["code"] == "NAMED_RANGE_EXISTS"
    qty.setName.assert_called_once_with("QTY")

    # Distinct entries that Python casefold()/upper() equate must still be refused.
    res_strasse = tool.execute_safe(ctx, name="Straße", new_name="Strasse", scope="global")
    assert res_strasse["status"] == "error"
    assert res_strasse["code"] == "NAMED_RANGE_EXISTS"
    strasse_sharp.setName.assert_not_called()

    # Passing the target spelling as name when the stored spelling differs still renames.
    fresh_qty = _nr("Qty", "$Sales.$A$1")
    ctx_fresh = _workbook("Sales", [sales], {})
    ctx_fresh.doc.NamedRanges = _ci_container({"Qty": fresh_qty})
    res_target_spelling = tool.execute_safe(ctx_fresh, name="QTY", new_name="QTY", scope="global")
    assert res_target_spelling["status"] == "ok"
    fresh_qty.setName.assert_called_once_with("QTY")


def test_unreadable_named_range_content_is_refused():
    """Bad formula tokens refuse add/edit, name the unread part, and leave the workbook unchanged."""
    sheet1 = _sheet("Sheet1", {})
    budget = _sheet("Budget", {})
    bobs = _sheet("Bob's list", {})
    my_sheet = _sheet("My Sheet", {})
    q1 = _sheet("Q1 Data", {})
    q1_2 = _sheet("Q1 Data 2", {})
    data2 = _sheet("Data 2", {})
    year = _sheet("2024", {})
    ctx = _workbook(
        "Sheet1",
        [sheet1, budget, bobs, my_sheet, q1, q1_2, data2, year],
        {"TaxRate": _nr("TaxRate", "$Sheet1.$A$1")},
    )
    _attach_formula_parser(
        ctx.doc,
        {
            "Bugdet.B2": ["bugdet.b2"],
            "Bugdet!B2": ["bugdet"],
            "$Bob's list.$B$2:$B$3": ["$bob", "'s list.$b$2:$b$3"],
            "$Bob's list.$B$2+$Bob's list.$B$3": ["$bob", "'s list.$b$2+$bob", "'s list.$b$3"],
            "Bob's list!B2": ["bob's list"],
            "$Budget.$A$1:$A$3x": ["$a$3x"],
            "$'My Sheet'.$B$2+Bugdet.B1": ["bugdet.b1"],
            "$Q1 Data 2.$A$1": ["$q1", "data", "2.$a$1"],
            "$Q9 Data 2.$A$1": ["$q9", "data", "2.$a$1"],
            "SUM(My Sheet.B2;Q1 Data.B3)": ["my sheet.b2", "q1 data.b3"],
            "$My Sheet.$A$1:$Q1 Data.$B$2": ["$my", "sheet.$a$1:$q1", "data.$b$2"],
            'IF($A$1="My Sheet.B2";My Sheet.B2;1)': ["my sheet.b2"],
        },
    )
    add = calc_tool("named_range_add")

    miss = add.execute_safe(ctx, name="Sales", content="Bugdet.B2", scope="global", base_cell="A1")
    assert miss["status"] == "error"
    assert miss["code"] == "INVALID_PARAM"
    assert "bugdet.b2" in miss["message"]
    assert "Available: Sheet1, Budget, Bob's list, My Sheet, Q1 Data, Q1 Data 2, Data 2, 2024" in miss["message"]
    ctx.doc.NamedRanges.addNewByName.assert_not_called()

    bang = add.execute_safe(ctx, name="Sales", content="Bugdet!B2", scope="global", base_cell="A1")
    assert bang["code"] == "INVALID_PARAM"
    assert '"bugdet"' in bang["message"]
    assert "Available:" in bang["message"]
    ctx.doc.NamedRanges.addNewByName.assert_not_called()

    quoted = add.execute_safe(ctx, name="Sales", content="$Bob's list.$B$2:$B$3", scope="global", base_cell="A1")
    assert quoted["code"] == "INVALID_PARAM"
    assert '"$bob"' in quoted["message"]
    assert "\"'s list.$b$2:$b$3\"" in quoted["message"]
    assert "Available: Sheet1, Budget, Bob's list, My Sheet, Q1 Data, Q1 Data 2, Data 2, 2024" in quoted["message"]
    assert "$'Bob''s list'.$B$2:$B$3" in quoted["message"]
    ctx.doc.NamedRanges.addNewByName.assert_not_called()

    bang_quote = add.execute_safe(ctx, name="Sales", content="Bob's list!B2", scope="global", base_cell="A1")
    assert bang_quote["code"] == "INVALID_PARAM"
    assert "'Bob''s list'!B2" in bang_quote["message"]
    ctx.doc.NamedRanges.addNewByName.assert_not_called()

    both = add.execute_safe(ctx, name="Sales", content="$Bob's list.$B$2+$Bob's list.$B$3", scope="global", base_cell="A1")
    assert both["code"] == "INVALID_PARAM"
    assert "$'Bob''s list'.$B$2+$'Bob''s list'.$B$3" in both["message"]
    ctx.doc.NamedRanges.addNewByName.assert_not_called()

    trailing = add.execute_safe(ctx, name="Sales", content="$Budget.$A$1:$A$3x", scope="global", base_cell="A1")
    assert trailing["code"] == "INVALID_PARAM"
    assert "$a$3x" in trailing["message"]
    ctx.doc.NamedRanges.addNewByName.assert_not_called()

    mixed = add.execute_safe(ctx, name="Sales", content="$'My Sheet'.$B$2+Bugdet.B1", scope="global", base_cell="A1")
    assert mixed["code"] == "INVALID_PARAM"
    assert "$''My Sheet''" not in mixed["message"]
    ctx.doc.NamedRanges.addNewByName.assert_not_called()

    longer = add.execute_safe(ctx, name="Sales", content="$Q1 Data 2.$A$1", scope="global", base_cell="A1")
    assert longer["code"] == "INVALID_PARAM"
    assert "$'Q1 Data 2'.$A$1" in longer["message"]
    assert "$'Q1 Data' 2.$A$1" not in longer["message"]
    ctx.doc.NamedRanges.addNewByName.assert_not_called()

    two_sheets = add.execute_safe(
        ctx, name="Sales", content="SUM(My Sheet.B2;Q1 Data.B3)", scope="global", base_cell="A1"
    )
    assert two_sheets["code"] == "INVALID_PARAM"
    assert "SUM('My Sheet'.B2;'Q1 Data'.B3)" in two_sheets["message"]
    ctx.doc.NamedRanges.addNewByName.assert_not_called()

    spanned = add.execute_safe(
        ctx, name="Sales", content="$My Sheet.$A$1:$Q1 Data.$B$2", scope="global", base_cell="A1"
    )
    assert spanned["code"] == "INVALID_PARAM"
    assert "$'My Sheet'.$A$1:$'Q1 Data'.$B$2" in spanned["message"]
    ctx.doc.NamedRanges.addNewByName.assert_not_called()

    missing_join = add.execute_safe(ctx, name="Sales", content="$Q9 Data 2.$A$1", scope="global", base_cell="A1")
    assert missing_join["code"] == "INVALID_PARAM"
    assert "Use " not in missing_join["message"]
    ctx.doc.NamedRanges.addNewByName.assert_not_called()

    in_string = add.execute_safe(
        ctx,
        name="Sales",
        content='IF($A$1="My Sheet.B2";My Sheet.B2;1)',
        scope="global",
        base_cell="A1",
    )
    assert in_string["code"] == "INVALID_PARAM"
    assert 'IF($A$1="My Sheet.B2";\'My Sheet\'.B2;1)' in in_string["message"]
    assert "\"'My Sheet'.B2\"" not in in_string["message"]
    ctx.doc.NamedRanges.addNewByName.assert_not_called()

    nr = ctx.doc.NamedRanges.getByName("TaxRate")
    edit = calc_tool("named_range_edit").execute_safe(ctx, name="TaxRate", content="Bugdet.B2")
    assert edit["code"] == "INVALID_PARAM"
    assert "bugdet.b2" in edit["message"]
    nr.setContent.assert_not_called()
    assert nr.getContent() == "$Sheet1.$A$1"


def test_get_info_without_scope_finds_apostrophe_and_dotted_sheet_local_names():
    bobs_nr = _nr("MyName", "$'Bob''s list'.$B$1")
    dotted_nr = _nr("MyName", "$'v1.2'.$B$1")
    global_nr = _nr("MyName", "$Sheet1.$A$1")
    ctx = _workbook(
        "Sheet1",
        [
            _sheet("Sheet1", {}),
            _sheet("Bob's list", {"MyName": bobs_nr}),
            _sheet("v1.2", {"MyName": dotted_nr}),
        ],
        {"MyName": global_nr},
    )
    info = calc_tool("named_range_get_info")

    bobs_res = info.execute_safe(ctx, name="Bob's list.MyName")
    assert bobs_res["status"] == "ok"
    assert bobs_res["result"]["scope"] == "Bob's list"
    assert bobs_res["result"]["name"] == "MyName"

    dotted_res = info.execute_safe(ctx, name="v1.2.MyName")
    assert dotted_res["status"] == "ok"
    assert dotted_res["result"]["scope"] == "v1.2"
    assert dotted_res["result"]["name"] == "MyName"

    unprefixed_res = info.execute_safe(ctx, name="MyName")
    assert unprefixed_res["status"] == "ok"
    assert unprefixed_res["result"]["scope"] == "global"


def test_named_range_create_from_titles_refuses_cross_sheet_and_single_axis():
    sheet1 = _sheet("Sheet1", {})
    sheet2 = _sheet("Sheet2", {})
    ctx = _workbook("Sheet1", [sheet1, sheet2], {})
    tool = calc_tool("named_range_create_from_titles")

    def _range(sheet_idx: int, c1: int, r1: int, c2: int, r2: int) -> MagicMock:
        rng = MagicMock()
        rng.getRangeAddress.return_value = SimpleNamespace(
            Sheet=sheet_idx, StartColumn=c1, StartRow=r1, EndColumn=c2, EndRow=r2,
        )
        return rng

    with patch("plugin.calc.named_ranges.CalcBridge") as bridge_cls:
        bridge = bridge_cls.return_value
        bridge.get_sheet.side_effect = lambda name: sheet1 if name == "Sheet1" else sheet2

        # Cross-sheet local scope would overwrite Sheet2's names with Sheet1's.
        bridge.resolve_range_or_address.return_value = _range(0, 0, 0, 1, 2)
        res_xsheet = tool.execute_safe(ctx, range=["Sheet1.A1:B3"], border="top", scope="Sheet2")
        assert res_xsheet["status"] == "error"
        assert res_xsheet["code"] == "INVALID_PARAM"
        sheet2.NamedRanges.addNewFromTitles.assert_not_called()

        # Single-row table for top/bottom and single-column table for left/right create nothing.
        bridge.resolve_range_or_address.return_value = _range(0, 0, 0, 1, 0)
        for border in ("top", "bottom"):
            res_row = tool.execute_safe(ctx, range=["Sheet1.A1:B1"], border=border, scope="global")
            assert res_row["status"] == "error"
            assert res_row["code"] == "INVALID_PARAM"

        bridge.resolve_range_or_address.return_value = _range(0, 0, 0, 0, 2)
        for border in ("left", "right"):
            res_col = tool.execute_safe(ctx, range=["Sheet1.A1:A3"], border=border, scope="global")
            assert res_col["status"] == "error"
            assert res_col["code"] == "INVALID_PARAM"

        ctx.doc.NamedRanges.addNewFromTitles.assert_not_called()
