#!/usr/bin/env python3
# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Standalone runner for longer Writer edit-check runs (single sequences, --each, --pairs, --summary).

Not used by CI. Spawns one headless LibreOffice per worker with its own throwaway profile
(reusing ``scripts.lo_paths``, ``scripts.lo_kill``, and ``scripts.uno_parallel``) so single
replays and parallel pair sweeps stay isolated from any open user LibreOffice session.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import functools
import json
import logging
import os
from pathlib import Path
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import lo_kill, lo_paths, uno_parallel  # noqa: E402
from tests.edit_checks.core import Action, check_edits  # noqa: E402
from tests.edit_checks.writer_actions import ACTIONS, ACTIONS_BY_NAME, AREAS, Allowed, WriterSnap  # noqa: E402

_CONNECT_DELAYS_SEC = (0.5, 1.0, 1.0, 2.0, 2.0, 3.0, 5.0, 7.0)
log = logging.getLogger(__name__)


@dataclass(frozen=True)
class SequenceRecord:
    """Result of running one planned action sequence."""

    names: list[str]
    failures: list[dict[str, str]]
    seconds: float
    skipped: list[str]
    seed: int = 0

    @property
    def skipped_by_rule(self) -> bool:
        """True when an action in the sequence returned None (no target to act on)."""
        return bool(self.skipped)

    def to_json_line(self) -> str:
        payload: dict[str, Any] = {
            "names": list(self.names),
            "failures": list(self.failures),
            "seconds": round(self.seconds, 3),
            "skipped": list(self.skipped),
            "seed": self.seed,
        }
        return json.dumps(payload, ensure_ascii=False)

    @classmethod
    def from_json_line(cls, line: str) -> SequenceRecord:
        raw = json.loads(line)
        return cls(
            names=[str(x) for x in raw["names"]],
            failures=[
                {"check": str(f["check"]), "action": str(f["action"]), "details": str(f["details"])}
                for f in raw.get("failures", [])
            ],
            seconds=float(raw.get("seconds", 0.0)),
            skipped=[str(x) for x in raw.get("skipped", [])],
            seed=int(raw.get("seed", 0)),
        )


@dataclass(frozen=True)
class FailureGroup:
    """Failures grouped by ``(check, action)`` with the shortest sequence that reproduced them."""

    check: str
    action: str
    count: int
    shortest_names: tuple[str, ...]
    shortest_seed: int


def parse_action_names(
    raw: str,
    available: Mapping[str, Action[Any, Any]] = ACTIONS_BY_NAME,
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
    catalog: Sequence[Action[Any, Any]] = ACTIONS,
) -> list[Action[Any, Any]]:
    """Filter *catalog* to *area* when given, raising ValueError for unknown areas."""
    if area is None:
        return list(catalog)
    selected = [act for act in catalog if act.area == area]
    if not selected:
        known = ", ".join(dict.fromkeys(act.area for act in catalog))
        raise ValueError(f"unknown area {area!r}. Valid areas: {known}")
    return selected


def plan_sequences(
    *,
    actions_arg: str | None = None,
    each: bool = False,
    pairs: bool = False,
    area: str | None = None,
    catalog: Sequence[Action[Any, Any]] = ACTIONS,
) -> list[list[str]]:
    """Plan the ordered list of action-name sequences for ``--actions``, ``--each``, or ``--pairs``."""
    modes = sum(bool(flag) for flag in (actions_arg is not None, each, pairs))
    if modes != 1:
        raise ValueError("specify exactly one of --actions, --each, or --pairs")
    if actions_arg is not None:
        if area is not None:
            raise ValueError("--area cannot be combined with --actions")
        by_name = {act.name: act for act in catalog}
        return [parse_action_names(actions_arg, by_name)]
    selected = select_actions(area, catalog)
    if each:
        return [[act.name] for act in selected]
    return [[first.name, second.name] for first in selected for second in selected]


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


def replay_command(names: Sequence[str], seed: int = 0) -> str:
    """Format the CLI command that replays *names* with *seed*."""
    joined = ",".join(names)
    quoted = shlex.quote(joined) if any(ch in joined for ch in ('"', "$", "`", "\\")) else f'"{joined}"'
    cmd = f"python tests/edit_checks/run.py --actions {quoted}"
    if seed != 0:
        cmd += f" --seed {seed}"
    return cmd


