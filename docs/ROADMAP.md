# WriterAgent Roadmap

**Last Updated**: 2026-11-24
**Status**: Active Development

Backlog of *still-open* work. Day-to-day orientation: [`AGENTS.md`](../AGENTS.md).
Entry points and topic hubs: [`repo-map.md`](repo-map.md). Product map: [`features.md`](features.md).
Deferred follow-on after 1.0: [`post-1.0/README.md`](post-1.0/README.md).
Candidates for the next big project: [`post-1.0/big-isolated-projects.md`](post-1.0/big-isolated-projects.md).
Do not duplicate those catalogs here.

## Immediate focus

- Keep shrinking boilerplate and fixing stale `docs/` paths when you touch a topic.
- Optional: section markers in megamodules (`document_helpers.py`, `apply_document_content.py`, `panel.py`, …) before any large splits.
- Close the UNO fidelity gaps below (Writer / Calc / Draw / Impress).

`TestingFactory` / `with_native_doc` / `execute_tool` are the standard test path. Do not reintroduce per-file `@setup` / `@teardown` lifecycle.

## Product gaps

Primary product focus: features the agent still cannot drive. Shipped domains (shapes, fields, indexes including bibliography via `index_create(kind="bibliography")`, track changes, mail merge, styles list/create/update/import) stay in [`features.md`](features.md) and the toolset docs — not here.

**Writer** — [`writer/specialized-toolsets.md`](writer/specialized-toolsets.md)

- Text watermarks (done via `page_get_watermark` / `page_set_watermark`; image watermarks remain out of scope)
- Sections lifecycle (create, multi-column, margins, rename, conditional visibility, password, and read-only inspection are shipped; external file links, DDE, footnote scoping, and backgrounds remain)
- Style preview (deferred 2026-11-05)
- Batch section rewriting (heading-based whole-document processing)

**Calc** — [`calc/specialized-toolsets.md`](calc/specialized-toolsets.md)

- Macros and VBA compatibility
- Scenarios
- External data — DB links and web queries (`query_folder_sql` on sibling files is shipped)
- Table slicers (LibreOffice has no slicer object; AutoFilter via `sheet_filter_*` is shipped)
- Per-cell unlock under sheet protection (`sheet_protect` is shipped; no `CellProtection` tool)

**Draw / Impress** — [`draw/impress-specialized-toolsets.md`](draw/impress-specialized-toolsets.md)

- Slide animations
- Layer management
- Slide show controls
- Audio / video insertion
- 3D shape manipulation

Sibling-folder multi-document reads are shipped. Extra directories, `@` mentions, and headless opens live in the multi-document plan below — not as a second gap list.

## Living plans

Open work already has a topic doc. Do not copy those Open lists here.

| Doc | Remaining (one line) |
|-----|----------------------|
| [chat/multi-document-dev-plan.md](chat/multi-document-dev-plan.md) | Prompt integration, hidden-open hardening, `@` mentions |
| [chat/peer-messaging.md](chat/peer-messaging.md) | A1 on master; specialized-inner experiment (document_research only); later: A2 / multiplex / waiting chrome |
| [chat/responses-api-plan.md](chat/responses-api-plan.md) | Opt-in Responses API + `previous_response_id` (unstarted) |
| [scripting/monaco-editor-dev-plan.md](scripting/monaco-editor-dev-plan.md) | Syntax squiggles, range picker, Flatpak extra windows |
<<<<<<< HEAD
| [scripting/compiled-py-engine-plan.md](scripting/compiled-py-engine-plan.md) | Compile `=PY()` scripts behind the same sandbox policy; engine selectable, off by default |
=======
| [scripting/compiled-py-engine-plan.md](scripting/compiled-py-engine-plan.md) | Compile `=PY()` scripts behind the same sandbox policy; engine written, not selectable yet |
>>>>>>> origin/master
| [eval/eval-dev-plan.md](eval/eval-dev-plan.md) | Live 17-task ranking run; multimodal eval; LO ranking still out of scope |
| [eval/benchmark-cli-dev-plan.md](eval/benchmark-cli-dev-plan.md) | Ad-hoc `--task` / `--document` examples |
| [eval/dspy-prompt-optimization-plan.md](eval/dspy-prompt-optimization-plan.md) | Run MIPROv2; apply winning instruction |
| [writer/grammar-checker-plan.md](writer/grammar-checker-plan.md) | Invalidation, logging leftovers |
| [writer/html-style-model-plan.md](writer/html-style-model-plan.md) | Post-v1: UNO paragraph-style index (drop dual XHTML+FODT export) |
| [images/diffusers-comfyui-dev-plan.md](images/diffusers-comfyui-dev-plan.md) | ComfyUI backend unstarted |
| [framework/robustness-roadmap.md](framework/robustness-roadmap.md) | Recovery/retries, user-visible resilience, adversarial verification |

## Engineering leftovers

Not blocking product work. **One item per session.** Each can change user-visible or threading behavior; a naive patch is worse than leaving it.

| Session | Notes |
|---------|--------|
| **Extra instructions in the system prompt** — [`prompts.py`](../plugin/framework/prompts.py) | Done: `_finish_chat_system_prompt` wraps text in the same fence as profile data (`fenced_data_block`). |

Shipped and removed from this table: Stop/cancel, missing-API-key 401, drain-handler `job_done`, connect vs read timeout (`LLM_CONNECT_TIMEOUT_SEC` + Settings `request_timeout` read budget), empty tool `properties` unknown-key check, `TerminationVetoException` re-raise from `_catch_and_log`.

## Out of scope / not now

Visible so they are not re-invented as high-priority programs:

- Hang diagnostics: a watchdog that dumps every thread stack to `writeragent_debug.log` when the UI thread stalls
- Surviving a hard kill: config, the history DB, `corpus_meta`, and grammar persistence stay valid after a crash (mainly atomic writes)
- Agent personality system; voice interface; real-time collaborative editing
- Usage analytics dashboard; in-app rating / feedback product
- UI theme editor; document template marketplace; offline mode
- Third-party plugin / extension API
- Tool registry versioning; config profiles (schema lives in `config_schema.py`)
- Memory search / expiration / compression (`memory_upsert` + `USER.md` injection are shipped; these extras are not)
- Performance-profiling program; Draw/Impress pytest page stubs (factory `doc_type` is enough)
- MCP specialized-tool opt-in, domain switching, and document targeting (already implemented)

## Docs policy

Goal: **great living docs**, not a dump directory and not an exploding count of one-shot checklists.

- **Stay visible:** do **not** mass-move feature plans into `archive/` just to shrink `ls docs/`.
- Fold only when two files are the **same topic** and the content already lives in a hub; then delete the leftover so links do not 404.
- Keep **large feature hubs** large when the code is large (NumPy: `enabling_numpy_in_libreoffice.md`, `scripting/numpy-serialization.md`, `scripting/numpy-domains.md`).
- **Archive only** files that are truly dead (“we looked at X and said no”) with no remaining pointer value. Do not archive a doc that still has an Open/next list.
- [`repo-map.md`](repo-map.md) Deep dives is the catalog of **hubs**, not every markdown file. Root [`AGENTS.md`](../AGENTS.md) keeps invariants only (Hermes 20k cap).
