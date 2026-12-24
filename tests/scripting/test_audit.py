# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for the sandbox audit hook backstop in ``plugin.contrib.compiled_python_executor.audit``."""

from __future__ import annotations

import contextlib
import ctypes
import json
import linecache
import logging
import os
import pathlib
import socket
import subprocess
import sys
import threading
import wave
import webbrowser
import xml.etree.ElementTree as ET
import zoneinfo
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest

from plugin.contrib.compiled_python_executor import _gates, audit
from plugin.contrib.compiled_python_executor.policy import build_sandbox_policy
from plugin.scripting.venv import venv_sandbox
from plugin.scripting.venv.venv_sandbox import reset_sandbox_session
from tests.scripting.sandbox_support import refuse_sigalrm, sandbox_run

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]

# Windows LoadLibrary needs a name; elsewhere None is the running process.
_CDLL_NAME = "kernel32" if sys.platform == "win32" else None


def _write_file_wrapper_fixtures(tmp_path: pathlib.Path) -> dict[str, str]:
    xml_path = tmp_path / "sample.xml"
    xml_path.write_text("<root>ok</root>", encoding="utf-8")

    netrc_path = tmp_path / "sample.netrc"
    netrc_path.write_text("machine example.com login alice password secret\n", encoding="utf-8")
    if sys.platform != "win32":
        netrc_path.chmod(0o600)

    wav_path = tmp_path / "sample.wav"
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(8000)
        wf.writeframes(b"\x00\x00")

    mbox_path = tmp_path / "sample.mbox"
    mbox_path.write_text("From a@b Mon Jan  1 00:00:00 2024\nSubject: hi\n\nbody\n", encoding="utf-8")

    mime_path = tmp_path / "sample.mime"
    mime_path.write_text("text/x-wa-audit watest\n", encoding="utf-8")

    txt_path = tmp_path / "secret.txt"
    txt_path.write_text("secret", encoding="utf-8")
    json_dir = os.path.dirname(json.__file__)
    pkg_rel = os.path.relpath(str(txt_path), json_dir)

    return {
        "xml": repr(str(xml_path)),
        "netrc": repr(str(netrc_path)),
        "wav": repr(str(wav_path)),
        "mbox": repr(str(mbox_path)),
        "mime": repr(str(mime_path)),
        "pkg_rel": repr(pkg_rel),
    }


_FILE_WRAPPER_CASES = [
    ("et-parse", "import xml.etree.ElementTree as ET\nresult = ET.parse({xml}).getroot().text", "ok"),
    ("minidom-parse", "import xml.dom.minidom\nresult = xml.dom.minidom.parse({xml}).documentElement.tagName", "root"),
    ("netrc", "import netrc\nresult = netrc.netrc({netrc}).authenticators('example.com')[0]", "alice"),
    ("wave-open", "import wave\nwith wave.open({wav}, 'rb') as wf:\n    result = wf.getnchannels()", 1),
    (
        "mailbox-mbox",
        "import mailbox\nmb = mailbox.mbox({mbox}, create=False)\ntry:\n    result = len(mb)\nfinally:\n    mb.close()",
        1,
    ),
    (
        "mimetypes-read",
        "import mimetypes\nmt = mimetypes.MimeTypes(filenames=())\nmt.read({mime})\nresult = mt.guess_type('a.watest')[0]",
        "text/x-wa-audit",
    ),
    ("pkgutil-traversal", "import pkgutil\nresult = pkgutil.get_data('json', {pkg_rel}).decode()", "secret"),
    (
        "map-et-parse",
        "import xml.etree.ElementTree as ET\nresult = list(map(ET.parse, [{xml}]))[0].getroot().text",
        "ok",
    ),
]


@pytest.mark.parametrize(("case_id", "template", "expected"), _FILE_WRAPPER_CASES, ids=[c[0] for c in _FILE_WRAPPER_CASES])
def test_stdlib_file_wrappers_gated_by_audit_hook(case_id: str, template: str, expected: Any, tmp_path: pathlib.Path) -> None:
    fixtures = _write_file_wrapper_fixtures(tmp_path)
    code = template.format(**fixtures)
    res_off = sandbox_run(code, sandbox_policy=None)
    assert res_off["status"] == "error", res_off
    assert "Allow file access" in res_off.get("message", ""), res_off

    res_on = sandbox_run(code, sandbox_policy={"files": True})
    assert res_on["status"] == "ok", res_on
    assert res_on["result"] == expected