def format_record_line(record: SequenceRecord) -> str:
    """Format one human-readable status line (plus failure details when failed)."""
    label = ", ".join(record.names)
    if record.failures:
        skip_note = f"; skipped: {', '.join(record.skipped)}" if record.skipped else ""
        lines = [f"FAIL  {label} ({record.seconds:.2f}s{skip_note})"]
        for fail in record.failures:
            detail_head = fail["details"].splitlines()[0] if fail["details"] else ""
            lines.append(f"  [{fail['check']}] {fail['action']}: {detail_head}")
        return "\n".join(lines)
    if record.skipped:
        return f"SKIP  {label} (skipped by rule: {', '.join(record.skipped)}; {record.seconds:.2f}s)"
    return f"PASS  {label} ({record.seconds:.2f}s)"


def group_failures(records: Sequence[SequenceRecord]) -> list[FailureGroup]:
    """Group failures by ``(check, action)`` and keep the shortest reproducing sequence for each group."""
    counts: dict[tuple[str, str], int] = {}
    shortest: dict[tuple[str, str], tuple[int, tuple[str, ...], int]] = {}
    for rec in records:
        cand = (len(rec.names), tuple(rec.names), rec.seed)
        for fail in rec.failures:
            key = (fail["check"], fail["action"])
            counts[key] = counts.get(key, 0) + 1
            prev = shortest.get(key)
            if prev is None or cand < prev:
                shortest[key] = cand
    groups = [
        FailureGroup(
            check=check,
            action=action,
            count=counts[(check, action)],
            shortest_names=shortest[(check, action)][1],
            shortest_seed=shortest[(check, action)][2],
        )
        for check, action in counts
    ]
    groups.sort(key=lambda g: (-g.count, g.check, g.action))
    return groups


def format_summary(records: Sequence[SequenceRecord]) -> str:
    """Format ``--summary`` output: one line per ``(check, action)`` group with the shortest replay command."""
    groups = group_failures(records)
    if not groups:
        skipped = sum(1 for rec in records if rec.skipped and not rec.failures)
        return f"No failures ({len(records)} sequence(s), {skipped} skipped by rule)."
    return "\n".join(
        f"{g.check} | {g.action} | {g.count}x | {replay_command(g.shortest_names, g.shortest_seed)}"
        for g in groups
    )


def load_jsonl(path: Path) -> list[SequenceRecord]:
    """Read one :class:`SequenceRecord` per non-empty JSON line from *path*."""
    records: list[SequenceRecord] = []
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            stripped = line.strip()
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


def _soffice_child_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in lo_paths.VENV_ENV_KEYS}
    kept, _removed = lo_paths.path_without_venv_bins(env.get("PATH", ""))
    env["PATH"] = kept
    env.setdefault("WRITERAGENT_KEYSTORE", "0")
    return env


