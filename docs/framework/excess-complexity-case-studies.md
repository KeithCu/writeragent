# Excess complexity: case studies

Two files from the "s55" cleanup loops, dug layer by layer and commit by
commit. The kinds of excess (numbered 1 to 25), the decision rule and the risks
are in the guide,
[excess-complexity-archaeology.md](excess-complexity-archaeology.md). Kind
numbers below are the guide's.

- [`plugin/scripting/venv_worker.py`](#worked-example-pluginscriptingvenv_workerpy):
  hardening, consolidation, an overreach and its correction, then the cleanup.
- [`plugin/framework/tool.py`](#worked-example-pluginframeworktoolpy): how
  hardening leaves the same fix in several places, and how later passes find
  the copies.

## Worked example: `plugin/scripting/venv_worker.py`

One file, ~1,600 lines, 100+ commits (the strata below start on Oct 10). It manages the long-lived
user-venv Python child that runs `=PY()` and trusted actions. It is a good
single specimen because it went through every layer the guide describes, and a
reader can see how the kinds of excess interact. (Commit hashes are from
`git log --follow -- plugin/scripting/venv_worker.py`.)

### Stratum 1: hardening (Oct 10–18)

Bug-hunt commits added the machinery: heartbeat protocol and child stdout
locking (`e7c70bc21`), spawn on a manager-lifetime thread for parent-death
signalling (`03bd1e13d`), host-only setup before the frame write
(`e50f3edd8`), pipe ownership and shutdown signalling (`cbb5f1f2d`), a log-once
for unknown frames (`69519b1c2`). Each came with a long incident comment. All
of it was reasonable. The result was a file where almost every guard had a
story, and some stories had stopped being true.

### Stratum 2: consolidation (Oct 18, `ed7ffb0af`, `9eac98147`, `5bf494d52`)

Three commits in one afternoon replaced bespoke mechanisms with shared ones.

- **Kind 4, kind 10.** A per-write daemon thread existed so a stalled child
  could not hold `_io_lock`. It was replaced by
  `ipc.write_packed_frame_with_timeout` (~40 lines gone, along with
  `_stdin_writer_thread`). The reading side had a POSIX `select()` path, a
  Windows threaded path, and a per-platform `_read_exact_win32`. A comment on
  the old code said "Do not merge this with `ipc.read_pickle_frame_with_timeout`…
  a hang-regression risk for `=PY()`." In `9eac98147`, the same series, they were merged into
  `read_frame_payload_with_timeout`, with new tests in `test_ipc.py`. The caution had been about a state that
  later work made unnecessary, which is how kind 11 (hardening that becomes
  redundant) arises.
- **Kind 8, as an *addition*.** `_ExecRequest`, a frozen dataclass, replaced a
  `_build_request(code=…, data=…, …)` keyword list that was threaded through
  several methods. Not every simplification deletes. This one adds a type to
  stop the same 19 fields being passed by name through four layers, and
  `wire()` is the one place that decides what goes on the wire.
- An earlier trim (`b882b57e1`) removed a `try/except` around
  `clear_python_addin_cache()` in `_clear_host_state_after_worker_death`.

### Stratum 3: an overreach, then a correction (Oct 18, `709373f57`, `d51946eb0`)

`709373f57` moved ~150 lines of incident comments out of `venv_worker.py` into
a new `docs/scripting/venv-worker-history.md`. `d51946eb0` reverted it a few
hours later: "Put the knowledge back next to the guards it explains. Plain tips
only: no What/How/Why template blocks and no separate history doc."

This is the boundary on kind 12. Comments that narrate *what the code used to
be* can be reduced to the current rule. Knowledge about *why a guard exists*
belongs next to the guard, not in a separate file nobody opens while editing.
That is the line the s55 passes have kept to since.

### Stratum 4: the cleanup batches (Oct 28–29, `d349f172e`, `9d55670a9`, `2b4e3a34d`)

The three passes, with the kinds from the taxonomy:

| Change | Kind |
|---|---|
| `_WorkerRetired("Python worker was replaced by a new venv path and will not be restarted")` repeated as the argument at five raise sites; the message became the exception's default (`raise _WorkerRetired()`) | 1 |
| Seven `_worker_error(code, msg, details={"exe": self.exe, ...})` call sites became `self._err(code, msg, **extra)` | 1 |
| `getattr(self, "pool", WORKER_POOL_DEFAULT)` → `self.pool` (the attribute is always set in `__init__`) | 2 |
| `_worker_registry_key(exe, pool)`: a one-line f-string helper with one caller | 5 |
| `_disable_systemd_scope()`: three lines, one caller | 5 |
| `_take_reap_handles` / `_inherit_reaps`: an accessor pair for one handoff, inlined at the single call site under the same lock | 5, 8 |
| `_maybe_dispatch_ppt_master_response` inlined into `_maybe_dispatch_intermediate_response`, which was its only caller | 5 |
| `_reap_handles`, `_spawn_handle`, ... declared in the class body *and* assigned in `__init__`; the class-body declarations were deleted | 5 (declarations twice) |
| `PythonWorkerManager.pool_is_running()`: a public classmethod whose only caller was a test | 6, 13 |
| `heartbeat_grace_sec`: an optional parameter threaded through `_ExecRequest`, `_execute_ipc`, `run_code_in_user_venv` and into the heartbeat logic; no production caller passed it (tests asserted it was *not* passed), and the logic always fell back to `EMBEDDINGS_HEARTBEAT_GRACE_S` | 8 |
| `return None, err or _worker_error("VENV_NOT_FOUND", …)` fallbacks → `return None, err`; `err or _worker_error(...)` → `assert err is not None; return err` | 2, 6 |
| Two parallel `if embeddings:` branches (message + log line) → one `prefix`/`which` variable and one format string each | 3 |

The second to last row is a small one worth studying: a defensive fallback
("if there is no error, make one up") became an invariant (`_get_worker_manager`
returns `(manager, None)` or `(None, error)`). Under this codebase's rules that
is the better form, because if it is ever violated it should be loud.

### What this file shows

1. **The line count is not the metric.** From the consolidation commits to
   today the file went from 1,595 to 1,590 lines. The cleanup removed *concepts*
   (a writer thread, two platform readers, an accessor pair, a grace-period
   knob, a dead classmethod) while earlier commits added capability. A reader
   who opens the file now meets fewer things that need explaining.
2. **The strata depend on each other.** The Windows reader comment in stratum
   1 said not to merge the readers. Stratum 2's `ipc` consolidation removed
   the reason for that comment. Later passes then found smaller leftovers
   (the grace-period parameter, the accessor pair) that were only visible once
   the bigger structure had settled. A cleanup pass early in the file's life
   would have been working on code whose structure was about to change.
3. **Most items are individually trivial.** There are 8+ small moves in
   stratum 4 and none is clever. The value is that they are made *together*,
   with a reader who can open `ipc.py` and `test_trusted_rpc.py` to confirm
   that no caller passes the parameter.
4. **The preconditions did the work.** `_err` is trivially safe because every
   IPC failure becomes a structured error payload. `heartbeat_grace_sec` could
   be removed because grep and the typechecker see every caller. The `assert
   err is not None` is acceptable because `_get_worker_manager` is the only
   producer of that pair, and it is in the same file.
5. **It borrows from the guide's other examples.** Kind 8 (plumbing) here is the same
   shape as `convert_fn` in `vision_html_export`. The `_before_handout` /
   `_epoch` removal in `compute_service/worker_base.py` is the same shape as
   the writer-thread removal (kinds 13/14 vs kind 10): a protocol or seam that
   existed to survive a race that a shared helper later made impossible.

### What to check in a file like this

- **Heartbeat timing.** `heartbeat_grace_sec` is gone, so the grace is a single
  constant. Confirm no caller needs per-call control (none did at the time).
- **Pre-start retry.** `_ExecRequest.request_id` is minted once so a retry
  writes the same id. Refactors near it must keep that.
- **Replay safety.** The comments about `exec_started` (user code running
  twice if a read timeout is retried) are why the `IpcPartialFrameTimeout`
  handling must stay. They are not excess.

## Worked example: `plugin/framework/tool.py`

The tool registry: `ToolBase`, `ToolRegistry.execute`, `get_schemas`, argument
preparation, the per-tool timeout. 149 commits; 1,124 lines before the s55
passes (`2fce84642^`), 1,060 after the first round. Eight s55 commits touched
it (`2fce84642`, `752aed78d`, `a31af6949`, `3da57fa9c`, `6ad4b310b`,
`b4c8487f7`, `e6d193ab9`, and the Nov 1 second pass `730054d1c`; the line
counts here and the "What to check" list were written before that last one).
Only this file is covered here; `tool_schema.py` and the other `tool*` modules
had their own passes. Where a change spans files, the
neighbor is named.

This file is the best specimen for the second half of the
[thesis](excess-complexity-archaeology.md#the-thesis). `venv_worker`
shows hardening and consolidation. `tool.py` shows how **hardening loops leave
the same fix in several places**, and how later passes find the copies.

### Hardening left several kinds of residue

Hardening commits added real fixes: reporting dropped arguments instead of
losing them (`a40e2c261`), real-disposal re-raise (`479f43bd3`), waiting on the
result queue instead of the worker thread (`5c63ed76e`), unknown-protocol check
before any document probe (`479f43bd3`). Each fix was right. Four things
accumulated around them.

1. **The same bugfix, applied wherever it was observed.** A schema whose
   `required` is a string (`"name"`) was iterated as characters. The fix existed
   at three sites: `ToolBase.validate`, `prepare_tool_call`, and the
   strict-provider schema pass in `tool_schema.py` (two of the three carried a
   `Bugfix:` comment).
   `e6d193ab9` replaced all three with one `required_keys(schema)` helper whose
   docstring carries the bugfix note once. This became a new kind in
   the taxonomy: **a fix duplicated per call site**
   ([kind 16](excess-complexity-archaeology.md#16-a-fix-duplicated-per-call-site)). Nothing
   was wrong with any copy, and a reader could not tell they were the same fix.
2. **Code shaped by a test's introspection.** `2693b7581` added
   `_unused_runner = runner` inside an inner `_invoke()` plus a six-line "What
   was wrong" comment: a test inspected `_invoke`'s closure free variables to
   prove execution targeted `execute_safe`. `479f43bd3` removed the line the
   next day. `752aed78d` removed `_invoke` itself, so the registry now calls
   `_execute_with_timeout(_run_tool, timeout, tool_name, run_threaded)` directly
   (kind 13). The seam existed to be inspected, and it outlived the test that
   needed it.
3. **A report that grew special cases.** `a40e2c261` added `ignored_parameters`
   (arguments the registry dropped) with a `had_ctx_arg` flag and a manual
   `ignored.append("ctx"); ignored.sort()`. `2fce84642` computed the list from
   the original `tool_kwargs` instead, so `ctx` falls out naturally. `e6d193ab9`
   then removed the `kwargs.pop("ctx", None)` that preceded the allow-list, since
   `without_unknown_kwargs` already drops it. Two passes, one concept: the
   report's special case disappeared once the report was computed from the
   right input (kind 3).
4. **Flattening done halfway.** `479f43bd3` hoisted the unknown-protocol check
   to the top of `get_schemas` and turned `if openai / elif mcp / else raise`
   into a straight line. That left two near-identical bodies: build schemas,
   narrow enums, filter peer messages. `2fce84642` unified them behind
   `convert = to_openai_schema | to_mcp_schema` and
   `peer_domain = active_domain | None`, selected once. The MCP-only
   difference is now two assignments instead of a copied tail.

### What the s55 passes removed

| Change | Kind |
|---|---|
| `get_tools(tier=, intent=)` filters, then (`6ad4b310b`) the `ToolBase.intent` field itself, then every `intent = "edit"` declaration on every tool: 37 files, 149 deletions. Nothing read it; its docstring was reduced to "Registry lookup does not filter on it" before it was deleted | 6, 7 |
| `ToolRegistry.batch_mode = False  # suppress per-tool cache invalidation`: declared and assigned, and nothing else in `plugin/` or `tests/` read or set it | 2 |
| `__len__` on the registry (`e6d193ab9`) | 5 |
| `_normalize_schema_for_strict_providers as _normalize_...` re-export from `tool.py` (contrary to the repo's no-re-export rule) | 5 |
| `_UNSET_EXCLUDE_TIERS = object()` sentinel; the real default (`_DEFAULT_EXCLUDE_TIERS`) is now the parameter default | 5, 6 |
| `_execute_with_timeout(..., **kwargs)` forwarded to `func(**kwargs)`; no caller passed any | 6, 8 |
| `kwargs = dict(tool_kwargs)` in `_execute_impl`: `prepare_tool_call` already copies at entry. `tools_kwargs = dict(kwargs)` in `get_schemas`: `**kwargs` is already a fresh dict | 2 (defensive copies) |
| "merge `common_details` into `result_details` without overwriting" loop → `{**common_details, **result_details}` | 4 |
| `_is_specialized_domain_tool`: `split(":")` called twice plus nested `if ":" in …` → `parts = split(":")`, `return len(parts) > 1 and tool_domain == parts[1]` | 3 |
| `supports_doc` and `_tier_excluded` local closures, each used once → a comprehension and an inline `getattr` | 5 |
| `filter_get_image_for_text_only_model(tools, has_native_vision(...))` (`a31af6949`) → `if has_native_vision(...) is False: tools = [t for t in tools if t.name != "image_get"]` with the comment "Unknown (None) keeps image_get". This followed `0d4a9f140` making the answer tri-state, which left the helper one line long | 5 |
| `run_threaded` on `_execute_with_timeout` and its inline-and-warn branch → a small `_run_sync` wrapper in the caller that warns once per tool. The caller knows whether the tool is sync. The callee shouldn't need a flag for it. **A later pass (`730054d1c`, Nov 1) deleted `_run_sync`, `_sync_timeout_warned`, and the "declares timeout= but is synchronous" warning with its test.** The first pass moved the flag; the second removed what it had been for | 8, then 17 |
| `ToolPermissionError` dropped from a comment in `b4c8487f7` because `03-errors` removed the class: a cross-file ripple, not a tool.py decision | 12 |

### What stayed

- `ToolBase.execute_safe` / `_execute_impl` / `prepare_tool_call` keep their
  structure: they are the boundary the guide relies on.
  The edits there were copies, sentinels and special cases, not the flow.
- Both `bypass_thread_guard` strippings (here and in `mcp_protocol.py`) remain.
- A test that reads `inspect.getsource(ToolRegistry._execute_with_timeout)` to
  assert a type annotation is still there
  (`test_execute_with_timeout_parameterizes_result_queue`). It is the same
  shape as the `_invoke` freevars check: a test pinned to source text. It does
  no harm today and would break on a harmless rewrite of that function.
- The timeout path (`5c63ed76e`) is untouched: it waits on the result queue and
  treats a queued result as winning over a live thread. The long comment there
  explains a real race and is not excess.
- The `ignored_parameters` report is still emitted. Only the way it is computed
  changed.

### What to check

- **`ctx` and the allow-list.** Dropping `kwargs.pop("ctx", None)` depends on
  `without_unknown_kwargs` discarding any key the schema does not declare.
  `prepare_tool_call` always passes a dict schema (`get_parameters(...) or {}`),
  and `call_properties` treats a dict without `properties` as closed, so `ctx`
  is dropped unless a tool declares a `ctx` property. A test pins it
  (`tests/framework/test_tool.py` asserts `ignored_parameters` contains `ctx`).
  Only a non-dict schema would let it through.
- **Dropped copies.** `_execute_impl` no longer copies `tool_kwargs` itself.
  That is safe only while `prepare_tool_call` is the first and only place that
  mutates them. A change that mutates the caller's dict before it reaches
  `prepare_tool_call` would now be visible to the caller (MCP arguments).
- **Sync-tool warning.** Gone as of `730054d1c`. A tool that declares
  `timeout=` but is synchronous is no longer reported. Nothing breaks, but the
  author gets no hint that the timeout is not enforced.
- **`intent` removal.** `rg "\.intent\b|intent="` should stay empty under
  `plugin/` and `tests/`. Anything that quietly relied on the attribute via
  `getattr(tool, "intent", None)` would now see `None` and no error.

### Why this file is useful as a model

Almost nothing here is dead code in the simple sense. Each removal was
something reasonable that earlier work added and later work made unnecessary:
a filter that nothing used, a flag that explained a special case that went
away, a closure shaped for a test that was since rewritten, a fix repeated at
three call sites. The passes read like a conversation between the hardening
loops and the cleanup loops, and the cleanup only works because the file had
a stable place to put the shared version (`tool_schema.required_keys`).
