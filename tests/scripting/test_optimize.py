import sys

import numpy as np
import pandas as pd
import pytest

from plugin.scripting.optimize import (
    linear_programming,
    optimize_portfolio,
    run_optimize,
    solve_scheduling_problem,
)

def test_linear_programming():
    # Each row is a variable. a1/a2 are constraints, so A is transposed:
    # max 3x + 2y s.t. x + 2y <= 4 and x + y <= 3.
    data = pd.DataFrame({
        "c": [3, 2],
        "a1": [1, 2],
        "a2": [1, 1],
        "b": [4, 3],
    })
    result = linear_programming(data, c_col="c", a_cols=["a1", "a2"], b_col="b", maximize=True)
    assert result["status"] == "ok"
    assert abs(result["metrics"]["objective_value"] - 9.0) < 1e-6
    assert "tables" in result


def test_linear_programming_single_constraint_column():
    # Default template a_cols=["a1"] on a multi-row grid: one constraint,
    # the same bound repeated on every variable row.
    data = pd.DataFrame({
        "c": [3, 2, 1],
        "a1": [1, 1, 1],
        "b": [10, 10, 10],
    })
    result = linear_programming(data, c_col="c", a_cols=["a1"], b_col="b", maximize=True)
    assert result["status"] == "ok", result
    assert abs(result["metrics"]["objective_value"] - 30.0) < 1e-6


def test_linear_programming_rejects_mismatched_bounds():
    data = pd.DataFrame({
        "c": [3, 2, 1],
        "a1": [1, 0, 1],
        "a2": [0, 1, 1],
        "b": [4, 5, 6],
    })
    result = linear_programming(data, c_col="c", a_cols=["a1", "a2"], b_col="b", maximize=True)
    assert result["status"] == "error"
    assert result["code"] == "SHAPE_MISMATCH"
    assert "zeros" in result["message"]


def test_linear_programming_rejects_ambiguous_single_bound():
    data = pd.DataFrame({
        "c": [3, 2],
        "a1": [1, 1],
        "b": [10, 4],
    })
    result = linear_programming(data, c_col="c", a_cols=["a1"], b_col="b", maximize=True)
    assert result["status"] == "error"
    assert result["code"] == "SHAPE_MISMATCH"


def test_linear_programming_text_row_is_dropped():
    df = pd.DataFrame({
        "c": [3, "x"],
        "a1": [1, 1],
        "b": [10, 10],
    })
    result = linear_programming(df, c_col="c", a_cols=["a1"], b_col="b", maximize=True)
    assert result["status"] == "ok", result
    assert abs(result["metrics"]["objective_value"] - 30.0) < 1e-6

    spec = {
        "helper": "linear_programming",
        "params": {"c_col": "c", "a_cols": ["a1"], "b_col": "b", "maximize": True},
    }
    opt_result = run_optimize(spec, df)
    assert opt_result["status"] == "ok", opt_result
    assert abs(opt_result["metrics"]["objective_value"] - 30.0) < 1e-6


def test_linear_programming_all_text_is_insufficient():
    df = pd.DataFrame({
        "c": ["bad", "text"],
        "a1": ["foo", "bar"],
        "b": ["baz", "qux"],
    })
    result = linear_programming(df, c_col="c", a_cols=["a1"], b_col="b", maximize=True)
    assert result["status"] == "error"
    assert result["code"] == "INSUFFICIENT_DATA"


def test_optimize_portfolio():
    np.random.seed(42)
    returns = pd.DataFrame({
        "AAPL": np.random.normal(0.01, 0.02, 100),
        "MSFT": np.random.normal(0.008, 0.015, 100),
        "GOOG": np.random.normal(0.012, 0.025, 100)
    })
    result = optimize_portfolio(returns, returns_col=["AAPL", "MSFT", "GOOG"])
    assert result["status"] == "ok"
    assert "metrics" in result
    assert "tables" in result


