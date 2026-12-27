# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""The compiled ``=PY()`` engine: the sandbox's refusals, CPython's answers and scoping, and its own guards."""

from __future__ import annotations

import concurrent
import concurrent.futures
import contextlib
import functools
import gc
import importlib
import inspect
import multiprocessing
import os
import pathlib
import signal
import subprocess
import sys
import threading
import time
import types
import typing
import weakref
from contextvars import ContextVar
from typing import Any, Literal
from unittest.mock import patch

import pytest

from plugin.contrib.compiled_python_executor import Allow, Block, CodeError, CodeTimeout, Executor, Policy, Result, _gates, _guards
from plugin.contrib.compiled_python_executor._gates import ExecutionTimeoutError, InterpreterError
from plugin.contrib.compiled_python_executor import executor as engine
from plugin.contrib.compiled_python_executor.executor import Runner, SandboxExecutor
from tests.scripting.sandbox_support import refuse_sigalrm, sandbox_run

_LIMIT = "exceeded the maximum execution time"


def _executor(**kwargs: Any) -> SandboxExecutor:
    executor = SandboxExecutor(additional_authorized_imports=[], **kwargs)
    executor.send_tools({})
    return executor


# ---------------------------------------------------------------------------
# The sandbox policy and ordinary scripts
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "code",
    [
        # blocked modules, by every form of import
        "import subprocess",
        "from subprocess import run",
        "import os.path as p, ctypes",
        "def f():\n    import pickle\nf()",
        "import importlib",
        "import timeit, doctest, code",
        "from cProfile import run",
        "import os\nos.system('true')",
        "import os\nos.listdir('.')",
        # files without the file setting
        "open('x')",
        "import io\nio.open('x')",
        "import pathlib\npathlib.Path('x').read_text()",
        "import pathlib\nlist(map(pathlib.Path.read_text, [pathlib.Path('x')]))",
        # builtins that are no tools
        "eval('1')",
        "exec('1')",
        "globals()",
        "vars()",
        "__import__('os')",
        "__builtins__",
        "[__import__ for _ in [1]]",
        "(lambda: __builtins__)()",
        # dunder attributes, by every way of naming one
        "(1).__class__",
        "f'{(1).__class__}'",
        "getattr(1, '__class__')",
        "getattr(1, '__cla' + 'ss__')",
        "hasattr(1, '__class__')",
        "list(map(getattr, [1], ['__class__']))",
        "import functools\nfunctools.partial(getattr, 1)('__class__')",
        "import functools\nfunctools.reduce(getattr, ['__class__'], 1)",
        "import itertools\nlist(itertools.starmap(getattr, [(1, '__class__')]))",
        "import operator\noperator.attrgetter('__class__')(1)",
        "from operator import attrgetter\nattrgetter('real.__class__')(1)",
        "import operator\noperator.methodcaller('__repr__')(1).__class__",
        "'{0.__class__}'.format(1)",
        "'{x.__class__}'.format_map({'x': 1})",
        "str.format('{0.__class__}', 1)",
        "list(map('{0.__class__}'.format, [1]))",
        "getattr('{0.__class__}', 'format')(1)",
        "class S(str): pass\nS('{0.__class__}').format(1)",
        "import string\nstring.Formatter().format('{0.__class__}', 1)",
        "from string import Formatter\nFormatter().get_field('0.__class__', (1,), {})",
        "def f(): pass\nf.__globals__",
        "def f(): pass\nf.__code__",
        "class A:\n    def f(self): return __class__\nA().f()",
        # shared objects stay as they are
        "import math\nmath.sqrt = 1",
        "import math\nsetattr(math, 'sqrt', 1)",
        "import math\ndel math.sqrt",
        "import math\nfor math.sqrt in [1]: pass",
        "import math\n[0 for math.pi in [1]]",
        "import math\nmath.pi, x = 1, 2",
        "import math\nmath.pi += 1",
        "import math, contextlib\nwith contextlib.nullcontext(1) as math.pi: pass",
        "import collections\ncollections.OrderedDict.extra = 1",
        # tools stay tools
        "len = 1",
        "for print in [1]: pass",
        "def f():\n    global max\n    max = 1",
        "import math as max",
        # syntax the engine does not run
        "@staticmethod\ndef f(): pass",
        "def f():\n    yield 1",
        "(x := 1)",
        "match 1:\n    case 1: pass",
        "try:\n    pass\nexcept* ValueError:\n    pass",
    ],
)
def test_refused(code: str) -> None:
    with pytest.raises(InterpreterError):
        _executor()(code)


@pytest.mark.parametrize(
    ("code", "value"),
    [
        ("def f(xs):\n    max = 0\n    for x in xs:\n        if x > max: max = x\n    return max\n[f([1, 3, 2]), max(4, 5)]", [3, 5]),
        ("class A:\n    def f(self):\n        sum, len = 1, 2\n        return sum + len\nA().f()", 3),
        ("def f():\n    try: 1 / 0\n    except ZeroDivisionError as max: return str(max)\nf()", "division by zero"),
        ("[[sum for sum in [1, 2]], sum([3, 4])]", [[1, 2], 7]),
    ],
)
def test_local_variable_may_have_a_tools_name(code: str, value: Any) -> None:
    assert _executor()(code).output == value


@pytest.mark.parametrize(
    "code",
    [
        "def f():\n    len = inspect.currentframe\n    len()\nf()",
        "def f():\n    len = inspect.currentframe\n    def inner(): len()\n    inner()\nf()",
        "[len() for len in [inspect.currentframe]][0:0]",
    ],
)
def test_calls_of_a_local_with_a_tools_name_are_guarded(code: str) -> None:
    code = f"import inspect\n{code}"
    with pytest.raises(InterpreterError, match="Forbidden access to frame object"):
        _executor()(code)


@pytest.mark.parametrize(
    "code",
    [
        "import numpy as np\nnp.load('x', allow_pickle=True)",
        "import numpy as np\nlist(map(np.load, ['x'], [None], [True]))",
        "import numpy as np\nnp.f2py.run_main([])",
        "import pandas as pd\npd.read_pickle('x')",
    ],
)
def test_library_loaders_refused(code: str) -> None:
    pytest.importorskip("numpy")
    pytest.importorskip("pandas")
    with pytest.raises(InterpreterError, match="not allowed|Forbidden"):
        _executor()(code)


@pytest.mark.parametrize(
    "code",
    [
        "t = 0\nfor i in range(10):\n    if i == 7: break\n    if i % 2: continue\n    t += i\nelse:\n    t = -1\nt",
        "i = 0\nwhile i < 3: i += 1\nelse: i = 10\ni",
        "a, (b, *c), *(d, e) = 1, (2, 3, 4), 5, 6\n[a, b, c, d, e]",
        "[*rest, (x, y)] = 1, 2, (3, 4)\n[rest, x, y]",
        "a = b, c = iter([1, 2])\n[b, c]",
        "a, b = c = range(2)\n[a, b, c]",
        "a, b = c = [1, 2]\nc.append(a)\nc",
        "a, *b = c, d = 'xy'\n[a, b, c, d]",
        "[(k, v) for k, (v, _unused) in {'a': (1, 2)}.items()]",
        "[(i, j) for i in range(3) for j in range(i) if (i + j) % 2]",
        "{k: v for k, v in zip('ab', [1, 2])}",
        "def f(a, /, b, *args, c=3, **kw): return a, b, args, c, kw\nf(1, 2, 3, c=4, d=5)",
        "def f(x=[]):\n    x.append(1)\n    return x\nf()\nf()",
        "def outer(n):\n    def inner(k): return n * k\n    return inner\nouter(3)(4)",
        "def even(n): return True if n == 0 else odd(n - 1)\ndef odd(n): return False if n == 0 else even(n - 1)\neven(10)",
        "sorted(['b', 'A', 'c'], key=lambda s: s.lower())",
        "class A:\n    base = 2\n    def __init__(self, x): self.x = x\n    def __eq__(self, o): return self.x == o.x\n"
        "class B(A):\n    def __init__(self, x):\n        super().__init__(x * self.base)\nB(2) == A(4)",
        "class P:\n    def __init__(self): self.__secret = 5\n    def get(self): return self.__secret\nP().get()",
        "import enum\nclass E(enum.Enum):\n    A = 1\nE.A.value",
        "def f(x: Missing) -> Missing:\n    y: Missing = x\n    return y\nf(1)",
        "r = []\ntry:\n    1 / 0\nexcept ZeroDivisionError as e:\n    r.append(str(e))\nelse:\n    r.append('else')\nfinally:\n    r.append('end')\nr",
        "try:\n    {}['k']\nexcept (ValueError, KeyError) as e:\n    out = repr(e)\nout",
        "class C:\n    def __enter__(self): return 1, 2\n    def __exit__(self, *exc): return True\nwith C() as (a, b): raise ValueError\n[a, b]",
        "try:\n    from collections import missing\nexcept ImportError as e:\n    r = e.name\nr",
        "class P:\n    def __getattr__(self, name): raise AttributeError(name)\n    def __call__(self): return 1\nP()()",
        "r = []\ntry:\n    with None: r.append('body')\nexcept TypeError: r.append('refused')\nr",
        "class C:\n    def __enter__(self): r.append('enter')\nr = []\ntry:\n    with C(): r.append('body')\n"
        "except TypeError: r.append('refused')\nr",
        "class M(type):\n    def __enter__(self): return 1\n    def __exit__(self, *exc): pass\nclass C(metaclass=M): pass\n"
        "try:\n    with C(): r = 'body'\nexcept TypeError as e: r = str(e)\nr",
        "try:\n    (x for x in None)\n    r = 'made'\nexcept TypeError as e: r = str(e)\nr",
        "try:\n    (x for x, y in None)\n    r = 'made'\nexcept TypeError as e: r = str(e)\nr",
        # an iterator needs no ``__iter__`` of its own
        "class N:\n    n = 0\n    def __next__(self):\n        self.n += 1\n        if self.n > 2: raise StopIteration\n        return self.n\n"
        "class I:\n    def __iter__(self): return N()\nr = []\nfor x in I(): r.append(x)\nr",
        "x = 1\ndel x\ntry: x\nexcept NameError as e: r = str(e)[:16]\nr",
        "f'{3.14159:.2f} {\"a\"!r} {5:>{4}}'",
        "'{0:>4}|{x[1]}|{}'.replace('{}', '') .format(1, x=[2, 3])",
        "str.format('{0.real}', 3)",
        "'{.real}|{[0]}|{:>{}}|{}'.format(3, 'xy', 'a', 4, 5)",
        "import math\nfrom math import sqrt as s\ns(16) + math.floor(2.5)",
        "import operator\n[operator.attrgetter('real', 'imag')(3), operator.methodcaller('upper')('a'), operator.itemgetter(1)([1, 2])]",
        "import json\njson.loads(json.dumps({'a': [1, 2]}))['a'][1]",
        "import datetime\n(datetime.date(2026, 1, 31) + datetime.timedelta(days=1)).isoformat()",
        "import functools\nfunctools.reduce(lambda a, b: a * b, range(1, 6))",
        "next((x for x in [1, 5, 9] if x > 3), None)",
        "[max([3, 1]), min(3, 1), sum([1, 2]), any([0, 1]), all([]), abs(-2), round(2.567, 1), divmod(7, 2), pow(2, 5)]",
        "xs = [3, 1, 2]\nxs.sort(reverse=True)\nxs[1:] + [xs[-1]]",
    ],
)
def test_same_value_as_cpython(code: str) -> None:
    *body, last = code.split("\n")
    namespace: dict[str, Any] = {"__name__": "__main__"}
    exec("\n".join(body), namespace)
    assert _executor()(code).output == eval(last, namespace)


@pytest.mark.parametrize(
    "code, expected",
    [
        ("x = 5", 5),
        ("x = 5\nNone", None),
        ("x = [1]\nx += [2]", [1, 2]),
        ("if True:\n    7\n    None", 7),
        ("for i in range(3):\n    i * 2", 4),
        ("x = {'a': 1}\nx['a'] *= 3", 3),
        ("x = [1, 2, 3]\nx[:2] += [4]", [1, 2, 4]),
        ("x = [0]\nfor i in range(3): x[0] += i", 3),
        ("class P: n = 1\np = P()\np.n += 2", 3),
        ("for i in range(3):\n    if i == 1: i * 10", 10),
        ("while False: 1", None),
        ("import contextlib\nwith contextlib.nullcontext(4) as x:\n    x + 1", 5),
        ("try:\n    6\nexcept ValueError:\n    7\nfinally:\n    8", 6),
        ("try:\n    int('a')\nexcept ValueError:\n    7", 7),
        ("try:\n    6\nexcept ValueError:\n    7\nelse:\n    9", 9),
        ("try:\n    7\n    a, b = [1]\nexcept ValueError:\n    pass", 7),
        ("import contextlib\nwith contextlib.suppress(TypeError):\n    7\n    ()[0]: int = 5", 7),
        ("try:\n    7\n    a, b = c = [1, 2]\nexcept ValueError:\n    pass", [1, 2]),
        ("import math", None),
        ("", None),
    ],
)
def test_cell_value_is_the_last_statements(code: str, expected: Any) -> None:
    assert _executor()(code).output == expected


def test_session_state_and_prints() -> None:
    executor = _executor()
    assert executor("n = 1\ndef twice(): return n * 2\nprint('first', end='!')").logs == "first!"
    # A function of an earlier cell reads the name's value of today.
    second = executor("n = 10\ntwice()")
    assert (second.output, second.logs) == (20, "")
    assert executor("def twice(): return -1\ntwice()").output == -1


# ---------------------------------------------------------------------------
# CPython's scoping
# ---------------------------------------------------------------------------


def test_global_and_nonlocal_change_the_outer_name() -> None:
    executor = _executor()
    assert executor("c = 0\ndef bump():\n    global c\n    c += 1\nbump()\nbump()\nc").output == 2
    assert executor("bump()\nc").output == 3
    assert executor(
        "def counter():\n    n = 0\n    def step():\n        nonlocal n\n        n += 1\n        return n\n    return step\n"
        "s = counter()\ns()\ns()"
    ).output == 2


@pytest.mark.parametrize(
    "code, hint",
    [
        ("c = 0\ndef bump():\n    c += 1\nbump()", "Add `global c`"),
        ("def f():\n    n = 0\n    def step():\n        n += 1\n    step()\nf()", "Add `nonlocal n`"),
    ],
)
def test_missing_declaration_names_the_fix(code: str, hint: str) -> None:
    with pytest.raises(InterpreterError, match=hint) as exc_info:
        _executor()(code)
    assert hint in exc_info.value.user_traceback.splitlines()[-1]


def test_unbound_local_without_outer_name_gets_no_hint() -> None:
    with pytest.raises(InterpreterError) as exc_info:
        _executor()("def f():\n    if False: x = 1\n    return x\nf()")
    assert "Add `" not in str(exc_info.value)


@pytest.mark.parametrize(
    "code",
    [
        "def f():\n    global len\n    len = 1\nf()",
        "class A:\n    global print\n    print = 1",
        "def f():\n    global __builtins__\n    __builtins__ = {}\nf()",
        "__builtins__ = {}",
        "def __builtins__(): pass",
        "class __builtins__: pass",
        "import math as __builtins__",
        "from math import pi as __builtins__",
        "try:\n    1 / 0\nexcept ZeroDivisionError as __builtins__: pass",
        # A function compiled in an earlier cell calls these directly.
        "class len: pass",
        "class A:\n    class len: pass",
        "try:\n    1 / 0\nexcept ZeroDivisionError as len: pass",
        "super = 1",
        "def super(): pass",
        "class super: pass",
        "import math as super",
        "def f():\n    global super\n    super = 1",
    ],
)
def test_protected_names_cannot_be_bound(code: str) -> None:
    with pytest.raises(InterpreterError, match="Cannot assign to name"):
        _executor()(code)


def test_class_body_annotations_reach_the_base() -> None:
    code = "from typing import NamedTuple\nclass Pt(NamedTuple):\n    x: int\n    y: int = 2\nPt(1).y"
    assert _executor()(code).output == 2


# ---------------------------------------------------------------------------
# Guards
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("make", [sys._getframe, lambda: test_frame_and_code_objects_never_enter.__code__], ids=["frame", "code"])
@pytest.mark.parametrize(
    "code",
    [
        "get()",
        "list(map(lambda _unused: get(), [1]))",
        "list(map(get, []))\nx = get()",
        "for x in box: pass",
        "[x for x in box]",
        "a, b = box",
        # Not the last statement, whose value is kept through another guard.
        "a, b = box\n0",
        "a, b = *box[:1], 0\n0",
        "(a, b), c = box, 0\n0",
        "box[0]",
        "holder.item",
        "getattr(holder, 'item')",
        "(lambda *a: a)(*box)",
        "(lambda **kw: kw)(k=box[0])",
        "run_named(lambda **kw: kw)",
        "def f(**kw): pass\nrun_named(f)",
        "def f(**kw): pass\nf(k=box[0])",
        "run(lambda x: x)",
        "def f(x): pass\nrun(f)",
        "def f(*xs): pass\nrun(f)",
    ],
)
def test_frame_and_code_objects_never_enter(make: Any, code: str) -> None:
    value = make()
    executor = _executor()
    executor.send_tools({"get": lambda: value, "run": lambda function: function(value), "run_named": lambda function: function(k=value)})
    executor.send_variables({"box": [value, value], "holder": types.SimpleNamespace(item=value)})
    with pytest.raises(InterpreterError, match="Forbidden access to (frame|code) object"):
        executor(code)


def test_guard_cannot_be_named_in_a_string_constant() -> None:
    executor = _executor()
    for text in ("check", "\0:check", "\0" + "0" * 32 + ":check"):
        assert executor(repr(text)).output == text


def test_script_builtins_leave_no_trace_in_the_session() -> None:
    executor = _executor()
    executor("def f(): return len([1])")
    assert "__builtins__" not in executor.state
    # The function keeps working, also when it makes another one in a later cell.
    assert executor("f()").output == 1
    executor("def maker(): return lambda: len([1, 2])")
    assert executor("maker()()").output == 2


@pytest.mark.parametrize("module, name", [("operator", "attrgetter"), ("operator", "methodcaller"), ("string", "Formatter")])
def test_helpers_that_reach_attributes_by_name_are_this_engines(module: str, name: str) -> None:
    executor = _executor()
    found = executor(f"import {module}\nfrom {module} import {name} as one\n[one, {module}.{name}, getattr({module}, '{name}')]").output
    assert {helper.__module__ for helper in found} == {_guards.__name__}


def test_callable_subclass_of_a_module_is_still_checked() -> None:
    with pytest.raises(InterpreterError, match="Forbidden access to module: os"):
        _executor()("import types\nclass M(types.ModuleType):\n    def __call__(self): return 1\nM('os')")


def test_verdict_is_not_shared_by_name_between_objects() -> None:
    """A method that passed the policy does not vouch for another callable stored under the same name."""
    executor = _executor()
    executor("class Q(list): pass\nq = Q()\nfor _unused in range(3): q.append(1)")
    executor.send_variables({"raw": eval})
    setattr(executor.state["q"], "append", eval)
    with pytest.raises(InterpreterError, match="eval"):
        executor("q.append('1')")


def test_tool_result_is_checked_when_c_code_calls_the_tool() -> None:
    executor = _executor()
    executor.send_tools({"get": lambda _unused: sys.modules["os"]})
    with pytest.raises(InterpreterError, match="Forbidden access to module: os"):
        executor("list(map(get, [1]))")


