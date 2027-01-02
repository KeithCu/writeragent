# Chat with Document: Sidebar Panel Implementation Guide

**Entry point:** [AGENTS.md](../../AGENTS.md) points here for sidebar/chat work. Area-specific rules also live in module docstrings under `plugin/chatbot/`.

**Goal:** Move "Chat with Document" from a menu item to a sidebar panel (or right-dockable toolbar) so users can have it persistently visible on the right side of Writer.

**Current state:** The sidebar panel is **working**. "Chat with Document" appears in the WriterAgent deck in the sidebar with Response area, Ask field, and Send button. There is no separate "Chat with Document" menu item in `Addons.xcu` (Edit Selection / Extend Selection remain menu and hamburger actions). Opening the sidebar writes `WriterAgentSessionID` and `WriterAgentSessionURL` on the document; those writes run inside `keep_unmodified`, so a file that started clean stays unmodified and Close does not ask to save. Once the user sends a message into a document-scoped chat (not Librarian, which is profile-global), `mark_untitled_document_modified` marks an untitled document modified so Close prompts to save and opening another file does not replace it (`framework/source/loadenv/loadenv.cxx:1522-1566`); saved documents are left alone. Save stamps `WriterAgentSessionURL` on `OnSave` before the package is written. Save As still reports the previous URL at `OnSaveAs`, so the sidebar stamps the new URL in memory on `OnSaveAsDone` inside `keep_unmodified`, rebinds Chat and Web Research history to that file, and the next ordinary save writes the stamp through `OnSave`.

In-chat `/` **popup** is a toolkit listbox window parented to the Ask peer (prefix filter, LRU, Esc/arrows/Tab/Enter); `ENABLE_SLASH` is on in `slash_popup.py`. Tier 1 presets also run on Send via `slash_commands.py` (rewrite / answer / local router). Full list: [slash-commands.md](slash-commands.md).

### Main chat: sidebar reply vs document edit

The sidebar is a **chat window**: assistant text is stored in session history and shown in the Response area (HTML when `rich_text_control_sidebar` is on). That is separate from **editing the open document**, which the **main** Writer agent does with **`apply_content`** (and related read/search tools).

| User intent | Main agent action |
|-------------|-------------------|
| Answer, explain, discuss without changing the doc | Assistant **chat reply** only |
| Look up public or local file info (no doc edit) | Delegate **`web_research`** / **`document_research`**, then chat summary |
| Write, draft, replace, or translate into the document | **`apply_content`** (and reads as needed) |
| Research then write (e.g. web report in the doc) | Delegate research (sub-agent returns **plain text** in `result`), main agent formats HTML and **`apply_content`** in the same send |
| Large edit plus acknowledgment | Tool call(s) + **brief** chat confirmation |

