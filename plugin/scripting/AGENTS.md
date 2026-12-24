# Scripting / LibrePy

Root **Do not redo** still applies. This file is the local map.

## Entry points

- Public script API, sandbox, venv worker (not for user imports): this package, `venv/`, `import_policy.py`, `sandbox.py`, `sandbox_imports.py`, `venv_worker.py`, `venv_diagnostics.py`; the script engine and its policy are `plugin/contrib/compiled_python_executor/`
- LibrePy bootstrap: `plugin/main_core.py`, `plugin/librepy/`, `plugin/calc/python/addin_librepy.py`
- Bundle file list: `scripts/librepy_bundle_paths.py`

Topic docs: [docs/scripting/librepy-split.md](../../docs/scripting/librepy-split.md),
[docs/scripting/numpy-serialization.md](../../docs/scripting/numpy-serialization.md),
[docs/scripting/serialization-verification.md](../../docs/scripting/serialization-verification.md),
[docs/scripting/numpy-domains.md](../../docs/scripting/numpy-domains.md),
[docs/scripting/ms-py-compatibility.md](../../docs/scripting/ms-py-compatibility.md),
[docs/archive/scripting-domain-debt-dev-plan.md](../../docs/archive/scripting-domain-debt-dev-plan.md).

## Sharp edges

