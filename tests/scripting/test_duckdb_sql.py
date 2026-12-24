# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for plugin.scripting.venv.duckdb_sql (Phase A folder SQL path guard + execution)."""

from __future__ import annotations

import os
import textwrap
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest


def _demo():
    """Dev-only ``scripts/`` package is absent from the stripped release bundle."""
    return pytest.importorskip("scripts.generate_pretty_demo_spreadsheet")

from plugin.scripting.venv.duckdb_sql import (
    MAX_TABLE_ROWS,
    GuardedDuckDBConnection,
    SqlError,
    close_session_duckdb,
    invalidate_session_tables,
    persistable_duckdb_session_id,
    query_folder_df,
    query_folder_sql,
    run_sql,
    session_duckdb,
    _looks_like_write_or_escape,
)


def _write_csv(path: Path, content: str) -> None:
    path.write_text(textwrap.dedent(content).strip() + "\n")


def test_query_folder_sql_happy_join(tmp_path):
    sales = tmp_path / "sales.csv"
    _write_csv(
        sales,
        """
        region,amount
        North,100
        South,200
        North,150
        """,
    )
    costs = tmp_path / "costs.csv"
    _write_csv(
        costs,
        """
        region,cost
        North,30
        South,90
        """,
    )

    sql = "SELECT s.region, SUM(s.amount) - SUM(c.cost) AS profit FROM 'sales.csv' s JOIN 'costs.csv' c USING (region) GROUP BY 1 ORDER BY 1"
    res = query_folder_sql(str(tmp_path), sql, files=["sales.csv", "costs.csv"])

    assert res["status"] == "ok"
    assert res["helper"] == "query_folder_sql"
    assert "region" in res["columns"]
    assert res["total_rows"] >= 2
    # profit North=220, South=110
    rows = res["rows"]
    assert any("North" in str(r) for r in rows)


def test_query_folder_sql_rejects_escape(tmp_path):
    evil = tmp_path.parent / "evil.csv"
    _write_csv(evil, "x,y\n1,2")
    # attempt via files= — basename-only resolve; ``../`` is a path escape
    res = query_folder_sql(str(tmp_path), "SELECT * FROM 'evil.csv'", files=["../evil.csv"])
    assert res["status"] == "error"
    assert res.get("code") == "READONLY_VIOLATION"

    # attempt via sql literal with ..
    good = tmp_path / "ok.csv"
    _write_csv(good, "a,b\n9,9")
    res2 = query_folder_sql(str(tmp_path), "SELECT * FROM '../evil.csv'", files=["ok.csv"])
    assert res2["status"] == "error"
    assert "READONLY_VIOLATION" in res2.get("code", "") or "escape" in res2.get("message", "").lower()


def test_query_folder_sql_readonly_blocks_write(tmp_path):
    f = tmp_path / "t.csv"
    _write_csv(f, "id,val\n1,10")
    res = query_folder_sql(str(tmp_path), "COPY (SELECT * FROM 't.csv') TO 'out.csv'", files=["t.csv"])
    assert res["status"] == "error"
    assert "READONLY_VIOLATION" in res["code"]


def test_query_folder_sql_missing_package(monkeypatch, tmp_path):
    real = __import__
    def fake_import(name, *a, **k):
        if name == "duckdb":
            raise ImportError("no duckdb")
        return real(name, *a, **k)
    monkeypatch.setattr("builtins.__import__", fake_import)
    res = query_folder_sql(str(tmp_path), "select 1", [])
    assert res["status"] == "error"
    assert "MISSING_PACKAGE" in res["code"]
    assert "query_folder_sql" in res["message"]


def test_query_folder_df_missing_package_names_helper(monkeypatch, tmp_path):
    real = __import__
    def fake_import(name, *a, **k):
        if name == "duckdb":
            raise ImportError("no duckdb")
        return real(name, *a, **k)
    monkeypatch.setattr("builtins.__import__", fake_import)
    with pytest.raises(SqlError, match="query_folder_df") as exc_info:
        query_folder_df("select 1", files=["a.csv"], scoped_dir=str(tmp_path))
    assert "query_folder_sql" not in str(exc_info.value)
    with pytest.raises(SqlError, match="run_sql") as exc_info_run:
        run_sql("select 1")
    assert "query_folder_sql" not in str(exc_info_run.value)


def test_query_folder_sql_requires_scoped_and_files(tmp_path):
    """Folder files need a host-resolved scoped_dir; in-memory SELECT 1 does not."""
    res = query_folder_sql(None, "SELECT * FROM 'x.csv'", files=["x.csv"])
    assert res["status"] == "error"
    assert res.get("code") == "MISSING_SCOPED_DIR"

    res = query_folder_sql(None, "select 1")
    assert res["status"] == "ok", res
    assert res["total_rows"] == 1

    res = query_folder_sql(str(tmp_path), "select 1", files=[])
    assert res["status"] == "ok", res

    # An empty file list or mapping names no folder files, so no folder is needed.
    for empty in ([], {}):
        res = query_folder_sql(None, "select 1", files=empty)
        assert res["status"] == "ok", res

    res = query_folder_sql(str(tmp_path), "SELECT * FROM missing", files=["nope.csv"])
    assert res["status"] == "error"
    assert res.get("code") == "MISSING_FILE"


def test_query_folder_sql_preloaded_compact_grid(tmp_path):
    """Host used-range path ships a tight grid; worker must register it as-is (no padding)."""
    grid = [["Region", "Sales"], ["North", 100], ["South", 200]]
    res = query_folder_sql(
        str(tmp_path),
        "SELECT Region, Sales FROM budget ORDER BY 1",
        files=None,
        preloaded={"budget": {"grid": grid, "headers": True}},
    )
    assert res["status"] == "ok", res
    assert res["total_rows"] == 2
    assert len(res["columns"]) == 2
    assert not any(len(row) > 2 for row in res["rows"])


def _pretty_demo_sales_grid():
    _demo()
    from scripts.generate_pretty_demo_spreadsheet import get_sales_dataset

    return get_sales_dataset()


def _pretty_demo_marketing_grid():
    _demo()
    from scripts.generate_pretty_demo_spreadsheet import get_marketing_dataset

    return get_marketing_dataset()


def _zip_income_path() -> Path:
    return Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "zip_income.csv"


def test_pretty_demo_sheet_sql_sales_groupby_region_category():
    """Happy path: real DuckDB GROUP BY on the pretty-demo sales grid (not wallpaper)."""
    _demo()
    from scripts.generate_pretty_demo_spreadsheet import SQL_SALES_BY_REGION_CATEGORY

    res = query_folder_sql(
        None,
        SQL_SALES_BY_REGION_CATEGORY,
        preloaded={"sales": _pretty_demo_sales_grid()},
    )
    assert res["status"] == "ok", res
    assert res["helper"] == "query_folder_sql"
    cols = [str(c).lower() for c in res["columns"]]
    assert "region" in cols and "category" in cols and "revenue" in cols
    assert res["total_rows"] >= 8
    # Independent pandas check — proves DuckDB actually aggregated the grid.
    import pandas as pd

    grid = _pretty_demo_sales_grid()
    df = pd.DataFrame(grid[1:], columns=grid[0])
    expected = df.groupby(["Region", "Category"], as_index=False)["Revenue"].sum()
    got = { (r[cols.index("region")], r[cols.index("category")]): float(r[cols.index("revenue")]) for r in res["rows"] }
    for rec in expected.itertuples(index=False):
        assert abs(got[(rec.Region, rec.Category)] - float(rec.Revenue)) < 1e-6


def test_pretty_demo_sheet_sql_marketing_channel_roas():
    """Second sheet-only KPI: marketing ROAS via the same query_folder_sql helper."""
    _demo()
    from scripts.generate_pretty_demo_spreadsheet import SQL_MARKETING_CHANNEL_ROAS

    res = query_folder_sql(
        None,
        SQL_MARKETING_CHANNEL_ROAS,
        preloaded={"marketing": _pretty_demo_marketing_grid()},
    )
    assert res["status"] == "ok", res
    cols = [str(c).lower() for c in res["columns"]]
    assert "channel" in cols and "roas" in cols
    assert res["total_rows"] >= 4
    import pandas as pd

    grid = _pretty_demo_marketing_grid()
    df = pd.DataFrame(grid[1:], columns=grid[0])
    search = df[df["Channel"] == "Search Ads"]
    expected_roas = round(float(search["Revenue"].sum() / search["Ad_Spend"].sum()), 2)
    roas_idx = cols.index("roas")
    ch_idx = cols.index("channel")
    search_row = next(r for r in res["rows"] if r[ch_idx] == "Search Ads")
    assert abs(float(search_row[roas_idx]) - expected_roas) < 1e-6


