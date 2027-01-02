# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""App-agnostic planted faults that wrap any :class:`~tests.edit_checks.core.Action`."""

from __future__ import annotations

import copy
import random
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, replace
from typing import Any, Literal
from unittest.mock import patch

from plugin.doc.compound_undo import UndoLock, add_undo_action
from plugin.tests.testing_utils import TestingFactory
from tests.edit_checks.core import Action, App, Call, CheckName, Failure, check_edits, edit_rng, undo_titles

GenericFaultName = Literal[
    "nothing_done",
    "done_twice",
    "wrong_place",
    "half_done",
    "too_much",
    "extra_undo_step",
    "undo_list_cleared",
    "lost_on_saving",
]

FaultStatus = Literal["caught", "missed", "inapplicable"]

# Argument names that say where an edit goes (target object, cell, range, slide, search anchor, or slot).
# wrong_place may change only these keys, so an unlisted target surfaces as "only targets one location"
# rather than a false catch. "style" is added conditionally in _target_keys_for_call when the call also
# carries "content" (page header/footer), and "name"/"sheet" only count in wrong_place when the call's
# value already occurs in the before snapshot (distinguishing edits of existing objects from creates).
_TARGET_KEYS = frozenset({
    "after_text",
    "base_cell",
    "before_text",
    "cell",
    "cell_range",
    "destination_cell",
    "destination_sheet",
    "end",
    "end_anchor",
    "end_locator",
    "from_page",
    "ids",
    "index",
    "indices",
    "insert_after",
    "locator",
    "name",
    "occurrence",
    "old_content",
    "old_name",
    "page",
    "pages",
    "paragraph",
    "parent",
    "parent_name",
    "position",
    "range",
    "region",
    "role",
    "rule_index",
    "scope",
    "search",
    "shape_index",
    "sheet",
    "sheet_index",
    "source",
    "source_range",
    "source_sheet",
    "start",
    "start_anchor",
    "table_name",
    "target",
    "to_page",
})

# Optional selector/mode arguments that half_done must never drop (in addition to _TARGET_KEYS),
# because dropping one redirects or alters how the edit matches rather than omitting one part of it.
_HALF_DONE_PROTECTED_KEYS = frozenset({
    "case_sensitive",
    "family",
    "is_master_page",
    "kind",
    "match",
    "regex",
    "style",
})

# Target keys that name a new object in create tools and an existing object in edit tools.
_CREATED_NAME_KEYS = frozenset({"name", "sheet"})

