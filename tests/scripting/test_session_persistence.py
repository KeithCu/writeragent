# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Shared-kernel session persistence for =PYTHON() (harness / sandbox level)."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from plugin.scripting.venv.venv_sandbox import reset_sandbox_session
from tests.scripting.sandbox_support import sandbox_run
from plugin.scripting.venv.worker_harness import _handle_request

pytestmark = pytest.mark.usefixtures("fresh_sandbox_sessions")


def test_shared_session_persists_variables():
    sid = "calc:test-wb-1"
    r1 = sandbox_run("x = 41\nresult = x + 1", None, session_id=sid)
    assert r1["status"] == "ok"
    assert r1["result"] == 42
    r2 = sandbox_run("result = x + 1", None, session_id=sid)
    assert r2["status"] == "ok"
    assert r2["result"] == 42


def test_shared_kernel_persists_across_simulated_recalc():
    """Shared kernel keeps globals across separate execute calls (no reset between recalcs)."""
    sid = "calc:recalc-sim"
    r1 = sandbox_run("counter = 0\ncounter += 1\nresult = counter", None, session_id=sid)
    assert r1["status"] == "ok"
    assert r1["result"] == 1
    # Second invocation simulates another recalc pass without reset_python_session.
    r2 = sandbox_run("counter += 1\nresult = counter", None, session_id=sid)
    assert r2["status"] == "ok"
    assert r2["result"] == 2
    r3 = sandbox_run("result = counter", None, session_id=sid)
    assert r3["status"] == "ok"
    assert r3["result"] == 2


def test_cross_session_isolation():
    sandbox_run("x = 10", None, session_id="calc:a")
    r = sandbox_run("result = x", None, session_id="calc:b")
    assert r["status"] == "error"


def test_reset_session_clears_namespace():
    sid = "calc:reset-me"
    sandbox_run("x = 1", None, session_id=sid)
    assert reset_sandbox_session(sid)["status"] == "ok"
    r = sandbox_run("result = x", None, session_id=sid)
    assert r["status"] == "error"


def test_reset_sandbox_session_idempotent():
    sid = "calc:twice"
    assert reset_sandbox_session(sid)["status"] == "ok"
    assert reset_sandbox_session(sid)["status"] == "ok"


def test_handle_request_reset_session_action():
    sid = "calc:via-action"
    sandbox_run("x = 99", None, session_id=sid)
    res = _handle_request({"action": "reset_session", "session_id": sid})
    assert res["status"] == "ok"
    r = sandbox_run("result = x", None, session_id=sid)
    assert r["status"] == "error"


def test_run_code_in_user_venv_forwards_session_id():
    from plugin.scripting.venv_worker import run_code_in_user_venv

    with patch("plugin.scripting.venv_worker.get_worker_manager") as mock_mgr:
        manager = MagicMock()
        mock_mgr.return_value = (manager, None)
        manager.execute.return_value = {"status": "ok", "result": 1}
        run_code_in_user_venv("result = 1", session_id="calc:wb1")
        manager.execute.assert_called_once()
        req = manager.execute.call_args.args[0]
        assert req.session_id == "calc:wb1"


def test_shared_session_result_does_not_hijack_subsequent_last_expression_cells():
    """Issue #388: result = ... in one cell must not hijack later cells relying on last-expression."""
    sid = "calc:test-issue-388"
    # Cell 1: B1
    r1 = sandbox_run("x = 10", None, session_id=sid)
    assert r1["status"] == "ok"
    assert r1["result"] == 10

    # Cell 2: D1
    r2 = sandbox_run("x + 1", None, session_id=sid)
    assert r2["status"] == "ok"
    assert r2["result"] == 11

    # Cell 3: D8 (KPI cell assigning explicit result)
    r3 = sandbox_run("result = 3900.5", None, session_id=sid)
    assert r3["status"] == "ok"
    assert r3["result"] == 3900.5

    # Re-evaluate Cell 1 (B1): must still return 10, not 3900.5
    r4 = sandbox_run("x = 10", None, session_id=sid)
    assert r4["status"] == "ok"
    assert r4["result"] == 10

    # Re-evaluate Cell 2 (D1): must still return 11, not 3900.5
    r5 = sandbox_run("x + 1", None, session_id=sid)
    assert r5["status"] == "ok"
    assert r5["result"] == 11

    # Later cell may still *use* result as a shared-kernel variable.
    r6 = sandbox_run("result * 2", None, session_id=sid)
    assert r6["status"] == "ok"
    assert r6["result"] == 7801.0


