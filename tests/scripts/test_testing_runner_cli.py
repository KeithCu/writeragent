# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import os
import sys
import tempfile
import threading
import types
from pathlib import Path

import pytest

import plugin.testing_runner as tr
from plugin.framework.managed_subprocess import kill_process_tree


@pytest.fixture(autouse=True)
def _reset_office_test_state(monkeypatch, tmp_path: Path):
    office = tr.current_office()
    prev_filters = list(office.options.filters)
    prev_exact = list(office.options.exact_function_names)
    prev_tier = office.options.tier
    prev_dead = office.urp_bridge_dead
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(office, "throwaway_profile_dirs", [])
    office.options.filters = []
    office.options.exact_function_names = []
    office.options.tier = "all"
    office.urp_bridge_dead = False
    office.reset_lifecycle_breadcrumb()
    try:
        yield
    finally:
        office.options.filters = prev_filters
        office.options.exact_function_names = prev_exact
        office.options.tier = prev_tier
        office.urp_bridge_dead = prev_dead
        office.reset_death_signals(clear_proc=True)
        office.reset_lifecycle_breadcrumb()


@pytest.fixture
def _not_a_worktree(monkeypatch) -> None:
    monkeypatch.setattr(tr, "worktree_root", lambda: None)


@pytest.fixture
def _fake_officehelper(monkeypatch, tmp_path: Path) -> types.ModuleType:
    fake_oh = types.ModuleType("officehelper")
    fake_oh.__file__ = str(tmp_path / "officehelper.py")
    monkeypatch.setitem(sys.modules, "officehelper", fake_oh)
    return fake_oh


def _make_module(*, setup=None, **tests) -> types.SimpleNamespace:
    for fn in tests.values():
        fn._is_test = True
    mod = types.SimpleNamespace(**tests)
    if setup is not None:
        setup._is_setup = True
        mod._setup = setup
    return mod


def _soffice_name() -> str:
    """Windows LO ships ``soffice.exe`` next to officehelper; POSIX is ``soffice``."""
    return "soffice.exe" if sys.platform.startswith("win") else "soffice"


def _touch_soffice_next_to_helper(tmp_path: Path, *, name: str | None = None) -> Path:
    binary = tmp_path / (name or _soffice_name())
    binary.write_text("", encoding="utf-8")
    return binary


def test_soffice_bootstrap_command_seeds_throwaway(
    monkeypatch, tmp_path: Path, _fake_officehelper
) -> None:
    seeded: list[Path] = []
    monkeypatch.setattr(tr.current_office().options, "use_user_profile", False)
    monkeypatch.setattr(tr, "_seed_throwaway_profile", seeded.append)
    soffice = _touch_soffice_next_to_helper(tmp_path)
    cmd, accept = tr._soffice_bootstrap_command()
    assert accept == [a[len("--accept=") :] for a in cmd if a.startswith("--accept=")][0]
    assert isinstance(cmd, list)
    assert cmd[0] == str(soffice)
    assert " " not in cmd[0]
    assert "--headless" in cmd
    assert any(a.startswith("-env:UserInstallation=") for a in cmd)
    assert any(a.startswith("--accept=pipe,name=") for a in cmd)
    assert "--nologo" in cmd
    assert "--nodefault" in cmd
    assert len(seeded) == 1
    assert seeded[0].name.startswith("writeragent-lo-test-profile-")


def test_soffice_bootstrap_command_github_actions_requires_user_oxt(
    monkeypatch, tmp_path: Path, _fake_officehelper, _not_a_worktree
) -> None:
    monkeypatch.setattr(tr.current_office().options, "use_user_profile", False)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setattr(tr, "_libreoffice_user_lock_path", lambda: tmp_path / ".lock")
    _touch_soffice_next_to_helper(tmp_path)
    try:
        tr._soffice_bootstrap_command()
    except RuntimeError as exc:
        assert "register-built-oxt" in str(exc)
    else:
        raise AssertionError("expected RuntimeError when GitHub Actions has no user OXT")


def test_soffice_bootstrap_command_seeds_throwaway_win32_exe(
    monkeypatch, tmp_path: Path, _fake_officehelper
) -> None:
    """GHA 33749075233: Windows lookup is soffice.exe; a bare ``soffice`` is ignored."""
    seeded: list[Path] = []
    monkeypatch.setattr(tr.current_office().options, "use_user_profile", False)
    monkeypatch.setattr(tr, "_seed_throwaway_profile", seeded.append)
    monkeypatch.setattr(tr.sys, "platform", "win32")
    soffice = _touch_soffice_next_to_helper(tmp_path, name="soffice.exe")
    cmd, accept = tr._soffice_bootstrap_command()
    assert accept == [a[len("--accept=") :] for a in cmd if a.startswith("--accept=")][0]
    assert cmd[0] == str(soffice)
    assert "soffice.exe" in cmd[0]
    assert "--headless" in cmd
    assert any(a.startswith("--accept=pipe,name=") for a in cmd)
    assert len(seeded) == 1


def test_soffice_bootstrap_command_uses_resolve_when_not_beside_helper(
    monkeypatch, tmp_path: Path
) -> None:
    """macOS: officehelper is in Contents/Resources, soffice in Contents/MacOS."""
    seeded: list[Path] = []
    found = tmp_path / "MacOS" / "soffice"
    found.parent.mkdir()
    found.write_text("", encoding="utf-8")
    monkeypatch.setattr(tr.current_office().options, "use_user_profile", False)
    monkeypatch.setattr(tr, "_seed_throwaway_profile", seeded.append)
    monkeypatch.setattr(tr, "_resolve_soffice_bin", lambda: found)
    cmd, accept = tr._soffice_bootstrap_command()
    assert accept == [a[len("--accept=") :] for a in cmd if a.startswith("--accept=")][0]
    assert cmd[0] == str(found)
    assert "--headless" in cmd
    assert any(a.startswith("-env:UserInstallation=") for a in cmd)
    assert any(a.startswith("--accept=pipe,name=") for a in cmd)
    assert len(seeded) == 1


def test_soffice_bootstrap_command_argv0_is_bare_path(
    monkeypatch, tmp_path: Path, _fake_officehelper
) -> None:
    """Current officehelper Popen([sOffice, ...]) — argv[0] must be path-only."""
    monkeypatch.setattr(tr.current_office().options, "use_user_profile", False)
    monkeypatch.setattr(tr, "_seed_throwaway_profile", lambda _p: None)
    soffice = _touch_soffice_next_to_helper(tmp_path)
    cmd, accept = tr._soffice_bootstrap_command()
    assert accept == [a[len("--accept=") :] for a in cmd if a.startswith("--accept=")][0]
    assert cmd[0] == str(soffice)
    assert not any(flag in cmd[0] for flag in ("--headless", "-env:", "--accept"))