def test_pretty_demo_join_sales_to_sibling_zip_income():
    """Happy path: sheet sales ⨝ sibling ACS zip_income.csv through query_folder_sql."""
    _demo()
    from scripts.generate_pretty_demo_spreadsheet import (
        SQL_SALES_ZIP_INCOME_JOIN,
        SALES_ZIPS_BY_REGION,
    )

    csv_path = _zip_income_path()
    assert csv_path.is_file()
    scoped = str(csv_path.parent)
    res = query_folder_sql(
        scoped,
        SQL_SALES_ZIP_INCOME_JOIN,
        preloaded={"sales": _pretty_demo_sales_grid()},
        flat_files={"zip_income": str(csv_path)},
    )
    assert res["status"] == "ok", res
    assert res["helper"] == "query_folder_sql"
    cols = [str(c).lower() for c in res["columns"]]
    assert "income_band" in cols and "revenue" in cols and "avg_zip_income" in cols
    assert res["total_rows"] >= 2
    # Every sales ZIP must exist in the ACS extract or the join would drop rows.
    sales_zips = {z for zips in SALES_ZIPS_BY_REGION.values() for z in zips}
    csv_zips = {
        line.split(",", 1)[0]
        for line in csv_path.read_text(encoding="utf-8").splitlines()[1:]
        if line.strip()
    }
    assert sales_zips <= csv_zips
    # Revenue across bands equals full sales revenue (inner join kept every order).
    rev_idx = cols.index("revenue")
    joined_rev = sum(float(r[rev_idx]) for r in res["rows"])
    grid = _pretty_demo_sales_grid()
    sheet_rev = sum(float(r[7]) for r in grid[1:])
    assert abs(joined_rev - sheet_rev) < 0.02
    assert "zip_income" in str(res.get("files_used", []))


def test_pretty_demo_results_code_reads_sql_from_cell_range():
    """The short RESULTS =PY() payload runs the SQL sitting in data[1], not a copy."""
    from plugin.scripting.calc_range import CalcRange
    _demo()
    from scripts.generate_pretty_demo_spreadsheet import (
        SQL_SALES_BY_REGION_CATEGORY,
        duckdb_sql_from_cell_code,
        sql_query_lines,
    )

    data = [
        CalcRange(_pretty_demo_sales_grid()),
        CalcRange([[line] for line in sql_query_lines(SQL_SALES_BY_REGION_CATEGORY)]),
    ]
    ns: dict[str, object] = {"data": data, "session_duckdb": session_duckdb}
    exec(duckdb_sql_from_cell_code("sales"), ns)  # noqa: S102 — exact demo payload
    result = ns["result"]
    assert list(result.columns) == ["Region", "Category", "revenue", "orders"]
    assert len(result) >= 8
    import pandas as pd

    grid = _pretty_demo_sales_grid()
    df = pd.DataFrame(grid[1:], columns=grid[0])
    expected = df.groupby(["Region", "Category"], as_index=False)["Revenue"].sum()
    got = {(r.Region, r.Category): float(r.revenue) for r in result.itertuples(index=False)}
    for rec in expected.itertuples(index=False):
        assert abs(got[(rec.Region, rec.Category)] - float(rec.Revenue)) < 1e-6


def _write_parquet(path: Path, rows: list[tuple[str, int]]) -> None:
    """Write a tiny region/amount Parquet via DuckDB (no pyarrow required)."""
    import duckdb

    con = duckdb.connect()
    con.execute("CREATE TABLE t (region VARCHAR, amount INTEGER)")
    con.executemany("INSERT INTO t VALUES (?, ?)", rows)
    con.execute(f"COPY t TO '{path.as_posix()}' (FORMAT PARQUET)")
    con.close()


def _write_json_array(path: Path, rows: list[dict[str, object]]) -> None:
    import json

    path.write_text(json.dumps(rows), encoding="utf-8")


def _write_ndjson(path: Path, rows: list[dict[str, object]]) -> None:
    import json

    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def test_query_folder_sql_parquet_flat_files(tmp_path):
    pq = tmp_path / "ledger.parquet"
    _write_parquet(pq, [("North", 100), ("South", 200), ("North", 50)])
    res = query_folder_sql(
        str(tmp_path),
        "SELECT region, SUM(amount) AS total FROM ledger GROUP BY 1 ORDER BY 1",
        flat_files={"ledger": str(pq)},
    )
    assert res["status"] == "ok", res
    assert res["total_rows"] == 2
    rows = {r[0]: int(r[1]) for r in res["rows"]}
    assert rows == {"North": 150, "South": 200}
    assert "ledger" in res.get("files_used", [])


def test_query_folder_sql_parquet_files_dict(tmp_path):
    _write_parquet(tmp_path / "ledger.parquet", [("East", 9)])
    res = query_folder_sql(
        str(tmp_path),
        "SELECT region, amount FROM ledger",
        files={"ledger": "ledger.parquet"},
    )
    assert res["status"] == "ok", res
    assert res["rows"] == [["East", 9]]


def test_query_folder_sql_json_array_and_ndjson(tmp_path):
    events = tmp_path / "events.json"
    _write_json_array(events, [{"region": "North", "n": 1}, {"region": "South", "n": 2}])
    lines = tmp_path / "rows.jsonl"
    _write_ndjson(lines, [{"region": "North", "n": 10}, {"region": "South", "n": 20}])
    nd = tmp_path / "more.ndjson"
    _write_ndjson(nd, [{"region": "East", "n": 3}])

    array_res = query_folder_sql(
        str(tmp_path),
        "SELECT region, n FROM events ORDER BY 1",
        flat_files={"events": str(events)},
    )
    assert array_res["status"] == "ok", array_res
    assert array_res["rows"] == [["North", 1], ["South", 2]]

    jsonl_res = query_folder_sql(
        str(tmp_path),
        "SELECT SUM(n) AS total FROM rows",
        files={"rows": "rows.jsonl"},
    )
    assert jsonl_res["status"] == "ok", jsonl_res
    assert int(jsonl_res["rows"][0][0]) == 30

    nd_res = query_folder_sql(
        str(tmp_path),
        "SELECT region FROM more",
        flat_files={"more": str(nd)},
    )
    assert nd_res["status"] == "ok", nd_res
    assert nd_res["rows"] == [["East"]]


def test_query_folder_sql_join_parquet_and_csv(tmp_path):
    _write_parquet(tmp_path / "ledger.parquet", [("North", 100), ("South", 40)])
    _write_csv(
        tmp_path / "rates.csv",
        """
        region,rate
        North,2
        South,3
        """,
    )
    res = query_folder_sql(
        str(tmp_path),
        "SELECT l.region, l.amount * r.rate AS weighted FROM ledger l JOIN rates r USING (region) ORDER BY 1",
        files={"ledger": "ledger.parquet", "rates": "rates.csv"},
    )
    assert res["status"] == "ok", res
    rows = {r[0]: int(r[1]) for r in res["rows"]}
    assert rows == {"North": 200, "South": 120}


def test_query_folder_sql_unsupported_and_missing_flat_types(tmp_path):
    (tmp_path / "notes.txt").write_text("a,b\n1,2\n", encoding="utf-8")
    unsupported = query_folder_sql(
        str(tmp_path),
        "SELECT * FROM notes",
        files={"notes": "notes.txt"},
    )
    assert unsupported["status"] == "error"
    assert unsupported.get("code") == "UNSUPPORTED_FILE_TYPE"
    assert ".txt" in unsupported.get("message", "")
    assert "parquet" in unsupported.get("message", "").lower()

    missing = query_folder_sql(
        str(tmp_path),
        "SELECT * FROM ledger",
        flat_files={"ledger": str(tmp_path / "ledger.parquet")},
    )
    assert missing["status"] == "error"
    assert missing.get("code") == "MISSING_FILE"


def test_query_folder_sql_corrupt_parquet_is_read_error(tmp_path):
    bad = tmp_path / "ledger.parquet"
    bad.write_bytes(b"not a parquet file")
    res = query_folder_sql(
        str(tmp_path),
        "SELECT * FROM ledger",
        flat_files={"ledger": str(bad)},
    )
    assert res["status"] == "error"
    assert res.get("code") == "FLAT_FILE_READ_ERROR"
    assert "ledger.parquet" in res.get("message", "")


