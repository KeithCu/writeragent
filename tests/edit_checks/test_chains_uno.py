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

# Three chains that pass and build small enough documents to run in about a minute.
_SEED = 3


@native_test(timeout=300)
def test_three_short_chains_repeat_the_same_calls_uno(ctx: Any) -> None:
    """Three planned chains pass, and running one again on a new document makes the same tool calls."""
    chains = plan_chains(ACTIONS, 3, seed=_SEED, min_length=2, max_length=3)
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
    assert last_calls, "the repeated chain made no tool call"
    assert again.skipped == records[2].skipped
    assert calls == last_calls
