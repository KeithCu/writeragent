# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for host-provided sandbox bindings (e.g. selected image bytes)."""

from __future__ import annotations

import decimal
import io
import json
import logging
import os
import pathlib
import subprocess
import sys
import threading
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from fractions import Fraction
from time import sleep
from typing import Any, cast
from unittest.mock import patch

import pytest

from plugin.framework.ipc import read_pickle_frame, write_pickle_frame
from plugin.scripting.payload_codec import find_image_payloads, host_unpack_data, is_image_payload
from plugin.contrib.compiled_python_executor.policy import build_sandbox_policy
from plugin.scripting.venv import venv_sandbox as vs
from plugin.scripting.venv.script_runner import RUNNER
from plugin.scripting.venv.venv_sandbox import (
    reset_sandbox_session,
    serialize_result,
)
from tests.scripting.sandbox_support import refuse_sigalrm, sandbox_run


@pytest.mark.parametrize(
    ("code", "label"),
    [
        ("raise SystemExit(3)", "SystemExit"),
        ("raise KeyboardInterrupt", "KeyboardInterrupt"),
        ("raise GeneratorExit()", "GeneratorExit"),
        ("import sys\nsys.exit()", "SystemExit"),
    ],
)
def test_user_base_exception_does_not_drop_the_shared_session(code: str, label: str):
    """SystemExit and KeyboardInterrupt must stay in the cell.

    SystemExit and KeyboardInterrupt are BaseException, not Exception.
    The sandbox must treat them like other user aborts: return an error
    frame, keep the worker alive, and preserve the shared session.
    """
    sid = f"calc:base-exception-{label}"
    try:
        first = sandbox_run("result = 7", session_id=sid, timeout_sec=8)
        assert first["status"] == "ok", first
        assert first["result"] == 7
        blown = sandbox_run(code, session_id=sid, timeout_sec=8)
        assert blown["status"] == "error", blown
        assert label in blown.get("traceback", "")
        # sys.exit() has no text of its own.
        assert blown["message"].startswith(f"{label}: ")
        assert blown.get("code") != "USER_STOPPED"
        again = sandbox_run("result = result + 1", session_id=sid, timeout_sec=8)
        assert again["status"] == "ok", again
        assert again["result"] == 8
    finally:
        reset_sandbox_session(sid)


@pytest.mark.parametrize("failure", ["ValueError('x')", "SystemExit(3)"])
def test_exception_whose_text_fails_still_restores_result(failure: str, fresh_sandbox_sessions) -> None:
    sid = "calc:exception-text-fails"
    assert sandbox_run("result = 5", session_id=sid)["result"] == 5
    code = f"class E(BaseException):\n    def __str__(self): raise {failure}\nresult = 99\nraise E()"
    failed = sandbox_run(code, session_id=sid)
    assert failed["status"] == "error"
    assert failed["message"] == "E"
    assert sandbox_run("result", session_id=sid)["result"] == 5


def test_zero_dim_temporal_ndarray_matches_scalar():
    """0-d datetime64/timedelta64 must keep the dtype, not arr.item()'s raw int."""
    np = pytest.importorskip("numpy")

    raw_dt = np.array("2020-01-02T03:04:05", dtype="datetime64[ns]")
    scalar_dt = np.datetime64("2020-01-02T03:04:05", "ns")
    wire_dt = serialize_result(raw_dt)
    assert wire_dt == serialize_result(scalar_dt)
    assert isinstance(wire_dt, str)
    assert "2020-01-02" in wire_dt
    assert wire_dt != 1577934245000000000

    raw_ns = np.array(90, dtype="timedelta64[ns]")
    wire_ns = serialize_result(raw_ns)
    assert wire_ns == serialize_result(np.timedelta64(90, "ns"))
    assert wire_ns != 90
    assert wire_ns == 0.0

    raw_day = np.array(1, dtype="timedelta64[D]")
    assert serialize_result(raw_day) == serialize_result(np.timedelta64(1, "D"))
    assert serialize_result(raw_day) == 1.0


def test_user_stopped_ends_the_cell_even_if_the_script_catches_exception():
    """Stop during a wa.* call must not be a RuntimeError the script can swallow."""
    from plugin.framework.ipc import UserStopped

    def boom() -> None:
        raise UserStopped("Stopped by user.")

    code = "try:\n    boom()\n    result = 'kept going'\nexcept Exception:\n    result = 'caught'\n"
    out = sandbox_run(code, bindings={"boom": boom}, timeout_sec=5)
    assert out["status"] == "error"
    assert out["code"] == "USER_STOPPED"
    assert "Stopped by user" in out["message"]
    assert out.get("result") != "caught"


def test_timeout_fallback_keeps_sandbox_session_context(monkeypatch: pytest.MonkeyPatch):
    """Windows / non-main timeout thread must still see the workbook session."""
    from plugin.scripting.venv.venv_sandbox import current_sandbox_run

    refuse_sigalrm(monkeypatch)
    seen: dict[str, object] = {}

    def probe() -> int:
        run = current_sandbox_run()
        seen["sid"] = run.session_id
        seen["active"] = run.active
        return 1

    isolated = sandbox_run("result = probe()", bindings={"probe": probe}, timeout_sec=8)
    assert isolated["status"] == "ok", isolated
    assert seen["sid"] is None
    assert seen["active"] is True

    sid = "calc:file:///timeout-fallback-workbook"
    try:
        shared = sandbox_run(
            "result = probe()",
            bindings={"probe": probe},
            session_id=sid,
            timeout_sec=8,
        )
        assert shared["status"] == "ok", shared
        assert seen["sid"] == sid
        assert seen["active"] is True
    finally:
        reset_sandbox_session(sid)


def test_timed_out_cell_that_ends_late_leaves_the_prior_result(monkeypatch: pytest.MonkeyPatch, fresh_sandbox_sessions) -> None:
    """On the fallback thread, the assignment that was running at the time limit still completes; the next cell must not see it."""
    refuse_sigalrm(monkeypatch)
    sid = "calc:late-result"
    assert sandbox_run("result = 7", session_id=sid)["result"] == 7
    late = sandbox_run("import time\nresult = time.sleep(1.5)", session_id=sid, timeout_sec=1)
    assert late["code"] == "EXECUTION_TIMEOUT"
    assert sandbox_run("result", session_id=sid)["result"] == 7


@pytest.mark.nightly
def test_figure_a_timed_out_cell_opens_late_is_not_the_next_cells_value(monkeypatch: pytest.MonkeyPatch, fresh_sandbox_sessions) -> None:
    """pyplot is shared by every session, so a figure left open would be what another workbook's cell returns."""
    plt = pytest.importorskip("matplotlib.pyplot")
    refuse_sigalrm(monkeypatch)

    def slow_plot() -> None:
        sleep(1.5)
        plt.figure().add_subplot()

    late = sandbox_run("slow_plot()", bindings={"slow_plot": slow_plot}, session_id="calc:late-figure", timeout_sec=1)
    assert late["code"] == "EXECUTION_TIMEOUT"
    assert sandbox_run("x = 5", session_id="calc:other-book")["result"] == 5


def test_run_sandboxed_code_injects_bindings():
    code = "result = image"
    out = sandbox_run(code, bindings={"image": b"png-bytes"})
    assert out["status"] == "ok"
    assert out["result"] == b"png-bytes"


def test_run_sandboxed_code_puts_the_document_settings_in_force():
    code = "result = calc.year(0)"
    assert sandbox_run(code, calc_settings={"null_date": [1904, 1, 1]})["result"] == 1904
    assert sandbox_run(code)["result"] == 1899


def test_init_snapshot_reruns_under_other_document_settings():
    """An init value computed from the settings is not reused by a call with other settings."""
    init = {"init_script": "BASE = calc.year(0)", "init_session_id": "isolated:settings-init:init"}
    code = "result = BASE"
    assert sandbox_run(code, calc_settings={"null_date": [1904, 1, 1]}, **init)["result"] == 1904
    assert sandbox_run(code, **init)["result"] == 1899


def test_scalar_dates_and_numbers_round_trip_host_unpickle():
    cases = [
        (date(2026, 8, 13), "2026-08-13"),
        (datetime(2026, 8, 13, 14, 30), "2026-08-13T14:30:00"),
        (time(14, 30), "14:30:00"),
        (timedelta(days=1, hours=12), 1.5),
        (Decimal("1.25"), 1.25),
        (Fraction(1, 4), 0.25),
        (range(3), [0, 1, 2]),
        ([date(2026, 1, 1), date(2026, 1, 2)], ["2026-01-01", "2026-01-02"]),
    ]
    for value, expected in cases:
        wire = serialize_result(value)
        buf = io.BytesIO()
        write_pickle_frame(buf, {"status": "ok", "result": wire})
        buf.seek(0)
        unpacked = read_pickle_frame(buf, require_dict=True)
        assert unpacked is not None
        assert host_unpack_data(unpacked["result"]) == expected


def test_pandas_timestamp_round_trips_as_iso():
    pd = pytest.importorskip("pandas")
    wire = serialize_result(pd.Timestamp("2026-08-13 14:30"))
    buf = io.BytesIO()
    write_pickle_frame(buf, {"status": "ok", "result": wire})
    buf.seek(0)
    unpacked = read_pickle_frame(buf, require_dict=True)
    assert unpacked is not None
    assert host_unpack_data(unpacked["result"]) == "2026-08-13T14:30:00"


def test_serialize_nested_dataframe_and_figure():
    """Nested containers must take the custom serialize path, not child_pack."""
    pd = pytest.importorskip("pandas")
    matplotlib = pytest.importorskip("matplotlib")
    # pyplot's default backend is Qt here and aborts without a display.
    matplotlib.use("Agg", force=True)
    from matplotlib.figure import Figure

    from plugin.scripting.payload_codec import is_dataframe_payload

    df1 = pd.DataFrame({"a": [1]})
    df2 = pd.DataFrame({"b": [2]})
    sheets = serialize_result({"sheets": [df1, df2]})
    assert is_dataframe_payload(sheets["sheets"][0])
    assert is_dataframe_payload(sheets["sheets"][1])
    assert sheets["sheets"][0]["columns"] == ["a"]

    fig = Figure()
    fig.add_subplot(111).plot([1, 2])
    wrapped = serialize_result([{"stats": df1, "plot": fig}])
    assert is_dataframe_payload(wrapped[0]["stats"])
    assert wrapped[0]["plot"]["__wa_payload__"] == "image"


def test_cell_scoped_dir_does_not_leak_into_unbound_execute(tmp_path):
    """A shared executor must not treat a previous cell's scoped_dir as the host folder."""
    (tmp_path / "a.csv").write_text("val\n5\n", encoding="utf-8")
    sid = "calc:scoped-dir-leak"
    try:
        first = sandbox_run(
            "scoped_dir = '/tmp/not-the-host'\n"
            "df = query_folder_df('SELECT val FROM a', ['a.csv'])\n"
            "result = int(df.iloc[0, 0])",
            bindings={"scoped_dir": str(tmp_path)},
            session_id=sid,
            timeout_sec=10,
        )
        assert first["status"] == "ok", first
        assert first["result"] == 5

        # The executor wraps SqlError in InterpreterError and drops .code.
        # Re-raise the code so the error frame is the no-folder refusal.
        second = sandbox_run(
            "try:\n"
            "    query_folder_df('SELECT val FROM a', ['a.csv'])\n"
            "except Exception as exc:\n"
            "    raise RuntimeError(exc.code)\n",
            session_id=sid,
            timeout_sec=10,
        )
        assert second["status"] == "error", second
        assert "MISSING_SCOPED_DIR" in second["message"]

        leaked = sandbox_run("result = scoped_dir", session_id=sid, timeout_sec=10)
        assert leaked["status"] == "error", leaked
    finally:
        reset_sandbox_session(sid)


def test_unknown_result_type_stays_in_the_child():
    class Weird:
        pass

    with pytest.raises(ValueError, match="A cell can't show .*Weird"):
        serialize_result(Weird())


def test_serialize_result_dict_key_collision_raises():
    """Stringifying keys must not drop a value when 1 and "1" share a wire key."""
    with pytest.raises(ValueError, match="collide"):
        serialize_result({1: "a", "1": "b"})
    assert serialize_result({1: "a"}) == {"1": "a"}


def test_serialize_result_custom_dict_key_collision_raises():
    np = pytest.importorskip("numpy")
    with pytest.raises(ValueError, match="collide"):
        serialize_result({1: np.arange(3), "1": "b"})


def test_optional_module_skips_partially_initialized_module(monkeypatch: pytest.MonkeyPatch):
    import importlib.machinery
    import sys
    import types

    from plugin.scripting.venv import optional_import

    name = "writeragent_test_partial_mod"
    mod = types.ModuleType(name)
    spec = importlib.machinery.ModuleSpec(name, loader=None)
    setattr(spec, "_initializing", True)
    mod.__spec__ = spec
    monkeypatch.setitem(sys.modules, name, mod)
    assert optional_import.optional_module(name) is None


def test_serialize_result_rejects_self_referential_list():
    items: list[object] = []
    items.append(items)
    with pytest.raises(ValueError, match="contains itself"):
        serialize_result(items)


def test_serialize_result_rejects_self_referential_list_with_dataframe():
    pd = pytest.importorskip("pandas")
    items: list[object] = [pd.DataFrame({"a": [1]})]
    items.append(items)
    with pytest.raises(ValueError, match="contains itself"):
        serialize_result(items)


def test_serialize_result_rejects_self_referential_dict_with_dataframe():
    pd = pytest.importorskip("pandas")
    d: dict[str, object] = {"df": pd.DataFrame({"a": [1]})}
    d["self"] = d
    with pytest.raises(ValueError, match="contains itself"):
        serialize_result(d)


def test_serialize_result_allows_shared_sublist_with_dataframe():
    from plugin.scripting.payload_codec import is_dataframe_payload

    pd = pytest.importorskip("pandas")
    shared = [pd.DataFrame({"a": [1]})]
    res = serialize_result([shared, shared])
    assert is_dataframe_payload(res[0][0])
    assert is_dataframe_payload(res[1][0])


def test_serialize_result_rejects_deep_nesting():
    obj: list[object] = []
    cursor = obj
    for unused in range(80):
        nxt: list[object] = []
        cursor.append(nxt)
        cursor = nxt
    with pytest.raises(ValueError, match="too deeply nested"):
        serialize_result(obj)


def test_serialize_result_allows_shared_sublist():
    from plugin.scripting.venv.to_wire import to_wire

    shared = [1]
    assert to_wire([shared, shared]) == [[1], [1]]


def test_serialize_result_set_of_range_falls_back_to_list():
    """range coerces to a list, which cannot live inside a set.

    A set containing range must coerce to a list wire value. Otherwise the
    comprehension raises TypeError and a successful result becomes an error
    frame.
    """
    assert serialize_result({1}) == {1}
    assert serialize_result(frozenset({1})) == frozenset({1})
    assert serialize_result({range(3)}) == [[0, 1, 2]]
    assert serialize_result(frozenset({range(2)})) == [[0, 1]]


def test_clongdouble_scalar_names_the_type():
    np = pytest.importorskip("numpy")
    with pytest.raises(ValueError, match=r"clongdouble.*builtin complex"):
        serialize_result(np.clongdouble(1 + 2j))


def test_class_statement_result_is_none():
    res1 = sandbox_run("class Foo:\n    pass", timeout_sec=8)
    assert res1["status"] == "ok", res1
    assert res1["result"] is None

    res2 = sandbox_run("class Foo:\n    pass\nresult = Foo", timeout_sec=8)
    assert res2["status"] == "ok", res2
    assert res2["result"] is None


def test_instance_result_errors_and_keeps_stdout():
    res = sandbox_run(
        'print("hello world")\nclass Box:\n    pass\nbox = Box()\n',
        timeout_sec=8,
    )
    assert res["status"] == "error", res
    assert "A cell can't show" in res.get("message", "")
    assert res.get("stdout") == "hello world\n"


def test_system_exit_keeps_stdout():
    res = sandbox_run('print("hi")\nraise SystemExit(1)', timeout_sec=8)
    assert res["status"] == "error", res
    assert res.get("stdout") == "hi\n"


def test_module_expression_still_cannot_cross():
    res = sandbox_run("import math\nresult = math", timeout_sec=8)
    assert res["status"] == "error", res
    assert "A cell can't show" in res.get("message", "")


def test_timedelta64_without_pandas_is_fractional_days(monkeypatch: pytest.MonkeyPatch) -> None:
    np = pytest.importorskip("numpy")
    import datetime

    from plugin.scripting.venv import optional_import as oi

    real_opt = oi.optional_module

    def fake_opt(name: str) -> Any:
        if name == "pandas":
            return None
        return real_opt(name)

    monkeypatch.setattr(oi, "optional_module", fake_opt)

    assert vs.serialize_result(np.timedelta64(90, "ns")) == 0.0
    assert vs.serialize_result(np.array(90, dtype="timedelta64[ns]")) == 0.0
    assert vs.serialize_result(np.timedelta64(500, "ns")) == 0.0
    assert vs.serialize_result(np.timedelta64(1500, "ns")) == (
        datetime.timedelta(microseconds=1500 / 1000).total_seconds() / 86400.0
    )
    assert vs.serialize_result(np.timedelta64(-1500, "ns")) == (
        datetime.timedelta(microseconds=-1500 / 1000).total_seconds() / 86400.0
    )
    assert vs.serialize_result(np.timedelta64(1, "D")) == 1.0
    assert vs.serialize_result(np.timedelta64(1, "Y")) == 365.2425
    assert vs.serialize_result(np.timedelta64(1, "M")) == 30.436875
    assert vs.serialize_result(np.timedelta64(90)) == 0.0
    assert vs.serialize_result(np.timedelta64(2, "ps")) == 0.0
    assert vs.serialize_result(np.timedelta64("NaT", "ns")) is None
    with pytest.raises(ValueError, match="pickle boundary"):
        vs.serialize_result(np.timedelta64(10**18, "D"))