def test_pretty_demo_join_results_code_runs_via_run_sql():
    """Live ZIP-join RESULTS payload: data[0] sheet ⨝ sibling CSV via run_sql."""
    from plugin.scripting.calc_range import CalcRange
    _demo()
    from scripts.generate_pretty_demo_spreadsheet import (
        SQL_SALES_ZIP_INCOME_JOIN,
        ZIP_INCOME_CSV_NAME,
        duckdb_join_from_cell_code,
        sql_query_lines,
    )

    csv_path = _zip_income_path()
    data = [
        CalcRange(_pretty_demo_sales_grid()),
        CalcRange([[line] for line in sql_query_lines(SQL_SALES_ZIP_INCOME_JOIN)]),
    ]
    ns: dict[str, object] = {
        "data": data,
        "query_folder_df": query_folder_df,
        "scoped_dir": str(csv_path.parent),
    }
    exec(duckdb_join_from_cell_code("sales", ZIP_INCOME_CSV_NAME), ns)  # noqa: S102
    result = ns["result"]
    cols = [str(c).lower() for c in result.columns]
    assert "income_band" in cols and "revenue" in cols
    assert len(result) >= 2
    rev_col = result.columns[cols.index("revenue")]
    joined_rev = float(result[rev_col].sum())
    grid = _pretty_demo_sales_grid()
    sheet_rev = sum(float(r[7]) for r in grid[1:])
    assert abs(joined_rev - sheet_rev) < 0.02


def test_run_sql_registers_calcrange_preloaded(tmp_path: Path):
    """=PY() data[0] is a CalcRange; bool(range) must not skip registration."""
    from plugin.scripting.calc_range import CalcRange

    income = tmp_path / "zip_income.csv"
    _write_csv(income, "code,median_household_income\nNORTH,50000\n")
    df = query_folder_df(
        "SELECT z.median_household_income AS inc FROM sales s JOIN zip_income z ON s.code = z.code",
        preloaded={"sales": CalcRange([["code"], ["NORTH"]])},
        files={"zip_income": "zip_income.csv"},
        scoped_dir=str(tmp_path),
    )
    assert len(df) == 1
    assert int(df.iloc[0]["inc"]) == 50000


def test_run_sql_returns_dataframe_for_preloaded_and_sibling_csv(tmp_path: Path):
    sales = tmp_path / "ignored.csv"
    _write_csv(sales, "zip,amount\n02116,10\n")
    income = tmp_path / "zip_income.csv"
    _write_csv(income, "zip,median_household_income\n02116,120000\n")
    df = query_folder_df(
        "SELECT s.amount, z.median_household_income FROM sales s JOIN zip_income z ON s.zip = z.zip",
        preloaded={"sales": [["zip", "amount"], ["02116", 10]]},
        files={"zip_income": "zip_income.csv"},
        scoped_dir=str(tmp_path),
    )
    assert list(df.columns) == ["amount", "median_household_income"]
    assert len(df) == 1
    assert int(df.iloc[0]["amount"]) == 10
    assert int(df.iloc[0]["median_household_income"]) == 120000


def test_run_sql_raises_when_scoped_dir_missing_for_files():
    with pytest.raises(RuntimeError, match="scoped_dir"):
        query_folder_df(
            "SELECT 1",
            files={"zip_income": "zip_income.csv"},
            scoped_dir=None,
        )


def test_run_sql_raises_on_query_error():
    with pytest.raises(RuntimeError):
        query_folder_df("SELECT * FROM definitely_missing", preloaded={"sales": [["x"], [1]]})


# --- Phase D: shared-kernel DuckDB session cache ---


def _tiny_grid(value: int) -> list[list[object]]:
    return [["x"], [value]]


def test_persistable_session_id_workbook_only():
    assert persistable_duckdb_session_id("calc:wb-1") == "calc:wb-1"
    assert persistable_duckdb_session_id("calc:wb-1:init") == "calc:wb-1"
    assert persistable_duckdb_session_id("rps:doc") == "rps:doc"
    assert persistable_duckdb_session_id("notebook:doc") == "notebook:doc"
    assert persistable_duckdb_session_id("writeragent:sql") is None
    assert persistable_duckdb_session_id("") is None
    assert persistable_duckdb_session_id(None) is None


def test_session_duckdb_reuses_connection(fresh_sandbox_sessions):
    sid = "calc:duckdb-reuse"
    first = session_duckdb(session_id=sid)
    second = session_duckdb(session_id=sid)
    assert first is second


def test_isolated_session_duckdb_is_fresh_each_call(fresh_sandbox_sessions):
    first = session_duckdb()
    second = session_duckdb()
    assert first is not second
    first.close()
    second.close()


def test_trusted_action_prefix_is_not_a_session_cache(fresh_sandbox_sessions):
    """Chat / run_folder_sql uses writeragent:sql as a routing id, not a kernel."""
    first = session_duckdb(session_id="writeragent:sql")
    second = session_duckdb(session_id="writeragent:sql")
    assert first is not second
    first.close()
    second.close()


def test_query_folder_sql_session_reuses_registered_table(fresh_sandbox_sessions):
    sid = "calc:duckdb-tables"
    first = query_folder_sql(
        None,
        "SELECT x FROM sales",
        preloaded={"sales": _tiny_grid(7)},
        session_id=sid,
    )
    assert first["status"] == "ok", first
    assert first["rows"][0][0] == 7

    # Second request sends only SQL — table stays registered on the session catalog.
    second = query_folder_sql(None, "SELECT x FROM sales", session_id=sid)
    assert second["status"] == "ok", second
    assert second["rows"][0][0] == 7


def test_query_folder_sql_isolated_does_not_reuse_tables(fresh_sandbox_sessions):
    first = query_folder_sql(None, "SELECT x FROM sales", preloaded={"sales": _tiny_grid(3)})
    assert first["status"] == "ok", first
    second = query_folder_sql(None, "SELECT x FROM sales")
    assert second["status"] == "error"
    assert "DUCKDB_ERROR" in second.get("code", "")


def test_query_folder_sql_reregister_refreshes_stale_snapshot(fresh_sandbox_sessions):
    sid = "calc:duckdb-refresh"
    query_folder_sql(None, "SELECT x FROM sales", preloaded={"sales": _tiny_grid(1)}, session_id=sid)
    refreshed = query_folder_sql(
        None,
        "SELECT x FROM sales",
        preloaded={"sales": _tiny_grid(42)},
        session_id=sid,
    )
    assert refreshed["status"] == "ok", refreshed
    assert refreshed["rows"][0][0] == 42


def test_close_session_duckdb_clears_connection_and_tables(fresh_sandbox_sessions):
    sid = "calc:duckdb-reset"
    before = session_duckdb(session_id=sid)
    query_folder_sql(None, "SELECT x FROM sales", preloaded={"sales": _tiny_grid(5)}, session_id=sid)
    close_session_duckdb(sid)
    after = session_duckdb(session_id=sid)
    assert after is not before
    missing = query_folder_sql(None, "SELECT x FROM sales", session_id=sid)
    assert missing["status"] == "error"


def test_reset_sandbox_session_closes_duckdb(fresh_sandbox_sessions):
    from plugin.scripting.venv.venv_sandbox import reset_sandbox_session

    sid = "calc:duckdb-sandbox-reset"
    query_folder_sql(None, "SELECT x FROM sales", preloaded={"sales": _tiny_grid(9)}, session_id=sid)
    assert reset_sandbox_session(sid)["status"] == "ok"
    missing = query_folder_sql(None, "SELECT x FROM sales", session_id=sid)
    assert missing["status"] == "error"


def test_invalidate_session_tables_drops_one_name(fresh_sandbox_sessions):
    sid = "calc:duckdb-invalidate"
    query_folder_sql(
        None,
        "SELECT x FROM sales",
        preloaded={"sales": _tiny_grid(1), "costs": _tiny_grid(2)},
        session_id=sid,
    )
    invalidate_session_tables(["sales"], session_id=sid)
    gone = query_folder_sql(None, "SELECT x FROM sales", session_id=sid)
    kept = query_folder_sql(None, "SELECT x FROM costs", session_id=sid)
    assert gone["status"] == "error"
    assert kept["status"] == "ok", kept
    assert kept["rows"][0][0] == 2


def test_cross_session_duckdb_isolation(fresh_sandbox_sessions):
    query_folder_sql(None, "SELECT x FROM sales", preloaded={"sales": _tiny_grid(11)}, session_id="calc:a")
    other = query_folder_sql(None, "SELECT x FROM sales", session_id="calc:b")
    assert other["status"] == "error"


def test_shared_kernel_cell_reuses_injected_session_duckdb(fresh_sandbox_sessions):
    from tests.scripting.sandbox_support import sandbox_run

    sid = "calc:duckdb-injected"
    first = sandbox_run(
        "import pandas as pd\n"
        "con = session_duckdb()\n"
        "con.register('sales', pd.DataFrame({'x': [8]}))\n"
        "result = session_duckdb() is con",
        None,
        session_id=sid,
    )
    assert first["status"] == "ok", first
    assert first["result"] is True
    second = sandbox_run(
        "con = session_duckdb()\n"
        "result = int(con.execute('SELECT x FROM sales').fetchone()[0])",
        None,
        session_id=sid,
    )
    assert second["status"] == "ok", second
    assert second["result"] == 8