_MULTI_FLAG_KEYS = ("replace_all", "all", "all_matches")
_COUNT_KEYS = ("rows", "cols", "columns", "count")
_HTML_BLOCK_RE = re.compile(r"<(p|li|tr|div|h[1-6])\b[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)
_A1_RANGE_RE = re.compile(r"^(.*?)([A-Za-z]+)(\d+):([A-Za-z]+)(\d+)$")
_ALT_TARGET_ATTEMPTS = 64
_EXTRA_UNDO_TITLE = "Planted extra undo step"


@dataclass(frozen=True)
class GenericFault:
    """One app-agnostic planted fault and the check(s) that must catch it."""

    name: GenericFaultName
    label: str
    caught_by: frozenset[CheckName]


@dataclass(frozen=True)
class FaultOutcome:
    """Outcome of running one :class:`GenericFault` against one :class:`Action`."""

    app: str
    action: str
    fault: GenericFaultName
    status: FaultStatus
    expected: frozenset[CheckName]
    got: frozenset[CheckName] = frozenset()
    reason: str = ""
    failures: tuple[Failure, ...] = ()


GENERIC_FAULTS: tuple[GenericFault, ...] = (
    GenericFault("nothing_done", "Nothing done", frozenset({"landed"})),
    GenericFault("done_twice", "Done twice", frozenset({"neighbours", "landed"})),
    GenericFault("wrong_place", "Wrong place", frozenset({"landed", "neighbours"})),
    GenericFault("half_done", "Half done", frozenset({"landed"})),
    GenericFault("too_much", "Too much", frozenset({"neighbours"})),
    GenericFault("extra_undo_step", "Extra undo step", frozenset({"undo"})),
    GenericFault("undo_list_cleared", "Undo list cleared", frozenset({"undo"})),
    GenericFault("lost_on_saving", "Lost on saving", frozenset({"save"})),
)

GENERIC_FAULTS_BY_NAME: dict[GenericFaultName, GenericFault] = {f.name: f for f in GENERIC_FAULTS}


def _target_keys_for_call(args: Mapping[str, Any]) -> frozenset[str]:
    if "content" in args:
        return _TARGET_KEYS | frozenset({"style"})
    return _TARGET_KEYS


def _added_undo_steps(before: tuple[str, ...], after: tuple[str, ...]) -> int:
    added = len(after) - len(before)
    if added <= 0 or after[added:] != before:
        return 0
    return added


def _value_in_snapshot(value: Any, node: Any) -> bool:
    """True when *value* already appears anywhere inside *node* (including dict keys)."""
    if value is None or value == "":
        return False
    if node == value:
        return True
    if isinstance(node, dict):
        return any(k == value or _value_in_snapshot(value, v) for k, v in node.items())
    if isinstance(node, (list, tuple, set, frozenset)):
        return any(_value_in_snapshot(value, item) for item in node)
    return False


def _find_wrong_place_args(
    action: Action[Any, Any],
    before: Any,
    call: Call[Any, Any],
    seed: int,
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """Ask *action* for another target on *before*, returning ``(merged_args, alt_args)`` or ``None``."""
    target_keys = _target_keys_for_call(call.args)
    for offset in range(1, _ALT_TARGET_ATTEMPTS + 1):
        alt = action.make(before, random.Random(seed + offset))
        if alt is None or alt.expect_refused:
            continue
        alt_target_keys = target_keys | _target_keys_for_call(alt.args)
        diff_keys = [
            key
            for key in (set(call.args) | set(alt.args)) & alt_target_keys
            if call.args.get(key) != alt.args.get(key)
            and (key not in _CREATED_NAME_KEYS or _value_in_snapshot(call.args.get(key), before))
        ]
        if not diff_keys:
            continue
        merged = dict(call.args)
        for key in diff_keys:
            if key in alt.args:
                merged[key] = alt.args[key]
            else:
                merged.pop(key, None)
        return merged, dict(alt.args)
    return None


def _shrink_a1_range_last_row(range_spec: Any, expected_rows: int) -> Any | None:
    """Drop the last row from an A1 range string (or 1-element list of one) when its height equals *expected_rows*."""
    if isinstance(range_spec, list) and len(range_spec) == 1 and isinstance(range_spec[0], str):
        shrunk = _shrink_a1_range_last_row(range_spec[0], expected_rows)
        return [shrunk] if shrunk is not None else None
    if not isinstance(range_spec, str):
        return None
    match = _A1_RANGE_RE.match(range_spec)
    if match is None:
        return None
    prefix, col1, row1_s, col2, row2_s = match.groups()
    row1, row2 = int(row1_s), int(row2_s)
    if row2 - row1 + 1 != expected_rows or row2 <= row1:
        return None
    return f"{prefix}{col1}{row1}:{col2}{row2 - 1}"


def _half_done_arg_variants(args: dict[str, Any]) -> list[dict[str, Any]]:
    """Generate reduced-argument variants that omit one part of a multi-part call."""
    variants: list[dict[str, Any]] = []
    protected_keys = _TARGET_KEYS | _HALF_DONE_PROTECTED_KEYS

    def _add(candidate: dict[str, Any]) -> None:
        if candidate != args and candidate not in variants:
            variants.append(candidate)

    for key, val in args.items():
        if key in protected_keys:
            continue
        if isinstance(val, list):
            if len(val) >= 2:
                if "range" in args:
                    shrunk_range = _shrink_a1_range_last_row(args["range"], len(val))
                    if shrunk_range is not None:
                        _add({**args, "range": shrunk_range, key: val[:-1]})
                _add({**args, key: val[:-1]})
            elif len(val) == 1 and isinstance(val[0], list) and len(val[0]) >= 2:
                _add({**args, key: [val[0][:-1]]})
        elif isinstance(val, dict) and len(val) >= 2:
            keys = list(val.keys())
            _add({**args, key: {k: val[k] for k in keys[:-1]}})

    for key in _MULTI_FLAG_KEYS:
        if args.get(key) is True:
            _add({**args, key: False})

    for key, val in args.items():
        if key in protected_keys or not isinstance(val, str):
            continue
        blocks = list(_HTML_BLOCK_RE.finditer(val))
        if len(blocks) >= 2:
            last = blocks[-1]
            _add({**args, key: val[: last.start()] + val[last.end() :]})
            continue
        lines = [line for line in val.splitlines() if line.strip()]
        if len(lines) >= 2:
            _add({**args, key: "\n".join(lines[:-1])})

    for key in _COUNT_KEYS:
        val = args.get(key)
        if isinstance(val, int) and not isinstance(val, bool) and val >= 2:
            _add({**args, key: val - 1})

    prop_keys = [key for key in args if key not in protected_keys and args[key] is not None]
    if len(prop_keys) >= 2:
        for drop_key in reversed(prop_keys):
            _add({k: v for k, v in args.items() if k != drop_key})

    return variants


def _ordered_untouched_list_indices(before: list[Any], after: list[Any]) -> list[int]:
    """Return indices of unchanged items in *after*, ordered nearest to the edit first."""
    if len(before) == len(after):
        changed = [i for i in range(len(after)) if before[i] != after[i]]
        untouched = [i for i in range(len(after)) if before[i] == after[i]]
        if not changed or not untouched:
            return []
        pivot = changed[0]
    else:
        prefix = 0
        while prefix < len(before) and prefix < len(after) and before[prefix] == after[prefix]:
            prefix += 1
        suffix = 0
        while (
            prefix + suffix < len(before)
            and prefix + suffix < len(after)
            and before[len(before) - 1 - suffix] == after[len(after) - 1 - suffix]
        ):
            suffix += 1
        untouched = [*range(prefix), *range(len(after) - suffix, len(after))]
        if not untouched:
            return []
        pivot = prefix

    # Prefer the item immediately after pivot, then before, then outward by distance.
    return sorted(untouched, key=lambda idx: (abs(idx - pivot), 0 if idx > pivot else 1, idx))


def _find_sibling_targets(
    before: Any,
    after: Any,
    path: tuple[Any, ...] = (),
) -> list[tuple[tuple[Any, ...], Any]]:
    """Locate untouched sibling entries next to the changed key or list element in *after*."""
    if isinstance(before, list) and isinstance(after, list):
        indices = _ordered_untouched_list_indices(before, after)
        return [((*path, idx), after[idx]) for idx in indices]

    if isinstance(before, dict) and isinstance(after, dict):
        changed = [k for k in after if k not in before or before[k] != after[k]]
        untouched = [k for k in after if k in before and before[k] == after[k]]
        if not changed:
            return []

        deeper: list[tuple[tuple[Any, ...], Any]] = []
        if path == ():
            for ck in changed:
                if ck in before and isinstance(after[ck], (list, dict)) and type(before[ck]) is type(after[ck]):
                    deeper.extend(_find_sibling_targets(before[ck], after[ck], (*path, ck)))
        elif len(changed) == 1 and changed[0] in before and not untouched:
            ck = changed[0]
            if isinstance(after[ck], (list, dict)) and type(before[ck]) is type(after[ck]):
                deeper = _find_sibling_targets(before[ck], after[ck], (*path, ck))

        keys = list(after.keys())
        pivot_pos = keys.index(changed[0])
        ordered_untouched = sorted(
            untouched,
            key=lambda k: (abs(keys.index(k) - pivot_pos), 0 if keys.index(k) > pivot_pos else 1, keys.index(k)),
        )
        at_level = [((*path, k), after[k]) for k in ordered_untouched]
        return [*deeper, *at_level]

    return []


def _perturb_value(value: Any) -> Iterator[Any]:
    """Yield type-preserving perturbed copies of *value*, preferring human-readable leaves first."""
    if isinstance(value, bool):
        yield not value
    elif isinstance(value, int):
        yield value + 1
    elif isinstance(value, float):
        yield value + 1.0
    elif isinstance(value, str):
        yield f"{value} [fault]"
    elif isinstance(value, list):
        if value:
            for item_variant in _perturb_value(value[0]):
                yield [item_variant, *value[1:]]
        else:
            yield ["__fault__"]
    elif isinstance(value, tuple):
        if value:
            for item_variant in _perturb_value(value[0]):
                yield (item_variant, *value[1:])
        else:
            yield ("__fault__",)
    elif isinstance(value, dict):
        if not value:
            yield {"__fault__": 1}
            return
        ordered_keys = sorted(value.keys(), key=lambda k: (0 if k == "text" else 1))
        for key in ordered_keys:
            for val_variant in _perturb_value(value[key]):
                out = dict(value)
                out[key] = val_variant
                yield out


def _set_at_path(root: Any, path: tuple[Any, ...], new_value: Any) -> Any:
    """Return a shallow-copied snapshot tree with *path* replaced by *new_value*."""
    if not path:
        return new_value
    head, tail = path[0], path[1:]
    if isinstance(root, dict):
        out = dict(root)
        out[head] = _set_at_path(root[head], tail, new_value)
        return out
    if isinstance(root, list):
        out_list = list(root)
        out_list[head] = _set_at_path(root[head], tail, new_value)
        return out_list
    raise TypeError(f"cannot descend into {type(root).__name__} at {head!r}")


def perturb_neighbour(before: Any, after: Any, app: App[Any, Any]) -> Any | None:
    """Perturb one untouched sibling next to the edit in *after* so ``app.differences`` observes it."""
    for target_path, orig_val in _find_sibling_targets(before, after):
        for new_val in _perturb_value(orig_val):
            candidate = _set_at_path(copy.deepcopy(after), target_path, new_val)
            if app.differences(after, candidate, None):
                return candidate
    return None


def _inapplicable(app: App[Any, Any], action: Action[Any, Any], fault: GenericFault, reason: str) -> FaultOutcome:
    return FaultOutcome(
        app=app.doc_type,
        action=action.name,
        fault=fault.name,
        status="inapplicable",
        expected=fault.caught_by,
        reason=reason,
    )


def score_fault_status(
    status: FaultStatus,
    reason: str,
    got: frozenset[CheckName],
    fault: GenericFault,
    baseline_failed: frozenset[CheckName],
) -> tuple[FaultStatus, str]:
    """Score a fault run against checks that already fail without the fault.

    Checks in *baseline_failed* are not credited as catches. When every check in
    ``fault.caught_by`` is already in *baseline_failed*, the result is inapplicable.
    """
    if status == "inapplicable":
        return "inapplicable", reason
    effective = fault.caught_by - baseline_failed
    if not effective:
        failed_list = ", ".join(sorted(fault.caught_by))
        return "inapplicable", f"already fails {failed_list} without a fault"
    got_live = got - baseline_failed
    if got_live & effective:
        return "caught", ""
    return "missed", f"expected {sorted(effective)}, got {sorted(got_live)}"


def _classify_outcome(
    app: App[Any, Any],
    action: Action[Any, Any],
    fault: GenericFault,
    failures: list[Failure],
    inapplicable_reason: str | None,
    baseline_failed: frozenset[CheckName],
) -> FaultOutcome:
    if inapplicable_reason is not None:
        return _inapplicable(app, action, fault, inapplicable_reason)
    got = frozenset(f.check for f in failures)
    status, reason = score_fault_status("missed", "", got, fault, baseline_failed)
    return FaultOutcome(
        app=app.doc_type,
        action=action.name,
        fault=fault.name,
        status=status,
        expected=fault.caught_by - baseline_failed,
        got=got,
        reason=reason,
        failures=tuple(failures),
    )


def can_attempt_fault(
    action: Action[Any, Any],
    view: Any,
    fault: GenericFault,
    seed: int = 0,
) -> bool:
    """Fast pure-Python pre-check for whether *fault* can be attempted on *action* given *view*."""
    call = action.make(view, edit_rng(seed, action.name))
    if call is None or call.expect_refused:
        return False
    if fault.name == "wrong_place":
        return _find_wrong_place_args(action, view, call, seed) is not None
    if fault.name == "half_done":
        return bool(_half_done_arg_variants(call.args))
    return True


def run_generic_fault(
    ctx: Any,
    doc: Any,
    app: App[Any, Any],
    action: Action[Any, Any],
    fault: GenericFault,
    *,
    seed: int = 0,
    initial_saved: dict[str, Any] | None = None,
    baseline_failed: frozenset[CheckName] = frozenset(),
    initial_snapshot: Any = None,
    end_snapshot: list[Any] | None = None,
) -> FaultOutcome:
    """Run *action* through :func:`check_edits` with generic *fault* injected.

    Checks in *baseline_failed* already failed when *action* ran without a fault and are not
    credited as catches. When every check in ``fault.caught_by`` is already in *baseline_failed*,
    the outcome is ``inapplicable``. Pass ``initial_snapshot`` only when it matches *doc*'s
    current state. When ``end_snapshot`` is passed, it is forwarded to :func:`check_edits`.
    """
    before = app.snapshot(doc) if initial_snapshot is None else initial_snapshot
    view = app.prepare_view(ctx, doc, before) if app.prepare_view is not None else before
    call = action.make(view, edit_rng(seed, action.name))
    if call is None:
        return _inapplicable(app, action, fault, "action.make() returned None on this document")
    if call.expect_refused:
        return _inapplicable(app, action, fault, "refused action")

    early_status, early_reason = score_fault_status(
        "missed", "", frozenset(), fault, baseline_failed
    )
    if early_status == "inapplicable":
        return _inapplicable(app, action, fault, early_reason)

    effective_expected = fault.caught_by - baseline_failed

    real_exec = TestingFactory.execute_tool
    check_save = "save" in effective_expected
    inapplicable_reason: str | None = None
    active_app: App[Any, Any] = app

    if fault.name == "nothing_done":

        def exec_nothing_done(target_doc: Any, *args: Any, **kwargs: Any) -> dict[str, Any]:
            nonlocal inapplicable_reason
            um = target_doc.getUndoManager()
            titles_before = undo_titles(um)
            res = real_exec(target_doc, *args, **kwargs)
            if res.get("status") != "ok":
                inapplicable_reason = f"tool returned status {res.get('status')!r}"
                return res
            added = _added_undo_steps(titles_before, undo_titles(um))
            if app.undo_cleared(res) or added <= 0 or not um.isUndoPossible():
                inapplicable_reason = "edit did not record an undoable step"
                return res
            for _idx in range(added):
                if um.isUndoPossible():
                    um.undo()
            return res

        wrapped_exec = exec_nothing_done

    elif fault.name == "done_twice":

        def exec_done_twice(target_doc: Any, *args: Any, **kwargs: Any) -> dict[str, Any]:
            nonlocal inapplicable_reason
            res1 = real_exec(target_doc, *args, **kwargs)
            if res1.get("status") != "ok":
                inapplicable_reason = f"first call returned status {res1.get('status')!r}"
                return res1
            snap1 = app.snapshot(target_doc)
            if app.undo_cleared(res1):
                res2 = real_exec(target_doc, *args, **kwargs)
            else:
                with UndoLock(target_doc, hide=True):
                    res2 = real_exec(target_doc, *args, **kwargs)
            if res2.get("status") != "ok":
                inapplicable_reason = f"second call refused ({res2.get('code') or res2.get('status')})"
                return res1
            snap2 = app.snapshot(target_doc)
            if not app.differences(snap1, snap2, None):
                inapplicable_reason = "second call was idempotent (no further change)"
            return res1

        wrapped_exec = exec_done_twice

    elif fault.name == "wrong_place":
        wrong = _find_wrong_place_args(action, view, call, seed)
        if wrong is None:
            return _inapplicable(app, action, fault, "action only targets one location on this document")
        merged_args, alt_args = wrong

        def exec_wrong_place(
            target_doc: Any,
            exec_ctx: Any,
            tool_name: str,
            _orig_args: dict[str, Any],
            **kwargs: Any,
        ) -> dict[str, Any]:
            nonlocal inapplicable_reason
            res = real_exec(target_doc, exec_ctx, tool_name, merged_args, **kwargs)
            if res.get("status") != "ok" and merged_args != alt_args:
                res = real_exec(target_doc, exec_ctx, tool_name, alt_args, **kwargs)
            if res.get("status") != "ok":
                inapplicable_reason = f"alternative target call returned {res.get('status')!r}"
            return res

        wrapped_exec = exec_wrong_place

    elif fault.name == "half_done":
        variants = _half_done_arg_variants(call.args)
        if not variants:
            return _inapplicable(app, action, fault, "single-part edit")

        def exec_half_done(
            target_doc: Any,
            exec_ctx: Any,
            tool_name: str,
            orig_args: dict[str, Any],
            **kwargs: Any,
        ) -> dict[str, Any]:
            nonlocal inapplicable_reason
            um = target_doc.getUndoManager()
            titles_full_before = undo_titles(um)
            full_res = real_exec(target_doc, exec_ctx, tool_name, orig_args, **kwargs)
            if full_res.get("status") != "ok":
                inapplicable_reason = f"full call returned status {full_res.get('status')!r}"
                return full_res
            added_full = _added_undo_steps(titles_full_before, undo_titles(um))
            if app.undo_cleared(full_res) or added_full <= 0 or not um.isUndoPossible():
                inapplicable_reason = "full edit did not record an undoable step"
                return full_res
            full_after = app.snapshot(target_doc)
            for _idx in range(added_full):
                if um.isUndoPossible():
                    um.undo()

            for candidate_args in variants:
                titles_before = undo_titles(um)
                res = real_exec(target_doc, exec_ctx, tool_name, candidate_args, **kwargs)
                if res.get("status") != "ok":
                    continue
                after_half = app.snapshot(target_doc)
                if app.differences(before, after_half, None) and app.differences(full_after, after_half, None):
                    return res
                if app.undo_cleared(res):
                    inapplicable_reason = "partial-edit variant cleared undo"
                    return res
                added = _added_undo_steps(titles_before, undo_titles(um))
                for _idx in range(added):
                    if um.isUndoPossible():
                        um.undo()
            inapplicable_reason = "no partial-edit variant produced a distinct partial change"
            return {"status": "ok"}

        wrapped_exec = exec_half_done

    elif fault.name == "too_much":
        orig_snapshot = app.snapshot
        snap_before: Any = before
        armed_after = False
        perturbed_once = False

        def faulty_snapshot(target_doc: Any) -> Any:
            nonlocal snap_before, armed_after, perturbed_once, inapplicable_reason
            snap = orig_snapshot(target_doc)
            if not armed_after:
                snap_before = snap
                return snap
            if not perturbed_once:
                perturbed_once = True
                perturbed = perturb_neighbour(snap_before, snap, app)
                if perturbed is None:
                    inapplicable_reason = "no untouched neighbour key in snapshot"
                    return snap
                return perturbed
            return snap

        active_app = replace(app, snapshot=faulty_snapshot)

        def exec_too_much(target_doc: Any, *args: Any, **kwargs: Any) -> dict[str, Any]:
            nonlocal armed_after, inapplicable_reason
            res = real_exec(target_doc, *args, **kwargs)
            if res.get("status") != "ok":
                inapplicable_reason = f"tool returned status {res.get('status')!r}"
            else:
                armed_after = True
            return res

        wrapped_exec = exec_too_much

    elif fault.name == "extra_undo_step":

        def exec_extra_undo(target_doc: Any, *args: Any, **kwargs: Any) -> dict[str, Any]:
            nonlocal inapplicable_reason
            res = real_exec(target_doc, *args, **kwargs)
            if res.get("status") != "ok":
                inapplicable_reason = f"tool returned status {res.get('status')!r}"
                return res
            if app.undo_cleared(res):
                inapplicable_reason = "action intentionally clears undo"
                return res
            add_undo_action(target_doc.getUndoManager(), _EXTRA_UNDO_TITLE, lambda: None, lambda: None)
            return res

        wrapped_exec = exec_extra_undo

    elif fault.name == "undo_list_cleared":

        def exec_undo_cleared(target_doc: Any, *args: Any, **kwargs: Any) -> dict[str, Any]:
            nonlocal inapplicable_reason
            res = real_exec(target_doc, *args, **kwargs)
            if res.get("status") != "ok":
                inapplicable_reason = f"tool returned status {res.get('status')!r}"
                return res
            if app.undo_cleared(res):
                inapplicable_reason = "action intentionally clears undo"
                return res
            um = target_doc.getUndoManager()
            if not undo_titles(um):
                inapplicable_reason = "undo list is already empty"
                return res
            um.clear()
            return res

        wrapped_exec = exec_undo_cleared

    else:
        orig_save = app.save_snapshots
        armed_save = False
        added_for_save = 0
        cleared_undo = False
        saved_before: dict[str, Any] | None = initial_saved

        def faulty_save_snapshots(save_ctx: Any, save_doc: Any) -> dict[str, Any]:
            nonlocal saved_before, inapplicable_reason
            if not armed_save:
                saved_before = orig_save(save_ctx, save_doc)
                return saved_before
            um = save_doc.getUndoManager()
            if not cleared_undo and added_for_save > 0 and um.isUndoPossible():
                undone = 0
                for _idx in range(added_for_save):
                    if not um.isUndoPossible():
                        break
                    um.undo()
                    undone += 1
                try:
                    return orig_save(save_ctx, save_doc)
                finally:
                    for _idx in range(undone):
                        if um.isRedoPossible():
                            um.redo()
            if saved_before is not None:
                return saved_before
            inapplicable_reason = "cannot revert edit for save snapshot"
            return orig_save(save_ctx, save_doc)

        active_app = replace(app, save_snapshots=faulty_save_snapshots)

        def exec_lost_on_saving(target_doc: Any, *args: Any, **kwargs: Any) -> dict[str, Any]:
            nonlocal armed_save, added_for_save, cleared_undo, inapplicable_reason
            um = target_doc.getUndoManager()
            titles_before = undo_titles(um)
            res = real_exec(target_doc, *args, **kwargs)
            if res.get("status") != "ok":
                inapplicable_reason = f"tool returned status {res.get('status')!r}"
                return res
            if not app.differences(before, app.snapshot(target_doc), None):
                inapplicable_reason = "action leaves the document unchanged"
                return res
            cleared_undo = app.undo_cleared(res)
            added_for_save = 0 if cleared_undo else _added_undo_steps(titles_before, undo_titles(um))
            armed_save = True
            return res

        wrapped_exec = exec_lost_on_saving

    with patch("tests.edit_checks.core.TestingFactory.execute_tool", side_effect=wrapped_exec):
        failures = check_edits(
            ctx,
            doc,
            active_app,
            [action],
            seed=seed,
            initial_saved=initial_saved,
            check_save=check_save,
            initial_snapshot=before,
            end_snapshot=end_snapshot,
        )

    return _classify_outcome(app, action, fault, failures, inapplicable_reason, baseline_failed)
