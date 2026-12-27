"""Tests for the public smolagents-compatible CompiledPythonExecutor adapter."""

from __future__ import annotations

import threading
from typing import Any

import pytest

from plugin.contrib.compiled_python_executor import CompiledPythonExecutor, executor as executor_mod
from plugin.contrib.smolagents.tools import Tool


class _FinalAnswerTool(Tool):
    name = "final_answer"
    description = "Returns the final answer."
    inputs = {"answer": {"type": "any", "description": "The answer."}}
    output_type = "any"

    def forward(self, answer: Any) -> Any:
        return answer


class _DoubleTool(Tool):
    name = "my_tool"
    description = "Doubles an integer."
    inputs = {"x": {"type": "integer", "description": "Input value."}}
    output_type = "integer"

    def forward(self, x: int) -> int:
        return x * 2


def _make_executor(
    imports: list[str] | None = None,
    *,
    timeout_seconds: float | None = 30.0,
) -> CompiledPythonExecutor:
    executor = CompiledPythonExecutor(imports or [], timeout_seconds=timeout_seconds)
    executor.send_tools({
        "final_answer": _FinalAnswerTool(),
        "my_tool": _DoubleTool(),
    })
    return executor


def _step(executor: CompiledPythonExecutor, code: str) -> tuple[str, Any, str]:
    """Mirrors smolagents CodeAgent._step_stream (agents.py:492-494, 1729-1741)."""
    try:
        out = executor(code)
    except Exception as exc:
        return ("error", str(exc), str(executor.state.get("_print_outputs", "")))
    return ("final" if out.is_final_answer else "step", out.output, out.logs)


def test_final_answer_ends_the_run() -> None:
    executor = _make_executor()
    kind, output, logs = _step(
        executor,
        "print('hi')\ntry:\n    final_answer(1)\nexcept BaseException:\n    pass\nz = 1\n2",
    )
    assert (kind, output, logs) == ("final", 1, "hi\n")
    assert "z" not in executor.state
    assert _step(executor, "2 + 3") == ("step", 5, "")


def test_timeout_is_a_step_error_and_the_next_step_runs() -> None:
    executor = _make_executor(timeout_seconds=0.2)
    kind, message, logs = _step(executor, "print('before')\nwhile True:\n    pass")
    assert kind == "error"
    assert "exceeded" in message
    assert logs == "before\n"
    assert _step(executor, "40 + 2") == ("step", 42, "")


@pytest.mark.parametrize("module", ["inspect", "sys", "gc", "io", "json", "numpy"])
def test_empty_list_refuses(module: str) -> None:
    executor = _make_executor()
    kind, message, _logs = _step(executor, f"import {module}")
    assert kind == "error"
    assert f"Import of {module} is not allowed." in message


def test_numpy_alone_does_not_open_its_submodules() -> None:
    pytest.importorskip("numpy")
    narrow = _make_executor(["numpy"])
    kind_sub, msg_sub, _logs = _step(narrow, "import numpy.random")
    assert kind_sub == "error"
    assert "Import of numpy.random is not allowed." in msg_sub

    kind_attr, msg_attr, _logs = _step(narrow, "import numpy as np\nnp.random")
    assert kind_attr == "error"
    assert "Forbidden access to module: numpy.random" in msg_attr

    wide = _make_executor(["numpy.*"])
    kind_ok, val, _logs = _step(wide, "import numpy as np\nint(np.random.default_rng(0).integers(0, 1))")
    assert (kind_ok, val) == ("step", 0)


@pytest.mark.parametrize(
    ("imports", "code", "expected"),
    [
        ([], "import math\nmath.sqrt(9)", 3.0),
        (["os"], "import os\nos.path.basename(os.path.join('a', 'b'))", "b"),
        (["*"], "import subprocess\nsubprocess.list2cmdline(['a', 'b'])", "a b"),
        (["asyncio"], "import asyncio\ncallable(asyncio.open_connection)", True),
        (["asyncio", "subprocess"], "import asyncio\ncallable(asyncio.create_subprocess_exec)", True),
        ([], "my_tool.forward(4)", 8),
        ([], "(my_tool(4), list(map(my_tool, [1, 2])), my_tool.name)", (8, [2, 4], "my_tool")),
    ],
)
def test_allowed(imports: list[str], code: str, expected: Any) -> None:
    executor = _make_executor(imports)
    kind, output, _logs = _step(executor, code)
    assert (kind, output) == ("step", expected)