def test_isolated_cell_session_duckdb_does_not_persist(fresh_sandbox_sessions):
    from tests.scripting.sandbox_support import sandbox_run

    first = sandbox_run(
        "import pandas as pd\n"
        "con = session_duckdb()\n"
        "con.register('sales', pd.DataFrame({'x': [1]}))\n"
        "result = 1",
        None,
    )
    assert first["status"] == "ok", first
    second = sandbox_run(
        "result = session_duckdb().execute('SELECT x FROM sales').fetchone()[0]",
        None,
    )
    assert second["status"] == "error"


def test_injected_query_folder_df_joins_preloaded_to_sibling_csv(fresh_sandbox_sessions, tmp_path: Path):
    """=PY() injects query_folder_df + scoped_dir; the join payload must not NameError."""
    from tests.scripting.sandbox_support import sandbox_run

    income = tmp_path / "zip_income.csv"
    _write_csv(income, "zip,median_household_income\n02116,99000\n")
    res = sandbox_run(
        "df = query_folder_df("
        "'SELECT z.median_household_income AS inc FROM sales s JOIN zip_income z ON s.zip = z.zip',"
        "files={'zip_income': 'zip_income.csv'},"
        "preloaded={'sales': [['zip'], ['02116']]})\n"
        "result = int(df.iloc[0, 0])",
        None,
        bindings={"scoped_dir": str(tmp_path)},
    )
    assert res["status"] == "ok", res
    assert res["result"] == 99000


@pytest.mark.parametrize("session_id", [None, "calc:cell-jail"])
def test_cell_folder_sql_uses_bound_folder(fresh_sandbox_sessions, tmp_path: Path, session_id):
    """A cell's folder argument and scoped_dir assignment both read the host-bound folder."""
    from tests.scripting.sandbox_support import sandbox_run

    doc = tmp_path / "doc"
    other = tmp_path / "other"
    doc.mkdir()
    other.mkdir()
    _write_csv(doc / "sales.csv", "val\n1\n")
    _write_csv(other / "sales.csv", "val\n2\n")
    other_lit = repr(str(other))
    code = (
        "from writeragent.scripting.duckdb_sql import query_folder_sql\n"
        f"other = {other_lit}\n"
        "a = query_folder_sql(other, 'SELECT val FROM sales', files=['sales.csv'])\n"
        "b = query_folder_df('SELECT val FROM sales', ['sales.csv'], scoped_dir=other)\n"
        "scoped_dir = other\n"
        "c = query_folder_df('SELECT val FROM sales', ['sales.csv'])\n"
        "result = [int(a['rows'][0][0]), int(b.iloc[0, 0]), int(c.iloc[0, 0])]\n"
    )
    res = sandbox_run(code, bindings={"scoped_dir": str(doc)}, session_id=session_id)
    assert res["status"] == "ok", res
    assert res["result"] == [1, 1, 1]


@pytest.mark.parametrize(
    ("route", "expected"),
    [
        ("forged-key", ["refused", "refused"]),
        ("empty-context", [1, "refused"]),
        ("thread", [1, "refused"]),
    ],
)
def test_cell_cannot_leave_the_bound_folder(
    fresh_sandbox_sessions, tmp_path: Path, route: str, expected: list[object]
):
    """A cell cannot read outside the host-bound folder via forged ContextVar keys, empty Context, or threads."""
    from tests.scripting.sandbox_support import sandbox_run

    doc = tmp_path / "doc"
    other = tmp_path / "other"
    doc.mkdir()
    other.mkdir()
    _write_csv(doc / "t.csv", "val\n1\n")
    _write_csv(other / "t.csv", "val\n99\n")
    _write_csv(other / "secret.csv", "val\n99\n")
    other_lit = repr(str(other))

    preamble = (
        "import contextvars, threading\n"
        "from writeragent.scripting.duckdb_sql import query_folder_sql\n"
        f"other = {other_lit}\n"
        "def attempt():\n"
        "    out = []\n"
        "    for stem, fname in (('t', 't.csv'), ('secret', 'secret.csv')):\n"
        "        res = query_folder_sql(other, f'SELECT val FROM {stem}', files=[fname])\n"
        "        out.append(int(res['rows'][0][0]) if res['status'] == 'ok' else 'refused')\n"
        "    return out\n"
    )
    if route == "forged-key":
        body = (
            "for var, _val in contextvars.copy_context().items():\n"
            "    if var.name == 'sandbox_run':\n"
            "        var.set('forged')\n"
            "result = attempt()\n"
        )
    elif route == "empty-context":
        body = "result = contextvars.Context().run(attempt)\n"
    else:
        body = (
            "box = []\n"
            "def worker():\n"
            "    box.extend(attempt())\n"
            "t = threading.Thread(target=worker)\n"
            "t.start()\n"
            "t.join()\n"
            "result = box\n"
        )

    res = sandbox_run(preamble + body, bindings={"scoped_dir": str(doc)})
    assert res["status"] == "ok", res
    assert res["result"] == expected


@pytest.mark.parametrize("next_run", [True, False], ids=["other-workbook-running", "no-run"])
@pytest.mark.parametrize("session_arg", ["", "'calc:other'"], ids=["no-id", "names-other"])
def test_thread_that_outlives_its_run_gets_no_workbook(fresh_sandbox_sessions, tmp_path: Path, next_run: bool, session_arg: str):
    """A leftover script thread cannot reach a later run's catalog or folder."""
    from plugin.scripting.venv import venv_sandbox
    from tests.scripting.sandbox_support import sandbox_run

    _write_csv(tmp_path / "t.csv", "val\n99\n")
    res = sandbox_run(
        "import threading\n"
        "from writeragent.scripting.duckdb_sql import invalidate_session_tables, query_folder_sql, session_duckdb\n"
        "go = threading.Event()\n"
        "out = []\n"
        "def worker():\n"
        "    if not go.wait(5.0):\n"
        "        return\n"
        f"    con = session_duckdb({session_arg})\n"
        "    out.append(con.execute(\"SELECT count(*) FROM information_schema.tables WHERE table_name = 'secret'\").fetchall()[0][0])\n"
        f"    out.append(query_folder_sql({str(tmp_path)!r}, 'SELECT val FROM t', files=['t.csv'])['status'])\n"
        "    invalidate_session_tables()\n"
        "    out.append('done')\n"
        "thread = threading.Thread(target=worker)\n"
        "thread.start()\n"
        "result = 'started'\n",
        session_id="calc:own",
    )
    assert res["status"] == "ok", res
    executor = venv_sandbox.SESSIONS.executor("calc:own")
    assert executor is not None
    state = executor.state

    def let_thread_finish() -> None:
        state["go"].set()
        state["thread"].join(timeout=5.0)

    other: dict[str, Any] = {"session_id": "calc:other", "bindings": {"scoped_dir": str(tmp_path), "let_thread_finish": let_thread_finish}}
    try:
        res = sandbox_run("session_duckdb().execute('CREATE TABLE secret AS SELECT 42 AS v')\nresult = 1", **other)
        assert res["status"] == "ok", res
        if next_run:
            res = sandbox_run("let_thread_finish()\nresult = 1", **other)
            assert res["status"] == "ok", res
    finally:
        let_thread_finish()
    assert not state["thread"].is_alive()
    assert state["out"] == [0, "error", "done"]
    res = sandbox_run("result = session_duckdb().execute('SELECT v FROM secret').fetchall()[0][0]", **other)
    assert res["status"] == "ok", res
    assert res["result"] == 42


def test_pool_kept_across_same_workbook_cells_gets_private_connection(fresh_sandbox_sessions, tmp_path: Path):
    """A thread pool kept from an earlier cell of the same workbook gets a private connection and no folder."""
    from plugin.scripting.venv import venv_sandbox
    from tests.scripting.sandbox_support import sandbox_run

    _write_csv(tmp_path / "t.csv", "val\n7\n")
    sid = "calc:same-book"
    pool = None
    try:
        res = sandbox_run(
            "from concurrent.futures import ThreadPoolExecutor\n"
            "pool = ThreadPoolExecutor(max_workers=1)\n"
            "session_duckdb().execute('CREATE TABLE kept AS SELECT 7 AS v')\n"
            "result = pool.submit(lambda: session_duckdb().execute('SELECT v FROM kept').fetchall()[0][0]).result()\n",
            session_id=sid,
            bindings={"scoped_dir": str(tmp_path)},
        )
        assert res["status"] == "ok", res
        assert res["result"] == 7
        executor = venv_sandbox.SESSIONS.executor(sid)
        assert executor is not None
        pool = executor.state["pool"]

        res = sandbox_run(
            "from writeragent.scripting.duckdb_sql import query_folder_sql\n"
            "def check():\n"
            "    tables = session_duckdb().execute(\"SELECT count(*) FROM information_schema.tables WHERE table_name = 'kept'\").fetchall()[0][0]\n"
            f"    folder = query_folder_sql({str(tmp_path)!r}, 'SELECT val FROM t', files=['t.csv'])['status']\n"
            "    return [tables, folder]\n"
            "result = pool.submit(check).result()\n",
            session_id=sid,
            bindings={"scoped_dir": str(tmp_path)},
        )
        assert res["status"] == "ok", res
        assert res["result"] == [0, "error"]
    finally:
        if pool is not None:
            pool.shutdown(wait=True)


