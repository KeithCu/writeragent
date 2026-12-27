
from typing import Any
from unittest.mock import MagicMock, patch
import weakref

import pytest

from plugin.doc.compound_undo import (
    RollbackFailedError,
    UndoContextLeakError,
    UndoLock,
    UndoStepOrRollback,
    WriterCompoundUndo,
    add_shape_insert_undo,
    add_undo_action,
    edit_with_property_undo,
    is_undo_locked,
    release_document_undo_actions,
    undo_titles,
)
from plugin.framework.errors import DocumentDisposedError, WriterAgentException, format_error_payload
from plugin.tests.testing_utils import DisposedException, FakeUndoManager
from tests.uno_fakes import PyUnoSimulatedException


class _MockUndoManager:
    def __init__(self):
        self.entered = False
        self.left = False
        self.undone = False
        self.redo_cleared = False
        self.titles = []
        self.discard_empty_context = False
        self.locked = False

    def isLocked(self) -> bool:
        return self.locked

    def enterUndoContext(self, title: str) -> None:
        self.entered = True
        self.current_title = title
        assert "WriterAgent" in title

    def leaveUndoContext(self) -> None:
        self.left = True
        if hasattr(self, "current_title"):
            if not self.discard_empty_context:
                self.titles.insert(0, self.current_title)
            del self.current_title

    def getAllUndoActionTitles(self):
        return tuple(self.titles)

    def undo(self) -> None:
        self.undone = True
        if self.titles:
            self.titles.pop(0)

    def clearRedo(self) -> None:
        self.redo_cleared = True


class _MockDoc:
    def __init__(self, recording=True):
        self.props = {"RecordChanges": recording}
        self.writes = []
        self.undo = _MockUndoManager()

    def getPropertyValue(self, name):
        return self.props[name]

    def setPropertyValue(self, name, value):
        self.writes.append((name, value))
        self.props[name] = value

    def getUndoManager(self):
        return self.undo


def test_writer_compound_undo_enter_close_and_idempotent():
    doc = _MockDoc(recording=True)
    cu = WriterCompoundUndo(doc, "WriterAgent: test")
    assert doc.undo.entered is True
    assert doc.undo.left is False
    cu.close()
    assert doc.undo.left is True
    cu.close()
    assert doc.undo.left is True


def test_writer_compound_undo_context_manager_closes_on_success_and_error():
    doc = _MockDoc(recording=True)
    with WriterCompoundUndo(doc, "WriterAgent: with-ok") as cu:
        assert cu is not None
        assert doc.undo.entered is True
        assert doc.undo.left is False
    assert doc.undo.left is True

    doc2 = _MockDoc(recording=True)
    try:
        with WriterCompoundUndo(doc2, "WriterAgent: with-err"):
            assert doc2.undo.entered is True
            raise RuntimeError("boom")
    except RuntimeError:
        pass
    assert doc2.undo.left is True


def test_writer_compound_undo_locked_manager_never_enters_or_leaves():
    doc = _MockDoc()
    doc.undo.locked = True
    cu = WriterCompoundUndo(doc, "WriterAgent: locked")
    assert cu.entered is False
    assert doc.undo.entered is False
    cu.close()
    assert doc.undo.left is False


def test_writer_compound_undo_reraises_disposal_from_enter():
    class _DisposedDoc:
        def getUndoManager(self):
            raise DisposedException("gone")

    with pytest.raises(DocumentDisposedError):
        WriterCompoundUndo(_DisposedDoc(), "WriterAgent: disposed")


def test_writer_compound_undo_reraises_disposal_from_leave():
    doc = _MockDoc()

    def _leave():
        raise DisposedException("gone")

    setattr(doc.undo, "leaveUndoContext", _leave)
    cu = WriterCompoundUndo(doc, "WriterAgent: disposed")
    with pytest.raises(DocumentDisposedError):
        cu.close()


class _FlakyLeaveUndoManager(_MockUndoManager):
    def __init__(self):
        super().__init__()
        self.fail_leave = 1

    def leaveUndoContext(self):
        if self.fail_leave:
            self.fail_leave -= 1
            raise RuntimeError("leave failed")
        super().leaveUndoContext()


def test_writer_compound_undo_close_can_retry_after_failed_leave():
    doc = _MockDoc()
    doc.undo = _FlakyLeaveUndoManager()
    cu = WriterCompoundUndo(doc, "WriterAgent: flaky")
    assert cu.close() is False
    assert doc.undo.left is False
    assert cu.close() is True
    assert doc.undo.left is True


def test_is_undo_locked_only_is_true_counts_as_locked():
    """PyUNO returns bool; test doubles may return other truthy values — only ``True`` locks."""

    class _Locked:
        def isLocked(self):
            return True

    class _UnlockedBool:
        def isLocked(self):
            return False

    class _UnlockedInt:
        def isLocked(self):
            return 1

    assert is_undo_locked(_Locked()) is True
    assert is_undo_locked(_UnlockedBool()) is False
    assert is_undo_locked(_UnlockedInt()) is False


def test_writer_compound_undo_enters_when_islocked_returns_one():
    doc = _MockDoc(recording=True)

    def _locked_one():
        return 1

    setattr(doc.undo, "isLocked", _locked_one)
    cu = WriterCompoundUndo(doc, "WriterAgent: truthy-not-true")
    assert cu.entered is True
    assert doc.undo.entered is True
    cu.close()


def test_writer_compound_undo_magicmock_islocked_enters():
    doc = MagicMock()
    mgr = MagicMock()
    assert mgr.isLocked() is not True
    doc.getUndoManager.return_value = mgr
    cu = WriterCompoundUndo(doc, "WriterAgent: mock")
    assert cu.entered is True
    mgr.enterUndoContext.assert_called_once_with("WriterAgent: mock")
    cu.close()


def test_writer_compound_undo_try_enter_returns_none_when_unavailable():
    # Locked
    doc_locked = MagicMock()
    doc_locked.getUndoManager.return_value.isLocked.return_value = True
    assert WriterCompoundUndo.try_enter(doc_locked, "WriterAgent: locked") is None

    # Non-disposal enter error
    doc_err = MagicMock()
    doc_err.getUndoManager.return_value.isLocked.return_value = False
    doc_err.getUndoManager.return_value.enterUndoContext.side_effect = RuntimeError("enter failed")
    assert WriterCompoundUndo.try_enter(doc_err, "WriterAgent: err") is None


