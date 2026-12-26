# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Native UNO test shrinking a chain that fails from a planted fault (``run.py --shrink``)."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

from plugin.testing_runner import native_test
from plugin.tests.testing_utils import TestingFactory
from tests.edit_checks.faults import fault_other_para_text_changes
from tests.edit_checks.recipes import Part, Recipe
from tests.edit_checks.run import run_chains_in_session, shrink_in_session, shrink_targets

_CHAIN = [
    "add a paragraph at the start",
    "set the header text",
    "add a paragraph at the end",
    "format a word directly",
    "add a comment",
    "add a paragraph after",
]
_RECIPE = Recipe("shrink", (Part("heading"), Part("paragraph"), Part("paragraph"), Part("bullet_list")))


@native_test(timeout=300)
def test_planted_two_edit_fault_is_shrunk_to_those_two_uno(ctx: Any) -> None:
    """A fault that needs the header edit and then the comment edit leaves only those two of six edits."""
    real_exec = TestingFactory.execute_tool
    header_set_on: Any = None

    def faulty_exec(doc: Any, exec_ctx: Any, tool: str, args: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        nonlocal header_set_on
        result = real_exec(doc, exec_ctx, tool, args, **kwargs)
        if tool == "page_set_header_footer_text":
            header_set_on = doc
        elif tool == "comment_add" and header_set_on is doc:
            fault_other_para_text_changes(doc)
        return result

    with patch.object(TestingFactory, "execute_tool", side_effect=faulty_exec):
        records = run_chains_in_session(ctx, [(_CHAIN, _RECIPE.to_json(), 7)])
        targets = [target for target in shrink_targets(records) if target["check"] == "neighbours"]
        assert targets, f"the planted fault was not found: {records[0].failures}"
        [result] = shrink_in_session(ctx, targets[:1])

    assert result["reproduced"], result
    assert result["names"] == ["set the header text", "add a comment"], result
    assert len(Recipe.from_json(result["recipe"]).parts) < len(_RECIPE.parts), result
