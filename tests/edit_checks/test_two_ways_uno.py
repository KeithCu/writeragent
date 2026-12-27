# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Native test for a small part of :mod:`tests.edit_checks.two_ways`; ``run.py --two-ways`` runs all of it."""

from __future__ import annotations

from typing import Any

from plugin.testing_runner import native_test
from tests.edit_checks import two_ways
from tests.edit_checks.core import classify_known_failures

# Few enough to take under a minute. "centered" shows bold lost next to a neighbor with its own formatting.
_RULE1_CONTENTS = ("paragraph", "bullet list", "centered")
_RULE3_CONTENTS = ("paragraph", "bullet list")


def _in_part(case_id: str) -> bool:
    parts = case_id.split("/")
    if parts[0] == "rule1":
        return parts[2] in ("plain", "Heading 1") and parts[3] in _RULE1_CONTENTS
    return parts[0] == "rule3" and parts[3] in _RULE3_CONTENTS


@native_test(timeout=300)
def test_two_ways_small_part_uno(ctx: Any) -> None:
    """Rule 1 with plain and Heading 1, and rule 3 with a paragraph and a list."""
    # Every rule 3 case of one content and position starts from the same body document.
    seen: dict[str, two_ways.Outcome] = {}

    def run_variant(variant: two_ways.Variant) -> two_ways.Outcome:
        key = repr(variant)
        if key not in seen:
            # Reading every style definition would take the test past a minute.
            seen[key] = two_ways.run_in_writer(ctx, variant, styles=False)
        return seen[key]

    ran = [case_id for case_id in two_ways.CASES if _in_part(case_id)]
    failures = [failure for case_id in ran for failure in two_ways.check_case(two_ways.CASES[case_id], run_variant)]
    problems = classify_known_failures(ran, failures, two_ways.KNOWN_FAILURES)
    assert not problems, "\n".join(problems)