def test_main_returns_1_when_bootstrap_raises(monkeypatch, _fake_officehelper) -> None:
    """Silent SKIP hid broken soffice= command strings on rolling LibreOffice."""
    monkeypatch.setattr(tr, "_ensure_libreoffice_python_path", lambda: None)
    monkeypatch.setattr(tr, "_parse_cli_args", lambda _argv: [])

    def boom():
        raise RuntimeError("simulated bootstrap fail")

    monkeypatch.setattr(tr, "_bootstrap_office", boom)
    assert tr.main() == 1


def test_on_github_actions_reads_env(monkeypatch) -> None:
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    assert tr.on_github_actions() is False
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    assert tr.on_github_actions() is True
    monkeypatch.setenv("GITHUB_ACTIONS", "1")
    assert tr.on_github_actions() is False


def test_writeragent_oxt_in_uno_packages(monkeypatch, tmp_path: Path, _not_a_worktree) -> None:
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    empty_profile = tmp_path / "empty_profile"
    (empty_profile / "user" / "uno_packages").mkdir(parents=True)
    monkeypatch.setattr(tr, "_libreoffice_user_lock_path", lambda: empty_profile / ".lock")
    dest_empty = tmp_path / "throwaway_empty"
    tr._seed_throwaway_profile(dest_empty)
    assert not (dest_empty / "user" / "uno_packages").exists()

    packed_profile = tmp_path / "packed_profile"
    packed = packed_profile / "user" / "uno_packages" / "cache" / "uno_packages" / "lu1.tmp_" / "WriterAgent.oxt"
    packed.mkdir(parents=True)
    (packed / "plugin").mkdir()
    monkeypatch.setattr(tr, "_libreoffice_user_lock_path", lambda: packed_profile / ".lock")
    dest_packed = tmp_path / "throwaway_packed"
    tr._seed_throwaway_profile(dest_packed)
    assert (dest_packed / "user" / "uno_packages" / "cache" / "uno_packages" / "lu1.tmp_" / "WriterAgent.oxt").exists()


def test_seed_throwaway_copies_user_uno_packages(monkeypatch, tmp_path: Path, _not_a_worktree) -> None:
    src = tmp_path / "user-profile" / "user" / "uno_packages"
    oxt = src / "cache" / "uno_packages" / "lu9.tmp_" / "WriterAgent.oxt"
    oxt.mkdir(parents=True)
    (oxt / "addin.py").write_text("ok", encoding="utf-8")
    monkeypatch.setattr(tr, "_libreoffice_user_lock_path", lambda: tmp_path / "user-profile" / ".lock")
    dest_root = tmp_path / "throwaway"
    tr._seed_throwaway_profile(dest_root)
    copied = dest_root / "user" / "uno_packages" / "cache" / "uno_packages" / "lu9.tmp_" / "WriterAgent.oxt" / "addin.py"
    assert copied.read_text(encoding="utf-8") == "ok"
    seeded_cfg = dest_root / "user" / "config" / "writeragent.json"
    seeded_text = seeded_cfg.read_text(encoding="utf-8")
    assert '"scripting.python_session_mode": "shared"' in seeded_text
    # Checkout .venv seed made leftover Shared Isolated (33751116865 / 33752809831).
    assert "python_venv_path" not in seeded_text


def test_seed_throwaway_missing_oxt_raises_on_github_actions(monkeypatch, tmp_path: Path, _not_a_worktree) -> None:
    monkeypatch.setattr(tr, "_libreoffice_user_lock_path", lambda: tmp_path / "missing" / ".lock")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    try:
        tr._seed_throwaway_profile(tmp_path / "throwaway")
    except RuntimeError as exc:
        assert "register-built-oxt" in str(exc)
    else:
        raise AssertionError("expected RuntimeError on GitHub Actions without user OXT")


def test_seed_throwaway_missing_oxt_is_noop_locally(monkeypatch, tmp_path: Path, _not_a_worktree) -> None:
    monkeypatch.setattr(tr, "_libreoffice_user_lock_path", lambda: tmp_path / "missing" / ".lock")
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    tr._seed_throwaway_profile(tmp_path / "throwaway")
    assert not (tmp_path / "throwaway" / "user" / "uno_packages").exists()


def test_worktree_root_is_a_git_file_checkout(monkeypatch, tmp_path: Path) -> None:
    fake_runner = tmp_path / "repo" / "plugin" / "testing_runner.py"
    fake_runner.parent.mkdir(parents=True)
    fake_runner.write_text("", encoding="utf-8")
    monkeypatch.setattr(tr, "__file__", str(fake_runner))

    assert tr.worktree_root() is None

    (tmp_path / "repo" / ".git").mkdir()
    assert tr.worktree_root() is None

    (tmp_path / "repo" / ".git").rmdir()
    (tmp_path / "repo" / ".git").write_text("gitdir: /elsewhere\n", encoding="utf-8")
    assert tr.worktree_root() == tmp_path / "repo"


