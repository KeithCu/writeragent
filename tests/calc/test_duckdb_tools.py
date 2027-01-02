# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for plugin.calc.duckdb_tools (QueryFolderSqlTool)."""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from plugin.app import get_tools
from plugin.calc.address_utils import parse_range_string, split_sheet_prefix
from plugin.calc.duckdb_tools import (
    _export_model_to_cached_ods,
    _maybe_write_ods_cache,
    _read_sibling_office_file_as_grid,
    _source_is_open_workbook,
    parse_table_source_spec,
    read_table_source_grid,
    resolve_table_source_a1,
)
from plugin.calc.ods_cache import ODS_CACHE_DIRNAME, cache_entry, write_sidecar_meta, source_stat
from plugin.framework.doc_type import CALC_DOCUMENT_SERVICE
from plugin.framework.errors import CalcError, DocumentDisposedError, ToolExecutionError, UnoObjectError
from plugin.framework.tool import prepare_tool_call
import pytest
from plugin.tests.testing_utils import DisposedException


def _tool():
    return get_tools().get("sql_query_folder")


def _run(ctx, **kwargs):
    """Call sql_query_folder as dispatch does: prepare_tool_call fills schema defaults (headers) first."""
    prepared = prepare_tool_call(_tool(), ctx, "sql_query_folder", kwargs)
    assert prepared.error is None, prepared.error
    return _tool().execute_safe(ctx, **prepared.kwargs)


def _mk_ctx():
    return SimpleNamespace(ctx=object(), doc=object(), doc_type="calc", active_domain="analysis")


def _write_office_fixtures(tmp_path: Path) -> tuple[Path, Path]:
    """Small xlsx/ods on disk so the host preload path sees real sibling files.

    Content is for the fixture; unit tests mock UNO used-area / read_range.
    """
    xlsx = tmp_path / "budget.xlsx"
    ods = tmp_path / "ledger.ods"
    try:
        from openpyxl import Workbook

        wb = Workbook()
        ws = wb.active
        assert ws is not None
        ws.title = "Actuals"
        ws["C5"] = "Region"
        ws["D5"] = "Sales"
        ws["C6"] = "North"
        ws["D6"] = 100
        wb.save(xlsx)
    except ImportError:
        xlsx.write_bytes(b"PK\x03\x04xlsx")
    ods.write_bytes(b"PK\x03\x04ods")
    return xlsx, ods


def _fake_addr(start_col: int = 2, start_row: int = 4, end_col: int = 3, end_row: int = 5):
    """C5:D6 by default — data that is *not* at A1, so A1:AK2000 would pad."""
    return SimpleNamespace(StartColumn=start_col, StartRow=start_row, EndColumn=end_col, EndRow=end_row)


def _fake_sheet(name: str = "Actuals", addr=None, named_ranges=None):
    addr = addr or _fake_addr()
    cursor = SimpleNamespace(
        gotoStartOfUsedArea=lambda expand: None,
        gotoEndOfUsedArea=lambda expand: None,
        getRangeAddress=lambda: addr,
    )
    return SimpleNamespace(
        getName=lambda: name,
        createCursor=lambda: cursor,
        NamedRanges=named_ranges if named_ranges is not None else _named_container(),
    )


def _fake_sheets(names: tuple[str, ...] = ("Actuals", "Summary"), addr=None):
    sheets = {n: _fake_sheet(n, addr=addr) for n in names}

    class Sheets:
        def hasByName(self, name: str) -> bool:
            return name in sheets

        def getByName(self, name: str):
            if name not in sheets:
                raise Exception(f"no sheet {name}")
            return sheets[name]

        def getByIndex(self, idx: int):
            return sheets[names[idx]]

        def getElementNames(self) -> tuple[str, ...]:
            return names

        def getCount(self) -> int:
            return len(names)

    return Sheets()


def _named_container(items: dict | None = None):
    items = items or {}

    class Container:
        def hasByName(self, name: str) -> bool:
            return name in items

        def getByName(self, name: str):
            return items[name]

        def getElementNames(self) -> tuple[str, ...]:
            return tuple(items.keys())

    return Container()


def _fake_named_range(addr, *, sheet_idx: int = 0):
    cells = SimpleNamespace(
        getRangeAddress=lambda: SimpleNamespace(
            Sheet=sheet_idx,
            StartColumn=addr.StartColumn,
            StartRow=addr.StartRow,
            EndColumn=addr.EndColumn,
            EndRow=addr.EndRow,
        )
    )
    return SimpleNamespace(getReferredCells=lambda: cells, getDataArea=lambda: None)


def _fake_database_range(addr, *, sheet_idx: int = 0):
    data_area = SimpleNamespace(
        Sheet=sheet_idx,
        StartColumn=addr.StartColumn,
        StartRow=addr.StartRow,
        EndColumn=addr.EndColumn,
        EndRow=addr.EndRow,
    )
    return SimpleNamespace(getReferredCells=lambda: None, getDataArea=lambda: data_area)


def _fake_model(sheets=None, named_ranges=None, database_ranges=None):
    sheets = sheets or _fake_sheets()
    return SimpleNamespace(
        supportsService=lambda s: s == CALC_DOCUMENT_SERVICE,
        getSheets=lambda: sheets,
        getCurrentController=lambda: None,
        NamedRanges=named_ranges if named_ranges is not None else _named_container(),
        DatabaseRanges=database_ranges if database_ranges is not None else _named_container(),
    )


def _grid_for_requested_range(range_name: str) -> list[list[dict]]:
    """Size the mock grid to the *requested* A1 range so a giant fallback is visible."""
    _prefix, bare = split_sheet_prefix(range_name)
    (start_col, start_row), (end_col, end_row) = parse_range_string(bare)
    data = {
        (2, 4): "Region",
        (3, 4): "Sales",
        (2, 5): "North",
        (3, 5): 100,
    }
    grid = []
    for row in range(start_row, end_row + 1):
        grid.append([{"value": data.get((col, row))} for col in range(start_col, end_col + 1)])
    return grid


def test_query_folder_sql_files_list_rejected_by_schema():
    prep = prepare_tool_call(_tool(), _mk_ctx(), "sql_query_folder", {"sql": "SELECT 1", "files": ["a.csv"]})
    assert prep.error is not None
    assert prep.error["code"] == "VALIDATION_ERROR"
    assert "files" in prep.error["message"]


@patch("plugin.framework.queue_executor.main.call")
@patch("plugin.scripting.client.run_folder_sql")
@patch("plugin.calc.duckdb_tools.read_table_source_grid")
@patch("plugin.calc.duckdb_tools.configured_python_max_data_cells", return_value=8)
@patch("plugin.calc.duckdb_tools.resolve_listing_directory")
def test_query_folder_sql_ingress_size_fails_loud(
    mock_resolve, _mock_max, mock_read, mock_run, mock_exec
):
    """Host cell cap is fail-loud (not a soft truncate) and names the table."""
    mock_resolve.return_value = "/tmp/project"
    mock_exec.side_effect = lambda fn: fn()
    mock_read.return_value = [["h1", "h2"]] + [[1, 2] for _unused in range(20)]

    res = _run(ctx=_mk_ctx(), sql="SELECT * FROM sales", tables={"sales": {"sheet": "Sales"}})

    assert res["status"] == "error"
    msg = str(res.get("message") or res.get("error") or res)
    assert "sales" in msg.lower()
    assert "too large" in msg.lower()
    assert "maximum" in msg.lower()
    mock_run.assert_not_called()


@patch("plugin.calc.duckdb_tools.os.path.isfile", return_value=True)
@patch("plugin.framework.queue_executor.main.call")
@patch("plugin.scripting.client.run_folder_sql")
@patch("plugin.calc.duckdb_tools.resolve_listing_directory")
def test_query_folder_sql_calls_host_with_resolved_dir(mock_resolve, mock_run, mock_exec, _mock_isfile):
    mock_resolve.return_value = "/tmp/project"
    mock_run.return_value = {"status": "ok", "helper": "query_folder_sql", "total_rows": 3}
    mock_exec.side_effect = lambda fn: fn()

    ctx = _mk_ctx()
    res = _run(ctx, sql="SELECT 1", files={"a": "a.csv"})

    assert res["status"] == "ok"
    mock_resolve.assert_called()
    mock_run.assert_called_once()
    args = mock_run.call_args[0]
    assert args[1] == "/tmp/project"
    assert "SELECT 1" in args[2]


