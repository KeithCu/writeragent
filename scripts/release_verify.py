#!/usr/bin/env python3
# WriterAgent — verify release bundle in a clean temporary tree
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Verify release bundle in a clean temporary tree.

Builds a stripped extension bundle in a temporary directory, registers it into
a scratch HOME profile, compiles bytecode with compileall, and runs both unit
and UNO tests against the stripped tree before release packaging.
"""

from __future__ import annotations

import argparse
import compileall
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scripts import lo_kill, lo_paths, lo_profile  # noqa: E402

IGNORED_TESTS = (
    "tests/scripts",
    "tests/compute_service",
    "tests/librepy/test_main_core.py",
    "tests/scripts/test_merge_module_yaml_into_pot.py",
    "tests/framework/test_logging.py",
    "tests/writer/locale/test_grammar_linguistic_xcu.py",
    "tests/scripting/test_generate_tool_proxies.py",
    "tests/framework/test_thread_guard.py",
    "tests/framework/test_thread_affinity.py",
    "tests/doc/test_specialized_delegation_threading.py",
    "tests/writer/locale/test_grammar_obs.py",
    "tests/writer/locale/test_libreharper_oxt.py",
    "tests/chatbot/test_sidebar_test_hooks.py",
)

DESELECTED_K = (
    "test_sync_tool_marshaled_from_background",
    "test_call_timeout",
    "test_execute_python_addin_from_background_thread",
    # OnLoadFinished inlines Collabora rewrite on untagged Dummy only in dev (UNTAGGED_DUMMY_IS_CURRENT).
    "test_onload_collabora_rewrite_inlines_on_untagged_dummy",
    # --strip drops log.debug calls, so this caplog check sees nothing.
    "test_best_effort_logs_and_swallows_everything",
    # Same: its DEBUG half expects a stripped log.debug payload.
    "test_styling_logging_counts_not_payloads",
    # --strip drops log.debug on streaming tool_calls whose arg calls redact (sync retry redacts outside log.debug, so it stays).
    "test_streaming_tool_calls_skip_redaction_when_debug_disabled",
    "test_slash_compact_lane_status_callback_logs",
    # The bundle has no source extension/Addons.xcu (build_oxt strips Debug from its copy).
    "test_hamburger_menu_commands_parity_with_addons_xcu",
    # --strip drops log.info calls, so the TLS-error caplog check sees nothing.
    "test_handle_error_connection_error_does_not_call_super",
    # The stripped tree has no extension/Dialogs/*.xdl to parse.
    "test_xdl_controls_match_controller",
    "test_xdl_all_ids_classified",
    # --strip drops asserts, so these pytest.raises(AssertionError) checks never fire.
    "test_send_event_post_init_assertions",
    "test_text_updated_without_has_text_raises",
    "test_start_unknown_handler_type_raises",
    "test_spec_validation_asserts",
    "test_aggregate_stubs_and_bools",
    "test_materialize_calc_range_shape_assertion",
    # --strip drops log.debug/log.info and grammar_obs calls these checks look for.
    "test_image_download_logs_hide_signed_query",
    "test_resize_logging_behavior",
    "test_peer_not_chat_mode_logs_probe_failure",
    "test_header_case_insensitivity_and_none",
    "test_log_mcp_transport_entry_casing_and_defaults",
    "test_dispatch_client_disconnect_is_not_a_500",
    "test_dispatch_body_read_reset_does_not_write_a_500",
    "test_fail_open_logs_capability_error",
    "test_split_debug_summary_is_one_gated_line",
    "test_open_system_url",
    "test_stt_provider_item_listener_sync_ui",
    "test_tts_test_progress_box_show_or_update",
    "test_copy_to_clipboard_log_does_not_include_payload",
    "test_shutdown_handshake_is_not_a_spawn_error",
    # --strip replaces thread_guard.py with a no-op stub (no _notify_thread_violation or active proxy).
    "test_grep_nearby_files_runs_uno_only_when_current",
    # The stripped tree has no scripts/, so scripts.crosshair_stream will not import.
    "test_crosshair_formula_edit_fqn_if_available",
)


def _make_uno_env(
    lo_python: str,
    base_dir: Path,
    home: Path | None = None,
    profile: Path | None = None,
) -> dict[str, str]:
    # Same env as make test-uno (venv vars dropped, macOS UNO vars added), plus the tree to test.
    env = lo_paths.build_child_env(lo_python)
    inherited_pythonpath = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{base_dir}{os.pathsep}{inherited_pythonpath}" if inherited_pythonpath else str(base_dir)
    if home is not None:
        env["HOME"] = str(home)
        env["XDG_CONFIG_HOME"] = str(home / ".config")
        if sys.platform == "win32":
            # Tip: Windows ignores HOME. testing_runner finds the user profile under
            # %APPDATA%\LibreOffice\4, so point APPDATA at the scratch home too.
            # Leave USERPROFILE alone: soffice and its Python inherit this env.
            env["APPDATA"] = str(home)
    env["WRITERAGENT_PROJECT_ROOT"] = str(PROJECT_ROOT)
    if profile is not None and sys.platform == "win32":
        # Tip: the runner loads extension types (XPythonFunction) from this profile, and
        # Windows ignores %APPDATA% here. An unknown type in a reply kills the URP bridge.
        env["UserInstallation"] = profile.as_uri()
    return env


def _add_windows_office_logs(env: dict[str, str], seed_dir: Path) -> Path | None:
    """On Windows, send soffice's PyUNO log to files we can print.

    Tip: soffice.exe has no usable stderr on Windows, so a Python addin that
    kills the office leaves nothing in the job log without these.
    """
    if sys.platform != "win32":
        return None
    diag_dir = seed_dir / "diag"
    diag_dir.mkdir(parents=True, exist_ok=True)
    # SAL_LOG is compiled out of release LibreOffice; PyUNO's log is not.
    # PYUNO_LOGTARGET must be a file URL; pyuno appends ".<pid>".
    env["PYUNO_LOGLEVEL"] = "CALL"
    env["PYUNO_LOGTARGET"] = (diag_dir / "pyuno").as_uri()
    return diag_dir


def _print_office_logs(diag_dir: Path, max_lines: int = 60) -> None:
    for path in sorted(diag_dir.iterdir()):
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        print("=== %s (last %d of %d lines) ===" % (path.name, min(max_lines, len(lines)), len(lines)))
        for line in lines[-max_lines:]:
            print(line)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Verify release bundle in a clean temporary tree.")
    parser.add_argument(
        "--lo-python",
        default=os.environ.get("LO_PYTHON", ""),
        help="Path to LibreOffice python",
    )
    args = parser.parse_args(argv)

    lo_python = args.lo_python.strip()
    if not lo_python:
        sys.stderr.write(
            "error: LO_PYTHON is not set and could not be detected.\n"
            "  macOS: /Applications/LibreOffice.app/Contents/Resources/python\n"
            "  Linux: distro python3 with python3-uno installed\n"
            "  Windows: LibreOffice/program/python.exe\n"
            "Set LO_PYTHON to LibreOffice's bundled interpreter — not the project .venv.\n"
        )
        return 1

    probe_env = _make_uno_env(lo_python, PROJECT_ROOT)
    probe_cmd = [
        lo_python,
        "-c",
        "from plugin.testing_runner import _ensure_libreoffice_python_path; "
        "_ensure_libreoffice_python_path(); import officehelper, uno",
    ]
    proc = subprocess.run(probe_cmd, cwd=str(PROJECT_ROOT), env=probe_env, check=False)
    if proc.returncode != 0:
        sys.stderr.write(
            f"error: {lo_python} cannot import officehelper and uno.\n"
            "On macOS use Contents/Resources/python (sets URE_BOOTSTRAP / PYTHONPATH)\n"
            "or set those vars yourself. officehelper.py lives in Contents/Resources.\n"
            "Do not fall back to the project .venv — that CPython cannot host pyuno.\n"
        )
        return 1

    # Tip: keep Windows paths short. The OXT carries tests/ paths over 100 chars, and
    # unopkg fails ("Error while adding") once the unpacked path passes MAX_PATH (260).
    root = Path(tempfile.mkdtemp(prefix="wa-" if sys.platform == "win32" else "writeragent-release-"))
    seed_dir = Path(str(root) + ".seed")
    home = seed_dir / ("h" if sys.platform == "win32" else "home")
    seed_dir.mkdir(parents=True, exist_ok=True)
    home.mkdir(parents=True, exist_ok=True)

    if sys.platform == "darwin":
        profile = home / "Library" / "Application Support" / "LibreOffice" / "4"
    elif sys.platform == "win32":
        profile = home / "LibreOffice" / "4"
    else:
        profile = home / ".config" / "libreoffice" / "4"

    try:
        build_script = str(PROJECT_ROOT / "scripts" / "build_oxt.py")
        oxt_path = seed_dir / "WriterAgent.oxt"

        proc = subprocess.run(
            [sys.executable, build_script, "--strip", "--bundle-dir", str(root), "--skip-zip"],
            check=False,
        )
        if proc.returncode != 0:
            return proc.returncode

        proc = subprocess.run(
            [sys.executable, build_script, "--repack", "--bundle-dir", str(root), "--output", str(oxt_path)],
            check=False,
        )
        if proc.returncode != 0:
            return proc.returncode

        try:
            lo_profile.seed(oxt_path, profile)
        except (RuntimeError, ValueError) as exc:
            sys.stderr.write(f"error: {exc}\n")
            return 1

        ok_plugin = compileall.compile_dir(str(root / "plugin"), quiet=1, workers=0)
        ok_tests = compileall.compile_dir(str(root / "tests"), quiet=1, workers=0)
        if not (ok_plugin and ok_tests):
            sys.stderr.write("error: compileall failed on stripped bundle\n")
            return 1

        shutil.copy2(PROJECT_ROOT / "pyproject.toml", root / "pyproject.toml")

        pytest_cmd = [sys.executable, "-m", "pytest"]
        if sys.platform == "win32":
            # pyproject sets timeout_method=signal; Windows has no SIGALRM.
            pytest_cmd.append("--timeout-method=thread")
        for ignore in IGNORED_TESTS:
            pytest_cmd.append(f"--ignore={ignore}")
        k_expr = "not " + " and not ".join(DESELECTED_K)
        pytest_cmd.extend(["-k", k_expr, "tests"])

        pytest_env = os.environ.copy()
        pytest_env["PYTHONPATH"] = str(root)
        # Point harness scripts at the real checkout (compute_service, etc.);
        # the stripped tree only has plugin/ + tests/.
        pytest_env["WRITERAGENT_PROJECT_ROOT"] = str(PROJECT_ROOT)
        proc = subprocess.run(pytest_cmd, cwd=str(root), env=pytest_env, check=False)
        if proc.returncode != 0:
            return proc.returncode

        uno_cmd = [lo_python, "-u", "-m", "plugin.testing_runner"]
        uno_env = _make_uno_env(lo_python, root, home=home, profile=profile)
        diag_dir = _add_windows_office_logs(uno_env, seed_dir)
        proc = subprocess.run(uno_cmd, cwd=str(root), env=uno_env, check=False)
        if proc.returncode != 0:
            if diag_dir is not None:
                # Before the finally kill: is soffice still up after the bridge died?
                print("office pids after UNO failure: %s" % (lo_kill.office_pids(None),))
                _print_office_logs(diag_dir)
            return proc.returncode

        return 0
    finally:
        lo_kill.kill(lo_kill.office_pids(None))
        shutil.rmtree(root, ignore_errors=True)
        shutil.rmtree(seed_dir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