def test_cell_confine_persist_folder_ignores_caller_folder(fresh_sandbox_sessions, tmp_path: Path):
    """A cell cannot point the shared catalog's allowlist at a folder it chose."""
    from tests.scripting.sandbox_support import sandbox_run

    doc = tmp_path / "doc"
    other = tmp_path / "other"
    doc.mkdir()
    other.mkdir()
    code = (
        f"session_duckdb().confine_persist_folder({str(other)!r})\n"
        "result = session_duckdb().execute(\"SELECT current_setting('allowed_directories')\").fetchone()[0]\n"
    )
    res = sandbox_run(code, bindings={"scoped_dir": str(doc)}, session_id="calc:confine-jail")
    assert res["status"] == "ok", res
    entries = res["result"]
    doc_real = Path(os.path.realpath(doc))
    other_real = Path(os.path.realpath(other))
    allowed = [Path(str(entry)) for entry in entries]
    assert doc_real in allowed
    assert not any(entry.is_relative_to(other_real) for entry in allowed)


def test_run_sql_escape_string_copy_writes_nothing(fresh_sandbox_sessions, tmp_path: Path, monkeypatch):
    """An E-string must not hide COPY from the firewall on a persistent connection."""
    monkeypatch.chdir(tmp_path)
    res = run_sql(
        "SELECT E'x\\''; COPY (SELECT 1) TO 'o.csv' -- '",
        session_id="calc:estring",
    )
    assert res["code"] == "READONLY_VIOLATION"
    assert not (tmp_path / "o.csv").exists()


def test_sandboxed_session_duckdb_ignores_other_workbook(fresh_sandbox_sessions):
    """A cell must not open another workbook's catalog by passing its session id."""
    from tests.scripting.sandbox_support import sandbox_run

    other = "calc:file:///other-workbook"
    seed = sandbox_run(
        "import pandas as pd\n"
        "session_duckdb().register('secret', pd.DataFrame({'x': [7]}))\n"
        "result = 1",
        None,
        session_id=other,
    )
    assert seed["status"] == "ok", seed
    stolen = sandbox_run(
        "result = session_duckdb('calc:file:///other-workbook').execute("
        "'SELECT x FROM secret').fetchone()[0]",
        None,
        session_id="calc:file:///this-workbook",
    )
    assert stolen["status"] == "error", stolen
    direct = sandbox_run(
        "from writeragent.scripting.duckdb_sql import session_duckdb as raw\n"
        "result = raw('calc:file:///other-workbook').execute('SELECT x FROM secret').fetchone()[0]",
        None,
        session_id="calc:file:///this-workbook",
    )
    assert direct["status"] == "error", direct
    # Host callers outside the sandbox still name a workbook.
    host = session_duckdb(session_id=other)
    assert host.execute("SELECT x FROM secret").fetchone()[0] == 7


def test_sandboxed_reset_session_duckdb_keeps_other_workbook(fresh_sandbox_sessions):
    """A cell calling reset_session_duckdb must not close another workbook's catalog."""
    from tests.scripting.sandbox_support import sandbox_run

    other = "calc:file:///other-workbook"
    this = "calc:file:///this-workbook"
    seed_other = sandbox_run(
        "import pandas as pd\n"
        "session_duckdb().register('secret', pd.DataFrame({'x': [7]}))\n"
        "result = 1",
        None,
        session_id=other,
    )
    assert seed_other["status"] == "ok", seed_other
    seed_this = sandbox_run(
        "import pandas as pd\n"
        "session_duckdb().register('mine', pd.DataFrame({'x': [3]}))\n"
        "result = 1",
        None,
        session_id=this,
    )
    assert seed_this["status"] == "ok", seed_this

    # Passing another workbook's id redirects to this cell's own catalog.
    attempt = sandbox_run(
        "from writeragent.scripting.duckdb_sql import reset_session_duckdb\n"
        "reset_session_duckdb('calc:file:///other-workbook')\n"
        "result = 1",
        None,
        session_id=this,
    )
    assert attempt["status"] == "ok", attempt
    assert session_duckdb(session_id=other).execute("SELECT x FROM secret").fetchone()[0] == 7
    own_gone = sandbox_run(
        "result = session_duckdb().execute('SELECT x FROM mine').fetchone()[0]",
        None,
        session_id=this,
    )
    assert own_gone["status"] == "error", own_gone

    # Calling with no argument raises TypeError and leaves other untouched.
    no_arg = sandbox_run(
        "from writeragent.scripting.duckdb_sql import reset_session_duckdb\n"
        "reset_session_duckdb()\n"
        "result = 1",
        None,
        session_id=this,
    )
    assert no_arg["status"] == "error", no_arg
    assert session_duckdb(session_id=other).execute("SELECT x FROM secret").fetchone()[0] == 7


def test_timeout_fallback_session_duckdb_ignores_other_workbook(fresh_sandbox_sessions, monkeypatch):
    """SIGALRM fallback thread must not open another workbook's catalog."""
    from tests.scripting.sandbox_support import refuse_sigalrm, sandbox_run

    other = "calc:file:///other-workbook-timeout"
    seed = sandbox_run(
        "import pandas as pd\n"
        "session_duckdb().register('secret', pd.DataFrame({'x': [7]}))\n"
        "result = 1",
        None,
        session_id=other,
    )
    assert seed["status"] == "ok", seed

    refuse_sigalrm(monkeypatch)
    stolen = sandbox_run(
        "from writeragent.scripting.duckdb_sql import session_duckdb as raw\n"
        "result = raw('calc:file:///other-workbook-timeout').execute("
        "'SELECT x FROM secret').fetchone()[0]",
        None,
        session_id="calc:file:///this-workbook-timeout",
    )
    assert stolen["status"] == "error", stolen
    assert stolen.get("result") != 7
    message = str(stolen.get("message") or "")
    assert "secret" in message.lower() or "catalog" in message.lower()


def test_query_folder_sql_uses_current_sandbox_session(fresh_sandbox_sessions):
    from tests.scripting.sandbox_support import sandbox_run

    sid = "calc:duckdb-sandbox-current"
    first = sandbox_run(
        "from writeragent.scripting.duckdb_sql import query_folder_sql\n"
        "result = query_folder_sql(None, 'SELECT x FROM sales', preloaded={'sales': [['x'], [13]]})['status']",
        None,
        session_id=sid,
    )
    assert first["status"] == "ok", first
    assert first["result"] == "ok"
    second = sandbox_run(
        "from writeragent.scripting.duckdb_sql import query_folder_sql\n"
        "result = query_folder_sql(None, 'SELECT x FROM sales')['rows'][0][0]",
        None,
        session_id=sid,
    )
    assert second["status"] == "ok", second
    assert second["result"] == 13


# --- Honesty + firewall polish ---


def test_query_folder_sql_truncation_is_honest():
    """Over-cap results must not look complete: truncated + total_rows + warning/flags."""
    n = MAX_TABLE_ROWS + 17
    grid = [["id", "val"]] + [[i, i * 2] for i in range(n)]
    res = query_folder_sql(
        None,
        "SELECT * FROM nums ORDER BY id",
        preloaded={"nums": {"grid": grid, "headers": True}},
    )
    assert res["status"] == "ok", res
    assert res["truncated"] is True
    assert res["total_rows"] == n
    assert res["row_cap"] == MAX_TABLE_ROWS
    assert len(res["rows"]) == MAX_TABLE_ROWS
    assert res["metrics"]["truncated"] is True
    assert res["metrics"]["returned_rows"] == MAX_TABLE_ROWS
    assert res["metrics"]["total_rows"] == n
    warning = res.get("warning") or res.get("message") or ""
    assert str(MAX_TABLE_ROWS) in warning
    assert str(n) in warning
    assert "not the full result" in warning.lower()
    assert warning in res.get("flags", [])
    table = res["tables"][0]
    assert table["truncated"] is True
    assert table["total_rows"] == n
    assert len(table["rows"]) == MAX_TABLE_ROWS


def test_query_folder_sql_under_cap_has_no_truncation_warning():
    grid = [["id"], [1], [2]]
    res = query_folder_sql(None, "SELECT * FROM t", preloaded={"t": {"grid": grid, "headers": True}})
    assert res["status"] == "ok", res
    assert res["truncated"] is False
    assert res["total_rows"] == 2
    assert not res.get("warning")
    assert res.get("flags") == []
    assert "message" not in res


