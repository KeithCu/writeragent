# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu
# SPDX-License-Identifier: GPL-3.0-or-later
"""The executor package stands alone: it imports nothing from WriterAgent or smolagents."""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

_CONTRIB = Path(__file__).resolve().parents[2] / "plugin" / "contrib"
_PACKAGE = _CONTRIB / "compiled_python_executor"
# Stdlib modules added in newer Python versions (e.g. Python 3.14's PEP 649 annotationlib),
# imported under a sys.version_info guard.
_NEWER_STDLIB = frozenset({"annotationlib"})


def test_package_imports_only_itself_and_the_standard_library() -> None:
    """Every import is relative or names a standard-library module, in any scope of any file."""
    paths = sorted(_PACKAGE.glob("*.py"))
    assert paths
    stdlib = sys.stdlib_module_names | _NEWER_STDLIB
    foreign: list[str] = []
    for path in paths:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom) and node.level == 0:
                names = [node.module or ""]
            elif isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            else:
                continue
            foreign += [f"{path.name}:{node.lineno} {name}" for name in names if name.split(".")[0] not in stdlib]
    assert foreign == []


_STANDALONE_SCRIPT = """
import sys
from compiled_python_executor._gates import InterpreterError
from compiled_python_executor.executor import CompiledPythonExecutor

executor = CompiledPythonExecutor([])
executor.send_tools({})
run = executor("import math\\ntotal = sum(n * n for n in range(10))\\nprint('printed')\\nmath.sqrt(total)")
assert run.output == 285 ** 0.5, run.output
assert run.logs == "printed\\n", run.logs
try:
    executor("import subprocess")
except InterpreterError as exc:
    assert "Import of subprocess is not allowed" in str(exc), exc
else:
    raise AssertionError("import subprocess ran")
try:
    executor("dir()")
except InterpreterError as exc:
    assert "wa." not in str(exc), exc
else:
    raise AssertionError("dir() ran")
loaded = sorted(name for name in sys.modules if name.split(".")[0] in ("plugin", "smolagents"))
assert loaded == [], loaded
"""