- Do **not** invent `python_config.py` or rename `writeragent.json` for LibrePy.
- Do **not** split `payload_codec.py` flatten/unpack without serialization A/B tests.
- Envelope-detector `@deal` + Hypothesis oracles on `payload_codec` (`is_split_grid`, `is_multi_data`, image / dataframe / calc_range) are **shipped**.
- Scripting domain registries (Phases 1–6) are shipped — do not add a fourth ad-hoc registry.
- `venv/calc_functions_*.py` alphabet splits are intentional; do not merge them.
- Any future Calc helper parity change requires a failing importer cell or a user report.
- Do **not** slim `trusted_action_registry.py` / `venv_diagnostics.py` for LibrePy while those modules still work.
- Worker and editor pickle reads must pass `ipc.DEFAULT_MAX_PAYLOAD_BYTES`; do not call `read_frame_payload` unbounded. Same cap on the child harness, generated RPC (`writeragent_api` / `generate_tool_proxies`), ppt-master child IPC, and the compute-service stdio loop.
- `DOMAIN_TOOLS` keys are raw specialized domains or `writer`/`calc`/`draw`/`core`; `wa.<ns>` is the tool-name domain from `API_DOMAINS`, or `writer`/`calc`/`draw` from the tool's registered app for app-level tools without an `API_DOMAINS` prefix (LLM tool names never carry `writer_`/`calc_`/`draw_`); there is no singularization map.
- Collection namespaces (`COLLECTION_NAMESPACES` in the generator) are containers. Do not add flat `list` / `get` / `delete` methods back, do not add a scoped access form, and do not key `KeyError` on tool error codes (they differ per family; the container confirms a miss with one list call).
- Flat proxy methods unwrap through `_result` (raise on `status` error; drop only an ok status). Paged `list` tools (`PAGED_START_PARAMS`) get a namespace `__iter__`. Do not add `iter_*` methods or make `list()` return an iterator.
- Venv → LO tool RPC reuses the existing `tool_call` Pickle5 frame (`host_rpc.py`); do not add a second IPC protocol. `=PY()` recalc must pass `python_tool_domain=""` so formula evaluation cannot mutate the document. An empty allowlist also refuses `get_named_python_script` / `list_named_python_scripts` (those used to run before the gate and could read every stored script). Named libraries (`wa.scripts` / `wa.doc`) fetch stored script text on that pipe only when tool RPC is not disabled; do not call `python_run_script` from a script.
- A venv `tool_call` builds `ToolContext` with the turn's `cancel` copied to `send_cancellation`. The pre-check is `is_cancelled(cancel)` in `handle_tool_call_frame`. Do not replace those with `get_current_send_cancellation()` inside `execute_tool`. Do not add stop checks inside document mutations.
- Run Python Script Stop (native dialog and Monaco) reuses the `SendCancellation` → worker kill (`CANCELLED`) path; the child has no in-process interrupt.
- Shared kernel (`scripting.python_session_mode`) is the document-keyed cache for those libraries across runs; Isolated still caches for the duration of one execute.
- Do **not** drop `plugin/calc/analyzer.py` from the LibrePy bundle.
- Jupyter import (`plugin/notebook/`, vendored `plugin/contrib/nbformat/`) ships in LibrePy; do not exclude it from the allowlist.
- Sandbox import policy uses a default-allow model with a short, explicit blocklist (`DANGEROUS_MODULES`, plus network modules and file read/write access unless enabled). `python_allow_files` call-gates open, io, pathlib, glob, and the os proxy while those modules stay off the import blocklist. Process execution modules (`subprocess`, `multiprocessing`, `pty`, and raw `os`) follow the "Allow OS access" setting (`python_allow_os`); they are blocked by default and allowed when that setting is enabled. Builtins and dynamic host escape modules stay blocked unless in `python_extra_modules`. `PUBLIC_PLUGIN_IMPORTS` lists the plugin modules scripts may import as `plugin.X` or `writeragent.X`; stdlib and third-party packages need no entry. Extras from `python_extra_modules` override everything and cover `name.*`.
- `sandbox.py` is Flatpak wrapping and interpreter resolution only. LibreHarper ships it without `plugin/contrib/compiled_python_executor`, so it must not import that package or `sandbox_imports`. The package (engine, gates, validator, `policy.py` with the blocklists and `SandboxPolicy`, `smolagents.py`) uses relative and standard-library imports only; do not add a `plugin` import to it. WriterAgent's rule (`PUBLIC_PLUGIN_IMPORTS`, `import_authorized`, `parse_extra_modules`, `install_alias_authorizer`) is `sandbox_imports.py`, which installs it in the package as the `Host` when imported, together with the module aliases, `is_disposal` and `NAME_HINTS`; any new entry to the engine must import `sandbox_imports` first. A public `Policy` with its own `ImportRule` (`Allow` / `Block` / custom) answers imports itself and does not ask the `Host`, and the package always refuses to import itself under any rule or host setting. An executor puts its own `policy` in force while it runs a script and inside `executor.time_limited`; do not set the policy from the caller. `RUNNER` (`venv/script_runner.py`) is the one `Runner` of a worker process, and each worker loop calls `RUNNER.drain()` after a request and exits when it returns true. Do not add a second copy of `DANGEROUS_MODULES` or re-export these names from `sandbox.py`.
- The active sandbox policy is held in a closure in `policy.py`, and the context variable holds only a key. Do not store the policy in a `ContextVar` or a module attribute: a script can set both.
- Do not add `io`, `logging`, `glob`, `zipfile`, `gzip`, `bz2`, `lzma`, `asyncio`, `inspect`, `sys`, `signal`, `concurrent.futures`, or `pathlib` to the blocklist.
- Prompt lists only blocked categories (host escape, networking, file read/write access) and omits internal module names (`writeragent.framework`, `payload_codec`, `writeragent_api`, `writeragent_namespace`, etc.); the pre-import list is `AUTO_IMPORTS` only (no `calc`, no `xl`).
- ``writeragent.X`` is allowed only when ``plugin.X`` is on ``PUBLIC_PLUGIN_IMPORTS``, or the alias is an explicit entry (``writeragent.vision``, ``writeragent.scripting.duckdb_sql``). Entries are exact names; do not add wildcards or a blanket ``writeragent.*``. Keep ``plugin.scripting.duckdb_sql`` off it.
- Host domain facades (`analysis.py`, `duckdb_sql.py`, `forecast.py`, `optimize.py`, `quant.py`, `symbolic.py`, `text_analytics.py`, `units.py`, `viz.py`) publish venv names only through `install_lazy_exports` in `_lazy_venv.py`. Do not import `plugin.scripting.venv.*` at module level in those files. Facades must import without `uno` (the user venv loads them as `writeragent.scripting.X`); UNO egress goes in `plugin/<app>/<domain>_egress.py` or a host-only in-function import. `calc_functions.py` is a separate full forwarder (module `__getattr__` / `__dir__` over `plugin.scripting.venv.calc_functions`) and stays that way.
- Shipped LibrePy (`make deploy-core`) defaults to `log_level` WARN; a checkout that still has `plugin/tests/` defaults to DEBUG.
- Python sidebar header/hamburger (`plugin/librepy/sidebar_menus.py`) must not import `plugin.main`, `plugin.app`, `llm_client`, embeddings, or MCP.
- Python deck is Calc + Writer (not NotebookBar-only). Writer hides `=PY()` cell chrome; do not fall back to a Calc document from a Writer frame.
- `PythonPanelElement` is `XUIElement` only. Deck close runs `PythonSidebarController.disposing` from the root window listener's `on_dispose`, not from `PythonPanelElement.disposing`. `getRealInterface` must hop to the VCL thread (`_run_on_main_thread`); URP calls it off-main.
- Editor child (`plugin/scripting/venv/editor_main.py`): assign `session.window` and bind its events before starting the stdin reader. Call `session.claim_gui_loop()` and skip `webview.start` when it returns false. The reader calls `destroy` only after that claim has entered the loop. Jedi completions run on a raw daemon thread on the API object. Do not put them on a `ThreadPoolExecutor`: `concurrent.futures` joins those workers at interpreter exit, so a hung completion keeps stdout open and the host's `is_running` stays true.
- The venv child must not import `plugin.scripting.trusted_rpc` or `plugin.scripting.venv_worker`. `extract_sheet_layout` lives in `plugin.scripting.sheet_layout` so `venv/trusted_dispatch.py` can copy `headers` / `header_row` without loading the host worker.
- Vale and LanguageTool trusted actions are `plugin/scripting/venv/vale.py` and `plugin/scripting/venv/languagetool.py`. They must not import `plugin.writer` (that package init loads UNO), `plugin.framework.config`, `plugin.framework.worker_pool`, `plugin.framework.thread_guard`, or `plugin.scripting.sandbox`. Rule-id prefixes live in `plugin/framework/grammar_rule_ids.py`. Vale inlines the no-env flatpak branch instead of importing `wrap_command_for_sandbox`.
- Langdetect RPC (`plugin/embeddings/venv/langdetect_rpc.py`) imports `plugin.framework.grammar_rule_ids` only; it must not import `plugin.writer` (package init loads UNO and `plugin.doc`).
- UI code reads `cached_webview_probe` / `monaco_editor_available` without blocking; `probe_webview_import` runs on the `webview-probe` worker.
- The sandbox audit hook (`venv/sandbox_audit.py`) decides by who asks; do not make it deny for every caller and do not gate it on a `ContextVar`.
