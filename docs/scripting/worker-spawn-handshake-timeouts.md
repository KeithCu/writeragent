# Investigate: worker spawn handshake timeouts in full pytest

**Status:** Leftover-stdout cause fixed in #546 (`smolagents` `__init__` no longer imports `huggingface_hub` on worker spawn). Hunt-only IPC breadcrumbs stripped after that. Do not reopen Hub/smolagents.

**Also landed:** compute spawn requires a dict with `status == "ready"` (H6); `formula_worker` writes that frame before importing the sandbox (H3); `_idle` stores the spawn time after each handshake (H7); compute `Popen` passes `scrub_subprocess_env`; handshake timeout logs a stderr snippet; a non-ready frame is spawn failure. `worker_harness` also sends `ready` (`announce_ready` after `claim_ipc_channel`, before its first request read); it still imports the sandbox lazily, inside the execute handler.

The call-path section below used to describe the pre-fix child (Cython load before `ready`, no stderr on timeout, non-ready counted as success). That is historical. Do not re-implement it. Current compute child: `formula_worker.py` writes `{status: ready}` in `run_worker_stdio_loop` before the sandbox import.  
**Severity:** Unit-test flake that can fail ~30–40 tests at once; production spawn path is the same code  
**Do not:** raise `SPAWN_READY_TIMEOUT_SEC`, permanently cap `PYTEST_WORKERS`, or “fix” it by skipping tests

This note is a **starting brief for an agent**. Work **one hypothesis at a time**, keep a log of what you tried, and prefer git bisect / a minimal repro over a pile of speculative fallbacks.

Related: compute pool docs in [`compute_service/README.md`](../../compute_service/README.md); IPC in [`plugin/framework/ipc.py`](../../plugin/framework/ipc.py); threading in [../framework/threading.md](../framework/threading.md).

---

## Symptom

A full `make pytest` (xdist, `PYTEST_WORKERS=auto` or `6`) can fail with **dozens of tests** that all spawn a Python child over stdio pickle:

| Area | Typical tests | Log / assertion |
|------|----------------|-----------------|
| Compute formula pool | `tests/compute_service/test_formula_pool.py`, `test_compute_service.py` HTTP execute | `Formula worker #1 spawn handshake timed out` then execute status ≠ `ok` |
| Vision pool | `tests/compute_service/test_vision.py` | same handshake path (`plugin/framework/warm_child.py` via `BaseProcessWorker`) |
| Venv worker | `test_venv_worker.py::test_harness_main_loop_integration`, `test_warm_venv_worker_resolves_and_warms`, `test_serialization_ab.py::test_venv_transform_parity[…_subprocess]`, `test_writeragent_alias.py::test_venv_worker_bidirectional_tool_call` | first IPC read times out / `None` / error status |
| Compute HTTP bench | `tests/scripts/test_benchmark_compute_service.py` | `failed_requests != 0`; stderr shows handshake timeouts ~15s apart |

Example from a 2026-09-01 full run: **38 failed, 6392 passed** in ~320s. Captured HTTP log:

```text
POST /v1/execute  200   (then ~15s)
POST /v1/execute  200
ERROR compute_service.worker: Formula worker #1 spawn handshake timed out
```

The 15s gap is `SPAWN_READY_TIMEOUT_SEC` in [`plugin/framework/warm_child.py`](../../plugin/framework/warm_child.py), not CPU saturation.
`Popen`, the env scrub, and the stderr drain run in `ManagedSubprocess.start`. The handshake cap is `warm_child.SPAWN_READY_TIMEOUT_SEC` (15s).

UNO (`make test-uno`) is **out of scope** unless you prove the same spawn path runs there.

---

## What this is not (already checked)