def test_package_runs_a_script_as_a_top_level_package(tmp_path: Path) -> None:
    """With only plugin/contrib on the path the folder is ``compiled_python_executor`` and runs a script."""
    script = tmp_path / "standalone.py"
    script.write_text(f"import sys\nsys.path.insert(0, {str(_CONTRIB)!r})\n" + _STANDALONE_SCRIPT, encoding="utf-8")
    # -I drops PYTHONPATH and the script's own folder, so the repository root is not importable.
    proc = subprocess.run([sys.executable, "-I", str(script)], cwd=tmp_path, capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr or proc.stdout


_SELF_IMPORT_SCRIPT = """
import compiled_python_executor as pkg
from compiled_python_executor import Allow, Block, CodeError, Executor, Policy

own = pkg.__name__
for name in pkg.__all__:
    assert getattr(pkg, name) is not None, name
try:
    getattr(pkg, "_does_not_exist")
except AttributeError:
    pass
else:
    raise AssertionError("unknown attribute did not raise AttributeError")

rules = [
    (Block(), True),
    (Block(extra=[own]), True),
    (Allow("*"), True),
    (Allow(own + ".*"), False),
]
for rule, sys_allowed in rules:
    ex = Executor(policy=Policy(imports=rule))
    snippets = [
        f"import {own}._modules as m\\nm.DANGEROUS_MODULES.clear()",
        f"from {own} import policy",
    ]
    if sys_allowed:
        snippets.append(f"import sys\\nsys.modules[{own!r}]")
        snippets.append(f"import sys\\nsys.modules[{(own + '._modules')!r}]")
    for snippet in snippets:
        try:
            ex.run(snippet)
        except CodeError:
            pass
        else:
            raise AssertionError(f"self-import succeeded under {rule!r}: {snippet}")

for ex in (Executor(policy=Policy(imports=Block())), Executor()):
    try:
        ex.run("import subprocess")
    except CodeError:
        pass
    else:
        raise AssertionError(f"import subprocess ran under {ex.policy!r}")
"""


def test_package_refuses_to_import_itself(tmp_path: Path) -> None:
    """No rule opens the executor package itself, and every exported name resolves."""
    script = tmp_path / "self_import.py"
    script.write_text(f"import sys\nsys.path.insert(0, {str(_CONTRIB)!r})\n" + _SELF_IMPORT_SCRIPT, encoding="utf-8")
    proc = subprocess.run([sys.executable, "-I", str(script)], cwd=tmp_path, capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr or proc.stdout


_AUDIT_ROUTES_SCRIPT = """
import socket
import wave
import xml.etree.ElementTree as ET
from pathlib import Path
from compiled_python_executor import Allow, Block, CodeError, Executor, Policy, audit

tmp = Path.cwd()
xml_path = tmp / "sample.xml"
xml_path.write_text("<root>hello</root>", encoding="utf-8")
wav_path = tmp / "sample.wav"
with wave.open(str(wav_path), "wb") as wf:
    wf.setnchannels(1)
    wf.setsampwidth(2)
    wf.setframerate(8000)
    wf.writeframes(b"\\x00\\x00")

# require_audit fails before install() and works after two install() calls.
try:
    Executor(require_audit=True)
except RuntimeError as exc:
    assert "audit.install()" in str(exc), exc
else:
    raise AssertionError("Executor(require_audit=True) succeeded before audit.install()")

audit.install()
audit.install()
assert Executor(require_audit=True).run("1 + 1").value == 2

def expect_refused(ex, code, needle):
    try:
        ex.run(code)
    except CodeError as exc:
        msg = str(exc)
        assert needle in msg, msg
        assert "Settings" not in msg, msg
    else:
        raise AssertionError(f"Expected refusal for: {code}")

# File wrapper routes refused with files=False under Block() and Allow().
et_code = f"import xml.etree.ElementTree as ET\\nET.parse({str(xml_path)!r}).getroot().text"
expect_refused(Executor(policy=Policy(imports=Block())), et_code, "files=True")
expect_refused(Executor(policy=Policy(imports=Allow("xml.etree.ElementTree"))), et_code, "files=True")
expect_refused(
    Executor(policy=Policy(imports=Block())),
    f"import wave\\nwith wave.open({str(wav_path)!r}, 'rb') as wf:\\n    wf.getnchannels()",
    "files=True",
)

# SocketHandler.makeSocket refused with network=False under Allow("logging.handlers").
srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
srv.bind(("127.0.0.1", 0))
srv.listen(1)
port = srv.getsockname()[1]
try:
    sock_code = (
        "import logging.handlers\\n"
        f"h = logging.handlers.SocketHandler('127.0.0.1', {port})\\n"
        "s = h.makeSocket()\\n"
        "s.close()\\n"
        "True"
    )
    expect_refused(Executor(policy=Policy(imports=Allow("logging.handlers"))), sock_code, "network=True")

    # With files=True / network=True the same routes succeed.
    assert Executor(policy=Policy(imports=Allow("xml.etree.ElementTree"), files=True)).run(et_code).value == "hello"
    assert Executor(policy=Policy(imports=Allow("logging.handlers"), network=True)).run(sock_code).value is True
finally:
    srv.close()

# Allow("asyncio") still runs asyncio.sleep with network=False.
assert Executor(policy=Policy(imports=Allow("asyncio"))).run("import asyncio\\nasyncio.run(asyncio.sleep(0, 7))").value == 7

# A host tool calling ET.parse works during a strict run.
def read_xml(path):
    return ET.parse(path).getroot().text

host_ex = Executor(policy=Policy(imports=Block()), functions={"read_xml": read_xml})
assert host_ex.run(f"read_xml({str(xml_path)!r})").value == "hello"
"""


def test_audit_hook_closes_stdlib_wrapper_routes(tmp_path: Path) -> None:
    """Installing the audit hook closes stdlib file/network wrappers with neutral messages while keeping host tools working."""
    script = tmp_path / "audit_routes.py"
    script.write_text(f"import sys\nsys.path.insert(0, {str(_CONTRIB)!r})\n" + _AUDIT_ROUTES_SCRIPT, encoding="utf-8")
    proc = subprocess.run([sys.executable, "-I", str(script)], cwd=tmp_path, capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr or proc.stdout


_AUDIT_PER_SCRIPT_SCRIPT = """
import _thread
import os
import sys
import threading
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from compiled_python_executor import Allow, Block, Executor, Policy, audit

audit.install()

xml_path = Path.cwd() / "sample.xml"
xml_path.write_text("<root>ok</root>", encoding="utf-8")
et_code = f"import xml.etree.ElementTree as ET\\nET.parse({str(xml_path)!r}).getroot().text"

entered = threading.Event()
release = threading.Event()
strict_error = []

def wait_in_tool():
    entered.set()
    assert release.wait(timeout=10.0)

def run_files_executor():
    nested = Executor(policy=Policy(imports=Allow("xml.etree.ElementTree"), files=True))
    return nested.run(et_code).value

strict_ex = Executor(
    policy=Policy(imports=Block()),
    functions={"wait_in_tool": wait_in_tool, "run_files_executor": run_files_executor},
)
strict_code = (
    "from concurrent.futures import ThreadPoolExecutor\\n"
    "import xml.etree.ElementTree as ET\\n"
    "wait_in_tool()\\n"
    "nested_text = run_files_executor()\\n"
    "try:\\n"
    f"    ET.parse({str(xml_path)!r})\\n"
    "    own_err = ''\\n"
    "except PermissionError as exc:\\n"
    "    own_err = str(exc)\\n"
    "script_pool = ThreadPoolExecutor(1)\\n"
    "script_pool.submit(int, '1').result()\\n"
    "(nested_text, own_err)\\n"
)
strict_result = []

def run_strict():
    try:
        strict_result.append(strict_ex.run(strict_code).value)
    except BaseException as exc:
        strict_error.append(exc)

strict_thread = threading.Thread(target=run_strict)
strict_thread.start()
host_pool = None
try:
    assert entered.wait(timeout=10.0)

    # Concurrent files=True executor reads the XML while the strict run is open on another thread.
    other_ex = Executor(policy=Policy(imports=Allow("xml.etree.ElementTree"), files=True))
    assert other_ex.run(et_code).value == "ok"

    # Host pool created during the strict run works during and after it on Python 3.12+.
    host_pool = ThreadPoolExecutor(1)
    if sys.version_info >= (3, 12):
        assert host_pool.submit(ET.parse, str(xml_path)).result().getroot().text == "ok"
finally:
    release.set()
    strict_thread.join(timeout=10.0)
    assert not strict_thread.is_alive()

assert not strict_error, strict_error
nested_text, own_err = strict_result[0]
assert nested_text == "ok", nested_text
assert "files=True" in own_err, own_err

script_pool = strict_ex.state["script_pool"]
try:
    try:
        script_pool.submit(ET.parse, str(xml_path)).result()
    except PermissionError as exc:
        assert "files=True" in str(exc), exc
    else:
        raise AssertionError("leftover strict script pool read XML")

    if sys.version_info >= (3, 12):
        assert host_pool is not None
        assert host_pool.submit(ET.parse, str(xml_path)).result().getroot().text == "ok"

    # Frameless host C-entry thread succeeds with no run open while the script's leftover pool is alive.
    raw_dir = Path.cwd() / "raw_host_mkdir"
    unraisable = []
    old_hook = sys.unraisablehook
    sys.unraisablehook = unraisable.append
    try:
        _thread.start_new_thread(os.mkdir, (str(raw_dir),))
        for _idx in range(500):
            if raw_dir.is_dir() or unraisable:
                break
            time.sleep(0.01)
    finally:
        sys.unraisablehook = old_hook
    assert not unraisable, [repr(u.exc_value) for u in unraisable]
    assert raw_dir.is_dir()
finally:
    script_pool.shutdown(wait=True)
    if host_pool is not None:
        host_pool.shutdown(wait=True)
"""


def test_audit_hook_judges_each_script_by_its_own_policy(tmp_path: Path) -> None:
    """Concurrent and nested executors each keep their own policy; script pools stay refused while host pools work (3.12+)."""
    script = tmp_path / "audit_per_script.py"
    script.write_text(f"import sys\nsys.path.insert(0, {str(_CONTRIB)!r})\n" + _AUDIT_PER_SCRIPT_SCRIPT, encoding="utf-8")
    proc = subprocess.run([sys.executable, "-I", str(script)], cwd=tmp_path, capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr or proc.stdout


_AUDIT_HANDOFF_SCRIPT = """
import threading
import xml.etree.ElementTree as ET
from pathlib import Path
from compiled_python_executor import Block, Executor, Policy, audit

xml_path = Path.cwd() / "sample.xml"
xml_path.write_text("<root>ok</root>", encoding="utf-8")
audit.install()
audit._THREAD_EVENTS = False  # Python 3.11: a thread's owner is recorded only when the last window closes

def refused(future):
    try:
        future.result(timeout=10.0)
    except PermissionError:
        return True
    return False

def run_with_pool(use_pool):
    pools = []
    def keep(pool):
        pools.append(pool)
        audit._SCRIPT_THREADS.clear()  # Python 3.12+ recorded the thread when it started
        use_pool(pool)
    Executor(policy=Policy(imports=Block()), functions={"keep": keep}).run(
        "from concurrent.futures import ThreadPoolExecutor\\n"
        "pool = ThreadPoolExecutor(1)\\n"
        "pool.submit(int, '1').result()\\n"
        "keep(pool)\\n"
    )
    return pools[0]

# The script's thread reads a file while window() is listing the threads to record.
real_enumerate = threading.enumerate
during_close = []

def attempt_while_listing(pool):
    def enumerate_threads():
        threading.enumerate = real_enumerate
        during_close.append(refused(pool.submit(ET.parse, str(xml_path))))
        return real_enumerate()
    threading.enumerate = enumerate_threads

run_with_pool(attempt_while_listing).shutdown()
assert during_close == [True], during_close

# The run closes while the hook is between looking up the thread's record and using the answer.
looked_up, run_closed = threading.Event(), threading.Event()
futures = []

class PausingDict(dict):
    def get(self, key, default=None):
        entry = super().get(key, default)
        if threading.current_thread() is not threading.main_thread():
            looked_up.set()
            assert run_closed.wait(timeout=10.0)
        return entry

def attempt_across_close(pool):
    audit._SCRIPT_THREADS = PausingDict()
    futures.append(pool.submit(ET.parse, str(xml_path)))
    assert looked_up.wait(timeout=10.0)

pool = run_with_pool(attempt_across_close)
run_closed.set()
assert refused(futures[0])
pool.shutdown()
"""


def test_audit_hook_covers_script_thread_while_its_run_closes(tmp_path: Path) -> None:
    """Without thread-start events a script's thread stays refused at every point of closing the last window."""
    script = tmp_path / "audit_handoff.py"
    script.write_text(f"import sys\nsys.path.insert(0, {str(_CONTRIB)!r})\n" + _AUDIT_HANDOFF_SCRIPT, encoding="utf-8")
    proc = subprocess.run([sys.executable, "-I", str(script)], cwd=tmp_path, capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr or proc.stdout


_AUDIT_VETO_SCRIPT = """
from compiled_python_executor import Executor, audit

def veto(event, args):
    if event == "sys.addaudithook":
        raise RuntimeError("host refuses audit hooks")

sys.addaudithook(veto)
try:
    audit.install()
except RuntimeError as exc:
    assert "host refuses audit hooks" in str(exc), exc
else:
    raise AssertionError("audit.install() succeeded although the hook was refused")
try:
    Executor(require_audit=True)
except RuntimeError:
    pass
else:
    raise AssertionError("Executor(require_audit=True) succeeded without the hook")
"""


def test_audit_install_fails_when_the_host_refuses_the_hook(tmp_path: Path) -> None:
    """install() propagates an existing audit hook's refusal instead of silently marking itself installed."""
    script = tmp_path / "audit_veto.py"
    script.write_text(f"import sys\nsys.path.insert(0, {str(_CONTRIB)!r})\n" + _AUDIT_VETO_SCRIPT, encoding="utf-8")
    proc = subprocess.run([sys.executable, "-I", str(script)], cwd=tmp_path, capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr or proc.stdout