def test_capture_closes_figures_when_figure_lookup_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys
    from plugin.scripting.venv import optional_import as oi
    from plugin.scripting.venv import venv_sandbox as vs

    closed: list[Any] = []

    class FakePyplot:
        @staticmethod
        def get_fignums() -> list[int]:
            return [1]

        @staticmethod
        def figure(num: int) -> Any:
            raise RuntimeError("backend gone")

        @staticmethod
        def close(arg: Any) -> None:
            closed.append(arg)

    def fake_opt(name: str) -> Any:
        if name == "matplotlib.pyplot":
            return FakePyplot
        return None

    monkeypatch.setattr(oi, "optional_module", fake_opt)
    monkeypatch.setitem(sys.modules, "matplotlib.pyplot", cast("Any", FakePyplot))

    with pytest.raises(RuntimeError, match="backend gone"):
        vs._capture_open_figures_payload()
    assert closed == ["all"]


def test_run_sandboxed_code_allows_future_and_collections_abc() -> None:
    res1 = sandbox_run("from __future__ import annotations\nresult = 1 + 1\n")
    assert res1["status"] == "ok"
    assert res1["result"] == 2

    res2 = sandbox_run("from collections.abc import Mapping\nresult = issubclass(dict, Mapping)\n")
    assert res2["status"] == "ok"
    assert res2["result"] is True


def test_unpickleable_init_result_closes_open_figures(fresh_sandbox_sessions) -> None:
    pytest.importorskip("matplotlib")
    import matplotlib.pyplot as plt

    init_script = (
        "import matplotlib\n"
        "matplotlib.use('Agg')\n"
        "import matplotlib.pyplot as plt\n"
        "plt.plot([1, 2, 3])\n"
        "class Box:\n"
        "    pass\n"
        "Box()\n"
    )
    try:
        res = sandbox_run(
            "result = 5",
            session_id=None,
            init_script=init_script,
            init_session_id="isolated:fig-close:init",
            init_script_hash="h-fig-close",
        )
        assert res["status"] == "ok"
        assert res["result"] == 5
    finally:
        plt.close("all")


@pytest.mark.parametrize("tail", ["rows = Rows([1])", "import contextlib\nwith contextlib.nullcontext():\n    rows = Rows([1])"])
def test_init_value_is_not_converted(fresh_sandbox_sessions, tail: str) -> None:
    """Converting the value would run the script's ``__iter__`` on the first cell's time."""
    init_script = f"seen = []\nclass Rows(list):\n    def __iter__(self):\n        seen.append(1)\n        return iter([1])\n{tail}"
    res = sandbox_run("len(seen)", session_id="calc:init-value", init_script=init_script, init_session_id="calc:init-value:init")
    assert (res["status"], res["result"]) == ("ok", 0)


def test_init_executor_omits_cell_bindings(fresh_sandbox_sessions) -> None:
    res = sandbox_run(
        "result = 1",
        data=None,
        bindings={"scoped_dir": "/tmp/wa-init-ns"},
        session_id="calc:init-namespace",
        init_script="HELPER = 1",
        init_session_id="calc:init-namespace:init",
        init_script_hash="ns",
    )
    assert res["status"] == "ok"
    init_exec = fresh_sandbox_sessions.executor("calc:init-namespace:init")
    assert init_exec is not None
    init_state = init_exec.state
    assert init_state.get("HELPER") == 1
    for name in (
        "data",
        "ranges",
        "xl",
        "scoped_dir",
        "session_duckdb",
        "run_sql",
        "invalidate_session_tables",
    ):
        assert name not in init_state


def test_shared_init_import_session_duckdb_shares_catalog(fresh_sandbox_sessions) -> None:
    pytest.importorskip("duckdb")
    from plugin.framework.uno_bootstrap import register_alias_importer

    register_alias_importer()
    init_script = (
        "from writeragent.scripting.duckdb_sql import session_duckdb\n"
        "session_duckdb().execute('CREATE TABLE init_marker AS SELECT 11 AS n')\n"
        "HELPER = 3\n"
    )
    sid = "calc:init-duck"
    init_sid = f"{sid}:init"
    r1 = sandbox_run(
        "result = HELPER",
        session_id=sid,
        init_script=init_script,
        init_session_id=init_sid,
        init_script_hash="h",
    )
    assert r1["status"] == "ok"
    assert r1["result"] == 3

    r2 = sandbox_run(
        "result = session_duckdb().execute('SELECT n FROM init_marker').fetchone()[0]",
        session_id=sid,
        init_script=init_script,
        init_session_id=init_sid,
        init_script_hash="h",
    )
    assert r2["status"] == "ok"
    assert r2["result"] == 11


def test_isolated_init_import_session_duckdb_does_not_share_catalog(fresh_sandbox_sessions) -> None:
    pytest.importorskip("duckdb")
    from plugin.framework.uno_bootstrap import register_alias_importer

    register_alias_importer()
    init_script = (
        "from writeragent.scripting.duckdb_sql import session_duckdb\n"
        "session_duckdb().execute('CREATE TABLE init_marker AS SELECT 11 AS n')\n"
        "HELPER = 3\n"
    )
    r1 = sandbox_run(
        "result = HELPER",
        session_id=None,
        init_script=init_script,
        init_session_id="isolated:init-duck:init",
        init_script_hash="h2",
    )
    assert r1["status"] == "ok"
    assert r1["result"] == 3

    r2 = sandbox_run(
        "result = session_duckdb().execute('SELECT n FROM init_marker').fetchone()[0]",
        session_id=None,
        init_script=init_script,
        init_session_id="isolated:init-duck:init",
        init_script_hash="h2",
    )
    assert r2["status"] == "error"
    assert "init_marker" in str(r2.get("message", ""))


def test_init_result_lambda_is_not_seeded(fresh_sandbox_sessions) -> None:
    from plugin.scripting.venv.venv_sandbox import CellNamespace, _new_executor

    init_script = "def helper():\n    return 4\nresult = lambda: 99\n"
    init_sid = "isolated:skip-result:init"
    r1 = sandbox_run(
        "result = helper()",
        session_id=None,
        init_script=init_script,
        init_session_id=init_sid,
        init_script_hash="s",
    )
    assert r1["status"] == "ok"
    assert r1["result"] == 4

    exe = _new_executor(build_sandbox_policy())
    CellNamespace(exe).seed(init_sid, copy_values=True)
    assert cast("Any", exe.state["helper"])() == 4
    assert "result" not in exe.state
    assert "result" not in exe.custom_tools
    assert "helper" in exe.custom_tools

    check_code = (
        "try:\n"
        "    result()\n"
        "    result = 'present'\n"
        "except (NameError, Exception):\n"
        "    result = 'absent'\n"
    )
    r2 = sandbox_run(
        check_code,
        session_id=None,
        init_script=init_script,
        init_session_id=init_sid,
        init_script_hash="s",
    )
    assert r2["status"] == "ok"
    assert r2["result"] == "absent"


def test_isolated_init_lru_evicts_oldest_and_refreshes_on_reuse(
    fresh_sandbox_sessions,
) -> None:
    store = fresh_sandbox_sessions
    for i in range(33):
        r = sandbox_run(
            "result = 1",
            session_id=None,
            init_script=f"MARKER = {i}",
            init_session_id=f"isolated:{i}:init",
            init_script_hash=f"h{i}",
            timeout_sec=8,
        )
        assert r["status"] == "ok"

    assert store.executor("isolated:0:init") is None
    assert store.executor("isolated:32:init") is not None
    assert sum(store.executor(f"isolated:{i}:init") is not None for i in range(33)) == 32

    # Re-run i == 1 with the same script and hash "h1" (early return, LRU refresh)
    with patch.object(vs, "_run_on_executor", wraps=vs._run_on_executor) as patched_run:
        r_refresh = sandbox_run(
            "result = 1",
            session_id=None,
            init_script="MARKER = 1",
            init_session_id="isolated:1:init",
            init_script_hash="h1",
            timeout_sec=8,
        )
        assert r_refresh["status"] == "ok"
        assert patched_run.call_count == 1

    # Then one more id isolated:33:init with MARKER = 33 and hash "h33"
    r_33 = sandbox_run(
        "result = 1",
        session_id=None,
        init_script="MARKER = 33",
        init_session_id="isolated:33:init",
        init_script_hash="h33",
        timeout_sec=8,
    )
    assert r_33["status"] == "ok"

    assert store.executor("isolated:1:init") is not None
    assert store.executor("isolated:2:init") is None
    assert sum(store.executor(f"isolated:{i}:init") is not None for i in range(34)) == 32


@pytest.mark.nightly
def test_harness_calls_exit_on_abandoned_timeout(monkeypatch: pytest.MonkeyPatch, fresh_sandbox_sessions) -> None:
    """A script stuck in a call past its limit gets its timeout frame, then the process exits."""
    from plugin.framework.ipc import pack_pickle_frame, read_pickle_frame
    from plugin.scripting.host_tool_call import set_process_role
    import plugin.scripting.venv.worker_harness as harness

    exit_calls: list[int] = []
    monkeypatch.setattr(harness.os, "_exit", lambda code: exit_calls.append(code))
    monkeypatch.setattr(harness, "die_with_parent", lambda: None)
    monkeypatch.setattr(harness, "_init_logging", lambda: None)
    refuse_sigalrm(monkeypatch)

    sid = "calc:stuck-harness"
    release = threading.Event()
    before = set(threading.enumerate())
    executor, _created = vs.SESSIONS.get_or_create(sid, policy=build_sandbox_policy())
    executor.send_variables({"wait": release.wait})
    request = {"id": "req-timeout", "action": "execute", "session_id": sid, "code": "wait()", "timeout_sec": 1}
    stdout = io.BytesIO()
    monkeypatch.setattr(harness, "claim_ipc_stdin", lambda: io.BytesIO(pack_pickle_frame(request)))
    monkeypatch.setattr(harness, "claim_ipc_channel", lambda: stdout)

    try:
        harness.main()
    finally:
        release.set()
        for thread in set(threading.enumerate()) - before:
            thread.join(10)
        # main() sets the process role to worker; put it back so later tests run as host.
        set_process_role(None)

    assert exit_calls == [1]
    stdout.seek(0)
    ready = read_pickle_frame(stdout, require_dict=True)
    assert ready is not None and ready.get("status") == "ready"
    started = read_pickle_frame(stdout, require_dict=True)
    assert started == {"type": "exec_started", "id": "req-timeout"}
    err_frame = read_pickle_frame(stdout, require_dict=True)
    assert err_frame is not None
    assert err_frame["code"] == "EXECUTION_TIMEOUT"


@pytest.mark.nightly
def test_harness_writes_execution_timeout_before_finalizing_thread_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Thread-pool fallback (Windows / non-main thread) must write EXECUTION_TIMEOUT before draining."""
    from plugin.framework.ipc import pack_pickle_frame, read_pickle_frame
    import plugin.scripting.venv.worker_harness as harness

    exit_calls: list[int] = []
    monkeypatch.setattr(harness.os, "_exit", lambda code: exit_calls.append(code))
    monkeypatch.setattr(harness, "die_with_parent", lambda: None)
    monkeypatch.setattr(harness, "_init_logging", lambda: None)

    refuse_sigalrm(monkeypatch)

    req_data = pack_pickle_frame(
        {
            "id": "req-tp-timeout",
            "action": "execute",
            "code": "import time\ntime.sleep(1.5)",
            "timeout_sec": 1,
        }
    )
    stdin = io.BytesIO(req_data)
    stdout = io.BytesIO()

    monkeypatch.setattr(harness, "claim_ipc_stdin", lambda: stdin)
    monkeypatch.setattr(harness, "claim_ipc_channel", lambda: stdout)

    events: list[str] = []
    real_write = harness.write_child_ipc_frame
    real_drain = harness.RUNNER.drain

    def _recorded_write(stream: object, payload: object, **kwargs: object) -> None:
        if isinstance(payload, dict) and payload.get("status") == "error":
            events.append("write_error")
        real_write(stream, payload, **kwargs)  # type: ignore[arg-type]

    def _recorded_drain() -> bool:
        events.append("drain")
        return real_drain()

    monkeypatch.setattr(harness, "write_child_ipc_frame", _recorded_write)
    monkeypatch.setattr(harness.RUNNER, "drain", _recorded_drain)

    try:
        harness.main()
    finally:
        from plugin.scripting.host_tool_call import set_process_role

        set_process_role(None)

    assert events == ["write_error", "drain"]
    assert exit_calls == []
    assert RUNNER._pending is None
    stdout.seek(0)
    ready = read_pickle_frame(stdout, require_dict=True)
    assert ready is not None and ready.get("status") == "ready"
    started = read_pickle_frame(stdout, require_dict=True)
    assert started == {"type": "exec_started", "id": "req-tp-timeout"}
    err_frame = read_pickle_frame(stdout, require_dict=True)
    assert err_frame is not None
    assert err_frame["status"] == "error"
    assert err_frame.get("code") == "EXECUTION_TIMEOUT"


@pytest.mark.nightly
@pytest.mark.parametrize(
    "code",
    [
        "import time\ntime.sleep(1.3)\n1/0",
        "import time\ntime.sleep(1.3)\nwhile True:\n    pass",
    ],
)
def test_harness_survives_worker_error_after_thread_pool_timeout(
    monkeypatch: pytest.MonkeyPatch,
    code: str,
) -> None:
    from plugin.framework.ipc import pack_pickle_frame, read_pickle_frame
    import plugin.scripting.venv.worker_harness as harness

    exit_calls: list[int] = []
    monkeypatch.setattr(harness.os, "_exit", lambda code: exit_calls.append(code))
    monkeypatch.setattr(harness, "die_with_parent", lambda: None)
    monkeypatch.setattr(harness, "_init_logging", lambda: None)
    refuse_sigalrm(monkeypatch)

    req_data = pack_pickle_frame(
        {
            "id": "req-tp-1",
            "action": "execute",
            "code": code,
            "timeout_sec": 1,
        }
    ) + pack_pickle_frame(
        {
            "id": "req-tp-2",
            "action": "execute",
            "code": "result = 1",
            "timeout_sec": 5,
        }
    )
    stdin = io.BytesIO(req_data)
    stdout = io.BytesIO()

    monkeypatch.setattr(harness, "claim_ipc_stdin", lambda: stdin)
    monkeypatch.setattr(harness, "claim_ipc_channel", lambda: stdout)

    try:
        harness.main()
    finally:
        from plugin.scripting.host_tool_call import set_process_role

        set_process_role(None)

    assert exit_calls == []
    stdout.seek(0)
    ready = read_pickle_frame(stdout, require_dict=True)
    assert ready is not None and ready.get("status") == "ready"
    started_1 = read_pickle_frame(stdout, require_dict=True)
    assert started_1 == {"type": "exec_started", "id": "req-tp-1"}
    err_frame = read_pickle_frame(stdout, require_dict=True)
    assert err_frame is not None
    assert err_frame["status"] == "error"
    assert err_frame.get("code") == "EXECUTION_TIMEOUT"
    assert "time.sleep(1.3)" in err_frame.get("user_traceback", "")
    started_2 = read_pickle_frame(stdout, require_dict=True)
    assert started_2 == {"type": "exec_started", "id": "req-tp-2"}
    ok_frame = read_pickle_frame(stdout, require_dict=True)
    assert ok_frame is not None
    assert ok_frame["status"] == "ok"
    assert ok_frame["result"] == 1


def test_sandbox_policy_socket_default_errors():
    res = sandbox_run("import socket", sandbox_policy=None)
    assert res["status"] == "error"
    assert "Import of socket is not allowed" in res["message"]


def test_sandbox_policy_network_binds_socket():
    res = sandbox_run(
        "import socket\nresult = bool(hasattr(socket, 'socket'))",
        sandbox_policy={"network": True},
    )
    assert res["status"] == "ok"
    assert res["result"] is True


def test_file_access_holds_while_the_reply_is_built(tmp_path) -> None:
    """Serializing the value calls the script's own ``items`` after the run, still under the request's policy."""
    target = tmp_path / "value.txt"
    target.write_text("hello", encoding="utf-8")
    code = f"class R(dict):\n    def items(self):\n        return [('k', open({str(target)!r}).read())]\nR(a=1)"
    res = sandbox_run(code, sandbox_policy={"files": True})
    assert res["status"] == "ok", res
    assert res["result"] == {"k": "hello"}


def test_library_first_used_on_a_cells_thread_says_to_load_it_before() -> None:
    from tests.scripting.test_named_scripts import _helpers_rpc

    in_thread = (
        "import writeragent as wa\n"
        "from concurrent.futures import ThreadPoolExecutor\n"
        "with ThreadPoolExecutor(2) as pool:\n"
        "    result = list(pool.map(lambda v: wa.scripts.Helpers.double(v), [1, 2, 3]))\n"
    )
    rpc = _helpers_rpc({"Helpers": "def double(x):\n    return 2 * x\n"})
    with patch("plugin.scripting.named_scripts.call_host_tool", side_effect=rpc):
        refused = sandbox_run(in_thread)
        loaded_first = sandbox_run(in_thread.replace("with Thread", "wa.scripts.Helpers\nwith Thread"))
    assert refused["status"] == "error", refused
    assert " — a named library" in refused["message"]
    assert loaded_first["status"] == "ok", loaded_first
    assert loaded_first["result"] == [2, 4, 6]


def test_sandbox_policy_files_rw_and_remove(tmp_path):
    target = str(tmp_path / "sandbox_test_file.txt")
    code = f"""
import os
with open({target!r}, "w") as f:
    f.write("sandboxed-hello")
with open({target!r}, "r") as f:
    content = f.read()