@patch("plugin.calc.duckdb_tools.os.path.isfile", return_value=True)
@patch("plugin.framework.queue_executor.main.call")
@patch("plugin.scripting.client.run_folder_sql")
@patch("plugin.calc.duckdb_tools.resolve_listing_directory")
def test_query_folder_sql_null_files_value_is_skipped(mock_resolve, mock_run, mock_exec, _mock_isfile):
    mock_resolve.return_value = "/tmp/project"
    mock_run.return_value = {"status": "ok", "helper": "query_folder_sql", "total_rows": 1}
    mock_exec.side_effect = lambda fn: fn()

    ctx = _mk_ctx()
    res = _run(ctx, sql="SELECT 1", files={"a": None, "b": "b.csv"})

    assert res["status"] == "ok"
    mock_run.assert_called_once()
    assert list(mock_run.call_args.kwargs["flat_files"].keys()) == ["b"]


@pytest.mark.parametrize("value", [True, False, [], ["b.csv"], {}, {"file": "b.csv"}])
@patch("plugin.framework.queue_executor.main.call")
@patch("plugin.scripting.client.run_folder_sql")
@patch("plugin.calc.duckdb_tools.resolve_listing_directory")
def test_query_folder_sql_non_string_files_value_is_invalid_param(mock_resolve, mock_run, mock_exec, value):
    mock_resolve.return_value = "/tmp/project"
    mock_exec.side_effect = lambda fn: fn()

    ctx = _mk_ctx()
    res = _run(ctx, sql="SELECT 1", files={"good": "good.csv", "costs": value})

    assert res["status"] == "error"
    assert res["code"] == "INVALID_PARAM"
    assert "costs" in res["message"]
    mock_run.assert_not_called()


@patch("plugin.framework.queue_executor.main.call")
@patch("plugin.scripting.client.run_folder_sql")
@patch("plugin.calc.duckdb_tools.resolve_listing_directory")
def test_query_folder_sql_number_files_value_is_a_file_name(mock_resolve, mock_run, mock_exec, tmp_path):
    mock_resolve.return_value = str(tmp_path)
    mock_exec.side_effect = lambda fn: fn()

    ctx = _mk_ctx()
    res = _run(ctx, sql="SELECT 1", files={"a": 2024})

    assert res["status"] == "error"
    assert res["code"] == "MISSING_FILE"
    assert "2024" in res["message"]
    mock_run.assert_not_called()


@patch("plugin.calc.duckdb_tools.os.path.isfile", return_value=True)
@patch("plugin.calc.duckdb_tools._read_sibling_office_file_as_grid")
@patch("plugin.framework.queue_executor.main.call")
@patch("plugin.scripting.client.run_folder_sql")
@patch("plugin.calc.duckdb_tools.resolve_listing_directory")
def test_query_folder_sql_handles_office_files_and_sheet_hint(
    mock_resolve, mock_run, mock_exec, mock_read_office, _mock_isfile
):
    """Office files are preloaded on host; #SheetName is forwarded; CSV stays flat."""
    mock_resolve.return_value = "/tmp/project"
    mock_read_office.return_value = [["Region", "Sales"], ["North", 100]]
    mock_run.return_value = {"status": "ok", "total_rows": 1}
    mock_exec.side_effect = lambda fn: fn()

    ctx = _mk_ctx()
    res = _run(ctx, sql="SELECT * FROM budget", files={"sales": "sales.csv", "budget": "budget.xlsx#Actuals"})

    assert res["status"] == "ok"
    mock_read_office.assert_called_once()
    _args, _kwargs = mock_read_office.call_args
    assert _args[1].endswith("budget.xlsx")
    assert _args[2]["kind"] == "sheet"
    assert _args[2]["sheet"] == "Actuals"
    assert _args[2]["file"] == "budget.xlsx"
    assert _args[2]["headers"] is True
    assert _args[2]["named_range"] is None
    assert _args[2]["range"] is None

    call_args = mock_run.call_args
    pre = call_args.kwargs.get("preloaded")
    assert pre is not None
    assert "budget" in pre
    assert pre["budget"]["grid"] == [["Region", "Sales"], ["North", 100]]

    flat = call_args.kwargs.get("flat_files") or {}
    assert flat == {"sales": os.path.join("/tmp/project", "sales.csv")}


@patch("plugin.calc.duckdb_tools.os.path.isfile", return_value=True)
@patch("plugin.calc.duckdb_tools._read_sibling_office_file_as_grid")
@patch("plugin.framework.queue_executor.main.call")
@patch("plugin.scripting.client.run_folder_sql")
@patch("plugin.calc.duckdb_tools.resolve_listing_directory")
def test_query_folder_sql_office_read_error_does_not_skip(
    mock_resolve, mock_run, mock_exec, mock_read_office, _mock_isfile
):
    """Open/sheet/empty failures must surface; SQL must not run without the table."""
    mock_resolve.return_value = "/tmp/project"
    mock_read_office.side_effect = ToolExecutionError(
        "Sibling spreadsheet 'budget.xlsx' sheet 'Nope': No sheet named 'Nope'. Available: Actuals",
        code="DUCKDB_SQL_ERROR",
    )
    mock_exec.side_effect = lambda fn: fn()

    res = _run(_mk_ctx(), sql="SELECT * FROM budget", files={"budget": "budget.xlsx#Nope"})

    assert res["status"] == "error"
    assert "budget.xlsx" in res["message"]
    assert "Nope" in res["message"]
    mock_run.assert_not_called()


@patch("plugin.calc.duckdb_tools.os.path.isfile", return_value=True)
@patch("plugin.framework.queue_executor.main.call")
@patch("plugin.scripting.client.run_folder_sql")
@patch("plugin.calc.duckdb_tools.resolve_listing_directory")
def test_query_folder_sql_routes_parquet_and_json_to_flat_files(
    mock_resolve, mock_run, mock_exec, _mock_isfile
):
    """Named Parquet/JSON stay on the DuckDB binder path (not LO preload)."""
    mock_resolve.return_value = "/tmp/project"
    mock_run.return_value = {"status": "ok", "total_rows": 2}
    mock_exec.side_effect = lambda fn: fn()

    res = _run(
        _mk_ctx(),
        sql="SELECT * FROM ledger",
        files={
            "ledger": "ledger.parquet",
            "events": "events.json",
            "rows": "rows.jsonl",
            "more": "more.ndjson",
        },
    )
    assert res["status"] == "ok"
    mock_run.assert_called_once()
    flat = mock_run.call_args.kwargs.get("flat_files") or {}
    assert flat["ledger"].endswith("ledger.parquet")
    assert flat["events"].endswith("events.json")
    assert flat["rows"].endswith("rows.jsonl")
    assert flat["more"].endswith("more.ndjson")
    pre = mock_run.call_args.kwargs.get("preloaded") or {}
    assert pre == {}


@patch("plugin.calc.duckdb_tools.os.path.isfile", return_value=True)
@patch("plugin.framework.queue_executor.main.call")
@patch("plugin.scripting.client.run_folder_sql")
@patch("plugin.calc.duckdb_tools.resolve_listing_directory")
def test_query_folder_sql_rejects_unsupported_flat_type(
    mock_resolve, mock_run, mock_exec, _mock_isfile
):
    mock_resolve.return_value = "/tmp/project"
    mock_exec.side_effect = lambda fn: fn()

    res = _run(_mk_ctx(), sql="SELECT * FROM notes", files={"notes": "notes.txt"})
    assert res["status"] == "error"
    assert res.get("code") == "UNSUPPORTED_FILE_TYPE"
    assert ".txt" in res.get("message", "")
    mock_run.assert_not_called()


