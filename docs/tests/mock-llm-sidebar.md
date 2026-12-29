# Mock LLM Sidebar Test Plan & Reference

This document is the comprehensive reference for **automated** Rich Text Control Sidebar tests against the local mock LLM server (`make test-mock-sidebar`): server configuration, trigger phrases, harness hooks, and CI packets B–G, P, and K.

Random clicks on the real sidebar, and broken model streams, are in [model stream and sidebar fuzzing](stream-and-sidebar-fuzzing.md).

Random orders of failures (killed processes, dropped connections, broken speech engines) are in [process and network failure fuzzing](failure-fuzzing.md).

Visual rendering, scroll pin, theme, resize, and “watch the sidebar” cases are **not** part of this harness. Use the product with `make mock-llm` if you care about those.

---

## 1. Executive Status Dashboard

Packets **B through G** plus **P** (dual-sidebar peer), **K** (compaction), and **T** (TTS races) run via `testing_runner`. There is no Packet A or H.

This plan is **finished**. Mouse Stop, HITL Change dialog, live DuckDuckGo, and F11/F18 wait mismatches are dropped — not a backlog. Packet P (dual Writer+Calc peer) uses the same `open_calc_document` helper as E12/G17.

| Packet | Focus Area | Mode | Status |
|:------:|------------|:----:|--------|
| **[Packet B](#packet-b--stop-drain-loop-sendrecord-fsm)** | Stop button, drain loop, Send/Record FSM | Automated (CI) | **Done.** 16 Landed (incl. B13). |
| **[Packet C](#packet-c--empty--truncated-model)** | Empty / truncated model responses & banners | Automated (CI) | **Done.** 4 Landed. |
| **[Packet D](#packet-d--reasoning-vs-content)** | Reasoning deltas (`[Thinking]`) vs HTML content | Automated (CI) | **Done.** 4 Landed. |
| **[Packet E](#packet-e--tools-delegate-hitl-context-refresh)** | Tool loop, nested delegate, HITL, context refresh | Automated (CI) | **Done.** 18 Landed (incl. E12 Calc). |
| **[Packet F](#packet-f--http--sse-errors-and-hangs)** | HTTP 4xx/5xx errors, socket hangs, SSE quirks | Automated (CI) | **Done.** 15 Landed. |
| **[Packet G](#packet-g--mocked-audio-and-stt)** | Mocked Record / Stop Rec, `input_audio`, STT | Automated (CI) | **Done.** 21 Landed (incl. G17 Calc deck). |
| **[Packet O](#packet-o--vision-ocr)** | Sidebar OCR via the vision delegate with a fake in-soffice backend, errors/timeouts, multi-image | Automated (`FILTER=O`) | **Landed.** 8 Landed. |
| **[Packet P](#packet-p--dual-sidebar-peer-673)** | Writer+Calc mock peer round-trip (specialized-inner #673) | Automated (`FILTER=P`) | **Landed** (unit scripts always; live dual deck uses `open_calc_document`). |
| **[Packet K](#packet-k--sidebar-compaction-712--713)** | Proactive compact, overflow retry, kill switch, death ≠ overflow | Automated (`FILTER=K`) | **Landed.** Chat mode only (Web Research / Librarian share the worker). |
| **[Packet I](#packet-i--image-generation)** | Image generation tool lifecycle & delays | Automated (`FILTER=I`) | **Landed.** 8 Landed. |
| **[Packet T](#packet-t--tts-races-and-child-lifecycle)** | TTS stop / cut-off / crash / missing binary, fake child, no audio device | Automated (`FILTER=T`) | **Landed.** 4 Landed. |
| **[Packet R](#packet-r--tracking--redline-sidebar-actions)** | Redline hooks, overlapping user edits, close-doc pending | Automated (`FILTER=R`) | **Landed.** 9 Landed. |
| **[Packet M](#packet-m--stream-drain-and-teardown)** | Drain responsiveness, close doc / office quit mid-stream | Automated (`FILTER=M`) | **Landed.** 8 Landed. |



---

## 2. Mock LLM Server & Test Execution

### 2.1. Server Setup & CLI Options

To run the local OpenAI-compatible mock LLM server:

```bash
make mock-llm
# Or run directly with custom options:
# .venv/bin/python scripts/mock_llm_server.py --delay-ms 30 --offline
# Soak Stop:     .venv/bin/python scripts/mock_llm_server.py --delay-ms 40 --scenario ramble
# Nested Stop:   .venv/bin/python scripts/mock_llm_server.py --delay-ms 80 --sync-delay-ms 8000
# Soak errors:   .venv/bin/python scripts/mock_llm_server.py --fail hang --fail-after-chunks 4
```

- **Default Endpoint:** `http://127.0.0.1:18766` (MCP uses ports `8765` / `18765`).
- **Settings Configuration:** In LibreOffice Settings, configure endpoint `http://127.0.0.1:18766`, text model `writeragent-mock`, and enable **Rich Text Control Sidebar**. Compaction resolves that id to a **32768**-token window (`DEFAULT_MODELS` `ids.mock`; also advertised on `GET /v1/models` as `context_length`).
- **Audio / STT:** The server advertises `input_audio` support on chat completions and lists `writeragent-mock-whisper` for STT. The endpoint `POST /v1/audio/transcriptions` returns canned text (default: `"Hello from the mock microphone."`, configurable via `--transcript`).
- **Forced Scenarios & Image Generation:** The `--scenario` option accepts forced scenarios on user turns (including `table` and `content_filter`). Image generation endpoints support `--fail-image` (`none` | `status` | `malformed` | `hang`), `--image-delay-s`, and `--image-status`. Image Stop/timeout soaks use `--image-delay-s`; `--fail-image hang` closes after HTTP 200 with no body.
- **Librarian / Smolagents Support:** Phrase matching inspects the `### CURRENT QUERY:` suffix so recovery turns (e.g. `hello` after `crash the stream`) do not match prior conversation history.

### 2.2. Trigger Phrase Master Table

The mock server matches incoming user queries (case-insensitive, first match wins) to specific behaviors:

| Phrase / Trigger | Server Behavior |
|------------------|-----------------|
| `hello` | Streams two HTML paragraphs with rotating templates (bold, lists, tables, `<pre>`). |
| `look up …` | Calls `delegate_to_subagent(domain="web_research")` (then executes smol search loop). |
| `comment` | Calls `comment_add` (or empty-doc `apply_content`). |
| `keep talking` / `ramble` / `stop me` | Streams ~200 content chunks (for testing **Stop**). |
| `say nothing` / `empty reply` | No content, `finish_reason=length` → `[Response truncated -- the model ran out of tokens...]`. |
| `empty finish stop` / `blank stop reason` | No content, `finish_reason=stop` → `[No text from model; any tool changes were still applied.]` + `[Debug: …]`. |
| `content filter` / `filtered reply` | No content, `finish_reason=content_filter` → `[Content filter: response was truncated.]`. |
| `think out loud` / `show thinking` | Emits several `delta.reasoning` chunks, followed by HTML content. |
| `think tags` | Emits XML `<think>` markers inside `content`. |
| `reasoning details` | Emits `reasoning_content` + `reasoning_details`, followed by HTML content. |
| `fill the sidebar` / `very long` | Emits 40 paragraphs + HTML table + nested lists. |
| `show a table` / `send a table` / `table please` | Streams produce inventory table (`<th>Item</th>`, not rotating hello template). |
| `flood history` / `pad the context` | Packet K: large ASCII pad (hand-test / mock unit). Live Packet K grows `ChatSession` via debug `INFLATE_HISTORY` so the 24k HTML stream does not have to land on `session.messages`. |
| `overflow once` / `prompt too large once` | Packet K: first **stream** POST returns HTTP 400 `prompt is too long`, then OK. Non-stream summarizer is never this fault. |
| `llama process died` | Packet K: HTTP 400 `llama-server process has terminated` (process death, not overflow retry). |
| `outline this` / `use the writer toolset` | Calls `delegate_to_subagent` (`document_research`). |
| `empty nested answer` | Specialized delegate emits inner `final_answer` with an empty `answer`. |
| `endless nested outline` | Specialized delegate loops without finishing until `max_tool_rounds`. |
| `mixed tools` / `one tool fails` | Calls `comment_add` (empty search → error) + `apply_content` filler. |
| `two tools` / `in parallel` | Calls `search` + `get_tree` in a single round. |
| `insert filler` / `append a paragraph` | Calls `apply_content` to mutate the document end. |
| `generate an image` | Calls `image_generate` (or delegates to the images domain). |
| `generate two images` | Calls two `image_generate` tools in one turn (or delegates to the images domain). |
| `ocr image` | Calls `image_extract_structure` (or delegates to the vision domain). |
| `single agent edit` | Calls `apply_content` for a single in-paragraph replacement (one undo step). |
| `adjacent agent edits` | Calls `apply_content` twice for adjacent in-paragraph replacements. |
| `three agent edits` | Calls `apply_content` three times for three separate paragraph edits. |
| `style tools` | Calls `apply_style` followed by `get_tree` in parallel. |
| `list sheets` / `list pages` | Calls Calc/Draw list tools (`sheet_list` / `slide_list`) when advertised. |
| `ask the budget workbook` / `add a Total row` / `peer total` | Packet P: outer delegates `document_research`; inner `peer_send_work / peer_send_result` then `workflow_finished` immediately. Calc envelope → `write_range` then reply via specialized. |
| `wait after accepted` / `do not finish peer` | Packet P hang lock: inner sends then never finishes (peer does not start). |
| `crash the stream` / `error 500` | Returns HTTP 500 JSON error payload. |
| `rate limit` / `error 429` | Returns HTTP 429 Rate Limit error. |
| `error 401` / `unauthorized` | Returns HTTP 401 Unauthorized error. |
| `error 403` / `forbidden` | Returns HTTP 403 Forbidden error. |
| `hang the stream` | Emits a few SSE chunks, then drops the TCP socket without sending `[DONE]`. |
| `sse pings` | Emits `: ping` comments between SSE data events (`--sse-comments` forces this). |
| `event ping` | Emits `event: ping` named SSE events between `data:` lines. |
| `malformed sse` | Emits invalid `data: {not json}`, followed by a valid stream + `[DONE]`. |
| `truncated json` | Emits incomplete `data: {`, followed by a valid stream + `[DONE]`. |
| `two dones` | Emits a normal stream followed by two `data: [DONE]` lines. |
| `empty body` | Returns HTTP 200 with `Content-Length: 0`. |
| `connection reset` | Closes socket before sending HTTP status line. |
| `run slow python` | E24: delegates to the `python` domain; the inner turn calls `python_run_script` with a 20 s sleep, then finishes echoing the tool result. |

### 2.3. Automated Test Execution (`make test-mock-sidebar`)

Run scripted tests using `make test-mock-sidebar`. Tests run out-of-process against a live LibreOffice instance via URP.

```bash
make test-mock-sidebar                 # Run all automated packets (F, B, C, D, E, G, P, K)
make test-mock-sidebar FILTER=B        # Run Packet B (Stop & Send/Record FSM)
make test-mock-sidebar FILTER=C        # Run Packet C (Empty/truncated responses)
make test-mock-sidebar FILTER=D        # Run Packet D (Reasoning vs content)
make test-mock-sidebar FILTER=E        # Run Packet E (Tools & HITL)
make test-mock-sidebar FILTER=F        # Run Packet F (HTTP/SSE errors)
make test-mock-sidebar FILTER=G        # Run Packet G (Mocked audio & STT)
make test-mock-sidebar FILTER=O        # Run Packet O (Vision OCR)
make test-mock-sidebar FILTER=P        # Packet P only (dual Writer+Calc peer, not the whole soak)
make test-mock-sidebar FILTER=K        # Packet K only (sidebar compaction smoke)
make test-mock-sidebar FILTER=K        # Packet K only (sidebar compaction smoke)
make test-mock-sidebar FILTER=T        # Packet T only (TTS stop / cut-off / crash / missing)
make test-mock-sidebar FILTER=R        # Packet R only (tracking/redlines, overlap, etc)
make test-mock-sidebar FILTER=M        # Packet M only (drain, close doc / quit mid-stream)
make test-mock-sidebar FILTER=p1       # Single peer case
make test-mock-sidebar FILTER=b13      # Run a single case by ID
make test-mock-sidebar FILTER=e12      # Calc sheet_list (opens Calc after Writer deck)
make test-mock-sidebar FILTER=g17      # Calc deck native audio (same open helper as E12)
make test-mock-sidebar FILTER="B E"    # Run multiple packets
```

`FILTER=P` loads only `tests/chatbot/test_mock_llm_peer_sidebar_uno.py` (`test_p1_*` / `test_p2_*`). It does not run Packets B–G.

#### Config isolation

`start_mock_sidebar_session` snapshots `writeragent.json` into a sidecar file (`writeragent.json.mock-session`) before pointing the profile at the ephemeral mock, and `stop_mock_sidebar_session` writes that exact text back and deletes the sidecar (clearing the in-process config cache under `_config_write_lock`). Any settings changed in the visible LibreOffice during a run are therefore reverted at stop. If a previous run was killed before teardown, the next `start_mock_sidebar_session` restores the leftover sidecar first when `writeragent.json` still points at a `127.0.0.1` mock (`mock-model`), or drops the stale sidecar if the user already repointed the endpoint. No API key is stored for the mock (it is a custom `127.0.0.1` endpoint that requires no key), so no OS keyring item is created. The suites never write `USER.md`; `chatbot.librarian_invoked` in the start save makes a new deck open in Chat.

#### GitHub Actions (PR CI option)

[`.github/workflows/pr-ci.yml`](../../.github/workflows/pr-ci.yml) exposes this as a **Run workflow** checkbox, default off. Pull requests never set it.

From the Actions tab → **PR CI** → **Run workflow**:

| Input | Meaning |
|-------|---------|
| `os` | Ubuntu / macOS / Windows / `all` (same picker as the rest of PR CI) |
| `test_mock_sidebar` | Off (default): typecheck + pytest/UNO + packaging. On: skip those and run `make test-mock-sidebar` only |
| `ci_debug` | Off (default). On: `WRITERAGENT_CI_DEBUG=1` — per-worker nodeid trail, faulthandler dump at 240s, leftover process dump, upload `ci-debug-<os>-<run_id>`. `--max-worker-restart=0` is already on every GHA `make pytest` (`GITHUB_ACTIONS`). Does **not** fix a native hang; it is how we get the crashed-worker nodeid. |
| `pytest_serial` | Off (default). On: `PYTEST_WORKERS=0` (no xdist). Use with `ci_debug` when you want a serial traceback. |

Linux starts a virtual framebuffer (`xvfb-run` + `dbus-run-session`) because `testing_runner` refuses `--user-profile` without `DISPLAY`. WriterAgent is still built and registered first.

#### Test Runner Architecture & UNO Invariants
- **Bootstrap (user-profile):** LibreOffice is launched via `Popen` with `--norestore --writer --accept=socket,host=127.0.0.1,port=<port>;urp;` (TCP socket). `officehelper.bootstrap` is avoided because its `--nodefault` flag can cause GUI crashes.
- **Bootstrap (headless `make test-uno`):** Same argv-`Popen` pattern with `--headless`, throwaway `-env:UserInstallation=…`, and `--accept=pipe,…`. Do **not** pass a quoted command string to `officehelper.bootstrap(soffice=…)` — current LibreOffice treats `soffice=` as a single executable path (list `Popen`, no shell); LO 25.2's `shell=True` hid that on Ubuntu CI. Bootstrap failure is a hard fail (exit 1), not a silent SKIP.
- **Crash Recovery:** `--norestore` suppresses document recovery dialogs that would block the URP pipe.
- **Sidebar Deck Activation:** Tests dispatch `.uno:SidebarDeck.WriterAgentDeck` to show the deck. That dispatch opens the sidebar or switches decks and does not toggle on desktop; `XDeck.activate(True)` is the call that closes a visible deck, so it is not used (see `open_writeragent_deck` in `plugin/doc/live_panels.py`). `wait_for_chat_dialog_controls` polls `XDeck.isActive()` and `XPanels.hasByName("ChatPanel")` until that name has been true for two polls in a row or the timeout elapses, then calls `chat_dialog_controls` once with `fallback_index=False` (a last-moment name flicker does not call `getByIndex`). Neither poll constructs `SfxUnoPanel`. While the deck is missing or inactive, the wait shows it again at most every 0.4 s; `show_writeragent_chat_deck` skips the dispatch when WriterAgentDeck is already showing, so it does not take the focus again. LibreOffice 26.2 `SfxUnoPanel` (`sfx2/source/sidebar/UnoPanel.cxx:36`) dereferences a null deck descriptor if `XPanels.getByName` or `getByIndex` runs right after a deck switch. Between polls, `_vcl_idle_once` calls `process_events_to_idle`, except when `WRITERAGENT_UNO_USER_PROFILE=1` (`make test-mock-sidebar`), where that call can hang the URP pipe: the idle is a 0.05 s sleep and this loop then sleeps another 0.25 s so the poll does not re-walk the deck on every tick.
- **Thread Guard:** Dev builds set `WRITERAGENT_UNO_THREAD_GUARD=0` in the child process. Product ChatPanel hops `get_extension_url` onto VCL; `WRITERAGENT_TESTING=1` still inlines that hop, so URP deck dispatch would abort Dummy-N create without this opt-out.
- **Out-of-Process URP:** Live `SendButtonListener` runs inside `soffice`. Tests drive actions via `uno_click`, query text manipulation, and polling `Enabled` properties. Do not call `processEventsToIdle()` directly on the URP bridge (the deck-switch wait goes through `process_events_to_idle`, and only when not in user-profile mode). `_urp_controls_for_doc` caches resolved controls per document `RuntimeUID` (evicting on disposal or `ctx` change) so URP polls avoid re-walking `XSidebarProvider -> getDecks -> getPanels -> getDialog` under SolarMutex (the observed hang site in CI 46615106661).
- **Opening Calc after a Writer deck:** Do **not** call `desktop.loadComponentFromURL("private:factory/scalc", …)` from the URP test process. After setup shows the Writer deck, that call never returns (120s watchdog; last mock log is often `GET /v1/models`). File→New Spreadsheet by hand is a different path — it starts on VCL. Use `open_calc_document(ctx)` in [`sidebar_test_hooks.py`](../../plugin/chatbot/sidebar_test_hooks.py): it dispatches `chatbot.debug_sidebar.OPEN_CALC`, which posts `factory/scalc` + `_blank` onto soffice `QueueExecutor` (force-marshal; same Dummy-thread rule as Packet G). The URP client polls `XDesktop.getComponents()` until a Calc model appears. Then `adopt_chat_sidebar(ctx, calc)` shows WriterAgentDeck on that frame. Dual-peer tests must keep Writer open (`_blank`, never `_default`) and close Calc in `finally` if later cases expect the Writer session. Isolated: `make test-mock-sidebar FILTER=e12` (or `FILTER=g17`).

### 2.4. Test Harness & Hooks Reference

Debug test hooks live in [`plugin/chatbot/sidebar_test_hooks.py`](../../plugin/chatbot/sidebar_test_hooks.py) and [`tests/chatbot/mock_llm_harness.py`](../../tests/chatbot/mock_llm_harness.py). (These hooks are omitted in release builds).

| Hook | Description | Target Use Case |
|------|-------------|-----------------|
| `sidebar_panel()` / `send_listener()` | Retrieves active `SendButtonListener` after deck initialization. `send_listener(frame)` / `send_listener_for_doc(doc)` pick a dual-deck listener | Base listener access; Packet P |
| `set_query_text(s)` | Sets query text (`Text = s`) and fires `TEXT_UPDATED` | Initiating sends |
| `press_send()` | Dispatches `SEND_CLICKED` / Send button action | Starting chat stream |
| `press_stop()` | Dispatches `STOP_CLICKED` (ActionEvent path) | Cancelling stream (Windows/standard) |
| `press_stop_mouse()` | Calls `notify_stop_mouse_pressed(send_listener)` | GTK mouse-press path (B1b) |
| `pump_until(pred, timeout)` | Pumps idle events until predicate matches or timeout | Waiting for SSE arrival |
| `transcript_contains(s)` | Checks if rich or plain transcript contains substring | Verifying output banners / HTML |
| `send_state()` | Inspects `is_busy`, button labels (`Send`, `Stop`, `Record`, `Accept`, etc.) | FSM verification |
| `wait_idle()` | Waits until `is_busy is False` and not recording | Inter-test synchronization |
| `next_hello_ok()` | Sends `hello`, waits for idle, asserts valid assistant reply | **Mandatory test closer** |
| `mock_config(**flags)` | Reconfigures mock server dynamically (`delay_ms`, `offline`, `fail`) | Dynamic scenario setup |
| `press_record()` | Short click via `notify_record_mouse_pressed` / `notify_record_mouse_released`. No-op unless the label is Record | Starting audio recording |
| `press_stop_rec()` | Same mouse pair, then the Send button action only when the label is Stop Rec | Stopping audio recording |
| `inject_wav(path or bytes)` | Injects mock WAV file to simulate child audio capture | Audio testing without microphone |
| `stub_recorder_child()` | Fakes IPC: `{"status":"ready"}` without opening hardware device. `hang_ready=True` never emits ready (G21 timeout) | Audio init vs recording state |
| `set_audio_supported(bool)` | Overrides `SendButtonState.audio_supported` | Audio support gating (G8, STT) |
| `audio_status()` | Returns `AudioRecorderState.status` and `has_audio` | Audio state assertions |
| `open_calc_document(ctx)` | Posts `factory/scalc` onto soffice VCL (`OPEN_CALC`); polls until a Calc model exists | E12 / G17 / dual-peer Writer+Calc |
| `adopt_chat_sidebar(ctx, doc)` | Show WriterAgentDeck on *doc*; return `(controls, send_listener)` | Bind Calc (or Writer) deck after open |
| `press_accept()` | Fires Send action when label is `Accept` | HITL approval |
| `press_change()` / `press_reject()` | Fires Stop listener `Change` / `Reject` branch | HITL change / rejection |
| `approval_active()` | Checks if `_approval_event is not None` | HITL state verification |
| `execute_debug_sidebar_op("KILL_VENV_WORKER")` | SIGKILLs the live venv worker child inside soffice; snapshot `venv_worker_kills` counts kills | E24 |
| `execute_debug_sidebar_op("SIMULATE_TERMINATION")` | Calls the real `plugin.app._terminate_listener.notifyTermination` without quitting soffice; snapshot `terminate_listener_installed` | M8 |
| `MockLLMConfig.open_streams` | SSE responses the mock is still writing; drops to 0 only when the stream ends or the client hangs up | M7 / M8 |
| `install_fake_tts(mode)` / `clear_fake_tts()` | Fake TTS backend lifecycle via state file (`writeragent_fake_tts.json`) and debug ops `FAKE_TTS_HOLD`, `FAKE_TTS_CRASH`, `FAKE_TTS_MISSING`, `FAKE_TTS_OFF`. Test-hook only; production `tts_service` does not read this file | Packet T |

Fake hold/stop still restores `_current` so the in-flight worker's `on_complete` runs. The restore is published under `_FAKE_TTS_LOCK` before that lock is released, and the hooked `_end_utterance` takes the same lock. Otherwise `stop_speech` cancels the scope and kills the child first, the worker treats the utterance as superseded, and `on_complete` never runs. Production `stop_speech` does not restore; playback-only Stop disables the button itself.

### 2.5. Universal Invariants & Pass/Fail Criteria

Every test must satisfy:
1. **LibreOffice Stays Alive:** No crash, no UI deadlock, and no `NestedDrainOwnerError`.
2. **Terminal State Cleanliness:** `is_busy` becomes `False`; Send button is re-enabled for text entry.
3. **Session Recoverability:** `next_hello_ok()` passes at the conclusion of the test.
4. **Clean Queue Types:** Background-to-UI streaming uses `StreamQueueKind` enum members, never bare strings.

---

## 3. Unified Packet Test Suites

---

### Packet B — Stop, Drain Loop, Send/Record FSM

- **Focus:** Cancelling streams while worker holds SSE socket, drain exit on main thread, `SendButtonState` transitions, latching stop state.
- **Mode:** Automated (`make test-mock-sidebar FILTER=B`).
- **Status Summary:**
  - **Landed / OK:** B1a, B1c, B2, B3, B3b, B6, B7, B9, B10, B11, B13, B14, B15, B16, B19, B21.
  - **Dropped (not backlog):** B1b (mouse), B8 (`TEXT_UPDATED` over URP), B5 (resize), B17, B18, B20, B22, B23. B4/B12 live in Packet G.

| ID | Mode | Mock / Trigger | Steps / Actions | Expected Pass Behavior | Status / Notes |
|:--:|:----:|----------------|-----------------|------------------------|:--------------:|
| **B1a** | CI | `--delay-ms 40`, `keep talking` | Pump ≥1 chunk, call `press_stop()` | Transcript has `[Stopped by user]` (not replaced by `No response.`); `is_busy` becomes False; `next_hello_ok()` succeeds; `wait_for` matches assistant text, not prompt | **OK / Landed** |
| **B1b** | CI | Same as B1a | Cancel using `press_stop_mouse()` | Same as B1a via GTK mouse listener path (`STOP_CLICKED (mousePressed)`) | **Dropped** (mouse hook) |
| **B1c** | CI | B1a scenario | Assert state after Stop | Rich tail is NOT re-pasted as full HTML of the ramble; no `_copy_formatted…` after stop; verified isolated from previous busy state | **OK / Landed** |
| **B2** | CI | Ramble | Call `press_stop()`, then immediately `press_send()` | Single in-flight send; no stuck "Starting…"; `_active_q` not dual-owned; `next_hello_ok()` | **OK / Landed** |
| **B3** | CI | Ramble | Call `press_stop()` twice quickly | Second click is a no-op; no exceptions; `next_hello_ok()` | **OK / Landed** |
| **B3b** | CI | Idle state | Call `press_stop()` while idle | No crash; button labels unchanged; Send still functional | **OK / Landed** |
| **B4** | CI | Empty query, venv configured | Record → Stop Rec without speaking | Button transitions Record ↔ Stop Rec ↔ Send; no send if empty | **Dropped** (Packet G) |
| **B6** | CI | Default | Call `press_send()` twice rapidly | FSM rejects second send (`is_busy`); exactly one stream; `next_hello_ok()` | **OK / Landed** |
| **B7** | CI | Empty query | Send with empty query and no audio | No `StartSendEffect`; zero HTTP requests sent to mock | **OK / Landed** |
| **B8** | CI | Empty ↔ text | `TEXT_UPDATED` empty ↔ nonempty transitions | Send enabled only when text is present | **Dropped** (URP `TEXT_UPDATED`) |
| **B9** | CI | Ramble | Allow stream to finish naturally (no Stop), wait idle | Button returns to Send; subsequent Stop on a second ramble works | **OK / Landed** |
| **B10** | CI | Ramble | Stop stream; `next_hello_ok()`; ramble + Stop again | Stop functions multiple times across a single panel lifetime | **OK / Landed** |
| **B11** | CI | Ramble | Stop stream; assert query box state | Query text restored as designed; no focus steal after stop | **OK / Landed** |
| **B12** | CI | Empty query | `RECORD_CLICKED` then `STOP_REC_CLICKED` (no WAV) | Returns to Send; no chat POST; typed hello works | Handled in **Packet G** |
| **B13** | CI | High `delay-ms` | Call `press_send()`, Stop **before** first SSE chunk | Cancels starting state cleanly; not stuck in Stop; no `LLM request lane lock` | **OK / Product Fix Landed** |
| **B14** | CI | `think out loud`, delay | Stop during `[Thinking]` stream | Thinking banner cleared/frozen; Stopped banner shown; `next_hello_ok()` | **OK / Landed** |
| **B15** | CI | Multi-step serial | hello → ramble + Stop → `say nothing` → hello | Four distinct terminal states; never gets stuck busy | **OK / Landed** |
| **B16** | CI | `comment_add` (tool-only), high delay | Stop **before** tool executes | Comment never added to document; `is_busy` becomes False; `next_hello_ok()` | **OK / Landed** |
| **B19** | CI | `insert a comment` on empty doc | Stop after first tool result (sequential rounds) | Second tool never runs; returns to idle; `next_hello_ok()` | **OK / Landed** |
| **B21** | CI | Ramble | Click `controls["clear"]` during stream | Greeting visible; Clear stops the stream (idle, ramble does not land); `next_hello_ok()` does not resurrect the ramble | **OK / Landed** |

#### Dropped Cases (Packet B)
- **B1b (GTK mouse Stop):** Same FSM as B1a (`press_stop()`). Not worth an in-process mouse hook.
- **B8 (Send enabled iff query nonempty):** Needs URP `TEXT_UPDATED` sync; covered enough by B7 (empty send) in practice.
- **B5 (Resize during stream):** Visual-only; no URP assertion. Use the product if you care about repaint.
- **B17 (Stop vs STREAM_DONE race):** Non-deterministic over URP; covered by B1a (mid-stream) and B9 (natural end).
- **B18 (Stop × 5 soak):** Redundant with B10 (cancelling twice in one panel lifetime).
- **B20 (Stop during UpdateDocumentContext):** Not observable over URP; covered by E5.
- **B22 (Clear after Stop):** Folded into B21.
- **B23 (Stop after STREAM_DONE):** FSM is already idle (covered by B3b).

#### Technical Scratchpad: B13 Fix Details
- **Issue:** Stopping before/during early SSE closed the socket, but `streaming_loop` continued reading while `finally: response.read()` blocked for `request_timeout`, holding `llm_request_lane`.
- **Resolution:** Latched `_stopped` in `LlmClient.stop()`, changed loop to `break` on stop, skipped body drain when stopped, ensured late `register_client` triggers `stop()`, and cleared stop state on next UI send.

---

### Packet C — Empty / Truncated Model

- **Focus:** Correct surfacing of `finish_reason=length`, `finish_reason=stop`, `finish_reason=content_filter`, preventing stale HTML re-render.
- **Mode:** Automated (`make test-mock-sidebar FILTER=C`).
- **Status:** **4 Landed** (C1, C3, C4, C5; C2 folded into C1).

| ID | Mode | Mock / Trigger | Steps / Actions | Expected Pass Behavior | Status / Notes |
|:--:|:----:|----------------|-----------------|------------------------|:--------------:|
| **C1** | CI | `say nothing` | Send `say nothing` | Suffix shows `[Response truncated -- the model ran out of tokens...]` (not Debug banner); `next_hello_ok()` succeeds | **OK / Landed** |
| **C2** | CI | Follow up to C1 | Send `hello` after C1 | Normal HTML chat recovery; verified by C1 `_hello_ok()` | **Folded into C1** |
| **C3** | CI | Scenario `empty` | Send `round one`, `round two`, `round three` | Truncated banner each round; transcript does not accumulate garbage HTML; `next_hello_ok()` | **OK / Landed** |
| **C4** | CI | `empty finish stop` | Send `empty finish stop` | Shows `[No text from model; any tool changes were still applied.]` plus `[Debug: … finish_reason='stop'…]`; `next_hello_ok()` | **OK / Landed** |
| **C5** | CI | `content filter` / `filtered reply` | Send `content filter` | Suffix shows `[Content filter: response was truncated.]` (not length or Debug banner); `next_hello_ok()` | **OK / Landed** |

---

### Packet D — Reasoning vs Content

- **Focus:** Separation of `delta.reasoning` (`[Thinking]`) from final HTML body, handling XML `<think>` tags, preventing reasoning from leaking into tool parameters.
- **Mode:** Automated (`make test-mock-sidebar FILTER=D`).
- **Status:** **4 Landed** (D1–D4).

| ID | Mode | Mock / Trigger | Steps / Actions | Expected Pass Behavior | Status / Notes |
|:--:|:----:|----------------|-----------------|------------------------|:--------------:|
| **D1** | CI | `think out loud`, `delay_ms=80` | Send query, poll `[Thinking]` while busy, wait idle | `[Thinking]` visible mid-stream; replaced by mock HTML body after idle; `decided_tools == []`; `next_hello_ok()` | **OK / Landed** |
| **D2** | CI | `think tags` | Send query, wait idle | Final transcript contains HTML body without raw `<think>` or `</think>` tags; `next_hello_ok()` | **OK / Landed** |
| **D3** | CI | `reasoning details` | Send query, poll `[Thinking]`, wait idle | Mid-stream `[Thinking]` displayed; clean HTML body on completion; `decided_tools == []`; `next_hello_ok()` | **OK / Landed** |
| **D4** | CI | `think out loud` then `look up cats` | Complete thinking turn, then send research query | Prior reasoning is NOT injected into `tool_calls` history; `last_assistant_tool_calls == []`; `next_hello_ok()` | **OK / Landed** |

---

### Packet E — Tools, Delegate, HITL, Context Refresh

- **Focus:** Executing UNO mutations on the UI thread during drain, nested agent delegation, Human-in-the-Loop (HITL) approval, document context refresh.
- **Mode:** Automated (`make test-mock-sidebar FILTER=E`).
- **Status Summary:**
  - **Landed:** E1, E3, E4, E5, E6, E7, E8a, E9, E9a, E9b, E9e, E10, E11, E12, E13, E14, E15, E17, E21, E22.
  - **Dropped:** E2 (live net), E8b/E9d (mouse), E9c (Change dialog), E16, E18, E19, E20, E23, E24.

| ID | Mode | Mock / Trigger | Steps / Actions | Expected Pass Behavior | Status / Notes |
|:--:|:----:|----------------|-----------------|------------------------|:--------------:|
| **E1** | CI | `--offline`, `look up latest Python` | Send query | Query is delegated with `domain=web_research`; smol research steps execute; HTML summary in transcript; mock sees `### CURRENT QUERY:`; `next_hello_ok()` | **OK / Landed** |
| **E2** | CI | `look up …` (online) | Send query with live DuckDuckGo | Single `web_search` → `visit_webpage` → HTML wrap-up (no infinite loop) | **Dropped** (live network; E1 offline covers the loop) |
| **E3** | CI | Document with text "Welcome…", `add a comment` | Send query | Comment anchored on first word; log shows `comment_add`; sidebar mentions comment; `next_hello_ok()` | **OK / Landed** |
| **E4** | CI | **Empty** doc, `insert a comment` | Send query | Two-round loop: `apply_content` then `comment_add`; doc nonempty; `next_hello_ok()` | **OK / Landed** |
| **E5** | CI | `insert filler` | Send query | Paragraph appended; next turn's system prompt includes updated length (`refresh_document_context`); `next_hello_ok()` | **OK / Landed** |
| **E6** | CI | `two tools` / `in parallel` | Send query | Both `search` and `get_tree` execute in one turn; single HTML summary; `next_hello_ok()` | **OK / Landed** |
| **E7** | CI | `outline this` | Send query | Calls `delegate_to_subagent`; inner discovery executes; returns canned outline; `next_hello_ok()` | **OK / Landed** |
| **E8a** | CI | `outline this`, `delay_ms=80`, `sync_delay_ms=8000` | Call `press_stop()` during nested POST | Nested agent stops; `is_busy` becomes False; log shows `SendCancellation` / `USER_STOPPED`; `next_hello_ok()` | **OK / Landed** |
| **E8b** | CI | Same as E8a | Cancel with `press_stop_mouse()` | Same cancellation behavior via mouse listener | **Dropped** (mouse; E8a covers Stop) |
| **E9** | CI | Prompt for web research on | Send query triggering HITL approval | Send button label becomes `Accept`; Stop label becomes `Change` / `Reject`; `is_busy` remains True | **OK / Landed** |
| **E9a** | CI | E9 state | Call `press_accept()` | Approval clears; tool execution completes; button labels revert to Send/Stop; `next_hello_ok()` | **OK / Landed** |
| **E9b** | CI | E9 state | Call `press_reject()` | Approval clears; tool aborted; returns to idle; `next_hello_ok()` | **OK / Landed** |
| **E9c** | CI | E9 state | Call `press_change()` | Triggers change dialog or applies modified query; must not log stream cancel | **Dropped** (dialog hook) |
| **E9d** | CI | E9 state | Call `press_stop_mouse()` | No stream cancellation; remains in `approval_active()` | **Dropped** (mouse; E9e covers ActionEvent Stop) |
| **E9e** | CI | E9 state | Call `press_stop()` ActionEvent | Dispatches Change/Reject branch, NOT `StopSendEffect` | **OK / Landed** |
| **E10** | CI | Tool follow-up returning 500 | Send tool query | Tool error displayed in transcript; returns to idle; `next_hello_ok()` | **OK / Landed** |
| **E11** | CI | `insert filler` then `add a comment` | Send as two sequential turns | Both mutations applied; context refreshed between turns; `next_hello_ok()` | **OK / Landed** |
| **E12** | CI | Calc doc, `list sheets` | `open_calc_document` + Calc deck send | Calc tools advertised; `get_sheet_summary` (or `sheet_list` if specialized is on the wire); HTML wrap-up; Writer session restored | **OK / Landed** |
| **E13** | CI | `comment_add` with mock tool delay | Call `press_stop()` during tool execution | Partial/no mutation; not stuck busy; no UI freeze; `next_hello_ok()` | **OK / Landed** |
| **E14** | CI | `outline this` | Run delegate twice in succession | Nested agent functions repeatedly without stale session leaks; `next_hello_ok()` | **OK / Landed** |
| **E15** | CI | `insert filler` | Stop after tool result queued, before HTML | Mutation applied; UI returns to idle; no double drain; `next_hello_ok()` | **OK / Landed** |
| **E17** | CI | `empty nested answer` | Specialized delegate returns empty answer | Main wrap-up displays clean empty banner; no stale HTML paste-over; `next_hello_ok()` | **OK / Landed** |
| **E21** | CI | `mixed tools` / `one tool fails` | Send query | `apply_content` succeeds while `comment_add` fails; mutation kept, error surfaced; `next_hello_ok()` | **OK / Landed** |
| **E23** | mock-sidebar | Scripted rule `prompt cell ping`, then `error 401` | Open Calc; `setFormula('=PROMPT(...)')` on A1 and A2 | A1 shows the exact mock reply via one `stream=False` POST; A2 shows error text (401); `next_hello_ok()` | **Landed** |
| **E24** | mock-sidebar | `run slow python` | Kill the venv worker (`KILL_VENV_WORKER`, repeated until the tool round returns) | Tool round returns an error (no `slept`); turn goes idle; `next_hello_ok()` | **Landed** |
| **E22** | CI | `endless nested outline` | Specialized delegate never finishes | Triggers max tool budget error; main UI returns to idle; inner `decided_tools` must not include `final_answer` / `workflow_finished`; `next_hello_ok()` | **OK / Landed** (leftover Calc after E12/P advertises `peer_send_work / peer_send_result`; mock must not take the Packet P finish-immediately path — never-finish / phrase wins so smol hits `chatbot.max_tool_rounds`) |

#### Dropped Cases (Packet E)
- **E2 (Live DuckDuckGo):** CI must stay offline; E1 covers the research loop.
- **E8b / E9d (Mouse Stop / HITL):** Same as B1b; ActionEvent paths landed (E8a, E9e).
- **E9c (HITL Change dialog):** No URP dialog hook; Accept/Reject landed.
- **E16 (Unknown domain):** Covered by unit tests and E10.
- **E18 (Zero search hits):** Tool content variation, not a drain hang.
- **E19 (Tool validation error):** Covered by unit tests (`test_tool.py`).
- **E20 (Close doc mid-tool):** Kills shared soffice; out of harness (same as former H4).
- **E23 (Shorter-doc context refresh):** Same code path as E5.
- **E24 (In-process listener gap):** Same as dropped E9c.

---

### Packet F — HTTP / SSE Errors and Hangs

- **Focus:** Network errors (500, 429, 401, 403), socket drops mid-stream without `[DONE]`, malformed SSE lines, connection resets, timeout recovery.
- **Mode:** Automated (`make test-mock-sidebar FILTER=F`).
- **Status Summary:**
  - **Landed:** F1, F2, F3a, F4, F5, F6, F7, F8, F9, F10, F12, F13, F14, F15, F16, F17.
  - **Dropped:** F3b (mouse), F11 (two DONE wait), F18 (event ping), F19–F32 (unit-tested envelopes).

| ID | Mode | Mock / Trigger | Steps / Actions | Expected Pass Behavior | Status / Notes |
|:--:|:----:|----------------|-----------------|------------------------|:--------------:|
| **F1** | CI | `crash the stream` | Send query, then `hello` | Error surfaced in UI (not a hang); `next_hello_ok()` succeeds | **OK / Landed** |
| **F2** | CI | `rate limit` / `error 429` | Send query | Distinct 429 error displayed; prior assistant text not overwritten; `next_hello_ok()` | **OK / Landed** |
| **F3a** | CI | `hang the stream` or `--fail hang --fail-after-chunks 4` | Send query, wait timeout or call `press_stop()` | UI does not freeze; returns to idle or Stopped; `next_hello_ok()` succeeds | **OK / Landed** |
| **F3b** | CI | Hang scenario | Cancel with `press_stop_mouse()` | Same cancellation behavior via GTK mouse hook | **Dropped** (mouse; F3a/F17 cover Stop) |
| **F4** | CI | `sse pings` / `--sse-comments` | Send `hello` | Stream parses cleanly; comment lines ignored; HTML renders | **OK / Landed** |
| **F5** | CI | `--fail http500` (all requests) | Send query, then disable fail, send `hello` | Consistent error display; Settings remain accessible; recovery `hello` succeeds | **OK / Landed** |
| **F6** | CI | Ramble + hang (`--scenario ramble --fail hang`) | Send query, call `press_stop()` | Stops or surfaces error; soffice never wedges; `next_hello_ok()` | **OK / Landed** |
| **F7** | CI | `error 401` / unauthorized | Send query | Auth error message surfaced; `next_hello_ok()` succeeds | **OK / Landed** |
| **F8** | CI | `error 403` / forbidden | Send query | Forbidden error message surfaced; `next_hello_ok()` succeeds | **OK / Landed** |
| **F9** | CI | `malformed sse` (`data: {not json}`) | Send query | Skips invalid chunk or surfaces error; returns to idle; `next_hello_ok()` | **OK / Landed** |
| **F10** | CI | `truncated json` (`data: {`) | Send query | Handles incomplete JSON chunk; completes or surfaces error; `next_hello_ok()` | **OK / Landed** |
| **F11** | CI | `two dones` | Send query | Handles double `[DONE]` lines cleanly | **Dropped** (transcript wait; parser covered in unit tests) |
| **F12** | CI | `empty body` (HTTP 200, 0 bytes) | Send query | Surfaces empty model or error banner; `next_hello_ok()` succeeds | **OK / Landed** |
| **F13** | CI | `connection reset` (closed socket) | Send query | Surfaces network error; returns to idle; `next_hello_ok()` | **OK / Landed** |
| **F14** | CI | 429 followed by `hello` | Send 429 query, immediately send `hello` | Rapid recovery; no sticky rate-limit state; `hello` succeeds | **OK / Landed** |
| **F15** | CI | F1 (500) → F2 (429) → `hello` | Send sequential failing queries | Both errors visible in history; FSM stays healthy; `hello` succeeds | **OK / Landed** |
| **F16** | CI | Mock delay > client timeout | Send query | `ERROR_OCCURRED` event fired; Send button re-enabled; `next_hello_ok()` | **OK / Landed** |
| **F17** | CI | Hang scenario | Call `press_stop()` during F3 hang | Stream cancelled cleanly; returns to idle; `next_hello_ok()` | **OK / Landed** |
| **F18** | CI | `event ping` | Send query with named SSE events | Named events ignored or parsed without crashing | **Dropped** (transcript wait; F4 covers SSE comments) |

#### Dropped Cases (Packet F)
- **F3b (Mouse Stop during hang):** F3a / F17 cover Stop.
- **F11 / F18:** URP transcript wait mismatch; SSE envelopes covered by unit tests and F4 (`: ping` comments).
- **F19–F32:** Redundant HTTP/SSE envelope cases (redirects, 204, Content-Length header edge cases, BOM, charset encoding, `Retry-After`). These are fully verified in unit tests ([`tests/framework/test_client_llm.py`](../../tests/framework/test_client_llm.py)) and do not require full UNO sidebar execution.

---

### Packet G — Mocked Audio and STT

- **Focus:** Dual state machines (`SendButtonState` vs `AudioRecorderState`), mock audio child process via IPC stub (`/tmp/writeragent_stub_recorder.json`). The runner exports `WRITERAGENT_TESTING=1` into soffice (`make test-mock-sidebar`), and a process without that variable does not read the file (a normal session ignores `/tmp/writeragent_stub_recorder.json`). Native `input_audio` chat completions, fallback to `/v1/audio/transcriptions` STT. Empty STT (G27) finishes via `SEND_COMPLETED`; STT HTTP error (G28) and chat 500 (G13) finish via `ERROR_OCCURRED`. Both events must clear `has_audio` — the WAV is already deleted, and leaving the flag True leaves a dead Send button.
- **Mode:** Automated (`make test-mock-sidebar FILTER=G`).
- **Status Summary:**
  - **Landed:** G1–G17, G21, G27, G28, G29.
  - **Dropped:** G18 (HITL Record), G19–G26, G30.

| ID | Mode | Mock / Trigger | Steps / Actions | Expected Pass Behavior | Status / Notes |
|:--:|:----:|----------------|-----------------|------------------------|:--------------:|
| **G1** | CI | Native audio model, empty query | `press_record()` → stub ready → `press_stop_rec()` → inject WAV | Native chat POST includes `input_audio`; transcript displays canned line; `has_audio` cleared; `next_hello_ok()` | **OK / Landed** |
| **G2** | CI | Typed query + audio | Type `hello` then Record → Stop Rec | Assistant reply acknowledges both typed text and audio transcript; `next_hello_ok()` | **OK / Landed** |
| **G3** | CI | G1 flow | Inspect SQLite/JSON session history | Audio payload stripped from stored history; replaced with `[Audio Attached]`; no large base64 strings | **OK / Landed** |
| **G4** | CI | Silence auto-stop | Trigger host silence auto-stop via `STOP_REC_CLICKED` | Dispatches on main thread; completes native audio send; `next_hello_ok()` | **OK / Landed** |
| **G5** | CI | Text-only model (`audio_supported=False`) | Record → Stop Rec | Calls `POST /v1/audio/transcriptions` (STT); query populated with transcribed text then sent | **OK / Landed** |
| **G6** | CI | `--transcript Custom line.` | G1 flow | Sidebar transcript displays `"Custom line."` | **OK / Landed** |
| **G7** | CI | Ramble in flight | Call `press_record()` during stream | Action rejected (`is_busy`); stream continues; Stop still functions; no second worker | **OK / Landed** |
| **G8** | CI | `audio_supported=False` | Empty query box | Record button disabled/hidden; typed Send functions normally | **OK / Landed** |
| **G9** | CI | Active recording | Call `press_record()` twice | Second click is a no-op; recording continues; single child stub | **OK / Landed** |
| **G10** | CI | Idle state | Call `press_stop_rec()` while idle | No crash; button remains Send | **OK / Landed** |
| **G11** | CI | Active recording | Call `press_stop()` (stream cancel) | Does not trigger Stop Rec; cleanly cancels or ignores; `next_hello_ok()` | **OK / Landed** |
| **G12** | CI | Recording with failed stub | Trigger child crash / error event | `audio_status` transitions to error then idle; Send re-enabled; no stuck Stop Rec | **OK / Landed** |
| **G13** | CI | Record → Stop Rec | Mock chat POST returns 500 | Error surfaced in transcript; `has_audio` cleared; can record again; `next_hello_ok()` | **OK / Landed** |
| **G14** | CI | Missing / 0-byte WAV | Record → Stop Rec with missing WAV | Send aborted or error surfaced; returns to idle; `next_hello_ok()` | **OK / Landed** |
| **G15** | CI | Active recording | Call `press_send()` while recording | FSM ignores Send; recording continues; Stop Rec then send succeeds | **OK / Landed** |
| **G16** | CI | Rapid retake | Record → Stop Rec → immediately Record again | Second recording replaces previous audio; single in-flight capture | **OK / Landed** |
| **G17** | CI | Calc deck | G1 flow after `open_calc_document` | Native audio path functions on Calc deck; Writer session restored | **OK / Landed** |
| **G18** | CI | HITL active | Call `press_record()` during HITL approval | Record ignored (approval owns button states); E9 flow remains valid | **Dropped** (HITL; E9 covers approval buttons) |
| **G21** | CI | Stub hang (`hang_ready`) | Record with child that never reports `ready` | Init timeout fires; `audio_status` error; returns to idle Send; `next_hello_ok()` | **OK / Landed** |
| **G27** | CI | STT empty text | STT returns empty string from valid WAV | Query stays empty; no chat send; returns to idle; `next_hello_ok()` | **OK / Landed** |
| **G28** | CI | STT error JSON | STT endpoint returns error payload | Error surfaced in UI; `has_audio` cleared; `next_hello_ok()` | **OK / Landed** |
| **G29** | CI | Native audio returns 400 | Chat POST with `input_audio` fails 400 (`fail_native_audio`) | Falls back to STT on same drain; surfaces `[Model does not support audio. Falling back to STT...]`; `next_hello_ok()` | **OK / Landed** |

#### Dropped Cases (Packet G)
- **G18 (Record during HITL):** E9 already owns the buttons; not worth a second HITL hook.
- **G19 (Child auto-stop JSON):** Covered by unit tests ([`test_silence_detector.py`](../../tests/audio/test_silence_detector.py)) and G4.
- **G20 (Corrupted IPC line):** Covered by unit tests.
- **G22 (Silent child exit):** Variant of G12.
- **G23–G24 (Corrupt / 0-byte WAV):** Folded into G14.
- **G25–G26 (Late WAV timing races):** Flaky over URP; covered by unit tests.
- **G30 (Stale WAV cleanup):** Covered by G16.
- **Open (`[3400]`):** Add a native test that `chk_voice` has an accessible name.

---

### Packet O — Vision OCR

- **Focus:** Sidebar OCR workflow (insert/return text), document-type support (Writer/Calc; the vision tool rejects Draw), a fake OCR backend installed in soffice via `set_fake_vision` (only `run_vision` and the venv gate are replaced), and errors (timeout, export failure, disabled state).
- **Mode:** Automated (`make test-mock-sidebar FILTER=O`).

| ID | Mode | Mock / Trigger | Steps / Actions | Expected Pass Behavior | Status / Notes |
|:--:|:----:|----------------|-----------------|------------------------|:--------------:|
| **O1** | CI | Embedded image | Insert image in Writer; select it; send `OCR image` | OCR result inserted and returned; sidebar goes idle; `next_hello_ok()` | **Landed** |
| **O2** | CI | Calc graphic | Open Calc, insert a cell-anchored graphic and select it; send `OCR image` | One OCR of that graphic; sidebar goes idle; `next_hello_ok()` | **Landed** |
| **O3** | CI | OCR disabled | Fake `unavailable` (venv gate False); `OCR image` | Clean error surfaced (no crash/hang); nothing inserted; sidebar goes idle; `next_hello_ok()` | **Landed** |
| **O4** | CI | OCR timeout | Send `OCR image` with mock timeout | Clean JSON error surfaced; sidebar goes idle; `next_hello_ok()` | **Landed** |
| **O5** | CI | Stop during OCR | Send `OCR image` then click Stop | Stop reaches the running OCR (stop_checker), which ends USER_STOPPED; no OCR text inserted; sidebar goes idle; `next_hello_ok()` | **Landed** |
| **O6** | CI | Export failure | Send `OCR image` with export mocked to fail | Clean error surfaced; sidebar goes idle; `next_hello_ok()` | **Landed** |
| **O7** | CI | Rapid retry | Send `OCR image` then immediately `OCR image` again | No duplicate output; `next_hello_ok()` | **Landed** |
| **O8** | CI | Multi-image selection | Insert 3 images with text between; select range; `OCR image` | Image 2 fails; all 3 still OCR'd in document order; results 1 and 3 after their images; Between1–4 exactly once; failed image named in transcript; `next_hello_ok()` | **Landed** |

---

### Packet P — Dual-sidebar peer (#673)

- **Focus:** Writer + Calc sidebars sharing one process-global mock OpenAI server. Scripts branch on advertised tools, `[Peer from:]` envelopes, and the specialized-inner wire.
- **Mode:** Automated (`make test-mock-sidebar FILTER=P`). Unit scripts always run in `make pytest` (`tests/scripts/test_mock_llm_server.py`).
- **Protocol locked:** outer main delegates `document_research` (never advertises `peer_send_work / peer_send_result`); inner `peer_send_work / peer_send_result` then `workflow_finished` immediately; Calc does `write_range` then delegates to reply with `envelope kind (work/result)`.
- **Calc open:** same `open_calc_document` / `adopt_chat_sidebar` helper as E12/G17 (VCL-posted `factory/scalc` + `_blank`; keep Writer open). Never `loadComponentFromURL("private:factory/scalc")` from the URP client after a Writer deck. After Writer Ready, P1 dispatches `KICK_PEERS` so soffice starts the queued extracted send. If dual decks cannot be wired, P1–P3 SkipTest — unit scripts still lock finish-after-accepted, reply-via-specialized, and busy-then-queue.

| ID | Mode | Mock / Trigger | Steps / Actions | Expected Pass Behavior | Status / Notes |
|:--:|:----:|----------------|-----------------|------------------------|:--------------:|
| **P1** | mock-sidebar | `Ask the budget workbook to add a Total row` | Dual decks; Writer send | Both Ready; Calc wrote Total; Writer saw reply; finish immediately after accepted; no outer `peer_send_work / peer_send_result` | **Landed** (SkipTest if Calc deck cannot open) |
| **P2** | mock-sidebar | `wait after accepted then hang` | Writer send; assert before max_steps | Specialized stays in discovery after accepted; Calc does not `write_range` | **Landed** (same skip) |
| **P3** | mock-sidebar + unit | Writer Ready, then `keep talking` (slow SSE); `KICK_PEERS` after Stop enabled | Writer busy when Calc `peer_send_work / peer_send_result`s | Reply queues (no row yet); after Stop/Ready + kick, extracted send starts | **Landed** (live may SkipTest if dual-deck Send misses ramble; units `test_p3_*` always lock; E12 follow-up if Calc deck missing). Calc reply specialized task is the scripted `Reply to the peer envelope … envelope kind (work/result)=` string — mock peer-inner must match that, not only inbound "add a total row", or leftover-Calc discovery (`research_list_nearby_files`) finishes without a reply. |

See [peer-messaging.md](../chat/peer-messaging.md#dual-mock-peer-tests). Open follow-ups: make the live P3 test drive the queue `[3426]` and log how often its 6 s ramble detection skips `[3428]`.

---

### Packet K — Sidebar compaction (#712 + #713)

- **Focus:** Proactive compact at the tiered threshold, overflow compact-and-retry (≤3), kill switch, process death ≠ overflow. Chat mode only.
- **Mode:** Automated (`make test-mock-sidebar FILTER=K`). Unit scripts in `make pytest` (`tests/scripts/test_mock_llm_server.py`, `tests/chatbot/test_compaction.py`).
- **Window:** `writeragent-mock` is in `DEFAULT_MODELS` (`ids.mock`, `context_length` 32768) so `resolve_context_window` has a denominator. 8192 left `keep=None` against the live Writer system prompt plus 14 tool schemas. Not Hermes 256k. `chat_max_tokens` is not subtracted.
- **History grow:** URP Packet K calls debug `INFLATE_HISTORY` (`sidebar_test_hooks.inflate_sidebar_history`) to pad `ChatSession.messages` in soffice. Streaming `flood history` through the rich control was not a reliable way to land those bytes on the model-facing list. The URP client puts the dispatch document's `RuntimeUID` on the debug URL (`INFLATE_HISTORY&uid=`). Soffice inflate/snapshot look up that panel via the production live-panel map — not soffice `getCurrentComponent()` (leftover Calc after Packet P / E12 is often still current there) and not WeakSet[0]. Returning `panels[0]` padded the wrong `ChatSession` while URP Send clicked Writer (CI: `n_messages=2`, no summarizer, no overflow respawn). A miss with more than one live panel now returns None. A named uid matches `_live_panel_uid` stored at register. `uno_same` is not called off the main thread. Packet K re-adopts Writer and pins `writeragent-mock` on those same controls so slash-LRU ids cannot `no_window` the send path.
- **Summarizer:** non-stream `request_with_tools` with the compaction system prompt returns a canned summary. Phrase matching does **not** run on dumped `<conversation>` history.

| ID | Mode | Mock / Trigger | Steps / Actions | Expected Pass Behavior | Status / Notes |
|:--:|:----:|----------------|-----------------|------------------------|:--------------:|
| **K1** | CI | `INFLATE_HISTORY` then `hello` | Grow ChatSession past 32768×75%; send | Mock saw a non-stream summarizer; hello stream has `[CONVERSATION SUMMARY]` (not raw full history); `next_hello_ok()` | **OK / Landed** |
| **K2** | CI | `INFLATE_HISTORY` then `overflow once` | First stream HTTP 400 `prompt is too long` | Worker respawns with force compact; succeeds on retry (2–3 stream POSTs); `next_hello_ok()` | **OK / Landed** |
| **K3** | CI | `chat_compaction_enabled: false`, `overflow once` | Send overflow phrase | No summarizer; no respawn; today's `[API error: … prompt is too long]` path; restore flag; `next_hello_ok()` | **OK / Landed** |
| **K4** | CI | `llama process died` | Send death phrase | No compact retry; error surfaced; `next_hello_ok()` | **OK / Landed** |

Smol ReAct web-research subagent compaction is out of scope.

---

### Packet T — TTS races and child lifecycle

- **Focus:** TTS stop / cut-off / crash / missing binary, fake child, no audio device.
- **Mode:** Automated (`make test-mock-sidebar FILTER=T`).
- **Scope note:** Hands-free echo is not a Packet T case; sticky restart stays on the panel unit tests.

| ID | Mode | Mock / Trigger | Steps / Actions | Expected Pass Behavior | Status / Notes |
|:--:|:----:|----------------|-----------------|------------------------|:--------------:|
| **T1** | mock-sidebar | `hold` mode, `hello` | Send hello; assert Stop enabled; press Stop | Hold child killed and reaped within 1.0s; Stop did not start new clip; returns to idle within 3.0s; clean transcript | **Landed** |
| **T2** | mock-sidebar | `hold` mode, `hello` | Send hello; set delay 1.5s; click Send next turn | Turn one child reaped within 1.0s of click returning; spawn_count == 1 at cut; restore delay; turn two child spawns; no overlap | **Landed** |
| **T3** | mock-sidebar | `crash` mode, `hello` | Send hello; child exits 2 | Clean transcript; returns to idle within 3.0s; return code 2; no overlap; max_alive == 1 | **Landed** |
| **T4** | mock-sidebar | `missing` mode, `hello` | Send hello; binary not found | Clean transcript; returns to idle within 3.0s; spawn_count == 0; speak_calls >= 1; no player commands executed | **Landed** |

---



---

### Packet I — Image generation

- **Focus:** The `image_generate` tool lifecycle, delays, endpoint errors, and undo on live Writer/Calc/Draw documents.
- **Mode:** Automated (`make test-mock-sidebar FILTER=I`).

| ID | Mode | Mock / Trigger | Steps / Actions | Expected Pass Behavior | Status / Notes |
|:--:|:----:|----------------|-----------------|------------------------|:--------------:|
| **I1** | mock-sidebar | `generate an image` (Writer) | Send query | Delegates to the `images` domain; one `/images/generations` POST; exactly one graphic inserted, non-zero size, anchored AS_CHARACTER; `next_hello_ok()` | **Landed** |
| **I2** | mock-sidebar | `generate an image` (Calc) | Open Calc; send query | One image POST; Calc draw page shape count +1; `next_hello_ok()` (Draw/Impress not covered) | **Landed** |
| **I3** | mock-sidebar | `generate an image` + `fail_image=500` | Send query | Image endpoint returns 500; clean error banner surfaced; no empty graphic inserted; `next_hello_ok()` | **Landed** |
| **I4** | mock-sidebar | `generate an image` + `image_delay=slow` | Click Stop while generating | No image inserted later; no leaked threads; sidebar returns to idle; `next_hello_ok()` | **Landed** |
| **I5** | mock-sidebar | `generate an image` + 30s delay, `request_timeout=5` (set in soffice) | Slow response hits timeout (client retries) | Turn ends before the mock answers; clean error surfaced; no empty graphic inserted; `next_hello_ok()` | **Landed** |
| **I6** | mock-sidebar | `generate two images` | Two `image_generate` calls in one inner turn | Two image POSTs; two distinct graphics inserted; `next_hello_ok()` | **Landed** |
| **I7** | mock-sidebar | `generate an image` + malformed | Endpoint returns malformed JSON/base64 | Clean error surfaced; no empty graphic inserted; `next_hello_ok()` | **Landed** |
| **I8** | mock-sidebar | `generate an image` + Undo | Insert image, then dispatch `.uno:Undo` | Image removed from document in one step; graphic count -1; `next_hello_ok()` | **Landed** |

### Packet R — Tracking / Redline Sidebar Actions

- **Mode note:** review mode and the HITL toggle are switched inside soffice via `AGENT_REVIEW_*` / `WEB_RESEARCH_PROMPT_*` debug ops (URP `set_config` is not seen by the live sidebar).
- **Focus:** Redline hooks (`list_redlines`, `toggle_record_changes`, `insert_user_redline`, `undo`), adjacent agent edits, overlapping user edits, close-doc while pending.
- **Mode:** Automated (`make test-mock-sidebar FILTER=R`).
- **Status:** **Landed.** 9 Landed.

| ID | Mode | Mock / Trigger | Steps / Actions | Expected Pass Behavior | Status / Notes |
|:--:|:----:|----------------|-----------------|------------------------|:--------------:|
| **R1** | CI | `adjacent agent edits` (record mode) | Two adjacent agent edits; accept the first by token | First resolves; the second stays pending and unchanged (#1666) | **Landed** |
| **R2** | CI | `insert filler` (record mode) | User redline overlapping the agent insert; accept agent change | Refused; user redline and agent change both remain | **Landed** |
| **R3** | CI | `single agent edit` | Off mode then record mode; one Undo each | Undo restores the text, no redlines left, RecordChanges unchanged | **Landed** |
| **R4** | CI | `insert filler` (delay 100ms, record mode) | Stop mid-stream | Body all-or-nothing; a completed edit is exactly one pending change, else none | **Landed** |
| **R5** | CI | `list sheets` in Calc (delay 400ms) | Close the Calc doc mid-turn | No traceback; Writer chat still works | **Landed** |
| **R6** | CI | `single agent edit` (record mode) | Undo, then accept the stale token | Accept returns False; body unchanged | **Landed** |
| **R7** | CI | `style tools` | 5x apply_style + get_tree | Heading 1 applied each round; no new thread-guard violations (counted via `_notify_thread_violation`) | **Landed** |
| **R8** | CI | `look up cats` (HITL on, mock online) | Stop then Accept on the approval | Turn settles; the research delegate runs once | **Landed** |
| **R9** | CI | `three agent edits` (3 paragraphs, record mode) | User redline in paragraph 2; resolve all | 2 resolved with a user note; the middle agent change stays pending | **Landed** |

### Packet M — Stream drain and teardown

- **Focus:** The drain stays responsive while streaming, and closing the document or quitting the office mid-stream cancels the HTTP stream.
- **Mode:** Automated (`make test-mock-sidebar FILTER=M`).
- **M8 is simulated:** really quitting soffice would end the test run, so M8 calls the real terminate listener through `SIMULATE_TERMINATION` and then closes the document, which is what quit does next.

| ID | Mode | Mock / Trigger | Steps / Actions | Expected Pass Behavior | Status / Notes |
|:--:|:----:|----------------|-----------------|------------------------|:--------------:|
| **M1** | mock-sidebar | `keep talking` | Free a PyUNO proxy on a worker thread mid-stream | Worker does not wait on the drain | **Landed** |
| **M2** | mock-sidebar | `keep talking` | Read a sidebar control over URP while streaming | Worst read < 0.5 s | **Landed** |
| **M3** | mock-sidebar | `fill the sidebar` | Time each drain slice | Longest slice < 0.15 s | **Landed** |
| **M4** | mock-sidebar | `keep talking` | Count paints while streaming | Appends only; no full repaint | **Landed** |
| **M5** | mock-sidebar | `hello` ×2 after Clear | Count rows | One You:/Assistant: pair per turn | **Landed** |
| **M6** | mock-sidebar | `keep talking` | Stop mid-stream | Idle < 5 s; no text after Stop | **Landed** |
| **M7** | mock-sidebar | `keep talking` on Calc (100 ms/chunk) | Close Calc mid-stream | Mock stream closed within 8 s; no traceback; Writer idle; `next_hello_ok()` | **Landed** |
| **M8** | mock-sidebar | Same as M7 | `SIMULATE_TERMINATION`, then close Calc | Hook returns < 5 s; stream closed within 8 s; Writer idle; `next_hello_ok()` | **Landed** (simulated quit) |


## 4. Out-of-Scope Items & Boundary Invariants

The following areas are intentionally excluded from the mock LLM sidebar test suite:
- **Visual watching:** Scroll, HTML look, resize, theme, focus steal. Use `make mock-llm` in the product.
- **Killing the shared soffice:** A real exit while streaming (M8 runs the terminate hook instead).
- **Speech Recognition Accuracy:** Testing real microphone audio quality or ASR word-error rate (covered by external benchmarks).
- **Non-Chat Sidebar Workflows:** Librarian full-corpus indexing, brainstorm mode, presentation slide deck generation.
- **Calc Formula Add-Ins:** `=PYTHON()` formula execution (tested in `tests/calc/`). E23 covers `=PROMPT()` against the mock.
- **External MCP Server Testing:** Live third-party MCP server communication (mocked in `tests/mcp_server/`).
### Packet S — STT fake recorder tests

- **Focus:** Fake recorder replacing the real recorder subprocess, STT edge cases, modes: silence, noisy, crash, missing, and late transcript handling.
- **Mode:** Automated (`make test-mock-sidebar FILTER=S`).

| ID | Mode | Mock / Trigger | Steps / Actions | Expected Pass Behavior | Status / Notes |
|:--:|:----:|----------------|-----------------|------------------------|:--------------:|
| **S1** | mock-sidebar | `silence` | press record | auto-stop, empty transcript -> no chat send | **Landed** |
| **S2** | mock-sidebar | `noisy` | press record | above threshold, auto-stops, transcript sent | **Landed** |
| **S3** | mock-sidebar | `noisy`, STT 404 | press record | STT request returns 404, no resend, clean banner | **Landed** |
| **S4** | mock-sidebar | `noisy`, Native 400 + STT 404 | press record | native audio 400 fallback -> STT 404 | **Landed** |
| **S5** | mock-sidebar | `hold` | press record, Stop mid-reply | child reaped within 1s, hands-free stopped | **Landed** |
| **S6** | mock-sidebar | `hold` | press record, Stop | child reaped within 1s | **Landed** |
| **S7** | mock-sidebar | `crash` | press record | child dies mid-capture, returns to idle | **Landed** |
| **S8** | mock-sidebar | `missing` | press record | binary not found, returns to idle with message | **Landed** |
| **S9** | mock-sidebar | `noisy`, `delay` | press record with STT delay | late transcript handled safely with hands-free | **Landed** |
| **S10** | mock-sidebar | `noisy`, `delay` | clear while STT in flight | late transcript handles safely | **Landed** |
| **S11** | mock-sidebar | `noisy`, 4 s STT hold | press Stop during `[Transcribing audio...]` | goes idle after the hold; transcript not sent to chat; `next_hello_ok()` | **Landed** |
| **R10** | mock-sidebar | `noisy`, `delay` | type + send while STT in flight | typed sent, late STT not auto sent to new turn | **Landed** |

---

## 5. Real-Mouse Random Click Fuzzer (`make sidebar-fuzz`)

Linux only (not part of `make test`, PR CI, or nightly runs). Exercises the live Writer + Calc chat sidebars side by side on a 2200×1050 virtual screen (`xvfb-run`, `dbus-run-session`, `openbox`, `xdotool`) using an isolated HOME under `build/sidebar-fuzz/home` so neither the user's mouse nor their LibreOffice profile is touched.

```bash
make sidebar-fuzz                   # 5 minutes, random seed
make sidebar-fuzz MINUTES=2 SEED=42 # 2 minutes starting at seed 42
make sidebar-fuzz REPLAY=42         # replay seed 42 ten times and report failure count
```

- **Driver:** [`tests/chatbot/test_sidebar_clicks_uno.py`](../../tests/chatbot/test_sidebar_clicks_uno.py) runs under `testing_runner --user-profile` only when explicitly named (so `make test-mock-sidebar` stays unchanged). It positions Writer and Calc side by side, calibrates the click y-offset once against the Ask box (0 on the Xvfb + openbox rig), drives `config.decide_hook` with timed piece-by-piece SSE replies (`content_pieces`, `reasoning_pieces`, `hang_after_chunks`), randomly sends 1–3 questions per window with Stop / double-Stop / Clear / `.uno:CloseDoc` (marking Calc unmodified before `.uno:CloseDoc` so no save prompt can block the session), and evaluates all six invariants via [`tests/chatbot/sidebar_click_checks.py`](../../tests/chatbot/sidebar_click_checks.py).
- **Checks unit tests:** [`tests/chatbot/test_sidebar_click_checks.py`](../../tests/chatbot/test_sidebar_click_checks.py) covers one passing record and failing records for each of the six checks without launching LibreOffice.
- **Failure artifacts:** failing, hung, or crashed sessions are saved under `build/sidebar-fuzz/` as JSON (seed, actions, problems, debug log slice, full record) alongside a PNG screenshot, and LibreOffice is restarted for the next seed.