| Hypothesis | Result (2026-09-01) |
|------------|---------------------|
| Machine has too few cores / `make test-run` at `-n 8` | **Rejected as root cause.** CPU had headroom. Capping `test-run` at `PYTEST_WORKERS=6` did **not** stop the flake. Isolated compute/venv tests with `-n 6` **passed**. |
| Handshake always broken | **Rejected.** Idle spawn of `formula_worker.py` is ~0.2s. 12 parallel handshakes outside pytest: 0.3–0.8s each, all `{status: ready}`. |
| Eval / OpenRouter / stream-normalizer | **Unrelated.** Different stack. |
| `PYTHON_COMPUTE_IDLE_WORKER_TTL_SEC` set tiny in the shell | **Not set** in the environment of the 2026-09-01 repro machine. Still worth checking on the next failure (`env \| grep PYTHON_COMPUTE`). |

So: **full-suite, intermittent, wait-not-compute.** Treat it as a pipe/import/env race, not a load-shed problem.

---

## How to work (agent protocol)

1. **Do not change production timeouts or xdist `-n` as the fix.** Those hide the hang.
2. **One hypothesis per experiment.** Record: command, pass/fail, duration, stderr snippet, git SHA.
3. **Prefer a small repro** that fails *reliably* over re-running all 6k tests after every tweak.
4. **If you cannot repro:** bisect or add diagnostics first (compute handshake timeouts log a stderr snippet via `_log_spawn_outcome`; venv handshake timeouts put the stderr tail in the returned error message).
5. After a real fix: tests for that failure mode, then `make pytest` on the files you touched plus `make typecheck`. Full `make test-run` only to confirm the flake is gone.
6. Update **this doc** (status, what you proved, what you ruled out). Do not grow `AGENTS.md`.

---

## How to reproduce

### A. Isolated (usually green — use as control)

```bash
.venv/bin/python -m pytest \
  tests/compute_service \
  tests/scripting/test_venv_worker.py::test_harness_main_loop_integration \
  tests/scripting/test_venv_worker.py::test_warm_venv_worker_resolves_and_warms \
  tests/scripting/test_writeragent_alias.py::test_venv_worker_bidirectional_tool_call \
  tests/scripting/test_serialization_ab.py::test_venv_transform_parity \
  tests/scripts/test_benchmark_compute_service.py \
  -n 6 --dist=loadgroup -q --tb=line
```

Expected: all pass (~30s). If **this** fails, the bug is local to these modules (easier). If it passes, you need the full suite or a contention harness.

### B. Full suite (how it actually failed)

```bash
make pytest
# or
make pytest PYTEST_WORKERS=6
```

Look for `spawn handshake timed out` on stderr, not only the pytest summary.

### C. Handshake microbench (no pytest)

```bash
.venv/bin/python -c "
import subprocess, sys, time
from plugin.framework.ipc import read_pickle_frame
p = subprocess.Popen([sys.executable, 'compute_service/formula_worker.py'],
                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)
t0 = time.monotonic()
try:
    d = read_pickle_frame(p.stdout, 15.0)
    print('ready', d, 'in', round(time.monotonic()-t0, 3))
except Exception as e:
    print(type(e), e, 'in', round(time.monotonic()-t0, 3))
    print('stderr', p.stderr.read(2000) if p.stderr else b'')
p.kill()
"
```

### D. Contention harness (write this if A is green and B is red)

Spawn N `formula_worker` children **while** the parent (or sibling processes) import `plugin.scripting.payload_codec` / `plugin.scripting.venv.venv_sandbox`, or while pytest-xdist workers run unrelated tests. Goal: a script that fails in <1 min without 6k tests.

---

## Call path

