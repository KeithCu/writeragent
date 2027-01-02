# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Undo and redo tool exposure. No LibreOffice."""
from unittest.mock import MagicMock, patch

import pytest

from plugin.framework.errors import ToolExecutionError
from plugin.framework.tool import ToolBase, ToolContext, ToolRegistry
from plugin.tests.testing_utils import FakeUndoManager


def test_undo_counts_steps_and_reports_stack_state():
    from plugin.doc.undo import Undo

    um = MagicMock()
    um.isUndoPossible.side_effect = [True, True, False, False]
    um.isRedoPossible.return_value = True
    um.getCurrentUndoActionTitle.return_value = "Typing: x"
    ctx = MagicMock()
    ctx.doc.getUndoManager.return_value = um
    res = Undo().execute(ctx, steps=3, include_user_edits=True)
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
    extra = {"include_user_edits": True} if tool_name == "Undo" else {}
    res = getattr(undo_mod, tool_name)().execute(ctx, steps=10000, **extra)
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
    res = Undo().execute(ctx, steps=3, include_user_edits=True)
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

    res = reg.execute("document_undo", ctx, steps=None, include_user_edits=True)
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

    res = Undo().execute(SimpleNamespace(doc=object()), include_user_edits=True)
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
    err = CalcError("The user is typing in a cell. Nothing was changed; try again in a moment, or ask the user to press Enter.", code="USER_IS_TYPING")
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
        extra = {"include_user_edits": True} if tool_name == "Undo" else {}
        res = getattr(undo_mod, tool_name)().execute(ctx, steps=3, **extra)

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
        res = Undo().execute(ctx, steps=3, include_user_edits=True)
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
        res = Undo().execute(ctx, steps=1, include_user_edits=True)
    assert res["status"] == "error" and "undo boom" in res["message"]
    restore_sorter.assert_called_once_with(ctx.doc, prev_page)

    um.undo.side_effect = DocumentDisposedError("gone")
    with (
        patch("plugin.doc.undo.is_impress", return_value=True),
        patch("plugin.draw.bridge.show_first_slide_in_sorter", return_value=prev_page),
        patch("plugin.draw.bridge.restore_slide_in_sorter") as restore_sorter,
        pytest.raises(DocumentDisposedError),
    ):
        Undo().execute(ctx, steps=1, include_user_edits=True)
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
        assert Undo().execute(ctx, steps=1, include_user_edits=True)["undone"] == 1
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
        res = Undo().execute(ctx, include_user_edits=True)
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
    res = Undo().execute(ctx, include_user_edits=True)
    assert res["status"] == "ok" and res["undone"] == 1
    controller.select.assert_called_with(saved)


class _TitleUndoManager(FakeUndoManager):
    """FakeUndoManager plus the redo/title reads ``document_undo`` makes."""

    def __init__(self, titles: list[str] | None = None) -> None:
        super().__init__(titles=titles)
        self._redo: list[str] = []

    def isRedoPossible(self) -> bool:
        return bool(self._redo)

    def getCurrentUndoActionTitle(self) -> str:
        return self.titles[0] if self.titles else ""

    def undo(self) -> None:
        if self.titles:
            self._redo.append(self.titles.pop(0))
            self.undone += 1

    def redo(self) -> None:
        if self._redo:
            self.titles.insert(0, self._redo.pop())


class _PushUndoTitle(ToolBase):
    """Mutating tool that pushes one undo title, standing in for an agent edit."""

    name = "push_undo_title"
    description = "push"
    parameters = {"type": "object", "properties": {"title": {"type": "string"}}, "required": ["title"]}
    is_mutation = True

    def execute(self, ctx, **kwargs):
        ctx.doc.getUndoManager().titles.insert(0, kwargs["title"])
        return {"status": "ok"}