def test_shared_session_failed_cell_does_not_poison_result():
    """A cell failing execution must not leave leftover result in state for next cell."""
    sid = "calc:test-error-path"
    # Cell assigning result
    r1 = sandbox_run("result = 500", None, session_id=sid)
    assert r1["result"] == 500

    # Failed cell
    r2 = sandbox_run("1 / 0", None, session_id=sid)
    assert r2["status"] == "error"

    # Next cell relying on last-expression: must not see 500
    r3 = sandbox_run("y = 77", None, session_id=sid)
    assert r3["status"] == "ok"
    assert r3["result"] == 77

    # Failed assignment in this cell must not stick; last successful result remains usable.
    r4 = sandbox_run("result = 1 / 0", None, session_id=sid)
    assert r4["status"] == "error"
    r5 = sandbox_run("result * 2", None, session_id=sid)
    assert r5["status"] == "ok"
    assert r5["result"] == 1000


def test_shared_session_data_and_ranges_isolation():
    """data and ranges must be reset when a cell does not pass data arguments."""
    sid = "calc:test-data-isolation"
    # Cell 1 passes data
    r1 = sandbox_run("result = len(ranges)", [[1.0, 2.0], [3.0, 4.0]], session_id=sid)
    assert r1["status"] == "ok"
    assert r1["result"] == 1

    # Cell 2 passes no data: data must be None and ranges must be empty list
    r2 = sandbox_run("data is None and ranges == []", None, session_id=sid)
    assert r2["status"] == "ok"
    assert r2["result"] is True


def test_rebind_result_to_same_singleton_survives_trailing_statement():
    """A trailing statement must not hide ``result = <singleton>``.

    Egress must not treat ``current is not prior_result`` as a rebind when the
    value is a singleton or the same list object. A trailing ``pass`` must not
    clear ``result`` after ``result = <singleton>``.
    """
    sid = "calc:test-result-singleton"
    assert sandbox_run("result = 5", None, session_id=sid)["result"] == 5
    again = sandbox_run("result = 5\npass", None, session_id=sid)
    assert again["status"] == "ok", again
    assert again["result"] == 5
    trailed = sandbox_run("x = 1\nresult = 5\npass", None, session_id=sid)
    assert trailed["result"] == 5
    assert sandbox_run("result = None\npass", None, session_id=sid)["result"] is None
    assert sandbox_run("result = True\npass", None, session_id=sid)["result"] is True
    assert sandbox_run("result = 'a'\npass", None, session_id=sid)["result"] == "a"
    assert sandbox_run("result = [1]", None, session_id=sid)["result"] == [1]
    extended = sandbox_run("result += [2]\npass", None, session_id=sid)
    assert extended["status"] == "ok", extended
    assert extended["result"] == [1, 2]
    # A store inside a function does not write the module ``result``.
    nested = sandbox_run("def f():\n    result = 9\npass", None, session_id=sid)
    assert nested["status"] == "ok", nested
    assert nested["result"] is None
    comp = sandbox_run("[result for result in [9]]\npass", None, session_id=sid)
    assert comp["status"] == "ok", comp
    assert comp["result"] is None
    # Last-expression cells still must not see the leftover list.
    later = sandbox_run("1 + 1", None, session_id=sid)
    assert later["result"] == 2


def test_scan_user_code_ignores_nested_scopes():
    from plugin.scripting.venv.venv_sandbox import _scan_user_code

    def binds(code: str, name: str) -> bool:
        scanned = _scan_user_code(code)
        return scanned is not None and name in scanned[0]

    assert binds("result = 5\npass", "result")
    assert binds("result += [2]", "result")
    assert binds("for result in [5]:\n    pass", "result")
    assert not binds("def f():\n    result = 9\npass", "result")
    assert not binds("class C:\n    result = 5", "result")
    assert not binds("result: int\npass", "result")
    assert binds("result: int = 5", "result")
    assert not binds("[result for result in [9]]", "result")
    assert not binds("[(result := x) for x in [1]]", "result")
    # The iter runs on the module state. The executor rejects := today;
    # the visitor still has to see it.
    assert binds("[x for x in (result := 5)]", "result")
    assert not binds("a: [result := int]\npass", "result")


