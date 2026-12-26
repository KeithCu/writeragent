#!/usr/bin/env python3
# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Standalone runner for longer edit-check runs (single sequences, --each, --pairs, --list, --summary).

Not used by CI. Requires a Python environment that can import ``uno`` (such as ``.venv/bin/python``
on Linux or LibreOffice's Python) because the app adapters are imported at startup. Spawns one
headless LibreOffice per worker with its own throwaway profile (reusing ``plugin.testing_runner``,
``scripts.lo_paths``, and ``scripts.uno_parallel``) so single replays and parallel pair sweeps stay
isolated from any open user LibreOffice session.
"""

from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
import functools
import json
import logging
import os
from pathlib import Path
import random
import secrets
import shlex
import shutil
import sys
import tempfile
import time
import traceback
from typing import Any, cast, get_args

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import lo_paths, uno_parallel  # noqa: E402
from tests.edit_checks.calc_actions import CALC_TARGET  # noqa: E402
from tests.edit_checks.core import (  # noqa: E402
    Action,
    AppTarget,
    CheckName,
    Failure,
    apply_setup,
    check_edits,
    classify_known_failures,
)
from tests.edit_checks.impress_actions import DRAW_TARGET, IMPRESS_TARGET  # noqa: E402
from tests.edit_checks.recipes import RECIPES, Recipe, build as build_recipe, parse_recipe_spec  # noqa: E402
from tests.edit_checks.writer import WRITER_TARGET  # noqa: E402
from tests.testing_utils import libreoffice_version  # noqa: E402

TARGETS: dict[str, AppTarget[Any, Any]] = {
    target.name: target for target in (WRITER_TARGET, CALC_TARGET, IMPRESS_TARGET, DRAW_TARGET)
}
DEFAULT_APP = "writer"
_DEFAULT_CATALOG: Sequence[Action[Any, Any]] = TARGETS[DEFAULT_APP].actions
_DEFAULT_BY_NAME: dict[str, Action[Any, Any]] = {act.name: act for act in _DEFAULT_CATALOG}
_CHECK_NAMES: frozenset[str] = frozenset(get_args(CheckName))

DEFAULT_SEQUENCE_TIMEOUT_SEC = 120
log = logging.getLogger(__name__)


def _failure_to_dict(failure: Failure) -> dict[str, Any]:
    entry: dict[str, Any] = {"check": failure.check, "action": failure.action, "details": failure.details}
    if failure.chain:
        entry["chain"] = True
    return entry


@dataclass(frozen=True)
class SequenceRecord:
    """Result of running one planned action sequence."""

    names: list[str]
    failures: list[dict[str, Any]]
    seconds: float
    skipped: list[str]
    seed: int = 0
    not_run: bool = False
    app: str = DEFAULT_APP
    lo_version: tuple[int, ...] = ()
    omitted_known: int = 0
    recipe: str | None = None

    def to_json_line(self) -> str:
        payload: dict[str, Any] = {
            "names": list(self.names),
            "failures": list(self.failures),
            "seconds": round(self.seconds, 3),
            "skipped": list(self.skipped),
            "seed": self.seed,
        }
        if self.not_run:
            payload["not_run"] = True
        if self.app != DEFAULT_APP:
            payload["app"] = self.app
        if self.lo_version:
            payload["lo_version"] = list(self.lo_version)
        if self.recipe is not None:
            payload["recipe"] = json.loads(self.recipe)
        return json.dumps(payload, ensure_ascii=False)

    @classmethod
    def from_json_line(cls, line: str) -> SequenceRecord:
        raw = json.loads(line)
        raw_recipe = raw.get("recipe")
        if isinstance(raw_recipe, Mapping):
            recipe_str: str | None = json.dumps(raw_recipe, ensure_ascii=False, separators=(",", ":"))
        elif isinstance(raw_recipe, str) and raw_recipe:
            recipe_str = raw_recipe
        else:
            recipe_str = None
        return cls(
            names=[str(x) for x in raw["names"]],
            failures=[
                {
                    "check": str(f["check"]),
                    "action": str(f["action"]),
                    "details": str(f["details"]),
                    **({"chain": True} if f.get("chain") else {}),
                }
                for f in raw.get("failures", [])
            ],
            seconds=float(raw.get("seconds", 0.0)),
            skipped=[str(x) for x in raw.get("skipped", [])],
            seed=int(raw.get("seed", 0)),
            not_run=bool(raw.get("not_run", False)),
            app=str(raw.get("app", DEFAULT_APP)),
            lo_version=tuple(int(x) for x in raw.get("lo_version", ())),
            recipe=recipe_str,
        )


@dataclass(frozen=True)
class FailureGroup:
    """Failures grouped by ``(app, check, action)`` with the shortest sequence that reproduced them."""

    check: str
    action: str
    count: int
    shortest_names: tuple[str, ...]
    shortest_seed: int
    app: str = DEFAULT_APP
    shortest_recipe: str | None = None


def parse_action_names(
    raw: str,
    available: Mapping[str, Action[Any, Any]] = _DEFAULT_BY_NAME,
) -> list[str]:
    """Parse a comma-separated list of action names and validate every entry."""
    names = [part.strip() for part in raw.split(",") if part.strip()]
    if not names:
        raise ValueError("--actions must list at least one action name")
    unknown = [name for name in names if name not in available]
    if unknown:
        valid = ", ".join(available)
        raise ValueError(f"unknown action(s): {', '.join(unknown)}. Valid actions: {valid}")
    return names


def select_actions(
    area: str | None = None,
    catalog: Sequence[Action[Any, Any]] = _DEFAULT_CATALOG,
) -> list[Action[Any, Any]]:
    """Filter *catalog* to *area* when given, raising ValueError for unknown areas."""
    if area is None:
        return list(catalog)
    selected = [act for act in catalog if act.area == area]
    if not selected:
        known = ", ".join(dict.fromkeys(act.area for act in catalog))
        raise ValueError(f"unknown area {area!r}. Valid areas: {known}")
    return selected


def load_sequence_list(
    path: Path,
    available: Mapping[str, Action[Any, Any]] = _DEFAULT_BY_NAME,
) -> list[list[str]]:
    """Load and validate a JSON list of action-name chains from *path*."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read --list file {path}: {exc}") from exc
    if not isinstance(raw, list):
        raise ValueError(f"--list file {path} must contain a JSON list of action-name lists")
    sequences: list[list[str]] = []
    unknown: list[str] = []
    for idx, entry in enumerate(raw):
        if not isinstance(entry, list) or not entry or not all(isinstance(name, str) and name.strip() for name in entry):
            raise ValueError(f"--list entry {idx} in {path} must be a non-empty list of action names")
        seq = [name.strip() for name in entry]
        for name in seq:
            if name not in available and name not in unknown:
                unknown.append(name)
        sequences.append(seq)
    if unknown:
        valid = ", ".join(available)
        raise ValueError(f"unknown action(s) in {path}: {', '.join(unknown)}. Valid actions: {valid}")
    return sequences


