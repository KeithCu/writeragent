# Brainstorming mode (sidebar-only)

Brainstorming is a **multi-turn design sub-agent** the user starts from the Writer sidebar mode dropdown. It explores ideas with the user, can use web and document research, and writes an **approved HTML design spec** into the active Writer document.

**Entry:** Writer deck → mode dropdown → **Brainstorming** → Send (first message sets the topic).

Brainstorming is **not** exposed to the main chat LLM (`delegate_to_subagent` omits `brainstorming` and `writing_plan` via `WRITER_SIDEBAR_ONLY_DOMAINS` in [`plugin/framework/prompts.py`](../../plugin/framework/prompts.py)).

**Exit:** `reply_to_user` with `brainstorming_finished=true` (and `spec_saved` when a spec was written) resets the dropdown to **Chat** (or **Writing Plan** when a spec was saved). Changing the dropdown away from Brainstorming mid-session cancels the in-progress session (history is kept).

**Not in v1:** Visual companion (browser mockups), Calc/Draw spec save.

---

## Flow

```mermaid
sequenceDiagram
    participant User
    participant Panel
    participant BrainstormSubagent

    User->>Panel: Select Brainstorming, Send topic
    Panel->>BrainstormSubagent: brainstorming_session (first turn)
    BrainstormSubagent-->>User: reply_to_user (HTML)
    User->>Panel: answer
    Panel->>BrainstormSubagent: next turn
    BrainstormSubagent->>BrainstormSubagent: brainstorming_save_design_spec
    BrainstormSubagent-->>Panel: reply_to_user (brainstorming_finished=true)
    Panel->>Panel: clear brainstorming mode
```

| Phase | Handler |
|-------|---------|
| Turn 0 | User selects Brainstorming; first Send sets topic |
| Turns 1..N | Panel routes Send to `brainstorming_session` (bypasses main tool loop) |
| Exit | `reply_to_user` + `brainstorming_finished=true` clears `_active_mode` |

Implementation: [`plugin/chatbot/brainstorming.py`](../../plugin/chatbot/brainstorming.py), [`plugin/chatbot/panel.py`](../../plugin/chatbot/panel.py), [`plugin/chatbot/send_handlers.py`](../../plugin/chatbot/send_handlers.py).

---

## HTML everywhere

All brainstorming outputs use HTML — no Markdown in tool arguments.

| Surface | Format |
|---------|--------|
| Sidebar (`reply_to_user`) | Single HTML string (`<p>`, `<h2>`, `<ul>`, …) |
| Saved spec (`brainstorming_save_design_spec`) | JSON **array** of HTML strings (same as `apply_content.content`) |
| Research shown to user | Sub-agent reformats plain-text web/doc results as HTML in chat |

Rules: [`HTML_FRAGMENT_RULES`](../../plugin/framework/prompts.py), [`SUB_AGENT_HTML_CONTENT_RULES`](../../plugin/framework/prompts.py), [`HTML_MATH_AND_LINK_EXAMPLES`](../../plugin/framework/prompts.py), [`WRITER_REVIEW_MODES_RULES`](../../plugin/framework/prompts.py), [`get_chat_response_format_instructions`](../../plugin/framework/prompts.py).

Example spec array:

```json
[
  "<h1>Design: Feature Name</h1>",
  "<p><em>Status: approved</em></p>",
  "<h2>Goals</h2>",
  "<ul><li>…</li></ul>",
  "<h2>Architecture</h2>",
  "<p>…</p>"
]
```

`brainstorming_save_design_spec` uses `target="end"` by default; `full_document` only when the doc is empty.

---

## Sub-agent tools

| Tool | Role |
|------|------|
| `brainstorming_search_web` | Public web research (plain text in; HTML summary out via `reply_to_user`) |
| `research_list_nearby_files`, `research_grep_nearby_files`, `research_delegate_read` | Same-folder document research |
| `get_content`, `get_tree`, `search` | Active Writer context |
| `brainstorming_save_design_spec` | **Only** document write path |
| `reply_to_user` | Continue conversation (smol final-answer tool) |
| `reply_to_user` + `brainstorming_finished=true` | End session |

Raw `apply_content` is **not** exposed to the brainstorming sub-agent.

---

## Prompt source

Adapted from [superpowers brainstorming](../superpowers/skills/brainstorming/SKILL.md) (not runtime-imported). The skill file is not loaded at runtime; excerpts are vendored into constants and few-shots.

| Superpowers section | WriterAgent adaptation |
|---------------------|------------------------|
| HARD-GATE | No document drafting/rewriting until `brainstorming_save_design_spec` |
| Anti-pattern “too simple” | Short designs still require approval |
| Scope decomposition | Flag multi-topic requests; one part per session |
| One question / multiple choice | `reply_to_user`, one question per turn |
| 2–3 approaches + recommendation | HTML `<ul>`, lead with recommended option, YAGNI |
| Design sections | goals, audience/purpose, outline/sections, flow, constraints, review criteria |
| Design for isolation | `DOCUMENT STRUCTURE` block in prompt |
| Existing codebases | Explore existing document structure/styles first; targeted fixes only |
| Spec self-review (4 checks) | Step 5 before `brainstorming_save_design_spec` |
| User review gate | Step 7 — review spec in document before `reply_to_user` with `brainstorming_finished=true` |
| Key principles | Folded into WORKFLOW steps (one question, YAGNI, 2–3 options, incremental approval, go back when unclear) |
| Visual companion | Not in v1 |
| Markdown spec + git commit | Replaced by HTML array in Writer document |
| writing-plans handoff | Optional transition to Writing Plan sidebar mode after spec save |

Instructions: `BRAINSTORMING_SUB_AGENT_INSTRUCTIONS` via `run_domain_sub_agent` → `get_sub_agent_instructions(base_instructions, tool_names=tool_names)` in [`plugin/chatbot/sub_agent_tools.py`](../../plugin/chatbot/sub_agent_tools.py) (which appends `SUB_AGENT_HTML_CONTENT_RULES`, `HTML_MATH_AND_LINK_EXAMPLES`, `WRITER_REVIEW_MODES_RULES`, `get_chat_response_format_instructions()`, and `format_humanizer_guidance_prompt_block()`). Few-shots: `BRAINSTORMING_EXAMPLES` in [`plugin/chatbot/smol_examples.py`](../../plugin/chatbot/smol_examples.py) (approaches, section approval, self-review, full spec save).

---

## Tests

[`tests/chatbot/test_brainstorming.py`](../../tests/chatbot/test_brainstorming.py) — delegate enum exclusion, `brainstorming_save_design_spec` HTML passthrough, smol examples.
