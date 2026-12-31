#!/usr/bin/env python3
# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Standalone runner for longer edit-check runs (single sequences, --each, --pairs, --list, --chains, --summary).

Not used by CI. Requires a Python environment that can import ``uno`` (such as ``.venv/bin/python``
on Linux or LibreOffice's Python) because the app adapters are imported at startup. Spawns one
headless LibreOffice per worker with its own throwaway profile (reusing ``plugin.testing_runner``,
``scripts.lo_paths``, and ``scripts.uno_parallel``) so single replays and parallel pair sweeps stay
isolated from any open user LibreOffice session.

By default the checks run inside that LibreOffice (:mod:`tests.edit_checks.inproc_worker`) and
the worker process only watches; ``--urp`` runs them in the worker process over the UNO pipe.
"""

from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
import functools
import importlib
import importlib.util
import io
import json
import logging
import os
from pathlib import Path
import random
import re
import secrets
import shlex
import shutil
import sys
import tempfile
import time
import traceback
from typing import Any, Protocol, TypeVar, cast, get_args

import uno
from com.sun.star.beans import NamedValue
from com.sun.star.task import PasswordRequest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from plugin.doc.document_file_tools import AbortPrompts  # noqa: E402
from plugin.framework.errors import is_disposal  # noqa: E402
from plugin.framework.uno_context import create_property_value, get_desktop  # noqa: E402
from plugin.tests.testing_utils import TestingFactory  # noqa: E402
# Stripped release bundles omit scripts/; the UNO release check stages the
# helpers outside the bundle on PYTHONPATH.
if (REPO_ROOT / "scripts").is_dir() or importlib.util.find_spec("scripts") is not None:
    from scripts import lo_paths, uno_parallel
from tests.edit_checks.calc import calc_snapshot  # noqa: E402
from tests.edit_checks.calc_actions import CALC_TARGET  # noqa: E402
from tests.edit_checks.calc_random import CALC_RANDOM_TARGET, set_active_workbook  # noqa: E402
from tests.edit_checks.calc_workbooks import DEFAULT_WORKBOOK, WORKBOOK_NAMES  # noqa: E402
from tests.edit_checks.chains import Chain, plan_chains  # noqa: E402
from tests.edit_checks.core import (  # noqa: E402
    Action,
    AppTarget,
    CheckName,
    Failure,
    apply_setup,
    check_edits,
    classify_known_failures,
    split_by_format,
)
from tests.edit_checks.impress_actions import DRAW_TARGET, IMPRESS_TARGET  # noqa: E402
from tests.edit_checks.inproc_worker import IMPL_NAME as INPROC_IMPL_NAME  # noqa: E402
from tests.edit_checks.object_actions import OBJECT_TARGETS  # noqa: E402
from tests.edit_checks.recipes import RECIPES, Recipe, build as build_recipe, parse_recipe_spec  # noqa: E402
from tests.edit_checks.saved_files import LIBRARY_PYTHON_ENV  # noqa: E402
from tests.edit_checks.shrink import DEFAULT_TRIES, shrink  # noqa: E402
from tests.edit_checks import two_ways  # noqa: E402
from tests.edit_checks.squares import (  # noqa: E402
    Square,
    SquareRecord,
    all_squares,
    classify_square,
    document_for,
    edit_for,
    format_map_report,
    format_square_record_line,
    merge_square_records,
    plan as plan_map_squares,
    verdict_for_square,
)
from tests.edit_checks.writer import (  # noqa: E402
    WRITER_APP,
    WRITER_TARGET,
    prepare_writer_document,
    writer_fixture_key,
)
from tests.testing_utils import forget_office_documents, libreoffice_version  # noqa: E402

_T = TypeVar("_T")

TARGETS: dict[str, AppTarget[Any, Any]] = {
    target.name: target
    for target in (WRITER_TARGET, CALC_TARGET, CALC_RANDOM_TARGET, IMPRESS_TARGET, DRAW_TARGET, *OBJECT_TARGETS.values())
}

DEFAULT_APP = "writer"
_DEFAULT_CATALOG: Sequence[Action[Any, Any]] = TARGETS[DEFAULT_APP].actions
_DEFAULT_BY_NAME: dict[str, Action[Any, Any]] = {act.name: act for act in _DEFAULT_CATALOG}
_CHECK_NAMES: frozenset[str] = frozenset(get_args(CheckName))

DEFAULT_SEQUENCE_TIMEOUT_SEC = 120
WRITER_FILE_SUFFIXES: frozenset[str] = frozenset({".docx", ".doc", ".odt", ".rtf"})
CALC_FILE_SUFFIXES: frozenset[str] = frozenset({".xlsx"})
_CALC_FILE_APPS: frozenset[str] = frozenset({"calc", "calc-random"})
_PLAIN_TEXT_FILTERS: frozenset[str] = frozenset({"Text", "Text (encoded)"})
_FIELD_RUN_KINDS: frozenset[str] = frozenset({"TextField", "TextFieldStart", "TextFieldEnd", "TextFieldStartEnd"})
VALID_TAGS: tuple[str, ...] = (
    "tables",
    "nested_tables",
    "lists",
    "pictures",
    "frames",
    "shapes",
    "sections",
    "several_page_styles",
    "header_footer_table",
    "footnotes",
    "comments",
    "fields",
    "contents_list",
    "tracked_changes",
)
_SAVE_FMT_PREFIX_RE = re.compile(r"^\[[^\]]+\]\s+")
_INDEX_RE = re.compile(r"\[\d+\]")
_REFUSAL_CODE_RE = re.compile(r"unexpected refusal \(code='([^']+)'\)")
_EXC_HEAD_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_.]*):")
log = logging.getLogger(__name__)


def _failure_to_dict(failure: Failure) -> dict[str, Any]:
    entry: dict[str, Any] = {"check": failure.check, "action": failure.action, "details": failure.details}
    if failure.chain:
        entry["chain"] = True
    return entry


@dataclass(frozen=True)
class SequenceRecord:
    """Result of running one planned action sequence (or one unusable-file notice in ``--files`` mode).

    An empty ``names`` list with empty ``unusable`` is a worker-only "skipped by ``--tag``" marker
    used for progress tracking that never reaches ``--out``.
    """

    names: list[str]
    failures: list[dict[str, Any]]
    seconds: float
    skipped: list[str]
    seed: int = 0
    not_run: bool = False
    app: str = DEFAULT_APP
    lo_version: tuple[int, ...] = ()
    omitted_known: int = 0
    file: str = ""
    file_size: int = 0
    tags: tuple[str, ...] = ()
    unusable: str = ""
    recipe: str | None = None
    workbook: str = ""
    # A --chains failure that did not happen again on a fresh document.
    flaky: bool = False
    # One entry per failure group that --shrink shortened this chain for (see shrink_in_session).
    shrunk: list[dict[str, Any]] = field(default_factory=list)

    @property
    def all_skipped(self) -> bool:
        """True when no edit of the sequence ran; one that skipped only some edits still tested the rest."""
        return bool(self.skipped) and len(self.skipped) == len(self.names)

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
        if self.file:
            payload["file"] = self.file
            payload["file_size"] = self.file_size
            payload["tags"] = list(self.tags)
        if self.unusable:
            payload["unusable"] = self.unusable
        if self.flaky:
            payload["flaky"] = True
        if self.recipe is not None:
            payload["recipe"] = json.loads(self.recipe)
        if self.workbook:
            payload["workbook"] = self.workbook
        if self.shrunk:
            payload["shrunk"] = self.shrunk
        # A file name that is not UTF-8 reaches Python with surrogates; default ASCII
        # escaping keeps them writable to the UTF-8 results file.
        return json.dumps(payload)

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
            file=str(raw.get("file", "")),
            file_size=int(raw.get("file_size", 0)),
            tags=tuple(str(t) for t in raw.get("tags", ())),
            unusable=str(raw.get("unusable", "")),
            recipe=recipe_str,
            workbook=str(raw.get("workbook", "")),
            flaky=bool(raw.get("flaky", False)),
            shrunk=list(raw.get("shrunk", [])),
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
    shortest_workbook: str = ""


@dataclass(frozen=True)
class FileFailureGroup:
    """File-mode failures grouped by ``(app, check, action, property_kind)`` with smallest-file replay."""

    check: str
    action: str
    property_kind: str
    file_count: int
    count: int
    smallest_file: str
    smallest_size: int
    shortest_names: tuple[str, ...]
    shortest_seed: int
    app: str = DEFAULT_APP


def file_suffixes_for_app(app: str) -> frozenset[str]:
    """File suffixes ``--files`` accepts for *app*."""
    if app in _CALC_FILE_APPS:
        return CALC_FILE_SUFFIXES
    return WRITER_FILE_SUFFIXES


def discover_files(path: Path, *, app: str = DEFAULT_APP) -> list[Path]:
    """Return *path* (when a file) or matching documents under *path* for *app*."""
    suffixes = file_suffixes_for_app(app)
    if not path.exists():
        raise ValueError(f"--files path does not exist: {path}")
    resolved = path.resolve()
    if resolved.is_file():
        return [resolved]
    if not resolved.is_dir():
        raise ValueError(f"--files path is neither a file nor a directory: {path}")
    found = [
        entry
        for entry in resolved.rglob("*")
        if entry.is_file()
        and not entry.name.startswith("~$")
        and not entry.name.startswith(".~lock.")
        and entry.suffix.lower() in suffixes
    ]
    found.sort(key=lambda p: str(p.relative_to(resolved)))
    return found


def validate_tag(tag: str) -> str:
    """Validate a ``--tag`` name against :data:`VALID_TAGS`."""
    if tag not in VALID_TAGS:
        raise ValueError(f"unknown tag {tag!r}. Valid tags: {', '.join(VALID_TAGS)}")
    return tag


def snapshot_tags(snap: Mapping[str, Any]) -> tuple[str, ...]:
    """Read feature tags once from an untouched Writer edit-check snapshot."""
    found: set[str] = set()
    parts = snap["parts"]

    def _scan_blocks(blocks: Sequence[Mapping[str, Any]], *, table_depth: int = 0, in_hf: bool = False) -> None:
        for block in blocks:
            if "cells" in block:
                found.add("tables")
                if table_depth >= 1:
                    found.add("nested_tables")
                if in_hf:
                    found.add("header_footer_table")
                for _cname, _cprops, els in block["cells"]:
                    _scan_blocks(els, table_depth=table_depth + 1, in_hf=in_hf)
            else:
                if block.get("NumberingStyleName") or block.get("ListLabelString"):
                    found.add("lists")
                for run in block.get("runs", ()):
                    if run[0] in _FIELD_RUN_KINDS:
                        found.add("fields")
                        break

    _scan_blocks(snap.get("body", ()))
    for _anchor, _props, els in parts.get("frames", ()):
        _scan_blocks(els)
    for _kind, _label, els in parts.get("notes", ()):
        _scan_blocks(els)
    for region_part in ("header", "footer"):
        reg = parts.get(region_part, {})
        for els in reg.get("regions", {}).values():
            _scan_blocks(els, in_hf=True)
        for objs in reg.get("objects", {}).values():
            for kind, val in objs:
                if kind == "graphic":
                    found.add("pictures")
                elif kind == "frame":
                    found.add("frames")
                    _scan_blocks(val[2], in_hf=True)
                elif kind == "shape":
                    found.add("shapes")

    if parts.get("graphics"):
        found.add("pictures")
    if parts.get("frames"):
        found.add("frames")
    if any(shp.get("type") != "FrameShape" for shp in parts.get("shapes", ())):
        found.add("shapes")
    if parts.get("sections"):
        found.add("sections")
    if len(parts.get("page", {}).get("styles", {})) > 1:
        found.add("several_page_styles")
    if parts.get("notes"):
        found.add("footnotes")
    if parts.get("comments"):
        found.add("comments")
    if parts.get("indexes"):
        found.add("contents_list")
    if parts.get("redlines"):
        found.add("tracked_changes")

    return tuple(tag for tag in VALID_TAGS if tag in found)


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


def _partition_round_robin(items: Sequence[_T], workers: int) -> list[list[_T]]:
    """Split *items* round-robin across ``min(workers, len(items))`` buckets."""
    if workers < 1:
        raise ValueError("--workers must be >= 1")
    if not items:
        return []
    count = min(workers, len(items))
    buckets: list[list[_T]] = [[] for _idx in range(count)]
    for idx, item in enumerate(items):
        buckets[idx % count].append(item)
    return buckets


def partition_sequences(sequences: Sequence[list[str]], workers: int) -> list[list[list[str]]]:
    """Split *sequences* round-robin across ``min(workers, len(sequences))`` buckets."""
    return [[list(seq) for seq in bucket] for bucket in _partition_round_robin(sequences, workers)]


def _is_known_check(
    record: SequenceRecord,
    fail: Mapping[str, Any],
    check: str,
    known: Mapping[tuple[str, CheckName], str],
) -> bool:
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
        elif rec.names and rec.names[0] in two_ways.CASES:
            rec_known = two_ways.KNOWN_FAILURES
        else:
            target = targets.get(rec.app)
            rec_known = target.known_for_version(rec.lo_version) if target is not None else {}
        kept: list[dict[str, Any]] = []
        rec_omitted = 0
        for fail in rec.failures:
            by_check = split_by_format(str(fail["check"]), str(fail["details"]))
            parts = [text for check, text in by_check.items() if not _is_known_check(rec, fail, check, rec_known)]
            if len(parts) < len(by_check):
                rec_omitted += 1
            if parts:
                kept.append(fail if len(parts) == len(by_check) else {**fail, "details": "\n".join(parts)})
        omitted += rec_omitted
        filtered.append(replace(rec, failures=kept, omitted_known=rec.omitted_known + rec_omitted))
    return filtered, omitted


def known_table_for_each(
    app_name: str,
    known: Mapping[tuple[str, CheckName], str],
    observed: Sequence[Failure],
) -> Mapping[tuple[str, CheckName], str]:
    """For calc-random ``--each``, keep only known keys that this draw actually hit."""
    if app_name != "calc-random":
        return known
    observed_keys = {(fail.action, check) for fail in observed for check in split_by_format(fail.check, fail.details)}
    return {key: why for key, why in known.items() if key in observed_keys}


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
    files: str | Path | None = None,
    recipe: str | None = None,
    workbook: str | None = None,
) -> str:
    """Format the CLI command that replays *names* with *seed* (and *files*, *workbook*, or *recipe* JSON when given).

    A ``--two-ways`` record holds its case id in place of action names.
    """
    if names[0] in two_ways.CASES:
        return f"python tests/edit_checks/run.py --two-ways --case {shlex.quote(names[0])}"
    joined = ",".join(names)
    app_flag = f" --app {app}" if app != DEFAULT_APP else ""
    files_flag = f" --files {shlex.quote(str(files))}" if files is not None and str(files) else ""
    cmd = f'python tests/edit_checks/run.py{app_flag}{files_flag} --actions "{joined}"'
    if seed != 0:
        cmd += f" --seed {seed}"
    if recipe:
        cmd += f" --recipe {shlex.quote(recipe)}"
    if workbook:
        cmd += f" --workbook {shlex.quote(workbook)}"
    return cmd


def _recipe_label(recipe_json: str | None) -> str:
    if not recipe_json:
        return ""
    try:
        name = json.loads(recipe_json).get("name")
    except (json.JSONDecodeError, AttributeError):
        return ""
    return f"[{name}] " if name else ""


def _record_label(record: SequenceRecord) -> str:
    prefix = f"{Path(record.file).name} | " if record.file else _recipe_label(record.recipe)
    return f"{prefix}{', '.join(record.names)}"


def format_record_line(record: SequenceRecord) -> str:
    """Format one human-readable status line (plus failure details when failed)."""
    if record.unusable:
        fname = Path(record.file).name if record.file else "(unknown)"
        return f"UNUSABLE  {fname} ({record.file_size} B): {record.unusable}"
    label = _record_label(record)
    if record.not_run:
        return f"NOT_RUN  {label}"
    if record.failures:
        notes: list[str] = []
        if record.omitted_known:
            notes.append(f"{record.omitted_known} known omitted")
        if record.skipped:
            notes.append(f"skipped: {', '.join(record.skipped)}")
        extra = f"; {'; '.join(notes)}" if notes else ""
        status = "FLAKY" if record.flaky else "FAIL"
        lines = [f"{status}  {label} ({record.seconds:.2f}s{extra})"]
        for fail in record.failures:
            details = str(fail["details"])
            detail_head = details.splitlines()[0] if details else ""
            lines.append(f"  [{fail['check']}] {fail['action']}: {detail_head}")
        replay = replay_command(
            record.names,
            record.seed,
            app=record.app,
            files=record.file or None,
            recipe=record.recipe,
            workbook=record.workbook or None,
        )
        lines.append(f"  replay: {replay}")
        return "\n".join(lines)
    if record.omitted_known:
        skip_note = f"; skipped: {', '.join(record.skipped)}" if record.skipped else ""
        return f"KNOWN  {label} ({record.omitted_known} omitted; {record.seconds:.2f}s{skip_note})"
    if record.skipped:
        status = "SKIP" if record.all_skipped else "PASS"
        return f"{status}  {label} (skipped by rule: {', '.join(record.skipped)}; {record.seconds:.2f}s)"
    return f"PASS  {label} ({record.seconds:.2f}s)"


def property_kind(check: str, details: str) -> str:
    """Distil one failure line (or first non-empty line of *details*) into a stable property/reason kind.

    Diff paths are split at the first ``": "``, so a style name containing ``": "`` truncates
    before its property name.
    """
    line = next((ln.strip() for ln in details.splitlines() if ln.strip()), "")
    if not line:
        return check
    if check == "timeout":
        return "timeout"
    if check == "save":
        line = _SAVE_FMT_PREFIX_RE.sub("", line)
    if check == "landed":
        refusal = _REFUSAL_CODE_RE.search(line)
        if refusal is not None:
            return f"refused:{refusal.group(1)}"
        if line.startswith("edit did not land"):
            return "did_not_land"
        if line.startswith("action.make raised"):
            return "make_error"
        if line.startswith("landed predicate raised"):
            return "landed_error"
        if line.startswith("tool returned status"):
            return "bad_status"
    if line.startswith("stale result"):
        return "stale_result"
    if check == "undo":
        if line.startswith("undo list is empty"):
            return "undo_empty"
        if line.startswith("undo list was cleared"):
            return "undo_cleared"
        if line.startswith("expected 1 undo step"):
            return "undo_steps"
        if line.startswith("undo stopped early"):
            return "undo_stopped"
    if check == "refused":
        if line.startswith("unexpected error code"):
            return "error_code"
        if line.startswith("refused call altered undo stack"):
            return "undo_stack"
    if check == "worker":
        exc_match = _EXC_HEAD_RE.match(line)
        return exc_match.group(1) if exc_match is not None else "worker"

    if line.startswith("body position "):
        return "body.position"
    if ": " not in line:
        return line.split()[0]
    path = line.split(": ", 1)[0].strip()
    cleaned = _INDEX_RE.sub("", path)
    segs = [s for s in cleaned.split(".") if s]
    if not segs or " " in segs[0]:
        return check
    root = segs[0]
    if root == "styles" and len(segs) >= 4:
        return f"styles.{segs[1]}.{segs[-1]}"
    if root == "styles" and len(segs) >= 2:
        return f"styles.{segs[1]}"
    if root == "page" and len(segs) >= 4 and segs[1] == "styles":
        return f"page.{segs[-1]}"
    if root in ("header", "footer") and len(segs) >= 3:
        if segs[1] in ("props", "regions") and len(segs) >= 4:
            return f"{root}.{segs[1]}.{segs[-1]}"
        return f"{root}.{segs[1]}"
    if root in ("bookmarks", "comments"):
        return root
    if root == "note_settings" and len(segs) >= 3:
        return f"note_settings.{segs[-1]}"
    if len(segs) == 1:
        return root
    return f"{root}.{segs[-1]}"


def group_failures(records: Sequence[SequenceRecord]) -> list[FailureGroup]:
    """Group failures by ``(app, check, action)`` and keep the shortest reproducing sequence for each group."""
    counts: dict[tuple[str, str, str], int] = {}
    shortest: dict[tuple[str, str, str], tuple[int, tuple[str, ...], int, str, str]] = {}
    for rec in records:
        cand = (len(rec.names), tuple(rec.names), rec.seed, rec.recipe or "", rec.workbook)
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
            shortest_workbook=shortest[(app, check, action)][4],
        )
        for app, check, action in counts
    ]
    groups.sort(key=lambda g: (-g.count, g.app, g.check, g.action))
    return groups


_MULTI_LINE_CHECKS: frozenset[str] = frozenset({"save", "neighbours", "undo"})


def property_kinds(check: str, details: str) -> tuple[str, ...]:
    """Return distinct property kinds for *details* (all lines for diff checks, first line otherwise)."""
    if check not in _MULTI_LINE_CHECKS:
        return (property_kind(check, details),)
    lines = [ln.strip() for ln in details.splitlines() if ln.strip() and not ln.strip().startswith("undoing step ")]
    if not lines:
        return (check,)
    return tuple(dict.fromkeys(property_kind(check, ln) for ln in lines))


def _failure_keys(record: SequenceRecord) -> Iterator[tuple[str, str, str, dict[str, Any]]]:
    """Yield ``(check, edit, property_kind, failure)`` for every property that *record* failed on."""
    for fail in record.failures:
        check = str(fail["check"])
        for prop in property_kinds(check, str(fail["details"])):
            yield check, str(fail["action"]), prop, fail


def group_file_failures(records: Sequence[SequenceRecord]) -> list[FileFailureGroup]:
    """Group file-mode failures by ``(app, check, action, property_kind)`` with smallest-file replay."""
    files_hit: dict[tuple[str, str, str, str], set[str]] = {}
    counts: dict[tuple[str, str, str, str], int] = {}
    smallest: dict[tuple[str, str, str, str], tuple[int, int, str, tuple[str, ...], int]] = {}
    for rec in records:
        cand = (rec.file_size, len(rec.names), rec.file, tuple(rec.names), rec.seed)
        for check, action, prop, _fail in _failure_keys(rec):
            key = (rec.app, check, action, prop)
            files_hit.setdefault(key, set()).add(rec.file)
            counts[key] = counts.get(key, 0) + 1
            prev = smallest.get(key)
            if prev is None or cand < prev:
                smallest[key] = cand
    groups = [
        FileFailureGroup(
            check=check,
            action=action,
            property_kind=prop,
            file_count=len(files_hit[(app, check, action, prop)]),
            count=counts[(app, check, action, prop)],
            smallest_file=smallest[(app, check, action, prop)][2],
            smallest_size=smallest[(app, check, action, prop)][0],
            shortest_names=smallest[(app, check, action, prop)][3],
            shortest_seed=smallest[(app, check, action, prop)][4],
            app=app,
        )
        for app, check, action, prop in counts
    ]
    groups.sort(key=lambda g: (-g.file_count, -g.count, g.app, g.check, g.action, g.property_kind))
    return groups


def tag_failure_counts(records: Sequence[SequenceRecord]) -> list[tuple[str, int, int, int]]:
    """Return ``(tag, failing_files, total_files, failure_count)`` for tags seen on failing files."""
    files_by_tag: dict[str, set[str]] = {}
    failing_files_by_tag: dict[str, set[str]] = {}
    failure_count_by_tag: dict[str, int] = {}
    for rec in records:
        if rec.unusable or rec.not_run or not rec.file:
            continue
        for tag in rec.tags:
            files_by_tag.setdefault(tag, set()).add(rec.file)
            if rec.failures:
                failing_files_by_tag.setdefault(tag, set()).add(rec.file)
                failure_count_by_tag[tag] = failure_count_by_tag.get(tag, 0) + len(rec.failures)
    out = [
        (tag, len(failing_files_by_tag[tag]), len(files_by_tag[tag]), failure_count_by_tag[tag])
        for tag in failing_files_by_tag
    ]
    out.sort(key=lambda row: (-row[1], -row[3], row[0]))
    return out


def format_summary(records: Sequence[SequenceRecord]) -> str:
    """Format ``--summary`` output for either basic-doc runs or ``--files`` runs."""
    flaky = sum(1 for rec in records if rec.flaky and rec.failures)
    flaky_line = f"flaky | {flaky} chain(s) failed once and did not repeat"
    records = [replace(rec, failures=[]) if rec.flaky else rec for rec in records]
    not_run = sum(1 for rec in records if rec.not_run)
    if any(rec.file for rec in records):
        file_groups = group_file_failures(records)
        unusable = sum(1 for rec in records if rec.unusable)
        tested_files = {rec.file for rec in records if rec.file and not rec.unusable and not rec.not_run}
        chain_recs = [rec for rec in records if not rec.unusable]
        if not file_groups:
            skipped = sum(1 for rec in chain_recs if rec.all_skipped and not rec.failures and not rec.not_run)
            extras: list[str] = []
            if unusable:
                extras.append(f"{unusable} unusable file(s)")
            if not_run:
                extras.append(f"{not_run} not run")
            extra = f", {', '.join(extras)}" if extras else ""
            clean = (
                f"No failures ({len(chain_recs)} sequence(s) across {len(tested_files)} file(s), "
                f"{skipped} skipped by rule{extra})."
            )
            return f"{clean}\n{flaky_line}" if flaky else clean
        lines = [
            f"{g.check} | {g.action} | {g.property_kind} | {g.file_count} file(s) | "
            f"smallest: {Path(g.smallest_file).name} ({g.smallest_size} B) | "
            f"{replay_command(g.shortest_names, g.shortest_seed, app=g.app, files=g.smallest_file)}"
            for g in file_groups
        ]
        tag_rows = tag_failure_counts(records)
        if tag_rows:
            lines.append("Failures by tag:")
            for tag, fail_files, total_files, fail_count in tag_rows:
                lines.append(f"  {tag}: {fail_files}/{total_files} file(s) ({fail_count} failure(s))")
        if unusable:
            lines.append(f"unusable | {unusable} file(s) could not be opened")
    else:
        groups = group_failures(records)
        if not groups:
            skipped = sum(1 for rec in records if rec.all_skipped and not rec.failures and not rec.not_run)
            extra = f", {not_run} not run" if not_run else ""
            clean = f"No failures ({len(records)} sequence(s), {skipped} skipped by rule{extra})."
            return f"{clean}\n{flaky_line}" if flaky else clean
        lines = [
            f"{g.check} | {g.action} | {g.count}x | {replay_command(g.shortest_names, g.shortest_seed, app=g.app, recipe=g.shortest_recipe, workbook=g.shortest_workbook or None)}"
            for g in groups
        ]
    if not_run:
        lines.append(f"not_run | {not_run} sequence(s) not run")
    if flaky:
        lines.append(flaky_line)
    return "\n".join(lines)


# --- Shrinking failing chains -----------------------------------------------

_SUMMARY_GROUPS = 20


@dataclass(frozen=True)
class PropertyGroup:
    """The records that hit one ``(app, check, action, property_kind)`` failure."""

    app: str
    check: str
    action: str
    property_kind: str
    # Indexes into the records; the first one is the shortest chain.
    hits: tuple[int, ...]


def group_by_property(records: Sequence[SequenceRecord]) -> list[PropertyGroup]:
    """Group the failures of *records* by property, biggest group first; flaky records are left out."""
    hits: dict[tuple[str, str, str, str], list[int]] = {}
    for idx, rec in enumerate(records):
        if rec.flaky:
            continue
        for key in dict.fromkeys((rec.app, check, action, prop) for check, action, prop, _fail in _failure_keys(rec)):
            hits.setdefault(key, []).append(idx)

    def _size(idx: int) -> tuple[int, int, int, tuple[str, ...], int]:
        rec = records[idx]
        parts = 0 if rec.recipe is None else len(Recipe.from_json(rec.recipe).parts)
        return len(rec.names), parts, rec.file_size, tuple(rec.names), rec.seed

    groups = [PropertyGroup(*key, hits=tuple(sorted(found, key=_size))) for key, found in hits.items()]
    groups.sort(key=lambda g: (-len(g.hits), g.app, g.check, g.action, g.property_kind))
    return groups


def _same_failure_key(check: str, action: str, prop: str, fail: Mapping[str, Any]) -> tuple[str, str, str]:
    """Return what a try has to repeat to count as the same failure: ``(check, edit, property_kind)``.

    Chain-level, ``worker`` and ``timeout`` failures are recorded under the last edit of the chain,
    which changes when edits are dropped, so their edit is left empty.
    """
    last_edit = fail.get("chain") or check in ("worker", "timeout")
    return check, "" if last_edit else action, prop


def shrink_targets(records: Sequence[SequenceRecord]) -> list[dict[str, Any]]:
    """Return, for every failure group, the chain to shrink; ``index`` points back into *records*."""
    targets: list[dict[str, Any]] = []
    for group in group_by_property(records):
        rec = records[group.hits[0]]
        keys = list(_failure_keys(rec))
        wanted = {
            _same_failure_key(check, action, prop, fail)
            for check, action, prop, fail in keys
            if (check, action, prop) == (group.check, group.action, group.property_kind)
        }
        targets.append(
            {
                "index": group.hits[0],
                "check": group.check,
                "action": group.action,
                "property": group.property_kind,
                "names": list(rec.names),
                "recipe": rec.recipe,
                "seed": rec.seed,
                "file": rec.file,
                "wanted": sorted(wanted),
                # Failures the chain already has are reported, so they are not "seen on the way".
                "had": sorted({_same_failure_key(*key) for key in keys}),
            }
        )
    return targets


def shrink_in_session(
    ctx: Any,
    targets: Sequence[Mapping[str, Any]],
    *,
    app: str = DEFAULT_APP,
    timeout: int = DEFAULT_SEQUENCE_TIMEOUT_SEC,
    known: bool = False,
    max_tries: int = DEFAULT_TRIES,
    on_result: Callable[[dict[str, Any]], None] | None = None,
    restart_office: Callable[[], Any] | None = None,
    is_office_dead: Callable[[], bool] | None = None,
    arm_watchdog: Callable[[str, float], Any] | None = None,
    inproc: bool = False,
    plants: str = "",
    workbook: str = "",
) -> list[dict[str, Any]]:
    """Shrink each of *targets* (see :func:`shrink_targets`), trying every candidate under the ``--chains`` rules."""

    def _restart() -> Any:
        nonlocal ctx
        if restart_office is not None:
            ctx = restart_office()
        return ctx

    # Groups often start from the same chain, so a candidate that already ran is answered from here.
    ran: dict[tuple[str, int, tuple[str, ...], str | None], SequenceRecord] = {}

    def _run(file: str, seed: int, names: list[str], recipe_json: str | None) -> SequenceRecord:
        key = (file, seed, tuple(names), recipe_json)
        if key not in ran:
            if file:
                [rec], _ctx = run_files_in_session(
                    ctx,
                    [Path(file)],
                    [names],
                    chain_seeds=[seed],
                    timeout=timeout,
                    restart_office=_restart,
                    is_office_dead=is_office_dead,
                    arm_watchdog=arm_watchdog,
                    inproc=inproc,
                    app=app,
                )
            else:
                [rec] = run_chains_in_session(
                    ctx,
                    [(names, recipe_json, seed)],
                    app=app,
                    timeout=timeout,
                    restart_office=_restart,
                    is_office_dead=is_office_dead,
                    arm_watchdog=arm_watchdog,
                    inproc=inproc,
                    plants=plants,
                    workbook=workbook,
                )
            if known:
                [rec], _omitted = filter_known_failures([rec])
            ran[key] = rec
        return ran[key]

    results: list[dict[str, Any]] = []
    for target in targets:
        # A worker plan carries these keys as JSON lists.
        wanted = {tuple(key) for key in target["wanted"]}
        had = {tuple(key) for key in target["had"]}
        others: dict[tuple[str, str, str], dict[str, Any]] = {}

        def _fails(names: list[str], recipe: Recipe | None) -> bool:
            rec = _run(target["file"], target["seed"], names, None if recipe is None else recipe.to_json())
            same = False
            for check, action, prop, fail in [] if rec.flaky else _failure_keys(rec):
                key = _same_failure_key(check, action, prop, fail)
                if key in wanted:
                    same = True
                elif key not in had:
                    others.setdefault(
                        (check, action, prop),
                        {
                            "check": check,
                            "action": action,
                            "property": prop,
                            "names": names,
                            "recipe": None if recipe is None else recipe.to_dict(),
                        },
                    )
            return same

        recipe = None if target["recipe"] is None else Recipe.from_json(target["recipe"])
        shrunk = shrink(target["names"], recipe, _fails, max_tries)
        result = {
            "index": target["index"],
            "check": target["check"],
            "action": target["action"],
            "property": target["property"],
            "names": shrunk.names,
            "recipe": None if shrunk.recipe is None else shrunk.recipe.to_dict(),
            "tries": shrunk.tries,
            "reproduced": shrunk.reproduced,
            "limited": shrunk.limited,
            "others": list(others.values()),
        }
        results.append(result)
        if on_result is not None:
            on_result(result)
    return results


def _shrunk_replay(record: SequenceRecord, entry: Mapping[str, Any]) -> str:
    recipe = None if entry["recipe"] is None else Recipe.from_dict(entry["recipe"]).to_json()
    return replay_command(
        entry["names"], record.seed, app=record.app, files=record.file or None, recipe=recipe, workbook=record.workbook or None
    )


def _shrunk_note(entry: Mapping[str, Any]) -> str:
    """Say why the replay of *entry* is not a finished shrink, or return an empty string."""
    if not entry["reproduced"]:
        return "did not happen again"
    return f"stopped at {entry['tries']} tries" if entry["limited"] else ""


def format_shrunk_lines(record: SequenceRecord) -> str:
    """Format what ``--shrink`` found for *record*: one replay per failure group shrunk from it."""
    lines = [f"SHRUNK  {_record_label(record)}"]
    for entry in record.shrunk:
        note = _shrunk_note(entry)
        extra = f" ({note})" if note else ""
        lines.append(
            f"  shrunk for [{entry['check']}] {entry['action']}: {entry['property']}, {entry['tries']} tries{extra}"
        )
        lines.append(f"    replay: {_shrunk_replay(record, entry)}")
        for other in entry["others"]:
            lines.append(f"    also seen on the way: [{other['check']}] {other['action']}: {other['property']}")
    return "\n".join(lines)


def format_group_screen(records: Sequence[SequenceRecord]) -> str:
    """Format one line per failure group with its shortest known replay command under it, biggest first."""
    groups = group_by_property(records)
    lines = [f"Failure groups: {len(groups)}"]
    for group in groups[:_SUMMARY_GROUPS]:
        # Any of the group's records may carry the shrink result: without --known, a --summary can
        # order the records differently from the run that shrank them.
        found = next(
            (
                (records[idx], entry)
                for idx in group.hits
                for entry in records[idx].shrunk
                if (entry["check"], entry["action"], entry["property"])
                == (group.check, group.action, group.property_kind)
            ),
            None,
        )
        if found is None:
            rec = records[group.hits[0]]
            note = "not shrunk"
            replay = replay_command(
                rec.names, rec.seed, app=rec.app, files=rec.file or None, recipe=rec.recipe, workbook=rec.workbook or None
            )
        else:
            note = _shrunk_note(found[1])
            replay = _shrunk_replay(*found)
        extra = f" | {note}" if note else ""
        lines.append(f"{group.check} | {group.action} | {group.property_kind} | {len(group.hits)} chain(s){extra}")
        lines.append(f"  {replay}")
    if len(groups) > _SUMMARY_GROUPS:
        lines.append(f"... and {len(groups) - _SUMMARY_GROUPS} smaller group(s)")
    return "\n".join(lines)


# One planned sequence: action names, recipe JSON, and the seed its edits are drawn from.
_Job = tuple[list[str], str | None, int]
_RecT = TypeVar("_RecT")


class _JsonLineRecord(Protocol):
    def to_json_line(self) -> str: ...


def _partition_contiguous(items: Sequence[_T], workers: int) -> list[list[_T]]:
    """Split *items* into ``min(workers, len(items))`` contiguous buckets so same-doc runs stay grouped."""
    if workers < 1:
        raise ValueError("--workers must be >= 1")
    if not items:
        return []
    count = min(workers, len(items))
    base, extra = divmod(len(items), count)
    buckets: list[list[_T]] = []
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
    app: str = DEFAULT_APP,
    interrupted: bool = False,
    workbook: str = "",
) -> list[SequenceRecord]:
    """Assemble one record per planned ``(names, recipe, seed)`` job, marking dead-worker failures and unrun tails."""
    by_key: dict[tuple[tuple[str, ...], str | None, int], list[SequenceRecord]] = {}
    for bucket, done, rc in zip(buckets, worker_records, worker_rcs):
        for rec in done:
            by_key.setdefault((tuple(rec.names), rec.recipe, rec.seed), []).append(rec)
        remaining = list(bucket[len(done) :])
        if not remaining:
            continue
        # ``_run_worker`` exits 1 or 124 when it stops on purpose. A failed recipe build also writes a
        # ``worker`` record but the worker goes on, so any other exit code means a later job killed it.
        last_recorded_stop = rc in (1, 124) and bool(done) and any(
            fail["check"] in ("timeout", "worker") for fail in done[-1].failures
        )
        if not interrupted and not last_recorded_stop:
            crashed_names, crashed_recipe, crashed_seed = remaining[0]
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
                seed=crashed_seed,
                app=app,
                recipe=crashed_recipe,
                workbook=workbook,
            )
            by_key.setdefault((tuple(crashed_names), crashed_recipe, crashed_seed), []).append(crash_rec)
            remaining = remaining[1:]
        for seq_names, seq_recipe, seq_seed in remaining:
            unrun = SequenceRecord(
                names=list(seq_names),
                failures=[],
                seconds=0.0,
                skipped=[],
                seed=seq_seed,
                not_run=True,
                app=app,
                recipe=seq_recipe,
                workbook=workbook,
            )
            by_key.setdefault((tuple(seq_names), seq_recipe, seq_seed), []).append(unrun)

    ordered: list[SequenceRecord] = []
    for seq_names, seq_recipe, seq_seed in jobs:
        matches = by_key.get((tuple(seq_names), seq_recipe, seq_seed))
        if matches:
            ordered.append(matches.pop(0))
    return ordered


def _load_jsonl_records(path: Path, parse_line: Callable[[str], _RecT]) -> list[_RecT]:
    """Read complete JSON lines from *path* via *parse_line*, stopping before an unterminated trailing line."""
    records: list[_RecT] = []
    with path.open("rb") as handle:
        for raw_line in handle:
            if not raw_line.endswith(b"\n"):
                # A worker killed mid-write can leave a partial last line (possibly cut mid-UTF-8).
                print(f"warning: skipping unterminated last line in {path}", file=sys.stderr)
                break
            stripped = raw_line.decode("utf-8").strip()
            if stripped:
                records.append(parse_line(stripped))
    return records


def _write_jsonl_records(path: Path, records: Sequence[_JsonLineRecord]) -> None:
    """Write *records* as JSON lines to *path*."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for rec in records:
            handle.write(rec.to_json_line() + "\n")


def load_jsonl(path: Path) -> list[SequenceRecord]:
    """Read complete JSON lines from *path*, stopping before an unterminated trailing line."""
    return _load_jsonl_records(path, SequenceRecord.from_json_line)


def write_jsonl(path: Path, records: Sequence[SequenceRecord]) -> None:
    """Write *records* as JSON lines to *path*."""
    _write_jsonl_records(path, records)


def load_square_jsonl(path: Path) -> list[SquareRecord]:
    """Read complete combination-map JSON lines from *path*, stopping before an unterminated trailing line."""
    return _load_jsonl_records(path, SquareRecord.from_json_line)


def write_square_jsonl(path: Path, records: Sequence[SquareRecord]) -> None:
    """Write combination-map *records* as JSON lines to *path*."""
    _write_jsonl_records(path, records)


_MAP_STRENGTHS: dict[str, int] = {"pairs": 2, "triples": 3, "all": 4}


def plan_map(
    *,
    map_mode: str | None = None,
    square_spec: str | None = None,
    app: str = DEFAULT_APP,
    seed: int = 0,
    limit: int | None = None,
) -> list[Square]:
    """Plan the ordered list of Writer combination-map squares for ``--map`` or ``--square``."""
    if app != "writer":
        raise ValueError("--map and --square are only supported with --app writer")
    if limit is not None and limit < 1:
        raise ValueError("--limit must be >= 1")
    if square_spec is not None:
        if limit is not None:
            raise ValueError("--limit cannot be combined with --square")
        return [Square.parse(square_spec)]
    if map_mode not in _MAP_STRENGTHS:
        raise ValueError(f"unknown --map value {map_mode!r}; expected one of: {', '.join(_MAP_STRENGTHS)}")
    planned = plan_map_squares(all_squares(), _MAP_STRENGTHS[map_mode], seed)
    if limit is not None:
        planned = planned[:limit]
    return planned


def group_squares_by_document(squares: Sequence[Square]) -> list[Square]:
    """Group *squares* by ``(place, surroundings)`` in first-seen order so shared documents stay contiguous."""
    buckets: dict[tuple[str, str], list[Square]] = {}
    for sq in squares:
        buckets.setdefault((sq.place, sq.surroundings), []).append(sq)
    return [sq for group in buckets.values() for sq in group]


class SquareSession:
    """Runs squares against one Writer document, reusing builds after clean Undo and re-running failures fresh."""

    def __init__(
        self,
        ctx: Any,
        doc: Any,
        *,
        seed: int = 0,
        lo_version: tuple[int, ...] = (),
        app: Any = WRITER_APP,
        check_save: bool = True,
    ) -> None:
        self.ctx = ctx
        self.doc = doc
        self.seed = seed
        self.lo_version = lo_version
        self.app = app
        self.check_save = check_save
        self.current_key: tuple[str, str] | None = None
        self.base_open: Any = None
        self.base_saved: Any = None
        self.reused_doc = False

    def _invalidate(self) -> None:
        self.current_key = None
        self.base_open = None
        self.base_saved = None
        self.reused_doc = False

    def run_one(self, sq: Square) -> SquareRecord:
        t0 = time.monotonic()
        rule = classify_square(sq)
        if rule is not None and rule.verdict == "not_possible":
            return SquareRecord(
                square=sq.id,
                verdict="not_possible",
                failures=[],
                seconds=time.monotonic() - t0,
                seed=self.seed,
                lo_version=self.lo_version,
                reason=rule.reason,
                timestamp=time.time(),
            )

        doc_key = (sq.place, sq.surroundings)
        recipe = document_for(sq)
        if self.current_key != doc_key or self.base_open is None:
            build_recipe(self.doc, recipe)
            self.base_open = self.app.snapshot(self.doc)
            self.base_saved = self.app.save_snapshots(self.ctx, self.doc) if self.check_save else None
            self.current_key = doc_key
            self.reused_doc = False

        raw_failures = check_edits(
            self.ctx,
            self.doc,
            self.app,
            [edit_for(sq)],
            seed=self.seed,
            initial_snapshot=self.base_open,
            initial_saved=self.base_saved,
            check_save=self.check_save,
        )
        fail_dicts = [_failure_to_dict(f) for f in raw_failures]
        verdict, final_fails, bug_id, reason = verdict_for_square(sq, fail_dicts)
        fresh_rerun = ""

        # On an unexpected failure against a reused document, re-run on a fresh build to tell
        # standalone bugs apart from leftover state from an earlier undone edit.
        if verdict == "failed" and self.reused_doc and fail_dicts:
            build_recipe(self.doc, recipe)
            fresh_open = self.app.snapshot(self.doc)
            fresh_saved = self.app.save_snapshots(self.ctx, self.doc) if self.check_save else None
            fresh_raw = check_edits(
                self.ctx,
                self.doc,
                self.app,
                [edit_for(sq)],
                seed=self.seed,
                initial_snapshot=fresh_open,
                initial_saved=fresh_saved,
                check_save=self.check_save,
            )
            if not fresh_raw:
                fresh_rerun = "passed_fresh"
                final_fails = [
                    *final_fails,
                    {
                        "check": "undo",
                        "action": sq.id,
                        "details": "failed on reused document after earlier undone edit; passed on fresh document",
                    },
                ]
            else:
                fresh_rerun = "failed_fresh"
                final_fails = [_failure_to_dict(f) for f in fresh_raw]
            self._invalidate()
        elif fail_dicts:
            self._invalidate()
        else:
            # check_edits already verified Undo (or refusal) left the document equal to base_open.
            self.reused_doc = True

        return SquareRecord(
            square=sq.id,
            verdict=verdict,
            failures=final_fails,
            seconds=time.monotonic() - t0,
            seed=self.seed,
            lo_version=self.lo_version,
            fresh_rerun=fresh_rerun,
            bug_id=bug_id,
            reason=reason,
            timestamp=time.time(),
        )


def reconcile_square_results(
    planned: Sequence[Square],
    buckets: Sequence[Sequence[Square]],
    worker_records: Sequence[Sequence[SquareRecord]],
    worker_rcs: Sequence[int],
    *,
    seed: int = 0,
    interrupted: bool = False,
) -> list[SquareRecord]:
    """Assemble one :class:`SquareRecord` per planned square, marking dead-worker crashes and unrun tails."""
    by_id: dict[str, list[SquareRecord]] = {}
    for bucket, done, rc in zip(buckets, worker_records, worker_rcs):
        for rec in done:
            by_id.setdefault(rec.square, []).append(rec)
        remaining = list(bucket[len(done) :])
        if not remaining:
            continue
        last_recorded_stop = bool(done) and any(
            fail["check"] in ("timeout", "worker") for fail in done[-1].failures
        )
        if not interrupted and not last_recorded_stop:
            crashed = remaining[0]
            crash_rec = SquareRecord(
                square=crashed.id,
                verdict="failed",
                failures=[
                    {
                        "check": "worker",
                        "action": crashed.id,
                        "details": f"worker exited {rc} before completing square",
                    }
                ],
                seconds=0.0,
                seed=seed,
                timestamp=time.time(),
            )
            by_id.setdefault(crashed.id, []).append(crash_rec)
            remaining = remaining[1:]
        for sq in remaining:
            unrun = SquareRecord(
                square=sq.id,
                verdict="not_tried",
                failures=[],
                seconds=0.0,
                seed=seed,
                not_run=True,
            )
            by_id.setdefault(sq.id, []).append(unrun)

    ordered: list[SquareRecord] = []
    for sq in planned:
        matches = by_id.get(sq.id)
        if matches:
            ordered.append(matches.pop(0))
    return ordered


# --- Isolated LibreOffice worker (runs under LO_PYTHON) ---------------------


def _start_worker_soffice(profile_dir: Path) -> Any:
    """Start headless soffice via ``plugin.testing_runner`` helpers and connect over UNO.

    Builds the headless argv directly instead of calling ``_soffice_bootstrap_command`` so
    edit-check workers skip the slow OXT build/install: tools run from this checkout, in the
    worker process (``--urp``) or in soffice's Python (:mod:`tests.edit_checks.inproc_worker`).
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
    # The thread guard is off inside soffice: every listener callback there arrives on a new
    # Python thread (PyThreadAttach, pyuno/source/module/pyuno_runtime.cxx), which it would report.
    child_env, _removed = tr._child_env_without_runner_python(uno_thread_guard=False)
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


class _NoopWatchdog:
    """Fallback watchdog when an outer harness (such as ``testing_runner``) owns the timeout."""

    def disarm(self) -> bool:
        return False


def _open_office_file(
    ctx: Any,
    path: Path,
    *,
    hidden: bool,
    service: str,
    wrong_type: str,
) -> tuple[Any | None, str]:
    """Open *path* without macros or link updates, returning ``(doc, unusable_reason)``."""
    desktop = get_desktop(ctx)
    prompts = AbortPrompts()
    props = (
        create_property_value("Hidden", hidden),
        create_property_value("MacroExecutionMode", 0),
        create_property_value("UpdateDocMode", 0),
        create_property_value("InteractionHandler", prompts),
    )
    open_exc: Exception | None = None
    doc: Any = None
    try:
        doc = desktop.loadComponentFromURL(uno.systemPathToFileUrl(str(path)), "_blank", 0, props)
    except Exception as exc:
        if is_disposal(exc):
            raise
        open_exc = exc

    if doc is None:
        if prompts.aborted and isinstance(prompts.request, PasswordRequest):
            return None, "password-protected"
        if open_exc is not None:
            return None, f"cannot open ({type(open_exc).__name__}: {open_exc})"
        if prompts.aborted and prompts.request is not None:
            return None, f"cannot open (damaged or unsupported: {type(prompts.request).__name__})"
        if prompts.aborted:
            return None, "cannot open (interactive prompt aborted)"
        return None, "cannot open (LibreOffice returned no document)"

    if not doc.supportsService(service):
        filt = next((str(p.Value) for p in doc.getArgs() if p.Name == "FilterName"), "")
        TestingFactory.close_doc(doc)
        detail = f" (filter: {filt})" if filt else ""
        return None, f"{wrong_type}{detail}"

    if doc.isReadonly():
        TestingFactory.close_doc(doc)
        return None, "document opened read-only"
    return doc, ""


def _open_writer_file(ctx: Any, path: Path) -> tuple[Any | None, str]:
    """Open *path* hidden in Writer without interactive prompts, returning ``(doc, unusable_reason)``."""
    doc, reason = _open_office_file(
        ctx, path, hidden=True, service="com.sun.star.text.TextDocument", wrong_type="not a Writer document"
    )
    if doc is None:
        return None, reason

    filt = next((str(p.Value) for p in doc.getArgs() if p.Name == "FilterName"), "")
    if path.suffix.lower() in WRITER_FILE_SUFFIXES and filt in _PLAIN_TEXT_FILTERS:
        TestingFactory.close_doc(doc)
        return None, f"not a valid {path.suffix.lower()} document (opened as {filt})"

    doc.setPropertyValue("RecordChanges", False)
    doc.getUndoManager().clear()
    return doc, ""


def _open_calc_file(ctx: Any, path: Path) -> tuple[Any | None, str]:
    """Open *path* as a visible Calc workbook without macros or link updates."""
    # Visible: Calc undo for sheet insert/move and filter returns at once with no view
    # (sc/source/ui/undo/undotab.cxx:161-165 ScUndoInsertTab::Undo, 596-600 ScUndoMoveTab::DoChange;
    # sc/source/ui/undo/undodat.cxx:965-969 ScUndoQuery::Undo).
    doc, reason = _open_office_file(
        ctx,
        path,
        hidden=False,
        service="com.sun.star.sheet.SpreadsheetDocument",
        wrong_type="not a Calc document",
    )
    if doc is None:
        return None, reason
    # A comment's text reads as empty until its caption exists; the first save creates it.
    calc_snapshot(doc, materialize_comments=True)
    doc.getUndoManager().clear()
    return doc, ""


def _safe_close_doc(doc: Any, close_fn: Callable[[Any], None]) -> None:
    """Close *doc* best-effort; errors log at debug level because the document may belong to an already-stopped LibreOffice."""
    if doc is None:
        return
    try:
        close_fn(doc)
    except Exception:
        log.debug("document close failed during real-file run", exc_info=True)


def _reply(out: dict[str, Any], body: Callable[[], None]) -> dict[str, Any]:
    """Run *body*, which fills *out*, and record what it raised.

    Session results are plain JSON values so that they cross the in-soffice job unchanged.
    """
    out.update(error="", head="", disposed=False)
    try:
        body()
    except Exception as exc:
        out.update(
            error=_format_exception_details(exc, traceback.format_exc()),
            head=f"{type(exc).__name__}: {exc}",
            disposed=_bridge_lost(exc),
        )
    return out


class DocSession:
    """One app document with its first snapshots, running one chain or one map square at a time."""

    def __init__(
        self,
        ctx: Any,
        *,
        app: str,
        seed: int = 0,
        lo_ver: Sequence[int] = (),
        first_snapshots: bool = True,
        plants: str = "",
        workbook: str = "",
    ) -> None:
        self.ctx = ctx
        self.app_name = app
        self.target = TARGETS[app]
        self.seed = seed
        self.lo_ver = tuple(lo_ver)
        self.first_snapshots = first_snapshots
        self.workbook = workbook
        if app == "calc-random":
            set_active_workbook(workbook or DEFAULT_WORKBOOK)
        # Unedited saves keyed by Writer fixture, reused across sequences that share that fixture.
        self.saved_by_fixture: dict[str, Any] = {}
        self.by_name = {act.name: act for act in self.target.actions}
        if plants:
            # Tests add actions that hang or crash LibreOffice; they must exist wherever the chain runs.
            self.by_name.update({act.name: act for act in importlib.import_module(plants).PLANTED_ACTIONS})
        # open() fills these; ready is False until it has finished.
        self.ready = False
        self.doc_cm: Any = None
        self.doc: Any = None
        self.reset_doc: Callable[[], None] | None = None
        self.ran = 0
        self.base_open: Any = None
        self.base_saved: Any = None
        self.squares: SquareSession | None = None

    def open(self) -> None:
        """Open the app document and, when asked to, take its first snapshots.

        Unlike the step methods this raises: with ``--urp`` a document that cannot be opened
        ends the worker.
        """
        cm: Any = self.target.open_doc(self.ctx)
        self.doc, self.reset_doc = cm.__enter__()
        self.doc_cm = cm
        self.ran = 0
        self.base_open = None
        self.base_saved = None
        self.squares = None
        if self.first_snapshots:
            self.base_open = self.target.app.snapshot(self.doc)
            self.base_saved = self.target.app.save_snapshots(self.ctx, self.doc)
        self.ready = True

    def close(self, exc_info: tuple[Any, Any, Any] = (None, None, None)) -> None:
        # Forget the manager first: when this close or the following reopen fails, the
        # teardown must not close the old document a second time.
        cm, self.doc_cm = self.doc_cm, None
        if cm is not None:
            cm.__exit__(*exc_info)

    def _open_fresh_if_needed(self) -> None:
        if self.ready:
            return
        try:
            self.close()
        except Exception:
            log.warning("document close failed before reopening", exc_info=True)
        self.open()

    def _open_writer_sequence_doc(self) -> None:
        """Open a fresh Writer document; the job snapshots after the recipe or fixture is built."""
        self.ready = False
        try:
            self.close()
        except Exception:
            log.warning("document close failed before reopening", exc_info=True)
        take_first = self.first_snapshots
        self.first_snapshots = False
        try:
            self.open()
        finally:
            self.first_snapshots = take_first

    def run(self, names: Sequence[str], recipe_json: str | None, seed: int) -> dict[str, Any]:
        out: dict[str, Any] = {"failures": [], "skipped": [], "building_recipe": False}

        def _chain() -> None:
            actions = [self.by_name[name] for name in names]
            if self.app_name == "writer":
                # A fresh document keeps style_update / style_import from leaking into the next sequence.
                self._open_writer_sequence_doc()
                if recipe_json is not None:
                    out["building_recipe"] = True
                    build_recipe(self.doc, Recipe.from_json(recipe_json))
                    out["building_recipe"] = False
                    self.base_open = self.target.app.snapshot(self.doc)
                    self.base_saved = self.target.app.save_snapshots(self.ctx, self.doc)
                else:
                    fixture = names[0] if len(names) == 1 else None
                    prepare_writer_document(self.doc, fixture)
                    # writer_snapshot reads every style and materializes it; take that snapshot once and reuse it.
                    self.base_open = self.target.app.snapshot(self.doc)
                    key = writer_fixture_key(fixture)
                    if key not in self.saved_by_fixture:
                        self.saved_by_fixture[key] = self.target.app.save_snapshots(self.ctx, self.doc)
                    self.base_saved = self.saved_by_fixture[key]
            else:
                # A rebuilt Writer object document does not save like a new one (styles and
                # positions carry over), so each of its sequences gets a new document.
                if self.target.app.doc_type == "writer" and self.ran:
                    self.ready = False
                self._open_fresh_if_needed()
                if recipe_json is not None:
                    out["building_recipe"] = True
                    build_recipe(self.doc, Recipe.from_json(recipe_json))
                    out["building_recipe"] = False
                    self.base_open = self.target.app.snapshot(self.doc)
                    self.base_saved = self.target.app.save_snapshots(self.ctx, self.doc)
                elif self.ran:
                    assert self.reset_doc is not None  # open() set it
                    self.reset_doc()
                self.ran += 1
            setup_calls = _collect_setup_calls(names, self.target.setup_before)
            if setup_calls:
                apply_setup(self.ctx, self.doc, self.target.app.doc_type, ",".join(names), setup_calls)
            failures = check_edits(
                self.ctx,
                self.doc,
                self.target.app,
                actions,
                seed=seed,
                initial_snapshot=None if setup_calls else self.base_open,
                initial_saved=None if setup_calls else self.base_saved,
                skipped=out["skipped"],
            )
            out["failures"] = [_failure_to_dict(f) for f in failures]

        _reply(out, _chain)
        if out["error"]:
            self.ready = False
        return out

    def run_fresh(self, names: Sequence[str], recipe_json: str | None, seed: int) -> dict[str, Any]:
        """:meth:`run` on a new document that is closed afterwards, for ``--chains``.

        A close that fails does not replace the result of the chain; ``close_disposed``
        says that the bridge went away, which means LibreOffice is going down.
        """
        self.ready = False
        out = self.run(names, recipe_json, seed)
        out["close_disposed"] = False
        try:
            self.close()
        except Exception as exc:
            out["close_disposed"] = _bridge_lost(exc)
            log.warning("document close failed after a chain", exc_info=True)
        self.ready = False
        return out

    def run_square(self, square_id: str) -> dict[str, Any]:
        out: dict[str, Any] = {}

        def _square() -> None:
            self._open_fresh_if_needed()
            if self.squares is None:
                self.squares = SquareSession(self.ctx, self.doc, seed=self.seed, lo_version=self.lo_ver)
            out["record"] = self.squares.run_one(Square.parse(square_id)).to_json_line()

        _reply(out, _square)
        if out["error"]:
            self.ready = False
        return out

    def run_two_ways(self, case_id: str) -> dict[str, Any]:
        """Run one ``--two-ways`` case, which opens its own documents."""
        out: dict[str, Any] = {"failures": []}

        def _case() -> None:
            run_variant = functools.partial(two_ways.run_in_writer, self.ctx)
            failures = two_ways.check_case(two_ways.CASES[case_id], run_variant)
            out["failures"] = [_failure_to_dict(f) for f in failures]

        return _reply(out, _case)


class FileSession:
    """One open copy of a real Writer or Calc file and the first snapshots taken from it."""

    def __init__(
        self,
        ctx: Any,
        *,
        open_file: Callable[[Any, Path], tuple[Any | None, str]] | None = None,
        close_fn: Callable[[Any], None] | None = None,
        app: str = "writer",
    ) -> None:
        self.ctx = ctx
        self.app_name = app
        if open_file is None:
            open_file = _open_calc_file if app in _CALC_FILE_APPS else _open_writer_file
        self.open_file = open_file
        self.close_fn = TestingFactory.close_doc if close_fn is None else close_fn
        self.doc: Any = None
        self.base_open: Any = None
        self.base_saved: Any = None

    def open(self, path: str) -> dict[str, Any]:
        out: dict[str, Any] = {"reason": ""}

        def _open() -> None:
            self.doc, reason = self.open_file(self.ctx, Path(path))
            if self.doc is None:
                reason = reason or "cannot open (LibreOffice returned no document)"
            out["reason"] = reason

        return _reply(out, _open)

    def snapshot(self, tag: str | None) -> dict[str, Any]:
        """Keep the untouched open and saved snapshots; skip the save when *tag* is not on the file."""
        out: dict[str, Any] = {"tags": [], "skip": False}

        def _snapshot() -> None:
            app = TARGETS[self.app_name].app
            self.base_open = app.snapshot(self.doc)
            if self.app_name == "writer":
                out["tags"] = list(snapshot_tags(self.base_open))
            if tag is not None and tag not in out["tags"]:
                out["skip"] = True
            else:
                self.base_saved = app.save_snapshots(self.ctx, self.doc)

        return _reply(out, _snapshot)

    def run(self, names: Sequence[str], seed: int) -> dict[str, Any]:
        # ``not_rolled_back``: the chain's edits may still be in the copy, whatever the failures say.
        out: dict[str, Any] = {"failures": [], "skipped": [], "not_rolled_back": False}

        def _chain() -> None:
            # An earlier chain may have left steps on a reused copy's undo stack.
            self.doc.getUndoManager().clear()
            target = TARGETS[self.app_name]
            by_name = {act.name: act for act in target.actions}
            orig_undo_cleared = target.app.undo_cleared

            def _track_undo_cleared(res: dict[str, Any]) -> bool:
                cleared = orig_undo_cleared(res)
                if cleared:
                    out["not_rolled_back"] = True
                return cleared

            def _track_can_undo(doc: Any) -> bool:
                can_undo = target.app.can_undo(doc)
                if not can_undo:
                    out["not_rolled_back"] = True
                return can_undo

            failures = check_edits(
                self.ctx,
                self.doc,
                replace(target.app, undo_cleared=_track_undo_cleared, can_undo=_track_can_undo),
                [by_name[name] for name in names],
                seed=seed,
                initial_snapshot=self.base_open,
                initial_saved=self.base_saved,
                skipped=out["skipped"],
            )
            out["failures"] = [_failure_to_dict(f) for f in failures]

        return _reply(out, _chain)

    def close(self) -> dict[str, Any]:
        doc, self.doc = self.doc, None
        _safe_close_doc(doc, self.close_fn)
        return _reply({}, lambda: None)


class _RemoteSession:
    """A :class:`DocSession` or :class:`FileSession` living inside soffice, with the same methods."""

    def __init__(self, ctx: Any, kind: str, **init: Any) -> None:
        loader = ctx.getServiceManager().createInstanceWithContext("com.sun.star.loader.Python", ctx)
        url = uno.systemPathToFileUrl(str(REPO_ROOT / "tests" / "edit_checks" / "inproc_worker.py"))
        factory = loader.activate(INPROC_IMPL_NAME, "", url, None)
        self._job = factory.createInstanceWithContext(ctx)
        self._kind = kind
        self._init = init

    def _call(self, method: str, *args: Any) -> dict[str, Any]:
        request = {"kind": self._kind, "init": self._init, "method": method, "args": args}
        raw: list[str] = []
        # A crash or the watchdog kill surfaces here, as the failure of the pending call.
        reply = _reply({}, lambda: raw.append(self._job.execute((NamedValue("request", json.dumps(request)),))))
        return reply if reply["error"] else json.loads(raw[0])

    def open(self, path: str) -> dict[str, Any]:
        return self._call("open", path)

    def snapshot(self, tag: str | None) -> dict[str, Any]:
        return self._call("snapshot", tag)

    def run(self, names: Sequence[str], *args: Any) -> dict[str, Any]:
        """*args* are those of the living session's own ``run``."""
        return self._call("run", names, *args)

    def run_fresh(self, names: Sequence[str], recipe_json: str | None, seed: int) -> dict[str, Any]:
        return self._call("run_fresh", names, recipe_json, seed)

    def run_square(self, square_id: str) -> dict[str, Any]:
        return self._call("run_square", square_id)

    def run_two_ways(self, case_id: str) -> dict[str, Any]:
        return self._call("run_two_ways", case_id)

    def close(self) -> dict[str, Any]:
        return self._call("close")


def _bridge_lost(exc: BaseException) -> bool:
    """True when *exc* says the UNO bridge is gone.

    The test document helpers re-raise a lost bridge as a ``RuntimeError`` with the UNO error as its cause.
    """
    return is_disposal(exc) or (exc.__cause__ is not None and is_disposal(exc.__cause__))


@dataclass(frozen=True)
class _Attempt:
    """What one run of one sequence gave."""

    failures: list[dict[str, Any]]
    skipped: list[str]
    # LibreOffice crashed or timed out and has to be started again.
    fatal: bool = False
    # A --files run without --chains leaves the rest of this file's sequences unrun.
    stop: bool = False


def _confirm_chain(attempt: Callable[[], _Attempt]) -> tuple[list[dict[str, Any]], list[str], bool, bool]:
    """Run a chain, and once more if it fails, returning ``(failures, skipped, flaky, restart)``.

    A crash or timeout is always a failure. Otherwise only the first run's failures that come up
    again count; when none does, the chain is flaky and keeps everything both runs saw. *restart*
    says LibreOffice has to be started again, which the caller does after writing the record.
    """
    first = attempt()
    if first.fatal:
        return first.failures, first.skipped, False, True
    if not first.failures:
        return [], first.skipped, False, False
    second = attempt()
    seen = {(f["check"], f["action"]) for f in first.failures}
    new = [f for f in second.failures if (f["check"], f["action"]) not in seen]
    if second.fatal:
        return first.failures + new, first.skipped, False, True
    again = {(f["check"], f["action"]) for f in second.failures}
    repeated = [f for f in first.failures if (f["check"], f["action"]) in again]
    if repeated:
        return repeated, first.skipped, False, False
    return first.failures + new, first.skipped, True, False


def run_files_in_session(
    ctx: Any,
    files: Sequence[Path],
    sequences: Sequence[list[str]],
    *,
    seed: int = 0,
    chain_seeds: Sequence[int] | None = None,
    timeout: int = DEFAULT_SEQUENCE_TIMEOUT_SEC,
    tag: str | None = None,
    out_handle: Any = None,
    lo_version_getter: Callable[[Any], tuple[int, ...]] = libreoffice_version,
    restart_office: Callable[[], Any] | None = None,
    is_office_dead: Callable[[], bool] | None = None,
    arm_watchdog: Callable[[str, float], Any] | None = None,
    open_file: Callable[[Any, Path], tuple[Any | None, str]] | None = None,
    close_doc: Callable[[Any], None] | None = None,
    new_session: Callable[[Any], Any] | None = None,
    inproc: bool = False,
    app: str = "writer",
) -> tuple[list[SequenceRecord], Any]:
    """Run *sequences* on copies of *files* using *ctx*, reusing each open document across clean Undo cycles.

    *chain_seeds* gives one seed per sequence and turns on the ``--chains`` rules: a failing chain
    runs a second time, and a crash or timeout does not end the file's remaining chains.

    *new_session* builds the session for a LibreOffice context; unit tests pass a fake.
    With *inproc* the documents live inside soffice (*open_file* and *close_doc* are then
    unused), a crash or timeout costs only its own chain, and a document is reused
    whenever Undo gave back the first snapshot, even after other failures.
    """
    seeds = [seed] * len(sequences) if chain_seeds is None else list(chain_seeds)
    watchdog_fn = (lambda _label, _sec: _NoopWatchdog()) if arm_watchdog is None else arm_watchdog
    lo_ver = lo_version_getter(ctx)
    records: list[SequenceRecord] = []

    def _new_session() -> FileSession | _RemoteSession:
        if new_session is not None:
            return new_session(ctx)
        if inproc:
            return _RemoteSession(ctx, "file", app=app)
        return FileSession(ctx, open_file=open_file, close_fn=close_doc, app=app)

    def _emit(rec: SequenceRecord) -> None:
        records.append(rec)
        if out_handle is not None:
            out_handle.write(rec.to_json_line() + "\n")
            out_handle.flush()

    # One session per LibreOffice: inside soffice, creating one patches the plugin's config.
    session = _new_session()
    is_open = False
    have_base = False

    def _recycle_office() -> None:
        nonlocal ctx, lo_ver, session, is_open, have_base
        if restart_office is not None:
            ctx = restart_office()
            lo_ver = lo_version_getter(ctx)
            session = _new_session()
        is_open = False
        have_base = False

    def _office_died(reply: Mapping[str, Any]) -> bool:
        return bool(reply["disposed"]) or (is_office_dead is not None and is_office_dead())

    def _watched(label: str, call: Callable[[], dict[str, Any]]) -> tuple[dict[str, Any], bool]:
        watchdog = watchdog_fn(label, float(timeout))
        reply = call()
        return reply, watchdog.disarm()

    for orig_path in files:
        file_str = str(orig_path)
        t_open = time.monotonic()

        def _emit_file(
            names: list[str],
            *,
            t_start: float,
            file_size: int,
            tags: tuple[str, ...] = (),
            failures: list[dict[str, Any]] | None = None,
            skipped: list[str] | None = None,
            not_run: bool = False,
            unusable: str = "",
            record_seed: int = seed,
            flaky: bool = False,
        ) -> None:
            _emit(
                SequenceRecord(
                    names=names,
                    failures=[] if failures is None else failures,
                    seconds=0.0 if not_run else time.monotonic() - t_start,
                    skipped=[] if skipped is None else skipped,
                    seed=record_seed,
                    flaky=flaky,
                    not_run=not_run,
                    app=app,
                    lo_version=lo_ver,
                    file=file_str,
                    file_size=file_size,
                    tags=tags,
                    unusable=unusable,
                )
            )

        def _stop_file(
            remaining: Sequence[tuple[list[str], int]],
            *,
            recycle: bool,
            file_size: int,
            tags: tuple[str, ...],
        ) -> None:
            for rem_seq, rem_seed in remaining:
                _emit_file(
                    list(rem_seq), t_start=t_open, file_size=file_size, tags=tags, not_run=True, record_seed=rem_seed
                )
            if recycle:
                _recycle_office()

        def _close_doc_watched() -> bool:
            """Close the open copy and return True when LibreOffice has to be started again."""
            nonlocal is_open
            if not is_open:
                return False
            reply, fired = _watched(f"edit-checks:close:{orig_path.name}", session.close)
            is_open = False
            return fired or _office_died(reply)

        work_dir = Path(tempfile.mkdtemp(prefix="writeragent-edit-checks-file-")).resolve()
        is_open = False
        have_base = False
        try:
            file_size = 0
            source_copy = work_dir / f"src{orig_path.suffix}"
            try:
                file_size = orig_path.stat().st_size
                shutil.copyfile(orig_path, source_copy)
            except OSError as exc:
                _emit_file([], t_start=t_open, file_size=file_size, unusable=f"cannot read file ({exc})")
                continue

            copy_idx = 0

            def _next_copy() -> Path:
                nonlocal copy_idx
                # Keep one work copy at a time: a large file that fails many chains would otherwise fill the temp folder.
                (work_dir / f"work-{copy_idx}{orig_path.suffix}").unlink(missing_ok=True)
                copy_idx += 1
                dest = work_dir / f"work-{copy_idx}{orig_path.suffix}"
                shutil.copyfile(source_copy, dest)
                return dest

            def _open_copy(label: str) -> tuple[dict[str, Any], bool]:
                nonlocal is_open
                path = str(_next_copy())
                reply, fired = _watched(label, lambda: session.open(path))
                is_open = not fired and not reply["error"] and not reply["reason"]
                return reply, fired

            # Step 2a: open copy and turn Track Changes off.
            reply, fired = _open_copy(f"edit-checks:open:{orig_path.name}")
            if fired:
                _emit_file([], t_start=t_open, file_size=file_size, unusable=f"timeout ({timeout}s) while opening")
                _recycle_office()
                continue
            if not is_open:
                crashed = _office_died(reply)
                if reply["error"]:
                    prefix = "LibreOffice crashed while opening" if crashed else "cannot open"
                    unusable = f"{prefix} ({reply['head']})"
                else:
                    unusable = reply["reason"]
                _emit_file([], t_start=t_open, file_size=file_size, unusable=unusable)
                if crashed:
                    _recycle_office()
                continue

            # Step 2b: read tags and take untouched open and saved snapshots once.
            reply, fired = _watched(f"edit-checks:snapshot:{orig_path.name}", lambda: session.snapshot(tag))
            file_tags = tuple(reply.get("tags", ()))
            if fired:
                _emit_file(
                    [],
                    t_start=t_open,
                    file_size=file_size,
                    tags=file_tags,
                    unusable=f"timeout ({timeout}s) while taking the first snapshots",
                )
                _recycle_office()
                continue

            if reply["error"]:
                crashed = _office_died(reply)
                if not crashed and _close_doc_watched():
                    _recycle_office()
                first_seq = sequences[0]
                _emit_file(
                    list(first_seq),
                    record_seed=seeds[0],
                    t_start=t_open,
                    file_size=file_size,
                    tags=file_tags,
                    failures=[{"check": "worker", "action": first_seq[-1], "details": reply["error"]}],
                )
                # The first snapshots depend on the file only, so other chains would fail the same way.
                _stop_file(list(zip(sequences[1:], seeds[1:])), recycle=crashed, file_size=file_size, tags=file_tags)
                continue
            if reply["skip"]:
                # A skipped file writes an empty-names record so the coordinator counts it as
                # progress and leaves it out of the assembled results.
                _emit_file([], t_start=t_open, file_size=file_size, tags=file_tags)
                continue
            have_base = True

            # Step 3: run each chosen chain; reuse the open copy while Undo keeps it clean, else reopen a fresh one.
            # --chains always reopens, so no chain sees what an earlier one left behind.
            need_fresh = False

            def _attempt(seq_names: list[str], seq_seed: int) -> _Attempt:
                """Run one chain. ``stop`` marks results after which --urp leaves the file's other sequences unrun."""
                nonlocal need_fresh, is_open, have_base

                def _result(
                    check: str, details: str, skipped: Sequence[str] = (), *, fatal: bool, stop: bool
                ) -> _Attempt:
                    nonlocal is_open
                    if fatal:
                        # Nothing is left to close; asking a lost LibreOffice would look like a second crash.
                        is_open = False
                    failure = {"check": check, "action": seq_names[-1], "details": details}
                    return _Attempt([failure], list(skipped), fatal=fatal, stop=stop)

                if need_fresh or not is_open:
                    if _close_doc_watched():
                        _recycle_office()
                    reply, fired = _open_copy(f"edit-checks:reopen:{orig_path.name}")
                    if not is_open:
                        lost = fired or _office_died(reply)
                        if fired:
                            return _result("timeout", f"Timeout ({timeout}s) reopening fresh copy", fatal=lost, stop=True)
                        why = reply["head"] or reply["reason"]
                        return _result("worker", f"failed to reopen fresh copy ({why})", fatal=lost, stop=True)
                    need_fresh = False

                if not have_base:
                    # A new LibreOffice has no first snapshots of this file yet.
                    reply, fired = _watched(f"edit-checks:snapshot:{orig_path.name}", lambda: session.snapshot(None))
                    if fired or reply["error"]:
                        need_fresh = True
                        lost = fired or _office_died(reply)
                        if fired:
                            detail = f"Timeout ({timeout}s) while taking the first snapshots"
                            return _result("timeout", detail, fatal=lost, stop=False)
                        return _result("worker", reply["error"], fatal=lost, stop=False)
                    have_base = True

                label = f"edit-checks:{orig_path.name}:{','.join(seq_names)}"
                reply, fired = _watched(label, lambda: session.run(seq_names, seq_seed))
                step_skipped = list(reply.get("skipped", ()))
                if fired:
                    after = "next sequence" if inproc or chain_seeds is not None else "next file"
                    detail = f"Timeout ({timeout}s): soffice stopped; continuing with {after}"
                    return _result("timeout", detail, step_skipped, fatal=True, stop=True)
                if reply["error"]:
                    need_fresh = True
                    died = _office_died(reply)
                    return _result("worker", reply["error"], step_skipped, fatal=died, stop=died)

                failures = list(reply["failures"])
                if chain_seeds is not None and is_office_dead is not None and is_office_dead():
                    failures.append({"check": "worker", "action": seq_names[-1], "details": "LibreOffice exited"})
                    is_open = False
                    return _Attempt(failures, step_skipped, fatal=True, stop=True)
                # Reusing the copy assumes Undo restored base_open. The session reports when it did not try
                # (cleared undo stack, or a Word file with a chart); otherwise this holds for Writer because
                # WRITER_APP sets no undo_allowed and no action in the Writer catalog sets expect_undo=False.
                # A --chains run does not reuse it: a replay starts from a fresh copy, and leftovers that
                # the snapshot does not see would otherwise look like a flaky failure.
                if chain_seeds is not None:
                    dirty = True
                elif inproc:
                    dirty = any(f["check"] in ("undo", "refused") for f in failures)
                else:
                    dirty = bool(failures)
                need_fresh = dirty or reply["not_rolled_back"]
                return _Attempt(failures, step_skipped)

            def _attempt_and_close(seq_names: list[str], seq_seed: int) -> _Attempt:
                """Run one --chains attempt and close its document, so a loss while closing counts against this chain."""
                result = _attempt(seq_names, seq_seed)
                if not _close_doc_watched():
                    return result
                detail = "LibreOffice exited or hung while closing"
                failure = {"check": "worker", "action": seq_names[-1], "details": detail}
                return replace(result, failures=[*result.failures, failure], fatal=True)

            for seq_idx, (seq_names, seq_seed) in enumerate(zip(sequences, seeds)):
                t0 = time.monotonic()
                flaky = stop = False
                if chain_seeds is None:
                    result = _attempt(seq_names, seq_seed)
                    found, step_skipped, restart = result.failures, result.skipped, result.fatal
                    # Inside LibreOffice the file goes on; --urp keeps its older rule of stopping it.
                    stop = result.stop and not inproc
                else:
                    found, step_skipped, flaky, restart = _confirm_chain(
                        functools.partial(_attempt_and_close, seq_names, seq_seed)
                    )
                _emit_file(
                    seq_names,
                    t_start=t0,
                    file_size=file_size,
                    tags=file_tags,
                    skipped=step_skipped,
                    failures=found,
                    record_seed=seq_seed,
                    flaky=flaky,
                )
                if stop:
                    rest = list(zip(sequences[seq_idx + 1 :], seeds[seq_idx + 1 :]))
                    _stop_file(rest, recycle=restart, file_size=file_size, tags=file_tags)
                    break
                if restart:
                    _recycle_office()
        finally:
            if _close_doc_watched():
                _recycle_office()
            shutil.rmtree(work_dir, ignore_errors=True)

    return records, ctx


class _WorkerOffice:
    """The worker's own headless LibreOffice, restartable after a crash or a timeout."""

    def __init__(self, tr: Any) -> None:
        self.tr = tr
        self.ctx: Any = None
        self.profile_dir: Path | None = None

    def is_dead(self) -> bool:
        proc = self.tr._office.soffice_proc
        return proc is not None and proc.poll() is not None

    def start(self) -> Any:
        """Stop any running office, start a new one, and return its component context."""
        self.stop()
        self.profile_dir = Path(tempfile.mkdtemp(prefix="writeragent-edit-checks-profile-")).resolve()
        self.ctx = _start_worker_soffice(self.profile_dir)
        forget_office_documents()
        self.tr._rebootstrap_ctx(self.ctx)
        self.tr._open_keeper(self.ctx)
        return self.ctx

    def stop(self) -> None:
        # The keeper document is not closed: ending soffice discards it, and closing it over the
        # pipe runs the plugin's unload listener off the main thread inside soffice.
        self.tr._terminate_bootstrap_soffice()
        if self.profile_dir is not None:
            shutil.rmtree(self.profile_dir, ignore_errors=True)
            self.profile_dir = None


def _run_files_worker(plan: dict[str, Any], out_path: Path) -> int:
    """Run a ``--files`` worker plan, restarting headless LibreOffice whenever a file crashes or times out."""
    # Worker-only weight: keep testing_runner out of the parent CLI.
    import plugin.testing_runner as tr

    office = _WorkerOffice(tr)
    try:
        ctx = office.start()
        disable_review_mode()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with out_path.open("w", encoding="utf-8") as handle:
            run_files_in_session(
                ctx,
                [Path(p) for p in plan["files"]],
                plan["sequences"],
                seed=int(plan["seed"]),
                chain_seeds=plan.get("chain_seeds"),
                timeout=int(plan.get("timeout", DEFAULT_SEQUENCE_TIMEOUT_SEC)),
                tag=plan.get("tag"),
                out_handle=handle,
                restart_office=office.start,
                is_office_dead=office.is_dead,
                arm_watchdog=tr._NativeTestWatchdog,
                inproc=bool(plan.get("inproc")),
                app=str(plan.get("app", "writer")),
            )
    finally:
        office.stop()
    os._exit(0)


def _attempt_chain(
    session: DocSession | _RemoteSession,
    job: _Job,
    *,
    timeout: int,
    watchdog_fn: Callable[[str, float], Any],
    is_office_dead: Callable[[], bool] | None,
) -> _Attempt:
    """Run one chain on a fresh document, preparing it the same way an ``--actions`` replay does."""
    names, recipe_json, seed = job
    watchdog = watchdog_fn(f"edit-checks:{','.join(names)}", float(timeout))
    reply = session.run_fresh(names, recipe_json, seed)
    fired = watchdog.disarm()
    dead = bool(reply.get("close_disposed")) or (is_office_dead is not None and is_office_dead())
    skipped = list(reply.get("skipped", ()))

    if fired:
        detail = f"Timeout ({timeout}s): soffice stopped"
        return _Attempt([{"check": "timeout", "action": names[-1], "details": detail}], skipped, fatal=True)
    if reply["error"]:
        failure = {"check": "worker", "action": names[-1], "details": reply["error"]}
        return _Attempt([failure], skipped, fatal=reply["disposed"] or dead)
    found = list(reply["failures"])
    if dead:
        found.append({"check": "worker", "action": names[-1], "details": "LibreOffice exited"})
    return _Attempt(found, skipped, fatal=dead)


def run_chains_in_session(
    ctx: Any,
    jobs: Sequence[_Job],
    *,
    app: str = DEFAULT_APP,
    timeout: int = DEFAULT_SEQUENCE_TIMEOUT_SEC,
    out_handle: Any = None,
    lo_version_getter: Callable[[Any], tuple[int, ...]] = libreoffice_version,
    restart_office: Callable[[], Any] | None = None,
    is_office_dead: Callable[[], bool] | None = None,
    arm_watchdog: Callable[[str, float], Any] | None = None,
    inproc: bool = False,
    plants: str = "",
    workbook: str = "",
) -> list[SequenceRecord]:
    """Run each chain of *jobs* on its own document, going on to the next chain after a crash or timeout.

    With *inproc* the chains run inside soffice.
    """
    watchdog_fn = (lambda _label, _sec: _NoopWatchdog()) if arm_watchdog is None else arm_watchdog
    lo_ver = lo_version_getter(ctx)
    records: list[SequenceRecord] = []

    def _new_session() -> DocSession | _RemoteSession:
        init: dict[str, Any] = {"app": app, "first_snapshots": False, "plants": plants, "workbook": workbook}
        if inproc:
            return _RemoteSession(ctx, "doc", **init)
        return DocSession(ctx, **init)

    session = _new_session()

    def _attempt(job: _Job) -> _Attempt:
        return _attempt_chain(session, job, timeout=timeout, watchdog_fn=watchdog_fn, is_office_dead=is_office_dead)

    for job in jobs:
        names, recipe_json, seed = job
        t0 = time.monotonic()
        failures, skipped, flaky, restart = _confirm_chain(functools.partial(_attempt, job))
        rec = SequenceRecord(
            names=names,
            failures=failures,
            seconds=time.monotonic() - t0,
            skipped=skipped,
            seed=seed,
            app=app,
            lo_version=lo_ver,
            recipe=recipe_json,
            workbook=workbook,
            flaky=flaky,
        )
        records.append(rec)
        if out_handle is not None:
            out_handle.write(rec.to_json_line() + "\n")
            out_handle.flush()
        if restart and restart_office is not None:
            ctx = restart_office()
            session = _new_session()
    return records


def _run_chains_worker(plan: dict[str, Any], out_path: Path) -> int:
    """Run a ``--chains`` worker plan, restarting headless LibreOffice whenever a chain crashes or times out."""
    # Worker-only weight: keep testing_runner out of the parent CLI.
    import plugin.testing_runner as tr

    office = _WorkerOffice(tr)
    try:
        ctx = office.start()
        disable_review_mode()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with out_path.open("w", encoding="utf-8") as handle:
            run_chains_in_session(
                ctx,
                [(j["names"], j["recipe"], j["seed"]) for j in plan["jobs"]],
                app=plan["app"],
                timeout=int(plan["timeout"]),
                out_handle=handle,
                lo_version_getter=libreoffice_version,
                restart_office=office.start,
                is_office_dead=office.is_dead,
                arm_watchdog=tr._NativeTestWatchdog,
                inproc=bool(plan.get("inproc")),
                plants=str(plan.get("plants", "")),
                workbook=str(plan.get("workbook", "")),
            )
    finally:
        office.stop()
    os._exit(0)


def _run_shrink_worker(plan: dict[str, Any], out_path: Path) -> int:
    """Run a ``--shrink`` worker plan, writing one JSON line per shrunk group as it finishes."""
    # Worker-only weight: keep testing_runner out of the parent CLI.
    import plugin.testing_runner as tr

    office = _WorkerOffice(tr)
    try:
        ctx = office.start()
        disable_review_mode()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with out_path.open("w", encoding="utf-8") as handle:

            def _write(result: dict[str, Any]) -> None:
                handle.write(json.dumps(result) + "\n")
                handle.flush()

            shrink_in_session(
                ctx,
                plan["shrink"],
                app=plan["app"],
                timeout=int(plan["timeout"]),
                known=plan["known"],
                on_result=_write,
                restart_office=office.start,
                is_office_dead=office.is_dead,
                arm_watchdog=tr._NativeTestWatchdog,
                inproc=bool(plan.get("inproc")),
                plants=str(plan.get("plants", "")),
                workbook=str(plan.get("workbook", "")),
            )
    finally:
        office.stop()
    os._exit(0)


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

    os.environ["WRITERAGENT_TESTING"] = "1"
    install_from_environ()

    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    if "shrink" in plan:
        return _run_shrink_worker(plan, out_path)
    if plan.get("files") is not None:
        return _run_files_worker(plan, out_path)
    if plan.get("chains"):
        return _run_chains_worker(plan, out_path)
    app_name = str(plan.get("app", DEFAULT_APP))
    inproc = bool(plan.get("inproc"))
    is_map_plan = "squares" in plan
    is_two_ways = bool(plan.get("two_ways"))
    jobs: list[_Job] = (
        [([str(s)], None, int(plan["seed"])) for s in plan["squares"]]
        if is_map_plan
        else [([str(n) for n in j["names"]], j.get("recipe"), int(j["seed"])) for j in plan["jobs"]]
    )
    timeout_sec = int(plan.get("timeout", DEFAULT_SEQUENCE_TIMEOUT_SEC))

    office = _WorkerOffice(tr)
    session: Any = None
    timed_out = False
    worker_failed = False
    try:
        office.start()
        lo_ver = libreoffice_version(office.ctx)
        disable_review_mode()

        def _new_session() -> DocSession | _RemoteSession:
            init: dict[str, Any] = {
                "app": app_name,
                # Only map squares take their seed from the session; other jobs carry their own.
                "seed": int(plan.get("seed", 0)),
                "lo_ver": lo_ver,
                # Recipe jobs and map squares build their own document and snapshot it then.
                "first_snapshots": not (is_map_plan or is_two_ways) and bool(jobs) and jobs[0][1] is None,
                "plants": str(plan.get("plants", "")),
                "workbook": str(plan.get("workbook", "")),
            }
            if inproc:
                return _RemoteSession(office.ctx, "doc", **init)
            return DocSession(office.ctx, **init)

        loop_finished = False
        session = _new_session()
        doc_exc: tuple[type[BaseException], BaseException, Any] | tuple[None, None, None] = (None, None, None)
        try:
            # Inside soffice the session opens its document in the first chain, under that chain's watchdog.
            # Writer sequences open a fresh document in run(); map squares and other apps reuse one document.
            if isinstance(session, DocSession) and (is_map_plan or app_name != "writer"):
                session.open()
            out_path.parent.mkdir(parents=True, exist_ok=True)
            with out_path.open("w", encoding="utf-8") as handle:
                for names, recipe_json, seed in jobs:
                    label = ",".join(names)
                    t0 = time.monotonic()
                    watchdog = tr._NativeTestWatchdog(f"edit-checks:{label}", float(timeout_sec))
                    if is_map_plan:
                        reply = session.run_square(names[0])
                    elif is_two_ways:
                        reply = session.run_two_ways(names[0])
                    else:
                        reply = session.run(names, recipe_json, seed)
                    fired = watchdog.disarm()

                    if fired:
                        after = "next one runs in a new LibreOffice" if inproc else "worker stopped"
                        details = f"Timeout ({timeout_sec}s): soffice stopped; {after}"
                        failures = [{"check": "timeout", "action": names[-1], "details": details}]
                    elif reply["error"]:
                        failures = [{"check": "worker", "action": names[-1], "details": reply["error"]}]
                    else:
                        failures = reply.get("failures", [])

                    rec: SequenceRecord | SquareRecord
                    if not is_map_plan:
                        rec = SequenceRecord(
                            names=names,
                            failures=failures,
                            seconds=time.monotonic() - t0,
                            skipped=list(reply.get("skipped", ())),
                            seed=seed,
                            app=app_name,
                            lo_version=lo_ver,
                            recipe=recipe_json,
                            workbook=str(plan.get("workbook", "")),
                        )
                    elif fired or reply["error"]:
                        rec = SquareRecord(
                            square=names[0],
                            verdict="failed",
                            failures=failures,
                            seconds=time.monotonic() - t0,
                            seed=seed,
                            lo_version=lo_ver,
                            timestamp=time.time(),
                        )
                    else:
                        rec = SquareRecord.from_json_line(reply["record"])
                    handle.write(rec.to_json_line() + "\n")
                    handle.flush()

                    if inproc:
                        if fired or (reply["error"] and (reply["disposed"] or office.is_dead())):
                            office.start()
                            session = _new_session()
                        continue
                    if fired:
                        timed_out = True
                        break
                    if reply["error"]:
                        # A broken recipe build leaves LibreOffice usable: the next job gets a fresh document.
                        if reply.get("building_recipe") and not reply["disposed"]:
                            continue
                        worker_failed = True
                        break
            loop_finished = True
        except BaseException:
            doc_exc = sys.exc_info()
            raise
        finally:
            # A document inside soffice goes away with the office.
            if isinstance(session, DocSession):
                try:
                    session.close(doc_exc)
                except Exception:
                    # Once the sequence loop has written its records (or timed out after soffice was killed),
                    # a Draw/Impress close-time abort must not discard completed results or hide exit code 124.
                    if loop_finished or timed_out or worker_failed:
                        log.warning("document close failed after worker loop finished", exc_info=True)
                    else:
                        raise
    finally:
        office.stop()
    if timed_out:
        return 124
    if worker_failed:
        return 1
    # Match plugin/testing_runner.py: skip pyuno destructor GC SIGABRT after clean completion.
    os._exit(0)


# --- Parent coordinator -----------------------------------------------------


def _execute_worker_plans(
    plans: Sequence[tuple[dict[str, Any], str]],
    *,
    lo_python: str | None,
    assemble: Callable[[list[list[_RecT]], list[int], bool], list[_RecT]],
    out_file: Path | None,
    load_fn: Callable[[Path], list[_RecT]],
    write_fn: Callable[[Path, Sequence[_RecT]], None],
    label: str = "edit-checks",
) -> tuple[list[_RecT], int]:
    """Spawn one isolated worker per ``(plan_dict, target_label)`` pair and assemble their JSONL outputs."""
    resolved_py = lo_python or (str(p) if (p := lo_paths.find_lo_python()) is not None else "")
    if not resolved_py:
        raise RuntimeError("LO_PYTHON not found; cannot launch LibreOffice worker")

    uno_parallel.reap_stale_worker_dirs()
    base_env = lo_paths.build_child_env(resolved_py)
    if not (REPO_ROOT / "scripts").is_dir():
        # build_child_env drops PYTHONPATH; forward the release check's staged helpers.
        helper_root = str(Path(lo_paths.__file__).resolve().parents[1])
        base_env["PYTHONPATH"] = os.pathsep.join(
            filter(None, (base_env.get("PYTHONPATH"), helper_root))
        )
    # LibreOffice's own Python often lacks these two, so the "does it open" check of a saved
    # file is handed to this interpreter (tests/edit_checks/saved_files.py).
    missing = [name for name in ("docx", "openpyxl") if importlib.util.find_spec(name) is None]
    if missing:
        print(
            f"note: {sys.executable} cannot import {', '.join(missing)}; saved files are opened with "
            "that library only if LibreOffice's Python has it",
            file=sys.stderr,
        )
    if len(missing) < 2:
        base_env[LIBRARY_PYTHON_ENV] = sys.executable
    # Workers are numbered from 1, so index 0 is free for the coordinator's results directory.
    results_dir = uno_parallel.make_worker_tempdir(0)
    specs: list[uno_parallel.WorkerSpec] = []
    out_paths: list[Path] = []
    interrupted = False
    try:
        for idx, (plan_dict, target_label) in enumerate(plans, start=1):
            worker_tmp = uno_parallel.make_worker_tempdir(idx)
            plan_path = worker_tmp / "plan.json"
            plan_path.write_text(json.dumps(plan_dict), encoding="utf-8")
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
                    target_label=target_label,
                )
            )

        try:
            worker_results, log_dir = uno_parallel.run_workers(specs, label=label)
        except BaseException:
            interrupted = True
            raise

        # Keep the first non-zero code rather than max(): a signal-killed worker returns a negative code that max() would hide behind 0.
        worker_rc = next((res.returncode for res in worker_results if res.returncode != 0), 0)
        if worker_rc == 0 and log_dir is not None:
            shutil.rmtree(log_dir, ignore_errors=True)
        elif worker_rc != 0:
            uno_parallel.report_worker_results(worker_results, label=label, log_dir=log_dir)

        rc_by_index = {res.index: res.returncode for res in worker_results}
        worker_rcs = [rc_by_index.get(idx, 1) for idx in range(1, len(plans) + 1)]
        worker_recs = [load_fn(path) if path.is_file() else [] for path in out_paths]
        ordered = assemble(worker_recs, worker_rcs, False)
        if out_file is not None:
            write_fn(out_file, ordered)
        return ordered, worker_rc
    finally:
        if interrupted and out_file is not None:
            partial_recs = [load_fn(path) if path.is_file() else [] for path in out_paths]
            write_fn(out_file, assemble(partial_recs, [130] * len(plans), True))
        shutil.rmtree(results_dir, ignore_errors=True)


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
    urp: bool = False,
    plants: str = "",
    workbook: str = "",
) -> tuple[list[SequenceRecord], int]:
    """Run *sequences* across *workers* isolated LibreOffice processes and return ``(records, worker_rc)``."""
    if not sequences or (recipes is not None and not recipes):
        if out_file is not None:
            write_jsonl(out_file, [])
        return [], 0
    if recipes is None:
        jobs: list[_Job] = [(list(seq), None, seed) for seq in sequences]
        job_buckets: list[list[_Job]] = [
            [(seq, None, seed) for seq in bucket] for bucket in partition_sequences(sequences, workers)
        ]
    else:
        jobs = [(list(seq), r.to_json(), seed) for r in recipes for seq in sequences]
        job_buckets = _partition_contiguous(jobs, workers)
    return _run_jobs(
        jobs,
        job_buckets,
        {"app": app, "timeout": timeout, "inproc": not urp, "plants": plants, "workbook": workbook},
        app=app,
        out_file=out_file,
        lo_python=lo_python,
    )


