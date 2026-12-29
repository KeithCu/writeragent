# WriterAgent Threading Architecture

This document outlines the threading and concurrency model used within the WriterAgent project (located in the `plugin/` directory). It details how backgrounds tasks, asynchronous network communication, streaming LLM execution, and external process management are handled without blocking the LibreOffice/UNO main UI thread.

## Overview

The LibreOffice UNO environment is **not thread-safe**. Calling UNO API methods from background threads can lead to unexpected UI behavior, corruption, or outright crashes, particularly with complex documents or frequent UI updates. 

Because WriterAgent connects to external LLM services and relies on streaming responses, it cannot block the main UI thread during these network calls or when waiting for AI generation. Therefore, WriterAgent relies heavily on standard Python threading for asynchronous I/O and process monitoring, coupled with specific mechanisms to marshal results back to the UNO main thread when document manipulation or UI updates are required.

## Threading Components

### 1. Main Thread Dispatch (`plugin/framework/queue_executor.py`)

This is the core concurrency bridge. Because background threads (like the HTTP server or AI streaming loop) cannot safely execute UNO commands, they use `main.call(fn, *args, **kwargs)` (or `main.run`) to offload UNO interactions back to the main thread.

*   **Mechanism:** It pushes a `_WorkItem` containing the callable and arguments onto a `queue.Queue`. It then signals LibreOffice to wake up and process the queue using `com.sun.star.awt.AsyncCallback`. ``post()`` before that callback exists binds any active send scope to the executor, drops already-cancelled scopes, rechecks readiness (and retries outside `_pending_lock` if `set_context` supplied a new context) so posts do not strand behind a concurrent `set_context`, and otherwise keeps a short pending list. A shorter list stores the callable. A full list waits for a flush, then raises `TimeoutError` without storing that callable. When initialization has finished and AsyncCallback is `None` (eval harness), a full list raises `TimeoutError` immediately and does not store it. If a flush fails partway through, the not-yet-enqueued posts go back on that list, the error is logged, and the caller's own `execute`, `post`, or `set_context` still proceeds. The grammar in-flight gate wakes one waiter per release (`notify`), because one slot opened.
*   **Synchronization:** The calling background thread blocks on a `threading.Event()` (`_WorkItem.event.wait()`) until the main thread picks up the item, executes it, and sets the result or exception. On timeout, `_wait_for_result` snapshots `item._claimed` under `_claim_lock` before branching, so a concurrent main-thread cancellation recheck surfaces `SendCancelled` instead of `TimeoutError`. This provides a synchronous feel to the caller while executing safely on the UI thread.
*   **Safety:** A `threading.Lock` (`_init_lock`) protects the lazy initialization of the AsyncCallback UNO service. `call(..., work_tag=...)` and `post(..., work_tag=...)` tag queued work so narrow waits (such as `PersistentEditor.handle_waiting_messages`) can drain only their own items via `process_tagged` / `pump_tagged_work_queue` under `_order_lock` and `_claim_lock`, leaving unrelated work queued in FIFO order.

### 2. HTTP Server and MCP Protocol (`plugin/mcp_server/`)

The plugin runs an embedded HTTP server to provide a local API and support the Model Context Protocol (MCP).

*   **`server.py`:** The `HttpServer` wrapper (inner `_ThreadedHTTPServer`, subclassing the shared `DualStackThreadPoolHTTPServer` from `plugin.framework.http_server`) runs in a dedicated daemon thread (`name="http-server"`) via `run_in_background(..., dedicated=True)`. This allows the server to perpetually listen for incoming requests on IPv4 and IPv6 loopback without occupying the bounded background pool. Accepted connections run on `RequestThreads`, a bounded daemon pool in that module. It is not `ThreadPoolExecutor`: the stdlib pool's atexit hook joins its workers, so a handler blocked in SSE `select` or on the UI queue would hold LibreOffice open. Each submit starts a thread while unfinished calls exceed the live thread count, up to the cap; a handler blocked on a permit is unfinished work, so a later accept (including `GET /health`) is not left queued while a spare slot exists. Past the ceiling the accept thread closes the socket and writes no response. Compute HTTP 503 is worker admission, not this path. `SO_REUSEADDR` follows `allow_reuse_address` (off on Windows). An empty bind host is loopback, not every interface. Stopping the server signals a non-blocking wake socketpair to exit the accept loop immediately instead of waiting for poll interval. Worker exceptions are logged; TLS handshake errors are logged as disconnects.
*   **Route table:** `HttpRouteRegistry` (`plugin/mcp_server/routes.py`) guards its dict with a lock. Workers read routes while MCP toggle adds or removes them. `list_routes` copies the keys under that lock, so `GET /` cannot raise `RuntimeError: dictionary changed size during iteration`. Register and unregister hold the lock across the whole batch, so a request sees the previous set or the new set.
*   **`mcp_protocol.py`:** Incoming HTTP requests land on the server's thread. Document resolution and UNO context lookup run on the main thread via `MainThread`; tool bodies that touch the document either run entirely on the main thread (backpressure path) or on the HTTP worker with UNO work marshalled through `main.call` (long-running path).

#### MCP tool execution paths

MCP `tools/call` executes tools via `_run_tool` in [`mcp_protocol.py`](../../plugin/mcp_server/mcp_protocol.py), which checks `is_async()` on `_PreparedMcpCall`:

| Mode | Body execution | Global limit | Per-document gate |
|------|----------------|--------------|-------------------|
| Backpressure (sync) | Main (via queue) | `_tool_semaphore(1)` around prepare and around body (`BusyError` if busy) | Mutating tools only; acquired on the HTTP worker after prepare releases the semaphore |
| Long-running (async) | HTTP worker (UNO marshalled) | `_tool_semaphore(1)` around prepare only; body holds no permit | Mutating tools only; acquired on the HTTP worker after prepare releases the semaphore |

```mermaid
flowchart TB
    subgraph backpressure [Backpressure path]
        Sem["_tool_semaphore on HTTP worker"]
        PrepBp["prepare on main thread"]
        Rel["release semaphore"]
        GateBp["gate acquire (mutating only)"]
        Sem2["reacquire semaphore"]
        BodyBp["tool body on main thread"]
        Sem --> PrepBp --> Rel --> GateBp --> Sem2 --> BodyBp
    end
    subgraph longrun [Long-running path]
        SemLr["_tool_semaphore on HTTP worker"]
        PrepLr["prepare on main thread"]
        RelLr["release semaphore"]
        GateLr["gate acquire (mutating only)"]
        BodyLr["tool body on HTTP thread"]
        SemLr --> PrepLr --> RelLr --> GateLr --> BodyLr
    end
    BodyBp --> Uno["UNO on the main thread"]
    BodyLr --> Uno
```

**Why two layers?** The global semaphore keeps fast MCP tools from piling up on the main thread and surfaces `BusyError` (HTTP 429) under overload. Tools whose `is_async()` is exactly `True` (image generation, delegate sub-agents) hold no permit during their body so a minutes-long job does not block every other MCP client. That left a hole: parallel long-running mutators could target the same document. The per-document gate closes that without blocking read-only work or work on other documents.