@patch("plugin.calc.duckdb_tools.os.path.isfile", return_value=False)
@patch("plugin.framework.queue_executor.main.call")
@patch("plugin.scripting.client.run_folder_sql")
@patch("plugin.calc.duckdb_tools.resolve_listing_directory")
def test_query_folder_sql_rejects_missing_flat_file(
    mock_resolve, mock_run, mock_exec, _mock_isfile
):
    mock_resolve.return_value = "/tmp/project"
    mock_exec.side_effect = lambda fn: fn()

    res = _run(_mk_ctx(), sql="SELECT * FROM ledger", files={"ledger": "ledger.parquet"})
    assert res["status"] == "error"
    assert res.get("code") == "MISSING_FILE"
    assert "ledger.parquet" in res.get("message", "")
    mock_run.assert_not_called()


@patch("plugin.calc.duckdb_tools.close_document_research_document")
@patch("plugin.calc.inspector.CellInspector.read_range")
@patch("plugin.calc.duckdb_tools.open_document_for_read")
def test_read_sibling_used_range_skips_giant_padding(mock_open, mock_read, _mock_close, tmp_path):
    """Used-area C5:D6 must not ship A1:AK2000 / A1:AZ5000 empty padding."""
    xlsx, _ods = _write_office_fixtures(tmp_path)
    mock_open.return_value = (_fake_model(), "calc", None, True)
    mock_read.side_effect = _grid_for_requested_range

    grid = _read_sibling_office_file_as_grid(object(), str(xlsx), parse_table_source_spec({"file": f"{xlsx.name}#Actuals"}))

    requested = mock_read.call_args[0][0]
    assert "AK2000" not in requested
    assert "AZ5000" not in requested
    _prefix, bare = split_sheet_prefix(requested)
    assert _prefix == "Actuals"
    assert bare == "C5:D6"
    assert len(grid) == 2
    assert all(len(row) == 2 for row in grid)
    assert grid[0] == ["Region", "Sales"]
    assert grid[1] == ["North", 100]


@patch("plugin.calc.duckdb_tools.close_document_research_document")
@patch("plugin.calc.inspector.CellInspector.read_range")
@patch("plugin.calc.duckdb_tools.open_document_for_read")
def test_read_sibling_ods_used_range(mock_open, mock_read, _mock_close, tmp_path):
    _xlsx, ods = _write_office_fixtures(tmp_path)
    mock_open.return_value = (_fake_model(), "calc", None, True)
    mock_read.side_effect = _grid_for_requested_range

    grid = _read_sibling_office_file_as_grid(object(), str(ods), parse_table_source_spec({"file": ods.name}))

    requested = mock_read.call_args[0][0]
    assert "AK2000" not in requested
    assert len(grid) == 2
    assert len(grid[0]) == 2


@patch("plugin.calc.duckdb_tools.close_document_research_document")
@patch("plugin.calc.inspector.CellInspector.read_range")
@patch("plugin.calc.duckdb_tools.open_document_for_read")
def test_read_sibling_missing_sheet_hint_errors(mock_open, mock_read, _mock_close, tmp_path):
    xlsx, _ods = _write_office_fixtures(tmp_path)
    mock_open.return_value = (_fake_model(), "calc", None, True)

    try:
        _read_sibling_office_file_as_grid(object(), str(xlsx), parse_table_source_spec({"file": f"{xlsx.name}#Nope"}))
    except UnoObjectError as exc:
        assert "budget.xlsx" in str(exc)
        assert "Nope" in str(exc)
        assert "Actuals" in str(exc)
        assert "sheet_list" in exc.details["hint"]
    else:
        raise AssertionError("expected UnoObjectError for missing sheet hint")
    mock_read.assert_not_called()


def test_resolve_table_source_a1_missing_sheet_is_uno_object_error():
    with pytest.raises(UnoObjectError) as exc_info:
        resolve_table_source_a1(_fake_model(), parse_table_source_spec({"sheet": "Nope"}))
    assert exc_info.value.code == "UNO_OBJECT_ERROR"
    assert "Actuals, Summary" in str(exc_info.value)


@patch("plugin.calc.duckdb_tools.close_document_research_document")
@patch(
    "plugin.calc.duckdb_tools.read_model_table_grid",
    side_effect=CalcError("Data range has 500000 cells; maximum is 250000."),
)
@patch("plugin.calc.duckdb_tools.open_document_for_read")
def test_read_sibling_over_cap_calc_error_keeps_duckdb_sql_error(mock_open, _mock_read, _mock_close, tmp_path):
    xlsx, _ods = _write_office_fixtures(tmp_path)
    mock_open.return_value = (_fake_model(), "calc", None, True)

    with pytest.raises(ToolExecutionError) as exc_info:
        _read_sibling_office_file_as_grid(object(), str(xlsx), parse_table_source_spec({"file": f"{xlsx.name}#Actuals"}))
    assert exc_info.value.code == "DUCKDB_SQL_ERROR"
    assert "budget.xlsx" in str(exc_info.value)
    assert "500000" in str(exc_info.value)


@patch("plugin.calc.duckdb_tools.close_document_research_document")
@patch("plugin.calc.duckdb_tools.open_document_for_read")
def test_read_sibling_open_failure_errors(mock_open, _mock_close, tmp_path):
    xlsx, _ods = _write_office_fixtures(tmp_path)
    mock_open.return_value = (None, None, "Failed to open /tmp/budget.xlsx", False)

    try:
        _read_sibling_office_file_as_grid(object(), str(xlsx), parse_table_source_spec({"file": xlsx.name}))
    except ToolExecutionError as exc:
        assert "budget.xlsx" in str(exc)
        assert "Failed to open" in str(exc)
    else:
        raise AssertionError("expected ToolExecutionError when LibreOffice open fails")


@patch("plugin.calc.duckdb_tools.close_document_research_document")
@patch("plugin.calc.inspector.CellInspector.read_range")
@patch("plugin.calc.duckdb_tools.open_document_for_read")
def test_read_sibling_empty_used_range_errors(mock_open, mock_read, _mock_close, tmp_path):
    xlsx, _ods = _write_office_fixtures(tmp_path)
    empty_addr = _fake_addr(0, 0, 0, 0)
    mock_open.return_value = (_fake_model(sheets=_fake_sheets(addr=empty_addr)), "calc", None, True)
    mock_read.return_value = [[{"value": None}]]

    try:
        _read_sibling_office_file_as_grid(object(), str(xlsx), parse_table_source_spec({"file": f"{xlsx.name}#Actuals"}))
    except ToolExecutionError as exc:
        msg = str(exc)
        assert "budget.xlsx" in msg
        assert "Actuals" in msg
        assert "empty" in msg.lower()
    else:
        raise AssertionError("expected ToolExecutionError for empty used range")


@patch("plugin.calc.inspector.CellInspector.read_range")
@patch("plugin.calc.duckdb_tools.open_document_for_read")
@patch("plugin.calc.duckdb_tools.close_document_research_document")
@patch("plugin.framework.queue_executor.main.call")
@patch("plugin.scripting.client.run_folder_sql")
@patch("plugin.calc.duckdb_tools.resolve_listing_directory")
def test_preload_path_ships_used_range_grid(
    mock_resolve, mock_run, mock_exec, _mock_close, mock_open, mock_read, tmp_path
):
    """End-to-end host preload: fixture files + used-range, no giant padding."""
    xlsx, ods = _write_office_fixtures(tmp_path)
    (tmp_path / "sales.csv").write_text("region,amount\nNorth,1\n")
    mock_resolve.return_value = str(tmp_path)
    mock_open.return_value = (_fake_model(), "calc", None, True)
    mock_read.side_effect = _grid_for_requested_range
    mock_run.return_value = {"status": "ok", "total_rows": 1}
    mock_exec.side_effect = lambda fn: fn()

    res = _run(
        _mk_ctx(),
        sql="SELECT * FROM budget",
        files={"sales": "sales.csv", "budget": "budget.xlsx#Actuals", "ledger": "ledger.ods"},
    )
    assert res["status"] == "ok"

    pre = mock_run.call_args.kwargs.get("preloaded") or {}
    assert "budget" in pre
    assert "ledger" in pre
    budget_grid = pre["budget"]["grid"]
    assert len(budget_grid) == 2
    assert len(budget_grid[0]) == 2
    assert budget_grid[0] == ["Region", "Sales"]
    for requested in (c[0][0] for c in mock_read.call_args_list):
        assert "AK2000" not in requested
        assert "AZ5000" not in requested