def test_seed_in_worktree_never_uses_user_oxt(monkeypatch, tmp_path: Path) -> None:
    user_oxt = tmp_path / "user-profile" / "user" / "uno_packages" / "cache" / "uno_packages" / "lu1.tmp_" / "WriterAgent.oxt"
    user_oxt.mkdir(parents=True)
    (user_oxt / "addin.py").write_text("stale", encoding="utf-8")
    monkeypatch.setattr(tr, "_libreoffice_user_lock_path", lambda: tmp_path / "user-profile" / ".lock")

    tree = tmp_path / "worktree"
    tree.mkdir()
    monkeypatch.setattr(tr, "worktree_root", lambda: tree)
    monkeypatch.setenv("PYTHONPATH", "/some/stale/path")

    office = tr.current_office()
    first_profile = tmp_path / "throwaway-1"
    second_profile = tmp_path / "throwaway-2"
    first_profile.mkdir()
    second_profile.mkdir()
    office.throwaway_profile_dirs.append(first_profile)

    calls: list[tuple[list[str], object]] = []

    def fake_run(cmd: list[str], **kwargs: object) -> tr.subprocess.CompletedProcess[str]:
        calls.append((cmd, kwargs.get("env")))
        seed_dir = Path(cmd[cmd.index("--profile") + 1])
        oxt_dir = seed_dir / "user" / "uno_packages" / "cache" / "uno_packages" / "lu2.tmp_" / "WriterAgent.oxt"
        oxt_dir.mkdir(parents=True)
        (oxt_dir / "addin.py").write_text("branch", encoding="utf-8")
        return tr.subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(tr.subprocess, "run", fake_run)

    tr._seed_throwaway_profile(first_profile)
    copied = first_profile / "user" / "uno_packages" / "cache" / "uno_packages" / "lu2.tmp_" / "WriterAgent.oxt" / "addin.py"
    assert copied.read_text(encoding="utf-8") == "branch"
    assert not list(first_profile.rglob("lu1.tmp_"))
    cfg = first_profile / "user" / "config" / "writeragent.json"
    assert '"scripting.python_session_mode": "shared"' in cfg.read_text(encoding="utf-8")

    # Seeding a second profile reuses the cached worktree-seed without rebuilding.
    tr._seed_throwaway_profile(second_profile)
    assert len(calls) == 1
    cmd, env = calls[0]
    expected_py = tree / (".venv/Scripts/python.exe" if sys.platform.startswith("win") else ".venv/bin/python")
    assert cmd[0] == str(expected_py)
    assert "seed-tree" in cmd
    assert cmd[cmd.index("--tree") + 1] == str(tree)
    assert isinstance(env, dict) and "PYTHONPATH" not in env
    copied2 = second_profile / "user" / "uno_packages" / "cache" / "uno_packages" / "lu2.tmp_" / "WriterAgent.oxt" / "addin.py"
    assert copied2.read_text(encoding="utf-8") == "branch"


def test_seed_in_worktree_build_failure_raises(monkeypatch, tmp_path: Path) -> None:
    user_oxt = tmp_path / "user-profile" / "user" / "uno_packages" / "cache" / "uno_packages" / "lu1.tmp_" / "WriterAgent.oxt"
    user_oxt.mkdir(parents=True)
    (user_oxt / "addin.py").write_text("stale", encoding="utf-8")
    monkeypatch.setattr(tr, "_libreoffice_user_lock_path", lambda: tmp_path / "user-profile" / ".lock")

    tree = tmp_path / "worktree"
    tree.mkdir()
    monkeypatch.setattr(tr, "worktree_root", lambda: tree)

    profile = tmp_path / "throwaway"
    profile.mkdir()
    tr.current_office().throwaway_profile_dirs.append(profile)

    monkeypatch.setattr(
        tr.subprocess,
        "run",
        lambda cmd, **kwargs: tr.subprocess.CompletedProcess(cmd, 2, stdout="bad syntax\n", stderr="err\n"),
    )

    with pytest.raises(RuntimeError, match="bad syntax"):
        tr._seed_throwaway_profile(profile)
    assert not (profile / "user" / "uno_packages").exists()


def test_parse_cli_user_profile_sets_flags(monkeypatch) -> None:
    monkeypatch.setattr(tr.current_office().options, "use_user_profile", False)
    monkeypatch.setattr(tr.current_office().options, "show_window", False)
    monkeypatch.delenv("WRITERAGENT_UNO_USER_PROFILE", raising=False)
    rest = tr._parse_cli_args(["--user-profile", "tests/chatbot/test_mock_llm_sidebar_uno.py"])
    assert tr.current_office().options.use_user_profile is True
    assert tr.current_office().options.show_window is True
    assert rest == ["tests/chatbot/test_mock_llm_sidebar_uno.py"]
    assert os.environ.get("WRITERAGENT_UNO_USER_PROFILE") == "1"


def test_main_prints_officehelper_importerror_detail(monkeypatch, capsys) -> None:
    """CI 33708366478 swallowed the real ImportError (often nested ``import uno``)."""
    import builtins

    real_import = builtins.__import__

    def fake_import(name: str, *args: object, **kwargs: object):
        if name == "officehelper":
            raise ImportError("simulated missing uno")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    monkeypatch.setattr(tr, "_ensure_libreoffice_python_path", lambda: None)
    assert tr.main() == 1
    out = capsys.readouterr().out
    assert "officehelper module is not available" in out
    assert "simulated missing uno" in out


def test_child_env_without_runner_python_strips(monkeypatch) -> None:
    monkeypatch.setenv("PYTHONPATH", "/checkout")
    monkeypatch.setenv("__PYVENV_LAUNCHER__", "/venv/bin/python")
    env, _removed = tr._child_env_without_runner_python()
    assert "PYTHONPATH" not in env
    assert "__PYVENV_LAUNCHER__" not in env
    # Parent os.environ is unchanged (strip is only for the soffice child).
    assert os.environ.get("PYTHONPATH") == "/checkout"


def test_child_env_without_runner_python_strips_venv_bin(monkeypatch, tmp_path: Path) -> None:
    """A venv bin on PATH makes system LibreOffice's pythonloader miss uno.py."""
    venv = tmp_path / ".venv"
    bindir = venv / "bin"
    bindir.mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text("include-system-site-packages = false\n", encoding="utf-8")
    normal = tmp_path / "usr" / "bin"
    normal.mkdir(parents=True)
    monkeypatch.setenv("PATH", os.pathsep.join([str(bindir), str(normal)]))
    monkeypatch.setenv("PYTHONPATH", "/checkout")
    monkeypatch.setenv("PYTHONHOME", "/opt/py")
    monkeypatch.setenv("VIRTUAL_ENV", str(venv))
    monkeypatch.setenv("__PYVENV_LAUNCHER__", str(bindir / "python"))
    env, removed = tr._child_env_without_runner_python()
    assert removed == [str(bindir)]
    assert env["PATH"].split(os.pathsep) == [str(normal)]
    assert "PYTHONPATH" not in env
    assert "PYTHONHOME" not in env
    assert "VIRTUAL_ENV" not in env
    assert "__PYVENV_LAUNCHER__" not in env
    assert os.environ["PATH"].split(os.pathsep)[0] == str(bindir)


def test_progress_stripped_venv_path_names_removed_dir(capsys: pytest.CaptureFixture[str]) -> None:
    """The bootstrap line is how an operator sees that a venv bin left PATH."""
    tr._progress_stripped_venv_path([])
    assert capsys.readouterr().err == ""
    tr._progress_stripped_venv_path(["/tmp/x/.venv/bin", "/opt/other/.venv/bin"])
    err = capsys.readouterr().err
    assert err == (
        "BOOTSTRAP stripped venv dir from PATH: /tmp/x/.venv/bin, /opt/other/.venv/bin "
        "(system LibreOffice python would fail to import uno)\n"
    )


