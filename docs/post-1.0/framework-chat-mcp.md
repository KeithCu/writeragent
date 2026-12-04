# Post-1.0: Framework, chat, and MCP

Deferred framework, keystore, redaction, chat, MCP, OCR, vision, and logging items from the Nov 24 (`1124f`) and Nov 28–30 triage rounds.

## Framework and UNO boundaries

- UNO exceptions that cross a `contextlib` generator still become `RuntimeException` (`FU-CONTENT-CONTROL-3`; fixed for `record_changes` in #4120). The remaining generator context managers outside the recorded path in `docs/framework/exception-policy.md:27` [2916, 3065, 3208]: convert lock, flag, and thread-state `@contextmanager`s that reach UNO through `queue_executor.call`, each with an interleaving review.
- Fold `strict` and `propagate_enum_errors` into one mode if more callers need it [3095].
- Hoist the remaining ~60 function-local `import uno` sites, and the `com.sun.star...` imports in `image_mark.py`, `page_png.py`, and `shapes.py`, after the stubs are in place (`FU-UNO-IMPORTS-3`).
- Replace the module-level `try: from com.sun.star… except ImportError` fallbacks with conftest stubs [3248]. One owner for the optional-`uno` import block (four copies), if a way is found that is not a re-export [3295].
- A UI-thread bind still waits out the 1.5 s failed-bind backoff even though it needs no thread hop (`FU-SCRATCH-DOCS-7`).
- An embedded OLE Writer edited in place can bind the host document under the embedded document's id, after which the host's own id can never bind (`FU-SCRATCH-DOCS-7`; read from the code).
- `open_documents` and `get_open_documents` still walk `getComponents()` themselves [2674].
- Grammar bind: post a timed-out bind instead of waiting for the next walk [2676].

## Security, keystore, and redaction

- Keystore: backend detection on the UI thread with a hung D-Bus service [2570]; a tiny read-then-`is_locked` race [2589]; a headed check with a locked keyring [2590].
- Redaction: JSON-escaped and percent-encoded spellings of a known secret [2630]; a numeric password prefix before a raw `/` [2645]; `_full_url_for_request_path` can leak part of an endpoint password that contains a slash if such a URL is accepted (`FU-SECRET-LOGS-7`); the CORS forbidden-`Host` line [2628]; whether the venv worker ever receives a key [2629].
- Deferred: whether other tools' thinking lines should also use `full_urls` mode [3123] (`visit_webpage` already does via `strip_url_credentials` and `format_tool_args_for_thinking(full_urls=True)`, which strips userinfo and masks credential query/fragment parameters while leaving opaque path segments and any known secrets in the path unmasked).

## Chat, MCP, and tool loop

- Tool loop (vendored smolagents): successful turns recorded sorted by call id [2620]; duplicate call ids collapse to one call [2621].
- Web research: read `context_length` from Ollama `/api/ps` [2598]; a `note` field so MCP clients see the small-window warning [2604]; the warning repeats per call [2603].
- Delegation wording: "Normal toolset restored." [2599]; `ppt_master_finished` takes `message` while `reply_to_user` leads with `answer` [2654].
- A rule pointer in the `tracking_manage` description, which costs tokens on every `tools/list` [3214].
- `page_get_watermark` reports `UNSUPPORTED` on read-only documents [3007].
- The browser profile lives under `~/.config/writeragent` on Windows [2918].

## Vision and OCR

- Vision: `_same_graphic` treats equal names as the same graphic [2663]; a nameless vision result still attempts the delete [2664].
- OCR settings: hide engines that cannot run on this platform [3322]; expose Docling `OcrOptions.scale` as the resolution setting [3323]; the optional S10 to S12 items [3324].
- Nemotron needs `x86_64` and stays listed on `aarch64` Linux; `OcrBackend` could gain a `machine` field [3341].