def plan_sequences(
    *,
    actions_arg: str | None = None,
    each: bool = False,
    pairs: bool = False,
    list_file: Path | None = None,
    area: str | None = None,
    catalog: Sequence[Action[Any, Any]] = _DEFAULT_CATALOG,
    shuffle: bool = False,
    limit: int | None = None,
    seed: int = 0,
) -> list[list[str]]:
    """Plan the ordered list of action-name sequences for ``--actions``, ``--each``, ``--pairs``, or ``--list``."""
    modes = sum(bool(flag) for flag in (actions_arg is not None, each, pairs, list_file is not None))
    if modes != 1:
        raise ValueError("specify exactly one of --actions, --each, --pairs, or --list")
    if limit is not None and limit < 1:
        raise ValueError("--limit must be >= 1")
    by_name = {act.name: act for act in catalog}
    if actions_arg is not None:
        if area is not None:
            raise ValueError("--area cannot be combined with --actions")
        sequences = [parse_action_names(actions_arg, by_name)]
    elif list_file is not None:
        if area is not None:
            raise ValueError("--area cannot be combined with --list")
        sequences = load_sequence_list(list_file, by_name)
    else:
        selected = select_actions(area, catalog)
        if each:
            sequences = [[act.name] for act in selected]
        else:
            sequences = [[first.name, second.name] for first in selected for second in selected]
    if shuffle:
        random.Random(seed).shuffle(sequences)
    if limit is not None:
        sequences = sequences[:limit]
    return sequences


def partition_sequences(sequences: Sequence[list[str]], workers: int) -> list[list[list[str]]]:
    """Split *sequences* round-robin across ``min(workers, len(sequences))`` buckets."""
    if workers < 1:
        raise ValueError("--workers must be >= 1")
    if not sequences:
        return []
    count = min(workers, len(sequences))
    buckets: list[list[list[str]]] = [[] for _idx in range(count)]
    for idx, seq in enumerate(sequences):
        buckets[idx % count].append(list(seq))
    return buckets


def _is_known_failure(
    record: SequenceRecord,
    fail: Mapping[str, Any],
    known: Mapping[tuple[str, CheckName], str],
) -> bool:
    check = str(fail["check"])
    if check not in _CHECK_NAMES:
        return False
    check_name = cast("CheckName", check)
    if (str(fail["action"]), check_name) in known:
        return True
    if bool(fail.get("chain")):
        # Chain-level save and final undo rollback failures are attributed to the last executed
        # action, so any action that actually ran in the chain may explain them.
        ran = Counter(record.names) - Counter(record.skipped)
        return any((name, check_name) in known for name in ran)
    return False


