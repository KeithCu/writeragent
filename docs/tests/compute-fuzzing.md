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

[`tests/compute_service/test_event_pairs.py`](../../tests/compute_service/test_event_pairs.py) starts from a quiet 3-cell dependency chain on one worker (`worker_max_tasks=4`, `idle_worker_ttl_sec=0.5`, `mirror_idle_sec=0.5`, `results_poll_sec=0.05`), runs event A on the client thread, and lands event B on its own thread after `k` scheduler steps. In CI it runs every non-excluded pair once at a step hashed from the pair's name, plus full step sweeps of `(run, reset_session)` and `(run, other_crash)`, and 60/10/20 chains of lengths 10/20/50.

### Replaying One Pair or Running the Full Sweep

Replay a single `(A, B, k)` run (or add `,seed` for `random_chooser(seed)`):

```bash
WRITERAGENT_COMPUTE_PAIR=run,reset_session,17 .venv/bin/python -m pytest tests/compute_service/test_event_pairs.py::test_event_pairs
```

Run every non-excluded pair across all steps of A and print the full pair table (about 3 minutes on one core; pass `--timeout=0` and `-s` to see the table):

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
