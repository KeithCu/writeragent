# Smolagents vs main chat: tooling, HTTP policy, and reuse

This document is for maintainers who already understand OpenAI-style chat completions, tool schemas, and basic LibreOffice extension threading. It explains why WriterAgent has **two agent stacks** (main chat vs smolagents), where the code lives, and how we keep the codebase **small**: **maximal reuse below the HTTP “wire” policy**, **minimal branching**, and **no second parallel HTTP stack**.

---

## 1. Design principle: small code, reuse under the wire

**Goal:** As little code as possible, as robust as possible.

| Layer | Approach |
|-------|----------|
| **HTTP wire policy** | Main chat and smol both send OpenAI **`tools`** when tools are available. Smol also keeps the ReAct prompt tool list. This preserves the historical LocalAI-compatible request shape; avoid config matrices. |
| **Everything below that** | **Unify aggressively**: same **`LlmClient`**, same **`ToolBase`**, same registry execution semantics, shared **`WriterAgentSmolModel`** → `request_with_tools`, shared **`build_toolcalling_agent`**, **`to_smol_inputs` / `SmolToolAdapter`**. Fix bugs once. |

**Do not** “unify” by adding capability detection, automatic retries that toggle wire tools, or observability layers **unless** a concrete bug forces it—those paths **grow** the codebase and the test surface.

---

## 2. Terminology

| Term | Meaning in WriterAgent |
|------|-------------------------|
| **Wire tools** | The JSON `tools` array in the HTTP body. The server may return `tool_calls`. |
| **Smol ReAct tools** | Tool definitions in the smol system prompt (`__TOOLS_LIST__` / ReAct). WriterAgent also sends smol's generated OpenAI schemas on the wire for compatibility with the historical request shape. |
| **Main chat tool loop** | Streaming + FSM (`tool_loop`, `tool_loop_state`), OpenAI-shaped history (`assistant` / `tool` / `tool_call_id`). |
| **Smolagents runtime** | Vendored `ToolCallingAgent` + ReAct steps (`ActionStep`, `ToolCall`, `FinalAnswerStep`). Librarian + specialized delegation. |
| **Client-side parsing** | Plain-text responses: `LlmClient` + parsers; smol may also parse `Action:` / JSON in **content**. Native `tool_calls` still flow through `ChatMessage.from_dict` when present. |

Smol still **runs tools** via adapters and ReAct parsing; sending OpenAI schemas on the wire helps some backends choose their tool-call/parser path.

---

## 3. Problem statement

WriterAgent must support:

1. **Providers** that handle OpenAI **`tools`** on the wire well.
2. **Local inference** that often **errors** when `tools` enables constrained paths or interacts badly with leaked template tokens (HTTP 500, parse failures).
3. **Smolagents** prompts built for **text-first** tool invocation; wire `tool_calls` are optional extras after `LlmClient`.

Merging the **two runtimes** (ReAct vs chat FSM) would change prompts, stops, and transcripts. **Merging execution and HTTP client code** does not.

---

## 4. Current architecture

```mermaid
flowchart TB
  subgraph registry [ToolRegistry_and_ToolBase]
    TB[ToolBase.parameters_JSON_Schema]
  end
  subgraph mainPath [Main_chat]
    SCHEMA[OpenAI_schemas]
    TL[tool_loop_FSM]
    LLM1[LlmClient_tools_on_wire]
  end
  subgraph smolPath [Smolagents]
    ADAPT[SmolToolAdapter_to_smol_inputs]
    FACT[build_toolcalling_agent]
    WSM[WriterAgentSmolModel]
    LLM2[LlmClient_tools_on_wire]
    TCA[ToolCallingAgent_ReAct]
  end
  subgraph shared [Shared]
    LC[LlmClient_shims_strip_pace_parse]
  end
  TB --> SCHEMA
  TB --> ADAPT
  SCHEMA --> TL
  TL --> LLM1
  ADAPT --> FACT
  FACT --> WSM
  WSM --> LLM2
  LLM1 --> LC
  LLM2 --> LC
  FACT --> TCA
```