@patch("plugin.calc.inspector.CellInspector.read_range")
@patch("plugin.calc.duckdb_tools.open_document_for_read")
@patch("plugin.calc.duckdb_tools.close_document_research_document")
@patch("plugin.framework.queue_executor.main.call")
@patch("plugin.scripting.client.run_folder_sql")
@patch("plugin.calc.duckdb_tools.resolve_listing_directory")
def test_preload_path_bad_sheet_hint_errors(
    mock_resolve, mock_run, mock_exec, _mock_close, mock_open, mock_read, tmp_path
):
    xlsx, _ods = _write_office_fixtures(tmp_path)
    mock_resolve.return_value = str(tmp_path)
    mock_open.return_value = (_fake_model(), "calc", None, True)
    mock_exec.side_effect = lambda fn: fn()

    res = _run(_mk_ctx(), sql="SELECT * FROM budget", files={"budget": f"{xlsx.name}#MissingSheet"})

    assert res["status"] == "error"
    assert "budget.xlsx" in res["message"]
    assert "MissingSheet" in res["message"]
    mock_run.assert_not_called()
    mock_read.assert_not_called()


def test_parse_table_source_spec_identities():
    sheet = parse_table_source_spec({"sheet": "Sales_Analytics", "headers": False})
    assert sheet["kind"] == "sheet"
    assert sheet["sheet"] == "Sales_Analytics"
    assert sheet["range"] is None
    assert sheet["headers"] is False

    named = parse_table_source_spec({"named_range": "SalesData"})
    assert named["kind"] == "named_range"
    assert named["named_range"] == "SalesData"

    frozen = parse_table_source_spec({"range": "Sales.A1:F500"})
    assert frozen["kind"] == "range"
    assert frozen["range"] == "Sales.A1:F500"

    legacy = parse_table_source_spec("Costs.A1:D200")
    assert legacy["kind"] == "range"
    assert legacy["range"] == "Costs.A1:D200"

    sibling = parse_table_source_spec({"file": "budget.xlsx#Sales"})
    assert sibling["kind"] == "sheet"
    assert sibling["sheet"] == "Sales"
    assert sibling["file"] == "budget.xlsx"


def test_parse_table_source_spec_rejects_mixed_or_empty():
    try:
        parse_table_source_spec({"sheet": "Sales", "range": "A1:B2"})
    except ToolExecutionError as exc:
        assert "exactly one" in str(exc)
        assert "got sheet, range" in str(exc)
    else:
        raise AssertionError("mixed sheet+range must fail")

    try:
        parse_table_source_spec({})
    except ToolExecutionError as exc:
        assert "sheet" in str(exc)
        assert "named_range" in str(exc)
    else:
        raise AssertionError("empty spec must fail")


def test_sheet_identity_rereads_used_range_not_cached_a1():
    """Same {sheet} spec must pick up a grown used-range — catalog is not expanded A1."""
    addr = _fake_addr(2, 4, 3, 5)
    model = _fake_model(sheets=_fake_sheets(names=("Actuals",), addr=addr))
    parsed = parse_table_source_spec({"sheet": "Actuals"})

    first = resolve_table_source_a1(model, parsed)
    assert first.endswith("C5:D6")
    assert parsed["range"] is None
    assert parsed["sheet"] == "Actuals"

    addr.EndRow = 7
    second = resolve_table_source_a1(model, parsed)
    assert second.endswith("C5:D8")
    assert parsed["range"] is None


def test_named_range_identity_follows_referred_bounds():
    addr = _fake_addr(2, 4, 3, 5)
    nr = _fake_named_range(addr)
    model = _fake_model(
        sheets=_fake_sheets(names=("Actuals",), addr=addr),
        named_ranges=_named_container({"SalesData": nr}),
    )
    parsed = parse_table_source_spec({"named_range": "SalesData"})

    first = resolve_table_source_a1(model, parsed)
    assert first.endswith("C5:D6")
    addr.EndRow = 8
    second = resolve_table_source_a1(model, parsed)
    assert second.endswith("C5:D9")
    assert parsed["named_range"] == "SalesData"
    assert parsed["range"] is None


def test_database_range_identity_uses_data_area():
    addr = _fake_addr(0, 0, 1, 3)
    dbr = _fake_database_range(addr)
    model = _fake_model(
        sheets=_fake_sheets(names=("Actuals",), addr=addr),
        database_ranges=_named_container({"CostDB": dbr}),
    )
    parsed = parse_table_source_spec({"named_range": "CostDB"})
    qualified = resolve_table_source_a1(model, parsed)
    assert qualified.endswith("A1:B4")


def test_named_range_identity_missing_errors():
    model = _fake_model()
    parsed = parse_table_source_spec({"named_range": "Nope"})
    try:
        resolve_table_source_a1(model, parsed)
    except ToolExecutionError as exc:
        assert "Nope" in str(exc)
    else:
        raise AssertionError("missing named range must fail loud")


def test_named_range_identity_local_shadows_global():
    local_addr = _fake_addr(2, 4, 3, 5)  # C5:D6
    global_addr = _fake_addr(0, 0, 1, 1)  # A1:B2
    local_nr = _fake_named_range(local_addr, sheet_idx=0)
    global_nr = _fake_named_range(global_addr, sheet_idx=0)

    sheet0 = _fake_sheet("Actuals", addr=local_addr, named_ranges=_named_container({"SalesData": local_nr}))
    sheets_obj = SimpleNamespace(
        hasByName=lambda name: name == "Actuals",
        getByName=lambda name: sheet0,
        getByIndex=lambda idx: sheet0,
        getElementNames=lambda: ("Actuals",),
        getCount=lambda: 1,
    )
    model = _fake_model(
        sheets=sheets_obj,
        named_ranges=_named_container({"SalesData": global_nr}),
    )
    parsed = parse_table_source_spec({"named_range": "SalesData"})
    resolved = resolve_table_source_a1(model, parsed)
    assert resolved.endswith("C5:D6")


def test_named_range_identity_non_active_visible_sheet_resolves():
    other_addr = _fake_addr(2, 4, 3, 5)
    other_nr = _fake_named_range(other_addr, sheet_idx=1)
    sheet0 = _fake_sheet("Actuals")
    sheet1 = _fake_sheet("Summary", addr=other_addr, named_ranges=_named_container({"SalesData": other_nr}))

    sheets_dict = {"Actuals": sheet0, "Summary": sheet1}
    sheets_names = ("Actuals", "Summary")
    sheets_obj = SimpleNamespace(
        hasByName=lambda name: name in sheets_dict,
        getByName=lambda name: sheets_dict[name],
        getByIndex=lambda idx: sheets_dict[sheets_names[idx]],
        getElementNames=lambda: sheets_names,
        getCount=lambda: len(sheets_names),
    )
    model = _fake_model(sheets=sheets_obj)
    parsed = parse_table_source_spec({"named_range": "SalesData"})
    resolved = resolve_table_source_a1(model, parsed)
    assert resolved == "Summary.C5:D6"


def test_named_range_identity_qualified_missing_does_not_fall_back_to_global():
    global_addr = _fake_addr(0, 0, 1, 1)
    global_nr = _fake_named_range(global_addr, sheet_idx=0)
    sheet0 = _fake_sheet("Actuals")
    sheets_obj = SimpleNamespace(
        hasByName=lambda name: name == "Actuals",
        getByName=lambda name: sheet0,
        getByIndex=lambda idx: sheet0,
        getElementNames=lambda: ("Actuals",),
        getCount=lambda: 1,
    )
    model = _fake_model(
        sheets=sheets_obj,
        named_ranges=_named_container({"SalesData": global_nr}),
    )
    parsed = parse_table_source_spec({"named_range": "Actuals.SalesData"})
    with pytest.raises(ToolExecutionError) as exc_info:
        resolve_table_source_a1(model, parsed)
    assert "No named range or database range named 'Actuals.SalesData'" in str(exc_info.value)