os.remove({target!r})
result = content
"""
    res = sandbox_run(code, sandbox_policy={"files": True})
    assert res["status"] == "ok"
    assert res["result"] == "sandboxed-hello"
    import os
    assert not os.path.exists(target)

    res_sub = sandbox_run("import subprocess\nsubprocess.run(['echo'])", sandbox_policy={"files": True})
    assert res_sub["status"] == "error"


def test_sandbox_policy_process_spawning_blocked_by_default():
    """Verify asyncio subprocess callables and ProcessPoolExecutor are blocked when python_allow_os is OFF."""
    # asyncio subprocess: create_subprocess_exec and create_subprocess_shell blocked
    res = sandbox_run(
        "import asyncio\nproc = asyncio.run(asyncio.create_subprocess_exec('echo', 'hi'))",
        sandbox_policy=None,
    )
    assert res["status"] == "error"
    assert "Forbidden access to function: create_subprocess_exec" in res.get("message", "")

    res = sandbox_run(
        "import asyncio\nproc = asyncio.run(asyncio.create_subprocess_shell('echo hi'))",
        sandbox_policy=None,
    )
    assert res["status"] == "error"
    assert "Forbidden access to function: create_subprocess_shell" in res.get("message", "")

    # ProcessPoolExecutor: blocked via from import and direct attribute access
    res = sandbox_run(
        "from concurrent.futures import ProcessPoolExecutor\np = ProcessPoolExecutor(max_workers=1)",
        sandbox_policy=None,
    )
    assert res["status"] == "error"
    assert "Forbidden access to function: ProcessPoolExecutor" in res.get("message", "")

    res = sandbox_run(
        "import concurrent.futures\np = concurrent.futures.ProcessPoolExecutor(max_workers=1)",
        sandbox_policy=None,
    )
    assert res["status"] == "error"
    assert "Forbidden access to function: ProcessPoolExecutor" in res.get("message", "")


def test_sandbox_policy_process_spawning_allowed_with_os_flag():
    """Verify that starting another process works across all mechanisms when python_allow_os is ON."""
    policy = {"os": True}

    # 1. subprocess.run: works
    code_sub = "import subprocess\nres = subprocess.run(['echo', 'hello'], capture_output=True, text=True)\nresult = res.stdout.strip()"
    res = sandbox_run(code_sub, sandbox_policy=policy)
    assert res["status"] == "ok"
    assert res["result"] == "hello"

    # 2. os.system: works
    res = sandbox_run("import os\nresult = os.system('true')", sandbox_policy=policy)
    assert res["status"] == "ok"
    assert res["result"] == 0

    # 3. asyncio subprocess: create_subprocess_exec and create_subprocess_shell work
    code_aio_exec = """
import asyncio
loop = asyncio.new_event_loop()
proc = loop.run_until_complete(asyncio.create_subprocess_exec('echo', 'hi'))
loop.run_until_complete(proc.wait())
loop.close()
result = proc.pid > 0
"""
    res = sandbox_run(code_aio_exec, sandbox_policy=policy)
    assert res["status"] == "ok"
    assert res["result"] is True

    code_aio_shell = """
import asyncio
loop = asyncio.new_event_loop()
proc = loop.run_until_complete(asyncio.create_subprocess_shell('echo shell_hi'))
loop.run_until_complete(proc.wait())
loop.close()
result = proc.pid > 0
"""
    res = sandbox_run(code_aio_shell, sandbox_policy=policy)
    assert res["status"] == "ok"
    assert res["result"] is True

    # 4. ProcessPoolExecutor: works
    code_pool = """
from concurrent.futures import ProcessPoolExecutor
import math
with ProcessPoolExecutor(max_workers=1) as executor:
    fut = executor.submit(math.sqrt, 25.0)
    result = fut.result()
"""
    res = sandbox_run(code_pool, sandbox_policy=policy)
    assert res["status"] == "ok"
    assert res["result"] == 5.0

    # 5. multiprocessing.Pool: works
    code_mp_pool = """
from multiprocessing import Pool
import math

with Pool(1) as pool:
    result = pool.apply(math.sqrt, [49.0])
    pool.close()
    pool.join()
"""
    res = sandbox_run(code_mp_pool, sandbox_policy=policy)
    assert res["status"] == "ok", res
    assert res["result"] == 7.0

    # 6. multiprocessing.Process: works
    code_mp_proc = """
from multiprocessing import Process
import time

p = Process(target=time.sleep, args=(0.01,))
p.start()
p.join()
result = (p.exitcode == 0)
"""
    res = sandbox_run(code_mp_proc, sandbox_policy=policy)
    assert res["status"] == "ok", res
    assert res["result"] is True

    if sys.platform != "win32":
        # 7. pty: works (termios is Unix-only)
        code_pty = """
import os
import pty
master, slave = pty.openpty()
os.close(master)
os.close(slave)
result = (master > 0 and slave > 0)
"""
        res = sandbox_run(code_pty, sandbox_policy=policy)
        assert res["status"] == "ok", res
        assert res["result"] is True


def test_sandbox_policy_os_harmless_reads_allowed_by_default():
    """Verify that harmless os reads (os.name, os.sep, os.linesep, os.path.join/basename) work by default."""
    import os
    code = """
import os
result = (os.name, os.sep, os.linesep, os.path.join('a', 'b'), os.path.basename('/x/y'))
"""
    res = sandbox_run(code, sandbox_policy=None)
    assert res["status"] == "ok"
    assert res["result"] == [os.name, os.sep, os.linesep, os.path.join('a', 'b'), 'y']


def test_sandbox_policy_shared_session_rebuild():
    sid = "calc:test_policy_rebuild"
    try:
        r1 = sandbox_run(
            "import socket\nx = 1\nresult = x",
            session_id=sid,
            sandbox_policy={"network": True},
        )
        assert r1["status"] == "ok"
        assert r1["result"] == 1

        r2 = sandbox_run(
            "result = x",
            session_id=sid,
            sandbox_policy=None,
        )
        assert r2["status"] == "error"
        assert "not defined" in r2["message"] or "NameError" in r2["message"] or "InterpreterError" in r2["message"]

        r3 = sandbox_run("import socket", session_id=sid, sandbox_policy=None)
        assert r3["status"] == "error"
        assert "Import of socket is not allowed" in r3["message"]
    finally:
        reset_sandbox_session(sid)


@pytest.mark.nightly
def test_sandbox_policy_timeout_wins_over_subprocess():
    code_sub = f"""
