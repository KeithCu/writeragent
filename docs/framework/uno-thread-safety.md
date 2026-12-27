# Enforcing UNO Main-Thread Safety & Deadlock Prevention (Compile / Test / Run time)

## 1. The Problem We Are Trying to Kill

LibreOffice's internal architecture is written in C++ and relies heavily on VCL (Visual Class Library) and the UNO (Universal Network Objects) component model. **LibreOffice's VCL/UNO layer is strictly single-threaded.**

When Python code running in the WriterAgent extension touches a PyUNO object from a background worker thread, catastrophic and erratic failures occur:
- **C++ Memory Corruption & Crashes**: Concurrent invocation of UNO interfaces corrupts internal reference counters and dispatch tables.
- **Visual Glitches**: Concurrent UI operations cause the VCL rendering pipeline to draw black menus, blank sidebars, or freeze desktop windows.
- **Deadlocks (Lock Inversion)**: A background worker thread making a blocking UNO call can take an internal C++ solar mutex or dispatch lock while LibreOffice's main thread is waiting on the worker, deadlocking the entire office suite without a Python traceback.

See [`threading.md`](threading.md) and [`streaming-and-threading.md`](streaming-and-threading.md) for the core architectural model: **worker threads perform network I/O, heavy LLM processing, and subprocess IPC; all PyUNO interactions are marshalled back to the main UI thread via [`main.call`](../../plugin/framework/queue_executor.py) or [`main.post`](../../plugin/framework/queue_executor.py).**

**Cyclic GC only on main when the policy installs; workers never auto-collect.** `install` runs when `pythonloader` is in `sys.modules` (UNO loader hosted the process, not a guarantee of VCL) and `MainThread.has_async_callback` is true; then automatic cyclic collection is disabled at bootstrap and a background ticker posts collection to the main thread via `main.post` so finalizers and `PyUNO_del` run under SolarMutex (recursive), not on a worker that may hold a Python lock the UI thread needs. URP clients that exec the same bootstrap keep automatic GC. See [`plugin/framework/gc_policy.py`](../../plugin/framework/gc_policy.py).

### Logging PyUNO values

The UI thread often calls `log.*` from a VCL callback that already holds SolarMutex. `Handler.handle` holds the handler lock across `LogRecord.getMessage`, which runs `str(msg) % args`. `PyUNO_str` is a UNO call (`getImplementationName`, supported services, types) and deadlocks if the main thread already owns SolarMutex. `plugin/framework/logging.py` installs a log-record factory that replaces PyUNO proxies with the string `"<pyuno>"` before handlers run—including values nested in lists, tuples, or dicts—and preformats `exc_text` in that factory so exception formatting does not run under the handler lock. `__pyunostruct__` values become `<UNO TypeName: Message>`; their `exc_text` is `format_tb` plus that label.

Host tool-call and ppt-master `llm_request` error text is `resolve_exception_message` (`.Message` before `str`) because those handlers run on the pipe holder while `WarmChild._io_lock` is held and the UI thread may still be inside `run_blocking_in_thread`. `log.exception` stays; the record factory owns `exc_text` for `__pyunostruct__`.

### Why Concurrency Bugs Are "Whack-a-Mole"
Historically, threading bugs in this codebase were uncovered only after mysterious production hangs:
- **Timing & Doc-Size Dependent**: Race conditions often do not reproduce on a developer's machine with small documents, but reliably deadlock on large documents or slower machines under GIL contention.
- **No Stack Traces**: When two threads deadlock, neither crashes; the process simply stops responding, leaving no stack trace or error log at the offending call site.
- **Test Invisibility**: Standard unit tests mock UNO calls, and tests opting into `Policy.test_inline` run inline without `AsyncCallback`, meaning unit tests never exercise real thread boundary crossings unless tested under `Policy.test_marshal`.

**The Goal**: Make any off-main-thread UNO violation and any synchronous host-dispatch deadlock fail **loudly, deterministically, and immediately** — at author time via linters, in CI via thread-affine mocks, and at runtime via viral proxies — instead of surfacing as rare production deadlocks.

---

## 2. Why Formal Verification (CrossHair / deal) Does Not Help Here

It is critical to understand why our formal verification toolchain ([`formal-verification.md`](formal-verification.md)) cannot solve this problem:

- `deal` and CrossHair prove **value-level properties of pure, single-threaded functions** (e.g. "for all integer inputs $x > 0$, $f(x)$ returns a non-empty string").
- CrossHair executes functions under symbolic execution **in a single thread**. It models neither operating system threads, the Python GIL, nor UNO's C++ thread-affinity constraints. There is no `@deal.pre` contract that can express "this PyUNO object pointer may only be dereferenced from `threading.main_thread()`."
- **Thread affinity is an effect / typestate property** ("which thread is the CPU executing on when this instruction runs"), not a data value property.

The proper computer science model for thread affinity is **Function Coloring & Execution Contexts** (analogous to `async`/`await` in JavaScript/Python or `Send`/`!Send` in Rust):
- **Red functions** are Main-Thread-Only operations (PyUNO, UI, direct document mutations).
- **Blue contexts** are Background Worker threads (I/O, LLM network requests, venv IPC).
- **Yellow contexts** are Synchronous Host/Bridge Execution Contexts (Calc add-in evaluation `=PY()` / `=PROMPT()`, remote PyUNO socket dispatches).

A Blue context may transition to Red across an explicit recoloring boundary (`main.call`). A Yellow context is forbidden from calling blocking Red boundaries because the host/main thread is already waiting. This discipline is enforced through a combination of **runtime tripwires, thread-affine test fixtures, and static taint analysis**.

---

## 3. Function Colors & Execution Contexts Architecture