def test_writer_compound_undo_try_enter_reraises_disposal():
    doc_disp = MagicMock()
    doc_disp.getUndoManager.side_effect = DisposedException("doc disposed")
    with pytest.raises(DocumentDisposedError):
        WriterCompoundUndo.try_enter(doc_disp, "WriterAgent: disp")


def test_writer_compound_undo_rollback_if_top():
    doc = MagicMock()
    mgr = MagicMock()
    mgr.isLocked.return_value = False
    mgr.getAllUndoActionTitles.side_effect = [(), ("WriterAgent: test",)]
    doc.getUndoManager.return_value = mgr

    cu = WriterCompoundUndo.try_enter(doc, "WriterAgent: test")
    assert cu is not None
    # Still open -> returns False, does not undo
    assert cu.rollback_if_top() is False
    mgr.undo.assert_not_called()
    mgr.clearRedo.assert_not_called()

    # Closed -> top title matches and changed -> undoes and clears redo
    assert cu.close() is True
    assert cu.rollback_if_top() is True
    mgr.undo.assert_called_once()
    mgr.clearRedo.assert_called_once()

    # Never entered -> returns False
    doc_locked = MagicMock()
    doc_locked.getUndoManager.return_value.isLocked.return_value = True
    cu_unentered = WriterCompoundUndo(doc_locked, "WriterAgent: unentered")
    assert cu_unentered.entered is False
    assert cu_unentered.rollback_if_top() is False

    # Titles unchanged -> does not undo
    doc_unchanged = MagicMock()
    mgr2 = MagicMock()
    mgr2.isLocked.return_value = False
    mgr2.getAllUndoActionTitles.side_effect = [("WriterAgent: test",), ("WriterAgent: test", "WriterAgent: test"), ("WriterAgent: test",)]
    doc_unchanged.getUndoManager.return_value = mgr2
    cu_unchanged = WriterCompoundUndo.try_enter(doc_unchanged, "WriterAgent: test")
    assert cu_unchanged is not None
    assert cu_unchanged.close() is True
    assert cu_unchanged.rollback_if_top() is False
    mgr2.undo.assert_not_called()
    mgr2.clearRedo.assert_not_called()


def test_undo_titles_returns_tuple_newest_first():
    doc = _MockDoc()
    doc.undo.titles = ["second", "first"]
    assert undo_titles(doc) == ("second", "first")
    doc.undo.titles = []
    assert undo_titles(doc) == ()


def test_undo_titles_none_when_unreadable():
    doc_err = MagicMock()
    doc_err.getUndoManager.return_value.getAllUndoActionTitles.side_effect = RuntimeError("fail")
    assert undo_titles(doc_err) is None


def test_undo_titles_reraises_disposal():
    doc = MagicMock()
    doc.getUndoManager.return_value.getAllUndoActionTitles.side_effect = DisposedException("gone")
    with pytest.raises(DocumentDisposedError):
        undo_titles(doc)


def test_writer_compound_undo_unreadable_titles_refuses_rollback():
    doc = MagicMock()
    mgr = MagicMock()
    mgr.isLocked.return_value = False
    mgr.getAllUndoActionTitles.side_effect = [RuntimeError("read failed"), ("WriterAgent: test",)]
    doc.getUndoManager.return_value = mgr

    cu = WriterCompoundUndo.try_enter(doc, "WriterAgent: test")
    assert cu is not None
    assert cu.entered is True
    assert cu._titles_before is None
    assert cu.close() is True
    assert cu.rollback_if_top() is False
    mgr.undo.assert_not_called()


def _doc_with_undo(undo_mgr):
    doc = MagicMock()
    doc.getUndoManager.return_value = undo_mgr
    return doc


def test_undo_step_or_rollback_undoes_own_group_on_error():
    fake = FakeUndoManager(titles=["Earlier"], drop_empty=True)
    doc = _doc_with_undo(fake)
    step = UndoStepOrRollback(doc, "WriterAgent: test")

    with pytest.raises(RuntimeError, match="boom"):
        with step:
            fake.record()
            raise RuntimeError("boom")

    assert step.rolled_back is True
    assert fake.undone == 1
    assert fake.titles == ["Earlier"]


def test_undo_step_or_rollback_keeps_group_on_success():
    fake = FakeUndoManager(titles=["Earlier"], drop_empty=True)
    doc = _doc_with_undo(fake)
    step = UndoStepOrRollback(doc, "WriterAgent: test")

    with step:
        fake.record()

    assert step.rolled_back is False
    assert fake.undone == 0
    assert fake.titles == ["WriterAgent: test", "Earlier"]


def test_undo_step_or_rollback_empty_group_keeps_older_same_title():
    fake = FakeUndoManager(titles=["WriterAgent: test"], drop_empty=True)
    doc = _doc_with_undo(fake)
    step = UndoStepOrRollback(doc, "WriterAgent: test")

    with pytest.raises(RuntimeError, match="boom"):
        with step:
            raise RuntimeError("boom")

    assert step.rolled_back is False
    assert step.rollback_reason is None
    assert fake.undone == 0
    assert fake.titles == ["WriterAgent: test"]


def test_undo_step_or_rollback_leaves_foreign_top_entry():
    class _ForeignLeaveFake(FakeUndoManager):
        def leaveUndoContext(self) -> None:
            super().leaveUndoContext()
            self.titles.insert(0, "User edit")

    fake = _ForeignLeaveFake()
    doc = _doc_with_undo(fake)
    step = UndoStepOrRollback(doc, "WriterAgent: test")
    body_exc = RuntimeError("boom")

    with pytest.raises(RollbackFailedError, match="boom") as exc_info:
        with step:
            raise body_exc

    assert exc_info.value.__cause__ is body_exc
    assert step.rolled_back is False
    assert fake.undone == 0
    assert fake.titles[0] == "User edit"


def test_undo_step_or_rollback_failed_undo_raises_rollback_failed():
    fake = FakeUndoManager(titles=["Earlier"], drop_empty=True, undo_error=RuntimeError("undo broke"))
    doc = _doc_with_undo(fake)
    step = UndoStepOrRollback(doc, "WriterAgent: test")

    with pytest.raises(RollbackFailedError) as exc_info:
        with step:
            fake.record()
            raise ValueError("body failed")

    assert exc_info.value.code == "ROLLBACK_FAILED"
    assert "undo broke" in str(exc_info.value)
    assert "body failed" in str(exc_info.value)
    assert step.rolled_back is False