```text
FormulaProcessPool / get_formula_pool
  → BaseProcessWorker.__init__(start=True) or execute → _ensure_live_process
  → respawn → ChildSlot._spawn_child
      Supervisor.spawn: ManagedSubprocess.start on the spawner thread
        Popen(stdin/stdout/stderr=PIPE, bufsize=0); a thread drains stderr; optimize_popen_pipes
      _publish, then read_ready_frame_during_io
        read_pickle_frame(stdout, min(15s, spawn budget), is_alive=…, max_payload_bytes=…)
        POSIX: select() + stream.read(); TimeoutExpired on deadline

formula_worker.py and vision.py (child), current:
  sys.path insert repo root
  main() → run_compute_worker
      sets WRITERAGENT_IS_WORKER and WRITERAGENT_COMPUTE_WORKER
      run_worker_stdio_loop(max_payload_bytes=33 MiB)
      write_pickle_frame({status: ready, pid})   # before the sandbox import
      loop: read request, handler, write response
```

Venv path is different: [`plugin/scripting/venv/worker_harness.py`](../../plugin/scripting/venv/worker_harness.py) also sends `{status: ready}` (`announce_ready`) before its first stdin read, and imports `venv_sandbox` lazily in the execute handler (asserted by `test_harness_library_import_does_not_claim_or_load_sandbox`). The venv spawn handshake gets `SPAWN_READY_TIMEOUT_SEC` (15s) from when the lease holds the pipe lock, independent of the request timeout and per attempt; the auto-import prime then runs under `WARM_WORKER_TIMEOUT_SEC` (30s) plus grace and honours Stop — still fails in a full run when the child is stuck or stdout is not pickle. The child's execution timeout frame carries `code: "EXECUTION_TIMEOUT"`; the host read timeout, which kills the child, is `VENV_TIMEOUT`.

Handshake read passes `max_payload_bytes`. On `TimeoutExpired`, `IpcPartialFrameTimeout`, or a frame whose `status` is not `"ready"`, the spawn logs a stderr snippet and `kill()`s. That path is fail-closed.

---

## When it likely landed (bisect hints)

Historical. Several rows describe code that has since changed (`_worker_last_active` is stamped after spawn; handshake passes `max_payload_bytes`; `formula_worker` does not load Cython before `ready`). Do not re-apply those fixes. Confirm with `git bisect` + a failing command (B or D), not guesswork.

| Commit | Why it is a suspect |
|--------|---------------------|
| `76a4077b` | Introduced spawn ready timeout, `read_pickle_frame_with_timeout`, stderr drain, `optimize_popen_pipes` on compute workers (today: `warm_child.SPAWN_READY_TIMEOUT_SEC`). Before this, handshake was a **blocking** `read_pickle_frame` (hang until pytest `--timeout=300` instead of a clean 15s fail). |
| `89fae560` | Host `_SafeUnpickler`. Ready dict is builtins-only (should decode). Still verify nothing in the ready frame uses a forbidden global. |
| `e21097a4` / `822a1462` / `6dc44cfe` | Session/idle TTL reapers. `_worker_last_active` is stamped with `now` **captured before** the spawn loop. Harmless at 3600s; bad if TTL is small. |
| `c8014402` | `max_payload_bytes` on many reads — **not** on compute handshake. |
| Payload_codec `load_cython_accelerator()` at **module import** (and again in `formula_worker`) | Child does Cython/sys.path/config work before ready. `user_config_dir()` → `init_config()` → `get_ctx()` is try/except, but a **hang** inside `get_ctx()` would not raise. |

Bisect recipe: `git bisect start HEAD <known-good>`; at each step run **the same** command (full pytest is slow; prefer a contention harness once you have one). Known-good is likely **before `76a4077b`** only in the sense that failures looked like 300s hangs instead of 15s timeouts — confirm.

---

## Why it only happens sometimes

Work these as **separate** experiments. Intermittency is the point.