def _undo_doc(uid: str, titles: list[str] | None = None):
    um = _TitleUndoManager(titles=list(titles or []))
    doc = MagicMock()
    doc.getUndoManager.return_value = um
    doc.supportsService.return_value = False
    return doc, um, patch("plugin.doc.agent_undo.compute_doc_key", return_value=f"uid:{uid}")


def _undo_registry():
    from plugin.doc.undo import Redo, Undo

    reg = ToolRegistry(services={})
    reg.register(_PushUndoTitle())
    reg.register(Undo())
    reg.register(Redo())
    return reg


def test_document_undo_refuses_after_user_edit_and_include_user_edits_undoes_it():
    from plugin.doc.undo import Undo

    doc, um, key = _undo_doc("own-user-edit")
    with key:
        reg = _undo_registry()
        ctx = ToolContext(doc, MagicMock(), "writer", reg)
        assert reg.execute("push_undo_title", ctx, title="Agent")["status"] == "ok"
        um.titles.insert(0, "User")
        refused = Undo().execute(ctx)
        assert refused["status"] == "error" and refused["code"] == "UNDO_USER_EDIT"
        assert um.titles == ["User", "Agent"]
        old_param = reg.execute("document_undo", ctx, user_asked=True)
        assert old_param["status"] == "error" and old_param["code"] == "UNDO_USER_EDIT"
        assert "user_asked" in old_param.get("ignored_parameters", [])
        assert um.titles == ["User", "Agent"]
        asked = Undo().execute(ctx, include_user_edits=True)
        assert asked["status"] == "ok" and asked["undone"] == 1
        assert um.titles == ["Agent"]


def test_document_undo_two_agent_edits_and_user_then_agent():
    from plugin.doc.undo import Undo

    doc, um, key = _undo_doc("own-two-agent")
    with key:
        reg = _undo_registry()
        ctx = ToolContext(doc, MagicMock(), "writer", reg)
        assert reg.execute("push_undo_title", ctx, title="Agent1")["status"] == "ok"
        assert reg.execute("push_undo_title", ctx, title="Agent2")["status"] == "ok"
        both = Undo().execute(ctx, steps=2)
        assert both["status"] == "ok" and both["undone"] == 2
        assert um.titles == []

    doc, um, key = _undo_doc("own-user-then-agent")
    with key:
        reg = _undo_registry()
        ctx = ToolContext(doc, MagicMock(), "writer", reg)
        um.titles.insert(0, "User")
        assert reg.execute("push_undo_title", ctx, title="Agent")["status"] == "ok"
        partial = Undo().execute(ctx, steps=2)
        assert partial["status"] == "ok" and partial["undone"] == 1
        assert "message" in partial
        assert um.titles == ["User"]


def test_document_undo_one_of_two_agent_edits_then_undo_again():
    from plugin.doc.undo import Undo

    doc, um, key = _undo_doc("own-undo-twice")
    with key:
        reg = _undo_registry()
        ctx = ToolContext(doc, MagicMock(), "writer", reg)
        assert reg.execute("push_undo_title", ctx, title="Agent1")["status"] == "ok"
        assert reg.execute("push_undo_title", ctx, title="Agent2")["status"] == "ok"
        first = Undo().execute(ctx, steps=1)
        assert first["status"] == "ok" and first["undone"] == 1
        assert um.titles == ["Agent1"]
        second = Undo().execute(ctx, steps=1)
        assert second["status"] == "ok" and second["undone"] == 1
        assert um.titles == []


def test_document_undo_records_are_per_document():
    from plugin.doc.undo import Undo

    doc_a, um_a, key_a = _undo_doc("own-doc-a")
    doc_b, um_b, key_b = _undo_doc("own-doc-b")
    with key_a:
        reg = _undo_registry()
        ctx_a = ToolContext(doc_a, MagicMock(), "writer", reg)
        assert reg.execute("push_undo_title", ctx_a, title="AgentA")["status"] == "ok"
    with key_b:
        reg = _undo_registry()
        ctx_b = ToolContext(doc_b, MagicMock(), "writer", reg)
        assert reg.execute("push_undo_title", ctx_b, title="AgentB")["status"] == "ok"
        um_b.titles.insert(0, "UserB")
        refused_b = Undo().execute(ctx_b)
        assert refused_b["code"] == "UNDO_USER_EDIT"
        assert um_b.titles == ["UserB", "AgentB"]
    with key_a:
        ok_a = Undo().execute(ToolContext(doc_a, MagicMock(), "writer", _undo_registry()))
        assert ok_a["status"] == "ok" and ok_a["undone"] == 1
        assert um_a.titles == []