- **Main chat:** registry schemas → wire `tools` → `tool_calls` → `ToolRegistry.execute` → history. Several calls in one turn go on `pending_tools` and run **one at a time**, except consecutive web research calls, which run together up to `chatbot.deep_research_concurrency` (1 on a local endpoint, and serial whenever web research approval could be needed).
- **Smol:** `ToolBase` → `SmolToolAdapter` → `WriterAgentToolCallingAgent` → **`WriterAgentSmolModel`** → `request_with_tools(..., tools=completion_kwargs.get("tools"))` → `ChatMessage.from_dict` → smol steps. The model may still emit several `tool_calls` in one step; **`process_tool_calls` runs them serially on the current thread** (no `ThreadPoolExecutor`). Overlapping upserts used to tear `USER.md`. When a multi-call turn fails (a call raises, or two finish calls), earlier results, the failed call, and the calls that did not run stay in step memory via `ToolCallingAgent`, which delegates, web research, and PPT-Master share. `process_tool_calls` also shares `is_cut_off_tool_args` with the main chat loop so a last tool call cut off by `length` or `content_filter` fails with `TOOL_CALL_CUT_OFF` instead of running with incomplete arguments (sub-agents parse arguments with `strict=False` first, so a complete last call with literal newlines in its strings still runs there), and it gives a blank, non-string, or repeated call id a new UUID so both calls in one reply still run, then records successful turns in request order. `ToolCallingAgent.execute_tool_call` and `call_tool_unvalidated` share `refuse_leftover_json_tool_arguments`, which refuses a leftover JSON object or array string, including one with leading whitespace, so a cut-off argument is not run as a single tool input or written into the document; the finish tool refuses only a leftover JSON object, so a plain answer that starts with `[` is still returned. For a reply with no native tool calls that is cut off by `length` (or non-empty `content_filter`), `_step_stream` refuses `<tool_call>` markup so the model can retry and returns other partial text without a finish tool call; `_handle_max_steps_reached` records the wrap-up message on the final step, and web research returns cut-off prose (including a cut-off deep-research synthesis) with an incomplete note and `cacheable: False` while returning `WEB_RESEARCH_TRUNCATED` for blank or `<tool_call>` replies. `SmolToolAdapter.forward` runs `prepare_tool_call` (same schema filter, coercion, and `validate()` as `ToolRegistry.execute`) and `WriterAgentToolCallingAgent` skips smolagents' own validator for adapters, so sub-agents get identical coercion and `VALIDATION_ERROR` payloads. When `ToolContext.read_only_target` is true it still returns `READ_ONLY_TARGET` for tools where `detects_mutation()` is true, the same refusal as the registry. `tool_supports_document` stays registry-only.

**Shared:** [`LlmClient`](../../plugin/framework/client/llm_client.py) only—no duplicate strip/shim/parser logic in smol-specific files.

---

## 5. Code map

| Concern | Location |
|---------|-----------|
| Smol wire policy **send generated schemas** | [`plugin/chatbot/smol_agent.py`](../../plugin/chatbot/smol_agent.py) — `WriterAgentSmolModel.generate` |
| Smol agent construction | [`plugin/chatbot/smol_agent.py`](../../plugin/chatbot/smol_agent.py) — `build_toolcalling_agent` |
| Shared build-and-execute runner | [`plugin/chatbot/smol_agent.py`](../../plugin/chatbot/smol_agent.py) — `run_inner_tool_agent` (used by specialized gateway, the two inner agents, and `run_smol_side_turn`; web research and PPT-Master do not use the helper) |
| Librarian, brainstorming, writing plan, deep research turns | [`plugin/chatbot/smol_agent.py`](../../plugin/chatbot/smol_agent.py) — `run_smol_side_turn` (librarian passes `tool_call_handler` so `memory_upsert` can write the chat line; PPT-Master stays on `run_ppt_master_venv_turn`) |
| Smol few-shot examples (Action/Observation) | [`plugin/chatbot/smol_examples.py`](../../plugin/chatbot/smol_examples.py) — edit in place |
| `ToolBase` → smol `inputs` | [`plugin/chatbot/smol_agent.py`](../../plugin/chatbot/smol_agent.py) — `to_smol_inputs` / `SmolToolAdapter` |
| Sub-agent runner error boundary | [`plugin/chatbot/sub_agent_tools.py`](../../plugin/chatbot/sub_agent_tools.py) — `SubAgentSessionToolBase.execute` |
| Librarian | [`plugin/chatbot/librarian.py`](../../plugin/chatbot/librarian.py) |
| Specialized delegation | [`plugin/doc/specialized_base.py`](../../plugin/doc/specialized_base.py) |
| Main chat loop | [`plugin/chatbot/tool_loop.py`](../../plugin/chatbot/tool_loop.py), [`tool_loop_state.py`](../../plugin/chatbot/tool_loop_state.py) |
| HTTP client | [`plugin/framework/client/llm_client.py`](../../plugin/framework/client/llm_client.py) |
| Orientation | [`AGENTS.md`](../../AGENTS.md) Quick orientation; invariants on Smol HTTP |