1. **Full xdist vs subset.** Other tests spawn Harper, embeddings, MCP, extra venv workers. FD count, import of the same `.pyc`/`.so`, and inherited env only collide in the full graph.
2. **Stdout is not pickle.** Any `print`, warning, or logging to stdout before the ready frame desyncs the length prefix. Default logging is stderr; inherited env vars or pytest hooks could still affect stdout if not scrubbed (both compute `Popen` and venv host use `scrub_subprocess_env`).
3. **Import-before-ready.** `formula_worker` does a large import graph first; for `worker_harness` the initial import graph is small and `venv_sandbox` loads on the first execute. Usually <1s; under lock/contention it can exceed 15s with little CPU.
4. **`read_frame_payload` in `plugin/framework/ipc.py`.** `b''` on a partial header is `IpcFrameReadError`. `None` is only zero bytes at a frame boundary. A deadline mid-frame is `IpcPartialFrameTimeout`.
5. **Idle reaper + stale `last_active`.** Only if TTL is short or tests mutate it. Check settings JSON / env on the failing machine.
6. **xdist worker reuse / leaked pools.** `test_formula_pool.py` autouse-calls `shutdown_formula_pool`; `test_compute_service.py` HTTP tests may leave a global pool. Cross-module order on one gw can matter (`--dist=loadgroup` keeps a module on one worker, not the whole suite).

---

## Hypotheses to try **one at a time**

Order is cheapest / highest signal first. After each: revert unrelated edits; keep the diagnostic if it is still useful.

### H1 — Child writes non-pickle bytes on stdout before ready

**Probe:** In `_spawn`, dump `repr(first 16 bytes)` on timeout / bad ready (temporary). Or wrap `formula_worker` so the first action is `os.write(1, b'HELLO')` in a unit test and assert spawn fails fast with a clear error (today it may wait 15s).

**Fix if true:** never print to stdout in workers; handshake read uses `max_payload_bytes`; spawn fails closed.

### H2 — Handshake timeout drops the only evidence (stderr)

**Probe:** On `TimeoutExpired` in `_spawn`, log `_stderr_snippet()` and `proc.returncode`. Re-run full pytest **once**. If stderr shows ImportError, deal, UNO, or coverage — chase that. If stderr is empty, child is alive and not writing (H3/H4).

**Fix if true:** keep the log line in production (small, required for the next hang).

### H3 — Ready is sent too late (import graph)

**Probe:** Move `{status: ready}` to the first lines of `formula_worker` (before `load_cython_accelerator` / `execute_code` import), then import the handler lazily. Microbench + full pytest. Same idea for `worker_harness`: ready frame or import after first stdin read.

**Fix if true:** that *is* the production fix. Do not leave a 60s timeout as the solution.

### H4 — Inherited pytest/coverage env

**Probe:** Pass `env=scrub_subprocess_env({...})` (or a compute-specific scrub) into compute `Popen`. Compare with/without `PYTEST_*`, `COV_*`, `WRITERAGENT_PYTEST_PROGRESS`, `WRITERAGENT_DEBUG_LOG_PATH`.

**Fix if true:** scrub in production compute workers too (LibreOffice host should not leak pytest env; still good hygiene).

### H5 — `load_cython_accelerator` / `user_config_dir` hang in the child

**Probe:** Time each import in `formula_worker` with `print(..., file=sys.stderr, flush=True)` (stderr only). Watch `init_config` / `get_ctx` / Cython canary.

**Fix if true:** do not call host config/UNO from the compute child at import; load Cython on first execute.

### H6 — Fail-open `_spawn`

**Probe:** Unit test: child exits before ready; child sleeps 20s; child writes `not-a-frame`. Today timeout vs `None` vs “looks spawned” differ.

**Fix if true:** require `status == ready`; otherwise kill and return `WORKER_SPAWN_FAILED` on execute.

### H7 — Idle TTL / `last_active` stamped too early

**Probe:** Log `now - last_active` at reaper start. Set `idle_worker_ttl_sec` very small in a dedicated test (already have reaper tests). Confirm HTTP/default settings are still 3600.

**Fix if true:** stamp `last_active` after each successful spawn; do not reuse a pre-loop `now`.

