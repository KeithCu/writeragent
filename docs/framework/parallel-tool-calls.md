# Parallel tool calls in the sidebar chat

Research and design notes, 2026-12-14. No code was changed for this document.

**Question.** What would it take for WriterAgent to accept several tool calls in one model turn ("parallel tool calls" in provider terms), run them all, and send every result back in the next request? Assumption: only web research would actually run at the same time; every document edit and every other tool still runs one at a time, in order.

**Short answer.**

1. **Running a batch one call at a time already works.** The tool-loop state machine queues every call from one assistant turn, runs them in order, writes one `tool` row per call, and asks the model again only when the queue is empty. Ids, Stop, Anthropic's one-message rule and Google's index-less stream chunks are all handled, and a mock-LLM UNO test already sends two calls in one turn. The only thing stopping OpenAI-style providers from batching is that the request always says `parallel_tool_calls: false`. Turning batching on is a small change (step 1 below).
2. **Claude already batches today.** The Anthropic shim never sends `disable_parallel_tool_use`, so Claude models can and do return several `tool_use` blocks per turn, and WriterAgent runs them serially. Gemini through its OpenAI-compatible endpoint very likely does too (see the provider table).
3. **Running web research concurrently is a separate, medium-sized change** to the state machine and the effect interpreter. The resources it touches (LLM client, browser, web cache) are already built for concurrent use by Deep Research. The real obstacles are the single inline approval card, interleaved progress text in the sidebar, and one ordering rule around remote MCP results.

## 1. Is the premise right?

Keith's premise: even when calls run serially, letting the model return several calls in one turn is faster than one call per turn, because each extra turn is a full round trip where the model acknowledges one result and then asks for the next.

**Where it holds.**

- Each avoided round is one fewer LLM request. A request re-sends the system prompt, the document snapshot (up to `CHAT_DOCUMENT_CONTEXT_MAX_CHARS`) and the whole history. With prompt caching most of that input is discounted, but every round still pays time to first token, the model's own preamble text ("Now I'll fix the second heading…"), and the network round trip. For a turn of N independent calls, batching saves N−1 of those.
- `chatbot.max_tool_rounds` counts LLM rounds, not tool calls (`plugin/chatbot/tool_loop_state.py:432-446`, default 15 in `plugin/chatbot/module.yaml:12-20`). With batching the same budget covers more work, so long edit sessions hit the "Reached the maximum number of tool rounds" wrap-up less often.
- After a mutating call the document snapshot is refreshed (`tool_loop_state.py:526-528`, `tool_loop_actions.py:1013-1053`) and folded into the **last** tool row of the round (`plugin/chatbot/chat_session.py:194-207`). A batch therefore sends the post-batch document once, instead of a new snapshot after every single edit.

**Where it does not, or only partly.**

- **Direct-Anthropic users already batch** (`plugin/framework/client/anthropic_shim.py` only sets `tool_choice` for `"none"` unless `parallel_tool_calls` is false). OpenRouter-hosted Claude goes through `OpenRouterShim` → `_chat_payload`, so it did not batch until the wire flag and default flipped.
- **Models batch only when they see the calls as independent.** Whether a model returns three `apply_content` calls in one turn depends on the model and the prompt. Anthropic's own guidance is to say so in the system prompt ("Only batch tool calls that are independent of each other"; [Claude docs, parallel tool use](https://platform.claude.com/docs/en/agents-and-tools/tool-use/parallel-tool-use)). Expect the gain to show up mostly on read calls (`get_tree`, `search`, `read_range`) and on clearly separate edits, and to need an eval run to measure.
- **Batched edits are planned against one snapshot.** The second call in a batch was written before the first one ran. Search-based edits (`apply_content` with `target: "search"`) cope well; index-based ones (Writer `paragraph_index`/locators in `plugin/writer/structural.py:314-320`, Calc ranges after a row insert) can drift. Serial execution plus the per-call snapshot refresh means the *tool* sees the live document, but the *arguments* are stale. Section 4.4 covers what to do about it.
- **A failed call does not stop the batch.** A tool error becomes a normal `TOOL_DONE` payload (`tool_loop_actions.py:750-762`) and the next queued call still runs. For independent calls that is right; for an edit that depended on the failed one it is not (section 4.4).