Tests: [`tests/chatbot/test_smol_agent.py`](../../tests/chatbot/test_smol_agent.py), [`tests/doc/test_specialized_delegation_threading.py`](../../tests/doc/test_specialized_delegation_threading.py).

---

## 6. Why smol sends wire tools

This restores the request shape that worked in earlier WriterAgent builds:

- Smol prompts still carry tool definitions for ReAct parsing.
- The same tool schemas are also sent in the OpenAI-compatible request body.
- Some LocalAI/Harmony-style backends appear to select a safer parser path when OpenAI **`tools`** are present.

Keep this centralized in **`WriterAgentSmolModel`**. Do not add user-facing toggles unless a concrete backend requires it and tests pin the behavior.

---

## 7. Few-shot example blocks

The shared ReAct **system template** lives in [`toolcalling_agent_prompts.py`](../../plugin/contrib/smolagents/toolcalling_agent_prompts.py). **Action/Observation demos** are selected by [`get_examples_block()`](../../plugin/chatbot/smol_examples.py):

| Key | Block | Finish tool in example |
|-----|--------|-------------------------|
| `librarian` | `LIBRARIAN_EXAMPLES` in `smol_examples.py` | `reply_to_user` |
| `web_research` | `WEB_RESEARCH_EXAMPLES` in `smol_examples.py` | `final_answer` |
| `ppt-master` | `PPT_MASTER_EXAMPLES` in `smol_examples.py` | `ppt_master_finished` |
| `writer:python`, `calc:python`, `draw:python`, … | `PYTHON_SPECIALIZED_EXAMPLES` | **`workflow_finished`** (after `python_run_script`) |
| `writer:images`, `calc:images`, `draw:images`, … | `IMAGES_SPECIALIZED_EXAMPLES` | **`workflow_finished`** (after `image_generate` with `source_image='selection'` for edits) |
| Any other (`writer:shapes`, `document_research:calc`, …) | `DELEGATE_GENERIC_EXAMPLES_BLOCK` | **`workflow_finished`** |

The delegate block uses a neutral `example_tool` placeholder (not a real tool name) solely to teach the ReAct JSON Action/Observation format and `workflow_finished`. The real task is the manager’s user message; domain behavior is in `instructions=` and `__TOOLS_LIST__`. The venv PPT-Master agent passes `get_examples_block("ppt-master")` as `system_prompt_examples` so it does not fall through to the web-research demo.

`ToolCallingAgent.initialize_system_prompt` substitutes the `__FINAL_ANSWER_TOOL__` marker in the template and default examples block with `final_answer_tool_name`.

---

## 8. What is already unified (keep it that way)

- Single smol HTTP entry: **`WriterAgentSmolModel`** only. PPT-Master's venv **`HostRpcModel`** converts `tool-call` / `tool-response` roles with the same `get_clean_message_list` / `tool_role_conversions` path before `rpc_llm`.
- Shared **`build_toolcalling_agent`**, **`run_inner_tool_agent`**, **`to_smol_inputs`**, **`SmolToolAdapter`**, **`InnerCallRecorder`** (records inner calls for `apply_inner_outcome`). `run_inner_tool_agent` is the shared build-and-execute used by the specialized gateway, the two inner agents, and `run_smol_side_turn` (which librarian, brainstorming, writing plan, and deep research share). Web research and PPT-Master do not use the helper.
- No second copy of **`LlmClient`** behavior inside librarian/specialized.
- `build_toolcalling_agent` and `_run_web_agent` pass `logger=StepConsoleLogger()` (`plugin/chatbot/smol_agent.py`). It prints the task and each step to stdout at INFO, and every line goes through `redact_log_text`, the same masking as the debug-log `RedactingFormatter`. `log_task` and `log_error` redact before bracket escaping. PPT-Master `run_turn` in `plugin/ppt_master/venv/runner.py` still passes `LogLevel.OFF`.
- `SmolAgentExecutor` treats a failed last request at the step limit as an error result. `provide_final_answer` still returns that provider error as wrap-up text; the executor raises it so web research, librarian, and deep research do not show it as the answer or cache it. Document delegations, the Python-domain loop and `research_delegate_read` turn this error back into an unfinished run, so edits, tool errors and peer notes are still reported. PPT-Master `run_turn` returns the same wrap-up failure as `status: error` instead of `ok`.