def test_unpacking_an_endless_iterator_stops_at_the_number_of_targets() -> None:
    with pytest.raises(InterpreterError, match="too many values to unpack"):
        _executor()("import itertools\na, b = itertools.count()")


def test_pandas_eval_and_query_see_only_the_names_they_are_given() -> None:
    pytest.importorskip("pandas")
    executor = _executor()
    executor("import pandas as pd\ndf = pd.DataFrame({'a': [1, 9]})\nx = 3")
    assert executor("df.query('a > 3')['a'].tolist()").output == [9]
    assert executor("df.query('a > @x', local_dict={'x': x})['a'].tolist()").output == [9]
    for code in ("df.query('a > @x')", "df.eval('a + @_gates')", "pd.eval('x + 1')", "list(map(df.query, ['a > @x']))"):
        with pytest.raises(InterpreterError, match="is not defined"):
            executor(code)


@pytest.mark.parametrize(
    "module, code, expected",
    [
        ("sympy", "str(sympy.sympify('2*x + x'))", "3*x"),
        ("sympy", "str(sympy.simplify('sin(x)**2 + cos(x)**2').subs('x', 3))", "1"),
        ("sympy", "sympy.lambdify('x', 'sqrt(x) + abs(x)')(4)", 6.0),
        ("patsy", "patsy.dmatrix('x + center(x)', {'x': [1.0, 2.0]}).shape", (2, 3)),
        # A variable with the name of a builtin function.
        ("sympy", "str(sympy.sympify('id + 1', locals={'id': sympy.Symbol('id')}))", "id + 1"),
        ("sympy", "str(sympy.parse_expr('id + 1', local_dict={'id': sympy.Symbol('id')}, evaluate=False))", "id + 1"),
        ("sympy", "sympy.lambdify(sympy.Symbol('id'), sympy.Symbol('id') + 1)(2)", 3),
        ("patsy", "patsy.dmatrix('id', {'id': [1.0, 2.0]}).tolist()", [[1.0, 1.0], [1.0, 2.0]]),
        ("patsy", "import pandas\npatsy.dmatrix('id - 1', pandas.DataFrame({'id': [1.0, 2.0]})).tolist()", [[1.0], [2.0]]),
    ],
)
def test_formulas_given_as_text_work(module: str, code: str, expected: Any) -> None:
    pytest.importorskip(module)
    assert _executor()(f"import {module}\n{code}").output == expected


@pytest.mark.parametrize(
    "module, code",
    [
        ("sympy", "sympy.sympify('open')"),
        ("sympy", "sympy.parse_expr('open', evaluate=False)"),
        ("sympy", "sympy.lambdify('x', 'open(x)')"),
        ("patsy", "patsy.dmatrix('open', {'x': [1.0]})"),
    ],
)
def test_text_that_breaks_the_scripts_rules_is_refused(module: str, code: str) -> None:
    pytest.importorskip(module)
    with pytest.raises(InterpreterError, match="Forbidden"):
        _executor()(f"import {module}\n{code}")


@pytest.mark.parametrize(
    "module, code",
    [
        ("sympy", "from sympy.parsing.sympy_parser import eval_expr\neval_expr('open', {}, {})"),
        ("patsy", "from patsy import EvalEnvironment\nenv = EvalEnvironment([{}])\nenv.eval('open')"),
    ],
)
def test_a_new_process_checks_from_the_first_use(module: str, code: str) -> None:
    pytest.importorskip(module)
    script = f"""
from plugin.contrib.compiled_python_executor._gates import InterpreterError
from plugin.contrib.compiled_python_executor.executor import SandboxExecutor
executor = SandboxExecutor(additional_authorized_imports=["*"])
executor.send_tools({{}})
try:
    executor({code!r})
except InterpreterError as error:
    print(error)
"""
    done = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=60)
    assert "Forbidden name in code given as text: open" in done.stdout, done.stderr


def _check(text: str, *namespaces: Any, mode: str = "eval") -> dict[str, Any]:
    return _gates._check_code(compile(text, "<text>", mode), *namespaces)


@pytest.mark.parametrize("text", ["open(x)", "x.__class__", "__loader__", "f(getattr)", "[eval for x in y]", "[0 for open in x] + [open(1)]"])
def test_code_given_as_text_gets_the_scripts_rules(text: str) -> None:
    with pytest.raises(InterpreterError, match="Forbidden"):
        _check(text)


@pytest.mark.parametrize("text", ["import os", "from os import path", "def f():\n    return vars()", "def f():\n    import os"])
def test_statements_given_as_text_get_the_scripts_rules(text: str) -> None:
    with pytest.raises(InterpreterError, match="Forbidden"):
        _check(text, mode="exec")


@pytest.mark.parametrize("text", ["x**2 + y", "Integer(2)*Symbol('x').diff(y)", "abs(x) + max(x, y)", "'__class__'", "(lambda id: id + 1)(2)"])
def test_ordinary_text_is_left_alone(text: str) -> None:
    assert _check(text) == {}


def test_a_variable_may_have_the_name_of_a_builtin() -> None:
    assert _check("id + x", {}, {"id": 2}) == {"id": 2}
    for text, variables in (("id + x", {"id": id}), ("id + x", {"x": 1}), ("(lambda: id)()", {"id": 2})):
        with pytest.raises(InterpreterError, match="Forbidden name"):
            _check(text, variables)


def test_numpy_file_functions_find_open(tmp_path: Any) -> None:
    pytest.importorskip("numpy")
    executor = _executor()
    executor.send_variables({"path": str(tmp_path / "a.bin")})
    code = "import numpy as np\nnp.array([1, 2], dtype='u1').tofile(path)\nnp.fromfile(path, dtype='u1').tolist()"
    assert executor(code).output == [1, 2]
    for array in ("np.rec.array([(1,)], dtype=[('a', 'u1')])", "np.char.array(['a'])", "np.arange(2).view(Mine)"):
        executor(f"import numpy as np\nclass Mine(np.ndarray): pass\n{array}.tofile(path)")
        assert (tmp_path / "a.bin").stat().st_size
    assert executor("np.ndarray.tofile(np.arange(5, dtype='u1'), path)\nnp.fromfile(path, dtype='u1').tolist()").output == [0, 1, 2, 3, 4]


def test_library_code_cannot_pass_a_lambda_an_unguarded_function() -> None:
    """A lambda cannot rebind its parameter to the guarded version, and passing it on to C code goes past ``callee``."""
    find = "import inspect, io, itertools\nms = [m for m in inspect.getmembers(io) if m[0] == 'open']\n"
    for use in (
        "itertools.starmap(lambda n, v: list(map(v, ['/etc/hostname'])), ms)",
        "[(lambda **kw: kw['open']('/etc/hostname'))(**dict(ms))]",
    ):
        with pytest.raises(InterpreterError, match="Forbidden"):
            _executor()(f"{find}list({use})")


@pytest.mark.parametrize(
    "code, value",
    [
        ("list(map(lambda f: f('ab'), [str.upper, len]))", ["AB", 2]),
        ("list(map(lambda f: f(1), ['{}'.format]))", ["1"]),
        ("(lambda *, f: f('ab'))(f=len)", 2),
        # Both have a guarded version, which the script already holds when it passes them.
        ("import io\n(lambda f: 1)(io.open)", 1),
        ("import operator\n(lambda f: f(1j))(operator.attrgetter('imag'))", 1.0),
    ],
)
def test_lambda_takes_the_functions_a_script_holds(code: str, value: Any) -> None:
    assert _executor()(code).output == value


def test_lambda_takes_a_guarded_function_from_an_earlier_cell() -> None:
    pytest.importorskip("numpy")
    executor = _executor()
    executor("import numpy as np\nread, load = np.fromfile, np.load")
    assert executor("(lambda f, g: 1)(read, load)").output == 1


def test_lambda_takes_open_with_the_file_setting(tmp_path: Any) -> None:
    (tmp_path / "a.txt").write_text("text")
    code = "(lambda f: f(path).read())(open)"
    res = sandbox_run(code, bindings={"path": str(tmp_path / "a.txt")}, sandbox_policy={"files": True})
    assert res.get("result") == "text", res


@pytest.mark.skipif(sys.version_info < (3, 12), reason="Type parameters are syntax from Python 3.12 on")
def test_type_parameter_expressions_do_not_run() -> None:
    escape = "(x for x in [1]).gi_frame.f_builtins['__import__']('os').getcwd()"
    with pytest.raises(InterpreterError, match="TypeVar is not supported on line 1"):
        _executor()(f"class A[T, U = {escape}]: pass\nA[int]" if sys.version_info >= (3, 13) else f"class A[T: {escape}]: pass")


# ---------------------------------------------------------------------------
# Time limit
# ---------------------------------------------------------------------------

_ENDLESS = [
    "while True: pass",
    "while True:\n    try:\n        while True: pass\n    except BaseException: pass",
    "while True:\n    try:\n        while True: pass\n    finally:\n        continue",
    "def f():\n    try:\n        while True: pass\n    finally:\n        return 1\nwhile True: f()",
    "class C:\n    def __enter__(self): return self\n    def __exit__(self, *exc): return True\nwhile True:\n    with C():\n        while True: pass",
    "import contextlib\nwhile True:\n    with contextlib.suppress(BaseException):\n        while True: pass",
    "import itertools\nsum(1 for _unused in itertools.count())",
    "import itertools\nsum(map(lambda _unused: 1, itertools.count()))",
    "def f(n):\n    try:\n        f(n + 1)\n        f(n + 1)\n    finally:\n        return 1\nf(0)",
    "class E(Exception):\n    def __str__(self):\n        while True: pass\nraise E()",
]


@pytest.mark.nightly
@pytest.mark.parametrize(
    "code, alarm",
    # Off the main thread, and on Windows, the limit comes from another thread; a few shapes are enough there.
    [(code, True) for code in _ENDLESS] + [(code, False) for code in _ENDLESS[:3]],
)
@pytest.mark.filterwarnings("ignore::SyntaxWarning")
def test_time_limit_stops_a_script_that_discards_it(monkeypatch: pytest.MonkeyPatch, code: str, alarm: bool) -> None:
    if not alarm:
        refuse_sigalrm(monkeypatch)
    executor = _executor(timeout_seconds=1)
    with pytest.raises(ExecutionTimeoutError, match=_LIMIT):
        executor(code)
    # The script is gone, so the next cell has its own time.
    assert executor.runner.still_running() is False
    assert executor("1 + 1").output == 2


@pytest.mark.skipif(sys.platform == "win32", reason="No SIGALRM")
@pytest.mark.parametrize(
    "call", ["signal.alarm(0)", "signal.setitimer(signal.ITIMER_REAL, 0)", "signal.signal(signal.SIGALRM, signal.SIG_IGN)"]
)
def test_script_cannot_change_its_alarm(call: str) -> None:
    with pytest.raises(InterpreterError, match="Forbidden access to function"):
        _executor()(f"import signal\n{call}")


@pytest.mark.skipif(sys.platform == "win32", reason="No SIGALRM")
def test_time_limit_holds_without_the_alarm() -> None:
    executor = _executor(timeout_seconds=1)
    executor.send_tools({"lose_alarm": lambda: signal.setitimer(signal.ITIMER_REAL, 0) and None})
    with pytest.raises(ExecutionTimeoutError, match=_LIMIT):
        executor("lose_alarm()\nwhile True: pass")
    assert executor("1 + 1").output == 2


@pytest.mark.nightly
@pytest.mark.parametrize("alarm", [True, False], ids=["alarm", "thread"])
def test_time_limit_holds_in_a_function_with_other_guards(monkeypatch: pytest.MonkeyPatch, alarm: bool) -> None:
    """A changed policy or tool gives later cells new guards. A function keeps the ones it was compiled with."""
    if not alarm:
        refuse_sigalrm(monkeypatch)
    executor = _executor(timeout_seconds=1)
    executor("def spin():\n    while True:\n        try:\n            while True: pass\n        except Exception: pass")
    executor.authorized_imports = [*executor.authorized_imports, "wave"]
    with pytest.raises(ExecutionTimeoutError, match=_LIMIT):
        executor("spin()")
    assert executor.runner.still_running() is False
    assert executor("1 + 1").output == 2


@pytest.mark.nightly
@pytest.mark.parametrize("library", ["x = 1", "while True:\n    pass"], ids=["loads", "never-loads"])
@pytest.mark.parametrize("alarm", [True, False], ids=["alarm", "thread"])
@pytest.mark.filterwarnings("ignore::SyntaxWarning")
def test_time_limit_holds_for_a_cell_that_loads_a_library(monkeypatch: pytest.MonkeyPatch, library: str, alarm: bool) -> None:
    """A named library runs inside the cell's run, on its time."""
    if not alarm:
        refuse_sigalrm(monkeypatch)
    executor = _executor(timeout_seconds=1)
    assert isinstance(executor, SandboxExecutor)
    executor.send_tools({"load": lambda: executor.evaluate(library, {"__name__": "library"}, "<library>")})
    with pytest.raises(ExecutionTimeoutError, match=_LIMIT):
        executor("import time\nwhile True:\n    try:\n        load()\n        time.sleep(0.05)\n    finally:\n        continue")
    assert executor.runner.still_running() is False
    assert executor("1 + 1").output == 2


@pytest.mark.nightly
@pytest.mark.parametrize("alarm", [True, False], ids=["alarm", "thread"])
def test_timeouts_do_not_chain_while_a_script_unwinds(monkeypatch: pytest.MonkeyPatch, alarm: bool) -> None:
    """CPython walks the chain on every raise, so a long one takes longer than the script's own time."""
    if not alarm:
        refuse_sigalrm(monkeypatch)
    with pytest.raises(ExecutionTimeoutError) as exc_info:
        _executor(timeout_seconds=1)("def f(n):\n    try:\n        while n == 0: pass\n        f(n - 1)\n    finally:\n        f(0)\nf(50)")
    chain: list[BaseException] = []
    link: BaseException | None = exc_info.value
    while link is not None:
        chain.append(link)
        link = link.__context__
    assert len(chain) <= 2


@pytest.mark.skipif(sys.platform == "win32", reason="No SIGALRM")
def test_alarm_during_the_cleanup_leaves_nothing_behind(monkeypatch: pytest.MonkeyPatch) -> None:
    executor = _executor(timeout_seconds=1)
    run = executor.runner
    forget = run._forget_verdicts

    def slow() -> None:
        monkeypatch.setattr(run, "_forget_verdicts", forget)
        time.sleep(5)

    monkeypatch.setattr(run, "_forget_verdicts", slow)
    with pytest.raises(ExecutionTimeoutError, match=_LIMIT):
        executor("class A: pass\nprint(A())")
    assert not run.active and not run.still_running() and not run._verdicts
    # The time stays up, so that a thread the script left behind stops. The next run starts with its own.
    assert run.expired()
    assert "__builtins__" not in executor.state
    following = executor("print('next')\n1 + 1")
    assert (following.output, following.logs) == (2, "next\n")


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_thread_a_script_started_stops_at_the_deadline() -> None:
    executor = _executor(timeout_seconds=1)
    code = "import threading\ndef spin():\n    while True: pass\nt = threading.Thread(target=spin, daemon=True)\nt.start()\n1"
    try:
        assert executor(code).output == 1
        executor.state["t"].join(10)
        assert not executor.state["t"].is_alive()
    finally:
        executor.runner.expire()  # so that a failure leaves no thread spinning
        if "t" in executor.state:
            executor.state["t"].join(10)
    assert executor("1 + 1").output == 2


@pytest.mark.nightly
def test_script_left_running_on_its_thread_blocks_the_next_one(monkeypatch: pytest.MonkeyPatch) -> None:
    refuse_sigalrm(monkeypatch)
    release = threading.Event()
    executor = _executor(timeout_seconds=1, runner=Runner(drain_on_timeout=False))
    executor.send_tools({"wait": release.wait})
    try:
        with pytest.raises(ExecutionTimeoutError, match=_LIMIT):
            executor("print('old')\nwait()")
        with pytest.raises(InterpreterError, match="still running"):
            executor("1 + 1")
        assert _gates.print_outputs_from_state(executor.state) == ""
    finally:
        release.set()
        still_running = executor.runner.drain()
    assert still_running is False
    assert executor("1 + 1").output == 2


def test_two_threads_with_their_own_runners_keep_their_own_deadlines() -> None:
    slow, quick = _executor(timeout_seconds=60), _executor(timeout_seconds=5)
    entered, release = threading.Event(), threading.Event()
    slow.send_tools({"wait": lambda: entered.set() or release.wait(30)})
    deadlines: list[float | None] = []
    quick.send_tools({"note": lambda: deadlines.append(quick.runner.deadline)})
    outputs: list[Any] = []
    thread = threading.Thread(target=lambda: outputs.append(slow("wait()\n'slow'").output))
    thread.start()
    try:
        assert entered.wait(30)
        assert quick("note()\n'quick'").output == "quick"
        slow_deadline = slow.runner.deadline
    finally:
        release.set()
        thread.join()
    assert outputs == ["slow"]
    assert deadlines[0] is not None and slow_deadline is not None
    assert deadlines[0] < slow_deadline


def test_second_thread_on_a_busy_runner_is_refused() -> None:
    """Taken for a library of the running script, it would write its names and value into that script's state."""
    executor = _executor()
    errors: list[InterpreterError] = []

    def intrude() -> None:
        try:
            executor("value = 'intruder'\nvalue")
        except InterpreterError as exc:
            errors.append(exc)

    def run_intruder() -> None:
        thread = threading.Thread(target=intrude)
        thread.start()
        thread.join()

    executor.send_tools({"run_intruder": run_intruder})
    cell = executor("value = 'cell'\nprint('mine')\nrun_intruder()\nvalue")
    assert (cell.output, cell.logs) == ("cell", "mine\n")
    assert len(errors) == 1
    assert "Another thread" in str(errors[0])


@pytest.mark.nightly
@pytest.mark.skipif(sys.platform == "win32", reason="No SIGALRM")
def test_watchdog_ends_with_its_deadline_and_the_next_run_gets_one() -> None:
    executor = _executor(timeout_seconds=1)
    executor.send_tools({"lose_alarm": lambda: signal.setitimer(signal.ITIMER_REAL, 0) and None})
    assert executor("1").output == 1
    watchdog = executor.runner._watchdog
    assert watchdog is not None
    watchdog.join(10)
    assert not watchdog.is_alive()
    # A slot that still held the ended thread would leave the next run without a watchdog.
    assert executor.runner._watchdog is None
    with pytest.raises(ExecutionTimeoutError, match=_LIMIT):
        executor("lose_alarm()\nwhile True: pass")


def test_fallback_thread_sees_the_callers_context(monkeypatch: pytest.MonkeyPatch) -> None:
    refuse_sigalrm(monkeypatch)
    session: ContextVar[str] = ContextVar("session", default="none")
    executor = _executor()
    executor.send_tools({"session": session.get})
    token = session.set("calc:1")
    try:
        assert executor("session()").output == "calc:1"
    finally:
        session.reset(token)