def test_undo_step_or_rollback_failed_leave_raises_rollback_failed():
    doc, mgr = _mock_undo_doc()
    mgr.leaveUndoContext.side_effect = RuntimeError("leave failed")
    step = UndoStepOrRollback(doc, "WriterAgent: test")

    with pytest.raises(RollbackFailedError) as exc_info:
        with step:
            raise ValueError("body failed")

    assert exc_info.value.code == "ROLLBACK_FAILED"
    assert "leave failed" in str(exc_info.value)
    assert "body failed" in str(exc_info.value)
    mgr.undo.assert_not_called()


def test_undo_step_or_rollback_failed_leave_after_success_raises_leak():
    doc, mgr = _mock_undo_doc()
    leave_err = RuntimeError("leave failed")
    mgr.leaveUndoContext.side_effect = leave_err
    step = UndoStepOrRollback(doc, "WriterAgent: test")

    with pytest.raises(UndoContextLeakError) as exc_info:
        with step:
            pass

    assert exc_info.value.code == "UNDO_CONTEXT_LEAK"
    assert "leave failed" in str(exc_info.value)
    assert "The edit was applied" in str(exc_info.value)
    assert exc_info.value.__cause__ is leave_err
    mgr.undo.assert_not_called()
    assert step.rolled_back is False


def test_undo_step_or_rollback_nested_leak_is_a_rollback_failure():
    doc, mgr = _mock_undo_doc()
    mgr.leaveUndoContext.side_effect = RuntimeError("leave failed")

    with pytest.raises(RollbackFailedError) as exc_info:
        with UndoStepOrRollback(doc, "Outer"):
            with UndoStepOrRollback(doc, "Inner"):
                pass

    assert isinstance(exc_info.value.__cause__, UndoContextLeakError)
    mgr.undo.assert_not_called()


def test_undo_step_or_rollback_inside_open_group_defers_to_outer():
    fake = FakeUndoManager(titles=["Earlier"], drop_empty=True)
    doc = _doc_with_undo(fake)
    fake.enterUndoContext("Outer")
    try:
        with pytest.raises(RuntimeError, match="inner boom"):
            with UndoStepOrRollback(doc, "WriterAgent: inner") as step:
                fake.record()
                raise RuntimeError("inner boom")
        assert step.rolled_back is False
        assert step.rollback_reason is None
    finally:
        fake.leaveUndoContext()


def test_rollback_failed_error_keeps_writer_agent_exception_details():
    cause = WriterAgentException("bad input", code="INVALID_PARAM", details={"hint": "fix it"})
    err = RollbackFailedError("undo broke", cause)
    assert err.code == "ROLLBACK_FAILED"
    assert err.details == {"hint": "fix it"}
    assert "undo broke" in err.message
    assert "bad input" in err.message


def test_undo_step_or_rollback_rolls_back_at_full_stack():
    fake = FakeUndoManager(titles=["c", "b", "a"], limit=3, drop_empty=True)
    doc = _doc_with_undo(fake)
    step = UndoStepOrRollback(doc, "WriterAgent: test")

    with pytest.raises(RuntimeError, match="boom"):
        with step:
            fake.record()
            raise RuntimeError("boom")

    assert step.rolled_back is True
    assert fake.undone == 1
    assert fake.titles == ["c", "b"]


def test_undo_step_or_rollback_rolls_back_at_full_stack_of_same_title():
    fake_nonempty = FakeUndoManager(titles=["WriterAgent: test"] * 3, limit=3, drop_empty=True)
    doc_nonempty = _doc_with_undo(fake_nonempty)
    step_nonempty = UndoStepOrRollback(doc_nonempty, "WriterAgent: test")

    with pytest.raises(RuntimeError, match="boom"):
        with step_nonempty:
            fake_nonempty.record()
            raise RuntimeError("boom")

    assert step_nonempty.rolled_back is True
    assert fake_nonempty.undone == 1
    assert fake_nonempty.titles == ["WriterAgent: test"] * 2

    fake_empty = FakeUndoManager(titles=["WriterAgent: test"] * 3, limit=3, drop_empty=True)
    doc_empty = _doc_with_undo(fake_empty)
    step_empty = UndoStepOrRollback(doc_empty, "WriterAgent: test")

    with pytest.raises(RuntimeError, match="boom"):
        with step_empty:
            raise RuntimeError("boom")

    assert step_empty.rolled_back is False
    assert step_empty.rollback_reason is None
    assert fake_empty.undone == 0
    assert fake_empty.titles == ["WriterAgent: test"] * 2


def test_undo_step_or_rollback_nested_same_title_defers_to_outer():
    title = "WriterAgent: test"
    fake = FakeUndoManager(titles=[title] * 2, limit=3, drop_empty=True)
    doc = _doc_with_undo(fake)
    outer = UndoStepOrRollback(doc, title)
    inner = UndoStepOrRollback(doc, title)

    with pytest.raises(RuntimeError, match="boom"):
        with outer:
            with inner:
                fake.record()
                raise RuntimeError("boom")

    assert inner.deferred_to_outer is True
    assert inner.rolled_back is False
    assert outer.rolled_back is True
    assert fake.undone == 1
    assert fake.titles == [title] * 2


def test_undo_step_or_rollback_refuses_when_eviction_check_read_fails():
    title = "WriterAgent: test"
    mgr = MagicMock()
    mgr.isLocked.return_value = False
    mgr.isUndoPossible.return_value = True
    mgr.getAllUndoActionTitles.side_effect = [(title,) * 3, RuntimeError("unreadable"), (title,) * 3]
    doc = MagicMock()
    doc.getUndoManager.return_value = mgr

    with pytest.raises(RollbackFailedError) as exc_info:
        with UndoStepOrRollback(doc, title):
            raise RuntimeError("boom")

    assert exc_info.value.code == "ROLLBACK_FAILED"
    mgr.undo.assert_not_called()


def test_undo_step_or_rollback_skips_rollback_on_disposal():
    fake = FakeUndoManager()
    doc = _doc_with_undo(fake)
    step = UndoStepOrRollback(doc, "WriterAgent: test")

    with pytest.raises(DisposedException):
        with step:
            raise DisposedException("gone")

    assert step.rolled_back is False
    assert fake.undone == 0


