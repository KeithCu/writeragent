# Repo map — entry points and topic hubs

**Assume the reader knows nothing about this project.** Invariants and
easy mistakes live in the repo-root [`AGENTS.md`](../AGENTS.md). This
page is the **catalog**: where to start by task, and which topic doc
to open. Area gotchas that are not global live next to the code in
`plugin/<area>/AGENTS.md`.

Living feature plans can sit beside these hubs without being listed
here (see [`ROADMAP.md`](ROADMAP.md)).

## Key files (entry points)

Start here by task.

**Layout:** `plugin/` (framework, chatbot, writer, calc, draw, scripting, librepy, …), `extension/` (WriterAgent OXT), `extension-core/` (LibrePy OXT), `scripts/`, `Makefile`, `pyproject.toml`.

| Area | Role | Paths |
|------|------|-------|
| Bootstrap / MCP | WriterAgent bootstrap, settings apply, MCP startup | [`plugin/main.py`](../plugin/main.py) (UNO entry), [`plugin/app.py`](../plugin/app.py) (shared state), [`plugin/bootstrap.py`](../plugin/bootstrap.py) (shared sequence) |
| MCP mutation gate | Per-document lock for mutating MCP `tools/call`; timeout raises `BusyError` (`SERVER_BUSY`); WriterAgent-only | [`plugin/mcp_server/document_mutation_gate.py`](../plugin/mcp_server/document_mutation_gate.py) — [framework/threading.md](framework/threading.md) |
| MCP session | Process-wide `Mcp-Session-Id`, minted on first successful `initialize`, stale id is HTTP 404; `DELETE /mcp` stays on `MCPProtocolHandler`; WriterAgent-only | [`plugin/mcp_server/mcp_session.py`](../plugin/mcp_server/mcp_session.py) — [mcp-protocol.md](mcp-protocol.md) |
| LibrePy bootstrap | Core OXT: `=PY()`, Python menus, Settings → Python; no chat/MCP | [`plugin/main_core.py`](../plugin/main_core.py), [`plugin/bootstrap.py`](../plugin/bootstrap.py) (shared sequence), [`plugin/librepy/`](../plugin/librepy/), [`plugin/calc/python/addin_librepy.py`](../plugin/calc/python/addin_librepy.py) |
| Sidebar / send | Sidebar factory, panel, document resolution, specialized send handlers (`SendButtonListener` composes `SendHandlersMixin`) | [`plugin/chatbot/panel_factory.py`](../plugin/chatbot/panel_factory.py), [`plugin/chatbot/panel.py`](../plugin/chatbot/panel.py), [`plugin/chatbot/send_handlers.py`](../plugin/chatbot/send_handlers.py), [`plugin/chatbot/chat_session.py`](../plugin/chatbot/chat_session.py), [`plugin/chatbot/chat_sidebar_mode.py`](../plugin/chatbot/chat_sidebar_mode.py) |
| Tool loop / chat FSM | Main chat tool loop and state machine (`SendButtonListener` composes `ToolCallingMixin`) | [`plugin/chatbot/tool_loop.py`](../plugin/chatbot/tool_loop.py), [`plugin/chatbot/tool_loop_state.py`](../plugin/chatbot/tool_loop_state.py) |
| Compaction | Sidebar auto-compact at the tiered threshold + overflow retry. Chat / Web / Librarian share `spawn_llm_worker`. Smol ReAct is not wired. | [`plugin/chatbot/compaction.py`](../plugin/chatbot/compaction.py), [`plugin/chatbot/tool_loop.py`](../plugin/chatbot/tool_loop.py) — [chat/compaction-dev-plan.md](chat/compaction-dev-plan.md), context denominator research [chat/context-window-fidelity-brief.md](chat/context-window-fidelity-brief.md) |
| Smol / librarian ReAct | Separate ReAct runtime (shares `LlmClient`); do **not** merge with the main chat FSM | [`plugin/chatbot/smol_agent.py`](../plugin/chatbot/smol_agent.py) — [chat/smol-tool-architecture.md](chat/smol-tool-architecture.md) |
| Agent backends | Optional external backends (`agent_backend.backend_id` when not `builtin`). ACP CLIs share [`acp_backend.py`](../plugin/acp/acp_backend.py); set immutable `default_extra_args` when the official CLI needs a subcommand and settings args are empty. The basename match accepts a Windows `.exe` / `.cmd` / `.bat` stem (`hermes.exe` is `hermes`). Grok sets `binary_prefixes` to `("grok",)`. Antigravity uses id `antigravity`, binary `agy`, default args `acp`; sign in once with `agy` or `agy acp --login`. `agent_backend.model` (Settings: Model, greyed out for Built-in) is matched against what `session/new` advertises: a `models.availableModels` id or name goes through `session/set_model`, else an option of the `configOptions` entry of category `model` goes through `session/set_config_option`. Each value is tried once per session; a value the agent does not offer is logged and ignored. Vibe saves the pick in its own config. Antigravity is spawned with `--log-file` under the user config dir; the terminated banner becomes that log line. `session/new` uses the saved document's directory, or the home directory. A `file://` host other than empty or `localhost` is that UNC directory on Windows and is not a local path elsewhere. A `refusal` stop is an error. Base `send()` drains prompt-result `contentBlocks` and spec `session/update` (`sessionUpdate`). The sidebar keeps that CLI up; a new document URL or a different effective MCP URL starts a new session on the same process (the agent loses that session's in-memory conversation). Stop is `session/cancel` plus a `cancelled` permission result, and the process is killed only if the prompt has not returned within 3s. An id-bearing session/update, notifications/session, agent/update, or notifications/agent during Stop is an empty ack and is not queued. stop() sends session/cancel for the session id copied with the in-flight connection under _state_lock. The English UI label is the backend class `display_name`. An unknown `agent_backend.backend_id` still resolves to `builtin` and logs a warning. An unbalanced quote in `agent_backend.args` raises `ValueError`, which the sidebar shows as the agent-backend error, and does not replace a configured path with a PATH search. | [`plugin/acp/`](../plugin/acp/) |
| HTTP / LLM | Chat requests, tools, token stripping, pacing, redaction, URL, and redirect policy | [`plugin/framework/client/llm_client.py`](../plugin/framework/client/llm_client.py) (`make_chat_request`, `request_with_tools`, …), [`plugin/framework/client/http_transport.py`](../plugin/framework/client/http_transport.py), [`plugin/framework/client/http_security.py`](../plugin/framework/client/http_security.py), [`plugin/framework/client/auth.py`](../plugin/framework/client/auth.py), request lane/gate [`plugin/framework/llm_lanes.py`](../plugin/framework/llm_lanes.py). Ollama llama-server overflow 500s: plain sidebar sentence in [`errors.py`](../plugin/framework/client/errors.py); live `num_ctx` from [`model_fetcher.py`](../plugin/framework/client/model_fetcher.py) `/api/show` — [chat/llm-hacks.md](chat/llm-hacks.md) §11 |
| Tools registry | Tool registration, schemas, and `<domain>_<verb>[_<object>]` naming (`API_DOMAINS` in `scripts/generate_tool_proxies.py`) | [`plugin/framework/tool.py`](../plugin/framework/tool.py) |
| UNO document helpers | Writer chat-context assembler and `DocumentService` (WriterAgent). Thin dispatcher: Writer via `text_helpers`, Calc via lazy `plugin.calc.analyzer`, Draw/Impress via `plugin.draw.bridge.get_draw_context_for_chat`. | [`plugin/doc/document_helpers.py`](../plugin/doc/document_helpers.py) |
| Light document helpers | Linebreaks, tracked-deletion reads, heading tree, path, selection text, Writer text slices, view-selection restore (`KeepViewSelection`); type guards; UD props; compound undo (LibrePy-safe) | [`plugin/doc/text_helpers.py`](../plugin/doc/text_helpers.py), [`plugin/framework/doc_type.py`](../plugin/framework/doc_type.py), [`plugin/doc/udprops.py`](../plugin/doc/udprops.py), [`plugin/doc/compound_undo.py`](../plugin/doc/compound_undo.py) |
| Config / keys / LRU | `writeragent.json`, keys, LRU | [`plugin/framework/config.py`](../plugin/framework/config.py) (I/O, cache, getters); [`plugin/framework/config_schema.py`](../plugin/framework/config_schema.py) (pure schema/coercion — import from here, not `config`); [`plugin/framework/keystore.py`](../plugin/framework/keystore.py) — [framework/secret-storage.md](framework/secret-storage.md) |
| Dialogs / XDL | Dialog load helpers and settings UI | [`plugin/chatbot/dialogs.py`](../plugin/chatbot/dialogs.py), [`plugin/chatbot/dialog_views.py`](../plugin/chatbot/dialog_views.py), [`plugin/chatbot/settings_dialog.py`](../plugin/chatbot/settings_dialog.py), [`plugin/chatbot/eval_dashboard_ui.py`](../plugin/chatbot/eval_dashboard_ui.py), [`plugin/chatbot/bug_report.py`](../plugin/chatbot/bug_report.py) |
| Agent manual | On-demand `manual_read` topics + agent-backend full manual | [`plugin/chatbot/agent_manual.py`](../plugin/chatbot/agent_manual.py) |
| Async UI drain | Stream queue drain on the UI thread (`get_toolkit`, `get_ctx`). SSE merge is `stream_delta`, producer batcher / `StreamQueueKind` is `stream_batch`, blocking wait is `blocking_wait`, VCL pump / idle wait is `vcl_pumping`, drain loop is `async_stream`. They are not re-exported. | [`plugin/framework/async_stream.py`](../plugin/framework/async_stream.py), [`plugin/framework/stream_delta.py`](../plugin/framework/stream_delta.py), [`plugin/framework/stream_batch.py`](../plugin/framework/stream_batch.py), [`plugin/framework/blocking_wait.py`](../plugin/framework/blocking_wait.py), [`plugin/framework/vcl_pumping.py`](../plugin/framework/vcl_pumping.py), [`plugin/framework/uno_context.py`](../plugin/framework/uno_context.py) |
| Writer HTML / apply / content | HTML import, get-content, and apply-content paths, XHTML/FODT export, and range copy (`html_export`, `page`, and `tables` import `range_copy`). Insert at the document beginning, end, caret or selection is `html_insert`. The `full_document` and range replace entry points are `html_replace`. Block `data-lo-style` extract and apply is `html_import_styles`; the write report and formatting-outcome warnings are `write_report`; pre-write edit locks and range inventory are `edit_locks`; bookmark save and restore around imports and recorded replaces are `bookmark_restore`; U+00A0 space-artifact normalization is `nbsp_normalize`; pre-import XHTML-export anchor and list-label strip and placeholder tokens are `html_import_prep`; image placeholder restore is `image_placeholders`; XHTML field restore is `field_restore`. Plain-text replace that keeps run formatting is `format_preserving_replace`. An empty search replacement that removes a table's last text deletes the table (`emptied_tables`). The paragraph-boundary insert cursor and block-write growth over edge line breaks are `paragraph_edges`. | [`plugin/writer/html_export.py`](../plugin/writer/html_export.py) (XHTML/FODT, `document_to_content`, `xtext_to_content`), [`plugin/writer/html_import.py`](../plugin/writer/html_import.py), [`plugin/writer/html_insert.py`](../plugin/writer/html_insert.py), [`plugin/writer/html_replace.py`](../plugin/writer/html_replace.py), [`plugin/writer/format_preserving_replace.py`](../plugin/writer/format_preserving_replace.py), [`plugin/writer/html_import_styles.py`](../plugin/writer/html_import_styles.py), [`plugin/writer/write_report.py`](../plugin/writer/write_report.py), [`plugin/writer/html_import_prep.py`](../plugin/writer/html_import_prep.py), [`plugin/writer/edit_locks.py`](../plugin/writer/edit_locks.py), [`plugin/writer/bookmark_restore.py`](../plugin/writer/bookmark_restore.py), [`plugin/writer/nbsp_normalize.py`](../plugin/writer/nbsp_normalize.py), [`plugin/writer/image_placeholders.py`](../plugin/writer/image_placeholders.py), [`plugin/writer/field_restore.py`](../plugin/writer/field_restore.py), [`plugin/writer/range_copy.py`](../plugin/writer/range_copy.py) (portion, table, field, and anchored-graphic copy), [`plugin/writer/apply_document_content.py`](../plugin/writer/apply_document_content.py), [`plugin/writer/emptied_tables.py`](../plugin/writer/emptied_tables.py), [`plugin/writer/paragraph_edges.py`](../plugin/writer/paragraph_edges.py), [`plugin/writer/heading_links.py`](../plugin/writer/heading_links.py), [`plugin/writer/get_document_content.py`](../plugin/writer/get_document_content.py) |
| Shared charts / shapes | One class per name across Writer, Calc, Draw, Impress; declare union of `uno_services` and reader tools | [`plugin/calc/charts.py`](../plugin/calc/charts.py), [`plugin/draw/shapes.py`](../plugin/draw/shapes.py) |
| Errors | `WriterAgentException`, tool errors | [`plugin/framework/errors.py`](../plugin/framework/errors.py) |
| Threading / subprocess / UNO guard | `run_in_background`, `AsyncProcess`, `ManagedSubprocess`, `Supervisor` / `WarmChild`, Layer A `guard_uno`; per-send Stop lives in `send_cancellation.py` (`SendCancellation`, `agent_session`, `get_current_send_cancellation`) and is not re-exported from `queue_executor.py` | [`plugin/framework/worker_pool.py`](../plugin/framework/worker_pool.py), [`plugin/framework/send_cancellation.py`](../plugin/framework/send_cancellation.py), [`plugin/framework/managed_subprocess.py`](../plugin/framework/managed_subprocess.py), [`plugin/framework/warm_child.py`](../plugin/framework/warm_child.py), [`plugin/framework/child_runtime.py`](../plugin/framework/child_runtime.py) — [framework/threading.md](framework/threading.md) |