def test_is_uno_bridge_disposed() -> None:
    assert tr._is_uno_bridge_disposed(RuntimeError("Binary URP bridge disposed during call"))
    assert tr._is_uno_bridge_disposed(RuntimeError("Binary URP bridge already disposed"))
    assert not tr._is_uno_bridge_disposed(RuntimeError("no desktop"))


def test_closed_document_is_not_a_dead_bridge() -> None:
    from com.sun.star.lang import DisposedException

    assert tr._is_uno_bridge_disposed(DisposedException("Binary URP bridge already disposed", None))
    assert not tr._is_uno_bridge_disposed(DisposedException("SwXTextDocument not valid", None))
    assert not tr._is_uno_bridge_disposed(DisposedException("", None))


def test_parse_cli_repeat_and_soak_env(monkeypatch) -> None:
    monkeypatch.setattr(tr.current_office().options, "use_user_profile", False)
    monkeypatch.setattr(tr.current_office().options, "show_window", False)
    monkeypatch.delenv("WRITERAGENT_UNO_USER_PROFILE", raising=False)
    monkeypatch.delenv("WRITERAGENT_UNO_SOAK", raising=False)
    rest = tr._parse_cli_args(["--repeat", "7", "test_draw_uno"])
    assert rest == ["test_draw_uno"]
    assert tr.current_office().options.soak_repeat == 7

    rest = tr._parse_cli_args(["--repeat=3", "test_get_draw_tree"])
    assert rest == ["test_get_draw_tree"]
    assert tr.current_office().options.soak_repeat == 3

    monkeypatch.setenv("WRITERAGENT_UNO_SOAK", "11")
    rest = tr._parse_cli_args(["test_draw_uno"])
    assert rest == ["test_draw_uno"]
    assert tr.current_office().options.soak_repeat == 11

    rest = tr._parse_cli_args(["--repeat", "2", "test_draw_uno"])
    assert tr.current_office().options.soak_repeat == 2

    # K160 moved CLI parsing to argparse: a non-integer --repeat is a usage error.
    with pytest.raises(SystemExit):
        tr._parse_cli_args(["--repeat", "nope", "test_draw_uno"])

    rest = tr._parse_cli_args(["--pair", "tree-math", "--repeat", "4"])
    assert rest == ["test_get_draw_tree", "test_insert_math_draw"]
    assert tr.current_office().options.soak_repeat == 4
    rest = tr._parse_cli_args(["--pair=dup-move"])
    assert rest == [
        "test_duplicate_slide_copies_shapes",
        "test_duplicate_rename_move_slide",
    ]
    assert tr.current_office().options.exact_function_names == [
        "test_duplicate_slide_copies_shapes",
        "test_duplicate_rename_move_slide",
    ]
    rest = tr._parse_cli_args(["--pair", "tree-math"])
    assert rest == ["test_get_draw_tree", "test_insert_math_draw"]
    assert tr.current_office().options.exact_function_names == ["test_get_draw_tree", "test_insert_math_draw"]
    assert "test_get_draw_tree_marks_blank_and_label_hint" not in tr.current_office().options.exact_function_names


def test_run_module_suite_pair_exact_skips_draw_tree_prefix_bleed() -> None:
    """--pair tree-math must not run test_get_draw_tree_marks_blank_and_label_hint."""
    tr.current_office().options.exact_function_names = ["test_get_draw_tree", "test_insert_math_draw"]
    ran: list[str] = []

    def test_get_draw_tree(ctx=None):
        ran.append("tree")

    def test_get_draw_tree_marks_blank_and_label_hint(ctx=None):
        ran.append("blank")

    def test_insert_math_draw(ctx=None):
        ran.append("math")

    module = _make_module(
        test_get_draw_tree=test_get_draw_tree,
        test_get_draw_tree_marks_blank_and_label_hint=test_get_draw_tree_marks_blank_and_label_hint,
        test_insert_math_draw=test_insert_math_draw,
    )

    passed, failed, _suite_log = tr.run_module_suite(object(), module, "draw.pair")
    assert ran == ["tree", "math"]
    assert passed == 2
    assert failed == 0


def test_run_module_suite_fails_ok_test_on_application_error() -> None:
    """Harness attribution: TEST returned OK but SalAbort already printed."""
    tr.current_office().reset_death_signals(clear_proc=True)
    ran: list[str] = []

    def test_ok(ctx=None):
        ran.append("ok")
        print(tr._APPLICATION_ERROR_MARKER, file=sys.stderr)

    def test_second(ctx=None):
        ran.append("second")

    module = _make_module(test_ok=test_ok, test_second=test_second)

    passed, failed, suite_log = tr.run_module_suite(object(), module, "draw.salabort")
    assert ran == ["ok"]
    assert passed == 0
    assert failed == 1
    assert tr._office.urp_bridge_dead is True
    assert any("Unspecified Application Error" in line for line in suite_log)


def test_run_module_suite_fail_names_previous_test(monkeypatch) -> None:
    """URP dispose on the second test must record previous=<first> result=OK."""
    monkeypatch.setattr(tr, "_soffice_pids", lambda: "99")

    def test_ok(ctx=None):
        return None

    def test_victim(ctx=None):
        raise RuntimeError("Binary URP bridge disposed during call")

    module = _make_module(test_ok=test_ok, test_victim=test_victim)

    passed, failed, suite_log = tr.run_module_suite(object(), module, "draw.crumb")
    assert passed == 1
    assert failed == 1
    assert any("LIFECYCLE" in line and "previous=draw.crumb.test_ok" in line for line in suite_log)


def test_run_module_suite_fails_ok_test_when_bridge_dies_after_return(monkeypatch) -> None:
    """Harness attribution: TEST returned OK but getServiceManager is already disposed.

    Runner does not own soffice (menu run), so the run stops.
    """
    monkeypatch.setattr(tr.current_office(), "soffice_proc", None)
    ran: list[str] = []

    class _Ctx:
        dead = False

        def getServiceManager(self) -> object:
            if self.dead:
                raise RuntimeError("Binary URP bridge disposed during call")
            return object()

    def test_ok(ctx=None):
        ran.append("ok")
        ctx.dead = True

    def test_second(ctx=None):
        ran.append("second")

    module = _make_module(test_ok=test_ok, test_second=test_second)

    ctx = _Ctx()
    passed, failed, suite_log = tr.run_module_suite(ctx, module, "draw.teardown")
    assert ran == ["ok"]
    assert passed == 0
    assert failed == 1
    assert tr._office.urp_bridge_dead is True
    assert any("office dead after TEST returned" in line for line in suite_log)