def test_undo_step_or_rollback_locked_runs_body_without_group():
    fake = FakeUndoManager(locked=True)
    doc = _doc_with_undo(fake)
    ran = []
    step = UndoStepOrRollback(doc, "WriterAgent: test")

    with step:
        ran.append("ok")

    assert ran == ["ok"]
    assert step.entered is False
    assert step.rolled_back is False
    assert fake.entered == []
    assert fake.undone == 0


def test_undo_step_or_rollback_with_what_refuses_before_body():
    from plugin.doc.compound_undo import undo_unavailable_message
    from plugin.framework.errors import ToolExecutionError

    fake = FakeUndoManager(locked=True)
    doc = _doc_with_undo(fake)
    ran = []

    with pytest.raises(ToolExecutionError) as exc_info:
        with UndoStepOrRollback(doc, "T", what="this probe"):
            ran.append(1)

    assert exc_info.value.code == "UNDO_UNAVAILABLE"
    assert str(exc_info.value) == undo_unavailable_message("this probe")
    assert ran == []
    assert fake.entered == []


def _mock_undo_doc(*, titles_seq=None, locked=False):
    doc = MagicMock()
    mgr = MagicMock()
    mgr.isLocked.return_value = locked
    if titles_seq is not None:
        mgr.getAllUndoActionTitles.side_effect = titles_seq
    doc.getUndoManager.return_value = mgr
    return doc, mgr


def test_commit_or_rollback_success():
    from plugin.doc.compound_undo import UndoOutcome, commit_or_rollback

    doc, mgr = _mock_undo_doc()
    called = []
    outcome = commit_or_rollback(doc, "Title", lambda: called.append(1))
    assert outcome == UndoOutcome()
    assert called == [1]
    mgr.enterUndoContext.assert_called_once_with("Title")
    mgr.leaveUndoContext.assert_called_once()
    mgr.undo.assert_not_called()


def test_commit_or_rollback_locked_raises_undo_unavailable():
    from plugin.doc.compound_undo import commit_or_rollback
    from plugin.framework.errors import ToolExecutionError

    doc, mgr = _mock_undo_doc(locked=True)
    with pytest.raises(ToolExecutionError) as exc_info:
        commit_or_rollback(doc, "Title", lambda: None, what="this edit")
    assert exc_info.value.code == "UNDO_UNAVAILABLE"
    assert "this edit" in str(exc_info.value)
    mgr.enterUndoContext.assert_not_called()


def test_commit_or_rollback_magicmock_islocked_enters_and_mutates():
    from plugin.doc.compound_undo import UndoOutcome, commit_or_rollback

    doc = MagicMock()
    mgr = MagicMock()
    assert mgr.isLocked() is not True
    doc.getUndoManager.return_value = mgr

    called = []
    outcome = commit_or_rollback(doc, "Title", lambda: called.append(1))
    assert outcome == UndoOutcome()
    assert called == [1]
    mgr.enterUndoContext.assert_called_once_with("Title")


def test_commit_or_rollback_error_dict_rolls_back():
    from plugin.doc.compound_undo import commit_or_rollback

    doc, mgr = _mock_undo_doc(titles_seq=[(), ("Title",)])
    err = {"status": "error", "message": "boom"}
    outcome = commit_or_rollback(doc, "Title", lambda: err)
    assert outcome.error is err
    assert outcome.rolled_back is True
    mgr.leaveUndoContext.assert_called_once()
    mgr.undo.assert_called_once()


def test_commit_or_rollback_exception_rolls_back_and_returns_cause():
    from plugin.doc.compound_undo import commit_or_rollback

    doc, mgr = _mock_undo_doc(titles_seq=[(), ("Title",)])

    def mutate():
        raise ValueError("mutation error")

    outcome = commit_or_rollback(doc, "Title", mutate)
    assert isinstance(outcome.mutate_error, ValueError)
    assert str(outcome.mutate_error) == "mutation error"
    assert outcome.rolled_back is True
    assert outcome.rollback_failure is None
    mgr.leaveUndoContext.assert_called_once()
    mgr.undo.assert_called_once()


def test_commit_or_rollback_undo_failure_keeps_cause():
    from plugin.doc.compound_undo import commit_or_rollback

    doc, mgr = _mock_undo_doc(titles_seq=[(), ("Title",)])
    mgr.undo.side_effect = RuntimeError("undo failed")

    def mutate():
        raise ValueError("original cause")

    outcome = commit_or_rollback(doc, "Title", mutate)
    assert outcome.error is not None
    assert isinstance(outcome.rollback_failure, RollbackFailedError)
    assert outcome.error == format_error_payload(outcome.rollback_failure)
    assert outcome.error["status"] == "error"
    assert outcome.error["code"] == "ROLLBACK_FAILED"
    assert "undo failed" in outcome.error["message"]
    assert "original cause" in outcome.error["message"]
    assert outcome.mutate_error is None
    assert outcome.rolled_back is False


def test_commit_or_rollback_does_not_undo_previous_same_title_action():
    from plugin.doc.compound_undo import commit_or_rollback

    doc, mgr = _mock_undo_doc(titles_seq=[("Title",), ("Title", "Title"), ("Title",)])
    session = MagicMock()
    session.changes = [1, 2]
    discard_calls: list[int] = []
    session.discard_changes_since.side_effect = lambda n: discard_calls.append(n)

    def mutate():
        raise ValueError("failed before write")

    outcome = commit_or_rollback(doc, "Title", mutate, session=session)
    assert isinstance(outcome.mutate_error, ValueError)
    assert str(outcome.mutate_error) == "failed before write"
    assert outcome.rolled_back is False
    assert discard_calls == []
    mgr.leaveUndoContext.assert_called_once()
    mgr.undo.assert_not_called()


def test_undo_outcome_raise_failure():
    from plugin.doc.compound_undo import UndoOutcome

    UndoOutcome().raise_failure()
    with pytest.raises(ValueError, match="x"):
        UndoOutcome(mutate_error=ValueError("x")).raise_failure()
    rb = RollbackFailedError("undo failed", ValueError("x"))
    with pytest.raises(RollbackFailedError, match="undo failed"):
        UndoOutcome(mutate_error=ValueError("x"), rollback_failure=rb).raise_failure()