Prompt text lives in [`plugin/framework/prompts.py`](../../plugin/framework/prompts.py): blocks are ordered to match runtime assembly in `get_chat_system_prompt_for_document` (see [Chat prompt constants](#chat-prompt-constants) below). Key pieces: **`SIDEBAR_VS_DOCUMENT`** (routing: questions, researched or not, are answered in the sidebar; document content goes through `apply_content`) and **`WRITER_CORE_DIRECTIVES`** (file-research delegation), composed by **`get_chat_system_prompt_for_document`**. The sidebar factory seeds that call with the panel component context; each later send refreshes through `ChatSession.refresh_document_context` with the same context, so vision, peer, and profile injection are present from the first turn (a `memory_upsert` save shows from the next send, with no mid-turn refresh because `memory_upsert` is not a document edit). Task-writing rules live once on `delegate_to_subagent`'s `task` parameter (`DELEGATE_SPECIALIZED_TASK_PARAM_HINT`), and the system-prompt block lists domains only; per-domain detail is injected on the sub-agent at runtime ([`specialized_base.py`](../../plugin/doc/specialized_base.py)). **Sub-agents** (web research, librarian, specialized delegate) use different completion tools (`final_answer`, `reply_to_user`, delegate `task`)—not this routing block.

**Selection actions** (Edit Selection / Extend Selection from the menubar or sidebar hamburger) stream text edits via `selection.py` without tool-calling.

**Sidebar mode dropdown** (Chat, Image, Web Research, …, Librarian last) is session-only and is **not** persisted to `writeragent.json`. On load the panel selects **Librarian** the first time (`chatbot.librarian_invoked` / `librarian_default_mode`), otherwise **Chat**. An empty `USER.md` does not choose the mode. Chat and Web Research histories are per document; Librarian uses a fixed session id in the same history DB (one transcript per LibreOffice user profile). Switching modes swaps the active `ChatSession` and does not mix transcripts. The combo is ignored while a send is busy. Librarian handoff still calls `apply_mode` directly. Each send is one `TurnController` (`begin_send_turn`, before any worker). The queue, HTML stripper, and document model captured at spawn live on that controller. Workers enqueue on it and do not append to `session.messages`. After abort, enqueue is a no-op. Stop or the next send aborts the controller. The sidebar paints `session.messages`. `begin_send_turn` stores `TurnController.send_start_msg_count` as the length of that list. TTS speaks the last assistant row only when the list is longer than that count. Send completion uses `TurnController.outcome` (`SendOutcome | None`); the status bar reads `send_outcome_terminal_display`, and with no live turn the value lives on `_orphan_send_outcome`. A send or peer drain that raises stores `current_turn` in the `except`; the deferred close writes `[Error: …]` only when that same controller is still current and `same_messages()` is true. If the capture is not a controller and no turn is current, the close uses `_start_local_error_turn`. A different current turn does not get the line. If `_do_send` raises after clearing Ask, the typed text is put back only when `stored_user_row()` is false. Stop commits the open assistant row, appends one cancelled tool row for each tool call that has no tool row (a running tool cannot be killed; its later result is discarded, and document side effects may still land), then writes `[Stopped by user]` as an ordinary assistant message. A Stop handled during send set-up, after the user row is stored and before a stream starts, is closed the same way from `_close_turn_ui`. If the turn ends before the user row is stored on the normal chat path, the typed prompt (or slash command text) is restored to Ask when Ask is still empty and, when Stop was requested, the status is set to `Stopped`. An external-agent send that fails before the user row is stored (a document-context error or an unavailable backend) puts the typed text back in Ask the same way. Answered calls are found with `compaction.tool_rows_after`, which skips the folded tool-line open rows; `messages_for_llm` sends one result per tool id. `session_for_turn` is that session until the send drain drops the controller. An async tool closes over the execute function, model, and controller from the spawn that started it. Sub-agent chat lines and web-research approval `put` on that controller. Clear and a mode change abort the turn first, then replace the list or the session. The image-model combobox is read only when the spawned tool is image_generate. If that read fails, the tool still runs with the arguments it was given. The sidebar text and image model combos commit to config and LRU only on item select, focus lost, or Send (never per keystroke), and `next_model_lru_list` / `drop_typed_partials` run before the trim to 10 to drop partial-keystroke entries one character shorter than a newer entry only when they belong to a group of three or more one-character-apart ids (preserving real pairs such as `openai/gpt-oss-20b` / `openai/gpt-oss-120b`). A background catalog repaint or `config:changed` refresh replaces only the list items when the box holds uncommitted typed text for the same endpoint, so the text and caret are untouched.

Stop with no open row and no unanswered tool call stores `No response.`, then the stop line. An agent-backend Stop stores the accumulated answer text rather than the open row, because that row also holds tool lines and thinking. A second close on that same turn does not write another No response. or another stop line. Clear latches Stop, drops delegate-domain state, and when the cleared transcript is the one the agent answers, forgets the kept ACP session so the next message starts a new one; later chunks are not painted onto the wiped transcript. `SEND_COMPLETED` still clears `has_text`; the drain then reads the Ask box so a draft typed during the reply stays Send. The first paint, a mode change, and Clear all repaint through `SendButtonListener.render_session_messages(session, greeting=...)`. A greeting of None keeps the one the rich widget shows, and a rich paint that raises leaves the plain transcript in the rich control.

**Image mode** skips the chat LLM and calls `image_generate` from [`send_handlers.py`](../../plugin/chatbot/send_handlers.py). No selection: text-to-image insert. Selected document graphic: `source_image='selection'` (img2img + replace in place). Chat/specialist img2img steering is a separate path. Success stores the `[image_generate: …]` note as the assistant row so reopen still has it. Librarian, brainstorm, writing-plan, PPT, deep research, and shallow research do the same when the tool returns `status=error`: the painted error is the assistant row, and the turn is not left unanswered when the handler returns to Ready.

### Reasoning (`[Thinking]`) and tool calls

During a **tool-loop** send, the sidebar can show provider reasoning under `[Thinking]` while tools still run from native `tool_calls` (or content fallback parsers)—reasoning text is never parsed as a tool invocation. Reasoning is **display-only** for that turn: it is not written into session messages for the next API round (only `content` + `tool_calls` are). That matches common OpenAI-compat streaming behavior; provider docs often ask clients to echo reasoning back on later tool-loop turns for quality on reasoning models—a possible future change, not current behavior.

See [../framework/streaming-and-threading.md](../framework/streaming-and-threading.md) §§3.3–3.4 for implementation paths and notes to revisit.

## Chat prompt constants

File layout in [`prompts.py`](../../plugin/framework/prompts.py) is Generic, then Writer, Calc, Draw, then Assembly. Writer main-chat blocks in the Writer section still follow runtime assembly in `get_chat_system_prompt_for_document` (persona → chat format → core directives → translation → usage patterns → review modes → specialized delegation → memory → sidebar routing → `apply_content` HTML rules → confirm-from-fields). Apply-HTML and confirm-from-fields sit last on purpose (recency); do not copy the research tool-result trailer into this ambient prompt. When Settings → Speech **Keep replies brief** and speech output are both on, a speech addendum to the shared short-reply rule (and the rule itself for Writer, whose template has none) is appended after user additional instructions (see [audio-architecture.md](audio-architecture.md)). Either flag off leaves that suffix out. Shared format and memory live in Generic. The delivery is hybrid: the reference pieces (search, navigation, images) are NOT ambient — the sidebar pulls them on demand via the `manual_read` tool (topics mapped in `plugin/chatbot/agent_manual.py`, the same single source the MCP serves), and the math and heading-link examples (`HTML_MATH_AND_LINK_EXAMPLES`) are not ambient; they are served via `manual_read` `editing-html`, `full_manual`, and the sub-agent HTML block. Writer python/shapes routing lives in the delegate description and Draw's in `DRAW_CORE_DIRECTIVES` (both `PYTHON_ROUTING_HINT`); Draw's example delegation line in `DRAW_CORE_DIRECTIVES` is the only flowchart routing; Writer, Calc, and Draw OCR routing live in their `vision` catalog lines; Draw TOOLS lines say only when to use a tool.

Design notes for prompt authors live in this section so the source file stays scannable.

`SUB_AGENT_HTML_CONTENT_RULES` EXAMPLES must be strict JSON arrays (enforced by test), and quote/dash folding, the `matched_*` result fields, and reach are stated once in `APPLY_DOCUMENT_TARGET_RULES` while `case_sensitive` parameters carry only `LADDER_CASE_SENSITIVE_DESCRIPTION` and position, anchor, and regex details live only on `apply_content`'s parameters. `PARAGRAPH_INDEX_DIRECTIVE` is stated once inside `TOOL_USAGE_PATTERNS` (enforced by test) and not on tool descriptions. The page-index rule is worded by `page_index_param` on parameters and by one `TOOL_USAGE_PATTERNS` bullet, which adds how to reply to the user. `comment_add` is core while the `comments` sub-agent lists, edits, resolves, and deletes comments; the `indexes` TOC read-only reporting rule lives in `_LOOP_HINTS["indexes"]`. `USER.md` and additional instructions sit in `<<<profile>>>` fences and humanizer guidance sits in `<<<humanizer>>>`, both built by `prompts.fenced_data_block`; the memory heading states that the injected block is the only way to read saved memory, and the humanizer scope rules live in `HUMANIZER_PROMPT_HEADING` while the built-in guidance lives in `HUMANIZER_GUIDANCE`.

For `apply_content`, search edits in-use header/footer text; body insert targets do not. Page-structure tools are not named here because the main agent cannot call `page_*` tools; turning a region on, or editing a style that is not in use, goes through the `page` delegation catalog line.

### `apply_content` — JSON array of HTML strings

**Scope:** document tool only (`apply_content`). Not sidebar chat (`reply_to_user` / `final_answer`) or web-research `final_answer`.

#### Why a JSON array (not one HTML blob)?

- The OpenAI tool schema declares `content` as `["array", "string"]` ([`plugin/writer/apply_document_content.py`](../../plugin/writer/apply_document_content.py)). The prompt prefers a JSON array with one HTML fragment per heading or paragraph; a single string is also accepted and is read the same way (`_parse_edit_params` joins a list with `\n` before Writer HTML import).
- Long answers: block-sized strings are easier for models to emit than one giant tool argument, and JSON parsers handle quotes per element instead of one nested escape soup.
- The prompt has no "Bad" single-string example because a string holding multiple HTML elements is valid and equivalent to the `\n`-joined array.

#### Two escaping layers (models often mix these up)

- **JSON/tool-call escaping:** inside a tool argument, literal `"` in HTML must be `\"` in the JSON wire format. Prompt EXAMPLES show valid JSON (hence `\"quotes\"` in strings).
- **HTML entity escaping:** do NOT send `&lt;p&gt;` instead of `<p>` — the import path expects real tags (`HTML_FRAGMENT_RULES` for array elements; `CHAT_SIDEBAR_HTML_EXAMPLES` Bad examples for the sidebar). Entity soup is wrong for both.

#### Array wrapper and sub-agents

- Web research returns plain text (`WEB_RESEARCH_PLAIN_TEXT_FORMAT` in [`web_research.py`](../../plugin/chatbot/web_research.py)); the **main** agent formats HTML for `apply_content`.
- Librarian uses `reply_to_user` with `CHAT_SIDEBAR_HTML_EXAMPLES` (single HTML string).
- Sub-agent mode texts (`brainstorming.py`, `writing.py`, `deep_research_session.py`) do not restate `HTML_FRAGMENT_RULES`, because `get_sub_agent_instructions` appends `SUB_AGENT_HTML_CONTENT_RULES` whenever the tool set includes `apply_content`, `writing_plan_write_section`, or `brainstorming_save_design_spec`. Under the same tool-set condition, it also appends `WRITER_REVIEW_MODES_RULES`. For specialized Writer domains (`sub_agent_review_rules`), non-editing domains in `WRITER_SHORT_REVIEW_DOMAINS` (`bookmarks`, `document_research`, `mcp`, `structural`, `web_research`) receive the short safety core (`WRITER_REVIEW_MODES_SHORT`), while `tracking` and editing domains (including `vision` and `python`) keep `WRITER_REVIEW_MODES_RULES`.
- Do not tell sub-agents to wrap answers in `apply_content` JSON arrays — that shape is for the main agent's document tool only.

#### Removing the array wrapper?

The schema already accepts `["array", "string"]`. Array examples remain the default for documents (while sidebar replies use a single HTML string) so existing evals and prompt habits stay consistent.

#### Anchor-based range replacement (`start_anchor` / `end_anchor`)

In addition to `old_content`, `apply_content(target='search')` supports landmark-to-landmark replacement via `start_anchor` and `end_anchor`.
- The replaced range starts at the beginning of the `start_anchor` match and extends through the end of the first `end_anchor` match that begins at or after the start match's end, including both anchors and all text between them.
- Both anchors must resolve to the same `XText` container (same body, table cell, or text frame); crossing text boundaries produces an error. Spans containing a table between the anchors are refused with an error directing callers to `table_delete`.
- Multiline plain anchor text is imported as new paragraphs and does not keep the span's character or paragraph formatting, while single-line plain anchor text remains on the inline path to avoid splitting the host paragraph; a renamed heading's links follow it.
- Multi-paragraph replacement using suffix / whole-middle / prefix grammar remains on the `old_content` path.

### Math prompt policy (`WRITER_APPLY_DOCUMENT_HTML_RULES`)

Recommend `\(...\)` for inline math and `\[...\]` for centered display math. The import path also parses `$` and `$$` ([`html_math_segment.py`](../../plugin/writer/math/html_math_segment.py)) for pasted or legacy content.

`display_block` in `insert_writer_math_formula` puts the formula in its own paragraph and centers that paragraph; the OLE stays `AS_CHARACTER`, and the paragraph after it keeps the alignment it had before. See [../writer/math-tex.md](../writer/math-tex.md).

### Sidebar HTML examples (`CHAT_SIDEBAR_HTML_EXAMPLES`)

**Wire format:** web research and librarian finish with a smolagents JSON tool call (`final_answer` / `reply_to_user`). The tool arguments object is JSON on the wire; the *answer* field value should be one HTML string like the Good example — not `["<p>…</p>"]` and not `&lt;entity&gt;` markup.

**Why examples look like plain quoted HTML while document rules show `["…"]` arrays:**

- Document path: `content` parameter is schema-typed array; join happens in `apply_document_content.py`.
- Sidebar path: no array join — StarWriter HTML filter imports the string as one fragment.
- JSON escaping still applies at the tool-call layer (`\"`) but that is not HTML `&lt;` escaping.

Do not copy `WRITER_APPLY_DOCUMENT_HTML_RULES` EXAMPLES into sidebar examples; array-shaped examples train models to wrap `final_answer` in a list, which the sidebar does not unwrap.

### Writer sub-agent assembly order (differs from main chat)

Brainstorming and writing-plan sub-agents (`run_domain_sub_agent` in [`sub_agent_tools.py`](../../plugin/chatbot/sub_agent_tools.py) calling `get_sub_agent_instructions(base_instructions, tool_names=tool_names)`, invoked from [`brainstorming.py`](../../plugin/chatbot/brainstorming.py) and [`writing.py`](../../plugin/chatbot/writing.py)):

1. Mode-specific instructions (`BRAINSTORMING_SUB_AGENT_INSTRUCTIONS` / `WRITING_SUB_AGENT_INSTRUCTIONS`)
2. `SUB_AGENT_HTML_CONTENT_RULES`, `HTML_MATH_AND_LINK_EXAMPLES`, and `WRITER_REVIEW_MODES_RULES` (when `tool_names` includes `apply_content`, `writing_plan_write_section`, or `brainstorming_save_design_spec`)
3. `APPLY_DOCUMENT_TARGET_RULES` (when `apply_content` is in `tool_names`)
4. `get_chat_response_format_instructions()` (sidebar HTML or plain text)
5. `format_humanizer_guidance_prompt_block()` (when non-empty)

See also [../writer/math-tex.md](../writer/math-tex.md) (TeX/MathML import) and [brainstorming-mode.md](brainstorming-mode.md) (sub-agent HTML surfaces).

---

## Working Solution (Resolved)

### Pattern That Works

1. **Separate classes** (following LibreOffice's Python ToolPanel example in `odk/examples/python/toolpanel/`):
   - **ChatPanelElement** – implements `XUIElement`; creates the panel window in **getRealInterface()** (called by the framework when the panel is set), not in `getWindow()`.
   - **ChatToolPanel** – implements `XToolPanel` and `XSidebarPanel`; holds the window reference and returns it from `getWindow()`, implements `getHeightForWidth()` (return a `com.sun.star.ui.LayoutSize` struct).
   - **ChatPanelFactory** – implements `XUIElementFactory`; creates `ChatPanelElement` with `Frame` and `ParentWindow` from the factory args.

2. **Create the panel window with ContainerWindowProvider + XDL** (not manual Toolkit/UnoControl):
   - In `getRealInterface()`, get the extension base URL via `PackageInformationProvider.getPackageLocation(EXTENSION_ID)`.
   - **Thread hop:** URP dispatch of `WriterAgentDeck` can run `getRealInterface` on a Dummy-N thread. `get_extension_url` / PackageInformationProvider is `@main_thread_only`. Create (path init + window + wiring) goes through `main.run()` so ChatPanel opens with `WRITERAGENT_UNO_THREAD_GUARD` on. Verify: open the deck with the guard enabled; no `Dummy-N` `get_extension_url` abort. The test harness may still set `GUARD=0` because `Policy.test_inline` inlines that hop.
   - Use `ContainerWindowProvider.createContainerWindow(dialog_url, "", parent_window, None)` with the path to your XDL (e.g. `Dialogs/ChatPanelDialog.xdl`).
   - **Critical:** After `createContainerWindow()` returns, call **`setVisible(True)`** on the returned window. The sidebar framework does not make the panel content visible; without this call the panel shows only the title bar and empty white space.

3. **Config:**
   - **Sidebar.xcu:** Panel has `WantsAWT` set to `true` (explicit is best; default is true).
   - **ChatPanelDialog.xdl:** Use `dlg:withtitlebar="false"` on the root window so the panel doesn’t show a dialog title bar inside the sidebar.

### What We Tested

- **Parent window type:** Passing `ParentWindow` directly to `createContainerWindow()` works; using `parent_window.getPeer()` (XWindowPeer) was tried and is **not** required.
- **Visibility:** Omitting `setVisible(True)` causes the panel content to not appear; the panel is created but stays blank. So **only** the explicit `setVisible(True)` was required to fix the “no sub-controls” issue.

### Troubleshooting: empty sidebar on Windows after `make deploy`

If the deck title shows but the content area is blank (rich or plain), check `writeragent_debug.log` for:

```text
createContainerWindow returned root_window=False
```

That means `Dialogs/ChatPanelDialog.xdl` was not loadable. A past hot-deploy bug synced both `Dialogs/` and lowercase `dialogs/`; on Windows those are the same folder, so the second sync wiped `ChatPanelDialog.xdl`. Deploy and packaging now use a single **`Dialogs/`** tree only. Confirm the file exists under the unopkg cache `WriterAgent.oxt/Dialogs/` after deploy; panel creation logs `dialog_url` and raises if the window is missing.

### Debug Logging

All extension logging goes through `plugin/framework/logging.py` (`init_logging`). The single log file is **`writeragent_debug.log`** in the LibreOffice user config directory (same folder as `writeragent.json`, e.g. `~/.config/libreoffice/4/user/` on Linux; `%APPDATA%\LibreOffice\4\user\config\` on Windows). `log_level` in `writeragent.json` filters ordinary `logging.getLogger(...)` calls; when `enable_agent_log` is true, `agent_log()` writes `[Agent]` lines on logger `writeragent.agent` into the same `writeragent_debug.log` even if `log_level` is WARN or higher.

### UI Lifecycle Exception Handling (`suppress_disposed`)

During sidebar layout negotiation, document switching, tab cycling, or window disposal, UNO components and controls (`m_panelRootWindow`, peer windows, buttons, controllers) can be disposed asynchronously by LibreOffice. Calling methods on them will raise `DisposedException` or `RuntimeException`.

To keep panel lifecycle code clean and avoid repetitive `try...except` boilerplate, use `suppress_disposed` from `plugin.framework.errors`:

```python
from plugin.framework.errors import suppress_disposed

# As a context manager:
with suppress_disposed("relayout panel", logger=log):
    self.PanelWindow.setPosSize(0, 0, eff_w, current_h, 15)

# As a decorator:
@suppress_disposed("update status bar", logger=log)
def _set_status_safe(self, text: str) -> None:
    self._set_status(text)
```

`suppress_disposed` automatically:
- Catches and silences `DocumentDisposedError`, `com.sun.star.lang.DisposedException`, and related UNO disposal runtime exceptions at `DEBUG` log level.
- Logs unexpected non-disposed exceptions with `log.exception(...)` while safely containing UI crashes when `suppress_all=True` (the default).
- Does not suppress `KeyboardInterrupt`, `SystemExit`, or `GeneratorExit`.

Sidebar teardown (frame-session release, `removeWindowListener`), mode-selector refresh, and query-field `Consume` use this helper. Config I/O for Enter-to-send (`get_config_bool`) and the `get_document_model` log probe stay as explicit `except Exception` (not UNO lifecycle).

---

## Research Summary

### Sidebar vs Tool Panel vs Toolbar

| Type | Location | API | Notes |
|------|----------|-----|-------|
| **Sidebar Panel** | Right sidebar (same area as Properties, Styles) | `XSidebarPanel`, `XToolPanel`, `XUIElementFactory` | Integrates with existing sidebar decks. Most documentation targets Java. |
| **Tool Panel** | Can appear in task pane / sidebar | Same `XToolPanel` interface | LibreOffice has a Python ToolPanelPoc example for **Calc** (not Writer). |
| **Toolbar** | Top or dockable | Add-on toolbar | Simpler; can be docked to the right. |

### Sidebar Architecture (from OpenOffice Wiki, Apache OpenOffice, LibreOffice)

**Required components:**
1. **Sidebar.xcu** – Registers deck(s) and panel(s). Merged into global Sidebar config on extension install.
2. **Factories.xcu** – Registers the Panel Factory (implements `XUIElementFactory`). Merged into global Factories config.
3. **Panel Factory** – UNO service implementing `XUIElementFactory.createUIElement(URL, arguments)`.
4. **Panel Implementation** – Implements `XToolPanel` (required: `getWindow()`), optionally `XSidebarPanel` (for `getHeightForWidth`).

**Key interfaces:**
- `com.sun.star.ui.XUIElementFactory` – Factory that creates panels
- `com.sun.star.ui.XToolPanel` – Panel must implement; `getWindow()` returns the panel's XWindow
- `com.sun.star.ui.XSidebarPanel` – Optional; provides `getHeightForWidth()` for layout

**ImplementationURL format:**
```
private:resource/toolpanel/<FactoryName>/<PanelName>
```

**Context format** (when to show the panel):
```
ApplicationName, ContextName, visible|hidden
```
- Application: `WriterVariants` (Writer), `com.sun.star.text.TextDocument`, `any`
- Context: `Text`, `any`, `default`
- For Writer-only, always visible: `WriterVariants, any, visible`

### Reference Implementations

**1. allotropia/libreoffice-sidebar-extension (Java)**
- GitHub: https://github.com/allotropia/libreoffice-sidebar-extension
- Creates new "Tools" deck with "My Sidebar Panel"
- Structure: `registry/org/openoffice/Office/UI/Sidebar.xcu`, `Factories.xcu`, Java PanelFactory, Panel classes

## Lessons Learned from Implementation Attempt

### What Worked

**✅ Factory Registration Successful**
- `ChatPanelFactory.createUIElement()` was called correctly
- Panel instances were created without errors
- UNO service registration worked properly

**✅ Configuration Loading**
- `Sidebar.xcu` and `Factories.xcu` were properly loaded
- Panel appeared in the sidebar deck list
- Context-based visibility worked (panel only showed in Writer)

**✅ Resolved: Panel Content Not Showing**
- **Symptom**: Panel showed "Chat with Document" header but sub-controls were missing (empty white area).
- **Root cause**: The sidebar framework does not call `setVisible(True)` on the window returned by the panel. The window is created and parented but left non-visible.
- **Fix**: After `ContainerWindowProvider.createContainerWindow()` returns, call **`setVisible(True)`** on the returned window. No need to use `parent.getPeer()`; passing `ParentWindow` directly is fine.
- **Pattern**: Create the panel window in **getRealInterface()** (not in `getWindow()`), using ContainerWindowProvider + XDL, so the window exists when the framework uses the panel. Then make it visible explicitly.

**✅ Basic Panel Structure**
- Separate `XUIElement` wrapper (ChatPanelElement) and `XToolPanel`/`XSidebarPanel` (ChatToolPanel)
- Factory creates the element; element creates window lazily in getRealInterface() via ContainerWindowProvider + XDL
- Proper UNO component registration with `unohelper.ImplementationHelper`

### Challenges Encountered (Historical)

**🔴 Panel Content Invisible (resolved)**
- **Symptom**: Panel title visible, content area blank.
- **Resolution**: Explicit `setVisible(True)` on the container window (see above).

**🔴 getWindow() Not Used for Display**
- **Finding**: The sidebar does not call `getWindow()` during normal panel display; it calls `getRealInterface()` and uses the panel for layout (e.g. `getHeightForWidth()`). So any window creation that only runs in `getWindow()` never runs. Creating the window in `getRealInterface()` fixes this.

**🔴 Configuration Issues (historical)**
- **Empty Titles**: Initially had empty `<value></value>` for deck and panel titles
- **Context Format**: `WriterVariants` vs `com.sun.star.text.TextDocument` confusion
- **Deck Management**: Custom deck (`WriterAgentDeck`) vs existing deck (`PropertyDeck`) tradeoffs

### Key Technical Insights

#### 1. Panel Lifecycle (Actual Behavior)
```mermaid
graph TD
    A[Factory.createUIElement] --> B[ChatPanelElement created]
    B --> C[SetUIElement / getRealInterface called]
    C --> D[createContainerWindow with ParentWindow]
    D --> E[setVisible true on returned window]
    E --> F[Panel content visible]
```

**Critical**: Create and show the window in **getRealInterface()**; do not rely on `getWindow()` being called for initial display.

#### 2. Visibility
- The framework parents the window but does not set it visible. Extensions must call `setVisible(True)` on the panel content window.

#### 3. Configuration Requirements

**Minimum Viable Sidebar.xcu Panel Configuration:**
```xml
<node oor:name="ChatPanel" oor:op="replace">
    <prop oor:name="Title" oor:type="xs:string">
        <value xml:lang="en-US">Chat with Document</value>  <!-- MUST have title -->
    </prop>
    <prop oor:name="Id" oor:type="xs:string">
        <value>ChatPanel</value>  <!-- Unique ID -->
    </prop>
    <prop oor:name="DeckId" oor:type="xs:string">
        <value>WriterAgentDeck</value>  <!-- Custom WriterAgent deck -->
    </prop>
    <prop oor:name="ContextList">
        <value oor:separator=";">com.sun.star.text.TextDocument, any, visible ;</value>  <!-- Proper format -->
    </prop>
    <prop oor:name="ImplementationURL" oor:type="xs:string">
        <value>private:resource/toolpanel/ChatPanelFactory/ChatPanel</value>  <!-- Exact match -->
    </prop>
    <prop oor:name="OrderIndex" oor:type="xs:int">
        <value>100</value>  <!-- Position in deck -->
    </prop>
    <prop oor:name="WantsCanvas" oor:type="xs:boolean">
        <value>false</value>  <!-- AWT vs UNO controls -->
    </prop>
</node>
```

### Debugging Techniques Developed

#### 1. Comprehensive Logging Strategy

Use `init_logging(ctx)` at panel/bootstrap entry and `logging.getLogger(__name__).debug(...)` (or `log` from `plugin.framework.logging`). All messages land in `writeragent_debug.log` under the LO user config dir.

#### 2. Lifecycle Tracing
- Factory creation → Panel initialization → Property access → Window creation → Control creation
- Identified exact point of failure (panel created but never activated)

#### 3. Error Handling Pattern
```python
try:
    # Panel creation code
    self._create_panel()
except Exception as e:
    log.exception("ERROR in panel creation: %s", e)
    raise  # Re-throw for framework to handle
```

### Architecture Comparison: Sidebar vs Alternatives

| Approach | Pros | Cons | Complexity |
|----------|------|------|------------|
| **Sidebar Panel** | Native integration, persistent, professional UI | Complex lifecycle, crash-prone, Java-centric docs | ⭐⭐⭐⭐⭐ |
| **Dockable Toolbar** | Persistent, simpler API, no collapse issues | Limited UI space, less integrated | ⭐⭐⭐ |
| **Modeless Dialog** | Full control, stable, flexible UI | Not dockable, floats over document | ⭐⭐ |
| **Menu + Dialog** | Simple, stable, proven pattern | Not persistent, requires user action | ⭐ |

### Recommended Next Steps (Enhancements)

Now that the sidebar panel works, possible next steps:

1. **Send button wiring**: Ensure the panel’s Send button is connected via `getControl()` on the container window (or an event handler) so chat works from the sidebar.
2. **Remove or reduce debug logging** in `panel.py` / `tool_loop.py` for production if desired (or keep for diagnostics).
3. **Optional**: Dockable toolbar or modeless dialog as an alternative entry point; sidebar remains the primary UX.
4. **Optional**: Add panel to an existing Writer deck instead of a custom deck to reduce clutter.

### Code Snippets for Future Reference

**Working pattern: create window in getRealInterface() with ContainerWindowProvider + setVisible(True):**
```python
def getRealInterface(self):
    if not self.toolpanel:
        root_window = self._getOrCreatePanelRootWindow()
        self.toolpanel = ChatToolPanel(root_window, self.ctx)
        self._wireSendButton(root_window)
    return self.toolpanel

def _getOrCreatePanelRootWindow(self):
    pip = self.ctx.getValueByName(
        "/singletons/com.sun.star.deployment.PackageInformationProvider")
    base_url = pip.getPackageLocation(EXTENSION_ID)
    dialog_url = base_url + "/" + XDL_PATH
    provider = self.ctx.getServiceManager().createInstanceWithContext(
        "com.sun.star.awt.ContainerWindowProvider", self.ctx)
    self.m_panelRootWindow = provider.createContainerWindow(
        dialog_url, "", self.xParentWindow, None)
    # Required: sidebar does not show content without this
    if self.m_panelRootWindow and hasattr(self.m_panelRootWindow, "setVisible"):
        self.m_panelRootWindow.setVisible(True)
    return self.m_panelRootWindow
```

**ChatToolPanel** holds the window and implements XToolPanel / XSidebarPanel; **getHeightForWidth** must return a `com.sun.star.ui.LayoutSize` struct (e.g. `uno.createUnoStruct("com.sun.star.ui.LayoutSize", 280, -1, 280)`).

### Conclusion

The sidebar panel is **working**. The implementation:
- Registers the panel factory and creates panel instances
- Creates the panel UI in **getRealInterface()** via ContainerWindowProvider + XDL (so the framework sees the panel without relying on `getWindow()`)
- Calls **setVisible(True)** on the container window so the sidebar actually shows the content

**Critical fix**: The framework does not make the panel content visible; extensions must call `setVisible(True)` on the window returned by `createContainerWindow()`.

---

Reference: Sidebar.xcu snippet (deck + panel):
```xml
<node oor:name="ToolsDeck" oor:op="replace">
  <prop oor:name="Title" oor:type="xs:string"><value xml:lang="en-US">Tools</value></prop>
  <prop oor:name="Id" oor:type="xs:string"><value>ToolsDeck</value></prop>
  <prop oor:name="IconURL" oor:type="xs:string"><value>vnd.sun.star.extension://org.libreoffice.example.sidebar/images/actionOne_26.png</value></prop>
  <prop oor:name="ContextList"><value oor:separator=";">WriterVariants, any, visible ;</value></prop>
</node>
<node oor:name="MySidebarPanel" oor:op="replace">
  <prop oor:name="Title" oor:type="xs:string"><value xml:lang="en-US">My Sidebar Panel</value></prop>
  <prop oor:name="Id" oor:type="xs:string"><value>MySidebarPanel</value></prop>
  <prop oor:name="DeckId" oor:type="xs:string"><value>ToolsDeck</value></prop>
  <prop oor:name="ContextList"><value oor:separator=";">WriterVariants, any, visible ;</value></prop>
  <prop oor:name="ImplementationURL" oor:type="xs:string"><value>private:resource/toolpanel/MySidebarFactory/MySidebarPanel</value></prop>
  <prop oor:name="OrderIndex" oor:type="xs:int"><value>100</value></prop>
</node>
```

**2. LibreOffice Python ToolPanelPoc**
- Location: `api.libreoffice.org/examples/python/toolpanel/`
- Files: `toolpanel.py`, `Factory.xcu`, `CalcWindowState.xcu`, `toolpanel.component`
- **Targets Calc**, not Writer – but shows Python UNO pattern for tool panels
- Factory creates panels in response to `private:resource/toolpanel/...` URLs

**3. Apache OpenOffice Sidebar for Developers**
- Wiki: https://wiki.openoffice.org/wiki/Sidebar_for_Developers
- Analog Clock extension example (Java) with full deck/panel setup
- Explains ContextList, ImplementationURL, DeckId, Factories.xcu

### Extension File Layout

For WriterAgent, add:

```
writeragent/
├── registry/
│   └── org/
│       └── openoffice/
│           └── Office/
│               └── UI/
│                   ├── Sidebar.xcu      # Deck + Chat panel definition
│                   └── Factories.xcu    # ChatPanelFactory registration
├── META-INF/
│   └── manifest.xml   # Add registry entries, Python component
├── main.py            # Add ChatPanelFactory, ChatPanel classes
└── assets/
    └── chat-panel.png # Icon for deck/panel (optional)
```

### Manifest Additions

manifest.xml must register:
- `registry/org/openoffice/Office/UI/Sidebar.xcu` with type `application/vnd.sun.star.configuration-data`
- `registry/org/openoffice/Office/UI/Factories.xcu` with type `application/vnd.sun.star.configuration-data`
- Python component for the factory (or .rdb if using separate component)

### Python Panel Implementation Sketch

The panel factory receives `arguments` including:
- `Frame` – `XFrame` of the application
- `ParentWindow` – `XWindow` to create the panel as child
- `Sidebar` – `XSidebar` with `requestLayout()` for resize
- `ApplicationName`, `ContextName` – context info

The panel must:
1. Create a child window under `ParentWindow` (using Toolkit)
2. Populate it with controls: text field for query, button "Send", text area for response
3. Implement `XToolPanel.getWindow()` to return that window
4. On "Send": get document from Frame, get full text, call API, display response

**Challenge:** Python UNO panel examples are rare. The Calc ToolPanelPoc may need adaptation for Writer and for the sidebar (vs task pane). Java examples are more complete.

### Alternative: Add Panel to Existing Deck

To add "Chat with Document" to the **Properties** deck (existing Writer sidebar):
- Create only the panel entry in Sidebar.xcu (no new deck)
- Set `DeckId` to the Properties deck ID (`PropertyDeck`, vs the shipped `WriterAgentDeck`)
- Reduces UI clutter; less control over deck appearance

### Alternative: Dockable Toolbar

Simpler approach:
- Add a toolbar via Addons.xcu or similar
- Toolbar can be docked to the right
- Toolbar contains a "Chat" button that opens a dialog (current behavior) or a dropdown
- May not feel as integrated as a real sidebar panel

---

## Recommended Implementation Path

**Option A – New Sidebar Deck (preferred for UX)**
1. Create `registry/org/openoffice/Office/UI/Sidebar.xcu` with WriterAgent deck + Chat panel
2. Create `Factories.xcu` registering `ChatPanelFactory`
3. Implement `ChatPanelFactory` (XUIElementFactory) and `ChatPanel` (XToolPanel) in Python
4. Panel UI: query field, Send button, response area (multiline, read-only)
5. Wire panel to `ChatSession.refresh_document_context`, `tool_loop.py` / `send_handlers.py`, and `selection.py` (`stream_completion`)
6. Update `META-INF/manifest.xml`

**Option B – Add to Existing Writer Deck**
1. Identify correct DeckId for Writer's Properties (or Styles) deck
2. Create panel entry only, reference existing deck
3. Same factory/panel implementation as Option A

**Option C – Dockable Toolbar (fallback)**
1. Add toolbar definition
2. Toolbar opens current dialog on click
3. Less work, less integrated

---

## Key Files to Create/Modify

| File | Action |
|------|--------|
| `registry/org/openoffice/Office/UI/Sidebar.xcu` | Deck + panel; include `WantsAWT` true |
| `registry/org/openoffice/Office/UI/Factories.xcu` | ChatPanelFactory registration |
| `panel_factory.py` | ChatPanelFactory, ChatPanelElement, ChatToolPanel; ContainerWindowProvider + setVisible(True). Wires controls only — does not build `[DOCUMENT CONTENT]`. |
| `panel.py` | Send/Stop/Clear listeners. |
| `chat_sidebar_mode.py` | Mode dropdown constants, combo helpers, `SidebarMode`, `release_sticky_session`, and `SidebarModeController` (finish is `on_mode_finished`; the panel does not forward per-mode methods). |
| `chat_session.py` | `ChatSession`. Mode-switch, send, and mid-loop context refresh is `ChatSession.refresh_document_context` (accepting `selection=` so mid-loop refreshes mark the turn's pinned Writer range). A failed open leaves `db is None`, keeps the in-memory system row, and the transcript painters show `history_notice` under the greeting. All writes (`_seed_system_message`, `add_user_message`, `add_assistant_message`, `save_last_user_content`) go through `_save`, which logs any failure, keeps the backend in `_dropped_db`, sets `db = None` so later turns stay in memory without holes, and records `history_notice` at the failing message index; `clear()` retries `_dropped_db` since `replace_messages` rewrites the whole session in one transaction. Also owns the transcript projection (`session_history_items`) and the open/slash-local row keys. |
| `send_handlers.py` / `tool_loop.py` | Composed on SendButtonListener; call `ChatSession.refresh_document_context` on each send / mutating tool. Each Writer send pins the selection on the turn (`TurnController.selection_pin`, scoped to its document); `target="selection"` tools, `get_content(scope="selection")`, and the insert-at-caret tools (`footnote_insert`, `bookmark_create`, `table_insert`, `page_insert_break`, `form_create_control`, `form_create`, `form_generate`, `image_generate`, `image_insert` (body without `paragraph`/`locator`), and `chart_upsert(position="cursor")`) read it through `request_selection_range`, and the mid-loop refresh marks it. `ToolLoopActionHost` (`tool_loop_actions.py`) is the typed contract for the listener that `finalize_sidebar_assistant_response`, `build_tool_execute_fn` and `ToolLoopEffectInterpreter` receive; test hosts provide those members rather than the code probing for them. Every tool call gets a `status_callback` (and async tools an `append_thinking_callback`). |
| `Dialogs/ChatPanelDialog.xdl` | Panel UI; `dlg:withtitlebar="false"` |
| `META-INF/manifest.xml` | Register panel factory, Sidebar.xcu, Factories.xcu |
| `Makefile` / OXT bundle | Include `plugin/chatbot/panel*.py` and registry in the extension zip |
| `Addons.xcu` | Menu/toolbar entries for Settings, Edit/Extend Selection, and other commands (no chat menu item) |

---

## Useful Links

- [Sidebar for Developers (OpenOffice Wiki)](https://wiki.openoffice.org/wiki/Sidebar_for_Developers)
- [allotropia/libreoffice-sidebar-extension](https://github.com/allotropia/libreoffice-sidebar-extension)
- [LibreOffice API – XToolPanel](https://api.libreoffice.org/docs/idl/ref/interfacecom_1_1sun_1_1star_1_1ui_1_1XToolPanel.html)
- [LibreOffice API – XUIElementFactory](https://api.libreoffice.org/docs/idl/ref/interfacecom_1_1sun_1_1star_1_1ui_1_1XUIElementFactory.html)
- [Python ToolPanel example (Calc)](https://api.libreoffice.org/examples/python/toolpanel/)
- [Framework/Article/Tool Panels (OpenOffice Wiki)](https://wiki.openoffice.org/wiki/Framework/Article/Tool_Panels)

---

## Existing WriterAgent Code to Reuse

- `ChatSession.refresh_document_context(model, ...)` (`plugin/chatbot/chat_session.py`) – updates the session's document excerpt
- `stream_completion(ctx, client, prompt, system_prompt, max_tokens, apply_chunk_fn, on_done_fn, on_error_fn, *, cancel=None, on_stopped_fn=None, completion_out=None)` (`plugin/chatbot/selection.py`) – streaming completion call
- `msgbox(ctx, title, message)` / `msgbox_with_report(ctx, title, message, *, reportable=False, ...)` (`plugin/chatbot/dialogs.py`) – error display
- Config keys: `chat_max_tokens`, `additional_instructions` (document excerpt cap is internal `CHAT_DOCUMENT_CONTEXT_MAX_CHARS`)

The panel resolves the document from its frame via `get_document_from_frame(frame)` (`plugin/framework/uno_context.py`).
