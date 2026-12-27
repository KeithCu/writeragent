# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Native tests for running edit checks inside soffice (:mod:`tests.edit_checks.inproc_worker`).

Each test starts a real edit-check worker with its own LibreOffice. Some plant an action that
hangs or kills that LibreOffice; ``PLANTED_ACTIONS`` is imported by the job inside it.
"""

from __future__ import annotations

import os
import random
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from plugin.testing_runner import native_test
from tests.edit_checks.chains import Chain
from tests.edit_checks.core import Action
from tests.edit_checks.recipes import BASIC_RECIPE
from tests.edit_checks.squares import Square
from tests.edit_checks.run import (
    SequenceRecord,
    run_chains,
    run_file_sequences,
    run_map_squares,
    run_sequences,
    run_shrink,
    shrink_targets,
)
from tests.writer.corpus_fixture import LETTER, write_word_contract


def _hang(_snap: Any, _rng: random.Random) -> None:
    while True:
        time.sleep(0.1)


def _crash(_snap: Any, _rng: random.Random) -> None:
    os._exit(13)


PLANTED_ACTIONS: tuple[Action[Any, Any], ...] = (
    Action(name="planted hang", tool="", area="planted", make=_hang),
    Action(name="planted crash", tool="", area="planted", make=_crash),
)


def _linux_only() -> None:
    if sys.platform != "linux":
        raise unittest.SkipTest("run.py's own LibreOffice workers are only exercised on Linux")


def _run_planted(planted: str, *, timeout: int) -> list[SequenceRecord]:
    _linux_only()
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
    # Each chain gets its own watchdog; the two normal chains finish in ~1-2s each.
    records = _run_planted("planted hang", timeout=20)
    assert [f["check"] for f in records[1].failures] == ["timeout"], records[1].failures


@native_test(timeout=240)
def test_crash_fails_only_its_own_chain_uno(ctx: Any) -> None:
    records = _run_planted("planted crash", timeout=60)
    assert [f["check"] for f in records[1].failures] == ["worker"], records[1].failures


@native_test(timeout=240)
def test_crashing_chain_inside_libreoffice_leaves_the_next_chain_running_uno(ctx: Any) -> None:
    _linux_only()
    chains = [Chain(1, ["planted crash"], BASIC_RECIPE), Chain(2, ["replace a word"], BASIC_RECIPE)]
    records, _rc = run_chains(chains, timeout=60, plants="tests.edit_checks.test_inproc_worker_uno")
    assert [[f["check"] for f in r.failures] for r in records] == [["worker"], []], records
    assert [(r.flaky, r.not_run) for r in records] == [(False, False), (False, False)]


@native_test(timeout=240)
def test_shrink_inside_libreoffice_drops_the_edit_a_crash_does_not_need_uno(ctx: Any) -> None:
    _linux_only()
    plants = "tests.edit_checks.test_inproc_worker_uno"
    records, _rc = run_sequences([["add a comment", "planted crash"]], timeout=60, plants=plants)
    [result] = run_shrink(shrink_targets(records), records, timeout=60, plants=plants)
    assert result["reproduced"], result
    assert result["names"] == ["planted crash"], result


@native_test(timeout=240)
def test_impress_rebuild_after_a_selected_comment_keeps_libreoffice_alive_uno(ctx: Any) -> None:
    """``slide_rename`` leaves a comment marker selected, which the next chain's rebuild removes."""
    _linux_only()
    records, _rc = run_sequences([["slide_rename"], ["slide_delete"]], app="impress", timeout=60)
    assert [r.not_run for r in records] == [False, False]
    # Only a lost or hung LibreOffice counts: before 26.8, undoing a slide delete renames
    # shapes, which the checks report (impress_known_failures_for_version).
    assert not [f for r in records for f in r.failures if f["check"] in ("worker", "timeout")], records


@native_test(timeout=240)
def test_a_new_picture_is_in_the_saved_copy_inside_libreoffice_uno(ctx: Any) -> None:
    """Inside soffice no layout runs on its own, so ``writer_snapshot`` runs one before it reads the draw page."""
    _linux_only()
    [record], _rc = run_map_squares([Square.parse("body/picture/after/plain")], timeout=120, workers=1)
    assert record.verdict == "passed", record


@native_test(timeout=240)
def test_files_run_inside_libreoffice_uno(ctx: Any) -> None:
    _linux_only()
    folder = Path(tempfile.mkdtemp(prefix="writeragent-edit-checks-inproc-uno-")).resolve()
    try:
        contract = folder / "01_contract.docx"
        letter = folder / "02_letter.docx"
        not_word = folder / "03_not_a_word_file.docx"
        write_word_contract(contract)
        LETTER.write(letter)
        not_word.write_bytes(b"This is plain text, not a Word file at all.\n")
        sequences = [["replace a word"], ["add a comment"]]
        records, _rc = run_file_sequences([contract, letter, not_word], sequences, seed=1, timeout=60)
        assert [(Path(r.file).name, r.names, bool(r.unusable)) for r in records] == [
            ("01_contract.docx", ["replace a word"], False),
            ("01_contract.docx", ["add a comment"], False),
            ("02_letter.docx", ["replace a word"], False),
            ("02_letter.docx", ["add a comment"], False),
            ("03_not_a_word_file.docx", [], True),
        ], records
        assert not any(r.failures or r.not_run for r in records), records
    finally:
        shutil.rmtree(folder, ignore_errors=True)
