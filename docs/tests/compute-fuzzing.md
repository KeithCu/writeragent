# Compute service fuzzing

This is the fuzzer for the [compute service](../../compute_service/README.md), the server that runs `=PY()` cells. It does many things to the service at the same time, in thousands of different orders, and checks that every sheet still ends up right.

[Document fuzzing](document-fuzzing.md) needs luck only for *what* it does. Here the bugs are in the *when*: a reset that lands between two cells, a worker that dies while a sheet is being recalculated, a row deleted while its result is on the way. So most of these tests don't leave the order to the operating system. They choose it, and a seed brings the same order back. One recalculation of a sheet is a *pass* in the code and in the names below. [Chat and script editor fuzzing](chat-and-editor-fuzzing.md) uses the same scheduler for the sidebar, the main-thread queue and the script window.

| Part | What it does | Service |
|---|---|---|
| [Pass orders](../../tests/compute_service/test_pass_orders.py) | A sheet is edited while it recalculates, with other workbooks, resets, crashes and expiry around it | simulated |
| [Pool orders](../../tests/compute_service/test_pool_orders.py) | Three or four clients share the worker pool while workers are replaced, fail, sit idle or shut down | simulated |
| [Event pairs](../../tests/compute_service/test_event_pairs.py) | Each of 22 events lands inside nearly every other one, at every step of it, and in chains of 10 to 50 | simulated |
| [Real mix](../../tests/harness/compute_mix.py) | Workbooks, one-shot calls, killed workers and broken connections against the real server | real |
| [Recalculation storm](../../tests/compute_service/test_recalc_storm.py) | Many documents recalculate at once on the real server; every value must be right and `/health` must stay quick | real |
| [Parser tests](../../tests/compute_service/test_parsers_verification.py) | Random and damaged requests go through the service's own parsers | no threads |

## How it works

### Choosing the order

[`thread_scheduler.py`](../../tests/harness/thread_scheduler.py) runs real threads, but one at a time. Every lock, wait, join and sleep in the service hands control back to the scheduler, which picks the next thread with a seeded random generator. Time is pretend too: when every thread waits, the clock jumps to the next deadline, so a 30 second timeout costs nothing. If no thread can go on, it's a deadlock, and the message says where each one stands.

`line_files` also lets it switch between ordinary lines of the files you name, which finds code that should hold a lock and doesn't. `early_jump` now and then lets a short timeout win against a thread that was ready.

### A service without processes

[`compute_sim.py`](../../tests/harness/compute_sim.py) puts the service's real session and pool code on that scheduler, with a pretend worker in place of the Python process. The worker keeps each workbook's names, takes 10 to 60 ms of pretend time for a cell, and can crash, time out, fail to start or be replaced.

`SheetClient` plays the spreadsheet. It edits, adds, deletes and moves cells, asks for results, loses some replies and sends a cell again when a value it reads has changed.

### What is checked

- **The values.** Each cell's value depends on its code, its data and every name it can see. At the end the sheet must equal a plain run from top to bottom, so one missing or extra name shows.
- **It ends.** Every cell gets an answer, and the sheet goes quiet within a set time.
- **No call runs twice**, and one that was refused never ran.
- **Lost names are reported**, and never without a reason.
- **Nothing is left over** after shutdown: no thread, lock, worker or session.

Whether the checks can be trusted is tested too. `planted(...)` puts a mistake back into the service, such as a pass that doesn't start over after a reset, and the test passes only when the fuzzer notices.

### The real service

The real mix can't choose the order, so it writes down everything that happened and checks the record afterwards. A random troublemaker kills workers, runs cells that hang, resets sessions and pauses clients. Every ten seconds it stops, and each sheet must equal a plain run. It also checks that `/health` stays quick, and that processes, threads and open files go back to where they were. `--rough` adds clients that send slowly, stop halfway, hang up early or say nothing.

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
| Chat and main-thread orders, for as long as you like | `make chat-fuzz` (8 hours), `MINUTES=15`, `JOBS=2` |
| One chat-order failure again | `make chat-fuzz REPLAY=build/chat-fuzz/two-81723.json` |
| The real service | `python -m tests.harness.compute_mix --seconds 60 --workbooks 4 --seed 7 --out DIR` |
| … with broken connections | `make compute-mix` (`SECONDS=30`, `WORKBOOKS=4`, `SEED=7`, `OUT_DIR=build/compute-mix`), or the command above with `--rough` |
| Recalculation storm, by hand | `python -m pytest tests/compute_service/test_recalc_storm.py`. `WRITERAGENT_STORM_DOCS=40 WRITERAGENT_STORM_CELLS=8` with `--timeout=120` gives a bigger storm. |
| One workbook of a record again | `python -m tests.harness.compute_mix --replay DIR/record.jsonl --workbook 2` |
| One part with more seeds | `WRITERAGENT_COMPUTE_ORDERS=5000 python -m pytest --timeout=0 tests/compute_service/test_pass_orders.py` |
| One seed of a part | `WRITERAGENT_COMPUTE_SEED=17 python -m pytest …::test_pass_orders_healthy` |
| One event pair at one step | `WRITERAGENT_COMPUTE_PAIR=run,reset_session,17 python -m pytest …::test_event_pairs` |
| Parsers, many cases | `WRITERAGENT_VHS_EXTENSIVE=1 python -m pytest --timeout=0 tests/compute_service/test_parsers_verification.py` (`make vhs` includes it) |

