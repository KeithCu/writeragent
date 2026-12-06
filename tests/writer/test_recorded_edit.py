# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for review-mode readers, recording wrappers, and ``flag_*`` helpers (no UNO)."""

from unittest.mock import MagicMock, patch

import pytest

from plugin.writer.recorded_edit import (
    edit_is_recorded,
    edit_review_wait_seconds,
    flag_style_unreviewed,
    flag_tracked,
    flag_untracked,
    flag_untracked_delete,
    get_agent_edit_review_mode,
    paragraph_redline_author,
    record_write,
    review_recording_enabled,
    run_in_review_session,
)


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("off", "off"),
        ("record", "record"),
        ("wait", "wait"),
        ("RECORD", "record"),
        (" Wait ", "wait"),
        ("bogus", "off"),
        ("", "off"),
        (None, "off"),
    ],
)
def test_get_agent_edit_review_mode(raw, expected):
    with patch("plugin.framework.config.get_config", return_value=raw):
        assert get_agent_edit_review_mode() == expected


@pytest.mark.parametrize(
    "mode,recording",
    [
        ("off", False),
        ("record", True),
        ("wait", True),
    ],
)
def test_review_recording_enabled(mode, recording):
    with patch("plugin.writer.recorded_edit.get_agent_edit_review_mode", return_value=mode):
        assert review_recording_enabled() is recording


@pytest.mark.parametrize(
    "mode,timeout,expected",
    [
        ("off", 900, 0),
        ("record", 900, 0),
        ("wait", 900, 900),
        ("wait", 0, 0),
        ("wait", -5, 0),
    ],
)
def test_edit_review_wait_seconds(mode, timeout, expected):
    with patch("plugin.writer.recorded_edit.get_agent_edit_review_mode", return_value=mode), \
         patch("plugin.framework.config.get_config", return_value=timeout):
        assert edit_review_wait_seconds() == expected


# R1 (robustness): a successful edit result must carry the CURRENT review status per-call,
# so the model is correct even if the initialize manual is stale (manual is sent once at
# connect; toggling the mode later doesn't update it).
def _flag_tracked_with_mode(mode, result):
    out = dict(result)
    with patch("plugin.writer.recorded_edit.get_agent_edit_review_mode", return_value=mode):
        flag_tracked(out)
    return out


def test_off_mode_recorded_edit_carries_note():
    out = _flag_tracked_with_mode("off", {"status": "ok", "message": "Replaced 1 occurrence."})
    assert out["tracked"] is True
    assert out["pending_review"] is True
    assert "review_mode" not in out
    assert out["message"].startswith("Replaced 1 occurrence. ")
    assert len(out["message"]) > len("Replaced 1 occurrence. ")


def test_record_mode_marks_pending():
    out = _flag_tracked_with_mode("record", {"status": "ok", "message": "Replaced 1 occurrence."})
    assert out["tracked"] is True
    assert out["pending_review"] is True
    assert out["review_mode"] == "record"
    assert out["message"] != "Replaced 1 occurrence."


def test_wait_mode_also_annotated():
    out = _flag_tracked_with_mode("wait", {"status": "ok", "message": "x"})
    assert out["tracked"] is True
    assert out["pending_review"] is True and out["review_mode"] == "wait"
    assert out["message"] != "x"


@pytest.mark.parametrize("mode", ["off", "record"])
def test_flag_tracked_without_message_has_no_leading_space(mode):
    out = _flag_tracked_with_mode(mode, {"status": "ok"})
    assert out["message"]
    assert not out["message"].startswith(" ")


def test_flag_untracked_replaced_pending_survives_mode_off():
    doc = MagicMock()
    doc.getPropertyValue.side_effect = lambda name: False if name == "RecordChanges" else None
    with (
        patch("plugin.writer.recorded_edit.get_agent_edit_review_mode", return_value="off"),
        patch("plugin.writer.recorded_edit.is_writer", return_value=True),
    ):
        with_pending = {"status": "ok"}
        flag_untracked(with_pending, doc, "replaced pending", replaced_pending=True)
        assert with_pending == {
            "status": "ok",
            "pending_review": True,
            "tracked": False,
            "warning": "replaced pending Do not accept or reject it yourself.",
        }

        without_pending = {"status": "ok"}
        flag_untracked(without_pending, doc, "not recording", replaced_pending=False)
        assert without_pending == {"status": "ok"}


@pytest.mark.parametrize(
    "mode,recording,pass_doc,expected",
    [
        pytest.param("off", True, True, True, id="off_recording_doc_flags"),
        pytest.param("off", False, True, False, id="off_nonrecording_doc_does_not_flag"),
        pytest.param("off", False, False, False, id="off_no_doc_does_not_flag"),
        pytest.param("record", False, False, True, id="record_no_doc_flags"),
    ],
)
def test_flag_style_unreviewed(mode, recording, pass_doc, expected):
    doc = MagicMock()
    doc.getPropertyValue.side_effect = lambda name: recording if name == "RecordChanges" else None
    result = {"status": "ok"}
    with patch("plugin.writer.recorded_edit.get_agent_edit_review_mode", return_value=mode):
        flag_style_unreviewed(result, doc if pass_doc else None)
    assert ("style_unreviewed" in result) is expected