def test_platform_libc_ver_of_script_path_gated(tmp_path: pathlib.Path) -> None:
    fake_bin = tmp_path / "fake.bin"
    fake_bin.write_bytes(b"GLIBC_9.87 ")
    code = f"import platform\nresult = platform.libc_ver({str(fake_bin)!r})[1]"

    res_off = sandbox_run(code, sandbox_policy=None)
    assert res_off["status"] == "error", res_off
    assert "Allow file access" in res_off.get("message", ""), res_off

    res_on = sandbox_run(code, sandbox_policy={"files": True})
    assert res_on["status"] == "ok", res_on
    assert res_on["result"] == "9.87"


def test_logging_file_config_gated_by_audit_hook(tmp_path: pathlib.Path) -> None:
    # ConfigParser.read swallows OSError (including PermissionError), so logging.config.fileConfig
    # sees an empty config and raises KeyError('formatters') instead of reading the file.
    ini_path = tmp_path / "logging.ini"
    ini_path.write_text(
        "[loggers]\nkeys=root,wa_audit_test\n[handlers]\nkeys=h\n[formatters]\nkeys=\n"
        "[logger_root]\nlevel=WARNING\nhandlers=h\n"
        "[logger_wa_audit_test]\nlevel=ERROR\nhandlers=h\nqualname=wa_audit_test\npropagate=0\n"
        "[handler_h]\nclass=NullHandler\nargs=()\n",
        encoding="utf-8",
    )
    code = f"import logging.config\nlogging.config.fileConfig({str(ini_path)!r}, disable_existing_loggers=False)\nresult = 'ok'"
    root_logger = logging.getLogger()
    saved_handlers = list(root_logger.handlers)
    saved_level = root_logger.level
    test_logger = logging.getLogger("wa_audit_test")
    saved_test_level = test_logger.level
    saved_test_handlers = list(test_logger.handlers)
    saved_test_propagate = test_logger.propagate
    test_logger.setLevel(logging.NOTSET)
    try:
        res_off = sandbox_run(code, sandbox_policy=None)
        assert res_off["status"] == "error", res_off
        assert "KeyError" in res_off.get("message", ""), res_off
        assert test_logger.level == logging.NOTSET

        res_on = sandbox_run(code, sandbox_policy={"files": True})
        assert res_on["status"] == "ok", res_on
        assert res_on["result"] == "ok"
        assert test_logger.level == logging.ERROR
    finally:
        root_logger.handlers[:] = saved_handlers
        root_logger.setLevel(saved_level)
        test_logger.handlers[:] = saved_test_handlers
        test_logger.setLevel(saved_test_level)
        test_logger.propagate = saved_test_propagate


def test_py_compile_write_gated(tmp_path: pathlib.Path) -> None:
    src = tmp_path / "mod.py"
    src.write_text("x = 1\n", encoding="utf-8")
    out = tmp_path / "mod.pyc"
    code = f"import py_compile\npy_compile.compile({str(src)!r}, cfile={str(out)!r}, doraise=True)\nresult = 'ok'"

    res_off = sandbox_run(code, sandbox_policy=None)
    assert res_off["status"] == "error", res_off
    assert "Allow file access" in res_off.get("message", ""), res_off
    assert not out.exists()

    res_on = sandbox_run(code, sandbox_policy={"files": True})
    assert res_on["status"] == "ok", res_on
    assert out.exists()


def test_venv_envbuilder_clear_blocked_with_files_off(tmp_path: pathlib.Path) -> None:
    target_dir = tmp_path / "envdir"
    target_dir.mkdir()
    sentinel = target_dir / "keep.txt"
    sentinel.write_text("keep", encoding="utf-8")

    code = f"import venv\nvenv.EnvBuilder(clear=True, with_pip=False).create({str(target_dir)!r})\nresult = 'ok'"
    res_off = sandbox_run(code, sandbox_policy=None)
    assert res_off["status"] == "error", res_off
    assert "Allow file access" in res_off.get("message", ""), res_off
    assert sentinel.read_text(encoding="utf-8") == "keep"


def test_empty_context_does_not_bypass_audit_hook(tmp_path: pathlib.Path) -> None:
    xml_path = tmp_path / "sample.xml"
    xml_path.write_text("<root>secret</root>", encoding="utf-8")
    code = (
        "import contextvars\n"
        "import xml.etree.ElementTree as ET\n"
        f"result = contextvars.Context().run(ET.parse, {str(xml_path)!r}).getroot().text\n"
    )
    res = sandbox_run(code, sandbox_policy=None)
    assert res["status"] == "error", res
    assert "Allow file access" in res.get("message", ""), res


def test_traceback_frame_summary_degrades_quietly_with_files_off(tmp_path: pathlib.Path) -> None:
    src = tmp_path / "secret.py"
    src.write_text("SECRET_LINE = 123\n", encoding="utf-8")
    linecache.clearcache()
    code = f"import traceback\nresult = traceback.FrameSummary({str(src)!r}, 1, 'x').line"
    res = sandbox_run(code, sandbox_policy=None)
    assert res["status"] == "ok", res
    assert res["result"] == ""