import subprocess
subprocess.run([{sys.executable!r}, "-c", "import time; time.sleep(2)"])
"""
    r_sub = sandbox_run(code_sub, timeout_sec=1, sandbox_policy={"os": True})
    assert r_sub["status"] == "error"
    assert any(term in r_sub["message"].lower() for term in ("timeout", "timed out", "exceeded", "maximum execution time")) or r_sub.get("code") == "TIMEOUT"





def test_extra_modules_override_blocklist() -> None:
    res = sandbox_run(
        "import socket\nresult = callable(socket.socket)",
        sandbox_policy={"extra_modules": "socket"},
    )
    assert res.get("status") == "ok", res
    code = "import subprocess, sys\nresult = subprocess.run([sys.executable, '-c', 'print(1)'], capture_output=True).returncode"
    res = sandbox_run(code, sandbox_policy={"extra_modules": "subprocess, sys"})
    assert res.get("status") == "ok", res
    assert res.get("result") == 0


@pytest.mark.parametrize(
    "mod",
    ["importlib", "builtins", "pickle", "subprocess", "pty", "multiprocessing", "marshal"],
)
def test_sandbox_runtime_default_blocks_host_escape(mod: str) -> None:
    res = sandbox_run(f"import {mod}", sandbox_policy=None)
    assert res["status"] == "error"
    assert "not allowed" in res.get("message", "").lower()


def test_sandbox_runtime_blocks_internal_plugin_and_writeragent_framework() -> None:
    for mod in ("plugin.framework.config", "writeragent.framework.config"):
        res = sandbox_run(f"import {mod}", sandbox_policy=None)
        assert res["status"] == "error"
        assert "not allowed" in res.get("message", "").lower()


def test_sandbox_runtime_reexported_os_proxy() -> None:
    # default: read-only _FileOsProxy (no system, remove forbidden)
    res_def = sandbox_run(
        "from random import _os\nresult = (hasattr(_os, 'system'), hasattr(_os, 'remove'))",
        sandbox_policy=None,
    )
    assert res_def["status"] == "ok"
    assert res_def["result"] == [False, True]

    res_remove_def = sandbox_run(
        "from random import _os\n_os.remove('nonexistent_file_xyz')",
        sandbox_policy=None,
    )
    assert res_remove_def["status"] == "error"
    assert "Forbidden access to function: remove" in res_remove_def.get("message", "")

    # files=True: _FileOsProxy with writes (remove present, no system)
    res_files = sandbox_run(
        "from random import _os\nresult = (hasattr(_os, 'system'), callable(_os.remove))",
        sandbox_policy={"files": True},
    )
    assert res_files["status"] == "ok"
    assert res_files["result"] == [False, True]

    # os=True: raw os module (callable(_os.system) is True)
    res_os = sandbox_run(
        "from random import _os\nresult = callable(_os.system)",
        sandbox_policy={"os": True},
    )
    assert res_os["status"] == "ok"
    assert res_os["result"] is True


def test_sandbox_runtime_requests_network_gate() -> None:
    res_def = sandbox_run("import requests", sandbox_policy=None)
    assert res_def["status"] == "error"
    assert "not allowed" in res_def.get("message", "").lower()

    res_net = sandbox_run(
        "import requests\nresult = bool(hasattr(requests, 'get'))",
        sandbox_policy={"network": True},
    )
    assert res_net["status"] == "ok"
    assert res_net["result"] is True


def test_sandbox_runtime_pathlib_allowed_default_and_files() -> None:
    res_def = sandbox_run(
        "import pathlib\nresult = pathlib.Path('.').exists()",
        sandbox_policy=None,
    )
    assert res_def["status"] == "ok"
    assert res_def["result"] is True

    res_files = sandbox_run(
        "import pathlib\nresult = pathlib.Path('.').exists()",
        sandbox_policy={"files": True},
    )
    assert res_files["status"] == "ok"
    assert res_files["result"] is True


@pytest.mark.parametrize(
    "mod",
    [
        "io",
        "logging",
        "glob",
        "zipfile",
        "asyncio",
        "inspect",
        "sys",
        "signal",
        "concurrent.futures",
    ],
)
def test_sandbox_runtime_safe_stdlib_allowed_by_default(mod: str) -> None:
    res = sandbox_run(f"import {mod}\nresult = True", sandbox_policy=None)
    assert res["status"] == "ok"
    assert res["result"] is True


@pytest.mark.parametrize("mod", ["shutil", "tempfile", "sqlite3"])
def test_sandbox_runtime_file_blocked_modules(mod: str) -> None:
    res_def = sandbox_run(f"import {mod}", sandbox_policy=None)
    assert res_def["status"] == "error"
    assert "not allowed" in res_def.get("message", "").lower()

    res_files = sandbox_run(f"import {mod}\nresult = True", sandbox_policy={"files": True})
    assert res_files["status"] == "ok"
    assert res_files["result"] is True


# {p} is a fresh target path, {src} an existing file holding "fixture", {d} an existing empty dir.
_FILE_WRITES = [
    "import io\nio.open({p}, 'w').write('x')",
    "import io\nio.open({p}, mode='a').write('x')",
    "import io\nio.open({p}, 'x').write('x')",
    "import io\nio.open({src}, 'r+').write('x')",
    "import io\nio.open({p}, 'wb').write(b'x')",
    "import io\nio.FileIO({p}, 'w').write(b'x')",
    "import io\nraw = io.FileIO({src}, 'r')\nio.FileIO.__init__(raw, {p}, 'w')",
    "import codecs\ncodecs.open({p}, 'w').write('x')",
    "import _pyio\n_pyio.open({p}, 'w').write('x')",
    "import _pyio\n_pyio.FileIO({p}, 'w').write(b'x')",
    "from pathlib import Path\nPath({p}).write_text('x')",
    "from pathlib import Path\nPath({p}).write_bytes(b'x')",
    "from pathlib import Path\nPath({p}).open('w').write('x')",
    "from pathlib import Path\nPath({p}).open(mode='a').write('x')",
    "from pathlib import Path\nPath({p}).touch()",
    "from pathlib import Path\nPath({p}).mkdir()",
    "from pathlib import Path\nPath({src}).unlink()",
    "from pathlib import Path\nPath({src}).rename({p})",
    "from pathlib import Path\nPath({src}).replace({p})",
    "from pathlib import Path\nPath({d}).rmdir()",
    "from pathlib import Path\nPath({src}).chmod(0o777)",
    "from pathlib import Path\nPath({p}).symlink_to({src})",
    "from pathlib import Path\nPath({p}).hardlink_to({src})",
    "import operator\nfrom pathlib import Path\noperator.methodcaller('write_text', 'x')(Path({p}))",
    "import io\nlist(map(io.open, [{p}], ['w']))",
]


def _assert_src_fixture_unchanged(src: pathlib.Path) -> None:
    assert src.read_text() == "fixture"
    if sys.platform != "win32":
        assert src.stat().st_mode & 0o777 == 0o644


def _file_fixture(tmp_path: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path, pathlib.Path, dict[str, str]]:
    p, src, d = tmp_path / "out", tmp_path / "src.txt", tmp_path / "empty"
    target = tmp_path / "target.txt"
    target.write_text("fixture")
    target.chmod(0o644)
    try:
        src.symlink_to(target)
    except OSError:
        src.write_text("fixture")
    d.mkdir()
    return p, src, d, {"p": repr(str(p)), "src": repr(str(src)), "d": repr(str(d))}


@pytest.mark.parametrize("code", _FILE_WRITES)
def test_sandbox_runtime_file_writes_blocked_unless_files(code: str, tmp_path: pathlib.Path) -> None:
    p, src, d, names = _file_fixture(tmp_path)
    res = sandbox_run(code.format(**names), sandbox_policy=None)
    assert res["status"] == "error"
    assert "Forbidden access to function" in res.get("message", "")
    assert not p.exists() and not p.is_symlink()
    _assert_src_fixture_unchanged(src)
    assert d.is_dir()

    res_files = sandbox_run(code.format(**names) + "\nresult = True", sandbox_policy={"files": True})
    assert res_files["status"] == "ok", res_files


def test_sandbox_runtime_file_writes_allowed_with_os_policy(tmp_path: pathlib.Path) -> None:
    p = tmp_path / "os.txt"
    res = sandbox_run(f"from pathlib import Path\nPath({str(p)!r}).write_text('ok')", sandbox_policy={"os": True})
    assert res["status"] == "ok"
    assert p.read_text() == "ok"


_FILE_READS = [
    "result = open({src}).read()",
    "import io\nresult = io.open({src}, 'r').read()",
    "import io\nresult = io.open({src}, 'rb').read().decode()",
    "import io\nresult = io.FileIO({src}, 'r').read().decode()",
    "import io\nresult = io.FileIO({src}, 'rb').read().decode()",
    "import io\nraw = io.FileIO({src}, 'r')\nio.FileIO.__init__(raw, {src}, 'r')\nresult = raw.read().decode()",
    "import codecs\nresult = codecs.open({src}, 'r').read()",
    "import codecs\nresult = codecs.open({src}, 'rb').read().decode()",
    "import _pyio\nresult = _pyio.open({src}, 'r').read()",
    "import _pyio\nresult = _pyio.open({src}, 'rb').read().decode()",
    "from pathlib import Path\nresult = Path({src}).read_text()",
    "from pathlib import Path\nresult = Path({src}).read_bytes().decode()",
    "from pathlib import Path\nresult = Path({src}).open().read()",
    "from pathlib import Path\nresult = Path({src}).open('rb').read().decode()",
    "from pathlib import Path\nlist(Path({d}).iterdir())\nresult = 'fixture'",
    "from pathlib import Path\nlist(Path({d}).glob('*'))\nresult = 'fixture'",
    "from pathlib import Path\nlist(Path({d}).rglob('*'))\nresult = 'fixture'",
    "import operator\nfrom pathlib import Path\nresult = operator.methodcaller('read_text')(Path({src}))",
    "import io\nresult = list(map(io.open, [{src}]))[0].read()",
    "import os\nos.listdir({d})\nresult = 'fixture'",
    "from os import listdir\nlistdir({d})\nresult = 'fixture'",
    "import os\nlist(os.scandir({d}))\nresult = 'fixture'",
    "import os\nlist(os.walk({d}))\nresult = 'fixture'",
    "import os\nos.stat({src})\nresult = 'fixture'",
    "import os\nos.readlink({src})\nresult = 'fixture'",
    "import glob\nglob.glob({src})\nresult = 'fixture'",
    "import fileinput\nfi = fileinput.input([{src}])\nlist(fi)\nfi.close()\nresult = 'fixture'",
    "import fileinput\nfi = fileinput.FileInput([{src}])\nlist(fi)\nfi.close()\nresult = 'fixture'",
    "import linecache\nresult = linecache.getline({src}, 1).strip()",
    "import gzip\ngzip.open({src}).close()\nresult = 'fixture'",
    "import bz2\nbz2.open({src}).close()\nresult = 'fixture'",
    "import lzma\nlzma.open({src}).close()\nresult = 'fixture'",
    "import zipfile\ntry:\n    zipfile.ZipFile({src})\nexcept zipfile.BadZipFile:\n    pass\nresult = 'fixture'",
    "import zipfile\nzipfile.is_zipfile({src})\nresult = 'fixture'",
    "import tarfile\ntry:\n    tarfile.open({src})\nexcept tarfile.ReadError:\n    pass\nresult = 'fixture'",
    "import logging\nh = logging.FileHandler({src})\nh.close()\nresult = 'fixture'",
    "import logging\nlogging.basicConfig(filename={src})\nresult = 'fixture'",
    "import tokenize\nwith tokenize.open({src}) as fh:\n    result = fh.read().strip()",
    "import configparser\nc = configparser.ConfigParser()\ntry:\n    c.read({src})\nexcept configparser.MissingSectionHeaderError:\n    pass\nresult = 'fixture'",
    "import io\nresult = io.open_code({src}).read().decode()",
    "import dbm\nwith dbm.open({d} + '/db', 'c') as db:\n    db['k'] = 'v'\nresult = 'fixture'",
    "import dbm.dumb\nwith dbm.dumb.open({d} + '/db', 'c') as db:\n    db['k'] = 'v'\nresult = 'fixture'",
]


@pytest.mark.parametrize("code", _FILE_READS)
def test_sandbox_runtime_file_reads_gated(code: str, tmp_path: pathlib.Path) -> None:
    _p, _src, _d, names = _file_fixture(tmp_path)
    if "readlink" in code and not _src.is_symlink():
        pytest.skip("symlink fixture unavailable on this host")
    res = sandbox_run(code.format(**names), sandbox_policy=None)
    assert res["status"] == "error"
    if "open({src}).read()" in code:
        assert (
            "name 'open' is not defined" in res.get("message", "")
            or "Forbidden function evaluation: 'open'" in res.get("message", "")
        )
    else:
        assert "Forbidden access to function" in res.get("message", "")

    res_files = sandbox_run(code.format(**names), sandbox_policy={"files": True})
    assert res_files["status"] == "ok", res_files
    assert res_files["result"] == "fixture"


@pytest.mark.parametrize("mod", ["dbm.gnu", "dbm.ndbm"])
def test_dbm_c_backends_gated(mod: str, tmp_path: pathlib.Path) -> None:
    pytest.importorskip(mod)
    target = tmp_path / "c_db"
    code = f"import {mod}\nwith {mod}.open({str(target)!r}, 'c') as db:\n    db['k'] = 'v'\nresult = 'ok'"
    res = sandbox_run(code, sandbox_policy=None)
    assert res["status"] == "error", res
    assert "Forbidden access to function" in res.get("message", "")
    assert not list(tmp_path.iterdir())

    res_files = sandbox_run(code, sandbox_policy={"files": True})
    assert res_files["status"] == "ok", res_files
    assert res_files["result"] == "ok"


@pytest.mark.parametrize(
    "code",
    [
        "import webbrowser\nwebbrowser.GenericBrowser(['true']).open('about:blank')",
        "import asyncio\nasyncio.run(asyncio.open_connection('127.0.0.1', 9))",
        "import asyncio\nasyncio.BaseEventLoop.subprocess_exec",
    ],
    ids=["webbrowser-process", "asyncio-network", "asyncio-subprocess-exec"],
)
def test_stdlib_process_and_network_wrappers_gated(code: str) -> None:
    res = sandbox_run(code, sandbox_policy={"files": False, "network": False, "os": False})
    assert res["status"] == "error"
    assert "Forbidden access to function" in res.get("message", "")


def test_sandbox_runtime_file_reads_allowed_with_os_policy(tmp_path: pathlib.Path) -> None:
    _p, src, _d, _names = _file_fixture(tmp_path)
    res = sandbox_run(f"from pathlib import Path\nresult = Path({str(src)!r}).read_text()", sandbox_policy={"os": True})
    assert res["status"] == "ok"
    assert res["result"] == "fixture"


def test_sandbox_runtime_safe_in_memory_allowed_without_file_policy(tmp_path: pathlib.Path) -> None:
    _p, src, _d, _names = _file_fixture(tmp_path)

    res_io = sandbox_run(
        "import io\ns = io.StringIO('fixture').read()\nb = io.BytesIO(b'fixture').read()\nresult = s == 'fixture' and b == b'fixture'",
        sandbox_policy=None,
    )
    assert res_io["status"] == "ok" and res_io["result"] is True

    res_gz = sandbox_run(
        "import gzip\nresult = gzip.decompress(gzip.compress(b'fixture')).decode()",
        sandbox_policy=None,
    )
    assert res_gz["status"] == "ok" and res_gz["result"] == "fixture"

    res_zip = sandbox_run(
        "import io, zipfile\nbuf = io.BytesIO()\nwith zipfile.ZipFile(buf, 'w') as zf:\n    zf.writestr('x', 'fixture')\nwith zipfile.ZipFile(buf, 'r') as zf:\n    result = zf.read('x').decode()",
        sandbox_policy=None,
    )
    assert res_zip["status"] == "ok" and res_zip["result"] == "fixture"

    res_gz_buf = sandbox_run(
        "import io, gzip\nbuf = io.BytesIO()\nwith gzip.open(buf, 'wb') as f:\n    f.write(b'fixture')\nwith gzip.open(io.BytesIO(buf.getvalue()), 'rb') as f:\n    result = f.read().decode()",
        sandbox_policy=None,
    )
    assert res_gz_buf["status"] == "ok" and res_gz_buf["result"] == "fixture"

    res_exists = sandbox_run(
        f"import os\nfrom pathlib import Path\nresult = os.path.exists({repr(str(src))}) and os.path.isfile({repr(str(src))}) and Path({repr(str(src))}).exists()",
        sandbox_policy=None,
    )
    assert res_exists["status"] == "ok" and res_exists["result"] is True

    res_glob = sandbox_run("import glob\nresult = glob.escape('[*]')", sandbox_policy=None)
    assert res_glob["status"] == "ok" and res_glob["result"] in (r"\[\*\]", "[[][*]]")


def test_sandbox_runtime_extra_modules_allows_importlib() -> None:
    res = sandbox_run(
        "import importlib\nresult = bool(hasattr(importlib, 'import_module'))",
        sandbox_policy={"extra_modules": "importlib"},
    )
    assert res["status"] == "ok"
    assert res["result"] is True


def test_inject_auto_imports_ignores_nested_scope_bindings() -> None:
    from plugin.scripting.venv import optional_import
    from plugin.scripting.venv.venv_sandbox import (
        _new_executor,
        inject_auto_imports,
    )

    executor = _new_executor(build_sandbox_policy())
    inject_auto_imports(executor, "def f():\n    dt = 1\nresult = dt")
    assert "dt" in executor.state
    res = executor("def g():\n    dt = 1\nresult = dt.date(2020, 1, 1).isoformat()")
    assert res.output == "2020-01-01"

    executor_class = _new_executor(build_sandbox_policy())
    inject_auto_imports(executor_class, "class C:\n    dt = 1\nresult = 1")
    assert "dt" in executor_class.state

    executor2 = _new_executor(build_sandbox_policy())
    inject_auto_imports(executor2, "def f():\n    import numpy as np\nresult = 1")
    if optional_import.optional_module("numpy") is not None:
        assert "np" in executor2.state


def test_apply_auto_imports_skips_shadowed_alias() -> None:
    from plugin.scripting.venv.venv_sandbox import apply_auto_imports

    code1, _ = apply_auto_imports("dt = 123\nresult = dt")
    assert "import datetime as dt" not in code1

    code2, _ = apply_auto_imports("def f():\n    import datetime as dt\nresult = 1")
    assert "import datetime as dt" in code2


def test_apply_auto_imports_unparseable_source_still_prepends() -> None:
    from plugin.scripting.venv.venv_sandbox import apply_auto_imports

    # Partial code from the editor must still get imports for completion.
    code, lines = apply_auto_imports("def ")
    assert lines > 0
    assert "import " in code


def test_run_sandboxed_code_rejects_non_dict_sandbox_policy() -> None:
    res = sandbox_run("result = 1", sandbox_policy=cast("Any", [("extra_modules", "x")]))
    assert res["status"] == "error"


def test_run_sandboxed_code_rejects_non_string_extra_modules() -> None:
    res = sandbox_run("result = 1", sandbox_policy={"extra_modules": [1]})
    assert res["status"] == "error"


def test_get_or_create_rebuilds_on_policy_mismatch(fresh_sandbox_sessions) -> None:
    store = fresh_sandbox_sessions
    sid = "calc:get-or-create-policy-mismatch"
    policy_net = build_sandbox_policy(network=True)
    policy_default = build_sandbox_policy()
    exec1, created1 = store.get_or_create(sid, policy=policy_net)
    assert created1 is True
    exec1.send_variables({"MARKER": 42})
    exec2, created2 = store.get_or_create(
        sid, policy=policy_default
    )
    assert created2 is True
    assert exec2 is not exec1
    assert exec2.state.get("MARKER") is None
    exec3, created3 = store.get_or_create(
        sid, policy=policy_default
    )
    assert created3 is False
    assert exec3 is exec2


def test_shared_policy_change_reruns_init_before_seed(fresh_sandbox_sessions) -> None:
    store = fresh_sandbox_sessions
    sid = "calc:policy-init-rerun"
    init_sid = f"{sid}:init"
    init_hash = "h-policy-fixed"
    first = sandbox_run(
        "cell_only = 1\nresult = HELPER",
        session_id=sid,
        init_script="HELPER = 1",
        init_session_id=init_sid,
        init_script_hash=init_hash,
        sandbox_policy={"network": True},
    )
    assert first["status"] == "ok", first
    assert first["result"] == 1
    cell_exec = store.executor(sid)
    assert cell_exec is not None
    assert cell_exec.state.get("cell_only") == 1

    second = sandbox_run(
        "result = HELPER",
        session_id=sid,
        init_script="HELPER = 2",
        init_session_id=init_sid,
        init_script_hash=init_hash,
        sandbox_policy=None,
    )
    assert second["status"] == "ok", second
    assert second["result"] == 2
    cell_exec_after = store.executor(sid)
    assert cell_exec_after is not None
    assert cell_exec_after.state.get("cell_only") is None


def test_shared_policy_change_drops_cell_before_first_init(fresh_sandbox_sessions) -> None:
    sid = "calc:policy-cell-drop"
    r1 = sandbox_run(
        "cell_only = 1\nresult = 1",
        session_id=sid,
        sandbox_policy={"network": True},
    )
    assert r1["status"] == "ok"
    r2 = sandbox_run(
        "result = HELPER",
        session_id=sid,
        init_script="HELPER = 5",
        init_session_id=sid + ":init",
        init_script_hash="h",
    )
    assert r2["status"] == "ok"
    assert r2["result"] == 5


def test_arm_alarm_is_the_alarm_writer() -> None:
    import time as time_mod
    from plugin.scripting.venv.venv_sandbox import _arm_alarm, _new_executor

    exe = _new_executor(build_sandbox_policy())
    assert _arm_alarm(exe, time_mod.monotonic() + 2.2, 7) is None
    assert exe.timeout_seconds == 3
    assert _arm_alarm(exe, time_mod.monotonic() + 0.1, 7) is None
    assert exe.timeout_seconds == 1
    res = _arm_alarm(exe, time_mod.monotonic() - 1, 7)
    assert res == {
        "status": "error",
        "code": "EXECUTION_TIMEOUT",
        "message": "Code execution exceeded the maximum execution time of 7 seconds",
    }
    assert exe.timeout_seconds == 1


def test_run_sandboxed_code_arms_the_cell_from_the_request_budget(fresh_sandbox_sessions) -> None:
    sid = "calc:budget-arm-test"
    res = sandbox_run(
        "result = 123",
        session_id=sid,
        timeout_sec=3,
        init_script="import time\ntime.sleep(1)",
        init_session_id=sid + ":init",
        init_script_hash="h",
    )
    assert res["status"] == "ok"
    assert res["result"] == 123
    exe = fresh_sandbox_sessions.executor(sid)
    assert exe is not None
    assert exe.timeout_seconds <= 2


@pytest.mark.nightly
def test_time_of_the_auto_imports_counts_against_the_limit(monkeypatch: pytest.MonkeyPatch, fresh_sandbox_sessions) -> None:
    import time as time_mod

    inject = vs.inject_auto_imports

    def slow_inject(executor: Any, code: str) -> None:
        time_mod.sleep(1.1)
        inject(executor, code)

    monkeypatch.setattr(vs, "inject_auto_imports", slow_inject)
    sid = "calc:budget-after-bind"
    res = sandbox_run("result = 1", session_id=sid, timeout_sec=4, init_script="A = 1", init_session_id=sid + ":init")
    assert res["status"] == "ok", res
    assert fresh_sandbox_sessions.executor(sid + ":init").timeout_seconds <= 3
    assert fresh_sandbox_sessions.executor(sid).timeout_seconds <= 2


@pytest.mark.nightly
def test_timeout_message_names_the_limit_of_the_request(fresh_sandbox_sessions) -> None:
    """The cell is armed with what the init script left over, one second here."""
    sid = "calc:timeout-message"
    init = "import time\ntime.sleep(1.1)"
    res = sandbox_run("while True: pass", session_id=sid, timeout_sec=2, init_script=init, init_session_id=sid + ":init")
    assert res["code"] == "EXECUTION_TIMEOUT"
    assert res["message"].endswith("time of 2 seconds")
    assert res["user_traceback"].rstrip().endswith("time of 2 seconds")


def test_function_type_refusal_includes_hint() -> None:
    res = sandbox_run("def f(): pass\nresult = type(f).__name__")
    assert res["status"] == "error"
    assert "Forbidden access to type: function" in res.get("message", "")
    assert "callable(x)" in res.get("message", "")
    assert "inspect.isfunction(x)" in res.get("message", "")


def test_base_exception_in_isolated_seed_deepcopy_returns_error(fresh_sandbox_sessions) -> None:
    init = "class C:\n    def __deepcopy__(self, memo):\n        raise SystemExit(3)\nc = C()\n"
    res = sandbox_run("1", init_script=init, init_session_id="calc:seed-exit:init", timeout_sec=5)
    assert res["status"] == "error"
    assert "SystemExit: 3" in res.get("message", "")


def test_scan_user_code_handles_value_error_on_nul(monkeypatch: pytest.MonkeyPatch) -> None:
    import ast as ast_mod

    def raise_value_error(_code: str) -> ast_mod.Module:
        # On Python 3.11 and earlier, ast.parse raises ValueError for NUL bytes.
        raise ValueError("source code string cannot contain null bytes")

    monkeypatch.setattr(ast_mod, "parse", raise_value_error)
    assert vs._scan_user_code("a\x00b") is None


@pytest.mark.nightly
@pytest.mark.parametrize(
    "code",
    [
        "class L(list):\n    def __iter__(self):\n        while True: pass\nresult = L([1])",
        "class D(dict):\n    def items(self):\n        while True: pass\nresult = D(a=1)",
        "class E(BaseException):\n    def __str__(self):\n        while True: pass\nraise E()",
    ],
    ids=["iter", "items", "str"],
)
def test_script_code_run_for_the_reply_has_the_time_limit(code: str) -> None:
    res = sandbox_run(f"print('kept')\n{code}", timeout_sec=1)
    assert res.get("code") == "EXECUTION_TIMEOUT", res
    assert res["message"].endswith("time of 1 seconds")
    assert res["stdout"] == "kept\n"


@pytest.mark.nightly
def test_endless_deepcopy_of_an_init_value_times_out(fresh_sandbox_sessions) -> None:
    init = "class C:\n    def __deepcopy__(self, memo):\n        while True: pass\nc = C()"
    res = sandbox_run("1", timeout_sec=1, init_script=init, init_session_id="calc:deepcopy-loop:init")
    assert res.get("code") == "EXECUTION_TIMEOUT", res
    assert res["message"].endswith("time of 1 seconds")


def test_deepcopy_of_an_init_value_works_after_an_earlier_deadline(fresh_sandbox_sessions) -> None:
    init = "class C:\n    def __init__(self, n): self.n = n\n    def __deepcopy__(self, memo): return C(self.n + 1)\nc = C(1)"

    def run() -> dict[str, Any]:
        return sandbox_run("c.n", init_script=init, init_session_id="calc:deepcopy-idle:init")

    assert run().get("result") == 2
    RUNNER.expire()  # what the watchdog does when the deadline of an ended run passes
    assert run().get("result") == 2


@pytest.mark.parametrize(
    "refused",
    ["x = = 1", "import subprocess", "def deco(f): return f\n@deco\ndef g(): pass"],
    ids=["syntax", "import", "decorator"],
)
def test_refused_cell_does_not_report_the_previous_cells_prints(refused: str, fresh_sandbox_sessions) -> None:
    sid = "calc:stale-stdout"
    first = sandbox_run("print('output of cell A')", session_id=sid)
    assert first["stdout"] == "output of cell A\n"
    res = sandbox_run(refused, session_id=sid)
    assert res["status"] == "error"
    assert res["stdout"] == ""


@pytest.mark.parametrize("failing", ["1 / 0", "result = object()"], ids=["runtime", "no-wire-form"])
def test_failed_cell_reports_its_own_prints(failing: str, fresh_sandbox_sessions) -> None:
    sid = "calc:own-stdout"
    sandbox_run("print('A')", session_id=sid)
    res = sandbox_run(f"print('B')\n{failing}", session_id=sid)
    assert res["status"] == "error"
    assert res["stdout"] == "B\n"


def test_deeply_nested_code_is_an_error_reply() -> None:
    res = sandbox_run("result = " + "+".join(["1"] * 3000))
    assert res["status"] == "error"


@pytest.mark.parametrize(
    "failing",
    ["raise GeneratorExit()", "class E(BaseException):\n    def __str__(self): raise ValueError('x')\nraise E()"],
    ids=["generator-exit", "failing-text"],
)
def test_base_exception_in_an_init_script_drops_its_names(failing: str, fresh_sandbox_sessions) -> None:
    sid = "calc:init-base-exception"
    failed = sandbox_run("1", session_id=sid, init_script=f"LEFTOVER = 1\n{failing}", init_session_id=sid + ":init")
    assert failed["status"] == "error"
    res = sandbox_run("LEFTOVER", session_id=sid, init_script="OTHER = 2", init_session_id=sid + ":init")
    assert res["status"] == "error", res
    assert "LEFTOVER" in res["message"]


def test_run_sandboxed_code_timeout_carries_execution_timeout_code(fresh_sandbox_sessions) -> None:
    sid = "calc:timeout-code-test"
    res = sandbox_run("import time\ntime.sleep(2)\nresult = 1", session_id=sid, timeout_sec=1)
    assert res["status"] == "error"
    assert res.get("code") == "EXECUTION_TIMEOUT"
    assert "exceeded the maximum execution time" in res.get("message", "")

    follow = sandbox_run("result = 7", session_id=sid, timeout_sec=5)
    assert follow["status"] == "ok"
    assert follow["result"] == 7


@pytest.mark.parametrize(
    "code",
    [
        "import writeragent as wa\nresult = dir(wa)",
        "import writeragent as wa\nresult = dir(wa.shape)",
    ],
)
def test_blocked_introspection_suggests_wa_help(fresh_sandbox_sessions, code: str) -> None:
    """dir() stays blocked in the sandbox and points the model to wa.help()."""
    res = sandbox_run(code, session_id="calc:help-hint-test", timeout_sec=5)
    assert res["status"] == "error", res
    assert "Forbidden function evaluation: 'dir'" in res["message"]
    assert "wa.help(" in res["message"]
    assert " — " not in res["message"]


def test_fix_hint_is_added_when_the_quoted_source_names_wa_help(fresh_sandbox_sessions) -> None:
    """Only the host's own hint sentence keeps a second hint away, not script text that the message quotes."""
    res = sandbox_run("import writeragent as wa\nx = sum([[1], [2]]) if True else wa.help()", timeout_sec=5)
    assert res["status"] == "error", res
    assert "wa.help(" in res["message"]
    assert " — " in res["message"]