`_run_tool` takes `_permit()` around `prepare` for every tool and releases it before `document_mutation_gate`, then takes `_permit()` again only for the body of sync tools (async bodies hold no permit, and read-only tools skip the gate). Waiting on a document another mutator already holds does not 429 fast calls for other documents.

**Per-document gate:** [`document_mutation_gate`](../../plugin/mcp_server/document_mutation_gate.py) serializes mutating MCP runs that share a normalized document key (`X-Document-URL`, `doc.getURL()`, or `RuntimeUID`). Tools opt out via [`ToolBase.requires_document_lock()`](../../plugin/framework/tool.py) (defaults to `detects_mutation(arguments)`). Delegate gateways opt out through `detects_mutation(arguments)` for read-only domains (`document_research`). Both paths acquire the gate on the HTTP worker. The backpressure path used to acquire it inside the main-thread dispatch, so a long-running mutator holding the gate froze the UI for up to the 30s timeout and stalled that mutator's own UNO marshal.

**UNO thread safety:** All UNO access is marshalled to the LibreOffice main thread. When `pythonloader` is loaded and AsyncCallback is available, cyclic GC runs only on the main thread ([`gc_policy.py`](../../plugin/framework/gc_policy.py)); worker threads never run automatic collection. URP bootstrap clients (pytest, `testing_runner`) keep CPython automatic GC. Off-main explicit collections are logged with thread name and a compact stack when the ticker next collects on the main thread. The per-document gate is **logical** serialization — it prevents overlapping mutating MCP tool runs on the same file, not raw cross-thread UNO calls. `bypass_thread_guard` is an eval-harness switch on `ToolRegistry.execute`. MCP and the sidebar tool loop pass `False`. A JSON object spread into `execute` cannot set it: `True` counts only when the caller writes that keyword in the call.

**Tests:** [`tests/mcp_server/test_long_running_concurrency.py`](../../tests/mcp_server/test_long_running_concurrency.py) covers same/different document, read-only, delegate opt-out, normalized URLs, cross-path (long-running + backpressure), unknown-tool conservative locking, backpressure waiting for the gate off the main thread, and gate wait does not hold the global semaphore. [`tests/mcp_server/test_mcp_protocol.py`](../../tests/mcp_server/test_mcp_protocol.py) covers a client `bypass_thread_guard` argument. [`tests/chatbot/test_tool_loop_actions.py`](../../tests/chatbot/test_tool_loop_actions.py) covers a chat tool-call dict. [`tests/framework/test_tool.py`](../../tests/framework/test_tool.py) covers an explicit keyword versus a spread dict.

**Not covered by MCP gates (different models):**
*   **Sidebar chat** ([`tool_loop.py`](../../plugin/chatbot/tool_loop.py)) — one tool per LLM round; async tools run on worker threads but the loop waits for `TOOL_RESULT` before spawning the next.
*   **Gate dict lifetime** — `_doc_gates` holds weak references: a gate is dropped once no caller holds it, so the dict does not grow with opened documents.
*   **Save-as key migration** — after Save As, old and new URLs may map to different gate keys briefly.

