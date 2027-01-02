# Chatbot / sidebar

Root invariants still apply (`self.ctx`, pure FSM in `tool_loop_state.next_state`,
`StreamQueueKind`, stream-on-worker / drain-on-UI). This file is only
the area gotchas.

## Entry points

- Sidebar factory / panel / document resolve: `panel_factory.py`, `panel.py`, `chat_session.py`
- Tool loop / chat FSM: `tool_loop.py`, `tool_loop_state.py`
- Smol / librarian ReAct (separate runtime; shares `LlmClient`): `smol_agent.py`
- Dialogs / settings: `dialogs.py`, `dialog_views.py`, `settings_dialog.py`
- Product UI owned here (not framework): `eval_dashboard_ui.py`, `bug_report.py`, `agent_manual.py`
- Memory (shipped): `memory.py` (`memory_upsert`, tier core, `USER.md`) — `MEMORY_GUIDANCE` is in `plugin/framework/prompts.py`
- Librarian is a **sidebar mode** (last in the dropdown). Do **not** gate `_do_send` on missing `USER.md`. Default selection uses `chatbot.librarian_invoked` (first open only), not `USER.md`. History is a global `ChatSession` (`LIBRARIAN_HISTORY_SESSION_ID`), not per document.

## File ownership (existing modules; no new panel/dialog/session files)

- `panel_factory.py` — UNO `XUIElementFactory` / XDL load / control wiring / listener attach. Resolves the document from the frame (`get_document_from_frame`). Does **not** import or call `get_document_context_for_chat`.
- `panel.py` — button listeners (`SendButtonListener`, `StopButtonListener`, `ClearButtonListener`, etc.).
- `chat_session.py` — `ChatSession` holds conversation history for multi-turn chat. `ChatSession.refresh_document_context` stores the latest excerpt on the session; `messages_for_request()` appends the fresh snapshot after the view at request time so stored history never contains it (prompt caching).
- `panel_voice.py` — `PanelVoiceController` for voice lifecycle (STT child termination, TTS stop/wait, audio slice sync, hands-free recording gestures).
- `panel_events.py` — `PanelEventsController` for MCP events, HTTP server events, and inline web search approval.
- `chat_sidebar_mode.py` — mode dropdown constants, combobox helpers, `SidebarMode`, `release_sticky_session`, and `SidebarModeController` (finish is `on_mode_finished`; the panel does not forward per-mode methods). `chat_sidebar_mode` does not import `panel`.
- `send_handlers.py` / `tool_loop.py` / `tool_loop_actions.py` — `SendHandlersMixin` and `ToolCallingMixin` composed onto `SendButtonListener`, plus `TurnController` and `ToolLoopActionHost` in `tool_loop_actions.py`. Route send / mid-loop refresh through `ChatSession.refresh_document_context`. No `session.py` / `send.py`.
- `dialogs.py` — shared XDL / msgbox / checkbox / translate kit. LibrePy Settings and Run Python Script import this.
- `dialog_views.py` — WriterAgent Settings pages, provider buttons, venv probe UI. `input_box` (Edit/Extend selection) stays here; it is not a generic XDL helper.
- `eval_dashboard_ui.py` — prompt-optimization eval dashboard XDL (`show_eval_dashboard`).
- `bug_report.py` — GitHub issue URL builder / browser launcher (`msgbox_with_report`, Report bug menu). LibrePy bundles this.
- `agent_manual.py` — `manual_read` topic map + `full_manual` (agent-backend prompt and MCP).
- `selection.py` — Extend/Edit selection actions, input prompt, and streaming completion runners.

## Legal imports

- factory → `panel` (listeners), `chat_session` (session), `dialogs` (control helpers), `get_document_from_frame`
- `chat_session` must not import `panel` or `panel_factory`
- factory must **not** import `get_document_context_for_chat`
- views → `dialogs` helpers; views must **not** import `tool_loop`
- send / tool loop → `ChatSession.refresh_document_context`; must **not** import `get_document_context_for_chat` or `panel_factory`

Topic docs: [docs/chat/sidebar-implementation.md](../../docs/chat/sidebar-implementation.md),
[docs/chat/smol-tool-architecture.md](../../docs/chat/smol-tool-architecture.md),
[docs/chat/llm-hacks.md](../../docs/chat/llm-hacks.md),
[docs/framework/streaming-and-threading.md](../../docs/framework/streaming-and-threading.md),
[docs/framework/uno-dialogs.md](../../docs/framework/uno-dialogs.md).

## Sharp edges

- Resolve the document from the **frame only** (`get_document_from_frame(self.frame)` in `panel`).
- Opening the sidebar must not mark an untouched document modified: `_setup_sessions` writes `WriterAgentSessionID` and `WriterAgentSessionURL` inside `keep_unmodified` (`plugin/doc/udprops.py`), which snapshots `isModified()` and calls `setModified(False)` afterwards only when the file started clean. Once a message is stored in a document-scoped chat (not profile-global Librarian), `mark_untitled_document_modified` (`tool_loop_actions.py`) marks an untitled document modified so Close prompts and File Open does not replace it.
- Save stamps `WriterAgentSessionURL` on `OnSave` before the package is written. Save As still reports the previous URL at `OnSaveAs` (`sfx2/source/doc/sfxbasemodel.cxx`: `storeAsURL` notifies Save As before `attachResource` updates the location), so `_ChatSessionSaveListener` stamps the new URL in memory on `OnSaveAsDone` inside `keep_unmodified` and rebinds the open sidebar chats. The next ordinary save writes that stamp through `OnSave`. Each copy records the source session id so reopening a file whose on-disk id is still the source does not copy that chat again.
- Each open frame has one `FrameSession` (`plugin/framework/frame_session.py`), created when the sidebar factory receives the frame and destroyed when the frame closes. It owns that frame's listeners, focus pin, and sidebar. The panel is constructed with the session's document id. Clicks, stream restore, and focus restore close over that session. Do not use `getCurrentComponent()`, `get_active_document()`, or `panels[0]` when the action already has a frame.
- For Stop / cancel, on the send thread at spawn (before `run_in_background`), use `spawn_scope(host)` from `send_state.py` and close over that object in the worker. Do not re-read `_send_cancellation` inside the worker body: the drain clears that field and the next send replaces it, and `stop_requested` alone follows the live field and misses Stop after the drain clears it. Sidebar Extend/Edit arms the existing Stop scope; menubar does not.
- Send completion stores `TurnController.outcome` as `SendOutcome | None` (`assign_send_outcome`); the status bar uses `send_outcome_terminal_display`, and with no live turn the value lives on `_orphan_send_outcome` (do not store display literals on the turn).
- MCP `mcp:request` / `mcp:result` subscribe on `get_tools().services.events`. `grammar:status` stays on `get_event_bus()`. Do not assume the two buses are the same object. `disposing` unsubscribes each saved `(bus, event, handler)` tuple through `self._subscriptions`. After `_panel_teardown` or `ctx is None`, do not post MCP or audio UI.
- Mode-UI wiring can fail. `wire_chatpanel_controls` must still hand `_wire_buttons` a `SidebarModeFlags`, never `None`. A `None` used to raise inside the Send/Stop `try`, and that `except` left Send and Stop unwired.
- Load XDL with `DialogProvider` and the extension `base_url` (see `dialogs` module doc). Settings UI is in `dialog_views`.
- Do **not** merge smol/librarian with the main chat FSM. Smol must use `WriterAgentSmolModel` → `LlmClient.request_with_tools` — no second HTTP client.
- In tests, resolve tools with `plugin.app.get_tools().get("tool_name")`.
