# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Undo and redo tool exposure. No LibreOffice."""
from unittest.mock import MagicMock, patch

import pytest

from plugin.framework.errors import ToolExecutionError


def test_undo_counts_steps_and_reports_stack_state():
    from plugin.doc.undo import Undo

    um = MagicMock()
    um.isUndoPossible.side_effect = [True, True, False, False]
    um.isRedoPossible.return_value = True
    um.getCurrentUndoActionTitle.return_value = "Typing: x"
    ctx = MagicMock()
    ctx.doc.getUndoManager.return_value = um
    res = Undo().execute(ctx, steps=3)
    assert res["status"] == "ok" and res["undone"] == 2
    assert "can_undo" in res and res["can_redo"] is True  # promised by the tool description


def test_redo_counts_steps():
    from plugin.doc.undo import Redo

    um = MagicMock()
    um.isRedoPossible.side_effect = [True, False, True]
    ctx = MagicMock()
    ctx.doc.getUndoManager.return_value = um
    res = Redo().execute(ctx, steps=2)
    assert res["status"] == "ok" and res["redone"] == 1


@pytest.mark.parametrize(
    ("tool_name", "count_key", "method_name"),
    [
        ("Undo", "undone", "undo"),
        ("Redo", "redone", "redo"),
    ],
)
def test_undo_redo_huge_steps_clamped(tool_name, count_key, method_name):
    import plugin.doc.undo as undo_mod

    um = MagicMock()
    um.isUndoPossible.return_value = True
    um.isRedoPossible.return_value = True
    um.getCurrentUndoActionTitle.return_value = "Typing: x"
    ctx = MagicMock()
    ctx.doc.getUndoManager.return_value = um
    res = getattr(undo_mod, tool_name)().execute(ctx, steps=10000)
    assert res["status"] == "ok" and res[count_key] == 10
    assert getattr(um, method_name).call_count == 10


@pytest.mark.parametrize(
    "resolve_title",
    ["Reject change: 2 changes", "Accept change: Insert \u201cfast\u201d", "Resolve agent changes"],
)
def test_undo_stops_at_the_users_accept_or_reject(resolve_title):
    # Undoing the user's Reject would put the agent's rejected change back as pending.
    from plugin.doc.undo import Undo

    um = MagicMock()
    um.isUndoPossible.return_value = True
    um.getCurrentUndoActionTitle.side_effect = ["WriterAgent edit#3", resolve_title]
    ctx = MagicMock()
    ctx.doc.getUndoManager.return_value = um
    res = Undo().execute(ctx, steps=3)
    assert res["status"] == "error" and res["code"] == "UNDO_USER_REVIEW"
    assert res["undone"] == 1
    assert um.undo.call_count == 1


def test_redo_ignores_resolve_titles():
    from plugin.doc.undo import Redo

    um = MagicMock()
    um.isRedoPossible.side_effect = [True, False, True]
    um.getCurrentUndoActionTitle.return_value = "Reject change: 2 changes"
    ctx = MagicMock()
    ctx.doc.getUndoManager.return_value = um
    assert Redo().execute(ctx, steps=2)["redone"] == 1


def _failing_undo_doc():
    doc = MagicMock()
    mgr = MagicMock()
    mgr.isLocked.return_value = False
    mgr.getAllUndoActionTitles.side_effect = [(), ("Title",)]
    doc.getUndoManager.return_value = mgr
    return doc


@pytest.mark.parametrize(
    ("extra_kwargs", "expected_code", "expected_extras"),
    [
        pytest.param({"extra_key": "extra_val"}, "TOOL_EXECUTION_ERROR", {"extra_key": "extra_val"}, id="extra_key"),
        pytest.param({"code": "INSERT_FRAME_FAILED", "frame": "F"}, "INSERT_FRAME_FAILED", {"frame": "F"}, id="extra_code"),
        pytest.param({"code": "INSERT_FRAME_FAILED"}, "INSERT_FRAME_FAILED", {}, id="custom_code"),
        pytest.param({"deleted": 0}, "TOOL_EXECUTION_ERROR", {"deleted": 0}, id="extra_int"),
        pytest.param({}, "TOOL_EXECUTION_ERROR", {}, id="default_code"),
    ],
)
def test_commit_or_rollback_mutation_error_shape_and_extras(extra_kwargs, expected_code, expected_extras):
    from plugin.doc.undo import commit_or_rollback_mutation

    def mutate():
        raise RuntimeError("boom")

    res = commit_or_rollback_mutation(
        _failing_undo_doc(), "Title", mutate, "this test edit", "Rollback failed", **extra_kwargs
    )
    assert res is not None
    assert res["status"] == "error"
    assert res["code"] == expected_code
    assert res["message"] == "Rollback failed (boom)."
    assert "details" not in res
    for k, v in expected_extras.items():
        assert res[k] == v