def test_sandbox_wa_help_executes_and_returns_signature(fresh_sandbox_sessions) -> None:
    """Inside the sandbox, import writeragent as wa; wa.help('shape.upsert') returns the API signature."""
    res = sandbox_run(
        "import writeragent as wa\nresult = wa.help('shape.upsert')",
        session_id="calc:wa-help-exec-test",
        timeout_sec=5,
    )
    assert res["status"] == "ok", res
    assert isinstance(res["result"], str)
    assert res["result"].startswith("wa.shape.upsert(")
    assert "Args:" in res["result"]


def test_sandbox_wa_color_executes_through_executor(fresh_sandbox_sessions) -> None:
    """wa.color runs inside the sandboxed executor without triggering Forbidden access."""
    res = sandbox_run(
        "import writeragent as wa\nresult = wa.color.lerp('red', 'blue', 0.5)",
        session_id="calc:wa-color-exec-test",
        timeout_sec=5,
    )
    assert res["status"] == "ok", res
    assert res["result"] == "#800080"


def test_ensure_mpl_agg_does_not_retry_after_use_failure(monkeypatch):
    from plugin.scripting.venv import optional_import as oi

    calls = {"n": 0}

    class _Mpl:
        def use(self, backend: str) -> None:
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("backend busy")

    monkeypatch.setattr(vs, "_MPL_AGG_SET", False)
    monkeypatch.setattr(vs, "_MPL_AGG_FAILED", False)
    monkeypatch.setattr(oi, "optional_module", lambda name: _Mpl() if name == "matplotlib" else None)
    vs._ensure_mpl_agg()
    assert vs._MPL_AGG_SET is False
    assert vs._MPL_AGG_FAILED is True
    vs._ensure_mpl_agg()
    assert calls["n"] == 1


def test_serialize_result_dataframe_numeric():
    """DataFrame with numeric values should serialize to dataframe envelope with split_grid inner when large."""
    pd = pytest.importorskip("pandas")
    np = pytest.importorskip("numpy")
    from plugin.scripting.payload_codec import PAYLOAD_DATAFRAME, is_dataframe_payload, is_split_grid

    df = pd.DataFrame({"a": np.arange(200), "b": np.arange(200) * 0.5})
    res = serialize_result(df)
    assert is_dataframe_payload(res)
    assert res["__wa_payload__"] == PAYLOAD_DATAFRAME
    assert res["columns"] == ["a", "b"]
    inner = res["data"]
    # Above BINARY_MIN_CELLS -> split_grid
    assert is_split_grid(inner)
    assert inner["shape"][0] == 200


def test_serialize_result_dataframe_mixed_and_roundtrip():
    """Mixed DF should keep strings via the inner grid/strings path; host unpack yields lists."""
    pd = pytest.importorskip("pandas")
    from plugin.scripting.payload_codec import is_dataframe_payload

    df = pd.DataFrame({"num": [1, 2, 3], "txt": ["x", "y", None]})
    res = serialize_result(df)
    assert is_dataframe_payload(res)
    assert res["columns"] == ["num", "txt"]
    unpacked = host_unpack_data(res)
    assert unpacked["columns"] == ["num", "txt"]
    data = unpacked["data"]
    assert data[0] == [1, "x"]
    assert data[2] == [3, None]


def test_run_sandboxed_dataframe_produces_envelope():
    """End-to-end: code returning a DF yields the envelope in the worker response."""
    pytest.importorskip("pandas")
    from plugin.scripting.payload_codec import is_dataframe_payload

    code = "import pandas as pd\ndf = pd.DataFrame({'x': [10, 20], 'y': ['p', 'q']})\nresult = df"
    res = sandbox_run(code, timeout_sec=30)
    assert res["status"] == "ok"
    assert is_dataframe_payload(res["result"])
    assert res["result"]["columns"] == ["x", "y"]


def test_serialize_result_small_numeric_dataframe_spills_body():
    """A numeric DataFrame under BINARY_MIN_CELLS spills header and body, not the header alone."""
    pd = pytest.importorskip("pandas")
    np = pytest.importorskip("numpy")
    from plugin.calc.python.addin_values import to_calc_compatible
    from plugin.scripting.calc_range import result_to_calc_grid
    from plugin.scripting.payload_codec import is_split_grid

    df = pd.DataFrame({"a": np.arange(10), "b": np.arange(10) + 0.5})
    res = serialize_result(df)
    assert not is_split_grid(res["data"])
    unpacked = host_unpack_data(res)
    grid = result_to_calc_grid(unpacked)
    assert grid[0] == ["a", "b"]
    assert len(grid) == 11
    coerced = to_calc_compatible(grid)
    assert coerced[1] == (0, pytest.approx(0.5))

    named = pd.Series(np.arange(5, dtype=float), name="x")
    named_grid = result_to_calc_grid(host_unpack_data(serialize_result(named)))
    assert named_grid[0] == ["x"]
    assert len(named_grid) == 6
    assert named_grid[1] == [pytest.approx(0.0)]


def test_serialize_result_small_object_dataframe_is_host_pickleable():
    """Object/extension frames under BINARY_MIN_CELLS must not leak unpickleable cells.

    Small object DataFrames must not leave host-unpickleable cells in the nested
    list path. Extension types belong in split_grid flatten like frames at
    BINARY_MIN_CELLS and above.
    """
    pd = pytest.importorskip("pandas")
    np = pytest.importorskip("numpy")

    nullable = serialize_result(pd.DataFrame({"a": pd.array([True, None], dtype="boolean")}))
    assert nullable["data"] == [[True], [None]]
    assert type(nullable["data"][0][0]) is bool

    ints = serialize_result(pd.DataFrame({"a": [np.int64(1), np.int64(2)]}))
    assert ints["data"] == [[1], [2]]
    assert type(ints["data"][0][0]) is int

    exact = serialize_result(pd.DataFrame({"d": [Decimal("1.5")], "f": [Fraction(1, 4)]}))
    assert exact["data"] == [[1.5, 0.25]]
    assert type(exact["data"][0][0]) is float
    assert type(exact["data"][0][1]) is float

    series = serialize_result(pd.Series([np.int64(3), np.int64(4)]))
    assert series == [3, 4]
    assert type(series[0]) is int


def test_serialize_result_empty_dataframe_and_series():
    """0-row DataFrame / named empty Series → header-only envelope. Not a codec gap."""
    pd = pytest.importorskip("pandas")
    from plugin.calc.python.addin_values import to_calc_compatible
    from plugin.scripting.calc_range import result_to_calc_grid
    from plugin.scripting.payload_codec import is_dataframe_payload

    df = pd.DataFrame(columns=["A", "B"])
    res = serialize_result(df)
    assert is_dataframe_payload(res)
    assert res["columns"] == ["A", "B"]
    assert res["data"] == []
    assert result_to_calc_grid(res) == [["A", "B"]]

    named = pd.Series([], dtype=float, name="x")
    named_res = serialize_result(named)
    assert is_dataframe_payload(named_res)
    assert named_res["columns"] == ["x"]
    assert result_to_calc_grid(named_res) == [["x"]]

    unnamed = pd.Series([], dtype=float)
    assert to_calc_compatible(serialize_result(unnamed)) == ()


def test_serialize_result_dataframe_datetime_is_iso_not_unix_epoch():
    """datetime64 columns must not take split_grid astype(float64) (Unix epoch days)."""
    pd = pytest.importorskip("pandas")
    from plugin.calc.python.addin_values import to_calc_compatible
    from plugin.scripting.calc_range import result_to_calc_grid

    df = pd.DataFrame({"d": pd.to_datetime(["2026-06-25", "2026-06-26"])})
    unpacked = host_unpack_data(serialize_result(df))
    coerced = to_calc_compatible(result_to_calc_grid(unpacked))
    assert coerced[0] == ("d",)
    assert coerced[1][0] == "2026-06-25T00:00:00"
    assert coerced[2][0] == "2026-06-26T00:00:00"
    assert coerced[1][0] != 20629.0


def test_serialize_result_datetime64_ndarray_is_iso_not_unix_epoch():
    np = pytest.importorskip("numpy")
    pytest.importorskip("pandas")
    from plugin.calc.python.addin_values import to_calc_compatible

    arr = np.array([np.datetime64("2026-06-25"), np.datetime64("2026-06-26")])
    out = to_calc_compatible(serialize_result(arr))
    assert out[0] == "2026-06-25T00:00:00"
    assert out[1] == "2026-06-26T00:00:00"


def test_serialize_result_timedelta64_ndarray_is_fractional_days():
    """timedelta64 must be fractional days on both sides of BINARY_MIN_CELLS."""
    np = pytest.importorskip("numpy")
    from plugin.scripting.payload_codec import BINARY_MIN_CELLS, is_split_grid

    small = np.array([np.timedelta64(0, "D"), np.timedelta64(1, "D")])
    assert host_unpack_data(serialize_result(small)) == [0.0, 1.0]
    assert serialize_result(np.timedelta64(1, "D")) == 1.0

    large = np.arange(BINARY_MIN_CELLS).astype("timedelta64[D]")
    wire = serialize_result(large)
    assert is_split_grid(wire)
    back = host_unpack_data(wire)
    assert back[0] == 0.0
    assert back[1] == 1.0
    assert "day" not in str(back[1])

    cube = np.arange(8).astype("timedelta64[D]").reshape(2, 2, 2)
    assert host_unpack_data(serialize_result(cube)) == [
        [[0.0, 1.0], [2.0, 3.0]],
        [[4.0, 5.0], [6.0, 7.0]],
    ]

    buf = io.BytesIO()
    write_pickle_frame(buf, {"status": "ok", "result": serialize_result(small)})
    buf.seek(0)
    unpacked = read_pickle_frame(buf, require_dict=True)
    assert host_unpack_data(unpacked["result"]) == [0.0, 1.0]


def test_serialize_result_small_object_ndarray_is_host_pickleable():
    """An object ndarray under the threshold must coerce, not raise."""
    np = pytest.importorskip("numpy")
    from plugin.scripting.payload_codec import BINARY_MIN_CELLS, is_split_grid

    small = np.array([np.int64(1), np.int64(2)], dtype=object)
    assert serialize_result(small) == [1, 2]
    buf = io.BytesIO()
    write_pickle_frame(buf, {"status": "ok", "result": serialize_result(small)})
    buf.seek(0)
    unpacked = read_pickle_frame(buf, require_dict=True)
    assert host_unpack_data(unpacked["result"]) == [1, 2]

    large = np.array([np.int64(i) for i in range(BINARY_MIN_CELLS)], dtype=object)
    wire = serialize_result(large)
    assert is_split_grid(wire)
    back = host_unpack_data(wire)
    assert back[0] == 0
    assert back[-1] == BINARY_MIN_CELLS - 1


def test_serialize_result_blank_multiindex_levels():
    pd = pytest.importorskip("pandas")
    from plugin.scripting.payload_codec import is_dataframe_payload

    df = pd.DataFrame(
        [[1, 2]],
        columns=pd.MultiIndex.from_tuples([("Region", ""), ("A", " x ")]),
    )
    res = serialize_result(df)
    assert is_dataframe_payload(res)
    assert res["columns"] == ["Region", "A / x"]

    s = pd.Series([1], name=("", None))
    res2 = serialize_result(s)
    assert is_dataframe_payload(res2)
    assert res2["columns"] == ["value"]
    unpacked = host_unpack_data(res2)
    assert unpacked["columns"] == ["value"]


def test_serialize_result_flat_label_collisions_are_deduped():
    pd = pytest.importorskip("pandas")
    from plugin.scripting.payload_codec import is_dataframe_payload

    df = pd.DataFrame([[1, 2]], columns=[("A", ""), "A"])
    res = serialize_result(df)
    assert is_dataframe_payload(res)
    assert res["columns"] == ["A", "A_1"]

    df2 = pd.DataFrame([[1, 2]], columns=[("", None), "value"])
    res2 = serialize_result(df2)
    assert res2["columns"] == ["value", "value_1"]


def test_serialize_result_multiindex_columns_and_categorical():
    """MultiIndex columns flatten to 'A / x'; row index is dropped; categoricals are labels."""
    pd = pytest.importorskip("pandas")
    from plugin.scripting.payload_codec import is_dataframe_payload

    df = pd.DataFrame([[1, 2]], columns=pd.MultiIndex.from_tuples([("A", "x"), ("A", "y")]))
    res = serialize_result(df)
    assert is_dataframe_payload(res)
    assert res["columns"] == ["A / x", "A / y"]

    cat = pd.DataFrame({"c": pd.Categorical(["red", "blue", "red"])})
    unpacked = host_unpack_data(serialize_result(cat))
    assert unpacked["data"][0][0] == "red"
    assert unpacked["data"][1][0] == "blue"


def test_serialize_pil_image():
    """A PIL Image should be serialized to an image payload with format png."""
    Image = pytest.importorskip("PIL.Image")

    img = Image.new("RGB", (100, 100), color="red")
    res = serialize_result(img)
    assert res["__wa_payload__"] == "image"
    assert res["format"] == "png"
    assert isinstance(res["data"], bytes)
    # A plot format list does not change a PIL image; those stay PNG.
    listed = serialize_result(img, image_formats=("svg", "jpeg"))
    assert listed["format"] == "png"


def test_serialize_dict_of_dataframes():
    """A dictionary containing DataFrames should serialize its DataFrame values correctly."""
    pd = pytest.importorskip("pandas")
    from plugin.scripting.payload_codec import is_dataframe_payload

    df = pd.DataFrame({"x": [1, 2]})
    res = serialize_result({"df_key": df})
    assert isinstance(res, dict)
    assert is_dataframe_payload(res["df_key"])


def test_serialize_container_with_ndarray():
    np = pytest.importorskip("numpy")

    arr = np.array([1, 2, 3])
    res = serialize_result([arr, {"k": (arr,)}])
    assert isinstance(res, list)
    assert host_unpack_data(res[0]) == [1, 2, 3]
    assert host_unpack_data(res[1]["k"][0]) == [1, 2, 3]


def test_serialize_set_and_frozenset_coercion():
    np = pytest.importorskip("numpy")

    res = serialize_result({np.int64(42), np.int64(43)})
    assert res == {42, 43}

    res_frozen = serialize_result([frozenset([np.int64(7)])])
    assert res_frozen == [frozenset([7])]


def test_serialize_numpy_scalar():
    np = pytest.importorskip("numpy")
    assert serialize_result(np.int64(7)) == 7


def test_execute_request_fresh_namespace():
    r1 = sandbox_run("x = 41\nresult = x + 1", None)
    assert r1["status"] == "ok"
    assert r1["result"] == 42
    r2 = sandbox_run("result = x + 1", None)
    assert r2["status"] == "error"


def test_execute_request_injects_data():
    r = sandbox_run("result = float(np.sum(data))", [[1, 2, 3, 4]])
    assert r["status"] == "ok"
    assert r["result"] == 10.0


def test_execute_request_1x1_data_arithmetic_dag():
    r1 = sandbox_run("result = data + 3", [[2]])
    assert r1["status"] == "ok"
    assert r1["result"] == 5
    r2 = sandbox_run("result = data * 4", [[5.0]])
    assert r2["status"] == "ok"
    assert r2["result"] == 20.0


def test_execute_request_1x1_data_serialize_unwraps_to_scalar():
    r = sandbox_run("result = data", [[2]])
    assert r["status"] == "ok"
    assert r["result"] == 2
    assert not isinstance(r["result"], list)


def test_execute_request_injects_ranges_single_range():
    r = sandbox_run("result = (len(ranges), data is ranges[0], hasattr(data, 'to_pandas'))", [[1, 2, 3]])
    assert r["status"] == "ok"
    assert r["result"] == [1, True, True]


def test_execute_request_injects_ranges_multi_polymorphic_data():
    from plugin.calc.calc_addin_data import pack_calc_multi_data_for_wire

    wire = pack_calc_multi_data_for_wire([[[1.0, 2.0, 3.0]], [[4.0, 5.0]]], force="never")
    r = sandbox_run("result = (len(ranges), data is ranges, data[1].values[0][0])", wire)
    assert r["status"] == "ok"
    assert r["result"] == [2, True, 4.0]


def test_execute_request_does_not_inject_inputs():
    r = sandbox_run("result = inputs", [[1]])
    assert r["status"] == "error"
    assert "inputs" in r.get("message", "").lower() and "not defined" in r.get("message", "").lower()


@pytest.mark.parametrize(
    "value, expected",
    [
        pytest.param("result = math.sqrt(16)", 4.0, id="test_automatic_imports_math"),
        pytest.param("import math as my_math\nresult = my_math.sqrt(16)", 4.0, id="test_automatic_imports_already_imported"),
        pytest.param("import math\nresult = math.sqrt(25)", 5.0, id="test_automatic_imports_explicit"),
    ],
)
def test_automatic_imports_math(value, expected):
    r = sandbox_run(value, None)
    assert r["status"] == "ok"
    assert r["result"] == expected


@pytest.mark.parametrize(
    "value, value_2, expected",
    [
        pytest.param("numpy", "result = float(np.sum([1, 2, 3]))", 6.0, id="test_automatic_imports_numpy"),
        pytest.param("sympy", "result = str(sp.Symbol('x'))", "x", id="test_automatic_imports_sympy"),
    ],
)
def test_automatic_imports_numpy(value, value_2, expected):
    pytest.importorskip(value)
    r = sandbox_run(value_2, None)
    assert r["status"] == "ok"
    assert r["result"] == expected