**Related docs:** [MCP protocol — Concurrency](../mcp-protocol.md#concurrency-and-parallel-toolscall) (integrator-facing); [ROADMAP](../ROADMAP.md) §14 (specialized tool MCP exposure).

### 3. Agent Backends and ACP stdio (`plugin/acp/`)

External agent binaries (Hermes, Claude, Grok, OpenCode, Antigravity, …) speak the Agent Communication Protocol over stdio JSON-RPC. Stdio I/O lives in one place; the registry spec table / `builtin.py` / `registry.py` define backends, not extra reader threads.

*   **`acp_connection.py` (`ACPConnection`):** `ACPConnection.start` spawns through `ManagedSubprocess` (`plugin/framework/managed_subprocess.py`); the reader and writer still own the JSON-RPC pipes, and stop still tree-kills without closing stdout from the writer.
    *   **Threads:** `run_in_background(..., name="acp-reader", dedicated=True)` parses JSON-RPC from stdout until `readline` returns EOF; `ManagedSubprocess.start` drains stderr on a thread named `managed-stderr-{pid}` (ACP passes no `stderr_name`; the cap stays 8192) so the kernel pipe cannot fill. `run_in_background(..., name="acp-writer", dedicated=True)` is the only stdin writer. Callers enqueue the process captured under `_lock`; the writer blocks on that queue until a stop item, then closes stdin, kills the tree, and waits. That stop item closes the connection: a later enqueue does not start another writer, and a request still queued behind the stop is failed. A failed request write fails that waiter. `stop()` leaves that drain in place: the reader `finally` logs a bounded tail after a normal Stop. Clearing the attribute in `stop()` used to drop it before that log. The loop must not also require `Popen.poll() is None`: `poll()` is `waitpid(WNOHANG)` and reports the child exited while the last JSON-RPC line can still be buffered, and skipping that line fails the turn with "ACP process terminated". Each iteration snapshots `_proc` before reading stdout. `stop()` sets `_proc` to None between the loop check and `readline`; a second attribute read in that window raised `AttributeError` and logged a spurious Reader error. A stdout line that parses as JSON but is not an object (a number, boolean, string, or array) is logged and skipped; it must not raise and end the reader while the child is still writing later object lines. A `[INFO]`-style prefix in front of an object still parses: the whole line is loaded first, and only a failed load slices at `{`, so an array is not cut into an object. An agent request that arrives with an id while no notification callback is installed is answered on the connection (`session/request_permission` is cancelled, any other method is JSON-RPC -32601) so a kept CLI cannot block on it. A response (an object with id and no method) whose id is not a string, integer, null, or integral float is stray stdout: an array or object would make pending.get raise TypeError, a boolean true would hash equal to request id 1, and a fractional float would not match the integer this client sent. Those response lines are logged and skipped. An integral float response id is stored as an int so it completes that request. An agent request (has method) keeps the parsed id, including 1.0, 1.5, and JSON true, and the reply echoes that id. An unhashable request id is not stored on the permission map; session/request_permission is answered cancelled. After stdout is drained, unanswered waiters are still failed so a dead child cannot sit on the 600s prompt timeout. A JSON `\ud800`–`\udfff` half from a split emoji is joined across lines (`SurrogateJoiner`); a low half with no partner becomes U+FFFD and a high half with no partner is dropped, because a lone surrogate crashes LibreOffice in PyUNO.
    *   **Synchronization:** `threading.Lock` (`_lock`) guards `_pending` (request id → event + response dict). Each `send_request` waits on its own `threading.Event` until the reader stores the matching response. `send_request`, `send_notification`, and `send_response` snapshot `_proc` once and enqueue that process. The writer performs the write. Re-reading `self._proc` in `if self._proc and self._proc.stdin` raised `AttributeError` when `stop()` cleared it between the two loads, and `send_request` does not catch `AttributeError`.
*   **`acp_backend.py`:** ACP client that uses `ACPConnection` for handshake, prompt sessions, and streaming notifications. `send()` installs the notification callback after the subprocess is up and before `session/new`, so `session/update` and `session/request_permission` during session creation are dispatched instead of dropped. After `start()`, `_ensure_connection` sends `initialize` immediately. A child that is already dead is reported with its stderr tail. A cancelled send scope or shutdown (`_closed`) skips `initialize` and leaves the child when appropriate. A Stop that lands after that check and before the JSON-RPC send is seen under the same lock that marks the request in flight, so the request is not sent. The sidebar keeps one ACP process for as long as that panel is open (the process-worker slot policy: one live child, drop a dead child, explicit shutdown; not a subclass of `BaseProcessWorker`). `session/new` runs once per document URL and effective MCP URL on that process (the enabled mcp_url, or none when MCP is off). A change starts another session on the same process and drops the agent's in-memory conversation. Clear of the transcript the agent answers calls `forget_session`, which drops the session id so the next prompt starts `session/new` on the same process and includes the manual again. A finished `send()` leaves the CLI up. `send()` registers `_cancel_wire` on this send's `SendCancellation` (creating a private scope when the caller passes `None`), clears that registration in `finally`, and holds `_send_lock` until it returns, including the `finally` that clears the notification callback. The UI drain leaves on Stop while that worker can still be inside `session/prompt` (up to the 3s grace); the next `send()` waits on the lock instead of installing a callback the previous `finally` would clear or clearing the next turn's `_prompt_inflight`. `stop()` and `shutdown()` do not take `_send_lock`. `stop()` cancels the active send scope; the scope hook runs `_cancel_wire` for `session/cancel`, permission replies, and optional grace kill. A Stop on a finished send does not cancel the next prompt because each `send()` binds its own scope. Releasing a connection clears the session only when that connection is still the slot, under the same lock as the cancel grace. A JSON-RPC response with `error: null` is success. A response `result` of `false`, `0`, `[]`, or an empty string is written unchanged; only a missing result is `{}`. An in-progress `tool_call_update` stays tool activity when it carries content. The prompt wait is 600s of silence, reset when an accepted stdout line arrives. Silence while a permission box is open does not count: the agent is waiting for the user. `send_response` restarts that silence after the answer. If the agent has exited and a child still holds stdout, 2s of silence ends the wait, the tree is killed, and the request fails with "ACP process terminated". Cancel is queued ahead of a kill, and a successful turn does not wait. Binary lookup also searches `/usr/local/bin`, Homebrew, `~/.local/bin`, cargo, npm-global, OpenCode, nvm, and Windows npm. Closing stdout does not unblock `readline`: `BufferedReader.close()` waits on the lock `readline` holds, and a grandchild can keep the pipe open after the direct child exits. `session/new` uses the saved document's directory, or the home directory. A `refusal` stop is an error; a token or turn limit appends a notice to the answer and completes normally so the partial answer is kept. Permission replies are `outcome.selected` plus an `optionId` from the request, or `outcome.cancelled`. A `session/request_permission` with no id is not queued and is not answered. `session/update` is dispatched on `sessionUpdate`: `agent_message_chunk` is assistant text, `agent_thought_chunk` is thinking (not the saved answer), and `tool_call` / `tool_call_update` are tool transcript lines shown as thinking (not stored with the answer). The stored agent answer is the text chunks; a tool line or thinking between two pieces of text leaves a blank line between them. Stop stores that text, not the tool lines. An agent request whose method is not handled is answered with JSON-RPC -32601, including after Stop, so the agent is not left waiting; notifications have no id and get no reply. session/update, notifications/session, agent/update, and notifications/agent are the exception: an id-bearing update is acked with {} while Stop is active for this send, and while Stop is active for this send the payload is not queued. stop() copies the connection and session id under the same _state_lock hold as the in-flight flag and sends session/cancel for that pair after releasing the lock. `initialize` advertises `fs.readTextFile` and `fs.writeTextFile` and sends `clientInfo.version` from the extension version. `session/new` with a missing or blank `sessionId` fails the turn before `session/prompt`. A child that is already dead before `initialize`, or that dies during it, includes the captured stderr tail in the error.

### 4. Chatbot Streaming and Tool Execution (`plugin/chatbot/`)

The core chatbot interaction relies heavily on threads to handle streaming LLM responses and asynchronous tool executions.

*   **`send_handlers.py`:** When a user sends a message, handlers (like `run_agent`, `run_search`, `run_direct_image`) run off the UI thread via `run_in_background` so external APIs do not block LibreOffice. An agent-backend send holds `llm_request_lane` for the turn. While an ACP permission box is open, that hold is paused so chats in other documents can take the lane; after the answer, a dedicated background job retakes the lane and then submits the approval. A newer box cancels an older retake so the lane stays free while that later box is open. An outdated retake stops waiting and its answer is submitted at once. If Stop ends the retake wait, the job returns without submitting because Stop already cancelled the pending request. If the retake times out, the job still submits so an approved turn is not dropped. The same sidebar session stays ordered by the panel busy flag and the ACP `_send_lock`.
*   **`tool_loop.py`:** Manages the ReAct (Reasoning and Acting) loop.
    *   **Threads:** `run_in_background(..., dedicated=True)` for `llm-worker-*`, `llm-worker-final`, and async tools (`tool-async-*`). Those streams can last minutes and must not pin a pool slot.
    *   This architecture allows the UI to stay responsive while the system generates text chunk-by-chunk or waits for API responses.
*   **`web_research_firefox.py`:** Spawns one dedicated daemon reader thread (`run_in_background(..., name="firefox-bidi-reader", dedicated=True)`) per `FirefoxBidiClient` to read WebDriver BiDi responses and correlate command IDs under `_lock` for concurrent deep-research workers.

### 5. Utilities, UI Updates, and Monitoring

Modules that actually share threads or process-wide caches have a **Concurrency:** paragraph in the module docstring: what is shared, who owns it, and what we deliberately do not lock. This section is the map. Pure helpers and UNO-on-main modules have no such paragraph on purpose.

*   **`plugin/framework/async_stream.py`:** `run_async_worker_with_drain` / `run_stream_drain_loop` run streaming work on a background worker (`run_in_background`) and drain the queue on the main thread. The worker is spawned from `on_drain_started` after the drain is armed (event) or after the blocking owner is taken; a missing toolkit does not abort. The worker consumes the stream; the drain applies UI updates. With `AsyncCallback`, each slice handles items already queued and returns to the VCL loop (immediate `addCallback`, or ~100 ms when idle). It must not block in `Queue.get` inside that callback. Idle re-arm does not retry: a failed idle re-arm posts the drain's failure handler unscoped through `main.post` so it ends the drain at the next marshal pump. The blocking `get(0.1)` + `pump_ui_idle` loop remains when no callback can be armed. Idle diagnostics on that blocking path read `MainThread.pending_work_count()` rather than the marshal queue object. Work that used to follow the drain call uses `defer_until_drain_done`. `run_stream_drain_loop` / `acquire_drain_owner("stream")` allow the same name and raise for a different name. `run_async_worker_with_drain` still refuses any current owner before starting the drain. Same-name depth > 1 still skips VCL inside `pump_ui_idle`. Peer execute stays on `drain_owner_scope` plus the idle queue, not a nested `run_async_worker_with_drain`. `run_stream_drain_loop` does not take a UNO context. When the worker queue is a `BatchingStreamQueue`, Stop flushes it the same way the chat tool loop does, so already-produced text is not left until the worker `finally`. Stop also applies CHUNK and THINKING already pulled into the current drain batch, including when Stop is the first item of that batch; other kinds in that tail are not dispatched, except an APPROVAL_REQUIRED event in that tail is set so the worker is not left in wait_for_approval. An ERROR item whose on_error raises is not called again. The drain `get` timeout stays 0.1s. `run_blocking_in_thread` re-raises `queue.Empty` from the worker; only the waiting `get` catches an empty queue, so `pump_idle=False` cannot swallow that exception and block on the next `get`. If `pump_idle` is true and `get_toolkit` fails, the wait polls and drains the marshal queue, and it does not call `processEventsToIdle`. Done callbacks are invoked once: arity comes from the signature, so a `TypeError` inside the body is not a second call. A flush that raises is logged; the error terminal is still queued and the queue `put` wrapper is removed. `release_drain_owner` on an already-idle sentry logs a warning and does not run idle callbacks.
*   **`plugin/main.py`:** Uses `run_in_background` to pre-load icons into the `ImageManager` (`_update_menu_icons`) and dispatch menu updates (`notify_menu_update`) without freezing the startup or dispatch sequence. The `menu:update` subscriber queues `notify_menu_update` with `run_in_background`, the same call `dispatch` uses. `main.call` is the wrong marshal because it runs that function on the main thread. Dead listeners are pruned by `_prune_failed_status_listeners`, which calls `uno_same` on the main thread; `publish` always reaches it through `main.post`. The prune post and the `_update_menu_icons` post pass `bound_scope=None`. `run_in_background` copies the send contextvar, and Stop's `cancel_pending_work` drops an omitted scope. These posts are not send work. `listener.statusChanged` stays on the worker. `run_guarded_ui_command` in [`plugin/framework/main_shared.py`](../../plugin/framework/main_shared.py) owns the uninitialized-thread check for menu dispatch and for `MainBootstrapJob.trigger` (Extend Selection / Edit Selection shortcuts, and LibrePy `XJobExecutor` trigger). It also reports failures of deferral and of the command. It posts the same command body with `main.set_context(ctx)` and non-blocking `main.post(...)` when bootstrap is not complete and `MainThread.on_python_main_thread()` is false, so a PyUNO Dummy thread does not enter `bootstrap_extension` and raise `BOOTSTRAP_OFF_THREAD`. The post goes to LibreOffice's UI (VCL) thread. `main.call` is not used there because a synchronous host dispatch waiting on the UI thread would deadlock. WriterAgent `dispatch_command` bootstraps with the extension context. On desktop termination, `XTerminateListener.notifyTermination` runs registered quit hooks ([`plugin/framework/quit_hooks.py`](../../plugin/framework/quit_hooks.py)) on the UI thread only.
*   **`plugin/mcp_server/tunnel.py`:** Optional public tunnel for MCP access supporting four providers (`cloudflare`, `bore`, `ngrok`, `tailscale`), with state transitions in [`tunnel_state.py`](../../plugin/mcp_server/tunnel_state.py). Uses `AsyncProcess` (`die_with_parent=True`) to parse the public URL from subprocess stdout/stderr, with a `threading.RLock()` around process and state lifecycle; on Linux it forks on the supervisor thread with `PR_SET_PDEATHSIG` armed in `preexec` so orphan binaries die when LibreOffice dies. `binary_available` (provider `--version`, up to 10s) runs **outside** that lock. Settings `config:changed` calls `_sync_tunnel()`, which spawns a dedicated background thread (`mcp-tunnel-sync`) when `main.is_current()` so the probe does not freeze the UI. `HttpServer.stop` closes SSE keepalive sockets tracked on that listener (`server.py`); `shutdown()` alone does not join those request threads.
*   **`plugin/framework/logging.py`:** Spawns a background thread (`_watchdog_loop`) to periodically flush status logs or monitor system health without interrupting document flow. A flush or tick that raises does not end that thread, and `start_watchdog_thread` uses `process_global` so a start failure does not leave the watchdog registered and what is installed once stays installed once. `_show_hung_status` rechecks under `activity_lock` that a phase is still active, no approval prompt is waiting, and elapsed idle time still meets the watchdog threshold before setting the `Hung:` label. Uses `sys._writeragent_logging_shared` keys `init_lock` and `activity_lock` to protect logging state. `init_lock` does not cover `init_config`, `get_config`, excepthook, or `audit_plugin_roots`.
*   **`plugin/framework/worker_pool.py`:** `run_in_background` is the only allowed birthplace for background work (Opengrep `raw-uno-thread-ban`). Short jobs share a daemon pool with a fixed worker count (unbounded submit queue); long-lived or joined work passes `dedicated=True` (details in consolidations §3 below). The caller’s `contextvars` are copied into the worker so a send’s Stop scope is visible to marshal items enqueued from that job. ``join()`` of a pooled future from a pool worker raises immediately instead of deadlocking the two-worker pool. The worker sets a thread-local in ``_DaemonWorkPool._run`` and never clears it. A dedicated thread does not set that flag, including when its name starts with ``wa-bg-``. Self-join checks use `BackgroundHandle.is_current_thread()`; a pooled handle has no thread, so that check is false and the deadlock guard still runs. `BackgroundHandle.join` does not re-raise a worker exception stored on the pooled future, including `SystemExit` and `KeyboardInterrupt`. `KeyboardInterrupt` on the joining thread while it waits still propagates. `name` on a pooled job is the Layer A tag; the thread name stays `wa-bg-N`.
*   **`plugin/framework/worker_pool.py` (`AsyncProcess`):** Standardizes how external processes are started and how their `stdout`, `stderr`, and exit callbacks are handled safely without blocking. Stream and wait threads are dedicated. Each `start()` bumps a generation before it signals a live child. The previous wait thread still logs that child’s exit and does not call `on_exit_cb`. Line assembly scans only the new chunk, keeps the remainder as pieces, and delivers a partial line at 1 MiB so a newline-free stream cannot grow without a bound. Each `start()` gives its wait thread that child and those readers, so a second `start()` cannot make the first wait report the new child's exit. After `process.wait()`, the wait thread joins those readers for at most 1s so a trailing line that had no newline is delivered before the exit callback when the readers finish in time. A grandchild that inherited the pipe never signals EOF; the join stays bounded and `on_exit_cb` still runs. The terminate reaper still joins with a 1s timeout. `terminate` closes stdin and closes a read end only when that stream has no reader thread. That close uses the `Popen` captured at the start of `terminate`, not a later `self.process`. A live reader sees EOF when the child exits. `start` builds `ManagedSubprocess` (`drain_stderr=False`, `log_start_failure=False`, `stdin=DEVNULL`, no `command_wrapper`, register left on), pipes stay binary because the reader decodes UTF-8, and the constructor takes `env` only. Line callbacks split on `\n`, `\r\n`, and a lone `\r` only. A failure while starting those threads kills that child, clears `process`, and re-raises.
*   **`plugin/framework/config.py`:** The write helpers are the only writers of `writeragent.json`. `update_config_mapping(key, fn)` holds `_config_write_lock` (`RLock`) across the read, `fn`, and commit, and forbids secret keys. `save` writes strict JSON (`allow_nan=False`), and GET-path repairs (loading bare `NaN`/`Infinity` constants as `null`, JSON repair, out-of-range coerce, `calc_prompt_max_tokens` upgrade) go through those helpers. A `save` value for `api_keys_by_endpoint` is merged into the map just read under that lock (only the slots in the patch change), so Settings OK does not replace the map with a copy taken outside the lock. When a patch contains secret keys, `save()` acquires `_secret_write_lock`, validates the patch against a snapshot before any keystore calls, resolves OS keystore writes and deletes (`keystore.set_secret` / `delete_secret`) outside `_config_write_lock`, and then commits under `_config_write_lock` (`_secret_write_lock` → `_config_write_lock`). `config:changed` is emitted after all write locks are released for `save`, `update_config_mapping`, and `migrate_secrets_to_keystore` so handlers may `get_config` / `set_config` without nesting under a write. `save` delivers `config:changed` on the UI thread: inline from the UI thread, posted with `bound_scope=None` from any other thread, so subscribers never marshal.
*   **`plugin/framework/event_bus.py`:** Synchronous pub/sub. `emit` copies the subscriber list, then invokes; a `subscribe` that happens during that emit is not in the current fan-out. The subscriber-list lock is an `RLock`. `subscribe`, `unsubscribe`, and `emit` replace the list under that lock, so an in-flight `emit` still runs the handlers it already copied. Dead weak refs are removed on that next locked update, not by a GC callback. There is **no** mutex across callbacks: a lock held while handlers run would deadlock UI vs workers and would serialize concurrent same-name emits that the thread-local re-entrancy guard is designed to **allow**. Snapshotting listeners is **not** UNO safety — handlers still run on the emitter’s thread and must marshal document/UI work as in [UNO thread safety](uno-thread-safety.md). Same-thread nested `config:changed` is dropped separately (thread-local dispatch set; see §12 of that doc). The function uses `process_global` to store the bus on `sys._writeragent_event_bus` if absent and otherwise returns that object. It does not compare class identity and does not replace an existing bus. `subscribe(..., weak=True)` uses `WeakMethod` for Python methods. When `WeakMethod` raises `TypeError` (builtin bound methods, or methods of instances that cannot be weak-referenced), the callback is stored strongly. `weakref.ref` of those callables targets a temporary bound-method object, so an inline subscription disappears on the next garbage collection. Plain functions still use `weakref.ref`, then a strong reference if that fails.

---

## Recent Architecture Consolidations

The threading model has recently been refactored to eliminate duplicate concurrency patterns that had evolved independently. 

### 1. Unified Background Process Monitoring (`AsyncProcess`)
Multiple modules previously spawned `subprocess.Popen` manually and wrapped them in custom `threading.Thread` implementations to monitor stdout/stderr loops. This has been consolidated into an `AsyncProcess` class in `plugin/framework/worker_pool.py`. It delegates spawning to `ManagedSubprocess` and keeps thread-based stream monitoring and exit handling. It provides cleaner process lifecycle monitoring in `plugin/mcp_server/tunnel.py` and other `AsyncProcess` / `start_stderr_drain` call sites. Long-lived children that keep `stderr=PIPE` must drain stderr continuously or redirect it — see [Subprocess IPC Pipe Safety & Deadlock Prevention](#subprocess-ipc-pipe-safety--deadlock-prevention) below.

[`ManagedSubprocess`](../../plugin/framework/managed_subprocess.py) is the shared bottom layer: env merge/scrub, optional `start_new_session`, stderr drain + tail, `kill_process_tree`, registry, and `shutdown_all()`. [`Supervisor`](../../plugin/framework/warm_child.py) / [`WarmChild`](../../plugin/framework/warm_child.py) wrap it for **warm** pickle-stdio workers (one spawner thread, warm registry, idle TTL reaper (which also finishes dead idle children), `supervisor.shutdown_all()` uses `abandon_for_quit`; `retire()` still waits). The module singleton is `process_global("warm_child_supervisor", Supervisor)`; request clocks and spawn ready frames live in [`child_runtime.py`](../../plugin/framework/child_runtime.py) (`Deadline`, `announce_ready`, `error_dict`). Compute pool slots (`BaseProcessWorker`) also spawn through `Supervisor.spawn` on that spawner thread but are **not** in the warm registry — the pool owns idle reaping and quit for those slots. `WarmChild` and `BaseProcessWorker` both subclass `ChildSlot` (`warm_child.py`), which owns the `child` pointer, `_lifecycle_lock`, publish/drop, `end_io`, cleanup on failure and the spawn handshake (`_spawn_child` → `SpawnOutcome`); subclasses add only `_publish_refusal` and their mapping of the outcome to error dicts or logs. Linux tunnel CLIs arm `PDEATHSIG` in `preexec` on that spawner thread (`ManagedSubprocess.start` routes `die_with_parent` there); other `ManagedSubprocess` callers do not. `Supervisor.spawn` waits at most the caller’s `spawn_budget`, or `SPAWN_READY_TIMEOUT_SEC` when there is no deadline; no spawn can be queued after shutdown. Desktop quit is `run_quit_hooks()` only; the listener calls `register_quit_hook_last(supervisor.shutdown_all)` immediately before `run_quit_hooks()` so cooperative hooks from `Module.initialize` (MCP tunnel `stop()`) run before warm-child abandon and one managed sweep. Venv workers and Kokoro use `WarmChild`; `supervisor.shutdown_all` abandons both at quit. Linux children call [`die_with_parent()`](../../plugin/framework/child_runtime.py) from harness scripts. **Registered while running** (`register=True`): ACP, MCP tunnel, local research browser, STT, warm venv/Kokoro children in the supervisor registry, and the one-shot pptx `svg_to_pptx` build (own session, `kill_tree` on Stop, its deadline, or `shutdown_all`). **Not registered:** compute pool slot processes (spawn via supervisor, pool lifecycle), TTS players, Monaco editor, mic recorder, harper-ls (closed by harper.py's own quit hook), one-shot `ManagedSubprocess.run` / `run_with_process_tree` (soffice convert uses tree kill on timeout only for that call). `shutdown_all` calls `kill_tree` then `abandon`; it does not `close()` pipes or wait. The `managed-subprocess-reaper` retries up to five 1s waits, then unregisters stubborn pids into `_reaper_given_up`.

`text=True` opens the three pipes in text mode with `bufsize=1` and no `encoding` or `errors` argument. The default stays binary `bufsize=0` with no `text` argument. `register=False` skips `_register_instance`, so `shutdown_all()` does not signal that child. `log_start_failure=False` still runs the post-`Popen` cleanup, then re-raises the original exception with no `log.exception` and no `RuntimeError` wrap. `stderr_name_with_pid=True` appends `-{pid}` to a custom `stderr_name`. The default name is already `managed-stderr-{pid}`. The venv audio recorder uses those four settings. Its stop path still writes `{"command":"stop"}`, waits out the handoff, then waits 2s, `terminate`s, waits 1s, and only then `kill_process_tree`. It does not call `close()`, `kill_tree()`, or the reaper.

`raw_spawn=True` is a separate `start()` path for short-lived children. It passes `stdin`, `stdout`, `stderr`, `text`, `encoding`, `errors`, `env`, and `cwd` through to `Popen` (`env=None` inherits the parent environment). It does not merge or scrub the environment, set `start_new_session` or Windows creation flags, set `bufsize`, drain stderr, or register the child for `shutdown_all()`. `command_wrapper`, `scrub_env`, `optimize_pipes`, a non-None `base_env`, and stderr-tail settings raise `ValueError` on that path (`drain_stderr=False` does not raise on raw spawn; raw mode never drains). `ManagedSubprocess.run` is `subprocess.run` plus Windows `CREATE_NO_WINDOW` from `get_subprocess_creationflags()`. It does not merge env, start a session, drain stderr, or register. With ``kill_tree=True`` it runs in its own POSIX session, calls ``kill_process_tree`` on timeout, stays unregistered, and is used by the headless soffice legacy-ODF and fidelity PDF converts. Leave the raw_spawn sentence that says raw mode does not set Windows creation flags. TTS playback and one-shot synthesis use `raw_spawn` and return the `Popen`. Stop still closes stdin and SIGKILLs that direct child on Unix (`terminate()` on Windows), then reaps on a dedicated thread (`tts-cleanup`, or `tts-reap` when spawn loses the generation race). Those jobs are not submitted to the shared pool. TTS does not call `close()` or `kill_tree()`.

`drain_stderr`, `register`, and `log_start_failure` default to true (worker spawn). `spawn_editor_process` passes all three false. Stderr stays a pipe and `PersistentEditor.start` starts `start_stderr_drain` (`editor-stderr-drain`) as its only reader (which closes stderr at EOF). `shutdown_all` does not `close()` the Monaco child. A failed `Popen` raises the original `OSError`, so `launch_monaco_editor` still shows the spawn dialog. `PersistentEditor.terminate` (and `_read_loop` when the reader still owns the child on any exit) always calls `kill_process_tree`, including when the leader has already exited, so Qt/WebEngine grandchildren in that session group still die. `wait(timeout=2)` runs only when the leader was alive before that tree kill; on `TimeoutExpired`, the leader is handed to the shared reaper via `ManagedSubprocess.wrap_existing(...).abandon()`. That path then closes only stdin (the pipe reader closes stdout). It does not call `close()` or `kill_tree()`. The UI arms one pooled `webview-probe` background worker and reads the probe cache; the worker calls `probe_webview_import`, which calls `ManagedSubprocess.run` with `capture_output=True`, `text=True`, `timeout=30`, and the dict from `build_editor_child_env`. That static method is `subprocess.run` plus Windows `CREATE_NO_WINDOW` and does not start a session, drain stderr, or register a child.

### 2. Main Thread Execution (`queue_executor.py`)
`mcp_protocol.py` once duplicated its own main-thread wait helper (historically `main_thread.py`). That path is gone: MCP now uses [`plugin/framework/queue_executor.py`](../../plugin/framework/queue_executor.py) (`MainThread`, `main.call`, `main.post`, `main.run`).

### 3. Asynchronous Worker Spawning (`run_in_background`)

Raw `threading.Thread(...).start()` calls lacked standardized exception handling and tagging. All production background work goes through [`plugin/framework/worker_pool.py`](../../plugin/framework/worker_pool.py) `run_in_background`.

#### API

```python
run_in_background(func, *args, name=None, error_callback=None, dedicated=False, **kwargs) -> BackgroundHandle
```

| `dedicated` | Meaning |
|---|---|
| `False` (default) | Queue on the process-wide pool (fixed worker count, unbounded submit queue). Pool threads are always daemon. |
| `True` | Spawn one daemon `threading.Thread`. Use for servers, pipe drains, infinite loops, and **any job another thread will `join()`**. |

`BackgroundHandle` matches `Thread.join` / `Thread.is_alive`. Worker exceptions stay in the log / `error_callback`; `join` does not re-raise (unlike `Future.result()`).

Each job calls `thread_guard.set_background_task(name)` at start and clears it in `finally`, so Layer A reports the **job** (`run_search`), not a reused `wa-bg-3` thread.

#### Pool

CPython `ThreadPoolExecutor` workers are **non-daemon** from 3.9 on and would block soffice exit. The host uses an unbounded stdlib queue plus a fixed set of daemon threads named `wa-bg-0` … (`_DaemonWorkPool`). Load **queues**; it does not spawn extra native threads. The pool is bounded in **worker count**, not queue length.

- Size: [`BACKGROUND_POOL_MAX_WORKERS`](../../plugin/framework/constants.py) (2), overridable with `WRITERAGENT_BG_POOL_WORKERS`.
- Lazy singleton. No `shutdown()` (lifetime = soffice). Bounded worker count with unbounded submit queue.

#### Dedicated vs pooled

**Dedicated** — long-lived or joined:

| Site | Name |
|---|---|
| `plugin/mcp_server/server.py` | `http-server` |
| `plugin/acp/acp_connection.py` | `acp-reader` |
| `plugin/scripting/editor_host.py` | `editor-pipe-reader`, `editor-stderr-drain` |
| `plugin/audio/recorder_service.py` | `audio-rec-stdout-monitor`, `audio-rec-stderr-{pid}` |
| `start_stderr_drain` / `AsyncProcess` | `stderr-drain`, `asyncproc-*` |
| `plugin/framework/logging.py` | `watchdog` |
| `plugin/embeddings/embeddings_periodic.py` | `embeddings_periodic_indexer` |
| `plugin/framework/async_stream.py` | `stream-completion`, `async-worker`, `blocking-thread` |
| `plugin/chatbot/tool_loop.py` | `llm-worker-*`, `llm-worker-final` |
| `plugin/chatbot/tool_loop_actions.py` | `tool-async-*`, `tool-sync-*` |
| `plugin/framework/tool.py` `_execute_with_timeout` | `tool-timeout-*` (caller `join(timeout)`) |
| `plugin/embeddings/search_ui.py` | `warm-venv-worker`, `search-dialog-query`, `search-dialog-rebuild` |
| `plugin/embeddings/embeddings_indexer.py` | `corpus-index-*` |
| `plugin/chatbot/web_research_cache.py` | `web-research-cache-embeddings`, `web-research-cache-embedding-row` |
| `plugin/chatbot/extension_update_check.py` | `extension_update_check_*` |
| `plugin/chatbot/panel_voice.py` | `stt-transcribe` |

**Pooled** (default) — short fire-and-forget: `_update_menu_icons`, `notify_menu_update`, settings probes/fetches, `status-dialog-probe`, `warm-venv-worker` from `plugin/scripting/python_runner_ui.py` and `plugin/scripting/editor_host.py`.

**Not on this pool:** Opengrep-excluded raw threads (`grammar_work_queue.py`, `venv_worker.py` IPC, `harper.py` stdout). Local `ThreadPoolExecutor` in `web_research_deep.py` and jedi (`editor_main.py`) stay local.

Never `join()` a **pooled** job from another **pooled** job (pool-join deadlock). Anything joined with a timeout from a context that might itself be pooled must be dedicated.

`tool-timeout-*` joins with the tool's timeout and then abandons the worker only when the queue is still empty. A result already queued is returned even while that thread is still unwinding. `SystemExit`, `KeyboardInterrupt`, and `GeneratorExit` are queued before the dedicated thread unwinds and come back as `TOOL_WORKER_EXIT`, so the caller does not block on an empty queue. The timeout length is unchanged. A timeout returns `TOOL_TIMEOUT` and does not cancel the send: the drain has to deliver that dict as `TOOL_DONE`. Cancelling `send_cancellation` from inside the tool made the stop checker discard the error and left the turn waiting for `TOOL_DONE`.

#### Startup marshal

`_get_async_callback` must getattr the **unwrapped** UNO context. Creating `AsyncCallback` from a worker is the marshal bootstrap: if Layer A fires while `_init_lock` is held, the UI thread deadlocks in `set_context()`. Violation popups are skipped until the executor is initialized. `_update_menu_icons` uses `main.post` so startup does not block a pool worker on a marshal the UI thread cannot run yet. Details: [uno-thread-safety.md](uno-thread-safety.md).

### 4. Streaming Execution Wrappers
Streaming wrappers such as `_start_tool_calling_async` in tool loop handlers, process reading threads, and asynchronous pipeline streams in `async_stream` have been updated to utilize `run_in_background` to improve event reliability and debug logging.

---

## Main-Thread Event Loop, Drain Ownership & Reentrancy Control

LibreOffice's VCL event loop is single-threaded. Pumping events via `processEventsToIdle()` within an active listener stack can cause re-entry into PyUNO listeners and deadlock. However, chat Send intentionally runs a synchronous drain loop from an action listener that **must** pump VCL so the UI repaints and Stop remains actionable.

To resolve this safely, WriterAgent implements a strict drain ownership model:

```mermaid
flowchart TD
    subgraph owner [DrainOwner active]
        Send[Send / run_stream_drain_loop]
        Pump[pump_ui_idle]
        VCL[processEventsToIdle]
        Q[MainThread work]
        Send --> Pump
        Pump --> Q
        Pump --> VCL
    end

    subgraph nonOwner [Secondary callers]
        Grep[grep progress]
        Harper[harper status]
        Dialogs[dialog pumps]
        Grep -->|no-op VCL when owner active| ProcessEvents[process_events_to_idle]
        Harper --> ProcessEvents
        Dialogs --> ProcessEvents
    end

    NestedSend[Second Send] -->|reject NestedDrainOwnerError while any owner is active| Send
```

### Architectural Invariants

1. **One active stream drain per UI session:** `run_stream_drain_loop` / `acquire_drain_owner("stream")` allow the same name and raise for a different name. The owner is the name plus the acquiring thread; the same name on another thread raises `NestedDrainOwnerError`; a release from another thread logs and does not change depth. `run_async_worker_with_drain` refuses any current owner before spawn. Same-name depth > 1 still skips VCL inside `pump_ui_idle`. Peer execute stays on `drain_owner_scope` plus the idle queue, not a nested `run_async_worker_with_drain`. Idle callbacks never propagate exceptions, including `RecursionError`. A nested notify from a callback coalesces into at most 8 passes and then returns, so `_EventDrain._finish` still runs epilogues.
2. **Approved pump entry points only:**
   - [`pump_ui_idle`](../../plugin/framework/queue_executor.py): Drains the `MainThread` work queue **then** pumps VCL when drain depth is 0 or 1. Depth 1 still pumps for a caller that does not own the drain: the event-driven drain holds the owner between slices, and notebook between-cell Stop (`_pump_between_notebook_cells`) and `run_blocking_in_thread` deliver VCL that way. Depth greater than 1 skips VCL because that same owner is already pumping. `pump_main_thread_work_queue` returns without running callables when `main.is_current()` is false.
   - [`process_events_to_idle`](../../plugin/framework/vcl_pumping.py): Pumps VCL only when permitted (no active owner or called by owner; also no-ops while a WriterAgent pump is on the stack; implemented in `vcl_pumping.py`).
   - [`wait_while_pumping`](../../plugin/framework/vcl_pumping.py): Secondary **wait** loops (Harper READY lint; implemented in `vcl_pumping.py`). On VCL, calls `process_events_to_idle(force=False)` each tick; off-main (Writer `doProofreading` is a `Dummy-*` worker) **posts** PE2I to the main thread with `bound_scope=None` — never pump on the waiter. Repeated ticks coalesce with an unscoped in-flight flag (`_secondary_idle_in_flight`). Unrelated marshal items do not suppress the post. Do not copy a local PE2I `while` into feature modules. Drain-owner waits stay on `pump_ui_idle` / `run_blocking_in_thread`.
   - Direct calls to `toolkit.processEventsToIdle()` outside these helpers are forbidden and enforced via Opengrep rule `raw-process-events-to-idle`.
3. **Secondary pump suppression:** When a drain owner is active, secondary callers (document research grep progress, Harper status pump, dialog probes, `wait_while_pumping`) become no-ops for VCL pumping to prevent double-pumping and listener re-entry.
4. **`main.post` execution behavior:** [`MainThread.post`](../../plugin/framework/queue_executor.py) can execute inline under `Policy.test_inline` or when `AsyncCallback` is unavailable. Do not assume `main.post` strictly defers without an explicit enqueue-only boundary (`force_queue=True`).

---

## Subprocess IPC Pipe Safety & Deadlock Prevention

Long-lived child processes that write to `stderr=PIPE` can fill the OS kernel pipe buffer (~64 KiB default on Linux) while the parent blocks reading `stdout` or waiting for responses, causing a permanent deadlock.

```mermaid
flowchart TD
    subgraph Parent [Host]
        Lock[WarmChild pipe lock serializes writer]
        Out[Stdout protocol reader]
        Err[Stderr continuous drain + bounded tail]
    end
    subgraph Child [Warm worker / ACP / audio]
        In[stdin]
        Sout[stdout]
        Serr[stderr]
    end
    Lock --> In
    Sout --> Out
    Serr --> Err
```

### Architectural Invariants

1. **Continuous stderr drain:** Every long-lived child process spawned with `stderr=PIPE` must have a dedicated continuous drain thread via [`start_stderr_drain`](../../plugin/framework/worker_pool.py) or [`AsyncProcess`](../../plugin/framework/worker_pool.py), or redirect stderr to `DEVNULL` (e.g. [`harper.py`](../../plugin/writer/locale/harper.py) passes `stderr=subprocess.DEVNULL` into `ManagedSubprocess`) or a file. The drain uses `read1` (one raw read). `BufferedReader.read(n)` waits for *n* bytes or EOF, so a short burst stayed invisible until the child exited. The Monaco editor (`spawn_editor_process` with `drain_stderr=False`) keeps `stderr=PIPE` and starts `start_stderr_drain` (`editor-stderr-drain`, bounded `StderrTail`) in `PersistentEditor.start`, so there is still only one reader on that pipe and each child owns its own tail.
2. **Bounded diagnostic tail:** Stderr drains retain a bounded tail so diagnostic output is available on failures without risking unbounded memory growth. The tail always holds the last `max_chars` characters, even when one chunk is longer than the cap. After the child pipe is at EOF, callers read it with `StderrTail.finish_text()` (join, then the tail). Live readers use `text()` and must not join a drain whose pipe is still open.
3. **Pipe buffer capacity:** [`optimize_popen_pipes`](../../plugin/framework/managed_subprocess.py) expands Linux pipe size via `F_SETPIPE_SZ` where available. This reduces pressure but does not eliminate the need for continuous drains.
4. **Bounded stdin writes:** Warm workers (`WarmChild`, including venv and Kokoro) and compute pool slots use `write_packed_frame_with_timeout` under the pipe lock and request deadline where applicable; spawns run on the `Supervisor` spawner thread so Linux `die_with_parent` is safe. A warm child that dies between leases is finished by the next lease or by the supervisor's idle-reaper tick, whichever takes the pipe lock first, for venv (no TTL) and Kokoro alike: its process group is SIGKILLed (to reach any descendants left in it), its pipes are closed, stderr joined and its `managed_subprocess` registry entry removed, and the warm slot stays registered so the next lease respawns it. **`BaseProcessWorker` (compute):** stdin write and stdout read share the request deadline; do not close pipes while a thread is inside a read/write; after `wait(1s)` abandon to the reaper; spawn via `Supervisor.spawn` but not the warm registry (pool idle/quit). **Kokoro (`WarmChild`):** `KokoroProcessPool` owns one `WarmChild` on the `Supervisor` (`idle_ttl_sec=300` by default so the supervisor reaper evicts idle ONNX); `execute()` serializes jobs under `_job_lock`, registers `_on_cancel` on `SendCancellation` to call `WarmChild.kill()`, and runs `WarmChild.request` (`lease` + `framed_request_roundtrip`) sharing the job deadline across stdin write and stdout read; spawn runs on the supervisor spawner thread, and failures kill the child while keeping the slot registered for the next lease (`shutdown()` calls `retire()`). STT (`stt_service._run_cmd`) is a registered, own-session `ManagedSubprocess` with `stdin=DEVNULL`; stdout and stderr are drained on dedicated threads; timeout, sidebar teardown, and `shutdown_all` use `kill_tree` (Stop does not kill STT). Monaco `PersistentEditor.send` uses `write_packed_frame_with_timeout` with `VENV_IPC_WRITE_TIMEOUT_SEC`, and `TimeoutExpired` kills the child and raises `RuntimeError` with no retry. Child→host `write_message` stays unbounded.
5. **Subprocess retry & replay semantics:** Venv / warm-worker turns (today venv manager, migrating to `WarmChild`):
   - One-time retry is permitted **only** for the initial request frame on crash/EOF (`BrokenPipeError`, empty stdout, `OSError`) or initial-write `TimeoutExpired`.
   - `resolve_allowed_tools` and script session resolution (`req.pin or req.session_id`) run before that request frame is written. An exception there returns `WORKER_IPC_ERROR` without killing the worker or retrying. A child frame with id `""` and status `error`, before `exec_started` or a `tool_call` / `llm_request` / `worker_event`, is the harness invalid-pickle reject: the host returns that message and keeps the worker. Any other id mismatch still kills the worker and does not replay.
   - Host **read** timeouts (hung user code or C extensions) terminate without replay so Calc/Writer does not double-wait. A Windows mid-frame stall (`IpcPartialFrameTimeout`, bytes already buffered) is that same no-replay timeout: the child may already have started the script.
   - A `tool_call`, `llm_request`, or `worker_event` marks the turn non-replayable before the handler runs. A raise during that dispatch is not resent, including when `exec_started` never arrived.
   - PPT-Master intermediate turns are non-replayable; write timeouts terminate the worker without replaying the turn because host-side UNO mutations may already have occurred.
   - Replay (one retry per request) is signaled as a `RetryWithNewLease` value from `_execute_ipc_unlocked`; `_run_in_session` loops at most twice. Same rules: replay only before start; no replay after `exec_started`, a tool/llm/worker frame, read timeout, or bad frame. The worker kill belongs to the outcome: `_retry_after_kill` before start, `_fail_no_replay` after; the write helper only raises.
6. **One serialized writer per child:** All stdin writes to a subprocess share the warm-child pipe lock (`WarmChild._io_lock`). Every caller waits up to `_IO_LOCK_ACQUIRE_TIMEOUT_SEC` (600s) via `WarmChild.lease(cancel=, refuse=, poll_sec=)` (`cancel` is checked again before that lease spawns, refuses the publish of a spawn it already started, and a spawn that fails while the lease is cancelled, retired, or shutting down reports that stop instead of the spawn failure); venv passes `_refuse_lease` and `is_cancelled`, and refuses only for the owner thread, or while the holder enters a host callback (tool RPC or the heartbeat callback, set by `PythonWorkerManager.serving_callback` in `_serving_tool_call`), so a host callback that needs the waiting thread cannot sit in `acquire()` forever. That refusal says the worker is busy. The reentry sentence is only for the thread that already holds the pipe. One `lease` call per `_io_session` attempt covers the full wait budget; replay after a spawn failure reuses the same budget (invariant 5). `lease(spawn=False)` (venv `reset_python_session`) yields `CHILD_NOT_RUNNING` instead of starting a child, so Calc OnUnload never spawns or primes on the UNO thread; a venv `WarmChild` is created once under `PythonWorkerManager._warm_lock`.

---

## Test-Writing Guidance

Tests that script a clock must patch the consuming module's `time` name, not `time.monotonic` on the shared module. Leaked daemon pollers or background reapers from earlier tests read the clock too, which can steal values from a globally patched clock sequence.

---

## Deferred Reliability Items

The following reliability features are tracked for future implementation as concrete needs arise:

1. **Transactional UNDO context:** Group multi-step agent document mutations with LibreOffice's `XUndoManager`, building on existing `WriterCompoundUndo` patterns before adding a global transactional guard.
2. **Venv worker supervisor:** Enhanced crash/OOM recovery and stale lock/WAL cleanup in response to worker lifecycle failures.
3. **LLM schema coercion (done):** Centralized validation and coercion of tool arguments across tool boundaries is handled by `coerce_call_args` in [`plugin/framework/tool_schema.py`](../../plugin/framework/tool_schema.py).

---

## Cross-references

- [streaming-and-threading.md](streaming-and-threading.md) — Main chat streaming drain loop, UI events, and Stop/cancellation handling.
- [uno-thread-safety.md](uno-thread-safety.md) — Multi-layer off-main-thread UNO access enforcement (Layers A, B, C).
- [../mcp-protocol.md](../mcp-protocol.md) — MCP HTTP server, concurrency, and per-document mutation gating.

## Open

- `[feature M many]` Group multi-step agent document mutations in one undo context using `XUndoManager`, building on the existing compound-undo helpers. (§ Deferred Reliability Items)
- `[eng M few]` Add enhanced venv worker out-of-memory recovery and stale lock/WAL cleanup (pre-start crash retry and respawn already exist via `PythonWorkerManager._run_in_session` / `WarmChild.lease`, plus Linux systemd-scope OOM isolation in `wrap_worker_command` in `plugin/scripting/venv_worker.py`). (§ Deferred Reliability Items)