@pytest.mark.parametrize(
    ("imports", "code"),
    [
        (["sys"], "import sys\nsys.settrace"),
        (["*"], "import sys\nsys._getframe"),
        (["builtins"], "import builtins\nbuiltins.exec"),
        (["asyncio"], "import asyncio\nasyncio.create_subprocess_exec"),
        (["subprocess.x"], "import subprocess\nsubprocess.run"),
        (["multiprocessing.pool"], "import multiprocessing\nmultiprocessing.Process"),
        ([], "getattr(my_tool, '__tool__')"),
    ],
)
def test_refused(imports: list[str], code: str) -> None:
    executor = _make_executor(imports)
    kind, message, _logs = _step(executor, code)
    assert kind == "error"
    assert "Forbidden" in message


def test_dotted_os_path_keeps_os_proxy() -> None:
    executor = _make_executor(["os.path"])
    kind, message, _logs = _step(executor, "import os.path\nos.system('true')")
    assert kind == "error"
    assert "has no attribute 'system'" in message


def test_float_timeout_on_another_thread() -> None:
    result: list[tuple[str, Any, str]] = []

    def worker() -> None:
        executor = _make_executor(timeout_seconds=0.2)
        result.append(_step(executor, "while True:\n    pass"))

    thread = threading.Thread(target=worker)
    thread.start()
    thread.join(timeout=10.0)
    assert not thread.is_alive()
    assert len(result) == 1
    kind, message, _logs = result[0]
    assert kind == "error"
    assert "exceeded" in message


def test_print_outputs_after_failure() -> None:
    executor = _make_executor()
    kind, _message, logs = _step(executor, "print('before')\n1 / 0")
    assert kind == "error"
    assert logs == "before\n"
    assert executor.state["_print_outputs"] == "before\n"


def test_require_audit_forwarded_to_executor(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(executor_mod, "audit_window", None)
    with pytest.raises(RuntimeError, match="audit.install"):
        CompiledPythonExecutor([], require_audit=True)


def test_disallowed_import_runs_prior_statements_and_keeps_state() -> None:
    executor = _make_executor()
    kind, message, logs = _step(executor, "x = 1\nimport os")
    assert kind == "error"
    assert "ImportError: Import of os is not allowed." in message
    assert executor.state["x"] == 1
    assert logs == ""

    kind, message, logs = _step(executor, "print('a')\nimport os")
    assert kind == "error"
    assert "ImportError: Import of os is not allowed." in message
    assert logs == "a\n"


def test_disallowed_import_in_unreached_branch_or_uncalled_def() -> None:
    executor = _make_executor()
    assert _step(executor, "if False:\n    import os\n'ran'") == ("step", "ran", "")

    assert _step(executor, "def f():\n    import os\n'ran'") == ("step", "ran", "")
    kind, message, _logs = _step(executor, "f()")
    assert kind == "error"
    assert "ImportError: Import of os is not allowed." in message


def test_disallowed_import_caught_by_except_exception_and_import_error() -> None:
    executor = _make_executor()
    assert _step(executor, "try:\n    import sys\nexcept Exception:\n    sys = None\n'ran'") == ("step", "ran", "")

    code = (
        "try:\n"
        "    import foo\n"
        "except ImportError as exc:\n"
        "    caught = exc.name\n"
        "try:\n"
        "    from bar import baz\n"
        "except ImportError as exc:\n"
        "    caught_from = exc.name\n"
        "(caught, caught_from)"
    )
    assert _step(executor, code) == ("step", ("foo", "bar"), "")