def test_solve_scheduling_problem():
    cost_matrix = pd.DataFrame({
        "Task1": [4, 2, 8],
        "Task2": [2, 3, 4],
        "Task3": [8, 1, 2]
    })
    result = solve_scheduling_problem(cost_matrix, cost_cols=["Task1", "Task2", "Task3"])
    assert result["status"] == "ok"
    assert "metrics" in result
    assert result["metrics"]["total_cost"] == 6.0
    assert result["metrics"]["unassigned_columns"] == 0
    assert "tables" in result

def test_run_optimize_dispatcher():
    cost_matrix = pd.DataFrame({
        "Task1": [4, 2, 8],
        "Task2": [2, 3, 4],
        "Task3": [8, 1, 2]
    })
    spec = {
        "helper": "solve_scheduling_problem",
        "params": {"cost_cols": ["Task1", "Task2", "Task3"]}
    }
    result = run_optimize(spec, cost_matrix)
    assert result["status"] == "ok"


def test_insert_optimize_result_into_calc() -> None:
    from unittest.mock import MagicMock, patch
    from plugin.scripting.optimize import insert_optimize_result_into_calc

    doc = MagicMock()
    ctx = MagicMock()
    result = {"status": "ok", "tables": [{"columns": ["Var", "Value"], "rows": [["x", 1.0]]}]}

    with patch("plugin.calc.tabular_egress.insert_tabular_result_into_calc", return_value=1) as mock_insert:
        res = insert_optimize_result_into_calc(doc, ctx, result)
        assert res == 1
        mock_insert.assert_called_once()


def test_insert_optimize_result_qualifies_sheet_on_the_anchor() -> None:
    """A sheet-qualified anchor must reach write_formula_range, which uses CalcBridge.resolve."""
    from unittest.mock import MagicMock, patch
    from plugin.scripting.optimize import insert_optimize_result_into_calc

    manipulator = MagicMock()
    result = {"status": "ok", "helper": "linear_programming", "metrics": {"objective": 1}}

    cases = (
        ("Q1.Sales", 1, 1, "'Q1.Sales'.B2"),
        ("Report", 5, 0, "Report.F1"),
        ("Data Sheet", 2, 2, "'Data Sheet'.C3"),
        ("O'Brien", 0, 0, "'O''Brien'.A1"),
        (None, 0, 0, "A1"),
    )
    with (
        patch("plugin.calc.tabular_egress.check_editable"),
        patch("plugin.calc.tabular_egress.CalcBridge"),
        patch("plugin.calc.tabular_egress.CellManipulator", return_value=manipulator),
    ):
        for sheet_name, col, row, expected in cases:
            manipulator.reset_mock()
            insert_optimize_result_into_calc(
                MagicMock(),
                MagicMock(),
                result,
                sheet_name=sheet_name,
                start_col=col,
                start_row=row,
            )
            assert manipulator.write_formula_range.call_args.args[0] == expected


def test_portfolio_daily_returns_are_not_equal_weight():
    from scipy.optimize import minimize
    rng = np.random.default_rng(0)
    n = 500
    z = rng.normal(size=(n, 4))
    scales = [0.01, 0.015, 0.008, 0.02]
    rets = z * scales
    f = rng.normal(size=(n, 1)) * 0.01
    rets = rets + f * [1.0, 0.5, 1.2, 0.3]
    df = pd.DataFrame(rets, columns=["A", "B", "C", "D"])
    cov = np.cov(rets, rowvar=False)
    inv_cov = np.linalg.inv(cov)
    ones = np.ones(4)
    w_cf = inv_cov @ ones / (ones @ inv_cov @ ones)

    result = optimize_portfolio(df)
    assert result["status"] == "ok", result
    table = result["tables"][0]
    assert len(table["rows"]) == 4
    weights = [row[1] for row in table["rows"]]
    for w, cf in zip(weights, w_cf):
        assert abs(w - cf) < 0.01
    assert not all(abs(w - 0.25) < 0.01 for w in weights)

    # Equal-weight volatility vs solver volatility
    w_eq = np.array([0.25, 0.25, 0.25, 0.25])
    vol_eq = float(np.sqrt(w_eq @ cov @ w_eq))
    vol_reported = result["metrics"]["expected_volatility"]

    scale = float(np.mean(np.diag(cov)))
    res_solver = minimize(
        lambda w: (w @ cov @ w) / scale,
        np.ones(4) / 4.0,
        method="SLSQP",
        bounds=[(0, 1)] * 4,
        constraints=[{"type": "eq", "fun": lambda w: np.sum(w) - 1.0}],
        options={"ftol": 1e-12},
    )
    w_unrounded = res_solver.x
    expected_vol = float(np.sqrt(max(float(w_unrounded @ cov @ w_unrounded), 0.0)))
    assert abs(vol_reported - expected_vol) < 1e-9
    assert vol_reported < vol_eq