def filter_known_failures(
    records: Sequence[SequenceRecord],
    known: Mapping[tuple[str, CheckName], str] | None = None,
    *,
    targets: Mapping[str, AppTarget[Any, Any]] = TARGETS,
) -> tuple[list[SequenceRecord], int]:
    """Drop known failures from *records*, returning ``(filtered, omitted_count)``.

    When *known* is ``None``, each record uses its own app's and LibreOffice version's table
    from *targets*.
    """
    omitted = 0
    filtered: list[SequenceRecord] = []
    for rec in records:
        if known is not None:
            rec_known = known
        else:
            target = targets.get(rec.app)
            rec_known = target.known_for_version(rec.lo_version) if target is not None else {}
        kept: list[dict[str, Any]] = []
        rec_omitted = 0
        for fail in rec.failures:
            if _is_known_failure(rec, fail, rec_known):
                rec_omitted += 1
            else:
                kept.append(fail)
        omitted += rec_omitted
        filtered.append(replace(rec, failures=kept, omitted_known=rec.omitted_known + rec_omitted))
    return filtered, omitted


def resolve_recipes(
    recipe_arg: str | None = None,
    recipes_arg: str | None = None,
    *,
    app: str = DEFAULT_APP,
) -> list[Recipe] | None:
    """Resolve ``--recipe`` or ``--recipes`` into a list of Writer recipes, or ``None`` when neither is set."""
    if recipe_arg is None and recipes_arg is None:
        return None
    if app != "writer":
        raise ValueError("--recipe and --recipes are only supported with --app writer")
    if recipe_arg is not None and recipes_arg is not None:
        raise ValueError("specify at most one of --recipe or --recipes")
    if recipe_arg is not None:
        return [parse_recipe_spec(recipe_arg)]
    if recipes_arg == "all":
        return list(RECIPES)
    raise ValueError(f"unknown --recipes value {recipes_arg!r}; expected 'all'")


def replay_command(
    names: Sequence[str],
    seed: int = 0,
    *,
    app: str = DEFAULT_APP,
    recipe: str | None = None,
) -> str:
    """Format the CLI command that replays *names* with *seed* (and *recipe* JSON when given)."""
    joined = ",".join(names)
    app_flag = f" --app {app}" if app != DEFAULT_APP else ""
    cmd = f'python tests/edit_checks/run.py{app_flag} --actions "{joined}"'
    if seed != 0:
        cmd += f" --seed {seed}"
    if recipe:
        cmd += f" --recipe {shlex.quote(recipe)}"
    return cmd


def _recipe_label(recipe_json: str | None) -> str:
    if not recipe_json:
        return ""
    try:
        name = json.loads(recipe_json).get("name")
    except (json.JSONDecodeError, AttributeError):
        return ""
    return f"[{name}] " if name else ""


def format_record_line(record: SequenceRecord) -> str:
    """Format one human-readable status line (plus failure details when failed)."""
    label = f"{_recipe_label(record.recipe)}{', '.join(record.names)}"
    if record.not_run:
        return f"NOT_RUN  {label}"
    if record.failures:
        notes: list[str] = []
        if record.omitted_known:
            notes.append(f"{record.omitted_known} known omitted")
        if record.skipped:
            notes.append(f"skipped: {', '.join(record.skipped)}")
        extra = f"; {'; '.join(notes)}" if notes else ""
        lines = [f"FAIL  {label} ({record.seconds:.2f}s{extra})"]
        for fail in record.failures:
            details = str(fail["details"])
            detail_head = details.splitlines()[0] if details else ""
            lines.append(f"  [{fail['check']}] {fail['action']}: {detail_head}")
        if record.recipe:
            lines.append(
                f"  replay: {replay_command(record.names, record.seed, app=record.app, recipe=record.recipe)}"
            )
        return "\n".join(lines)
    if record.omitted_known:
        skip_note = f"; skipped: {', '.join(record.skipped)}" if record.skipped else ""
        return f"KNOWN  {label} ({record.omitted_known} omitted; {record.seconds:.2f}s{skip_note})"
    if record.skipped:
        return f"SKIP  {label} (skipped by rule: {', '.join(record.skipped)}; {record.seconds:.2f}s)"
    return f"PASS  {label} ({record.seconds:.2f}s)"


def group_failures(records: Sequence[SequenceRecord]) -> list[FailureGroup]:
    """Group failures by ``(app, check, action)`` and keep the shortest reproducing sequence for each group."""
    counts: dict[tuple[str, str, str], int] = {}
    shortest: dict[tuple[str, str, str], tuple[int, tuple[str, ...], int, str]] = {}
    for rec in records:
        cand = (len(rec.names), tuple(rec.names), rec.seed, rec.recipe or "")
        for fail in rec.failures:
            key = (rec.app, str(fail["check"]), str(fail["action"]))
            counts[key] = counts.get(key, 0) + 1
            prev = shortest.get(key)
            if prev is None or cand < prev:
                shortest[key] = cand
    groups = [
        FailureGroup(
            check=check,
            action=action,
            count=counts[(app, check, action)],
            shortest_names=shortest[(app, check, action)][1],
            shortest_seed=shortest[(app, check, action)][2],
            app=app,
            shortest_recipe=shortest[(app, check, action)][3] or None,
        )
        for app, check, action in counts
    ]
    groups.sort(key=lambda g: (-g.count, g.app, g.check, g.action))
    return groups