def test_named_range_identity_apostrophe_and_dotted_sheet_prefix():
    bobs_addr = _fake_addr(1, 0, 2, 3)
    dotted_addr = _fake_addr(0, 1, 1, 2)
    global_addr = _fake_addr(0, 0, 0, 0)
    bobs_nr = _fake_named_range(bobs_addr, sheet_idx=1)
    dotted_nr = _fake_named_range(dotted_addr, sheet_idx=2)
    global_nr = _fake_named_range(global_addr, sheet_idx=0)
    sheets_dict = {
        "Sheet1": _fake_sheet("Sheet1"),
        "Bob's list": _fake_sheet("Bob's list", addr=bobs_addr, named_ranges=_named_container({"MyName": bobs_nr})),
        "v1.2": _fake_sheet("v1.2", addr=dotted_addr, named_ranges=_named_container({"MyName": dotted_nr})),
    }
    sheet_names = tuple(sheets_dict)
    sheets_obj = SimpleNamespace(
        hasByName=lambda name: name in sheets_dict,
        getByName=lambda name: sheets_dict[name],
        getByIndex=lambda idx: sheets_dict[sheet_names[idx]],
        getElementNames=lambda: sheet_names,
        getCount=lambda: len(sheet_names),
    )
    db_addr = SimpleNamespace(Sheet=0, StartColumn=0, StartRow=0, EndColumn=1, EndRow=1)
    db_range = SimpleNamespace(getDataArea=lambda: db_addr, getReferredCells=lambda: None)
    model = _fake_model(
        sheets=sheets_obj,
        named_ranges=_named_container({"MyName": global_nr}),
        database_ranges=_named_container({"MyDB": db_range}),
    )
    assert resolve_table_source_a1(model, parse_table_source_spec({"named_range": "Bob's list.MyName"})) == "'Bob''s list'.B1:C4"
    assert resolve_table_source_a1(model, parse_table_source_spec({"named_range": "v1.2.MyName"})) == "'v1.2'.A2:B3"
    assert resolve_table_source_a1(model, parse_table_source_spec({"named_range": "MyName"})) == "Sheet1.A1"
    assert resolve_table_source_a1(model, parse_table_source_spec({"named_range": "MyDB"})) == "Sheet1.A1:B2"


def test_frozen_range_identity_is_not_used_range():
    addr = _fake_addr(2, 4, 3, 5)
    model = _fake_model(sheets=_fake_sheets(names=("Actuals",), addr=addr))
    parsed = parse_table_source_spec({"range": "Actuals.A1:B2"})
    assert resolve_table_source_a1(model, parsed) == "Actuals.A1:B2"


@patch("plugin.calc.inspector.CellInspector.read_range")
@patch("plugin.framework.queue_executor.main.call")
@patch("plugin.scripting.client.run_folder_sql")
@patch("plugin.calc.duckdb_tools.resolve_listing_directory")
def test_execute_sheet_identity_preloads_used_range(mock_resolve, mock_run, mock_exec, mock_read):
    mock_resolve.return_value = "/tmp/project"
    mock_run.return_value = {"status": "ok", "total_rows": 1}
    mock_exec.side_effect = lambda fn: fn()
    mock_read.side_effect = _grid_for_requested_range

    ctx = _mk_ctx()
    ctx.doc = _fake_model()
    res = _run(
        ctx,
        sql="SELECT * FROM sales",
        tables={"sales": {"sheet": "Actuals"}},
    )
    assert res["status"] == "ok"
    requested = mock_read.call_args[0][0]
    assert "C5:D6" in requested
    assert "AK2000" not in requested
    pre = mock_run.call_args.kwargs.get("preloaded") or {}
    assert "sales" in pre
    assert pre["sales"]["grid"][0] == ["Region", "Sales"]


@patch("plugin.calc.inspector.CellInspector.read_range")
@patch("plugin.framework.queue_executor.main.call")
@patch("plugin.scripting.client.run_folder_sql")
@patch("plugin.calc.duckdb_tools.resolve_listing_directory")
def test_execute_table_headers_false_string_coerced(mock_resolve, mock_run, mock_exec, mock_read):
    mock_resolve.return_value = "/tmp/project"
    mock_run.return_value = {"status": "ok", "total_rows": 1}
    mock_exec.side_effect = lambda fn: fn()
    mock_read.side_effect = _grid_for_requested_range

    ctx = _mk_ctx()
    ctx.doc = _fake_model()
    res = _run(
        ctx,
        sql="SELECT * FROM t",
        tables={"t": {"sheet": "Actuals", "headers": "false"}},
    )
    assert res["status"] == "ok"
    pre = mock_run.call_args.kwargs.get("preloaded") or {}
    assert pre["t"]["headers"] is False


@patch("plugin.calc.inspector.CellInspector.read_range")
@patch("plugin.framework.queue_executor.main.call")
@patch("plugin.scripting.client.run_folder_sql")
@patch("plugin.calc.duckdb_tools.resolve_listing_directory")
def test_execute_named_range_identity(mock_resolve, mock_run, mock_exec, mock_read):
    mock_resolve.return_value = "/tmp/project"
    mock_run.return_value = {"status": "ok"}
    mock_exec.side_effect = lambda fn: fn()
    mock_read.side_effect = _grid_for_requested_range
    addr = _fake_addr()
    ctx = _mk_ctx()
    ctx.doc = _fake_model(named_ranges=_named_container({"SalesData": _fake_named_range(addr)}))

    res = _run(
        ctx,
        sql="SELECT * FROM sales",
        tables={"sales": {"named_range": "SalesData"}},
    )
    assert res["status"] == "ok"
    requested = mock_read.call_args[0][0]
    assert "C5:D6" in requested
    pre = mock_run.call_args.kwargs.get("preloaded") or {}
    assert "sales" in pre


@patch("plugin.calc.inspector.CellInspector.read_range")
@patch("plugin.framework.queue_executor.main.call")
@patch("plugin.scripting.client.run_folder_sql")
@patch("plugin.calc.duckdb_tools.resolve_listing_directory")
def test_execute_frozen_range_stays_absolute(mock_resolve, mock_run, mock_exec, mock_read):
    mock_resolve.return_value = "/tmp/project"
    mock_run.return_value = {"status": "ok"}
    mock_exec.side_effect = lambda fn: fn()
    mock_read.side_effect = _grid_for_requested_range
    ctx = _mk_ctx()
    ctx.doc = _fake_model()

    res = _run(
        ctx,
        sql="SELECT * FROM sales",
        tables={"sales": {"range": "Actuals.A1:B2"}},
    )
    assert res["status"] == "ok"
    requested = mock_read.call_args[0][0]
    _prefix, bare = split_sheet_prefix(requested)
    assert _prefix == "Actuals"
    assert bare == "A1:B2"


@patch("plugin.framework.queue_executor.main.call")
@patch("plugin.scripting.client.run_folder_sql")
@patch("plugin.calc.duckdb_tools.resolve_listing_directory")
def test_execute_missing_named_range_does_not_run_sql(mock_resolve, mock_run, mock_exec):
    mock_resolve.return_value = "/tmp/project"
    mock_exec.side_effect = lambda fn: fn()
    ctx = _mk_ctx()
    ctx.doc = _fake_model()

    res = _run(
        ctx,
        sql="SELECT * FROM sales",
        tables={"sales": {"named_range": "MissingName"}},
    )
    assert res["status"] == "error"
    assert "MissingName" in res["message"]
    mock_run.assert_not_called()


@patch("plugin.calc.duckdb_tools.os.path.isfile", return_value=True)
@patch("plugin.calc.duckdb_tools._read_sibling_office_file_as_grid")
@patch("plugin.framework.queue_executor.main.call")
@patch("plugin.scripting.client.run_folder_sql")
@patch("plugin.calc.duckdb_tools.resolve_listing_directory")
def test_execute_tables_file_sheet_identity(
    mock_resolve, mock_run, mock_exec, mock_read_office, _mock_isfile
):
    """tables={name: {file, sheet}} uses the sibling used-range path; catalog name is the key."""
    mock_resolve.return_value = "/tmp/project"
    mock_read_office.return_value = [["Region", "Sales"], ["North", 100]]
    mock_run.return_value = {"status": "ok"}
    mock_exec.side_effect = lambda fn: fn()

    res = _run(
        _mk_ctx(),
        sql="SELECT * FROM sales",
        tables={"sales": {"file": "budget.xlsx", "sheet": "Actuals"}},
    )
    assert res["status"] == "ok"
    _args, _kwargs = mock_read_office.call_args
    assert _args[1].endswith("budget.xlsx")
    assert _args[2]["kind"] == "sheet"
    assert _args[2]["sheet"] == "Actuals"
    assert _args[2]["file"] == "budget.xlsx"
    assert _args[2]["headers"] is True
    assert _args[2]["named_range"] is None
    assert _args[2]["range"] is None
    pre = mock_run.call_args.kwargs.get("preloaded") or {}
    assert "sales" in pre
    assert pre["sales"]["grid"][0] == ["Region", "Sales"]


