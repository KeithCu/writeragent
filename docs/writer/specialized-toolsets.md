# Writer specialized toolsets (nested delegation)

This document describes **why** Writer exposes many UNO-backed tools through a **two-level** model (main chat + domain-scoped sub-agent), **how** that is implemented in code, and the **API design philosophies** (Fine-grained vs. Fat APIs) driving these decisions.

---

## 1. Problem and goals

### 1.1 Why this feature exists

Writer documents support a large surface area in LibreOffice UNO: tables, styles, text frames, drawing shapes, embedded OLE objects, fields, indexes (TOC, bibliographies), bookmarks, charts, **track changes** (record/review markup), and more. Each area has many service names, properties, and multi-step workflows (DevGuide "create table in five steps," field masters + dependents + refresh, etc.).

If **every** tool were advertised to the primary chat model on every turn:

- **Context cost** grows quickly (dozens of long JSON schemas).
- **Decision quality** drops: the model must choose among unrelated tools (e.g. `create_table` vs `index_update_all`).
- **Strict JSON-schema providers** (e.g. some Gemini/OpenRouter paths) are harder to satisfy when schemas proliferate.

The design goal is **progressive disclosure**: keep a **small, stable default tool list** for routine chat and document editing, while still allowing **full access** to deep Writer operations when the user or model explicitly enters a **domain**.

### 1.2 Two Perspectives on API Design

Another way to solve the tool proliferation problem is through API design. There are two primary perspectives on how to structure the tools exposed to the LLM:

**Perspective A: Fine-Grained (Skinny) APIs**
Create highly specific, narrowly-scoped tools for each operation. 
Examples: `create_footnote`, `edit_footnote`, `delete_footnote`, `create_rectangle`, `create_ellipse`.

- **Pros:** Simpler parameter schemas per tool, easier to map directly to underlying UNO DevGuide steps, less confusing validation logic per tool. LLMs often perform better with explicit constraints.
- **Cons:** Exploding tool counts. Even with nested delegation, a single domain like "Shapes" could end up with a dozen individual tools (`create_rectangle`, `create_ellipse`, `create_line`, `create_text_shape`, etc.).

**Perspective B: Fat APIs**
Combine related operations into broader, multi-purpose "fat" tools. 
Examples: `manage_footnotes(action, ...)` or `create_shape(shape_type="rectangle", ...)` or `insert_element(type="footnote", text="...")`

- **Pros:** Drastically reduces the total number of tools, limiting context size. A polymorphic schema allows more capabilities to remain in the main chat prompt, potentially eliminating the need for the sub-agent delegation pattern.
- **Cons:** The parameter schemas become extremely large and complex (e.g., union types or deeply nested generic objects). LibreOffice operations are highly disparate, making a unified underlying Python handler harder to write compared to pure RPC bindings, and LLMs may struggle to reliably structure the union parameters correctly.

#### Detailed Comparison 1: What the two APIs would look like (Footnotes)

**Skinny API (Granular Approach):**

```json
// Tool 1: create_footnote
{
  "name": "create_footnote",
  "parameters": {
    "text": {"type": "string", "description": "The content of the footnote"}
  }
}

// Tool 2: edit_footnote
{
  "name": "edit_footnote",
  "parameters": {
    "footnote_index": {"type": "integer"},
    "new_text": {"type": "string"}
  }
}

// Tool 3: delete_footnote
{
  "name": "delete_footnote",
  "parameters": {
    "footnote_index": {"type": "integer"}
  }
}
```

**Fat API (Polymorphic Approach):**

```json
// Single Tool: manage_footnotes
{
  "name": "manage_footnotes",
  "parameters": {
    "action": {"type": "string", "enum": ["create", "edit", "delete"]},
    "footnote_index": {"type": "integer", "description": "Required for edit/delete"},
    "text": {"type": "string", "description": "Required for create/edit"}
  }
}
```

#### Detailed Comparison 2: What the two APIs would look like (Shapes)

LibreOffice provides numerous drawing shapes through the generic UNO `com.sun.star.drawing.Shape` interface, but instances are created using specific service names (e.g., `RectangleShape`, `EllipseShape`, `LineShape`, `TextShape`).

**Skinny API (Granular Approach):**

```json
// Tool 1: create_rectangle
{
  "name": "create_rectangle",
  "parameters": {
    "x": {"type": "integer"},
    "y": {"type": "integer"},
    "width": {"type": "integer"},
    "height": {"type": "integer"},
    "bg_color": {"type": "string", "description": "e.g., 'red' or '#FF0000'"}
  }
}

// Tool 2: create_ellipse
// (Similar schema to create_rectangle)

// Tool 3: create_text_shape
{
  "name": "create_text_shape",
  "parameters": {
    "x": {"type": "integer"},
    "y": {"type": "integer"},
    "width": {"type": "integer"},
    "height": {"type": "integer"},
    "text": {"type": "string"}
  }
}
```

**Fat API (Polymorphic Approach):**
*(Note: Production shapes use medium-fat `shape_upsert` with `action` create/edit, not a separate `create_shape`.)*

```json
// Single Tool: shape_upsert (create branch; edit uses index + properties)
{
  "name": "shape_upsert",
  "parameters": {
    "shape_type": {"type": "string", "enum": ["rectangle", "ellipse", "text", "line"]},
    "x": {"type": "integer"},
    "y": {"type": "integer"},
    "width": {"type": "integer"},
    "height": {"type": "integer"},
    "text": {"type": "string", "description": "Initial text (optional, applicable to text shapes)"},
    "bg_color": {"type": "string", "description": "Background color (optional)"}
  }
}
```

**Ultra-Fat API (Single `manage_shapes` Tool):**

```json
{
  "name": "manage_shapes",
  "parameters": {
    "action": {"type": "string", "enum": ["create", "edit", "delete"]},
    "index": {"type": "integer", "description": "Target shape (for edit/delete)"},
    "shape_type": {"type": "string", "enum": ["rectangle", "ellipse", "text", "line"], "description": "Required for create"},
    "geometry": {
      "type": "object", 
      "properties": {"x": {"type": "integer"}, "y": {"type": "integer"}, "width": {"type": "integer"}, "height": {"type": "integer"}}
    },
    ...
  }
}
```

While the "Fat API" approach drastically reduces tool count and could potentially eliminate the need for nested sub-agents, we currently use the "Fine-Grained + Nested Delegation" approach for most domains because LibreOffice UNO bindings map better to explicit discrete steps, and many LLMs perform better with simpler parameter shapes than with highly polymorphic schemas. However, domains like `shapes` and `charts` employ a "medium-fat" API (`shape_upsert`; `chart_upsert` shares the full property set while `chart_list`, `chart_get_info`, and `chart_delete` stay skinny) to balance practical usability with LLM schema robustness. Core tools use `verb_noun` (`comment_add`, `image_get`); specialized tools use `domain_verb` across all apps — for example `shape_upsert`, `shape_delete`, `shape_get_summary`, `shape_connect`, `shape_group`, and chart tools `chart_list`, `chart_get_info`, `chart_upsert`, `chart_delete`. No tool-name aliases.

### 1.3 What "success" looks like under the Delegation model

- The **main** sidebar chat sees **core**-tier tools (default main list) plus the **gateway** `delegate_to_subagent`, not the full set of table/style/chart/… tools.
- When the model (or product logic) calls the gateway with a **domain** and **task**, the system dynamically grants access to that domain's focused toolset.
- **MCP** and **direct `execute(tool_name, …)`** remain able to run any registered tool by name (registry does not block execution by tier).
- **Tests** can enumerate specialized tools with `exclude_tiers=()` when registration needs to be asserted.

### 1.4 Sub-Agent Delegation for Specialized Workflows

The `delegate_to_subagent` tool uses sub-agent delegation:

- The gateway tool launches a **short-lived sub-agent** (via `smolagents`) in a background thread.
- This sub-agent receives the user's task description and has access *only* to the specialized domain tools (and `workflow_finished` as its final-answer tool).
- The main chat model is blocked, waiting for the sub-agent to finish and return its final answer.

#### Result contract

The outcome of sub-agent delegation is evaluated by `apply_inner_outcome` (shared between the gateway and Python inner-domain loops) into a structured payload:

- **`status: "ok"`**: The run ended with an accepted `workflow_finished` call.
  - `answer` is always text: `workflow_finished` turns a JSON object, list, number, or boolean from the inner model into JSON text, and `null` becomes empty (`""`). The wire schema still asks for a string.
  - May include `recovered_tool_errors`: a list of error messages from earlier tool attempts that were subsequently resolved by a later successful call of the same tool (including retries with corrected arguments). A failed `peer_send_work` is also listed here, instead of failing the delegation, when a later `research_delegate_read` returned `status: "ok"` and the run ended with an accepted `workflow_finished`. Both rules match on tool names only and do not compare target documents, so `ok` does not prove that every document named in a failed call was handled.
- **`status: "incomplete"`, `code: "SPECIALIZED_WORKFLOW_INCOMPLETE"`**: The sub-agent returned without an accepted `workflow_finished` (for example it ran out of steps, including after a finish call that was rejected because its turn failed).
- **`status: "error"`, `code: "SPECIALIZED_TOOL_ERROR"`**: One or more domain tools encountered errors that were never resolved as described above. A call that never started (for example, the main thread stayed busy past the marshal timeout) or a call skipped because its turn had already failed (except `workflow_finished`) also counts as a failed call.
  - Carries `tool_errors`: a list of structured entries in call order, each with `tool`, `message`, and (when present and non-empty on the tool result) `code`.
- **`edits`** (on `ok`, `incomplete`, or `error` for editing domains, including stop or crash errors): a dict mapping each mutating tool's name to its count of non-error calls (a failed nested delegation that carries its own non-empty `edits` counts once, under the delegate tool's name; `{}` when none succeeded; absent on read-only domains). Because it counts successful calls of editing tools rather than confirmed document changes, an ok call that made no change (for example a zero `replaced_count`) still counts, and a non-empty `edits` alongside `status: "error"` or `"incomplete"` means part of the task was applied.
- **`note`** (on `ok`, `incomplete`, or `error`, including stop or crash errors): set to `"No document-editing tool ran during this delegation; the document is unchanged by it."` when an editing domain ran no `mutating` tool at all (e.g. read-only tools only, finish only, or stopped/errored before any edit). Note: tool mutation is based on the tool's declared `detects_mutation()` capability; a mutating tool that returns without changes counts as an editing attempt, whereas a call that never started does not.
- `tool_errors` and `domains` are absent on stop or crash errors, and both `edits` and `tool_errors` stay absent on the `web_research` and `vision` shortcuts.
- Every delegation payload except a stop or crash error carries `domains` (the gateway's one domain as a one-element list; the python loop's requested list), built by `start_inner_payload`. Per-domain loop prompt sentences (footnotes, charts) come from `loop_hint` in `specialized_catalog.py` and are the same text in the gateway, the python inner loop, and MCP `tool_find`.
- For `domain="shapes"` gateway delegations, every payload (`ok`, `incomplete`, `error`, including a stopped run) carries `shapes_created`, `connectors_created`, `shapes_changed`, and `shapes_deleted`, plus `pages`, `created_names`/`changed_names` (non-empty names only, capped at 40) and `warnings` when non-empty. These are read from the inner shape tools' own results (`summarize_shape_calls`). The python `python_delegate_domains` path does not report them.

---

## 2. Architecture overview

```mermaid
flowchart LR
  subgraph main [Main chat LLM]
    M[Messages plus compact tool list]
  end
  subgraph gateway [Gateway tool]
    D[delegate_to_subagent]
  end
  subgraph sub [Specialized sub-agent]
    T[Domain tools only]
    F[workflow_finished]
  end
  M --> D
  D --> T
  T --> F
```



1. **Tier filtering** on `ToolRegistry.get_tools` / `get_schemas` hides `specialized` and `specialized_control` from the default lists used by chat and MCP `tools/list`. The registry accepts an `active_domain` parameter that bypasses this exclusion when a sub-agent runs a specialized domain.
2. **Domain bases** (`ToolWriterTableBase`, …) set `tier = "specialized"` and a `specialized_domain` string.
3. **Delegation** collects tools where `isinstance(t, ToolWriterSpecialBase) and t.specialized_domain == domain`, wraps them for smolagents, and runs a bounded `ToolCallingAgent` loop in a **background thread** (`is_async()` on the gateway).

---

## 3. Implementation reference

### 3.1 Registry: default exclusion of specialized tiers

**File:** [`plugin/framework/tool.py`](../../plugin/framework/tool.py)

- Constants: `_DEFAULT_EXCLUDE_TIERS = frozenset({"specialized", "specialized_control", "mcp", "unlisted"})`.
- `get_tools(..., exclude_tiers=...)`:
  - If `exclude_tiers` is omitted (sentinel), those tiers are **filtered out**.
  - Pass `exclude_tiers=()` (empty) to **include all** tiers (used when building the sub-agent tool list).

`get_schemas` forwards `**kwargs` to `get_tools`. Chat uses the default exclusion; MCP passes an explicit set (see below).

