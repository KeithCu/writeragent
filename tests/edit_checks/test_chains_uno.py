# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Native UNO test running random edit chains on random Writer documents (``run.py --chains``)."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

from plugin.testing_runner import native_test
from plugin.tests.testing_utils import TestingFactory
from tests.edit_checks.chains import plan_chains
from tests.edit_checks.run import run_chains_in_session
from tests.edit_checks.writer_actions import ACTIONS

# A fixed list, so that adding a Writer action does not change which chains this test runs.
_NAMES = (
    "add a paragraph at the start",
    "add a paragraph at the end",
    "set the header text",
    "add a paragraph after",
    "format a word directly",
    "add a comment",
)
# With these names, this seed builds small documents without tables and every edit finds a target.
_SEED = 487


@native_test(timeout=300)
def test_three_short_chains_repeat_the_same_calls_uno(ctx: Any) -> None:
    """Three planned chains pass, and running one again on a new document makes the same tool calls."""
    by_name = {action.name: action for action in ACTIONS}
    chains = plan_chains([by_name[name] for name in _NAMES], 3, seed=_SEED, min_length=2, max_length=3)
    jobs = [(list(c.names), c.recipe.to_json(), c.seed) for c in chains]
    calls: list[tuple[str, dict[str, Any]]] = []
    real_exec = TestingFactory.execute_tool

    def recording_exec(doc: Any, exec_ctx: Any, tool: str, args: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        calls.append((tool, dict(args)))
        return real_exec(doc, exec_ctx, tool, args, **kwargs)

    with patch.object(TestingFactory, "execute_tool", side_effect=recording_exec):
        records = run_chains_in_session(ctx, jobs[:2])
        before_last = len(calls)
        records += run_chains_in_session(ctx, jobs[2:])
        last_calls = calls[before_last:]
        calls.clear()
        [again] = run_chains_in_session(ctx, jobs[2:])

    for record in records:
        assert not record.failures, f"chain {record.names} seed={record.seed} failed: {record.failures}"
        assert len(record.names) - len(record.skipped) >= 2, f"chain {record.names} skipped {record.skipped}"
    assert last_calls, "the repeated chain made no tool call"
    assert again.skipped == records[2].skipped
    assert calls == last_calls