def test_run_module_suite_stops_after_urp_dispose(monkeypatch) -> None:
    """Runner does not own soffice (menu run), so the run stops."""
    monkeypatch.setattr(tr.current_office(), "soffice_proc", None)
    ran: list[str] = []

    def test_first(ctx=None):
        ran.append("first")
        raise RuntimeError("Binary URP bridge disposed during call")

    def test_second(ctx=None):
        ran.append("second")

    module = _make_module(test_first=test_first, test_second=test_second)

    passed, failed, suite_log = tr.run_module_suite(object(), module, "fake.urp")
    assert ran == ["first"]
    assert passed == 0
    assert failed == 1
    assert tr._office.urp_bridge_dead is True
    assert any("ABORT" in line or "disposed" in line.lower() for line in suite_log)


def test_user_profile_child_env_disables_uno_thread_guard(monkeypatch) -> None:
    monkeypatch.setenv("PYTHONPATH", "/checkout")
    env, _removed = tr._child_env_without_runner_python(uno_thread_guard=False)
    assert "PYTHONPATH" not in env
    assert env.get("WRITERAGENT_UNO_THREAD_GUARD") == "0"


def test_parse_cli_default_is_headless_suite(monkeypatch) -> None:
    monkeypatch.setattr(tr.current_office().options, "use_user_profile", False)
    monkeypatch.setattr(tr.current_office().options, "show_window", False)
    monkeypatch.delenv("WRITERAGENT_UNO_USER_PROFILE", raising=False)
    monkeypatch.delenv("WRITERAGENT_UNO_TIER", raising=False)
    rest = tr._parse_cli_args(["--visible", "test_charts_uno"])
    assert tr.current_office().options.use_user_profile is False
    assert tr.current_office().options.show_window is True
    assert tr.current_office().options.tier == "all"
    assert rest == ["test_charts_uno"]


def test_parse_cli_tier_reads_env_and_cli_overrides_env(monkeypatch) -> None:
    monkeypatch.setenv("WRITERAGENT_UNO_TIER", "pr")
    tr._parse_cli_args(["test_charts_uno"])
    assert tr.current_office().options.tier == "pr"

    tr._parse_cli_args(["--tier", "nightly", "test_charts_uno"])
    assert tr.current_office().options.tier == "nightly"

    monkeypatch.setenv("WRITERAGENT_UNO_TIER", "invalid")
    with pytest.raises(SystemExit) as exc:
        tr._parse_cli_args(["test_charts_uno"])
    assert exc.value.code == 2


def test_user_profile_soffice_argv_skips_nodefault_and_restore() -> None:
    argv = tr._user_profile_soffice_argv(Path("/usr/bin/soffice"), "socket,host=127.0.0.1,port=9;urp;")
    assert "--norestore" in argv
    assert "--writer" in argv
    assert "--nologo" in argv
    assert "--nodefault" not in argv
    assert any(a.startswith("--accept=socket") for a in argv)


def test_run_module_suite_arms_timeout_watchdog_for_every_test(monkeypatch) -> None:
    """Every native test arms a watchdog and disarms it before the next test arms."""
    disarmed: list[bool] = []
    bodies: list[str] = []

    class _FakeWatchdog:
        seconds = 30

        def __init__(self) -> None:
            assert all(disarmed), "previous watchdog was not disarmed before arming next"
            self._idx = len(disarmed)
            disarmed.append(False)

        def disarm(self) -> bool:
            disarmed[self._idx] = True
            return False

    monkeypatch.setattr(tr, "_arm_native_test_watchdog", lambda *_args: _FakeWatchdog())

    def test_insert_cell_html(ctx=None):
        bodies.append("body")

    def test_other(ctx=None):
        bodies.append("other")

    module = _make_module(test_insert_cell_html=test_insert_cell_html, test_other=test_other)
    passed, failed, _suite_log = tr.run_module_suite(object(), module, "fake.html")
    assert passed == 2
    assert failed == 0
    assert bodies == ["body", "other"]
    assert disarmed == [True, True]


def test_native_test_timeout_sec_reads_env(monkeypatch) -> None:
    monkeypatch.delenv("WRITERAGENT_UNO_TEST_TIMEOUT", raising=False)
    assert tr._native_test_timeout_sec() == 30
    monkeypatch.setenv("WRITERAGENT_UNO_TEST_TIMEOUT", "15")
    assert tr._native_test_timeout_sec() == 15
    monkeypatch.setenv("WRITERAGENT_UNO_TEST_TIMEOUT", "2")
    assert tr._native_test_timeout_sec() == 5


def test_run_module_suite_disarms_hang_dump_on_fail(monkeypatch) -> None:
    watchdogs: list[_FakeWatchdog] = []

    class _FakeWatchdog:
        seconds = 30

        def __init__(self) -> None:
            self.disarmed = False
            watchdogs.append(self)

        def disarm(self) -> bool:
            self.disarmed = True
            return False

    monkeypatch.setattr(tr, "_arm_native_test_watchdog", lambda *_args: _FakeWatchdog())

    def test_insert_cell_html(ctx=None):
        raise AssertionError("boom")

    module = _make_module(test_insert_cell_html=test_insert_cell_html)
    passed, failed, _suite_log = tr.run_module_suite(object(), module, "fake.html")
    assert passed == 0
    assert failed == 1
    assert len(watchdogs) == 1
    assert watchdogs[0].disarmed is True


def test_run_module_suite_timeout_recycles_office_and_runs_rest_of_suite(monkeypatch) -> None:
    killed = threading.Event()
    second_ctx: list[object] = []
    recycled: list[str] = []
    office = tr.current_office()
    new_ctx = object()
    monkeypatch.setattr(tr, "_native_test_timeout_sec", lambda *_args: 0.2)
    monkeypatch.setattr(tr, "_NATIVE_TEST_KILL_GRACE_SEC", 5)
    monkeypatch.setattr(tr, "kill_process_tree", lambda _proc: killed.set())
    monkeypatch.setattr(office, "soffice_proc", types.SimpleNamespace(poll=lambda: None, pid=123))
    monkeypatch.setattr(office, "urp_bridge_dead", False)
    office.consume_recycle_request()

    def fake_recycle(_old_ctx, reason):
        recycled.append(reason)
        office.soffice_proc = types.SimpleNamespace(poll=lambda: None, pid=456)
        return new_ctx, None

    monkeypatch.setattr(tr, "_recycle_harness_office", fake_recycle)

    def test_hangs(ctx=None):
        assert killed.wait(timeout=3.0)
        raise RuntimeError("Binary URP bridge disposed during call")

    def test_after(ctx=None):
        second_ctx.append(ctx)

    module = _make_module(test_hangs=test_hangs, test_after=test_after)
    passed, failed, suite_log = tr.run_module_suite(object(), module, "fake.hang")
    assert passed == 1
    assert failed == 1
    assert second_ctx == [new_ctx]
    assert recycled == ["timeout"]
    assert office.suite_live == (new_ctx, None)
    assert office.urp_bridge_dead is False
    assert office.consume_recycle_request() == ""
    assert any("Timeout" in line for line in suite_log)
    assert not any("NOT RUN after timeout" in line for line in suite_log)