```
  ┌─────────────────────────────────────────────────────────────┐
  │                           RED                               │
  │                  (Main-Thread / UNO)                        │
  │  - PyUNO services & objects (ctx, desktop, doc models)      │
  │  - UI controllers, frames, windows, dialogs                │
  │  - Document modifications (format, insert, styles)          │
  └──────────────────────────────▲──────────────────────────────┘
                                 │
     recoloring boundary via     │   ILLEGAL from Yellow Context
     main.call()                 │   (Deadlock Hazard #402)
                                 │
  ┌──────────────────────────────┴──────────────────────────────┐
  │                           BLUE                              │
  │                   (Background Workers)                      │
  │  - HTTP requests & LLM streaming                            │
  │  - File I/O, local caching, embeddings computation          │
  │  - Subprocess IPC (venv worker, audio recorder)             │
  └─────────────────────────────────────────────────────────────┘

  ┌─────────────────────────────────────────────────────────────┐
  │                          YELLOW                             │
  │           (Synchronous Host/Bridge Dispatch)                │
  │  - Calc add-in formula eval: =PY(...), =PROMPT(...)         │
  │  - Remote PyUNO bridge dispatches & XJob triggers           │
  │                                                             │
  │  INVARIANT: May run on worker threads while main thread is  │
  │  synchronously waiting. MUST NOT block on main thread!      │
  └─────────────────────────────────────────────────────────────┘
```

### Understanding Red vs Blue vs Yellow

| Color / Context | Execution Environment | Permitted Operations | Forbidden Operations |
|---|---|---|---|
| **RED** | LibreOffice Main UI Thread | Direct PyUNO calls, UI dialogs, document reads/edits, VCL pump. | Long-running blocking network calls or CPU-heavy loops (freezes UI). |
| **BLUE** | Background Workers (`run_in_background`) | Network I/O, LLM calls, venv IPC, disk access. | Direct PyUNO access (must marshal to Red via `main.call`). |
| **YELLOW** | Synchronous Host Dispatch Context | In-memory computation, venv execution, non-blocking `main.post`. | Calling `main.call` (deadlocks against waiting main thread). |

**Note on Yellow as a Context**: Yellow is a dynamic **thread execution context**, not a static property of a function. Functions like `build_cell_context`, `confirm_unsaved_cell_edit()`, or helper routines may be executed on the main UI thread during user interaction (Red) or on a remote bridge worker thread during formula recalculation (Yellow). The runtime flag `in_sync_host_dispatch()` tracks whether the current thread is currently executing inside a synchronous host dispatch.

### The Two Foundational Facts That Make Enforcement Tractable

1. **Background threads have a single birthplace**:
   All background work in WriterAgent is spawned through [`run_in_background`](../../plugin/framework/worker_pool.py) (or a strictly allowlisted set of dedicated server/reader loops: `AsyncProcess` pipes, MCP server daemon, venv worker).
2. **UNO objects have a finite set of sources**:
   All PyUNO objects originate from factory getters in [`plugin/framework/uno_context.py`](../../plugin/framework/uno_context.py) (`get_ctx`, `get_desktop`, `get_toolkit`, `get_active_document`, `get_package_info`, `resolve_document_by_url`, `get_document_from_frame`).

By wrapping the sources and tagging the birthplaces, we achieve complete defense-in-depth across three enforcement layers:

---

## 4. Layer A — Runtime Tripwire & Viral Proxy (Catch Immediately on Dev Machine)

**Status:** Shipped in [`plugin/framework/thread_guard.py`](../../plugin/framework/thread_guard.py).
**Configuration**: Active by default in all dev and non-release builds (`WRITERAGENT_UNO_THREAD_GUARD=1`). Opt-out via `WRITERAGENT_UNO_THREAD_GUARD=0`.

Layer A converts what would be a silent race condition or production freeze into an **immediate exception with a complete Python stack trace** pointing directly at the offending line.

### A1. Reusable Assert & `@main_thread_only` Decorator
```python
def assert_main_thread(what: str) -> None:
    """Raise (if guard on) or log warning+stack (if guard off) when off the main thread."""
    if main.is_current():
        return
    task = get_background_task_name() or threading.current_thread().name
    msg = "UNO thread violation: %r touched UNO from background task %r; marshal via main.call()." % (what, task)
    if GUARD_ON:
        _notify_thread_violation(msg)
        raise RuntimeError(msg)
    log.warning(msg, stack_info=True)
```
- Decorates primary UNO entry points (`get_desktop`, `get_active_document`, `clear_writer_body` in `scratch_writer`, `confirm_unsaved_cell_edit`, etc.).
- One process-wide dialog: the popup is `main.post(..., bound_scope=None)` so Stop must not drop it. `WRITERAGENT_TESTING=1` still `log.error`s with `stack_info` and does not post. The flag clears only when the dialog callback finishes or the post itself fails. `set_background_task(None)` does not clear the flag.
- **Dev Builds (`GUARD_ON=1`)**: Displays a deduplicated modal error box on the UI thread and raises `RuntimeError`.
- **Dev Builds with Guard Disabled (`GUARD_ON=0`)**: Logs `log.warning(msg, stack_info=True)` so call sites are captured in logs without crashing user sessions.
- **Production Release OXTs (`make release`)**: Code packaging via `scripts/strip_code.py` replaces `thread_guard.py` with a minimal zero-overhead stub (`GUARD_ON = False`, `assert_main_thread` no-op, proxy unwrapped), while keeping `sync_host_dispatch()` and `in_sync_host_dispatch()` active for deadlock prevention. The stub also keeps `set_thread_violation_ui` as a no-op so `bootstrap_ui_hooks.register_framework_ui_hooks()` can import and register without `ImportError`. The release stub does not define `on_python_main_thread`; both builds use `MainThread.on_python_main_thread()`, which follows `MainThread.designated` and otherwise `threading.main_thread()`. `UNTAGGED_DUMMY_IS_CURRENT` stays false in the stub, so a release dummy upcall is not current.
- **Main Thread & Dummy Upcall Affinity**: In dev builds (`thread_guard.py`), untagged `_DummyThread` (LibreOffice C++ listener upcalls under SolarMutex) is allowed; a `set_background_task` tag or the designated-main hook excludes it. The release strict path is `MainThread.on_python_main_thread()` (designated, else Python main), plus `UNTAGGED_DUMMY_IS_CURRENT = False`. Proofreading and the Calc add-ins tag themselves via `background_if_dummy_thread` so dev matches that strict control flow.

### A2. Thread Tagging at Birth
In `run_in_background`, a thread-local task name is stamped on the worker thread for the duration of the task. Pooled workers (`wa-bg-*`) clear the tag in a `finally` block so recycled threads do not carry stale task identifiers. The runtime error message explicitly names the culprit task (e.g. `"touched UNO from background task 'web-search-embeddings'"`).