def test_document_undo_refuses_when_step_count_cannot_be_measured():
    from plugin.doc.agent_undo import tool_undo_record, track_tool_undo
    from plugin.doc.undo import Undo

    doc, um, key = _undo_doc("own-unmeasured", titles=["x", "y"])
    with key:
        with track_tool_undo(doc):
            um.titles = ["p", "q"]
        assert tool_undo_record(doc) is None
        refused = Undo().execute(ToolContext(doc, MagicMock(), "writer", _undo_registry()))
        assert refused["status"] == "error" and refused["code"] == "UNDO_USER_EDIT"
        assert um.titles == ["p", "q"]
        assert um.undone == 0


class _AsyncPushThenUser(ToolBase):
    """Async mutating tool that edits, then a user title lands before it returns."""

    name = "async_push_then_user"
    description = "async edit"
    parameters = {"type": "object", "properties": {}}
    is_mutation = True

    def is_async(self) -> bool:
        return True

    def execute(self, ctx, **kwargs):
        ctx.doc.getUndoManager().titles.insert(0, "Agent")
        ctx.doc.getUndoManager().titles.insert(0, "User typed")
        return {"status": "ok"}


class _NestedUndo(ToolBase):
    """Mutating tool whose body calls ``document_undo``, shrinking the stack."""

    name = "nested_undo"
    description = "nested undo"
    parameters = {"type": "object", "properties": {}}
    is_mutation = True

    def execute(self, ctx, **kwargs):
        return _undo_registry().execute("document_undo", ctx)


class _BoomDisposed(ToolBase):
    """Mutating tool that raises because the document is closed."""

    name = "boom_edit"
    description = "boom"
    parameters = {"type": "object", "properties": {}}
    is_mutation = True

    def execute(self, ctx, **kwargs):
        from plugin.framework.errors import DocumentDisposedError

        raise DocumentDisposedError("disposed")


def test_document_undo_refuses_user_edit_made_during_async_tool():
    doc, um, key = _undo_doc("own-async-user")
    with key:
        reg = _undo_registry()
        reg.register(_AsyncPushThenUser())
        ctx = ToolContext(doc, MagicMock(), "writer", reg)
        assert reg.execute("async_push_then_user", ctx)["status"] == "ok"
        refused = reg.execute("document_undo", ctx)
        assert refused["status"] == "error" and refused["code"] == "UNDO_USER_EDIT"
        assert um.titles == ["User typed", "Agent"]


def test_document_undo_refuses_after_nested_undo_shrinks_the_stack():
    doc, um, key = _undo_doc("own-nested-undo", titles=["U2", "U1"])
    with key:
        reg = _undo_registry()
        reg.register(_NestedUndo())
        ctx = ToolContext(doc, MagicMock(), "writer", reg)
        assert reg.execute("push_undo_title", ctx, title="A")["status"] == "ok"
        nested = reg.execute("nested_undo", ctx)
        assert nested["status"] == "ok"
        refused = reg.execute("document_undo", ctx, steps=2)
        assert refused["status"] == "error" and refused["code"] == "UNDO_USER_EDIT"
        assert um.titles == ["U2", "U1"]