def test_run_module_suite_second_timeout_stops_rest_of_suite(monkeypatch) -> None:
    """A second timeout in the same suite stops remaining tests instead of recycling again."""
    killed = [threading.Event(), threading.Event()]
    kill_idx = 0
    after_ran = False
    recycled: list[str] = []
    office = tr.current_office()
    new_ctx = object()
    monkeypatch.setattr(tr, "_native_test_timeout_sec", lambda *_args: 0.2)
    monkeypatch.setattr(tr, "_NATIVE_TEST_KILL_GRACE_SEC", 5)
    monkeypatch.setattr(office, "soffice_proc", types.SimpleNamespace(poll=lambda: None, pid=123))
    monkeypatch.setattr(office, "urp_bridge_dead", False)
    office.consume_recycle_request()

    def fake_kill(_proc: object) -> None:
        nonlocal kill_idx
        killed[kill_idx].set()
        kill_idx += 1

    monkeypatch.setattr(tr, "kill_process_tree", fake_kill)

    def fake_recycle(_old_ctx, reason):
        recycled.append(reason)
        office.soffice_proc = types.SimpleNamespace(poll=lambda: None, pid=456)
        return new_ctx, None

    monkeypatch.setattr(tr, "_recycle_harness_office", fake_recycle)

    def test_hangs_first(ctx=None):
        assert killed[0].wait(timeout=3.0)
        raise RuntimeError("Binary URP bridge disposed during call")

    def test_hangs_second(ctx=None):
        assert killed[1].wait(timeout=3.0)
        raise RuntimeError("Binary URP bridge disposed during call")

    def test_after(ctx=None):
        nonlocal after_ran
        after_ran = True

    module = _make_module(
        test_hangs_first=test_hangs_first,
        test_hangs_second=test_hangs_second,
        test_after=test_after,
    )
    passed, failed, suite_log = tr.run_module_suite(object(), module, "fake.hang.twice")
    assert passed == 0
    assert failed == 2
    assert after_ran is False
    assert recycled == ["timeout"]
    assert office.consume_recycle_request() == "timeout"
    assert any("NOT RUN after timeout: test_after" in line for line in suite_log)


def test_run_module_suite_timeout_with_setup_skips_rest_of_suite(monkeypatch) -> None:
    killed = threading.Event()
    second_ran = False
    office = tr.current_office()
    monkeypatch.setattr(tr, "_native_test_timeout_sec", lambda *_args: 0.2)
    monkeypatch.setattr(tr, "_NATIVE_TEST_KILL_GRACE_SEC", 5)
    monkeypatch.setattr(tr, "kill_process_tree", lambda _proc: killed.set())
    monkeypatch.setattr(office, "soffice_proc", types.SimpleNamespace(poll=lambda: None, pid=123))
    monkeypatch.setattr(office, "urp_bridge_dead", False)
    office.consume_recycle_request()

    def setup(ctx=None):
        return None

    def test_hangs(ctx=None):
        assert killed.wait(timeout=3.0)
        raise RuntimeError("Binary URP bridge disposed during call")

    def test_after(ctx=None):
        nonlocal second_ran
        second_ran = True

    module = _make_module(setup=setup, test_hangs=test_hangs, test_after=test_after)
    passed, failed, suite_log = tr.run_module_suite(object(), module, "fake.hang.setup")
    assert passed == 0
    assert failed == 1
    assert second_ran is False
    assert office.consume_recycle_request() == "timeout"
    assert any("NOT RUN after timeout: test_after" in line for line in suite_log)


def test_native_test_watchdog_disarmed_in_time_never_stops_office(monkeypatch) -> None:
    kills: list[object] = []
    monkeypatch.setattr(tr, "kill_process_tree", lambda proc: kills.append(proc))
    monkeypatch.setattr(tr.current_office(), "soffice_proc", object())
    watchdog = tr._NativeTestWatchdog("fake.fast", 5)
    assert watchdog.disarm() is False
    assert kills == []


def test_run_module_suite_post_return_probe_timeout_recycles_office(monkeypatch) -> None:
    killed = threading.Event()
    office = tr.current_office()
    monkeypatch.setattr(tr, "_native_test_timeout_sec", lambda *_args: 0.2)
    monkeypatch.setattr(tr, "_NATIVE_TEST_KILL_GRACE_SEC", 5)
    monkeypatch.setattr(tr, "kill_process_tree", lambda _proc: killed.set())
    monkeypatch.setattr(office, "soffice_proc", types.SimpleNamespace(poll=lambda: None, pid=123))
    monkeypatch.setattr(office, "urp_bridge_dead", False)
    office.consume_recycle_request()

    probe_calls = 0

    def fake_collect_post_test_death(_ctx):
        nonlocal probe_calls
        probe_calls += 1
        if probe_calls == 1:
            return None
        assert killed.wait(timeout=3.0)
        raise RuntimeError("Binary URP bridge disposed during call")

    monkeypatch.setattr(tr, "collect_post_test_death", fake_collect_post_test_death)

    def test_fast_body(ctx=None):
        pass

    module = _make_module(test_fast_body=test_fast_body)
    passed, failed, suite_log = tr.run_module_suite(object(), module, "fake.post")
    assert passed == 0
    assert failed == 1
    assert office.urp_bridge_dead is False
    assert office.consume_recycle_request() == "timeout"
    assert any("Timeout" in line and "soffice stopped; office recycled" in line for line in suite_log)


def test_run_module_suite_timeout_without_managed_soffice_skips_recycle(monkeypatch) -> None:
    office = tr.current_office()
    monkeypatch.setattr(tr, "_native_test_timeout_sec", lambda *_args: 0.1)
    monkeypatch.setattr(tr, "_NATIVE_TEST_KILL_GRACE_SEC", 5)
    monkeypatch.setattr(office, "soffice_proc", None)
    monkeypatch.setattr(office, "urp_bridge_dead", False)
    office.consume_recycle_request()

    def test_slow_inproc(ctx=None):
        threading.Event().wait(0.25)

    module = _make_module(test_slow_inproc=test_slow_inproc)
    passed, failed, suite_log = tr.run_module_suite(object(), module, "fake.inproc")
    assert passed == 0
    assert failed == 1
    assert office.consume_recycle_request() == ""
    assert any("soffice not managed by this runner; no kill" in line for line in suite_log)