def test_portfolio_keeps_tiny_weights(monkeypatch):
    from unittest.mock import MagicMock
    mock_res = MagicMock()
    mock_res.success = True
    mock_res.x = np.array([0.5, 0.4999, 1e-8, 0.0])
    mock_res.fun = 1.0
    mock_res.message = "ok"

    monkeypatch.setattr("scipy.optimize.minimize", lambda *args, **kwargs: mock_res)
    df = pd.DataFrame(np.random.normal(size=(10, 4)), columns=["A", "B", "C", "D"])
    result = optimize_portfolio(df)
    assert result["status"] == "ok", result
    table = result["tables"][0]
    assert len(table["rows"]) == 4
    vol = result["metrics"]["expected_volatility"]
    assert np.isfinite(vol)
    assert vol != 1.0


def test_portfolio_one_row_is_insufficient():
    df = pd.DataFrame({"A": [0.01], "B": [0.02]})
    result = optimize_portfolio(df)
    assert result["status"] == "error"
    assert result["code"] == "INSUFFICIENT_DATA"
    msg = result.get("error") or result.get("message", "")
    assert "Need at least two complete return rows." in msg


def test_portfolio_nan_rows():
    df = pd.DataFrame({
        "A": [0.01, np.nan, 0.03],
        "B": [0.02, 0.01, 0.04],
    })
    result = optimize_portfolio(df)
    assert result["status"] == "ok", result
    assert "Dropped 1 return rows with a missing value" in result["flags"]


def test_risk_free_rate_null_is_zero():
    np.random.seed(42)
    returns = pd.DataFrame({
        "AAPL": np.random.normal(0.01, 0.02, 100),
        "MSFT": np.random.normal(0.008, 0.015, 100),
        "GOOG": np.random.normal(0.012, 0.025, 100),
    })
    res_none = run_optimize({
        "helper": "optimize_portfolio",
        "params": {"returns_col": ["AAPL", "MSFT", "GOOG"], "risk_free_rate": None},
    }, returns)
    res_zero = run_optimize({
        "helper": "optimize_portfolio",
        "params": {"returns_col": ["AAPL", "MSFT", "GOOG"], "risk_free_rate": 0},
    }, returns)
    assert res_none["status"] == "ok"
    assert res_zero["status"] == "ok"
    assert res_none["tables"][0]["rows"] == res_zero["tables"][0]["rows"]


def test_lp_unknown_column():
    data = pd.DataFrame({"c": [1, 2], "a1": [3, 4], "b": [5, 6]})
    result = linear_programming(data, c_col="cost", a_cols=["a1"], b_col="b")
    assert result["status"] == "error"
    assert result["code"] == "UNKNOWN_COLUMN"
    msg = result.get("error") or result.get("message", "")
    assert "cost" in msg
    assert "a1" in msg


def test_lp_string_a_cols():
    data = pd.DataFrame({
        "c": [3, 2, 1],
        "a1": [1, 1, 1],
        "b": [10, 10, 10],
    })
    result = linear_programming(data, c_col="c", a_cols="a1", b_col="b", maximize=True)
    assert result["status"] == "ok", result
    assert abs(result["metrics"]["objective_value"] - 30.0) < 1e-6


def test_lp_maximize_false_string():
    data = pd.DataFrame({
        "c": [3, 2, 1],
        "a1": [1, 1, 1],
        "b": [10, 10, 10],
    })
    result = linear_programming(data, c_col="c", a_cols=["a1"], b_col="b", maximize="false")
    assert result["status"] == "ok", result
    assert abs(result["metrics"]["objective_value"] - 0.0) < 1e-6


