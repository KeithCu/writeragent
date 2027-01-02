# Streaming, Tool Calling, and Request Batching: How the APIs Work

This document explains how OpenAI-compatible chat APIs handle **streaming**, **tool calling**, and **request batching**, and how **reasoning/thinking** appears in streams. It is aimed at developers who need to implement or debug clients (e.g. WriterAgent’s chat sidebar).

References: OpenAI [Streaming](https://platform.openai.com/docs/api-reference/streaming), [Tool calling](https://platform.openai.com/docs/guides/function-calling). Your endpoint may have its own docs for streaming and reasoning tokens.

---

## Table of Contents

1. [Chat completions: streaming (no tools)](#1-chat-completions-streaming-no-tools)
2. [Streaming when tools are in the request](#2-streaming-when-tools-are-in-the-request)
3. [Reasoning / thinking in the stream](#3-reasoning--thinking-in-the-stream)
4. [Summary table](#4-summary-table)
5. [Testing with your endpoint](#5-testing-with-your-endpoint)
6. [Implementation: Streaming deltas](#6-implementation-streaming-deltas)
7. [Event Loop and UI Threading](#7-event-loop-and-ui-threading)
8. [Tool Execution and Queuing](#8-tool-execution-and-queuing)
9. [Producer-Side Batching of Display Text & Global Audit (2026-05)](#9-producer-side-batching-of-display-text--global-audit-2026-05)

---

## 1. Chat completions: streaming (no tools)

**Request:** Same URL, `stream: true`.

**Response:** HTTP body is **Server-Sent Events (SSE)**. Each event is a line starting with `data: `. The payload is JSON. Last event is usually `data: [DONE]`.

**Chunk shape (content-only):**

```json
{
  "id": "chatcmpl-...",
  "choices": [
    {
      "index": 0,
      "delta": { "content": "The ", "role": "assistant" },
      "finish_reason": null
    }
  ]
}
```

Later chunks may have only new content:

```json
{ "choices": [{ "delta": { "content": "capital" }, "finish_reason": null }] }
```

Final chunk:

```json
{ "choices": [{ "delta": {}, "finish_reason": "stop" }] }
```

**Client behavior:**

- Read line by line; skip empty lines and comments (some providers send processing hints).
- If line is `data: [DONE]`, stop.
- Otherwise parse `data: <json>`. From `choices[0].delta` take:
  - `content` — append to the displayed reply.
  - `finish_reason` — when non-null, stream is done (and may be `stop`, `length`, etc.).

The **delta** only contains what **changed** in this chunk; the client accumulates content itself.

---

## 2. Streaming when tools are in the request

When you send `stream: true` **and** `tools` in the request, the API can still return a stream, but the **delta** now includes **partial tool call** data. The client must **accumulate** these deltas into a full message before it can run tools.

**Chunk shape (streaming with tool_calls):**

- Early chunks may contain **reasoning/thinking** (see section 3) and/or **content** deltas.
- Chunks for tool calls look like:

```json
{
  "choices": [{
    "delta": {
      "role": "assistant",
      "content": null,
      "tool_calls": [
        { "index": 0, "id": "call_abc", "type": "function", "function": { "name": "get_weather", "arguments": "" } }
      ]
    },
    "finish_reason": null
  }
}
```

Later chunks add **partial arguments** (only the new fragment):

```json
{
  "choices": [{
    "delta": {
      "tool_calls": [
        { "index": 0, "function": { "arguments": "{\"location\":" } }
      ]
    }
  }
}
```

```json
{
  "choices": [{
    "delta": {
      "tool_calls": [
        { "index": 0, "function": { "arguments": " \"Paris\"}" } }
      ]
    }
  }
}
```

So **one** tool call is spread across **many** chunks. The client must:

- Maintain a buffer per `index` (or `id` when present): `id`, `type`, `function.name`, `function.arguments`.
- For each chunk, **merge** `delta.tool_calls[i]` into the buffer for that index (e.g. append `function.arguments`).
- When the stream ends (`finish_reason` set or `[DONE]`), parse the accumulated `function.arguments` as JSON and run the tools. If `finish_reason` is `"length"` or `"content_filter"` and the last call's arguments are not a complete JSON object, that call is not run and instead returns a `TOOL_CALL_CUT_OFF` error telling the model to split it into smaller calls.

Order of appearance in the stream is typically: optional reasoning deltas, optional content deltas, then tool_calls deltas (often after content/reasoning). The exact order is provider-dependent.

---

## 3. Reasoning / thinking in the stream

Some models send **reasoning** or **thinking** tokens in addition to the main reply. These appear in the **same** SSE stream, in the **delta**.

### 3.1 Provider-style: `reasoning_details`

Some providers use **reasoning_details**. In **streaming** responses, each chunk may contain:

- `choices[0].delta.reasoning_details`: **array** of objects. Each object can be:
  - `type: "reasoning.text"` and `text`: string to show as thinking.
  - `type: "reasoning.summary"` and `summary`: string summary.
  - `type: "reasoning.encrypted"` and `data`: opaque (e.g. redacted).

So the client should:

- For each chunk, read `delta.reasoning_details` (if present).
- For each element, if `type === "reasoning.text"` append `text`; if `type === "reasoning.summary"` append `summary` (or treat similarly).
- Pass that concatenated string to the UI (e.g. “thinking” area or same box as content).

Reasoning chunks often **precede** content chunks; the model “thinks” then “replies”. So in the same stream you may see:

1. Several chunks with only `delta.reasoning_details`.
2. Then chunks with `delta.content`.
3. Optionally chunks with `delta.tool_calls`.

### 3.2 Other providers: `reasoning_content`

Some APIs use a single string field in the delta, e.g. `delta.reasoning_content`. Same idea: if present, append it to the thinking buffer and show it in the UI.

WriterAgent also reads `reasoning`, `thought`, `thinking`, and `reasoning_details` on the delta ([`stream_normalizer.py`](../../plugin/framework/client/stream_normalizer.py)). Provider-specific quirks (Ollama vs LM Studio, `` tags in `content`) are documented in [../chat/llm-hacks.md](../chat/llm-hacks.md) §7—this section is about **reasoning + tools together**.

### 3.3 WriterAgent: one stream, three channels

Main-chat tool loops ([`tool_loop.py`](../../plugin/chatbot/tool_loop.py) → [`LlmClient.request_with_tools`](../../plugin/framework/client/llm_client.py) → [`run_stream_drain_loop`](../../plugin/framework/async_stream.py)) treat each SSE chunk as up to three **independent** paths:

| Delta field | During stream | After stream ends |
|-------------|---------------|-------------------|
| Reasoning / thinking (`reasoning_content`, `reasoning`, `reasoning_details`, …) | `StreamQueueKind.THINKING` → sidebar `[Thinking] …` / ` /thinking` | Consolidated per-block replay on `session.messages` when `PRESERVE_REASONING_IN_SESSION` is true (see §3.4) |
| `content` | `StreamQueueKind.CHUNK` → normal reply text | `session.add_assistant_message(..., content=…)` |
| `tool_calls` (fragments) | No live JSON in sidebar; `accumulate_delta` only | FSM runs tools from merged `tool_calls`; optional **content** parsers if native `tool_calls` missing ([`tool_call_parsers`](../../plugin/contrib/tool_call_parsers/)) |

**Execution rule:** Tools run from accumulated `delta.tool_calls` or parsed **content**, never from reasoning text. That matches OpenAI-compat stacks (e.g. vLLM documents that `reasoning_content` is not fed to the tool-calling parser). If a model puts invocations only in reasoning deltas, the sidebar may show them under `[Thinking]` but they will **not** execute.

**UI ordering:** When thinking and content alternate, the drain loop flushes the other buffer first so display order matches chunk order.

### 3.4 Future considerations (notes)

Items below are **not bugs** in the current split; they are design tradeoffs to revisit if reasoning+tool models become a primary path.

1. **Reasoning round-trip on multi-turn tool loops** — **implemented (session only).**  
   [`stream_normalizer.py`](../../plugin/framework/client/stream_normalizer.py) globals `PRESERVE_REASONING_IN_SESSION` (default true) and `PRESERVE_REASONING_MAX_CHARS` consolidate streaming thinking into **one entry per reasoning block, not one per SSE chunk**, on `session.messages` for the next API request. The `PRESERVE_REASONING_MAX_CHARS` cap applies only to `reasoning` and `reasoning_content` string replay; `reasoning_details` (including signed `reasoning.text`) is passed through whole so cryptographic signatures remain valid on replay. OpenRouter-style replay merges streamed `reasoning_details` fragments per `(type, index)` (keeping each block's type, text or summary, signature, format, and id, plus any `reasoning.encrypted` blobs with opaque `data` echoed as-is) and sorts the resulting entries by `index`. Fragments whose `index` is missing or `null` join adjacent same-type readable blocks on the streaming path only (leaving `reasoning.encrypted`, distinct `id`s, and already-signed blocks separate; sync replies keep unindexed blocks separate). Entries without an integer `index` sort as `0`. For OpenAI Responses, both `parse_responses_chunk` and `parse_responses_sync` number encrypted reasoning items 0..n-1 in output order so the index merge keeps one blob per item, and a sync body's summaries join into one `reasoning.text` at index 0. Provider-specific filtering (e.g. drop stale Gemini encrypted on upstream switch) is **not** implemented yet — see `new_streaming_thinking_meta()` docstring in `stream_normalizer.py`. SQLite history remains text-only. Toggle or cap via those module globals (not Settings yet).

2. **Think tags inside `content`** — **implemented.**  
   Some local providers stream `<think>...</think>` only in `delta.content`, not in `reasoning_*`. `ThinkTagStreamSplitter` in [`stream_normalizer.py`](../../plugin/framework/client/stream_normalizer.py) splits inline `<think>...</think>` tags out of the content stream into thinking segments (see also [../chat/llm-hacks.md](../chat/llm-hacks.md) §7).

3. **Interleaved thinking between tool calls**  
   Newer APIs describe “think → tool → think → tool” inside one assistant turn. Our FSM already supports multiple tool rounds; gap (1) matters if the model expects prior reasoning blocks when continuing after `tool` results.

4. **Tests**  
   [`test_client_llm.py`](../../tests/framework/test_client_llm.py) covers streaming `tool_calls` and content fallback parsers; there is no combined fixture yet for `reasoning_details` + `tool_calls` in one stream.

---

## 4. Summary table

| Mode                   | Request                  | Response   | Content              | Tool calls                        | Reasoning / thinking  |
|------------------------|--------------------------|------------|----------------------|-----------------------------------|------------------------|
| Chat, stream           | `stream: true`           | SSE chunks | `delta.content`      | N/A (no tools)                    | `delta.reasoning_*`    |
| Chat + tools, stream   | `stream: true`, `tools`  | SSE chunks | `delta.content`      | `delta.tool_calls` (accumulate)   | `delta.reasoning_*`    |

\* When the API supports it and the model returns it.

---

## 5. Testing with your endpoint

If you have an API key for your endpoint, you can verify how streaming, tool calls, and reasoning actually behave.

### 5.1 What to test

1. **Streaming without tools**
   - `POST <your-endpoint>/chat/completions`, `stream: true`, no `tools`.
   - Inspect each SSE chunk: `choices[0].delta.content`, `finish_reason`. Confirm content is incremental and `[DONE]` or final chunk ends the stream.

2. **Streaming with a reasoning model**
   - Same URL, `stream: true`, use a model that returns reasoning if your provider supports it. Some providers accept `reasoning: { effort: "low" }` in the body.
   - Inspect chunks for `choices[0].delta.reasoning_details`: you should see arrays of `{ type: "reasoning.text", text: "..." }` (or similar) before or interleaved with `delta.content`.

3. **Streaming with tools**
   - Same URL, `stream: true`, add a minimal `tools` array (e.g. one function) and ask the model to call it.
   - Inspect chunks for `delta.tool_calls`: first chunk(s) may have `id`, `type`, `function.name`, `arguments: ""`; later chunks add fragments to `function.arguments`. Confirm you can concatenate `arguments` and parse as JSON.

4. **Streaming with tools + reasoning**
   - Combine (2) and (3): model that supports reasoning, with tools. You should see reasoning_details chunks, then content and/or tool_calls. Order and exact shape depend on the model; the doc above is the generic pattern.

### 5.2 What you’ll learn

- **Exact chunk order** for your chosen model (reasoning → content → tool_calls, or interleaved).
- **Exact field names** your provider uses (`reasoning_details` vs any variant).
- **Whether** `function.arguments` is split across many small chunks or fewer larger ones (affects accumulation logic).
- **Whether** `finish_reason` is `"tool_calls"` when the model stops to call tools, and what the final chunk looks like.

### 5.3 How to run tests

- **Manual:** Use `curl` or a small script: set `Authorization: Bearer <OPENROUTER_API_KEY>`, `Content-Type: application/json`, body with `model`, `messages`, `stream: true`, and optionally `tools` and `reasoning`. Parse SSE line by line and log each chunk (or key fields).
- **In WriterAgent:** Set your endpoint URL and API key in Settings; use a reasoning model if your endpoint supports it. Observe the sidebar to see when thinking vs content appears.

Once you’ve run these tests, you can document the **actual** chunk shapes and order in this file or in a short “streaming notes” section so the implementation can be aligned with real responses.

### 5.4 Empty final assistant text (tool loop)

If a streamed tool-loop round ends with no `content` and no `tool_calls`, the sidebar shows `[No text from model; any tool changes were still applied.]` followed by `[Debug: round=…, finish_reason=…, content=…, usage=…]` from the accumulated API response ([`format_empty_model_response_debug`](../../plugin/chatbot/tool_loop_actions.py)). A `tool_calls` value that is not a list is reported as `tool_calls=present`. Release builds also emit the same summary at **warning** level in `writeragent_debug.log`.

---

## 6. Implementation: Streaming deltas

We chose the **lightweight, dependency-free** approach:

- We copied **[`accumulate_delta`](https://github.com/openai/openai-python/blob/main/src/openai/lib/streaming/_deltas.py)** from the OpenAI Python SDK into **`plugin/framework/stream_delta.py`**.
- This function handles the complex logic of merging partial tool call arguments (which can be split across many chunks) and concatenating content strings.
- Entries without `index` (Google's OpenAI-compatible Gemini stream) merge with the earlier entry that has the same non-empty `id`, or are appended; `coalesce_split_tool_calls` then re-indexes the calls from 0.
- Indexed `tool_calls` entries (`_merge_indexed_tool_call`) intentionally diverge from the OpenAI SDK because some OpenAI-compatible servers repeat `id` and `name` in every fragment, give parallel calls the same `index`, or start numbering above 0: they match by `index` value (not list position), preferring an entry with the same `id` and otherwise the newest one; a different `id` arriving with a `name` starts a new call; and a repeated `id` or equal `name` is not concatenated.
- logic: `accumulate_delta(snapshot, delta)` -> updates snapshot in place.

The worker starts from `on_drain_started` after the drain is armed; `get_toolkit` may be `None` on the event-driven path.

This avoids adding the heavy `openai` dependency to the LibreOffice extension while ensuring 100% compatibility with OpenAI-style streaming deltas.

Non-streaming JSON (images, speech, and the sync half of `request_with_tools`) goes through `LlmHttpTransport.exchange`, which holds one `RetryBudget` per call (up to three sends, shared 429/503 waits and connection retries). Streaming builds its own `RetryBudget` inside `LlmHttpTransport.stream` and passes it to the caller's `consume` callback; `llm_client` does not construct that budget. Stop inside the transport raises `stopped_error` from `request_controls`; `_run_streaming_loop` catches `STOPPED` once and maps it to finish reason `"stop"`. A `"stop"` finish reason from `consume` (model stop or Stop mid-SSE) passes through unchanged. Reasoning **effort** HTTP 400 fallbacks on that path retry inside the same budget instead of opening a second retry loop. Stop during a 429/503 wait aborts that call. A body that `read()` already returned is not posted again. The stream loop stays separate because it must not retry after tokens have reached the UI.

A retry before any visible token still drops that attempt's snapshot. `on_delta` can record `role`, `usage`, and a buffered `<think` prefix while `emitted_any` is still false (a usage-only chunk and a partial tag never call `on_content`). `accumulate_delta` adds integers and concatenates strings, so the next attempt would double `prompt_tokens` / `completion_tokens` and glue the prefix on twice. `_run_streaming_loop` calls `reset_unemitted_attempt` only in that case. After a token, a thinking delta, or a tool-call byte has been shown, the loop does not retry and does not clear the snapshot.

---

## 7. Event Loop and UI Threading

LibreOffice’s UI (VCL) is single-threaded. To keep the UI responsive during long-running network operations, WriterAgent uses a **flat event loop** architecture on the main thread, combined with worker threads that push messages to a single `queue.Queue`.

**The Architecture:**

1. **Worker Threads (Producers):**
   - The LLM stream (`spawn_llm_worker`) runs on a background thread. It pushes `(StreamQueueKind.CHUNK, text)`, `(StreamQueueKind.THINKING, text)`, `(StreamQueueKind.STREAM_DONE, response)`, or `(StreamQueueKind.ERROR, e)` tuples — the first element must be a `StreamQueueKind` enum member, not a bare string.
   - Long-running network tools (like Web Search or Image Generation) also run on background threads and push `TOOL_THINKING`, `STATUS`, and `TOOL_DONE` on the *same* queue.

2. **Main Thread (Consumer):**
   - When `AsyncCallback` can be armed, [`run_stream_drain_loop`](../../plugin/framework/async_stream.py) takes one ready batch (`get_nowait` only) and **returns to the VCL main loop**. The next slice is `addCallback` if more items are already queued, or a ~100 ms idle re-arm if the queue is empty. Each re-arm queues its own slice; a late idle callback cannot replace a slice already queued. If `addCallback` raises, `_enqueue` removes that slice before the exception propagates, so no orphan slice stays queued. An immediate re-arm failure ends the drain in the slice that armed it. A failed idle re-arm posts the drain's failure handler unscoped through `main.post` (so Stop's `cancel_pending_work` keeps it); it ends the drain with an error outcome and runs its epilogues at the next marshal pump, unless the drain has already ended or re-armed (`_arm_failed` in `async_stream.py` is a no-op then). Nothing retries the arm. `_open_drains` keeps every unfinished drain alive between slices: the idle timer holds only a weak reference, so without it a garbage collection while a second document streams would free the first document's waiting drain and cancel its send. That event-driven slice does **not** call [`pump_ui_idle`](../../plugin/framework/queue_executor.py) / `processEventsToIdle`. That callback is not a send-scoped work item: Stop's `cancel_pending_work` must not drop it.
   - Do not loop on `q.get(timeout=0.1)` inside that callback, and do not call `processEventsToIdle` from the slice. The callback already holds SolarMutex (`VCLXToolkit::processEventsToIdle` takes another guard for the whole call). The idle `get` used to sit in Python with the mutex still held, so a worker GC freeing a PyUNO proxy blocked in the destructor until the callback returned. Returning to the top-level loop drops the mutex. Marshaled UNO still runs: `MainThread`'s own `AsyncCallback` fires once this slice has returned.
   - Without `AsyncCallback` (headless pytest via `set_drain_scheduler_override(lambda: None)`, eval harness, force-marshal) the drain keeps the blocking loop: `q.get(timeout=0.1)`, then [`pump_ui_idle`](../../plugin/framework/queue_executor.py) (one marshal item, then `processEventsToIdle`).
   - **Marshal invariants:** [`MainThread.call`](../../plugin/framework/queue_executor.py) inlines UNO only on Python `MainThread` without a `worker_pool` background tag (`bg_task`); it never relies on `main.is_current()` alone. During an active agent session (`agent_session()`), missing AsyncCallback raises instead of the legacy off-thread fallback. Tool and marshal callbacks must not call `processEventsToIdle()`. Under `Policy.test_inline`, `main.post` inlines; the drain does not re-arm through `post`, or the slice would run on the same stack. Callers that used to run after `run_stream_drain_loop` returns (`abort_turn`, `SEND_COMPLETED`) use `defer_until_drain_done` so they still wait for the terminal slice.
   - If an item is received, it dispatches based on the message type (e.g., appending text, updating status, executing tools).

This flat architecture avoids nested callbacks and makes state transitions explicit.

> [!NOTE]
> **Drain ownership vs listener no-ops:** Chat Send **posts** the drain onto `QueueExecutor` so Send `actionPerformed` can return before `run_stream_drain_loop` starts. Send setup inside `_run_send_drain` (`_do_send_chat_with_tools` up to `_start_tool_calling_async`) has no pump of its own. It does not call `pump_ui_idle` or drain `MainThread` work. The Ask box, Stop label and user row repaint at the sidebar appends (unforced `process_events_to_idle`) or when the drain slice returns to VCL. GTK/VCL does not deliver a second dialog ActionEvent (Stop) while Send’s listener is still on the stack, even if `processEventsToIdle` runs. The **blocking** drain path must keep calling `pump_ui_idle` so the UI repaints and Stop stays actionable; the event-driven path returns to VCL between slices instead. Harmful reentry is a *second* nested drain / raw secondary pump — not “any pump while a listener is on the stack.” Stream SelectAll also calls `restore_query_if_user_still_there()` (`query.setFocus()`); that aborts Stop’s ActionEvent unless `note_user_left_query()` has run (Stop mouseEntered/mousePressed). Do **not** `bind_executor` on the panel queue until `_run_send_drain` is running — Stop’s `cancel_pending_work` would drop the posted closer and leave Send stuck busy. Ownership guards and IPC stderr drains are detailed in [threading.md](threading.md). Off-main-thread UNO is covered separately by [uno-thread-safety.md](uno-thread-safety.md).

### Tool-loop command boundary

The main-chat loop keeps the transition layer pure. Queue items from worker threads are normalized in [`plugin/chatbot/tool_loop.py`](../../plugin/chatbot/tool_loop.py) by `_create_event_from_stream_item()`, then [`plugin/chatbot/tool_loop_state.py`](../../plugin/chatbot/tool_loop_state.py) `next_state()` returns only a new `ToolLoopState` plus effect dataclasses. Control fields (`round_num`, `pending_tools`, `is_stopped`, …) live solely in that frozen state (`sidebar_state.tool_loop`). [`plugin/chatbot/tool_loop_actions.py`](../../plugin/chatbot/tool_loop_actions.py) is the interpreter that executes those effects against the current `TurnController` (queue, document model captured at spawn, client, tool schemas/fn)—not a parallel copy of the FSM counters. This keeps document mutations out of the FSM while preserving the main-thread drain-loop boundary for UNO work. An async tool closes over the execute function, document model, and stop checker from the spawn that started it. A failure is classified with that captured model, so a later send's document cannot turn a disposed-document error into an ordinary tool result. Sync tools close over the same document. ``execute_safe`` reports a disposed document as a ``DOCUMENT_DISPOSED`` dict; the chat executor raises that with the spawn document so the failure path queues ``ERROR`` and the loop ends. ``NEXT_TOOL`` while the FSM is already stopped emits ``ExitLoopEffect`` and does not spawn another LLM or final-stream worker. On `TOOL_RESULT`, a successful call whose tool reports `detects_mutation(arguments)` emits `UpdateDocumentContextEffect`; read-only tools (`web_research`, read-only delegations) do not refresh `[DOCUMENT CONTENT]`.

> [!WARNING]
> **`DrainOutcome` ownership invariant:** `outcome.done` must **only** be written by the drain loop (main thread) when it processes a terminal queue item (`STREAM_DONE`, `ERROR`, or `STOPPED`). The worker thread must never set `outcome.done = True` directly, even in a `finally` block.
>
> **Why this matters:** Setting `outcome.done = True` from the worker thread races with the drain loop's `while not outcome.done` check. A fast-returning worker (common for short LLM responses) can set the flag before the main thread dequeues and processes the `STREAM_DONE` item. The drain loop then exits without ever calling `on_done` — which means cleanup callbacks such as `leaveUndoContext()` are never invoked, leaving LibreOffice's `XUndoManager` with an open, orphaned context. All subsequent text insertions are recorded under that context as `"Insert $1"` and the undo stack is permanently corrupted for that document session.
>
> The worker's `finally` block posts the sentinel `(STREAM_DONE, None)` on a normal return so the drain unblocks. It must not post that sentinel when the wrapper already queued `ERROR`: `on_error` returning `True` keeps the drain alive for a replacement worker, and a trailing `STREAM_DONE` would end that recovery. Terminal puts are counted by `StreamQueue.put` for each subscribed `threading.Event`; overlapping workers on that queue each have their own event; unsubscribe drops only that event. `run_async_worker_with_drain` raises `TypeError` for a plain `queue.Queue`, because it cannot see terminal puts and the wrapper would add a second `STREAM_DONE`. The drain itself sets `outcome.done = True` when it processes a terminal item. An event-driven drain does that on the terminal slice, then runs `defer_until_drain_done` callbacks. `NEXT_TOOL` is not terminal: it notifies `on_stream_done` and keeps the current batch going. A true return is applied only after items already pulled are handled, so a chunk or `STREAM_DONE` behind `NEXT_TOOL` is not discarded. A false return leaves the drain pumping. `run_async_worker_with_drain` returns false for `NEXT_TOOL` so that wrapper does not look like a finished stream.
>
> **Drain-handler exceptions:** If a dispatch handler (chunk/thinking UI) raises inside `_process_batch`, that is an inline `ERROR`: call `on_error` once and end the batch. A fatal result sets `outcome.done = True`. `on_error` returning True leaves `outcome.done` clear for the replacement worker and drops the rest of the batch. Either way, skip the trailing `flush_buffers` — the handler path already flushed, and a second flush that raises would call `on_error` again. An `ERROR` queue item whose `on_error` returns true does the same: it skips the trailing flush, so a true `NEXT_TOOL` return earlier in that batch does not end the recovery. An `ERROR` item whose `on_error` raises is not called again. An invalid queue tag is the same contract. A raising `on_stopped` does not call `on_error`. A stop break skips that trailing flush too, because `_finish_on_stop` already flushed. Stop also applies CHUNK and THINKING already pulled into that batch and not yet handled, including when Stop is the first item; other kinds in the tail are not dispatched, except an `APPROVAL_REQUIRED` event in that tail is set so the worker is not left in `wait_for_approval`. The drain `get` timeout stays 0.1s. The success path still flushes, so a flush that raises is reported once by the outer catch. Do **not** re-queue `(ERROR, payload)` (that used to keep applying later chunks and then run `STREAM_DONE` as success, so `on_error` never ran). Do **not** call `on_stream_done` after the crash (Writer Extend/Edit would both restore and finish; chat would show Error and Ready). `STREAM_DONE` already dequeued into the current `items` list is skipped on the fatal path because `outcome.done` is set — breaking *without* `outcome.done` after that dequeue, and then applying the tail, is what used to finish the failed attempt. A live worker `finally` may still post a later sentinel; a fatal loop has already exited, same as a producer `ERROR`.



## 8. Tool Execution and Queuing

### Overview

When the LLM finishes a stream and requests tools (`"stream_done"`), WriterAgent must execute them. Some tools (like modifying the spreadsheet) must run synchronously on the main thread because LibreOffice UNO calls are not thread-safe. Other tools (like Web Research) must run on a background thread because they do heavy network I/O and would freeze the UI.

### The `next_tool` Queuing System

To handle both sync and async tools without freezing the UI, WriterAgent uses an internal dispatch queue:

1. **Queueing:** When `"stream_done"` is received with `tool_calls`, the calls are classified (each entry carries `concurrent_ok`) and added to `pending_tools`, and a `("next_tool",)` message is pushed onto the queue.
2. **Dispatching:** The main loop picks up `"next_tool"` and keeps pumping through items already pulled. A true callback return does not drop that tail; it is applied only after the batch. A false return leaves the drain running. Before running the state machine, `group_cap` is refreshed from the live approval (`chatbot.prompt_for_web_research` or `external_mcp_result_seen`) and endpoint (`get_current_endpoint()`) settings—1 when approval is needed or the endpoint is local, otherwise `chatbot.deep_research_concurrency`. If `in_flight > 0`, `"next_tool"` does nothing until the running group finishes. Otherwise it pops either the head tool alone, or a consecutive run of `concurrent_ok` web research calls up to `group_cap`, and sets `in_flight` to the group size:
   - **Async Tools (`ASYNC_TOOLS` set):** Spawned on a dedicated thread. The main loop immediately returns to pumping UI events. Only the first call of a concurrent group receives the `TOOL_THINKING` callback so thinking text does not interleave. When a thread finishes, it pushes a `("tool_done", ...)` message to the queue.
   - **Sync Tools (UNO operations):** Also started on a dedicated thread, so the drain can keep pumping Stop. The worker checks the spawn-time stop checker before the call. UNO still runs on the main thread: ``ToolRegistry.execute`` marshals sync tools with ``main.call``, and the drain's ``pump_ui_idle`` runs that work. The worker then pushes `("tool_done", ...)`.
3. **Completion:** When `"tool_done"` is received, the result is saved to the session history in arrival order and `in_flight` is decremented. Another `("next_tool",)` message is pushed only when `in_flight` reaches 0; while siblings remain in flight, the activity phase returns to `tool_execute`.
4. **Next Round:** When `"next_tool"` finds an empty `pending_tools` list, `in_flight == 0`, and the loop is not stopped, all tools are finished. The loop increments the round counter and spawns a new LLM worker to send the results back to the model. If the loop is already stopped, it exits instead of spawning that worker or the final stream.

This keeps document edits and other tools sequential while letting consecutive web research calls overlap without freezing the UI.

Smolagents (`ToolCallingAgent.process_tool_calls`) uses the same rule: multiple `tool_calls` in one assistant turn run **in list order on the current thread**, not a thread pool. Furthermore, tools executed by smol sub-agents run on the LO main / chat drain thread via `SmolToolAdapter` (unless they are async).

### Stop / cancellation


#### Stop semantics: network waits vs document mutations and speech

- **Abort packet/network waits immediately:** When Stop is requested, abort blocking reads, streaming tokens from the LLM, image generation HTTP requests, or subprocess waits right away so the user is not left waiting.
- **Allow in-flight document mutations to land:** If Stop is clicked while inserting a picture, applying an already-received text chunk in Writer, or writing analysis/plots to a Calc sheet, let the document mutation finish. Do not add fragile defensive abort code right before or during document mutations. Chunks already in hand must land in the document cleanly rather than raising exceptions inside `apply_chunk` (which would pop error dialogs and roll back the user's edits).
- **Speech / Voice:** If the user is speaking and clicks Stop, end the recording take and transcribe the audio into the query box. Do **not** abort the transcription, discard the audio, or auto-submit the transcript to the model. The user can review and edit their spoken input before sending.

#### What `scope.cancel()` does

- Sets a **thread-safe** cancelled flag (`scope.is_cancelled()`).
- Calls `stop()` on every **`LlmClient`** registered for that send (closes the persistent HTTP socket so blocking reads fail fast).
- Cancels pending main-thread queue work on every **bound** [`MainThread`](../../plugin/framework/queue_executor.py) (`scope.bind_executor` / `agent_session` binds `main`; the sidebar also binds its panel `queue_executor`). A scope with no binds only latches the flag. Scoped cancel re-inserts other sends' items under `_order_lock` before any new enqueue can pass them, then pokes. Stop before `_run_send_drain` is that window: the panel queue is not bound yet, and wiping `main` would cancel unrelated MCP, grammar, and peer items. An item whose scope is already cancelled is not queued, and its waiter is woken at once. Runs registered agent-backend `stop()` hooks.

#### When `agent_session` cancels (abort vs success)

- **Stop / dispose:** `StopSendEffect` or `disposing()` call `scope.cancel()` while `_do_send` is still inside `agent_session`. The drain exits; `_do_send` returns normally. **`agent_session` must not cancel again** on success (would close finished HTTP and `cancel_pending_work()` unrelated grammar/MCP items).
- **Crash / abort:** An exception propagates out of the `with agent_session()` body. `agent_session` calls `scope.cancel()` once if not already cancelled (closes HTTP, wakes blocked `main.call` waiters).
- **Success:** Normal return (including handled errors that record a send outcome and do not raise). **No cancel.**

On the main thread, the current send context variable does not outlive the callback that set it. `agent_session` sets it for the rest of the callback that opens the session. After that, `send_scope` sets it for each `_EventDrain` slice or arm failure (the scope that was current when the drain started), each `MainThread.process_queue` item (the scope it was queued under), and `start_stt_worker`'s `on_done` (the send's captured scope), and restores the previous value when the callback returns. Drain idle callbacks run under `send_scope(None)`: work they post (the next selection task, a peer kick) must not be bound to the finishing send, or stopping that send would drop it. `pump_vcl_events` clears it with `send_scope(None)` around `toolkit.processEventsToIdle()` so events dispatched inside the pump run outside any send. A worker started with `run_in_background` keeps the copy taken at submit for its whole run.

#### Why the first implementation looked fixed but was not

The initial **`SendCancellation`** change fixed the symptom users noticed on the **main thread** (sidebar buttons and drain loop exit) but **web research and other smolagents sub-agents kept running steps in the background**. That was not a race; the worker thread genuinely still believed the send was active.

Two separate bugs caused that:

1. **Stop checker cleared when the UI “finished”**

   Web research runs in a **background worker** (`run_search` in [`send_handlers.py`](../../plugin/chatbot/send_handlers.py)) while the **main thread** runs `run_stream_drain_loop`. When the user clicked Stop, the drain loop saw `stop_checker()` → true and exited. `_do_send` then returned and the `finally` in [`panel.py`](../../plugin/chatbot/panel.py) set **`_send_cancellation = None`**.

   The worker still used `stop_checker=lambda: self.stop_requested`. After the scope pointer was cleared, `stop_requested` fell back to **`_stop_requested_fallback`**, which was still **False** (only `scope.cancel()` had run—it does not set the fallback unless Stop goes through the panel path). So from step 5 onward the sub-agent’s `SmolAgentExecutor` loop thought nothing was cancelled and kept calling the model.

   **Fix:** on the send thread before starting the worker, use `spawn_scope(host)` and close over it. Do not re-read `panel._send_cancellation` from the worker after the drain exits.

   Re-reading `_send_cancellation` inside the worker body is the same bug one step later. The drain has cleared the field, the next send has stored a new scope, and the late body binds that new scope. The old Stop is missed, and the old worker can cancel the new send. `run_in_background` copies contextvars at submit, so `get_current_send_cancellation()` is the submit-time scope. Do not replace that with a panel read when the job runs.

2. **Sub-agent `LlmClient` never registered for `stop()`**

   Auto-registration used a **`contextvars.ContextVar`** set in `agent_session()` on the **main thread**. Python does **not** copy that context into new `threading.Thread` workers. The web-research worker therefore constructed `LlmClient` with **no scope**, so `scope.cancel()` never called `stop()` on the sub-agent’s connection—HTTP could run to completion for the current step and the agent continued.

   **Fix:** pass **`send_cancellation`** on [`ToolContext`](../../plugin/framework/tool.py) and **`cancellation_scope=...`** into [`LlmClient.__init__`](../../plugin/framework/client/llm_client.py) from [`build_toolcalling_agent`](../../plugin/chatbot/smol_agent.py) / [`web_research.py`](../../plugin/chatbot/web_research.py).

3. **Smolagents only checked stop between full steps**

   [`SmolAgentExecutor`](../../plugin/chatbot/smol_agent.py) used `for step in agent.run(stream=True)`, which calls `next()` on the stream **before** the stop check at the top of the loop body—so one whole step always runs after the previous check. That is acceptable only if (1) and (2) are correct. Additionally, on stop we now call **`agent.interrupt()`** (sets `interrupt_switch` in vendored smolagents) and check stop **before** each `next()`.

#### Correct wiring checklist (for new code)

| Need | Do this |
|------|---------|
| Main-thread drain / streaming | `cancel=self._send_cancellation` on the live panel field (drain thread only). |
| Background worker (web research, LLM stream, async tool) | On the send thread at spawn, before the thread body: `cancel_scope = spawn_scope(host)`. Close over the scope. The worker must not read `host._send_cancellation`. Pass it into `ToolContext(..., send_cancellation=cancel_scope)`. |
| Deep-research pool | On Stop, cancel futures that have not started, then join the pool. Workers return when the stop checker captured with the send is true. A worker stuck in HTTP is joined only up to `_STOP_POOL_JOIN_SEC`. Do not use `with ThreadPoolExecutor` (that joins before Stop can cancel). |
| New `LlmClient` on a worker | `LlmClient(config, ctx, cancellation_scope=ctx.send_cancellation)` (or register manually on the scope). |
| Long-running smol sub-agent | Use [`SmolAgentExecutor`](../../plugin/chatbot/smol_agent.py); do not hand-roll `agent.run` without the same stop/interrupt behavior. |
| UNO + HTTP (document research) | Open/close document on main thread only; run inner smol agent on the **async worker**—never wrap the whole agent in `main.call`. |

Tests: [`tests/framework/test_send_cancellation.py`](../../tests/framework/test_send_cancellation.py) (stable checker after scope cleared, executor abort before next step, abort vs success, bound executors).

#### Related threading rule

Sub-agents must not run long HTTP on the main thread; [`research_delegate_read`](../../plugin/doc/document_research_specialized.py) opens/closes on the main thread only and runs the inner read agent on the async worker.

## 9. Producer-Side Batching of Display Text & Global Audit (2026-05)

> **Scope note (added 2026-05-25):** This section documents the **producer-side 250 ms batching** feature for chat display text (`CHUNK` and `THINKING` items) and, crucially, exactly what was left as deliberate future work under the "global audit" bucket.

### Why producer-side batching was introduced

During streaming (especially the RichTextControl sidebar), the background LLM reader thread (and other producers) were emitting very small `CHUNK` deltas — sometimes a few characters or even single characters at a time — at the natural cadence of the SSE stream (often every 30–80 ms).

Each such item:

1. Crosses the queue boundary.
2. Wakes the main-thread drain loop (`run_stream_drain_loop` in `async_stream.py`).
3. Triggers `apply_chunk_fn` (ultimately `append_text_chunk` or `append_rich_text_with_span`).
4. May cause RichTextControl caret reveal (`reveal_rich_control_caret`) on the formatted sidebar path.

The net visual effect for the user was **micro-stutter** during long assistant answers: the sidebar would repaint/relayout far more often than necessary.

**Design decision (user direction 2026-05-25, refined same day):**

- Do **not** touch the consumer-side drain loop timeout (still `0.1 s`).
- Move batching to the **producer** (network reader thread) with a *hard 250 ms deadline from the first fragment of each burst* (i.e. "send data every 250 ms max, or when done").
  Downstream code receives one larger joined string no later than 250 ms after the first tiny delta of a burst, while still coalescing rapid fragments. A boundary item (STREAM_DONE etc.) forces immediate emission even if the 250 ms window has not yet elapsed.
- This is a pure smoothing / UX win orthogonal to caret-follow on the RichTextControl transcript (`reveal_rich_control_caret`); see [../chat/rich-text-control-sidebar.md](../chat/rich-text-control-sidebar.md).

### The `BatchingStreamQueue` contract (the single source of truth)

See the full class and docstring in [`plugin/framework/stream_batch.py`](../../plugin/framework/stream_batch.py) (`BatchingStreamQueue` and `StreamQueueKind`). `run_async_worker_with_drain` in [`async_stream.py`](../../plugin/framework/async_stream.py) flushes a `BatchingStreamQueue` passed as `q` (its `flush`), so Stop emits text still inside the batcher.

Key guarantees the implementation provides:

- **Simple append only.** Each contiguous CHUNK or THINKING run is a `list[str]`; each `put` appends to the current run or starts a new one.
- **Hard max-latency timer from first fragment ("every 250 ms max, or when done").** The *first* display delta that starts a new burst arms that batcher's reusable timer for exactly `batch_interval` (default 0.25 s) measured from the arrival of that first fragment. One thread serves every burst; a new `threading.Timer` is not started per burst. Subsequent deltas during the same burst are simply appended; they do **not** reset or postpone the deadline. When the timer fires we emit one joined string per contiguous run, in arrival order. This guarantees the consumer sees an update at least every 250 ms even during a very fast continuous stream from the model. No main-thread sleeps. The thread is stopped when the batcher is released.
- **One joined emission per run.** When the timer fires **or** `.flush()` is called, the batcher puts those runs in arrival order (thinking that arrived first is not moved after content), then clears them. Downstream never sees the intermediate fragments. `.seal()` stops the timer and rejects later `put`s but keeps the buffer so Stop's `flush_pending` can emit it once. `.discard()` drops the same buffer without emitting it and stays dropped, so a later `put` cannot arm the timer. Stop aborts the turn, which seals its batcher; a new send and `drop_turn` discard it.
- **Strict flush-before-boundary discipline (the most important rule):**
  Any non-display control item forces an immediate flush of any pending display text **before** the control item is forwarded. That flush and the control `put` share the batcher lock with `seal()` / `discard()`, so a control item cannot land after the batcher has been dropped:
  - `STREAM_DONE`, `FINAL_DONE`, `ERROR`, `STOPPED`
  - `APPROVAL_REQUIRED`
  - `NEXT_TOOL`, `TOOL_DONE`, `TOOL_THINKING`, `TOOL_CALL`, `TOOL_RESULT`
  - `STATUS` (and any other future control kinds)
- Convenience factories: `.content_cb()` and `.thinking_cb()` so old `lambda t: q.put((CHUNK, t))` sites become one-liners with almost no diff.
- The wrapper is transparent for code that still wants the raw `Queue`: `batched.raw` gives the underlying queue; the drain loop and most legacy sites continue to work unchanged.
- `run_async_worker_with_drain` accepts a `StreamQueue` or a `BatchingStreamQueue` over one; for the batcher it flushes on error paths and before the terminal sentinel, then posts the sentinel on the raw queue. `on_done_fn` receives the terminal item; `run_stream_completion_async` takes a zero-argument `on_done_fn`.

### Current implemented scope (what *was* wired in the initial change)

The **primary user-visible chat streaming path** was updated:

- `plugin/chatbot/tool_loop.py`:
  - `_start_tool_calling_async` creates both the raw queue and a `BatchingStreamQueue` wrapper and stores them on the current `TurnController` (`queue` / `batcher`).
  - `spawn_llm_worker` and `spawn_final_stream` accept either a raw `Queue` or a `BatchingStreamQueue`. When the latter is supplied they use the `.content_cb()` / `.thinking_cb()` helpers.
  - `TurnController.put` writes the batcher when one is attached, so a control item flushes pending display text, and the two workers do not call `flush()` before `emit`. Stop still flushes via `flush_pending` / `_flush_active_batcher` because that path does not go through `put`.
- `plugin/framework/stream_batch.py`:
  - The `BatchingStreamQueue` class itself.
- `plugin/framework/async_stream.py`:
  - `run_async_worker_with_drain` was made batcher-aware so any code path that goes through the generic runner automatically gets correct flush-on-boundary + terminal behavior.
- `tests/framework/test_stream_batch.py`:
  - Unit tests covering join-on-flush, auto-flush on boundary, the callback helpers, and simulated timer expiry.
- Documentation:
  - See [../chat/rich-text-control-sidebar.md](../chat/rich-text-control-sidebar.md) for formatted sidebar behavior; producer batching is described in this section.
  - This section (here) is the detailed permanent record.

All of the above passed a full `make test` gate (ty + mypy + pyright + ruff + bandit + pytest + native UNO tests) with zero failures and zero unrelated changes.

### What was deliberately left in the "global audit" bucket (future work)

Per the implementation plan and the final status after the May 2025-25 change, the following items were **explicitly scoped out** of the initial delivery and marked as the "global audit" bucket. They remain open exactly as described in the todo list at the time of the change:

1. **Full audit of every direct `CHUNK` / `THINKING` put site in the entire codebase**
   - Not every background producer was converted.
   - Places that still do raw `q.put((StreamQueueKind.CHUNK, text))` (or the THINKING equivalent) will continue to emit tiny fragments until they are either:
     - Switched to use a `BatchingStreamQueue` wrapper for that send, **or**
     - Wrapped with an ad-hoc flush discipline if they are one-off paths.
   - Recommended search to start the audit:
     ```bash
     rg 'StreamQueueKind\.(CHUNK|THINKING)' --type py
     ```
   - Special attention areas called out in the plan:
     - All paths in `plugin/chatbot/send_handlers.py` (direct web research, librarian mode, image generation results, approval flows, etc.).
     - `plugin/acp/acp_backend.py` and any other ACP / Hermes / CLI agent backends that emit display text.
     - Any "last tiny terminator" or `last_streamed` accumulation patterns (the final `FINAL_DONE` payload must be preceded by a flush of the last real content batch).
     - The rich-text-specific "1 character" + `_tighten_list_indent` path inside `append_rich_text_with_span` / `append_text_chunk` (see `rich_text.py`).

2. **ACP backend and other non-LLM-stream producers**
   - The ACP (Actor Context Protocol) path in `plugin/acp/` can produce `CHUNK` / `THINKING` (and tool-related display items) on its own reader thread.
   - These were left untouched in the initial rollout. They need the same wrapper + flush-before-boundary treatment (or an equivalent local batcher) if we want consistent 250 ms smoothing for Hermes-style agents.

3. **Explicit rerender / clear flush coordination (panel.py)**
   - `rerender_rich_text_session` (the method that does the big `setString('')` + re-HTML pass after streaming finishes) currently benefits *indirectly* because a normal completion always ends with a `STREAM_DONE` / `FINAL_DONE` which the batcher flushes.
   - However, there is no *explicit* hand-off from the per-send batcher to the rerender path. If a future "mid-stream clear" or "switch to librarian mode while a send is still producing" scenario ever appears, the batcher buffer could still hold un-emitted text that would then be lost or appear after the clear.
   - The plan item was: "in `panel.py`, before the `setString('')` in rerender and before the explicit rich-text clear path (~line 1186 at the time), ensure any in-flight producer batcher for the *current* send is flushed (coordinate via the active send scope or a sentinel)."
   - This was left for the global audit.

4. **Streaming fuzz test / frequency assertions (optional but valuable)**
   - The existing streaming fuzz tests exercise the drain loop with many small items.
   - A useful follow-up is to add assertions (or at least logging) that, when the producer is using a `BatchingStreamQueue`, the observed `CHUNK` frequency on the consumer side drops to roughly ≤ 4–5 items per second even for a very chatty model.
   - Not required for correctness, but excellent for regression protection.

5. **Making the batcher the default in more generic helpers**
   - `run_stream_drain_loop` and the various `run_*_async` helpers still accept a raw `queue.Queue`.
   - Some call sites create the queue themselves and could be updated to create a `BatchingStreamQueue` by default (with an opt-out for tests that want exact fragment timing).
   - This is a nice-to-have polish item inside the same audit.

6. **Any other "display text" producers that were added after the initial wiring**
   - Grammar proofreader, realtime status, audio transcription feedback, future specialized tool result renderers, etc.
   - Every new background producer that ever wants to show incremental text to the user should be taught the batcher + flush discipline from day one.

### How to perform (or continue) the global audit

1. Start with the grep above.
2. For each site, answer:
   - Is this inside a send that already has a turn batcher (or equivalent) in scope?
   - If yes, change the put to go through the batcher (or the `.content_cb()`).
   - If no (one-off path, test, or different send lifetime), either create a short-lived `BatchingStreamQueue` around the raw queue for that operation, or at minimum insert an explicit `batcher.flush()` immediately before every control/boundary item.
3. Pay special attention to any place that does a "final tiny chunk" followed immediately by a terminal kind — that tiny chunk must be flushed.
4. After changing a site, add or update a unit test that proves the flush-before-boundary behavior for that path.
5. Update this section and the todo list in the original plan document when a sub-item is completed.

### Cross references

- Implementation: `plugin/framework/stream_batch.py` (`BatchingStreamQueue`, `StreamQueueKind`) and `plugin/framework/async_stream.py` (the `raw` / `flush` unwrap in `run_async_worker_with_drain`)
- Primary wiring: `plugin/chatbot/tool_loop.py` (turn `batcher`, `spawn_llm_worker`, `spawn_final_stream`)
- Tests: `tests/framework/test_stream_batch.py` (producer batcher tests)
- UX context & scroll work: [../chat/rich-text-control-sidebar.md](../chat/rich-text-control-sidebar.md) (`reveal_rich_control_caret`)
- Original plan / todo items: the conversation transcript and the todo list that existed at the moment the change landed (items such as `boundary-flush-audit`, `wire-acp-and-other-backends`, `flush-for-rerender-clear`, etc. were deliberately cancelled / marked "deferred to global audit" rather than completed).

### Status summary (as of the change that added this section)

- **Completed in the initial delivery:** Core class, generic runner support, primary LLM chat path (tool calling + final stream), basic unit tests, documentation hooks.
- **Left open (global audit bucket):** Everything listed in the numbered items 1–6 above.
- The decision to ship the primary-path win + the detailed "what remains" record here, rather than attempting a complete rollout in one PR, was explicit and user-approved.

This section exists so that future developers (or a later focused pass) have a single, authoritative place that explains both the mechanism and the exact remaining surface area.

The section below is the earlier blocking pump (`Queue.get` plus `pump_ui_idle` inside the send). Section 7 is the current event-driven drain: each slice returns to VCL, and the blocking `get` remains only when `AsyncCallback` cannot be armed.

# writeragent2 Threading Bug Fix: Why the "Background Thread" Was Actually Freezing/Crashing the UI

You noticed that [writeragent2](file:///home/keithcu/Desktop/Python/writeragent/writeragent2) already contained a `threading.Thread` call in [panel_factory.py](file:///home/keithcu/Desktop/Python/writeragent/writeragent2/plugin/chatbot/panel_factory.py) with the comment `Run in background thread to avoid UI freeze`. It's understandable to wonder why we needed to introduce a complex queuing system if the work was already happening off the main thread.

The short answer is: **the previous implementation threw everything onto a raw background worker, causing illegal, non-thread-safe modifications to LibreOffice's VCL (Visual Components Library) and UNO services, which frequently results in deadlocks (hard freezes) and memory corruption (segfaults/crashes).**

Here is a detailed breakdown of the original bug and how our new architecture fixes it safely.

---

## The Original Implementation (The Bug)

In [writeragent2/plugin/chatbot/panel_factory.py](file:///home/keithcu/Desktop/Python/writeragent/writeragent2/plugin/chatbot/panel_factory.py), clicking "Send" fired [actionPerformed](file:///home/keithcu/Desktop/Python/writeragent/plugin/chat_panel.py#1108-1113) on the main LibreOffice UI thread. The original code immediately delegated all work to a background thread like this:

```python
# The Old Way
def actionPerformed(self, evt):
    def _worker():
        # Executes EVERYTHING on a background thread
        self._listener.send(...)
    threading.Thread(target=_worker, daemon=True).start()
```

While this appears to free up the main thread, the problem lies in what `_listener.send(...)` was actually doing on that background thread:

1. **Network I/O:** Calling `provider.stream(...)` (Perfectly fine for a background thread).
2. **UI Updates:** Triggering callbacks like `self.on_append_response` which executed `response_ctrl.getModel().Text += text` directly on VCL components (Illegal on a background thread).
3. **Synchronous UNO Tool Execution:** Executing `adapter.execute_tool(...)`, which performed arbitrary UNO callbacks to read or modify the document model (Highly unstable/illegal on a background thread).

### Why LibreOffice Freaks Out
LibreOffice's VCL is strictly **single-threaded**. Only the main thread is allowed to safely manipulate the UI or alter the active document state. When a background thread attempts to mutate the document or append text to the chat window, it causes race conditions inside LibreOffice's internal C++ state.
The VCL often "catches" these illegal crosses and attempts to wait on a lock, resulting in a **deadlock**. The main thread is stuck waiting for something the background thread messed up, and the GUI freezes completely—meaning the background thread caused the exact UI freeze it was supposedly trying to prevent!

---

## The Fix: The Flat Event Loop Architecture

To solve this we implemented the **Flat Event Loop** pattern, which properly separates duties.

Instead of throwing the entire process on a background thread, the main thread maintains control, but we offload only the safe, slow pieces. To do this, we updated [panel_factory.py](file:///home/keithcu/Desktop/Python/writeragent/writeragent2/plugin/chatbot/panel_factory.py) to stop launching its own thread, and execute [_do_send()](file:///home/keithcu/Desktop/Python/writeragent/plugin/chat_panel.py#296-617) directly on the Main Thread.

### How [_do_send()](file:///home/keithcu/Desktop/Python/writeragent/plugin/chat_panel.py#296-617) Works Now
Inside [panel.py](file:///home/keithcu/Desktop/Python/writeragent/plugin/chat_panel.py), the [_do_send()](file:///home/keithcu/Desktop/Python/writeragent/plugin/chat_panel.py#296-617) establishes a cross-thread `queue.Queue()`.

1. **The Network Worker:**
   We launch a `def worker()` background thread whose *only* job is connecting to the API and fetching chunks via [chat_event_stream](file:///home/keithcu/Desktop/Python/writeragent/writeragent2/plugin/chatbot/streaming.py#21-114). It pushes UI updates and Tool requests into the queue as standard Python objects. It touches zero UNO objects.

2. **The Main Thread Pumping Loop:**
   The [_do_send()](file:///home/keithcu/Desktop/Python/writeragent/plugin/chat_panel.py#296-617) method acts as a message loop **on the main thread**:
   ```python
   while not self.stop_requested:
       # Wait max 100ms for network/tool results
       item = q.get(timeout=0.1)

       # Update UI / execute Sync Tools safely on the MAIN thread
       if kind == "event":
           self.on_append_response(item)

       # Vital step: marshal queued UNO work, then repaint / process user clicks
       pump_ui_idle(toolkit)
   ```

Because we are doing `q.get(timeout=0.1)` followed by `pump_ui_idle(toolkit)`, the loop yields control back to the UI ~10 times a second **and** runs `main.call` / `main.post` callbacks posted by tool workers (e.g. web research locale detection, or a sync tool marshaled off the drain). **The UI stays smooth and responsive.** The UNO body of a sync tool still runs on the main thread for that marshal; Stop is processed on the drain before the next model round.

### The `next_tool` Queuing System
The final piece of the puzzle handles slow external tools (like Web Research or Image Generation).
If we executed [`web_research`](../../plugin/chatbot/web_research.py) on the main thread, the `processEventsToIdle` loop would halt until the search returned, freezing the UI again.

Our solution is the `next_tool` dispatcher:
- When a tool is popped from the queue, we check `if name in ASYNC_TOOLS`.
- **Sync Tools (UNO calls):** Started on a dedicated worker (`tool-sync-*`) so the drain can pump. UNO is marshaled back to the main thread, which avoids VCL crashes.
- **Async Tools (Network/OS calls):** A dedicated thread (`tool-async-*`) executes the tool, pushing a `tool_done` result back onto the queue when finished. The main event loop keeps ticking and pumping the UI while it waits.

## Summary

The original [writeragent2](file:///home/keithcu/Desktop/Python/writeragent/writeragent2) attempted to dodge UI freezes by forcing the entire program state onto a background thread, which ironically caused deadlocks and crashes because LibreOffice does not allow cross-thread UI/Document manipulation.

Our new architecture keeps the orchestration safely on the main thread while using threading purely for I/O and explicitly pumping LibreOffice events (`processEventsToIdle`). This guarantees a perfectly responsive sidebar without compromising application stability.

## Open

- `[eng M few]` Finish the producer-batching audit by routing every remaining raw `CHUNK` / `THINKING` put through a `BatchingStreamQueue` or an explicit flush before control items, starting with the ACP backend. (§ What was deliberately left in the "global audit" bucket)
- [x] `[eng S many]` Flush the active send's batcher before the rich-text rerender or clear path in `panel.py` so un-emitted text is not lost. (§ What was deliberately left in the "global audit" bucket) (Fixed: Clear and session swaps call `abort_turn`, which seals the pending batch; the tail is refused because Clear replaced the list or the session changed, and a normal rerender runs after the terminal flush.)
- `[eng S few]` Add a streaming test asserting that consumer-side `CHUNK` frequency stays near four to five per second with a batching producer. (§ What was deliberately left in the "global audit" bucket)
- `[eng S few]` Make the batcher the default in the generic `run_*_async` helpers, with an opt-out for tests that need exact fragment timing. (§ What was deliberately left in the "global audit" bucket)
- `[fidelity S few]` Add provider-specific filtering of replayed reasoning, such as dropping stale Gemini encrypted blocks after an upstream switch. (§ 3.4 Future considerations (notes))
- `[eng S few]` Add a combined stream test fixture for `reasoning_details` plus `tool_calls`. (§ 3.4 Future considerations (notes))
- `[eng S few]` Expose the reasoning-preservation toggle and cap in Settings instead of module globals. (§ 3.4 Future considerations (notes))