### A3. Viral Guarding Proxy (`_UnoThreadGuardProxy` / `guard_uno`)
Decorators only guard functions we remember to decorate. UNO sources wrap the object they return in `_UnoThreadGuardProxy`. Attribute access on that proxy asserts and wraps an interface-valued attribute. A method call on the proxy returns a raw `PyUNO_callable`, and that callable's return is not wrapped, so the rest of a chain such as `getCurrentController().getViewCursor()` is unguarded unless another boundary wraps it:
1. On every attribute lookup (`__getattr__`), method call (`__call__`), property setter (`__setattr__`), item lookup and assignment (`__getitem__` / `__setitem__` / `__delitem__`), containment, iteration (`__iter__` / `__next__`), context-manager entry, rich comparisons, and interface query (`queryInterface`), the proxy invokes `assert_main_thread(...)`. Property sets other than `_target` go to the target after the thread check, including names that start with `_`. `__dir__` asserts and then returns `dir` of the target. The `__iter__` wrapper checks the thread before it advances the raw iterator. Implicit special methods do not go through `__getattr__`, so those dunders are declared on the proxy. PyUNO methods are type `PyUNO_callable` (`pyuno/source/module/pyuno_callable.cxx`), module `builtins`, no `queryInterface`. `_is_pyuno` returns false for that name, so `proxy.method` is the raw callable and `proxy.method()` does not run `__call__`. The callable's return stays a real PyUNO object. Wrapping the callable made `pyuno.invoke` strip `uno.Any` and made `pyObject2Any` build an adapter instead of the real interface. The release stub has no proxy class: `guard_uno` returns the raw object and `is_guard_proxy` returns False.
2. Any PyUNO object returned by an attribute access, or by calling this proxy, is **recursively wrapped** in another `_UnoThreadGuardProxy`. A `PyUNO_callable` from attribute access is not wrapped, so the value that callable returns is not wrapped by this proxy. Strings, ints, and bools pass through. A `list`, `tuple`, or `dict` is copied recursively and its values are wrapped (dict keys are left as-is), so a container of interfaces cannot skip the guard. A tuple subclass becomes a plain `tuple`. Release `guard_uno` returns the original object.
3. If a guarded proxy is passed back into a property setter on a UNO object, the proxy automatically unwraps itself (`unwrap_uno`) to prevent wrapping overhead from leaking into LibreOffice C++.
4. `get_ctx()` keeps one proxy per component-context target, so `get_ctx() is get_ctx()` in dev matches the release stub (the raw object, already stable). A context that is already a guard proxy is returned as that object. `MainThread` still unwraps before it stores a context.