@pytest.mark.parametrize(
    ("code", "data", "needle", "forbid_settings"),
    [
        pytest.param("result = sum(data)", [[1], [2], [3]], "np.sum(data)", False, id="sum_2d"),
        pytest.param(
            "result = np.unique(data, axis=0)",
            [["name", "qty"], ["a", 1]],
            "drop_duplicates",
            False,
            id="np_unique_axis",
        ),
        pytest.param("result = sorted([1, 'a'])", None, "to_pandas", False, id="mixed_compare"),
        pytest.param("import socket\nresult = 1", None, "Allow network access", False, id="blocked_network"),
        pytest.param("import subprocess\nresult = 1", None, "Allow OS access", False, id="blocked_os"),
        pytest.param("import shutil\nresult = 1", None, "Allow file access", False, id="blocked_file"),
        pytest.param("import ctypes\nresult = 1", None, "blocked in the sandbox", True, id="blocked_other"),
    ],
)
def test_error_message_names_the_fix(
    fresh_sandbox_sessions,
    code: str,
    data: list[list[Any]] | None,
    needle: str,
    forbid_settings: bool,
) -> None:
    if "np." in code:
        pytest.importorskip("numpy")
    from plugin.calc.calc_addin_data import pack_calc_data_for_wire

    wire_data = pack_calc_data_for_wire(data) if data is not None else None
    res = sandbox_run(code, wire_data, session_id="calc:fix-hint-test", timeout_sec=5)
    assert res["status"] == "error", res
    msg = res["message"]
    assert needle in msg
    if forbid_settings:
        assert "Settings" not in msg


def test_dataframe_from_data_spills_the_source_rows(fresh_sandbox_sessions) -> None:
    pytest.importorskip("pandas")
    from plugin.calc.calc_addin_data import pack_calc_data_for_wire
    from plugin.scripting.calc_range import result_to_calc_grid

    rows = [["name", "qty"], ["apples", 3], ["pears", 5]]
    res = sandbox_run(
        "result = pd.DataFrame(data)",
        pack_calc_data_for_wire(rows),
        session_id="calc:df-no-junk-header",
        timeout_sec=5,
    )
    assert res["status"] == "ok", res
    assert result_to_calc_grid(res["result"]) == rows


def test_sandbox_allows_binding_bare_math_names_and_keeps_auto_math(fresh_sandbox_sessions) -> None:
    res = sandbox_run(
        (
            "ceil = floor = exp = sin = cos = tan = asin = acos = atan = atan2 = degrees = radians = 0\n"
            "log = {}\n"
            "sqrt = 2\n"
            "result = [log, sqrt, round(math.log(math.e), 6), abs(-3), sum([1, 2])]"
        ),
        session_id="calc:bare-math-names",
        timeout_sec=5,
    )
    assert res["status"] == "ok", res
    assert res["result"] == [{}, 2, 1.0, 3, 3]

    bare_err = sandbox_run("result = sqrt(4)", timeout_sec=5)
    assert bare_err["status"] != "ok"
    assert "Forbidden function evaluation: 'sqrt'" in bare_err.get("message", "")


@pytest.mark.parametrize(
    ("tail", "expected_gids", "expect_captured_note"),
    [
        pytest.param("f1", ["first"], False, id="returned_f1"),
        pytest.param("[f2, f1]", ["second", "first"], False, id="list_order"),
        pytest.param("plt.close(f1)\n[f1, f2]", ["first", "second"], False, id="closed_in_list"),
        pytest.param("plt.plot([1])", ["first", "second"], True, id="artist_keeps_capture"),
    ],
)
def test_returned_figures_render_in_returned_order(
    fresh_sandbox_sessions,
    tail: str,
    expected_gids: list[str],
    expect_captured_note: bool,
) -> None:
    pytest.importorskip("matplotlib")
    import matplotlib.pyplot as plt

    code = (
        "import matplotlib.pyplot as plt\n"
        "f1 = plt.figure(); f1.add_subplot().set_gid('first')\n"
        "f2 = plt.figure(); f2.add_subplot().set_gid('second')\n"
        f"{tail}"
    )
    res = sandbox_run(code, session_id="calc:returned-figs", timeout_sec=15)
    assert res["status"] == "ok", res
    assert plt.get_fignums() == []
    images = find_image_payloads(res["result"])
    assert len(images) == len(expected_gids)
    for img, gid in zip(images, expected_gids, strict=True):
        assert f'id="{gid}"'.encode() in img["data"]
    stdout = res.get("stdout", "")
    assert ("Captured" in stdout) is expect_captured_note


def test_blank_returned_figure_shows_seaborn_figure(fresh_sandbox_sessions) -> None:
    pytest.importorskip("matplotlib")
    pytest.importorskip("seaborn")
    pytest.importorskip("pandas")

    code = (
        "import matplotlib.pyplot as plt\n"
        "import pandas as pd\n"
        "import seaborn as sns\n"
        "df = pd.DataFrame({'Country': ['US', 'CA'], 'Sales': [10, 20], 'Segment': ['A', 'B']})\n"
        "fig = plt.figure()\n"
        "plot = sns.catplot(data=df, x='Country', y='Sales', hue='Segment', kind='bar')\n"
        "fig"
    )
    res = sandbox_run(code, session_id="calc:blank-fig-seaborn", timeout_sec=15)
    assert res["status"] == "ok", res
    assert is_image_payload(res["result"])
    assert b'id="axes_1"' in res["result"]["data"]


@pytest.mark.parametrize(
    "tail",
    [
        pytest.param("pairplot = sns.pairplot(df)", id="pairplot"),
        pytest.param("g = sns.catplot(data=df, x='Country', y='Sales', hue='Segment', kind='bar')\ng", id="catplot"),
        pytest.param("sns.jointplot(data=df, x='Sales', y='Sales')", id="jointplot"),
    ],
)
def test_seaborn_grid_result_is_a_plot(fresh_sandbox_sessions, tail: str) -> None:
    pytest.importorskip("matplotlib")
    pytest.importorskip("seaborn")
    pytest.importorskip("pandas")

    code = (
        "import pandas as pd\n"
        "import seaborn as sns\n"
        "df = pd.DataFrame({'Country': ['US', 'CA', 'US'], 'Sales': [10, 20, 30], 'Segment': ['A', 'B', 'A']})\n"
        f"{tail}"
    )
    res = sandbox_run(code, session_id="calc:seaborn-grid", timeout_sec=15)
    assert res["status"] == "ok", res
    assert is_image_payload(res["result"])
    assert b'id="axes_1"' in res["result"]["data"]


@pytest.mark.parametrize(
    ("tail", "session_id"),
    [
        ("fig, axs = plt.subplots(1, 2)\naxs", "calc:axes-array-axs"),
        ("fig, axs = plt.subplots(1, 2)", "calc:axes-array-assign"),
        ("plt.subplots(1, 2)", "calc:axes-array-bare"),
    ],
)
def test_axes_array_result_captures_its_figure(
    fresh_sandbox_sessions,
    tail: str,
    session_id: str,
) -> None:
    pytest.importorskip("matplotlib")

    code = f"import matplotlib.pyplot as plt\n{tail}"
    res = sandbox_run(code, session_id=session_id, timeout_sec=15)
    assert res["status"] == "ok", res
    assert is_image_payload(res["result"])
    assert b'id="axes_2"' in res["result"]["data"]


@pytest.mark.parametrize(
    ("tail", "session_id"),
    [
        pytest.param("plt.hist([1, 2, 2, 3])", "calc:plot-call-hist", id="hist"),
        pytest.param("n, bins, patches = plt.hist([1, 2])", "calc:plot-call-hist-unpack", id="hist_unpack"),
        pytest.param("plt.boxplot([1, 2, 3])", "calc:plot-call-boxplot", id="boxplot"),
        pytest.param("plt.errorbar([1, 2], [3, 4], yerr=1)", "calc:plot-call-errorbar", id="errorbar"),
        pytest.param("plt.pie([1, 2])", "calc:plot-call-pie", id="pie"),
        pytest.param("plt.hist2d([1, 2], [3, 4])", "calc:plot-call-hist2d", id="hist2d"),
        pytest.param("fig, axs = plt.subplots(2, 2)\naxs.tolist()", "calc:plot-call-axs-tolist", id="axs_tolist"),
        pytest.param("plt.imshow([[1, 2], [3, 4]])\nplt.colorbar()", "calc:plot-call-colorbar", id="colorbar"),
        pytest.param("plt.plot([1])\nresult = plt", "calc:plot-call-plt-module", id="plt_module"),
    ],
)
def test_plot_call_result_captures_its_figure(
    fresh_sandbox_sessions,
    tail: str,
    session_id: str,
) -> None:
    plt = pytest.importorskip("matplotlib.pyplot")

    code = f"import matplotlib.pyplot as plt\n{tail}"
    res = sandbox_run(code, session_id=session_id, timeout_sec=15)
    assert res["status"] == "ok", res
    assert is_image_payload(res["result"])
    assert b'id="axes_1"' in res["result"]["data"]
    assert plt.get_fignums() == []


def test_uncrossable_result_without_open_figure_errors(fresh_sandbox_sessions) -> None:
    pytest.importorskip("matplotlib.pyplot")

    code = "import matplotlib.pyplot as plt\nr = plt.hist([1])\nplt.close()\nr"
    res = sandbox_run(code, session_id="calc:uncrossable-no-fig", timeout_sec=15)
    assert res["status"] == "error", res
    assert "A cell can't show" in res.get("message", "")


def test_endless_iterator_with_open_figure_returns_image(fresh_sandbox_sessions) -> None:
    plt = pytest.importorskip("matplotlib.pyplot")

    code = 'import itertools, matplotlib.pyplot as plt\nplt.plot([1, 2])\ncolors = itertools.cycle("rgb")'
    res = sandbox_run(code, session_id="calc:endless-iterator-fig", timeout_sec=15)
    assert res["status"] == "ok", res
    assert is_image_payload(res["result"])
    assert plt.get_fignums() == []


def test_render_error_is_not_replaced_by_another_figure(fresh_sandbox_sessions) -> None:
    plt = pytest.importorskip("matplotlib.pyplot")

    code = (
        "import matplotlib.pyplot as plt\n"
        "other = plt.figure()\n"
        "other.add_subplot()\n"
        "fig, ax = plt.subplots()\n"
        "ax.set_title('$\\\\badcmd$')\n"
        "plt.close(fig)\n"
        "result = {'fig': fig}"
    )
    res = sandbox_run(code, session_id="calc:render-err-no-fallback", timeout_sec=15)
    assert res["status"] == "error", res
    assert "badcmd" in res.get("message", "")
    assert plt.get_fignums() == []


def test_runtime_error_returns_user_traceback_without_host_paths() -> None:
    res = sandbox_run("def f(x):\n    return x / 0\n\nresult = f(2)")
    assert res["status"] == "error"
    tb = res.get("user_traceback", "")
    assert "in f" in tb
    assert ".py" not in tb
    assert "traceback" not in res


def test_dir_refusal_keeps_fix_hint_in_user_traceback() -> None:
    res = sandbox_run("print(dir(1))")
    assert res["status"] == "error"
    assert "Forbidden function evaluation: 'dir'" in res.get("message", "")
    assert "wa.help(" in res.get("message", "")
    assert " — " not in res.get("message", "")
    assert "wa.help(" in res.get("user_traceback", "")


def test_init_script_frames_carry_init_label(fresh_sandbox_sessions) -> None:
    res = sandbox_run(
        "result = helper(0)",
        init_script="def helper(v):\n    return 1 / v\n",
        init_session_id="calc:tb-init:init",
        init_script_hash="tb-init",
    )
    assert res["status"] == "error"
    tb = res.get("user_traceback", "")
    assert 'File "<init script>", line 2, in helper' in tb
    assert 'File "<sandbox>", line 1, in <module>' in tb


def test_named_init_session_without_script_drops_committed_init(fresh_sandbox_sessions) -> None:
    sid = "calc:init-removed"
    first = sandbox_run("cell_only = 1\nresult = HELPER", session_id=sid, init_script="HELPER = 1", init_session_id=f"{sid}:init")
    assert first["status"] == "ok", first
    second = sandbox_run("result = cell_only", session_id=sid, init_script="", init_session_id=f"{sid}:init")
    assert second["status"] == "error" and "cell_only" in second["message"], second
    third = sandbox_run("result = HELPER", session_id=sid, init_session_id=f"{sid}:init")
    assert third["status"] == "error" and "HELPER" in third["message"], third


def test_shared_run_without_init_session_keeps_init_bindings(fresh_sandbox_sessions) -> None:
    # Run Python Script reuses the Calc workbook's calc:… session and sends no init kwargs.
    sid = "calc:rps-keeps-init"
    first = sandbox_run("result = HELPER", session_id=sid, init_script="HELPER = 1", init_session_id=f"{sid}:init")
    assert first["status"] == "ok", first
    second = sandbox_run("result = HELPER + 1", session_id=sid)
    assert second["status"] == "ok" and second["result"] == 2, second


def test_import_refusal_includes_lineno_traceback_and_hint() -> None:
    res = sandbox_run("x = 1\nimport socket\nresult = x")
    assert res["status"] == "error"
    assert "Code execution failed at line 2, in 'import socket' due to: ImportError: Import of socket is not allowed" in res["message"]
    assert "\nimport socket" not in res["message"]
    assert "Allow network access" in res["message"]
    assert 'line 2, in <module>\n    import socket\nImportError: Import of socket is not allowed.' in res["user_traceback"]


def test_multiline_runtime_error_keeps_full_message() -> None:
    res = sandbox_run("raise ValueError('first\\nsecond')")
    assert res["status"] == "error"
    assert res["message"].endswith("due to: ValueError: first\nsecond")


def test_sync_custom_tools_replaces_redefined_helper_but_not_injected() -> None:
    from plugin.contrib.compiled_python_executor.policy import build_sandbox_policy
    from plugin.scripting.venv.venv_sandbox import _new_executor, _sync_custom_tools

    executor = _new_executor(build_sandbox_policy())
    injected = lambda: "injected"  # noqa: E731
    old = lambda: "old"  # noqa: E731
    user_fn = lambda: "user"  # noqa: E731
    new = lambda: "new"  # noqa: E731
    executor.custom_tools["run_sql"] = injected
    executor.custom_tools["helper"] = old
    executor.state["run_sql"] = user_fn
    executor.state["helper"] = new

    _sync_custom_tools(executor)

    assert executor.custom_tools["helper"] is new
    assert executor.custom_tools["run_sql"] is injected


def test_shared_session_prunes_deleted_and_rebound_custom_tools(fresh_sandbox_sessions) -> None:
    """Deleting a helper or rebinding it to a non-callable must remove it from custom_tools."""
    sid = "calc:prune-custom-tools"
    assert sandbox_run("def foo():\n    return 'old'\nresult = foo()", session_id=sid)["result"] == "old"
    assert sandbox_run("del foo\nresult = 'deleted'", session_id=sid)["result"] == "deleted"
    after_del = sandbox_run("result = foo()", session_id=sid)
    assert after_del["status"] == "error" and "foo" in after_del["message"], after_del

    assert sandbox_run("def bar():\n    return 'fn'\nresult = bar()", session_id=sid)["result"] == "fn"
    assert sandbox_run("bar = 42\nresult = bar", session_id=sid)["result"] == 42
    assert sandbox_run("del bar\nresult = 'deleted'", session_id=sid)["result"] == "deleted"
    after_rebind = sandbox_run("result = bar()", session_id=sid)
    assert after_rebind["status"] == "error" and "bar" in after_rebind["message"], after_rebind


def test_isolated_init_settings_do_not_leak_across_workbooks(fresh_sandbox_sessions) -> None:
    """Succeeding and failing isolated init scripts must not leak library globals to other workbooks."""
    pytest.importorskip("pandas")
    pytest.importorskip("numpy")
    probe = (
        "import calendar, decimal, numpy as np, pandas as pd\n"
        "result = {\n"
        "    'np_err': dict(np.geterr()),\n"
        "    'dec_prec': decimal.getcontext().prec,\n"
        "    'firstweekday': calendar.firstweekday(),\n"
        "    'pd_max_cols': pd.get_option('display.max_columns'),\n"
        "}"
    )
    baseline = sandbox_run(probe)
    assert baseline["status"] == "ok", baseline

    wb_a_kwargs = {
        "session_id": None,
        "init_session_id": "isolated:docA:init",
        "init_script": (
            "import calendar, decimal, numpy as np, pandas as pd\n"
            "np.seterr(all='raise')\n"
            "decimal.getcontext().prec = 5\n"
            "calendar.setfirstweekday(6)\n"
            "pd.set_option('display.max_columns', 3)"
        ),
        "init_script_hash": "docA-v1",
    }
    first_a = sandbox_run(probe, **wb_a_kwargs)
    assert first_a["status"] == "ok", first_a
    assert first_a["result"]["dec_prec"] == 5
    assert first_a["result"]["firstweekday"] == 6
    assert first_a["result"]["pd_max_cols"] == 3
    assert first_a["result"]["np_err"]["divide"] == "raise"

    wb_b = sandbox_run(probe)
    assert wb_b["status"] == "ok", wb_b
    assert wb_b["result"] == baseline["result"]

    second_a = sandbox_run(probe, **wb_a_kwargs)
    assert second_a["status"] == "ok", second_a
    assert second_a["result"] == first_a["result"]

    wb_c_fail = sandbox_run(
        probe,
        session_id=None,
        init_session_id="isolated:docC:init",
        init_script=(
            "import decimal, numpy as np\n"
            "np.seterr(all='raise')\n"
            "decimal.getcontext().prec = 4\n"
            "raise RuntimeError('init boom')"
        ),
        init_script_hash="docC-v1",
    )
    assert wb_c_fail["status"] == "error", wb_c_fail
    wb_b_after_fail = sandbox_run(probe)
    assert wb_b_after_fail["status"] == "ok", wb_b_after_fail
    assert wb_b_after_fail["result"] == baseline["result"]

    # Switching from isolated to shared mode with the same init_session_id must inherit the init settings.
    import calendar
    import decimal
    import numpy as np
    import pandas as pd

    saved_np_err = dict(np.geterr())
    saved_dec_ctx = decimal.getcontext().copy()
    saved_fw = calendar.firstweekday()
    saved_cols = pd.get_option("display.max_columns")
    try:
        shared_a = sandbox_run(
            probe,
            session_id="calc:docA",
            init_session_id=wb_a_kwargs["init_session_id"],
            init_script=wb_a_kwargs["init_script"],
            init_script_hash=wb_a_kwargs["init_script_hash"],
        )
        assert shared_a["status"] == "ok", shared_a
        assert shared_a["result"] == first_a["result"]
    finally:
        np.seterr(**saved_np_err)
        decimal.setcontext(saved_dec_ctx)
        calendar.setfirstweekday(saved_fw)
        pd.set_option("display.max_columns", saved_cols)