def test_commit_or_rollback_failed_leave_after_success_is_an_error():
    from plugin.doc.compound_undo import commit_or_rollback

    doc, mgr = _mock_undo_doc()
    mgr.leaveUndoContext.side_effect = RuntimeError("leave failed")

    outcome = commit_or_rollback(doc, "Title", lambda: None)
    assert outcome.error is not None
    assert outcome.rollback_failure is None
    assert isinstance(outcome.leak_failure, UndoContextLeakError)
    assert outcome.error == format_error_payload(outcome.leak_failure)
    assert outcome.error["status"] == "error"
    assert outcome.error["code"] == "UNDO_CONTEXT_LEAK"
    mgr.undo.assert_not_called()


def test_undo_outcome_raise_failure_raises_leak():
    from plugin.doc.compound_undo import UndoOutcome

    leak = UndoContextLeakError(RuntimeError("x"))
    with pytest.raises(UndoContextLeakError) as exc_info:
        UndoOutcome(error=format_error_payload(leak), leak_failure=leak).raise_failure()
    assert exc_info.value is leak


def test_commit_or_rollback_failed_leave_after_mutate_error_is_a_rollback_failure():
    from plugin.doc.compound_undo import commit_or_rollback

    doc, mgr = _mock_undo_doc()
    mgr.leaveUndoContext.side_effect = RuntimeError("leave failed")
    session = MagicMock()
    session.changes = [1]

    def mutate():
        raise ValueError("boom")

    outcome = commit_or_rollback(doc, "Title", mutate, session=session)
    assert isinstance(outcome.rollback_failure, RollbackFailedError)
    assert "leave failed" in str(outcome.rollback_failure)
    assert "boom" in str(outcome.rollback_failure)
    assert outcome.mutate_error is None
    assert outcome.rolled_back is False
    mgr.undo.assert_not_called()


def test_commit_or_rollback_disposal_skips_rollback():
    from plugin.doc.compound_undo import commit_or_rollback

    doc, mgr = _mock_undo_doc()

    def mutate():
        raise DocumentDisposedError("gone")

    with pytest.raises(DocumentDisposedError):
        commit_or_rollback(doc, "Title", mutate)
    mgr.undo.assert_not_called()
    mgr.leaveUndoContext.assert_called_once()


def test_commit_or_rollback_session_discard_runs_after_undo():
    from plugin.doc.compound_undo import commit_or_rollback

    doc, mgr = _mock_undo_doc(titles_seq=[(), ("Title",)])
    session = MagicMock()
    session.changes = [1, 2, 3]
    discard_calls: list[int] = []
    session.discard_changes_since.side_effect = lambda n: discard_calls.append(n)

    def mutate():
        raise ValueError("boom")

    commit_or_rollback(doc, "Title", mutate, session=session)
    assert discard_calls == [3]
    assert session.discard_changes_since.call_count == 1


def test_commit_or_rollback_session_discard_error_is_swallowed():
    from plugin.doc.compound_undo import commit_or_rollback

    doc, mgr = _mock_undo_doc(titles_seq=[(), ("Title",)])
    session = MagicMock()
    session.changes = [1]
    session.discard_changes_since.side_effect = RuntimeError("discard failed")

    def mutate():
        raise ValueError("original")

    outcome = commit_or_rollback(doc, "Title", mutate, session=session)
    assert isinstance(outcome.mutate_error, ValueError)
    assert str(outcome.mutate_error) == "original"
    assert outcome.rolled_back is True
    mgr.undo.assert_called_once()


def test_rollback_failure_follows_the_undo_stack():
    from plugin.doc.compound_undo import commit_or_rollback

    # 1. Undo ran -> rollback_failure is None.
    doc, _mgr = _mock_undo_doc(titles_seq=[(), ("Title",)])
    outcome = commit_or_rollback(doc, "Title", lambda: (_ for _ in ()).throw(ValueError("boom")))
    assert outcome.rolled_back is True
    assert outcome.rollback_failure is None

    # 2. Titles unchanged after failure -> rollback_failure is None and undo is not called.
    doc2, mgr2 = _mock_undo_doc(titles_seq=[("Prev",), ("Prev",)])
    outcome2 = commit_or_rollback(doc2, "Title", lambda: (_ for _ in ()).throw(ValueError("refused")))
    assert outcome2.rolled_back is False
    assert outcome2.rollback_failure is None
    mgr2.undo.assert_not_called()

    # 3. Another entry sits on top -> rollback_failure is set with ROLLBACK_FAILED.
    session = MagicMock()
    session.changes = [1]
    doc3, _mgr3 = _mock_undo_doc(titles_seq=[(), ("Other", "Title")])
    outcome3 = commit_or_rollback(
        doc3, "Title", lambda: (_ for _ in ()).throw(ValueError("partial")), session=session
    )
    assert outcome3.rolled_back is False
    assert outcome3.rollback_failure is not None
    assert outcome3.rollback_failure.code == "ROLLBACK_FAILED"

    # 4. Unreadable titles before the edit -> rollback_failure is set with ROLLBACK_FAILED.
    doc4, mgr4 = _mock_undo_doc()
    mgr4.getAllUndoActionTitles.side_effect = RuntimeError("unreadable")
    outcome4 = commit_or_rollback(doc4, "Title", lambda: (_ for _ in ()).throw(ValueError("boom")))
    assert outcome4.rolled_back is False
    assert outcome4.rollback_failure is not None
    assert outcome4.rollback_failure.code == "ROLLBACK_FAILED"
    assert "could not be read" in str(outcome4.rollback_failure)

    # 5. Success -> rollback_failure is always None, even when titles are unchanged.
    doc5, _mgr5 = _mock_undo_doc(titles_seq=[("Prev",), ("Prev",)])
    outcome5 = commit_or_rollback(doc5, "Title", lambda: None)
    assert outcome5.rolled_back is False
    assert outcome5.rollback_failure is None

    # 6. Full undo stack: EnterListAction dropped the oldest entry, leaving before[:-1].
    doc6, mgr6 = _mock_undo_doc(titles_seq=[("Title", "b", "c"), ("Title", "b")])
    outcome6 = commit_or_rollback(doc6, "Title", lambda: (_ for _ in ()).throw(ValueError("refused")))
    assert outcome6.rolled_back is False
    assert outcome6.rollback_failure is None
    mgr6.undo.assert_not_called()

    # 7. Nested group: titles never change, and isUndoPossible is False while an outer group is open.
    doc7, mgr7 = _mock_undo_doc(titles_seq=[("Outer",), ("Outer",)])
    mgr7.isUndoPossible.return_value = False
    outcome7 = commit_or_rollback(doc7, "Title", lambda: (_ for _ in ()).throw(ValueError("partial")))
    assert outcome7.rolled_back is False
    assert outcome7.rollback_failure is None
    assert outcome7.deferred is True
    assert isinstance(outcome7.mutate_error, ValueError)
    mgr7.undo.assert_not_called()

    # 8. Empty and outermost: same unchanged titles with isUndoPossible True.
    doc8, mgr8 = _mock_undo_doc(titles_seq=[("Outer",), ("Outer",)])
    mgr8.isUndoPossible.return_value = True
    outcome8 = commit_or_rollback(doc8, "Title", lambda: (_ for _ in ()).throw(ValueError("refused")))
    assert outcome8.rolled_back is False
    assert outcome8.rollback_failure is None
    assert outcome8.deferred is False
    mgr8.undo.assert_not_called()

    # 9. Cleared stack: non-empty before followed by empty after -> rollback_failure is set.
    doc9, mgr9 = _mock_undo_doc(titles_seq=[("Prev",), ()])
    outcome9 = commit_or_rollback(doc9, "Title", lambda: (_ for _ in ()).throw(ValueError("partial")))
    assert outcome9.rolled_back is False
    assert outcome9.rollback_failure is not None
    assert outcome9.rollback_failure.code == "ROLLBACK_FAILED"
    mgr9.undo.assert_not_called()


