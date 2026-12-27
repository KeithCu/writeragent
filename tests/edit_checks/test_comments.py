# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for the landed checks in :mod:`tests.edit_checks.comments`."""

from __future__ import annotations

from tests.edit_checks.part_fakes import pair


def test_closing_reply_must_answer_the_resolved_comment() -> None:
    before, after, call = pair("resolve a comment with a closing reply")
    comments = after["parts"]["comments"]
    idx = next(i for i, comment in enumerate(comments) if comment[1] == "Wording confirmed")
    target = comments[idx]
    comments[idx] = (*target[:3], True, *target[4:])
    reply = ("X", call.args["resolution"], target[:3], False, "", True)
    comments.append(reply)
    assert call.landed(before, after)
    comments[-1] = (*reply[:2], ("Alice", "Verify duration", None), *reply[3:])
    assert not call.landed(before, after)


def test_workflow_replacement_needs_an_existing_comment() -> None:
    assert pair("replace the workflow comment", prep=lambda snap: snap["parts"]["comments"].clear())[2] is None