def _start_headless_soffice(profile_dir: Path) -> tuple[subprocess.Popen[str], str]:
    soffice = lo_paths.find("soffice")
    if soffice is None:
        raise RuntimeError("soffice executable not found")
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
    proc = subprocess.Popen(
        cmd,
        env=_soffice_child_env(),
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return proc, accept


def _connect_uno(proc: subprocess.Popen[str], accept: str) -> Any:
    # Host/child boundary: uno is only available in the LO_PYTHON worker process.
    import uno

    no_connect_cls = uno.getClass("com.sun.star.connection.NoConnectException")
    local = uno.getComponentContext()
    resolver = local.ServiceManager.createInstanceWithContext("com.sun.star.bridge.UnoUrlResolver", local)
    url = f"uno:{accept}StarOffice.ComponentContext"
    last_exc: BaseException | None = None
    for delay in _CONNECT_DELAYS_SEC:
        time.sleep(delay)
        code = proc.poll()
        if code is not None:
            raise RuntimeError(f"soffice exited {code} before UNO connect")
        try:
            return resolver.resolve(url)
        except Exception as exc:
            if not isinstance(exc, no_connect_cls):
                raise
            last_exc = exc
    raise RuntimeError(f"could not connect to headless soffice: {last_exc}")


def _bootstrap_worker_ctx(ctx: Any) -> Any:
    # Host/child boundary: plugin UNO modules require the LO_PYTHON runtime.
    import uno
    import plugin.app as app
    import plugin.framework.config as config_mod
    from plugin.framework.uno_context import get_desktop, set_fallback_ctx
    from plugin.main import bind
    from tests.testing_utils import reinstall_office_hooks_for_tests, set_harness_keeper_uid

    set_fallback_ctx(ctx)
    config_mod.reset_config_for_tests()
    config_mod.init_config(ctx)
    if not app.is_bound():
        bind()
    app.bootstrap(ctx=ctx)
    reinstall_office_hooks_for_tests(ctx)

    # Keep review mode off regardless of any user config, matching plugin.testing_runner.
    orig_get_config = config_mod.get_config

    def _get_config(key: str) -> Any:
        if key == "doc.agent_edit_review_mode":
            return "off"
        return orig_get_config(key)

    setattr(config_mod, "get_config", _get_config)

    hidden = uno.createUnoStruct("com.sun.star.beans.PropertyValue", Name="Hidden", Value=True)
    keeper = get_desktop(ctx).loadComponentFromURL("private:factory/swriter", "_blank", 0, (hidden,))
    set_harness_keeper_uid(str(getattr(keeper, "RuntimeUID", None) or ""), keeper)
    return keeper


def _run_worker(plan_path: Path, out_path: Path) -> int:
    # Host/child boundary: imports requiring UNO stay inside the LO_PYTHON worker.
    from plugin.framework.managed_subprocess import kill_process_tree
    from plugin.framework.queue_executor import install_from_environ
    from plugin.tests.testing_utils import TestingFactory
    from tests.edit_checks.writer import WRITER_APP, basic_document

    os.environ["WRITERAGENT_TESTING"] = "1"
    install_from_environ()

    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    sequences: list[list[str]] = plan["sequences"]
    seed = int(plan["seed"])

    profile_dir = Path(tempfile.mkdtemp(prefix="writeragent-edit-checks-profile-")).resolve()
    proc: subprocess.Popen[str] | None = None
    keeper: Any = None
    try:
        proc, accept = _start_headless_soffice(profile_dir)
        ctx = _connect_uno(proc, accept)
        keeper = _bootstrap_worker_ctx(ctx)

        with TestingFactory.native_doc(ctx, doc_type="writer") as doc:
            basic_document(doc)
            base_open = WRITER_APP.snapshot(doc)
            base_saved = WRITER_APP.save_snapshots(ctx, doc)

            out_path.parent.mkdir(parents=True, exist_ok=True)
            with out_path.open("w", encoding="utf-8") as handle:
                for idx, seq_names in enumerate(sequences):
                    if idx > 0:
                        basic_document(doc)
                    seq_actions: list[Action[WriterSnap, Allowed]] = [ACTIONS_BY_NAME[name] for name in seq_names]
                    step_skipped: list[str] = []
                    t0 = time.monotonic()
                    failures = check_edits(
                        ctx,
                        doc,
                        WRITER_APP,
                        seq_actions,
                        seed=seed,
                        initial_snapshot=base_open,
                        initial_saved=base_saved,
                        skipped=step_skipped,
                    )
                    elapsed = time.monotonic() - t0
                    rec = SequenceRecord(
                        names=seq_names,
                        failures=[
                            {"check": f.check, "action": f.action, "details": f.details}
                            for f in failures
                        ],
                        seconds=elapsed,
                        skipped=step_skipped,
                        seed=seed,
                    )
                    handle.write(rec.to_json_line() + "\n")
                    handle.flush()
    finally:
        if keeper is not None:
            try:
                TestingFactory.close_doc(keeper)
            except Exception:
                log.debug("keeper close failed during worker teardown", exc_info=True)
        if proc is not None and proc.poll() is None:
            kill_process_tree(proc)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        shutil.rmtree(profile_dir, ignore_errors=True)
    # Match plugin/testing_runner.py: skip pyuno destructor GC SIGABRT after clean completion.
    os._exit(0)


# --- Parent coordinator -----------------------------------------------------


def _cleanup_worker_dir(worker_tmp: Path) -> None:
    try:
        pids = lo_kill.office_pids_under(worker_tmp)
        if pids:
            lo_kill.kill(pids)
            time.sleep(0.2)
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    shutil.rmtree(worker_tmp, ignore_errors=True)


def run_sequences(
    sequences: Sequence[list[str]],
    *,
    seed: int = 0,
    workers: int = 1,
    lo_python: str | None = None,
) -> tuple[list[SequenceRecord], int]:
    """Run *sequences* across *workers* isolated LibreOffice processes and return ``(records, worker_rc)``."""
    if not sequences:
        return [], 0
    resolved_py = lo_python or (str(p) if (p := lo_paths.find_lo_python()) is not None else "")
    if not resolved_py:
        raise RuntimeError("LO_PYTHON not found; cannot launch LibreOffice worker")

    base_env = lo_paths.build_child_env(resolved_py)
    buckets = partition_sequences(sequences, workers)
    results_dir = Path(tempfile.mkdtemp(prefix=f"writeragent-edit-checks-out-{os.getpid()}-")).resolve()
    specs: list[uno_parallel.WorkerSpec] = []
    out_paths: list[Path] = []
    try:
        for idx, bucket in enumerate(buckets, start=1):
            worker_tmp = Path(tempfile.mkdtemp(prefix=f"writeragent-edit-checks-w-{os.getpid()}-{idx}-")).resolve()
            plan_path = worker_tmp / "plan.json"
            plan_path.write_text(json.dumps({"sequences": bucket, "seed": seed}), encoding="utf-8")
            out_path = results_dir / f"worker-{idx}.jsonl"
            out_paths.append(out_path)
            env = base_env.copy()
            env["TMPDIR"] = str(worker_tmp)
            env["TEMP"] = str(worker_tmp)
            env["TMP"] = str(worker_tmp)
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
                    env=env,
                    cwd=REPO_ROOT,
                    cleanup=functools.partial(_cleanup_worker_dir, worker_tmp),
                    target_label=f"{len(bucket)} sequence(s)",
                )
            )

        worker_results, log_dir = uno_parallel.run_workers(specs, label="edit-checks")
        worker_rc = max((res.returncode for res in worker_results), default=0)
        if worker_rc == 0 and log_dir is not None:
            shutil.rmtree(log_dir, ignore_errors=True)
        elif worker_rc != 0:
            uno_parallel.report_worker_results(worker_results, label="edit-checks", log_dir=log_dir)

        by_key: dict[tuple[str, ...], list[SequenceRecord]] = {}
        for out_path in out_paths:
            if out_path.is_file():
                for rec in load_jsonl(out_path):
                    by_key.setdefault(tuple(rec.names), []).append(rec)

        ordered: list[SequenceRecord] = []
        for seq in sequences:
            matches = by_key.get(tuple(seq))
            if matches:
                ordered.append(matches.pop(0))
        return ordered, worker_rc
    finally:
        shutil.rmtree(results_dir, ignore_errors=True)