def run_chains(
    chains: Sequence[Chain],
    *,
    app: str = DEFAULT_APP,
    workers: int = 1,
    timeout: int = DEFAULT_SEQUENCE_TIMEOUT_SEC,
    out_file: Path | None = None,
    lo_python: str | None = None,
    urp: bool = False,
    plants: str = "",
    workbook: str = "",
) -> tuple[list[SequenceRecord], int]:
    """Run planned *chains* across *workers* isolated LibreOffice processes; only Writer builds their recipes."""
    jobs: list[_Job] = [
        (list(c.names), c.recipe.to_json() if app == "writer" else None, c.seed) for c in chains
    ]
    return _run_jobs(
        jobs,
        _partition_contiguous(jobs, workers),
        {"app": app, "chains": True, "timeout": timeout, "inproc": not urp, "plants": plants, "workbook": workbook},
        app=app,
        out_file=out_file,
        lo_python=lo_python,
    )


def run_two_ways(
    case_ids: Sequence[str],
    *,
    workers: int = 1,
    timeout: int = DEFAULT_SEQUENCE_TIMEOUT_SEC,
    out_file: Path | None = None,
    lo_python: str | None = None,
    urp: bool = False,
) -> tuple[list[SequenceRecord], int]:
    """Run :mod:`tests.edit_checks.two_ways` cases across *workers* isolated LibreOffice processes."""
    jobs: list[_Job] = [([case_id], None, 0) for case_id in case_ids]
    return _run_jobs(
        jobs,
        _partition_contiguous(jobs, workers),
        {"app": "writer", "two_ways": True, "timeout": timeout, "inproc": not urp},
        app="writer",
        out_file=out_file,
        lo_python=lo_python,
    )