def test_commit_or_rollback_mutation_success():
    from plugin.doc.undo import commit_or_rollback_mutation

    doc = MagicMock()
    mgr = MagicMock()
    mgr.isLocked.return_value = False
    doc.getUndoManager.return_value = mgr

    res = commit_or_rollback_mutation(
        doc, "Title", lambda: None, "this test edit", "Rollback failed"
    )
    assert res is None


def test_commit_or_rollback_mutation_undo_unavailable():
    from plugin.doc.compound_undo import undo_unavailable_message
    from plugin.doc.undo import commit_or_rollback_mutation

    doc = MagicMock()
    mgr = MagicMock()
    mgr.isLocked.return_value = True
    doc.getUndoManager.return_value = mgr

    res = commit_or_rollback_mutation(
        doc, "Title", lambda: None, "this test edit", "Rollback failed", comment_added=False
    )
    assert res is not None
    assert res["status"] == "error"
    assert res["code"] == "UNDO_UNAVAILABLE"
    assert res["message"] == undo_unavailable_message("this test edit")
    assert res["comment_added"] is False


def test_commit_or_rollback_mutation_exception_reports_error():
    from plugin.doc.undo import commit_or_rollback_mutation

    def mutate():
        raise RuntimeError("boom")

    res = commit_or_rollback_mutation(
        _failing_undo_doc(), "Title", mutate, "this test edit", "Rollback failed"
    )
    assert res is not None
    assert res["status"] == "error"
    assert "Rollback failed" in res["message"]


def test_commit_or_rollback_mutation_surfaces_wrapper_errors():
    from plugin.doc.undo import commit_or_rollback_mutation

    doc = MagicMock()
    with patch("plugin.doc.undo.commit_or_rollback", side_effect=RuntimeError("wrapper")):
        res = commit_or_rollback_mutation(
            doc,
            "Title",
            lambda: None,
            "this test edit",
            "Rollback failed",
            code="WRAPPER",
        )
    assert res is not None
    assert "wrapper" in res["message"]
    assert res.get("code") == "WRAPPER"


def test_commit_or_rollback_mutation_rollback_failure_returns_owner_dict():
    from plugin.doc.compound_undo import RollbackFailedError, UndoOutcome
    from plugin.doc.undo import commit_or_rollback_mutation
    from plugin.framework.errors import format_error_payload

    doc = MagicMock()
    rb = RollbackFailedError("leave failed", RuntimeError("boom"))
    rb_outcome = UndoOutcome(error=format_error_payload(rb), rollback_failure=rb)
    with patch("plugin.doc.undo.commit_or_rollback", return_value=rb_outcome):
        res = commit_or_rollback_mutation(
            doc,
            "Title",
            lambda: None,
            "this test edit",
            "Change rolled back",
            code="CUSTOM_ERR",
            deleted=0,
        )
    assert res is not None
    assert res["status"] == "error"
    assert res["code"] == "ROLLBACK_FAILED"
    assert "Change rolled back" not in res["message"]
    assert "leave failed" in res["message"]
    assert "deleted" not in res


@pytest.mark.parametrize(
    ("raised", "expected_code"),
    [
        pytest.param(ToolExecutionError("no field", code="FIELD_NOT_RESTORED"), "FIELD_NOT_RESTORED", id="coded"),
        pytest.param(ToolExecutionError("no field"), "INSERT_FRAME_FAILED", id="uncoded"),
    ],
)
def test_commit_or_rollback_mutation_keeps_inner_error_code(raised, expected_code):
    from plugin.doc.undo import commit_or_rollback_mutation

    def mutate():
        raise raised

    res = commit_or_rollback_mutation(
        _failing_undo_doc(), "Title", mutate, "this test edit", "Rolled back",
        code="INSERT_FRAME_FAILED", deleted=0,
    )
    assert res is not None
    assert res["code"] == expected_code
    assert res["message"] == "Rolled back (no field)."
    assert res["deleted"] == 0