def _fake_export_writes_ods(model, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(b"PK\x03\x04cached-ods")


@patch("plugin.calc.duckdb_tools._source_is_open_workbook", return_value=False)
@patch("plugin.calc.duckdb_tools._export_model_to_cached_ods", side_effect=_fake_export_writes_ods)
@patch("plugin.calc.duckdb_tools.close_document_research_document")
@patch("plugin.calc.inspector.CellInspector.read_range")
@patch("plugin.calc.duckdb_tools.open_document_for_read")
def test_xlsx_cache_miss_then_hit_mtime_invalidates(
    mock_open, mock_read, _mock_close, _mock_export, _mock_open_wb, tmp_path
):
    """First XLSX open writes cache; second opens the ODS; mtime change misses."""
    xlsx, _ods = _write_office_fixtures(tmp_path)
    opened: list[str] = []

    def _open(_ctx, path):
        opened.append(os.path.normpath(str(path)))
        return (_fake_model(), "calc", None, True)

    mock_open.side_effect = _open
    mock_read.side_effect = _grid_for_requested_range

    grid1 = _read_sibling_office_file_as_grid(object(), str(xlsx), parse_table_source_spec({"file": f"{xlsx.name}#Actuals"}))
    assert grid1[0] == ["Region", "Sales"]
    assert opened[0] == os.path.normpath(str(xlsx))
    entry = cache_entry(str(xlsx))
    assert entry is not None
    cached_ods, meta_path = entry.ods, entry.meta
    assert cached_ods.is_file()
    assert meta_path.is_file()

    grid2 = _read_sibling_office_file_as_grid(object(), str(xlsx), parse_table_source_spec({"file": f"{xlsx.name}#Actuals"}))
    assert grid2[0] == ["Region", "Sales"]
    assert opened[1] == os.path.normpath(str(cached_ods))

    st = os.stat(xlsx)
    os.utime(xlsx, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
    grid3 = _read_sibling_office_file_as_grid(object(), str(xlsx), parse_table_source_spec({"file": f"{xlsx.name}#Actuals"}))
    assert grid3[0] == ["Region", "Sales"]
    assert opened[2] == os.path.normpath(str(xlsx))


@patch("plugin.calc.duckdb_tools._source_is_open_workbook", return_value=False)
@patch("plugin.calc.duckdb_tools._export_model_to_cached_ods", side_effect=_fake_export_writes_ods)
@patch("plugin.calc.duckdb_tools.close_document_research_document")
@patch("plugin.calc.inspector.CellInspector.read_range")
@patch("plugin.calc.duckdb_tools.open_document_for_read")
def test_ods_source_skips_cache(mock_open, mock_read, _mock_close, mock_export, _mock_open_wb, tmp_path):
    _xlsx, ods = _write_office_fixtures(tmp_path)
    mock_open.return_value = (_fake_model(), "calc", None, True)
    mock_read.side_effect = _grid_for_requested_range

    _read_sibling_office_file_as_grid(object(), str(ods), parse_table_source_spec({"file": ods.name}))

    mock_open.assert_called_once()
    assert os.path.normpath(mock_open.call_args[0][1]) == os.path.normpath(str(ods))
    mock_export.assert_not_called()
    assert not (tmp_path / ODS_CACHE_DIRNAME).exists()


@patch("plugin.calc.duckdb_tools.get_config", return_value=False)
@patch("plugin.calc.duckdb_tools._source_is_open_workbook", return_value=False)
@patch("plugin.calc.duckdb_tools._export_model_to_cached_ods")
@patch("plugin.calc.duckdb_tools.close_document_research_document")
@patch("plugin.calc.inspector.CellInspector.read_range")
@patch("plugin.calc.duckdb_tools.open_document_for_read")
def test_xlsx_skips_cache_when_disabled(
    mock_open, mock_read, _mock_close, mock_export, _mock_open_wb, _enabled, tmp_path
):
    xlsx, _ods = _write_office_fixtures(tmp_path)
    mock_open.return_value = (_fake_model(), "calc", None, True)
    mock_read.side_effect = _grid_for_requested_range

    _read_sibling_office_file_as_grid(object(), str(xlsx), parse_table_source_spec({"file": f"{xlsx.name}#Actuals"}))

    assert os.path.normpath(mock_open.call_args[0][1]) == os.path.normpath(str(xlsx))
    mock_export.assert_not_called()
    assert not (tmp_path / ODS_CACHE_DIRNAME).exists()


@patch("plugin.calc.duckdb_tools._source_is_open_workbook", return_value=True)
@patch("plugin.calc.duckdb_tools._export_model_to_cached_ods")
@patch("plugin.calc.duckdb_tools.close_document_research_document")
@patch("plugin.calc.inspector.CellInspector.read_range")
@patch("plugin.calc.duckdb_tools.open_document_for_read")
def test_live_workbook_skips_cache(mock_open, mock_read, _mock_close, mock_export, _mock_open_wb, tmp_path):
    """Already-open workbook: skip cache hit and do not storeToURL (opened_flag=False)."""
    xlsx, _ods = _write_office_fixtures(tmp_path)
    mock_open.return_value = (_fake_model(), "calc", None, False)
    mock_read.side_effect = _grid_for_requested_range

    _read_sibling_office_file_as_grid(object(), str(xlsx), parse_table_source_spec({"file": f"{xlsx.name}#Actuals"}))

    assert os.path.normpath(mock_open.call_args[0][1]) == os.path.normpath(str(xlsx))
    mock_export.assert_not_called()
    _mock_close.assert_called_once_with(mock_open.return_value[0], opened_for_document_research=False)


@patch("plugin.calc.duckdb_tools._source_is_open_workbook", return_value=False)
@patch("plugin.calc.duckdb_tools.close_document_research_document")
@patch("plugin.calc.inspector.CellInspector.read_range")
@patch("plugin.calc.duckdb_tools.open_document_for_read")
@patch("plugin.framework.queue_executor.main.call")
@patch("plugin.scripting.client.run_folder_sql")
@patch("plugin.calc.duckdb_tools.resolve_listing_directory")
def test_sql_path_uses_cache_on_second_query(
    mock_resolve, mock_run, mock_exec, mock_open, mock_read, _mock_close, _mock_open_wb, tmp_path
):
    """query_folder_sql still preloads the used-range grid when the open is a cache hit."""
    xlsx, _ods = _write_office_fixtures(tmp_path)
    (tmp_path / "sales.csv").write_text("region,amount\nNorth,1\n")
    mock_resolve.return_value = str(tmp_path)
    mock_run.return_value = {"status": "ok", "helper": "query_folder_sql", "total_rows": 1}
    mock_exec.side_effect = lambda fn: fn()
    mock_read.side_effect = _grid_for_requested_range

    opened: list[str] = []

    def _open(_ctx, path):
        opened.append(os.path.normpath(str(path)))
        return (_fake_model(), "calc", None, True)

    mock_open.side_effect = _open

    # Seed a valid cache entry so the SQL open is a hit.
    entry = cache_entry(str(xlsx))
    assert entry is not None
    cached_ods, meta_path = entry.ods, entry.meta
    cached_ods.parent.mkdir(parents=True, exist_ok=True)
    cached_ods.write_bytes(b"PK\x03\x04cached-ods")
    abs_path, mtime_ns, size = source_stat(str(xlsx))
    write_sidecar_meta(meta_path, abs_path, mtime_ns, size)

    res = _run(
        _mk_ctx(),
        sql="SELECT * FROM budget",
        files={"sales": "sales.csv", "budget": "budget.xlsx#Actuals"},
    )
    assert res["status"] == "ok"
    assert opened == [os.path.normpath(str(cached_ods))]
    pre = mock_run.call_args.kwargs.get("preloaded") or {}
    assert "budget" in pre
    assert pre["budget"]["grid"] == [["Region", "Sales"], ["North", 100]]
    flat = mock_run.call_args.kwargs.get("flat_files") or {}
    assert any(str(v).endswith("sales.csv") for v in flat.values())


@patch("plugin.scripting.client.run_folder_sql")
@patch("plugin.calc.duckdb_tools.read_table_source_grid", return_value=[["h"], [1]])
@patch("plugin.calc.duckdb_tools.resolve_listing_directory", return_value="/tmp/project")
@patch("plugin.framework.queue_executor.main.call")
@patch("plugin.framework.queue_executor.main.is_current", return_value=False)
def test_query_folder_sql_keeps_ipc_off_main_thread(mock_on_main, mock_exec, mock_resolve, mock_read, mock_run):
    """Sheet reads hop to the UI thread. DuckDB IPC stays on the worker."""
    del mock_on_main, mock_resolve
    inside = {"flag": False}

    def exec_main(fn, *args, timeout=None):
        del timeout
        inside["flag"] = True
        try:
            return fn(*args)
        finally:
            inside["flag"] = False

    def read(*_args, **_kwargs):
        assert inside["flag"], "sheet read must run on the main thread"
        return [["Region"], ["North"]]

    def run(*_args, **_kwargs):
        assert not inside["flag"], "DuckDB IPC must not run inside main.call"
        return {"status": "ok", "total_rows": 1}

    mock_exec.side_effect = exec_main
    mock_read.side_effect = read
    mock_run.side_effect = run

    res = _run(_mk_ctx(), sql="SELECT * FROM sales", tables={"sales": {"sheet": "Sales"}})
    assert res["status"] == "ok"
    mock_exec.assert_called_once()
    mock_run.assert_called_once()


@patch("plugin.scripting.client.run_folder_sql")
@patch("plugin.calc.duckdb_tools.read_table_source_grid")
@patch("plugin.calc.duckdb_tools.resolve_listing_directory", return_value="/tmp/project")
def test_grid_read_disposal_reports_document_disposed(mock_resolve, mock_read, mock_run):
    del mock_resolve
    mock_read.side_effect = DisposedException("document gone")
    res = _run(_mk_ctx(), sql="SELECT 1", tables={"sales": {"sheet": "Sales"}})
    assert res["status"] == "error"
    assert res["code"] == "DOCUMENT_DISPOSED"
    mock_run.assert_not_called()


@patch("plugin.scripting.client.run_folder_sql")
@patch("plugin.calc.duckdb_tools.read_table_source_grid")
@patch("plugin.calc.duckdb_tools.resolve_listing_directory", return_value="/tmp/project")
def test_grid_read_other_errors_stay_generic(mock_resolve, mock_read, mock_run):
    del mock_resolve
    mock_read.side_effect = RuntimeError("boom")
    res = _run(_mk_ctx(), sql="SELECT 1", tables={"sales": {"sheet": "Sales"}})
    assert res["status"] == "error"
    assert res.get("code") != "DOCUMENT_DISPOSED"
    assert "boom" in res.get("message", "")
    mock_run.assert_not_called()


@patch("plugin.calc.duckdb_tools.os.path.isfile", return_value=True)
@patch("plugin.calc.duckdb_tools._read_sibling_office_file_as_grid")
@patch("plugin.scripting.client.run_folder_sql")
@patch("plugin.calc.duckdb_tools.resolve_listing_directory", return_value="/tmp/project")
def test_sibling_grid_disposal_reports_document_disposed(mock_resolve, mock_run, mock_read_office, _mock_isfile):
    del mock_resolve
    mock_read_office.side_effect = DisposedException("sibling gone")
    res = _run(_mk_ctx(), sql="SELECT 1", files={"budget": "budget.xlsx"})
    assert res["code"] == "DOCUMENT_DISPOSED"
    mock_run.assert_not_called()


@patch("plugin.calc.duckdb_tools.close_document_research_document")
@patch("plugin.calc.inspector.CellInspector.read_range")
@patch("plugin.calc.duckdb_tools.open_document_for_read")
def test_sibling_reader_reraises_disposed(mock_open, mock_read, _mock_close, tmp_path):
    xlsx, _ods = _write_office_fixtures(tmp_path)
    mock_open.return_value = (_fake_model(), "calc", None, True)
    mock_read.side_effect = DisposedException("gone")
    try:
        _read_sibling_office_file_as_grid(object(), str(xlsx), parse_table_source_spec({"file": f"{xlsx.name}#Actuals"}))
    except DisposedException:
        return
    except ToolExecutionError as exc:
        raise AssertionError(f"disposal rewritten as tool error: {exc}") from exc
    raise AssertionError("expected DisposedException")


def test_named_range_disposal_is_not_a_missing_range():
    def _boom():
        raise DisposedException("gone")

    bad = SimpleNamespace(getReferredCells=_boom, getDataArea=_boom)
    ctx = _mk_ctx()
    ctx.doc = _fake_model(named_ranges=_named_container({"SalesData": bad}))
    with patch("plugin.calc.duckdb_tools.resolve_listing_directory", return_value="/tmp/project"), patch("plugin.scripting.client.run_folder_sql") as mock_run:
        res = _run(ctx, sql="SELECT 1", tables={"sales": {"named_range": "SalesData"}})
    assert res["code"] == "DOCUMENT_DISPOSED"
    mock_run.assert_not_called()


def test_controller_disposal_is_not_a_missing_name():
    ctx = _mk_ctx()
    model = _fake_model()

    def _controller():
        raise DisposedException("gone")

    model.getCurrentController = _controller
    ctx.doc = model
    with patch("plugin.calc.duckdb_tools.resolve_listing_directory", return_value="/tmp/project"), patch("plugin.scripting.client.run_folder_sql") as mock_run:
        res = _run(ctx, sql="SELECT 1", tables={"sales": {"named_range": "SalesData"}})
    assert res["code"] == "DOCUMENT_DISPOSED"
    assert "SalesData" not in res.get("message", "")
    mock_run.assert_not_called()


@patch("plugin.calc.duckdb_tools.resolve_document_by_url")
def test_open_workbook_probe_reraises_disposal(mock_resolve):
    mock_resolve.side_effect = DisposedException("gone")
    try:
        _source_is_open_workbook(object(), "/tmp/budget.xlsx")
    except (DocumentDisposedError, DisposedException):
        return
    raise AssertionError("open-workbook probe swallowed disposal")


def test_apostrophe_sheet_name_round_trips_qualified_a1():
    addr = _fake_addr()
    model = _fake_model(sheets=_fake_sheets(names=("O'Brien",), addr=addr))
    parsed = parse_table_source_spec({"sheet": "O'Brien"})
    qualified = resolve_table_source_a1(model, parsed)
    assert qualified == "'O''Brien'.C5:D6"
    assert split_sheet_prefix(qualified) == ("O'Brien", "C5:D6")


@patch("plugin.calc.inspector.CellInspector.read_range")
@patch("plugin.calc.duckdb_tools.resolve_table_source_a1", return_value="Sales.A1:B2")
@patch("plugin.calc.duckdb_tools.resolve_listing_directory", return_value="/tmp/project")
def test_read_range_calc_error_reports_maximum_is(mock_resolve, mock_a1, mock_read_range):
    del mock_resolve, mock_a1
    mock_read_range.side_effect = CalcError("Data range has 500000 cells; maximum is 250000.")
    res = _run(_mk_ctx(), sql="SELECT 1", tables={"sales": {"sheet": "Sales"}})
    assert res["status"] == "error"
    assert "maximum is" in res.get("message", "")


@patch("plugin.scripting.client.run_folder_sql")
@patch("plugin.calc.duckdb_tools.resolve_listing_directory", return_value="/tmp/project")
@patch("plugin.calc.duckdb_tools.read_table_source_grid", return_value=[["h"], [1]])
@patch("plugin.calc.duckdb_tools.os.path.isfile", return_value=True)
def test_execute_rejects_table_and_file_with_same_name(
    _mock_isfile, _mock_read, _mock_resolve, mock_run
):
    ctx = _mk_ctx()
    res = _run(
        ctx,
        sql="SELECT * FROM sales",
        tables={"sales": {"sheet": "Sales"}},
        files={"sales": "budget.xlsx#Actuals"},
    )
    assert res["status"] == "error"
    assert res["code"] == "INVALID_PARAM"
    assert "sales" in res["message"]
    mock_run.assert_not_called()


@patch("plugin.scripting.client.run_folder_sql")
@patch("plugin.calc.duckdb_tools.resolve_listing_directory", return_value="/tmp/project")
@patch(
    "plugin.calc.duckdb_tools.read_table_source_grid",
    side_effect=UnoObjectError("No sheet named 'Nope'. Available: Actuals", details={"hint": "h"}),
)
def test_execute_missing_sheet_returns_uno_object_error(_mock_read, _mock_resolve, mock_run):
    ctx = _mk_ctx()
    res = _run(
        ctx,
        sql="SELECT * FROM t",
        tables={"t": {"sheet": "Nope"}},
    )
    assert res["status"] == "error"
    assert res["code"] == "UNO_OBJECT_ERROR"
    assert res["details"]["hint"] == "h"
    mock_run.assert_not_called()


@patch("plugin.scripting.client.run_folder_sql")
@patch("plugin.calc.duckdb_tools.resolve_listing_directory", return_value="/tmp/project")
@patch("plugin.calc.duckdb_tools._read_sibling_office_file_as_grid", return_value=[["h"], [1]])
@patch("plugin.calc.duckdb_tools.os.path.isfile", return_value=True)
def test_execute_rejects_duplicate_file_table_names(
    _mock_isfile, mock_read_sibling, _mock_resolve, mock_run
):
    ctx = _mk_ctx()
    res = _run(
        ctx,
        sql="SELECT * FROM budget",
        files={"": "budget.xlsx#Actuals", "budget.xlsx": "budget.xlsx#Summary"},
    )
    assert res["status"] == "error"
    assert "budget.xlsx" in res["message"]
    assert "Duplicate" in res["message"]
    mock_read_sibling.assert_called_once()
    mock_run.assert_not_called()


def test_execute_rejects_data_range_with_tables_data():
    ctx = _mk_ctx()
    res = _run(
        ctx,
        sql="SELECT * FROM data",
        data_range="A1:B2",
        tables={"data": {"range": "Actuals.A1:B2"}},
    )
    assert res["status"] == "error"
    assert res["code"] == "INVALID_PARAM"
    assert "data" in res["message"]


def test_export_uses_unique_partial_temp(tmp_path, monkeypatch):
    import uno

    monkeypatch.setattr(uno, "systemPathToFileUrl", lambda path: str(path))
    dest = tmp_path / "cached.ods"
    decoy = tmp_path / "cached.ods.partial"
    decoy.write_bytes(b"other-writer")

    class _Model:
        def storeToURL(self, url, _props):
            Path(url).write_bytes(b"PK\x03\x04ods")

    _export_model_to_cached_ods(_Model(), dest)

    assert dest.read_bytes() == b"PK\x03\x04ods"
    assert decoy.read_bytes() == b"other-writer"
    assert [p.name for p in tmp_path.iterdir() if p.name.endswith(".partial")] == ["cached.ods.partial"]


def test_ods_cache_skips_write_when_source_changes_during_import(tmp_path: Path):
    xlsx = tmp_path / "source.xlsx"
    xlsx.write_bytes(b"PK\x03\x04xlsx-initial")
    entry = cache_entry(str(xlsx))
    assert entry is not None

    def _fake_export(_model, dest):
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"PK")
        st = xlsx.stat()
        os.utime(xlsx, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))

    with patch("plugin.calc.duckdb_tools._export_model_to_cached_ods", side_effect=_fake_export):
        _maybe_write_ods_cache(object(), str(xlsx), opened_flag=True, entry=entry)

    assert not entry.ods.exists()
    assert not entry.meta.exists()