def test_undo_step_or_rollback_full_stack_empty_group():
    doc, mgr = _mock_undo_doc(titles_seq=[("Title", "b", "c"), ("Title", "b")])
    with pytest.raises(ValueError, match="refused"):
        with UndoStepOrRollback(doc, "Title") as step:
            raise ValueError("refused")
    assert step.rollback_reason is None
    assert step.rolled_back is False
    mgr.undo.assert_not_called()


def test_undo_lock_locks_and_unlocks_and_propagates_errors():
    mgr = MagicMock()
    mgr.isLocked.return_value = False
    doc = MagicMock()
    doc.getUndoManager.return_value = mgr

    with UndoLock(doc):
        mgr.lock.assert_called_once_with()
        mgr.unlock.assert_not_called()
    mgr.unlock.assert_called_once_with()

    mgr.reset_mock()
    mgr.isLocked.return_value = False
    with pytest.raises(RuntimeError, match="boom"):
        with UndoLock(doc):
            raise RuntimeError("boom")
    mgr.lock.assert_called_once_with()
    mgr.unlock.assert_called_once_with()


def test_undo_lock_skips_already_locked_manager():
    mgr = MagicMock()
    mgr.isLocked.return_value = True
    doc = MagicMock()
    doc.getUndoManager.return_value = mgr

    with UndoLock(doc):
        mgr.lock.assert_not_called()
    mgr.lock.assert_not_called()
    mgr.unlock.assert_not_called()


def test_undo_lock_hide_enters_hidden_when_undo_possible() -> None:
    doc = MagicMock()
    um = MagicMock()
    um.isLocked.return_value = False
    um.isUndoPossible.return_value = True
    doc.getUndoManager.return_value = um

    with UndoLock(doc, hide=True) as yielded_um:
        assert yielded_um is um
        um.enterHiddenUndoContext.assert_called_once()
        um.lock.assert_not_called()

    um.leaveUndoContext.assert_called_once()
    um.unlock.assert_not_called()


def test_undo_lock_hide_locks_when_undo_not_possible() -> None:
    doc = MagicMock()
    um = MagicMock()
    um.isLocked.return_value = False
    um.isUndoPossible.return_value = False
    doc.getUndoManager.return_value = um

    with UndoLock(doc, hide=True) as yielded_um:
        assert yielded_um is um
        um.lock.assert_called_once()
        um.enterHiddenUndoContext.assert_not_called()

    um.unlock.assert_called_once()
    um.leaveUndoContext.assert_not_called()


def test_undo_lock_without_hide_locks_a_nonempty_stack() -> None:
    doc = MagicMock()
    um = MagicMock()
    um.isLocked.return_value = False
    um.isUndoPossible.return_value = True
    doc.getUndoManager.return_value = um

    with UndoLock(doc) as yielded_um:
        assert yielded_um is um
        um.lock.assert_called_once()
        um.enterHiddenUndoContext.assert_not_called()

    um.unlock.assert_called_once()
    um.leaveUndoContext.assert_not_called()


def test_undo_lock_leaves_a_locked_manager_alone() -> None:
    doc = MagicMock()
    um = MagicMock()
    um.isLocked.return_value = True
    um.isUndoPossible.return_value = True
    doc.getUndoManager.return_value = um

    with UndoLock(doc) as yielded_um:
        assert yielded_um is um
        um.lock.assert_not_called()
        um.enterHiddenUndoContext.assert_not_called()

    um.unlock.assert_not_called()
    um.leaveUndoContext.assert_not_called()


def test_undo_lock_propagates_uno_exception_unchanged() -> None:
    doc = MagicMock()
    um = MagicMock()
    doc.getUndoManager.return_value = um

    exc = PyUnoSimulatedException("DisposedException")
    with pytest.raises(PyUnoSimulatedException) as ei:
        with UndoLock(doc, hide=True):
            raise exc

    assert ei.value is exc


def test_undo_lock_reraises_disposed_document() -> None:
    doc = MagicMock()
    doc.getUndoManager.side_effect = DisposedException()

    with pytest.raises(DocumentDisposedError):
        with UndoLock(doc):
            pass


def test_add_undo_action_builds_action_that_swallows_callback_errors() -> None:
    um = MagicMock()

    def raiser() -> None:
        raise RuntimeError("boom")

    on_redo = MagicMock()
    add_undo_action(um, "T", raiser, on_redo)

    action = um.addUndoAction.call_args.args[0]
    assert action.Title == "T"
    action.undo()
    action.redo()
    on_redo.assert_called_once_with()


