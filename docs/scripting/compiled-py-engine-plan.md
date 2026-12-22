# A compiled `=PY()` engine

Back to [NumPy in LibreOffice](../enabling_numpy_in_libreoffice.md).

**Status: plan, December 2026.** No engine code is in the repo yet. The current engine stays
the default until Keith says otherwise.

## The idea

`=PY()`, Run Python Script and the compute service run scripts through
[`local_python_executor.py`](../../plugin/contrib/smolagents/local_python_executor.py). It walks
the script's syntax tree and evaluates each node in Python, and every call, attribute read and
import is checked as the walk reaches it. That is the sandbox, and it is also why a Python loop in
a cell runs 20 to 340 times slower than in CPython.

The new engine **rewrites the syntax tree once**, putting a small guard function around each
place where a value enters the script, then **compiles the result and lets CPython run it**. The
policy is the same code as today. Only the place it is called from changes.

## Goals

- The same import policy, file gates, pickle rules, dunder rules and time limit, using the
  existing policy functions rather than copies of them.
- The script cannot replace, shadow or skip a guard.
- The time limit stops a script wherever it is, including one that swallows exceptions.
- Results match CPython. Where that differs from today's engine, the difference is listed below.
- Loops at least ten times faster than today, and no measurable cost for cells that only make a
  few NumPy calls.

Not goals: an airtight sandbox (the container and the scrubbed worker environment stay the real
boundary, see [numpy-jailsafe.md](numpy-jailsafe.md)), new syntax (decorators, `yield`, `global`,
`nonlocal`, `:=`, `match` stay refused), or any change to marshalling or UI.

## Where a value enters

> Every value is checked where it enters the script. After that, a name only holds checked values.

| Entry | What the rewrite does |
|---|---|
| Call | checks the callee before the call and the result after it |
| Method call `x.name(...)` | one combined guard for the read and the callee |
| Attribute read | forbidden names refused when the script is compiled, the value checked at run time |
| Attribute write or delete | refused on a module or a type |
| Subscript read | value checked |
| `for` and comprehension items | each item checked, and each unpacked part |
| Unpacking | each part checked, to any depth |
| Function and lambda parameters | checked on entry, `*args` and `**kwargs` included, so a value passed in by C code is covered |
| `with ... as` | value checked |
| `except` | a handler never catches the timeout or a host stop |
| Import | goes through today's `evaluate_import` |
| `str.format`, `format_map`, `string.Formatter` | a formatter that reads fields through the attribute guard |
| `getattr`, `operator.attrgetter`, `operator.methodcaller` | each step goes through the attribute guard |
| Built-in tools | wrapped with the result check, as today, so they stay checked when C code calls them |

Three rules apply at every one of these:

- **Frame and code objects never enter a script**, by type and not only by attribute name. In
  compiled code a frame is the user's own frame, so a frame object would lead to the engine's internals.
- **A syntax node the rewriter does not know is refused**, so a new Python version fails closed.
- **Library code that looks at its caller's frame** must not find more than it finds today. Where
  a library evaluates text against that frame, the engine calls it from a frame of its own.

Not checked: the results of operators such as `a + b`. Today's engine checks them because it
checks every node. Both operands have been checked, and the result is checked as soon as the
script reads something from it or calls it.

### Where the guards live

The guards are placed in the compiled code's constants, not in a namespace. The rewriter emits a
placeholder constant for each guard, and the engine swaps in the real function with
`code.replace(co_consts=...)`. There is no name to look up, so a global, a class body or an
import cannot shadow a guard, and code constants cannot be assigned. It is also the fastest place
to load from: one checked call plus one deadline check costs about 40 ns per loop step on Python
3.11, 3.12 and 3.13.

## The time limit

Today's walker looks at the clock every 256 nodes, so it stops a script wherever it is. An alarm
alone cannot replace that: Python lets `finally`, `__exit__` and similar constructs discard an
exception, and a script can do that to every alarm in turn.

The engine therefore uses both:

- **The alarm** (`SIGALRM`, repeating), which interrupts a blocking call.
- **A deadline check** at the top of every loop body, function body and comprehension step. Once
  time is up, each check raises again, so discarding one exception only reaches the next check.