def test_export_rejects_empty_output(tmp_path: Path, monkeypatch):
    import uno

    monkeypatch.setattr(uno, "systemPathToFileUrl", lambda path: str(path))

    class _EmptyModel:
        def storeToURL(self, url, _props):
            Path(url).touch()

    dest = tmp_path / "cached.ods"
    with pytest.raises(OSError):
        _export_model_to_cached_ods(_EmptyModel(), dest)

    assert not dest.exists()
    assert [p.name for p in tmp_path.iterdir() if p.name.endswith(".partial")] == []


def test_read_table_source_grid_sibling_without_folder_refuses_cwd(tmp_path: Path, monkeypatch):
    (tmp_path / "other.ods").write_bytes(b"ods")
    monkeypatch.chdir(tmp_path)

    def _must_not_read(*_args, **_kwargs):
        pytest.fail("_read_sibling_office_file_as_grid should not be called without a document folder")

    with patch("plugin.calc.duckdb_tools._read_sibling_office_file_as_grid", side_effect=_must_not_read):
        with pytest.raises(ToolExecutionError, match="save") as exc:
            read_table_source_grid(None, None, None, {"file": "other.ods", "kind": "sheet"})
        assert exc.value.code == "MISSING_SCOPED_DIR"


def test_query_folder_sql_empty_sql_is_invalid_param():
    from unittest.mock import MagicMock

    ctx = _mk_ctx()
    ctx.doc = MagicMock()
    res = _run(ctx, sql="   ")
    assert res["status"] == "error"
    assert res["code"] == "INVALID_PARAM"
    ctx.doc.getSheets.assert_not_called()


