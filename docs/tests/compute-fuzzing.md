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