def test_add_undo_action_reuses_action_class_across_calls() -> None:
    um = MagicMock()
    calls: list[str] = []
    add_undo_action(um, "First", lambda: calls.append("u1"), lambda: calls.append("r1"))
    add_undo_action(um, "Second", lambda: calls.append("u2"), lambda: calls.append("r2"))

    a1 = um.addUndoAction.call_args_list[0].args[0]
    a2 = um.addUndoAction.call_args_list[1].args[0]
    assert type(a1) is type(a2)
    assert (a1.Title, a2.Title) == ("First", "Second")
    a1.undo()
    a2.redo()
    assert calls == ["u1", "r2"]


def test_add_undo_action_skips_when_undo_locked() -> None:
    um = MagicMock()
    um.isLocked.return_value = True
    add_undo_action(um, "Locked", lambda: None, lambda: None)
    um.addUndoAction.assert_not_called()


def test_add_undo_action_releases_callbacks_on_close() -> None:
    class _HeldShape:
        pass

    close_listeners: list[Any] = []
    doc = MagicMock()
    doc.getRuntimeUID.return_value = "test-doc-close-reg"
    doc.addCloseListener.side_effect = close_listeners.append
    um = MagicMock()
    um.getParent.return_value = doc

    s1 = _HeldShape()
    s1_ref = weakref.ref(s1)
    ran: list[str] = []

    def make_cb(tag: str, shape: _HeldShape) -> Any:
        return lambda: ran.append(f"{tag}:{id(shape)}")

    add_undo_action(um, "First", make_cb("u1", s1), make_cb("r1", s1))
    del s1
    doc.addDocumentEventListener.assert_not_called()
    assert len(close_listeners) == 1
    action1 = um.addUndoAction.call_args.args[0]
    assert s1_ref() is not None

    # release_document_undo_actions drops callbacks synchronously before URP close while keeping the listener.
    release_document_undo_actions(doc)
    assert s1_ref() is None
    # Remaining entry on the stack is now a safe no-op.
    action1.undo()
    action1.redo()
    assert ran == []

    # A second action is tracked by the same close listener and dropped + unregistered on notifyClosing.
    s2 = _HeldShape()
    s2_ref = weakref.ref(s2)
    add_undo_action(um, "Second", make_cb("u2", s2), make_cb("r2", s2))
    del s2
    assert len(close_listeners) == 1
    assert s2_ref() is not None
    close_listeners[0].notifyClosing(doc)
    assert s2_ref() is None

    # A subsequent action attaches a fresh close listener because notifyClosing unregistered the old one.
    add_undo_action(um, "Third", lambda: None, lambda: None)
    assert len(close_listeners) == 2
    doc.addDocumentEventListener.assert_not_called()
    close_listeners[1].notifyClosing(doc)


def test_add_undo_action_cleans_up_registry_when_close_listener_attach_fails() -> None:
    doc = MagicMock()
    doc.getRuntimeUID.return_value = "test-doc-attach-fail"
    doc.addCloseListener.side_effect = [RuntimeError("attach failed"), None]
    um = MagicMock()
    um.getParent.return_value = doc

    add_undo_action(um, "T1", lambda: None, lambda: None)

    # The failed attach popped the registry entry, so a later call retries attaching.
    add_undo_action(um, "T2", lambda: None, lambda: None)
    assert doc.addCloseListener.call_count == 2
    doc.addDocumentEventListener.assert_not_called()
    doc.addCloseListener.call_args.args[0].notifyClosing(doc)


def test_add_shape_insert_undo_reads_current_page_and_restores_z_order() -> None:
    class _FakePage:
        def __init__(self) -> None:
            self.shapes: list[Any] = []

        def add(self, shape: Any) -> None:
            self.shapes.append(shape)
            shape._parent = self
            shape._z_order = len(self.shapes) - 1

        def remove(self, shape: Any) -> None:
            self.shapes.remove(shape)
            shape._parent = None

    class _FakeShape:
        def __init__(self, parent: _FakePage, z_order: int) -> None:
            self._parent: _FakePage | None = parent
            self._z_order = z_order

        def getParent(self) -> _FakePage | None:
            return self._parent

        def getPropertyValue(self, name: str) -> Any:
            assert name == "ZOrder"
            return self._z_order

        def setPropertyValue(self, name: str, value: Any) -> None:
            assert name == "ZOrder"
            self._z_order = value

    page0 = _FakePage()
    page1 = _FakePage()
    other = _FakeShape(page1, 0)
    page1.add(other)
    shape = _FakeShape(page0, 0)
    page0.add(shape)

    um = MagicMock()
    um.isLocked.return_value = False
    um.getParent.return_value = None
    add_shape_insert_undo(um, "Insert shape", shape)
    action = um.addUndoAction.call_args.args[0]

    # Simulate a content-exchange front slide insert moving shape onto page1 below another shape.
    page0.remove(shape)
    page1.shapes.insert(0, shape)
    shape._parent = page1
    shape._z_order = 0

    action.undo()
    assert page0.shapes == []
    assert page1.shapes == [other]

    action.redo()
    assert shape in page1.shapes
    assert shape not in page0.shapes
    assert shape.getPropertyValue("ZOrder") == 0


def test_controller_lock_unlocks_on_error_and_respects_outer_lock() -> None:
    from plugin.doc.compound_undo import ControllerLock

    doc = MagicMock()
    doc.hasControllersLocked.return_value = False
    with pytest.raises(RuntimeError, match="boom"):
        with ControllerLock(doc):
            raise RuntimeError("boom")
    doc.lockControllers.assert_called_once()
    doc.unlockControllers.assert_called_once()

    locked_doc = MagicMock()
    locked_doc.hasControllersLocked.return_value = True
    with ControllerLock(locked_doc):
        pass
    locked_doc.lockControllers.assert_not_called()
    locked_doc.unlockControllers.assert_not_called()


def test_controller_lock_preserves_pyuno_exception_and_unlocks() -> None:
    from plugin.doc.compound_undo import ControllerLock
    from tests.uno_fakes import PyUnoSimulatedException

    doc = MagicMock()
    doc.hasControllersLocked.return_value = False
    err = PyUnoSimulatedException("control insert boom")

    with pytest.raises(PyUnoSimulatedException) as caught:
        with ControllerLock(doc):
            raise err

    assert caught.value is err
    doc.lockControllers.assert_called_once_with()
    doc.unlockControllers.assert_called_once_with()