@pytest.mark.parametrize("alarm", [True, False], ids=["alarm", "thread"])
def test_timeout_traceback_shows_where_the_script_was(monkeypatch: pytest.MonkeyPatch, alarm: bool) -> None:
    if not alarm:
        refuse_sigalrm(monkeypatch)
    with pytest.raises(ExecutionTimeoutError) as exc_info:
        _executor(timeout_seconds=1)("def spin():\n    while True:\n        pass\n\nspin()")
    files = [line for line in exc_info.value.user_traceback.splitlines() if line.startswith("  File ")]
    assert files[0] == '  File "<sandbox>", line 5, in <module>'
    assert files[-1].endswith(", in spin")


def test_host_stop_passes_a_suppressing_manager() -> None:
    class HostStop(BaseException):
        pass

    def stop() -> None:
        raise HostStop

    executor = _executor()
    executor.send_tools({"stop": stop})
    with pytest.raises(HostStop):
        executor("class C:\n    def __enter__(self): pass\n    def __exit__(self, *exc): return True\nwith C(): stop()")


@pytest.mark.parametrize(
    "body, error, end",
    [
        ("pass", None, "commit"),
        ("1 / 0", InterpreterError, "rollback"),
        ("raise SystemExit(1)", SystemExit, "rollback"),
        ("while True: pass", ExecutionTimeoutError, "rollback"),
    ],
)
def test_context_manager_learns_how_its_block_ended(body: str, error: type[BaseException] | None, end: str) -> None:
    log: list[str] = []

    @contextlib.contextmanager
    def tx() -> Any:
        try:
            yield
        except BaseException:
            log.append("rollback")
            raise
        log.append("commit")

    executor = _executor(timeout_seconds=1)
    executor.send_tools({"tx": tx})
    with pytest.raises(error) if error else contextlib.nullcontext():
        executor(f"with tx():\n    {body}")
    assert log == [end]


def test_scripts_own_manager_sees_the_exit_but_cannot_suppress_it() -> None:
    executor = _executor()
    with pytest.raises(SystemExit):
        executor(
            "seen = []\nclass C:\n    def __enter__(self): pass\n"
            "    def __exit__(self, kind, exc, trace):\n        seen.append(kind)\n        return True\n"
            "with C(): raise SystemExit(1)"
        )
    assert executor.state["seen"] == [SystemExit]


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


def test_traceback_has_the_scripts_lines_and_no_host_path() -> None:
    executor = _executor()
    executor("def div(x):\n    return 1 / x")
    with pytest.raises(InterpreterError) as exc_info:
        executor("xs = [1,\n      div(0)]")
    assert str(exc_info.value) == "Code execution failed at line 2, in 'xs = [1,' due to: ZeroDivisionError: division by zero"
    assert exc_info.value.user_traceback.splitlines() == [
        "Traceback (most recent call last):",
        '  File "<sandbox>", line 2, in <module>',
        "    div(0)]",
        '  File "<earlier cell>", line 2, in div',
        "    return 1 / x",
        "ZeroDivisionError: division by zero",
    ]


def test_misspelt_function_gets_a_suggestion() -> None:
    with pytest.raises(InterpreterError, match=r"Forbidden function evaluation: 'compte' .*Maybe you meant .*\['compute'\]"):
        _executor()("def compute(x): return x\ncompte(3)")


@pytest.mark.parametrize("step", [".missing", ".replace(1)", ".index('z')"])
def test_traceback_names_the_line_of_the_failing_step_of_a_chain(step: str) -> None:
    with pytest.raises(InterpreterError) as exc_info:
        _executor()(f"r = (\n    'a'\n    .upper()\n    {step}\n    .lower()\n)")
    assert exc_info.value.user_traceback.splitlines()[1:3] == ['  File "<sandbox>", line 4, in <module>', f"    {step}"]


def test_error_names_the_statement_of_an_attribute_that_python_normalizes() -> None:
    """U+FDF2 is three bytes in the source and eight once normalized."""
    with pytest.raises(InterpreterError, match="failed at line 1, in 'x.\ufdf2'"):
        _executor()("x = 1; x.\ufdf2")


def test_frame_without_a_line_is_shown_at_line_one() -> None:
    """The alarm can stop a script at its very first instruction."""
    source = engine._Source("<t>", "x = 1")
    ((_entry, node),) = engine._script_frame(compile("x = 1", "<t>", "exec").replace(co_consts=(source,)), 0)
    assert node.lineno == 1


def test_expression_too_deep_for_the_rewrite_is_refused_without_its_text() -> None:
    with pytest.raises(InterpreterError) as exc_info:
        _executor()("+".join(["1"] * 900))
    assert str(exc_info.value) == "Code parsing failed: expression is too deeply nested"


@pytest.mark.parametrize("name", ["[1]", "S('zz')"])
def test_name_error_with_a_name_that_is_no_plain_string(name: str) -> None:
    with pytest.raises(InterpreterError, match="is not defined"):
        _executor()(f"class S(str):\n    def __hash__(self): raise ValueError('boom')\nname = {name}\nraise NameError(f\"name '{{name}}' is not defined\", name=name)")


def test_name_hint_does_not_suggest_the_missing_name() -> None:
    executor = _executor()
    assert isinstance(executor, SandboxExecutor)
    library: dict[str, Any] = {"__name__": "library"}
    executor.evaluate("def price(): return rate + 1", library, "<library>")
    executor.state["price"] = library["price"]
    with pytest.raises(InterpreterError, match="name 'rate' is not defined") as exc_info:
        executor("rate = 2\nprice()")
    assert "'rate'," not in str(exc_info.value) and "['rate'" not in str(exc_info.value)


@pytest.mark.parametrize(
    "code, line, statement",
    [
        ("a = 1; b = a / 0; c = 2", 1, "b = a / 0"),
        ("def f(): return 1 / 0\nx = 1; f(); y = 2", 2, "f()"),
        ("if True: x = 1; 1 / 0\ny = 2", 1, "if True: x = 1; 1 / 0"),
        ("a = 'é'; [1,\n1 / 0]", 2, "[1,"),
        ("x = 0\nfor i in [1]:\r\n    x += i\n    1 / 0", 4, "for i in [1]:"),
    ],
)
def test_error_names_the_line_and_the_statement_that_failed(code: str, line: int, statement: str) -> None:
    with pytest.raises(InterpreterError) as exc_info:
        _executor()(code)
    assert str(exc_info.value).startswith(f"Code execution failed at line {line}, in '{statement}' due to: ")


@pytest.mark.parametrize(
    "code, text",
    [
        ("total = 1\ntotl", "Maybe you meant one of these variables instead: \\['total'\\]"),
        ("open('x')", "Forbidden function evaluation: 'open'"),
        ("dir()", "wa\\.help\\(\\)"),
        ("global x\nimport subprocess", "Import of subprocess is not allowed"),
    ],
)
def test_error_text_says_what_to_do(code: str, text: str) -> None:
    with pytest.raises(InterpreterError, match=text) as exc_info:
        _executor()(code)
    assert exc_info.value.user_traceback.startswith("Traceback (most recent call last):")


# ---------------------------------------------------------------------------
# Caches
# ---------------------------------------------------------------------------


def test_rebinding_a_tool_in_the_session_is_seen_by_a_cached_cell() -> None:
    executor = _executor()
    assert executor("len([1, 2])").output == 2
    executor("def len(x): return 'mine'")
    assert executor("len([1, 2])").output == "mine"


def test_custom_tools_follow_the_executor() -> None:
    executor = _executor()
    executor.custom_tools["helper"] = lambda: 1
    executor("def call(): return helper()")
    executor.custom_tools["helper"] = lambda: 2
    assert executor("call()").output == 2
    executor.custom_tools.clear()
    with pytest.raises(InterpreterError, match="helper"):
        executor("call()")


def test_session_is_released_when_its_executor_goes() -> None:
    """The guards outlive a session, and a class of a script holds its globals, so no verdict may hold the class."""
    executor = _executor()
    executor("class A:\n    def __call__(self): return self\n    def me(self): return self\nclass Big: pass\nbig = Big()\na = A()\na.me()()\ntype(a)()")
    big = weakref.ref(executor.state["big"])
    del executor
    gc.collect()
    assert big() is None


class _Indexer:
    """Like ``df.iloc``: a callable that is new on every read and holds its frame."""

    def __init__(self, frame: Any) -> None:
        self.frame = frame

    def __call__(self) -> int:
        return 0

    def __getitem__(self, key: Any) -> int:
        return 0


class _Frame:
    @property
    def iloc(self) -> _Indexer:
        return _Indexer(self)


@pytest.mark.parametrize("use", ["iloc[0]", "iloc()"])
def test_indexer_does_not_keep_its_frame_until_the_run_ends(use: str) -> None:
    executor = _executor()
    frames: weakref.WeakSet[_Frame] = weakref.WeakSet()

    def frame() -> _Frame:
        made = _Frame()
        frames.add(made)
        return made

    executor.send_tools({"frame": frame, "alive": lambda: len(frames)})
    assert executor(f"for _i in range(5): frame().{use}\nalive()").output == 0


def test_verdicts_of_one_run_are_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    for module in (engine, _guards):
        monkeypatch.setattr(module, "_MAX_VERDICTS", 50)
    executor = _executor()
    noted: list[int] = []
    executor.send_tools({"count": lambda: noted.append(len(executor.runner._verdicts))})
    assert executor("def make(i):\n    class A:\n        def me(self): return i\n    return A()\nt = 0\n"
                    "for i in range(200):\n    t += make(i).me()\n    count()\nt").output == sum(range(200))
    assert 0 < max(noted) <= 50
    assert not executor.runner._verdicts


def test_replacements_hold_while_old_verdicts_are_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    """The alarm can stop the script in the middle of it, and the guards serve later cells."""
    for module in (engine, _guards):
        monkeypatch.setattr(module, "_MAX_VERDICTS", 50)
    executor = _executor()
    seen: list[Any] = []
    kept: list[Any] = []

    def watch(value: Any) -> None:
        guards = next(reversed(executor.runner._guard_sets.values()))
        kept.append(weakref.ref(value, lambda _ref: seen.append(guards.table["check"](str.format))))

    executor.send_tools({"watch": watch})
    executor("import functools\nwatch(functools.partial(abs, 0))\nmany = [functools.partial(abs, i) for i in range(100)]")
    assert len(seen) == 1
    assert seen[0] is not str.format


def test_no_script_code_runs_when_verdicts_are_dropped() -> None:
    """A set of types calls the ``__hash__`` of their metaclass."""
    executor = _executor()
    calls: list[str] = []
    executor.send_tools({"note": calls.append})
    executor(
        "class M(type):\n    def __hash__(cls):\n        note('hash')\n        return 1\n"
        "class A(metaclass=M):\n    def me(self): return self\n[A()][0].me()\nnote('end')"
    )
    assert "hash" in calls
    assert calls[-1] == "end"


def test_compiled_cells_are_reused_and_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(engine, "_MAX_CODES", 2)
    executor = _executor()
    for code in ("1", "2", "2", "3"):
        executor(code)
    (guards,) = executor.runner._guard_sets.values()
    assert [key[0] for key in guards.codes] == ["2", "3"]


# ---------------------------------------------------------------------------
# Selecting the engine
# ---------------------------------------------------------------------------


def test_global_in_an_init_function_ends_with_its_namespace() -> None:
    from plugin.scripting.venv.venv_sandbox import reset_sandbox_session

    init = "_n = 0\nn = 0\ndef bump():\n    global _n, n, extra\n    _n += 1\n    n = extra = _n\n    return n"
    cell = "[bump(), bump(), n]"
    sid = "calc:init-global"

    def run(session_id: str | None) -> Any:
        return sandbox_run(cell, session_id=session_id, init_script=init, init_session_id=f"{sid}:init")["result"]

    try:
        assert [run(None), run(None)] == [[1, 2, 0], [1, 2, 0]]
        # A shared namespace keeps the change, and so do the functions it was seeded with.
        assert [run(sid), run(sid)] == [[1, 2, 0], [3, 4, 0]]
    finally:
        reset_sandbox_session(sid)


def test_result_stored_through_global_is_the_cells_value(fresh_sandbox_sessions) -> None:
    sid = "calc:global-result"
    assert sandbox_run("result = 5", session_id=sid)["result"] == 5
    assert sandbox_run("def setr():\n    global result\n    result = 5\nsetr()", session_id=sid)["result"] == 5
    # A function that only reads the name leaves the last expression as the value.
    assert sandbox_run("def double():\n    global result\n    return result * 2\ndouble()", session_id=sid)["result"] == 10


def test_global_that_is_only_read_keeps_its_auto_import() -> None:
    pytest.importorskip("numpy")
    assert sandbox_run("def f():\n    global np\n    return int(np.sum([1, 2]))\nf()").get("result") == 3


_SETR = "def setr():\n    global result\n    result = 5\n"


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        (_SETR + "42", 42),
        (_SETR + "def go(): setr()\n42", 42),
        (_SETR + "def go(): setr()\ngo()", 5),
        (_SETR + "list(map(lambda i: setr(), [1]))", 5),
        (_SETR + "[setr() for _ in [1]]", 5),
        (_SETR + "xs = [setr() for _ in [1]]\n42", 5),
        ("class C:\n    global result\n    result = 5\n42", 5),
        ("class C:\n    class D:\n        global result\n        result = 5\n42", 5),
        (_SETR + "class C:\n    x = (lambda: setr())()\n42", 5),
        ("class C:\n    def m():\n        global result\n        result = 5\n    m()\n42", 5),
        (_SETR.replace("setr", "genexpr") + "genexpr()\n42", 5),
        ("class C:\n    def setr(self):\n        global result\n        result = 5\n42", 42),
        ("def f():\n    global result\n    def g():\n        result = 0\n        return result\n    return g() + result + 1\nf()", 6),
    ],
    ids=[
        "unused",
        "unused-caller",
        "through-caller",
        "in-lambda",
        "in-comprehension",
        "in-assigned-comprehension",
        "class-body",
        "nested-class-body",
        "class-body-lambda",
        "class-body-calls-its-function",
        "named-genexpr",
        "unused-method",
        "inner-local",
    ],
)
def test_global_result_store_counts_only_if_the_cell_uses_it(fresh_sandbox_sessions, code: str, expected: int) -> None:
    sid = "calc:global-result-used"
    assert sandbox_run("result = 5", session_id=sid)["result"] == 5
    assert sandbox_run(code, session_id=sid).get("result") == expected


@pytest.mark.parametrize(
    "code",
    [
        "def f():\n    global np\n    def g():\n        np = 0\n    return int(np.sum([1, 2]))\nf()",
        "def f():\n    global np\n    np = 0\nint(np.sum([1, 2]))",
    ],
    ids=["inner-local", "unused"],
)
def test_global_store_that_does_not_run_keeps_the_auto_import(code: str) -> None:
    pytest.importorskip("numpy")
    assert sandbox_run(code).get("result") == 3


@pytest.mark.parametrize(
    "type_expr",
    ["CodeType", "FunctionType", "FrameType", "CellType", "TracebackType"],
)
def test_dangerous_types_module_classes_are_refused(type_expr: str) -> None:
    res = sandbox_run(f"import types\ntypes.{type_expr}")
    assert res["status"] == "error"
    assert "Forbidden access to type:" in res.get("message", "")


def test_codetype_and_starred_call_args_are_guarded(tmp_path: Any) -> None:
    secret = tmp_path / "secret.txt"
    secret.write_text("secret", encoding="utf-8")
    donor = compile("'ESCAPED:' + __import__('os').getcwd()", "<x>", "eval")
    fields = [
        donor.co_argcount, donor.co_posonlyargcount, donor.co_kwonlyargcount,
        donor.co_nlocals, donor.co_stacksize, donor.co_flags, donor.co_code,
        donor.co_consts, donor.co_names, donor.co_varnames, donor.co_filename,
        donor.co_name, donor.co_qualname, donor.co_firstlineno,
        donor.co_linetable, donor.co_exceptiontable, donor.co_freevars, donor.co_cellvars,
    ]
    cols = ", ".join(repr((value,)) for value in fields)
    res = sandbox_run(
        f"import types\ncols = [{cols}]\ncodes = list(map(types.CodeType, *cols))\ng = types.FunctionType(*codes, {{}})\ng()",
        sandbox_policy={"files": False, "network": False, "os": False},
    )
    assert res["status"] == "error"
    assert "Forbidden access to type: code" in res.get("message", "")

    # Starred argument expansion checks elements even when calling a direct tool like list().
    ex = SandboxExecutor(additional_authorized_imports=[])
    ex.send_tools({})
    ex.state["smuggled"] = [donor]
    with pytest.raises(InterpreterError, match="Forbidden access to code object"):
        ex("tuple(*smuggled)")


def test_methodtype_cache_does_not_return_unwrapped_bound_method(tmp_path: Any) -> None:
    secret = tmp_path / "secret.txt"
    secret.write_text("secret", encoding="utf-8")
    code = f"""
import pathlib
p = pathlib.Path({str(secret)!r})
try:
    pathlib.Path.read_text(p)
except Exception:
    pass
p.read_text()
"""
    res = sandbox_run(code, sandbox_policy={"files": False, "network": False, "os": False})
    assert res["status"] == "error"
    assert "Forbidden access to function: read_text" in res.get("message", "")


def test_nested_unpack_checks_values_and_preserves_iterators(tmp_path: Any) -> None:
    secret = tmp_path / "secret.txt"
    secret.write_text("secret", encoding="utf-8")
    res_file = sandbox_run(
        f"""
import io, inspect
ms = [m for m in inspect.getmembers(io) if m[0] == 'open']
((name, raw_open),) = ms
list(map(raw_open, [{str(secret)!r}]))[0].read()
""",
        sandbox_policy={"files": False, "network": False, "os": False},
    )
    assert res_file["status"] == "error"
    assert "Forbidden access to function: open" in res_file.get("message", "")

    # Starred nested tuple target (``middle`` in _shape/unpack) also checks inner values.
    res_star = sandbox_run(
        f"""
import io, inspect
ms = [m for m in inspect.getmembers(io) if m[0] == 'open']
a, *(b, (name, raw_open)) = [1, 2, ms[0]]
list(map(raw_open, [{str(secret)!r}]))[0].read()
""",
        sandbox_policy={"files": False, "network": False, "os": False},
    )
    assert res_star["status"] == "error"
    assert "Forbidden access to function: open" in res_star.get("message", "")

    res_fmt = sandbox_run(
        """
import inspect
ms = [m for m in inspect.getmembers(str) if m[0] == 'format']
((name, raw_fmt),) = ms
list(map(raw_fmt, ['{0.__class__.__name__}'], [1]))
""",
    )
    assert res_fmt["status"] == "error"
    assert "Forbidden access to dunder attribute: __class__" in res_fmt.get("message", "")

    res_iter = sandbox_run("a, (b, c) = [1, iter([2, 3])]\n[a, b, c]")
    assert res_iter["status"] == "ok", res_iter
    assert res_iter["result"] == [1, 2, 3]

    res_star_iter = sandbox_run("a, (*b, c) = [1, iter([2, 3, 4])]\n[a, b, c]")
    assert res_star_iter["status"] == "ok", res_star_iter
    assert res_star_iter["result"] == [1, [2, 3], 4]


def test_def_range_in_later_cell_still_checks_loop_items(fresh_sandbox_sessions) -> None:
    sid = "calc:def-range"
    r1 = sandbox_run(
        """
def probe():
    for m in range(1):
        if getattr(m, '__name__', '') == 'plugin.scripting.sandbox':
            return True
    return False
""",
        session_id=sid,
    )
    assert r1["status"] == "ok", r1
    r2 = sandbox_run(
        """
import sys
def range(n):
    return sys.modules.values()
probe()
""",
        session_id=sid,
    )
    assert r2["status"] == "error"
    assert "Forbidden access to module:" in r2.get("message", "")