def test_shared_session_multiple_explicit_result_assignments():
    """Explicit result assignments in sequence each return their own value."""
    sid = "calc:test-multi-result"
    r1 = sandbox_run("result = 42", None, session_id=sid)
    assert r1["result"] == 42
    r2 = sandbox_run("result = 99", None, session_id=sid)
    assert r2["result"] == 99
    r3 = sandbox_run("z = 123", None, session_id=sid)
    assert r3["result"] == 123


def test_shared_session_unexecuted_result_assignment_returns_last_expression():
    """A branch that assigns result without executing must not return the previous cell's result."""
    sid = "calc:test-unexecuted-result"
    assert sandbox_run("result = 42", None, session_id=sid)["result"] == 42

    skipped_if = sandbox_run("if False:\n    result = 5\n100", None, session_id=sid)
    assert skipped_if["status"] == "ok", skipped_if
    assert skipped_if["result"] == 100

    skipped_read = sandbox_run("x = result\nif False:\n    result = 99\n101", None, session_id=sid)
    assert skipped_read["status"] == "ok", skipped_read
    assert skipped_read["result"] == 101

    skipped_for = sandbox_run("for result in []:\n    pass\n102", None, session_id=sid)
    assert skipped_for["status"] == "ok", skipped_for
    assert skipped_for["result"] == 102

    uncalled_fn = sandbox_run("def f():\n    global result\n    result = 5\n103", None, session_id=sid)
    assert uncalled_fn["status"] == "ok", uncalled_fn
    assert uncalled_fn["result"] == 103

    failed_rhs = sandbox_run("try:\n    result = 1 / 0\nexcept ZeroDivisionError:\n    pass\n104", None, session_id=sid)
    assert failed_rhs["status"] == "ok", failed_rhs
    assert failed_rhs["result"] == 104

    called_same_singleton = sandbox_run("f()\n105", None, session_id=sid)
    assert called_same_singleton["status"] == "ok", called_same_singleton
    assert called_same_singleton["result"] == 5

    taken_same_singleton = sandbox_run("if True:\n    result = 5\n106", None, session_id=sid)
    assert taken_same_singleton["status"] == "ok", taken_same_singleton
    assert taken_same_singleton["result"] == 5

    loop_ran = sandbox_run("for result in [5]:\n    pass\n107", None, session_id=sid)
    assert loop_ran["status"] == "ok", loop_ran
    assert loop_ran["result"] == 5

    assert sandbox_run("result = [1]", None, session_id=sid)["result"] == [1]
    aug = sandbox_run("result += [2]\npass", None, session_id=sid)
    assert aug["status"] == "ok", aug
    assert aug["result"] == [1, 2]

    with_ctx = sandbox_run(
        "class C:\n"
        "    def __enter__(self): return 7\n"
        "    def __exit__(self, *a): return False\n"
        "with C() as result:\n"
        "    pass\n"
        "108",
        None,
        session_id=sid,
    )
    assert with_ctx["status"] == "ok", with_ctx
    assert with_ctx["result"] == 7

    # Python deletes the ``except ... as name`` target when the handler exits,
    # so ``result`` is unbound afterward and the trailing expression wins.
    caught = sandbox_run(
        "try:\n"
        "    1 / 0\n"
        "except ZeroDivisionError as result:\n"
        "    pass\n"
        "109",
        None,
        session_id=sid,
    )
    assert caught["status"] == "ok", caught
    assert caught["result"] == 109


def test_shared_session_init_helper_global_result_does_not_return_stale_result():
    """A ``global result`` store in an init helper writes the init state, not the cell's state."""
    sid = "calc:init-helper-global-result"
    init_kwargs = {
        "init_session_id": f"{sid}:init",
        "init_script": "def setres():\n    global result\n    result = 42\n    return 'called'\n",
        "init_script_hash": "v1",
    }
    first = sandbox_run("result = 1", None, session_id=sid, **init_kwargs)
    assert first["status"] == "ok" and first["result"] == 1, first
    second = sandbox_run("setres()\n7", None, session_id=sid, **init_kwargs)
    assert second["status"] == "ok" and second["result"] == 7, second