def build_parser() -> argparse.ArgumentParser:
    """Create the CLI argument parser for :mod:`tests.edit_checks.run`."""
    parser = argparse.ArgumentParser(
        description="Run Writer edit-check sequences or summarize JSONL results.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--actions", help="Comma-separated action names to run as one sequence on one document.")
    mode.add_argument("--each", action="store_true", help="Run every selected action alone.")
    mode.add_argument("--pairs", action="store_true", help="Run every ordered pair of selected actions.")
    mode.add_argument("--summary", type=Path, help="Summarize failures from a JSONL file produced by --out.")

    parser.add_argument("--area", help=f"Limit --each or --pairs to one area ({', '.join(AREAS)}).")
    parser.add_argument("--seed", type=int, default=0, help="RNG seed passed to check_edits (default: 0).")
    parser.add_argument("--workers", type=int, default=1, help="Number of parallel LibreOffice workers (default: 1).")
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
        if args.area is not None:
            parser.error("--area cannot be combined with --summary")
        records = load_jsonl(args.summary)
        print(format_summary(records))
        return 0

    try:
        sequences = plan_sequences(
            actions_arg=args.actions,
            each=args.each,
            pairs=args.pairs,
            area=args.area,
        )
        if args.workers < 1:
            raise ValueError("--workers must be >= 1")
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    records, worker_rc = run_sequences(sequences, seed=args.seed, workers=args.workers)
    if args.out is not None:
        write_jsonl(args.out, records)

    for rec in records:
        print(format_record_line(rec))

    passed = sum(1 for r in records if not r.failures and not r.skipped)
    skipped = sum(1 for r in records if not r.failures and r.skipped)
    failed = sum(1 for r in records if r.failures)
    print(f"Summary: {passed} passed, {skipped} skipped, {failed} failed ({len(records)} sequence(s))")
    if worker_rc != 0 or failed > 0 or len(records) != len(sequences):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