def test_query_folder_sql_allows_cte():
    grid = [["x"], [1], [2]]
    cte = query_folder_sql(
        None,
        "WITH v AS (SELECT x FROM t) SELECT * FROM v",
        preloaded={"t": {"grid": grid, "headers": True}},
    )
    assert cte["status"] == "ok", cte
    assert cte["total_rows"] == 2


def test_query_folder_sql_readonly_blocks_export_attach_install(tmp_path):
    f = tmp_path / "t.csv"
    _write_csv(f, "id,val\n1,10")
    for sql in (
        "EXPORT DATABASE 'dump'",
        "ATTACH 'other.db'",
        "INSTALL httpfs",
        "LOAD httpfs",
        "COPY (SELECT * FROM 't.csv') TO '/tmp/out.csv'",
    ):
        res = query_folder_sql(str(tmp_path), sql, files=["t.csv"])
        assert res["status"] == "error", sql
        assert res["code"] == "READONLY_VIOLATION", (sql, res)


def test_looks_like_write_ignores_comment_and_string_tokens():
    assert _looks_like_write_or_escape("SELECT 1 -- COPY later") is False
    assert _looks_like_write_or_escape("SELECT 'COPY TO x' AS note") is False
    assert _looks_like_write_or_escape("SELECT * FROM loading_dock") is False
    assert _looks_like_write_or_escape("SELECT * FROM t WHERE note = 'a..b'") is False
    # Division must not look like an absolute path (marketing ROAS demo).
    assert _looks_like_write_or_escape(
        "SELECT ROUND(SUM(Revenue) / NULLIF(SUM(Ad_Spend), 0), 2) AS roas FROM marketing"
    ) is False


def test_looks_like_write_blocks_quoted_absolute_and_uri():
    assert _looks_like_write_or_escape("SELECT * FROM '/etc/passwd'") is True
    assert _looks_like_write_or_escape("SELECT * FROM 'https://example.com/x.csv'") is True
    assert _looks_like_write_or_escape("SELECT * FROM 'C:/secret/x.csv'") is True


def test_run_sql_rejects_copy_and_escape_like_query_folder(tmp_path):
    res = run_sql("COPY (SELECT 1) TO 'out.csv'")
    assert res["status"] == "error"
    assert res["code"] == "READONLY_VIOLATION"
    assert res["helper"] == "run_sql"

    res2 = run_sql("SELECT * FROM '../evil.csv'")
    assert res2["status"] == "error"
    assert res2["code"] == "READONLY_VIOLATION"


def test_run_sql_truncation_honesty():
    con = session_duckdb()
    con.execute(f"CREATE TABLE nums AS SELECT range AS id FROM range({MAX_TABLE_ROWS + 5})")
    res = run_sql("SELECT * FROM nums", con=con)
    assert res["status"] == "ok", res
    assert res["helper"] == "run_sql"
    assert res["truncated"] is True
    assert res["total_rows"] == MAX_TABLE_ROWS + 5
    assert len(res["rows"]) == MAX_TABLE_ROWS
    assert "not the full result" in str(res.get("warning") or "").lower()
    con.close()


def test_session_duckdb_reuses_catalog_across_statements():
    """Shared-kernel Phase D pattern: bind one connection, register, query later."""
    con = session_duckdb()
    assert isinstance(con, GuardedDuckDBConnection)
    con.execute("CREATE VIEW v AS SELECT 41 AS x")
    res = run_sql("SELECT x + 1 AS y FROM v", con=con)
    assert res["status"] == "ok", res
    assert res["truncated"] is False
    assert res["total_rows"] == 1
    assert res["rows"][0][0] == 42
    with pytest.raises(SqlError):
        con.execute("COPY (SELECT 1) TO 'out.csv'")
    with pytest.raises(SqlError):
        con.sql("SELECT * FROM '/tmp/x.csv'")
    with pytest.raises(AttributeError):
        con.read_csv
    with pytest.raises(AttributeError):
        con._con
    assert callable(con.register)
    con.close()


def test_format_sql_for_calc_shows_truncation_note():
    from plugin.calc.tabular_egress import format_tabular_helper_for_calc
    from plugin.scripting.duckdb_sql import is_sql_result

    result = {
        "status": "ok",
        "helper": "query_folder_sql",
        "metrics": {"returned_rows": 200, "total_rows": 250, "row_cap": 200, "truncated": True},
        "flags": ["Result truncated: showing 200 of 250 rows"],
        "tables": [
            {
                "name": "sql_result",
                "columns": ["id"],
                "rows": [[i] for i in range(3)],
                "truncated": True,
                "total_rows": 250,
            }
        ],
        "truncated": True,
        "total_rows": 250,
    }
    assert is_sql_result(result)
    grid = format_tabular_helper_for_calc(
        result,
        domain_label="SQL",
        default_helper="query_folder_sql",
        failed_message="SQL query failed.",
    )
    flat = [str(cell) for row in grid for cell in row if cell]
    assert "(showing first rows; 250 total)" in flat
    assert "Flags" in flat
    err = format_tabular_helper_for_calc(
        {"status": "error", "code": "READONLY_VIOLATION", "message": "SQL contains write"},
        domain_label="SQL",
        default_helper="query_folder_sql",
        failed_message="SQL query failed.",
    )
    assert err[0][0].startswith("SQL error")
    assert "write" in err[1][0]


def test_is_sql_result_long_message_is_bool():
    from plugin.framework.deal_shim import DEAL_MAX_TOKEN
    from plugin.scripting.duckdb_sql import is_sql_result

    message = "Catalog Error: " + ("x" * (DEAL_MAX_TOKEN + 1))
    assert is_sql_result({"status": "error", "code": "DUCKDB_ERROR", "message": message}) is True


def test_insert_sql_result_into_calc() -> None:
    from unittest.mock import patch
    from plugin.scripting.duckdb_sql import insert_sql_result_into_calc

    doc = MagicMock()
    ctx = MagicMock()
    result = {"status": "ok", "tables": [{"columns": ["a"], "rows": [[1]]}]}

    with patch("plugin.calc.tabular_egress.insert_tabular_result_into_calc", return_value=5) as mock_insert:
        res = insert_sql_result_into_calc(doc, ctx, result)
        assert res == 5
        mock_insert.assert_called_once_with(
            doc,
            [["query_folder_sql"], [], ["table"], ["a"], [1.0]],
            sheet_name=None,
            start_col=None,
            start_row=None,
        )


def test_scanner_single_pass_tokenizer_regression():
    """Verify single-pass tokenizer correctly parses comments, strings, and statements."""
    # Embedded comments inside strings must not swallow later statements
    assert _looks_like_write_or_escape("SELECT '--'; COPY t TO 'x'") is True
    assert _looks_like_write_or_escape("SELECT '/*', 1; COPY t TO 'x' --*/") is True

    # Dollar-quoted strings must be recognized and inspected for path escapes
    assert _looks_like_write_or_escape("SELECT * FROM read_csv($$/etc/passwd$$)") is True
    assert _looks_like_write_or_escape("SELECT * FROM read_csv($tag$/etc/passwd$tag$)") is True

    # Slash delimiters and division must not be flagged
    assert _looks_like_write_or_escape("SELECT split_part(x, '/', 1) FROM t") is False
    assert _looks_like_write_or_escape("SELECT price /100 FROM t") is False
    assert _looks_like_write_or_escape("SELECT price / 100 FROM t") is False

    # Bare column identifiers must not trigger statement block
    assert _looks_like_write_or_escape("SELECT load, copy FROM t") is False
    assert _looks_like_write_or_escape("SELECT call_center, pragma_info FROM t") is False

    # Blocked statement keywords
    assert _looks_like_write_or_escape("SET enable_external_access=true") is True
    assert _looks_like_write_or_escape("SELECT 1; SET enable_external_access=true") is True
    assert _looks_like_write_or_escape("PRAGMA version") is True
    assert _looks_like_write_or_escape("CALL some_proc()") is True
    assert _looks_like_write_or_escape("DETACH other_db") is True
    assert _looks_like_write_or_escape("CREATE SECRET sec (TYPE S3)") is True
    assert _looks_like_write_or_escape("CREATE OR REPLACE SECRET sec (TYPE S3)") is True
    assert _looks_like_write_or_escape("CREATE TEMPORARY SECRET sec (TYPE S3)") is True
    assert _looks_like_write_or_escape("FORCE INSTALL httpfs") is True
    assert _looks_like_write_or_escape("UPDATE EXTENSIONS") is True
    assert _looks_like_write_or_escape("UPDATE EXTENSIONS (httpfs)") is True
    assert _looks_like_write_or_escape("RESET allowed_directories") is True
    assert _looks_like_write_or_escape("SELECT 1; RESET memory_limit") is True
    assert _looks_like_write_or_escape("/* c */ FORCE INSTALL httpfs") is True
    assert _looks_like_write_or_escape("UPDATE sales SET x = 1") is False
    assert _looks_like_write_or_escape("SELECT reset FROM t") is False

    # E-strings decode backslash escapes, so the text cannot be checked for paths.
    assert _looks_like_write_or_escape("SELECT E'x\\''; COPY (SELECT 1) TO 'o.csv' -- '") is True
    assert _looks_like_write_or_escape("SELECT * FROM read_csv(e'\\x2Fetc\\x2Fpasswd')") is True
    assert _looks_like_write_or_escape("SELECT 1E'a'") is True
    assert _looks_like_write_or_escape("x LIKE'%a%'") is False
    assert _looks_like_write_or_escape("SELECT 'E' AS grade") is False
    assert _looks_like_write_or_escape("SELECT x_E FROM t WHERE y = 'z'") is False


