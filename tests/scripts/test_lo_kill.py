# WriterAgent — tests for scripts/lo_kill.py
# Copyright (c) 2026 KeithCu
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Profile-scoped LibreOffice kill: parsing, matching, and real processes we start ourselves."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from scripts import lo_kill, lo_paths

if TYPE_CHECKING:
    from collections.abc import Callable

URL_A = "file:///tmp/profile-a"
URL_B = "file:///tmp/profile-a2"


def _fake(monkeypatch: pytest.MonkeyPatch, procs: list[tuple[int, str, list[str]]]) -> list[int]:
    killed: list[int] = []
    monkeypatch.setattr(lo_kill, "_processes", lambda: procs)
    monkeypatch.setattr(lo_kill, "kill", killed.extend)
    return killed


FAKE = [
    (10, "oosplash", ["/lo/program/oosplash", "--headless", "-env:UserInstallation=" + URL_A]),
    (11, "soffice.bin", ["/lo/program/soffice.bin", "-env:UserInstallation=" + URL_A, "--headless"]),
    (12, "soffice.bin", ["/lo/program/soffice.bin", "-env:UserInstallation=" + URL_B]),
    (13, "soffice.bin", ["/lo/program/soffice.bin", "--writer"]),  # the user's own office
    (14, "python3", ["python3", "-env:UserInstallation=" + URL_A]),  # not LibreOffice
]