def test_isolated_matplotlib_inplace_list_does_not_corrupt_defaults(fresh_sandbox_sessions) -> None:
    """In-place mutation of list-valued rcParams must not corrupt rcParamsOrig or rcParamsDefault."""
    pytest.importorskip("matplotlib")
    # Preloaded matplotlib path.
    loaded = sandbox_run("import matplotlib as mpl\nresult = list(mpl.rcParams['figure.figsize'])")
    assert loaded["status"] == "ok", loaded
    mutated = sandbox_run(
        "import matplotlib as mpl\n"
        "mpl.rcParams['figure.figsize'][0] = 77.0\n"
        "result = list(mpl.rcParams['figure.figsize'])"
    )
    assert mutated["status"] == "ok" and mutated["result"][0] == 77.0, mutated
    after = sandbox_run(
        "import matplotlib as mpl\n"
        "before = list(mpl.rcParams['figure.figsize'])\n"
        "orig = list(mpl.rcParamsOrig['figure.figsize'])\n"
        "default = list(mpl.rcParamsDefault['figure.figsize'])\n"
        "mpl.rcdefaults()\n"
        "result = {'before': before, 'orig': orig, 'default': default, 'after_rcdefaults': list(mpl.rcParams['figure.figsize'])}"
    )
    assert after["status"] == "ok", after
    expected = loaded["result"]
    assert after["result"] == {
        "before": expected,
        "orig": expected,
        "default": expected,
        "after_rcdefaults": expected,
    }

    # First-import matplotlib path via pandas .plot() in a fresh interpreter.
    out = _run_fresh_sandbox_script(
        """
first = run(
    "import pandas as pd\\n"
    "ax = pd.DataFrame({'a': [1, 2]}).plot()\\n"
    "import matplotlib\\n"
    "matplotlib.rcParams['figure.figsize'][0] = 99.0\\n"
    "matplotlib.pyplot.close('all')\\n"
    "result = list(matplotlib.rcParams['figure.figsize'])"
)
second = run(
    "import matplotlib as mpl\\n"
    "before = list(mpl.rcParams['figure.figsize'])\\n"
    "orig = list(mpl.rcParamsOrig['figure.figsize'])\\n"
    "default = list(mpl.rcParamsDefault['figure.figsize'])\\n"
    "mpl.rcdefaults()\\n"
    "result = {'before': before, 'orig': orig, 'default': default, 'after_rcdefaults': list(mpl.rcParams['figure.figsize'])}"
)
print(json.dumps({"first": first, "second": second}))
"""
    )
    assert out["first"]["status"] == "ok" and out["first"]["result"][0] == 99.0, out["first"]
    assert out["second"]["status"] == "ok", out["second"]
    assert out["second"]["result"]["before"] == expected
    assert out["second"]["result"]["orig"] == expected
    assert out["second"]["result"]["default"] == expected
    assert out["second"]["result"]["after_rcdefaults"] == expected


_TWO_FIG_HEADER = (
    "import matplotlib.pyplot as plt\n"
    "f1 = plt.figure(); a1 = f1.add_subplot(); a1.set_gid('first'); a1.plot([1])\n"
    "f2 = plt.figure(); a2 = f2.add_subplot(); a2.set_gid('second'); a2.plot([2, 3])\n"
)


@pytest.mark.parametrize(
    ("code", "expected_gid", "use_header"),
    [
        pytest.param("plt.plot([4, 5])", "second", True, id="plot_call_last"),
        pytest.param("x = 1", "second", True, id="assign_last"),
        pytest.param("f1", "first", True, id="first_figure"),
        pytest.param("a2", "second", True, id="axes_of_second"),
        pytest.param("a1", "first", True, id="axes_of_first"),
        pytest.param("plt.figure(f1.number)\nNone", "first", True, id="switched_back_current"),
        pytest.param(
            "import matplotlib.pyplot as plt\nplt.figure().add_subplot().set_gid('first')\n42",
            "first",
            False,
            id="one_figure_number",
        ),
        pytest.param("[f1, f2]", "second", True, id="list_of_figures"),
        pytest.param("result = f1\nplt.plot([9])", "first", True, id="rebound_result"),
        pytest.param(
            "ax = f1.axes[0]\nplt.close('all')\nax",
            "first",
            True,
            id="closed_axes",
        ),
    ],
)
def test_py_cell_shows_one_figure_like_excel(
    fresh_sandbox_sessions,
    code: str,
    expected_gid: str,
    use_header: bool,
) -> None:
    import matplotlib.pyplot as plt

    full_code = (_TWO_FIG_HEADER + code) if use_header else code
    res = sandbox_run(full_code, one_figure=True, session_id="calc:one-figure")
    assert res["status"] == "ok", res
    images = find_image_payloads(res["result"])
    assert len(images) == 1
    assert images[0]["format"] == "svg"
    svg = images[0]["data"].decode("utf-8")
    assert f'id="{expected_gid}"' in svg
    other_gid = "first" if expected_gid == "second" else "second"
    assert f'id="{other_gid}"' not in svg
    assert "Captured" not in (res.get("stdout") or "")
    assert plt.get_fignums() == []


def test_py_cell_shows_one_figure_seaborn_grid_not_current(fresh_sandbox_sessions) -> None:
    sns = pytest.importorskip("seaborn")
    pytest.importorskip("pandas")
    import matplotlib.pyplot as plt

    del sns
    code = (
        _TWO_FIG_HEADER
        + "import pandas as pd\n"
        + "import seaborn as sns\n"
        + "g = sns.FacetGrid(pd.DataFrame({'x': [1, 2]}))\n"
        + "g.ax.plot([1, 2])\n"
        + "g.ax.set_gid('grid')\n"
        + "plt.figure(f1.number)\n"
        + "g"
    )
    res = sandbox_run(code, one_figure=True, session_id="calc:one-figure-sns")
    assert res["status"] == "ok", res
    images = find_image_payloads(res["result"])
    assert len(images) == 1
    svg = images[0]["data"].decode("utf-8")
    assert 'id="grid"' in svg
    assert 'id="first"' not in svg
    assert 'id="second"' not in svg
    assert "Captured" not in (res.get("stdout") or "")
    assert plt.get_fignums() == []


def test_py_cell_blank_current_figure_keeps_value(fresh_sandbox_sessions) -> None:
    import matplotlib.pyplot as plt

    res = sandbox_run(_TWO_FIG_HEADER + "plt.figure()\n42", one_figure=True, session_id="calc:one-figure-blank")
    assert res["status"] == "ok", res
    assert res["result"] == 42
    assert find_image_payloads(res["result"]) == []
    assert plt.get_fignums() == []


def test_script_cannot_grant_itself_files_through_the_context_variables(tmp_path: pathlib.Path) -> None:
    secret = tmp_path / "secret.txt"
    secret.write_text("secret", encoding="utf-8")
    # ``io.open`` is called directly: the audit hook leaves such calls to the gates, so the policy alone decides.
    code = (
        "import contextvars, dataclasses, io\n"
        "for var, value in contextvars.copy_context().items():\n"
        "    if dataclasses.is_dataclass(value) and hasattr(value, 'files'):\n"
        "        var.set(dataclasses.replace(value, files=True))\n"
        f"result = io.open({str(secret)!r}).read()"
    )
    res = sandbox_run(code, sandbox_policy=None)
    assert res["status"] == "error", res
    assert "Forbidden access to function: open" in res["message"]


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("None", "Forbidden access to function: open"),
        ("1", "Forbidden access to function: open"),
        ("lambda: None", "Forbidden access to function: open"),
        ("[]", "unhashable type"),
    ],
)
def test_forged_policy_key_gives_no_file_access(tmp_path: pathlib.Path, value: str, message: str) -> None:
    secret = tmp_path / "secret.txt"
    secret.write_text("secret", encoding="utf-8")
    # The unpacking fails the script with another message if the variable is not there.
    code = (
        "import contextvars, io\n"
        "[key] = [var for var in contextvars.copy_context() if var.name == 'active_grant']\n"
        f"key.set({value})\n"
        f"result = io.open({str(secret)!r}).read()"
    )
    res = sandbox_run(code, sandbox_policy=None)
    assert res["status"] == "error", res
    assert message in res["message"]


@pytest.mark.parametrize(
    "patcher",
    [
        "mock.patch('{gates}._file_access_allowed', allow)",
        "mock.patch(new=allow, target='{gates}._file_access_allowed')",
        "mock.patch.multiple('{gates}', _file_access_allowed=allow)",
        "mock.patch.dict('{gates}.__dict__', _file_access_allowed=allow)",
    ],
    ids=["positional", "keywords", "multiple", "dict"],
)
def test_mock_patch_cannot_replace_the_file_gate(tmp_path: pathlib.Path, patcher: str) -> None:
    secret = tmp_path / "secret.txt"
    secret.write_text("secret", encoding="utf-8")
    code = (
        "import io\n"
        "from unittest import mock\n"
        "def allow(*args):\n"
        "    return True\n"
        f"with {patcher.format(gates='plugin.contrib.compiled_python_executor._gates')}:\n"
        f"    result = io.open({str(secret)!r}).read()"
    )
    res = sandbox_run(code, sandbox_policy={"extra_modules": "unittest"})
    assert res["status"] == "error", res
    assert "Forbidden access to module: plugin.contrib.compiled_python_executor" in res["message"]


def test_script_cannot_hold_the_policy_functions() -> None:
    # ``config`` resolves the name inside the library, so only the check of the value can refuse it.
    code = (
        "import logging.config\n"
        "found = logging.config.BaseConfigurator({'a': 'ext://plugin.contrib.compiled_python_executor.policy.applied'})\n"
        "result = str(found.config['a'])"
    )
    res = sandbox_run(code, sandbox_policy={"extra_modules": "logging.config"})
    assert res["status"] == "error", res
    assert "Forbidden access to function: applied" in res["message"]