def test_mutating_tool_on_closed_document_returns_document_disposed():
    from plugin.framework.errors import DocumentDisposedError

    doc, um, key = _undo_doc("own-closed")
    um.getAllUndoActionTitles = lambda: (_ for _ in ()).throw(DocumentDisposedError("disposed"))
    with key:
        reg = _undo_registry()
        reg.register(_BoomDisposed())
        ctx = ToolContext(doc, MagicMock(), "writer", reg)
        res = reg.execute("boom_edit", ctx)
        assert res["status"] == "error" and res["code"] == "DOCUMENT_DISPOSED"


def test_nested_tracking_keeps_earlier_agent_steps():
    from plugin.doc.agent_undo import tool_undo_record, track_tool_undo

    class _TwoStep(ToolBase):
        name = "two_step"
        description = "two"
        parameters = {"type": "object", "properties": {}}
        is_mutation = True

        def execute(self, ctx, **kwargs):
            with track_tool_undo(ctx.doc):
                ctx.doc.getUndoManager().titles.insert(0, "B1")
            ctx.doc.getUndoManager().titles.insert(0, "B2")
            return {"status": "ok"}

    doc, um, key = _undo_doc("own-nested-track", titles=["old"])
    with key:
        reg = _undo_registry()
        reg.register(_TwoStep())
        ctx = ToolContext(doc, MagicMock(), "writer", reg)
        assert reg.execute("push_undo_title", ctx, title="A")["status"] == "ok"
        assert reg.execute("two_step", ctx)["status"] == "ok"
        assert tool_undo_record(doc) == (("B2", "B1", "A", "old"), 3)


def test_same_titled_user_edit_is_not_counted_as_the_agents():
    from plugin.doc.undo import Undo

    doc, um, key = _undo_doc("own-same-title", titles=["old"])
    with key:
        reg = _undo_registry()
        ctx = ToolContext(doc, MagicMock(), "writer", reg)
        assert reg.execute("push_undo_title", ctx, title="Same")["status"] == "ok"
        assert reg.execute("push_undo_title", ctx, title="Same")["status"] == "ok"
        um.undo()
        um.undo()
        um._redo.clear()
        um.titles.insert(0, "Same")
        assert reg.execute("push_undo_title", ctx, title="Same")["status"] == "ok"
        result = Undo().execute(ctx, steps=2)
        assert result["status"] == "ok" and result["undone"] == 1
        assert um.titles == ["Same", "old"]


def test_document_undo_takes_back_sub_agent_edit():
    from plugin.chatbot.smol_agent import SmolToolAdapter

    doc, um, key = _undo_doc("own-smol", titles=["old"])
    with key:
        inner = _PushUndoTitle()
        reg = _undo_registry()
        ctx = ToolContext(doc, MagicMock(), "writer", reg)
        SmolToolAdapter(inner, ctx, safe=True, inputs_style="specialized").forward(title="A")
        undone = reg.execute("document_undo", ctx)
        assert undone["status"] == "ok" and undone["undone"] == 1
        assert um.titles == ["old"]


def test_document_undo_without_agent_steps_does_not_blame_the_user():
    doc, um, key = _undo_doc("own-no-record", titles=["old"])
    with key:
        reg = _undo_registry()
        ctx = ToolContext(doc, MagicMock(), "writer", reg)
        refused = reg.execute("document_undo", ctx)
        assert refused["status"] == "error" and refused["code"] == "UNDO_USER_EDIT"
        assert "user changed" not in refused["message"].lower()
        assert um.titles == ["old"]

        assert reg.execute("push_undo_title", ctx, title="A1")["status"] == "ok"
        assert reg.execute("push_undo_title", ctx, title="A2")["status"] == "ok"
        assert reg.execute("document_undo", ctx)["status"] == "ok"
        assert reg.execute("document_redo", ctx)["status"] == "ok"
        after_redo = reg.execute("document_undo", ctx)
        assert after_redo["status"] == "error" and after_redo["code"] == "UNDO_USER_EDIT"
        assert "user changed" not in after_redo["message"].lower()
        assert um.titles == ["A2", "A1", "old"]