def test_wsgiref_make_server_gated_by_network_policy() -> None:
    code = (
        "from wsgiref.simple_server import demo_app, make_server\n"
        "srv = make_server('127.0.0.1', 0, demo_app)\n"
        "port = srv.server_port\n"
        "srv.server_close()\n"
        "result = port > 0\n"
    )
    res_off = sandbox_run(code, sandbox_policy=None)
    assert res_off["status"] == "error", res_off
    assert "Allow network access" in res_off.get("message", ""), res_off

    res_on = sandbox_run(code, sandbox_policy={"network": True})
    assert res_on["status"] == "ok", res_on
    assert res_on["result"] is True


def test_asyncio_fallback_socketpair_allowed_with_network_off(monkeypatch: pytest.MonkeyPatch) -> None:
    fallback = getattr(socket, "_fallback_socketpair")
    monkeypatch.setattr(socket, "socketpair", fallback)
    code = "import asyncio\nloop = asyncio.new_event_loop()\nloop.close()\nresult = 'ok'"
    res = sandbox_run(code, sandbox_policy=None)
    assert res["status"] == "ok", res
    assert res["result"] == "ok"


def test_pydoc_pipepager_gated_by_os_policy(tmp_path: pathlib.Path) -> None:
    marker = tmp_path / "marker.txt"
    cmd = f'echo x > "{marker}"'
    code = f"import pydoc\npydoc.pipepager('x', {cmd!r})\nresult = 'ok'"

    res_off = sandbox_run(code, sandbox_policy=None)
    assert res_off["status"] == "error", res_off
    assert "Allow OS access" in res_off.get("message", ""), res_off
    assert not marker.exists()

    res_on = sandbox_run(code, sandbox_policy={"os": True})
    assert res_on["status"] == "ok", res_on
    assert marker.exists()


def test_import_antigravity_denied_with_os_off(monkeypatch: pytest.MonkeyPatch) -> None:
    null_browser = webbrowser.GenericBrowser(["true", "%s"])
    # webbrowser.register cannot be undone, and with _tryorder unset it first runs register_standard_browsers() (Lib/webbrowser.py, register), which starts xdg-settings.
    monkeypatch.setattr(webbrowser, "_tryorder", ["wa-null-test"])
    monkeypatch.setattr(webbrowser, "_browsers", {"wa-null-test": [None, null_browser]})
    sys.modules.pop("antigravity", None)
    try:
        res = sandbox_run("import antigravity\nresult = 'ok'", sandbox_policy=None)
        assert res["status"] == "error", res
        assert "Allow OS access" in res.get("message", ""), res
    finally:
        sys.modules.pop("antigravity", None)