def test_controller_lock_unlock_disposal_raises_only_without_inflight_error() -> None:
    from plugin.doc.compound_undo import ControllerLock

    doc = MagicMock()
    doc.hasControllersLocked.return_value = False
    doc.unlockControllers.side_effect = DisposedException("gone")

    with pytest.raises(DocumentDisposedError):
        with ControllerLock(doc):
            pass

    with pytest.raises(RuntimeError, match="boom"):
        with ControllerLock(doc):
            raise RuntimeError("boom")


def test_undo_unavailable_user_text_maps_only_undo_unavailable() -> None:
    from plugin.doc.compound_undo import (
        undo_unavailable_error,
        undo_unavailable_user_message,
        undo_unavailable_user_text,
    )
    from plugin.framework.errors import ToolExecutionError

    assert undo_unavailable_user_text(undo_unavailable_error("insert")) == undo_unavailable_user_message()
    assert undo_unavailable_user_text(ToolExecutionError("other", code="OTHER")) is None
    assert undo_unavailable_user_text(RuntimeError("boom")) is None


class _FakePropTarget:
    def __init__(self, props: dict[str, Any]) -> None:
        self.props = dict(props)
        self.writes: list[tuple[str, Any]] = []

    def getPropertyValue(self, name: str) -> Any:
        return self.props[name]

    def setPropertyValue(self, name: str, value: Any) -> None:
        self.writes.append((name, value))
        self.props[name] = value


def test_edit_with_property_undo_restores_only_changed() -> None:
    target = _FakePropTarget({"A": 1, "B": "keep", "C": False})
    um = MagicMock()
    um.isLocked.return_value = False
    um.getParent.return_value = None
    doc = MagicMock()
    doc.getUndoManager.return_value = um

    def edit() -> str:
        target.setPropertyValue("A", 2)
        target.setPropertyValue("C", True)
        return "done"

    res = edit_with_property_undo(doc, "Props", [(target, ("A", "B", "C"))], edit)
    assert res == "done"
    um.addUndoAction.assert_called_once()
    action = um.addUndoAction.call_args.args[0]
    assert action.Title == "Props"

    target.writes.clear()
    action.undo()
    assert target.props == {"A": 1, "B": "keep", "C": False}
    assert target.writes == [("A", 1), ("C", False)]

    target.writes.clear()
    action.redo()
    assert target.props == {"A": 2, "B": "keep", "C": True}
    assert target.writes == [("A", 2), ("C", True)]


def test_edit_with_property_undo_adds_nothing_when_unchanged() -> None:
    target = _FakePropTarget({"A": 1, "B": "keep"})
    um = MagicMock()
    um.isLocked.return_value = False
    doc = MagicMock()
    doc.getUndoManager.return_value = um

    res = edit_with_property_undo(doc, "Props", [(target, ("A", "B"))], lambda: 42)
    assert res == 42
    um.addUndoAction.assert_not_called()


def test_edit_with_property_undo_restores_other_targets_after_a_failed_write() -> None:
    first, second = MagicMock(), MagicMock()
    values = {first: 1, second: 2}
    for target in (first, second):
        target.getPropertyValue.side_effect = lambda _name, t=target: values[t]
    doc = MagicMock()
    doc.getUndoManager.return_value.isLocked.return_value = False
    after_write = MagicMock()

    def edit() -> None:
        values[first], values[second] = 10, 20

    with patch("plugin.doc.compound_undo.add_undo_action") as add:
        edit_with_property_undo(doc, "Props", [(first, ("A",)), (second, ("B",))], edit, after_write=after_write)

    first.setPropertyValue.side_effect = RuntimeError("deleted")
    add.call_args.args[2]()

    second.setPropertyValue.assert_called_once_with("B", 2)
    after_write.assert_called_once_with()


def test_edit_with_property_undo_resolves_finder_target_on_undo_and_redo() -> None:
    original = _FakePropTarget({"A": 1})
    holder = {"obj": original}
    um = MagicMock()
    um.isLocked.return_value = False
    um.getParent.return_value = None
    doc = MagicMock()
    doc.getUndoManager.return_value = um

    def find_live() -> _FakePropTarget:
        return holder["obj"]

    edit_with_property_undo(doc, "Props", [(find_live, ("A",))], lambda: original.setPropertyValue("A", 2))
    action = um.addUndoAction.call_args.args[0]

    recreated = _FakePropTarget({"A": 2})
    holder["obj"] = recreated
    original.writes.clear()
    action.undo()
    assert original.writes == []
    assert recreated.props["A"] == 1
    assert recreated.writes == [("A", 1)]

    recreated_again = _FakePropTarget({"A": 1})
    holder["obj"] = recreated_again
    recreated.writes.clear()
    action.redo()
    assert recreated.writes == []
    assert recreated_again.props["A"] == 2
    assert recreated_again.writes == [("A", 2)]


def test_edit_with_property_undo_skips_missing_finder_target_and_restores_others() -> None:
    first = _FakePropTarget({"A": 1})
    second = _FakePropTarget({"B": 2})
    first_live: _FakePropTarget | None = first
    doc = MagicMock()
    doc.getUndoManager.return_value.isLocked.return_value = False
    after_write = MagicMock()

    def edit() -> None:
        first.setPropertyValue("A", 10)
        second.setPropertyValue("B", 20)

    with patch("plugin.doc.compound_undo.add_undo_action") as add:
        edit_with_property_undo(
            doc,
            "Props",
            [(lambda: first_live, ("A",)), (lambda: second, ("B",))],
            edit,
            after_write=after_write,
        )

    first_live = None
    first.writes.clear()
    second.writes.clear()
    add.call_args.args[2]()

    assert first.writes == []
    assert second.writes == [("B", 2)]
    after_write.assert_called_once_with()


def test_edit_with_property_undo_finder_none_adds_nothing() -> None:
    original = _FakePropTarget({"A": 1})
    live: _FakePropTarget | None = original
    um = MagicMock()
    um.isLocked.return_value = False
    doc = MagicMock()
    doc.getUndoManager.return_value = um

    edit_with_property_undo(doc, "Props", [(lambda: None, ("A",))], lambda: original.setPropertyValue("A", 2))
    um.addUndoAction.assert_not_called()

    def delete_during_edit() -> None:
        nonlocal live
        original.setPropertyValue("A", 3)
        live = None

    edit_with_property_undo(doc, "Props", [(lambda: live, ("A",))], delete_during_edit)
    um.addUndoAction.assert_not_called()