def test_lp_per_variable_bounds():
    data = pd.DataFrame({
        "c": [3, 2],
        "a1": [1, 2],
        "b": [4, 4],
    })
    result = linear_programming(data, c_col="c", a_cols=["a1"], b_col="b", bounds=[[0, 1], [0, 1]], maximize=True)
    assert result["status"] == "ok", result


def test_scheduling_skips_worker_id():
    df = pd.DataFrame({
        "worker_id": [1, 2, 3],
        "t1": [10, 25, 15],
        "t2": [20, 12, 18],
    })
    result = solve_scheduling_problem(df)
    assert result["status"] == "ok", result
    table = result["tables"][0]
    cols = table["columns"]
    col_idx = cols.index("assigned_column")
    for row in table["rows"]:
        assert row[col_idx] in ["t1", "t2"]
    assert result["flags"] == [
        "Skipped column worker_id (looks like an id); pass the column list explicitly to include it.",
        "1 rows were not assigned because there are more rows than columns",
    ]


def test_scheduling_unassigned_rows():
    df = pd.DataFrame({
        "t1": [10, 20, 30],
        "t2": [15, 25, 35],
    })
    result = solve_scheduling_problem(df, cost_cols=["t1", "t2"])
    assert result["status"] == "ok", result
    assert result["metrics"]["unassigned_rows"] == 1
    assert result["metrics"]["unassigned_columns"] == 0
    assert any("1 rows were not assigned" in f for f in result["flags"])


def test_scheduling_unassigned_columns():
    df = pd.DataFrame({
        "t1": [1, 10],
        "t2": [10, 1],
        "t3": [100, 100],
    })
    result = solve_scheduling_problem(df, cost_cols=["t1", "t2", "t3"])
    assert result["status"] == "ok", result
    assert result["metrics"]["total_cost"] == 2
    assert result["metrics"]["assignments"] == 2
    assert result["metrics"]["unassigned_rows"] == 0
    assert result["metrics"]["unassigned_columns"] == 1
    assert result["flags"] == ["1 column was not assigned because there are more columns than rows"]



def test_string_returns_col_is_not_characters():
    df = pd.DataFrame({
        "AAPL": [0.01, 0.02, 0.03],
        "MSFT": [0.02, 0.03, 0.04],
    })
    result = optimize_portfolio(df, returns_col="AAPL")
    assert result["status"] == "error"
    assert result["code"] == "INSUFFICIENT_DATA"


def test_auto_numeric_keeps_runtime_update_consolidated():
    from plugin.scripting.venv.coerce import auto_numeric

    df = pd.DataFrame({
        "Runtime": [3.0, 1.0, 2.0],
        "Update": [5.0, 2.0, 4.0],
        "Consolidated": [10.0, 8.0, 9.0],
        "Amount": [100.0, 50.0, 75.0],
        "Date": [45292.0, 45293.0, 45294.0],
    })
    res = auto_numeric(df, None)
    assert "Runtime" in res
    assert "Update" in res
    assert "Consolidated" in res
    assert "Amount" in res
    assert "Date" not in res


def test_portfolio_flags_skipped_date_and_id_columns():
    df = pd.DataFrame({
        "Date": [45292.0, 45293.0, 45294.0],
        "worker_id": [1, 2, 3],
        "A": [0.01, 0.02, 0.03],
        "B": [0.02, 0.01, 0.04],
    })
    result = optimize_portfolio(df)
    assert result["status"] == "ok", result
    assert result["flags"] == [
        "Skipped column Date (looks like a date); pass the column list explicitly to include it.",
        "Skipped column worker_id (looks like an id); pass the column list explicitly to include it.",
    ]
    table = result["tables"][0]
    assert [row[0] for row in table["rows"]] == ["A", "B"]


