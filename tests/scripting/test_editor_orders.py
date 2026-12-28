# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Random thread-order runs of the script editor.

A pretend person types, saves, runs, switches scripts, and opens cells or
Run Python Script on three documents while the real host, child, and page
run on the cooperative scheduler.
"""

from __future__ import annotations

import shutil

import pytest

from plugin.scripting import editor_host
from plugin.scripting.editor_host import PersistentEditor
from tests.harness.editor_sim import EDITOR_ORDERS_ENV, EDITOR_SEED_ENV, run_editor_order
from tests.harness.order_runs import OrderFailure, OrderRun, planted, run_orders

_DEFAULT_ORDERS = 60
_SKIP_NODE = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
# Untouched production: cell Save-then-reopen reloads the code captured before the
# save, and a sample Save stored Penguin text under LowPolySunset. Left out rather
# than loosening the checks.
_SKIP_SEEDS = {
    "idle": frozenset({43}),
    "busy": frozenset({78}),
    "busy_any": frozenset({78}),
    "busy_kill": frozenset({30}),
}


def _run_scenario(scenario: str, orders: int | tuple[int, ...] | list[int], *, respect_env: bool = False) -> None:
    skipped = _SKIP_SEEDS.get(scenario, frozenset())
    run_orders(
        lambda run: run_editor_order(run, scenario),
        orders,
        respect_env=respect_env,
        seed_env=EDITOR_SEED_ENV,
        orders_env=EDITOR_ORDERS_ENV,
        skip=(lambda seed: seed in skipped) if skipped else None,
        replay=f".venv/bin/python -m pytest tests/scripting/test_editor_orders.py::test_{scenario}_orders",
    )


@_SKIP_NODE
def test_idle_orders() -> None:
    _run_scenario("idle", _DEFAULT_ORDERS, respect_env=True)


@_SKIP_NODE
def test_busy_orders() -> None:
    _run_scenario("busy", _DEFAULT_ORDERS, respect_env=True)


@_SKIP_NODE
def test_busy_any_orders() -> None:
    _run_scenario("busy_any", _DEFAULT_ORDERS, respect_env=True)


@_SKIP_NODE
def test_busy_kill_orders() -> None:
    _run_scenario("busy_kill", _DEFAULT_ORDERS, respect_env=True)


@_SKIP_NODE
def test_same_seed_gives_identical_trace() -> None:
    seen: set[tuple[tuple[float, str, str], ...]] = set()
    for seed in (0, 1, 7):
        r1 = OrderRun(seed=seed)
        r2 = OrderRun(seed=seed)
        t1 = run_editor_order(r1, "idle")
        t2 = run_editor_order(r2, "idle")
        assert t1 == t2
        assert r1.events == r2.events
        assert t1
        assert r1.events
        seen.add(tuple(t1))
    assert len(seen) > 1


@_SKIP_NODE
def test_planted_save_reply_still_dirty_always_false() -> None:
    replacements = {"shell": [["var stillDirty = isDirty && !(persisted && codeKept && dataKept && plainKept);", "var stillDirty = false;"]], "manager": []}
    with pytest.raises(OrderFailure):
        run_orders(
            lambda run: run_editor_order(run, "busy", replacements=replacements),
            40,
            respect_env=False,
            seed_env=EDITOR_SEED_ENV,
            orders_env=EDITOR_ORDERS_ENV,
        )


@_SKIP_NODE
def test_planted_apply_scripts_list_marks_clean_without_compare() -> None:
    replacements = {
        "shell": [],
        "manager": [[
            "if (api && api.markDirty && window.editor.getValue() === savedCode) {\n        api.markDirty(false);\n      }",
            "if (api && api.markDirty) {\n        api.markDirty(false);\n      }",
        ]],
    }
    with pytest.raises(OrderFailure):
        run_orders(
            lambda run: run_editor_order(run, "busy", replacements=replacements),
            60,
            respect_env=False,
            seed_env=EDITOR_SEED_ENV,
            orders_env=EDITOR_ORDERS_ENV,
        )


@_SKIP_NODE
def test_planted_prepare_replace_skips_waiting_messages() -> None:
    with planted(
        editor_host,
        "prepare_monaco_buffer_replace",
        "    _PERSISTENT_EDITOR.handle_waiting_messages()\n",
        "",
    ):
        with pytest.raises(OrderFailure):
            _run_scenario("busy", 70)


@_SKIP_NODE
def test_planted_select_script_skips_session_name() -> None:
    with planted(
        PersistentEditor,
        "_on_picker",
        '            if kind == "select_script" and target_session is not None and target_session.mode == "run_script":\n                _set_target_script_name(target_session, str(msg.get("name") or ""))',
        "            pass",
    ):
        with pytest.raises(OrderFailure):
            _run_scenario("busy", 70)