def test_commit_or_rollback_mutation_deferred_keeps_inner_error_code():
    from plugin.doc.compound_undo import UndoOutcome
    from plugin.doc.undo import commit_or_rollback_mutation

    outcome = UndoOutcome(
        mutate_error=ToolExecutionError("broken", code="HTML_IMPORT_FAILED"), deferred=True)
    with patch("plugin.doc.undo.commit_or_rollback", return_value=outcome):
        res = commit_or_rollback_mutation(
            MagicMock(), "Title", lambda: None, "this test edit", "Rolled back", code="CUSTOM")
    assert res is not None
    assert res["code"] == "HTML_IMPORT_FAILED"
    assert res["message"] == "The change failed inside an outer undo group (broken)."


def test_undo_null_steps_is_one_and_non_integer_steps_is_rejected_by_registry():
    from plugin.framework.tool import ToolContext, ToolRegistry
    from plugin.doc.undo import Undo

    doc = MagicMock()
    um = MagicMock()
    um.isUndoPossible.return_value = True
    um.isRedoPossible.return_value = True
    um.getCurrentUndoActionTitle.return_value = "Typing: x"
    doc.getUndoManager.return_value = um

    reg = ToolRegistry(services={})
    reg.register(Undo())
    ctx = ToolContext(doc, MagicMock(), "writer", reg)

    res = reg.execute("document_undo", ctx, steps=None)
    assert res["status"] == "ok"
    assert res["undone"] == 1

    um.reset_mock()
    err = reg.execute("document_undo", ctx, steps="abc")
    assert err["status"] == "error"
    assert err["code"] == "VALIDATION_ERROR"
    um.undo.assert_not_called()


def test_undo_tool_propagates_disposal():
    from plugin.doc.undo import Undo
    from plugin.framework.errors import DocumentDisposedError

    ctx = MagicMock()
    ctx.doc.getUndoManager.side_effect = DocumentDisposedError("gone")

    with pytest.raises(DocumentDisposedError):
        Undo().execute(ctx)


def test_undo_without_undo_manager_reports_error():
    from types import SimpleNamespace
    from plugin.doc.undo import Undo

    doc = MagicMock()
    doc.supportsService.return_value = False
    doc.getUndoManager.side_effect = AttributeError("no undo manager")
    res = Undo().execute(SimpleNamespace(doc=doc))
    assert res["status"] == "error"
    assert res["code"] == "TOOL_EXECUTION_ERROR"


def test_calc_undo_keeps_user_is_typing_code():
    from plugin.doc.undo import Undo
    from plugin.framework.errors import CalcError
    from plugin.tests.testing_utils import mark_calc

    um = MagicMock()
    um.isUndoPossible.return_value = True
    doc = mark_calc(MagicMock())
    doc.getUndoManager.return_value = um
    ctx = MagicMock()
    ctx.doc = doc
    err = CalcError("The user is typing in a cell. Nothing was changed; try again in a moment.", code="USER_IS_TYPING")
    with patch("plugin.calc.calc_utils.refuse_while_user_types", side_effect=err), pytest.raises(CalcError) as raised:
        Undo().execute(ctx)
    assert raised.value.code == "USER_IS_TYPING"
    um.undo.assert_not_called()


@pytest.mark.parametrize(
    ("tool_name", "count_key", "method_name"),
    [
        ("Undo", "undone", "undo"),
        ("Redo", "redone", "redo"),
    ],
)
def test_undo_redo_guard_slide_sorter_once_per_call(tool_name, count_key, method_name):
    import plugin.doc.undo as undo_mod

    prev_page = object()
    events: list[str] = []
    um = MagicMock()
    um.isUndoPossible.side_effect = [True, True, False, False]
    um.isRedoPossible.side_effect = [True, True, False, False]
    um.getCurrentUndoActionTitle.return_value = "Insert slide"
    getattr(um, method_name).side_effect = lambda: events.append(method_name)
    ctx = MagicMock()
    ctx.doc.getUndoManager.return_value = um

    with (
        patch("plugin.doc.undo.is_impress", return_value=True),
        patch(
            "plugin.draw.bridge.show_first_slide_in_sorter",
            side_effect=lambda _d, *, only_on_last=False: (events.append("hop"), prev_page)[1],
        ) as show_first,
        patch(
            "plugin.draw.bridge.restore_slide_in_sorter",
            side_effect=lambda _d, _p: events.append("restore"),
        ) as restore_sorter,
    ):
        res = getattr(undo_mod, tool_name)().execute(ctx, steps=3)

    assert res["status"] == "ok" and res[count_key] == 2
    assert events == ["hop", method_name, method_name, "restore"]
    show_first.assert_called_once_with(ctx.doc, only_on_last=False)
    restore_sorter.assert_called_once_with(ctx.doc, prev_page)


