# Copyright (c) David Berlioz
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Undo/redo tools for all document types via XUndoManager.

With review mode off, these tools are the agent's only way to roll back its own bad edit;
otherwise only the user's Ctrl+Z can. The undo stack is SHARED with the user's manual edits.
``document_undo`` undoes only the agent's own steps unless ``include_user_edits`` is set; ``document_redo``
still walks the shared redo list."""

from __future__ import annotations

from contextlib import nullcontext
from typing import TYPE_CHECKING, Any

from plugin.doc.agent_undo import remember_tool_undo_after, tool_undo_record
from plugin.doc.compound_undo import commit_or_rollback, undo_titles
from plugin.doc.text_helpers import KeepViewSelection
from plugin.framework.doc_type import is_calc, is_impress, is_writer
from plugin.framework.errors import ToolExecutionError, format_error_payload, is_disposal, make_tool_error, reraise_if_disposed
from plugin.framework.i18n import N_, _
from plugin.framework.tool import ToolBase, ToolContext

if TYPE_CHECKING:
    from contextlib import AbstractContextManager

# Undo title of WriterAgent's own review popup when it groups several Accept or Reject
# dispatches into one step (inline_review._grouped_resolve_undo).
RESOLVE_AGENT_CHANGES_UNDO_TITLE = N_("Resolve agent changes")
# Undo titles of a native Accept or Reject in an English UI (STR_ACCEPT_REDLINE and
# STR_REJECT_REDLINE, sw/inc/strings.hrc); other UI languages translate them.
_NATIVE_RESOLVE_TITLE_PREFIXES = ("Accept change: ", "Reject change: ")


def is_resolve_undo_title(title: str) -> bool:
    """True when the undo step titled *title* is an Accept or Reject of a tracked change.

    That is the user's review decision, or one ``tracking_manage`` dispatched for them; the title
    does not say which.
    """
    return title == _(RESOLVE_AGENT_CHANGES_UNDO_TITLE) or title.startswith(_NATIVE_RESOLVE_TITLE_PREFIXES)


def commit_or_rollback_mutation(
    doc: Any,
    undo_title: str,
    mutate: Any,
    what: str,
    rollback_msg: str,
    *,
    code: str = "TOOL_EXECUTION_ERROR",
    session: Any | None = None,
    **extra_error: Any,
) -> dict[str, Any] | None:
    """Run mutate inside an undo transaction and turn a failure into a tool error.

    ``code`` is the error code used when mutate or the wrapper fails, unless the failure is a ``ToolExecutionError`` with its own code; that code names the real reason and is kept, while the message still starts with ``rollback_msg``.
    ``extra_error`` keys (for example ``deleted=0``) sit at the top level of that error.
    ``session`` is a review session whose records are dropped on rollback.
    Undo-manager problems use UNDO_UNAVAILABLE (``undo_unavailable_message(what)``),
    and any ``UndoOutcome.error`` (including UNDO_CONTEXT_LEAK and a
    ``RollbackFailedError`` payload) is returned unchanged.
    """
    deferred = False
    try:
        outcome = commit_or_rollback(
            doc, undo_title, mutate, what=what, session=session,
        )
    except ToolExecutionError as e:
        if e.code == "UNDO_UNAVAILABLE":
            return {**format_error_payload(e), **extra_error}
        cause: Exception = e
    except Exception as e:
        # Mutate failures come back on UndoOutcome; this arm catches rare faults in the
        # wrapper itself (such as the session snapshot), so the tool still gets a
        # structured error with its extra fields instead of a raw traceback.
        if is_disposal(e):
            raise
        cause = e
    else:
        if outcome.mutate_error is None:
            return outcome.error
        cause = outcome.mutate_error
        deferred = outcome.deferred
    # A coded ToolExecutionError (OBJECT_IN_REPLACE_RANGE, FIELD_NOT_RESTORED, ...) names the
    # real reason for the failure, so it keeps its code; ``code`` labels uncoded failures.
    if isinstance(cause, ToolExecutionError) and cause.code != ToolExecutionError.code:
        code = cause.code
    if deferred:
        return make_tool_error(f"The change failed inside an outer undo group ({cause}).", code=code)
    return make_tool_error(
        f"{rollback_msg} ({cause}).",
        code=code,
        top_level=extra_error,
    )


def _undo_steps(kwargs: dict[str, Any]) -> int:
    """Requested step count clamped to 1..10. The registry validator has already
    rejected a non-integer ``steps``; a missing, null or 0 value means one step."""
    return max(1, min(kwargs.get("steps") or 1, 10))


_UNDO_USER_EDIT = (
    "The document changed after your last recorded edit, maybe by the user, so nothing was undone. "
    "Fix your edit with another edit, or ask the user."
)
_UNDO_NO_OWN_STEPS = (
    "None of the steps on the undo list are known to be yours, so nothing was undone. "
    "Fix your edit with another edit, or ask the user."
)


def _own_undo_limit(ctx: ToolContext, requested: int) -> tuple[int, dict[str, Any] | None]:
    """How many steps ``document_undo`` may take, or an UNDO_USER_EDIT error.

    Undo goes on only when the current titles equal the remembered list, and
    at most as many steps as are the agent's. A missing record uses a
    different sentence from a title mismatch, so the model is not told the
    user edited when no agent step is remembered.
    """
    record = tool_undo_record(ctx.doc)
    current = undo_titles(ctx.doc)
    if record is None or record[1] <= 0:
        return 0, make_tool_error(_UNDO_NO_OWN_STEPS, code="UNDO_USER_EDIT")
    if current is None or current != record[0]:
        return 0, make_tool_error(_UNDO_USER_EDIT, code="UNDO_USER_EDIT")
    return min(requested, record[1]), None


def _step_undo_manager(
    ctx: ToolContext,
    action_key: str,
    kwargs: dict[str, Any],
) -> dict[str, Any]:
    requested = _undo_steps(kwargs)
    steps = requested
    own_undo = action_key == "undone" and not kwargs.get("include_user_edits")
    guard: AbstractContextManager[Any] = nullcontext()
    if is_calc(ctx.doc):
        # lazy: only Calc needs the cell-entry check and view restore.
        from plugin.calc.calc_utils import PreserveCalcView, refuse_while_user_types

        # Undo ends a cell entry and can crash LibreOffice 26.8. Call this before
        # the try: the except below returns make_tool_error(str(e)) and would drop
        # USER_IS_TYPING.
        refuse_while_user_types(ctx.ctx, ctx.doc)
        # LibreOffice puts the cursor on the undone change; restore the user's cell.
        guard = PreserveCalcView(ctx.doc)
    if own_undo:
        steps, refused = _own_undo_limit(ctx, requested)
        if refused is not None:
            return refused
    try:
        um = ctx.doc.getUndoManager()
        count = 0
        possible_fn = um.isRedoPossible if action_key == "redone" else um.isUndoPossible
        step_fn = um.redo if action_key == "redone" else um.undo
        if is_impress(ctx.doc):
            # lazy: weight, only Impress needs the draw bridge.
            from plugin.draw.bridge import SlideSorterGuard

            tool = "document_redo" if action_key == "redone" else "document_undo"
            guard = SlideSorterGuard(ctx.doc, f"{tool}: could not restore the Slide Sorter page")
        elif is_writer(ctx.doc):
            # LibreOffice puts the cursor on the undone change; restore the user's caret.
            guard = KeepViewSelection(ctx.doc.getCurrentController())
        with guard:
            for _unused in range(steps):
                if not possible_fn():
                    break
                if action_key == "undone" and is_resolve_undo_title(um.getCurrentUndoActionTitle()):
                    # Undoing a Reject would put a rejected agent change back as pending. tracking_manage
                    # dispatches the native command too, so its own resolve carries the same title.
                    if own_undo and count:
                        remember_tool_undo_after(ctx.doc, count)
                    return make_tool_error(
                        "The next undo step is an Accept or Reject of a tracked change (the user's, or one "
                        "made through tracking_manage), so it was not undone. Ask the user before changing "
                        "that review decision.",
                        code="UNDO_USER_REVIEW",
                        top_level={action_key: count},
                    )
                step_fn()
                count += 1
        if own_undo:
            remember_tool_undo_after(ctx.doc, count)
        elif action_key == "redone" and count:
            # Redo puts steps back that this record no longer owns, so the next
            # undo must not treat the restored list as the agent's.
            remember_tool_undo_after(ctx.doc, None)
        result: dict[str, Any] = {
            "status": "ok",
            action_key: count,
            "can_undo": um.isUndoPossible(),
            "can_redo": um.isRedoPossible(),
        }
        if own_undo and steps < requested:
            result["message"] = (
                f"Undid {count} step(s); only {steps} of the requested {requested} "
                "were your edits."
            )
        return result
    except Exception as e:
        reraise_if_disposed(e)
        if own_undo:
            remember_tool_undo_after(ctx.doc, None)
        return make_tool_error(str(e))


class Undo(ToolBase):
    """Undo the last action."""

    name: str | None = "document_undo"
    description: str = (
        "Undo the last change(s) you made in the document (all document types). By default only "
        "your own edits are undone; if the user changed the document afterwards, nothing is "
        "undone. Result reports undone plus can_undo/can_redo."
    )
    parameters: dict[str, Any] | None = {
        "type": "object",
        "properties": {
            "steps": {"type": "integer", "description": "Number of steps to undo (default: 1)."},
            # Named for its effect. Small models set a name like "user_asked" on any request to
            # undo, which skips the UNDO_USER_EDIT check and undoes the user's own typing.
            "include_user_edits": {
                "type": "boolean",
                "description": (
                    "Set to true only when the user asks to undo their own manual edits. "
                    "'Undo your last edit' means your edit; leave this false."
                ),
            },
        },
        "required": [],
    }
    uno_services: list[str] | None = None
    is_mutation: bool | None = True
    _action_key: str = "undone"

    def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        return _step_undo_manager(ctx, self._action_key, kwargs)


class Redo(Undo):
    """Redo the last undone action."""

    name: str | None = "document_redo"
    description: str = (
        "Redo the last undone change(s) in the document (all document types). The redo list is "
        "emptied by any later edit, including the user's — redo only what you yourself just "
        "undid, and tell the user."
    )
    parameters: dict[str, Any] | None = {"type": "object", "properties": {"steps": {"type": "integer", "description": "Number of steps to redo (default: 1)."}}, "required": []}
    _action_key: str = "redone"