@pytest.mark.parametrize(
    "mode,recording,is_writer_doc,expected",
    [
        pytest.param("off", False, True, False, id="off_nonrecording_writer"),
        pytest.param("off", True, True, True, id="off_recording_writer"),
        pytest.param("record", False, True, True, id="record_writer"),
        pytest.param("wait", False, True, True, id="wait_writer"),
        pytest.param("record", True, False, False, id="record_non_writer"),
    ],
)
def test_flag_untracked_delete(mode, recording, is_writer_doc, expected):
    doc = MagicMock()
    doc.getPropertyValue.side_effect = lambda name: recording if name == "RecordChanges" else None
    result = {"status": "ok"}
    with (
        patch("plugin.writer.recorded_edit.get_agent_edit_review_mode", return_value=mode),
        patch("plugin.writer.recorded_edit.is_writer", return_value=is_writer_doc),
    ):
        flag_untracked_delete(result, doc, "chart")
    assert (result.get("tracked") is False and "warning" in result) is expected


def test_paragraph_redline_author_uses_agent_in_review_and_office_when_off():
    ctx = MagicMock()
    with (
        patch("plugin.writer.recorded_edit.review_recording_enabled", return_value=True),
        patch("plugin.writer.recorded_edit.review_authors.office_author", return_value="Alice Smith"),
    ):
        assert paragraph_redline_author(ctx) == "WriterAgent"

    with (
        patch("plugin.writer.recorded_edit.review_recording_enabled", return_value=False),
        patch("plugin.writer.recorded_edit.review_authors.office_author", return_value="Alice Smith"),
    ):
        assert paragraph_redline_author(ctx) == "Alice Smith"


def test_record_write_non_writer_runs_apply_without_touching_record_changes():
    doc = MagicMock()
    doc.supportsService.return_value = False
    apply_fn = MagicMock(return_value="calc-result")

    with patch("plugin.writer.recorded_edit.review_recording_enabled", return_value=True):
        result, recording = record_write(doc, MagicMock(), apply_fn)

    assert result == "calc-result"
    assert recording is False
    apply_fn.assert_called_once_with()
    doc.setPropertyValue.assert_not_called()


def test_record_write_skips_redline_snapshot_while_user_records():
    doc = MagicMock()
    doc.supportsService.return_value = True
    doc.getPropertyValue.side_effect = lambda name: name == "RecordChanges"
    apply_fn = MagicMock(return_value="written")

    with (
        patch("plugin.writer.recorded_edit.review_recording_enabled", return_value=False),
        patch("plugin.writer.recorded_edit.is_recording_changes", return_value=True),
        patch("plugin.writer.edit_review.is_recording_changes", return_value=True),
        patch("plugin.writer.edit_review._review_scan.snapshot_redline_ids") as snap,
    ):
        result, recording = record_write(doc, MagicMock(), apply_fn)

    assert result == "written"
    assert recording is True
    apply_fn.assert_called_once_with()
    snap.assert_not_called()


def test_run_in_review_session_skips_redline_snapshot_while_user_records():
    doc = MagicMock()
    doc.getPropertyValue.side_effect = lambda name: name == "RecordChanges"
    apply_fn = MagicMock(return_value="done")

    with (
        patch("plugin.writer.recorded_edit.review_recording_enabled", return_value=False),
        patch("plugin.writer.recorded_edit.is_recording_changes", return_value=True),
        patch("plugin.writer.edit_review.is_recording_changes", return_value=True),
        patch("plugin.writer.edit_review._review_scan.snapshot_redline_ids") as snap,
    ):
        result, recording = run_in_review_session(
            doc, MagicMock(), lambda review: review.record_mutation(apply_fn)
        )

    assert result == "done"
    assert recording is True
    apply_fn.assert_called_once_with()
    snap.assert_not_called()


def test_edit_is_recorded_uses_review_snapshot():
    doc = MagicMock()
    with (
        patch("plugin.writer.recorded_edit.review_recording_enabled", return_value=False),
        patch("plugin.writer.recorded_edit.is_recording_changes", return_value=False),
    ):
        assert edit_is_recorded(doc, review=True) is True
        assert edit_is_recorded(doc, review=None) is False

    with (
        patch("plugin.writer.recorded_edit.review_recording_enabled", return_value=True),
        patch("plugin.writer.recorded_edit.is_recording_changes", return_value=False),
    ):
        assert edit_is_recorded(doc, review=False) is False
