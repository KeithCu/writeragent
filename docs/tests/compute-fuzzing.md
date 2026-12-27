# Compute Service Concurrency Fuzzing

## Deterministic Thread Scheduler

[`tests/harness/thread_scheduler.py`](../../tests/harness/thread_scheduler.py) drives concurrent Python code one thread at a time on a virtual clock so interleaving bugs in the compute service (request handlers, per-workbook recalculation runners, idle reapers) reproduce deterministically.

Each spawned worker is a real OS thread parked on its own semaphore while the test thread acts as the controller. `patched(scheduler, modules)` swaps `threading`, `time`, and `run_in_background` on the target modules with scheduler-backed facades. Every lock acquire, condition wait, event wait, semaphore acquire, join, and sleep yields to the controller, which uses a caller-supplied `choose(n, kind)` callback—either `random_chooser(seed)` or Hypothesis `data.draw(st.integers(0, n - 1))`—to decide which ready thread runs next. When no thread is ready, the virtual clock jumps directly to the earliest deadline (or raises `Deadlock` if none exists).

### Example

```python
from tests.harness.thread_scheduler import Scheduler, patched, random_chooser

with Scheduler(random_chooser(42), max_steps=500, max_virtual_sec=60.0) as sched:
    with patched(sched, [target_module]):
        svc = target_module.Service()
        sched.spawn(lambda: svc.update("A1", 1), "req-1")
        sched.spawn(lambda: svc.update("A1", 2), "req-2")
        sched.run()
        # sched.trace holds every (virtual_time, thread_name, where) step.
```

Use `line_files=(target_module.__file__,), line_share=0.5, line_seed=42` to also yield between ordinary Python lines inside specific files without locks, and `early_jump=0.1` to occasionally advance the clock to deadlines less than one second away while another thread is ready.

### Replaying a Failing Seed

Pass the failing integer seed back to `random_chooser(seed)` (and the same `line_seed` if `line_files` was enabled) in a targeted test or one-liner:

```python
with Scheduler(random_chooser(FAILING_SEED), max_steps=500, max_virtual_sec=60.0) as sched:
    ...
    sched.run()  # Reproduces the exact sched.trace order every time.
```

When a run fails with `Deadlock`, `StepLimitError`, or `VirtualTimeLimitError`, the exception message lists every live thread and where it is parked (for example, `runner@Condition.wait`), and `sched.trace` records the full sequence of `(time, thread, where)` turns leading up to it. Always close the scheduler (or use `with Scheduler(...) as sched:`) so parked threads unwind and join cleanly.

See [`tests/harness/test_thread_scheduler.py`](../../tests/harness/test_thread_scheduler.py) for unit tests covering determinism, deadlocks, virtual time, `RLock` conditions, `line_files`, `early_jump`, and Hypothesis integration.

### Limits

- `patched` swaps only `threading`, `time`, and `run_in_background` on the modules you pass. Include every module whose clock the code under test reads—for example, `plugin.framework.child_runtime` alongside `compute_service.formula_mirror` so `Deadline` reads the same virtual clock as the mirror.
- Locks and other primitives constructed before entering `patched` keep real OS primitives; a controlled thread blocked on one never hands its turn back, so `run()` does not return by itself. Under pytest the 60 s timeout interrupts it (Ctrl-C in a one-liner), and `close()` then raises `SchedulerError` naming each thread still alive after `close_join_sec` (per thread).
- The facades expose only the documented names (`Lock`, `RLock`, `Condition`, `Event`, `Semaphore`, `get_ident`; `monotonic`, `perf_counter`, `time`, `sleep`). Code calling unlisted attributes such as `threading.Thread`, `threading.current_thread`, `threading.local`, `Condition.wait_for`, or `time.time_ns` raises `AttributeError` under `patched`.
- `run()` returns only after every controlled thread exits, so a service with an endless background reaper needs a spawned driver thread that shuts it down. Blocking calls belong in spawned threads; from the controller thread, an already-ready call returns `True`, a timed call advances the virtual clock and returns `False`, and an untimed wait raises `Deadlock`.
- A failure in a `run_in_background` job with no `error_callback` (or raised by `error_callback`) propagates out of `run()` rather than only being logged, so fuzz tests fail fast on unexpected crashes.