Use `.venv/bin/python`. `make compute-fuzz` goes through all event pairs first, about 8 minutes of one core, and then through the other parts with new seeds until the time is up. A failure doesn't stop it: each kind is saved once under `build/compute-fuzz/`, cut down to fewer events and threads, and listed at the end with the command that replays it.

`make chat-fuzz` uses the same runner. It takes turns between every scenario named by a `test_*_orders` function in [`test_main_thread_orders.py`](../../tests/framework/test_main_thread_orders.py), [`test_chat_orders.py`](../../tests/chatbot/test_chat_orders.py), [`test_chat_mode_orders.py`](../../tests/chatbot/test_chat_mode_orders.py), [`test_compaction_orders.py`](../../tests/chatbot/test_compaction_orders.py), [`test_chat_failure_orders.py`](../../tests/chatbot/test_chat_failure_orders.py), [`test_sub_agent_orders.py`](../../tests/chatbot/test_sub_agent_orders.py), [`test_mcp_server_orders.py`](../../tests/mcp_server/test_mcp_server_orders.py), and [`test_mcp_client_orders.py`](../../tests/mcp_client/test_mcp_client_orders.py), with new seeds. For the scheduler-based scenarios, one order in four runs with line switching and one in ten also uses `early_jump=0.03`; `sub_agent`, `mcp_server`, and `mcp_client` do not use the thread scheduler and ignore those two options. A failure is saved once under `build/chat-fuzz/` and replayed from its seed, scenario and options. The MCP orders use real sockets, so a replay may need several tries, and one pass does not prove a fix. Chat assertions that quote a product error, such as Edit Selection `errored unexpectedly` or an image send that `produced neither an answer`, stay separate kinds so two different crashes are both saved. Each saved file names its suite; replaying it with the other make target prints the right command and exits 2.

**Where it runs by itself.** Every pull request runs 200 orders of most scenarios and each event pair at one step. The [nightly workflow](../../.github/workflows/nightly-uno.yml) runs `make compute-fuzz MINUTES=15`, `make chat-fuzz MINUTES=15`, and a few minutes of the real mix with broken connections. The reports are in the job summary. When a step fails, the files to replay are in the artifact `compute-fuzz-failures-<run id>`; the seed of the real mix is the run number. The recalculation storm runs only by hand.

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

- **Refused while waiting.** A cell that waited 30 seconds for a thread was turned away, though it had 60.
- **A health check that waits in line.** From 6 busy documents on, `/health` queued behind the cells, so a working service looked dead.
- **Errors that stay.** A cell that started late and ran out of time got an answer that Collabora keeps.
- **Dropped connections**, once about 60 documents recalculated at the same moment.
- **Workers replaced too often.** A new worker needs seconds to load its libraries, and in a storm of quick cells that took most of the time.

What a storm still does:

- **The time limit includes the wait.** An isolated cell typically waits about documents × 8 × seconds per cell ÷ workers. Some cells run out of time earlier, because waiting cells are not served in the order they came. The limit is 60 seconds when Collabora sends its own limit with the cell, which is a change still in review. Until then the service's default of 30 applies (`default_timeout_sec`). With 2 workers, 4 documents of 2 second cells pass 30, and 8 pass 60. More workers move the limit. Collabora shows `#VALUE!` until a recalculation at least 30 seconds later.
- **There are no turns between documents.** A small sheet waits behind the big ones, about 20 seconds next to 6 documents of 1 second cells.
- **About 750 quick cells a second is the most**, with 1, 2 or 4 workers. The likely limit is the one process that handles HTTP.

## What isn't covered