### H8 — FD leak / pipe buffer in the full suite

**Probe:** `ls /proc/self/fd | wc -l` from a failing xdist worker (or `resource.getrlimit(RLIMIT_NOFILE)`). Count live `formula_worker` / `worker_harness` PIDs during the suite.

**Fix if true:** shutdown leaks, not a longer handshake.

### H9 — Safe unpickler / framing regression

**Probe:** Decode a captured ready payload with `_SafeUnpickler`. Should be a dict. If not, that commit is the bisect hit.

---

## Suggested production shape (only after a hypothesis wins)

Keep this small. Do not implement the whole list “just in case.”

- Ready frame **before** heavy imports (formula, vision, optionally venv harness).
- Handshake read: `max_payload_bytes=DEFAULT_MAX_PAYLOAD_BYTES`; require dict `status=ready`.
- Timeout/EOF: stderr snippet + kill; execute surfaces `WORKER_SPAWN_FAILED`.
- Tests for: stdout garbage, late import with early ready, timeout includes stderr.
- Optional: scrub child env on compute Popen.

Revert the `Makefile` `test-run` `PYTEST_WORKERS=6` cap if it was only a workaround (`test-run` currently passes `PYTEST_WORKERS=6` into pytest).

---

## Files to read first

| File | Why |
|------|-----|
| [`compute_service/worker_base.py`](../../compute_service/worker_base.py) | Pool, lease, singleton; spawn/handshake via ``warm_child.ChildSlot._spawn_child`` and ``child_runtime.announce_ready`` from ``process_worker.BaseProcessWorker.respawn`` |
| [`compute_service/formula_worker.py`](../../compute_service/formula_worker.py) | Writes ready in `run_worker_stdio_loop` before the sandbox import (no Cython load in the child) |
| [`compute_service/vision.py`](../../compute_service/vision.py) | Same loop, lighter imports |
| [`plugin/framework/ipc.py`](../../plugin/framework/ipc.py) | `read_pickle_frame`, empty-read → EOF, `max_payload_bytes` |
| [`plugin/scripting/venv/worker_harness.py`](../../plugin/scripting/venv/worker_harness.py) | Sends ready (`announce_ready`) before the first read; sandbox imported lazily |
| [`plugin/scripting/venv_worker.py`](../../plugin/scripting/venv_worker.py) | Host spawn, `scrub_subprocess_env`, warm timeout |
| [`plugin/framework/managed_subprocess.py`](../../plugin/framework/managed_subprocess.py) | `optimize_popen_pipes` |
| [`plugin/framework/worker_pool.py`](../../plugin/framework/worker_pool.py) | `start_stderr_drain` |
| [`tests/compute_service/test_formula_pool.py`](../../tests/compute_service/test_formula_pool.py) | Autouse `shutdown_formula_pool` |

---

## Experiment log

Fill this in as you go. Do not delete failed experiments.