## Compute Service Simulation & Pass-Order Fuzzing

[`tests/harness/compute_sim.py`](../../tests/harness/compute_sim.py) layers a simulated compute service on top of `Scheduler`:

- `simulated_service(scheduler, worker_factory)` wraps `patched(...)` over `compute_service.formula_mirror`, `compute_service.formula_pool`, `compute_service.worker_base`, and `plugin.framework.child_runtime` (virtualizing `Deadline`'s clock) and swaps `worker_base.BaseProcessWorker` for `FakeWorker`.
- `FakeWorker` implements the pool-facing worker contract in memory: per-child session tables, `reset_session`, `reset_to_init`, `init_script` changes, scheduler-driven 10–60 ms execution latency, optional `spawn_delay_sec` when respawning a dead child, optional `kill_delay_sec` when killing a live child, optional `history` recording (`FakeCallRecord` entries in execution order, including `died=True` records for `WORKER_CRASHED` and `EXECUTION_TIMEOUT` calls that may have run), fault injection (`WORKER_CRASHED`, `EXECUTION_TIMEOUT`, `WORKER_SPAWN_FAILED`, `WORKER_PIPE_BROKEN` with no `result_json`, `SOFT_EXECUTION_TIMEOUT` with `result_json` and a live child, and `RETIRE_AFTER_RUN` setting `pending_exit`), and single-thread / kill-safety assertions.
- `SheetClient` models a Calc workbook client enforcing the sync lock, `poll_epoch` invalidation on `move`/full-resend, value/cursor reset on refill, and plain-run / quiet / clean-shutdown checks.
- `run_orders(scenario, seeds)` drives a scenario across many seeds and stops at the first failure with the seed, failed check, request/reply log, last 40 trace steps, and a copy-pasteable replay command.
- [`tests/compute_service/test_pass_orders.py`](../../tests/compute_service/test_pass_orders.py) exercises `GeometricSessionManager` on `FormulaProcessPool` across random edit, move, delete, poll, lost-reply, multi-workbook, external-reset, own-fault, and idle-eviction interleavings, plus a shrinking Hypothesis test (`test_pass_orders_hypothesis`).
- [`tests/compute_service/test_pool_orders.py`](../../tests/compute_service/test_pool_orders.py) drives `FormulaProcessPool` directly from 3–4 concurrent client threads (with `spawn_delay_sec=0.020` and `kill_delay_sec=0.005`) across 200 orders each of `healthy`, `recycling` (`worker_max_tasks=1`), `faults` (5–10% across all four fault codes), `idle` (`idle_worker_ttl_sec=0.3` with 5% faults), mid-run `shutdown`, and `line_trace` (`line_files` on `formula_pool`, `worker_base`, and `formula_mirror`), verifying duplicate execution including `died` records, an `ok` reply to every 30 s `execute` and `reset_session` call without faults, empty namespace after an `ok` `reset_session` strictly between calls, and no false `session_reset: true` without faults or idle cleanup, plus eight planted-fault regression tests.
- [`tests/harness/compute_events.py`](../../tests/harness/compute_events.py) and [`tests/compute_service/test_event_pairs.py`](../../tests/compute_service/test_event_pairs.py) run every compute-service event against every other event at deterministic landing steps `k` (with B placed first in the scheduler list and `choose` returning `0`), plus weighted random chains of 10, 20, and 50 events (9/10 common cell/poll events, going quiet before an event that is excluded with an earlier one or that empties the session a second time).

### Replaying a Failing Seed

When `run_orders` fails, it prints the exact replay command. You can also set `WRITERAGENT_COMPUTE_SEED` directly to run only one seed:

```bash
WRITERAGENT_COMPUTE_SEED=17 .venv/bin/python -m pytest tests/compute_service/test_pass_orders.py::test_pass_orders_healthy
```

Planted-fault tests pass `respect_env=False` to `run_orders`, so setting `WRITERAGENT_COMPUTE_SEED` while running the whole file does not cause planted-fault assertions to fail on a seed that does not trigger the fault.

### Running More Orders

By default each scenario test runs 200 seeds (30 for `test_pass_orders_idle_eviction`). Set `WRITERAGENT_COMPUTE_ORDERS` to sweep more interleavings, and pass `--timeout=0` so pytest's default 60 s per-test timeout (`pyproject.toml`) does not abort a long sweep mid-run:

```bash
WRITERAGENT_COMPUTE_ORDERS=5000 .venv/bin/python -m pytest --timeout=0 tests/compute_service/test_pass_orders.py
```

For the Hypothesis chooser test (`test_pass_orders_hypothesis`), `WRITERAGENT_VHS_EXTENSIVE=1` raises the example budget from 30 to 2000 via `vhs_max_examples(30, 2000)`; the test carries its own longer timeout (`@pytest.mark.timeout(600)`).

### Adding a Planted Fault

Use `planted(owner, method, old, new)` from `tests/harness/compute_sim.py` to prove the fuzz suite catches a specific concurrency regression. `planted` fetches the method source with `inspect.getsource`, verifies `old` occurs **exactly once** (raising an error naming the fault if refactoring drifted the method), compiles the patched source in the target module's own namespace with `from __future__ import annotations`, and restores the original method on exit:

```python
import pytest
from compute_service.formula_mirror import GeometricSessionManager
from tests.harness.compute_sim import OrderFailure, planted, run_orders

def test_planted_my_bug() -> None:
    with planted(GeometricSessionManager, "sync", "old_line", "broken_line"):
        with pytest.raises(OrderFailure, match="value mismatch"):
            run_orders(scenario, 200, respect_env=False)
```

`match` names the check the fault must fail, because `run_orders` reports any exception as an `OrderFailure`. Keep the order budget large enough that several seeds catch the fault and small enough to stay fast.

## Event-Pair Sweeps & Chains

[`tests/compute_service/test_event_pairs.py`](../../tests/compute_service/test_event_pairs.py) starts from a quiet 3-cell dependency chain on one worker (`worker_max_tasks=4`, `idle_worker_ttl_sec=6.0`, `mirror_idle_sec=0.5`, `results_poll_sec=0.05`), runs event A on the client thread, and lands event B on its own thread after `k` scheduler steps. In CI it runs every non-excluded pair once at a step hashed from the pair's name, plus full step sweeps of `(run, reset_session)` and `(run, other_crash)`, and 60/10/20 chains of lengths 10/20/50.

### Replaying One Pair or Running the Full Sweep

Replay a single `(A, B, k)` run (or add `,seed` for `random_chooser(seed)`):

```bash
WRITERAGENT_COMPUTE_PAIR=run,reset_session,17 .venv/bin/python -m pytest tests/compute_service/test_event_pairs.py::test_event_pairs
```

Run every non-excluded pair across all steps of A and print the full pair table (about 4 minutes on one core; pass `--timeout=0` and `-s` to see the table). `make compute-fuzz` runs the same sweep across multiple processes before starting its random rounds:

```bash
WRITERAGENT_COMPUTE_PAIRS=all .venv/bin/python -m pytest --timeout=0 -s tests/compute_service/test_event_pairs.py::test_event_pairs
```

### Adding an Event

`test_event_table_covers_service_surface` fails whenever a new field on `CellsSyncRequest`, a new `CellOp` dataclass in `compute_service/json_forward.py`, or a new public method on `FormulaProcessPool` or `GeometricSessionManager` has no row in [`tests/harness/compute_events.py`](../../tests/harness/compute_events.py) (and is not in the explicit `NON_EVENT_*` sets). To add a new event:

1. Write an `_ev_<name>(env: EventEnv) -> None` helper in [`tests/harness/compute_events.py`](../../tests/harness/compute_events.py) using `env.client` (`SheetClient` from [`tests/harness/compute_sim.py`](../../tests/harness/compute_sim.py)), `env.pool`, or `env.manager`. Hold `env.client.lock` around any client-side sync or sleep that pauses the client, and respect `env.client.shutdown_started` on `MirrorShutdownError`.
2. Add an `EventSpec` row to `EVENTS` with its `name`, `action`, chain `weight`, and `covers_sync_fields` / `covers_cell_ops` / `covers_pool_methods` / `covers_manager_methods` metadata.
3. Set `empties_session=True` if the event drops the main workbook's worker namespace (for example, killing the worker or resetting the session); `_build_excluded()` automatically excludes it with `pool_execute` and with other session-emptying events in `EXCLUDED`. If another pair hits a suspected service bug, add it to `EXCLUDED` with `"possible bug"` as the reason instead of loosening checks.
4. Keep the chain weights of `COMMON_EVENT_NAMES` at 9/10 of the total weight (if you add a rare event with `weight=1`, adjust the common weights by `+9` so `common_weight * 10 == total_weight * 9` still holds).
5. Run `.venv/bin/python -m pytest tests/compute_service/test_event_pairs.py` to verify surface coverage, the pair report, CI pairs, and chains.

## Real-Service Mixed Workload & Record Replay

[`tests/harness/compute_mix.py`](../../tests/harness/compute_mix.py) runs a random mixed workload against the real `compute_service/server.py` (3 worker processes so one stays free of sticky sessions and recycles at `--worker-max-tasks 50` per `compute_service/formula_pool.py:should_recycle_worker`, real sockets, and real kills) and writes every request, reply, trouble event, quiet point, health summary, and `/proc/<pid>` snapshot to a JSONL record that is checked offline:

```bash
.venv/bin/python -m tests.harness.compute_mix --seconds 30 --workbooks 4 --seed 7 --out /tmp/compute-mix-out
```

The mix runs one thread per workbook (sharing `SheetClient` from [`tests/harness/compute_sim.py`](../../tests/harness/compute_sim.py) over HTTP), two one-shot `/v1/execute` threads, two threads sharing one `/v1/execute` session, a troublemaker thread (worker SIGKILLs via `_kill_formula_workers`, 1–2 s timeout cells, self-killing cells, `/v1/session/reset`, and client pauses every 1–5 s), and `HealthMonitor` from [`scripts/benchmark_compute_service.py`](../../scripts/benchmark_compute_service.py).

### Record Format & Offline Checks

`record.jsonl` starts with a `header` line holding the seed and settings, followed by counter-ordered `req`, `reply`, `trouble`, `client_error`, `quiet_start`, `quiet_end`, `rough`, `rough_probe`, `health`, and `proc` lines. `check_record(path)` reads only the file and checks six invariants (plus any `client_error`):

1. **Plain-run match:** at every 10 s quiet point and at the end (troublemaker stopped, each workbook sends `run: true` and drains), every cell matches a sequential top-to-bottom run computed in the test process with the same blake2b checksum (`eval_real_cell`).
2. **Completeness, `seq`, and quiet time:** every cell has an answer at each quiet point, quiet arrives within 20 s, and `seq` strictly increases within a session (allowing lost-reply re-polls and resetting after `unknown_session`).
3. **Shared-session names:** a shared-session call sees every earlier finished call's defined name unless `session_reset` or a kill occurred in between.
4. **HTTP 503 never ran:** a name defined by a call that returned HTTP 503 never appears in any later call in that session.
5. **Timely replies and `/health`:** every request gets a reply within `timeout_sec + 10 s`, and `/health` stays 200 within 2 s.
6. **Nothing left over:** 10 s after the last request, worker count is at or below baseline, open fds and threads from `/proc/<pid>` are within baseline + 5 (after steady-state warmup of the lazy listener pool and mirror runners), and zero worker processes remain after stop.

### Replaying a Record on the Deterministic Scheduler

When a live run fails on a workbook, replay that workbook's recorded syncs, resets, and worker kills (with their inter-event timing) up to the failure across up to 500 random scheduler orders:

```bash
.venv/bin/python -m tests.harness.compute_mix --replay /tmp/compute-mix-out/record.jsonl --workbook 2
```

Replay prints the first failing seed (or reports that none failed in 500 orders). Unit tests for `check_record` (including the rough checker tests), the planted-fault replay check, and the 10 s `@pytest.mark.slow` / `@pytest.mark.integration` normal and `--rough` runs live in [`tests/compute_service/test_compute_mix.py`](../../tests/compute_service/test_compute_mix.py).

### Slow and Broken Connections (`--rough`)

Pass `--rough` to add two plain-socket client threads built on [`tests/harness/compute_raw_client.py`](../../tests/harness/compute_raw_client.py) (which also owns `ConnectionReader`, imported back by `tests/compute_service/test_keepalive.py`):

```bash
.venv/bin/python -m tests.harness.compute_mix --seconds 30 --workbooks 4 --seed 7 --rough --out /tmp/compute-mix-rough
make compute-mix SECONDS=180 SEED=<run number>
```

Each thread cycles through a shuffled deck of ten connection behaviors hitting all six HTTP routes (`/v1/execute`, `/v1/session/sync`, `/v1/session/results`, `/v1/session/reset`, `/v1/vision`, `/health`). Rough `/v1/execute` calls are one-shot (no `session_id`) so they do not pin all three workers away from recycling; session routes use isolated `rough-<idx>-*` sessions:

1. `fragmented`: sends a request (with multibyte UTF-8 text) in 2–20 random byte pieces with 0–200 ms pauses.
2. `truncated`: sends half of the headers or half of the body and closes.
3. `fire_and_close`: sends a complete request and closes without reading the reply.
4. `rst_mid_run`: sends a one-shot `/v1/execute` cell and resets the socket (`SO_LINGER` timeout 0) while it runs.
5. `pipelined`: sends two complete requests at once on one connection and reads both replies.
6. `idle_reuse`: sends one request, waits 0–3 s, and reuses the same connection.
7. `slow_large_read`: reads a ~5 MB `/v1/execute` reply in 4096- or 8192-byte bites with a 1 ms pause between reads in the mix (0 ms in fast unit tests).
8. `bad_content_length`: declares a `Content-Length` larger (with `SHUT_WR`) or smaller (with `Connection: keep-alive` and a 0.5 s follow-up read for stray replies) than the body sent.
9. `silent_burst`: opens 50 idle connections, sends nothing, holds them for 1 s, and closes them.
10. `poll_hangup`: creates an empty rough session, starts a `/v1/session/results` long-poll, and closes while waiting.

With `--rough`, `run_mix` warms the lazy `_RequestThreads` pool up to `listener_thread_count(workers) + results_poll_permits(workers)` (56 for 3 workers; abandoned `poll_hangup` long-polls stay in `cond.wait()` until `results_poll_sec` expires and `_RequestThreads` retains idle daemon threads until shutdown), waits 35 s after the rough threads exit (past the 10 s header and 30 s body limits) before taking the idle `/proc/<pid>` snapshot, then fires 8 concurrent `/v1/execute` probes via `http.post_json` and asserts all 8 return HTTP 200 with matching `id` within 10 s. Uncaught rough-client exceptions are recorded as `client_error` (`workbook=None`) instead of silently stopping the thread. `check_record` adds `check_rough_complete` (well-formed replies, no 4xx, matching `id` in order, ~5 MB body on `ok` `slow_large_read` replies, 501 allowed without `id` for disabled `/v1/vision`), `check_rough_incomplete` (closed or well-formed error reply—a read timeout is a failure, not a closed connection—never a wrong `id`, zero connect errors on `silent_burst`, HTTP 200 setup sync on `poll_hangup`), and `check_rough_probe`. In-process tests for all ten actions (with short timeouts via `monkeypatch`, a follow-up `/v1/execute`, and a `server._conns` drain check) and the `bad_content_length` timeout tests live in [`tests/compute_service/test_compute_raw_client.py`](../../tests/compute_service/test_compute_raw_client.py); the offline checker tests and the 10 s `@pytest.mark.slow` / `@pytest.mark.integration` rough mix live in [`tests/compute_service/test_compute_mix.py`](../../tests/compute_service/test_compute_mix.py).

## Overnight Multi-Process Fuzzing

`make compute-fuzz` runs [`scripts/fuzz_compute_service.py`](../../scripts/fuzz_compute_service.py) across `spawn` worker processes (`MINUTES=480` by default, `JOBS` defaulting to cores minus one). It reuses the scenarios from `test_event_pairs.py`, `test_pass_orders.py`, and `test_pool_orders.py` through `run_orders`:

1. Sweeps every non-excluded event pair at every landing step `k` (about 8 core-minutes, so short runs such as `MINUTES=2 JOBS=2` never reach the random rounds and print `0` for the other five scenarios).
2. Repeats rounds of `pass orders`, `pool orders`, and chains of 10, 20, and 50 events with fresh seeds until time runs out or you press Ctrl+C. One in ten runs enables `Scheduler` `line_files`.

```bash
make compute-fuzz                # 8 hours, cores - 1 processes
make compute-fuzz MINUTES=15     # shorter run (same as nightly CI)
make compute-fuzz MINUTES=2 JOBS=2
```

When a run finds a failure, it keeps going and exits `1` at the end. A worker that dies or gets stuck also makes the run exit `1`, and is listed under `worker errors` (with what it was running when available). Failures are grouped by scenario, exception class, and message with hex digests, numbers, and repeated list items or bracketed lists stripped. Each distinct failure is written once, as soon as it is found, to `build/compute-fuzz/<scenario>-<seed>.json` (or `event-pairs-<A>-<B>-<step>.json`) with its seed, configuration, request/reply log, trailing trace, and replay command, then shrunk for up to 60 seconds (fewer events, then fewer threads) and updated on disk if a smaller reproducer matches the same failure key. The report prints at most 10 kinds of failure and notes how many more files are in the output folder.

To handle a failure printed in the report:

1. Replay the saved file to confirm it still fails:
   ```bash
   make compute-fuzz REPLAY=build/compute-fuzz/pool-orders-81723.json
   ```
2. Inspect `events`, `trace`, and `overrides` in the JSON file to see the minimal event count, thread count, and interleaving.
3. Fix the bug, add a regression test (or planted-fault test), and confirm the replay command passes (exit code `0`).

The nightly workflow ([`.github/workflows/nightly-uno.yml`](../../.github/workflows/nightly-uno.yml)) runs a separate `compute-fuzz` job (no LibreOffice) that executes `make compute-fuzz MINUTES=15` followed by `make compute-mix SECONDS=180 SEED=${{ github.run_number }}` (with `--rough`, even when the fuzz step failed), writes both reports to the job summary, and, when either step fails, uploads `build/compute-fuzz/`, plus `build/compute-mix/` if the mix failed.

Deep Hypothesis runs for `tests/compute_service/test_parsers_verification.py` and `test_pass_orders.py::test_pass_orders_hypothesis` are included in `make vhs`.