- **The process itself, on the scheduler.** Starting, reading from and killing a Python process are pretend there. Only the real mix has them, in whatever order they happen.
- **OCR workers.** They use the same pool, but no run gives them work.
- **Cells that read a cell below them.** The clients only read upward.
- **Two known limits of the service.** Only the first caller after a loss is told that a workbook's names are gone. If a direct `/v1/execute` on the same session gets there first, the recalculation doesn't start over. And a recalculation starts over once, so a second loss leaves errors until the next one. The event pairs left out are exactly these.
- **Storms through Collabora itself**, or against the Docker image with its one CPU. The storms imitate Collabora's requests.
- **Days of uptime:** memory. The longest run of the real mix in the repository was 20 minutes.

## Ideas for later

### Open

- `[eng S many]` Give the sheet client in the repository what made the richer one faster at finding things: 3 to 8 cells at the start, anything from few to many reads, whole rows deleted, sorted rows and several changes in one request.
- `[eng S few]` Check that no wait for a cell runs into its limit while the client answers quickly. That catches needless waits directly.
- `[eng S few]` In the real mix, compare the sheets without `run: true` after a stretch that only had resets. Now the recalculation repairs a sheet that went wrong before anyone looks.
- `[eng M few]` Bring the scheduler run of the real worker handling into the repository.
- `[eng M few]` Give OCR workers a share of the pool orders and the real mix.
- `[eng S few]` Let each reply say which set of names it ran in. Then a sheet would notice every loss itself, and the event pairs left out today could run.
- `[eng S few]` Take out race tests that the fuzzer covers. To see whether it does, put back the mistake the test guards and run the three scheduler parts.
- `[eng M few]` A run of many hours that watches memory.
- `[eng S few]` Run the recalculation storm in the nightly workflow.
- `[eng M few]` Run a storm through Collabora Online with the Docker image, and see what the sheets show during and after it.
- `[eng S many]` Load the libraries when a worker starts. Now the first cell does it, and waits 3 to 4 seconds.
- `[eng M many]` Take turns between documents, so that a small sheet doesn't wait behind big ones. Isolated cells carry no document id today, so Collabora would have to send one.
- `[eng M many]` Let Collabora ask a second time by itself when the service answers 503 or 504. 503 is safe to repeat, 504 only for isolated cells, and both only after a delay. Then an overloaded sheet would fill in without another recalculation.
- `[eng M few]` Find out what limits quick cells to about 750 a second.
- `[eng M few]` Keep a busy worker's shared sessions from taking every permit while another worker is idle. It matters once Collabora sends shared sessions.
- `[eng S many]` Serve waiting cells in the order they came. Now some are overtaken again and again and run out of time.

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

[`test_main_thread_orders.py`](../../tests/framework/test_main_thread_orders.py) uses the same scheduler and runner for the UI-thread queue ([`queue_executor.py`](../../plugin/framework/queue_executor.py)) with Stop. Set `WRITERAGENT_CHAT_ORDERS=5000` to run more seeds, or `WRITERAGENT_CHAT_SEED=17` to repeat one.

[`test_chat_orders.py`](../../tests/chatbot/test_chat_orders.py) runs the real sidebar (Send, Stop, Clear, approval, one or two documents) on the same scheduler with a pretend LibreOffice, document and model. [`test_chat_mode_orders.py`](../../tests/chatbot/test_chat_mode_orders.py) runs the other sidebar modes and entry points on the same scheduler: Web Research, Image, voice, `/compact`, Edit Selection, peer messages, closing a panel, nested repaints, and the recording, transcription, and read-aloud scenarios (`voice_rec_*`). [`test_compaction_orders.py`](../../tests/chatbot/test_compaction_orders.py) runs automatic compaction and `/compact` with the real `compact_session`, a small context window, and Stop or Clear landing while a summary is being written. [`test_chat_failure_orders.py`](../../tests/chatbot/test_chat_failure_orders.py) runs those sidebar paths with history write failures, and with failing tools, malformed tool calls, and model errors where those faults can fire. `WRITERAGENT_CHAT_ORDERS` and `WRITERAGENT_CHAT_SEED` apply to all four. [`test_voice_orders.py`](../../tests/chatbot/test_voice_orders.py) holds the same-seed and planted-fault tests for those recording scenarios. `make chat-fuzz` runs those scenarios, and the main-thread orders, for as long as you like.

[`test_editor_orders.py`](../../tests/scripting/test_editor_orders.py) runs the real script-editor host, child, and page on the same scheduler with a pretend LibreOffice, pipes, and window. A pretend person types, saves, runs, switches scripts, and opens cells or Run Python Script on three documents. After the last action the harness waits for the editor to go quiet and fails if it never does. A clean window must match its own stored script, and shown text is recorded only for the session the page is showing. Set `WRITERAGENT_EDITOR_ORDERS=200` to run more seeds, or `WRITERAGENT_EDITOR_SEED=17` to repeat one. Known failures leave a few seeds out of the default counts; a named seed still replays one. Planted-fault tests use that same filtered seed list.