Do **not** merge **`tool_loop`** with **`ToolCallingAgent`** without a product decision—that duplicates **transcript semantics**, not HTTP reuse.

---

## 9. What stays separate (two idioms, shared plumbing)

| Separate | Because |
|----------|---------|
| Transcript shape | OpenAI multi-turn vs ReAct steps |
| Streaming / FSM | Chat drain + sidebar state vs sub-agent `run()` |
| Final-answer tools | `reply_to_user` (sticky modes: leave via flags `switch_to_document_mode` / `brainstorming_finished` / `writing_plan_finished`), `workflow_finished` |
| Threading | `SmolToolAdapter` marshals all synchronous tools (`execute` / `execute_safe`) to the main thread by default |

---

## 10. Wire tools for smol

Shipped behavior: **`WriterAgentSmolModel`** passes **`completion_kwargs.get("tools")`** into **`LlmClient.request_with_tools`**. There is no JSON toggle; this is source-level policy.

---

## 11. Anti-patterns

- Second smol HTTP path bypassing **`WriterAgentSmolModel`**.
- Adding a user config flag or second HTTP path for smol wire tools before a concrete backend requires it.
- Duplicating strip/parse/shim logic outside **`LlmClient`**.
- Large “unification roadmaps” before a concrete need—prefer **delete duplication** and **one** wire policy in source.

---

## 12. Summary

- **Small:** **`WriterAgentSmolModel`** owns one smol HTTP policy; one **`LlmClient`**, shared adapters/factory, no parallel HTTP implementations.
- **Robust:** preserves the known-good LocalAI request shape while keeping smol's ReAct parser.
- **Reuse:** maximal **below** the wire policy.

---

## 13. Chat and orchestration tool names

Chat-mode and orchestration tools use the `<domain>_<verb>[_<object>]` naming convention:

- **Specialized gateway:** `delegate_to_subagent`
- **Python / domain delegation:** `python_run_script`, `python_delegate_domains`
- **Finish:** `workflow_finished`; `ppt_master_finished`, which ends a PPT-Master session when its call succeeds in a turn that did not fail. Text in other tools' results does not end it.
- **Peer orchestration:** `peer_send_work`, `peer_send_result`
- **Document research:** `research_list_nearby_files`, `research_grep_nearby_files`, `research_search_nearby_files`, `research_delegate_read`
- **Sidebar modes:** `brainstorming_search_web`, `brainstorming_save_design_spec`, `writing_plan_search_web`, `writing_plan_write_section`, `deep_research_search_web`

The `specialized_control` session entry tools (`brainstorming_session`, `deep_research_session`, `writing_plan_session`, `ppt_master_session`, `librarian_onboarding`) keep their names because they are invoked by the host and never exposed to an LLM. `reply_to_user` keeps its name for now, and the ppt-master tools keep theirs because the vendored `plugin/contrib/ppt_master/skill/SKILL.md` names them.

---

## References

- [`AGENTS.md`](../../AGENTS.md)
- [`sidebar-implementation.md`](sidebar-implementation.md)
- [`../framework/streaming-and-threading.md`](../framework/streaming-and-threading.md)

## Open

- `[eng S few]` Delegation wording: align `"Normal toolset restored."` `[2599]`; `ppt_master_finished` takes `message` while `reply_to_user` leads with `answer` `[2654]`.
- `[eng S few]` `run_smol_side_turn` always uses `reply_to_user`, while the generic delegate examples show `workflow_finished`; the shared block could use `__FINAL_ANSWER_TOOL__` `[3685]`.
- `[eng S few]` `plugin/ppt_master/venv/runner.py` `ReplyToUserTool` only accepts `message`, while smolagents calls `reply_to_user` with `answer`; accept `answer` or alias it (`FU-AGENT-OBS-4` row 2483).