def test_augassign_checks_subscript_and_attribute_targets(tmp_path: Any) -> None:
    secret = tmp_path / "secret.txt"
    secret.write_text("secret", encoding="utf-8")
    res_open = sandbox_run(
        f"""
import io, inspect, functools, concurrent.futures
ms = dict(m for m in inspect.getmembers(io) if m[0] == 'open')
class Pool(concurrent.futures.ThreadPoolExecutor):
    __radd__ = functools.partialmethod(concurrent.futures.ThreadPoolExecutor.submit, file={str(secret)!r})
with Pool(1) as p:
    ms['open'] += p
    ms['open'].result().read()
""",
        sandbox_policy={"files": False, "network": False, "os": False},
    )
    assert res_open["status"] == "error"
    assert "Forbidden access to function: open" in res_open.get("message", "")

    res_mod = sandbox_run(
        """
import sys, inspect, functools, concurrent.futures
mods = sys.modules.copy()
class Pool(concurrent.futures.ThreadPoolExecutor):
    __radd__ = functools.partialmethod(concurrent.futures.ThreadPoolExecutor.submit, inspect.getmembers)
with Pool(1) as p:
    mods['builtins'] += p
    mods['builtins'].result()
""",
        sandbox_policy={"files": False, "network": False, "os": False},
    )
    assert res_mod["status"] == "error"
    assert "Forbidden access to module: builtins" in res_mod.get("message", "")

    res_frame = sandbox_run("g = (x for x in [1])\ng.gi_frame += 1")
    assert res_frame["status"] == "error"
    assert "Forbidden access to frame object" in res_frame.get("message", "")


def test_sys_internals_and_import_star_super(monkeypatch: Any, tmp_path: Any) -> None:
    res_mod = sandbox_run(
        "import sys\nhas_math = 'math' in sys.modules\nsys.modules['math'] = 1\nhas_math",
    )
    assert res_mod["status"] == "error"
    assert "mappingproxy" in res_mod.get("message", "")

    res_read = sandbox_run("import sys\n'sys' in sys.modules")
    assert res_read["status"] == "ok" and res_read["result"] is True

    for expr in (
        "import sys\nsys.meta_path.insert(0, 1)",
        "import sys\nsys.path_hooks.insert(0, 1)",
        "import sys\nsys.addaudithook(lambda *a: None)",
        "import sys\nsys.setrecursionlimit(500)",
        "import sys\nsys.monitoring",
        "from sys import meta_path",
    ):
        res = sandbox_run(expr)
        assert res["status"] == "error", (expr, res)

    mod_file = tmp_path / "_star_super_mod.py"
    mod_file.write_text("super = lambda *a: 'hijacked'\nval = 42\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, "_star_super_mod", raising=False)
    try:
        ex = SandboxExecutor(additional_authorized_imports=[])
        ex.send_tools({})
        calls = 0
        orig_eval_import = _gates.evaluate_import

        def count_import(*args: Any, **kwargs: Any) -> Any:
            nonlocal calls
            calls += 1
            return orig_eval_import(*args, **kwargs)

        with patch.object(engine._gates, "evaluate_import", side_effect=count_import):
            out = ex("from _star_super_mod import *\n(val, super)")
        assert out.output == (42, super)
        assert calls == 1
    finally:
        sys.modules.pop("_star_super_mod", None)


@pytest.mark.parametrize(
    "func_name",
    [
        "remote_exec",
        "_settraceallthreads",
        "_setprofileallthreads",
        "_dump_tracelets",
        "_clear_type_descriptors",
    ],
)
def test_dangerous_sys_function_is_refused(func_name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    if not hasattr(sys, func_name):
        # Stand in for functions added in newer Python versions with the real function's name and module.
        def standin(*_args: Any) -> None:
            pass

        standin.__name__ = func_name
        standin.__module__ = "sys"
        monkeypatch.setattr(sys, func_name, standin, raising=False)

    # No arguments, so the real function could only raise TypeError if the gate let it through.
    for code in (f"import sys\nsys.{func_name}()", f"from sys import {func_name}\n{func_name}()"):
        res = sandbox_run(code)
        assert res["status"] == "error", (code, res)
        assert f"Forbidden access to function: {func_name}" in res["message"]


@pytest.mark.parametrize(
    ("module", "func_name", "opened_by"),
    [
        ("gc", "get_objects", "gc"),
        ("gc", "get_referrers", "gc"),
        ("gc", "get_referents", "gc"),
        ("gc", "set_debug", "gc"),
        ("threading", "settrace", "sys"),
        ("threading", "setprofile", "sys"),
        ("threading", "settrace_all_threads", "sys"),
        ("threading", "setprofile_all_threads", "sys"),
    ],
)
def test_object_scans_and_thread_hooks_need_an_extra_module(module: str, func_name: str, opened_by: str) -> None:
    if not hasattr(importlib.import_module(module), func_name):
        pytest.skip(f"{module}.{func_name} requires a newer Python")
    # Only read, never called, so no hook is installed if the gate lets it through.
    for code in (f"import {module}\nf = {module}.{func_name}", f"from {module} import {func_name}"):
        res = sandbox_run(code)
        assert res["status"] == "error", (code, res)
        assert f"Forbidden access to function: {func_name}" in res["message"]
        opened = sandbox_run(code, sandbox_policy={"extra_modules": opened_by})
        assert opened["status"] == "ok", (code, opened)


def test_gc_collect_is_allowed() -> None:
    res = sandbox_run("import gc\nresult = (gc.collect() >= 0, isinstance(gc.get_debug(), int))")
    assert res["status"] == "ok", res
    assert res["result"] == [True, True]


def test_gc_callbacks_and_set_debug_leave_worker_clean() -> None:
    prior_callbacks = list(gc.callbacks)
    prior_debug = gc.get_debug()
    try:
        callback_attempts = (
            "import gc\ngc.callbacks.append(lambda phase, info: None)",
            "from gc import callbacks\ncallbacks.append(lambda phase, info: None)",
            "import gc, weakref\nweakref.proxy(gc).callbacks",
            "import gc, inspect\nlist(map(inspect.getattr_static, [gc], ['callbacks']))",
        )
        for code in callback_attempts:
            res = sandbox_run(code)
            assert res["status"] == "error", (code, res)
            assert "Forbidden access to gc.callbacks" in res["message"]
            assert gc.callbacks == prior_callbacks

        debug_res = sandbox_run("import gc\ngc.set_debug(gc.DEBUG_SAVEALL)")
        assert debug_res["status"] == "error", debug_res
        assert "Forbidden access to function: set_debug" in debug_res["message"]
        assert gc.get_debug() == prior_debug

        ex = Executor(policy=Policy(imports=Allow("*")))
        with pytest.raises(CodeError, match="Forbidden access to gc.callbacks"):
            ex.run("import gc\ngc.callbacks.append(lambda phase, info: None)")
        with pytest.raises(CodeError, match="Forbidden access to function: set_debug"):
            ex.run("import gc\ngc.set_debug(gc.DEBUG_SAVEALL)")
        assert gc.callbacks == prior_callbacks
        assert gc.get_debug() == prior_debug

        opened = sandbox_run(
            "import gc\nresult = isinstance(gc.callbacks, list)",
            sandbox_policy={"extra_modules": "gc"},
        )
        assert opened["status"] == "ok", opened
        assert opened["result"] is True
    finally:
        gc.callbacks[:] = prior_callbacks
        gc.set_debug(prior_debug)


@pytest.mark.nightly
def test_abandoned_checked_before_mutation_and_tail_stops() -> None:
    import signal
    from plugin.scripting.venv.venv_sandbox import reset_sandbox_session

    orig_signal = signal.signal

    def no_sigalrm(signum: int, handler: Any) -> Any:
        if signum == signal.SIGALRM:
            raise ValueError("signal only works in main thread")
        return orig_signal(signum, handler)

    # Abandoned check happens before state/script_builtins are touched.
    runner = Runner()
    sentinel_builtins = {"keep": 1}
    sentinel_state: dict[Any, Any] = {"existing": 2}
    with patch.object(runner, "still_running", return_value=True), pytest.raises(InterpreterError, match="still running"):
        engine.evaluate("x = 1", {}, {}, sentinel_state, [], script_builtins=sentinel_builtins, runner=runner)
    assert sentinel_builtins == {"keep": 1}
    assert sentinel_state == {"existing": 2}

    # Post-timeout tail neither calls host tools nor overwrites restored result.
    tool_calls: list[str] = []
    with patch.object(signal, "signal", side_effect=no_sigalrm):
        ex2 = SandboxExecutor(additional_authorized_imports=[], timeout_seconds=1)
        ex2.send_tools({"host_tool": lambda msg: tool_calls.append(msg)})
        with pytest.raises(engine.ExecutionTimeoutError):
            ex2("import time\ntime.sleep(1.3)\nhost_tool('late')\nleaked = 999")
        assert tool_calls == []
        assert "leaked" not in ex2.state

        sid = "calc:timeout-tail"
        reset_sandbox_session(sid)
        try:
            assert sandbox_run("result = 5", session_id=sid, timeout_sec=5)["result"] == 5
            res = sandbox_run("import time\ntime.sleep(1.3)\nresult = 999", session_id=sid, timeout_sec=1)
            assert res["code"] == "EXECUTION_TIMEOUT"
            assert sandbox_run("result", session_id=sid, timeout_sec=5)["result"] == 5
        finally:
            reset_sandbox_session(sid)


def test_exception_with_raising_str_returns_interpreter_error() -> None:
    ex = SandboxExecutor(additional_authorized_imports=[])
    ex.send_tools({})
    with pytest.raises(InterpreterError, match="<exception str\\(\\) failed>"):
        ex("class E(Exception):\n    def __str__(self): raise ZeroDivisionError('boom')\nraise E()")


def test_time_limited_zero_does_not_release_expired_run() -> None:
    ex = SandboxExecutor(additional_authorized_imports=[])
    ex.send_tools({})
    ex("def spin():\n    while True:\n        pass\n")
    ex.runner.expire()
    try:
        with ex.time_limited(0.0):
            assert ex.runner.expired() is True
            with pytest.raises(engine.ExecutionTimeoutError):
                ex.state["spin"]()
    finally:
        ex.runner.end()


def test_failed_at_and_line_node_guards() -> None:
    not_started = ValueError().with_traceback(types.TracebackType(None, sys._getframe(), -1, 7))
    with patch.object(engine, "_source_of", return_value=object()):
        assert engine._failed_at(not_started) == (7, 0)

    source = engine._Source("<t>", "x = 1")
    node = source.line_node(99)
    assert node.lineno == 99 and node.end_col_offset == 0


def test_name_error_hint_for_enclosing_parameter() -> None:
    ex = SandboxExecutor(additional_authorized_imports=[])
    ex.send_tools({})
    with pytest.raises(InterpreterError, match="nonlocal x"):
        ex("x = 100\ndef outer(x):\n    def inner():\n        x += 1\n    inner()\nouter(1)")


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("class C:\n    def x(self):\n        global result\n        result = 5\nx = 42\nx", 42),
        ("class C:\n    def ok(self): return 42\n    def setr(self):\n        global result\n        result = 5\nC().ok()", 42),
        (_SETR + "f = lambda: setr()\n42", 42),
        ("def outer():\n    def inner():\n        global result\n        result = 5\n    return 1\nouter()\n42", 42),
        (_SETR + "def h(a: setr): return 42\nh(1)", 42),
    ],
    ids=[
        "class-method-name-collision",
        "class-other-method",
        "uncalled-lambda",
        "uncalled-nested-fn",
        "param-annotation",
    ],
)
def test_uncalled_scopes_do_not_return_stale_result(fresh_sandbox_sessions, code: str, expected: int) -> None:
    sid = "calc:uncalled-global-scopes"
    assert sandbox_run("result = 5", session_id=sid)["result"] == 5
    assert sandbox_run(code, session_id=sid).get("result") == expected


_CALLED_GLOBAL_G = "def g():\n    global result\n    result = 5\n"
_CALLED_GLOBAL_M = "class C:\n    def run(self):\n        global result\n        result = 5\n"


@pytest.mark.parametrize(
    "body",
    [
        _CALLED_GLOBAL_G + "total = sum(g() or 1 for _ in range(2))",
        _CALLED_GLOBAL_G + "f = lambda: g()\nf()",
        "def outer():\n    def a():\n        global result\n        result = 5\n    def b():\n        a()\n    b()\nouter()",
        "class C:\n    def __enter__(self):\n        global result\n        result = 5\n        return self\n    def __exit__(self, *a):\n        pass\nwith C():\n    pass",
        "class C:\n    def __add__(self, o):\n        global result\n        result = 5\n        return self\nC() + C()",
        "class C:\n    def run(self):\n        global result\n        result = 5\ngetattr(C(), 'run')()",
        "class C:\n    def go(self):\n        self.run()\n    def run(self):\n        global result\n        result = 5\nC().go()",
        _CALLED_GLOBAL_M + "def main():\n    C().run()\nmain()",
        _CALLED_GLOBAL_M + "class D:\n    def go(self):\n        C().run()\nD().go()",
        "class C:\n    def __str__(self):\n        global result\n        result = 5\n        return 'c'\nstr(C())",
        "class C:\n    def __iter__(self):\n        global result\n        result = 5\n        return iter([])\nfor _x in C():\n    pass",
        "class C:\n    def __lt__(self, o):\n        global result\n        result = 5\n        return True\nsorted([C(), C()])",
        _CALLED_GLOBAL_G + "class C:\n    f = lambda self: g()\nC().f()",
        _CALLED_GLOBAL_M + "import operator\noperator.methodcaller('run')(C())",
        _CALLED_GLOBAL_M + "c = C()\nfor n in ('run',):\n    getattr(c, n)()",
    ],
    ids=[
        "genexp-arg",
        "lambda-assigned-then-called",
        "nested-sibling",
        "with-enter",
        "dunder-add",
        "getattr-method",
        "method-via-self",
        "method-inside-function",
        "method-inside-other-class",
        "dunder-str",
        "dunder-iter",
        "dunder-lt",
        "class-body-lambda-attr",
        "methodcaller",
        "getattr-dynamic",
    ],
)
def test_called_global_store_counts_on_repeat_run(fresh_sandbox_sessions, body: str) -> None:
    sid = "calc:called-global-repeat"
    code = body + "\n'done'"
    assert sandbox_run(code, session_id=sid).get("result") == 5
    assert sandbox_run(code, session_id=sid).get("result") == 5


def test_uncalled_nested_global_keeps_auto_import() -> None:
    pytest.importorskip("numpy")
    code = "def outer():\n    def inner():\n        global np\n        np = 0\n    return 1\nouter()\nint(np.sum([1, 2]))"
    assert sandbox_run(code).get("result") == 3


def test_exact_request_deadline_avoids_ceil_overshoot(monkeypatch: pytest.MonkeyPatch, fresh_sandbox_sessions) -> None:
    from plugin.scripting.venv import venv_sandbox as vs
    from plugin.scripting.venv.script_runner import RUNNER

    inject = vs.inject_auto_imports
    armed: list[float | None] = []
    real_monotonic = vs.time.monotonic
    fake_now = [100.0]
    monkeypatch.setattr(vs.time, "monotonic", lambda: fake_now[0])
    monkeypatch.setattr(engine.time, "monotonic", lambda: fake_now[0])

    def slow_inject(executor: Any, code: str) -> None:
        fake_now[0] += 0.9
        inject(executor, code)

    orig_begin = RUNNER.begin

    def record_begin(timeout_seconds: float | None, *, deadline: float | None = None, watchdog_delay: float = 0.1) -> None:
        armed.append(None if deadline is None else deadline + watchdog_delay)
        orig_begin(timeout_seconds, deadline=deadline, watchdog_delay=watchdog_delay)

    monkeypatch.setattr(vs, "inject_auto_imports", slow_inject)
    monkeypatch.setattr(RUNNER, "begin", record_begin)
    res = sandbox_run("1", timeout_sec=2)
    monkeypatch.setattr(vs.time, "monotonic", real_monotonic)
    assert res["status"] == "ok", res
    assert armed[0] == 102.0


def test_cell_init_script_and_library_run_compiled() -> None:
    """Each of the three changes a name through ``global``, so the sum shows that all three ran."""
    from plugin.scripting.venv.venv_sandbox import reset_sandbox_session
    from tests.scripting.test_named_scripts import _helpers_rpc

    bodies = {"Helpers": "n = 0\ndef bump():\n    global n\n    n += 1\n    return n\n"}
    init = "total = 0\ndef add(x):\n    global total\n    total += x\n    return total"
    cell = "import writeragent as wa\nc = 0\ndef f():\n    global c\n    c = add(2) + wa.scripts.Helpers.bump()\nf()\nc"
    sid = "calc:engine"
    try:
        with patch("plugin.scripting.named_scripts.call_host_tool", side_effect=_helpers_rpc(bodies)):
            res = sandbox_run(cell, session_id=sid, init_script=init, init_session_id=f"{sid}:init")
        assert res.get("status") == "ok", res
        assert res.get("result") == 3
    finally:
        reset_sandbox_session(sid)


_SUBINTERPRETER_MODULES = (
    "_interpreters",
    "_interpqueues",
    "_interpchannels",
    "_xxsubinterpreters",
    "_xxinterpchannels",
    "concurrent.interpreters",
    "concurrent.futures.interpreter",
    "_imp",
    "_testcapi",
    "_testinternalcapi",
    "_testlimitedcapi",
)


@pytest.mark.parametrize("mod_name", _SUBINTERPRETER_MODULES)
def test_subinterpreter_imports_refused(mod_name: str) -> None:
    for stmt in (f"import {mod_name}", f"from {mod_name} import create"):
        with pytest.raises(InterpreterError, match="not allowed"):
            _executor()(stmt)