Where there is no `SIGALRM` (Windows, or a run off the main thread) the existing thread fallback
sets the same deadline flag, and a Python loop on that thread stops at its next step. A script may
not change the alarm. A C call that never returns is still the host's to kill, as today.

The walker also stops at ten million operations. The deadline check covers a runaway loop, which
is what that counter is for, so the proposal is to drop the counter in the new engine. Keith
decides that when the engine is wired in.

## Differences from today's engine

These follow from running real Python. In each case the new result is CPython's.

| Script | Today | Compiled |
|---|---|---|
| A function assigns a name it also reads as a global (`def f(): c += 1`) | works on a copy | `UnboundLocalError` |
| Lambdas made in a comprehension and called later | each keeps its own loop value | all see the last value |
| A comprehension in a class body reads a class variable | works | `NameError` |
| `for` and `if` in a class body, `super()` when the first parameter is not `self` | refused | works |
| Function docstrings, class and function `repr`, wording of argument errors | the engine's own | CPython's |

The first one can stop a script that runs today, and the second can change a value without an
error. Both have to be settled with Keith before the default changes. The side-by-side run in
step 4 shows how often they occur in real cells.

## Speed

Prototype with every guard and the deadline checks, best of several runs on a 4-core cloud
machine, Python 3.13:

| Script | CPython | Today | Compiled | Against today |
|---|---:|---:|---:|---:|
| Sum in a loop, 100,000 steps | 13 ms | 238 ms | 12-24 ms | 10-20x |
| Recursive `f(18)` | 0.4 ms | 136 ms | 2-3 ms | 40-70x |
| List comprehension, 100,000 | 6 ms | 341 ms | 6-10 ms | 34-54x |
| Monte Carlo pi, 50,000 | 14 ms | 1,433 ms | 29-36 ms | 40-49x |
| `math.sqrt` and `math.sin`, 50,000 | 10 ms | 1,547 ms | 36 ms | 43x |
| Method of a user class, 20,000 | 3 ms | 655 ms | 24-36 ms | 18-27x |
| Whole-array NumPy, 1,000,000 | 8 ms | 9 ms | 7 ms | same |

Call-heavy loops are fast because a verdict is remembered for what it depends on: the owner's type
and the method name for a built-in method, the function itself otherwise. The same policy checks
run once per distinct callable instead of once per call.

The cost is the first run of a cell the worker has not seen, about 0.4 ms today and 1.1 ms in the
prototype for a six-line cell. Later runs use a cache with the same size limit as
[`sandbox_cache.py`](../../plugin/scripting/sandbox_cache.py).

## Where it lives

`plugin/contrib` takes bug fixes only, so the engine is a new module,
`plugin/scripting/venv/compiled_executor.py`. It has a subclass of `LocalPythonExecutor`, so
sessions, init scripts, named libraries and the compute worker keep the object they use now, and
it imports the policy functions from the vendored file. It goes into both bundle lists
(`scripts/build_compute_bundle.py`, `scripts/librepy_bundle_paths.py`) when something outside the
tests can select it.

## Steps

Each step is one PR, stacked on the one before. The old engine is the default throughout.

1. **The engine, whole, selected only by tests.** Every guard in the table, both timeout paths,
   prints and the cell's value, with tests that run on both engines: the refusals, the timeout
   cases and ordinary scripts. An engine with half its guards is never on master.
2. **Error messages and tracebacks.** The text a user sees, with the user's own line numbers and
   no host path.
3. **Selectable, off by default.** Sessions, init scripts, named libraries and the compute worker
   run on the engine a setting names. The sandbox test files run on both.
4. **Side by side.** The library docstring examples (today's engine agrees with CPython on 99.0%
   of 14,461) and real cells, on both engines, with every difference explained or fixed.
5. **The default.** Only on Keith's word, with the old engine still selectable.

**When to stop.** The idea is dropped, and the module deleted, if after step 1 a timeout case
cannot be made to stop, a refusal that holds today cannot be kept, or keeping them costs so much
that loops are less than about five times faster than today.

The compute image runs Python 3.14 and users' environments start at 3.11, so the engine's tests
have to pass on every version from 3.11 to 3.14, not only on CI's 3.13.
