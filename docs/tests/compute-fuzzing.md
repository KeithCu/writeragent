# Compute service fuzzing

This is the fuzzer for the [compute service](../../compute_service/README.md), the server that runs `=PY()` cells. It does many things to the service at the same time, in thousands of different orders, and checks that every sheet still ends up right.

[Document fuzzing](document-fuzzing.md) needs luck only for *what* it does. Here the bugs are in the *when*: a reset that lands between two cells, a worker that dies while a sheet is being recalculated, a row deleted while its result is on the way. So most of these tests don't leave the order to the operating system. They choose it, and a seed brings the same order back. One recalculation of a sheet is a *pass* in the code and in the names below. [Chat and script editor fuzzing](chat-and-editor-fuzzing.md) uses the same scheduler for the sidebar, the main-thread queue and the script window.

| Part | What it does | Service |
|---|---|---|
| [Pass orders](../../tests/compute_service/test_pass_orders.py) | A sheet is edited while it recalculates, with other workbooks, resets, crashes, expiry, refused requests and a tiny result buffer around it | simulated |
| [Pool orders](../../tests/compute_service/test_pool_orders.py) | Three or four clients share the worker pool while workers are replaced, fail, sit idle or shut down | simulated |
| [Event pairs](../../tests/compute_service/test_event_pairs.py) | Each of 26 events lands inside nearly every other one, at every step of it, and in chains of 10 to 50 | simulated |
| [Real mix](../../tests/harness/compute_mix.py) | Workbooks, one-shot calls, killed workers and broken connections against the real server | real |
| [Recalculation storm](../../tests/compute_service/test_recalc_storm.py) | Many documents recalculate at once on the real server; every value must be right and `/health` must stay quick | real |
| [Server restart](../../tests/compute_service/test_server_restart.py) | The real server is stopped six times with SIGTERM, SIGINT or SIGKILL under mixed load and started again on the same port; every sheet must recover | real |
| [Parser tests](../../tests/compute_service/test_parsers_verification.py) | Random and damaged requests go through the service's own parsers | no threads |
| [Random results](../../tests/compute_service/test_random_results.py) | Cells return random plain, NumPy, pandas, date and picture values, nested up to three deep, and the JSON must match exactly. One test sends random grids to the real server as JSON, as multipart, with a session and through sync, and all four must agree | in-process, and real for the server test |

## How it works

### Choosing the order

[`thread_scheduler.py`](../../tests/harness/thread_scheduler.py) runs real threads, but one at a time. Every lock, wait, join and sleep in the service hands control back to the scheduler, which picks the next thread with a seeded random generator. Time is pretend too: when every thread waits, the clock jumps to the next deadline, so a 30 second timeout costs nothing. If no thread can go on, it's a deadlock, and the message says where each one stands.

`line_files` also lets it switch between ordinary lines of the files you name, which finds code that should hold a lock and doesn't. `early_jump` now and then lets a short timeout win against a thread that was ready.

### A service without processes

[`compute_sim.py`](../../tests/harness/compute_sim.py) puts the service's real session and pool code on that scheduler, with a pretend worker in place of the Python process. The worker keeps each workbook's names, takes 10 to 60 ms of pretend time for a cell, and can crash, time out, fail to start or be replaced.

`SheetClient` plays the spreadsheet, with a few cells on two sheets. It edits, adds, deletes and moves cells, inserts and deletes whole rows and columns, swaps cells, sends several changes in one request, and sometimes names a new cell before it sends its code. It asks for results, loses some replies and sends a cell again when a value it reads has changed. Half of its cells only read their data, like most real ones, so a cell often keeps its value when something above it changes.

### What is checked

- **The values.** Each cell's value depends on its code, its data and every name it can see. At the end the sheet must equal a plain run from top to bottom, so one missing or extra name shows.
- **Each value belongs to its cell.** A result must come from the cell that is now at that place, not from one that was there before.
- **It ends.** Every cell gets an answer, and the sheet goes quiet within a set time.
- **No needless wait.** The client always answers quickly, so no cell may wait for another until its limit.
- **No call runs twice**, and one that was refused never ran and changed nothing.
- **Lost names are reported**, and never without a reason.
- **Nothing is left over** after shutdown: no thread, lock, worker or session.