def test_run_module_suite_records_fail_reason() -> None:
    """Failures must be recorded in suite_log with the exception and LIFECYCLE line."""

    def test_boom(ctx=None):
        raise AssertionError("A1 did not become 2.0")

    module = _make_module(test_boom=test_boom)
    passed, failed, suite_log = tr.run_module_suite(object(), module, "fake.boom")
    assert passed == 0
    assert failed == 1
    assert any("A1 did not become 2.0" in line for line in suite_log)
    assert any(line.startswith("LIFECYCLE ") for line in suite_log)


def test_run_module_suite_setup_skip_is_not_a_failure() -> None:
    """Demo/mock suites SkipTest in @setup; that must not abort as failed=1."""
    import unittest

    def _setup(ctx=None):
        raise unittest.SkipTest("demo scenes only run via make demo-video")

    def test_scene1(ctx=None):
        raise AssertionError("should not run")

    module = _make_module(setup=_setup, test_scene1=test_scene1)
    passed, failed, suite_log = tr.run_module_suite(object(), module, "demo.skip")
    assert passed == 0
    assert failed == 0
    assert any("SUITE SKIPPED:" in line for line in suite_log)


def test_soffice_pids_win32_parses_tasklist(monkeypatch) -> None:
    import subprocess

    monkeypatch.setattr(tr.sys, "platform", "win32")
    monkeypatch.setattr(
        subprocess,
        "check_output",
        lambda *_args, **_kwargs: (
            '"soffice.exe","99","Console","1","10 K"\r\n'
            '"soffice.bin","100","Console","1","12 K"\r\n'
            '"notepad.exe","1","Console","1","1 K"\r\n'
        ),
    )
    assert tr._soffice_pids() == "99,100"


def test_fail_reason_flattens_and_caps() -> None:
    assert tr._fail_reason(AssertionError("x\ny")) == "AssertionError: x y"
    long_exc = AssertionError("n" * 500)
    out = tr._fail_reason(long_exc)
    assert out.startswith("AssertionError: ")
    assert out.endswith("...")
    assert len(out) == 400


def test_soffice_bin_running_uses_pids_helper(monkeypatch) -> None:
    monkeypatch.setattr(tr, "_soffice_pids", lambda: "18456")
    assert tr._soffice_bin_running() is True
    monkeypatch.setattr(tr, "_soffice_pids", lambda: "-")
    assert tr._soffice_bin_running() is False


def test_clear_stale_user_profile_ipc_globs_os_tempdir(monkeypatch, tmp_path) -> None:
    import glob

    monkeypatch.setattr(tr, "_soffice_bin_running", lambda: False)
    monkeypatch.setattr(tr, "_libreoffice_user_lock_path", lambda: tmp_path / "missing.lock")
    seen: list[str] = []

    def fake_glob(pattern: str) -> list[str]:
        seen.append(pattern)
        return []

    monkeypatch.setattr(glob, "glob", fake_glob)
    tr._clear_stale_user_profile_ipc()
    # Production skips the POSIX OSL_PIPE glob when os.getuid is missing
    # (Windows). The test must not call getuid in the assertion.
    if hasattr(os, "getuid"):
        assert seen == [
            os.path.join(tempfile.gettempdir(), "OSL_PIPE_%s_*" % os.getuid())
        ]
    else:
        assert seen == []


def test_headless_connect_delays_windows_longer(monkeypatch) -> None:
    """Windows headless budget exceeds POSIX."""

    monkeypatch.setattr(tr.sys, "platform", "win32")
    win = tr._headless_connect_delays()
    monkeypatch.setattr(tr.sys, "platform", "linux")
    linux = tr._headless_connect_delays()
    assert sum(win) > sum(linux)


@pytest.fixture
def fake_uno_connection(monkeypatch: pytest.MonkeyPatch) -> types.ModuleType:
    """Stub ``com.sun.star.connection`` so ``_connect_uno_accept`` can import ``NoConnectException``.

    ``setitem`` restores the real (usually absent) modules after the test.
    """
    conn = types.ModuleType("com.sun.star.connection")
    conn.NoConnectException = type("NoConnectException", (Exception,), {})
    for name, mod in (
        ("com", types.ModuleType("com")),
        ("com.sun", types.ModuleType("com.sun")),
        ("com.sun.star", types.ModuleType("com.sun.star")),
        ("com.sun.star.connection", conn),
    ):
        monkeypatch.setitem(sys.modules, name, mod)
    return conn


def test_connect_uno_accept_logs_stderr_tail_on_miss(
    monkeypatch, fake_uno_connection: types.ModuleType
) -> None:
    """Windows UNO bootstrap pipe miss (#709): stderr tail is logged on a failed connect."""
    monkeypatch.setenv("WRITERAGENT_CI_DEBUG", "1")

    class _Proc:
        def poll(self):
            return None

    logs: list[str] = []
    monkeypatch.setattr(tr, "_progress", lambda msg: logs.append(msg))
    monkeypatch.setattr(
        tr,
        "_uno_resolver_for_local_ctx",
        lambda: types.SimpleNamespace(
            resolve=lambda url: (_unused for _unused in ()).throw(
                fake_uno_connection.NoConnectException("pipe miss")
            )
        ),
    )
    monkeypatch.setattr(tr, "_soffice_pids", lambda: "1,2")
    monkeypatch.setattr(tr.current_office(), "office_stderr_tail", lambda: ["prefix warn", "still starting"])
    monkeypatch.setattr(tr.time, "sleep", lambda _d: None)

    try:
        tr._connect_uno_accept(_Proc(), "pipe,name=x;urp;", path_label="headless", delays=(0.1, 0.1))
        raise AssertionError("expected RuntimeError")
    except RuntimeError as exc:
        assert "could not connect" in str(exc)

    joined = "\n".join(logs)
    assert "attempt=1/2" in joined
    assert "connected=False" in joined
    assert "stderr_tail=" in joined
    assert "still starting" in joined