def test_explicit_column_list_includes_date_and_emits_no_skip_flag():
    df = pd.DataFrame({
        "Date": [45292.0, 45293.0, 45294.0],
        "A": [0.01, 0.02, 0.03],
        "B": [0.02, 0.01, 0.04],
    })
    result = optimize_portfolio(df, returns_col=["Date", "A", "B"])
    assert result["status"] == "ok", result
    table = result["tables"][0]
    assert [row[0] for row in table["rows"]] == ["Date", "A", "B"]
    assert not any(f.startswith("Skipped column") for f in result.get("flags", []))


def test_skipped_columns_are_on_the_insufficient_data_error():
    df = pd.DataFrame({
        "Date": [45292.0, 45293.0, 45294.0],
        "worker_id": [1, 2, 3],
    })
    res_port = optimize_portfolio(df)
    assert res_port["status"] == "error"
    assert res_port["code"] == "INSUFFICIENT_DATA"
    assert res_port["message"] == "Need at least two numeric columns (assets)."
    assert res_port["flags"] == [
        "Skipped column Date (looks like a date); pass the column list explicitly to include it.",
        "Skipped column worker_id (looks like an id); pass the column list explicitly to include it.",
    ]

    df_sched = pd.DataFrame({"worker_id": [1, 2, 3]})
    res_sched = solve_scheduling_problem(df_sched)
    assert res_sched["status"] == "error"
    assert res_sched["code"] == "INSUFFICIENT_DATA"
    assert res_sched["message"] == "Need numeric columns for cost matrix."
    assert res_sched["flags"] == [
        "Skipped column worker_id (looks like an id); pass the column list explicitly to include it.",
    ]


def test_auto_numeric_integer_labels_do_not_key_error():
    from plugin.scripting.venv.coerce import auto_numeric

    df = pd.DataFrame({0: [0.01, 0.02, -0.01], 1: [0.03, -0.02, 0.01]})
    assert auto_numeric(df, None) == [0, 1]
    result = optimize_portfolio(df)
    assert result["status"] == "ok", result
    assert [row[0] for row in result["tables"][0]["rows"]] == [0, 1]
    assert "flags" not in result


def test_linear_programming_rejects_duplicate_columns():
    data = pd.DataFrame({
        "c": [3, 2, 1],
        "a1": [1, 1, 1],
        "b": [10, 10, 10],
    })
    cases = [
        ({"c_col": "c", "b_col": "b", "a_cols": ["c"]}, "c"),
        ({"c_col": "c", "b_col": "c", "a_cols": ["a1"]}, "c"),
        ({"c_col": "c", "b_col": "b", "a_cols": ["a1", "a1"]}, "a1"),
        ({"c_col": "c", "b_col": "b", "a_cols": ["a1", "b"]}, "b"),
    ]
    for params, expected_repeat in cases:
        result = linear_programming(data, **params)
        assert result["status"] == "error"
        assert result["code"] == "INVALID_PARAM"
        assert result["message"] == f"c_col, b_col, and a_cols must name distinct columns; repeated: {expected_repeat}"


def test_optimize_facade_does_not_import_client_at_module_scope():
    from pathlib import Path

    from tests.harness.import_guards import assert_no_toplevel_import

    facade_path = Path(__file__).resolve().parents[2] / "plugin" / "scripting" / "optimize.py"
    assert_no_toplevel_import(
        facade_path,
        {
            "plugin.scripting.client",
            "plugin.scripting.trusted_rpc",
            "plugin.scripting.venv_worker",
        },
    )