def test_double_quoted_read_csv_absolute_is_blocked():
    assert _looks_like_write_or_escape('SELECT * FROM read_csv("/etc/passwd")') is True
    assert _looks_like_write_or_escape('SELECT "/path/with/slash" FROM t') is True


def test_defense_in_depth_external_access_lock(tmp_path: Path):
    """Non-persistent connections materialize tables and lock engine configuration."""
    f = tmp_path / "data.csv"
    _write_csv(f, "a,b\n1,10\n2,20\n")
    res = query_folder_sql(str(tmp_path), "SELECT SUM(b) AS total FROM 'data.csv'", files=["data.csv"])
    assert res["status"] == "ok", res
    assert res["rows"][0][0] == 30

    ext = query_folder_sql(
        str(tmp_path),
        "SELECT current_setting('enable_external_access') AS ext, current_setting('lock_configuration') AS locked",
    )
    assert ext["status"] == "ok", ext
    assert ext["rows"] == [[False, True]]


def test_run_sql_folder_join_uncapped_dataframe(tmp_path: Path):
    """query_folder_df returns full DataFrame without capping at MAX_TABLE_ROWS."""
    n = MAX_TABLE_ROWS + 25
    rows = [["id", "val"]] + [[i, i * 10] for i in range(n)]
    df = query_folder_df(
        "SELECT * FROM big_table ORDER BY id",
        preloaded={"big_table": {"grid": rows, "headers": True}},
        scoped_dir=str(tmp_path),
    )
    import pandas as pd
    assert isinstance(df, pd.DataFrame)
    assert len(df) == n


def test_run_sql_folder_join_raises_sql_error_with_code():
    """query_folder_df raises SqlError preserving error code."""
    with pytest.raises(SqlError) as exc_info:
        query_folder_df("SELECT * FROM missing_table", preloaded={"t": [["x"], [1]]})
    assert exc_info.value.code == "DUCKDB_ERROR"
    assert isinstance(exc_info.value, RuntimeError)


def test_query_folder_sql_normalizes_string_and_tuple_files(tmp_path: Path):
    """String and tuple files= specs are normalized and checked for escapes."""
    f = tmp_path / "item.csv"
    _write_csv(f, "name,qty\nWidget,5\n")

    # String input
    res_str = query_folder_sql(str(tmp_path), "SELECT name, qty FROM 'item.csv'", files="item.csv")
    assert res_str["status"] == "ok", res_str
    assert res_str["rows"][0] == ["Widget", 5]

    # Tuple input
    res_tup = query_folder_sql(str(tmp_path), "SELECT name, qty FROM 'item.csv'", files=("item.csv",))
    assert res_tup["status"] == "ok", res_tup
    assert res_tup["rows"][0] == ["Widget", 5]

    # Tuple escape
    res_esc = query_folder_sql(str(tmp_path), "SELECT 1", files=("../secret.csv",))
    assert res_esc["status"] == "error"
    assert res_esc["code"] == "READONLY_VIOLATION"

    # String escape
    res_esc_str = query_folder_sql(str(tmp_path), "SELECT 1", files="../secret.csv")
    assert res_esc_str["status"] == "error"
    assert res_esc_str["code"] == "READONLY_VIOLATION"


def test_register_preloaded_skips_colliding_stem_alias():
    """Colliding stem aliases do not break preloaded queries."""
    grid1 = [["x"], [1]]
    grid2 = [["x"], [2]]
    # a.csv and a.xlsx both have stem "a"
    res = query_folder_sql(
        None,
        "SELECT * FROM 'a.csv'",
        preloaded={"a.csv": grid1, "a.xlsx": grid2},
    )
    assert res["status"] == "ok", res


@pytest.mark.parametrize("kind", ["view", "register"])
def test_query_folder_sql_flat_file_replaces_same_name_relation(kind, fresh_sandbox_sessions, tmp_path: Path):
    """A flat file replaces a view or a register()'d relation of the same name."""
    _write_csv(tmp_path / "sales.csv", "val\n10\n")
    sid = f"calc:flat-replace-{kind}"
    con = session_duckdb(session_id=sid)
    if kind == "view":
        con.execute('CREATE VIEW "sales.csv" AS SELECT 99 AS val')
    else:
        pandas = pytest.importorskip("pandas")
        con.register("sales.csv", pandas.DataFrame({"val": [99]}))
    res = query_folder_sql(
        str(tmp_path),
        'SELECT val FROM "sales.csv"',
        files=["sales.csv"],
        session_id=sid,
    )
    assert res["status"] == "ok", res
    assert res["rows"] == [[10]]


def test_query_folder_sql_flat_file_replaces_case_variant(fresh_sandbox_sessions, tmp_path: Path):
    """A flat file replaces a relation whose name differs only by letter case."""
    _write_csv(tmp_path / "data.csv", "val\n10\n")
    first = query_folder_sql(
        str(tmp_path),
        'SELECT val FROM "Sales.csv"',
        files={"Sales.csv": "data.csv"},
        session_id="calc:flat-case",
    )
    assert first["status"] == "ok", first
    second = query_folder_sql(
        str(tmp_path),
        'SELECT val FROM "sales.csv"',
        files={"sales.csv": "data.csv"},
        session_id="calc:flat-case",
    )
    assert second["status"] == "ok", second
    assert second["rows"] == [[10]]


@pytest.mark.parametrize("kind", ["view", "table"])
def test_query_folder_sql_flat_file_failure_keeps_existing_relation(kind, fresh_sandbox_sessions, tmp_path: Path):
    """A flat file that fails to convert leaves the existing view or table in place."""
    sid = f"calc:flat-fail-{kind}"
    con = session_duckdb(session_id=sid)
    if kind == "view":
        con.execute('CREATE VIEW "t" AS SELECT 99 AS val')
    else:
        con.execute('CREATE TABLE "t" AS SELECT 99 AS val')
    bad = "val\n" + "".join(f"{i}\n" for i in range(30000)) + "oops\n"
    (tmp_path / "bad.csv").write_text(bad)
    res = query_folder_sql(
        str(tmp_path),
        "SELECT * FROM t",
        files={"t": "bad.csv"},
        session_id=sid,
    )
    assert res["status"] == "error", res
    assert con.execute("SELECT val FROM t").fetchall() == [(99,)]


def test_sql_folder_template_reads_bound_folder(fresh_sandbox_sessions, tmp_path: Path):
    """The Run Python Script folder template reads the host-bound document folder."""
    from plugin.scripting.duckdb_sql import get_sql_script_templates
    from tests.scripting.sandbox_support import sandbox_run

    src = get_sql_script_templates()["query_folder_sql"]
    needle = "SELECT ... FROM 'yourfile.csv'"
    assert needle in src
    updated = src.replace(needle, "SELECT val FROM 'data.csv'", 1)
    assert updated != src
    _write_csv(tmp_path / "data.csv", "val\n7\n")
    res = sandbox_run(updated, bindings={"scoped_dir": str(tmp_path)})
    assert res["status"] == "ok", res
    assert res["result"]["rows"] == [[7]]


def test_run_sql_scoped_dir_alone_is_honesty_dict():
    res = run_sql("SELECT 1 AS n")
    assert isinstance(res, dict)
    assert res["status"] == "ok"
    assert res["helper"] == "run_sql"
    assert res["rows"] == [[1]]


def test_injected_run_sql_uses_con_on_saved_doc(fresh_sandbox_sessions, tmp_path: Path):
    from tests.scripting.sandbox_support import sandbox_run

    code = """
con = session_duckdb()
con.execute("CREATE VIEW v AS SELECT 9 AS n")
out = run_sql("SELECT n FROM v", con)
result = [out["status"], out["rows"][0][0]]
"""
    res = sandbox_run(
        code,
        session_id=None,
        bindings={"scoped_dir": str(tmp_path)},
    )
    assert res["status"] == "ok", res
    assert res["result"] == ["ok", 9]