| Date | SHA | Hypothesis | Command | Result |
|------|-----|------------|---------|--------|
| 2026-09-01 | tree at investigation | CPU / `-n 8` | `make pytest`; then isolated `-n 6` on compute/venv | Full suite 38 fail (handshake 15s). Isolated 138 pass. 12-way idle handshake OK. CPU headroom. |
| 2026-09-01 | `2f96c06a` | Control A / C / D | isolated compute/venv `-n 6`; idle `formula_worker` ×3; 12-child contention + parent `load_cython_accelerator` | A: 138 passed in 22s, no handshake timeouts. C: ready in 0.25–0.30s. D: 12/12 ready, max 0.45s. Env had no `PYTHON_COMPUTE`/`PYTEST`/`COV_`/`WRITERAGENT_*` leak. Flake not reproduced outside full suite. |
| 2026-09-01 | `2f96c06a` + local | H2 | log `_stderr_snippet()` + `returncode` on spawn `TimeoutExpired`; test `test_spawn_timeout_logs_stderr_snippet` | Diagnostic only (no root-cause fix). Did not raise 15s timeout or cap workers. |
| 2026-09-02 | Keith laptop full `make test` | H1 / H2 | PR 538 logging on full xdist | 38 failed, 6407 passed in 385s. Every compute timeout: `returncode=None stderr=<empty>`. Venv: size `1165128303` (= `b'Erro'`). Flood worker too (not Cython). |
| 2026-09-02 | after #543 | H1 | full `make test` with handshake cap | 37 failed, 6412 passed in **28s**. No 15s timeouts. Every spawn: `Invalid IPC frame size: 1165128303 (header=b'Erro') stderr=<empty>`. Still missing the rest of the stdout line. |
| 2026-09-02 | after #545 | Windows ty | `ty check --python-platform win32 plugin/scripting/ipc.py` | `#545` leftover peek (`stdout_rest`) is useful on Linux, but `os.set_blocking` is POSIX-only. Guard the call; keep the BytesIO/mock fallback. Do not drop `stdout_rest`. |
| 2026-09-03 | after #548 | Windows pytest | CI 33697174793 `test_spawn_stdout_garbage_fails_fast` | `#548` skip returns `b""` on win32 pipes, so `if rest:` omitted `stdout_rest=` from `IpcFrameError`. Fail-fast still worked (`header=b'Erro'`, no 15s timeout). Always attach `stdout_rest=` (empty when peek skipped). Do not re-enable `set_blocking` on Windows. |
| 2026-09-02 | after #545 | H1 | leftover stdout on full `make test` | Same 37 fails. `stdout_rest` reconstructs: `Error importing huggingface_hub.hf_api: No module named 'envwrap' (or 'envwrap.envwrap' is unknown)`. Cause: `smolagents/__init__.py` star-imported `tools` → `huggingface_hub` on every `plugin.contrib.smolagents.*` import, including compute-worker `sandbox.py`. |
| 2026-09-03 | after #546 | hunt-log strip | leftover peek / `stdout_rest` stay; drop Windows `log.info` peek-skip and stderr hang breadcrumbs | Invalid frames keep `stdout_rest=` on `IpcFrameError` (empty when POSIX peek is skipped) and log at error. No `print(..., file=sys.stderr)` hunt line. Do not reopen Hub/smolagents. |
| 2026-10-10 | CI 38068964656 | Windows ty | `ty check --python-platform win32 plugin/scripting/ipc.py` | `_nonblocking(fd)` helper lacked win32 guard; `os.get_blocking` and `os.set_blocking` are POSIX-only. Guarded `_nonblocking` with `sys.platform == "win32" or not hasattr(os, "set_blocking")`. |
| 2026-10-11 | CI 38155455781 | Windows pytest | `make test` | `write_packed_frame_with_timeout` fileno check before win32 branch (BytesIO/mocks logging without deadline); in-process pipe write timeout skipped on win32 (unclosed blocked CRT write); allow `EACCES` on Windows socket bind conflict. |

Invalid length prefix still raises `IpcFrameError` with `stdout_rest=` (empty `b''` when the POSIX leftover peek is skipped on win32). POSIX peek uses `os.set_blocking`; skip on win32. That is the error contract, not debug.

## Open

- `[eng S few]` Revert the `PYTEST_WORKERS=6` cap on `test-run` and related Makefile targets now that the leftover-stdout cause is fixed, if it was only a workaround. (§ Suggested production shape (only after a hypothesis wins))
- `[eng S few]` Note that after an abandoned thread-pool timeout the executor thread can still read stdin (covered by the `os._exit(1)` backstop, `[4534]`).
- `[eng S few]` Clean up `_spawn_child`'s `deadline is None` branch (exists only for `respawn(deadline=None)`, `[4637]`), and avoid `_install_mock_proc` replacing private `WarmChild._ensure_live` (`[4600]`).
