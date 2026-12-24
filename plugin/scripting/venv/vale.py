# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Trusted Vale style guide linter executing inside the user's virtual environment."""

import hashlib
import json
import logging
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from plugin.framework.grammar_rule_ids import VALE_RULE_PREFIX, grammar_match, make_rule_identifier
from plugin.framework.subprocess_env import get_subprocess_creationflags

log = logging.getLogger(__name__)

# Together (15 + 8 = 23 s) these fit within VALE_WORKER_TIMEOUT_SEC's 25 s budget in config_limits.py.
_SYNC_TIMEOUT_SEC = 15
_CHECK_TIMEOUT_SEC = 8


def _get_vale_binary() -> str:
    """Resolve path to the vale binary downloaded by PyPI wrapper."""
    venv_bin = Path(sys.executable).parent
    # On Windows, binaries have .exe extensions
    suffix = ".exe" if os.name == "nt" else ""
    vale_path = venv_bin / f"vale{suffix}"
    if not vale_path.exists():
        raise RuntimeError("Vale binary not found. Please run 'uv pip install vale' or equivalent in your virtual environment.")
    return str(vale_path)


def _wrap_vale_command(cmd: list[str]) -> list[str]:
    # Trusted actions in the venv child do not import plugin.scripting.sandbox, which
    # loads plugin.framework.config (plugin/scripting/AGENTS.md). Vale only needs the
    # no-env flatpak branch: flatpak-spawn --host inside Flatpak, and the argv
    # unchanged otherwise.
    if os.path.exists("/.flatpak-info") or os.environ.get("FLATPAK_ID"):
        return ["flatpak-spawn", "--host", *cmd]
    return cmd


def _atomic_write(path: Path, content: str) -> None:
    tmp = tempfile.NamedTemporaryFile(mode="w", dir=str(path.parent), prefix=path.name + ".", delete=False, encoding="utf-8")
    try:
        with tmp:
            tmp.write(content)
        os.replace(tmp.name, path)
    finally:
        if os.path.exists(tmp.name):
            os.unlink(tmp.name)


def _run_vale(cmd: list[str], timeout: int, timeout_label: str, fail_label: str, input_text: str | None = None, ok_codes: tuple[int, ...] = (0,)) -> subprocess.CompletedProcess[str]:
    try:
        proc = subprocess.run(
            _wrap_vale_command(cmd),
            input=input_text,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            **get_subprocess_creationflags(),
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"{timeout_label} timed out after {timeout}s") from exc
    if proc.returncode not in ok_codes:
        stderr_msg = proc.stderr.strip()
        raise RuntimeError(f"{fail_label} (code {proc.returncode}): {stderr_msg}")
    return proc


def _ensure_vale_config(vale_bin: str, ini_path: Path, styles_path: Path, styles_list: list[str]) -> None:
    styles_str = ", ".join(styles_list)
    content = f"""StylesPath = {styles_path.as_posix()}
MinAlertLevel = suggestion
Packages = Microsoft, Google, write-good

[*]
BasedOnStyles = {styles_str}
Microsoft.Headings = NO
"""
    styles_path.mkdir(parents=True, exist_ok=True)
    existing = ini_path.read_text(encoding="utf-8") if ini_path.exists() else None
    wrote = existing != content
    if wrote:
        _atomic_write(ini_path, content)

    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
    marker_path = ini_path.with_name(".vale-sync-ok")

    if not wrote and marker_path.exists() and any(styles_path.iterdir()):
        marker_text = marker_path.read_text(encoding="utf-8").strip()
        if marker_text == digest:
            return

    _run_vale([vale_bin, "--config", str(ini_path), "--no-global", "sync"], _SYNC_TIMEOUT_SEC, "Vale style sync", "Vale style sync failed")

    _atomic_write(marker_path, digest)