[`test_model_streams.py`](../../tests/framework/client/test_model_streams.py) uses the same runner to drive the real `LlmClient` against a local socket server, with whole replies, cuts, resets and Stop, in three wire formats. Set `WRITERAGENT_STREAM_ORDERS=5000` to run more seeds, or `WRITERAGENT_STREAM_SEED=17` to repeat one.

[`test_busy_server_orders.py`](../../tests/framework/client/test_busy_server_orders.py) uses the same runner to send requests from one to four real `LlmClient`s to a local HTTP server that answers, returns 429/503/529/500, resets, cuts the reply, delays or stalls, with Stop on some clients. `WRITERAGENT_BUSY_ORDERS=100` runs more seeds and `WRITERAGENT_BUSY_SEED=17` repeats one. A repeat is close but not exact, because real sockets add timing noise. The seeded orders run in the nightly tier.

[`test_mcp_server_orders.py`](../../tests/mcp_server/test_mcp_server_orders.py) runs the real MCP HTTP server against two to eight clients that leave, reset, send half a request or cancel. [`test_mcp_client_orders.py`](../../tests/mcp_client/test_mcp_client_orders.py) runs the real MCP client against a pretend server that fails, restarts and forgets sessions. `WRITERAGENT_MCP_ORDERS=<n>` runs more seeds and `WRITERAGENT_MCP_SEED=<n>` repeats one, for both files.

[`test_tunnel_orders.py`](../../tests/mcp_server/test_tunnel_orders.py) runs the real tunnel manager, HTTP server and settings against a pretend tunnel program. `WRITERAGENT_TUNNEL_ORDERS=<n>` with `--timeout=0` runs more seeds, and `WRITERAGENT_TUNNEL_SEED=<n>` repeats one. A repeated seed gives the same plan but not the same exact timing.

[`test_killed_child_orders.py`](../../tests/scripting/test_killed_child_orders.py) runs scripts in a real Python worker while a second thread kills or stops it. It checks that no script runs twice and that the next script works. Set `WRITERAGENT_KILLED_CHILD_ORDERS=200` and add `--timeout=0` to run more seeds, or `WRITERAGENT_KILLED_CHILD_SEED=17` to repeat one. A repeated worker seed gives the same scripts and signal choices but not the same thread timing. [`test_harper_orders.py`](../../tests/writer/locale/test_harper_orders.py) runs the real Harper client against a small fake `harper-ls` that dies, hangs or sends broken replies. It checks that every sentence gets a result or is given up after three failures. Set `WRITERAGENT_HARPER_ORDERS=200` and add `--timeout=0` to run more seeds, or `WRITERAGENT_HARPER_SEED=17` to repeat one. The random orders of both run in the nightly tier, on POSIX only.

## The files

| | |
|---|---|
| [`thread_scheduler.py`](../../tests/harness/thread_scheduler.py) | the scheduler and its pretend clock |
| [`order_runs.py`](../../tests/harness/order_runs.py) | the seeded runner `run_orders`, its failure report, `planted`, `record_started_pids`, and `kill_live_pids` |
| [`chat_sim.py`](../../tests/harness/chat_sim.py) | the pretend LibreOffice host, document and model for the chat sidebar, and the checks after each run |
| [`acp_sim.py`](../../tests/harness/acp_sim.py) | the pretend ACP agent CLI and its pipes, and the checks after each ACP order run |
| [`voice_sim.py`](../../tests/harness/voice_sim.py) | the pretend microphone, transcription, and speech for the recording order runs |
| [`vcl_sim.py`](../../tests/harness/vcl_sim.py) | the pretend LibreOffice event loop shared by chat and editor order runs |
| [`editor_sim.py`](../../tests/harness/editor_sim.py) | the pretend LibreOffice, pipes, and window for script-editor order runs |
| [`compute_sim.py`](../../tests/harness/compute_sim.py) | the pretend worker and the sheet client |
| [`compute_events.py`](../../tests/harness/compute_events.py) | the 22 events and the pairs left out, each with its reason |
| [`compute_mix.py`](../../tests/harness/compute_mix.py), [`compute_raw_client.py`](../../tests/harness/compute_raw_client.py) | the real mix with its checks and replay, and the ten kinds of broken connection |
| [`stream_sim.py`](../../tests/harness/stream_sim.py) | the local socket server and seeded reply generator for `LlmClient` stream tests |
| [`fuzz_orders.py`](../../scripts/fuzz_orders.py) | what `make compute-fuzz` and `make chat-fuzz` run |