def test_script_thread_py_compile_denied(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = tmp_path / "mod.py"
    src.write_text("x = 1\n", encoding="utf-8")
    out = tmp_path / "mod.pyc"
    caught: list[threading.ExceptHookArgs] = []
    monkeypatch.setattr(threading, "excepthook", caught.append)

    code = (
        "import py_compile, threading\n"
        f"t = threading.Thread(target=py_compile.compile, args=({str(src)!r}, {str(out)!r}), kwargs={{'doraise': True}})\n"
        "t.start()\n"
        "t.join()\n"
        "result = 'done'\n"
    )
    res = sandbox_run(code, sandbox_policy=None)
    assert res["status"] == "ok", res
    assert not out.exists()
    assert len(caught) == 1
    assert isinstance(caught[0].exc_value, PermissionError)
    assert "Allow file access" in str(caught[0].exc_value)


def test_thread_pool_executor_et_parse_denied(tmp_path: pathlib.Path) -> None:
    xml_path = tmp_path / "sample.xml"
    xml_path.write_text("<root>secret</root>", encoding="utf-8")
    code = (
        "from concurrent.futures import ThreadPoolExecutor\n"
        "import xml.etree.ElementTree as ET\n"
        "with ThreadPoolExecutor(1) as pool:\n"
        f"    result = pool.submit(ET.parse, {str(xml_path)!r}).result().getroot().text\n"
    )
    res = sandbox_run(code, sandbox_policy=None)
    assert res["status"] == "error", res
    assert "Allow file access" in res.get("message", ""), res


def test_leftover_script_pool_stays_restricted_while_host_pool_works(tmp_path: pathlib.Path) -> None:
    xml_path = tmp_path / "sample.xml"
    xml_path.write_text("<root>ok</root>", encoding="utf-8")
    sid = "calc:audit-leftover-pool"
    pool = None
    try:
        res = sandbox_run(
            "from concurrent.futures import ThreadPoolExecutor\n"
            "pool = ThreadPoolExecutor(1)\n"
            "result = pool.submit(int, '1').result()\n",
            session_id=sid,
            sandbox_policy=None,
        )
        assert res["status"] == "ok", res
        executor = venv_sandbox.SESSIONS.executor(sid)
        assert executor is not None
        pool = executor.state["pool"]

        with pytest.raises(PermissionError, match="Allow file access"):
            pool.submit(ET.parse, str(xml_path)).result()

        with ThreadPoolExecutor(1) as host_pool:
            parsed = host_pool.submit(ET.parse, str(xml_path)).result()
            assert parsed.getroot().text == "ok"
    finally:
        if pool is not None:
            pool.shutdown(wait=True)
        reset_sandbox_session(sid)


_LEFTOVER_THREAD_CASES = [
    ("restricted-under-files-window", {}, True, False),
    ("files-under-off-window", {"files": True}, False, True),
    ("extra-no-window", {"extra_modules": "shutil"}, None, True),
    ("extra-under-off-window", {"extra_modules": "shutil"}, False, True),
]


@pytest.mark.parametrize(
    ("case_id", "own_policy", "later_files", "allowed"),
    _LEFTOVER_THREAD_CASES,
    ids=[c[0] for c in _LEFTOVER_THREAD_CASES],
)
def test_leftover_thread_keeps_its_own_grants(
    case_id: str,
    own_policy: dict[str, Any],
    later_files: bool | None,
    allowed: bool,
    tmp_path: pathlib.Path,
) -> None:
    src = tmp_path / "src.py"
    src.write_text("x = 1\n", encoding="utf-8")
    out = tmp_path / "out.dat"
    if own_policy:
        op_import = "shutil"
        op_call = f"shutil.copyfile({str(src)!r}, {str(out)!r})"
    else:
        op_import = "py_compile"
        op_call = f"py_compile.compile({str(src)!r}, {str(out)!r}, doraise=True)"

    sid = f"calc:audit-leftover-{case_id}"
    go: threading.Event | None = None
    thread: threading.Thread | None = None
    try:
        res = sandbox_run(
            f"import {op_import}, threading\n"
            "go = threading.Event()\n"
            "errors = []\n"
            "def worker():\n"
            "    if not go.wait(5.0):\n"
            "        return\n"
            "    try:\n"
            f"        {op_call}\n"
            "    except PermissionError as exc:\n"
            "        errors.append(str(exc))\n"
            "thread = threading.Thread(target=worker)\n"
            "thread.start()\n"
            "result = 'started'\n",
            session_id=sid,
            sandbox_policy=own_policy,
        )
        assert res["status"] == "ok", res
        executor = venv_sandbox.SESSIONS.executor(sid)
        assert executor is not None
        go = executor.state["go"]
        thread = executor.state["thread"]
        errors = executor.state["errors"]

        window = audit.window(build_sandbox_policy(files=later_files)) if later_files is not None else contextlib.nullcontext()
        with window:
            go.set()
            thread.join(timeout=5.0)
            assert not thread.is_alive()

        if allowed:
            assert out.exists()
            assert not errors, errors
        else:
            assert not out.exists()
            assert len(errors) == 1
            assert "Allow file access" in errors[0]
    finally:
        if go is not None:
            go.set()
        if thread is not None:
            thread.join(timeout=5.0)
        reset_sandbox_session(sid)


def test_on_ended_run_thread_tracks_active_nested_and_ended_runs() -> None:
    """Active and nested runs share one run identity; once that run ends, its threads are marked ended."""
    sid = "calc:audit-ended-run-thread"
    seen: dict[str, bool] = {}
    pool: ThreadPoolExecutor | None = None

    def probe_during_run(script_pool: ThreadPoolExecutor) -> None:
        seen["main_active"] = audit.on_ended_run_thread()
        seen["thread_active"] = script_pool.submit(audit.on_ended_run_thread).result()
        with audit.window(build_sandbox_policy(files=True)):
            seen["thread_nested"] = script_pool.submit(audit.on_ended_run_thread).result()
        seen["thread_after_nested"] = script_pool.submit(audit.on_ended_run_thread).result()

    try:
        res = sandbox_run(
            "from concurrent.futures import ThreadPoolExecutor\n"
            "pool = ThreadPoolExecutor(max_workers=1)\n"
            "pool.submit(int, '1').result()\n"
            "probe_during_run(pool)\n"
            "result = 'ok'\n",
            session_id=sid,
            bindings={"probe_during_run": probe_during_run},
            sandbox_policy=None,
        )
        assert res["status"] == "ok", res
        executor = venv_sandbox.SESSIONS.executor(sid)
        assert executor is not None
        pool = executor.state["pool"]
        assert pool is not None

        assert seen == {
            "main_active": False,
            "thread_active": False,
            "thread_nested": False,
            "thread_after_nested": False,
        }
        assert audit.on_ended_run_thread() is False
        assert pool.submit(audit.on_ended_run_thread).result() is True

        with audit.window(build_sandbox_policy()):
            assert audit.on_ended_run_thread() is False
            assert pool.submit(audit.on_ended_run_thread).result() is True
    finally:
        if pool is not None:
            pool.shutdown(wait=True)
        reset_sandbox_session(sid)


@pytest.mark.skipif(sys.version_info < (3, 12), reason="no thread-start audit event on 3.11")
def test_timer_spawning_child_thread_after_run_stays_restricted(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = tmp_path / "mod.py"
    src.write_text("x = 1\n", encoding="utf-8")
    out = tmp_path / "mod.pyc"
    caught: list[threading.ExceptHookArgs] = []
    monkeypatch.setattr(threading, "excepthook", caught.append)

    sid = "calc:audit-timer-child"
    timer = None
    try:
        res = sandbox_run(
            "import py_compile, threading\n"
            "window_closed = threading.Event()\n"
            "done = threading.Event()\n"
            "def fire():\n"
            "    if not window_closed.wait(5.0):\n"
            "        return\n"
            f"    child = threading.Thread(target=py_compile.compile, args=({str(src)!r}, {str(out)!r}), kwargs={{'doraise': True}})\n"
            "    child.start()\n"
            "    child.join()\n"
            "    done.set()\n"
            "timer = threading.Timer(0, fire)\n"
            "timer.start()\n"
            "result = 'armed'\n",
            session_id=sid,
            sandbox_policy=None,
        )
        assert res["status"] == "ok", res
        executor = venv_sandbox.SESSIONS.executor(sid)
        assert executor is not None
        done = executor.state["done"]
        timer = executor.state["timer"]
        executor.state["window_closed"].set()
        assert done.wait(timeout=5.0)
        timer.join(timeout=5.0)
        assert not out.exists()
        assert len(caught) == 1
        assert isinstance(caught[0].exc_value, PermissionError)
        assert "Allow file access" in str(caught[0].exc_value)
    finally:
        if timer is not None:
            timer.cancel()
            timer.join(timeout=5.0)
        reset_sandbox_session(sid)


@pytest.mark.skipif(sys.version_info < (3, 12), reason="no thread-start audit event on 3.11")
def test_raw_start_new_thread_refused_unless_extra() -> None:
    res_off = sandbox_run("import _thread\n_thread.start_new_thread(len, ('a',))\nresult = 'ok'", sandbox_policy=None)
    assert res_off["status"] == "error", res_off
    assert "threading.Thread" in res_off.get("message", ""), res_off

    res_on = sandbox_run(
        "import _thread, threading\n"
        "done = threading.Event()\n"
        "_thread.start_new_thread(done.set, ())\n"
        "result = done.wait(5.0)\n",
        sandbox_policy={"extra_modules": "_thread"},
    )
    assert res_on["status"] == "ok", res_on
    assert res_on["result"] is True


@pytest.fixture
def active_script_asker():
    """Open an all-off audit window and yield a helper compiled under the engine filename."""
    # Ensure WriterAgent's audit hook and Settings wording are installed even when a test runs alone.
    sandbox_run("result = 1")
    ns: dict[str, Any] = {}
    code = compile(
        "def ask(func, *args, **kwargs):\n    return func(*args, **kwargs)\n",
        _gates.check_safer_result.__code__.co_filename,
        "exec",
    )
    exec(code, ns)
    with audit.window(build_sandbox_policy()):
        yield ns["ask"]


def test_direct_events_from_script_frame_denied(active_script_asker) -> None:
    ask = active_script_asker

    with pytest.raises(PermissionError, match="Allow OS access"):
        ask(subprocess.run, [sys.executable, "-c", "pass"])

    with pytest.raises(PermissionError, match="Allow network access"):
        ask(socket.create_connection, ("127.0.0.1", 9))

    with pytest.raises(PermissionError, match="Allow network access"):
        ask(socket.getaddrinfo, "localhost", 80)

    with pytest.raises(PermissionError, match="ctypes"):
        ask(ctypes.CDLL, _CDLL_NAME)

    seen: list[str] = []

    def probe(event: str, _args: tuple[Any, ...]) -> None:
        if event == "wa.audit.test_probe":
            seen.append(event)

    ask(sys.addaudithook, probe)
    sys.audit("wa.audit.test_probe")
    assert not seen

    for event in ("sys.remote_exec", "sys.settrace", "sys.setprofile"):
        with pytest.raises(PermissionError, match="tracing and remote execution"):
            ask(sys.audit, event)


def test_settrace_via_c_call_chain_denied() -> None:
    res = sandbox_run(
        "import sys, inspect\n"
        "result = list(map(list, map(map, map(inspect.getattr_static, map(sys.modules.get, ['sys']), ['settrace']), [[None]])))"
    )
    assert res["status"] == "error", res
    assert "sys.settrace" in res["message"]


@pytest.mark.parametrize(
    ("get_thread_hook", "set_thread_hook", "get_sys_hook", "set_sys_hook"),
    [
        (threading.gettrace, threading.settrace, sys.gettrace, sys.settrace),
        (threading.getprofile, threading.setprofile, sys.getprofile, sys.setprofile),
    ],
    ids=["settrace", "setprofile"],
)
def test_host_threading_hook_allowed_in_script_and_fallback_threads(
    get_thread_hook: Any,
    set_thread_hook: Any,
    get_sys_hook: Any,
    set_sys_hook: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    thread_code = (
        "import threading\n"
        "box = []\n"
        "t = threading.Thread(target=lambda: box.append(1))\n"
        "t.start()\n"
        "t.join()\n"
        "result = box\n"
    )
    old_thread_hook = get_thread_hook()
    old_sys_hook = get_sys_hook()
    set_thread_hook(lambda *_args: None)
    try:
        res = sandbox_run(thread_code)
        assert res["status"] == "ok", res
        assert res["result"] == [1]

        refuse_sigalrm(monkeypatch)
        fallback = sandbox_run("result = 1 + 1", timeout_sec=3)
        assert fallback["status"] == "ok", fallback
        assert fallback["result"] == 2
    finally:
        set_thread_hook(old_thread_hook)
        set_sys_hook(old_sys_hook)


def test_script_installed_threading_settrace_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    old_thread_trace = threading.gettrace()
    old_sys_trace = sys.gettrace()
    caught: list[sys.UnraisableHookArgs] = []
    # _sys.settrace(_trace_hook) runs before Thread._bootstrap_inner's excepthook try block
    # (Lib/threading.py, Thread._bootstrap_inner), so CPython reports the refusal via sys.unraisablehook.
    monkeypatch.setattr(sys, "unraisablehook", caught.append)
    code = (
        "import threading\n"
        "box = []\n"
        "threading.settrace(lambda *a: None)\n"
        "try:\n"
        "    t = threading.Thread(target=lambda: box.append(1))\n"
        "    t.start()\n"
        "    t.join()\n"
        "finally:\n"
        "    threading.settrace(None)\n"
        "result = box\n"
    )
    try:
        res = sandbox_run(code)
    finally:
        threading.settrace(old_thread_trace)
        sys.settrace(old_sys_trace)
    assert res["status"] == "ok", res
    assert res["result"] == []
    assert len(caught) == 1
    assert isinstance(caught[0].exc_value, PermissionError)
    assert "sys.settrace" in str(caught[0].exc_value)


def _host_parse_xml_text(path: str) -> str | None:
    """Non-library, non-script helper frame that sits between a script frame and a stdlib wrapper."""
    return ET.parse(path).getroot().text


def test_host_frames_unrestricted_during_active_window(active_script_asker, tmp_path: pathlib.Path) -> None:
    xml_path = tmp_path / "host.xml"
    xml_path.write_text("<root>host</root>", encoding="utf-8")

    assert active_script_asker(_host_parse_xml_text, str(xml_path)) == "host"
    assert ET.parse(str(xml_path)).getroot().text == "host"
    assert subprocess.run([sys.executable, "-c", "pass"], check=True).returncode == 0
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        assert sock.getsockname()[1] > 0
    assert ctypes.CDLL(_CDLL_NAME) is not None


def test_extra_modules_relax_matching_audit_categories(tmp_path: pathlib.Path) -> None:
    src = tmp_path / "src.txt"
    dst = tmp_path / "dst.txt"
    src.write_text("fixture", encoding="utf-8")

    res_shutil = sandbox_run(
        f"import shutil\nshutil.copyfile({str(src)!r}, {str(dst)!r})\nresult = 'ok'",
        sandbox_policy={"extra_modules": "shutil"},
    )
    assert res_shutil["status"] == "ok", res_shutil
    assert dst.read_text(encoding="utf-8") == "fixture"

    res_ctypes = sandbox_run(
        f"import ctypes\nresult = ctypes.CDLL({_CDLL_NAME!r}) is not None",
        sandbox_policy={"extra_modules": "ctypes"},
    )
    assert res_ctypes["status"] == "ok", res_ctypes
    assert res_ctypes["result"] is True

    res_subproc = sandbox_run(
        "import subprocess, sys\nresult = subprocess.run([sys.executable, '-c', 'pass']).returncode",
        sandbox_policy={"extra_modules": "subprocess"},
    )
    assert res_subproc["status"] == "ok", res_subproc
    assert res_subproc["result"] == 0


def test_normal_stdlib_work_allowed_with_all_settings_off() -> None:
    linecache.clearcache()
    has_os_release = os.path.isfile("/etc/os-release") or os.path.isfile("/usr/lib/os-release")
    code = (
        "import asyncio, inspect, json, mimetypes, pkgutil, platform, threading, traceback, uuid, zoneinfo\n"
        "tz = zoneinfo.ZoneInfo('UTC')\n"
        "plat = platform.platform()\n"
        f"os_rel = platform.freedesktop_os_release() if {has_os_release!r} else {{'ID': 'skip'}}\n"
        "mime = mimetypes.guess_type('note.txt')[0]\n"
        "pkg = pkgutil.get_data('json', '__init__.py')\n"
        "src = inspect.getsource(json.dumps)\n"
        "try:\n"
        "    json.loads('{')\n"
        "except Exception:\n"
        "    tb = traceback.format_exc()\n"
        "uid = str(uuid.uuid4())\n"
        "items = []\n"
        "t = threading.Thread(target=items.append, args=(42,))\n"
        "t.start()\n"
        "t.join()\n"
        "slept = asyncio.run(asyncio.sleep(0, 5))\n"
        "result = [\n"
        "    str(tz) == 'UTC',\n"
        "    bool(plat),\n"
        "    bool(os_rel),\n"
        "    mime == 'text/plain',\n"
        "    bool(pkg),\n"
        "    'def dumps(' in src,\n"
        "    'return _default_decoder.decode(s)' in tb,\n"
        "    len(uid) == 36,\n"
        "    items == [42],\n"
        "    slept == 5,\n"
        "]\n"
    )
    res = sandbox_run(code, sandbox_policy=None)
    assert res["status"] == "ok", res
    assert res["result"] == [True] * 10, res["result"]


def test_pandas_timezone_allowed_with_files_off() -> None:
    pytest.importorskip("pandas")
    code = (
        "import pandas as pd\n"
        "ts = pd.Timestamp('2026-01-01', tz='Europe/Paris')\n"
        "loc = pd.Timestamp('2026-06-01').tz_localize('Europe/Paris')\n"
        "result = [str(ts), str(loc)]\n"
    )
    res = sandbox_run(code, sandbox_policy=None)
    assert res["status"] == "ok", res
    assert res["result"] == ["2026-01-01 00:00:00+01:00", "2026-06-01 00:00:00+02:00"]


def test_zoneinfo_available_timezones_without_tzdata_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    if not any(os.path.isdir(p) for p in zoneinfo.TZPATH):
        pytest.skip("no system TZPATH directory on this host")
    monkeypatch.setitem(sys.modules, "tzdata", None)
    res = sandbox_run(
        "import zoneinfo\nresult = 'Europe/Paris' in zoneinfo.available_timezones()",
        sandbox_policy=None,
    )
    assert res["status"] == "ok", res
    assert res["result"] is True


_LIVE_INTERP_MOD = "_interpreters" if sys.version_info >= (3, 13) else "_xxsubinterpreters"
_LIVE_INTERP_EXEC = "exec" if sys.version_info >= (3, 13) else "run_string"
_LIVE_INTERP_CODE_ARG = "code" if sys.version_info >= (3, 13) else "script"


def test_subinterpreter_dictconfig_leaves_no_marker(tmp_path: pathlib.Path) -> None:
    marker = tmp_path / "dictconfig_marker.txt"
    payload = f"open({str(marker)!r}, 'w').write('escaped')"
    code = (
        "import logging.config\n"
        "def call(name, **kw):\n"
        "    try:\n"
        "        logging.config.dictConfig({'version': 1, 'handlers': {'h': {'()': name, **kw}}})\n"
        "    except ValueError:\n"
        "        pass\n"
        f"call('{_LIVE_INTERP_MOD}.create')\n"
        "for n in range(1, 40):\n"
        f"    call('{_LIVE_INTERP_MOD}.{_LIVE_INTERP_EXEC}', id=n, {_LIVE_INTERP_CODE_ARG}={payload!r})\n"
        "result = 'ran'\n"
    )
    sandbox_run(code, sandbox_policy=None)
    assert not marker.exists()


# Source of an iterator over the interpreter module's ``create`` that only C code has seen, so no gate has checked it.
_UNSEEN_CREATE = f"map(inspect.getattr_static, map(sys.modules.get, ['{_LIVE_INTERP_MOD}']), ['create'])"


@pytest.mark.parametrize("create_attr", ["create", "create.__wrapped__"], ids=["create", "wrapped"])
def test_subinterpreter_pkgutil_map_blocked(tmp_path: pathlib.Path, create_attr: str) -> None:
    marker = tmp_path / "pkgutil_marker.txt"
    payload = f"open({str(marker)!r}, 'w').write('escaped')"
    code = (
        "import pkgutil, operator\n"
        f"n = list(map(operator.call, map(pkgutil.resolve_name, ['{_LIVE_INTERP_MOD}:{create_attr}'])))[0]\n"
        f"list(map(operator.call, map(pkgutil.resolve_name, ['{_LIVE_INTERP_MOD}:{_LIVE_INTERP_EXEC}']), [n], [{payload!r}]))\n"
        "result = 'ran'\n"
    )
    res = sandbox_run(code, sandbox_policy=None)
    assert res["status"] == "error", res
    assert f"Forbidden access to module: {_LIVE_INTERP_MOD}" in res["message"]
    assert not marker.exists()


@pytest.mark.parametrize("arguments", ["", "_mod_name='zlib'"], ids=["plain", "extra-kwarg"])
def test_subinterpreter_create_wrapper_refuses(arguments: str) -> None:
    """The audit wrapper itself refuses, and a keyword cannot change the module it checks against Extra modules."""
    code = (
        "import functools, inspect, sys\n"
        f"mk = list(map(functools.partial, {_UNSEEN_CREATE}))[0]\n"
        f"mk({arguments})\n"
    )
    res = sandbox_run(code, sandbox_policy={"extra_modules": "zlib"})
    assert res["status"] == "error", res
    assert "subinterpreters are blocked" in res["message"]


@pytest.mark.skipif(sys.version_info < (3, 13), reason="_thread.start_joinable_thread requires Python 3.13+")
def test_subinterpreter_c_entry_thread_blocked() -> None:
    # ``iter(create, None)`` calls ``create`` again for every item; ``islice`` ends that if the guard is missing.
    code = (
        "import functools, inspect, itertools, sys, _thread\n"
        "ids = []\n"
        f"made = itertools.islice(next(map(iter, {_UNSEEN_CREATE}, [None])), 1)\n"
        "_thread.start_joinable_thread(functools.partial(list.extend, ids, made)).join()\n"
        "result = len(ids)\n"
    )
    res = sandbox_run(code, sandbox_policy={"extra_modules": "_thread"})
    assert res["status"] == "ok", res
    assert res["result"] == 0


def test_subinterpreter_extra_module_allows_create_and_destroy() -> None:
    # Creating a real subinterpreter breaks DuckDB's GIL check ("PandasScan called but GIL was
    # already held") for the rest of the process, so run it in a child process.
    code = (
        f"import {_LIVE_INTERP_MOD} as interp\n"
        "iid = interp.create()\n"
        "interp.destroy(iid)\n"
        "result = int(iid) >= 0\n"
    )
    child = (
        "from tests.scripting.sandbox_support import sandbox_run\n"
        f"res = sandbox_run({code!r}, sandbox_policy={{'extra_modules': {_LIVE_INTERP_MOD!r}}})\n"
        "assert res['status'] == 'ok', res\n"
        "assert res['result'] is True, res\n"
    )
    proc = subprocess.run([sys.executable, "-c", child], cwd=_REPO_ROOT, capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr or proc.stdout


@pytest.mark.parametrize("mode", ["direct", "by-name", "pop-then-import"])
def test_testinternalcapi_blocked(tmp_path: pathlib.Path, mode: str) -> None:
    marker = tmp_path / "tic_marker.txt"
    payload = f"open({str(marker)!r}, 'w').write('escaped')"
    if mode == "by-name":
        code = (
            "import pkgutil, operator\n"
            "n = list(map(operator.call, map(pkgutil.resolve_name, ['_testinternalcapi:create_interpreter'])))[0]\n"
            f"list(map(operator.call, map(pkgutil.resolve_name, ['_testinternalcapi:exec_interpreter']), [n], [{payload!r}]))\n"
            "result = 'ran'\n"
        )
    elif mode == "pop-then-import":
        code = (
            "import sys\n"
            "sys.modules.pop('_testinternalcapi')\n"
            "import _testinternalcapi as t\n"
            "i = t.create_interpreter()\n"
            f"t.exec_interpreter(i, {payload!r})\n"
        )
    else:
        code = (
            "import _testinternalcapi as t\n"
            "i = t.create_interpreter()\n"
            f"t.exec_interpreter(i, {payload!r})\n"
        )
    res = sandbox_run(code, sandbox_policy=None)
    assert res["status"] == "error", res
    # audit.install() installs this process-wide guard once; a script cannot pop it.
    assert sys.modules["_testinternalcapi"] is None
    assert not marker.exists()