def test_optimize_facade_import_does_not_load_host_worker():
    import os
    import subprocess
    import sys
    from pathlib import Path

    repo_root = str(Path(__file__).resolve().parents[2])
    env = dict(os.environ)
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{repo_root}:{existing_pp}" if existing_pp else repo_root

    child_code = (
        "import sys\n"
        "import plugin.scripting.optimize as host\n"
        "forbidden = [\n"
        "    'plugin.scripting.client',\n"
        "    'plugin.scripting.trusted_rpc',\n"
        "    'plugin.scripting.venv_worker',\n"
        "    'plugin.framework.config',\n"
        "    'plugin.framework.worker_pool',\n"
        "    'plugin.framework.thread_guard',\n"
        "    'plugin.scripting.sandbox',\n"
        "    'plugin.scripting.sandbox_imports',\n"
        "    'plugin.contrib.compiled_python_executor.policy',\n"
        "]\n"
        "loaded = [m for m in forbidden if m in sys.modules]\n"
        "if loaded:\n"
        "    sys.stderr.write(f'Forbidden modules loaded after import: {loaded}\\n')\n"
        "    sys.exit(1)\n"
        "_ = host.linear_programming\n"
        "loaded_after_access = [m for m in forbidden if m in sys.modules]\n"
        "if loaded_after_access:\n"
        "    sys.stderr.write(f'Forbidden modules loaded after attribute access: {loaded_after_access}\\n')\n"
        "    sys.exit(1)\n"
        "from plugin.framework.errors import ToolExecutionError\n"
        "from plugin.scripting.helper_domain import run_domain\n"
        "try:\n"
        "    run_domain('optimize', None, None, helper='not-a-helper')\n"
        "    sys.stderr.write('Expected ToolExecutionError not raised\\n')\n"
        "    sys.exit(1)\n"
        "except ToolExecutionError as exc:\n"
        "    if 'not-a-helper' not in str(exc):\n"
        "        sys.stderr.write(f'Unexpected error message: {exc}\\n')\n"
        "        sys.exit(1)\n"
        "loaded_after_call = [\n"
        "    m for m in (\n"
        "        'plugin.scripting.client',\n"
        "        'plugin.scripting.trusted_rpc',\n"
        "        'plugin.scripting.venv_worker',\n"
        "        'plugin.framework.config',\n"
        "        'plugin.framework.worker_pool',\n"
        "        'plugin.scripting.sandbox',\n"
        "        'plugin.scripting.sandbox_imports',\n"
        "        'plugin.contrib.compiled_python_executor.policy',\n"
        "        'plugin.calc.calc_addin_data',\n"
        "        'plugin.calc.inspector',\n"
        "        'plugin.calc.calc_utils',\n"
        "    ) if m in sys.modules\n"
        "]\n"
        "if loaded_after_call:\n"
        "    sys.stderr.write(f'Forbidden modules loaded after run_domain: {loaded_after_call}\\n')\n"
        "    sys.exit(1)\n"
        "sys.exit(0)\n"
    )

    proc = subprocess.run(
        [sys.executable, "-c", child_code],
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, f"Child failed (stdout={proc.stdout}, stderr={proc.stderr})"


def test_lp_per_variable_bounds_follow_dropped_row():
    data = pd.DataFrame({
        "c": ["bad", 2, 1],
        "a1": [1, 1, 1],
        "b": [10, 10, 10],
    })
    res = linear_programming(
        data,
        c_col="c",
        a_cols=["a1"],
        b_col="b",
        maximize=True,
        bounds=[[0, 0], [0, 2], [0, 2]],
    )
    assert res["status"] == "ok", res
    assert abs(res["metrics"]["objective_value"] - 6.0) < 1e-6

    good_data = pd.DataFrame({
        "c": [3, 2, 1],
        "a1": [1, 1, 1],
        "b": [10, 10, 10],
    })
    res_good = linear_programming(
        good_data,
        c_col="c",
        a_cols=["a1"],
        b_col="b",
        maximize=True,
        bounds=[[0, 0], [0, 2], [0, 2]],
    )
    assert res_good["status"] == "ok", res_good


def test_portfolio_rejects_infeasible_target():
    returns = pd.DataFrame({
        "A": [0.01, 0.02, 0.03],
        "B": [0.02, 0.01, 0.04],
    })
    res = optimize_portfolio(returns, returns_col=["A", "B"], target_return=0.5)
    assert res["status"] == "error"
    assert res["code"] == "INFEASIBLE_TARGET"
    assert res["details"]["max_mean_return"] < 0.5
    assert "outside the achievable long-only range" in res["message"]


def test_portfolio_target_return_is_reached():
    returns = pd.DataFrame({
        "A": [0.01, -0.01, 0.01, -0.01],
        "B": [0.06, 0.04, 0.07, 0.03],
        "C": [0.11, 0.09, 0.13, 0.07],
    })
    res = optimize_portfolio(returns, returns_col=["A", "B", "C"], target_return=0.09)
    assert res["status"] == "ok", res
    assert abs(res["metrics"]["expected_return"] - 0.09) < 1e-6
    table = res["tables"][0]
    weights = [row[1] for row in table["rows"]]
    assert abs(sum(weights) - 1.0) < 1e-3


def test_run_optimize_rejects_unknown_param():
    df = pd.DataFrame({"A": [0.01, 0.02, 0.03], "B": [0.02, 0.01, 0.04]})
    res = run_optimize({"helper": "optimize_portfolio", "params": {"return_col": ["A", "B"]}}, df)
    assert res["status"] == "error"
    assert res["code"] == "INVALID_PARAM"
    assert "return_col" in res["message"]

    valid_res = run_optimize({"helper": "optimize_portfolio", "params": {"returns_col": ["A", "B"]}}, df)
    assert valid_res["status"] == "ok", valid_res


def test_linear_programming_strips_column_names():
    data = pd.DataFrame({
        "c": [3, 2, 1],
        "a1": [1, 1, 1],
        "b": [10, 10, 10],
    })
    result = linear_programming(data, c_col=" c ", a_cols=[" a1 "], b_col=" b ", maximize=True)
    assert result["status"] == "ok", result
    assert abs(result["metrics"]["objective_value"] - 30.0) < 1e-6


def test_linear_programming_reports_infeasible():
    data = pd.DataFrame({
        "c": [1.0],
        "a1": [1.0],
        "b": [-1.0],
    })
    result = linear_programming(data, c_col="c", a_cols=["a1"], b_col="b")
    assert result["status"] == "error"
    assert result["code"] == "INFEASIBLE"
    assert result["details"]["solver_status"] == 2


def test_optimize_missing_scipy_is_missing_package(monkeypatch):
    monkeypatch.setitem(sys.modules, "scipy", None)
    monkeypatch.setitem(sys.modules, "scipy.optimize", None)
    data = pd.DataFrame({
        "c": [1.0, 2.0],
        "a1": [1.0, 1.0],
        "b": [10.0, 10.0],
    })
    result = linear_programming(data, c_col="c", a_cols=["a1"], b_col="b")
    assert result["status"] == "error"
    assert result["code"] == "MISSING_PACKAGE"
    assert "scipy" in result["message"]


def test_lp_solution_table_keeps_60_rows():
    data = pd.DataFrame({
        "c": [1.0] * 60,
        "a1": [1.0] * 60,
        "b": [1000.0] * 60,
    })
    res = linear_programming(data, c_col="c", a_cols=["a1"], b_col="b", maximize=True)
    assert res["status"] == "ok", res
    assert len(res["tables"][0]["rows"]) == 60
    assert res["tables"][0]["truncated"] is False


def test_lp_solution_table_caps_at_200():
    data = pd.DataFrame({
        "c": [1.0] * 250,
        "a1": [1.0] * 250,
        "b": [1000.0] * 250,
    })
    res = linear_programming(data, c_col="c", a_cols=["a1"], b_col="b", maximize=True)
    assert res["status"] == "ok", res
    assert len(res["tables"][0]["rows"]) == 200
    assert res["tables"][0]["truncated"] is True
    assert res["tables"][0]["total_rows"] == 250


_LP_GRID = [["c", "a1", "b"], [1, 1, 4], [2, 1, 4]]
_PIN_GRID = [["Region", "Sales", "Units"], ["N", 10, 1], ["S", 20, 2], ["E", 30, 3], ["W", 40, 4]]


@pytest.mark.parametrize(
    ("call", "expected_code", "expected_message", "expected_helper"),
    [
        (
            lambda: linear_programming(_LP_GRID, c_col="c", a_cols=["a1"], b_col="b", bounds="x"),
            "INVALID_PARAM",
            "bounds must be one [low, high] pair or a list of one pair per variable",
            "linear_programming",
        ),
        (
            lambda: linear_programming(_LP_GRID, c_col="c", a_cols=["a1"], b_col="b", maximize="maybe"),
            "INVALID_PARAM",
            "maximize must be a boolean, got 'maybe'",
            "linear_programming",
        ),
        (
            lambda: optimize_portfolio(_PIN_GRID, returns_col=["Nope"]),
            "UNKNOWN_COLUMN",
            "Unknown columns: Nope",
            "optimize_portfolio",
        ),
        (
            lambda: solve_scheduling_problem(_PIN_GRID, cost_cols=5),
            "INVALID_PARAM",
            "cost_cols must be a column list, got 5",
            "solve_scheduling_problem",
        ),
    ],
)
def test_optimize_helper_errors_keep_code_message_helper(
    call,
    expected_code: str,
    expected_message: str,
    expected_helper: str,
):
    assert call() == {
        "status": "error",
        "code": expected_code,
        "message": expected_message,
        "helper": expected_helper,
    }


def test_duplicate_selected_columns_rejected_by_optimizers():
    sched_df = pd.DataFrame([[1, 0, 100], [2, 0, 100]], columns=["x", "x", "y"])
    sched_res = solve_scheduling_problem(sched_df)
    assert sched_res["status"] == "error"
    assert sched_res["code"] == "INVALID_PARAM"

    port_df = pd.DataFrame([[1, 5, 3], [2, 4, 1], [3, 9, 9]], columns=["x", "x", "y"])
    port_res = optimize_portfolio(port_df)
    assert port_res["status"] == "error"
    assert port_res["code"] == "INVALID_PARAM"


def test_duplicate_unselected_columns_do_not_block_scheduling():
    df = pd.DataFrame(
        [["a", "b", 10, 20], ["c", "d", 30, 5]],
        columns=["name", "name", "c1", "c2"],
    )
    res = solve_scheduling_problem(df, cost_cols=["c1", "c2"])
    assert res["status"] == "ok", res


def test_portfolio_error_keeps_skip_and_drop_flags():
    df = pd.DataFrame(
        {
            "id": [1, 2, 3, 4],
            "A": [0.01, np.nan, np.nan, np.nan],
            "B": [0.02, 0.03, np.nan, np.nan],
        }
    )
    result = optimize_portfolio(df)
    assert result["status"] == "error"
    assert result["code"] == "INSUFFICIENT_DATA"
    flags = result.get("flags", [])
    assert any("Skipped column id" in f for f in flags)
    assert any("Dropped 3 return rows" in f for f in flags)


def test_scheduling_error_keeps_skip_flags():
    df = pd.DataFrame(
        {
            "id": [1, 2, 3],
            "task1": [np.nan, np.nan, np.nan],
        }
    )
    result = solve_scheduling_problem(df)
    assert result["status"] == "error"
    assert result["code"] == "INSUFFICIENT_DATA"
    flags = result.get("flags", [])
    assert any("Skipped column id" in f for f in flags)


@pytest.mark.parametrize("helper_kind", ["portfolio", "scheduling"])
def test_duplicate_column_names_are_invalid(helper_kind: str):
    if helper_kind == "portfolio":
        df_req = pd.DataFrame({"A": [0.01, 0.02, 0.03], "B": [0.02, 0.01, 0.04]})
        res_req = optimize_portfolio(df_req, returns_col=["A", "A", "B"])
        df_dup = pd.DataFrame([[0.01, 0.02, 0.03], [0.02, 0.01, 0.04]], columns=["A", "A", "B"])
        res_dup = optimize_portfolio(df_dup)
    else:
        df_req = pd.DataFrame({"t1": [1.0, 2.0], "t2": [2.0, 1.0]})
        res_req = solve_scheduling_problem(df_req, cost_cols=["t1", "t1"])
        df_dup = pd.DataFrame([[1.5, 2.0], [2.0, 1.5]], columns=["t1", "t1"])
        res_dup = solve_scheduling_problem(df_dup)

    for res in (res_req, res_dup):
        assert res["status"] == "error"
        assert res["code"] == "INVALID_PARAM"
        assert "Duplicate column names:" in res["message"]