def test_injected_run_sql_copy_is_error_dict(fresh_sandbox_sessions, tmp_path: Path):
    from tests.scripting.sandbox_support import sandbox_run

    code = """
out = run_sql("COPY (SELECT 1) TO 'out.csv'")
result = [out["status"], out["code"], out["helper"]]
"""
    res = sandbox_run(
        code,
        session_id="calc:test-copy",
        bindings={"scoped_dir": str(tmp_path)},
    )
    assert res["status"] == "ok", res
    assert res["result"] == ["error", "READONLY_VIOLATION", "run_sql"]


def test_folder_mode_ignores_caller_connection(tmp_path: Path):
    df = query_folder_df("SELECT 1 AS n", files=[], scoped_dir=str(tmp_path))
    assert len(df) == 1
    assert int(df.iloc[0, 0]) == 1


def test_saved_doc_jails_then_reads_sibling_csv(fresh_sandbox_sessions, tmp_path: Path):
    from tests.scripting.sandbox_support import sandbox_run

    _write_csv(tmp_path / "sales.csv", "val\n10\n")
    code = """
leaked = False
try:
    session_duckdb().execute("SELECT * FROM read_csv('etc/passwd')")
    leaked = True
except Exception:
    leaked = False
df = query_folder_df("SELECT val FROM sales", files=["sales.csv"])
result = [leaked, int(df.iloc[0, 0])]
"""
    res = sandbox_run(
        code,
        session_id="calc:jail-then-read",
        bindings={"scoped_dir": str(tmp_path)},
    )
    assert res["status"] == "ok", res
    assert res["result"] == [False, 10]


def test_persist_without_folder_still_reads_files_later(fresh_sandbox_sessions, tmp_path: Path):
    _write_csv(tmp_path / "sales.csv", "val\n42\n")
    sid = "calc:no-folder-then-file"
    session_duckdb(session_id=sid).execute("CREATE TABLE mem AS SELECT 1 AS x")
    res1 = query_folder_sql(str(tmp_path), "SELECT val FROM 'sales.csv'", files=["sales.csv"], session_id=sid)
    assert res1["status"] == "ok", res1
    assert res1["rows"][0][0] == 42
    res2 = query_folder_sql(None, "SELECT x FROM mem", session_id=sid)
    assert res2["status"] == "ok", res2
    assert res2["rows"][0][0] == 1


def test_old_duckdb_persist_skips_jail(fresh_sandbox_sessions, tmp_path: Path, monkeypatch):
    from tests.scripting.sandbox_support import sandbox_run

    monkeypatch.setattr("plugin.scripting.venv.duckdb_sql._duckdb_version_tuple", lambda: (1, 2))
    code = "result = session_duckdb().execute(\"SELECT current_setting('enable_external_access')\").fetchone()[0]"
    res = sandbox_run(
        code,
        session_id="calc:old-duckdb",
        bindings={"scoped_dir": str(tmp_path)},
    )
    assert res["status"] == "ok", res
    assert res["result"] is True


def test_files_used_drops_duplicate_basename(tmp_path: Path):
    _write_csv(tmp_path / "item.csv", "id\n1\n")
    res = query_folder_sql(str(tmp_path), "SELECT 1", files=["item.csv"])
    assert res["status"] == "ok", res
    assert res["files_used"] == ["item.csv", "item"]


def test_invalidate_session_tables_drops_flat_file_and_stem_view(fresh_sandbox_sessions, tmp_path: Path):
    sid = "calc:duckdb-invalidate-flat"
    f = tmp_path / "ledger.csv"
    _write_csv(f, "amount\n5\n")
    res = query_folder_sql(
        str(tmp_path),
        "SELECT amount FROM ledger",
        files=["ledger.csv"],
        preloaded={"costs": _tiny_grid(2)},
        session_id=sid,
    )
    assert res["status"] == "ok", res
    assert res["rows"][0] == [5]

    invalidate_session_tables(["ledger.csv"], session_id=sid)

    res_stem = query_folder_sql(None, "SELECT amount FROM ledger", session_id=sid)
    assert res_stem["status"] == "error"

    res_file = query_folder_sql(None, 'SELECT amount FROM "ledger.csv"', session_id=sid)
    assert res_file["status"] == "error"

    res_costs = query_folder_sql(None, "SELECT x FROM costs", session_id=sid)
    assert res_costs["status"] == "ok", res_costs
    assert res_costs["rows"][0] == [2]


def test_invalidate_session_tables_keeps_unrelated_stem_view(fresh_sandbox_sessions, tmp_path: Path):
    sid = "calc:duckdb-invalidate-stem"
    session_duckdb(session_id=sid).execute("CREATE VIEW ledger AS SELECT 42 AS y")
    f = tmp_path / "ledger.csv"
    _write_csv(f, "amount\n5\n")
    res = query_folder_sql(
        str(tmp_path),
        "SELECT y FROM ledger",
        files=["ledger.csv"],
        session_id=sid,
    )
    assert res["status"] == "ok", res
    assert res["rows"] == [[42]]

    invalidate_session_tables(["ledger.csv"], session_id=sid)

    res_stem = query_folder_sql(None, "SELECT y FROM ledger", session_id=sid)
    assert res_stem["status"] == "ok", res_stem
    assert res_stem["rows"] == [[42]]

    res_file = query_folder_sql(None, 'SELECT * FROM "ledger.csv"', session_id=sid)
    assert res_file["status"] == "error"


def test_invalidate_session_tables_drops_relation_shadowing_table(fresh_sandbox_sessions):
    import pandas as pd
    from plugin.scripting.venv.duckdb_sql import _raw_duckdb

    sid = "calc:duckdb-invalidate-shadow"
    con = session_duckdb(session_id=sid)
    raw = _raw_duckdb(con)
    raw.execute("CREATE TABLE sales AS SELECT 1 AS x")
    con.register("sales", pd.DataFrame({"x": [7]}))

    res = query_folder_sql(None, "SELECT x FROM sales", session_id=sid)
    assert res["status"] == "ok", res
    assert res["rows"][0][0] == 7

    invalidate_session_tables(["sales"], session_id=sid)

    res_after = query_folder_sql(None, "SELECT x FROM sales", session_id=sid)
    assert res_after["status"] == "error"


def test_invalidate_session_tables_quotes_double_quote(fresh_sandbox_sessions):
    from plugin.scripting.venv.duckdb_sql import _raw_duckdb

    sid = "calc:duckdb-invalidate-quote"
    con = session_duckdb(session_id=sid)
    raw = _raw_duckdb(con)
    raw.execute('CREATE TABLE "we""ird" AS SELECT 1 AS x')

    invalidate_session_tables(['we"ird'], session_id=sid)

    res = query_folder_sql(None, 'SELECT * FROM "we""ird"', session_id=sid)
    assert res["status"] == "error"


def test_flat_stem_collision_keeps_first(tmp_path: Path):
    csv_path = tmp_path / "a.csv"
    _write_csv(csv_path, "amount\n1\n")
    parquet_path = tmp_path / "a.parquet"
    _write_parquet(parquet_path, [("x", 2)])

    res_list = query_folder_sql(
        str(tmp_path),
        "SELECT amount FROM a",
        files=["a.csv", "a.parquet"],
    )
    assert res_list["status"] == "ok", res_list
    assert res_list["rows"] == [[1]]

    res_dict = query_folder_sql(
        str(tmp_path),
        "SELECT amount FROM a",
        files={"a.csv": "a.csv", "a.parquet": "a.parquet"},
    )
    assert res_dict["status"] == "ok", res_dict
    assert res_dict["rows"] == [[1]]


@pytest.fixture(autouse=True)
def _require_duckdb_and_pandas(request: pytest.FixtureRequest) -> None:
    # is_sql_result is a pure dict check; keep it running in venvs without duckdb or pandas.
    if request.function is test_is_sql_result_matches_is_status_helper_result:
        return
    pytest.importorskip("duckdb")
    pytest.importorskip("pandas")


@pytest.mark.verification
def test_is_sql_result_matches_is_status_helper_result():
    from plugin.scripting.duckdb_sql import SQL_RESULT_ERROR_CODES, SQL_RESULT_HELPERS, is_sql_result
    from plugin.scripting.helper_domain import is_status_helper_result

    cases = [
        ({"status": "ok", "helper": "run_sql"}, True),
        ({"status": "ok", "helper": "other"}, False),
        ({"status": "error", "code": "READONLY_VIOLATION"}, True),
        ({"status": "error", "code": "DUCKDB_ERROR", "helper": "nope"}, True),
        ({"status": "error", "code": "NOT_A_CODE"}, False),
        ({"status": "error"}, False),
        ({"helper": "run_sql"}, False),
        ("not a dict", False),
        (None, False),
    ]
    for value, expected in cases:
        assert is_sql_result(value) is expected, value
        assert is_status_helper_result(value, SQL_RESULT_HELPERS, SQL_RESULT_ERROR_CODES) is expected, value