def _map_alert(text: str, alert: Any) -> dict[str, Any] | None:
    """Map one Vale alert into a grammar_match dict.

    Vale's Span is [begin, end] within the line (internal/core/alert.go) and
    Line is 1-based (internal/core/location.go). Document-scope alerts or
    malformed alerts return None.
    """
    try:
        if not isinstance(alert, dict):
            raise TypeError
        match = alert.get("Match")
        if not isinstance(match, str) or not match:
            raise TypeError
        span = alert.get("Span")
        if not (
            isinstance(span, list)
            and len(span) >= 2
            and type(span[0]) is int
            and type(span[1]) is int
            and span[0] >= 1
            and span[1] >= span[0]
        ):
            raise TypeError
        line = alert.get("Line")
        if type(line) is not int:
            raise TypeError
        line_no = line
        if line_no < 1:
            raise ValueError
        parts = text.split("\n")
        if line_no > len(parts):
            raise ValueError
        # 1-based Line. Each kept piece contributes its characters plus the '\n'. Line 1 sums an empty slice.
        line_start = sum(len(part) + 1 for part in parts[: line_no - 1])
        start = line_start + span[0] - 1
        length = max(1, span[1] - span[0] + 1)
        if start >= len(text) or start + length > len(text):
            raise ValueError
    except (TypeError, ValueError):
        log.debug("Skipping Vale alert: %r", alert)
        return None

    severity = str(alert.get("Severity") or "suggestion")
    rule = str(alert.get("Check") or "Style")
    msg = str(alert.get("Message") or "")

    action = alert.get("Action")
    action = action if isinstance(action, dict) else {}
    params = action.get("Params")
    params = params if isinstance(params, list) else []
    suggestions = [str(p) for p in params[:5]] if action.get("Name") == "replace" else []
    correct = suggestions[0] if suggestions else ""

    description = alert.get("Description")

    return grammar_match(
        wrong=match,
        correct=correct,
        n_error_start=start,
        n_error_length=length,
        short_comment=f"[{severity.upper()}] {msg}",
        full_comment=str(description) if description else msg,
        rule_identifier=make_rule_identifier(VALE_RULE_PREFIX, rule),
        suggestions=suggestions,
        reason=msg,
        type=f"Style ({severity})",
    )


def run_vale_check(text: str, user_config_dir: str, styles: str) -> dict[str, Any]:
    """Run Vale linter on the text segment and return the style errors list."""
    vale_bin = _get_vale_binary()

    ini_path = Path(user_config_dir) / ".vale.ini"
    styles_path = Path(user_config_dir) / "vale_styles"

    styles_list = [s.strip() for s in styles.split(",") if s.strip()]

    # 1. Ensure .vale.ini and base style directories exist
    _ensure_vale_config(vale_bin, ini_path, styles_path, styles_list)

    # 2. Execute Vale check via stdin
    cmd = [
        vale_bin,
        "--config", str(ini_path),
        "--output=JSON",
        "--ext=.txt",
        "--no-global",
    ]
    # Vale returns status code 1 if it flags style alerts, which is normal.
    proc = _run_vale(cmd, _CHECK_TIMEOUT_SEC, "Vale linter", "Vale linter process failed", input_text=text, ok_codes=(0, 1))

    # 3. Parse JSON output
    try:
        output_data = json.loads(proc.stdout or "{}")
    except ValueError as e:
        raise RuntimeError(f"Vale returned invalid JSON: {e}. Output was: {proc.stdout}") from e

    # Vale keys alerts by file name; stdin is `stdin.txt`. Anything that is not a list of alerts is no alerts.
    file_errors: Any = []
    if isinstance(output_data, dict):
        file_errors = output_data.get("stdin.txt")
        if file_errors is None and len(output_data) == 1:
            file_errors = next(iter(output_data.values()))
    if not isinstance(file_errors, list):
        file_errors = []

    errors = [mapped for err in file_errors if (mapped := _map_alert(text, err)) is not None]

    return {"errors": errors}