When `active_domain` is set, the list is that domain's specialized tools, `workflow_finished`, and any names in those tools' `required_core_tools` whose tier is `core` or `specialized`. A specialized name pulls that one tool from another domain; the rest of that domain stays hidden. `specialized_control` is not pulled this way. The page domain lists `style_list` and `style_clone` so a page sub-agent can list page styles and clone one without switching to the styles domain.

**Call sites (default listing):**

- Chat: [`plugin/chatbot/tool_loop_actions.py`](../../plugin/chatbot/tool_loop_actions.py) (`openai_tool_schemas`) — `get_schemas("openai", …)` (no `exclude_tiers` → default exclusion of `specialized`, `specialized_control`, `mcp`, **and** `unlisted`).
- MCP: [`plugin/mcp_server/mcp_protocol.py`](../../plugin/mcp_server/mcp_protocol.py) — `get_schemas("mcp", …, exclude_tiers=…)` excludes `specialized`, `specialized_control`, `chat`, and `unlisted` (`specialized` is included in `direct_flat`); **does not** exclude `tier="mcp"` helpers (`document_list_open`; `tool_find` is name-gated to `direct_discovery`). See [Sidebar chat core vs MCP core](../mcp-protocol.md#sidebar-chat-core-vs-mcp-core-writer).

**Execution:** `ToolRegistry.execute` is unchanged; any registered name can still be invoked if the caller passes it.

### 3.2 Gateway: delegate to sub-agent

**File:** [`plugin/doc/specialized_base.py`](../../plugin/doc/specialized_base.py)

- Tool name: `delegate_to_subagent`.
- Parameters: `domain` (sorted enum read from `get_specialized_domain_catalog` on each call), `task` (natural language; detailed rules may be ~2K–8K). Sidebar chat shows a 120-char preview (`_truncate_delegate_task` in [`tool_loop_actions.py`](../../plugin/chatbot/tool_loop_actions.py)); the specialized agent receives the **full** `task`.
- `tier = "core"`, `long_running = True`, `is_async()` → **True** so the sidebar drain loop is not blocked.
- Tool gathering:
  - `registry.get_tools(filter_doc_type=False, exclude_tiers=())` — **all** tiers, no doc filter (needed so specialized tools are discoverable server-side).
  - Filter to `ToolWriterSpecialBase` with matching `specialized_domain`, plus `workflow_finished`.
- It uses `ToolCallingAgent` + `WriterAgentSmolModel` to execute the task autonomously.
- **Anchor rule:** The sub-agent instructions include `DELEGATE_ANCHOR_RULE`: for edit tasks, specialists report locations (TOC entry text, heading, cell range, Draw page and shape name) and counts rather than pasting rows, values, or hyperlinks back into chat; for read requests, they return what the user asked for.
- **Review rules:** Writer sub-agents (every `delegate_to_subagent` domain and the python domain's inner agent) get review-mode rules through `sub_agent_review_rules`: non-editing domains in `WRITER_SHORT_REVIEW_DOMAINS` (`bookmarks`, `document_research`, `mcp`, `structural`, `web_research`) get `WRITER_REVIEW_MODES_SHORT`, while `tracking`, editing domains, and mixed lists get `WRITER_REVIEW_MODES_RULES`. Calc and Draw get none.
- **Sub-agent UNO threading:** the gateway runs on a background worker (`is_async()`). Before the smol loop starts, UNO scaffolding (`ToolRegistry.get_tools(doc=…)`, shapes canvas context, document-research open-doc list, embeddings index wakeup) is marshalled via `main.call` in [`plugin/doc/specialized_base.py`](../../plugin/doc/specialized_base.py). `ToolContext.active_page_index` via `DrawBridge` is marshalled in [`plugin/chatbot/tool_loop_actions.py`](../../plugin/chatbot/tool_loop_actions.py) `build_tool_execute_fn` (same hop is required for Draw/Impress async gateways). Sync domain tools are wrapped with `SmolToolAdapter` so each tool call marshals to the main thread by default; async tools must marshal UNO internally (e.g. `image_generate`, `research_delegate_read`). See [../framework/uno-thread-safety.md](../framework/uno-thread-safety.md).

### 3.3 System prompt guidance

**File:** `[plugin/framework/prompts.py](../../plugin/framework/prompts.py)`

Block `SPECIALIZED_DELEGATION_TEMPLATE` is injected into `DEFAULT_CHAT_SYSTEM_PROMPT_TEMPLATE` via `get_chat_system_prompt_for_document` to point the main Writer model at `delegate_to_subagent`; the valid `domain: description` strings and their routing advice live in `delegate_to_subagent`'s description (`DelegateToSubagent.description_for_services`), built per document. Domain descriptions are read by the main chat (and MCP enum help), never by the sub-agent executor, so they must be written as routing advice to the caller; executor rules belong in `build_specialized_sub_agent_instructions` and `DELEGATE_ANCHOR_RULE`.

### 3.4 Exceptions: tools that stay on the main list

Some Writer tools intentionally use the default main-chat tier (**`tier = "core"`**, `ToolBase` default) so users do not need delegation for common actions, for example:

- **Track changes:** `[plugin/writer/tracking.py](../../plugin/writer/tracking.py)` — `tracking_start` / `stop` / `list` / `show`, plus `tracking_manage` (accept/reject one or all).
- **Style apply:** `[plugin/writer/style_apply.py](../../plugin/writer/style_apply.py)` — `apply_style` subclasses [`plugin.framework.tool.ToolBase`](../../plugin/framework/tool.py) with the default **`core`** tier. Specialized style tools (`style_list`, `style_get_info`, `style_update`, `style_format_text`, …) stay under `ToolWriterStyleBase`. Schema and UNO value conversion lives in `style_values.py`; applying a paragraph style while keeping direct character formatting, including ParagraphFormat redlines, lives in `paragraph_style_apply.py`.

**Style discovery** (`style_list`, `style_get_info`) remains under `ToolWriterStyleBase` (specialized) so the main list does not duplicate large style catalog traffic; the prompt steers toward delegation or other discovery when needed. `style_get_info(family=PageStyles)` dispatches in-process to the same `get_page_style_properties` reader as `page_get_style_properties` (both entry points stay).

### 3.5 Python specialized agent (two levels)

`delegate_to_subagent(domain="python")` is itself two levels, the same shape as document research (`research_delegate_read` → `run_inner_read_agent`).

1. The **outer python agent** does the work itself when venv scripts, `math_run_symbolic`, and the other python-domain helpers are enough, then calls `workflow_finished`. `python_specialized_sub_agent_hint` and the `*:python` smol examples say so. It does not receive page size, and it does not receive specialized domain tools (`shape_upsert` and the rest) except `image_insert` (pulled in via `required_core_tools` so the plot recipe in `plugin/scripting/import_policy.py` can be followed). It must call `python_delegate_domains` to reach other domains. It passes the layout in `task`.
2. Computing coordinates, JSON, or a matplotlib figure does not place domain objects. When the document must change via other specialized domains (shapes, footnotes, tables, sheets, …), that outer agent must call **`python_delegate_domains`** with `domains` and `task` **before** `workflow_finished`. It must not finish and leave the main chat to call `delegate_to_subagent(domain="shapes")`. The `*:python` ring example is one `python_delegate_domains` whose `task` tells the inner agent to place the circles with a script for-loop.
3. Writer and Draw main-chat routing prefers `domain="python"` only when the user asked for the python specialized path (script, via python, python agent, compute-then-place). A plain shape request still uses `domain="shapes"`. Calc chat still hides `domain="python"`.
4. **`run_inner_domain_tool_agent`** in [`plugin/doc/python_domain_specialized.py`](../../plugin/doc/python_domain_specialized.py) loads those domains' tools, plus `python_run_script` (fetched by name; it is `specialized_cross_cutting` on the python domain) and `workflow_finished`. `inner_ctx.python_tool_domain` is the delegated list plus `core` (`inner_script_tool_domain`, comma-separated). `RunVenvPythonScript` passes that into the worker, and `host_rpc.resolve_allowed_tools` allowlists the union of those domains' `writeragent_api` tools (`shapes` → `DOMAIN_TOOLS["shapes"]`) and `DOMAIN_TOOLS["core"]`. `python_run_script` is stripped from that set so a script cannot re-enter the worker. A bare domain string that is not this inner path does not gain `core`; `None` stays unrestricted and `""` stays disabled for `=PY()`. The inner instructions append `format_script_api_catalog`: each `wa.<namespace>.<method>` call plus the full generated proxy docstring (description and Args from `writeragent_api`, the same text as `generate_tool_proxies._method_doc_lines`). The venv sandbox blocks `inspect` and `dir`. One script loops `import writeragent as wa` / `wa.shape.upsert(...)` instead of one LLM tool call per shape. Every delegated domain passes all its registered `ToolBase` tools (for `shapes`, that includes `shape_upsert_many`); `shape_upsert_many` is omitted from the `shapes` subdomain loop (`delegate_to_subagent(domain="shapes")`). Tool lookup is marshalled with `main.call`, same as other specialized UNO reads. When `shapes` is one of the domains, the inner instructions get `format_shapes_canvas_context` (page/sheet size in 1/100 mm, origin); the unit sentence comes from `loop_hint("shapes")` (`SHAPE_UNITS_RULE`), fetched on the main thread, same as a normal `domain="shapes"` loop, and they tell the agent to use the script loop. The outer python instructions do not get the canvas or the script API catalog. The inner few-shot (`domain_tools:shapes`) is the script loop; the outer `*:python` few-shot is the `python_delegate_domains` call. The inner result is normalized like `DelegateToSubagent`: an inner tool that returned `status: "error"` makes the whole result `status: "error"` with code `SPECIALIZED_TOOL_ERROR`; a run that never called `workflow_finished` becomes `status: "incomplete"` with code `SPECIALIZED_WORKFLOW_INCOMPLETE` instead of `ok`.

The gateway parameter `python_tool_domain` on `delegate_to_subagent` stays commented out. The outer agent does not pick an allowlist; `python_delegate_domains` sets `ToolContext.python_tool_domain` on the inner context (delegated domains plus `core`). That name is the venv → LibreOffice RPC allowlist (`host_rpc.resolve_allowed_tools`), including `""` so `=PY()` cannot call document tools, and a comma-separated list when several domains are delegated. `python_delegate_domains` and `workflow_finished` stay off the script proxy (`writeragent_api`). Calc chat still hides `domain="python"` from its delegate enum (`=PY()` on the sheet); the tool is still on the python domain if that loop runs. Draw uses the same cross-cutting tool. For MCP callers, `python_delegate_domains` rejects chat-tier domains (`mcp`, `web_research`) with `UNKNOWN_SPECIALIZED_DOMAIN` and omits them from its known-domains list.

**Naming:** Core tools use stable `verb_noun` names (`get_content`, `apply_style`, `comment_add`, `image_get`, …). Specialized tools use `domain_verb` across all apps (`image_list`, `bookmark_create`, `nav_goto_page`, `shape_delete`, …), matching `fields_*` / `footnotes_*` / `indexes_*`. Shared Draw/Calc/Writer tools use one name (Writer does not invent a second). No tool-name aliases. Graphic listing is `image_list` (`domain=images`, which on Writer also lists draw-page pictures with `shape_index`); there is no `shape_list_images`. Comment workflow is four skinny tools (`comment_scan_tasks`, `comment_get_workflow`, `comment_set_workflow`, `comment_check_stop`), not a fat `comment_workflow`.

## 4. Testing and operations

- **Default tool list:** Specialized tools must **not** appear in `get_schemas(..., doc=...)` without overriding `exclude_tiers`.
- **Registration checks:** Use `get_tools(..., exclude_tiers=())` (and a real or mock `doc` as required by `uno_services`) to assert that table tools and other specialized tools are registered. See [`tests/framework/test_tool.py`](../../tests/framework/test_tool.py) (`TestExcludeSpecializedTiers`).
- **Run tests from the WriterAgent repo root** (`make test`), not from `nelson-mcp/` (different project and pytest layout).

---

## 5. Implementation status and feature coverage

### 5.1 Domain, modules, and extended LO surface

**WriterAgent** modules/tools (columns 1–3) and **broader LibreOffice** gaps not covered by the agent (column 4). Core/advanced narrative lists remain in §5.5–5.6.

**Math:** Editable **MathML in HTML** is imported on the **default core** tool `apply_content` (math-aware segmentation and OLE Math insertion in [`html_import.py`](../../plugin/writer/html_import.py)), not through `delegate_to_subagent`. There is no separate specialized **domain** for equations; models use the same HTML rules as other body content (`WRITER_APPLY_DOCUMENT_HTML_RULES` in [`plugin/framework/prompts.py`](../../plugin/framework/prompts.py)). See [math-tex.md](math-tex.md).

**`get_content` (core read):** [`plugin/writer/get_document_content.py`](../../plugin/writer/get_document_content.py) → [`document_to_content()`](../../plugin/writer/html_export.py) (XHTML export + semantic HTML). Parameters: `scope` (`full` / `selection` / `range`), `max_chars`, `start` / `end`, and **`include_images`** (boolean, default **`false`**). When `include_images` is false, inline `data:image/...;base64,...` payloads are removed from the export and linked picture wrapper `src` URLs are blanked so each picture's wrapper `id` carries it through a write-back. Pass `include_images: true` to include embedded image bytes and linked picture URLs. `start`/`end` are plain-text offsets in the `document_length` space (shared with `set_selection` and `search` `return_offsets`; hidden sections are included in both `document_length` and `get_content`) and `max_chars` counts HTML (approximate). CJK ruby is exported as `<ruby>base<rt>reading</rt></ruby>` and apply recreates Ruby portions ([ruby.md](ruby.md)). `tracked_changes` comes from `getRedlines()` (so header/footer/frame and cell changes are included); `tracked_changes_total` is the redline count; `tracked_changes_truncated` marks more than 100 insert/delete entries; `warning` contains `could not list tracked changes` only when the redline scan is unreliable; a format/table-only document reports a total plus a note instead. A disposed document raises instead of omitting that warning. See also [llm-styles.md](llm-styles.md) and [html-style-model-plan.md](html-style-model-plan.md).


| Domain / area               | WriterAgent status      | Module & tools                                                                                                                                                                                                                                     | Extended LO API (gaps)                                                                                 |
| --------------------------- | ----------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------ |
| **Styles**                  | ✅ Implemented           | `styles.py`: StyleList, StyleGetInfo, StyleUpdate, StyleCreate, StyleClone, StyleImport; `style_apply.py`: StyleFormatText (direct formatting: set/reset UNO properties on selection, search matches, or full document), ApplyStyle (core tier, main chat) | Advanced typography: ligatures/special chars, kerning/tracking, OpenType features, font embedding      |
| **Page**                    | ✅ Implemented           | `page.py`: PageGet/PageSetStyleProperties, PageGet/PageSetHeaderFooterText (HTML get/set via the body XHTML/import stack), PageGet/PageSetColumns, PageInsertBreak (`page_insert_break`: optional `page_style` writes `PageDescName` on the paragraph or table that starts the new page; optional `restart_page_number` from 1 to 32767 writes `PageNumberOffset` and is rejected without `page_style`)                                                                                                                                                | Custom page layouts; page backgrounds (see Watermark row)                                              |
| **Text frames**             | ✅ Implemented           | `textframes.py`: FrameList, FrameGetInfo, FrameInsert, FrameDelete, FrameSetProperties (`frame_list` also includes Word text boxes — including grouped boxes with a dotted `shape_index` — with `shape_index`/`shape_name`, not-found errors list their names, `frame_delete` removes a top-level box's owning shape, refuses grouped boxes with `TEXT_BOX_IN_GROUP`, and also handles page-anchored frames, `frame_get_info` and `frame_delete` accept Word text boxes (`frame_get_info` reports the owning shape's anchor and orientation); `frame_set_properties` refuses them with `TEXT_BOX_SHAPE` and names the shape index to resize with `shape_upsert`, and promotes `SizeType` from `VARIABLE` to `MIN` when `height_mm` is set while leaving `FIX` frames fixed; `frame_insert` sets `SizeType=MIN` so `height_mm` acts as a minimum height, anchors `anchor_type=2` to the insert point's page and returns the real anchor type, and search-miss hints and heading links also read Word text boxes) | x/y positioning not implemented |
| **Properties/metadata**     | ✅ Specialized (fields)  | `specialized/fields.py`: `document_get_properties`, `document_set_properties` (built-ins + user-defined; product `WriterAgent*` / `ExcelPyDagMeta` hidden)                                                                      | Version history; document comparison; assembly                                                                                       |
| **Embedded OLE**            | ✅ Specialized (insert) | `embedded.py`: `embedded_insert` inserts a Calc spreadsheet OLE via `delegate_to_subagent(domain="embedded")` (a taken `name` is refused before the undo step; Writer records it as a tracked change while recording and in Record/Wait). `.docx` export keeps cell values and formulas but drops the object name and exact visible width. | In-place activation; other OLE types (chart, math) use their own tools |
| **Images**                  | ✅ Implemented           | `images.py`: ImageGenerate (async; edit selected via `source_image='selection'`), ImageList/ImageGetInfo/ImageSetProperties, ImageDownload, ImageInsert/ImageDelete/ImageReplace                                                                                                                                                  | Advanced image editing                                                                                 |
| **Shapes**                  | ✅ Implemented           | `plugin/draw/shapes.py`: `shape_upsert`, `shape_delete`, `shape_delete_many`, `shape_get_summary`, `shape_count`, `shape_connect`, `shape_group`, `shape_ungroup`, `page_get_info` (Draw lineage; `shape_upsert_many` is omitted from the `shapes` sub-agent `delegate_to_subagent(domain="shapes")`; still offered to the Python second-level inner agent, script API, and MCP `direct_flat` / `direct_discovery` including `tool_find`). Editing text on a Writer text box or plain Writer `TextFrame` that holds a table or an anchored object (a picture, chart, embedded object, nested frame or drawing shape, in its table cells too, or with a deletion still pending) keeps them: the new text goes into the first non-blank run and takes its formatting, other runs and fields are cleared, paragraphs the edit emptied are dropped unless an object sits in or on them (a box with a table keeps its last paragraph, or the table is lost on ODT save), and the result names any object that was still removed (an empty `text` removes an object anchored to the caption paragraph). Text in a table inside such a box, a caption in a cell included, is not changed, and the result warns. Text inside a kept nested frame or drawing shape is not changed either, and there is no warning for it. Character formatting on a Writer `TextFrame` writes the frame's top-level paragraphs (the frame object has no `Char*` properties) and reports only a format that fails on the paragraphs. While Track Changes is recording, a text or character-format edit of that frame that LibreOffice records returns `tracked: true`. Geometry edits (`x`/`y`/`width`/`height`/`rotation_angle`) on a Writer `TextFrame` refuse with `TEXT_FRAME_OBJECT`: resize it with `frame_set_properties` `width_mm`/`height_mm`; its position is set only through anchor and orientation. `x`/`y`/`width`/`height` edits on a Writer picture (`TextGraphicObject`), and `shape_align`/`shape_distribute` when one is included, refuse with `TEXT_GRAPHIC_OBJECT` pointing to `image_set_properties`. `shape_align`/`shape_distribute` with a Writer `TextFrame` refuse with `TEXT_FRAME_OBJECT` pointing to `frame_set_properties`. `x`/`y`/`width`/`height` edits on a Writer embedded object (`TextEmbeddedObject`), and `shape_align`/`shape_distribute` when one is included, refuse with `TEXT_EMBEDDED_OBJECT`. List graphics via `image_list` (`domain=images`; on Writer includes draw-page pictures with `shape_index`, and `frame_list` includes Word text boxes).                                                                                                                                  | —                                                                                                      |
| **Charts**                  | ✅ Specialized           | `chart_list`, `chart_get_info`, `chart_upsert`, `chart_delete` via `domain=charts` ([`plugin/calc/charts.py`](../../plugin/calc/charts.py)). Host adapters: SheetCharts, WriterEmbeds, DrawPage. | Full 3D / per-app schema split on `chart_upsert`.                                      |
| **Indexes**                 | ✅ Implemented           | `indexes.py`: IndexesUpdateAll, IndexesRefreshTocEntry, IndexesInsertTocEntry, IndexesDeleteTocEntry (`index_refresh_toc_entry` / `index_insert_toc_entry` / `index_delete_toc_entry` change one TOC row and do not call `update()`; insert clones the sibling Contents N style, the sibling's link character styles and only its direct character props, and tab stops, writes a plain page after a tab, and accepts `hyperlink_url` `#…|outline` or `#Name|table`; `hyperlink_fixup` skips a title-only `HyperLinkURL` rewrite when the whole-span write already set the URL, so customized black / no-underline entries keep that look. A digit-only replace still puts that color and underline back on the whole entry; hyperlink results are returned in the `hyperlinks` list). `index_update_all` rebuilds the TOC and drops customized formatting. IndexesList, IndexesListTocEntries (`index_list_toc_entries` reads each row's visible text and outline level from the index paragraphs and omits a row a pending deletion strikes whole; pass `include_links=true` to include HyperLinkURL; it does not export the document or call `update()`), IndexesListCites, IndexesCreate (`index_create` inserts before deleting `target='search'` while recording, refuses with `INDEX_IN_TRACKED_CHANGE` next to a pending change, sets what a caption or object index collects (`table`: the "Table" captions; `illustration`: "Figure", or "Illustration" when only that sequence is used; `object`: embedded objects, not captions), flags `empty: true` with a hint naming what populates it when the new index has no entries beyond its title (a `toc` made with `create_from_outline=false` is told it ignores headings), and flags `tracked: false` + `warning` while recording or in review mode; a recorded `target='search'` deletion returns `pending_review: true`), IndexesAddMark (`kind=bibliography` cite = `TextField.Bibliography`; marks and cites are recorded while the document is recording or in Record/Wait (tagged as agent changes only in Record/Wait) and return `tracked: true` / `pending_review: true`) | FieldMaster.Bibliography fat settings (brackets / numbering / sort) parked. No TOC synchronizer and no page-number-only tool — the agent compares the outline and calls insert, delete, or refresh for one row. |
| **Fields**                  | ✅ Implemented           | `fields.py`: FieldsUpdateAll, FieldsList, FieldsDelete, FieldsInsert (`field_list` and `field_delete` skip annotations; annotations are not field ids. Unknown ids are an error. `field_list` flags a field inside a pending deletion with `pending_deletion: true` and returns a snapshot hash and `field_delete` validates it to prevent deleting shifted fields (the hash covers each field's service and location, not its displayed text — a ticking DateTime or a repaginated page number therefore does not invalidate it); multi-delete is one undo group and locked undo is `UNDO_UNAVAILABLE`. Insert-at-target tools (`field_insert`, `mail_merge_insert_field`, `embedded_insert`, `frame_insert`, `index_create`, `index_add_mark`) go through `insert_at_target` in `target_resolver.py`, which runs in an agent review session: one undo step, delete-then-insert on `target='search'` (unless `replace_match=False`), `UNDO_UNAVAILABLE` when undo is locked. `field_insert` and `mail_merge_insert_field` record tracked changes via `insert_recorded_content` and return `tracked: true` / `pending_review: true` when recorded. `index_add_mark` keeps the matched text (the mark lands at the start of the match)). | User-defined variables, conditional text, DB fields overlap LO; distinct from **Forms** (business) row |
| **Tracking**                | ✅ Implemented           | `tracking.py`: TrackChangesStart/Stop/List/Show, ManageTrackedChanges (accept/reject one or all). Writer annotations are `comment_add` (core; NBSP-aware search) plus the comments domain (`comment_list` with `location` and conditional `paragraph_index`, `comment_delete`, `comment_resolve` with named replies), not tracking.                                                                                                                       | Document comparison; version control / integration (not agent)                                         |
| **Bookmarks**               | ✅ Implemented           | `bookmarks.py`: BookmarkList/BookmarkCleanup/BookmarkCreate/BookmarkDelete/BookmarkRename/BookmarkGet/BookmarkResolve (create/delete/rename/get share one name check; a miss carries `details.hint` / `details.similar`). | —                                                                                                      |
| **Footnotes / endnotes**    | ✅ Implemented           | `footnotes.py`: Insert, List, Edit, Delete, SettingsGet/Update (`footnote_insert` and `footnote_delete` run through `record_write`, `footnote_edit` runs its text change through `record_preserve_replace` and its label in the same undo group, and all three report `tracked: true` / `pending_review: true` when recorded; see [reviewable-agent-edits.md](reviewable-agent-edits.md)). | —                                                                                                      |
| **Tables**                  | ✅ Implemented           | HTML path for cell *content*, plus `specialized/tables.py` UNO toolset via `domain=tables`: `table_list` (`cell_count`; if that is not `rows*cols` the table is not a rectangle), `table_get_cells` (Writer: `cells` name map; Draw: `matrix`; optional `cell=`), `table_set_cell` (Writer replaces cell text in place preserving run formatting, becomes a no-op when text matches, records as a tracked change while Track Changes or review mode is on, clears formula/value cells to plain text, keeps a manual line break inside a paragraph as a line break, with Track Changes off, gives text appended at a paragraph end the last character's look rather than Word's paragraph-mark formatting, rewrites only host paragraphs on host cells keeping nested tables, and refuses protected cells with `CELLS_PROTECTED` and, while Track Changes is off, pending-deletion cells with `MATCH_CROSSES_DELETION` and cells holding another author's pending insertion with `MATCH_IN_PENDING_INSERTION` (checking only host paragraphs for a nested host)), `table_manage_structure` (insert/delete row or column; refuses to delete a row or column holding a protected cell or to insert at a protected cell via `edit_lock`, and refuses both in a protected section; delete scans `getCellNames()`, refuses `TABLE_BAND_NOT_DELETED` if LibreOffice skips an untracked delete, refuses to delete a column under a wider merged cell with `COLUMN_HAS_SPANNING_CELL`, and on Writer records a tracked change when Track Changes or review mode is on; after an untracked delete, a formula range whose first or last cell went ends at the nearest remaining cell in this table and in other tables that point at it, a formula that named the deleted cell alone is left as LibreOffice wrote it and named in a warning, and a Word `TableFormula` total is rewritten the same way; a row or column inserted immediately after a sum range is not part of that sum, and the answer notes it), `table_merge_cells` (Writer-only: rectangular block; checks protection over the full block LibreOffice actually merges, including horizontally wider and vertically spanned cells and covered boxes; names renumber; untracked, warns while recording or in review mode), `table_split_cell` (Writer-only: 2-20 parts as rows or columns; names renumber; a split into rows is recorded while Track Changes or review mode is on, a split into columns is not and warns; refuses a protected cell or one in a protected section or protected host cell via `edit_lock`), `table_insert` (optional `parent`+`cell` to nest; a caret in or right after a word puts the table in a new paragraph below the caret's paragraph, so the word, the caret, and the paragraph's page break and pending changes are untouched, with `snapped_to_paragraph: true` when the caret was not at the paragraph end; like `apply_content` and `page_set_header_footer_text`, puts an empty paragraph between the new table and a table directly next to it, because two touching tables become one when a `.docx` file is opened; it does not do so after a struck table, because the paragraph would split a deletion that runs across that table and would be left over when the deletion is accepted, so if the deletion is rejected and the new table is kept, the two tables touch and a `.docx` file merges them; nor after a table that is another author's pending insertion, or any pending insertion while changes are not recorded, because the paragraph would split that insertion), `table_delete` (by name; nested or top-level; refuses with `CELLS_PROTECTED` when the table has, or is nested in, a protected cell, whether or not changes are recorded; untracked delete warns about native formulas in surviving tables that referred to the deleted table or any table nested in it, and Undo restores them; with change tracking on — review mode — places the caret in a non-nested cell and records as a tracked deletion the user accepts or rejects, rolling back on failure). `apply_content` deletes a table when an empty replacement removes its last text, and leaves the table when a cell clear leaves text in another cell; it refuses a host-cell wipe with `NESTED_TABLE_IN_CELL`. While Track Changes is off, a `selection` or `full_document` write whose replacement holds as many top-level tables as the replaced range keeps the old table names by position; if LibreOffice refuses an old name (one containing `.` or a space), the table keeps its imported `TableN` name. HTML export copies nested `TextTable`s and merged-table named cells. | Per-cell formatting; surgical HTML rewrite of a host cell that keeps the inner table — see [§5.4](#54-future-work-writer-nested-tables) |
| **Structural navigation**   | ✅ Implemented           | `structural.py` (`nav_goto_page`; `page` is 0-based), `navigation.py` (`nav_get_heading`, `nav_get_surroundings`, `nav_list_heading_children`); delegate `domain=structural`. `nav_get_surroundings` `frames` include body-anchored Word text boxes; `paragraphs` carry visible text, and a wholly struck paragraph has text `""` and `outline_level` 0. `section_list` lives in `sections` and is pulled into `structural` via `required_core_tools`. Core `get_tree` includes document stats (`stats` object); `get_document_stats` was removed. `page_get_objects` stays tier `core` (main chat) and is included via `required_core_tools`. Heading nodes may include `chapter_number` (Chapter Numbering paint label); `heading:1.2` is sibling-ordinal, `chapter_number:3.1` matches that label — see [chapter-numbering.md](chapter-numbering.md). | Technical docs: cross-refs, callouts, revision marks, change bars (not agent)                          |
| **Sections**                | ✅ Partially implemented | `sections.py` (`section_list`, `section_get_info`, `section_read`, `section_create`, `section_delete`, `section_rename`, `section_set_columns`, `section_set_margins`, `section_set_visibility`, `section_set_protection`, `section_set_password`). See [§5.3 Sections specialized toolset](#53-sections-specialized-toolset). | `BackColor`/`BackGraphic*`, `FileLink`/`LinkRegion`, `DDECommand*`, per-section footnote/endnote scoping |
| **Forms**                   | ✅ Implemented           | `forms.py`: `form_create_control`, `form_create`, `form_generate` (uses `chat_max_tokens` and returns an error when the model returns no content), `form_list_controls`, `form_edit_control`, `form_delete_control`. Calc `form_create_control` records one undo step (`WriterAgent: Form Control`) via `UndoStepOrRollback` and `compound_undo.add_undo_action` (without refusing a locked undo manager), so Undo removes the control without touching earlier edits and Redo restores it into its form. Writer batch creation and generation roll back via `commit_or_rollback` on a field error (`UNDO_UNAVAILABLE` on locked undo), and the field-error message says the whole batch was undone, so fields marked ok are not in the document. Calc, Draw and Impress do the same: a failure removes the ControlShapes and Draw label shapes the batch added under `UndoLock` (`SvxDrawPage::add` records no undo, `svx/source/unodraw/unopage.cxx`), then undoes the group, which removes the default form and any Calc cell text (in Calc, not when the sheet's first control has an empty or whitespace-padded name or a name already used by a shape on any sheet; see docs/calc/specialized-toolsets.md). Writer control inserts (`form_create_control`, `form_create`, `form_generate`) record tracked changes while recording and in Record/Wait. Supports `button`, date controls (with default value), and list box; control type table is `CONTROL_TYPE_MAP` in `plugin/draw/tree.py`. `form_edit_control` `text` sets a date field's stored `Date` (YYYY-MM-DD or DD.MM.YYYY) and selects one list box item by label or 0-based index; blank text clears either. Date fields report the stored value as `date` (ISO, omitted when unset), not the view `Text`, and list box edits return `selected` and `selected_labels`. Radio buttons report `name` from shape and `group_name` from model when they differ (`model.Name`). Draw/Impress `form_create` / `form_generate` stack by field `page` (active page if omitted); fields on one page share Y. Calc ignores `page`. A bad control is an entry; the rest of the page is still returned. | Database-bound controls (LO Base forms) not implemented. |
| **Mail merge**              | ✅ Implemented           | `specialized/mail_merge.py` (`domain=mail_merge`): `mail_merge_list_sources`, `mail_merge_register_source` (`.odb` files), `mail_merge_insert_field` (sets `Content` and `CurrentPresentation` to `<column>` so the field is visible before merging and across `.docx` round-trips; asks a readable registered source's column list whether `column_name` exists, so a Calc source accepts any letter case, and rejects a missing column with `UNKNOWN_COLUMN` listing the columns, or a missing table with `UNKNOWN_TABLE` (saying to pass `command_type="query"` when the name is a query); warns and inserts when the source cannot be read; records tracked changes via `insert_recorded_content` and returns `tracked: true` / `pending_review: true` when recorded), `mail_merge_list_fields`, `mail_merge_run` (file / printer; email not implemented) | Labels; envelopes; live JDBC/ODBC server datasources (file registration only) |
| **Bibliography**            | ✅ v1 via indexes overload | No `domain=bibliography`. See [bibliography-via-indexes.md](bibliography-via-indexes.md). `index_add_mark kind=bibliography`, `index_list_cites`, `index_create kind=bibliography`, `index_update_all`. | FieldMaster fat settings; Zotero v2; CSL appearance; Bib DB CRUD |
| **Watermark**               | ✅ text (`watermark.py`) | `watermark.py`: `page_get_watermark`, `page_set_watermark` (via `domain=page`, `.uno:Watermark`)                                                                                                                                                 | Image watermarks and positioning not implemented                                                       |
| **AutoText**                | ❌ Not implemented       | No module                                                                                                                                                                                                                                          | —                                                                                                      |
| **TOC enhancement**         | ❌ Not implemented       | Basic TOC via indexes; richer multi-level/style TBD                                                                                                                                                                                                | —                                                                                                      |
| **Document automation**     | ❌ Not in agent          | —                                                                                                                                                                                                                                                  | Macros/scripting (Basic/Python/JS); event handling; custom functions; add-ins/extensions               |
| **Security**                | ❌ Not in agent          | —                                                                                                                                                                                                                                                  | Digital signatures; encryption; password protection; redaction                                         |
| **Document management**     | ❌ Not in agent          | —                                                                                                                                                                                                                                                  | Version history; document comparison; assembly (metadata via fields-domain property tools)             |
| **Math (MathML in HTML)**   | ✅ Implemented (core)    | `apply_document_content.py`: `apply_content`; `html_import.py`, `math/html_math_segment.py`, `math/math_mml_convert.py`, `math/latex_dialog.py`. Not a delegated domain.                                                                            | MathML or TeX (preferred) as-input in HTML; chemistry notation; plotting; extra UNO beyond import path |
| **Real-time collaboration** | ❌ Not in agent          | —                                                                                                                                                                                                                                                  | Co-authoring; shared access; change notification; conflict resolution                                  |
| **External integration**    | ❌ Not in agent          | —                                                                                                                                                                                                                                                  | Database connectivity; web services; cloud storage; API access                                         |
| **Customization**           | ❌ Not in agent          | —                                                                                                                                                                                                                                                  | Custom toolbars/menus; keyboard shortcuts; UI customization; extension development                     |


`tables` now has a dedicated UNO toolset (`ToolWriterTableBase` in `specialized/tables.py`) for structural row/column/cell operations, alongside the core HTML path used for table *content*. **Math** still uses the core HTML insert path, not a `specialized_domain`. Rows above combine specialized domains, planned gaps, and LO-wide areas not covered by WriterAgent tools.

For Writer text tables, `table_list` and `table_get_cells` report `nesting` (direct
cell sibling only: direct parent table/cell; a table inside a frame inside a cell
stays not nested, and top-level tables return null parent fields) and `nested_in_cells`
(this table's host cells that contain nested tables). Single-table nesting resolution first reads the top-left cell's
`ParentText` and checks `getImplementationName() == "SwXCell"` (`SwXCell::getPropertyValue`, `FN_UNO_PARENT_TEXT`),
so body, frame, header/footer, and footnote tables are answered without walking any cell; only a table hosted
in an `SwXCell` (or an unreadable cell) falls back to walking host cells to name the direct parent. `table_list` also reports `cell_count`
(`len(getCellNames())`); if that is not `rows * cols`, the table is not a rectangle — read
`table_get_cells` `cells`. Writer `table_get_cells` returns `cells` and `cell_names` (no
`matrix`); empty string is an empty cell and a missing name is not a cell. A failed Draw/Impress cell read is a tool error, not "". Optional `cell=`
reads one address (Draw: `matrix` is that one cell). Host slots are the host cell's own paragraphs, not concatenated
inner-table text. `table_set_cell` on a host cell rewrites those paragraph siblings and
keeps the nested table (`setString` would destroy it). `table_manage_structure` delete
refuses a host row/column (scans `getCellNames()`, not `range(cols)`), and refuses a row or column with a protected cell or inside a protected section (`edit_lock`: `CELLS_PROTECTED`, `PROTECTED_SECTION`, or `TABLE_BAND_NOT_DELETED` if LibreOffice skips an untracked delete due to a protected merged cell or DDE link); insert refuses when the cursor cell LibreOffice targets is protected or in a protected section (`edit_lock`) and reports `TABLE_BAND_NOT_INSERTED` (rolling back any referring-formula rewrite without an empty undo step) if LibreOffice leaves the row or column count unchanged, as for a DDE-linked table. After an untracked delete, LibreOffice writes `?` when a formula range loses its first or last cell (`SwTableFormula::PtrToBoxNms`, `sw/source/core/fields/cellfml.cxx`); in the same undo step, before the delete, the tool shrinks that range to the nearest remaining cell that still lies inside the range's original edges, including formulas in other tables and Word `TableFormula` fields (only the field `Content` changes). Native formulas in other tables that refer to the edited table are written back via `setFormula` before a row or column insert or delete, merge, or split so LibreOffice converts them to internal box pointers (`SwXCell::setFormula` -> `UpdateTableFields` on that table alone) without refreshing fields across the document, because `SwDoc::InsertRow`, `InsertCol`, `DeleteRowCol`, `MergeTable`, and `SplitTable` only convert the edited table's own formulas. The write runs with Track Changes off: `setFormula` recalculates that table, and when the total's shown text is out of date LibreOffice would otherwise record the new text as a tracked insertion. After a row or column insert, merge, or split, the tool lays the document out (`CalcLayout`) so a later field refresh still finds the referring range (`SwTableFormula::GetBoxes`, `sw/source/core/fields/cellfml.cxx`, reads a range whose ends have no finished layout as empty). A refused untracked row delete reads `IsProtected` on the row's own boxes, including a covered box `getCellNames()` omits, before those rewrites, so the refusal does not refresh fields or turn unrelated Word amounts into `0`. A merged cell that reaches outside the range is skipped when LibreOffice would not count it, or the formula is left as an error and named in a warning. If nothing of the range is left, or the formula named the deleted cell alone, LibreOffice's result stays and the answer warns that the total is now an error. A Word total that becomes `0` after the delete is also named in a warning, from the field's own displayed text so nearby cell text does not hide the 0. When automatic field updates (`FieldAutoUpdate`) are enabled, `WordTotalsZeroGuard` is the one owner that every table-structure tool (`table_manage_structure` insert and delete, refused deletes, merges, and splits that rolled back a native `setFormula` rewrite, `table_merge_cells`, `table_split_cell`, `table_insert`, and untracked `table_delete`) calls so any surviving Word `TableFormula` total in the document that LibreOffice recalculates to `0` is named in the tool result (without adding an extra undo step when nothing referred to the edited table). A broken Word formula is written back unchanged before the delete so Undo restores it even if the total cell was retyped or its row was deleted. A table with no native formulas that need restore gets no extra undo step. Inserting a row or column immediately after a sum range does not widen that range (LibreOffice's own behaviour); the answer notes the formulas and the new band. A column total whose row edges sit a few units apart still counts as one column. A same-table formula that already sits on the last row of its range is a running total, so a row inserted just after that range is not noted. Column indexes count first-row cells; when a wider merged cell blocks a column delete (`COLUMN_HAS_SPANNING_CELL`), the refusal names the wider cell and how many columns would go, and points to emptying the column's cells with `table_set_cell` (splitting is untracked and its equal parts may not line up). A row whose vertically merged cell is empty can be deleted; LibreOffice passes the remaining span to the row below. A non-empty one is refused, naming what it holds. `table_merge_cells`
merges a rectangular block (refusing a block with a protected cell or inside a protected section via `edit_lock`) and `table_split_cell` splits one cell into 2–20 row or column
parts (refusing a protected cell, or one in a protected section or protected host cell, via `edit_lock`); both renumber cell names per row, return fresh `cell_names`, and are untracked even
in review mode. `table_insert` with
optional `parent` + `cell` nests into that host cell (at the cell end), refusing a protected host cell or a caret in a protected section via `edit_lock`; without them it inserts only into body text and refuses a caret in a header, footer, cell, text box or note (`CURSOR_NOT_IN_BODY`, checked before protection) or a selected object or cell block (`SELECTION_NOT_TEXT`), pointing to `page_set_header_footer_text` for header and footer tables. `table_delete`
removes a table by name (nested or top-level); hosted children go with it, and it refuses via `edit_lock` (`CELLS_PROTECTED` / `PROTECTED_SECTION`) when the table has, or is nested in, a protected cell or sits in a protected section (whether or not changes are recorded). Do not reuse
`table_set_cell` as a delete. `apply_content` on a host-cell range is refused
(`NESTED_TABLE_IN_CELL`, same wipe). Remaining gaps: [§5.4](#54-future-work-writer-nested-tables). See
[table-cells-dev-plan.md](table-cells-dev-plan.md).

### 5.2 Core infrastructure

- **Tier filtering:** `exclude_tiers` default in `ToolRegistry.get_tools` / `get_schemas` hides specialized tools from default chat/MCP lists.
- **Domain grouping:** `ToolWriter*Base.specialized_domain` + `tier = "specialized"`.
- **Gateway:** `delegate_to_subagent` (`tier = "core"`, `is_async()`) runs a nested sub-agent (`specialized_base.py`).
- **Prompt:** `SPECIALIZED_DELEGATION_TEMPLATE` in `prompts.py` points to `delegate_to_subagent`; the per-document domain catalog lives in `DelegateToSubagent.description_for_services`.
- **Execution:** `ToolRegistry.execute` unchanged — tier affects listing, not dispatch.
- **Lookups:** Single-object lookup helpers return either the found object or an error dict tested via `isinstance` (e.g. `ToolBase.get_item`, `_bookmark_target`, `_annotation_or_error`); multi-value helpers return a tuple whose last item is the error dict or `None`. Neither kind returns an error string, returns `None` leaving the caller to build the error, or raises (raising would log an ERROR traceback in `execute_safe` and become `TOOL_REGISTRY_ERROR` in the eval harness). The exceptions are tables raising `ValueError` inside mutation callbacks, `toc_match` returning `(hit, err_str)` as a search primitive, and `_resolve_form_page` raising `ToolExecutionError` that callers propagate.
- **Argument checks:** `prepare_tool_call` coerces numeric, boolean, list and enum spellings and settles top-level types and enums first, so tool bodies and descriptions need no type rules and check only nested items and ranges with `INVALID_PARAM`. Unit tests that pin a wrong-type rejection call `prepare_tool_call`, not `tool.execute`.
- **Lazy imports:** in-function imports in `specialized/` are limited to `uno`, cross-app Draw helpers and `LlmClient`, each with a `# Lazy:` comment.
- **Thread:** Sync specialized tools already run on the main thread via the registry or adapter `main.call`; do not wrap bodies in `main.run`; only `is_async` tools hop.


#### Charts (OLE Lifecycle Findings)

Writer's OLE container (`SwXTextEmbeddedObject`) has a sensitive lifecycle compared to Calc:
- **CLSID format**: Braced CLSIDs (`{...}`) are rejected by the `insertTextContent` validator as invalid.
- **Initialization Order**: While setting CLSID before insertion is standard, `insertTextContent` sometimes fails to populate the `EmbeddedObject.Component` (the actual ChartDocument) even after successful return.
- **Platform Sensitivity**: Linux builds may require raw `ByteSequence` CLSIDs for registry mapping.

Implementation lives in [`plugin/calc/charts.py`](../../plugin/calc/charts.py).

### 5.3 Sections specialized toolset

#### What sections are

A `TextSection` is a range of **complete paragraphs** in a Writer document, grouped so that a focused set of layout, visibility, linking, and footnote-handling properties apply to that range only. Sections can be **nested**. UI entry points are **Insert > Section** and **Format > Sections**.

#### What sections scope (and why this is a substantial domain)

Sections are the **only** way Writer can vary several properties below the page-style level on the same page, which makes them tightly coupled with page styles, columns, and footnotes. Properties scoped by a section include:

- **Multi-column layout** — `TextColumns` (`XTextColumns`); independent of the page style; required when mixing single- and multi-column blocks on one page.
- **Visibility / conditional hiding** — `IsVisible` (boolean) and `Condition` (string, boolean expression evaluated against fields/user variables).
- **Protection** — `IsProtected` (boolean), optionally password-secured via the section dialog.
- **Margins / indents** — `SectionLeftMargin`, `SectionRightMargin` (long, 1/100 mm).
- **Background** — `BackGraphicURL`, `BackGraphicFilter`, `BackGraphicLocation`, plus background color (paragraph-style-like properties).
- **External content link** — `FileLink` (`SectionFileLink` struct: file URL + filter), `LinkRegion` (named source section/bookmark in the linked file).
- **DDE** — `DDECommandFile`, `DDECommandType`, `DDECommandElement` for live data exchange.
- **Footnote / endnote scoping** — `FootnoteIsCollectAtTextEnd`, `FootnoteIsRestartNumbering`, `FootnoteNumberingType`, `FootnoteNumberingPrefix`/`Suffix`, plus endnote equivalents (`Endnote*`).

UI restriction worth surfacing in tool errors: a section **cannot** be hidden when it is the only content on a page or when it lives inside a header, footer, footnote, endnote, frame, or table cell.

#### Why this belongs in its own specialized domain

- **Schema surface is large** (file link, DDE, footnote scoping, columns, background) and overlaps **page** (page columns), **fields** (condition expressions), **footnotes** (per-section overrides), and **structural** (existing read-only navigation). Putting these in the default chat tool list would noticeably grow context and confuse tool selection — the exact problem the delegation pattern solves (see [§1.1 Why this feature exists](#11-why-this-feature-exists)).
- **Multi-step workflows** (create section, set columns, set protection, optionally attach a file link) map well to a short-lived sub-agent with only `sections_*` tools visible.
- **All section tools live in one domain (`sections`)**, while `structural` pulls `section_list` via `required_core_tools` so navigation still sees section names without duplicating the tool definition.

#### Granular APIs required (small models choke on fat tools)

Sections must use **fine-grained, narrowly scoped tools** — not a single `manage_section(action, …)` or `set_section_properties(name, …)` catch-all. A polymorphic schema that bundles columns, visibility, protection, file links, DDE, and footnote scoping into one call produces a parameter object that **small and mid-size models reliably fail to fill correctly** (wrong optional combinations, omitted required fields, invalid unions). The delegation pattern already limits context; within the `sections` domain we should still keep each tool’s schema skinny so sub-agents remain usable on local Ollama-class models. See [§1.2 Two Perspectives on API Design](#12-two-perspectives-on-api-design).

Deferred capabilities (file link, DDE, footnote scoping, background, rename) should land as **additional single-purpose tools** in later phases — same rule: one concern per tool, not folded into a mega-schema.

#### Implemented tools (Phase 1 — `sections` domain, `wa.section.*` in scripting)

All section tools live in `sections.py` (`sections` domain); `ToolWriterStructuralBase` pulls `section_list` into the `structural` delegate toolset via `required_core_tools`. Scripts use `for s in wa.section`, `wa.section[name]` (now backed by `section_get_info` instead of filtering `section_list`) and `wa.section.read(name)`; the `structural` allowlist and script API catalog include `section_list` and `section_get_info` (`_DOMAIN_EXTRA_TOOLS`), so `wa.section[name]` works in structural scripts.

- **`section_list()`**
  - Lists all named sections with `name`, `is_visible`, `is_protected`, `is_index` (`DocumentIndex is not None`, including `_Head` children), `has_password` (non-empty `ProtectionKey`), and `column_count` so callers can tell which sections mutations will refuse.

- **`section_read(name)`**
  - Reads the full text within a named section's boundaries (accepts legacy `section=` alias).

- **`section_create(name, locator, end_locator?)`**
  - Wraps a span of **whole paragraphs** into a named `TextSection` using `doc.createInstance("com.sun.star.text.TextSection")` and `XText.insertTextContent(cursor, section, True)`.
  - `locator` is required (`paragraph:N`, `heading_text:…`, `bookmark:…`, or `"selection"`). `end_locator` is optional (inclusive; not allowed with `"selection"`).
  - **Whole-paragraph widening:** the resolved range is widened to paragraph boundaries so `SwDoc::InsertSwSection` does not split paragraphs mid-sentence.
  - **Duplicate-name refusal:** checks `getTextSections().hasByName(name)` before inserting so LibreOffice does not silently rename duplicates to `Section1`.
  - **Overlap refusal:** partial overlap with an existing section is refused by LibreOffice and rolled back via `commit_or_rollback_mutation`; full nesting inside an existing section is supported.
  - **Protection refusal:** `edit_lock` (`PROTECTED_SECTION`, `LINKED_SECTION`, `CELLS_PROTECTED`).
  - **Tracked-change handling:** inserted untracked (`record_changes(doc, False)`) while recording so LibreOffice does not mark the wrapped paragraphs as a tracked insertion; refuses with `SECTION_IN_TRACKED_CHANGE` when a pending Insert or Delete redline starts strictly before the span and ends strictly after it.

- **`section_delete(name)`**
  - Removes the section container via `removeTextContent` while keeping its paragraphs and any nested child sections.
  - Refuses index sections (`DocumentIndex` is not `None`, including `_Head` child sections) and password-protected sections (non-empty `ProtectionKey`).

- **`section_set_columns(name, column_count, spacing_mm?)`**
  - Sets `column_count` (1–99, matching Writer's UI cap) and `spacing_mm` (finite `>= 0`; omit to keep the current column gap, and omitting `spacing_mm` with an unchanged count leaves the columns untouched) on the section's `TextColumns` using the shared `column_layout_error`, `column_spacing_mm`, and `apply_column_layout` helpers from `page.py`.
  - Refuses index sections and password-protected sections.

- **`section_set_protection(name, protected)`**
  - Sets `IsProtected` on the section. Protection stops editing in the Writer UI only (UNO edits still go through).
  - Refuses index sections and password-protected sections.

#### Implemented tools (Phase 2)

- **`section_get_info(name)`**
  - Reads summary fields plus `spacing_mm`, `condition`, `is_shown` (`IsVisible or IsCurrentlyVisible` ANDed across the `getParentSection()` chain, matching `SwSection::CalcHiddenFlag`, because `IsCurrentlyVisible` is `!IsCondHidden` and starts `False` on fresh sections without a condition), `left_margin_mm`, `right_margin_mm`, `parent_section`, and `child_sections`. Works on index and password-protected sections too. Also backs `wa.section[name]` in scripting.

- **`section_set_visibility(name, visible, condition?)`**
  - Sets `IsVisible` and optionally `Condition` (omit `condition` to keep the existing condition; pass `""` to clear it).
  - Reads `IsVisible` back after setting: Writer silently resets `IsVisible` to `True` when hiding would leave the document body, a table cell, or a frame empty (`lcl_CheckEmptyLayFrame`), in which case the mutation rolls back with `SET_SECTION_VISIBILITY_FAILED`. Hiding (`visible=false`) always adds a `warnings` entry noting that only `.odt` keeps a section hidden and that `.docx`, `.doc`, and `.rtf` show its text again (show the section again, then use `style_format_text` with `CharHidden`, or remove the text instead), because LibreOffice's Word export does not write the section's hidden state, condition, or name.

- **`section_set_password(name, password, current_password?)`**
  - Sets or clears `ProtectionKey` using `SvPasswordHelper::GetHashPassword` (SHA-1 of UTF-16LE code units) when writing, and accepts `CompareHashPassword`'s four variants (20-byte SHA-1 of UTF-8 / UTF-16LE / UTF-16BE, 32-byte SHA-256 of UTF-8) when checking `current_password`. Setting a non-empty password also sets `IsProtected = True`.
  - Note: passwords are sent in tool-call arguments to the LLM or MCP client; chat history does not store them. Values of secret-named keys (`password`, `current_password`) are written to `writeragent_debug.log` as `<redacted>` by both the host and the Python worker. Prose and Python code that quote a password are not masked. Sub-agents do not print tool arguments to stdout.

- **`section_rename(name, new_name)`**
  - Renames a section (`section.setName(new_name)`), pre-checking for empty `new_name` and duplicate names (`SwXTextSection::setName` throws an empty `RuntimeException` on duplicates).

- **`section_set_margins(name, left_mm?, right_mm?)`**
  - Sets `SectionLeftMargin` / `SectionRightMargin` (`-999.9` to `999.9` mm) in separate `setPropertyValue` calls because `SwXTextSection::Impl::SetPropertyValues_Impl` rebuilds `RES_LR_SPACE` from the old format attributes on each property and would drop the first if sent together. Values round to twips and results report read-back values.

#### Later phases (not implemented; same granular rule)

`section_set_link` / `section_clear_link`, `section_set_dde`, `section_set_footnote_scope`, and background graphic tools — each as its own tool, not bundled into `section_create` or a generic property setter.

#### References

- TextSection service: [api.libreoffice.org TextSection](https://api.libreoffice.org/docs/idl/ref/servicecom_1_1sun_1_1star_1_1text_1_1TextSection.html).
- User-facing guide: [help.libreoffice.org "Using Sections"](https://help.libreoffice.org/latest/en-US/text/swriter/guide/sections.html).
- Existing read tools: [`plugin/writer/structural.py`](../../plugin/writer/structural.py).

### 5.4 Writer nested tables — status and remaining work

Create/delete of nested `TextTable`s is implemented (`table_insert` with `parent`+`cell`,
`table_delete` by name). The follow-on holes from that work are now closed as follows.

**Shipped**

- **Host-cell text beside a nested table.** `table_set_cell` enumerates the cell’s
  `XText` and rewrites **direct** paragraph siblings only (first para gets the text;
  extras are cleared; no paragraphs → `insertString` at `getStart()`). It does not
  `setString` the whole host cell. Reads of a host cell (`table_get_cells`, `old_text`)
  use the same direct-paragraph definition with `get_string_without_tracked_deletions`,
  so pending deletions stay hidden and a set/read round-trip agrees. Text inside an
  as-character frame is not host text: the write never clears it, so the read does not
  return it either. Do not use `table_set_cell` as a delete
  (`table_delete` by name).
- **Parent `cells` flatten.** `table_get_cells` returns host-paragraph text only for a
  host cell (`nested_in_cells` remains the flag). An empty host with only a nested table
  is `""`, not concatenated inner-table text. Writer results use `cells` / `cell_names`
  from `getCellNames()`; they do not return `matrix` (Draw still does).
- **HTML export copies nested `TextTable`s.** `_copy_cell_xtext` in
  [`plugin/writer/range_copy.py`](../../plugin/writer/range_copy.py) recreates an
  in-cell table via `copy_table(..., dest_text=dest_cell, ...)` and recurses (leaving out
  nested tables Accept All removes). Copy walks
  `getCellNames()` so a merged first row does not drop later cells such as D2 (layout
  helper stays in this shipped file, not `specialized.tables`). Cell images are copied
  across body range reads, header/footer reads, and page-style clones, leaving out cell
  images Accept All removes.
- **`apply_content` and `insert_at_target` use `edit_lock` (`table_protection.py`) as the single protection guard, refusing protected cells (including protected host cells), protected or linked sections, or (for replacements) hidden sections.**
  `raise_if_range_hosts_nested_table` (`table_nesting.py`) refuses an `apply_content`
  search/replace or `selection` write (a collapsed caret included) in a cell that hosts a nested
  table with `NESTED_TABLE_IN_CELL` (use `table_set_cell` / `table_*`). `edit_lock` checks `section_lock` (backed by
  `edit_locks.inventory_range_objects`: always refusing a protected section or protected
  index at an endpoint, an enclosed protected non-index section, and a linked section at an
  endpoint; and refusing only with `replacing=True` hidden or conditional sections, any
  unprotected index at an endpoint or any enclosed index, enclosed linked sections, nested
  sections, and section-boundary crossings) and protected
  cells with their host cells for `apply_content` (`search`, `selection` including object-selected
  carets, `end`, `beginning`, `start_anchor`/`end_anchor`, `dry_run`), `insert_at_target` (field,
  index, TOC entry, mail-merge field, frame, and OLE inserts), and Writer table mutations
  (`table_set_cell`, `table_manage_structure` delete, `table_delete`, `table_merge_cells`, `table_insert`).
  `target='full_document'` is not policed for
  nested tables (a full rewrite is supposed to replace the document), but it refuses when the
  document has any hidden or conditional section (`HIDDEN_SECTION`; a full read returns hidden text and
  re-importing it would drop the condition or make the section visible or delete it), protected non-index section
  (`PROTECTED_SECTION`, a read-then-write would replace them without their protection), any document
  index (`DOCUMENT_INDEX`, since a full rewrite would flatten it into plain text), any body table
  with a protected cell (`raise_if_protected_cells`: `CELLS_PROTECTED`, since it would delete or strike the table), any leading table that is another author's pending insertion while recording (`TABLE_DELETE_NOT_TRACKABLE`), or pending tracked insertions
  or deletions by anyone while Track Changes is off (`PENDING_TRACKED_CHANGES`; recorded rewrites keep other
  authors' deletions and stack on their insertions) outside headers and footers and the tables and frames in them. A visible
  leading non-index section is replaced with new content placed outside it. `target='selection'`
  refuses when the range starts in a table and ends outside it (`SELECTION_SPANS_TABLE`) or
  when a floating image, shape, frame or OLE object, several objects, or a cell block is selected, or the view
  has no caret (Print Preview) (`SELECTION_NOT_TEXT`); one selected as-character object inserts right after it
  (or after its paragraph for block content). Body
  search-replace is not treated as a host-cell wipe just because the document has top-level tables.
- **Picture links in body write-back.** Wrapping a picture's placeholder wrapper in `<a href>` (with no other text inside the `<a>`) sets `HyperLinkURL`, `HyperLinkName`, and `HyperLinkTarget` on the restored picture; removing the `<a>` clears all three. Link changes also apply to a picture that survives the edit; that change is not a tracked change, so Undo reverts it and Reject All does not. A linked picture inside a text link splits the text link around it.
- **`apply_content` verifies table imports and rejects bad regex early.** Any insert/replace whose content contains `<table>` compares the table count immediately around the HTML import (after any clearing) and returns `TABLE_INSERT_FAILED` when no table was added; a closed document is `DOCUMENT_DISPOSED`, not "no tables". The check runs inside the edit's undo group (and per match for `all_matches`, plus header/footer HTML writes), so a failed table insert is rolled back, review redlines included, and the document is left as it was. `target='search'` with `regex=true` and a pattern LibreOffice's ICU engine rejects (checked with the `TextSearch2` service; Python-only syntax such as `(?P<name>...)` is rejected, `\p{Lu}` is accepted) returns `INVALID_REGEX` before any matching, the same code `dry_run` reports.
- **Math formula import failure reporting.** Any formula failure across attempted math blocks reports `math_objects` at top level and adds a `MATH_IMPORT_FAILED` warning diagnostic: a failed conversion leaves the literal fallback text; a formula whose position was lost leaves nothing, and the warning says so.
- **Search needle normalization, exact-first ladder, lenient diffing, anchors, and miss reporting.** Literal search returns top-level `normalized_old_content` (HTML and export annotation spans stripped, NFC-normalized, soft hyphens removed to match LibreOffice's regex search mode (a replaced or previewed match still takes in the soft hyphens touching it, at each edge no more than the raw `old_content` has there and none that a pending deletion strikes; with `all_matches`, neighbours that would then overlap stay as found), horizontal whitespace runs collapsed while **keeping leading/trailing spaces as match context**, quotes and dashes preserved). HTML needles also drop export heading numbers and text-frame contents. Keeping edge spaces applies to every `prepare_old_content` / `normalize_search_string_for_find` consumer (`apply_content` `old_content` and `start_anchor`/`end_anchor`, `apply_style`/`format_text` `target='search'`, and `page_insert_break` `before_text`/`after_text`). Edit and anchor tools try exact case with exact quotes and dashes first; if nothing matches, they fall back to folded quotes and dashes (only when the needle has at least one letter or digit), then case-insensitive exact, then case-insensitive folded, retrying with decoded HTML character references (e.g. `R&amp;D`, `&lt;u&gt;`) and NFC/NFD alternations when the literal form misses. When every literal pass misses, a needle (or start/end anchor) equal to a whole body paragraph's visible text matches it. A whole body paragraph matched by a tighter pass also beats a looser hit elsewhere, except for needles with an edge space or a formula. Fields and cross-references count as shown, as do note labels and content-control text; formulas are left out. A needle starting or ending inside such an object, or covering only part of the paragraph, still misses. Passing `case_sensitive` explicitly fixes the case level while keeping quote/dash folding; `regex=true` uses strict ICU matching with no folding or edge stripping. On plain-text `apply_content` search replaces, `record_preserve_replace` applies `project_lenient_replacement` so edge spaces on `old_content` act as match context (a deletion takes one separating space, and a stray edge space on `old_content` alone is preserved on a non-empty replacement) and untouched curly quotes, dashes, case, tabs, NBSP/exotic spaces, space runs, and soft hyphens stay in their document form (as do the spaces beside a matched line break). Block HTML writes over a match (or an anchor span) that leaves only manual line breaks, or for `old_content` also plain horizontal whitespace, between it and the paragraph edges expand to the full paragraph, so the write neither splits the paragraph nor doubles its edge line breaks. Beside a checkbox, drop-down or text form field, edge blanks the match left in the document are not written again. Anchor spans (`start_anchor` + `end_anchor`) end at the first `end_anchor` in the same text starting at or after `start_anchor`'s start and ending at or after its end (identical spans advance to the next occurrence; an `end_anchor` ending strictly inside `start_anchor` is refused with `ANCHOR_OVERLAP`). An `old_content` spanning more than half the visible document body returns an error directing callers to `target='full_document'`. A multi-paragraph needle never matches across a table. A manual line break in a literal needle matches with or without horizontal spaces beside it, so a block read as `<p>one <br/> two</p>` can be sent back as `old_content`. A needle that runs across paragraphs may also contain line breaks: each `\n` matches either a paragraph break or a manual line break, so a read block pair like `<p>a</p><p>one <br/> two</p>` can be sent back as `old_content`. A search miss reports the closest matching passage across body, tables, text frames, headers, and footers along with the first differing character, or notes when the text exists in visible body text across a field, embedded object, manual line break, or document index.
- **Nesting through a frame or section.** Discovery walks the host cell’s
  `XEnumeration` and as-character `TextFrame` portions (a frame in a cell is
  not a sibling of the paragraphs — probed). The parent is still that
  **host cell**. Table-in-table stays direct parent only — no ancestry walk.
  A frame that is not in the cell’s XText is not hosted there;
  `table_set_cell` replaces the cell's text in place and keeps that anchored
  frame (and any table inside it).

**Still open / out of scope**

- Per-cell formatting.
- `table_set_cell` on a host cell does not rewrite paragraphs **inside** a frame or
  section (those are a different `XText`).
- No surgical HTML rewrite of a host cell that keeps the inner table — the apply path
  refuses instead of trying to preserve through `setString("")`.

### 6.9 Feature: Structural Integrity & Object Preservation

WriterAgent must ensure that rich document objects—images, shapes, charts, and OLE objects—are not lost during bulk document transformations (e.g., "translate the whole document").

#### The Challenge: The "HTML Destruction" Problem
When the agent uses `get_content(scope='full')` and then `apply_content(target='full_document')`, it effectively performs a "destructive update." 
1.  **HTML Export**: LibreOffice's HTML filter extracts images to temporary local files.
2.  **LLM Cycle**: The LLM receives text and image tags (`<img src="...">`) but lacks the actual binary data.
3.  **Destructive Apply**: `target='full_document'` clears the document before importing the new HTML. If the image links are broken or the objects were "shapes" (which aren't well-represented in HTML), they are gone forever.

#### Strategy 1: Tokenized Placeholder Protocol (Recommended)
This approach "protects" objects by replacing them with stable markers that the LLM is instructed to preserve.
*   **Export (Tokenization)**: Before the HTML is sent to the LLM, the `FormatService` scans for `GraphicObjects` and `CustomShapes`. It replaces them in the HTML with tokens like `[[WA_OBJECT_IMG_001]]` and stores the original UNO object references in a session-bound lookup table.
*   **Preservation**: The system prompt instructs the agent: *"You will see object markers like [[WA_OBJECT_*]]. These represent images and shapes. You MUST preserve these markers in their exact relative positions during translation or editing."*
*   **Import (Restoration)**: During `apply_content`, the system intercepts the tokens and re-inserts the **original** UNO objects from the lookup table at the correct anchors. This ensures binary data and complex shape properties remain identical.

#### Strategy 2: Structural Paragraph Patching (The "Non-Destructive" Path)
Instead of replacing the whole document, the agent uses its structural awareness to perform surgical edits.
*   **Workflow**: The agent uses `get_tree` to identify paragraph and heading blocks.
*   **Batching**: It translates the document block-by-block (similar to the "Batch Section Rewriting" feature).
*   **Application**: It uses `target='search'` or `target='selection'` to update the text within specific ranges.
*   **Integrity**: Because the agent never calls `full_document` replace, any images anchored "To Page" or "To Paragraph" that were not part of the edited text remain perfectly untouched.

#### Strategy 3: Base64 embedding (export default; optional in tool output)
The XHTML read path embeds graphics as `data:image/...;base64,...` in the HTML. By default, `get_content` **strips** those payloads and blanks linked picture wrapper `src` URLs (`include_images: false`), while each wrapper's `id` carries the picture through a write-back. Pass **`include_images: true`** when the agent needs the embedded bytes or linked picture URLs (small assets only — large images blow token budgets).

**Pictures a write adds:** LibreOffice's HTML import links every `<img>` that has a file or web address. `insert_html_fragment_at_cursor` therefore stores the pictures each Writer write added (`store_imported_pictures` in [`image_tools.py`](../../plugin/writer/images/image_tools.py)), by the same rule as `image_insert`: temp and cached files are stored, a user's file stays a link in the body, and everything in a header or footer is stored. A loaded web picture is stored as a PNG copy. A file that could not be loaded (missing, unreadable, or on a file server with no local path) stays a link and adds an `IMAGE_FILE_MISSING` warning. Pictures already in the document are not touched.

### 6.7 Cross-cutting Enhancements

- **MCP / API opt-in (shipped):** Config option `mcp.tool_exposure_mode` (`plugin/mcp_server/module.yaml`, read by `_tool_exposure_mode` in `plugin/mcp_server/mcp_protocol.py`) controls specialized tool exposure in `_mcp_tools_list` and `_exclude_tiers`: `direct_flat` lists `specialized` tools directly on `tools/list`, `direct_discovery` advertises `tool_find` (`plugin/doc/find_tools_tool.py`) and allows direct calls by name, and `delegate` keeps the core-only list with `delegate_to_subagent`.
- **Review domain:** Optional `delegate` domain for **track changes** + comment workflows if the main list should shrink further; see [§6.8 Track changes](#68-track-changes-specialized-toolset) for UNO entry points.
- **Limits:** Tune `max_steps` / timeouts for the sub-agent; add telemetry on which domains are used.
- **Documentation:** Keep `[AGENTS.md](../../AGENTS.md)` in sync when behavior or entry points change.

---

## 7. Summary


| Concern                   | Mechanism                                                               |
| ------------------------- | ----------------------------------------------------------------------- |
| Smaller default tool list | `exclude_tiers` default in `ToolRegistry.get_tools` / `get_schemas`     |
| Domain grouping           | `ToolWriter*Base.specialized_domain` + `tier = "specialized"`           |
| User/model entry point    | `delegate_to_subagent` (`tier = "core"`, async)       |
| Sub-agent completion      | `final_answer` (`tier = "specialized_control"`)                         |
| Prompt teaching           | `SPECIALIZED_DELEGATION_TEMPLATE` in `prompts.py` + `DelegateToSubagent.description_for_services` |
| Execution by name         | Unchanged `execute()` — tier only affects **listing**, not **dispatch** |


This design trades a second LLM hop (delegation) for a **cleaner main conversation** and **safer tool choice**, while preserving a path to **full** Writer automation per domain. Implementation status, infrastructure, priorities, phased roadmap, and the LO API coverage map are consolidated in [§5 Implementation status and feature coverage](#5-implementation-status-and-feature-coverage).

---

### 8.1 Possible Feature: Batch Section Rewriting

WriterAgent includes a "Batch Section Rewriting" mode that allows users to apply a single instruction to an entire document in one pass by intelligently chunking content based on heading structure. **This feature is an adaptation of the structural parsing logic found in the LibreAI project.**

#### The Concept
Instead of blind, whole-document processing, this feature parses the document into logical sections using `OutlineLevel`. This approach, **pioneered in LibreAI's `DocumentParser.cpp`**, allows for a "review-and-apply" workflow that respects the document's structure rather than treating it as a raw string of text.

#### Implementation (Ported Logic)
WriterAgent uses a generator pattern in `plugin/writer/outline.py` that mirrors the structural detection logic originally implemented by the LibreAI team.

```python
def get_batch_sections(ctx, doc_model, scope_level=0):
    """
    Yields sections of the document.
    scope_level: 0 = Paragraphs, 1 = H1 only, 2 = H2 only, etc.
    """
    paragraphs = doc_model.Text.createEnumeration()
    current_section = None

    while paragraphs.hasMoreElements():
        para = paragraphs.nextElement()
        level = para.OutlineLevel

        # Detection logic: check OutlineLevel to start a new section
        if level > 0 and (scope_level == 0 or level <= scope_level):
            if current_section:
                yield current_section
            current_section = {
                "title": para.String, 
                "level": level, 
                "ranges": [para] # Store XTextRanges for later application
            }
        elif current_section:
            current_section["ranges"].append(para)

    if current_section:
        yield current_section
```

#### FSM Integration
We introduce a `BatchRewriteState` in `plugin/chatbot/tool_loop_state.py`.
1. **Trigger:** The FSM enters this state when the user invokes a batch instruction (e.g., `/batch Rewrite for clarity`).
2. **Execution:** The state machine iterates through the generator output. Each section is passed to the worker pool (`plugin/framework/async_stream.py`).
3. **Application:** When the worker returns, the FSM uses `apply_content` on the original `XTextRanges` to update the document, preserving existing bold/italic/style attributes.
4. **Flow:** The state machine automatically sequences to the next section or pauses for user approval if "Review Mode" is enabled.

#### UI Updates
The existing sidebar chat interface updates its status label to provide feedback: 
- `[Batch] Rewriting section 1/15: "Introduction"...`
- `[Batch] Applied. Moving to "Methodology"...`
This provides clear progress tracking without needing a complex new dialog.

**Velocity Advantage:** Because WriterAgent already has the async worker pool and HTML/Plain-text apply logic, this feature only requires the chunking generator and a new FSM loop.


## 8.2. Prior art: Kyber (Interlink Bridge)

Review of `Kyber_Complete_v24/` (external reference, v2.4, local Ollama, EU/GDPR positioning). Kyber is **not** a peer architecture: it is an external **tkinter** paste-in/out assistant plus optional LibreOffice Basic macros, while WriterAgent is a native sidebar with UNO tool-calling. Kyber’s large `backend/` stack (kiosk, industrial IoT) is out of scope here.

**Already covered in WriterAgent (no need to copy):** local endpoint presets (`ENDPOINT_PRESETS`), extend/edit selection, `get_tree` / `apply_style`, indexes/TOC tools, page tools, Calc `detect_errors`, gettext i18n.

### 8.1 Ideas worth adopting (future)

| Priority | Kyber idea | WriterAgent direction |
| -------- | ---------- | --------------------- |
| High | **Task presets** — one-click prompts for improve, business letter, administrative notice, meeting minutes, Calc explain/budget/report (see `PROMPTS` in `kyber_for_libreoffice_v24.py`) | Sidebar chips or menu items + `task_templates` resources; reuse `LlmClient` / selection paths — not a new HTTP stack |
| Medium–high | **Document Cleaner workflow** — LLM JSON analyze → cleanup profile (letter / report / minutes / notice / custom) → human preview → apply | New **structure cleanup** specialized domain or wizard: analyze → preview → UNO via `apply_style`, indexes, page tools. **Do not** ship Basic macros as the primary path |
| Medium | **HCB (Human Commit Boundary)** — explicit preview before bulk structural edits | Confirmation panel before first mutation in a cleanup batch (similar to web-research approval in `panel_factory.py`) |
| Medium (niche) | **Behördenhelfer** — block-by-block official-document form (`extras/behoerdenhelfer_v2.html`) | Optional XDL/HTML sidebar for EU public admin; defer unless product targets that segment |
| Low | Local **Ollama onboarding** copy (`check_ollama`, recommended model sizes) | Enrich connection-error / first-run hints in settings |

Smallest ROI if implementing later: **presets only**, then Cleaner wizard.

### 8.2 Document Cleaner → existing tools

Kyber generates LibreOffice Basic from analysis JSON (`headings`, `body_paragraphs`, etc.). WriterAgent should orchestrate the same outcomes with UNO:

| Kyber macro operation | WriterAgent tools |
| --------------------- | ----------------- |
| Heading styles by paragraph index | `get_tree` + `apply_style` |
| Remove direct formatting on body paragraphs | Styles domain / agent recipe (may need an explicit tool) |
| Insert TOC | `indexes` specialized tools (`ContentIndex`) |
| Page break / first page on H1 | [`plugin/writer/page.py`](../../plugin/writer/page.py) |
| Table header row styling | Table tools |
| Footer page number | Page / header-footer tools |

**Gap:** Kyber’s single-shot JSON analysis and profile → operation list is an **orchestration** layer, not missing low-level UNO capability.

### 8.3 Not worth porting

- Standalone tkinter app or paste-only workflow
- Basic macro generator as default delivery (locale-fragile: `Überschrift` vs `Heading`)
- `kyber_backend_v5` / `kyber_nano` (kiosk, team DB, OPC-UA, MQTT)
- Duplicate Ollama/LM Studio preset list
- Shallow LO Python macros in `install/kyber_linux_setup.sh` (subset of extend/edit selection)

### 8.4 Deferred ideas (follow-up triage, Nov 2026)

These came out of the November 2026 follow-up triage (`217-followups-triage.md`). They are worth doing at some point but are not scheduled.

- **Chat answers that never edit the document (item 139).** Sometimes the model answers a Writer request with JSON or HTML in the chat and leaves the document unchanged. Options: a prompt-only fix checked with `make eval-ab`, or parsing fenced tool JSON in `llm_client`. An automatic follow-up round shipped in #3551 and was removed, because its edit-intent detection was English-only and it pushed read-only requests (such as quoting the selection back) into edits. The prompt fix with an eval comes first.

- **`get_image` when vision support is unknown (item 252).** When `has_native_vision` settles to unknown for a custom host, `get_image` stays visible. The open question is whether to hide it in that case or keep it, since many unknown hosts do support vision.

- **Image orientation values (item 344).** In `plugin/writer/images/images.py`, the `hori_orient`/`vert_orient` description mentions raw UNO integers but the schema only allows strings. Either widen the schema to strings and integers, or drop the integer path and its description text. String values such as `left`, `center` and `right` are easier for models.

---

## 9. References

For complete LibreOffice Writer UNO API documentation:

- [Official LibreOffice API Reference](https://api.libreoffice.org/)
- [LibreOffice Developer's Guide](https://wiki.documentfoundation.org/Documentation/DevGuide)
- [LibreOffice Development Tools](https://help.libreoffice.org/latest/en-US/text/shared/guide/dev_tools.html)
- [NOA-libre: UNO API wrappers](https://github.com/LibreOffice/noa-libre)

For recent feature additions:

- [LibreOffice 26.2 Release Notes](https://www.howtogeek.com/libreoffices-first-big-update-for-2026-has-arrived/)
- [LibreOffice 26.2 New Features](https://9to5linux.com/libreoffice-26-2-open-source-office-suite-officially-released-this-is-whats-new)


## Open

- `[fidelity M few]` Section tools for file link, DDE, footnote/endnote scoping and background graphics, each as its own single-purpose tool. (§ Later phases (not implemented; same granular rule))
- `[feature M many]` AutoText tools and richer multi-level TOC enhancement. (§ Domain, modules, and extended LO surface)
- `[fidelity S few]` Text frame x/y positioning, image watermarks, and `embedded_edit` for the OLE domain. (§ Domain, modules, and extended LO surface)
- `[fidelity S few]` Mail merge via email, labels and envelopes (only file and printer output exist). (§ Domain, modules, and extended LO surface)
- `[fidelity M many]` Per-cell table formatting and surgical rewrite of a host cell that keeps its nested table. (§ Still open / out of scope)
- `[fidelity S few]` Table-set-cell inside a frame or section within a host cell. (§ Still open / out of scope)
- `[feature L many]` Tokenized placeholder protocol so whole-document rewrites keep images, shapes and OLE objects. (§ Strategy 1: Tokenized Placeholder Protocol (Recommended))
- `[feature L many]` Batch Section Rewriting mode that applies one instruction per heading section with review or apply flow. (§ 8.1 Possible Feature: Batch Section Rewriting)
- `[feature M many]` One-click task presets (improve, business letter, minutes and similar) in the sidebar. (§ 8.1 Ideas worth adopting (future))
- `[feature L many]` Document Cleaner workflow: analyze, choose profile, preview, then apply via style, index and page tools. (§ 8.2 Document Cleaner -> existing tools)
- `[idea M many]` Confirmation panel before the first mutation of a bulk structural cleanup batch. (§ 8.1 Ideas worth adopting (future))
- `[eng S few]` Better local Ollama onboarding and connection-error hints in settings. (§ 8.1 Ideas worth adopting (future))
- **Tables (post-1.0):**
  - `table_set_cell` and cell resets still refuse notes (`TABLES-06`, `SPECIALIZED-04` / `NOTES-11`, Fable writer edge-case review 2026-11-30, R15 and D10; see `~/Desktop/Python/wa-reviews/writer-edge-cases-2026-11-30/TRIAGE-chief.md`) [4323]; do proper rich editing for `table_set_cell` (multi-paragraph or `\n`-splitting rich cells, except checkboxes and drop-downs, which it writes around) and the remaining refused `footnote_edit` cases (notes with fields, links, character styles, several paragraphs, and untracked whole-note rewrites) instead of refusing, likely through the same write path `apply_content` uses.
  - Recorded whole-cell rewrite that keeps a note's number: strike and insert on each side of the note instead of refusing (`apply_content` would want it too) [4409]; add tests for the partly edited number and the note nested in a content control on `table_set_cell` [4412].
  - A tall cell with text plus a comment or image gets the "copy the text" advice and loses the object [2552]. A frame anchored in a protected cell is not seen by the host walk [2608].
  - `TABLES-10`, `-12`, `-13` and `-14`: `-13` is a prompt fix and `-14` is a `target=beginning` guard on documents that start with a table [3501].
  - Probe whether a `VALUE` or `FORMULA` cell can hold several paragraphs [3595].
  - Make `CELL_TEXT_IS_PENDING_DELETION` name the line in a multi-line cell [3795].
  - A plain table enclosed by a `selection` or `full_document` write is renamed `Table1` [3746]; when a write changes the number of tables, every enclosed table gets a new `TableN` name (matching by content would be a design decision) [3808]; recorded writes never restore the original table name [4176].
  - Formatted tables nested inside cells are not seen by the table-formatting check [3751]; a formatted nested table at the start of a leading cell is not checked [3598].
  - Cell-level `data-lo-style` tokens [4067] (decision E5 in DO-NOW-1206b); a body holding only struck leading tables skips the cell-style restore [4068]; the nested table in `table_nested_and_multipar` `record_full` is still misplaced [4069]; restoring styles on tables whose shape changed stays out of v1 [4130].
  - `table_get_cells` shows a struck paragraph break in a cell as a line break while search and Accept All do not [4094].
  - Selection and header/footer recorded replaces still count struck tables when pairing; probe a second recorded selection replace over the same table [4173]. A same-author take-back loses the agent's restored cell styles [4174]. `delete_leading_tables` re-runs on leading tables that are already struck [4175]. A recorded `table_delete` of a host whose A1 holds a paragraph and then a nested table leaves two empty tables after Accept All [4180].
  - Leading tables in `full_document` are struck by `delete_leading_tables` before any snapshot, so a table-pairing fix for fields in re-imported table cells must snapshot them first [4414].
- **Footnotes, notes, and comments (post-1.0):**
  - The footnote label reaches the model as part of the selection text [2908].
  - `footnote_insert` into a frame, header, or footnote gives LibreOffice's raw error [2901].
  - Import notes back from XHTML read markup so full rewrites of footnoted contracts can go through instead of being refused [3923].
  - Notes inside split floating frames anchored in replaced text [3922] or inside text frames within a match [4047] are not inventoried; notes inside a top-level `MetadataField` are not inventoried [4005].
  - Superscript on a note's leading space: check the corpus for direct superscript with no character style [3925]; with Track Changes off, a large rewrite of a Word note refuses with "remap formatting" and the hint does not say the styled leading space is why [3926]; if users report superscript inserts in Word notes that also hold a styled word, clear only the words the write added [4056]; `reviewable-agent-edits.md` says the reset applies to search/anchor replaces in a note, while the code runs it wherever `run()` writes into a note [4051].
  - Notes: list the notes a match would delete in `dry_run` preview [4346]; use `note_label` in `OBJECT_IN_*` refusals [4347]; report recorded note strikes to the model as a separate "struck pending review" signal rather than `NOTES_DELETED` [4360, 4377]; with `all_matches`, an earlier match that deletes a note renumbers the notes later matches cover (probe it) [4331].
  - Comments in table cells of a struck block write and in header/footer region writes are not kept [4201]. NOTES-02 (`[ANNOTATION: …]` / `<span title="annotation">` written back as body text on block/full writes) stays open [3692, 4202].
  - `_iter_field_texts` skips unreadable enumerations [3570] and does not walk note bodies or header/footer texts outside the target, so a range bookmark token there would be left [4165]. `iter_xtext_paragraphs` and `iter_table_paragraphs` swallow read failures [3547].
  - Possible wording change to the `footnote_edit` tool description [4572].
- **Form fields and checkboxes (post-1.0):**
  - `forms.py:733` imports a raw fragment with `wrap=False`, so it has the unknown-tag exposure [3568]. Pass error codes through `form_generate`, and keep a useful step on `rich_html` import failures (`FU-CONTENT-CONTROL-3`).
  - The readers disagree on checkboxes and drop-downs: `get_document_content` HTML drops them and `table_get_cells` shows them [4430].
  - Checkbox glyphs: per-field resolution of mixed echoed and omitted glyphs (mixed request refuses today) [4438]; tie `CELL_TEXT_IS_PENDING_DELETION` to the struck text matching the request if a checkbox cell with a foreign deletion shows up [4439].
  - A checkbox already inside someone else's pending deletion still makes a broad recorded note rewrite refuse; decide whether struck fields are exempt [4601].
  - Cross-paragraph moves of a checkbox still refuse [4606]; two identical checkboxes may swap which named field sits in which slot [4622].
  - Range check on form `State` schema [4707].
- **Frames, images, charts, and embedded objects (post-1.0):**
  - `chart_upsert(position="cursor")` silently goes to the document end when the range is in a cell, frame, or header (`FU-CARET-INSERT-2`); restore the selection pin after a rolled-back edit (`FU-CARET-INSERT-2`); wording nits: chart "view cursor", footnote "insertion point" (rows 2389, 2390).
  - Put an embedded object back on write, or drop its wrapper marker when the object survives, instead of refusing (`FU-WRITE-MARKUP-3`); chart series / `embedded_edit` stubs (row 2464) only if they stay a small read-side fix (`FU-WRITE-MARKUP-3`); a text-frame or bare-shape wrapper write-back can split the host paragraph and shift following styles (`FU-WRITE-MARKUP-3`); images in table cells are cloned without the `removes_anchored` filter (`FU-STRUCK-READS-2`).
  - Frames: pictures could use the same transferable capture as frames [3521]; FRAMES-02 with Track Changes on [3522]; FRAMES-15 once a Word file with a rotated picture is in the fixtures [3523]; an edited frame or formula imports beside the surviving original [3538]; the mid-paragraph `AT_CHARACTER` refusal may be stricter than needed [3569].
  - `full_document`: page-anchored pictures are invisible to the inventory (FRAMES-13) [3582].
  - At-character objects in recorded replaces: an empty replacement still deletes the object on Accept [4186]; a second object at another point is lost [4187]; anchor-range and HTML search forms lose it, with `DN8-FRAMES-ACCEPT` [4188].
  - Paragraph-anchored drawing shapes in a selection write (`custom_shape_text` span) need their own probe [4059]; embedded objects (OLE, charts, floating math) unverified [4060]; multi-paragraph `target="search"` writes whose content came from a range read drop text frames [4061]; selection and range reads do not show text frames, and `XTextCopy` is not reachable from PyUNO [4063]; a block write trimmed to one paragraph with a frame is unprobed [4121].
  - Frames (#4441): the merge is still reachable when the preceding paragraph ends with the user's own pending insertion from the last minute [4326]; the `frame_at_paragraph` `record_paragraph` and `record_full` marks have other causes [4327].
  - Frames (#4455): slot-aware placement for table-only writes whose first cell starts with a list, quote or `pre` block [4404]; resolve XHTML ids in `recorded_replace_lock`, fail closed when `_capture_slot_frames` gets no transferable, restore the carried copy's frame name [4405].
  - `apply_language_change` skips the `findAll` fallback when a shape is selected [4693].
- **Headers, footers, pages, and sections (post-1.0):**
  - Each header get or set opens a hidden scratch Writer, about 1 s on Windows [3071].
  - `get_page_count`'s preview fallback returns 0 on Windows in Print Preview; needs a Windows probe [3169].
  - Header cell reads do not join partly struck paragraphs (`FU-HEADER-TABLES-6`); range/selection reads still hide an `AT_CHARACTER` logo at a deletion's end (`FU-HEADER-TABLES-6`); a live blank header paragraph round-trips as `\xa0` (`FU-HEADER-TABLES-6`); recorded header writes still leave blank paragraphs on Reject All or Accept All (`FU-HEADER-TABLES-6`); untracked header writes can carry leftover direct formatting (`FU-HEADER-TABLES-6`); a paragraph whose only pre-deletion content is an `AT_CHARACTER` frame is treated as live for style choice (`FU-HEADER-TABLES-6`); search header labels miss matches in a header table cell or frame (`FU-HEADER-TABLES-6`); check the header unlinked-inline picture URL if #3988 did not already close it (`FU-WRITE-MARKUP-3`).
  - `page_replace_header_footer_text` does not run the format-change guard, so a replace over another author's pending Format redline drops it [4225]; check its unrecorded half against `STYLES-02` and update `TRACK-CHANGES-CORRECTNESS.md` / `reviewable-agent-edits.md` [4196]; re-read the `page_set_header_footer_text` refusal wording after that [4226]; re-check `TABLES-03` / `CONT-04` after #4414 [4227].
  - Header clear stamps the first paragraph's size (PAGE-10) [3576]. `page_insert_break` reports success in a header, footnote, frame or multi-column section (PAGE-12), and a bare `<p>` in a header becomes `Text body` (PAGE-15) [3577].
  - User, Input, InputUser, conditional-text, hidden-text and cross-reference fields are turned into plain text on every `page_set_header_footer_text` write; add to `HEADER_FIELD_SPECS` or give a restore token if needed, keeping the warning [3973]. An nbsp after a User field: `text:user-field-get` is not a titled span, so `_FIELD_BREAK_RE` misses it (`_RECORD_FIELDS` leftover) [3936]. A real U+00A0 after an unstyled titled field still becomes a space on read, while after a styled field it is kept.
  - `full_document` can lose a leading plain section or rename sections (`FU-CONTENT-CONTROL-3`); a leading section loses its first paragraph (PAGE-08) [3583]; strip a redundant section wrapper using real section ids (PAGE-09) [3497]; check whether `full_document` should check linked or hidden sections at its own lock [3552].
  - A protected section inside a cell or frame that a body selection encloses (documented in `section_lock`) [3149]; a depth cap on `sections_at` [3150]; `section_lock`'s enclosure wording reads slightly off for `section_create` and the style tools [3238].
  - Fixed points: content controls need a LibreOffice-side look first [4383]; fieldmarks with command text in the node (Zotero or EndNote `ADDIN` citations) now have only the command text struck, so probe a Word document with citations [4388].
  - `_ANCHOR_ID_RE` (`edit_locks.py:884`) matches only quoted `id`/`name` values; an unquoted one fails closed with a refusal [4392].
  - A separate `RANGE_UNVERIFIABLE` code for enumeration failures in `range_contains_table`, if they ever appear in practice [3862].
  - Partial-write receipt for `document_set_properties` [4706].
  - `page_get_watermark` reports `UNSUPPORTED` on read-only documents [3007].
  - A restored page-count field loses `NumberingType` (`1 of 3` becomes `1 of C`) (`FU-HEADER-TABLES-6`).
  - `FU-CARET-INSERT-2` (rows 2365, 2367): image inserts still read the live view cursor, so a caret move during a slow generate lands in the wrong place; `run_inner_read_agent` can leak `selection_pin` onto a sibling document.
- `[eng M many]` Stop chat answers that put JSON or HTML in chat and leave the document unchanged, starting with a prompt fix checked by `make eval-ab`. (§ 8.4 Deferred ideas (follow-up triage, Nov 2026))
- `[fidelity S few]` Add `start` and `end` to the paragraph alignment enum so right-to-left text reads back correctly. (§ 8.4 Deferred ideas (follow-up triage, Nov 2026))
- `[idea S few]` Decide whether `get_image` stays visible when native vision support is unknown. (§ 8.4 Deferred ideas (follow-up triage, Nov 2026))
- `[eng S few]` Make the `hori_orient`/`vert_orient` image schema and description agree on strings versus raw UNO integers. (§ 8.4 Deferred ideas (follow-up triage, Nov 2026))