def format_summary(records: Sequence[SequenceRecord]) -> str:
    """Format ``--summary`` output: one line per ``(app, check, action)`` group with the shortest replay command."""
    groups = group_failures(records)
    not_run = sum(1 for rec in records if rec.not_run)
    if not groups:
        skipped = sum(1 for rec in records if rec.skipped and not rec.failures and not rec.not_run)
        extra = f", {not_run} not run" if not_run else ""
        return f"No failures ({len(records)} sequence(s), {skipped} skipped by rule{extra})."
    lines = [
        f"{g.check} | {g.action} | {g.count}x | {replay_command(g.shortest_names, g.shortest_seed, app=g.app, recipe=g.shortest_recipe)}"
        for g in groups
    ]
    if not_run:
        lines.append(f"not_run | {not_run} sequence(s) not run")
    return "\n".join(lines)


_Job = tuple[list[str], str | None]


def _partition_contiguous(items: Sequence[_Job], workers: int) -> list[list[_Job]]:
    """Split *items* into ``min(workers, len(items))`` contiguous buckets so same-recipe runs stay grouped."""
    if workers < 1:
        raise ValueError("--workers must be >= 1")
    if not items:
        return []
    count = min(workers, len(items))
    base, extra = divmod(len(items), count)
    buckets: list[list[_Job]] = []
    start = 0
    for idx in range(count):
        size = base + (1 if idx < extra else 0)
        buckets.append(list(items[start : start + size]))
        start += size
    return buckets


def reconcile_worker_results(
    jobs: Sequence[_Job],
    buckets: Sequence[Sequence[_Job]],
    worker_records: Sequence[Sequence[SequenceRecord]],
    worker_rcs: Sequence[int],
    *,
    seed: int = 0,
    app: str = DEFAULT_APP,
    interrupted: bool = False,
) -> list[SequenceRecord]:
    """Assemble one record per planned ``(names, recipe)`` job, marking dead-worker failures and unrun tails."""
    by_key: dict[tuple[tuple[str, ...], str | None], list[SequenceRecord]] = {}
    for bucket, done, rc in zip(buckets, worker_records, worker_rcs):
        for rec in done:
            by_key.setdefault((tuple(rec.names), rec.recipe), []).append(rec)
        remaining = list(bucket[len(done) :])
        if not remaining:
            continue
        last_recorded_stop = bool(done) and any(
            fail["check"] in ("timeout", "worker") for fail in done[-1].failures
        )
        if not interrupted and not last_recorded_stop:
            crashed_names, crashed_recipe = remaining[0]
            crash_rec = SequenceRecord(
                names=list(crashed_names),
                failures=[
                    {
                        "check": "worker",
                        "action": crashed_names[-1],
                        "details": f"worker exited {rc} before completing sequence",
                    }
                ],
                seconds=0.0,
                skipped=[],
                seed=seed,
                app=app,
                recipe=crashed_recipe,
            )
            by_key.setdefault((tuple(crashed_names), crashed_recipe), []).append(crash_rec)
            remaining = remaining[1:]
        for seq_names, seq_recipe in remaining:
            unrun = SequenceRecord(
                names=list(seq_names),
                failures=[],
                seconds=0.0,
                skipped=[],
                seed=seed,
                not_run=True,
                app=app,
                recipe=seq_recipe,
            )
            by_key.setdefault((tuple(seq_names), seq_recipe), []).append(unrun)

    ordered: list[SequenceRecord] = []
    for seq_names, seq_recipe in jobs:
        matches = by_key.get((tuple(seq_names), seq_recipe))
        if matches:
            ordered.append(matches.pop(0))
    return ordered


def load_jsonl(path: Path) -> list[SequenceRecord]:
    """Read complete JSON lines from *path*, stopping before an unterminated trailing line."""
    records: list[SequenceRecord] = []
    with path.open("rb") as handle:
        for raw_line in handle:
            if not raw_line.endswith(b"\n"):
                # A worker killed mid-write can leave a partial last line (possibly cut mid-UTF-8).
                print(f"warning: skipping unterminated last line in {path}", file=sys.stderr)
                break
            stripped = raw_line.decode("utf-8").strip()
            if stripped:
                records.append(SequenceRecord.from_json_line(stripped))
    return records