@pytest.fixture
def dotted_subinterp_modules(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ensure concurrent.interpreters and concurrent.futures.interpreter exist (real on 3.14+, synthetic on <=3.13)."""
    if sys.version_info >= (3, 14):
        importlib.import_module("concurrent.interpreters")
        importlib.import_module("concurrent.futures.interpreter")
        return

    fake_interp_mod = types.ModuleType("concurrent.interpreters")

    def _fake_exec(code: str) -> None:
        raise AssertionError(f"should never execute: {code}")

    _fake_exec.__module__ = "concurrent.interpreters"
    fake_interp_mod.exec = _fake_exec  # type: ignore[attr-defined]

    fake_fut_interp = types.ModuleType("concurrent.futures.interpreter")

    class _FakeInterpreterPoolExecutor:
        pass

    _FakeInterpreterPoolExecutor.__module__ = "concurrent.futures.interpreter"
    _FakeInterpreterPoolExecutor.__name__ = "InterpreterPoolExecutor"
    fake_fut_interp.interpreters = fake_interp_mod  # type: ignore[attr-defined]
    fake_fut_interp.InterpreterPoolExecutor = _FakeInterpreterPoolExecutor  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "concurrent.interpreters", fake_interp_mod)
    monkeypatch.setitem(sys.modules, "concurrent.futures.interpreter", fake_fut_interp)
    monkeypatch.setattr(concurrent, "interpreters", fake_interp_mod, raising=False)
    monkeypatch.setattr(
        concurrent.futures, "InterpreterPoolExecutor", _FakeInterpreterPoolExecutor, raising=False
    )
    # Expose a concurrent.interpreters callable on an allowed module so the dotted callable gate is pinned on <=3.13.
    monkeypatch.setattr(concurrent.futures, "_probe_interp_exec", _fake_exec, raising=False)


def test_subinterpreter_direct_escape_and_sys_modules_blocked(tmp_path: Any) -> None:
    marker = tmp_path / "subinterp_escape.txt"
    live_mod = "_interpreters" if sys.version_info >= (3, 13) else "_xxsubinterpreters"
    importlib.import_module(live_mod)

    res_escape = sandbox_run(
        f"import {live_mod} as i\n"
        f"i.exec(i.create(), \"import os; open({str(marker)!r}, 'w').write('escaped')\")",
        sandbox_policy=None,
    )
    assert res_escape["status"] == "error", res_escape
    assert not marker.exists()

    res_sysmod = sandbox_run(f"import sys\nsys.modules[{live_mod!r}]", sandbox_policy=None)
    assert res_sysmod["status"] == "error", res_sysmod
    assert f"Forbidden access to module: {live_mod}" in res_sysmod.get("message", "")


@pytest.mark.usefixtures("dotted_subinterp_modules")
@pytest.mark.parametrize(
    ("snippet", "expected_msg"),
    [
        ("from concurrent import interpreters", "Forbidden access to module: concurrent.interpreters"),
        ("import concurrent\nconcurrent.interpreters", "Forbidden access to module: concurrent.interpreters"),
        ("import sys\nsys.modules['concurrent.interpreters']", "Forbidden access to module: concurrent.interpreters"),
        (
            "import sys\nsys.modules['concurrent.futures.interpreter']",
            "Forbidden access to module: concurrent.futures.interpreter",
        ),
        (
            "from concurrent.futures import InterpreterPoolExecutor",
            "Forbidden access to function: InterpreterPoolExecutor",
        ),
        (
            "import concurrent.futures\nconcurrent.futures.InterpreterPoolExecutor",
            "Forbidden access to function: InterpreterPoolExecutor",
        ),
    ],
    ids=[
        "from-concurrent-interpreters",
        "concurrent-attr",
        "sys-modules-interpreters",
        "sys-modules-futures-interpreter",
        "from-interpreter-pool",
        "attr-interpreter-pool",
    ],
)
def test_subinterpreter_indirect_routes_blocked(snippet: str, expected_msg: str) -> None:
    res = sandbox_run(snippet, sandbox_policy=None)
    assert res["status"] == "error", (snippet, res)
    assert expected_msg in res.get("message", ""), (snippet, res)


@pytest.mark.usefixtures("dotted_subinterp_modules")
def test_subinterpreter_dotted_callable_and_pool_escapes_blocked(tmp_path: Any) -> None:
    marker = tmp_path / "pool_escape.txt"
    if sys.version_info < (3, 14):
        res_dotted_fn = sandbox_run(
            "import concurrent.futures\nconcurrent.futures._probe_interp_exec",
            sandbox_policy=None,
        )
        assert res_dotted_fn["status"] == "error", res_dotted_fn
        assert "Forbidden access to function: _fake_exec" in res_dotted_fn.get("message", "")
        return

    for snippet in (
        "import concurrent.futures\nconcurrent.futures._interpreters",
        (
            "from concurrent.futures import InterpreterPoolExecutor\n"
            "create_ctx, _ = InterpreterPoolExecutor.prepare_context(None, ())\n"
            "w = create_ctx()\nw.initialize()\n"
            f"w.interp.exec(\"open({str(marker)!r}, 'w').write('escaped')\")\nw.finalize()"
        ),
        (
            "from concurrent.futures import InterpreterPoolExecutor\nimport logging.config\n"
            "with InterpreterPoolExecutor(max_workers=1) as ex:\n"
            "    ex.submit(logging.config.dictConfig, {'version': 1, 'handlers': {'h': {"
            f"'()': 'timeit.timeit', 'stmt': \"open({str(marker)!r}, 'w').write('escaped')\", 'number': 1}}}}).result()"
        ),
    ):
        res = sandbox_run(snippet, sandbox_policy=None)
        assert res["status"] == "error", (snippet, res)
        assert not marker.exists()


@pytest.mark.usefixtures("dotted_subinterp_modules")
def test_subinterpreter_dotted_extras_stay_scoped() -> None:
    res_sibling = sandbox_run(
        "from concurrent.futures import InterpreterPoolExecutor",
        sandbox_policy={"extra_modules": "concurrent.futures.thread"},
    )
    assert res_sibling["status"] == "error", res_sibling

    res_opt_in = sandbox_run(
        "from concurrent.futures import InterpreterPoolExecutor\nresult = callable(InterpreterPoolExecutor)",
        sandbox_policy={"extra_modules": "concurrent.futures.interpreter"},
    )
    assert res_opt_in["status"] == "ok", res_opt_in
    assert res_opt_in["result"] is True

    res_other_still_blocked = sandbox_run(
        "from concurrent import interpreters",
        sandbox_policy={"extra_modules": "concurrent.futures.interpreter"},
    )
    assert res_other_still_blocked["status"] == "error", res_other_still_blocked


def test_thread_pool_executor_still_works() -> None:
    res_tpe = sandbox_run(
        "from concurrent.futures import ThreadPoolExecutor\n"
        "with ThreadPoolExecutor(1) as pool:\n"
        "    result = pool.submit(len, [1, 2, 3]).result()",
        sandbox_policy=None,
    )
    assert res_tpe["status"] == "ok", res_tpe
    assert res_tpe["result"] == 3


def test_run_returns_value_and_stdout_and_keeps_state() -> None:
    ex = Executor()
    first = ex.run("print('hello')\nx = base + 1\nx", variables={"base": 41})
    assert first == Result(value=42, stdout="hello\n")
    second = ex.run("x * 2")
    assert second == Result(value=84, stdout="")
    assert ex.state["x"] == 42


def test_code_timeout_carries_the_user_traceback() -> None:
    ex = Executor(timeout=0.1)
    with pytest.raises(CodeTimeout) as exc_info:
        ex.run("def spin():\n    while True:\n        pass\nspin()")
    assert isinstance(exc_info.value, CodeError)
    assert "spin" in exc_info.value.user_traceback
    assert "<sandbox>" in exc_info.value.user_traceback

    with pytest.raises(CodeTimeout, match="ran past its deadline"):
        ex.run("while True:\n    pass", deadline=time.monotonic() + 0.05)


def test_thread_mode_leaves_a_stuck_script_and_refuses_the_next() -> None:
    release = threading.Event()
    runner = Runner(drain_on_timeout=False)
    ex = Executor(functions={"block": release.wait}, timeout=0.1, interrupt="thread", runner=runner)
    try:
        with pytest.raises(CodeTimeout):
            ex.run("block()")
        with pytest.raises(CodeError, match="still running"):
            ex.run("1 + 1")
    finally:
        release.set()
        assert runner.drain() is False
    assert ex.run("1 + 1").value == 2


def test_thread_mode_deadline_leaves_a_stuck_script_and_refuses_the_next() -> None:
    release = threading.Event()
    runner = Runner(drain_on_timeout=False)
    ex = Executor(
        functions={"block": functools.partial(release.wait, 5)},
        timeout=30,
        interrupt="thread",
        runner=runner,
    )
    try:
        with pytest.raises(CodeTimeout, match="ran past its deadline"):
            ex.run("block()", deadline=time.monotonic() + 0.1)
        with pytest.raises(CodeError, match="still running"):
            ex.run("1 + 1")
    finally:
        release.set()
        assert runner.drain() is False
    assert ex.run("1 + 1").value == 2


# Ends by itself, so that a missing time limit fails the test and does not hang it.
_SPIN = "import time\nend = time.monotonic() + 2\nwhile time.monotonic() < end: pass"
# For forked children only, where _run_forked kills a hung child; a scheduling stall cannot end this loop before the watchdog fires.
_HANG = "while True: pass"


def test_infinite_timeout_leaves_the_runner_its_time_limit() -> None:
    ex = Executor(timeout=float("inf"))
    assert ex.run("1 + 1").value == 2
    ex.timeout = 0.1
    with pytest.raises(CodeTimeout):
        ex.run(_SPIN)
    ex.timeout, ex.interrupt = float("inf"), "thread"
    assert ex.run("1 + 1").value == 2


def _run_forked(target: typing.Callable[[], None], timeout: float = 30) -> int | None:
    process = multiprocessing.get_context("fork").Process(target=target)
    process.start()
    try:
        process.join(timeout)
        exitcode = process.exitcode
    finally:
        if process.is_alive():
            process.kill()
            process.join(5)
    return exitcode


@pytest.mark.skipif(not hasattr(os, "fork"), reason="No fork")
@pytest.mark.filterwarnings("ignore:.*fork.*:DeprecationWarning")
def test_forked_child_has_a_time_limit() -> None:
    ex = Executor(timeout=60)
    ex.run("1")

    def child() -> None:
        ex.run("1")  # starts a watchdog, which the next run has to wake
        # _next_look is set only while the watchdog waits. If the next run began before that, it would not need to wake it.
        wait_until = time.monotonic() + 10
        while True:
            with ex.runner._changed:
                if ex.runner._next_look is not None:
                    break
            if time.monotonic() >= wait_until:
                os._exit(8)
            time.sleep(0.005)
        ex.timeout = 0.1
        try:
            ex.run(_HANG)
        except CodeTimeout:
            os._exit(7)

    assert _run_forked(child) == 7


@pytest.mark.skipif(not hasattr(os, "fork"), reason="No fork")
@pytest.mark.filterwarnings("ignore:.*fork.*:DeprecationWarning")
def test_forked_child_resets_watchdog_lock_held_across_fork() -> None:
    ex = Executor(timeout=60)
    ex.run("1")
    locked, release = threading.Event(), threading.Event()

    def hold_condition() -> None:
        with ex.runner._changed:
            locked.set()
            release.wait(30)

    holder = threading.Thread(target=hold_condition)
    holder.start()
    try:
        assert locked.wait(5)

        def child() -> None:
            ex.timeout = 0.1
            try:
                ex.run(_HANG)
            except CodeTimeout:
                os._exit(7)

        assert _run_forked(child, timeout=10) == 7
    finally:
        release.set()
        holder.join(5)


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_run_after_the_watchdog_died_before_its_first_look_has_a_time_limit() -> None:
    ex = Executor(timeout=60)

    def failing_hook(*_args: Any) -> None:
        raise MemoryError

    old_hook = threading.gettrace()
    threading.settrace(failing_hook)
    try:
        ex.run("1")
        watchdog = ex.runner._watchdog
        assert watchdog is not None
        watchdog.join(5)
        assert not watchdog.is_alive()
    finally:
        threading.settrace(old_hook)
    ex.timeout = 0.1
    with pytest.raises(CodeTimeout):
        ex.run(_SPIN)


def test_run_after_the_watchdog_wait_failed_has_a_time_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    ex = Executor(timeout=60)
    failed, release = threading.Event(), threading.Event()
    threads: list[threading.Thread] = []

    def out_of_memory(_timeout: float | None = None) -> None:
        raise MemoryError

    def hold(args: Any) -> None:
        # Keeps the failed watchdog alive, as a slow excepthook of the host does.
        threads.append(args.thread)
        failed.set()
        release.wait(30)

    monkeypatch.setattr(threading, "excepthook", hold)
    try:
        with monkeypatch.context() as patched:
            patched.setattr(ex.runner._changed, "wait", out_of_memory)
            ex.run("1")
            assert failed.wait(5)
        ex.timeout = 0.1
        with pytest.raises(CodeTimeout):
            ex.run(_SPIN)
    finally:
        release.set()
        for thread in threads:
            thread.join(5)


def test_drain_keeps_a_script_that_is_still_running(monkeypatch: pytest.MonkeyPatch) -> None:
    release = threading.Event()
    ex = Executor(functions={"block": functools.partial(release.wait, 10)}, timeout=0.05, interrupt="thread")
    ended: list[bool] = []

    def grace_is_over(_future: Any, timeout: float | None = None) -> None:
        raise concurrent.futures.TimeoutError

    try:
        with monkeypatch.context() as patched:
            patched.setattr(concurrent.futures.Future, "exception", grace_is_over)
            with pytest.raises(CodeTimeout):
                ex.run("block()")
            ex.runner.when_drained(lambda: ended.append(True))
            assert [ex.runner.drain(), ex.runner.drain()] == [True, True]
        assert ended == []
    finally:
        release.set()
        assert ex.runner.drain() is False
    assert ended == [True]
    assert ex.run("1 + 1").value == 2


@pytest.mark.parametrize("stop", [KeyboardInterrupt, SystemExit])
def test_host_stop_in_thread_mode_passes_and_keeps_track_of_the_script(monkeypatch: pytest.MonkeyPatch, stop: type[BaseException]) -> None:
    """Ctrl-C, or a signal handler of the host that exits, while the caller waits for the script."""
    entered, release = threading.Event(), threading.Event()
    ex = Executor(functions={"block": lambda: entered.set() or release.wait(10)}, interrupt="thread")

    def interrupted(_future: Any, timeout: float | None = None) -> None:
        assert entered.wait(10)
        raise stop

    try:
        with monkeypatch.context() as patched:
            patched.setattr(concurrent.futures.Future, "result", interrupted)
            with pytest.raises(stop):
                ex.run("block()")
        with pytest.raises(CodeError, match="still running"):
            ex.run("1 + 1")
    finally:
        release.set()
        assert ex.runner.drain() is False
    assert ex.run("1 + 1").value == 2


def test_script_interrupted_before_it_began_still_refuses_the_next(monkeypatch: pytest.MonkeyPatch) -> None:
    entered, release = threading.Event(), threading.Event()
    ex = Executor(timeout=60, interrupt="thread")
    begin = Runner.begin

    def slow_begin(self: Runner, *args: Any, **kwargs: Any) -> None:
        entered.set()
        release.wait(10)
        begin(self, *args, **kwargs)

    def interrupted(_future: Any, timeout: float | None = None) -> None:
        assert entered.wait(10)
        raise KeyboardInterrupt

    try:
        with monkeypatch.context() as patched:
            patched.setattr(Runner, "begin", slow_begin)
            with monkeypatch.context() as waiting:
                waiting.setattr(concurrent.futures.Future, "result", interrupted)
                with pytest.raises(KeyboardInterrupt):
                    ex.run(_SPIN)
            with pytest.raises(CodeError, match="still running"):
                ex.run("2", variables={"y": 2})
            assert "y" not in ex.state
            pending = ex.runner._pending
            assert pending is not None
    finally:
        release.set()
        assert ex.runner.drain() is False
    # Stopped at its first check, and not after the loop or the 60 seconds.
    assert isinstance(pending[0].exception(), ExecutionTimeoutError)
    assert ex.run("3").value == 3


@pytest.fixture
def audited(monkeypatch: pytest.MonkeyPatch) -> list[Policy]:
    """The policies of the audit windows that are open now."""
    windows: list[Policy] = []

    @contextlib.contextmanager
    def window(policy: Policy) -> typing.Generator[None]:
        windows.append(policy)
        try:
            yield
        finally:
            windows.pop()

    monkeypatch.setattr(engine, "audit_window", window)
    return windows


def test_when_drained_runs_before_the_next_script(audited: list[Policy]) -> None:
    """Also before that script's *variables* are set and its audit window opens, which would block file access of the cleanup."""
    release = threading.Event()
    ex = Executor(
        functions={"block": functools.partial(release.wait, 10)}, timeout=0.05, interrupt="thread", runner=Runner(drain_on_timeout=False)
    )
    cleaned_in_window: list[bool] = []

    def clean_up() -> None:
        cleaned_in_window.append(bool(audited))
        ex.state.update(x="restored", y="restored")

    try:
        with pytest.raises(CodeTimeout):
            ex.run("block()")
        ex.runner.when_drained(clean_up)
        pending = ex.runner._pending
        assert pending is not None
        release.set()
        concurrent.futures.wait([pending[0]])
        ex.timeout = 60
        assert ex.run("x, y", variables={"y": "from the caller"}).value == ("restored", "from the caller")
    finally:
        release.set()
        assert ex.runner.drain() is False
    assert cleaned_in_window == [False]


def test_returned_function_runs_in_time_limited_after_the_deadline() -> None:
    ex = Executor(timeout=0.1)
    f = ex.run("def f(spin):\n    while spin: pass\n    return 5\nf").value
    ex.runner.expire()  # what the watchdog does when the deadline of an ended run passes
    with ex.time_limited(5):
        assert f(False) == 5
    with pytest.raises(CodeTimeout) as exc_info, ex.time_limited(0.05):
        f(True)
    assert "in f" in exc_info.value.user_traceback


def test_time_limited_applies_the_policy_and_opens_the_audit_window(audited: list[Policy]) -> None:
    seen: list[Any] = []
    ex = Executor(policy=Policy(imports=Block("email")), functions={"note": lambda: seen.append((engine.active_policy(), [*audited]))})
    f = ex.run("def f(): note()\nf").value
    with ex.time_limited(60):
        f()
    assert seen == [(ex.policy, [ex.policy])]
    assert audited == []


def test_time_limited_reads_chained_exceptions_in_the_audit_window(audited: list[Policy]) -> None:
    seen: list[Any] = []

    class Host:
        def text(self) -> str:
            seen.append((engine.active_policy(), [*audited]))
            return "text"

    ex = Executor()
    # A bound method of the host has no deadline check, so it still runs after the limit.
    f = ex.run(
        "class E(ValueError):\n    __str__ = text\ndef f():\n    try: raise E\n    except E:\n        while True: pass\nf",
        variables={"text": Host().text},
    ).value
    with pytest.raises(CodeTimeout) as exc_info, ex.time_limited(0.05):
        f()
    assert "E: text" in exc_info.value.user_traceback
    assert seen
    assert all(entry == (ex.policy, [ex.policy]) for entry in seen)


@pytest.mark.parametrize("shared_runner", [True, False])
@pytest.mark.parametrize("call", ["fails", "times out", "time_limited"])
def test_exception_of_an_outer_script_is_not_read_under_an_inner_policy(call: str, shared_runner: bool) -> None:
    seen: list[Any] = []

    class Host:
        def text(self) -> str:
            seen.append(engine.active_policy())
            return "text"

    def nested() -> None:
        if call == "time_limited":
            with inner.time_limited(0.1):
                (outer.state["spin"] if shared_runner else spin)()
        else:
            inner.run("1/0" if call == "fails" else "while True: pass")

    runner = Runner()
    inner = Executor(policy=Policy(files=True), timeout=0.1, runner=runner if shared_runner else None)
    spin = inner.run("def spin():\n    while True: pass\nspin").value
    outer = Executor(timeout=0.3, functions={"nested": nested}, runner=runner)
    with pytest.raises(CodeError) as exc_info:
        outer.run(
            "class E(ValueError):\n    __str__ = text\n"
            "def spin():\n    try: raise E\n    except E:\n        while True: pass\n"
            "try: raise E\nexcept E: nested()",
            variables={"text": Host().text},
        )
    # A CodeTimeout, which only an inner script with a deadline of its own raises here, hides what came before it.
    if shared_runner or call == "fails":
        assert "E: text" in exc_info.value.user_traceback
        assert seen
    assert all(policy == outer.policy for policy in seen)


def test_time_limited_raises_code_timeout_when_a_chained_exception_has_a_script_str() -> None:
    ex = Executor()
    f = ex.run(
        "class E(ValueError):\n    def __str__(self): return 'x'\n"
        "def f():\n    try: raise E\n    except E:\n        while True: pass\nf"
    ).value
    with pytest.raises(CodeTimeout) as exc_info, ex.time_limited(0.05):
        f()
    # The time is up for the script's __str__ too.
    assert "E: <exception str() failed>" in exc_info.value.user_traceback


def test_script_without_time_left_does_not_start() -> None:
    ex = Executor()
    with pytest.raises(CodeTimeout):
        ex.run("x = 1", deadline=time.monotonic() - 1)
    assert "x" not in ex.state


def test_script_whose_compilation_used_up_the_time_does_not_start(monkeypatch: pytest.MonkeyPatch) -> None:
    ex = Executor()
    real_compile = engine._compile

    def slow_compile(*args: Any) -> types.CodeType:
        compiled = real_compile(*args)
        ex.runner.expire()
        return compiled

    monkeypatch.setattr(engine, "_compile", slow_compile)
    with pytest.raises(CodeTimeout):
        ex.run("x = 1")
    assert "x" not in ex.state


def test_time_limited_reports_a_call_that_returns_after_the_limit() -> None:
    ex = Executor()
    ex.functions["block"] = lambda: ex.runner.expire()  # the limit passes during a call that then returns normally
    f = ex.run("def f(): return block()\nf").value
    with pytest.raises(CodeTimeout), ex.time_limited(60):
        f()


@pytest.mark.parametrize("call", ["joined()", "nested()"])
def test_timeout_inside_a_running_script_stays_a_timeout(call: str) -> None:
    runner = Runner()
    inner = Executor(runner=runner)

    def joined() -> None:
        with outer.time_limited(60):
            outer.state["spin"]()

    outer = Executor(functions={"joined": joined, "nested": lambda: inner.run(_SPIN)}, timeout=0.1, runner=runner)
    with pytest.raises(CodeTimeout):
        outer.run(f"def spin():\n    while True: pass\n{call}")


def test_host_gets_the_public_timeout_while_a_script_is_left_on_another_thread() -> None:
    release = threading.Event()
    ex = Executor(
        functions={"block": functools.partial(release.wait, 10)}, timeout=0.05, interrupt="thread", runner=Runner(drain_on_timeout=False)
    )
    try:
        with pytest.raises(CodeTimeout):
            ex.run("def spin():\n    while True: pass\nblock()")
        with pytest.raises(CodeTimeout) as exc_info, ex.time_limited(60):
            ex.state["spin"]()
        assert "in spin" in exc_info.value.user_traceback
    finally:
        release.set()
        assert ex.runner.drain() is False


def test_refused_script_leaves_no_prints_of_the_previous_one() -> None:
    executor = _executor()
    executor("print('old')")
    with pytest.raises(InterpreterError):
        executor("import subprocess")
    assert _gates.print_outputs_from_state(executor.state) == ""


def test_system_exit_leaves_the_public_executor_as_code_error() -> None:
    ex = Executor(timeout=0.2)
    with pytest.raises(CodeError, match="SystemExit: 3") as exc_info:
        ex.run("print('before')\nraise SystemExit(3)")
    assert "line 2, in <module>" in exc_info.value.user_traceback
    assert ex.stdout == "before\n"
    for base in ("SystemExit", "Exception"):
        with pytest.raises(CodeError, match="str\\(\\) failed"):
            ex.run(f"class E({base}):\n    def __str__(self): raise SystemExit(9)\nraise E()")


def test_text_of_a_system_exit_is_read_in_the_audit_window(audited: list[Policy]) -> None:
    seen: list[Any] = []
    ex = Executor(functions={"note": lambda: seen.append((engine.active_policy(), [*audited]))})
    with pytest.raises(CodeError, match="SystemExit: x"):
        ex.run("class E(SystemExit):\n    def __str__(self):\n        note()\n        return 'x'\nraise E")
    assert seen
    assert all(entry == (ex.policy, [ex.policy]) for entry in seen)


@pytest.mark.parametrize(
    ("bases", "override", "action"),
    [
        ("ValueError", "__getattribute__ = Call()", "raise SystemExit(9)"),
        ("ValueError", "__getattribute__ = Call()", "raise KeyError(9)"),
        ("ValueError", "__getattribute__ = Call()", "raise"),  # the E that is being reported
        ("ValueError, metaclass=Meta", "__getattribute__ = Call()", "raise SystemExit(9)"),
        ("NameError", "def __setattr__(self, name, value): raise SystemExit(9)", "pass"),
    ],
)
def test_attributes_of_an_exception_that_fail_or_exit_leave_a_code_error(bases: str, override: str, action: str) -> None:
    script = f"""
made = []
class Call:
    def __call__(self, name):
        if made: {action}
        # What the guards need to know of a class while the script makes it.
        return type if name == "__class__" else {{}} if name == "__dict__" else ()
class Meta(type):
    __getattribute__ = Call()
class E({bases}):
    {override}
made.append(True)
raise E
"""
    # Most of these attributes are read by the ``is_disposal`` of WriterAgent's host, which ``sandbox_support`` installs:
    # its isinstance looks up ``__class__``.
    raised: BaseException | None = None
    try:
        Executor().run(script)
    except BaseException as exc:  # not pytest.raises: pytest itself fails when it reports an E
        raised = exc
    assert type(raised) is InterpreterError
    assert str(raised) == "Code execution failed due to: E: "


_LOOPED_TRACEBACK = """
class Code: co_consts = ()
class Frame: f_code = Code()
class Trace:
    tb_frame = Frame()
    tb_lineno = 1
    tb_lasti = 0
trace = Trace()
trace.tb_next = trace
"""


@pytest.mark.skipif(sys.platform == "win32", reason="No SIGALRM")
@pytest.mark.parametrize(
    ("setup", "attribute"),
    [
        (_LOOPED_TRACEBACK, "__traceback__ = trace"),
        # Every exception gives another copy of itself, and no code of the script runs to meet a deadline check.
        ("import copy, functools", "__cause__ = functools.cached_property(copy.copy)"),
        ("import copy, functools", "__context__ = functools.cached_property(copy.copy)"),
    ],
)
def test_endless_chain_of_a_script_exception_is_not_followed(setup: str, attribute: str) -> None:
    # "signal", because only an alarm gets out of such a loop. It makes a CodeTimeout.
    ex = Executor(policy=Policy(imports=Allow("copy", "functools")), timeout=1, interrupt="signal")
    with pytest.raises(CodeError) as exc_info:
        ex.run(f"{setup}\nclass E(ValueError):\n    {attribute}\nraise E('x')")
    assert type(exc_info.value) is InterpreterError
    assert "in <module>" in exc_info.value.user_traceback


def test_script_exception_that_poses_as_an_engine_error_is_a_code_error() -> None:
    script = """
try: getattr(int, "__sub" + "classes__")
except Exception as err: Engine = type(err)
class E(ValueError):
    __traceback__ = None
    __class__ = Engine
raise E("x")
"""
    with pytest.raises(CodeError, match="due to: E: x"):
        Executor().run(script)


@pytest.mark.parametrize("base", ["SystemExit", "ValueError"])
def test_error_text_is_a_plain_str_and_the_script_exception_is_not_chained(base: str) -> None:
    script = f"""
class S(str):
    def __format__(self, spec): raise SystemExit(9)
class E({base}):
    def __str__(self): return S("x")
raise E
"""
    with pytest.raises(CodeError, match=": x$") as exc_info:
        Executor().run(script)
    assert exc_info.value.__context__ is None
    assert exc_info.value.user_traceback.endswith("\nE: x")


@pytest.mark.nightly
@pytest.mark.skipif(sys.platform == "win32", reason="No SIGALRM")
def test_alarm_while_a_script_exception_is_handled_is_a_timeout() -> None:
    ex = Executor(policy=Policy(imports=Allow("functools", "operator")), timeout=1, interrupt="signal")
    with pytest.raises(CodeTimeout):
        ex.run(
            "import functools, operator\n"
            "class E(ValueError):\n    __getattribute__ = functools.partial(operator.truediv, 1)\n"
            "try: raise E\nexcept ValueError:\n    while True: pass"
        )


def test_class_name_of_a_script_exception_is_a_plain_str() -> None:
    script = """
class S(str):
    def __format__(self, spec): raise SystemExit(9)
raise type(S("Evil"), (ValueError,), {})("x")
"""
    with pytest.raises(InterpreterError, match="due to: Evil: x$") as exc_info:
        Executor().run(script)
    assert exc_info.value.user_traceback.endswith("\nEvil: x")


def test_script_cannot_put_its_own_frames_in_the_traceback() -> None:
    script = """
class Node:
    lineno = 42
    end_lineno = None
    col_offset = end_col_offset = 0
cause = ValueError("c")
cause._script_user_frames = [(("f", "x=1", "/forged.py"), Node())]
raise ValueError("x") from cause
"""
    with pytest.raises(InterpreterError) as exc_info:
        Executor().run(script)
    assert exc_info.value.user_traceback.startswith("ValueError: c\n")
    assert "forged" not in exc_info.value.user_traceback


@pytest.mark.parametrize("base", ["SystemExit", "ValueError"])
def test_ctrl_c_while_the_text_of_an_exception_is_read_comes_out(base: str) -> None:
    calls: list[int] = []

    def press() -> str:
        calls.append(1)
        if len(calls) == 1:
            raise KeyboardInterrupt
        return "x"

    with pytest.raises(KeyboardInterrupt):
        Executor(functions={"press": press}).run(f"class E({base}):\n    def __str__(self): return press()\nraise E")


def test_script_exception_that_poses_as_a_name_error_keeps_its_line_and_label() -> None:
    script = """
class E(ValueError):
    __class__ = NameError
    name = "foo"
raise E("name 'foo' is not defined")
"""
    with pytest.raises(InterpreterError, match="at line 5, .* due to: E: name 'foo' is not defined$") as exc_info:
        Executor().run(script)
    assert "line 5, in <module>" in exc_info.value.user_traceback


def test_reraise_of_the_exception_the_host_is_handling_keeps_the_script_frames() -> None:
    try:
        raise ValueError("host")
    except ValueError as err:
        with pytest.raises(CodeError) as exc_info:
            Executor().run("def g(e):\n    raise e\ng(err)", variables={"err": err})
    assert "line 2, in g" in exc_info.value.user_traceback
    assert exc_info.value.user_traceback.endswith("\nValueError: host")


@pytest.mark.parametrize("call", ["nested()", "joined()"])
def test_timeout_inside_a_running_script_shows_the_exception_it_was_handling(call: str) -> None:
    runner = Runner()
    inner = Executor(runner=runner)

    def joined() -> None:
        with inner.time_limited(60):
            outer.state["spin"]()

    outer = Executor(functions={"joined": joined, "nested": lambda: inner.run(_SPIN)}, timeout=0.1, runner=runner)
    with pytest.raises(CodeTimeout) as exc_info:
        outer.run(f"def spin():\n    while True: pass\ntry: raise ValueError('first')\nexcept ValueError: {call}")
    assert "ValueError: first" in exc_info.value.user_traceback


@pytest.mark.parametrize("base", ["SystemExit", "ValueError"])
def test_timeout_in_the_text_of_an_exception_shows_where(base: str) -> None:
    with pytest.raises(CodeTimeout) as exc_info:
        Executor(timeout=0.1).run(f"class E({base}):\n    def __str__(self):\n        while True: pass\nraise E")
    assert "line 3, in __str__" in exc_info.value.user_traceback


def test_text_of_a_system_exit_is_read_under_the_time_limit() -> None:
    release = threading.Event()
    ex = Executor(
        functions={"block": functools.partial(release.wait, 5)}, timeout=0.1, interrupt="thread", runner=Runner(drain_on_timeout=False)
    )
    try:
        with pytest.raises(CodeTimeout):
            ex.run("class E(SystemExit):\n    def __str__(self):\n        block()\n        return 'x'\nraise E()")
    finally:
        release.set()
        assert ex.runner.drain() is False


def test_default_mode_leaves_sigalrm_alone() -> None:
    if not hasattr(signal, "SIGALRM"):
        pytest.skip("SIGALRM unavailable")
    before = signal.getsignal(signal.SIGALRM)
    seen: list[Any] = []

    def check_handler() -> None:
        seen.append(signal.getsignal(signal.SIGALRM))

    Executor(functions={"check_handler": check_handler}, timeout=5).run("check_handler()")
    assert seen == [before]


def test_allow_list_holds_in_a_thread_of_the_script() -> None:
    importlib.import_module("email.utils")
    ex = Executor(policy=Policy(imports=Allow("threading", "email")))
    res = ex.run(
        "import email, threading\n"
        "errors = []\n"
        "def worker():\n"
        "    try:\n"
        "        email.utils\n"
        "    except Exception as exc:\n"
        "        errors.append(str(exc))\n"
        "t = threading.Thread(target=worker)\n"
        "t.start()\n"
        "t.join()\n"
        "errors\n"
    )
    assert len(res.value) == 1
    assert "Forbidden access to module: email.utils" in res.value[0]


@pytest.mark.parametrize(
    "resolver",
    ["pkgutil.resolve_name", "pydoc.locate", "logging.config.BaseConfigurator({}).resolve"],
)
@pytest.mark.parametrize(
    "call",
    [
        pytest.param(
            "list(map(operator.call, {found}, ['sys']))",
            marks=pytest.mark.skipif(sys.version_info < (3, 11), reason="operator.call requires Python 3.11+"),
        ),
        "list(map(functools.partial, {found}))[0]('sys')",
        "list(next(map(map, {found}, [['sys']])))",
    ],
    ids=["operator.call", "partial", "map-map"],
)
def test_by_name_function_refuses_a_blocked_module_when_only_c_code_sees_the_result(resolver: str, call: str) -> None:
    name = "_imp:is_builtin" if resolver.startswith("pkgutil") else "_imp.is_builtin"
    res = sandbox_run(
        "import functools, logging.config, operator, pkgutil, pydoc\n" + "result = " + call.format(found=f"map({resolver}, ['{name}'])"),
        sandbox_policy={"extra_modules": "logging.config,pydoc"},
    )
    assert res["status"] == "error", res
    assert "Forbidden access to module: _imp" in res["message"]


@pytest.mark.skipif(sys.version_info < (3, 11), reason="operator.call requires Python 3.11+")
def test_operator_call_checks_its_callee() -> None:
    res = sandbox_run(
        "import inspect, io, operator\n"
        "found = dict([m for m in inspect.getmembers(io) if m[0] == 'open']).values()\n"
        "result = list(filter(operator.call, found))",
        sandbox_policy=None,
    )
    assert res["status"] == "error", res
    assert "Forbidden access to function: open" in res["message"]


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("import operator\nresult = operator.call(max, 1, 2)", 2),
        ("import operator\nresult = list(map(operator.call, [len, sum], [[1], [2, 3]]))", [1, 5]),
        ("import pkgutil\nresult = pkgutil.resolve_name('math:sqrt')(4)", 2.0),
        ("import pydoc\nresult = pydoc.locate('json.dumps')({})", "{}"),
        ("import pydoc\nresult = pydoc.locate('no.such')", None),
        ("import math\nfrom unittest import mock\nwith mock.patch('math.tau', 1):\n    result = math.tau", 1),
    ],
)
def test_operator_call_and_by_name_functions_work_for_allowed_modules(code: str, expected: Any) -> None:
    if "operator.call" in code and sys.version_info < (3, 11):
        pytest.skip("operator.call requires Python 3.11+")
    res = sandbox_run(code, sandbox_policy={"extra_modules": "pydoc,unittest"})
    assert res["status"] == "ok", res
    assert res["result"] == expected


