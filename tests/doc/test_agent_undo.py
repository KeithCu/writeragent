# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for agent undo snapshots (/undo)."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from plugin.doc import agent_undo as au
from plugin.tests.testing_utils import FakeUndoManager


def _doc(titles: list[str]) -> MagicMock:
    doc = MagicMock()
    doc.getUndoManager.return_value = FakeUndoManager(titles=titles)
    return doc


def _with_doc_key(doc: MagicMock, uid: str):
    return patch("plugin.doc.agent_undo.compute_doc_key", return_value=f"uid:{uid}")


def test_record_and_undo_single_step():
    doc = _doc(["Old"])
    with _with_doc_key(doc, "a"):
        au.record_agent_turn_before(doc)
        doc.getUndoManager.return_value.titles = ["Agent", "Old"]
        au.record_agent_turn_after(doc)
        msg = au.undo_last_agent_edit(doc)
        assert "1 steps" in msg
        assert doc.getUndoManager.return_value.titles == ["Old"]
        assert au.undo_last_agent_edit(doc) == "There is no agent edit to undo."


def test_compute_undo_steps_full_stack():
    before = ("a", "b", "c", "d", "e")
    after = ("new", "a", "b", "c", "d")
    assert au.compute_undo_steps(before, after) == 1
    after_full = ("x", "y") + before[:3]
    assert au.compute_undo_steps(before, after_full) == 2


def test_compute_undo_steps_unknown_when_stack_shrinks_or_is_replaced():
    # An empty overlap does not say who made the remaining steps.
    assert au.compute_undo_steps(("A", "U2", "U1"), ("U2", "U1")) == 0
    assert au.compute_undo_steps(("x", "y"), ("p", "y")) == 0
    assert au.compute_undo_steps(("x", "y"), ("p", "q")) == 0


def test_refuses_when_titles_changed_since_agent_edit():
    doc = _doc(["Old"])
    with _with_doc_key(doc, "b"):
        au.record_agent_turn_before(doc)
        doc.getUndoManager.return_value.titles = ["Agent", "Old"]
        au.record_agent_turn_after(doc)
        doc.getUndoManager.return_value.titles = ["User", "Agent", "Old"]
        msg = au.undo_last_agent_edit(doc)
        assert "edited since" in msg
        assert doc.getUndoManager.return_value.undone == 0


def test_skips_record_when_stack_unchanged():
    doc = _doc(["Only"])
    with _with_doc_key(doc, "c"):
        au.record_agent_turn_before(doc)
        au.record_agent_turn_after(doc)
        assert au.undo_last_agent_edit(doc) == "There is no agent edit to undo."


def test_clear_record():
    doc = _doc([])
    with _with_doc_key(doc, "d"):
        au.record_agent_turn_before(doc)
        doc.getUndoManager.return_value.titles = ["Agent"]
        au.record_agent_turn_after(doc)
        au.clear_agent_undo_record(doc)
        assert au.undo_last_agent_edit(doc) == "There is no agent edit to undo."


def test_dict_keyed_by_doc_key_not_object_identity():
    um = FakeUndoManager(titles=["Old"])
    doc_a = MagicMock()
    doc_b = MagicMock()
    doc_a.getUndoManager.return_value = um
    doc_b.getUndoManager.return_value = um
    with _with_doc_key(doc_a, "same"):
        au.record_agent_turn_before(doc_a)
        um.titles = ["Agent", "Old"]
        au.record_agent_turn_after(doc_b)
        msg = au.undo_last_agent_edit(doc_a)
        assert "1 steps" in msg


def test_cancel_pending_agent_turn():
    doc = _doc(["Only"])
    with _with_doc_key(doc, "e"):
        au.record_agent_turn_before(doc)
        au.cancel_pending_agent_turn(doc)
        au.record_agent_turn_after(doc)
        assert au.undo_last_agent_edit(doc) == "There is no agent edit to undo."


def test_unreadable_titles_record_nothing():
    doc = MagicMock()
    doc.getUndoManager.return_value.getAllUndoActionTitles.side_effect = RuntimeError("unreadable")
    with _with_doc_key(doc, "unreadable"):
        au.record_agent_turn_before(doc)
        au.record_agent_turn_after(doc)
        assert au.undo_last_agent_edit(doc) == "There is no agent edit to undo."


def test_undo_restores_slide_sorter_page_when_undo_fails():
    prev_page = object()
    doc = MagicMock()
    um = FakeUndoManager(titles=["Old"], undo_error=RuntimeError("undo boom"))
    doc.getUndoManager.return_value = um
    with (
        _with_doc_key(doc, "impress-undo-fail"),
        patch("plugin.doc.agent_undo.is_impress", return_value=True),
        patch("plugin.draw.bridge.show_first_slide_in_sorter", return_value=prev_page) as show_first,
        patch("plugin.draw.bridge.restore_slide_in_sorter") as restore_sorter,
    ):
        au.record_agent_turn_before(doc)
        um.titles = ["Agent", "Old"]
        au.record_agent_turn_after(doc)
        msg = au.undo_last_agent_edit(doc)
        assert msg == "Could not undo the last agent edit."
        show_first.assert_called_once_with(doc, only_on_last=False)
        restore_sorter.assert_called_once_with(doc, prev_page)
        au.clear_agent_undo_record(doc)


def test_undo_succeeds_and_clears_record_when_sorter_restore_raises():
    prev_page = object()
    doc = _doc(["Old"])
    with (
        _with_doc_key(doc, "impress-restore-fail"),
        patch("plugin.doc.agent_undo.is_impress", return_value=True),
        patch("plugin.draw.bridge.show_first_slide_in_sorter", return_value=prev_page),
        patch("plugin.draw.bridge.restore_slide_in_sorter", side_effect=RuntimeError("restore boom")) as restore_sorter,
    ):
        au.record_agent_turn_before(doc)
        doc.getUndoManager.return_value.titles = ["Agent", "Old"]
        au.record_agent_turn_after(doc)
        msg = au.undo_last_agent_edit(doc)
        assert msg.startswith("Undid the last agent edit")
        restore_sorter.assert_called_once_with(doc, prev_page)
        assert au.undo_last_agent_edit(doc) == "There is no agent edit to undo."