**Concurrency gain for web research.** Web research is the one tool where running calls at the same time changes wall-clock time a lot: a quick research run is a sub-agent with up to `chatbot.max_web_research_steps` (default 10) LLM steps plus page fetches, so it takes tens of seconds to minutes. Two researches in one batch take the sum today and roughly the longer of the two when concurrent. Cost in tokens is the same either way; only latency changes.

## 2. How tool calls work today

### 2.1 Parsing and the assistant message

- Streaming chunks are merged by `accumulate_delta` (`plugin/framework/stream_delta.py`). Entries in `tool_calls` with an `index` merge by `index` and `id` via `_merge_indexed_tool_call` (keeping parallel calls separate even when they share an `index`, and avoiding repeated `id`/`name` concatenation); entries without one (Google's OpenAI-compatible endpoint streams each call whole) merge by `id` or are appended (tested in `tests/framework/test_stream_delta.py`).
- `coalesce_split_tool_calls` (`plugin/framework/stream_delta.py`) folds a nameless "phantom" call (an OpenRouter/gpt-oss stream split) into the previous call. Real parallel calls always carry a name, so this does not merge them.
- Anthropic: `content_block_start` / `input_json_delta` per block index become tool-call deltas (`parse_response_chunk` in `anthropic_shim.py`); sync responses go through `_tool_calls_from_content_blocks` (`anthropic_shim.py`).
- Responses API: `function_call` output items map by `output_index` (`plugin/framework/client/responses_shim.py:401-406`); a reused call id across turns gets a `_dupN` wire id (`responses_shim.py:100-109`).

### 2.2 The state machine

`plugin/chatbot/tool_loop_state.py` is pure; effects run in `plugin/chatbot/tool_loop_actions.py`.

- `STREAM_DONE` with tool calls (`tool_loop_state.py`): missing ids are filled with `call_<uuid4 hex>`, ids already on the session's tool rows are replaced, and blank names become `unnamed_tool` (`with_ids_and_names`), one assistant message with **all** calls is added, each call gets its pre-parsed arguments, and the whole list is appended to `pending_tools`.
- `NEXT_TOOL` (`:423-490`): if `pending_tools` is empty, start the next LLM round (or the final no-tools stream when the round budget is spent). Otherwise pop the **first** pending call and emit one `SpawnToolWorkerEffect`.
- `TOOL_RESULT` (`:492-531`): add one `tool` row with the call id, refresh the document snapshot if the call mutated and succeeded, then `TriggerNextToolEffect`, which queues `NEXT_TOOL`.

So a batch is a queue drained one call at a time. Exactly one tool worker exists at any moment. `docs/chat/responses-api-plan.md:394` already notes this.

### 2.3 Execution and threads

- `_spawn_tool_worker` (`tool_loop_actions.py:1122-1202`) runs every tool, sync or async, on a dedicated `run_in_background` thread and posts `TOOL_DONE` on the turn's queue. Sync UNO work is marshalled to the main thread by `ToolRegistry.execute`; the drain pumps that queue, so the sidebar stays responsive.
- `async_tools` is the set of tool names whose `is_async()` is true (`plugin/chatbot/tool_loop.py:1087-1101`). For those the worker also gets a thinking callback that streams `TOOL_THINKING` into the sidebar (`tool_loop_actions.py:1180-1185`).
- The main loop's own LLM stream holds the global `llm_request_lane` (`tool_loop.py:756`, `plugin/framework/llm_lanes.py:39-81`). Web research sub-agent requests do not take the lane; they go through `request_with_tools` on their own client.

### 2.4 Web research specifically

- Main chat reaches web research through `delegate_to_subagent(domain="web_research")`; `WebResearchTool` itself is `tier = "unlisted"` (`plugin/chatbot/web_research.py:771-793`). The gateway routes it at `plugin/doc/specialized_base.py:433`.
- `DelegateToSubagent.is_async()` is true (`specialized_base.py:401-403`) and `detects_mutation` is false for the read-only domains `document_research`, `mcp`, `web_research` (`specialized_base.py:412-415`, `plugin/doc/specialized_catalog.py:232`).
- Every research run builds its **own** `LlmClient` (`create_smol_model`, `plugin/chatbot/smol_agent.py:427-430`). One `LlmClient` owns one HTTP connection and is not safe on two threads (comment at `web_research.py:690-692`), so per-run clients are what concurrency needs.
- The local browser is a process-wide resource with a refcount built for several concurrent runs (`LocalBrowserRefCount`, `web_research.py:242-343`); the web cache is one SQLite file. Deep Research already runs `chatbot.deep_research_concurrency` (default 2) sub-agents at once against both (`plugin/chatbot/web_research_deep.py:547-640`), so neither is new territory.
- Approval: when `chatbot.prompt_for_web_research` is on, or a remote MCP result was seen earlier in the turn, `build_tool_execute_fn` wires an inline Accept/Change/Reject callback (`tool_loop_actions.py:876-902`). The sidebar has **one** approval slot: a second card supersedes the first and rejects it (`plugin/chatbot/panel_events.py:104-106`), and a reject ends the turn like Stop (`tool_loop_actions.py:701-724`). Deep Research hits the same limit and works around it by approving once up front (`web_research.py:724-731`).

### 2.5 Stop, failures and history

- Stop latches the state machine; `NEXT_TOOL` while stopped exits without spawning (`tool_loop_state.py:424-427`). `turn.close_stopped` adds a cancelled `tool` row for every call that has no result (`_append_cancelled_tool_rows`, `tool_loop_actions.py:643-685`), so a half-run batch still produces valid history. After abort `turn.put` is a no-op, so a late `TOOL_DONE` is dropped.
- A disposed document ends the loop; any other exception becomes an error payload for that call (`tool_loop_actions.py:750-762`).
- Anthropic requires every `tool_result` of one turn in a single user message before any trailing snapshot text blocks; `_append_tool_result` merges consecutive tool rows ahead of trailing snapshots (`anthropic_shim.py`, tests `tests/framework/test_client_llm.py:1425`, `tests/framework/client/test_anthropic_shim.py`).

### 2.6 The wire flag

- `BaseProviderShim._chat_payload` reads `parallel_tool_calls` (default `True`) and sends it when tools are present (`plugin/framework/client/base_provider_shim.py`). Omitting it is unsafe because OpenAI defaults to true.
- `responses_shim.py` does the same for the Responses API (`responses_payload`).
- `parallel_tool_calls` in `plugin/framework/config_schema.py` defaults to `True` and is copied into `get_api_config`; sub-agents follow the same key.

### 2.7 Existing coverage of multi-call turns

- `tests/chatbot/test_mock_llm_sidebar_uno.py:1678` (`test_e21_mixed_parallel_tools`): one turn with `apply_content` and `comment_add`, one of them failing.
- `scripts/mock_llm_server.py:1485-1506`: `parallel` and `style_parallel` scenarios return two calls in one completion.
- Inside sub-agents, smolagents `process_tool_calls` runs several calls from one step serially in request order (see the serial-execution comment in `process_tool_calls`, `plugin/contrib/smolagents/agents.py`). That comment records why: a thread pool there raced `upsert_memory` and tore `USER.md`. It is the concrete reason to keep everything except web research serial.

## 3. Provider differences

| Path in WriterAgent | Multi-call turns today | How to control it | Notes |
|---|---|---|---|
| OpenAI Chat Completions (`base_provider_shim.py`) | Yes (key, default true) | `parallel_tool_calls` (OpenAI default `true`) | Results are `tool` rows matched by `tool_call_id`; order is free. |
| OpenAI Responses (`responses_shim.py`) | Yes (key, default true) | `parallel_tool_calls` | `function_call_output` matched by `call_id`; duplicate ids remapped (`responses_shim.py:100-109`). |
| OpenRouter | Yes (key, default true) | Same field, passed to the upstream provider | Whether the upstream honours it varies by model. |
| xAI Grok (`grok_shim.py` on the base shim) | Yes (key, default true) | `parallel_tool_calls` | OpenAI-compatible. |
| Anthropic (`anthropic_shim.py`) | **Yes**, already | `tool_choice: {"type": "auto", "disable_parallel_tool_use": true}` (inside `tool_choice`, not top level) | All `tool_result` blocks in one user message, before any text; already handled. A call you skip still needs a result, ideally flagged as an error. |
| Google Gemini (`google_shim.py`, OpenAI-compatible endpoint) | Very likely yes | Google's compatibility page documents `tools`/`tool_choice` only, not `parallel_tool_calls` | Calls arrive without `index`; already merged by id. Not verified live for this doc. |
| llama.cpp server | No | `parallel_tool_calls: true` turns it on; llama.cpp's default is off and support depends on the chat template | Single-slot servers serialize concurrent requests (see 4.6). |
| Ollama, LM Studio, other local or OpenAI-compatible hosts | Varies | Flag may be ignored | Template-dependent; WriterAgent's id fill-in (`with_ids_and_names`) covers hosts that omit ids. |

Sources: [Claude docs, parallel tool use](https://platform.claude.com/docs/en/agents-and-tools/tool-use/parallel-tool-use); [Gemini OpenAI compatibility](https://aistudio.google.com/docs/openai); [llama.cpp function calling](https://huggingface.co/OpenTransformer/llama.cpp-prismml/blob/main/docs/function-calling.md).

## 4. What has to change

### 4.1 Wire flag (needed for any OpenAI-style batching)

- Done: read `parallel_tool_calls` in `_chat_payload` and `responses_payload`, sending the field explicitly in both states.
- Done: when `parallel_tool_calls` is false, Anthropic adds `disable_parallel_tool_use: true` inside `tool_choice` (`{"type": "auto", …}`).
- Done (per Keith 2026-12-14): flipped the default to `True`, updated the comment in `config_schema.py`, and regenerated `docs/writeragent-config-schema.md`.
- Sub-agents (`WriterAgentSmolModel.generate` → `request_with_tools`) use the same payload builder and follow the same key. The `sorted(parallel_calls.keys())` id sort in smolagents (`agents.py:1148`) is cosmetic (not a prerequisite for batching): `tool_calls` and `observations` are sorted the same way, and sub-agent memory goes back to the model as text (`memory.py:93-140`) with no ids reaching a provider. Switching it to insertion order stays in step 7.

### 4.2 Execution model: serial by default, concurrent only for web research

Keep `next_state` pure and keep the queue. Generalize "one tool in flight" to "a group in flight":

- **Classify outside the pure function**, the same way `parsed_tool_args` is computed in `_create_event_from_stream_item` (`tool_loop.py:888-901`). Add a parallel list `concurrent_ok: list[bool]`, true only when the call is a web research call (`is_web_research_call`: `delegate_to_subagent` with `domain == "web_research"`, or a by-name `web_research` call).

  Classify via a single helper `is_web_research_call(name, args)` in `plugin/chatbot/tool_loop_actions.py` (shared by `build_tool_execute_fn` and the `STREAM_DONE` classification) rather than adding a `ToolBase` method or widening to `is_async() and not detects_mutation()`. Keeping one owner avoids duplicating the allowlist across `DelegateToSubagent` and `WebResearchTool` and keeps `mcp` and `document_research` serial. Approval and the endpoint cap are applied at each `NEXT_TOOL` dispatch: when `chatbot.prompt_for_web_research` is on or `turn.external_mcp_result_seen` is set, `group_cap` is forced to `1` because the sidebar has one approval slot (`panel_events.py:104-106`), and an earlier `mcp` delegation runs alone and sets `external_mcp_result_seen` (`tool_loop_actions.py:968-969`) before its `TOOL_DONE` queues the next `NEXT_TOOL`.
- **State.** Add `in_flight: int = 0` to `ToolLoopState`.
- **`NEXT_TOOL`.** If `in_flight > 0`, do nothing. Otherwise, if the head of `pending_tools` is concurrent-safe, take the longest run of consecutive concurrent-safe entries (capped, see 4.6) and emit one `SpawnToolWorkerEffect` per entry; set `in_flight` to the group size. A serial head spawns one call with `in_flight = 1`, exactly as today. Only consecutive runs are grouped, so a serial call never starts before the calls listed ahead of it have finished, and never runs beside one.
- **`TOOL_RESULT`.** Add the `tool` row, decrement `in_flight`, and emit `TriggerNextToolEffect` only when it reaches 0.
- **Invariants.** Extend `_transition_invariants` (`tool_loop_state.py:230-249`): `in_flight >= 0`; a stopped state never spawns (already covered by `stopped_effects_exclude_tool_spawns`); more than one spawn in a transition only for concurrent-safe entries.

### 4.3 Result ordering and ids

- Ids stay unique across the session after `with_ids_and_names`, which fills missing or blank ids, deduplicates repeated ids, and avoids ids already on the session's tool rows. Claude and OpenAI document result matching by call id, and Anthropic merges consecutive tool rows regardless of their order, so appending rows **in arrival order** is valid for those providers and is the least code. Gemini's OpenAI-compatible endpoint does not document result ordering in prose, so arrival-order attribution on Gemini is **unverified** and requires a live check.
- If deterministic history matters for evals or tests, buffer results by position and append them in call order when `in_flight` reaches 0. That costs a small dict on the state; I would start without it and add it only if a test or a cache-hit measurement needs it.
- The document snapshot keeps folding into the last tool row of the round (`chat_session.py:194-207`); nothing changes there.

### 4.4 Errors

- **Concurrent group:** each research is independent, so one failure is just its own error row; siblings keep running. A disposed document still raises `ERROR` and ends the loop.
- **Serial batch (applies from step 1, even with no concurrency):** consider "stop the batch at the first failed *mutating* call". The remaining calls get a result row such as `{"status": "error", "code": "SKIPPED_AFTER_FAILURE", "message": "Not run because an earlier call in this batch failed."}` (Anthropic's docs recommend exactly this for skipped calls). Read-only calls can still run. This is optional: measure with the eval first, because some models deliberately batch independent edits and a single bad search string would then cost a round.
- Add one line to the chat system prompt: only batch tool calls that do not depend on each other's results. This is the cheapest guard against stale arguments (section 1).

### 4.5 Cancellation

- All workers in a group share the send's `SendCancellation` (`bound_scope` in `_spawn_tool_worker`), so Stop reaches every one of them, and each research run already checks it between steps.
- Late results after Stop are dropped by `turn.put` after abort, and `_append_cancelled_tool_rows` fills a cancelled row for every call without a result, so a half-finished group leaves valid history. No new code is expected here beyond a test.
- `NEXT_TOOL` while stopped must exit even when `in_flight > 0`; the existing stopped branch runs first, so this already holds.

### 4.6 Limits and shared resources

- **Cap.** Reuse `chatbot.deep_research_concurrency` (default 2, max 5, `module.yaml:160-168`) as the group cap rather than adding a key, and widen its helper text. Remaining calls simply form the next group.
- **Local single-slot servers.** Sub-agent requests do not take `llm_request_lane`, so two concurrent researches against llama.cpp or Ollama queue at the server (and can hit the 120 s `request_timeout` while waiting behind a sibling's long reply). Implemented: `research_group_cap(get_current_endpoint())` at each `NEXT_TOOL` dispatch forces the chat group cap to 1 when the current configured endpoint is local: `is_local_host(...)` accepts its host, the host is a name without a dot, or it ends in a local-network suffix (`_LOCAL_NETWORK_SUFFIXES`: `.lan`, `.home`, `.home.arpa`, `.internal`, `.localdomain`).
- **Browser.** Two runs share one local browser through `LocalBrowserRefCount`; this is the Deep Research path.
- **Rate limits.** Remote providers may return 429 sooner with two sub-agents; the transport's retry budget already handles 429.

### 4.7 Approval

Simplest rule (recommended first): no concurrency when approval would be needed, which is enforced at each `NEXT_TOOL` dispatch (4.2). The calls then run serially, one card at a time, as today.

Later, if users want both: show one card listing every query in the group before spawning it, and pass `approval_callback=None` to the group's workers, as Deep Research does after its preview (`web_research.py:724-731`). That needs a list variant of the inline card in `panel_events.py`, so it is a UI change, not just a loop change.

### 4.8 Streaming and UI

- **Running lines.** `TOOL_RUNNING` emits `[Running delegate (web_research): <task>]` per call (`tool_loop_actions.py:138-146`). For a group, all lines appear at once, which reads fine.
- **Result lines.** Each result line names its domain; it should also show the task preview so two finished researches can be told apart. Results appear as they finish.
- **Thinking text.** Both workers stream `TOOL_THINKING` into the same `current_thinking` buffer (`plugin/framework/async_stream.py:322`), so their text would interleave mid-sentence. Least code: give only the first call of a group the thinking callback, or none of them. Prefixing each chunk with its query is nicer but touches the drain.
- **Status bar.** `status_callback` messages from both runs overwrite each other ("last one wins"). Acceptable; optionally show "Researching 2 topics…".
- **Hang detection.** `UpdateActivityStateEffect` carries one `tool_name`. For a group, pass a combined name (for example `web_research ×2`) so a hung line still says what is running.

### 4.9 History and compaction

Nothing new. The history shape for a group (one assistant message with N calls, N tool rows) is the shape batches already produce today, which compaction, `sanitize_tool_pairs` / `tool_rows_after`, and every shim already accept.

## 5. Tests

Follow `AGENTS.md`: each test must fail if its production line is reverted.

- `tests/chatbot/test_tool_loop_state.py`
  - Batch `[web, web, edit]` with `concurrent_ok = [True, True, False]`: the first `NEXT_TOOL` emits two spawns; the first `TOOL_RESULT` emits no `TriggerNextToolEffect`; the second does; the next `NEXT_TOOL` spawns the edit alone.
  - Batch `[edit, web, web]`: the edit runs alone first; the two researches then run together.
  - Stop with two in flight: `NEXT_TOOL` exits; no spawns.
- `tests/chatbot/test_tool_loop.py` (classification): `web_research` delegation is concurrent-safe; it is not when `prompt_for_web_research` is on, when `external_mcp_result_seen` is set, or when the batch has an `mcp` delegation; `document_research` and `image_generate` are never concurrent-safe.
- `tests/framework/test_client_llm.py` / `tests/framework/client/test_openai_shim.py` / `test_responses_shim.py`: the wire follows the config key in both states (replaces the test at `test_client_llm.py:1881-1890`, which pins the old behaviour). Anthropic adds `disable_parallel_tool_use` only when the key is false.
- UNO (`tests/chatbot/test_mock_llm_sidebar_uno.py`): a mock scenario returning two `web_research` delegations in one completion; assert both results land, the turn finishes, and history has two tool rows with the right ids. Pair it with a slow fake research so the test shows the two overlap through recorded start/end order, not wall-clock time.
- Eval: run `make eval-ab SUITE=writer` and then `SUITE=calc` to measure rounds per task and edit correctness and confirm the default. Side A (`origin/master`) has `parallel_tool_calls` on; for side B, add `"parallel_tool_calls": False` temporarily to the dict returned by `_build_api_config` in `scripts/prompt_optimization/llm_chat_eval.py` so both sides use the same prompt and differ only in the flag (`eval_ab.py` hashes uncommitted `scripts/` changes into side B's result key). Don't commit the temporary line; remove it after the run.

## 6. Plan

| Step | What | Rough size |
|---|---|---|
| 1 (done) | Make `parallel_tool_calls` real: read it in `_chat_payload` and the Responses payload; Anthropic sends `disable_parallel_tool_use` when it is false; fix the config comment; update the shim tests. | ~15 lines + 3–4 tests |
| 2 (code done, eval pending) | Add the "batch only independent calls" line to the chat prompt and flip the default to `True`; run the `eval-ab` comparison in section 5 to confirm rounds drop and correctness holds. | 1–2 lines + an eval run |
| 3 | Optional, from eval results: stop a serial batch at the first failed mutating call, with skipped rows. | ~30 lines in `next_state` + tests |
| 4 (done) | Concurrent web research: `is_web_research_call` / `research_group_cap` in `tool_loop_actions.py`, `STREAM_DONE` classification in `_create_event_from_stream_item`, `in_flight` and `group_cap` in `ToolLoopState`, group spawn in `NEXT_TOOL`, decrement in `TOOL_RESULT`; `group_cap` (from `deep_research_concurrency`, 1 on local endpoints) and the approval fallback to serial (`group_cap=1`) are decided from live settings at each `NEXT_TOOL`. | ~80–120 lines + FSM and classification tests |
| 5 (done) | UI polish for groups: one thinking stream (`stream_thinking` on the first group member), task preview on `web_research` result lines, combined activity name (`<tool> x<N>`). | ~30–50 lines |
| 6 | Optional: a batch approval card so groups can run concurrently with `prompt_for_web_research` on. | UI work in `panel_events.py`, ~100 lines |
| 7 | Optional: let web research sub-agents batch their own `web_search` / `visit_webpage` calls (fix the id sort at `agents.py:1148` first). Concurrency there would need its own design; serial batching alone already saves sub-agent rounds. | Small for serial batching |

Steps 1–2 deliver most of the round-trip saving for OpenAI-style providers with almost no risk, because the serial batch path is already in use by Claude users. Step 4 is where the concurrency win for multiple researches comes from, and it is the only step that changes how the loop schedules work.

## 7. Risks

- **Stale arguments in edit batches** (section 1): mitigated by the prompt line and, if needed, stop-on-failure.
- **Approval bypass** if concurrency were allowed with approval on, or after an MCP result in the same turn: blocked by the dispatch cap in 4.2.
- **Thread-safety regressions** if the concurrent set grows beyond web research: the smolagents `upsert_memory` race (`agents.py:1126-1129`) is the example. Keep the allowlist explicit and per tool.
- **Local model servers** getting two research streams at once: cap to 1 for local endpoints.
