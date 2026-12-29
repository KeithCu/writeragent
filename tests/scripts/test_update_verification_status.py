# WriterAgent — tests for scripts/update_verification_status.py
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import json
from pathlib import Path

from scripts import update_verification_status as uvs


def test_repo_verification_status_entries_exist() -> None:
    data = json.loads(uvs.STATUS_FILE.read_text(encoding="utf-8"))
    assert uvs.find_missing_entries(data) == []


def test_find_missing_entries_reports_missing_file_and_symbol(tmp_path: Path) -> None:
    mod = tmp_path / "plugin" / "framework" / "sample.py"
    mod.parent.mkdir(parents=True)
    mod.write_text("def present():\n    return 1\n", encoding="utf-8")
    data = {
        "framework": {
            "sample.py": {"functions_contracted": ["present", "gone"]},
            "missing.py": {"functions_contracted": ["anything"]},
        }
    }
    problems = uvs.find_missing_entries(data, root=tmp_path)
    assert problems == [
        "Missing symbol 'gone' in plugin/framework/sample.py",
        "Missing module file: plugin/framework/missing.py",
    ]


def test_update_status_returns_nonzero_without_rewriting_on_error(tmp_path: Path) -> None:
    status_file = tmp_path / "verification_status.json"
    raw = json.dumps({"framework": {"absent.py": {"functions_contracted": ["fn"]}}})
    status_file.write_text(raw, encoding="utf-8")
    assert uvs.update_status(status_file=status_file, root=tmp_path) == 1
    assert status_file.read_text(encoding="utf-8") == raw