def write_jsonl(path: Path, records: Sequence[SequenceRecord]) -> None:
    """Write *records* as JSON lines to *path*."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for rec in records:
            handle.write(rec.to_json_line() + "\n")


# --- Isolated LibreOffice worker (runs under LO_PYTHON) ---------------------


def _start_worker_soffice(profile_dir: Path) -> Any:
    """Start headless soffice via ``plugin.testing_runner`` helpers and connect over UNO.

    Builds the headless argv directly instead of calling ``_soffice_bootstrap_command`` so
    edit-check workers skip the slow OXT build/install (tools execute in the Python client
    process, not inside LibreOffice).
    """
    # Worker-only weight: avoid importing the native testing runner harness in the parent CLI.
    import plugin.testing_runner as tr

    soffice = tr._resolve_soffice_bin()
    pipe_name = "uno" + secrets.token_hex(8)
    accept = f"pipe,name={pipe_name};urp;"
    cmd = [
        str(soffice),
        "--headless",
        "--nologo",
        "--nodefault",
        "--norestore",
        "--nofirststartwizard",
        "--nocrashreport",
        f"-env:UserInstallation={lo_paths.profile_url(profile_dir)}",
        f"--accept={accept}",
    ]
    child_env, _removed = tr._child_env_without_runner_python()
    child_env.setdefault("WRITERAGENT_KEYSTORE", "0")
    proc = tr._spawn_soffice(cmd, child_env)
    return tr._connect_uno_accept(
        proc,
        accept,
        path_label="edit-checks",
        delays=tr._headless_connect_delays(),
    )


def _format_exception_details(exc: BaseException, tb_text: str) -> str:
    """Format a raised exception with a one-line summary first followed by its full traceback."""
    head = f"{type(exc).__name__}: {exc}"
    body = tb_text.rstrip()
    return f"{head}\n{body}" if body else head


def disable_review_mode() -> None:
    """Keep review mode off regardless of user config, matching ``plugin.testing_runner``."""
    # Worker-only weight: keep plugin.framework.config out of the parent CLI.
    import plugin.framework.config as config_mod

    orig_get_config = config_mod.get_config

    def _get_config(key: str) -> Any:
        if key == "doc.agent_edit_review_mode":
            return "off"
        return orig_get_config(key)

    setattr(config_mod, "get_config", _get_config)


def _collect_setup_calls(
    seq_names: Sequence[str],
    setup_before: Mapping[str, Sequence[tuple[str, dict[str, Any]]]],
) -> list[tuple[str, dict[str, Any]]]:
    """Collect unique precondition tool calls for *seq_names* in first-seen order."""
    calls: list[tuple[str, dict[str, Any]]] = []
    seen: set[tuple[str, str]] = set()
    for name in seq_names:
        for tool_name, tool_args in setup_before.get(name, ()):
            key = (tool_name, json.dumps(tool_args, sort_keys=True))
            if key not in seen:
                seen.add(key)
                calls.append((tool_name, tool_args))
    return calls


def _run_worker(plan_path: Path, out_path: Path) -> int:
    # Worker-only weight: keep testing_runner and worker runtime bootstrap out of the parent CLI.
    from plugin.framework.queue_executor import install_from_environ
    import plugin.testing_runner as tr
    from plugin.tests.testing_utils import TestingFactory
    from tests.edit_checks.writer import prepare_writer_document, writer_fixture_key

    os.environ["WRITERAGENT_TESTING"] = "1"
    install_from_environ()

    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    app_name = str(plan.get("app", DEFAULT_APP))
    target = TARGETS[app_name]
    by_name = {act.name: act for act in target.actions}
    jobs: list[_Job] = [([str(n) for n in j["names"]], j.get("recipe")) for j in plan["jobs"]]
    seed = int(plan["seed"])
    timeout_sec = int(plan.get("timeout", DEFAULT_SEQUENCE_TIMEOUT_SEC))

    profile_dir = Path(tempfile.mkdtemp(prefix="writeragent-edit-checks-profile-")).resolve()
    keeper: Any = None
    timed_out = False
    worker_failed = False
    try:
        ctx = _start_worker_soffice(profile_dir)
        tr._rebootstrap_ctx(ctx)
        lo_ver = libreoffice_version(ctx)

        disable_review_mode()
        keeper = tr._open_keeper(ctx)

        out_path.parent.mkdir(parents=True, exist_ok=True)
        saved_by_fixture: dict[str, dict[str, Any]] = {}
        doc_cm: Any = None
        doc: Any = None
        reset_doc: Callable[[], None] | None = None
        base_open: Any = None
        base_saved: dict[str, Any] | None = None
        loop_finished = False
        doc_exc: tuple[type[BaseException], BaseException, Any] | tuple[None, None, None] = (None, None, None)
        if app_name != "writer":
            doc_cm = target.open_doc(ctx)
            doc, reset_doc = doc_cm.__enter__()
            base_open = target.app.snapshot(doc)
            base_saved = target.app.save_snapshots(ctx, doc)
        try:
            with out_path.open("w", encoding="utf-8") as handle:
                for idx, (seq_names, recipe_json) in enumerate(jobs):
                    seq_actions = [by_name[name] for name in seq_names]
                    step_skipped: list[str] = []
                    t0 = time.monotonic()

                    def _write_record(rec_failures: list[dict[str, Any]]) -> None:
                        rec = SequenceRecord(
                            names=seq_names,
                            failures=rec_failures,
                            seconds=time.monotonic() - t0,
                            skipped=step_skipped,
                            seed=seed,
                            app=app_name,
                            lo_version=lo_ver,
                            recipe=recipe_json,
                        )
                        handle.write(rec.to_json_line() + "\n")
                        handle.flush()

                    watchdog = tr._NativeTestWatchdog(f"edit-checks:{','.join(seq_names)}", float(timeout_sec))
                    raised: Exception | None = None
                    raised_tb = ""
                    failures: list[Failure] = []
                    try:
                        if app_name == "writer":
                            # A fresh document keeps style_update / style_import from leaking into the next sequence.
                            with TestingFactory.native_doc(ctx, doc_type="writer", reuse=False) as writer_doc:
                                if recipe_json is not None:
                                    build_recipe(writer_doc, Recipe.from_json(recipe_json))
                                    open_snap = target.app.snapshot(writer_doc)
                                    saved_snap = target.app.save_snapshots(ctx, writer_doc)
                                else:
                                    fixture = seq_names[0] if len(seq_names) == 1 else None
                                    prepare_writer_document(writer_doc, fixture)
                                    key = writer_fixture_key(fixture)
                                    # writer_snapshot reads every style and materializes it; take that snapshot once and reuse it.
                                    open_snap = target.app.snapshot(writer_doc)
                                    if key not in saved_by_fixture:
                                        saved_by_fixture[key] = target.app.save_snapshots(ctx, writer_doc)
                                    saved_snap = saved_by_fixture[key]
                                setup_calls = _collect_setup_calls(seq_names, target.setup_before)
                                if setup_calls:
                                    apply_setup(ctx, writer_doc, target.app.doc_type, ",".join(seq_names), setup_calls)
                                    seq_open = None
                                    seq_saved = None
                                else:
                                    seq_open = open_snap
                                    seq_saved = saved_snap
                                failures = check_edits(
                                    ctx,
                                    writer_doc,
                                    target.app,
                                    seq_actions,
                                    seed=seed,
                                    initial_snapshot=seq_open,
                                    initial_saved=seq_saved,
                                    skipped=step_skipped,
                                )
                        else:
                            if idx > 0 and reset_doc is not None:
                                reset_doc()
                            setup_calls = _collect_setup_calls(seq_names, target.setup_before)
                            if setup_calls:
                                apply_setup(ctx, doc, target.app.doc_type, ",".join(seq_names), setup_calls)
                                seq_open = None
                                seq_saved = None
                            else:
                                seq_open = base_open
                                seq_saved = base_saved
                            failures = check_edits(
                                ctx,
                                doc,
                                target.app,
                                seq_actions,
                                seed=seed,
                                initial_snapshot=seq_open,
                                initial_saved=seq_saved,
                                skipped=step_skipped,
                            )
                    except Exception as exc:
                        raised = exc
                        raised_tb = traceback.format_exc()
                    fired = watchdog.disarm()
                    if fired:
                        timed_out = True
                        _write_record(
                            [
                                {
                                    "check": "timeout",
                                    "action": seq_names[-1],
                                    "details": f"Timeout ({timeout_sec}s): soffice stopped; worker stopped",
                                }
                            ]
                        )
                        break
                    if raised is not None:
                        _write_record(
                            [
                                {
                                    "check": "worker",
                                    "action": seq_names[-1],
                                    "details": _format_exception_details(raised, raised_tb),
                                }
                            ]
                        )
                        worker_failed = True
                        break
                    _write_record([_failure_to_dict(f) for f in failures])
            loop_finished = True
        except BaseException:
            doc_exc = sys.exc_info()
            raise
        finally:
            if doc_cm is not None:
                try:
                    doc_cm.__exit__(*doc_exc)
                except Exception:
                    # Once the sequence loop has written its records (or timed out after soffice was killed),
                    # a Draw/Impress close-time abort must not discard completed results or hide exit code 124.
                    if loop_finished or timed_out or worker_failed:
                        log.warning("document close failed after worker loop finished", exc_info=True)
                    else:
                        raise
    finally:
        if keeper is not None and not timed_out:
            try:
                TestingFactory.close_doc(keeper)
            except Exception:
                log.debug("keeper close failed during worker teardown", exc_info=True)
        tr._terminate_bootstrap_soffice()
        shutil.rmtree(profile_dir, ignore_errors=True)
    if timed_out:
        return 124
    if worker_failed:
        return 1
    # Match plugin/testing_runner.py: skip pyuno destructor GC SIGABRT after clean completion.
    os._exit(0)


# --- Parent coordinator -----------------------------------------------------


def run_sequences(
    sequences: Sequence[list[str]],
    *,
    app: str = DEFAULT_APP,
    seed: int = 0,
    workers: int = 1,
    timeout: int = DEFAULT_SEQUENCE_TIMEOUT_SEC,
    out_file: Path | None = None,
    lo_python: str | None = None,
    recipes: Sequence[Recipe] | None = None,
) -> tuple[list[SequenceRecord], int]:
    """Run *sequences* across *workers* isolated LibreOffice processes and return ``(records, worker_rc)``."""
    if not sequences or (recipes is not None and not recipes):
        if out_file is not None:
            write_jsonl(out_file, [])
        return [], 0
    resolved_py = lo_python or (str(p) if (p := lo_paths.find_lo_python()) is not None else "")
    if not resolved_py:
        raise RuntimeError("LO_PYTHON not found; cannot launch LibreOffice worker")

    uno_parallel.reap_stale_worker_dirs()
    base_env = lo_paths.build_child_env(resolved_py)
    if recipes is None:
        jobs: list[_Job] = [(list(seq), None) for seq in sequences]
        job_buckets: list[list[_Job]] = [
            [(seq, None) for seq in bucket] for bucket in partition_sequences(sequences, workers)
        ]
    else:
        jobs = [(list(seq), r.to_json()) for r in recipes for seq in sequences]
        job_buckets = _partition_contiguous(jobs, workers)
    # Workers are numbered from 1, so index 0 is free for the coordinator's results directory.
    results_dir = uno_parallel.make_worker_tempdir(0)
    specs: list[uno_parallel.WorkerSpec] = []
    out_paths: list[Path] = []
    worker_results: list[uno_parallel.WorkerResult] = []
    interrupted = False
    try:
        for idx, bucket in enumerate(job_buckets, start=1):
            worker_tmp = uno_parallel.make_worker_tempdir(idx)
            plan_path = worker_tmp / "plan.json"
            plan_payload = {
                "app": app,
                "jobs": [{"names": seq, "recipe": r_json} for seq, r_json in bucket],
                "seed": seed,
                "timeout": timeout,
            }
            plan_path.write_text(json.dumps(plan_payload), encoding="utf-8")
            out_path = results_dir / f"worker-{idx}.jsonl"
            out_paths.append(out_path)
            cmd = [
                resolved_py,
                "-u",
                "-m",
                "tests.edit_checks.run",
                "--worker-plan",
                str(plan_path),
                "--worker-out",
                str(out_path),
            ]
            specs.append(
                uno_parallel.WorkerSpec(
                    index=idx,
                    files=[],
                    cmd=cmd,
                    env=uno_parallel.worker_tempdir_env(base_env, worker_tmp),
                    cwd=REPO_ROOT,
                    cleanup=functools.partial(uno_parallel.cleanup_worker_tempdir, worker_tmp),
                    target_label=f"{len(bucket)} sequence(s)",
                )
            )

        try:
            worker_results, log_dir = uno_parallel.run_workers(specs, label="edit-checks")
        except BaseException:
            interrupted = True
            raise

        # Keep the first non-zero code rather than max(): a signal-killed worker returns a negative code that max() would hide behind 0.
        worker_rc = next((res.returncode for res in worker_results if res.returncode != 0), 0)
        if worker_rc == 0 and log_dir is not None:
            shutil.rmtree(log_dir, ignore_errors=True)
        elif worker_rc != 0:
            uno_parallel.report_worker_results(worker_results, label="edit-checks", log_dir=log_dir)

        rc_by_index = {res.index: res.returncode for res in worker_results}
        worker_rcs = [rc_by_index.get(idx, 1) for idx in range(1, len(job_buckets) + 1)]
        worker_recs = [load_jsonl(path) if path.is_file() else [] for path in out_paths]
        ordered = reconcile_worker_results(
            jobs,
            job_buckets,
            worker_recs,
            worker_rcs,
            seed=seed,
            app=app,
            interrupted=False,
        )
        if out_file is not None:
            write_jsonl(out_file, ordered)
        return ordered, worker_rc
    finally:
        if interrupted and out_file is not None:
            partial_recs = [load_jsonl(path) if path.is_file() else [] for path in out_paths]
            partial = reconcile_worker_results(
                jobs,
                job_buckets,
                partial_recs,
                [130] * len(job_buckets),
                seed=seed,
                app=app,
                interrupted=True,
            )
            write_jsonl(out_file, partial)
        shutil.rmtree(results_dir, ignore_errors=True)


def build_parser() -> argparse.ArgumentParser:
    """Create the CLI argument parser for :mod:`tests.edit_checks.run`."""
    parser = argparse.ArgumentParser(
        description="Run edit-check sequences or summarize JSONL results.",
    )
    parser.add_argument(
        "--app",
        choices=tuple(TARGETS),
        default=None,
        help=f"Application to run ({', '.join(TARGETS)}; default: {DEFAULT_APP}).",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--actions", help="Comma-separated action names to run as one sequence on one document.")
    mode.add_argument("--each", action="store_true", help="Run every selected action alone.")
    mode.add_argument("--pairs", action="store_true", help="Run every ordered pair of selected actions.")
    mode.add_argument("--list", dest="list_file", type=Path, help="Run the action chains listed in a JSON file.")
    mode.add_argument("--summary", type=Path, help="Summarize failures from a JSONL file produced by --out.")

    parser.add_argument("--area", help="Limit --each or --pairs to one action area of the selected --app.")
    recipe_group = parser.add_mutually_exclusive_group()
    recipe_group.add_argument(
        "--recipe",
        help="Writer document recipe: a name from RECIPES, JSON text, or random:SEED:SIZE.",
    )
    recipe_group.add_argument(
        "--recipes",
        choices=("all",),
        help="Run every hand-written Writer recipe ('all').",
    )
    parser.add_argument(
        "--known",
        action="store_true",
        help="Leave out failures listed in each record's app known failures and print how many were omitted.",
    )
    parser.add_argument(
        "--shuffle",
        action="store_true",
        help="Shuffle planned sequences in a random order determined by --seed.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        help="Run at most N planned sequences (combine with --shuffle to sample).",
    )
    parser.add_argument("--seed", type=int, default=0, help="RNG seed passed to check_edits and --shuffle (default: 0).")
    parser.add_argument("--workers", type=int, default=1, help="Number of parallel LibreOffice workers (default: 1).")
    parser.add_argument(
        "--timeout",
        type=int,
        default=DEFAULT_SEQUENCE_TIMEOUT_SEC,
        help=f"Per-sequence timeout in seconds (default: {DEFAULT_SEQUENCE_TIMEOUT_SEC}).",
    )
    parser.add_argument("--out", type=Path, help="Write one JSON line per sequence to FILE.")

    # Internal flags used by spawned LO_PYTHON worker subprocesses.
    parser.add_argument("--worker-plan", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--worker-out", type=Path, help=argparse.SUPPRESS)
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint."""
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.worker_plan is not None:
        if args.worker_out is None:
            parser.error("--worker-plan requires --worker-out")
        return _run_worker(args.worker_plan, args.worker_out)

    if args.summary is not None:
        if args.app is not None:
            parser.error("--app cannot be combined with --summary")
        if args.area is not None:
            parser.error("--area cannot be combined with --summary")
        if args.recipe is not None or args.recipes is not None:
            parser.error("--recipe and --recipes cannot be combined with --summary")
        if args.shuffle or args.limit is not None:
            parser.error("--shuffle and --limit cannot be combined with --summary")
        records = load_jsonl(args.summary)
        omitted = 0
        if args.known:
            records, omitted = filter_known_failures(records)
        print(format_summary(records))
        if args.known:
            print(f"Known failures omitted: {omitted}")
        return 0

    app_name = args.app or DEFAULT_APP
    target = TARGETS[app_name]
    try:
        recipes = resolve_recipes(args.recipe, args.recipes, app=app_name)
        sequences = plan_sequences(
            actions_arg=args.actions,
            each=args.each,
            pairs=args.pairs,
            list_file=args.list_file,
            area=args.area,
            catalog=target.actions,
            shuffle=args.shuffle,
            limit=args.limit,
            seed=args.seed,
        )
        if args.workers < 1:
            raise ValueError("--workers must be >= 1")
        if args.timeout < 1:
            raise ValueError("--timeout must be >= 1")
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    records, worker_rc = run_sequences(
        sequences,
        app=app_name,
        seed=args.seed,
        workers=args.workers,
        timeout=args.timeout,
        out_file=args.out,
        recipes=recipes,
    )

    omitted = 0
    if args.known:
        records, omitted = filter_known_failures(records)

    for rec in records:
        print(format_record_line(rec))

    passed = sum(1 for r in records if not r.failures and not r.skipped and not r.not_run and not r.omitted_known)
    known_only = sum(1 for r in records if not r.failures and r.omitted_known and not r.not_run)
    skipped = sum(1 for r in records if not r.failures and not r.omitted_known and r.skipped and not r.not_run)
    failed = sum(1 for r in records if r.failures)
    not_run = sum(1 for r in records if r.not_run)
    extras: list[str] = []
    if known_only:
        extras.append(f"{known_only} known")
    if not_run:
        extras.append(f"{not_run} not run")
    extra = f", {', '.join(extras)}" if extras else ""
    print(f"Summary: {passed} passed, {skipped} skipped, {failed} failed{extra} ({len(records)} sequence(s))")
    if args.known:
        print(f"Known failures omitted: {omitted}")
    expected_count = len(sequences) * (len(recipes) if recipes is not None else 1)
    if args.each and not args.known:
        ran_names = [rec.names[0] for rec in records if rec.names and not rec.not_run and not rec.skipped]
        observed = [
            Failure(fail["check"], fail["action"], fail["details"])  # type: ignore[arg-type]
            for rec in records
            for fail in rec.failures
        ]
        lo_ver = next((rec.lo_version for rec in records if rec.lo_version), ())
        known_table = target.known_for_version(lo_ver)
        classify_problems = classify_known_failures(ran_names, observed, known_table)
        known = sum(1 for rec in records for fail in rec.failures if (fail["action"], fail["check"]) in known_table)
        if classify_problems:
            print("Known-failure classification:")
            for item in classify_problems:
                print(f"  {item}")
        else:
            print(f"{known} known failures, none unexpected")
        if worker_rc != 0 or not_run > 0 or len(records) != expected_count or classify_problems:
            return 1
        return 0
    if worker_rc != 0 or failed > 0 or not_run > 0 or len(records) != expected_count:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