def test_native_test_per_test_timeout(monkeypatch) -> None:
    """@native_test(timeout=N) raises the watchdog floor without shortening env overrides."""

    monkeypatch.delenv("WRITERAGENT_UNO_TEST_TIMEOUT", raising=False)

    @tr.native_test
    def plain(ctx):
        pass

    @tr.native_test(timeout=60)
    def slow(ctx):
        pass

    assert getattr(plain, "_is_test", False) is True
    assert getattr(slow, "_is_test", False) is True
    assert tr._native_test_timeout_sec(getattr(plain, "_timeout_sec", None)) == 30
    assert tr._native_test_timeout_sec(getattr(slow, "_timeout_sec", None)) == 60

    monkeypatch.setenv("WRITERAGENT_UNO_TEST_TIMEOUT", "120")
    assert tr._native_test_timeout_sec(getattr(slow, "_timeout_sec", None)) == 120


def test_run_module_suite_fails_test_that_imports_a_missing_module() -> None:
    """Missing modules (such as pytest under LibreOffice Python) must FAIL, not SKIP."""
    def test_missing_mod(ctx=None):
        raise ModuleNotFoundError("No module named 'pytest'", name="pytest")

    module = _make_module(test_missing_mod=test_missing_mod)
    passed, failed, suite_log = tr.run_module_suite(object(), module, "writer.missing")
    assert (passed, failed) == (0, 1)
    assert any("FAIL (ModuleNotFoundError" in line for line in suite_log), suite_log


def test_clean_exit_stops_office_and_removes_every_profile(
    monkeypatch, tmp_path: Path, _fake_officehelper
) -> None:
    office = tr.current_office()
    monkeypatch.setattr(office.options, "use_user_profile", False)
    monkeypatch.setattr(tr, "_seed_throwaway_profile", lambda _p: None)
    _touch_soffice_next_to_helper(tmp_path)

    tr._soffice_bootstrap_command()
    tr._soffice_bootstrap_command()
    profiles = list(office.throwaway_profile_dirs)
    assert len(profiles) == 2
    assert all(p.is_dir() for p in profiles)

    terminated: list[int] = []

    class _FakeProc:
        def poll(self):
            return None

        def terminate(self) -> None:
            assert all(p.is_dir() for p in profiles)
            terminated.append(1)

        def wait(self, timeout: float | None = None) -> int:
            return 0

    monkeypatch.setattr(office, "soffice_proc", _FakeProc())
    monkeypatch.setattr(tr.os, "_exit", lambda code: (_ for _ in ()).throw(SystemExit(code)))

    with pytest.raises(SystemExit) as exc:
        tr._exit_after_summary(0)

    assert exc.value.code == 0
    assert len(terminated) == 1
    assert all(not p.exists() for p in profiles)
    assert office.throwaway_profile_dir is None


def test_failed_exit_stops_office_and_keeps_profile(
    monkeypatch, tmp_path: Path, _fake_officehelper, capsys
) -> None:
    office = tr.current_office()
    monkeypatch.setattr(office.options, "use_user_profile", False)
    monkeypatch.setattr(tr, "_seed_throwaway_profile", lambda _p: None)
    _touch_soffice_next_to_helper(tmp_path)

    tr._soffice_bootstrap_command()
    profile = office.throwaway_profile_dir
    assert profile is not None and profile.is_dir()

    terminated: list[int] = []

    class _FakeProc:
        def poll(self):
            return None

        def terminate(self) -> None:
            terminated.append(1)

        def wait(self, timeout: float | None = None) -> int:
            return 0

    monkeypatch.setattr(office, "soffice_proc", _FakeProc())

    with pytest.raises(SystemExit) as exc:
        tr._exit_after_summary(1)

    assert exc.value.code == 1
    assert terminated == [1]
    assert profile.is_dir()
    captured = capsys.readouterr()
    assert str(profile) in captured.err


def test_run_main_stops_office_and_keeps_profile_when_main_raises(
    monkeypatch, tmp_path: Path, _fake_officehelper, capsys
) -> None:
    office = tr.current_office()
    monkeypatch.setattr(office.options, "use_user_profile", False)
    monkeypatch.setattr(tr, "_seed_throwaway_profile", lambda _p: None)
    _touch_soffice_next_to_helper(tmp_path)

    tr._soffice_bootstrap_command()
    profile = office.throwaway_profile_dir
    assert profile is not None and profile.is_dir()

    terminated: list[int] = []

    class _FakeProc:
        def poll(self):
            return None

        def terminate(self) -> None:
            terminated.append(1)

        def wait(self, timeout: float | None = None) -> int:
            return 0

    monkeypatch.setattr(office, "soffice_proc", _FakeProc())
    monkeypatch.setattr(tr, "_alias_runner_module", lambda: None)
    monkeypatch.setattr(tr, "main", lambda: (_ for _ in ()).throw(RuntimeError("boom")))

    with pytest.raises(RuntimeError, match="boom"):
        tr._run_main()

    assert terminated == [1]
    assert profile.is_dir()
    captured = capsys.readouterr()
    assert str(profile) in captured.err


def test_exit_leaves_user_profile_office_running(monkeypatch) -> None:
    office = tr.current_office()
    assert office.throwaway_profile_dirs == []
    terminated: list[int] = []

    class _FakeProc:
        def poll(self):
            return None

        def terminate(self) -> None:
            terminated.append(1)

    monkeypatch.setattr(office, "soffice_proc", _FakeProc())
    monkeypatch.setattr(tr.os, "_exit", lambda code: (_ for _ in ()).throw(SystemExit(code)))

    for code in (0, 1):
        with pytest.raises(SystemExit) as exc:
            tr._exit_after_summary(code)
        assert exc.value.code == code
    assert terminated == []


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process-group test")
def test_terminate_kills_the_office_behind_a_stuck_launcher(monkeypatch) -> None:
    import select
    import signal
    import subprocess

    proc = subprocess.Popen(
        ["sh", "-c", 'trap "" TERM; sleep 30 & echo up; wait'],
        stdout=subprocess.PIPE,
        bufsize=0,
        start_new_session=True,
    )
    try:
        assert proc.stdout is not None
        assert proc.stdout.readline() == b"up\n"
        real_wait = proc.wait
        monkeypatch.setattr(proc, "wait", lambda timeout=None: real_wait(timeout=0.3))
        monkeypatch.setattr(tr.current_office(), "soffice_proc", proc)

        tr._terminate_bootstrap_soffice()

        assert real_wait(timeout=5) == -signal.SIGKILL
        ready, _, _ = select.select([proc.stdout], [], [], 5)
        assert ready == [proc.stdout]
        assert proc.stdout.read(1) == b""
    finally:
        # kill_process_tree ignores an already-gone group (ESRCH on Linux, EPERM on macOS when only zombies remain).
        kill_process_tree(proc)
        try:
            proc.wait(timeout=5)
        except Exception:
            pass
        if proc.stdout is not None:
            proc.stdout.close()