Whether the checks can be trusted is tested too. `planted(...)` puts a mistake back into the service, such as a pass that doesn't start over after a reset, and the test passes only when the fuzzer notices.

### The real service

The real mix can't choose the order, so it writes down everything that happened and checks the record afterwards. A random troublemaker kills workers, runs cells that hang, resets sessions and pauses clients. Every ten seconds it stops, and each sheet must equal a plain run; the sheets are also compared after a reset in the middle of a recalculation, before the closing run repairs anything. It also checks that `/health` stays quick, and that processes, threads and open files go back to where they were. `--rough` adds clients that send slowly, stop halfway, hang up early or say nothing. `--ocr` adds clients that send pictures to the OCR workers, using a fake Docling.

When it fails, `--replay` runs one workbook's requests from the record on the scheduler, in up to 500 orders, to find one that repeats.

### Many sheets at once

The storm asks a different question: does the service cope when far more cells wait than it can run? It sends what Collabora will send once its open changes are merged ([What Collabora sends](../../compute_service/README.md#what-collabora-sends)). Each document has up to 8 cells under way, or one when its cells share a session, with a new connection per cell and no second try. Most cells only sleep, so the length of the queue doesn't depend on the machine.

- **Every value is right**, also in documents whose cells add to a shared running total.
- **`/health` answers within 2 seconds**, the limit of the image's own health check.
- **An overloaded service fails cells only for now.** Collabora keeps an HTTP 200 as the cell's result, errors included, so an isolated cell that ran out of time because of the queue must get another status. The next cell has to work.

## Running it

| To run | Command |
|---|---|
| Everything on the scheduler, for as long as you like | `make compute-fuzz` (8 hours), `MINUTES=15`, `JOBS=2` |
| One failure from it again | `make compute-fuzz REPLAY=build/compute-fuzz/pool-orders-81723.json` |
| The real service | `python -m tests.harness.compute_mix --seconds 60 --workbooks 4 --seed 7 --out DIR` |
| … with broken connections and pictures | `make compute-mix` (`SECONDS=30`, `WORKBOOKS=4`, `SEED=7`, `OUT_DIR=build/compute-mix`), or the command above with `--rough --ocr` (leave out `--ocr` for broken connections only) |
| … with pictures | `python -m tests.harness.compute_mix --seconds 60 --workbooks 4 --seed 7 --ocr --out DIR` |
| Recalculation storm | `python -m pytest tests/compute_service/test_recalc_storm.py`. `WRITERAGENT_STORM_DOCS=40 WRITERAGENT_STORM_CELLS=8` with `--timeout=120` gives a bigger storm. |
| Server restart | `python -m pytest tests/compute_service/test_server_restart.py`. `WRITERAGENT_COMPUTE_SEED=<seed>` picks the signal schedule. |
| One workbook of a record again | `python -m tests.harness.compute_mix --replay DIR/record.jsonl --workbook 2` |
| One part with more seeds | `WRITERAGENT_COMPUTE_ORDERS=5000 python -m pytest --timeout=0 tests/compute_service/test_pass_orders.py` |
| One seed of a part | `WRITERAGENT_COMPUTE_SEED=17 python -m pytest …::test_pass_orders_healthy` |
| One event pair at one step | `WRITERAGENT_COMPUTE_PAIR=run,reset_session,17 python -m pytest …::test_event_pairs` |
| Parsers, many cases | `WRITERAGENT_VHS_EXTENSIVE=1 python -m pytest --timeout=0 tests/compute_service/test_parsers_verification.py` (`make vhs` includes it) |
| Random results, more seeds | `WRITERAGENT_COMPUTE_ORDERS=300 python -m pytest --timeout=0 tests/compute_service/test_random_results.py::test_random_results` |
| The same data four ways into the real server, by hand | `python -m pytest tests/compute_service/test_random_results.py::test_real_server_four_ways_in_parity_and_limits` |

Use `.venv/bin/python`. `make compute-fuzz` goes through all event pairs first, about 8 minutes of one core, and then through the other parts with new seeds until the time is up. A failure doesn't stop it: each kind is saved once under `build/compute-fuzz/`, cut down to fewer events and threads, and listed at the end with the command that replays it.

`make chat-fuzz` uses the same runner. Commands, seeds and known failures for those orders are in [chat and script editor fuzzing](chat-and-editor-fuzzing.md) and, for the MCP orders, [process and network failure fuzzing](failure-fuzzing.md). A failure is saved once under `build/chat-fuzz/` and replayed from its seed, scenario and options. Each saved file names its suite; replaying it with the other make target prints the right command and exits 2.

**Where it runs by itself.** Every pull request runs 100 to 200 orders of most scenarios, each event pair at one step, and the random results without the server. The [nightly workflow](../../.github/workflows/nightly-uno.yml) runs `make compute-fuzz MINUTES=15`, `make chat-fuzz MINUTES=15`, a few minutes of the real mix with broken connections and pictures, the recalculation storm and the restart test. The reports are in the job summary. When a step fails, the files to replay are in the artifact `compute-fuzz-failures-<run id>`; the seed of the real mix and of the restart test is the run number. The random results test against the real server runs only by hand.

## What was run

On December 26 and 27, 2026:

| Run | Size |
|---|---|
| Pass and pool orders with new seeds | about 265,000 orders |
| Every event pair at every step | 33,532 runs, done twice |
| Chains of 10, 20 and 50 events | about 128,000 chains |
| The real mix | 20 minutes, and 15 minutes with broken connections |
| Parser tests | 6,000 to 15,000 cases for each of the 12 |
| With throwaway scripts that are not in the repository: a richer sheet client (sorted rows, deleted rows, several changes at once, two workbooks) | about 40,000 orders |
| … the real code that starts, reads and kills workers, on the scheduler with a pretend process | about 32,000 orders |
| … a second mix on the real service | 404 rounds, 1,411 sheets compared, 176 workers killed |
| … plain sockets with pipelined, slow, cut-off and abandoned requests | 50,000 requests |

What it found shows what it's good for:

- **Names that vanish.** A session reset between two cells of a recalculation left the rest of the sheet without the names from above, and nothing noticed.
- **Waiting for nothing.** After a row was deleted during a recalculation, cells below could wait 5 seconds for a result that would never come. The values were right, so only the check that the sheet goes quiet caught it. The client in the repository ran into it five times in 170,000 orders, the richer one within its first 800.

Both are fixed.

Everything else that failed in those runs was a false alarm, mostly from the client: it kept an old result number after its session had expired, or a test setting let an idle worker go while a recalculation still waited for the client, which the real defaults never do.

### Richer sheets, real data, limits and restarts

On December 30, 2026, with rough versions of what is in the repository now:

| Run | Size |
|---|---|
| Pass orders with the richer sheet client | about 35,000 orders |
| Event pairs and chains with its four new events | about 13,000 pairs, 4,700 chains |
| Refused requests, and a buffer that holds 1 to 4 results | 4,000 orders, with about 750 recoveries from lost results |
| Pictures beside the real mix | about 2,000 pictures |
| Random cells and grids over HTTP | 1,100 cells, 120 grids, results up to 34 MiB |
| Stopping and restarting the service under load | 26 times |

Limits, restarts and pictures held up. The rest found, for example:

- **A value in the wrong cell.** When a row was deleted while its result waited, the cell that moved up showed that result until its own came. The sheet ended up right, so only the check that a value belongs to its cell noticed, in about one order in ten.
- **A reply that never fits.** With a few dozen plots waiting, one reply grew past what Collabora accepts, and asking again brought the same reply.
- **Ordinary results that failed.** `df.columns`, `d.keys()` or a `map` as a cell's value gave an error.

All of it is fixed. Mistakes put back on purpose show what the richer client adds. With one of them, a new order of the cells started no recalculation: the old client never noticed in 400 orders, the richer one did 14 times.

One false alarm is worth knowing. A cell's data lists what it reads from top to bottom, so after a swap the client has to send the cell again.

### Recalculation storms

On December 28, 2026, with throwaway scripts that are not in the repository, on 4 cores with 2 workers unless noted:

| Run | Size |
|---|---|
| Quick cells | 4 to 100 documents at once, up to 20,000 cells in one run |
| Cells of 50 ms to 3 s, so that the queue gets long | 6 to 20 documents |
| Cells that read 20,000 rows | 10 documents, JSON and multipart |
| Shared sessions with running totals | 12 and 60 documents |
| Synced sheets and their results | 10 sheets of 500 cells, 1 of 5,000, 45 of 100 |

None of the more than 60,000 cells got a wrong value, and the service was back to normal as soon as a storm ended. What the storms did find was cells that failed without need, and all of it is fixed:

- **A health check that waits in line.** From 6 busy documents on, `/health` queued behind the cells, so a working service looked dead.
- **Errors that stay.** A cell that started late and ran out of time got an answer that Collabora keeps. Now a cell that cannot start in the first half of its limit is not run and gets a 503, which Collabora does not keep.
- **Dropped connections**, once about 60 documents recalculated at the same moment.
- **Workers replaced too often.** A new worker needs seconds to load its libraries, and in a storm of quick cells that took most of the time.

What a storm still does:

- **The time limit includes the wait.** An isolated cell typically waits about documents × 8 × seconds per cell ÷ workers. A waiting cell is turned away after half the limit (15 s of 30, 30 s of 60). Waiting cells are served in arrival order. The limit is 60 seconds when Collabora sends its own limit with the cell, which is a change still in review. Until then the service's default of 30 applies (`default_timeout_sec`). With 2 workers, 2 documents of 2 second cells pass 30, and 4 pass 60. More workers move the limit. Collabora shows `#VALUE!` until a recalculation at least 30 seconds later.
- **There are no turns between documents.** A small sheet waits behind the big ones, about 20 seconds next to 6 documents of 1 second cells.
- **About 750 quick cells a second is the most**, with 1, 2 or 4 workers. The likely limit is the one process that handles HTTP.

## What isn't covered

- **The process itself, on the scheduler.** Starting, reading from and killing a Python process are pretend there. Only the real mix has them, in whatever order they happen.
- **OCR workers.** They have a pool of their own, built on the same base class as the one for cells. The pool orders still drive only the pool for cells; the real mix covers OCR workers with `--ocr`. What was tried with pictures is in [OCR fuzzing](ocr-fuzzing.md).
- **Cells that read a cell below them.** The clients only read upward.
- **What a cell shows.** The random results are checked as JSON, not in a LibreOffice or Collabora sheet.
- **Every trace of a refused request.** A changed cell or init script is noticed. A recalculation that it starts by mistake is not, since the values stay the same.
- **One known limit of the service.** A recalculation starts over once, so a second loss leaves errors until the next one. The event pairs left out are exactly these.
- **Storms through Collabora itself**, or against the Docker image with its one CPU. The storms imitate Collabora's requests.
- **Days of uptime:** memory. The longest run of the real mix in the repository was 20 minutes.

## Ideas for later

### Open

- `[eng S few]` Put the random results into cells of a real LibreOffice sheet with `=PY()`, and compare what the sheet holds with the JSON.
- `[eng S few]` Check that a refused request starts no recalculation.
- `[eng M few]` Bring the scheduler run of the real worker handling into the repository.
- `[eng M few]` Give OCR workers a share of the pool orders.
- `[eng M few]` Run a storm through Collabora Online with the Docker image, and see what the sheets show during and after it.
- `[eng S many]` Load the libraries when a worker starts. Now the first cell does it, and waits 3 to 4 seconds.
- `[eng M many]` Take turns between documents, so that a small sheet doesn't wait behind big ones. Isolated cells carry no document id today, so Collabora would have to send one.
- `[eng M many]` Let Collabora ask a second time by itself when the service answers 503. 503 is safe to repeat, and only after a delay. Then an overloaded sheet would fill in without another recalculation.
- `[eng M few]` Find out what limits quick cells to about 750 a second.
- `[eng M few]` Keep a busy worker's shared sessions from taking every permit while another worker is idle. It matters once Collabora sends shared sessions.

## Extending it

**A new event.** `test_event_table_covers_service_surface` fails when a request field, a cell operation or a public method of the pool or session manager has no event and is not in one of the `NON_EVENT_*` sets (those cover fields and methods only; a new cell operation always needs an event). Write an `_ev_<name>(env)` helper in [`compute_events.py`](../../tests/harness/compute_events.py) and add its `EventSpec` row, with what it covers and its weight in the chains. Common events keep nine tenths of the total weight. Set `empties_session=True` if the workbook loses its names; the pairs that can't work are then left out by themselves. `_PAIR_SETTINGS` has short limits so that things expire often, but a worker's idle time must stay above `cell_wait_sec`, as it is in the real service. If a pair looks like a bug of the service, exclude it with `"possible bug"` as the reason instead of loosening a check.

**A planted mistake.** Wrap a run in `planted(owner, "method", "old line", "broken line")` and expect an `OrderFailure` that matches the check it should trip. The old text must occur exactly once in the method. Pass `respect_env=False` to `run_orders`, so that `WRITERAGENT_COMPUTE_SEED` doesn't break the test.

**Code of your own on the scheduler.**

```python
from tests.harness.thread_scheduler import Scheduler, patched, random_chooser

with Scheduler(random_chooser(42), max_steps=500, max_virtual_sec=60.0) as sched:
    with patched(sched, [target_module]):
        svc = target_module.Service()
        sched.spawn(lambda: svc.update("A1", 1), "req-1")
        sched.spawn(lambda: svc.update("A1", 2), "req-2")
        sched.run()
        # sched.trace holds every (time, thread, where) step.
```

- Name every module whose locks or clock the code uses, for example `plugin.framework.child_runtime` for `Deadline`.
- Create locks and services inside `patched`. A lock made before it is a real one, and a thread that waits on it never gives its turn back.
- By default, only the usual names are replaced: `Lock`, `RLock`, `Condition`, `Event`, `Semaphore`, `get_ident`, `run_in_background`, and `monotonic`, `perf_counter`, `time` and `sleep`. Passing `passthrough_threading=True` also lets `current_thread`, `main_thread`, `Thread`, `_DummyThread` and `local` through to the real `threading` module, and `patch_queue=True` replaces `queue.Queue`. Any other name still raises `AttributeError`.
- `run()` returns when every thread has ended, so a service with a background loop needs a thread that shuts it down.

Chat, voice, compaction, main-thread and script-editor orders: [chat and script editor fuzzing](chat-and-editor-fuzzing.md). Model-stream orders: [model stream and sidebar fuzzing](stream-and-sidebar-fuzzing.md). Busy-server, MCP, tunnel, killed-child and Harper orders: [process and network failure fuzzing](failure-fuzzing.md). Speech-engine orders: [speech engine orders](speech-engine-orders.md).

## The files

| | |
|---|---|
| [`thread_scheduler.py`](../../tests/harness/thread_scheduler.py) | the scheduler and its pretend clock |
| [`order_runs.py`](../../tests/harness/order_runs.py) | the seeded runner `run_orders`, its failure report (the seed is named when pytest times out with the `signal` method, the `pyproject.toml` default for a direct pytest run; `make pytest` uses `thread`, which ends the process without naming it), `planted`, `record_started_pids`, and `kill_live_pids` |
| [`chat_sim.py`](../../tests/harness/chat_sim.py) | the pretend LibreOffice host, document and model for the chat sidebar, and the checks after each run |
| [`acp_sim.py`](../../tests/harness/acp_sim.py) | the pretend ACP agent CLI and its pipes, and the checks after each ACP order run |
| [`voice_sim.py`](../../tests/harness/voice_sim.py) | the pretend microphone, transcription, and speech for the recording order runs |
| [`vcl_sim.py`](../../tests/harness/vcl_sim.py) | the pretend LibreOffice event loop shared by chat and editor order runs |
| [`editor_sim.py`](../../tests/harness/editor_sim.py) | the pretend LibreOffice, pipes, and window for script-editor order runs |
| [`compute_sim.py`](../../tests/harness/compute_sim.py) | the pretend worker and the sheet client |
| [`compute_events.py`](../../tests/harness/compute_events.py) | the 26 events and the pairs left out, each with its reason |
| [`compute_mix.py`](../../tests/harness/compute_mix.py), [`compute_raw_client.py`](../../tests/harness/compute_raw_client.py) | the real mix with its checks and replay, and the ten kinds of broken connection |
| [`stream_sim.py`](../../tests/harness/stream_sim.py) | the local socket server and seeded reply generator for `LlmClient` stream tests |
| [`fuzz_orders.py`](../../scripts/fuzz_orders.py) | what `make compute-fuzz` and `make chat-fuzz` run |
