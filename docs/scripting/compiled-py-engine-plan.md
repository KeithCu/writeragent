# A compiled `=PY()` engine

Back to [NumPy in LibreOffice](../enabling_numpy_in_libreoffice.md).

**Status, December 2026.** Done: the engine is
[`executor.py`](../../plugin/contrib/compiled_python_executor/executor.py) with
[`_rewrite.py`](../../plugin/contrib/compiled_python_executor/_rewrite.py) and
[`_guards.py`](../../plugin/contrib/compiled_python_executor/_guards.py), and scripts, `=PY()` cells
and the compute service run on it. The AST walker it replaced is removed, and there is no setting to
choose an engine. In this document "today" is the time before the change, when the walker ran everything.

## The idea

`=PY()`, Run Python Script and the compute service run scripts through
`local_python_executor.py`, vendored from smolagents. It walks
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
boundary, see [numpy-jailsafe.md](numpy-jailsafe.md)), new syntax beyond `global` and `nonlocal`
(decorators, `yield`, `:=`, `match` stay refused), or any change to marshalling or UI.

## Where a value enters

> Every value is checked where it enters the script. After that, a name only holds checked values.

| Entry | What the rewrite does |
|---|---|
| Call | checks the callee before the call and the result after it; `*args` elements and `**kwargs` mapping values are checked before expansion |
| Method call `x.name(...)` | one combined guard for the read and the callee |
| Attribute read | forbidden names refused when the script is compiled, the value checked at run time |
| Attribute write or delete | refused on a module or a type |
| Subscript read | value checked |
| Augmented assignment `owner[key] += v`, `owner.name += v` | target wrapped in a checking proxy so the loaded value is checked before the operator runs |
| `for` and comprehension items | each item checked, and each unpacked part |
| Unpacking | each part checked, to any depth; `a, b = x, y` binds each part like a plain assignment |
| Function and lambda parameters | checked on entry, `*args` and `**kwargs` included, so a value passed in by C code is covered. A lambda cannot rebind a parameter, so it refuses a value that a `def` would replace with a guarded version |
| `with ... as` | `__enter__` and `__exit__` must both exist before the block starts; value checked; `__exit__` is told about the timeout, a host stop or an exit, and cannot suppress it |
| `except` | a handler never catches the timeout or a host stop |
| `global`, `nonlocal` | allowed, but not for a tool's name or `__builtins__` |
| Assignment to a tool's name (`max = 0`) | refused at the top level of a cell; allowed for a function's own variable and a comprehension target. The script's calls of that name then go through the guards everywhere in the cell. An import, a class and `global` may not take a tool's name anywhere |
| Import | goes through today's `evaluate_import`; `import *` skips `__builtins__` and `super`, and fails when the module exports a name the script may not hold, for example `from threading import *` without `sys` in Extra modules or `from gc import *` without `gc`; import the names needed instead |
| `sys` internals | `sys.modules` and `sys.path_importer_cache` are handed back as read-only `MappingProxyType` (by identity); `sys.path` is handed back as a read-only `tuple` unless `sys` is in Extra modules; `sys.meta_path`, `sys.path_hooks`, `sys.addaudithook`, `sys.setrecursionlimit`, `sys.remote_exec` (Python 3.14), `sys._settraceallthreads`, `sys._setprofileallthreads`, `sys._dump_tracelets`, `sys._clear_type_descriptors` and `sys.monitoring` are refused |
| Worker-wide hooks and object scans | `threading.settrace`, `setprofile`, `settrace_all_threads` and `setprofile_all_threads` are refused unless `sys` is in Extra modules, like `sys.settrace`, because a hook left behind would end the threads of later runs; `gc.get_objects`, `gc.get_referrers` and `gc.get_referents` (which reach the sandbox's own records) and `gc.set_debug` and `gc.callbacks` (which persist worker-wide GC debug flags and callbacks after a run) are refused unless `gc` is in Extra modules. `gc.collect()` and the rest of both modules stay allowed |
| Shared policy gates | `types.CodeType`, `FunctionType`, `FrameType`, `CellType`, `TracebackType` refused by identity; `breakpoint`, `compile`, `delattr`, `dir`, `eval`, `exec`, `globals`, `locals`, `setattr`, `vars`, `__import__` refused from `builtins`; `webbrowser` refused without the OS flag; `asyncio` network entry points refused without the network flag; `tokenize.open`, `ConfigParser.read`, `io.open_code` and `dbm` opens gated by the files policy |
| `map`, `itertools.starmap`, `itertools.accumulate`, `functools.reduce` | stand-ins that check callee, items and result (fast-pathing plain non-calling tools and script functions) so raw values cannot pass through C iteration chains |
| `functools.partial` | `func`, `args` and `keywords` checked on every entry and call (never cached, because `partial.keywords` is mutable) |
| `functools.update_wrapper`, `functools.wraps` | stand-ins that accept only a script's own functions as `wrapper`, refuse forbidden dunder names in `assigned`, `updated`, and copied `__dict__` entries, and check every copied value |
| Stdlib text runners (`typing.get_type_hints`, `inspect.signature`, `functools.singledispatch.register`, `dataclasses.dataclass`, …; `_TEXT_RUNNERS` in `_gates.py`) | refuses internal helpers and `eval_str=True`, allows only plain type-name text in annotations, and requires plain identifier `str` field names on dataclasses (libraries keep the originals; on Python 3.14, `get_type_hints` also refuses `lru_cache` wrappers around annotated library functions) |
| `str.format`, `format_map`, `string.Formatter` | a formatter that reads fields through the attribute guard. For `str.format` it also numbers `{.name}` and `{[0]}`, which `string.Formatter` does only from Python 3.14 on; mixing `{}` and `{0}` is not refused |
| `getattr`, `operator.attrgetter`, `operator.methodcaller` | each step goes through the attribute guard |
| `operator.call` | checks the callee and the result, like a call in the script |
| By-name functions (`pkgutil.resolve_name`, `pydoc.locate`, `unittest.mock.patch`, …; `_BY_NAME_FUNCTIONS` in `_gates.py`) | the module in the name must be one the script may import, and the result is checked even when only C code receives it; a patcher of `unittest.mock` hands nothing over, so the object it would change is checked instead. `logging.config`, `pydoc` and `unittest` are blocked by default, so their entries matter only when the policy opens them |
| Host context stores | `policy.py`'s `context_store` keeps the active policy, the sandbox run record (`SandboxRun`: active flag, session id, bound folder) and the active named-scripts executor in closures whose context variables hold only opaque keys; an unknown key falls back to the closed value, and a script may not hold the functions of `policy.py` |
| Built-in tools | wrapped with the result check, as today, so they stay checked when C code calls them |

Three rules apply at every one of these:

- **Frame and code objects never enter a script**, by type and not only by attribute name. In
  compiled code a frame is the user's own frame, so a frame object would lead to the engine's internals.
- **A syntax node the rewriter does not know is refused**, so a new Python version fails closed. That
  includes nodes that are neither statement nor expression, such as type parameters (`def f[T](x)`).
- **Library code that looks at its caller's frame** now finds the script's frame. pandas gets an
  explicit, empty set of caller names for `eval` and `query`, and NumPy's C file functions, which take
  `open` from the caller's builtins, are called from a frame of the engine.

Not checked: the results of operators such as `a + b`. Today's engine checks them because it
checks every node. Both operands have been checked, and the result is checked as soon as the
script reads something from it or calls it.

### Where the guards live

The guards are placed in the compiled code's constants, not in a namespace. The rewriter emits a
placeholder string for each guard, with a random part so that no string of a script can match it, and
the engine swaps in the real function with `code.replace(co_consts=...)`. There is no name to look
up, so a global, a class body or an import cannot shadow a guard, and code constants cannot be
assigned. It is also the fastest place to load from: one checked call plus one deadline check costs
about 40 ns per loop step on Python 3.11, 3.12 and 3.13.

### The audit hook

[`audit.py`](../../plugin/contrib/compiled_python_executor/audit.py) installs one process-global
`sys.addaudithook` when the application calls `audit.install()` (safe to call more than once; inert
outside open audit windows and script-owned threads). Once installed, `Executor.run` and
`Executor.time_limited` open an audit window automatically, and WriterAgent's `run_sandboxed_code`
calls `audit.install()` with its Settings wording and opens `audit.window(policy)` for the whole
request. It backs up the per-callable gates when standard-library wrappers reach files, process
creation, sockets/name lookups, `ctypes`, raw `_thread` starts (3.12+), `sys.addaudithook`,
`sys.remote_exec`, `sys.settrace` or `sys.setprofile`, raising `PermissionError` so callers like `linecache.updatecache` degrade
quietly. Because subinterpreters raise no creation audit event on 3.13/3.14 and audit hooks are per
interpreter, `install` also wraps `_interpreters.create` / `_xxsubinterpreters.create` (refusing
calls during a sandboxed run unless the policy opens that module, without a frame walk so libraries
creating an interpreter for a script are also refused) and blocks `_testcapi`, `_testinternalcapi`
and `_testlimitedcapi` in `sys.modules` (in addition to `DANGEROUS_MODULES`).

- **Asker rule.** For a mapped event, the hook walks outward skipping standard-library and pseudo
  frames (`<frozen ...>`). The first other frame decides: a script code object (`script_policy`)
  judges the event by the policy that script was compiled under; any engine module means the
  current run asked; site-packages or host code means that caller asked and the event is allowed.
  If the whole stack is transparent, the owning thread decides (threads started by the script stay
  restricted even after the run returns; on 3.12+ thread-start audit events record who started each
  thread so unrelated host threads started during a run stay unrestricted). On Python 3.12+, when
  the thread decides, a thread the script owns is judged by the policy of the run that started it,
  even while another run with a different policy is active; a script frame on the stack still
  decides first, by its own policy.
- **Direct-call rule.** When no standard-library frame sits between the script and a file event, the
  hook defers to the per-callable gates because NumPy's C file functions open through the calling
  frame (`_from_this_frame`) and look identical to `io.open`.
- **Not covered.** Subinterpreters created outside the wrapped `create` functions (raw values inside
  a library's own container can still reach C code outside `map`/`starmap`/`accumulate`/`reduce`,
  for example a thread pool's `map`, and a third-party C extension can call the C API directly);
  third-party or host code between the script and the primitive (such as `pd.read_csv(url)` or
  `quant.fetch_historical_data`); C extensions that raise no event (such as duckdb, `_gdbm`,
  `_dbm`); directory listing (`os.listdir`, `os.scandir`); deferred callables the host runs later
  (`atexit`, `weakref.finalize`); script code the host calls on the main thread outside a run and
  outside `Executor.time_limited`; a raw `_thread` thread that outlives its run (on Python 3.12+
  starting one needs `_thread` opened;
  because only `threading.Thread` objects are tracked, it is unrestricted while no run is active
  and gets the active run's policy otherwise); on Python 3.11 (no thread-start event), a leftover
  script thread starting another thread after the run, or a leftover thread from a strict run that
  finishes while a wider run is still open (it is recorded when the last window closes and takes
  that wider policy); and frozen applications whose standard-library file names are relative rather
  than under `_STDLIB_DIR`.
- **False-refusal limits.** Cython or C extension code has no Python frame of its own, so
  standard-library Python it calls directly is blamed on the calling script frame (read-only opens
  under the initial `zoneinfo.TZPATH` are allowed to keep pandas time zones and
  `zoneinfo.available_timezones()` working). A finalizer (`weakref.finalize`) or `__del__` of a
  host or library object that the garbage collector runs during a script is also treated as the
  script's. Host functions defined in `<stdin>` or `<string>` code have pseudo-filenames starting
  with `<` and count as the script's. A thread that host code starts while serving a script's tool
  call counts as the script's, also after the run, so start shared pools before the first run or
  submit host functions to them. On Python 3.11 (no thread-start event), a host thread started
  during a run or an `Executor.time_limited` block counts as the script's.
- **Cost.** A Python-level audit hook costs about 0.11 µs per event, and `is_script_function` reads
  `func.__code__` (an `object.__getattr__` event) once per script function call.

## The time limit

Today's walker looks at the clock every 256 nodes, so it stops a script wherever it is. An alarm
alone cannot replace that: Python lets `finally`, `__exit__` and similar constructs discard an
exception, and a script can do that to every alarm in turn.

The engine therefore uses both:

- **The alarm** (`SIGALRM`, repeating), which interrupts a blocking call.
- **A deadline check** at the top of every loop body, function body and comprehension step, between top-level statements, and on wrapped tool calls. Once
  time is up, each check raises again, so discarding one exception only reaches the next check.

Where there is no `SIGALRM` (Windows, or a run off the main thread) the existing thread fallback
sets the same deadline flag, and a Python loop on that thread stops at its next step. A script may
not change the alarm. A C call that never returns is still the host's to kill, as today.

The engine is handed the request's exact float deadline rather than only the rounded integer passed
to `_gates.timeout`, so the watchdog (delay 0) and `setitimer` fire at the request limit instead of
overshooting by up to a second. The deadline stays armed when the script ends, so a thread it started stops at the same time. The
next cell sets a new deadline for the whole worker process (all its executors share one `Runner`), so if one starts before that time, the thread can
run until the new deadline. The worker also runs script code outside the script: `__deepcopy__` of an
init script's values, figure closing and `traceback.format_exc()` in `_fail_cell`, and `__iter__`,
`items` or `__str__` while it builds the reply. It does that inside `executor.time_limited`, with what is left
of the request's time (delay 0, so an already-expired run stays expired). No alarm is set there, so
only the deadline check stops such code.

The walker also stops at ten million operations. That counter is for a runaway loop, which the
deadline check covers, so the new engine has none.

## Differences from today's engine

These follow from running real Python. Apart from the refused names, the new result is CPython's, and
a script that wants to change a cell's name from a function says so with `global`, as everywhere else in Python.

| Script | Today | Compiled |
|---|---|---|
| A function assigns a name it also reads as a global (`def f(): c += 1`) | changes a copy, so `c` stays as it was | an error that suggests `global c` |
| Lambdas made in a comprehension and called later | each keeps its own loop value | all see the last value |
| A comprehension in a class body reads a class variable | works | `NameError` |
| `for` and `if` in a class body, `super()` when the first parameter is not `self` | refused | works |
| `self.__x` in a class | the name stays as written | `_Class__x`, so two classes keep theirs apart |
| `super = 1`, a class or an `except ... as` name that takes the name of a builtin tool (`class len`) | works | refused, as `len = 1` is on both |
| Unpacking an object that has only `__getitem__` | refused | works |
| Function docstrings, class and function `repr`, wording of argument errors | the engine's own | CPython's |

The first is Keith's decision: today's result is silently wrong. The second can change a value
without an error. It did not occur in any script of the side-by-side run below.

## Side by side

Both engines ran the same scripts, and value, printed text and errors were compared:

| Scripts | Compared | Real differences |
|---|---:|---|
| Docstring examples of NumPy, pandas, SciPy, SymPy, scikit-learn, NetworkX and the standard library | 33,370 | none; 16 more agree with CPython than on today's engine |
| Distinct cells the Calc converter made from 24 public workbooks, with the workbooks' values | 2,639 | none |
| Cells of the demo workbook | 34 | none |
| Notebook and documentation examples in this repo | 346 | none |

Uninitialized memory, the clock and unseeded random numbers differ from run to run on either engine
and are not counted.

## Speed

Every guard and the deadline checks, best of five runs on a shared 4-core cloud machine, Python 3.13:

| Script | CPython | Today | Compiled | Against today |
|---|---:|---:|---:|---:|
| Sum in a loop, 100,000 steps | 11 ms | 278 ms | 12 ms | 23x |
| Recursive `f(18)` | 0.2 ms | 113 ms | 2.6 ms | 44x |
| List comprehension, 100,000 | 4 ms | 383 ms | 6 ms | 68x |
| Monte Carlo pi, 50,000 | 8 ms | 1,467 ms | 30 ms | 49x |
| `math.sqrt` and `math.sin`, 50,000 | 8 ms | 1,556 ms | 46 ms | 34x |
| `list.append` and `dict.get`, 50,000 | 6 ms | 1,137 ms | 33 ms | 34x |
| Method of a user class, 20,000 | 2 ms | 760 ms | 24 ms | 31x |
| Unpacking rows, 20,000 | 6 ms | 349 ms | 29 ms | 12x |
| Whole-array NumPy, 1,000,000 | 6 ms | 8 ms | 5 ms | same |

Call-heavy loops are fast because a verdict is remembered for what it depends on: the owner's type
and the method name for a built-in method, the function itself otherwise. The same policy checks
run once per distinct callable instead of once per call. A callable that no module holds is remembered
through a weak reference, because `df.iloc` is a new object on every read and holds its DataFrame. If
its type has no weak references (`operator.itemgetter`), or the check replaced it, it is held until the
run ends or the table is full.

The cost is the first run of a cell the worker has not seen, about 0.3 ms today and 0.4 ms compiled
for a six-line cell. Compiled cells are kept in a cache with the same size limit as
[`_validate.py`](../../plugin/contrib/compiled_python_executor/_validate.py).

With the audit hook installed (Python 3.13, best of five): 300,000 compiled script function calls
take 95 ms vs. 60 ms without it, 300,000 compiled method calls 136 ms vs. 99 ms, a 20,000-step
NumPy loop 18.5 ms vs. 16.4 ms, and 30,000 walker calls 224 ms vs. 207 ms.

## Where it lives

The engine is three files in `plugin/contrib/compiled_python_executor`, WriterAgent's own package:
`_rewrite.py` rewrites the script's syntax tree, `_guards.py` holds the guards it calls, and `executor.py`
runs it. Imports go one way, from `executor` to `_guards` to `_rewrite`.
Sessions, init scripts, named libraries and the compute worker all run scripts through the
`SandboxExecutor` class of `executor.py`. The engine imports the policy functions and the runtime support (`timeout`,
the print container, traceback text) from `_gates.py`, which derives from smolagents. The package
imports nothing from WriterAgent: `plugin/scripting/sandbox_imports.py` installs a `Host` with
WriterAgent's import rule, module aliases and disposal check.
`COMPUTE_PLUGIN_FILES` in `scripts/build_compute_bundle.py` ships it to the compute service.

## Public API

`plugin/contrib/compiled_python_executor/__init__.py` lazily exports the standalone public API so
that importing `.policy` alone still loads only `policy` and `_modules`:

- **`Executor`**, **`Result`**, **`Runner`** (`executor.py`): `Executor(policy=..., functions=..., timeout=..., interrupt="none", runner=..., max_stdout=..., require_audit=False)` runs scripts via `run(code, *, variables=..., filename=..., deadline=...) -> Result(value, stdout)`. `state` persists across runs; `stdout` holds captured prints even after a failure or timeout. `timeout=None` with no `deadline` means no time limit; `deadline` is a `time.monotonic()` timestamp that replaces `timeout` for that run. Passing `require_audit=True` raises `RuntimeError` at construction unless `audit.install()` has been called. A nested or concurrent call to `run` on the same executor is refused with `InterpreterError`; run the inner script on a second `Executor` that shares `runner`. The inner script runs on the outer one's time; its own `timeout`, `interrupt` and `deadline` are ignored. A limit that passes inside such a nested run, or inside a `time_limited` block that joined the running script's deadline, ends the outer script, whose `run` raises `CodeTimeout`. `raise SystemExit` in a script is a `CodeError` from `Executor.run`, so it cannot end the embedding program (`evaluate` and WriterAgent's engine class let it through). The host's own `SystemExit`, such as from a signal handler during a thread-mode wait, comes out unchanged; in the other modes a handler that exits while the script runs on the main thread cannot be told apart and gives `CodeError`. The deadline stays armed after a run, so call a function that a script returned inside `with executor.time_limited(seconds):`, which raises `CodeTimeout` past its limit.
- **`Policy`**, **`Allow`**, **`Block`** (`policy.py`): `Policy(imports=Allow(), files=False, network=False, process=False)` replaces the host's import rule with its own `ImportRule` (which must be hashable and stable across calls).
  - `Allow(*names)` allows only `BASE_BUILTIN_MODULES` and *names* using smolagents wildcard rules (`"numpy.*"` opens submodules, `"numpy"` alone does not, `"numpy.random"` also covers its parent `"numpy"`, `"*"` opens all modules; a pattern that starts with `"*"` such as `"*.path"` covers no top-level parents, because those would be every top-level module).
  - `Block(*names, extra=())` allows everything except the default blocklist plus *names*, with *extra* winning over both.
  - `UNGUARDABLE_MODULES` (native-code and subinterpreter modules: `ctypes`, `_ctypes`, `cffi`, `_cffi_backend`, subinterpreter modules, `_test*capi`) are always refused by `Policy.allows` and never appear in `Policy.relaxed_roots`, under any import rule or switch.
  - `files=True` opens the file gate, gives scripts `open`, and allows `shutil`, `tempfile`, `sqlite3`, and `_sqlite3` (`pathlib`, `io`, and `glob` still need an `Allow` entry). `network=True` and `process=True` allow the modules for those capabilities and relax their call gates (including C-extension twins like `_socket`). An import rule alone does not open the functions of `os`, `shutil`, `tempfile`, `sqlite3`, or `_sqlite3`.
- **`audit`** (`from compiled_python_executor import audit`): `audit.install(reasons=None)` installs the process-wide audit hook and subinterpreter guards once at startup and wires `audit.window(policy)` into `Executor.run` and `Executor.time_limited` (it raises if an existing audit hook refuses new hooks); `audit.window(policy)` is a context manager for callers running `SandboxExecutor` directly. With the hook installed, standalone `Policy` runs also refuse standard-library wrappers reaching files, programs, or the network with the matching switch off (including `Allow("asyncio")` opening connections with `network=False`, `Allow("tempfile")` / `Allow("shutil")` / `os.makedirs` under `Allow("os")` with `files=False`, and raw `_thread` starts, `sys.settrace`, `sys.setprofile`, and `sys.addaudithook` reached through library code). Naming the capability's own module in `Allow` opens it with the switch still off: `Allow("socket", "logging.handlers")` lets `SocketHandler.makeSocket()` connect with `network=False`, and `Allow("subprocess")` lets wrappers run programs with `process=False`.
- **`CodeError`**, **`CodeTimeout`** (`_gates.py`): `CodeError` is the base `Exception` for script failures (`InterpreterError` subclasses `CodeError` and `ValueError`; `CodeTimeout` subclasses `CodeError` and carries `user_traceback`).
- **`CompiledPythonExecutor`** (`smolagents.py`): the package's exported smolagents `CodeAgent` adapter. It wraps `Executor` with `Policy(imports=Allow(*additional_authorized_imports))` (and accepts keyword-only `require_audit=False`), intercepts `final_answer` as a terminal `CodeOutput(..., is_final_answer=True)`, exposes `state["_print_outputs"]` even after errors/timeouts, and preserves attributes on callable tool objects. WriterAgent's own blocklist class is `SandboxExecutor` in `executor.py`.

### Interrupt modes

- **`"none"` (default on `Executor`)**: uses only the daemon watchdog flag checked at loop, function, statement, and tool boundaries. Leaves `SIGALRM` untouched and works with fractional timeouts on any thread.
- **`"signal"` (default on `evaluate` / WriterAgent)**: arms `SIGALRM` on the main thread (falling back to a worker thread elsewhere); requires whole seconds >= 1 (`1.5` raises a plain `TypeError`, not `CodeError`). With `"signal"`, a `deadline` is checked by the flag only and no alarm is armed for it.
- **`"thread"`**: runs each script on a worker thread. A blocked C call can outlive the limit (`timeout` or `deadline`). By default `run` then waits up to the same time again plus 2 seconds before it raises `CodeTimeout`; with `Runner(drain_on_timeout=False)` it raises at the limit. The next run is refused until the script has ended, also after a Ctrl-C. `runner.drain()` waits for it and returns `True` as long as it is still running. If the earlier script has ended and was not drained, the next run first calls the function given to `runner.when_drained()`, before it sets its `variables` and opens its audit window.

### Self-import rule and edge cases

- **Self-import and engine refusal:** scripts cannot import the package or reach its modules under any rule (`Allow("*")`, `Block(extra=...)`, or WriterAgent's "Extra modules"), `BASE_BUILTIN_MODULES` / `DANGEROUS_MODULES` are immutable tuples, `__main__` is on `DANGEROUS_MODULES` (while excluded from `GATED_ROOTS` so a script's own classes still work; named libraries run with `__name__` prefixed by `wa.scripts.` / `wa.doc.` so titles like `site` or `test` never collide with `GATED_ROOTS`), and holding an engine object or class (`SandboxExecutor`, `Executor`, `Runner`) is refused.
- A dotted `Allow` entry (such as `Allow("os.path")` or `Allow("subprocess.x")`) lets the parent be imported, but does not open its functions; opening a gated top-level module's callables requires naming the module itself or all of it (`"subprocess.*"`), except for `os` and file-blocked modules which also require `process=True` or `files=True`.
- `Allow("os")` exposes the filtered `_FileOsProxy` (not the real `os`) unless `process=True` is set, and automatically covers `os.path`'s real implementation module (`posixpath` / `ntpath`) so `os.path.join(...)` works while `import os.path` stays refused unless `os.path` or `os.*` is allowed.
- `eval`, `exec`, `setattr`, `delattr`, `vars`, `dir`, `breakpoint`, dangerous `sys` functions (`sys._getframe`, `sys.settrace`, `sys.monitoring`, etc.), the `threading` trace and profile setters, and `gc.get_objects`, `gc.get_referrers`, `gc.get_referents`, `gc.set_debug`, and `gc.callbacks` stay refused under every `Policy` import rule, including `Allow("*")`.
- The smolagents adapter keeps `files=False` and `process=False`, so `io.open`, `pathlib` file reads, `tempfile`/`shutil`/`sqlite3` functions, and `os.listdir`/`os.getpid`/`os.system` stay refused even with `["*"]` or `["os"]`; file functions (including `os.listdir`) need `Executor(policy=Policy(files=True, ...))`, while `os.getpid` and `os.system` need the real `os`, from `Policy(imports=Allow("os"), process=True)`, or a host Python function that wraps the call in `additional_functions`.
- File access in a thread started by a script stays refused even under `Policy(files=True)`, because the file gate reads the thread's own policy.
- A custom `ImportRule` implementing only `allows(name)` works, but opens no callable gate unless it also exposes `roots`.
- `Policy(process=True)` allows `subprocess`, `multiprocessing`, and `pty`, and relaxes `os` so `Allow("os")` gives the real `os` (which can write files).
- Constructors do not check whether listed modules are installed; missing modules fail at the script's import line.
- Inside WriterAgent's process, the installed `Host`'s `passthrough` and `name_hints` still apply to public `Executor` instances.

## Steps

Each step is one PR, stacked on the one before.

1. **The engine, whole, selected only by tests (done).** Every guard in the table, both timeout
   paths, prints, the cell's value, and error text and tracebacks with the user's own lines. The
   refusals and ordinary scripts were tested on both engines. An engine with half its guards is never
   on master.
2. **Selectable (done).** `SandboxPolicy.compiled` and the compute service's `engine.compiled` chose
   the engine, and the sandbox test files ran on both. Step 5 removed the choice.
3. **Side by side (done).** Library docstring examples and real cells on both engines, with every
   difference explained or fixed. See the results above.
4. **The default (done).** The prompt text in `import_policy.py` no longer lists `global` and
   `nonlocal` as blocked.
5. **Remove the walker (done).** Gone are `scripting.python_compiled`, `SandboxPolicy.compiled`,
   `engine.compiled` and `PYTHON_COMPUTE_COMPILED` in the compute service, the `both_engines` test
   fixture, and about 1,740 lines of `local_python_executor.py`: `LocalPythonExecutor`,
   `evaluate_python_code`, `evaluate_ast` and every other `evaluate_*` function except
   `evaluate_import`. The policy functions stay (now in `_gates.py`), because the compiled engine calls them, and
   `BASE_SYNTAX` lists the node types a script may use.

**When to stop.** The idea is dropped, and the module deleted, if after step 1 a timeout case
cannot be made to stop, a refusal that holds today cannot be kept, or keeping them costs so much
that loops are less than about five times faster than today.

The compute image runs Python 3.14 and users' environments start at 3.11, so the engine's tests
have to pass on every version from 3.11 to 3.14, not only on CI's 3.13.
