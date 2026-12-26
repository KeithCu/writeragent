# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Native tests for running edit checks inside soffice (:mod:`tests.edit_checks.inproc_worker`).

Each test starts a real edit-check worker with its own LibreOffice and plants an action that
hangs or kills that LibreOffice. ``PLANTED_ACTIONS`` is imported by the job inside it.
"""

from __future__ import annotations

import os
import random
import sys
import time
import unittest
from typing import Any

from plugin.testing_runner import native_test
from tests.edit_checks.core import Action
from tests.edit_checks.run import SequenceRecord, run_sequences


def _hang(_snap: Any, _rng: random.Random) -> None:
    while True:
        time.sleep(0.1)


def _crash(_snap: Any, _rng: random.Random) -> None:
    os._exit(13)


PLANTED_ACTIONS: tuple[Action[Any, Any], ...] = (
    Action(name="planted hang", tool="", area="planted", make=_hang),
    Action(name="planted crash", tool="", area="planted", make=_crash),
)


def _run_planted(planted: str, *, timeout: int) -> list[SequenceRecord]:
    if sys.platform != "linux":
        raise unittest.SkipTest("run.py's own LibreOffice workers are only exercised on Linux")
    records, _rc = run_sequences(
        [["replace a word"], [planted], ["add a paragraph after"]],
        timeout=timeout,
        plants="tests.edit_checks.test_inproc_worker_uno",
    )
    assert [r.names for r in records] == [["replace a word"], [planted], ["add a paragraph after"]]
    assert [r.not_run for r in records] == [False, False, False]
    assert not records[0].failures and not records[2].failures, records
    return records


@native_test(timeout=240)
def test_endless_loop_times_out_and_next_chain_runs_uno(ctx: Any) -> None:
    records = _run_planted("planted hang", timeout=30)
    assert [f["check"] for f in records[1].failures] == ["timeout"], records[1].failures


@native_test(timeout=240)
def test_crash_fails_only_its_own_chain_uno(ctx: Any) -> None:
    records = _run_planted("planted crash", timeout=60)
    assert [f["check"] for f in records[1].failures] == ["worker"], records[1].failures