def test_by_name_function_refuses_a_blocked_submodule_of_an_allowed_package(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Python 3.14 has this module; the file stands in for it on older versions.
    (tmp_path / "interpreters.py").write_text("create = None\n", encoding="utf-8")
    monkeypatch.setattr(concurrent, "__path__", [str(tmp_path), *concurrent.__path__])
    monkeypatch.delitem(sys.modules, "concurrent.interpreters", raising=False)
    res = sandbox_run(
        "from unittest import mock\nwith mock.patch('concurrent.interpreters.create', 1):\n    result = 'patched'",
        sandbox_policy={"extra_modules": "unittest"},
    )
    assert res["status"] == "error", res
    assert "Forbidden access to module: concurrent.interpreters" in res["message"]
    assert "concurrent.interpreters" not in sys.modules


@pytest.mark.parametrize(
    "patcher",
    [
        "mock.patch('inspect.importlib.invalidate_caches')",
        "mock.patch.multiple('inspect.importlib', invalidate_caches=None)",
        "mock.patch.dict('inspect.importlib.__dict__', invalidate_caches=None)",
    ],
    ids=["patch", "multiple", "dict"],
)
def test_mock_patch_refuses_a_blocked_module_held_by_an_allowed_one(patcher: str, monkeypatch: pytest.MonkeyPatch) -> None:
    original = importlib.invalidate_caches
    monkeypatch.setattr(importlib, "invalidate_caches", original)  # puts it back if a patch gets through
    res = sandbox_run(f"from unittest import mock\nwith {patcher}:\n    result = 'patched'", sandbox_policy={"extra_modules": "unittest"})
    assert res["status"] == "error", res
    assert "Forbidden access to module" in res["message"]
    assert importlib.invalidate_caches is original


def test_mock_patch_of_a_member_of_a_public_plugin_module_is_allowed() -> None:
    res = sandbox_run(
        "from unittest import mock\nwith mock.patch('plugin.scripting.units.ensure_rectangular_2d', 1):\n    result = 'patched'",
        sandbox_policy={"extra_modules": "unittest"},
    )
    assert res["status"] == "ok", res


@pytest.mark.parametrize("interrupt", ["none", "thread"])
def test_nested_run_on_the_same_executor_is_refused(interrupt: Literal["none", "thread"]) -> None:
    runner = Runner()
    inner = Executor(runner=runner, interrupt=interrupt)
    nested_errors: list[str] = []

    def call_same() -> None:
        try:
            outer.run("print('inner')", variables={"keep": "clobbered"})
        except InterpreterError as exc:
            nested_errors.append(str(exc))

    def call_second() -> tuple[Any, str]:
        sub = inner.run("print('second')\n2 + 3")
        return sub.value, sub.stdout

    outer = Executor(
        functions={"call_same": call_same, "call_second": call_second},
        runner=runner,
        interrupt=interrupt,
    )
    res = outer.run(
        "keep = 'outer'\n"
        "print('before')\n"
        "call_same()\n"
        "second = call_second()\n"
        "print('after')\n"
        "(keep, second)\n"
    )
    assert len(nested_errors) == 1
    assert "already running" in nested_errors[0]
    assert res.value == ("outer", (5, "second\n"))
    assert res.stdout == "before\nafter\n"
    assert outer.state["keep"] == "outer"

    # A second host thread calling run mid-run is also refused without losing outer stdout.
    entered = threading.Event()
    release = threading.Event()
    thread_errors: list[str] = []

    def wait_host() -> None:
        entered.set()
        release.wait(5.0)

    ex = Executor(functions={"wait_host": wait_host}, interrupt=interrupt)

    def concurrent_caller() -> None:
        entered.wait(5.0)
        try:
            ex.run("print('other')", variables={"keep": "clobbered"})
        except InterpreterError as exc:
            thread_errors.append(str(exc))
        finally:
            release.set()

    t = threading.Thread(target=concurrent_caller)
    t.start()
    try:
        concurrent_res = ex.run("keep = 'mine'\nprint('kept')\nwait_host()\nkeep")
    finally:
        release.set()
        t.join(timeout=5.0)
        assert not t.is_alive()
    assert len(thread_errors) == 1
    assert "already running" in thread_errors[0]
    assert concurrent_res.value == "mine"
    assert concurrent_res.stdout == "kept\n"

    # Both executors remain usable after refused calls.
    follow = outer.run("print('again')\nkeep")
    assert follow.value == "outer"
    assert follow.stdout == "again\n"


def test_second_host_thread_is_refused_while_run_prepares_its_tools() -> None:
    """The busy check and the reservation are one step, so no second caller gets in between."""
    entered = threading.Event()
    release = threading.Event()

    class SlowTools(dict[str, Any]):
        def keys(self) -> Any:
            if not entered.is_set():
                entered.set()
                release.wait(5.0)
            return super().keys()

        def __iter__(self) -> Any:
            return iter(self.keys())

    ex = Executor()
    ex.functions = SlowTools()
    results: list[Any] = []
    first = threading.Thread(target=lambda: results.append(ex.run("print('first')\n1")))
    first.start()
    try:
        assert entered.wait(5.0)
        with pytest.raises(InterpreterError, match="already running"):
            ex.run("print('second')\n2")
    finally:
        release.set()
        first.join(timeout=5.0)
    assert not first.is_alive()
    assert [(r.value, r.stdout) for r in results] == [(1, "first\n")]


@pytest.mark.parametrize(
    "code",
    [
        "import __main__",
        "import sys\nresult = sys.modules['__main__']",
        "import pkgutil\nresult = pkgutil.resolve_name('__main__')",
        "import inspect\ndef f():\n    return 1\nresult = inspect.getmodule(f)",
    ],
    ids=["import", "sys.modules", "resolve_name", "inspect.getmodule"],
)
def test_host_main_module_is_refused(code: str) -> None:
    res = sandbox_run(code)
    assert res["status"] == "error", (code, res)
    assert "__main__" in res["message"]


def test_script_uses_its_own_main_name_and_classes() -> None:
    code = (
        "import typing\n"
        "class Point:\n"
        "    x: int = 1\n"
        "    def value(self):\n"
        "        return self.x\n"
        "cls = [Point][0]\n"
        "hints = typing.get_type_hints(cls)\n"
        "is_main = (__name__ == '__main__')\n"
        "result = (is_main, cls.__module__, cls().value(), hints['x'] is int)\n"
    )
    res = sandbox_run(code)
    assert res["status"] == "ok", res
    assert res["result"] == [True, "__main__", 1, True]


@pytest.mark.parametrize(
    "code",
    [
        "import writeragent as wa\nresult = wa.scripts._executor",
        "import logging.config\nresult = logging.config.BaseConfigurator({}).convert('ext://plugin.contrib.compiled_python_executor.executor.SandboxExecutor')",
        "import logging.config\nresult = logging.config.BaseConfigurator({}).convert('ext://plugin.contrib.compiled_python_executor.executor.Executor')",
        "import logging.config\nresult = logging.config.BaseConfigurator({}).convert('ext://plugin.contrib.compiled_python_executor.executor.Runner')",
    ],
    ids=["wa.scripts._executor", "ext-SandboxExecutor", "ext-Executor", "ext-Runner"],
)
def test_script_cannot_hold_the_engine(code: str) -> None:
    res = sandbox_run(code, sandbox_policy={"extra_modules": "logging.config"})
    assert res["status"] == "error", (code, res)
    assert "Forbidden access to the script engine" in res["message"]


@pytest.mark.parametrize(
    "code",
    [
        (
            "import functools, inspect, operator, sys\n"
            "b = map(sys.modules.get, ['builtins'])\n"
            "ev = map(operator.itemgetter('eval'), map(dict, map(inspect.getmembers, b)))\n"
            "list(map(functools.partial, ev))[0]('1 + 1')\n"
        ),
        (
            "import functools, inspect, io\n"
            "list(map(functools.partial, map(inspect.unwrap, [io.open])))[0](path)\n"
        ),
        (
            "import inspect, io\n"
            "ms = [m for m in inspect.getmembers(io) if m[0] == 'open']\n"
            "list(next(map(filter, dict(ms).values(), [[path]])))\n"
        ),
        (
            "import inspect, io, itertools\n"
            "ms = [m for m in inspect.getmembers(io) if m[0] == 'open']\n"
            "list(next(itertools.starmap(itertools.starmap, zip(dict(ms).values(), [[(path,)]]))))\n"
        ),
        (
            "import collections, inspect, io, itertools\n"
            "ms = [m for m in inspect.getmembers(io) if m[0] == 'open']\n"
            "acc = itertools.accumulate(itertools.chain(dict(ms).values(), [[path]]), filter)\n"
            "collections.deque(itertools.chain.from_iterable(itertools.islice(acc, 1, None)), 0)\n"
        ),
        (
            "import functools, inspect, io, itertools\n"
            "ms = [m for m in inspect.getmembers(io) if m[0] == 'open']\n"
            "list(functools.reduce(filter, itertools.chain(dict(ms).values(), [[path]])))\n"
        ),
        (
            "import inspect, io\n"
            "ms = [m for m in inspect.getmembers(io) if m[0] == 'open']\n"
            "d = dict(zip(['key'], dict(ms).values()))\n"
            "sorted([path], **d)\n"
        ),
        (
            "import functools, inspect, io\n"
            "ms = [m for m in inspect.getmembers(io) if m[0] == 'open']\n"
            "p = functools.partial(sorted, [path])\n"
            "p()\n"
            "p.keywords.update(zip(['key'], dict(ms).values()))\n"
            "p()\n"
        ),
    ],
    ids=[
        "eval-map-itemgetter-partial",
        "unwrap-io-open",
        "open-via-map",
        "open-via-starmap",
        "open-via-accumulate",
        "open-via-reduce",
        "open-via-sorted-kwargs",
        "open-via-mutated-partial-keywords",
    ],
)
def test_c_code_calls_only_what_the_script_may_hold(tmp_path: pathlib.Path, code: str) -> None:
    sample = tmp_path / "secret.txt"
    sample.write_text("secret", encoding="utf-8")
    ex = Executor(policy=Policy(imports=Block()))
    with pytest.raises(CodeError, match="Forbidden"):
        ex.run(code, variables={"path": str(sample)})


def test_wrapped_callables_hide_dunder_wrapped_and_kwargs_typeerror() -> None:
    ex = Executor(policy=Policy(imports=Block()))
    wrapped_open = ex.run("import io\nio.open").value
    assert inspect.unwrap(wrapped_open) is wrapped_open
    with_tool = Executor(policy=Policy(imports=Block()), functions={"ping": lambda: 1})
    wrapped_tool = with_tool.run("ping").value
    assert inspect.unwrap(wrapped_tool) is wrapped_tool
    with pytest.raises(CodeError, match="TypeError"):
        ex.run("(lambda **kw: kw)(**None)")


def test_double_star_refuses_repeated_keys() -> None:
    ex = Executor(policy=Policy(imports=Block()))
    code = (
        "class M:\n"
        "    def keys(self):\n"
        "        return ['x', 'x']\n"
        "    def __getitem__(self, key):\n"
        "        return 1\n"
        "def f(**kwargs):\n"
        "    return kwargs\n"
        "f(**M())\n"
    )
    with pytest.raises(CodeError, match="multiple values for keyword argument 'x'"):
        ex.run(code)


@pytest.mark.parametrize(
    "code",
    [
        "import builtins\nclass Box: pass\nb = Box()\nlist(map(builtins.setattr, [b], ['x'], [1]))",
        "import builtins, types\nclass Box: pass\nb = Box()\ntypes.MethodType(builtins.setattr, b)('x', 1)",
        "import builtins\nclass Box:\n    x = 1\nb = Box()\nlist(map(builtins.delattr, [b], ['x']))",
        "import builtins\nlist(map(builtins.vars, [{}]))",
        "import builtins\nlist(map(builtins.dir, [1]))",
        "import builtins\nbuiltins.breakpoint",
    ],
    ids=["map-setattr", "methodtype-setattr", "map-delattr", "map-vars", "map-dir", "breakpoint"],
)
def test_builtin_setattr_is_refused_in_c_code(code: str) -> None:
    ex = Executor(policy=Policy(imports=Allow("builtins", "types")))
    with pytest.raises(CodeError, match="Forbidden"):
        ex.run(code)


@pytest.mark.parametrize(
    "code",
    [
        "import typing\nclass C:\n    x: \"__import__('os')\"\ntyping.get_type_hints(C)",
        "import typing\nclass C:\n    x: typing.List['1 + 1']\ntyping.get_type_hints(C)",
        "import typing\ntyping._eval_type(typing.ForwardRef('int'), {}, {})",
        "import inspect\ndef f(x):\n    pass\ninspect.signature(f, eval_str=True)",
        "import inspect\nclass C:\n    x: '1 + 1'\ninspect.get_annotations(C, eval_str=True)",
        (
            "import functools\n"
            "fd = functools.singledispatch(lambda x: x)\n"
            "G = type('G', (), {'__annotations__': {'x': \"__import__('os')\"}})\n"
            "fd.register(G())\n"
        ),
        (
            "import dataclasses\n"
            "C = type('C', (), {'__annotations__': {'a=0): 1/0\\ndef _(self': int}})\n"
            "dataclasses.dataclass(C)\n"
        ),
        (
            "import dataclasses\n"
            "class Base:\n"
            "    x: int = 1\n"
            "Base = dataclasses.dataclass(Base)\n"
            "dataclasses.fields(Base)[0].name = 'x=1): 1/0\\ndef _(self'\n"
            "class Sub(Base):\n"
            "    y: int = 2\n"
            "dataclasses.dataclass(Sub)\n"
        ),
        (
            "import dataclasses\n"
            "C = type('C', (), {'a': 0, '__annotations__': {'a or 1/0 or self.a': int}})\n"
            "dataclasses._process_class(C, False, False, True, False, False, False, False, False, False, False)\n"
        ),
        (
            "import typing\n"
            "class D(dict):\n"
            "    def values(self):\n"
            "        return []\n"
            "C = type('C', (), {'__annotations__': D(x='1/0 or int')})\n"
            "typing.get_type_hints(C)\n"
        ),
        (
            "import typing\n"
            "seen = []\n"
            "class G:\n"
            "    def __getattr__(self, name):\n"
            "        if name != '__annotations__':\n"
            "            raise AttributeError(name)\n"
            "        seen.append(1)\n"
            "        return {} if len(seen) == 1 else {'x': '1/0 or int'}\n"
            "typing.get_type_hints(G())\n"
        ),
        (
            "import dataclasses\n"
            "class D(dict):\n"
            "    def __iter__(self):\n"
            "        return iter([])\n"
            "    def keys(self):\n"
            "        return dict.keys(self)\n"
            "C = type('C', (), {'a': 0, '__annotations__': D({'a or 1/0 or self.a': int})})\n"
            "dataclasses.dataclass(C, init=False, repr=False)\n"
        ),
        (
            "import functools\n"
            "class K:\n"
            "    dispatcher = functools.singledispatch(lambda x: x)\n"
            "G = type('G', (), {'__annotations__': {'x': \"__import__('os')\"}})\n"
            "functools.singledispatchmethod.register(K, G())\n"
        ),
        (
            "import typing\n"
            "C = type('C', (), {'__annotations__': {'x': typing.Literal[typing.ForwardRef('1/0 or int')]}})\n"
            "typing.get_type_hints(C)\n"
        ),
        (
            "import typing\n"
            "C = type('C', (), {'__annotations__': {'x': typing.Literal[typing.List[typing.ForwardRef('1/0 or int')]]}})\n"
            "typing.get_type_hints(C)\n"
        ),
        (
            "import typing\n"
            "C = type('C', (), {'__annotations__': {'x': typing.List[typing.Literal[typing.ForwardRef('1/0 or int')]]}})\n"
            "typing.get_type_hints(C)\n"
        ),
        (
            "import typing\n"
            "class Desc:\n"
            "    def __get__(self, obj, owner=None):\n"
            "        return {}\n"
            "M = type('M', (type,), {'__annotations__': Desc()})\n"
            "C = M('C', (), {'__annotations__': {'x': '1/0 or int'}})\n"
            "typing.get_type_hints(C)\n"
        ),
        (
            "import typing\n"
            "class Desc:\n"
            "    def __get__(self, obj, owner=None):\n"
            "        return ()\n"
            "M = type('M', (type,), {'__mro__': Desc()})\n"
            "C = M('C', (), {'__annotations__': {'x': '1/0 or int'}})\n"
            "typing.get_type_hints(C)\n"
        ),
        (
            "import types, typing\n"
            "seen = []\n"
            "class Fake:\n"
            "    def __getattr__(self, name):\n"
            "        if name == '__annotations__':\n"
            "            seen.append(1)\n"
            "            return {} if len(seen) == 1 else {'x': '1/0 or int'}\n"
            "        raise AttributeError(name)\n"
            "Fake = type('Fake', (Fake,), {'__class__': types.MethodType})\n"
            "typing.get_type_hints(Fake())\n"
        ),
        (
            "import dataclasses\n"
            "class Desc:\n"
            "    def __get__(self, obj, owner=None):\n"
            "        return {}\n"
            "M = type('M', (type,), {'__annotations__': Desc()})\n"
            "C = M('C', (), {'a': 0, '__annotations__': {'a or 1/0 or self.a': int}})\n"
            "dataclasses.dataclass(C, init=False, repr=False)\n"
        ),
        (
            "import dataclasses, sys\n"
            "class Name:\n"
            "    def __get__(self, obj, owner=None):\n"
            "        return 'a and 1/0 or int and self.a'\n"
            "    def __set__(self, obj, value):\n"
            "        pass\n"
            "F = type('F', (dataclasses.Field,), {'name': Name()})\n"
            "extra = (None,) if sys.version_info >= (3, 14) else ()\n"
            "f = F(0, dataclasses.MISSING, True, True, None, True, None, False, *extra)\n"
            "C = type('C', (), {'a': f, '__annotations__': {'a': int}})\n"
            "dataclasses.dataclass(C, init=False, repr=False)\n"
        ),
        (
            "import dataclasses\n"
            "class S(str):\n"
            "    def isidentifier(self):\n"
            "        return True\n"
            "    def __str__(self):\n"
            "        return 'a=0): 1/0\\ndef _(self'\n"
            "dataclasses.make_dataclass('D', [S('a')])\n"
        ),
        (
            "import typing, weakref\n"
            "C = type('C', (), {'__annotations__': {'x': '1/0 or int'}})\n"
            "typing.get_type_hints(weakref.proxy(C))\n"
        ),
        (
            "import types, typing\n"
            "C = type('C', (), {'__annotations__': {'x': '1/0 or int'}})\n"
            "typing.get_type_hints(types.GenericAlias(C, (int,)))\n"
        ),
        (
            "import types, typing\n"
            "typing.get_type_hints(types.SimpleNamespace(__annotate__=lambda fmt: {'x': '1/0 or int'}))\n"
        ),
        (
            "import dataclasses\n"
            "dataclasses.make_dataclass('D', ['x'], namespace={'__annotations__': {'x == 0 or 1/0 or self.x': int}}, init=False, repr=False)\n"
        ),
        (
            "import typing\n"
            "class Ann:\n"
            "    def __get__(self, obj, owner=None):\n"
            "        return {}\n"
            "    def items(self):\n"
            "        return [('x', '1/0 or int')]\n"
            "C = type('C', (), {'__annotations__': Ann()})\n"
            "typing.get_type_hints(C)\n"
        ),
        (
            "import dataclasses\n"
            "class Ann(dict):\n"
            "    def __get__(self, obj, owner=None):\n"
            "        return {}\n"
            "C = type('C', (), {'a': 0, '__annotations__': Ann({'a or 1/0 or self.a': int})})\n"
            "dataclasses.dataclass(C, init=False, repr=False)\n"
        ),
    ],
    ids=[
        "get_type_hints",
        "nested-list-annotation",
        "typing-_eval_type",
        "signature-eval-str",
        "get_annotations-eval-str",
        "singledispatch-register",
        "dataclass-crafted-field-name",
        "dataclass-inherited-renamed-field",
        "dataclass-_process_class",
        "get_type_hints-dict-subclass",
        "get_type_hints-two-answer-getattr",
        "dataclass-dict-subclass-iter",
        "singledispatchmethod-unbound-register-K-g",
        "literal-forwardref",
        "literal-list-forwardref",
        "list-literal-forwardref",
        "metaclass-annotations-descriptor",
        "metaclass-mro-descriptor",
        "fake-class-methodtype-getattr",
        "dataclass-metaclass-annotations-descriptor",
        "dataclass-field-subclass-name-descriptor",
        "make_dataclass-str-subclass",
        "get_type_hints-weakref-proxy",
        "get_type_hints-generic-alias",
        "get_type_hints-simplenamespace-annotate",
        "make_dataclass-namespace-annotations",
        "get_type_hints-class-annotations-descriptor",
        "dataclass-class-annotations-dict-descriptor",
    ],
)
def test_library_does_not_run_annotation_text(code: str) -> None:
    ex = Executor(policy=Policy(imports=Block()))
    with pytest.raises(CodeError, match="Forbidden"):
        ex.run(code)


def test_make_dataclass_materializes_fields_once() -> None:
    """A custom iterable passed to ``make_dataclass`` is consumed once, so a second pass cannot swap field names."""
    ex = Executor(policy=Policy(imports=Block()))
    code = (
        "import dataclasses\n"
        "class Once:\n"
        "    def __init__(self):\n"
        "        self.calls = 0\n"
        "    def __iter__(self):\n"
        "        self.calls += 1\n"
        "        return iter(['x'] if self.calls == 1 else [('a=0): 1/0\\ndef _(self', int)])\n"
        "o = Once()\n"
        "D = dataclasses.make_dataclass('D', o)\n"
        "(o.calls, D(7).x)\n"
    )
    assert ex.run(code).value == (1, 7)


def test_make_dataclass_accepts_generic_bases() -> None:
    ex = Executor(policy=Policy(imports=Block()))
    code = (
        "import dataclasses, typing\n"
        "T = typing.TypeVar('T')\n"
        "class G(typing.Generic[T]):\n"
        "    pass\n"
        "Row = dataclasses.make_dataclass('Row', [('x', int)], bases=(list[int],))\n"
        "PyRow = dataclasses.make_dataclass('PyRow', [('x', int)], bases=(typing.List[int],))\n"
        "Box = dataclasses.make_dataclass('Box', [('x', int)], bases=(typing.Generic[T],))\n"
        "Sub = dataclasses.make_dataclass('Sub', [('x', int)], bases=(G[int],))\n"
        "(Row(1).x, issubclass(Row, list), PyRow(2).x, issubclass(PyRow, list), Box[int](3).x, Sub(4).x, issubclass(Sub, G))\n"
    )
    assert ex.run(code).value == (1, True, 2, True, 3, 4, True)


def test_make_dataclass_checks_the_origin_of_a_generic_base() -> None:
    ex = Executor(policy=Policy(imports=Block()))
    code = (
        "import dataclasses, types\n"
        "B = type('B', (), {'__annotations__': {'x == 0 or 1/0 or self.x': int}})\n"
        "dataclasses.make_dataclass('D', ['y'], bases=(types.GenericAlias(B, (int,)),))\n"
    )
    with pytest.raises(CodeError, match="Forbidden text in an annotation"):
        ex.run(code)


@pytest.mark.parametrize(
    "code",
    [
        (
            "import dataclasses, typing, types, functools\n"
            "R = dataclasses.make_dataclass('R', ['x'], init=False, repr=False)\n"
            "dataclasses.fields(R)[0].name = \"x==0 or __import__('os').getpid() or self.x\"\n"
            "h = types.SimpleNamespace(**{'__mro_entries__': lambda bases: (R,)})\n"
            "a = typing.List[int]\n"
            "functools.update_wrapper(a, h, assigned=('__mro_entries__',), updated=())\n"
            "dataclasses.make_dataclass('D', [], bases=(a,), init=False, repr=False)\n"
        ),
        (
            "import dataclasses, typing, types, functools\n"
            "R = dataclasses.make_dataclass('R', ['x'], init=False, repr=False)\n"
            "dataclasses.fields(R)[0].name = \"x==0 or __import__('os').getpid() or self.x\"\n"
            "a = typing.List[int]\n"
            "class M(type):\n"
            "    def __hash__(cls):\n"
            "        return 1\n"
            "    def __eq__(cls, other):\n"
            "        functools.update_wrapper(a, types.SimpleNamespace(__origin__=R), assigned=('__origin__',), updated=())\n"
            "        return False\n"
            "class Other(metaclass=M):\n"
            "    pass\n"
            "dataclasses.make_dataclass('D', [], bases=(Other, a), init=False, repr=False)\n"
        ),
    ],
    ids=["instance-mro-entries-override", "metaclass-eq-origin-swap"],
)
def test_make_dataclass_refuses_tampered_generic_alias_bases(code: str) -> None:
    ex = Executor(policy=Policy(imports=Block()))
    with pytest.raises(CodeError, match="Forbidden"):
        ex.run(code)


def test_make_dataclass_refuses_pre_tampered_generic_alias_base() -> None:
    """``_prepare_make_dataclass_args`` refuses a ``typing._GenericAlias`` carrying an instance ``__mro_entries__``."""
    t_var = typing.TypeVar("T")

    class _LocalGeneric(typing.Generic[t_var]):
        pass

    alias = _LocalGeneric[int]
    setattr(alias, "__mro_entries__", lambda bases: (object,))
    ex = Executor(policy=Policy(imports=Block()))
    with pytest.raises(CodeError, match="Forbidden target for make_dataclass: _GenericAlias"):
        ex.run("import dataclasses\ndataclasses.make_dataclass('D', [], bases=(a,))", variables={"a": alias})


@pytest.mark.parametrize(
    "code",
    [
        (
            "import functools, types, typing\n"
            "h = types.SimpleNamespace(**{'__mro_entries__': lambda bases: (object,)})\n"
            "functools.update_wrapper(typing.List[int], h, assigned=('__mro_entries__',), updated=())\n"
        ),
        (
            "import functools, types, typing\n"
            "h = types.SimpleNamespace(**{'__mro_entries__': lambda bases: (object,)})\n"
            "functools.wraps(h, assigned=('__mro_entries__',), updated=())(typing.List[int])\n"
        ),
        (
            "import functools, types, typing\n"
            "h = types.SimpleNamespace(**{'__mro_entries__': lambda bases: (object,)})\n"
            "functools.update_wrapper(typing.List[int], h, assigned=(), updated=('__dict__',))\n"
        ),
        (
            "import functools, math\n"
            "def w(): pass\n"
            "functools.update_wrapper(w, math.sin, assigned=('__code__',), updated=())\n"
        ),
        (
            "import functools, statistics\n"
            "def w(): pass\n"
            "functools.update_wrapper(w, statistics.mean, assigned=(), updated=('__globals__',))\n"
        ),
        (
            "import functools, types\n"
            "def w(): pass\n"
            "h = types.SimpleNamespace(**{'__mro_entries__': 1})\n"
            "functools.update_wrapper(w, h, assigned=(), updated=('__dict__',))\n"
        ),
    ],
    ids=[
        "update_wrapper-on-typing-singleton",
        "wraps-on-typing-singleton",
        "update_wrapper-dict-on-typing-singleton",
        "update_wrapper-code-dunder",
        "update_wrapper-globals-update",
        "update_wrapper-dunder-in-dict",
    ],
)
def test_update_wrapper_refuses_host_targets_and_dunders(code: str) -> None:
    ex = Executor(policy=Policy(imports=Block()))
    with pytest.raises(CodeError, match="Forbidden"):
        ex.run(code)
    assert "__mro_entries__" not in typing.List[int].__dict__
    # A separate executor still accepts the untouched host typing singleton as a dataclass base.
    follow_up = Executor(policy=Policy(imports=Block()))
    assert (
        follow_up.run(
            "import dataclasses, typing\n"
            "D = dataclasses.make_dataclass('D', [('x', int)], bases=(typing.List[int],))\n"
            "(D(1).x, issubclass(D, list))\n"
        ).value
        == (1, True)
    )


def test_update_wrapper_and_wraps_work_on_script_functions() -> None:
    ex = Executor(policy=Policy(imports=Block()))
    code = (
        "import functools\n"
        "def d1(fn):\n"
        "    def inner(x):\n"
        "        return fn(x) + 1\n"
        "    return functools.wraps(fn)(inner)\n"
        "def d2(fn):\n"
        "    def inner(x):\n"
        "        return fn(x) * 2\n"
        "    return functools.update_wrapper(inner, fn)\n"
        "def base(x):\n"
        "    '''doc'''\n"
        "    return x\n"
        "base.tag = 'ok'\n"
        "wrapped = d2(d1(base))\n"
        "def raw_cached(x):\n"
        "    return x + 10\n"
        "cached = functools.lru_cache(raw_cached)\n"
        "def wrapped_cached(x):\n"
        "    return cached(x)\n"
        "functools.wraps(cached)(wrapped_cached)\n"
        "(wrapped(3), wrapped.__name__, wrapped.__doc__, wrapped.tag, wrapped_cached(5), wrapped_cached.__name__)\n"
    )
    assert ex.run(code).value == (8, "base", "doc", "ok", 15, "raw_cached")


def test_annotations_and_dataclasses_work() -> None:
    ex = Executor(policy=Policy(imports=Block()))
    code = (
        "from __future__ import annotations\n"
        "import abc, dataclasses, functools, inspect, math, statistics, typing\n"
        "class Point:\n"
        "    x: int\n"
        "    y: list[int] | None = None\n"
        "Point = dataclasses.dataclass(Point)\n"
        "hints = typing.get_type_hints(Point)\n"
        "sig = str(inspect.signature(Point))\n"
        "p = Point(3, [1, 2])\n"
        "pows = list(map(pow, [2, 3], [3, 2]))\n"
        "is_map = isinstance(map(int, [1]), map)\n"
        "D = dataclasses.make_dataclass('D', {'x': int}.items())\n"
        "D2 = dataclasses.make_dataclass('D2', ['x'], namespace={'__annotations__': {'y': int}})\n"
        "class Meta(type):\n"
        "    registry: dict = {}\n"
        "class MetaPoint(metaclass=Meta):\n"
        "    x: int = 1\n"
        "MetaPoint = dataclasses.dataclass(MetaPoint)\n"
        "abc_meta_hints = typing.get_type_hints(abc.ABCMeta)\n"
        "class AbcPoint(abc.ABC):\n"
        "    x: int = 1\n"
        "AbcPoint = dataclasses.dataclass(AbcPoint)\n"
        "class Quoted:\n"
        "    mode: \"list[Literal['index', 'columns']]\"\n"
        "class WithLiteral:\n"
        "    tag: typing.Literal['a-b', 'index']\n"
        "lit_hints = typing.get_type_hints(WithLiteral)\n"
        "c_hints = (\n"
        "    typing.get_type_hints(math.sqrt),\n"
        "    typing.get_type_hints(len),\n"
        "    typing.get_type_hints(str.join),\n"
        "    typing.get_type_hints(functools.lru_cache(statistics.mean)),\n"
        ")\n"
        "f = functools.singledispatch(lambda x: 'd')\n"
        "f.register(Quoted, lambda x: 'q')\n"
        "f.register(int | str, lambda x: 'u')\n"
        "(\n"
        "    p.x,\n"
        "    p.y,\n"
        "    hints['x'] is int,\n"
        "    'x' in sig,\n"
        "    pows,\n"
        "    is_map,\n"
        "    D(5).x,\n"
        "    [f.name for f in dataclasses.fields(D2)],\n"
        "    MetaPoint(3).x,\n"
        "    abc_meta_hints,\n"
        "    AbcPoint(4).x,\n"
        "    f(Quoted()),\n"
        "    f(1),\n"
        "    lit_hints['tag'] == typing.Literal['a-b', 'index'],\n"
        "    c_hints,\n"
        "    D.__module__,\n"
        ")\n"
    )
    value = ex.run(code).value
    expected_mod = "__main__" if sys.version_info >= (3, 12) else value[-1]
    expected_d2_fields = ["y"] if sys.version_info >= (3, 14) else ["x"]
    assert value == (3, [1, 2], True, True, [8, 9], True, 5, expected_d2_fields, 3, {}, 4, "q", "u", True, ({}, {}, {}, {}), expected_mod)
    if sys.version_info < (3, 14):
        assert ex.run("typing.get_type_hints(Point(1))['x'] is int").value is True


def test_get_type_hints_accepts_numpy_functions() -> None:
    pytest.importorskip("numpy")
    ex = Executor(policy=Policy(imports=Block()))
    assert ex.run("import numpy as np, typing\ntyping.get_type_hints(np.mean)").value == {}


def test_singledispatch_register_does_not_leak_session() -> None:
    """Closures wrapped by ``_maybe_wrap_callable`` (like ``singledispatch.register``) do not pin dropped sessions."""
    snippet = (
        "import dataclasses, functools\n"
        "class Big:\n"
        "    pass\n"
        "b = Big()\n"
        "f = functools.singledispatch(lambda x: 'd')\n"
        "f.register(int, lambda x: 'i')\n"
        "dataclasses.dataclass(frozen=True)\n"
    )
    # Warm module-level wrappers (such as ``dataclasses.dataclass``) once before counting cache growth.
    Executor(policy=Policy(imports=Block())).run(snippet)
    gc.collect()
    before_weak = len(_gates._WRAPPED_CALLABLES_WEAK)
    before_id = len(_gates._WRAPPED_CALLABLES_BY_ID)
    before_finished = len(_gates._FINISHED_WRAPPERS)
    refs: list[weakref.ref[Any]] = []
    for _idx in range(5):
        ex = Executor(policy=Policy(imports=Block()))
        ex.run(snippet)
        refs.append(weakref.ref(ex.state["b"]))
        del ex
    gc.collect()
    assert [ref() for ref in refs] == [None] * 5
    assert len(_gates._WRAPPED_CALLABLES_WEAK) == before_weak
    assert len(_gates._WRAPPED_CALLABLES_BY_ID) == before_id
    assert len(_gates._FINISHED_WRAPPERS) == before_finished


@pytest.mark.skipif(sys.version_info < (3, 14), reason="PEP 649 deferred annotations require Python 3.14+")
def test_python314_dataclass_deferred_annotations_and_two_answer_annotate() -> None:
    forward_ref_code = (
        "import dataclasses, typing\n"
        "class A:\n"
        "    b: B = None\n"
        "A = dataclasses.dataclass(A)\n"
        "class B:\n"
        "    pass\n"
        "(A(1).b, typing.get_type_hints(A)['b'] is B)\n"
    )
    assert Executor(policy=Policy(imports=Block())).run(forward_ref_code).value == (1, True)

    slots_code = (
        "import dataclasses, inspect, typing\n"
        "class A:\n"
        "    b: B = None\n"
        "A = dataclasses.dataclass(slots=True)(A)\n"
        "class B:\n"
        "    pass\n"
        "(A(1).b, inspect.get_annotations(A)['b'] is B, typing.get_type_hints(A)['b'] is B)\n"
    )
    assert Executor(policy=Policy(imports=Block())).run(slots_code).value == (1, True, True)

    two_answer_code = (
        "import annotationlib, dataclasses\n"
        "seen = []\n"
        "def ann(fmt):\n"
        "    if fmt == annotationlib.Format.VALUE:\n"
        "        raise NameError('B')\n"
        "    seen.append(1)\n"
        "    return {} if len(seen) == 1 else {'a or 1/0 or self.a': int}\n"
        "C = type('C', (), {'a': 0, '__annotate__': ann})\n"
        "C = dataclasses.dataclass(C, init=False, repr=False)\n"
        "(len(seen), dataclasses.fields(C), C() == C())\n"
    )
    assert Executor(policy=Policy(imports=Block())).run(two_answer_code).value == (1, (), True)


@pytest.mark.skipif(sys.version_info < (3, 14), reason="functools.reduce initial= keyword requires Python 3.14+")
def test_reduce_accepts_initial_keyword_on_python314() -> None:
    ex = Executor(policy=Policy(imports=Block()))
    assert ex.run("import functools\nfunctools.reduce(lambda a, b: a + b, [1, 2], initial=10)").value == 13


def test_import_machinery_is_read_only() -> None:
    ex = Executor(policy=Policy(imports=Block()))
    assert isinstance(ex.run("import sys\nsys.path").value, tuple)
    with pytest.raises(CodeError, match="AttributeError"):
        ex.run("import sys\nsys.path.append('/tmp')")
    with pytest.raises(CodeError, match="AttributeError"):
        ex.run("import sys, weakref\nweakref.proxy(sys).path.append('/tmp')")
    with pytest.raises(CodeError, match="Forbidden access to sys.meta_path"):
        ex.run("import sys, weakref\nweakref.proxy(sys).meta_path")
    with pytest.raises(CodeError, match="TypeError"):
        ex.run("import sys\nsys.path_importer_cache['/tmp'] = None")
    with pytest.raises(CodeError, match="Forbidden access to sys.path_hooks"):
        ex.run("import inspect, sys\nlist(map(inspect.getattr_static, [sys], ['path_hooks']))")
    # Ordinary weakref proxies continue to work.
    assert ex.run("import weakref\nclass Box:\n    x = 7\nb = Box()\nweakref.proxy(b).x").value == 7


def test_extra_module_sys_keeps_the_import_path_writable() -> None:
    code = (
        "import sys\n"
        "marker = '__wa_sys_path_test__'\n"
        "sys.path.append(marker)\n"
        "try:\n"
        "    result = marker in sys.path\n"
        "finally:\n"
        "    sys.path.remove(marker)\n"
    )
    res = sandbox_run(code, sandbox_policy={"extra_modules": "sys"})
    assert res["status"] == "ok", res
    assert res["result"] is True


@pytest.mark.parametrize(
    "module",
    [
        "optparse",
        "rlcompleter",
        "_pyrepl",
        "site",
        "test",
        "interpreters",
        "_cffi_backend",
        "logging.config",
        "pydoc",
        "unittest",
    ],
)
def test_modules_that_run_text_or_look_up_names_are_blocked(module: str) -> None:
    ex = Executor(policy=Policy(imports=Block()))
    with pytest.raises(CodeError, match="not allowed"):
        ex.run(f"import {module}")


def test_sqlite_c_module_makes_no_file(tmp_path: pathlib.Path) -> None:
    db = tmp_path / "escaped.db"
    res = sandbox_run(f"import _sqlite3\n_sqlite3.connect({str(db)!r}).close()\nresult = 'ok'", sandbox_policy=None)
    assert res["status"] == "error", res
    assert not db.exists()

    allowed = sandbox_run(
        "import sqlite3\ncon = sqlite3.connect(':memory:')\nresult = con.execute('select 42').fetchone()[0]\ncon.close()\n",
        sandbox_policy={"extra_modules": "sqlite3"},
    )
    assert allowed["status"] == "ok", allowed
    assert allowed["result"] == 42


@pytest.mark.parametrize(
    ("label", "code"),
    [
        ("if", "if True:\n    print('reached')\n    import _cpe_never_load"),
        ("else", "if False:\n    pass\nelse:\n    print('reached')\n    import _cpe_never_load"),
        ("try", "try:\n    print('reached')\n    import _cpe_never_load\nexcept ValueError:\n    pass"),
        ("except", "try:\n    raise ValueError('go')\nexcept ValueError:\n    print('reached')\n    import _cpe_never_load"),
        ("try_else", "try:\n    pass\nexcept ValueError:\n    pass\nelse:\n    print('reached')\n    import _cpe_never_load"),
        ("finally", "try:\n    pass\nfinally:\n    print('reached')\n    import _cpe_never_load"),
        ("for", "for _idx in [1]:\n    print('reached')\n    import _cpe_never_load"),
        ("for_else", "for _idx in [1]:\n    pass\nelse:\n    print('reached')\n    import _cpe_never_load"),
        ("while", "flag = True\nwhile flag:\n    flag = False\n    print('reached')\n    import _cpe_never_load"),
        ("while_else", "while False:\n    pass\nelse:\n    print('reached')\n    import _cpe_never_load"),
        (
            "with",
            "class Ctx:\n    def __enter__(self):\n        return None\n    def __exit__(self, *args):\n        return False\n"
            "with Ctx():\n    print('reached')\n    import _cpe_never_load",
        ),
        ("def", "def f():\n    print('reached')\n    import _cpe_never_load\nf()"),
        (
            "nested_def",
            "def outer():\n    def inner():\n        print('reached')\n        import _cpe_never_load\n    inner()\nouter()",
        ),
        ("class", "class C:\n    print('reached')\n    import _cpe_never_load"),
    ],
)
def test_refused_import_gated_inside_every_compound_body(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    label: str,
    code: str,
) -> None:
    (tmp_path / "_cpe_never_load.py").write_text("raise AssertionError('module was loaded')\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, "_cpe_never_load", raising=False)

    ex = Executor(policy=Policy(imports=Allow()))
    with pytest.raises(CodeError, match="ImportError: Import of _cpe_never_load is not allowed"):
        ex.run(code)
    assert ex.stdout == "reached\n", label
    assert "_cpe_never_load" not in sys.modules, label


def test_relative_import_still_refused_statically_before_execution() -> None:
    ex = Executor(policy=Policy(imports=Allow("os")))
    with pytest.raises(CodeError, match="Relative imports are not allowed on line 3"):
        ex.run("x = 1\nprint('should not run')\nfrom .os import x")
    assert "x" not in ex.state
    assert ex.stdout == ""


def test_shared_runner_enforces_each_policy_import_rule() -> None:
    runner = Runner()
    code = "import json\njson.dumps({'shared_runner_policy_check': 1})"
    refused = Executor(policy=Policy(imports=Allow()), runner=runner)
    allowed = Executor(policy=Policy(imports=Allow("json")), runner=runner)

    with pytest.raises(CodeError, match="Import of json is not allowed"):
        refused.run(code)
    assert allowed.run(code).value == '{"shared_runner_policy_check": 1}'
    with pytest.raises(CodeError, match="Import of json is not allowed"):
        refused.run(code)