def test_read_table_source_grid_missing_file_and_scoped_dir_codes(tmp_path: Path):
    with pytest.raises(ToolExecutionError) as exc_missing_dir:
        read_table_source_grid(None, None, None, {"file": "gone.xlsx"})
    assert exc_missing_dir.value.code == "MISSING_SCOPED_DIR"

    with pytest.raises(ToolExecutionError) as exc_missing_file:
        read_table_source_grid(None, None, str(tmp_path), {"file": "gone.xlsx"})
    assert exc_missing_file.value.code == "MISSING_FILE"


@patch("plugin.framework.queue_executor.main.call")
@patch("plugin.scripting.client.run_folder_sql")
@patch("plugin.calc.duckdb_tools.read_table_source_grid")
@patch("plugin.calc.duckdb_tools.resolve_listing_directory", return_value="/tmp/project")
def test_query_folder_sql_table_headers_null_uses_tool_default(
    _mock_resolve, mock_read, mock_run, mock_exec
):
    mock_exec.side_effect = lambda fn: fn()
    mock_read.return_value = [["a", "b"], [1, 2]]
    mock_run.return_value = {"status": "ok", "rows": []}

    _run(_mk_ctx(), sql="SELECT * FROM t", tables={"t": {"sheet": "Actuals", "headers": None}})
    assert mock_run.call_args.kwargs["preloaded"]["t"]["headers"] is True

    _run(_mk_ctx(), sql="SELECT * FROM t", headers=False, tables={"t": {"sheet": "Actuals", "headers": None}})
    assert mock_run.call_args.kwargs["preloaded"]["t"]["headers"] is False


@patch("plugin.framework.queue_executor.main.call")
@patch("plugin.scripting.client.run_folder_sql")
@patch("plugin.calc.duckdb_tools.resolve_listing_directory", return_value="/tmp/project")
def test_query_folder_sql_table_headers_non_bool_is_invalid_param(
    _mock_resolve, mock_run, mock_exec
):
    mock_exec.side_effect = lambda fn: fn()

    res = _run(_mk_ctx(), sql="SELECT * FROM costs", tables={"costs": {"sheet": "Actuals", "headers": "maybe"}})

    assert res["status"] == "error"
    assert res["code"] == "INVALID_PARAM"
    assert "costs" in res["message"]
    mock_run.assert_not_called()


def test_duckdb_tools_has_no_toplevel_venv_import():
    from tests.harness.import_guards import assert_no_toplevel_import

    path = Path(__file__).resolve().parents[2] / "plugin" / "calc" / "duckdb_tools.py"
    assert_no_toplevel_import(path, ("plugin.scripting.venv",))
