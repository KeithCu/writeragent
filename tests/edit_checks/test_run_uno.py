# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Native UNO test for running Writer edit checks over a folder of files (:mod:`tests.edit_checks.run`)."""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path
from typing import Any

from plugin.testing_runner import native_test
from tests.edit_checks.run import discover_files, load_jsonl, run_files_in_session
from tests.writer.corpus_fixture import LETTER, write_word_contract


@native_test(timeout=180)
def test_run_writer_edits_on_folder_of_files_uno(ctx: Any) -> None:
    """Run three edits on two corpus .docx files plus one non-Word file; originals stay byte-for-byte identical."""
    tmp_root = Path(tempfile.mkdtemp(prefix="writeragent-edit-checks-files-uno-")).resolve()
    try:
        folder = tmp_root / "inputs"
        folder.mkdir()
        contract_path = folder / "01_contract.docx"
        letter_path = folder / "02_letter.docx"
        not_word_path = folder / "03_not_a_word_file.docx"

        write_word_contract(contract_path)
        LETTER.write(letter_path)
        not_word_path.write_bytes(b"This is plain text, not a Word file at all.\n")

        before_bytes = {p.name: p.read_bytes() for p in (contract_path, letter_path, not_word_path)}
        before_entries = sorted(p.name for p in folder.iterdir())

        files = discover_files(folder)
        assert [p.name for p in files] == ["01_contract.docx", "02_letter.docx", "03_not_a_word_file.docx"]

        sequences = [["replace a word"], ["add a paragraph after"], ["add a comment"]]
        out_path = tmp_root / "results.jsonl"
        with out_path.open("w", encoding="utf-8") as handle:
            run_files_in_session(ctx, files, sequences, seed=1, timeout=60, out_handle=handle)

        records = load_jsonl(out_path)
        by_name: dict[str, list[Any]] = {}
        for rec in records:
            by_name.setdefault(Path(rec.file).name, []).append(rec)

        assert set(by_name) == {"01_contract.docx", "02_letter.docx", "03_not_a_word_file.docx"}

        contract_recs = by_name["01_contract.docx"]
        assert len(contract_recs) == 3
        assert [r.names for r in contract_recs] == sequences
        assert all(not r.unusable and r.file_size == len(before_bytes["01_contract.docx"]) for r in contract_recs)
        assert {"comments", "fields"} <= set(contract_recs[0].tags)

        letter_recs = by_name["02_letter.docx"]
        assert len(letter_recs) == 3
        assert [r.names for r in letter_recs] == sequences
        assert all(not r.unusable and r.file_size == len(before_bytes["02_letter.docx"]) for r in letter_recs)
        assert {"tables", "header_footer_table", "pictures", "fields"} <= set(letter_recs[0].tags)

        for rec in (*contract_recs, *letter_recs):
            assert not rec.not_run, f"{Path(rec.file).name} {rec.names} was marked not_run"
            assert not rec.failures, f"{Path(rec.file).name} {rec.names} failed: {rec.failures}"

        bad_recs = by_name["03_not_a_word_file.docx"]
        assert len(bad_recs) == 1
        assert bad_recs[0].unusable
        assert bad_recs[0].names == []
        assert bad_recs[0].file_size == len(before_bytes["03_not_a_word_file.docx"])

        # Original folder and every original file are untouched byte for byte.
        assert sorted(p.name for p in folder.iterdir()) == before_entries
        after_bytes = {p.name: p.read_bytes() for p in (contract_path, letter_path, not_word_path)}
        assert after_bytes == before_bytes
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)