### A4. Yellow Context Refusal (`sync_host_dispatch`)
When Calc evaluates an add-in formula like `=PY("1+1")` or `=PROMPT(...)` via a remote PyUNO bridge, execution occurs in a **Yellow Context**:
- **Wrapped Entry Roots**:
  1. [`plugin/calc/python/function.py`](../../plugin/calc/python/function.py): `execute_python_addin` enters `with sync_host_dispatch():`. Public add-in entry points `py()` and `python()` forward directly to `execute_python_addin`.
  2. [`plugin/calc/prompt_function.py`](../../plugin/calc/prompt_function.py): `execute_prompt_addin` enters `with sync_host_dispatch():`. Public add-in entry point `prompt()` forwards directly to `execute_prompt_addin`.
  3. [`plugin/framework/thread_guard.py`](../../plugin/framework/thread_guard.py): `_notify_thread_violation` logs and posts a message box on the UI thread. It does **not** enter `sync_host_dispatch()` — a blocking marshal from the violation path deadlocks when the UI thread is already waiting (#402).
- **Why UI Listeners Are NOT Wrapped**: Standard UNO listeners (e.g. `actionPerformed` in `uno_listeners.py`) execute on LibreOffice's main UI thread during interactive user operations. Wrapping them would unnecessarily tag normal UI thread execution as host dispatches.
- **Refusal Mechanism**: Inside [`MainThread.call()`](../../plugin/framework/queue_executor.py), if `in_sync_host_dispatch()` is True on a non-main thread, execution is **refused immediately** with:
  ```
  RuntimeError: marshal refused: MainThread.call called from synchronous host dispatch context (deadlock hazard #402, fn=...)
  ```
- This prevents the 30-second timeout and lock inversion whenever the Yellow context is entered.
- `pump_main_thread_work_queue` uses the same off-main rule by returning, because the yellow wait polls it. It does not refuse when the yellow context is on the UI thread.

---

## 5. Layer B — Test-Time Enforcement & Determinism

**Status:** Shipped in [`tests/framework/thread_safety.py`](../../tests/framework/thread_safety.py) and [`tests/framework/test_thread_affinity.py`](../../tests/framework/test_thread_affinity.py).

### B1. Real PyUNO Test Suite with Active Guard (`make lo-test-threadguard`)
Native UNO tests (`plugin/testing_runner.py`) run against a live LibreOffice instance with real C++ PyUNO objects. `make lo-test-threadguard` executes the full suite with `WRITERAGENT_UNO_THREAD_GUARD=1`:
```make
lo-test-threadguard:
	WRITERAGENT_UNO_THREAD_GUARD=1 $(LO_PYTHON) -m plugin.testing_runner; \
	EXIT_CODE=$$?; $(MAKE) lo-kill; exit $$EXIT_CODE
```
Any worker thread that reaches a real UNO object without marshalling aborts the test with a stack trace.

### B2. Pytest Thread-Affine Mocks & Synthetic Pump (`uno_thread_safety` Fixture)
For fast CI tests where LibreOffice is not running:
1. `make_thread_affine_mock(raw_mock)` wraps unit test mocks in a `ThreadAffineMock` that asserts access is only made from the designated main thread.
2. `MainThread.install(Policy.test_marshal, designated=pump_thread, poke=poke_fn)` sets the process-wide policy to `Policy.test_marshal` and directs `MainThread.on_python_main_thread()` / `main.is_current()` to follow a synthetic test pump thread.
3. `Policy.test_marshal` disables the `Policy.test_inline` shortcut, forcing `main.call` to enqueue real `_WorkItem` objects and block until the `TestMainPump` thread drains the queue.
4. If a worker touches a mock directly without `main.call()` or `main.run()`, the mock immediately raises `AssertionError`, turning concurrency bugs into deterministic red CI tests.

### B3. Concurrency Regression Test Suite
- `test_yellow_context_refuses_call`: Asserts immediate `RuntimeError` when off-main host dispatch attempts blocking marshal.
- `test_yellow_context_allows_inline_when_on_main_thread`: Asserts GUI formula evaluation on main thread executes inline without errors.
- `test_notify_thread_violation_never_blocks`: Asserts guard violation reporting uses non-blocking `main.post`.
- `test_charts_process_events_regression_must_marshal`: Prevents regressions of the chart event loop hang (commit `0cfc6891`).
- `test_guarded_getter_from_background_fails_with_marshal_fixture`: Asserts `@main_thread_only` on `doc_type.get_document_type` still raises from `run_in_background` under the Layer B pump. Import `plugin.doc` on the test thread before spawning — first import on the worker hung Windows xdist (GHA 34423268523: `join` timed out with only "Starting task" logged).

### B4. MainThread Policies
Thread routing is owned by `MainThread` (`plugin/framework/queue_executor.py`), governed by four explicit policies:
- `Policy.production`: Standard runtime policy. Only the marshal thread inlines UNO; worker threads marshal via `AsyncCallback`. Pytest defaults to `Policy.production` (reset after each test in `conftest.py`).
- `Policy.eval_harness`: Headless eval / benchmark suite (`scripts/run_eval.py`, `tools_lo.py`). Disables `AsyncCallback` so UNO stays exclusively on the designated `_lo_thread`.
- `Policy.test_inline`: Fast inlined execution on untagged threads without `AsyncCallback`. Installed in `testing_runner.py` and `plugin.app.bootstrap` (via `WRITERAGENT_TESTING=1`); unit tests opt in explicitly with `main.install(Policy.test_inline)`.
- `Policy.test_marshal`: Thread-affinity testing (`tests/framework/thread_safety.py`). Forces queueing to synthetic test pump threads even during tests.

---

## 6. Layer C — Build-Time Static Analysis & Linters

Executed automatically via **`make test`** and **`make uno-thread-lint`** (**`make opengrep-lint`** + **`make thread-safety-lint`**).

```
                      ┌────────────────────────┐
                      │    make uno-thread-lint │
                      └───────────┬────────────┘
                                  │
         ┌────────────────────────┴────────────────────────┐
         │                                                 │
┌────────▼───────────────┐                     ┌───────────▼────────────┐
│   make opengrep-lint   │                     │ make thread-safety-lint│
│ (tests/semgrep/*.yml)  │                     └───────────┬────────────┘
└────────────────────────┘                                 │
                                   ┌───────────────────────┴───────────────────────┐
                                   │                                               │
                      ┌────────────▼───────────────┐                  ┌────────────▼───────────────┐
                      │ scripts/lint_thread_safety │                  │ scripts/analyze_thread_     │
                      │ (AST structural visitor)   │                  │  deadlocks.py (Call Graph) │
                      └────────────────────────────┘                  └────────────────────────────┘
```

### C1. Opengrep Taint Analysis ([`tests/semgrep/uno_thread_safety.yml`](../../tests/semgrep/uno_thread_safety.yml))
Uses `opengrep scan --taint-intrafile` to track cross-function dataflow within files:
- **Blue Roots (Taint Sources)**: Functions decorated with `@background`, worker functions passed to `run_in_background()`, and add-in entry points.
- **Red Sinks (UNO Operations)**: `uno_context` getters, `createUnoService`, `createInstanceWithContext`, `uno.getComponentContext`, document format/edit helpers.
- **Sanitizers**: `main.call`, `main.post`, `main.run`, `main.post_or_run`, and enclosing `if main.is_current():` branches.
- **Core Rules**:
  - `uno-off-main-thread` (ERROR): Flags direct UNO access in background workers.
  - `raw-uno-thread-ban` (ERROR): Rejects raw `threading.Thread`/`Timer` instantiation outside approved subsystems.
  - `blocking-marshal-in-sync-dispatch` (ERROR): Rejects `main.call` inside add-in evaluations and synchronous callbacks (regex rendered from `SYNC_HOST_ENTRYPOINTS`).
  - `raw-process-events-to-idle` (ERROR): Rejects direct VCL event pumps outside approved queue drain points.

### C2. Custom AST Linter ([`scripts/lint_thread_safety.py`](../../scripts/lint_thread_safety.py))
Parses Python ASTs across add-in and scripting boundary modules to enforce:
1. `unguarded-uno-access`: UNO source getters (`get_desktop`, `get_ctx`) must be structurally protected by an `if main.is_current():` block or `@main_thread_only` decorator.
2. `blocking-marshal-in-sync-dispatch`: Synchronous entry points (`SYNC_HOST_ENTRYPOINTS` in [`scripts/thread_safety_roots.py`](../../scripts/thread_safety_roots.py)) cannot contain calls to `main.call`.

### C3. Static Host-Dispatch Wait Analyzer ([`scripts/analyze_thread_deadlocks.py`](../../scripts/analyze_thread_deadlocks.py))
Builds a global class-aware function call graph across `plugin/` starting from `SYNC_HOST_ENTRYPOINTS` in [`scripts/thread_safety_roots.py`](../../scripts/thread_safety_roots.py):
- Walks call edges to detect if any synchronous host dispatch can reach `BLOCKING_OPERATIONS` (`main.call`). `main.call` is the only blocking wait modeled; there is no lock model.
- **Why Listeners Are Excluded from Static Yellow Roots**: Standard listener methods (`actionPerformed`, `textChanged`) are UI handlers on the main thread that legitimately initiate asynchronous worker pipelines. Treating them as static Yellow roots creates ongoing false positives across UI code. Static analysis focuses strictly on wrapped add-in and bridge roots; runtime Layer A (`in_sync_host_dispatch()`) protects against any off-main dispatch.
- **Suppression Mechanism**: Supports inline `# nodeadlock: <reason>` annotations if an edge needs manual verification override. A reason is required, matching is per line (a `def` line suppresses that function), and `# nosemgrep` is not honored here.

---

## 7. Infection-Start Chokepoints (Layer A Reference)

All UNO objects must be wrapped at birth using `guard_uno(obj)` or obtained via `get_ctx()` (which is pre-wrapped). Direct unmanaged calls to `uno.getComponentContext()` are strictly prohibited.

| Location | File Path | Guard Mechanism / Role |
|---|---|---|
| Primary UNO getters | `plugin/framework/uno_context.py` | Wrapped via `guard_uno()` on `get_ctx()`, `get_desktop()`, `get_active_document()`, `get_toolkit()`, `get_package_info()`. |
| Document Model Resolver | `plugin/framework/uno_context.py` | `resolve_document_by_url()` returns `guard_uno(doc)`. |
| Panel Frame Resolver | `plugin/chatbot/panel.py`, `panel_factory.py` | `get_document_model()` resolves frame controller model with `guard_uno`. |
| Hidden Document Loader | `plugin/doc/document_research.py` | `open_document_for_read()` guards hidden component model. |
| Desktop Enumeration | `plugin/doc/document_research.py` | `get_open_documents()` guards enumerated desktop models with `guard_uno()`. |
| Scripting Calc Resolver | `plugin/scripting/document_scripts.py` | `get_calc_document_from_ctx()` (UI commands only, never `=PY()`) wraps the active Calc model. A focused Writer, Draw, or Impress document returns `None` without enumerating (`is_draw` is Draw or Impress). Base, Math, and no current component still enumerate. The fallback returns the only open Calc model not counting registered scratch documents, or `None` when zero or several are open. |
| Script session document | `plugin/scripting/session_manager.py` | `document_for_script_session()` returns `guard_uno(model)`. A `doc:` pin from chat `python_run_script` returns `guard_uno` of that object and does not enumerate the desktop. |
| Calc Cell Editor Selection | `plugin/calc/python/editor.py` | `_get_active_calc_cell()` guards active cell interface. |
| Graphic Export Bridge | `plugin/writer/images/image_tools.py` | `export_graphic_object_to_bytes()` resolves via `get_ctx()`. |
| Locale Resolution | `plugin/framework/i18n.py` | `get_lo_locale()` uses `get_ctx()` on-main, falls back to `en_US` off-main. |
| MCP Context Resolution | `plugin/mcp_server/mcp_protocol.py` | Context resolution uses `get_ctx()`, not raw bootstrap context. |
| Document user properties | `plugin/doc/udprops.py` | Unwrap PropertyBag (proxy vs addProperty). Not `@main_thread_only`: `XFilter.filter()` runs on LO's Dummy-* dispatch thread during socket `loadComponentFromURL`. |
| Package id | `plugin/framework/uno_context.py` | `set_package_extension_id` at `main.py` / `main_core.py` bootstrap; `resolve_package_extension_id` uses the cache off-main. |

Null checks check for None. Live disposal is `DisposedException` / `is_disposal`. `_wrap_uno` also recursively wraps Python `list`/`tuple` elements and dict **values** (not keys) when `GUARD_ON`.

### Intentionally Unwrapped Boundaries (By Design)
- `MainThread._get_async_callback`: Stored context is unwrapped by `__init__` and `set_context`, and this method unwraps the service manager before creating `com.sun.star.awt.AsyncCallback` so worker bootstrap does not fire Layer A while `_init_lock` is held. Does not call `get_ctx()` (decorated) from that worker path.
- `main.py` Menu-Icon `GraphicProvider`: Runs exclusively on the main UI thread during extension load; does not leak document model references.

---

## 8. Case Studies & Resolved Deadlocks

### Case Study 1: Synchronous Bridge & Add-in Deadlock (Issue #402)
- **The Bug**: Assigning `=PY(...)` via remote PyUNO (`sheet.getCellByPosition(0, 0).FormulaLocal = '=PY("1+1")'`) deadlocked LibreOffice against `MainThread`:
  1. The remote UNO dispatch executed Calc formula recalculation synchronously on a remote PyUNO bridge worker thread (`Dummy-2`).
  2. `workbook_session_id()` called `main.call(_workbook_session_id_impl)` (waiting up to 30s).
  3. LibreOffice's main thread was synchronously blocked waiting for the remote UNO RPC dispatch to finish, so it could not pump the `MainThread` work queue.
  4. Those lookups were `session_key()` and `get_python_init_kwargs()` at the time of #402; both are gone. Current capture is `build_cell_context`. `diagnostics_workbook_key()` called `get_desktop` without checking `main.is_current()`, tripping the Layer A guard.
  5. The runtime guard's `_notify_thread_violation()` attempted a blocking `main.call(_show_popup, timeout=5.0)`, freezing the thread.
  6. When 30s elapsed, `format_addin_error_for_display()` mapped the timeout to a misleading `"Error: Python timed out. Open Settings → Python..."` message.
- **The Fix Applied**:
  - **Config-first mode check**: `workbook_session_id()` checks `python_session_mode()` before touching threads or marshalling.
  - **Off-main guard on all add-in UNO lookups**: Off-main `=PY()` captures session metadata in `build_cell_context` (empty session key and init kwargs without UNO); `diagnostics_workbook_key()` still checks `main.is_current()` and returns safe defaults off-main.
  - **Yellow context refusal**: `sync_host_dispatch()` context manager marks Yellow thread state; `main.call` immediately refuses blocking calls off-main.
  - **Non-blocking guard notifications**: `_notify_thread_violation()` uses non-blocking `main.post()` only when `AsyncCallback` is ready, and never blocks the worker thread.
  - **Distinct timeout classification**: `TimeoutError` from host execution formats distinctly from venv worker execution timeouts.

### Case Study 2: Calc Charts Process Events Hang (Commit `0cfc6891`)
- **The Bug**: `_process_events()` in `plugin/calc/charts.py` called `toolkit.processEventsToIdle()` on a path that could run without an active frame or on background worker threads.
- **The Fix**: Direct VCL event pumps are restricted to approved UI drain chokepoints (`pump_ui_idle` / `process_events_to_idle`) and verified by Semgrep rule `raw-process-events-to-idle`.

### Case Study 3: Shared-Kernel =PY() Recalc on Yellow Context & the Calling Document (Issue #411)
- **The Bug**: During Calc formula recalculations on background/bridge threads (`sync_host_dispatch()`), `=PY()` formulas in shared mode evaluated without an explicit `doc` argument (`PythonFunction(ctx)` default constructor). Attempting to resolve the active document via `focused_calc_document(ctx)` / `desktop.getCurrentComponent()` / `desktop.getComponents()` off-main tripped the Layer A thread guard in dev builds (`UNO call wrapper failed`), and risked first-matching the wrong workbook in release builds. Furthermore, after Resetting the Python Session, custom helper functions defined in the init script threw sandbox `Forbidden function evaluation` if helper tools were not re-seeded into the worker executor.
- **The Fix Applied**:
  - **Yellow context desktop query prohibition**: Formula execution under `sync_host_dispatch()` is strictly forbidden from querying `desktop.getCurrentComponent()` or `desktop.getComponents()`.
  - **Calling document from the add-in caller argument**: `=PY()` / `=PYTHON()` take LibreOffice's hidden caller argument (the `XPropertySet` first parameter in `XPythonFunction.idl`), which is the document whose cell is being calculated. That is the only document source: no front-window guess, no open-documents search, and no host-side last-active-workbook cache. A missing caller returns `Error: no calling document`. On the UI thread the shared-kernel session id, init kwargs, and `scoped_dir` are read from that document. Off-main the document is only passed through to UI-thread spill callbacks, so that evaluation runs with no shared session id and no init kwargs rather than borrowing another workbook's.
  - **Proxy Unwrapping & Fallback Resilience**: `session_manager.mint_document_key` (`unwrap_uno` before URL / user-defined properties) avoids nested proxy failures when reading document identity.
  - **Immediate Init Script & Helper Re-Seed**: `reset_workbook_python_session()` clears both the base `calc:…` and `:init` companion session in the worker sandbox, and immediately re-evaluates the init script to restore custom tools (`custom_tools`) and bindings across both shared and isolated sessions.
  - **`uno_read` Distinction**: `uno_read` re-raises `DocumentDisposedError` / `DisposedException` while returning `default` for non-disposal bridge failures.

### Editeng Proxies over URP

Editeng proxy bookkeeping inside LibreOffice is unlocked across remote URP bridges:
- `editeng/source/uno/unotext.cxx:SvxUnoTextRangeBase::~SvxUnoTextRangeBase` calls `mpEditSource->removeRange(this)` without holding the SolarMutex.
- `svx/source/unodraw/unoshtxt.cxx:SvxTextEditSourceImpl::removeRange` executes a bare `std::erase(mvTextRanges, ...)` while `addRange` is an unguarded `push_back`.
- Every text content, range, and cursor proxy of a shape shares that same edit source implementation.

When a remote client (such as `make test-uno` or the eval harness connecting over a URP pipe) rapidly opens and discards paragraph and portion enumerations across draw shapes, asynchronous proxy destructors interleave with constructor registrations on the remote bridge thread pool. This races in `removeRange` / `release()`, corrupting the heap and crashing soffice with `SIGABRT` (`free(): invalid pointer`). In contrast, the sidebar and MCP run in-process where proxy destruction is synchronous on the calling thread.

**Rule**: From a remote client, read shape text with `getString()` and do not hand-write loops over shape paragraphs or portions. A UNO test that checks paragraphs, runs or their properties reads them through `settled_text` ([uno-test-lifecycle.md](uno-test-lifecycle.md#look-a-shape-up-once-and-keep-the-proxy)). Shapes never carry redline Delete portions (`editeng/source/uno/unotext.cxx`, `WID_PORTIONTYPE`), and `getString()` joins paragraphs with `\n` identically without allocating editeng proxies.

---

## 9. Specialized Sub-Agents & Tools Threading

Specialized sub-agents (`plugin/doc/specialized_base.py`) run `DelegateToSubagent.execute` on background worker threads when `is_async()` is True.
- **Scaffolding**: `get_tools(doc=...)`, shapes canvas, open-documents enumeration, the document_research workflow hint (peer catalog via `list_v1_peers` / `getRuntimeUID`), and `ToolContext.active_page_index` via `DrawBridge` in `build_tool_execute_fn` must marshal through `main.call()` or `main.run()`.
- **Sync Domain Tools**: Run via `SmolToolAdapter` which marshals tool execution to the main thread by default.
- **Async Domain Tools** (`image_generate`, `research_delegate_read`): Run on caller worker threads and must marshal PyUNO access internally inside their own `execute_safe()` methods. Verified in [`tests/doc/test_specialized_delegation_threading.py`](../../tests/doc/test_specialized_delegation_threading.py).

---

## 10. Summary of Architectural Invariants

1. **No PyUNO Off-Main**: All PyUNO service instantiation, method calls, property reads/writes, and interface queries must execute on `threading.main_thread()`.
2. **Workers Spawn via `run_in_background`**: Raw `threading.Thread` and `threading.Timer` instantiation is banned outside vetted allowlists.
3. **No Blocking Marshal in Yellow Context**: Functions executing inside synchronous host dispatches (Calc add-in evaluation) must never call `main.call()`.
4. **Viral Proxy on UNO Sources**: All new UNO object sources must return `guard_uno(obj)` to propagate runtime checking across object graph traversals.
5. **Non-Blocking Error Reporting**: Concurrency guard notifications must use `main.post()` and never block background workers.

---

## 11. Open Items & Ongoing Audits (Living Document)

The following items are tracked for future enhancement:

| Item | Description & Rationale |
|---|---|
| **Live `=PY()` Shared Session over the Bridge** | Live `=PY()` cells over a remote bridge are covered: `plugin/testing_runner.py` drives headless soffice from a separate process (URP over a named pipe), and `tests/calc/python/test_function_uno.py` sets `=PY()` formulas, recalculates, and asserts values, spills, and error codes. Layer A is on by default in the dev build that PR CI installs. The Shared session between two live cells is not covered: headless soffice evaluates `=PY()` off the Python main thread, where the add-in gets no Shared `session_id`, so `test_geometric_shared_kernel_a3_reads_a1_f9_stable` (`tests/calc/python/test_geometric_recalc_uno.py`) is skipped. Its skip checks `show_window`, but `--visible` sets that and still starts soffice with `--headless`, and `--user-profile`, the only non-headless start, does not select this file. No runner mode therefore gives the test the Shared session it needs. |
| **Opengrep Inter-File Taint (`--taint-interfile`)** | Opengrep inter-file taint is currently in alpha (`v1.28.0-interfile.alpha.2`). Until mature, the gate uses `--taint-intrafile` and cross-file workers rely on explicit `@background` decorators. |
| **AST Linter Target Scope & Cross-File Taint** | `scripts/lint_thread_safety.py` scans `plugin/` with whole-codebase AST call graph tracing. It traces paths starting from `@background` entrypoints and `run_in_background` callbacks across files to `RED_UNO_SOURCES`, with `main.call` / `main.post` / `main.run` and `main.is_current()` serving as sanitizers. |
| **`uno_thread_safety` Pytest Fixture Adoption** | The fixture is currently opt-in for unit tests. Expanding its default use in tests that touch document helpers ensures off-main mock access is caught early in unit suites. |
| **Infection-Start Chokepoint Audits** | The viral proxy (`_UnoThreadGuardProxy`) relies on all factory origins wrapping returned objects in `guard_uno`. Any new UNO service factory or model loader must be audited to ensure it wraps returned objects at birth. |
| **`MainThreadToken` Deprecation** | Evaluated and removed. Instead of polluting hundreds of function signatures with nominal type tokens in a language without affine types, compile-time cross-file safety is enforced via AST call-graph tracing in `scripts/lint_thread_safety.py`. |
| **VCL `MemoryManager::checkStartReduceTimer` / `ImplStartTimer` off-thread timer** | Upstream VCL starts a `Timer` from whichever thread drops or registers a graphic and writes scheduler state without `SchedulerGuard` (Collabora image change works around it in `sc`) `[4822, 4836]`. |

---

## 12. UI Control Event Loop Recursion & Listener Re-entrancy Architecture

### 12.1 The UI Event Feedback Loop Hazard

A critical class of main-thread freezes occurs when programmatic UI control updates (e.g. refreshing a sidebar combobox text via `ctrl.setText()` or resetting dropdown choices via `ctrl.removeItems()` / `ctrl.addItems()`) trigger native UNO VCL event listeners (`BaseItemListener`, `BaseTextListener`).

Because LibreOffice's VCL control model does not distinguish between a user typing/clicking in a control vs. Python code programmatically populating the control during a config refresh, programmatic updates trigger synchronous event callbacks.

```
┌──────────────────────────────┐
│  Settings Dialog / User Edit │
└──────────────┬───────────────┘
               │ 1. set_config("text_model", ...)
               ▼
┌──────────────────────────────┐
│     event_bus.emit()         │
└──────────────┬───────────────┘
               │ 2. "config_changed" event
               ▼
┌──────────────────────────────┐
│ _refresh_controls_from_config│
└──────────────┬───────────────┘
               │ 3. ctrl.removeItems(), ctrl.addItems(), ctrl.setText()
               ▼
┌──────────────────────────────┐      SYNC VCL CALLBACK
│ UNO Control (XComboBox / ...)├──────────────────────────────┐
└──────────────────────────────┘                              │ 4. textChanged / itemStateChanged
                                                              ▼
                                               ┌──────────────────────────────┐
                                               │   ModelTextSyncListener      │
                                               └──────────────┬───────────────┘
                                                              │ 5. sync_sidebar_text_model()
                                                              ▼
                                               ┌──────────────────────────────┐
                                               │    update_lru_history()      │
                                               └──────────────┬───────────────┘
                                                              │ 6. set_config("model_lru@...", ...)
                                                              ▼
                                               ┌──────────────────────────────┐
                                               │ event_bus.emit() [RECURSIVE] │
                                               └──────────────┬───────────────┘
                                                              │
                                                              └──► Re-enters _refresh_controls_from_config!
                                                                   (Infinite Loop on Main UI Thread)
```

#### The `py-spy` Stack Trace Diagnosis
During live diagnosis of an active LibreOffice hang, `.venv/bin/py-spy dump --pid <soffice_pid>` captured the exact infinite recursion call stack on the main thread:

```text
Thread 425321 (main UI thread):
    set_config (plugin/framework/config.py:526)
    update_lru_history (plugin/chatbot/config_ui_helpers.py:359)
    sync_sidebar_text_model (plugin/chatbot/config_ui_helpers.py:377)
    on_text_changed (plugin/chatbot/panel_factory.py:554)
    textChanged (plugin/framework/uno_listeners.py:195)
    wrapper (plugin/framework/uno_listeners.py:126)
    populate_combobox_with_lru (plugin/chatbot/config_ui_helpers.py:332)
    _refresh_controls_from_config (plugin/chatbot/panel_factory.py:443)
    _on_config_changed (plugin/chatbot/panel_factory.py:275)
    emit (plugin/framework/event_bus.py:124)
    set_config (plugin/framework/config.py:558)
    set_text_model (plugin/framework/client/model_fetcher.py:489)
    apply_settings_result (plugin/chatbot/settings_dialog.py:124)
```

Today the sidebar commit path is `_SelectorItemSyncListener` / `_SelectorFocusCommitListener` → `sync_sidebar_text_model` → `_sync_sidebar_model` → `save` (`plugin/chatbot/config_ui_helpers.py`); `update_lru_history` is not on it.

---

### 12.2 Shipped Solution (Strategy 1)

The immediate fix combines panel-level re-entrancy guarding with LRU update deduplication:

#### 1. Panel Re-entrancy Flag (`_in_refresh_controls`)
In [`plugin/chatbot/panel_factory.py`](../../plugin/chatbot/panel_factory.py):
```python
    def _refresh_controls_from_config(self):
        """Reload model and prompt selectors from config.

        Re-entrancy Guard:
        Populating combobox controls below (via populate_combobox_with_lru -> ctrl.setText,
        removeItems, addItems) synchronously fires UNO listeners (_SelectorItemSyncListener,
        _SelectorFocusCommitListener). Without ``_in_refresh_controls``,
        those listeners treat programmatic UI updates as user edits, calling
        sync_sidebar_text_model -> save -> event_bus
        emit('config:changed') -> _refresh_controls_from_config in an infinite synchronous
        recursion loop on the main UI thread that freezes LibreOffice.
        """
        if getattr(self, "_in_refresh_controls", False):
            return
        self._in_refresh_controls = True
        try:
            # Control population logic...
            ...
        finally:
            self._in_refresh_controls = False
```

#### 2. Listener Re-entrancy Check
UNO listeners pass the panel reference and check `self.panel._in_refresh_controls`:
```python
class _SelectorFocusCommitListener(BaseFocusListener):
    panel: Any
    _sync_fn: Any

    def __init__(self, panel: Any, sync_fn: Any) -> None:
        self.panel = panel
        self._sync_fn = sync_fn

    def on_focus_lost(self, e: Any) -> None:
        if not self.panel._released and not self.panel._in_refresh_controls:
            self._sync_fn()
```

#### 3. LRU Deduplication Guard
In [`plugin/framework/model_lru.py`](../../plugin/framework/model_lru.py):
```python
def update_lru_history(val, lru_key, endpoint):
    scoped_key = f"{lru_key}@{endpoint}" if endpoint else lru_key
    lru_raw = get_config(scoped_key)
    lru: list[str] = [str(m) for m in lru_raw] if isinstance(lru_raw, list) else []

    # Short-circuit if value is already at top of LRU: avoids redundant save
    # and unnecessary config:changed event_bus emissions.
    if lru and lru[0] == val_str:
        return
    if val_str in lru:
        lru.remove(val_str)
```

---

### 12.3 What we shipped vs what we did not (and why)

This subsection is the record of the test/build follow-up to the hang in 12.1. It is **not** an open roadmap: do not "complete" the skipped items unless the conditions in each **Revisit when** clause actually happen.

#### Shipped

**Strategy 1 (already in tree):** panel `_in_refresh_controls`, listener checks, LRU short-circuit when the value is already `lru[0]`. Stops *this* sidebar path from treating programmatic `setText` as a user edit.

**Strategy 3 (event bus, this follow-up):** [`plugin/framework/event_bus.py`](../../plugin/framework/event_bus.py) drops a **same-event, same-thread** nested `emit` and logs a warning. Nested *different* events still run; a second `emit` of the same name *after* the first returns still runs.

Implementation notes that differ from the first sketch in git history:

- Dispatch state is **`threading.local()`**, not an instance `set` plus `RLock`. A process-wide/instance set would drop a legitimate same-name emit in flight on another thread. The hang is same-thread recursion, so thread-local is the property we want.
- Re-entrant `emit` **returns**; it does **not** raise. `emit` already swallows subscriber `Exception`s, so an inner raise would not fail pytest and would only show up as a log line. Tests assert call counts instead. `WRITERAGENT_TESTING` is not a reliable pytest signal (many unit tests never set it).

Tests: [`tests/framework/test_event_bus.py`](../../tests/framework/test_event_bus.py) (`test_emit_drops_reentrant_same_event`, nested different event, sequential same event).

**Strategy 4.2 (synthetic tests, this follow-up):** [`tests/chatbot/test_ui_reentrancy.py`](../../tests/chatbot/test_ui_reentrancy.py). A `FiringCombo` calls `textChanged` / `itemStateChanged` from `setText` / `addItems` / `removeItems` (the VCL behavior unit tests never had). It drives production `ChatPanelElement._wire_model_selectors` / `_refresh_controls_from_config`. Oracles: refresh is capped (`AssertionError` after 20 re-entries, so a missed guard fails in milliseconds, not a hang); guarded populate does not `set_config`; an unguarded text listener still writes LRU but the bus drop keeps refresh at one entry.

This is the test that would have caught last night **without soffice**. LRU skip is **not** the hang oracle (empty LRU still wrote config in the py-spy stack).

#### Not doing — keep these skipped unless the revisit condition is true

**Strategy 2 (`suppress_control_listeners` context manager).**  
Not shipped. The panel already has `_in_refresh_controls` and the listeners already check it. A context manager is another token to remember at every `setText` site; forgetting the `with` is the same class of bug, and the synthetic test already fails if populate re-enters. Extra API without a second consumer is noise.  
**Revisit when:** a *second* dialog or control family grows the same populate → listener → `set_config` pattern and a panel-level bool does not fit (multiple independent refreshes, shared listeners).

**Strategy 4.1 (AST linter `scripts/lint_ui_reentrancy.py`).**  
Not shipped. “Any `event_bus` subscriber that calls `setText` must have a guard” is intrafile, easy to evade (`populate_combobox_with_lru` in another module, `getattr` flags), and noisy on legitimate UI code. High false-positive cost for a pattern we now have a deterministic pytest for.  
**Revisit when:** a second dialog hits the same loop *and* nobody extended `test_ui_reentrancy.py`. Then a small allowlisted scan of those modules may be cheaper than hoping the next author copies the test.

**Raise on re-entrant emit under tests.**  
Not shipped. See Strategy 3: inner raise is swallowed by outer `emit`. Call-count / refresh-cap oracles are what turn red.

**Native LibreOffice UNO test for this loop.**  
Not shipped. The bug is same-thread and deterministic once the combo fires synchronously; a live VCL test adds CI time without a stronger oracle than the firing mock.  
**Revisit when:** we learn VCL fires a listener we did not mock (`removeItems` vs `setText` vs focus) and pytest is green while the office still hangs.

**Do not fold this into `lint_thread_safety.py`, Opengrep UNO taint, or `lo-test-threadguard`.**  
Wrong bug class. Everything in 12.1 runs on the main UI thread (red). Layers A–C stay green during this hang.

**Do not treat LRU dedup as sufficient.**  
`update_lru_history` skipping `set_config` when the value is already on top is a useful extra; the freeze still happens whenever `set_config` actually writes (empty LRU, new model, settings apply). The bus drop + panel flag + refresh-cap test are the hang nets.

---

## Cross-References

- [`threading.md`](threading.md) — Pool architecture, drain ownership, and subprocess IPC pipe safety.
- [`streaming-and-threading.md`](streaming-and-threading.md) — Drain loop, cancellation, and main-thread marshal checklist.
- [`formal-verification.md`](formal-verification.md) — Why value-level formal verification (CrossHair/deal) does not apply to thread affinity effect typing.

## Open

- `[eng M few]` Give `test_geometric_shared_kernel_a3_reads_a1_f9_stable` a runner mode where `=PY()` evaluates on the Python main thread, then run it in CI, so one live `=PY()` cell reading a name set in another (Shared session) is covered. Default runs skip it, and `--visible` lifts the skip but still starts headless soffice, which has no Shared session. (§ 11. Open Items & Ongoing Audits)
- `[eng S few]` Switch the opt-in `uno_thread_safety` pytest fixture on by default for unit tests that touch document helpers, so off-main mock access is caught early. (§ 11. Open Items & Ongoing Audits)
- `[eng S few]` Move the Opengrep gate from `--taint-intrafile` to `--taint-interfile` once the upstream inter-file taint mode leaves alpha. (§ 11. Open Items & Ongoing Audits)
- `[eng S few]` Audit every new UNO service factory or model loader so it wraps what it returns in `guard_uno` at birth, keeping the viral proxy intact. (§ 11. Open Items & Ongoing Audits)