def test_profile_matches_exact_url_only(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake(monkeypatch, FAKE)
    assert lo_kill.office_pids(URL_A) == [10, 11]
    assert lo_kill.office_pids(URL_B) == [12]
    assert lo_kill.office_pids(None) == [10, 11, 12, 13]


def test_office_pids_under_matches_only_profiles_inside_parent_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    w1 = tmp_path / "w1"
    w10 = tmp_path / "w10"
    w2 = tmp_path / "w2"
    url_w1_a = lo_paths.profile_url(w1 / "writeragent-lo-test-profile-a")
    url_w1_b = lo_paths.profile_url(w1 / "writeragent-lo-test-profile-b")
    url_w10 = lo_paths.profile_url(w10 / "writeragent-lo-test-profile-a")
    url_w2 = lo_paths.profile_url(w2 / "writeragent-lo-test-profile-a")
    procs = [
        (30, "oosplash", ["/lo/oosplash", "--headless", "-env:UserInstallation=" + url_w1_a]),
        (31, "soffice.bin", ["/lo/soffice.bin", "-env:UserInstallation=" + url_w1_b]),
        (32, "soffice.bin", ["/lo/soffice.bin", "-env:UserInstallation=" + url_w10]),
        (33, "soffice.bin", ["/lo/soffice.bin", "-env:UserInstallation=" + url_w2]),
        (34, "soffice.bin", ["/lo/soffice.bin", "--writer"]),
        (35, "python3", ["python3", "-env:UserInstallation=" + url_w1_a]),
    ]
    _fake(monkeypatch, procs)
    assert lo_kill.office_pids_under(w1) == [30, 31]
    assert lo_kill.office_pids_under(w2) == [33]
    assert lo_kill.office_pids_under(w10) == [32]


def test_main_profile_and_all(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    profile = tmp_path / "p"
    url = lo_paths.profile_url(profile)
    killed = _fake(monkeypatch, [*FAKE, (20, "soffice.bin", ["soffice.bin", "-env:UserInstallation=" + url])])
    assert lo_kill.main(["--profile", str(profile)]) == 0
    assert killed == [20]
    killed.clear()
    assert lo_kill.main(["--all"]) == 0
    assert killed == [10, 11, 12, 13, 20]
    with pytest.raises(SystemExit):
        lo_kill.main([])


def test_main_running_checks_without_killing(monkeypatch: pytest.MonkeyPatch) -> None:
    killed = _fake(monkeypatch, [(20, "soffice", ["/Applications/LibreOffice.app/Contents/MacOS/soffice"])])
    assert lo_kill.main(["--running"]) == 0
    assert killed == []
    killed = _fake(monkeypatch, [(14, "python3", ["python3", "-c", "pass"])])
    assert lo_kill.main(["--running"]) == 1
    assert killed == []


def test_main_all_ignores_permission_error_but_profile_raises(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def deny(_pids: list[int]) -> None:
        raise PermissionError(1, "Operation not permitted")

    profile = tmp_path / "p"
    monkeypatch.setattr(lo_kill, "_processes", lambda: [(20, "soffice.bin", ["soffice.bin", "-env:UserInstallation=" + lo_paths.profile_url(profile)])])
    monkeypatch.setattr(lo_kill, "kill", deny)
    assert lo_kill.main(["--all"]) == 0
    with pytest.raises(PermissionError):
        lo_kill.main(["--profile", str(profile)])


def test_parse_ps() -> None:
    text = "  101 /usr/lib/libreoffice/program/soffice.bin -env:UserInstallation=file:///t/a --headless\n  7 init\nbogus\n"
    assert lo_kill._parse_ps(text) == [(101, "soffice.bin", ["/usr/lib/libreoffice/program/soffice.bin", "-env:UserInstallation=file:///t/a", "--headless"]), (7, "init", ["init"])]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX ps output")
def test_parse_ps_path_with_spaces(tmp_path: Path) -> None:
    prog = tmp_path / "My  LO - dev" / "program"
    prog.mkdir(parents=True)
    soffice = prog / "soffice"
    soffice_bin = prog / "soffice.bin"
    oosplash = prog / "oosplash"
    for path in (soffice, soffice_bin, oosplash):
        path.touch()
    text = "\n".join([
        f"  101 {oosplash}",
        f"  102 {soffice_bin} -env:UserInstallation=file:///t/a%20b --headless",
        f"  103 {soffice} /tmp/doc.odt",
        f"  104 {soffice_bin} report.odt",
        f"  105 {soffice_bin} private:factory/swriter",
        "  201 /usr/bin/vim program/soffice",
        "  202 /bin/bash ./dbg.sh program/soffice --writer",
        f"  203 /usr/bin/python3 {soffice_bin}",
        "  204 /tmp/my soffice dir/python3 -c foo",
    ])
    parsed = lo_kill._parse_ps(text)
    assert parsed[:5] == [
        (101, "oosplash", [str(oosplash)]),
        (102, "soffice.bin", [str(soffice_bin), "-env:UserInstallation=file:///t/a%20b", "--headless"]),
        (103, "soffice", [str(soffice), "/tmp/doc.odt"]),
        (104, "soffice.bin", [str(soffice_bin), "report.odt"]),
        (105, "soffice.bin", [str(soffice_bin), "private:factory/swriter"]),
    ]
    assert [name for _pid, name, _args in parsed[5:]] == ["vim", "bash", "python3", "my"]


def test_parse_cim() -> None:
    text = '4242\tsoffice.bin\t"C:\\Program Files\\LibreOffice\\program\\soffice.bin" "-env:UserInstallation=file:///C:/T/a%20b" --headless\r\n4\tSystem\t\r\n'
    procs = lo_kill._parse_cim(text)
    assert procs[0][:2] == (4242, "soffice.bin")
    assert "-env:UserInstallation=file:///C:/T/a%20b" in procs[0][2]
    assert procs[1] == (4, "System", [])


def _wait_for(pred: Callable[[], bool], timeout: float = 30.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.2)
    return False


def _fake_soffice(tmp_path: Path) -> Path:
    fake = tmp_path / "soffice"
    # macOS framework python3 re-execs into Python.app, so ps would show "Python", not
    # "soffice". Link straight to that inner binary so argv[0] stays our name.
    app_python = os.path.join(sys.base_prefix, "Resources", "Python.app", "Contents", "MacOS", "Python")
    fake.symlink_to(app_python if sys.platform == "darwin" and os.path.isfile(app_python) else os.path.realpath(sys.executable))
    return fake


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlinked stand-in")
def test_kills_only_our_profile_real_processes(tmp_path: Path) -> None:
    """Two stand-in 'soffice' processes on different profiles: only ours dies."""
    fake = _fake_soffice(tmp_path)
    url_a, url_b = lo_paths.profile_url(tmp_path / "a"), lo_paths.profile_url(tmp_path / "a2")
    sleep = "import time; time.sleep(120)"
    ours = subprocess.Popen([str(fake), "-c", sleep, "-env:UserInstallation=" + url_a])
    other = subprocess.Popen([str(fake), "-c", sleep, "-env:UserInstallation=" + url_b])
    try:
        assert _wait_for(lambda: lo_kill.office_pids(url_a) == [ours.pid])
        assert lo_kill.main(["--profile", str(tmp_path / "a")]) == 0
        assert ours.wait(timeout=10) != 0
        assert other.poll() is None
        assert lo_kill.office_pids(url_b) == [other.pid]
    finally:
        for proc in (ours, other):
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=10)


def _pid_running(pid: int) -> bool:
    out = subprocess.run(["ps", "-p", str(pid), "-o", "stat="], capture_output=True, text=True).stdout.strip()
    return bool(out) and not out.startswith("Z")


def _sigkill_if_present(pid_file: Path) -> None:
    if pid_file.is_file():
        text = pid_file.read_text().strip()
        if text.isdigit():
            try:
                os.kill(int(text), signal.SIGKILL)
            except ProcessLookupError:
                pass


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process tree")
def test_kill_stops_descendants_on_posix(tmp_path: Path) -> None:
    """Killing a parent 'soffice' kills its office child but leaves non-office children (including the caller) running."""
    fake = _fake_soffice(tmp_path)
    office_pid_file = tmp_path / "office.pid"
    caller_pid_file = tmp_path / "caller.pid"
    marker = tmp_path / "caller-done"
    caller_script = (
        f"import os, pathlib, sys; "
        f"sys.path.insert(0, {lo_kill.PROJECT_ROOT!r}); "
        f"pathlib.Path({str(caller_pid_file)!r}).write_text(str(os.getpid())); "
        f"from scripts import lo_kill; "
        f"lo_kill.kill([os.getppid()]); "
        f"pathlib.Path({str(marker)!r}).write_text('ok')"
    )
    parent_script = (
        f"import pathlib, subprocess, sys, time; "
        f"a = subprocess.Popen([{str(fake)!r}, '-c', 'import time; time.sleep(120)']); "
        f"pathlib.Path({str(office_pid_file)!r}).write_text(str(a.pid)); "
        f"subprocess.Popen([{sys.executable!r}, '-c', {caller_script!r}]); "
        f"time.sleep(120)"
    )
    parent = subprocess.Popen([str(fake), "-c", parent_script])
    try:
        assert parent.wait(timeout=10) != 0
        assert _wait_for(marker.exists, timeout=10)
        office_pid = int(office_pid_file.read_text().strip())
        assert _wait_for(lambda: not _pid_running(office_pid), timeout=10)
    finally:
        # SIGKILL every process because a broken walk can leave them stuck in SIGSTOP.
        _sigkill_if_present(caller_pid_file)
        _sigkill_if_present(office_pid_file)
        try:
            os.kill(parent.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        parent.wait(timeout=10)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_kill_reaches_every_pid_when_one_is_not_permitted(monkeypatch: pytest.MonkeyPatch) -> None:
    """Another user's office (``--all``) raises, but none of our own stays suspended in SIGSTOP."""
    last_signal: dict[int, int] = {}

    def fake_kill(pid: int, sig: int) -> None:
        if pid == 10:
            raise PermissionError(1, "Operation not permitted")
        last_signal[pid] = sig

    monkeypatch.setattr(os, "kill", fake_kill)
    with pytest.raises(PermissionError):
        lo_kill.kill([9, 11, 10])
    assert last_signal == {9: signal.SIGKILL, 11: signal.SIGKILL}


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_kill_stops_parents_before_scanning_for_children(monkeypatch: pytest.MonkeyPatch) -> None:
    """oosplash must be suspended during the child scan, or it can fork a new soffice.bin that the scan misses."""
    last_signal: dict[int, int] = {}

    def fake_children(pids: list[int]) -> list[int]:
        assert [last_signal.get(pid) for pid in pids] == [signal.SIGSTOP] * len(pids)
        return [12]

    monkeypatch.setattr(os, "kill", last_signal.__setitem__)
    monkeypatch.setattr(lo_kill, "_office_children", fake_children)
    lo_kill.kill([10, 11])
    assert last_signal == dict.fromkeys([10, 11, 12], signal.SIGKILL)


@pytest.mark.integration
@pytest.mark.skipif(lo_paths.find("soffice") is None, reason="LibreOffice not installed")
def test_kills_real_headless_office(tmp_path: Path) -> None:
    """A real headless soffice on a scratch profile and HOME is found by URL and killed."""
    soffice = lo_paths.find("soffice")
    assert soffice is not None
    url = lo_paths.profile_url(tmp_path / "profile")
    env = {**os.environ, "HOME": str(tmp_path / "home"), "XDG_CONFIG_HOME": str(tmp_path / "home" / ".config")}
    proc = subprocess.Popen([str(soffice), "--headless", "--norestore", "--nologo", "-env:UserInstallation=" + url], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        # oosplash + soffice.bin (Linux), soffice.exe + soffice.bin (Windows), one soffice (macOS).
        want = 1 if sys.platform == "darwin" else 2
        assert _wait_for(lambda: len(lo_kill.office_pids(url)) >= want, timeout=60)
        lo_kill.kill(lo_kill.office_pids(url))
        assert _wait_for(lambda: not lo_kill.office_pids(url))
    finally:
        lo_kill.kill(lo_kill.office_pids(url))
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=10)