def test_undo_restores_slide_sorter_on_later_resolve_stop_and_error():
    from plugin.doc.undo import Undo
    from plugin.framework.errors import DocumentDisposedError

    prev_page = object()
    ctx = MagicMock()
    um = MagicMock()
    um.isUndoPossible.return_value = True
    um.getCurrentUndoActionTitle.side_effect = ["Insert slide", "Reject change: 1 change"]
    ctx.doc.getUndoManager.return_value = um

    with (
        patch("plugin.doc.undo.is_impress", return_value=True),
        patch("plugin.draw.bridge.show_first_slide_in_sorter", return_value=prev_page),
        patch("plugin.draw.bridge.restore_slide_in_sorter") as restore_sorter,
    ):
        res = Undo().execute(ctx, steps=3)
    assert res["status"] == "error" and res["code"] == "UNDO_USER_REVIEW"
    assert res["undone"] == 1
    restore_sorter.assert_called_once_with(ctx.doc, prev_page)

    um.getCurrentUndoActionTitle.side_effect = None
    um.getCurrentUndoActionTitle.return_value = "Insert slide"
    um.undo.side_effect = RuntimeError("undo boom")
    with (
        patch("plugin.doc.undo.is_impress", return_value=True),
        patch("plugin.draw.bridge.show_first_slide_in_sorter", return_value=prev_page),
        patch("plugin.draw.bridge.restore_slide_in_sorter") as restore_sorter,
    ):
        res = Undo().execute(ctx, steps=1)
    assert res["status"] == "error" and "undo boom" in res["message"]
    restore_sorter.assert_called_once_with(ctx.doc, prev_page)

    um.undo.side_effect = DocumentDisposedError("gone")
    with (
        patch("plugin.doc.undo.is_impress", return_value=True),
        patch("plugin.draw.bridge.show_first_slide_in_sorter", return_value=prev_page),
        patch("plugin.draw.bridge.restore_slide_in_sorter") as restore_sorter,
        pytest.raises(DocumentDisposedError),
    ):
        Undo().execute(ctx, steps=1)
    restore_sorter.assert_not_called()


def test_undo_skips_slide_sorter_guard_for_non_impress():
    from plugin.doc.undo import Undo

    ctx = MagicMock()
    um = MagicMock()
    ctx.doc.getUndoManager.return_value = um
    um.isUndoPossible.return_value = True
    um.getCurrentUndoActionTitle.return_value = "Typing: x"
    with (
        patch("plugin.doc.undo.is_impress", return_value=False),
        patch("plugin.draw.bridge.show_first_slide_in_sorter") as show_first,
    ):
        assert Undo().execute(ctx, steps=1)["undone"] == 1
    show_first.assert_not_called()


def test_calc_undo_restores_the_prior_selection():
    from plugin.doc.undo import Undo
    from plugin.tests.testing_utils import mark_calc

    saved = object()
    sheet = object()
    controller = MagicMock()
    controller.getActiveSheet.return_value = sheet
    controller.getSelection.return_value = saved
    um = MagicMock()
    um.isUndoPossible.return_value = True
    um.isRedoPossible.return_value = False
    um.getCurrentUndoActionTitle.return_value = "Typing: x"
    doc = mark_calc(MagicMock())
    doc.getUndoManager.return_value = um
    doc.getCurrentController.return_value = controller
    ctx = MagicMock()
    ctx.doc = doc
    with patch("plugin.calc.calc_utils.refuse_while_user_types"):
        res = Undo().execute(ctx)
    assert res["status"] == "ok" and res["undone"] == 1
    controller.select.assert_called_with(saved)


def test_writer_undo_restores_the_prior_selection():
    from plugin.doc.undo import Undo
    from plugin.framework.doc_type import TEXT_DOCUMENT_SERVICE

    saved = MagicMock()
    saved.supportsService.return_value = False
    controller = MagicMock()
    controller.getSelection.return_value = saved
    um = MagicMock()
    um.isUndoPossible.return_value = True
    um.isRedoPossible.return_value = False
    um.getCurrentUndoActionTitle.return_value = "Typing: x"
    doc = MagicMock()
    doc.supportsService.side_effect = lambda s: s == TEXT_DOCUMENT_SERVICE
    doc.getUndoManager.return_value = um
    doc.getCurrentController.return_value = controller
    ctx = MagicMock()
    ctx.doc = doc
    res = Undo().execute(ctx)
    assert res["status"] == "ok" and res["undone"] == 1
    controller.select.assert_called_with(saved)