def _run_jobs(
    jobs: Sequence[_Job],
    job_buckets: Sequence[Sequence[_Job]],
    plan: Mapping[str, Any],
    *,
    app: str,
    out_file: Path | None,
    lo_python: str | None,
) -> tuple[list[SequenceRecord], int]:
    """Send each bucket of *jobs* to its own worker with the shared *plan* settings."""
    plans = [
        (
            {**plan, "jobs": [{"names": seq, "recipe": r_json, "seed": seq_seed} for seq, r_json, seq_seed in bucket]},
            f"{len(bucket)} sequence(s)",
        )
        for bucket in job_buckets
    ]
    return _execute_worker_plans(
        plans,
        lo_python=lo_python,
        out_file=out_file,
        load_fn=load_jsonl,
        write_fn=write_jsonl,
        assemble=lambda recs, rcs, interrupted: reconcile_worker_results(
            jobs, job_buckets, recs, rcs, app=app, interrupted=interrupted, workbook=str(plan.get("workbook", ""))
        ),
    )


def _file_size_or_zero(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _order_file_records(
    files: Sequence[Path],
    sequences: Sequence[list[str]],
    seeds: Sequence[int],
    records: Sequence[SequenceRecord],
) -> list[SequenceRecord]:
    file_rank = {str(p): idx for idx, p in enumerate(files)}
    seq_rank = {(tuple(seq), seq_seed): idx for idx, (seq, seq_seed) in enumerate(zip(sequences, seeds))}
    return sorted(
        records,
        key=lambda rec: (
            file_rank.get(rec.file, len(file_rank)),
            0 if rec.unusable else 1,
            seq_rank.get((tuple(rec.names), rec.seed), len(seq_rank)),
        ),
    )


def reconcile_file_worker_results(
    files: Sequence[Path],
    sequences: Sequence[list[str]],
    worker_jobs: Sequence[tuple[Sequence[Path], Sequence[list[str]]]],
    worker_records: Sequence[Sequence[SequenceRecord]],
    worker_rcs: Sequence[int],
    *,
    seed: int = 0,
    chain_seeds: Sequence[int] | None = None,
    bucket_seeds: Sequence[Sequence[int]] | None = None,
    interrupted: bool = False,
    app: str = "writer",
) -> list[SequenceRecord]:
    """Assemble file-mode records per worker bucket, marking dead-worker failures and ``not_run`` tails.

    With ``--tag``, a skipped file has a record with empty ``names``, which counts as progress and is
    left out of the results; an unusable file stays a single line (deduped across workers when one
    file is split across ``--workers N``), and if only some workers hit an unusable open while others
    ran chains on the same file, those workers' chains are marked ``not_run``.
    """
    seeds = [seed] * len(sequences) if chain_seeds is None else list(chain_seeds)
    if bucket_seeds is None:
        bucket_seeds = [[seed] * len(bucket_seqs) for _files, bucket_seqs in worker_jobs]
    assembled: list[SequenceRecord] = []
    unusable_workers: dict[str, list[tuple[SequenceRecord, list[tuple[list[str], int]]]]] = {}
    for (bucket_files, bucket_seqs), seqs_seeds, done, rc in zip(
        worker_jobs, bucket_seeds, worker_records, worker_rcs
    ):
        planned = list(zip(bucket_seqs, seqs_seeds))
        for rec in done:
            if rec.unusable:
                unusable_workers.setdefault(rec.file, []).append((rec, planned))
            elif rec.names:
                assembled.append(rec)
        if rc == 0 and not interrupted:
            continue
        done_by_file: dict[str, list[SequenceRecord]] = {}
        for rec in done:
            done_by_file.setdefault(rec.file, []).append(rec)
        last_idx = max(
            (idx for idx, path in enumerate(bucket_files) if str(path) in done_by_file),
            default=-1,
        )
        missing: list[tuple[Path, list[str], int, int, tuple[str, ...]]] = []
        if last_idx >= 0:
            last_path = bucket_files[last_idx]
            last_recs = done_by_file[str(last_path)]
            if last_recs[0].names:
                seen = Counter((tuple(rec.names), rec.seed) for rec in last_recs)
                last_size, last_tags = last_recs[0].file_size, last_recs[0].tags
                for seq, seq_seed in planned:
                    key = (tuple(seq), seq_seed)
                    if seen[key] > 0:
                        seen[key] -= 1
                    else:
                        missing.append((last_path, list(seq), seq_seed, last_size, last_tags))
        for later_path in bucket_files[last_idx + 1 :]:
            later_size = _file_size_or_zero(later_path)
            for seq, seq_seed in planned:
                missing.append((later_path, list(seq), seq_seed, later_size, ()))

        if not missing:
            continue
        if not interrupted:
            c_path, c_seq, c_seed, c_size, c_tags = missing[0]
            assembled.append(
                SequenceRecord(
                    names=c_seq,
                    failures=[
                        {
                            "check": "worker",
                            "action": c_seq[-1],
                            "details": f"worker exited {rc} before completing sequence",
                        }
                    ],
                    seconds=0.0,
                    skipped=[],
                    seed=c_seed,
                    app=app,
                    file=str(c_path),
                    file_size=c_size,
                    tags=c_tags,
                )
            )
            missing = missing[1:]
        for m_path, m_seq, m_seed, m_size, m_tags in missing:
            assembled.append(
                SequenceRecord(
                    names=m_seq,
                    failures=[],
                    seconds=0.0,
                    skipped=[],
                    seed=m_seed,
                    not_run=True,
                    app=app,
                    file=str(m_path),
                    file_size=m_size,
                    tags=m_tags,
                )
            )

    ran_files = {rec.file for rec in assembled}
    for file_str, entries in unusable_workers.items():
        assembled.append(entries[0][0])
        if file_str in ran_files:
            for u_rec, u_seqs in entries:
                for seq, seq_seed in u_seqs:
                    assembled.append(
                        SequenceRecord(
                            names=list(seq),
                            failures=[],
                            seconds=0.0,
                            skipped=[],
                            seed=seq_seed,
                            not_run=True,
                            app=app,
                            file=file_str,
                            file_size=u_rec.file_size,
                            tags=(),
                        )
                    )
    return _order_file_records(files, sequences, seeds, assembled)


def run_file_sequences(
    files: Sequence[Path],
    sequences: Sequence[list[str]],
    *,
    seed: int = 0,
    chain_seeds: Sequence[int] | None = None,
    workers: int = 1,
    timeout: int = DEFAULT_SEQUENCE_TIMEOUT_SEC,
    tag: str | None = None,
    out_file: Path | None = None,
    lo_python: str | None = None,
    urp: bool = False,
    app: str = "writer",
) -> tuple[list[SequenceRecord], int]:
    """Run *sequences* on *files* across *workers* isolated LibreOffice processes."""
    if not files or not sequences:
        if out_file is not None:
            write_jsonl(out_file, [])
        return [], 0
    seeds = [seed] * len(sequences) if chain_seeds is None else list(chain_seeds)
    # Partition files when multiple files exist (taking baseline snapshots once per file);
    # for a single file with --workers > 1, partition sequences across workers instead.
    # Each bucket is (files, sequences, one seed per sequence).
    if len(files) == 1 and workers > 1 and len(sequences) > 1:
        buckets: list[tuple[list[Path], list[list[str]], list[int]]] = [
            ([files[0]], [list(seq) for seq, _seed in bucket], [seq_seed for _seq, seq_seed in bucket])
            for bucket in _partition_round_robin(list(zip(sequences, seeds)), workers)
        ]
    else:
        buckets = [
            (file_bucket, [list(seq) for seq in sequences], seeds)
            for file_bucket in _partition_round_robin(files, workers)
        ]
    worker_jobs = [(bucket_files, bucket_seqs) for bucket_files, bucket_seqs, _seeds in buckets]
    bucket_seeds = [seqs_seeds for _files, _seqs, seqs_seeds in buckets]
    plans = [
        (
            {
                "app": app,
                "files": [str(p) for p in bucket_files],
                "sequences": bucket_seqs,
                "seed": seed,
                "chain_seeds": None if chain_seeds is None else seqs_seeds,
                "timeout": timeout,
                "tag": tag,
                "inproc": not urp,
            },
            f"{len(bucket_files)} file(s) x {len(bucket_seqs)} sequence(s)",
        )
        for bucket_files, bucket_seqs, seqs_seeds in buckets
    ]
    return _execute_worker_plans(
        plans,
        lo_python=lo_python,
        out_file=out_file,
        load_fn=load_jsonl,
        write_fn=write_jsonl,
        assemble=lambda recs, rcs, interrupted: reconcile_file_worker_results(
            files,
            sequences,
            worker_jobs,
            recs,
            rcs,
            seed=seed,
            chain_seeds=chain_seeds,
            bucket_seeds=bucket_seeds,
            interrupted=interrupted,
            app=app,
        ),
    )


def run_map_squares(
    squares: Sequence[Square],
    *,
    seed: int = 0,
    workers: int = 1,
    timeout: int = DEFAULT_SEQUENCE_TIMEOUT_SEC,
    out_file: Path | None = None,
    lo_python: str | None = None,
    urp: bool = False,
) -> tuple[list[SquareRecord], int]:
    """Run combination-map *squares* across *workers* isolated LibreOffice processes."""
    if not squares:
        if out_file is not None:
            write_square_jsonl(out_file, [])
        return [], 0
    grouped = group_squares_by_document(squares)
    buckets = _partition_contiguous(grouped, workers)
    plans = [
        (
            {
                "app": "writer",
                "squares": [sq.id for sq in bucket],
                "seed": seed,
                "timeout": timeout,
                "inproc": not urp,
            },
            f"{len(bucket)} square(s)",
        )
        for bucket in buckets
    ]
    return _execute_worker_plans(
        plans,
        lo_python=lo_python,
        out_file=out_file,
        label="edit-checks-map",
        load_fn=load_square_jsonl,
        write_fn=write_square_jsonl,
        assemble=lambda recs, rcs, interrupted: reconcile_square_results(
            squares, buckets, recs, rcs, seed=seed, interrupted=interrupted
        ),
    )


def run_shrink(
    targets: Sequence[Mapping[str, Any]],
    records: Sequence[SequenceRecord],
    *,
    app: str = DEFAULT_APP,
    known: bool = False,
    workers: int = 1,
    timeout: int = DEFAULT_SEQUENCE_TIMEOUT_SEC,
    out_file: Path | None = None,
    lo_python: str | None = None,
    urp: bool = False,
    plants: str = "",
    workbook: str = "",
) -> list[dict[str, Any]]:
    """Shrink *targets* across *workers* isolated LibreOffice processes; a dead worker's groups stay unshrunk.

    *out_file* gets *records* with the results attached, also when the run is interrupted.
    """
    if not targets:
        return []
    # Targets from one record go to one worker, which then runs each candidate only once.
    by_record: dict[int, list[Mapping[str, Any]]] = {}
    for target in targets:
        by_record.setdefault(target["index"], []).append(target)
    plans = []
    for same_records in _partition_round_robin(list(by_record.values()), workers):
        bucket = [target for same in same_records for target in same]
        plan = {
            "app": app,
            "shrink": bucket,
            "timeout": timeout,
            "known": known,
            "inproc": not urp,
            "plants": plants,
            "workbook": workbook,
        }
        plans.append((plan, f"{len(bucket)} group(s)"))
    results, _worker_rc = _execute_worker_plans(
        plans,
        lo_python=lo_python,
        out_file=out_file,
        label="edit-checks-shrink",
        load_fn=lambda path: _load_jsonl_records(path, json.loads),
        write_fn=lambda path, rows: write_jsonl(path, attach_shrunk(records, rows)),
        assemble=lambda rows, _rcs, _interrupted: [row for done in rows for row in done],
    )
    return results


def attach_shrunk(records: Sequence[SequenceRecord], results: Sequence[Mapping[str, Any]]) -> list[SequenceRecord]:
    """Return *records* with each shrink result stored on the record it was shrunk from."""
    out = list(records)
    for result in results:
        idx = result["index"]
        entry = {key: value for key, value in result.items() if key != "index"}
        out[idx] = replace(out[idx], shrunk=[*out[idx].shrunk, entry])
    return out


def build_parser() -> argparse.ArgumentParser:
    """Create the CLI argument parser for :mod:`tests.edit_checks.run`."""
    parser = argparse.ArgumentParser(
        description="Run edit-check sequences, combination-map squares, or summarize JSONL results.",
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
    mode.add_argument(
        "--chains",
        type=int,
        help="Run N random chains, each from a random half of the actions (Writer: on random recipes).",
    )
    mode.add_argument("--summary", type=Path, help="Summarize failures from a JSONL file produced by --out.")
    mode.add_argument(
        "--map",
        dest="map_mode",
        choices=tuple(_MAP_STRENGTHS),
        help="Run the Writer combination map (pairs, triples, or all).",
    )
    mode.add_argument(
        "--two-ways",
        action="store_true",
        help="Run the Writer rules that make the same change in two ways and compare the results.",
    )
    mode.add_argument(
        "--square",
        help="Run one Writer combination-map square (place/content/action/surroundings).",
    )
    mode.add_argument(
        "--map-report",
        dest="map_report",
        nargs="+",
        type=Path,
        help="Combine one or more combination-map --out JSONL files and print the map report.",
    )

    parser.add_argument("--case", choices=tuple(two_ways.CASES), metavar="ID", help="With --two-ways: run only this case.")
    parser.add_argument(
        "--files",
        type=Path,
        help="File or folder searched recursively: Writer .docx/.doc/.odt/.rtf, or Calc .xlsx.",
    )
    parser.add_argument(
        "--workbook",
        choices=WORKBOOK_NAMES,
        default=None,
        help=f"With --app calc-random: everyday workbook to open ({', '.join(WORKBOOK_NAMES)}; default: {DEFAULT_WORKBOOK}).",
    )
    parser.add_argument(
        "--tag",
        help=f"With --files: run only files having this snapshot tag ({', '.join(VALID_TAGS)}).",
    )
    parser.add_argument("--length", help="With --chains: edits per chain as MIN-MAX (default: 2-8).")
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
        "--shrink",
        action="store_true",
        help="With --chains, --list, or --actions: then make one chain of every failure group as short as it can be.",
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
    parser.add_argument("--seed", type=int, default=0, help="RNG seed for edits, --shuffle, and --chains planning (default: 0).")
    parser.add_argument("--workers", type=int, default=1, help="Number of parallel LibreOffice workers (default: 1).")
    parser.add_argument(
        "--timeout",
        type=int,
        default=DEFAULT_SEQUENCE_TIMEOUT_SEC,
        help=f"Per-sequence (and file-open) timeout in seconds (default: {DEFAULT_SEQUENCE_TIMEOUT_SEC}).",
    )
    parser.add_argument("--out", type=Path, help="Write one JSON line per sequence to FILE.")
    parser.add_argument(
        "--urp",
        action="store_true",
        help="Run the checks in the worker process over the UNO pipe instead of inside LibreOffice (much slower).",
    )

    # Internal flags used by spawned LO_PYTHON worker subprocesses.
    parser.add_argument("--worker-plan", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--worker-out", type=Path, help=argparse.SUPPRESS)
    return parser


def parse_length(raw: str) -> tuple[int, int]:
    """Parse the ``--length MIN-MAX`` value."""
    match = re.fullmatch(r"(\d+)-(\d+)", raw)
    if match is None or not 1 <= int(match[1]) <= int(match[2]):
        raise ValueError(f"--length must be MIN-MAX with 1 <= MIN <= MAX, got {raw!r}")
    return int(match[1]), int(match[2])


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint."""
    # Importing the plugin sets stdout to errors="replace" (ensure_utf8_stdio), which
    # would print a non-UTF-8 file name with "?" and break the replay command;
    # surrogateescape prints the original bytes.
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(errors="surrogateescape")
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.worker_plan is not None:
        if args.worker_out is None:
            parser.error("--worker-plan requires --worker-out")
        return _run_worker(args.worker_plan, args.worker_out)

    if args.length is not None and args.chains is None:
        parser.error("--length requires --chains")
    if args.shrink and args.chains is None and args.list_file is None and args.actions is None:
        parser.error("--shrink requires --chains, --list, or --actions")

    if args.case is not None and not args.two_ways:
        parser.error("--case requires --two-ways")

    if args.summary is not None:
        if args.app is not None:
            parser.error("--app cannot be combined with --summary")
        if args.area is not None:
            parser.error("--area cannot be combined with --summary")
        if args.files is not None or args.tag is not None:
            parser.error("--files and --tag cannot be combined with --summary")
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
        if any(rec.shrunk for rec in records):
            print(format_group_screen(records))
        return 0

    if args.map_report is not None:
        if args.app is not None:
            parser.error("--app cannot be combined with --map-report")
        if args.area is not None:
            parser.error("--area cannot be combined with --map-report")
        if args.files is not None or args.tag is not None:
            parser.error("--files and --tag cannot be combined with --map-report")
        if args.recipe is not None or args.recipes is not None:
            parser.error("--recipe and --recipes cannot be combined with --map-report")
        if args.shuffle or args.limit is not None or args.out is not None:
            parser.error("--shuffle, --limit, and --out cannot be combined with --map-report")
        batches = [load_square_jsonl(path) for path in args.map_report]
        merged = merge_square_records(batches)
        print(format_map_report(merged))
        return 0

    app_name = args.app or DEFAULT_APP
    if args.two_ways:
        unused = (args.files, args.tag, args.recipe, args.recipes, args.area, args.limit)
        if app_name != "writer" or args.shuffle or args.seed != 0 or any(value is not None for value in unused):
            parser.error("--two-ways takes only --case, --known, --workers, --timeout, --out, and --urp")
        if args.workers < 1 or args.timeout < 1:
            parser.error("--workers and --timeout must be >= 1")
        case_ids = list(two_ways.CASES) if args.case is None else [args.case]
        records, worker_rc = run_two_ways(
            case_ids, workers=args.workers, timeout=args.timeout, out_file=args.out, urp=args.urp
        )
        # Before --known filters, when a record without failures still means that its case passed.
        for rec in records:
            if (rec.names[0], "neighbours") in two_ways.KNOWN_FAILURES and not (rec.failures or rec.not_run):
                print(f"Known failure now passes, remove it from KNOWN_FAILURES: {rec.names[0]}")
        omitted = 0
        if args.known:
            records, omitted = filter_known_failures(records)
        for rec in records:
            print(format_record_line(rec))
        failed = sum(1 for r in records if r.failures)
        not_run = sum(1 for r in records if r.not_run)
        print(f"Summary: {failed} failed, {not_run} not run ({len(records)} case(s))")
        if args.known:
            print(f"Known failures omitted: {omitted}")
        return 1 if worker_rc != 0 or failed or not_run or len(records) != len(case_ids) else 0

    if args.map_mode is not None or args.square is not None:
        if args.area is not None:
            parser.error("--area cannot be combined with --map or --square")
        if args.files is not None or args.tag is not None:
            parser.error("--files and --tag cannot be combined with --map or --square")
        if args.recipe is not None or args.recipes is not None:
            parser.error("--recipe and --recipes cannot be combined with --map or --square")
        if args.shuffle:
            parser.error("--shuffle cannot be combined with --map or --square")
        try:
            planned_squares = plan_map(
                map_mode=args.map_mode,
                square_spec=args.square,
                app=app_name,
                seed=args.seed,
                limit=args.limit,
            )
            if args.workers < 1:
                raise ValueError("--workers must be >= 1")
            if args.timeout < 1:
                raise ValueError("--timeout must be >= 1")
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2

        sq_records, worker_rc = run_map_squares(
            planned_squares,
            seed=args.seed,
            workers=args.workers,
            timeout=args.timeout,
            out_file=args.out,
            urp=args.urp,
        )
        for rec in sq_records:
            print(format_square_record_line(rec))
        passed = sum(1 for r in sq_records if r.verdict == "passed" and not r.not_run)
        refused = sum(1 for r in sq_records if r.verdict == "refused_by_design" and not r.not_run)
        known = sum(1 for r in sq_records if r.verdict == "known_bug" and not r.not_run)
        impossible = sum(1 for r in sq_records if r.verdict == "not_possible" and not r.not_run)
        failed = sum(1 for r in sq_records if r.verdict == "failed")
        not_run = sum(1 for r in sq_records if r.not_run)
        print(
            f"Summary: {passed} passed, {refused} refused by design, {known} known bug, "
            f"{impossible} not possible, {failed} failed, {not_run} not run ({len(sq_records)} square(s))"
        )
        if worker_rc != 0 or failed > 0 or not_run > 0 or len(sq_records) != len(planned_squares):
            return 1
        return 0

    target = TARGETS[app_name]
    files_list: list[Path] | None = None
    try:
        if args.tag is not None:
            if args.files is None:
                raise ValueError("--tag requires --files")
            validate_tag(args.tag)
        if args.workbook is not None and app_name != "calc-random":
            raise ValueError("--workbook requires --app calc-random")
        if args.files is not None and args.workbook is not None:
            raise ValueError("--workbook cannot be combined with --files")
        if args.files is not None:
            if app_name not in ("writer", "calc", "calc-random"):
                raise ValueError("--files is only supported for --app writer, calc, or calc-random")
            if args.tag is not None and app_name != "writer":
                raise ValueError("--tag is only supported for --app writer")
            files_list = discover_files(args.files, app=app_name)
            if not files_list:
                exts = ", ".join(sorted(file_suffixes_for_app(app_name)))
                raise ValueError(f"no matching files ({exts}) found in {args.files}")
            if args.out is not None and args.out.exists() and any(args.out.samefile(p) for p in files_list):
                raise ValueError(f"--out {args.out} is one of the --files inputs")
        recipes = resolve_recipes(args.recipe, args.recipes, app=app_name)
        if files_list is not None and recipes is not None:
            raise ValueError("--files cannot be combined with --recipe or --recipes")
        chains: list[Chain] | None = None
        if args.chains is not None:
            if args.chains < 1:
                raise ValueError("--chains must be >= 1")
            if args.area is not None or args.shuffle or args.limit is not None or recipes is not None:
                raise ValueError("--area, --shuffle, --limit, --recipe, and --recipes cannot be combined with --chains")
            min_length, max_length = parse_length(args.length or "2-8")
            chains = plan_chains(target.actions, args.chains, args.seed, min_length, max_length)
            sequences = [list(chain.names) for chain in chains]
        else:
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

    workbook = (args.workbook or DEFAULT_WORKBOOK) if app_name == "calc-random" else ""
    if files_list is not None:
        records, worker_rc = run_file_sequences(
            files_list,
            sequences,
            seed=args.seed,
            chain_seeds=None if chains is None else [chain.seed for chain in chains],
            workers=args.workers,
            timeout=args.timeout,
            tag=args.tag,
            out_file=args.out,
            urp=args.urp,
            app=app_name,
        )
    elif chains is not None:
        records, worker_rc = run_chains(
            chains,
            app=app_name,
            workers=args.workers,
            timeout=args.timeout,
            out_file=args.out,
            urp=args.urp,
            workbook=workbook,
        )
    else:
        records, worker_rc = run_sequences(
            sequences,
            app=app_name,
            seed=args.seed,
            workers=args.workers,
            timeout=args.timeout,
            out_file=args.out,
            recipes=recipes,
            urp=args.urp,
            workbook=workbook,
        )

    omitted = 0
    raw_records = records
    if args.known:
        records, omitted = filter_known_failures(records)

    for rec in records:
        print(format_record_line(rec))

    unusable = sum(1 for r in records if r.unusable)
    chain_records = [r for r in records if not r.unusable]
    if args.tag is not None and not chain_records:
        print(f"No files matched --tag {args.tag!r}.")
    passed = sum(1 for r in chain_records if not r.failures and not r.all_skipped and not r.not_run and not r.omitted_known)
    known_only = sum(1 for r in chain_records if not r.failures and r.omitted_known and not r.not_run)
    skipped = sum(1 for r in chain_records if not r.failures and not r.omitted_known and r.all_skipped and not r.not_run)
    flaky = sum(1 for r in chain_records if r.failures and r.flaky)
    failed = sum(1 for r in chain_records if r.failures and not r.flaky)
    not_run = sum(1 for r in chain_records if r.not_run)
    extras: list[str] = []
    if known_only:
        extras.append(f"{known_only} known")
    if unusable:
        extras.append(f"{unusable} unusable")
    if not_run:
        extras.append(f"{not_run} not run")
    extra = f", {', '.join(extras)}" if extras else ""
    print(f"Summary: {passed} passed, {skipped} skipped, {failed} failed{extra} ({len(chain_records)} sequence(s))")
    if flaky:
        print(f"Flaky: {flaky} chain(s) failed once and did not repeat")
    if args.known:
        print(f"Known failures omitted: {omitted}")
    if args.shrink:
        # Shrinking can take long, so the run is on screen before it starts.
        sys.stdout.flush()
        # --out gets the unfiltered records: it keeps the known failures that the printed ones leave out.
        results = run_shrink(
            shrink_targets(records),
            raw_records,
            app=app_name,
            known=args.known,
            workers=args.workers,
            timeout=args.timeout,
            out_file=args.out,
            urp=args.urp,
            workbook=workbook,
        )
        records = attach_shrunk(records, results)
        for rec in records:
            if rec.shrunk:
                print(format_shrunk_lines(rec))
        print(format_group_screen(records))
    if files_list is not None:
        if worker_rc != 0 or failed > 0 or not_run > 0:
            return 1
        return 0
    expected_count = len(sequences) * (len(recipes) if recipes is not None else 1)
    if args.each and not args.known:
        # An edit whose LibreOffice hung or exited was not checked, so its known failures did not pass.
        ran_names = [
            rec.names[0]
            for rec in records
            if rec.names and not rec.not_run and not rec.skipped and not any(f["check"] in ("timeout", "worker") for f in rec.failures)
        ]
        observed = [
            Failure(fail["check"], fail["action"], fail["details"])  # type: ignore[arg-type]
            for rec in records
            for fail in rec.failures
        ]
        lo_ver = next((rec.lo_version for rec in records if rec.lo_version), ())
        known_table = known_table_for_each(app_name, target.known_for_version(lo_ver), observed)
        classify_problems = classify_known_failures(ran_names, observed, known_table)
        known = sum(
            (fail.action, check) in known_table for fail in observed for check in split_by_format(fail.check, fail.details)
        )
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