**Subprocess lifecycle (summary):**

| Kind | Examples | Quit / `shutdown_all` |
|------|----------|------------------------|
| Warm (`WarmChild`, registered) | venv worker, Kokoro, compute (migrating) | `supervisor.shutdown_all()` |
| Registered peers | ACP, MCP tunnel, local research browser, STT while transcribing | `managed_subprocess.shutdown_all()` once via the supervisor quit hook (not a separate listener call) |
| EOF / host stop, not registered | Python editor child, mic recorder, harper-ls, TTS clip | stdin EOF or local stop path |
| One-shot | soffice convert, probes, `ManagedSubprocess.run` | tree kill on timeout only; not in registry |
| UNO listeners / i18n | UNO listeners; gettext `_` for UI | [`plugin/framework/uno_listeners.py`](../plugin/framework/uno_listeners.py), [`plugin/framework/i18n.py`](../plugin/framework/i18n.py) |
| Memory / prompts | Shipped `memory_upsert` + `MEMORY_GUIDANCE` (`USER.md` injected each turn); mode prompts live next to their modules (index in `prompts.py`) | [`plugin/chatbot/memory.py`](../plugin/chatbot/memory.py), [`plugin/framework/prompts.py`](../plugin/framework/prompts.py) |
| Extension update check | Weekly WriterAgent / LibrePy / LibreHarper update check | [`plugin/chatbot/extension_update_check.py`](../plugin/chatbot/extension_update_check.py) |
| Calc `=PROMPT()` / `=PYTHON()` | Calc spreadsheet function add-ins (LibrePy uses `addin_librepy.py` instead of `addin.py`) | [`plugin/calc/prompt_addin.py`](../plugin/calc/prompt_addin.py), [`plugin/calc/prompt_function.py`](../plugin/calc/prompt_function.py), [`plugin/calc/python/addin.py`](../plugin/calc/python/addin.py), [`plugin/calc/python/addin_librepy.py`](../plugin/calc/python/addin_librepy.py), [`plugin/calc/python/function.py`](../plugin/calc/python/function.py), [`plugin/calc/python/spill.py`](../plugin/calc/python/spill.py) |
| Scripting / venv | Public script API, sandbox policy, venv worker (not for user imports) | [`plugin/scripting/`](../plugin/scripting/), [`plugin/scripting/venv/`](../plugin/scripting/venv/), [`plugin/scripting/import_policy.py`](../plugin/scripting/import_policy.py), [`plugin/scripting/sandbox.py`](../plugin/scripting/sandbox.py), [`plugin/scripting/venv_worker.py`](../plugin/scripting/venv_worker.py), [`plugin/scripting/venv_diagnostics.py`](../plugin/scripting/venv_diagnostics.py) |
| Embeddings / folder FTS | Host indexers + venv worker + RPC | [`plugin/embeddings/`](../plugin/embeddings/), [`plugin/embeddings/venv/`](../plugin/embeddings/venv/), [`plugin/embeddings/embeddings_service.py`](../plugin/embeddings/embeddings_service.py), [`plugin/embeddings/embedding_client.py`](../plugin/embeddings/embedding_client.py) — [embeddings.md](embeddings.md) |
| Vision / OCR | Host runner + venv worker + `run_vision` | [`plugin/vision/`](../plugin/vision/), [`plugin/vision/venv/`](../plugin/vision/venv/), [`plugin/scripting/client.py`](../plugin/scripting/client.py), [`plugin/vision/vision_availability.py`](../plugin/vision/vision_availability.py) — [images/recognition.md](images/recognition.md) |
| PPT-Master | Impress/Draw adapters and session | [`plugin/contrib/ppt_master/`](../plugin/contrib/ppt_master/) ([README](../plugin/contrib/ppt_master/README.md)), [`plugin/ppt_master/`](../plugin/ppt_master/), [`plugin/chatbot/ppt_master.py`](../plugin/chatbot/ppt_master.py) — [integration plan](archive/ppt-master-integration-plan.md#roadmap) |
| Tests (unit pytest) | Headless pytest; no live soffice | `make pytest` — `-m "not slow and not integration" --ignore-glob='*_uno.py'` |
| Tests (UNO runner) | Native UNO tests (`@native_test`, `ctx`) | [`plugin/testing_runner.py`](../plugin/testing_runner.py) (`make test-uno` incremental, `make test-uno-full` full suite, `FILTER="--shard N"` for one of the three CI shards; Draw lifecycle soak: `make test-uno-soak`; mock-LLM sidebar: `make test-mock-sidebar`; `make test-run` includes pytest) — [framework/uno-test-lifecycle.md](framework/uno-test-lifecycle.md) |
| Eval / benchmarks | CLI eval harness and prompt optimization | [`scripts/benchmark.py`](../scripts/benchmark.py), [`scripts/prompt_optimization/`](../scripts/prompt_optimization/) |
| Mock LLM (dev) | Fake OpenAI `/v1/chat/completions` for sidebar soak: HTML/scroll, research, Stop, empty replies, reasoning, delegate, parallel tools, HTTP fail/hang (`make mock-llm`, port 18766) | [`scripts/mock_llm_server.py`](../scripts/mock_llm_server.py) — [chat/rich-text-control-sidebar.md](chat/rich-text-control-sidebar.md#mock-llm-for-sidebar-soak) |
| Extension packaging | OXT resources; register new components in manifest | [`extension/`](../extension/) (`Dialogs/`, `idl/`, `metadata/`), [`extension/META-INF/manifest.xml`](../extension/META-INF/manifest.xml) |
| Build / tooling | Make targets, package metadata, Python pin, LibrePy file list, compute bundle | [`Makefile`](../Makefile), [`pyproject.toml`](../pyproject.toml), [`.python-version`](../.python-version), [`scripts/librepy_bundle_paths.py`](../scripts/librepy_bundle_paths.py), [`scripts/build_compute_bundle.py`](../scripts/build_compute_bundle.py) (`make build-compute`) |
| CI status (Pages) | Actions API → `index.html` + `status.svg` + `status.json` for README / Pages (60-day test retention & cached hints; `github_get` retries 429/502/503/504) | [`scripts/generate_ci_status.py`](../scripts/generate_ci_status.py), [`.github/workflows/ci-status-pages.yml`](../.github/workflows/ci-status-pages.yml) |

## Deep dives (link index)

| Topic | Doc |
|-------|-----|
| Chat sidebar implementation | [chat/sidebar-implementation.md](chat/sidebar-implementation.md) |
| Rich text control sidebar | [chat/rich-text-control-sidebar.md](chat/rich-text-control-sidebar.md) |
| Streaming / threading | [framework/streaming-and-threading.md](framework/streaming-and-threading.md) |
| Threading architecture (pool, marshal, MCP) | [framework/threading.md](framework/threading.md) |
| UNO thread-safety enforcement | [framework/uno-thread-safety.md](framework/uno-thread-safety.md) |
| Smol vs main chat HTTP | [chat/smol-tool-architecture.md](chat/smol-tool-architecture.md) |
| Writer ↔ Calc ↔ Draw ↔ Impress `peer_send_work / peer_send_result` | [chat/peer-messaging.md](chat/peer-messaging.md) |
| Writer specialized tool tiers | [writer/specialized-toolsets.md](writer/specialized-toolsets.md) |
| Styles / LLM styling | [writer/llm-styles.md](writer/llm-styles.md) |
| Writer list numbering (list-only) | [writer/list-numbering.md](writer/list-numbering.md) |
| Writer chapter numbering (`chapter_number` on `writer_tree`) | [writer/chapter-numbering.md](writer/chapter-numbering.md) |
| Writer API references | [writer/bookmarks-api-reference.md](writer/bookmarks-api-reference.md), [writer/footnotes-api-reference.md](writer/footnotes-api-reference.md), [writer/page-api-reference.md](writer/page-api-reference.md), [writer/tracking-api-reference.md](writer/tracking-api-reference.md), [writer/redline-timings.md](writer/redline-timings.md), [writer/real-document-corpus.md](writer/real-document-corpus.md) |
| Writer CJK ruby (read/write) | [writer/ruby.md](writer/ruby.md) — [`plugin/writer/html_ruby.py`](../plugin/writer/html_ruby.py) |
| Reviewable agent edits (surgical redlines, toolbar) | [writer/reviewable-agent-edits.md](writer/reviewable-agent-edits.md) |
| LO-DOM & Semantic Tree | [writer/lo-dom-semantic-tree.md](writer/lo-dom-semantic-tree.md) |
| Draw/Impress specialized | [draw/impress-specialized-toolsets.md](draw/impress-specialized-toolsets.md), [draw/shape-support.md](draw/shape-support.md) |
| Calc `=PROMPT()` | [calc/prompt-function.md](calc/prompt-function.md) |
| Calc specialized | [calc/specialized-toolsets.md](calc/specialized-toolsets.md) |
| Calc filters / formatting | [calc/conditional-formatting.md](calc/conditional-formatting.md), [calc/sheet-filter.md](calc/sheet-filter.md) |
| Calc date / time lifecycle | [calc/date-time-handling.md](calc/date-time-handling.md) |
| Embeddings / folder FTS | [embeddings.md](embeddings.md) |
| LibrePy / WriterAgent packaging split | [scripting/librepy-split.md](scripting/librepy-split.md) |
| NumPy / Python venv bridge | [enabling_numpy_in_libreoffice.md](enabling_numpy_in_libreoffice.md), [calc/py-data-shapes.md](calc/py-data-shapes.md), [scripting/numpy-serialization.md](scripting/numpy-serialization.md) |
| Scripting domain registries (shipped) | [archive/scripting-domain-debt-dev-plan.md](archive/scripting-domain-debt-dev-plan.md) |
| NumPy domain helpers (Viz, Symbolic, Units, Text, …) | [scripting/numpy-domains.md](scripting/numpy-domains.md) |
| Excel / Calc `=PY` design stance | [scripting/ms-py-compatibility.md](scripting/ms-py-compatibility.md) |
| Jupyter notebook import & execution | [writer/jupyter-notebook-import.md](writer/jupyter-notebook-import.md) |
| Writer Python sidebar (Run Python Script ideas) | [writer/python-sidebar-ideas.md](writer/python-sidebar-ideas.md) |
| Agent Search / Web | [chat/search.md](chat/search.md) |
| MCP protocol | [mcp-protocol.md](mcp-protocol.md) |
| Localization / translations | [framework/localization.md](framework/localization.md), [locales/README.md](../locales/README.md) |
| Audio Architecture | [chat/audio-architecture.md](chat/audio-architecture.md) |
| Image generation | [images/generation.md](images/generation.md) |
| Image recognition (local OCR / detection) | [images/recognition.md](images/recognition.md) |
| PPT-Master (Impress/Draw) | [archive/ppt-master-integration-plan.md](archive/ppt-master-integration-plan.md) (architecture + [roadmap](archive/ppt-master-integration-plan.md#roadmap)) |
| Math / HTML import design | [writer/math-tex.md](writer/math-tex.md) |
| Grammar pipeline (cache, queue) | [writer/grammar-checker-plan.md](writer/grammar-checker-plan.md) |
| Test Architecture | [archive/test_architecture_analysis.md](archive/test_architecture_analysis.md) |
| Native UNO lifecycle / URP dispose breadcrumbs | [framework/uno-test-lifecycle.md](framework/uno-test-lifecycle.md) |
| Type checking | [framework/type-checking.md](framework/type-checking.md) |
| UNO Dialogs & Wizards | [framework/uno-dialogs.md](framework/uno-dialogs.md) |
| UNO exception policy (disposed vs leaf catches) | [framework/exception-policy.md](framework/exception-policy.md) |
| LLM Hacks & Workarounds | [chat/llm-hacks.md](chat/llm-hacks.md) |
| Memory / roadmap | [archive/hermes-agent-patterns.md](archive/hermes-agent-patterns.md), [ROADMAP.md](ROADMAP.md), [framework/robustness-roadmap.md](framework/robustness-roadmap.md), [post-1.0/README.md](post-1.0/README.md) |
| LLM evals / benchmarks | [eval/benchmarks.md](eval/benchmarks.md), [eval/string-harness-upgrade.md](eval/string-harness-upgrade.md), [scripts/prompt_optimization/README.md](../scripts/prompt_optimization/README.md) |
| Eval-2 headed benchmarks (sibling of string-pack hard/partial/cost; separate JSON/charts) | [eval/eval-2/benchmarks.md](eval/eval-2/benchmarks.md), [eval/eval-2/README.md](eval/eval-2/README.md) |
| Manifest generation | [framework/manifest-generation.md](framework/manifest-generation.md) |
| OXT packaging & assembly | [framework/oxt-packaging.md](framework/oxt-packaging.md) |

## References

- Dialog DTD (LibreOffice tree): `xmlscript/dtd/dialog.dtd`
- GUI DevGuide: https://wiki.documentfoundation.org/Documentation/DevGuide/Graphical_User_Interfaces