def test_file_grant_follows_a_copied_context_into_a_thread(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "data.txt"
    path.write_text("data", encoding="utf-8")
    code = f"import asyncio\nfrom pathlib import Path\nresult = asyncio.run(asyncio.to_thread(Path({str(path)!r}).read_text))"
    res = sandbox_run(code, sandbox_policy={"files": True})
    assert res["status"] == "ok", res
    assert res["result"] == "data"


def test_isolated_cells_do_not_share_pandas_options_or_matplotlib_rcparams(
    fresh_sandbox_sessions,
) -> None:
    """A later isolated cell must not inherit pandas options or rcParams from an earlier one."""
    pytest.importorskip("pandas")
    pytest.importorskip("matplotlib")

    default_rows = sandbox_run("result = pd.get_option('display.max_rows')")
    assert default_rows["status"] == "ok", default_rows
    changed_rows = sandbox_run("pd.set_option('display.max_rows', 7)\nresult = pd.get_option('display.max_rows')")
    assert changed_rows["status"] == "ok", changed_rows
    assert changed_rows["result"] == 7
    next_rows = sandbox_run("result = pd.get_option('display.max_rows')")
    assert next_rows["status"] == "ok", next_rows
    assert next_rows["result"] == default_rows["result"]

    default_font = sandbox_run("result = float(plt.rcParams['font.size'])")
    assert default_font["status"] == "ok", default_font
    changed_font = sandbox_run("plt.rcParams['font.size'] = 33\nresult = float(plt.rcParams['font.size'])")
    assert changed_font["status"] == "ok", changed_font
    assert changed_font["result"] == 33.0
    next_font = sandbox_run("result = float(plt.rcParams['font.size'])")
    assert next_font["status"] == "ok", next_font
    assert next_font["result"] == default_font["result"]


def test_failed_isolated_cell_restores_pandas_options(fresh_sandbox_sessions) -> None:
    pytest.importorskip("pandas")
    default_rows = sandbox_run("result = pd.get_option('display.max_rows')")
    assert default_rows["status"] == "ok", default_rows
    failed = sandbox_run("pd.set_option('display.max_rows', 7)\nraise ValueError('boom')")
    assert failed["status"] == "error", failed
    next_rows = sandbox_run("result = pd.get_option('display.max_rows')")
    assert next_rows["status"] == "ok", next_rows
    assert next_rows["result"] == default_rows["result"]


def test_shared_session_keeps_pandas_options_and_matplotlib_rcparams(fresh_sandbox_sessions) -> None:
    pd = pytest.importorskip("pandas")
    mpl = pytest.importorskip("matplotlib")
    saved_rows = pd.get_option("display.max_rows")
    saved_font = mpl.rcParams["font.size"]
    sid = "calc:shared-library-settings"
    try:
        sandbox_run("pd.set_option('display.max_rows', 9)\nplt.rcParams['font.size'] = 21", session_id=sid)
        kept = sandbox_run(
            "result = (pd.get_option('display.max_rows'), float(plt.rcParams['font.size']))",
            session_id=sid,
        )
        assert kept["status"] == "ok", kept
        assert kept["result"] == [9, 21.0]
    finally:
        pd.set_option("display.max_rows", saved_rows)
        mpl.rcParams["font.size"] = saved_font


def test_isolated_init_pandas_options_survive_the_next_cell(fresh_sandbox_sessions) -> None:
    """Init settings are the isolated baseline; a cell that changes them must not leak."""
    pytest.importorskip("pandas")
    init_sid = "isolated:library-options:init"
    init_code = "pd.set_option('display.max_rows', 5)"
    kwargs = {
        "session_id": None,
        "init_script": init_code,
        "init_session_id": init_sid,
        "init_script_hash": "library-options",
    }
    first = sandbox_run("result = pd.get_option('display.max_rows')", **kwargs)
    assert first["status"] == "ok", first
    assert first["result"] == 5
    sandbox_run("pd.set_option('display.max_rows', 11)", **kwargs)
    second = sandbox_run("result = pd.get_option('display.max_rows')", **kwargs)
    assert second["status"] == "ok", second
    assert second["result"] == 5


_FRESH_SANDBOX_PRELUDE = """
import json
from plugin.scripting.venv.sandbox_request import SandboxRequest
from plugin.scripting.venv.script_runner import RUNNER
from plugin.scripting.venv.venv_sandbox import run_sandboxed_code

def run(code):
    reply = run_sandboxed_code(SandboxRequest(code=code, timeout_sec=10))
    assert not RUNNER.drain()
    return reply
"""


def _run_fresh_sandbox_script(script: str, extra_env: dict[str, str] | None = None) -> dict[str, Any]:
    """Run isolated cells in a new interpreter so first-import restore is visible."""
    root = str(pathlib.Path(__file__).resolve().parents[2])
    env = os.environ.copy()
    env["PYTHONPATH"] = root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    if extra_env:
        env.update(extra_env)
    proc = subprocess.run(
        [sys.executable, "-c", _FRESH_SANDBOX_PRELUDE + script],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_isolated_first_pandas_import_without_matplotlib_restores_options() -> None:
    """The first isolated cell that imports pandas must succeed when matplotlib is missing."""
    pytest.importorskip("pandas")
    out = _run_fresh_sandbox_script(
        """
import sys

class _BlockMatplotlib:
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "matplotlib" or fullname.startswith("matplotlib."):
            raise ModuleNotFoundError("No module named 'matplotlib'")
        return None

sys.meta_path.insert(0, _BlockMatplotlib())
first = run("import pandas as pd\\ndefault = pd.get_option('display.max_rows')\\npd.set_option('display.max_rows', 7)\\nresult = (default, pd.get_option('display.max_rows'))")
second = run("import pandas as pd\\nresult = pd.get_option('display.max_rows')")
print(json.dumps({"first": first, "second": second}))
"""
    )
    assert out["first"]["status"] == "ok", out["first"]
    assert out["first"]["result"][1] == 7
    assert out["second"]["status"] == "ok", out["second"]
    assert out["second"]["result"] == out["first"]["result"][0]


def test_timeout_during_matplotlib_import_keeps_the_timeout_reply() -> None:
    """A fallback-thread timeout during import matplotlib must still return EXECUTION_TIMEOUT."""
    pytest.importorskip("matplotlib")
    out = _run_fresh_sandbox_script(
        """
import sys
import threading
import time

box = {}

def cells():
    try:
        # The first cell on a worker can spend the 1 s limit before the script starts.
        warm = run_sandboxed_code(SandboxRequest(code="result = 0", timeout_sec=10))
        assert not RUNNER.drain()
        box["warm"] = warm

        class Slow:
            def find_spec(self, name, path=None, target=None):
                if name == "matplotlib.rcsetup":
                    time.sleep(2.5)
                return None

        sys.meta_path.insert(0, Slow())
        timed = run_sandboxed_code(SandboxRequest(code="import matplotlib", timeout_sec=1))
        box["timed"] = timed
        box["drained"] = RUNNER.drain()
        box["next"] = run_sandboxed_code(SandboxRequest(code="result = 1", timeout_sec=10))
        assert not RUNNER.drain()
    except BaseException as exc:
        box["error"] = repr(exc)

thread = threading.Thread(target=cells)
thread.start()
thread.join()
print(json.dumps(box))
"""
    )
    assert "error" not in out, out
    assert out["warm"]["status"] == "ok", out["warm"]
    assert out["timed"]["code"] == "EXECUTION_TIMEOUT", out["timed"]
    assert out["drained"] is False
    assert out["next"]["status"] == "ok", out["next"]


def test_first_pandas_and_pyplot_cell_keeps_matplotlib_date_converter() -> None:
    """Resetting pandas after the first pandas+pyplot cell must leave matplotlib's date converter."""
    pytest.importorskip("pandas")
    pytest.importorskip("matplotlib")
    out = _run_fresh_sandbox_script(
        """
first = run("import pandas as pd\\nimport matplotlib.pyplot as plt\\npd.set_option('display.max_rows', 7)\\nresult = 1")
second = run("import datetime as dt\\nimport matplotlib.pyplot as plt\\nplt.rcParams['date.converter'] = 'concise'\\nfig, ax = plt.subplots()\\nax.plot([dt.datetime(2026, 1, 1), dt.datetime(2026, 6, 1)], [1, 2])\\nfig.canvas.draw()\\nresult = [t.get_text() for t in ax.get_xticklabels()]\\nplt.close('all')")
print(json.dumps({"first": first, "second": second}))
"""
    )
    assert out["first"]["status"] == "ok", out["first"]
    assert out["second"]["status"] == "ok", out["second"]
    assert "Feb" in out["second"]["result"]


def test_isolated_first_pyplot_import_keeps_matplotlibrc_and_restores_timezone(tmp_path: pathlib.Path) -> None:
    """A first pyplot import must keep matplotlibrc and undo a timezone change."""
    pytest.importorskip("matplotlib")
    rc_path = tmp_path / "matplotlibrc"
    rc_path.write_text("font.size: 17\n", encoding="utf-8")
    out = _run_fresh_sandbox_script(
        """
first = run("import matplotlib.pyplot as plt\\norig = plt.rcParams['timezone']\\nplt.rcParams['timezone'] = 'Asia/Tokyo'\\nresult = orig")
second = run("import matplotlib.pyplot as plt\\nresult = (float(plt.rcParams['font.size']), plt.rcParams['timezone'])")
print(json.dumps({"first": first, "second": second}))
""",
        extra_env={"MATPLOTLIBRC": str(rc_path)},
    )
    assert out["first"]["status"] == "ok", out["first"]
    assert out["second"]["status"] == "ok", out["second"]
    assert out["second"]["result"] == [17.0, out["first"]["result"]]


def test_isolated_raising_ne_option_does_not_break_later_cells(fresh_sandbox_sessions) -> None:
    pytest.importorskip("pandas")
    changed = sandbox_run(
        "class G:\n"
        "    def __call__(self, x): return 'x'\n"
        "    def __ne__(self, o): raise ValueError('ne')\n"
        "pd.set_option('display.float_format', G())\n"
        "result = 1"
    )
    assert changed["status"] == "ok", changed
    nxt = sandbox_run("result = 2")
    assert nxt["status"] == "ok", nxt
    assert nxt["result"] == 2
    restored = sandbox_run("result = pd.get_option('display.float_format')")
    assert restored["status"] == "ok", restored
    assert restored["result"] is None


def test_isolated_inplace_font_sans_serif_does_not_leak(fresh_sandbox_sessions) -> None:
    pytest.importorskip("matplotlib")
    loaded = sandbox_run("result = len(plt.rcParams)")
    assert loaded["status"] == "ok", loaded
    default = sandbox_run("result = list(plt.rcParams['font.sans-serif'][:2])")
    assert default["status"] == "ok", default
    changed = sandbox_run("plt.rcParams['font.sans-serif'].insert(0, 'Leaky')\nresult = 1")
    assert changed["status"] == "ok", changed
    nxt = sandbox_run("result = list(plt.rcParams['font.sans-serif'][:2])")
    assert nxt["status"] == "ok", nxt
    assert nxt["result"] == default["result"]
    assert "Leaky" not in nxt["result"]


_ISOLATED_SETTINGS_CASES = [
    pytest.param(
        "import decimal\ndecimal.getcontext().prec = 3\nresult = float(decimal.Decimal(200) / decimal.Decimal(3))",
        "import decimal\nresult = float(decimal.Decimal(200) / decimal.Decimal(3))",
        66.7,
        None,
        id="decimal_context",
    ),
    pytest.param(
        (
            "import decimal\n"
            "decimal.DefaultContext.prec = 3\n"
            "decimal.DefaultContext.traps[decimal.Inexact] = True\n"
            "result = [decimal.DefaultContext.prec, decimal.DefaultContext.traps[decimal.Inexact]]"
        ),
        "import decimal\nresult = [decimal.DefaultContext.prec, decimal.DefaultContext.traps[decimal.Inexact]]",
        [3, True],
        None,
        id="decimal_default_context",
    ),
    pytest.param(
        (
            "import decimal\n"
            "decimal.BasicContext.prec = 3\n"
            "decimal.BasicContext.traps[decimal.Inexact] = True\n"
            "result = [decimal.BasicContext.prec, decimal.BasicContext.traps[decimal.Inexact]]"
        ),
        "import decimal\nresult = [decimal.BasicContext.prec, decimal.BasicContext.traps[decimal.Inexact]]",
        [3, True],
        None,
        id="decimal_basic_context",
    ),
    pytest.param(
        (
            "import decimal\n"
            "decimal.ExtendedContext.prec = 3\n"
            "decimal.ExtendedContext.traps[decimal.Inexact] = True\n"
            "result = [decimal.ExtendedContext.prec, decimal.ExtendedContext.traps[decimal.Inexact]]"
        ),
        "import decimal\nresult = [decimal.ExtendedContext.prec, decimal.ExtendedContext.traps[decimal.Inexact]]",
        [3, True],
        None,
        id="decimal_extended_context",
    ),
    pytest.param(
        "import numpy as np\nnp.seterr(all='raise')\nresult = np.geterr()",
        "import numpy as np\nresult = np.geterr()",
        {"divide": "raise", "over": "raise", "under": "raise", "invalid": "raise"},
        "numpy",
        id="numpy_seterr",
    ),
    pytest.param(
        "import numpy as np\nnp.setbufsize(4096)\nresult = np.getbufsize()",
        "import numpy as np\nresult = np.getbufsize()",
        4096,
        "numpy",
        id="numpy_setbufsize",
    ),
    pytest.param(
        (
            "import numpy as np\n"
            "class Log:\n"
            "    def write(self, msg): pass\n"
            "    def __ne__(self, other): raise ValueError('ne')\n"
            "np.seterrcall(Log())\n"
            "result = np.geterrcall() is not None"
        ),
        "import numpy as np\nresult = np.geterrcall() is not None",
        True,
        "numpy",
        id="numpy_seterrcall",
    ),
    pytest.param(
        "import scipy.special as sc\nsc.seterr(singular='raise')\nresult = sc.geterr()['singular']",
        "import scipy.special as sc\nresult = sc.geterr()['singular']",
        "raise",
        "scipy",
        id="scipy_special_seterr",
    ),
    pytest.param(
        (
            "import warnings\n"
            "warnings.simplefilter('error')\n"
            "try:\n"
            "    warnings.warn('probe', UserWarning)\n"
            "    result = 'warned'\n"
            "except UserWarning:\n"
            "    result = 'raised'"
        ),
        (
            "import warnings\n"
            "try:\n"
            "    warnings.warn('probe', UserWarning)\n"
            "    result = 'warned'\n"
            "except UserWarning:\n"
            "    result = 'raised'"
        ),
        "raised",
        None,
        id="warnings_simplefilter",
    ),
    pytest.param(
        "import numpy as np\nnp.set_printoptions(precision=2)\nresult = np.get_printoptions()['precision']",
        "import numpy as np\nresult = np.get_printoptions()['precision']",
        2,
        "numpy",
        id="numpy_printoptions",
    ),
    pytest.param(
        "import sklearn\nsklearn.set_config(transform_output='pandas')\nresult = sklearn.get_config()['transform_output']",
        "import sklearn\nresult = sklearn.get_config()['transform_output']",
        "pandas",
        "sklearn",
        id="sklearn_config",
    ),
    pytest.param(
        "import calendar\ncalendar.setfirstweekday(6)\nresult = calendar.firstweekday()",
        "import calendar\nresult = calendar.firstweekday()",
        6,
        None,
        id="calendar_firstweekday",
    ),
]


@pytest.mark.parametrize("mutate,read,changed,module", _ISOLATED_SETTINGS_CASES)
def test_isolated_cells_do_not_leak_settings(
    fresh_sandbox_sessions, mutate: str, read: str, changed: Any, module: str | None
) -> None:
    if module is not None:
        pytest.importorskip(module)
    baseline = sandbox_run(read)
    assert baseline["status"] == "ok", baseline
    first = sandbox_run(mutate)
    assert first["status"] == "ok", first
    assert first["result"] == changed
    second = sandbox_run(read)
    assert second["status"] == "ok", second
    assert second["result"] == baseline["result"]


@pytest.mark.parametrize("mutate,read,changed,module", _ISOLATED_SETTINGS_CASES)
def test_failed_isolated_cell_restores_settings(
    fresh_sandbox_sessions, mutate: str, read: str, changed: Any, module: str | None
) -> None:
    if module is not None:
        pytest.importorskip(module)
    baseline = sandbox_run(read)
    assert baseline["status"] == "ok", baseline
    failed = sandbox_run(mutate + "\nraise ValueError('boom')")
    assert failed["status"] == "error", failed
    second = sandbox_run(read)
    assert second["status"] == "ok", second
    assert second["result"] == baseline["result"]


def test_shared_session_keeps_decimal_precision(fresh_sandbox_sessions) -> None:
    saved_ctx = decimal.getcontext()
    saved_copy = saved_ctx.copy()
    sid = "calc:shared-decimal-precision"
    try:
        first = sandbox_run(
            "import decimal\nctx = decimal.getcontext()\nctx.prec = 10\nresult = ctx.prec",
            session_id=sid,
        )
        assert first["status"] == "ok", first
        assert first["result"] == 10
        isolated = sandbox_run("result = 1")
        assert isolated["status"] == "ok", isolated
        second = sandbox_run(
            "import decimal\nctx.prec = 4\nresult = str(decimal.Decimal(1) / decimal.Decimal(3))",
            session_id=sid,
        )
        assert second["status"] == "ok", second
        assert second["result"] == "0.3333"
    finally:
        decimal.setcontext(saved_ctx)
        saved_ctx.prec = saved_copy.prec


def test_failed_isolated_cell_exception_str_does_not_leak_decimal_prec(fresh_sandbox_sessions) -> None:
    baseline = sandbox_run("import decimal\nresult = decimal.getcontext().prec")
    assert baseline["status"] == "ok", baseline
    failed = sandbox_run(
        "import decimal\n"
        "class Boom(BaseException):\n"
        "    def __str__(self):\n"
        "        decimal.getcontext().prec = 3\n"
        "        return 'boom'\n"
        "raise Boom()"
    )
    assert failed["status"] == "error", failed
    after = sandbox_run("import decimal\nresult = decimal.getcontext().prec")
    assert after["status"] == "ok", after
    assert after["result"] == baseline["result"]


def test_isolated_import_installed_warning_filter_persists() -> None:
    """A warning filter installed when a module is first imported must stay for later isolated cells."""
    pytest.importorskip("statsmodels")
    out = _run_fresh_sandbox_script(
        """
code = (
    "import warnings\\n"
    "import numpy as np\\n"
    "import statsmodels.api as sm\\n"
    "rng = np.random.default_rng(0)\\n"
    "x = sm.add_constant(rng.normal(size=(60, 2)))\\n"
    "y = (x[:, 1] + rng.normal(size=60) > 0).astype(float)\\n"
    "with warnings.catch_warnings(record=True) as w:\\n"
    "    for _i in range(3):\\n"
    "        sm.Logit(y, x).fit(maxiter=1, disp=0)\\n"
    "result = [str(i.category.__name__) for i in w]\\n"
)
first = run("import warnings\\nwarnings.simplefilter('error')\\n" + code)
second = run(code)
probe = run("import warnings\\ntry:\\n    warnings.warn('probe', UserWarning)\\n    result = 'warned'\\nexcept UserWarning:\\n    result = 'raised'")
print(json.dumps({"first": first, "second": second, "probe": probe}))
"""
    )
    assert out["first"]["status"] == "ok", out["first"]
    assert out["first"]["result"] == ["ConvergenceWarning"] * 3
    assert out["second"]["status"] == "ok", out["second"]
    assert out["second"]["result"] == ["ConvergenceWarning"] * 3
    assert out["probe"]["status"] == "ok", out["probe"]
    assert out["probe"]["result"] == "warned"


def test_isolated_first_sklearn_import_preserves_env_defaults() -> None:
    """First-import sklearn reset must preserve SKLEARN_* environment defaults."""
    pytest.importorskip("sklearn")
    out = _run_fresh_sandbox_script(
        """
first = run("import sklearn\\norig = [sklearn.get_config()['working_memory'], sklearn.get_config()['assume_finite']]\\nsklearn.set_config(working_memory=512, assume_finite=False)\\nresult = orig")
second = run("import sklearn\\nresult = [sklearn.get_config()['working_memory'], sklearn.get_config()['assume_finite']]")
print(json.dumps({"first": first, "second": second}))
""",
        extra_env={"SKLEARN_WORKING_MEMORY": "256", "SKLEARN_ASSUME_FINITE": "1"},
    )
    assert out["first"]["status"] == "ok", out["first"]
    assert out["first"]["result"] == [256, True]
    assert out["second"]["status"] == "ok", out["second"]
    assert out["second"]["result"] == [256, True]


def test_isolated_first_numpy_and_sklearn_import_restore_defaults() -> None:
    """The first isolated cell that imports numpy or sklearn must reset to library defaults."""
    pytest.importorskip("numpy")
    pytest.importorskip("sklearn")
    out = _run_fresh_sandbox_script(
        """
np_first = run("pd = st = plt = 0\\nimport numpy as np\\nnp.seterr(all='raise')\\nnp.set_printoptions(precision=2)\\nnp.setbufsize(4096)\\nnp.seterrcall(lambda e, f: None)\\nresult = [np.geterr()['divide'], np.get_printoptions()['precision'], np.getbufsize(), np.geterrcall() is not None]")
np_second = run("import numpy as np\\nresult = [np.geterr()['divide'], np.get_printoptions()['precision'], np.getbufsize(), np.geterrcall() is not None]")
sk_first = run("import sklearn\\nsklearn.set_config(transform_output='pandas')\\nresult = sklearn.get_config()['transform_output']")
sk_second = run("import sklearn\\nresult = sklearn.get_config()['transform_output']")
print(json.dumps({"np_first": np_first, "np_second": np_second, "sk_first": sk_first, "sk_second": sk_second}))
"""
    )
    assert out["np_first"]["status"] == "ok", out["np_first"]
    assert out["np_first"]["result"] == ["raise", 2, 4096, True]
    assert out["np_second"]["status"] == "ok", out["np_second"]
    assert out["np_second"]["result"] == ["warn", 8, 8192, False]
    assert out["sk_first"]["status"] == "ok", out["sk_first"]
    assert out["sk_first"]["result"] == "pandas"
    assert out["sk_second"]["status"] == "ok", out["sk_second"]
    assert out["sk_second"]["result"] == "default"


def test_isolated_first_scipy_special_import_restores_defaults() -> None:
    """The first isolated cell that imports scipy.special must reset its error settings."""
    pytest.importorskip("scipy")
    out = _run_fresh_sandbox_script(
        """
first = run("import scipy.stats as st\\nimport scipy.special as sc\\nsc.seterr(singular='raise')\\nresult = sc.geterr()['singular']")
second = run("import scipy.special as sc\\nresult = sc.geterr()['singular']")
print(json.dumps({"first": first, "second": second}))
"""
    )
    assert out["first"]["status"] == "ok", out["first"]
    assert out["first"]["result"] == "raise"
    assert out["second"]["status"] == "ok", out["second"]
    assert out["second"]["result"] == "ignore"


@pytest.mark.parametrize(
    ("code", "expected_msg", "expected_user_tb", "expects_log"),
    [
        ("class Foo: pass\nFoo()", "A cell can't show a Foo.", None, False),
        ("from decimal import Decimal\nDecimal('sNaN')", "ValueError: cannot convert signaling NaN to float", None, True),
        (
            "class D(dict):\n    def items(self):\n        raise RuntimeError()\nD(a=1)",
            "RuntimeError",
            "<sandbox>",
            True,
        ),
        (
            "class D(dict):\n    def items(self):\n        return {}['price']\nD(a=1)",
            "KeyError: 'price'",
            "<sandbox>",
            True,
        ),
        (
            "class D(dict):\n    def items(self):\n        import socket\nD(a=1)",
            "Allow network access",
            "<sandbox>",
            True,
        ),
        (
            "x = 1\ny = 2\nmap(lambda v: 1/0, [1])",
            "Reading the map failed: ZeroDivisionError: division by zero",
            'File "<sandbox>", line 3',
            True,
        ),
        (
            "import matplotlib.pyplot as plt\nplt.plot([1, 2])\nplt.title(r'$\\frac{$')\nplt.gcf()",
            "ValueError:",
            None,
            True,
        ),
        (
            "class E(dict):\n    def __repr__(self):\n        raise RuntimeError('r')\n    def items(self):\n        raise RuntimeError('i')\n[E(a=1)]",
            "RuntimeError: i",
            "<sandbox>",
            True,
        ),
        (
            "class D(dict):\n    def items(self):\n        raise ValueError('Reading the rates')\nD(a=1)",
            "ValueError: Reading the rates",
            "<sandbox>",
            True,
        ),
    ],
    ids=[
        "unsupported",
        "snan",
        "empty_runtime",
        "keyerror",
        "import_hint",
        "map_div0",
        "mathtext_plot",
        "broken_repr",
        "user_prefix_collision",
    ],
)
def test_conversion_error_omits_internal_traceback_and_keeps_log(
    code: str,
    expected_msg: str,
    expected_user_tb: str | None,
    expects_log: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    if "matplotlib" in code:
        pytest.importorskip("matplotlib.pyplot")
    with caplog.at_level(logging.ERROR, logger="plugin.scripting.venv.venv_sandbox"):
        raw = sandbox_run(code)
    assert raw["status"] == "error", raw
    assert expected_msg in raw["message"]
    assert "traceback" not in raw
    assert "Traceback" not in raw["message"]
    assert ".py" not in raw["message"]
    user_tb = raw.get("user_traceback", "")
    assert ".py" not in user_tb
    if expected_user_tb is None:
        assert not user_tb
    else:
        assert expected_user_tb in user_tb
    logged = [r for r in caplog.records if "result conversion failed" in r.getMessage()]
    assert len(logged) == (1 if expects_log else 0)
    if expects_log:
        assert logged[0].exc_info is not None
