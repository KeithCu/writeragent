# Real-time / AI grammar checking — plan and status

**Status**: Shipped — UNO proofreader + engine + Linguistic `GrammarCheckers` XCU are bundled; batching (paragraph-at-a-time) is enabled and configurable.  
**Authors**: WriterAgent Team  
**Audience**: Developers and PMs aligning on **native Writer linguistic grammar** vs optional **sidebar chat** (different surfaces, different jobs).

### How to use this document

| Section | Use it when you need… |
|--------|------------------------|
| **Concepts and behavior** | UNO proofreader API basics, product boundaries, sentence vs paragraph scheduling |
| **Shipped implementation reference** | Module map, settings keys, runtime/cache/queue behavior, tests |
| **Open backlog** | Remaining work items |
| **Appendices** | [Dialogue / BreakIterator split limitation](#appendix-e-dialogue-splits) |

### At a glance

- **Native grammar** is implemented as an `XProofreader` service with Lightproof-style registry (`LinguisticWriterAgentGrammar.xcu`); users enable LLM work on the **Doc** tab and pick the proofreader under Writing aids.
- **Batching** groups sentences from the same paragraph into chunked LLM requests; batch size is capped (`doc.grammar_proofreader_batch_sentences`, max 8).
- **Concurrent requests** (`doc.grammar_proofreader_max_in_flight`, 1–8, default **1**, **LLM provider only**): up to N background drain workers and matching grammar HTTP slots; **1** keeps prior global `llm_request_lane` behavior with chat; **>1** allows parallel grammar API calls (e.g. OpenRouter). Harper, LanguageTool, and Vale always use one worker regardless of this setting.
- **Language Detection** (`doc.grammar_proofreader_detect_language`: **Off** / **AI (LLM)** / **Local (langdetect)**) compares sentence language to document `CharLocale`. LLM mode uses a lightweight API call; Local mode uses PyPI `langdetect` in the **embeddings venv worker** ([`langdetect_service.py`](../../plugin/writer/locale/langdetect_service.py) → [`langdetect_rpc.py`](../../plugin/embeddings/venv/langdetect_rpc.py); requires Settings → Python venv). Mismatches trigger locale update and re-check.
- **Cache** is **document-embedded** (`.odt` user property `WriterAgentGrammarCache`, v4 `model` identity plus per-locale sentence rows; Harper saves only ignored rules) plus a **global in-memory LRU** (2048 entries) shared across open documents for copy-paste hits when the checker identity matches. The old profile SQLite cache was removed.
- **Sidebar chat** is separate: use it for explanations, rewrites, and editorial comment tools—not as a second linguistic pipeline.

---

## Concepts and behavior

### Tutorial: LibreOffice grammar proofreader API

This section explains the LibreOffice Linguistic2 proofreader API as WriterAgent uses it. The key idea is that Writer does **not** ask a proofreader to scan the whole document. Writer calls a registered `XProofreader` with a text buffer and offset hints, then expects a `ProofreadingResult` containing errors whose positions are relative to that buffer.

#### The moving parts

- **Registration**: WriterAgent registers `WriterAgentAiGrammarProofreader` as a `com.sun.star.linguistic2.Proofreader` service in the extension registry. LibreOffice discovers it through `GrammarCheckers` XCU configuration and the component implementation name.
- **Locale support**: LibreOffice asks `hasLocale()` and `getLocales()` to decide whether this checker applies to the current document language. WriterAgent normalizes UNO locales like `en_US` into BCP-47 tags like `en-US` for cache keys and LLM prompts.
- **Proofreading entry point**: LibreOffice calls `doProofreading(...)`. This is the main hot path. It may be called frequently while typing, while opening a document, when visible text changes, or when the grammar dialog asks for results.
- **Result object**: The proofreader returns a `com.sun.star.linguistic2.ProofreadingResult`. It contains the checked text, sentence boundary fields, and a tuple of `SingleProofreadingError` objects. Writer uses those error spans to draw proofreading underlines.

#### `doProofreading` parameters

The method signature in WriterAgent is:

```python
def doProofreading(
    self,
    aDocumentIdentifier: str,
    aText: str,
    aLocale: Any,
    nStartOfSentencePosition: int,
    nSuggestedBehindEndOfSentencePosition: int,
    aProperties: Any,
) -> Any:
```

- **`aDocumentIdentifier`**: LibreOffice's identifier for the document/proofreading context. WriterAgent uses it as part of `inflight_key` so queued work for the same document and locale can supersede older queued work.
- **`aText`**: The text buffer LibreOffice wants checked. Treat this as the coordinate system for offsets. It is not necessarily the whole document; in practice it is paragraph-like or sentence-like text supplied by Writer's linguistic pass. **Offset contract:** Internal offsets in the proofreader are Python code points. LibreOffice integers (`nStartOfSentencePosition`, `nSuggestedBehindEndOfSentencePosition`, `nErrorStart`, `nErrorLength`, `nStartOfNextSentencePosition`, `nBehindEndOfSentencePosition`) and `BreakIterator` positions are UTF-16 code units. Conversions between Python code points and UTF-16 code units happen strictly at the UNO and `BreakIterator` boundaries via `Utf16OffsetMap` ([`grammar_proofread_text.py`](../../plugin/writer/locale/grammar_proofread_text.py)). Cache keys and stored error dicts remain Python offsets.
- **`aLocale`**: The UNO locale for the text being checked. WriterAgent maps this to a canonical BCP-47 tag, then uses that tag for cache keys, supported-locale checks, and the LLM prompt language.
- **`nStartOfSentencePosition`**: LibreOffice's start offset for the sentence or sub-span currently being considered inside `aText`. This is an offset into `aText` in UTF-16 code units, not into the whole document.
- **`nSuggestedBehindEndOfSentencePosition`**: LibreOffice's suggested end offset for the current sentence or current probing span (in UTF-16 code units). "Behind end" means one-past-the-last character, like Python slice end indexes.
- **`aProperties`**: Optional linguistic properties from LibreOffice. WriterAgent currently does not depend on it for grammar scheduling.

The two integer parameters are hints from Writer's sentence traversal, not a complete scheduling policy by themselves. In particular, `nStartOfSentencePosition != 0` can mean either "Writer is probing an incremental sub-span while typing" or "Writer is asking about a legitimate later sentence in the same `aText` buffer." The proofreader must classify the call by the surrounding text and sentence boundaries, not by that single number alone.

#### `ProofreadingResult` fields Writer cares about

WriterAgent creates and fills a `ProofreadingResult` with these important fields:

- **`aDocumentIdentifier` / `aText` / `aLocale`**: Echo the input context so LibreOffice can associate the result with the original request.
- **`nStartOfSentencePosition`**: The start offset of the span this result describes.
- **`nStartOfNextSentencePosition`**: Where LibreOffice should continue its sentence traversal after this result.
- **`nBehindEndOfSentencePosition`**: The one-past-end offset for the text span this result covers.
- **`aErrors`**: A tuple of `SingleProofreadingError` objects. Each error uses offsets in the `aText` coordinate system.
- **`xProofreader`**: The proofreader instance returning the result.

For each `SingleProofreadingError`, WriterAgent fills:

- **`nErrorStart`**: Start offset of the marked text inside `aText`.
- **`nErrorLength`**: Length of the marked text.
- **`nErrorType`**: `TextMarkupType.PROOFREADING`, so LibreOffice draws grammar/proofreading markup.
- **`aRuleIdentifier`**: Stable enough rule id for ignore handling.
- **`aSuggestions`**: Replacement suggestions shown by Writer.
- **`aShortComment` / `aFullComment`**: Human-readable explanation shown in Writer UI.

#### How WriterAgent adapts a synchronous API to async LLM work

`doProofreading` is synchronous from LibreOffice's point of view: Writer calls it and expects a `ProofreadingResult` back now. LLM calls are too slow for that foreground path, so WriterAgent uses a cache-first strategy:

1. Normalize the locale and choose the active text span to check.
2. Split the entire paragraph into sentence candidates.
3. **LLM / queued providers:** Check and return cached sentence errors for **all** sentences in the paragraph immediately. This ensures that as soon as any background check completes and writes to the cache, its errors are returned to LibreOffice on the very next keystroke/call (even if the user has moved on to typing a subsequent sentence). Writer honors those extra `aErrors` (it does not ignore out-of-window marks). **Harper:** Cache lookup and return cover only the **active** sentence(s) this call asked about. The fast path already returned sentence 1's errors when Writer asked about sentence 1, so re-sending them on the sentence-2 call is redundant. When `nStartOfSentencePosition == 0`, the active window is the whole paragraph (load/paste).
4. For uncached sentences, only enqueue background work (or Harper-lint) for the **active** sentence currently being edited (overlapping the cursor), avoiding redundant checking of other sentences.
5. On a later LibreOffice proofreading pass, the sentence cache is warm and `doProofreading` returns real errors synchronously.

This is why the API result boundaries matter so much. They tell Writer what span was handled now, while the queue decides what LLM work will become available for a future pass.

#### Paragraph handoff vs typing churn

LibreOffice can call the same API in different situations:

- **Paragraph-scale handoff**: `aText` contains multiple stable sentence candidates, often an entire paragraph. `nStartOfSentencePosition` is usually `0` or a real sentence boundary. `nSuggestedBehindEndOfSentencePosition` may only describe LibreOffice's first sentence guess, but `aText` has more sentences after it. WriterAgent should split the handed-in span and enqueue every uncached sentence candidate so the paragraph is fully covered.
- **Incremental typing span**: `aText` may still be paragraph-like, but `nStartOfSentencePosition` and `nSuggestedBehindEndOfSentencePosition` identify the active range Writer is probing while the user edits. WriterAgent should map that active range to the containing sentence and enqueue only that sentence. Newer versions of the same sentence then replace older queued work through `inflight_key` and `enqueue_seq`.

The design target is therefore **sentence-sized work**, not "only the first sentence." A paragraph can produce multiple sentence-sized queue items; active typing should collapse to the one sentence currently changing.

---

### Native grammar vs chat (do not conflate)

| Surface | UX | Role |
|--------|-----|------|
| **Native Writer grammar (Linguistic2)** | Same as other grammar extensions: Writer's grammar pass, underlines, grammar dialog. Uses `XProofreader` + `Linguistic` / `GrammarCheckers` registry. | **Shipped / experimental** — Python `XProofreader` + Lightproof-style XCU are in the default OXT; users enable LLM work on the **Doc** tab and pick the active proofreader under Writing aids. Earlier native crashes were fixed by accepting extra UNO constructor args (`__init__(self, ctx, *args)`). |
| **Chat with Document (sidebar)** | Multi-turn chat with document context and tools — not a duplicate linguistic pipeline. | Use this when you want **explanations, rewrites, or whole-paragraph help**; it does not replace underlined in-flow proofreading. |

Do not add a separate sidebar polling / living-assistant grammar path. Native Writer grammar owns in-flow underlines, while the existing Chat with Document surface owns conversational and document-wide review.

---

### Architectural scope: sentence vs paragraph

The implementation draws heavily from `Lightproof` as a mature, robust foundation, but evolves significantly. Currently, the checker operates on a **sentence-at-a-time** basis for the native `XProofreader` surface.

**Why sentence-scoped?**

- **Cost & latency**: Sending a full paragraph every time a single character is typed is computationally expensive and introduces unnecessary latency into the foreground UI.
- **Precision**: By focusing on the sentence, the LLM can provide more accurate, localized error reports, reducing the risk of "offset hallucination" where squiggles appear in the wrong place.
- **Cacheability**: Sentence-level caching is highly effective; semantically identical sentences typed in different parts of a document re-trigger hits, whereas paragraph-level caching would be invalidated by almost any minor edit.

**Batching**: To optimize cost and latency, the worker **batches multiple sentences from a paragraph** into a single LLM request when configured.

- **Deduplication strategy (complete vs incomplete)**: To prevent different paragraphs from colliding in the queue (where multiple sentences often share a relative start offset of 0), the system uses a dual-keying strategy:
    - **Complete sentences**: Keyed by the **sentence text hash**. This ensures every sentence in every paragraph has a unique key and survives deduplication on document load/scroll. A later proofreading pass of the same text keeps that key's generation only under the same checker identity, so the queued or in-flight check is still written to the cache. A model or provider switch supersedes the older item. The duplicate item remains queued and does not call the LLM once the cache is warm.
    - **Incomplete sentences**: Keyed by a fixed **sentinel string** per document. This ensures that rapid typing drafts for the "active" sentence always supersede each other, preventing a flood of requests.
- **Hybrid approach**: We still use **sentence-level caching**. If you edit one sentence in a paragraph, the cache is hit for the other sentences, and the AI is only asked about the dirty ones.
- **Batch prompt**: The system uses `GRAMMAR_BATCH_SYSTEM_PROMPT_TEMPLATE` to ask for a JSON array of results for a numbered list of sentences.
- **Chunking**: To avoid hitting LLM output token limits (which can cause a full batch to fail), the worker splits large sentence lists into smaller chunks defined by `doc.grammar_proofreader_batch_sentences` (default **1**, max **8**).
- **Force single mode**: Setting the batch size to **1** (default) disables batching entirely, forcing every sentence into its own request using the simpler single-sentence prompt.
- **Fallback**: If the LLM returns an incorrect number of results for a batch chunk, the system gracefully falls back to individual sentence processing for **only that chunk**.
- **Safety**: `grammar_max_chars()` (8192) still applies as a ceiling for pathological run-on text. For an LLM identity, characters past the cap are not checked; the cache identity is the checked prefix; a tail-only edit does not miss that prefix and does not raise a new squiggle. Old rows stored under the full-sentence fingerprint miss once and are rewritten under the prefix. No migration.

**High-level editorial context**

While sentence-scoped checking is excellent for localized grammar, it inherently misses global context (e.g., tone consistency or paragraph-level flow). Rather than forcing the grammar checker to handle high-level context (and increasing cost/complexity), we utilize the **Chat Sidebar + `comment_add` tool**. This allows the model to analyze wide context at once and leave copyeditor-style comments. This separation of concerns — **native squiggles for local grammar, sidebar chat for high-level editorial review** — is a deliberate design choice. Future work may explore sliding-window paragraph analysis, but only if optimized to avoid the overhead of full-context re-submission on every edit.

---

### Internationalization and Locale Support

WriterAgent is designed to be a "world-class" checker, leveraging the LLM's multilingual capabilities alongside native LibreOffice linguistic tools.

#### Strategy: "Native splitting + LLM checking"

1.  **Sentence Splitting**: We use `com.sun.star.i18n.BreakIterator` for standard scripts. This is the "gold standard" for locale-aware splitting in LibreOffice.
2.  **Special Cases**: 
    - **Thai/Lao/Khmer**: Use whitespace-run splitting as a fallback since standard sentence BI is often unreliable for these scripts.
    - **Abbreviations**: Filtered CLDR SentenceBreak suppressions plus heuristics (`word_before_period_is_abbrev`) handle `Dr.`, `U.S.A.`, months, and titles; consonant-only / initials cover locales without CLDR suppressions.
3.  **Prompting**: The system prompt is in English but explicitly identifies the target language by name and BCP-47 tag. It instructs the LLM to provide the "reason" in the same language as the text.
4.  **Normalization**: Locales like `de-AT` are normalized to `de-DE` for the sentence cache. This ensures that common phrases ("Guten Tag.") share a cache entry regardless of regional settings, though it can be opted-out if regional nuances are critical.

#### Known Nuances

| Language / Script | Logic | Note |
|-------------------|-------|------|
| **Latin / Cyrillic / Greek** | BreakIterator + Heuristic | Standard punctuation-based splitting. |
| **CJK (Japanese/Chinese/Korean)** | BreakIterator | Uses ideographic full stops (`。`) and other full-width terminals. |
| **Thai / Lao / Khmer** | Whitespace-run split | No spaces between words; spaces used as sentence/phrase breaks. |
| **Arabic / Hebrew / Urdu** | BreakIterator | RTL scripts with specific terminals (`؟`, `۔`). |
| **German / French / etc.** | Abbrev Heuristic | Handles ordinals (German `1.`) as abbreviations to prevent splitting. |

---


### Design principles (Lightproof-inspired)

The native grammar checker pairs **sentence-bound work units** with **sentence-level caching** (Lightproof-inspired scheduling ideas, evolved):

1. **Sentence-sized scheduling**: `doProofreading` maps LibreOffice's call to **whole sentences** in `aText` (paragraph pass vs incremental overlap). `ProofreadingResult` traversal positions follow the **union of checked sentences** via `_apply_proofreading_end_positions` — no fixed 500-character proofread window.
2. **Sentence-level caching**: The old slice-level cache (`_proofread_cache` / `make_cache_key` / `cache_get` / `cache_put` keyed by doc + locale + fingerprint + bounds) has been **removed**. All caching now goes through the **sentence-level cache** (`cache_get_sentence` / `cache_put_sentence` in [`grammar_proofread_cache.py`](../../plugin/writer/locale/grammar_proofread_cache.py)). Normalization uses `normalize_for_sentence_cache` in [`grammar_proofread_locale.py`](../../plugin/writer/locale/grammar_proofread_locale.py) so that trailing whitespace is stripped **and** any punctuation after the *first* sentence terminator is ignored for the cache key (`"Hello."` and `"Hello..."` share a key; `"Hello?"` and `"Hello?..."` share one; but `"Hello?"` vs `"Hello."` remain distinct). Errors are clipped to the canonical length. Semantically equivalent sentence text anywhere in the document reuses the same errors regardless of document position or trailing punctuation style. See **Sentence cache** under [Runtime behavior](#runtime-behavior) for lookup/storage behavior.

---

## Shipped implementation reference

### Runtime behavior

#### Foreground path (`doProofreading`) and UI hooks

- **Harper fast path and startup warmup**: If the provider is Harper and `harper-ls` is already running in-process, `doProofreading` lints uncached **active** sentences immediately (no queue) and returns only those sentences' cached + freshly linted errors. If the binary is missing or the process is not up, it returns empty/partial errors and starts **one** background ensure (`idle → resolving → ready`, or `failed` with a retry pause of 30 s after the first failure, then 60 s, and so on up to 5 minutes). While that ensure is running, the status line is the progress text (including translated `Starting Harper…`). After a failed start, `doProofreading` does not paint `Starting Harper…` during the pause. That ensure closes and drops a cached client whose process has already exited, then constructs a new one outside the lock; it does not keep failing the same dead object after the cooldown. Ensure failure records `failed_at` even from `RESOLVING`. A binary that is still missing still lands in `failed` and honors the retry pause. In `get_harper_binary`, if the weekly GitHub release check fails (offline or unusable API response) while a local `harper-ls` binary is already installed, it records `last_failed_at` in `harper-ls.release.json` (preserving any existing `checked_at` and release fields), logs a warning, and starts the installed binary. Subsequent starts while an installed binary exists skip the network check for `_RELEASE_FAILURE_BACKOFF_SEC` (48 h) and recheck once that backoff expires (a successful check clears `last_failed_at`); if no binary is installed, it still raises and fails startup. Stdout EOF, a reader crash, a dead process, or a lint timeout raises, so `harper_try_lint` returns None (and ensures, except on empty config dir and lock timeout) and the sentence is not cached. After three failed lints of the same text in a row, `harper_try_lint` gives up. If Harper already published diagnostics on any of those failed tries and only the suggestion fetch failed, the latest published errors are kept so the underline stays, including suggestions that had already arrived (even if the final try fails before diagnostics). Both give-up results (kept errors, or empty when no try published diagnostics) are cached in memory for the session and are not saved in the document. Never `Popen` on the linguistic thread. `textDocument/publishDiagnostics` with `diagnostics: []` for this uri and version is still a clean sentence and is cached. On success, ensure-ready emits a terminal `ready` status ("Harper ready") that ends any status-bar indicator. If no walk returned `None`, it posts **one** `PROOFREAD_AGAIN` so Writer re-walks after a download-time empty pass. If a walk returned `None`, that post waits until two seconds after the last `None` and Harper is ready, then broadcasts once; a later `None` starts the wait again. Writer marks the paragraph checked when the walk that got `None` finishes (`GrammarCheckingIterator::ProcessResult` in `linguistic/source/gciterator.cxx`, `SwXFlatParagraph::setChecked` in `sw/source/core/unocore/unoflatpara.cxx`), so a broadcast during that walk is overwritten. The wait uses `DeadlineThread` and `main.post`, so the delayed broadcast runs on the main thread. A failed start still uses the retry pause and does not keep broadcasting. `broadcast_proofread_again` no-ops when no `XLinguServiceEventListener` is hooked yet (common on first session); it remembers the miss, and the first `addLinguServiceEventListener` recovers exactly one re-walk if Harper is already READY or a broadcast was pending. On startup / extension initialization (`maybe_start_harper_async`), both LibreHarper (`HarperProofreader.__init__`) and WriterAgent (`OnStartApp` / proofreader init when in Harper mode) initiate background loading/warmup of `harper-ls` asynchronously so it is ready before the user types. Further proofreading calls while `resolving` do not download again. `max_in_flight` stays LLM-only. Spawn is `ManagedSubprocess.start()` on `[binary, "--stdio"]` through `wrap_command_for_sandbox`, parent environment inherited (`env=None`), stderr `DEVNULL`, no new session, and the process is not in the managed shutdown registry. `HarperLSClient.close()` closes stdin/stdout then terminate/kill (no blocking LSP shutdown write). `shutdown_harper_runtime` is a registered quit hook (`plugin/framework/quit_hooks.py`), so WriterAgent terminates harper-ls at office quit with a 1 s timed lock acquire that aborts an in-flight lint instead of waiting; LibreHarper installs no terminate listener and still relies on stdin EOF. `grammar_queue.stop` is the second hook: drain workers retire and pending batches are dropped. The pytest teardown fixture calls the same shutdown. Unit tests that construct `HarperProofreader` must mock `maybe_start_harper_async` — `__init__` warms up when `user_config_dir` is set (the pytest config fixture supplies a real temp dir).
- **`doProofreading`** (async return path): On a **full cache miss**, WriterAgent returns with empty `aErrors` and enqueues a work item. On a **partial cache hit** (some sentences cached, some not), it **returns the cached errors immediately** (better than empty — squiggles appear for already-checked sentences) and enqueues for the remaining uncached sentences. On a **full cache hit** all errors are returned directly, no enqueue needed. For **LLM / queued** providers it **does not** wait inside `doProofreading` or pump `processEventsToIdle()` for results. That keeps **menus and chrome responsive** while grammar runs.
- **Harper READY wait + PE2I**: When `harper-ls` is already in-process, the sync fast path still waits for lint (result semantics unchanged) but the blocking LSP wait runs on a dedicated worker; the linguistic thread does **not** hold `runtime.lock` across that wait or across VCL pumping. It waits in `wait_while_pumping` (`plugin/framework/vcl_pumping.py`) until the result or the lint budget (2 s when `main.is_current()`, 15 s off-main, timeout still `None`) so **typing stays live**. Writer’s `doProofreading` runs on a linguistic worker (`Dummy-*`), **not** VCL — the ignore-map RuntimeUID read uses the same `main.run` hop as the persistence bind (`get_runtime_uid` is `@main_thread_only`). Off-main the helper only waits: the main thread runs its own event loop, and a posted `processEventsToIdle` can hang LibreOffice while another thread closes a document. On the real VCL thread it pumps `process_events_to_idle(ctx, force=False)` inline every ~75ms. Menus may stay dull while the proofread call is open (known Lightproof-era tradeoff). If cancel plus `_HARPER_CANCEL_JOIN_SEC` still leaves the lint worker running, `HarperRuntime.abort_lint()` closes `linting_client` without acquiring `runtime.lock` so a pipe blocked in `_write` does not deadlock later Harper callers. On the main thread those three helpers wait at most 50ms and, if the lint worker still holds `runtime.lock`, do not write (`is_ready` returns False). Off-main callers still wait. The worker's timed acquire is unchanged. LLM enqueue is unchanged.
- **Recheck this document** (Doc tab): dumps **all of L1** and **this document’s L2** (active window under Settings, matched by RuntimeUID), then broadcasts `PROOFREAD_AGAIN` from the live proofreader (`XLinguServiceEventBroadcaster`). LibreOffice’s event has no document id, so other open Writer docs may get another linguistic pass; they refill from **their** L2 (not a full LLM recheck). Model/engine switch stays lazy until the user hits Recheck.
- **Sidebar status**: the proofreader emits `grammar:status` for meaningful phases (`start`, `request`, `done`, `failed`, etc.). Skipped work is not reported to the status bar. Settings changes that end the status bar also emit phase `cleared`, which empties the sidebar field only when it shows a `Grammar:`/`Language:` line; a status that arrives with grammar off is not shown and clears any leftover grammar line.
- **LibreHarper status bar**: LibreHarper paints via `XStatusIndicator`, not the sidebar. Callers pass `routine=True` on steady-state per-keystroke updates (`Harper`, `Harper check`, `queued`, `N issue(s)`). A terminal `done` or `ready` phase ends an active indicator without resolving a frame, and a routine `done` is posted while an opening paint is queued (`is_active()` tracks queued opening paints), so an indicator started by "Starting Harper…" is ended by the `ready` phase or by the next routine `done`. Progress (binary download, starting harper-ls) and failures still paint. A Harper start failure shows one short line with the reason in words (for example `LibreHarper: couldn't download the grammar checker (no connection). It tries again while you write.`), on the current Desktop frame when two documents are open, then ends the indicator after about 10 seconds so the page number and word count return. The same failure is not painted again on each keystroke during the retry pause, which grows after each failed try; a later failed try may show it again. Other grammar-check failures still show `LibreHarper: Failed (…)` or `… Grammar check failed` when the result is empty, and stay until the next status. Every paint goes via `StatusBarGrammarStatus._paint` or `_paint_opening` posted as a bound method via `main.post` with `bound_scope=None` (never inline even when `on_python_main_thread()` looks true — linguistic workers can look like VCL while holding `runtime.lock`). In WriterAgent, a change of `doc.grammar_proofreader_enabled`, `doc.grammar_proofreader_model`, `endpoint` (when provider is `llm`), `api_keys_by_endpoint` (when provider is `llm`), or `text_model` (when provider is `llm` and no grammar model is set for the current endpoint) ends the bar, and a failure that arrives after grammar is off is not painted. `XStatusIndicator` calls reschedule and can re-enter `_paint`, so `_indicator` is set or cleared before each call. Frame resolve never creates `com.sun.star.frame.Desktop` (`get_active_document` / `get_desktop`): uno.bin during unopkg enable has no VCL and that create SEGVs. Detection lives in `uno_context.desktop_create_is_unsafe()` (process image / `--singleaccept`, not only `sys.argv` — pythonloader can rewrite argv). `get_desktop` fail-softs on those helpers. `HarperProofreader.__init__` also skips harper-ls warmup and the weekly update-check schedule during register/enable so those paths never look up `theDesktop` or call `msgbox`→`get_desktop`. No usable frame → skip paint. If setText, setValue, or end fails on the cached indicator, the outer handler clears it so the next progress paint creates a new one.
- **LibreHarper packaging (`make deploy-harper`)**: the slim allowlist in [`scripts/libreharper_bundle_paths.py`](../../scripts/libreharper_bundle_paths.py) must include [`module_base.py`](../../plugin/framework/module_base.py). The OXT description version comes from `plugin/version.py`; `update-libreharper.xml` is updated by hand when a release is published. `deploy-harper` leaves WriterAgent installed; `plugin.extend_path` can then run WriterAgent's `plugin/chatbot/__init__.py` (which imports `ModuleBase`) against LibreHarper's regular `plugin.framework` package. The weekly update check is scheduled from `HarperProofreader.__init__` via `plugin.chatbot.extension_update_check` and is wrapped in a warning `except`; that miss is not by itself a Writer vanish. Do not ship a stub `plugin/chatbot/__init__.py` — it would shadow WriterAgent's `ChatbotModule` in a dual install. `requests.py` loads the shared HTTP transport with `from .http_transport import ...`; [`http_transport.py`](../../plugin/framework/client/http_transport.py) must stay on that allowlist or `unopkg add` fails the same way a missing `config_schema` or `client/errors.py` does.
- **Harper lint `None`**: `harper_try_lint` never returns `None` silently. Ready-client exceptions and a READY-but-dead process log **ERROR**; empty profile dir logs **ERROR**; idle/resolving/failed walks emit DEBUG obs `harper_try_lint_none`.
- **Harper slow-result WARN**: `_lint_with_client` on `HarperRuntime` (used by `lint_now` from `harper_try_lint` only) times lint + normalize into errors. If elapsed **>500ms**, one WARN `[harper] slow result elapsed_ms=… text_len=… errors=…` so LibreHarper WARN-only logs still show slowness. Sub-500ms results are silent.
- **Result-window obs**: each `doProofreading` that builds a return emits **one** DEBUG `do_proofreading_result_window` **after** cache lookup **and** the Harper fast path (`grep '[grammar] obs do_proofreading_result_window'`). `stage='final'` so this is not a pre-path snapshot. Fields: Writer `n_start` / `n_behind` / `n_next`; `n_errors` (Python list) vs `n_aErrors` (`len(a_res.aErrors)` after UNO conversion); `source` (`cache` / `harper_fast` / `enqueue` / `no_active_spans`); paragraph vs active span counts; window classifier (`in` / `before` / `after` / `straddle`). Headed QA: `n_errors=0 source='harper_fast'` is empty in-process lint; `n_aErrors>0` with no underlines is a Linguistic paint drop. Writer still paints `aErrors` outside that window; the classifier is debug observation only. `before_window > 0` on a later-sentence call means earlier-sentence hits were included in this return (LLM/queue path). Cache-miss state before Harper is `do_proofreading_cache_partial_hit` (`cache_error_count`, not final `n_errors`).

#### Worker thread, quiet period, and batching

- **Concurrency / work queue**: When the grammar provider is **LLM**, up to **`doc.grammar_proofreader_max_in_flight`** persistent daemon drain threads (default **1**, max **8**) share one `GrammarWorkQueue` (`grammar_work_queue.py`). Local providers (Harper, LanguageTool, Vale) always use **one** drain thread. Each thread **batch-drains** pending items, deduplicates them, and **groups by (document, locale, provider, checker_identity)**. A drain thread keeps its grammar `LlmClient` until the endpoint, key, or timeout changes. Grammar HTTP uses [`grammar_llm_request_gate(max_in_flight)`](../../plugin/framework/llm_lanes.py) with the limit resolved in Writer (`grammar_max_in_flight()`): **1** → global `llm_request_lane()` (serialized with chat); **>1** → up to N concurrent grammar/lang-detect calls (chat still uses its own lane).
- **Quiet period**: The worker separates complete and partial sentences: partial sentences wait out a 1.0 s quiet period (`GRAMMAR_WORKER_PAUSE_TIMEOUT_S`) reset on each typing keystroke, while complete sentences coalesce for a fixed 50 ms window (`GRAMMAR_COMPLETE_COALESCE_S`) before batch execution.
- **Paragraph batching (chunked)**: Grouped sentences from the same paragraph/context are sent to the LLM in batches. Chunks respect **`doc.grammar_proofreader_batch_sentences`** (hard-capped by **`GRAMMAR_BATCH_MAX_SENTENCES = 8`**). `grammar_max_tokens` is the per-request output token cap and is not multiplied by batch size. This reduces latency and token overhead during full-paragraph checks or document loads when set to values greater than 1. When a multi-sentence batch returns a non-empty result list whose count does not match the chunk, `run_grammar_check` falls back inline to one single-sentence LLM call per non-superseded item rather than re-queuing onto `GrammarWorkQueue` (which would coalesce and loop on the same batch).
- **Empty LLM content (single sentence)**: Some reasoning models (e.g. Inception Mercury via OpenRouter) may return `content: null` with `finish_reason: stop` instead of `{"errors": []}`. Grammar does **not** retry those calls; a single-sentence empty body is treated as **no issues**, cached as a clean row, and logged at DEBUG only; a bare `{}` reply is treated the same way. Any other non-empty reply that is not a grammar JSON object (prose, wrong root, missing or wrongly typed `errors`/`results`) is a failure in both modes: the parser raises, the worker emits `failed`, and no cache row is written, so the next proofreading pass retries. Batch mode also treats a wholly empty response as a failure (no cache).

<a id="language-detection-shipped"></a>

#### Language detection (shipped)

Settings key **`doc.grammar_proofreader_detect_language`** (Doc tab: **Off** / **AI (LLM)** / **Local (langdetect)**). When not **Off**, the worker compares each complete sentence’s detected language to the document `CharLocale`; on mismatch it updates paragraph locale and re-checks inline in the detected language ([`detect_languages_for_chunk`](../../plugin/writer/locale/grammar_worker.py), [`grammar_work_queue.py`](../../plugin/writer/locale/grammar_work_queue.py)). A failed or unknown detection checks the sentence under `CharLocale`. Incomplete sentences skip detection and still go through grammar. A multi-sentence mismatch does not write a clean cache row for the CharLocale just rejected — that hit would skip the next proofread and the sentence would never be retagged. A single-sentence mismatch stays in flight, allocates a new `enqueue_seq` for the detected-locale key, and records it so `inflight_superseded` can drop an older generation. An answer dropped as superseded or because the active checker changed is neither cached nor retagged. `apply_language_change` treats `start_pos` 0 as the first sentence of the proofread paragraph (paragraph-relative cursor created from `view_cursor.getText()` so carets inside table cells, frames, or headers/footers work and fall through to `findAll`, then `CharLocale`). It does not search forward from the caret for that offset. It retags only the proofread paragraph matching `paragraph_text`; a miss or an ambiguous match does not search the rest of the document. The detector candidate hint is the set of `CharLocale` tags Writer has already submitted for that document.

| Mode | Implementation |
|------|----------------|
| **Off** | No detection; grammar uses document locale only. |
| **AI (LLM)** | Batch or single-sentence API call via `language_detect_llm_sync`; shares `grammar_llm_request_gate` and the same minimal reasoning effort (`_GRAMMAR_CHAT_EXTRA`) as grammar HTTP. |
| **Local (langdetect)** | PyPI `langdetect` in the embeddings venv worker (`_detect_languages_via_langdetect` → [`langdetect_service.detect_languages`](../../plugin/writer/locale/langdetect_service.py)); requires configured venv + `langdetect` in [`EMBEDDINGS_VENV_PIP_INSTALL`](../../plugin/embeddings/venv/embeddings_index.py). Missing venv/package fails the detection pass (Harper-style). |

Shared behavior for **LLM** and **langdetect** modes: in-memory language LRU (`get_cached_language` / `put_cached_language`); skip detection for incomplete sentences; optional persisted-grammar heuristic to avoid re-detecting known-good text; `normalize_detected_bcp47` maps detector output to grammar-registry tags. Regression: [`test_grammar_worker.py`](../../tests/writer/locale/test_grammar_worker.py), [`test_grammar_settings.py`](../../tests/writer/locale/test_grammar_settings.py), [`test_langdetect_rpc.py`](../../tests/embeddings/test_langdetect_rpc.py).

#### Tail enqueue, dedup keys, stale detection, diagnostics

- **Same-key newest wins + stale suppression**: Drain-time dict accumulator keeps, for each **`inflight_key`**, only the item with the highest **`enqueue_seq`** (Layer 2 drain dict + Layer 3 `_latest_seq` guards; see [`grammar_work_queue.py`](../../plugin/writer/locale/grammar_work_queue.py) module docstring).
- **`inflight_key` logic (stable key)**:
    - **Complete**: `{doc_id}|{locale}|{hash(sent_text)}`. Ensures uniqueness across paragraphs and stability if the sentence is not being edited.
    - **Incomplete**: `{doc_id}|{locale}|INCOMPLETE_WRITER_AGENT_INTERNAL_STRING`. Ensures all partial drafts for the active typing spot supersede each other, preventing typing floods.
- **Stale guard**: `GrammarWorkQueue` performs a **pre-execute stale check** against `_latest_seq` and skips any survivor older than the latest known sequence for that key. After each LLM response returns, **`cache_put_sentence` is skipped** if a newer enqueue superseded this item during the HTTP call (`inflight_superseded`). That supersede applies to incomplete drafts and to locale retargets (`note_inflight_generation`). A repeated enqueue of an unchanged complete sentence keeps the generation only under the same checker identity, so the in-flight result is cached. A model or provider switch supersedes the older item.
- **Queue diagnostics**: DEBUG `grammar_obs` events: `queue_enqueue` (`sentences_queued`), `queue_duplicate_complete`, `queue_drain_batch`, and `batch_stats` with `sentences_stale_skipped` / `survivor_count` (queue) or `sentences_llm_requested` / `llm_request_duration_ms` (worker). Out-of-order `enqueue_seq` on incomplete drafts logs at ERROR (`GrammarWorkQueue.enqueue`).

#### Sentence gating and pinned text

- **Sentence-level gating**: grammar checks run when the slice looks like a complete sentence (terminal punctuation heuristic with multilingual marks such as `. ! ? … ؟ 。 ！ ？ ।`) **or** when partial text reaches `GRAMMAR_PARTIAL_MIN_NONSPACE_CHARS` (15 non-space chars). Short incomplete fragments are skipped before cache/worker scheduling.
- **Pinned sentence text on enqueue**: Each [`GrammarWorkItem`](../../plugin/writer/locale/grammar_work_queue.py) carries **`text`** — the exact sentence segment chosen during `doProofreading`. The worker uses it for LLM + cache and **does not** call `split_into_sentences` again on the slice, avoiding BreakIterator disagreements between substring vs full-buffer splits. The queue item's `provider` is dispatch and `checker_identity` is the cache key, snapshotted at enqueue. LLM writes `llm:<model>`. The bare string `llm` remains the v2 adopt sentinel only.

#### Sentence splitting and abbreviation handling

- **Sentence splitting**: Uses LibreOffice's UNO `com.sun.star.i18n.BreakIterator` as the primary sentence boundary detector. This provides locale-aware sentence splitting for all supported scripts (Latin, Cyrillic, CJK, Arabic, etc.).
- **Abbreviation detection**: Hybrid rule-based and whitelisted approach in [`word_before_period_is_abbrev()`](../../plugin/writer/locale/grammar_proofread_text.py):
  1. **Pure numbers**: Decides numbers like `123` or `1.23` are abbreviations to avoid splitting after them.
  2. **Single-letter initials**: Single letters (e.g. `A.`, `г.`) are treated as initials.
  3. **Internal periods**: Words with internal dots (e.g. `U.S.A.`, `т.е.`, `d.h.`) are matched.
  4. **CLDR whitelist**: A single filtered list of [Unicode CLDR](https://cldr.unicode.org/) SentenceBreak suppressions from [`locale_abbrev.py`](../../plugin/writer/locale/locale_abbrev.py) (generated by [`scripts/generate_locale_abbreviations.py`](../../scripts/generate_locale_abbreviations.py) from CLDR `common/segments/*.xml`). CLDR ships suppressions only for **en/de/es/fr/it/pt/ru**; ambiguous English tokens such as `To.`/`By.` are denylisted at generation time so they do not over-merge real sentence ends. There is no second hand-maintained abbrev table.
  5. **Consonant-only check**: To support the remaining grammar locales without inventing per-locale lists, words with no vowels across Latin, Cyrillic, and Greek alphabets are classified as abbreviations (e.g., `vs`, `ltd`, `ст`).
- **Abbreviation extension logic**: When BreakIterator identifies a period as a potential sentence boundary, the code checks if the preceding word is an abbreviation. If so, it skips past the period to `i + 1`, advances past trailing closers (`GRAMMAR_TRAILING_CLOSERS`) and whitespace, and strips leading openers (`"'“‘«‹([{`) from the token (so `"Dr.` / `(Dr.` and a period followed by a closing quote are handled), then calls `BreakIterator.endOfSentence()` from that clean position to find the true sentence end. This avoids infinite loops while correctly handling cases like `Dr. Johnson asked...` as a single sentence.
- **Why not spaCy / LLM / full per-locale dumps**: spaCy vocab dumps were rejected (PII and extraneous tokens). Invented hand lists for pl/sv/uk/etc. are not used — CLDR is the only static table. CLDR does **not** cover all ~39 grammar registry tags; heuristics remain the fallback. Embeddings already use ICU `@ss=standard` (same CLDR data) separately; LO UNO BreakIterator does not apply those filters, which is why this whitelist post-check exists.

**Future work (abbreviations):** Improve incrementally when evidence appears — do not grow parallel tables “for completeness.”

1. **Refresh CLDR**: Bump `CLDR_TAG` in [`scripts/generate_locale_abbreviations.py`](../../scripts/generate_locale_abbreviations.py) and regenerate [`locale_abbrev.py`](../../plugin/writer/locale/locale_abbrev.py) when Unicode adds SentenceBreak suppressions for more languages (today only en/de/es/fr/it/pt/ru ship useful `<suppression>` lists; el/ja/zh segment files do not).
2. **Retune filters**: Adjust the generator denylist / keep rules if filtered English still over-merges (raw ULI includes `To.`/`By.`/`On.`) or drops useful titles.
3. **Bug-driven extras only**: After a reproducible over-split in a locale CLDR lacks (e.g. Dutch `enz.`, Polish `np.` when heuristics miss), add a *tiny* vetted exception with a cited example — prefer extending generation or a short `EXTRA_ABBREVS` next to `CLDR_ABBREVS`, never LLM-invented per-locale dumps or spaCy/NLTK vocab scrapes.
4. **Locale-aware lookup (optional)**: Pass `locale_key` into `word_before_period_is_abbrev` only if the merged CLDR set causes cross-language false positives.
5. **Out of scope for this list**: Dialogue `!`/`?` quote merging; making LO BreakIterator honor `@ss=standard` (embeddings already use ICU filters).

Code pointer: [`CLDR_ABBREVS`](../../plugin/writer/locale/locale_abbrev.py) in `locale_abbrev.py` and [`word_before_period_is_abbrev`](../../plugin/writer/locale/grammar_proofread_text.py) in `grammar_proofread_text.py`.

<a id="dialogue-breakiterator-limitation"></a>

#### Dialogue and quoted speech (BreakIterator limitation)

**Example:** `"Fire! Fire!"` — LibreOffice `BreakIterator` typically ends the first “sentence” after the first `!`, so the checker may send **`"Fire!`** (opening quote, no closing quote yet) to the LLM as a standalone unit. The abbreviation extension logic only revises boundaries when the candidate end falls on **`.`** and `word_before_period_is_abbrev` applies; **`!` and `?` inside speech are not extended.** The fragment still ends in `!`, so `looks_complete_sentence` is true and the slice is treated as **complete**, not as a short partial to drop.

**User-visible effect:** The model often reports a **missing closing quotation mark** (or similar dialogue punctuation). That is a sensible reading of the **isolated substring**, not a random hallucination.

**Mitigation (P25, shipped):** After `split_into_sentences`, [`merge_dialogue_sentences`](../../plugin/writer/locale/grammar_proofread_text.py) rejoins odd-parity double-quote chunks with hard caps (1000 chars, 4 consecutive merges). Inch and seconds marks after a number (`6" long`, `5'10"`, `¾"`, `“a 3" offcut”`) are ignored unless a straight `"` opened the current quotation. The remaining false-merge cases are an inch mark inside a straight-quoted quotation (`"a 3" offcut"`), and a lone straight quote without a number before it in a paragraph that uses curly quotes. See [Appendix E](#appendix-e-dialogue-splits).

**Why a naive “merge until quotes balance” is dangerous:** If the implementation simply walks forward and **concatenates every following BreakIterator segment until the closing `"` appears**, a long stretch of dialogue can turn into **one enormous pseudo-sentence** spanning **many** underlying LO sentence boundaries. That undermines **sentence-level caching** (one huge key, any edit inside the quote invalidates it), **batching** (`grammar_max_chars()`, worker latency), and the product goal of **localized squiggles**. A robust design needs **hard caps** (max extra characters and/or max number of merged segments), a defined **fallback** when the cap is hit (e.g. keep the first segment only, or stop merging and accept occasional false positives), and **UNO tests** with real `BreakIterator` plus unit tests for merge logic. Narrower triggers (e.g. only consider extension when the split is on `!`/`?` and quote parity is odd) reduce collateral damage in ordinary prose. See [Appendix E](#appendix-e-dialogue-splits) for a structured write-up.

#### Sentence cache

- **In-memory LRU (L1)**: Global `grammar_registry.sentence_cache`, keyed by locale + **checker identity** + sentence fingerprint (`sent|{locale}|{identity}|{fp}`). Identity is `"harper"` / `"languagetool"` / `"vale"` or `llm:{resolved model}` from [`checker_identity()`](../../plugin/writer/locale/grammar_settings.py) (where `{resolved model}` is the current endpoint's saved grammar model, or the chat `text_model` when that slot is empty; switching endpoints switches `llm:{id}` when those ids differ). `MAX_CACHE_SIZE` is **2048**. Shared across open documents in-session for the same identity ([`test_cross_document_l1_cache_hit`](../../tests/writer/locale/test_grammar_proofread_cache.py)). Switching Harper ↔ LLM (or LLM models) is a miss so the new checker actually runs.
- **Document persistence (L2)**: Per-`.odt` user property `WriterAgentGrammarCache` via [`DocumentPersistence`](../../plugin/writer/locale/grammar_persistence.py). `cache_get_sentence` checks L1, then L2, and promotes L2 hits into L1. `cache_put_sentence` always writes L1; writes L2 when `doc_id` is set. L2 rows are keyed by **CharLocale and fingerprint** (same sentence text in two languages does not share errors or a good hit). On save the blob is tagged with one `model` string (the active identity); other checkers are not kept in the file. With Harper no rows are saved, only the document's ignored rules; without ignored rules the property is removed.
- **Normalization**: Uses `normalize_for_sentence_cache` in [`grammar_proofread_locale.py`](../../plugin/writer/locale/grammar_proofread_locale.py) so trailing whitespace and redundant punctuation share keys. Errors are clipped to the canonical length. A zero-width insert whose start is inside that length, including an insert at the end offset, is kept with its suggestions and rule id. A positive-length error that starts at or beyond the canonical end is still dropped, and a positive length that runs past the end is still clipped.
- **Incomplete-prefix compaction**: On **`cache_put_sentence`**, when the normalized text is still **incomplete**, the cache walks the sentence `OrderedDict` newest-first (bounded scan per locale+identity) and evicts strict-prefix incomplete predecessors so incremental typing does not fill the LRU with `"The"`, `"The qu"`, … stubs. Details and regression tests: [`grammar_proofread_cache.py`](../../plugin/writer/locale/grammar_proofread_cache.py), [`test_sentence_cache_incomplete_prefix_compaction`](../../tests/writer/locale/test_grammar_proofread_cache.py). Document-embedded mode (`doc_id` set) skips this compaction scan but still warms the global LRU.
- **Memory warm-up**: Persistence hits promoted to L1 via `_populate_memory_cache_only`.
- **Provider output caching and rule ignoring**: The sentence cache stores raw provider output (`NormalizedProofError` asdict) regardless of currently ignored rules. Ignored rules are filtered only when transforming cached errors into UNO `aErrors` (`_cached_errors_to_uno_tuple`), so an ignored rule stored while active remains available in cache. `resetIgnoreRules` clears ignored rules and broadcasts `PROOFREAD_AGAIN` once to ask Writer to walk the document again. Note that the LLM system prompt instructs the model not to return ignored rules, so sentences checked by the LLM while a rule was ignored stay clean until modified or rechecked via Settings.
- **Document-embedded persistence**: Loads on first grammar call; saves on **`OnPrepareSave`** / **`OnSave`** / **`OnSaveAs`** / **`OnSaveTo`** / **`OnCopyTo`** (Save a Copy / `storeToURL`) via `set_document_property` in [`plugin/doc/udprops.py`](../../plugin/doc/udprops.py), wrapped in `keep_unmodified` so save/copy events do not dirty a clean source document. The first `doProofreading` binds LibreOffice's `aDocumentIdentifier` (often a small integer, not `RuntimeUID`) via `get_persistence(..., model=)`: the bind asks `XProofreadingIterator.checkSentenceAtPosition` for each open Writer's id, using a probe paragraph that `doProofreading` answers at once, and binds the Writer whose id matches. The model is not read from the persistence map. A later call does not replace a bound model or reload udprops over live edits. The first bind publishes a single instance, and a failed bind followed by a later bind does not replace session rows. If no Writer model can be resolved, the bind returns without raising and the call stays in memory (with a 1.5s backoff before retrying desktop resolution). The resolved document's `RuntimeUID` is mapped once to `aDocumentIdentifier` for ignore-rule resolution; later proofreading calls do not hop to the UI thread for `RuntimeUID`. Registry cleanup on `OnUnload` / dispose. A closed id drops queued and in-flight work until the same model is bound again. An L1 hit is copied into the document's own rows when absent. Recheck supersedes in-flight checks. Mid-session identity switch clears this doc’s L2 entries and evicts that identity from L1, while keeping the document's ignored-rule ids. Ignored rules are also kept when loading a v2/v3/v4 udprop blob from a different or unclassifiable checker identity (sentence rows are still dropped). Ids from a local checker match nothing in another local checker; the LLM receives every kept key as a "do not report similar" hint, so ignores chosen under Harper or LanguageTool also soften LLM output.

> [!NOTE]
> <a id="document-embedded-cache-default"></a>
> **Document-embedded cache (v4)**
>
> Grammar results travel with the `.odt` as `WriterAgentGrammarCache` (v4: `model` checker identity, `locales` map of BCP-47 → `good` fingerprints + `bad` error map, 24-hex keys, compact error fields). Serialized JSON is capped at 900,000 characters on both read and save, and malformed rows are dropped. A schema version other than 2, 3, or 4 is discarded with a warning (it is not parsed as v3).
>
> **v2 upgrade:** sniff `r` prefixes on *bad* rows (`harper||` → Harper, `wa_g_rule||` → LLM). LLM v2 blobs have no model id — the first `llm:…` identity to touch the document **adopts** the rows so upgraders keep their saved underlines (not a full recheck). Good-only or mixed-prefix v2 blobs are dropped. v3 blobs whose `model` does not match the current identity are ignored until the matching checker is selected. v2/v3 rows have no locale: the first CharLocale to read a fingerprint adopts that row; any other locale misses and is proofread. `model` must be a string; a non-string is treated as a mismatch and the rows are not loaded.
>
> **Harper:** saves no sentence rows, because it checks the text again locally when the document is opened. The property then holds only the document's ignored rules, and it is removed when there are none. Rows from an earlier save are still read on open and dropped on the next save.
>
> **Trade-offs:** Cross-file reuse is session-only via L1 (not on disk). Files saved with the LLM, LanguageTool or Vale carry sentence fingerprints, error payloads, and the model id — strip user-defined properties before sharing sensitive drafts. Save writes only `_session_accessed` sentences (see backlog **P22**). Regression: [`test_grammar_persistence.py`](../../tests/writer/locale/test_grammar_persistence.py).


#### LLM wire format and parser

- **LLM**: [`LlmClient.chat_completion_sync`](../../plugin/framework/client/llm_client.py) with `response_format={"type":"json_object"}` on the OpenAI-compatible path (Together, OpenRouter, etc.; see docstring on `make_chat_request`), a system prompt (**`GRAMMAR_SYSTEM_PROMPT_TEMPLATE`** in [`grammar_proofread_locale.py`](../../plugin/writer/locale/grammar_proofread_locale.py)) requiring a single JSON object `{"errors":[{"wrong","correct","type","reason"},...]}` (schema description in English) plus the **document language** (BCP-47 and English name from the registry), and user message the **checked sentence text** for that worker item (one sentence per request in normal prose). The prompt explicitly asks for errors in the order they appear. For threshold-allowed partial slices, the prompt adds a conservative note that input may be partial. Parser: [`parse_grammar_json`](../../plugin/writer/locale/grammar_proofread_json.py) uses `safe_json_loads` (which retries with `json_repair`); `wrong`/`correct` must be strings, `type` is clamped to `grammar|style|spelling`, and an unusable non-empty reply is not cached as clean.

#### Offsets, whitespace, and markup

- **Offset normalization**: `normalize_errors_for_text` preserves **validated** provider-native offsets (Harper/LSP diagnostics can be grouped by rule rather than text position). Offsets must be ints (not bools) and match `wrong` when that field is non-empty; otherwise the item falls back to substring search. A span is in-window when `0 <= start <= len(window)` and `start + length <= len(window)`. A zero-width insert (`length == 0`, so `end == start`, including an insert at `len(window)`) is kept with its suggestions and rule id, through normalize and the sentence cache. Negative starts, non-ints, bools, negative lengths, and spans past the end of the window are rejected. Positive-length overlaps still drop the later span (a zero-width point is not added to that overlap set). Errors without native offsets use **`search_pos` tracking** to handle multiple occurrences of the same erroneous text within a window. If ordered scan fails and a global `find` matches **before** `search_pos`, that item is **skipped** (avoids anchoring duplicate substrings to the wrong occurrence).
- **Traversal whitespace**: `_apply_proofreading_end_positions` and initial empty-result advancement use Unicode **`str.isspace()`**, not ASCII space only, so tabs/NBSP between sentences advance Writer's next position correctly.
- **`TextMarkupType.PROOFREADING`**: resolved with `uno.getConstantByName("com.sun.star.text.TextMarkupType.PROOFREADING")` (avoids fragile `TextMarkupType` submodule imports for typecheckers).

### Why `enqueue_seq` exists (queue FIFO is not enough)

Global monotonic counter (`next_enqueue_seq()` in [`grammar_work_queue.py`](../../plugin/writer/locale/grammar_work_queue.py)); each [`GrammarWorkItem`](../../plugin/writer/locale/grammar_work_queue.py) stores **`enqueue_seq`** as a generation stamp for supersede/dedup — not a queue position. Used by: batch drain dict (highest seq per `inflight_key`), pre-execute stale skip, and post-LLM `inflight_superseded` before `cache_put_sentence`.

### Risks (still relevant)

| Risk | Mitigation shipped / notes |
|------|----------------------------|
| Token cost / privacy | Master switch **off** by default; user must enable on the **Doc** tab; Writer tab documents that checked text is sent to the configured endpoint. |
| UI freeze | `doProofreading` does **not** wait on the main thread for LLM results (avoids dead menus while grammar runs). HTTP/LLM runs on a background worker; underlines update on a **later** proofreading pass when the sentence cache is ready. |
| Stale underlines | Sentence cache (locale + sentence text fingerprint) plus work queue with same-key supersede, pre-execute stale skip, and post-LLM cache-write guard. **Cache hit** → immediate errors; **miss** → empty return once, queue workers fill cache for the next pass. See **Open backlog** for evolving this. |
| Concurrent chat agent | Optional guard (`doc.grammar_proofreader_pause_during_agent`) skips **LLM** grammar while chat/agent runs; Harper, LanguageTool, and Vale keep checking. With **`doc.grammar_proofreader_max_in_flight` = 1**, grammar HTTP shares global `llm_request_lane` with chat. With **>1**, grammar requests can overlap chat unless pause is enabled—raise concurrency only when the endpoint tolerates it. |

---

## Open backlog

Two tables: **product / hardening** (user-visible or systemic improvements) and **code health** (maintainability). Status is **open** unless noted.

### Product and hardening

| ID | Task | Notes |
|----|------|--------|
| P2 | HTTP 429 / backoff | Theoretical: Exponential backoff and cooldown in the grammar worker if providers ever rate-limit; currently unnecessary due to `LlmClient` request pacing. |
| P3 | Locales | Optional regional tags in XCU if an LO build needs explicit `hasLocale`/`getLocales` pairing beyond normalization. |
| P4 | Refresh UX | Verify LO listener wiring across builds; optional user-facing doc note that squiggles may lag briefly while typing stops. |
| P6 | Document-generation invalidation | **Obsolete:** Replaced by sentence-level caching (`grammar_proofread_cache.py`) with sentence-relative offsets shifted by `sent_start` in `_process_cache_hits` (`ai_grammar_proofreader.py`); edits above a span do not leave stale offsets. |
| P7 | Shared policy with chat | Expand beyond pause-during-agent + shared LLM lane (endpoint-aware policy, status UX, adaptive queue). |
| P8 | Prompt and schema hardening | Few-shot edge cases (quotes, lists, track changes); JSON wire fields are validated and parse failures are not cached as clean. |
| P11 | Observability | Cache hit rate, supersede counts, p50/p95 schedule→`cache_put` behind a verbose flag. |
| P13 | LanguageTool-class local checking | Research roadmap: [docs/archive/languagetool-local-parity-phased-plan.md](../archive/languagetool-local-parity-phased-plan.md). |
| P14 | Parallel grammar worker | Shrink extra workers when user lowers `doc.grammar_proofreader_max_in_flight` without restart; optional distinct-document-only scheduling. |
| P15 | Queue priority / visibility | (Low priority) Prefer currently edited or visible ranges over scroll-induced backlog (see **C5**). Fast local engines like Harper make this largely unnecessary. |
| P17 | LLM max tokens | **Not configurable:** `grammar_max_tokens()` returns the fixed 3072 tokens. The old `doc.grammar_proofreader_max_tokens` key was never in the schema, so the read only logged an unknown-key warning and returned the default; that read was removed. |
| P18 | Max chars | **Not configurable:** `grammar_max_chars()` returns the fixed 8192 chars. The old `doc.grammar_proofreader_max_chars` key was never in the schema and that read was removed. For an LLM identity, characters past the cap are not checked; the cache identity is the checked prefix; a tail-only edit does not miss that prefix and does not raise a new squiggle. Old rows stored under the full-sentence fingerprint miss once and are rewritten under the prefix. No migration. |
| P19 | Batch size validation | **Shipped:** Added `grammar_batch_sentences()` enforcing `1 <= batch_sentences <= 8` with warning and clamping. |
| P22 | Embedded cache: full-document retention on save | **Won't Fix / Do Not Implement:** In practice, writing only `_session_accessed` keys on save is the intended mechanism to naturally garbage-collect deleted or modified sentences when LibreOffice runs its proofreading pass on open. Retaining all unaccessed entries causes stale/invalidated sentences to linger indefinitely in document storage. |
| P24 | Regional locale opt-out | **WriterAgent + Harper:** non-English locales that Harper does not register (e.g. `de-DE`, `fr-FR`) skip proofreading with the same DEBUG `locale_not_registered` path as other unregistered locales; supported English tags (`en-GB`, `en-AU`, `en-CA`, `en-IN`, `en-US`) still lint. `en-NZ` still folds to `en-US` via the shared normalizer; `en_GB` stays `en-GB`. Both proofreaders resolve the locale through the base `_normalize_locale`, which for a Harper profile calls `normalize_harper_locale_to_bcp47` in `harper.py`. The skip rules are the same, and there is no separate LibreHarper-only path. **Status UI:** WriterAgent uses a composite sink: sidebar `grammar:status` events stay primary; the status bar is used for failures, when no subscriber is listening, and for routine terminal progress when an indicator is already active. |
| P25 | Quote-aware sentence merge | **Shipped:** `merge_dialogue_sentences` in [`grammar_proofread_text.py`](../../plugin/writer/locale/grammar_proofread_text.py) rejoins BreakIterator splits with odd double-quote parity, capped at 1000 chars / 4 consecutive merges. Inch and seconds marks after a number are ignored unless a straight `"` opened the current quotation. Unit tests cover ASCII/curly/German/guillemets/apostrophes/inch marks; UNO coverage in [`test_grammar_proofread_text_uno.py`](../../tests/writer/locale/test_grammar_proofread_text_uno.py). Remaining false-merge cases: an inch mark inside a straight-quoted quotation (`"a 3" offcut"`), and a lone straight quote without a number before it in a paragraph that uses curly quotes. See [Appendix E](#appendix-e-dialogue-splits). |

### Code health and maintainability

| ID | Task | Notes |
|----|------|--------|
| C1 | Tiered error handling & provider dispatch deduplication | **Shipped:** Doc locale UNO mutations in `grammar_worker.py`, span helpers in `grammar_proofread_text.py`, and unified local-engine execution (`run_single_sentence_provider`) plus provider dispatch in [`grammar_worker.py`](../../plugin/writer/locale/grammar_worker.py). Queue is schedule/dedup/chunk only. |
| C2 | Optional `unohelper` consolidation | **Shipped:** Consolidated `unohelper` imports and registration in [`ai_grammar_proofreader.py`](../../plugin/writer/locale/ai_grammar_proofreader.py). |
| C5 | Queue priority / visibility heuristic | (Low priority) Prefer currently edited or visible ranges over scroll-induced backlog when draining the grammar queue. Product-facing UX in **P15**; no implementation yet, likely deferred indefinitely due to local engine speed (e.g. Harper). |
| C6 | Regex audit | **Shipped:** Audited hot path in [`grammar_proofread_locale.py`](../../plugin/writer/locale/grammar_proofread_locale.py) and [`grammar_proofread_text.py`](../../plugin/writer/locale/grammar_proofread_text.py); hoisted `_ABBREV_VOWELS` to module-level `frozenset` and eliminated regex intermediate list allocations in `filter_sentence_spans_for_thresholds`. |
| C7 | Logging discipline | **Shipped:** Structured `[grammar] obs` DEBUG events via `grammar_obs` and `slice_preview_debug` in [`grammar_obs.py`](../../plugin/writer/locale/grammar_obs.py) across `ai_grammar_proofreader.py`, `grammar_work_queue.py`, `grammar_worker.py`, and `harper.py`; `INFO` is reserved for lifecycle/enablement boundaries (`ensure_writeragent_proofreader_configured`, `harper_binary.py`). |
| C8 | ProofreadingResult helpers / hints | **Shipped:** Improved type annotations and structure creation in `ai_grammar_proofreader.py`. |
| C9 | Avoid double sentence-split in `doProofreading` | **Shipped:** one BreakIterator pass; `resolve_work_spans` (`n_start == 0` keeps all spans; else overlap-filter). |
| C10 | Shared ignore-rule canonical keys | **Shipped:** `canonical_rule_key` drives `is_rule_ignored` and `collect_ignored_reasons` (APIs stay separate). Bare ids match `normalize_reason` in the doc set. |
| C11 | Harper GitHub release JSON read cap | **Rejected:** releases/latest is ~54 KB; cap not a real risk. |

Also shipped with C9/C10: per-sentence `max_chars` truncation on the grammar path (`cache_lookup_text` and `_process_cache_hits`); drain-worker stagger `sleep` no longer holds `GrammarWorkQueue._lock`. For an LLM identity, characters past the cap are not checked; the cache identity is the checked prefix; a tail-only edit does not miss that prefix and does not raise a new squiggle. Old rows stored under the full-sentence fingerprint miss once and are rewritten under the prefix. No migration.

---

## Appendices

<a id="appendix-b-debt-work-notes"></a>
### Appendix B: Debt-work notes

**Error handling tiers** (for **C1**):

| Level | Action | Example |
|-------|--------|---------|
| **Fatal** | Raise / return None | UNO module missing, `createUnoStruct` fails |
| **Recoverable** | Log ERROR + return empty/default | Config read fails, locale not supported |
| **Diagnostic** | Log INFO/DEBUG + continue | Cache miss, queue deduplication |

**Refactor rules:** characterization tests before behavior-touching cleanup; small PRs; full `tests/writer/locale/` pytest + UNO grammar tests must pass; persistence round-trip if cache format changes.

### Appendix C: Documentation maintenance

- Keep [`AGENTS.md`](../../AGENTS.md) in sync when behavior or config keys change (per project rules).
- Optional non-LLM checker roadmap: [docs/archive/languagetool-local-parity-phased-plan.md](../archive/languagetool-local-parity-phased-plan.md).

<a id="appendix-e-dialogue-splits"></a>

### Appendix E: Dialogue splits and false closing-quote warnings

**Observed behavior:** Quoted lines where **sentence-ending punctuation appears before the closing quote** (e.g. `"Fire! Fire!"`, or multi-clause speech with internal `!` / `?`) can produce grammar suggestions about **missing closing quotation marks** or other dialogue punctuation errors.

**Root cause (implementation):**

1. **Primary split:** [`split_into_sentences`](../../plugin/writer/locale/grammar_proofread_text.py) uses `com.sun.star.i18n.BreakIterator.endOfSentence`. For common English locales, **`!` and `?` end a sentence** the same way `.` does, including when they appear inside an opening `"` …
2. **No `!`/`?` analogue to the abbrev heuristic:** The loop that extends past a false `.` boundary only runs when the boundary character is **`.`** and the preceding token matches `word_before_period_is_abbrev`. There is **no** parallel path for “this `!` is mid-utterance inside dialogue.”
3. **Completeness gating still passes:** [`looks_complete_sentence`](../../plugin/writer/locale/grammar_proofread_locale.py) treats the last non-closer character as the sentence terminal; `"Fire!` ends in `!`, so the chunk counts as **complete** and is not filtered as an incomplete short fragment.
4. **Pinned text to the LLM:** [`WriterAgentAiGrammarProofreader`](../../plugin/writer/locale/ai_grammar_proofreader.py) enqueues [`GrammarWorkItem`](../../plugin/writer/locale/grammar_work_queue.py) with **`text`** set to that segment. The worker does **not** re-split, so the model genuinely receives a **truncated quoted string**.

**Why this is a hardening problem, not “fix the prompt only”:** Prompt tweaks might reduce false positives but do not fix **wrong work units**, **cache granularity**, or **offset** semantics if we ever map errors back across merged spans.

**Robust mitigation ideas (design space):**

| Direction | Strength | Risk |
|-----------|----------|------|
| **Post-split merge with quote parity** | Aligns LLM input with author intent for many dialogue lines; shared parity is deliberate because quote directions differ by locale (German `„…“`, `»…«`, Swedish `”…”`) | Apostrophes, nested `"`/`'`, guillemets, RTL, and mixed curly/ASCII quotes need explicit policy; wrong parity can merge too much or too little. |
| **Hard cap on forward merge** | Prevents one open quote from absorbing **many** BreakIterator sentences until the closing quote—avoiding runaway **token cost**, **cache key bloat**, and **8192-char** pressure | Below the cap, some long speech blocks may still split incorrectly; above the cap, fall back must be defined. |
| **Trigger only on `!`/`?` boundaries** | Avoids touching the common `.` + abbrev path | Misses edge cases like period-inside-dialogue when BI still splits early. |
| **Prompt-only “ignore incomplete quote”** | Cheap | Leaves bad segmentation and weak cache behavior unchanged. |

**Regression surface:** Any change should add coverage in [`tests/writer/locale/test_grammar_proofread_text_uno.py`](../../tests/writer/locale/test_grammar_proofread_text_uno.py) (real `BreakIterator`) and focused unit tests for merge helpers without UNO.

**Status:** **P25 shipped** (capped quote-parity merge after `split_into_sentences`). Inch and seconds marks after a number are ignored unless a straight `"` opened the current quotation. Known remaining false-merge cases: an inch mark inside a straight-quoted quotation (`"a 3" offcut"`), and a lone straight quote without a number before it in a paragraph that uses curly quotes.

### Appendix F: Language detection — optional enhancements

**Local (langdetect)** and **AI (LLM)** detection are shipped (see [Language detection (shipped)](#language-detection-shipped) and **At a glance**). Possible follow-ups:

- **Character-level heuristics:** Fast script detection before LLM or langdetect (Japanese, Korean, Arabic, …).
- **Persistent language cache:** Persist lang map in `WriterAgentGrammarCache` (trade-off vs `.odt` size).
- **Model downgrading:** Route **LLM** detection to a cheaper/faster model than grammar evaluation (langdetect mode already avoids API cost).

---

## Future Architecture: Tighter Coupling to the Agent Platform (2026+)

These are longer-horizon ideas that treat the grammar checker less as an independent "linguistic service" and more as a specialized, always-on consumer of the rest of the WriterAgent machinery (cancellation/prioritization, memory, style guidance, document research, and the main agent loop). They accept higher complexity in exchange for consistency and leverage.


### G2. Structural / document-context hints to the LLM

**Current state:** The LLM for grammar sees only the raw sentence text + locale (plus a few system instructions).

**Proposal:** On enqueue, attach a small amount of structural context derived from the LO-DOM / document tree:

- Is this sentence inside a heading (and at what level)?
- Table cell? (row/col headers if available)
- Footnote / endnote / comment?
- List item / caption / frame text?
- Tracked change deletion vs. insertion?

Feed this as a compact prefix or structured field in the grammar prompt (e.g. "Context: Heading 2 | Table cell under 'Revenue' column").

**Rationale:** Many grammar and style rules are highly context-dependent. Models are already good at this when given the hint; we just don't give it today. This is cheap relative to the value and reuses the same `get_tree` / proximity machinery the main agent uses.

**Implementation notes:**
- Do the structural lookup in the main thread during `doProofreading` (or lazily in the work item) and attach it to `GrammarWorkItem`.
- Keep the hint small and stable for cache keys (or normalize it away for caching so a sentence moving from body text to a table doesn't create a duplicate cache entry).
- This is a natural consumer of the LO-DOM work.

### G3. Consume agent memory + house style for grammar suggestions

**Idea:** Let the grammar proofreader read from the same memory / style sources the main agent does (`USER.md`, persistent memory entries tagged as "style", `additional_instructions`, or a new "grammar_style" bucket).

Examples of leverage:
- Preferred terminology ("use 'sign in' not 'log in' in this document")
- Tone ("keep suggestions concise and direct; this is technical documentation")
- Domain conventions the user has taught the agent

When the LLM is called for grammar, inject a compact "House style notes for this document" section (similar to how the main chat injects memory).

**Benefits:** Grammar stops feeling like a generic external checker and starts feeling like "the same AI that knows my document and preferences." This is a big part of making the whole product feel coherent rather than a collection of features.

**Trade-offs:** 
- Cache keys become (sentence + active style snapshot). This increases cache invalidation surface.
- Need a clean way to say "these style notes are grammar-relevant" vs. full agent memory.
- Privacy / persistence: style notes that affect squiggles should probably live in the same document-embedded storage as the grammar cache itself.

**Related:** `plugin/chatbot/memory.py`, the librarian mode, `additional_instructions` config key, and how the main tool loop injects context.


---

**When to pursue these:** After **P25** (quote-aware splitting) and **C1** (error-handling cleanup), both now shipped.

## Open

- `[feature M many]` Structural context hints (heading level, table cell, footnote, list item, tracked change) attached to grammar work items and prompts. (§ G2. Structural / document-context hints to the LLM)
- `[feature M many]` Feed agent memory and house-style notes into the grammar prompt, with cache keys that account for the active style snapshot. (§ G3. Consume agent memory + house style for grammar suggestions)
- `[feature M many]` Endpoint-aware shared policy between grammar and chat beyond pause-during-agent and the shared LLM lane, with status UX and an adaptive queue. (§ P7)
- `[fidelity S many]` An inch mark inside a straight-quoted quotation (`"a 3" offcut"`), or a lone straight quote with no number before it in a paragraph that uses curly quotes, still counts as an open quote and can merge; fixing it needs a quote-pair policy (locale-aware). (§ Appendix E: Dialogue splits and false closing-quote warnings)
- `[eng S many]` Few-shot prompt hardening for quotes, lists and track changes in the grammar prompt. (§ P8)
- `[eng S few]` Verbose-flag observability for grammar cache hit rate, supersede counts and p50/p95 schedule-to-cache latency. (§ P11)
- `[eng S few]` Shrink extra grammar drain workers when the user lowers `doc.grammar_proofreader_max_in_flight` without a restart. (§ P14)
- `[idea S few]` Prefer currently edited or visible ranges when draining the grammar queue, likely unnecessary with fast local engines. (§ P15 / C5)
- `[eng S few]` Grammar language detection adds an undo step and can touch another author's pending text (setting off by default) [2943] (note: `reviewable-agent-edits.md` records `CharLocale` writes with recording suspended).
- `[eng S few]` Grammar bind: post a timed-out bind instead of waiting for the next walk [2676].
- `[eng S few]` Verify LibreOffice proofreading refresh listener wiring across builds and add a user-facing doc note that squiggles may lag briefly (`XLinguServiceEventBroadcaster` / `addLinguServiceEventListener` / `broadcast_proofread_again` are implemented in [`ai_grammar_proofreader.py`](../../plugin/writer/locale/ai_grammar_proofreader.py) and mock-tested in [`test_ai_grammar_proofreader.py`](../../tests/writer/locale/test_ai_grammar_proofreader.py)). (§ P4)
- `[idea S few]` Optional regional locale tags in the grammar XCU if a LibreOffice build needs explicit locale pairing. (§ P3)
- `[idea L many]` LanguageTool-class local non-LLM grammar checking per the archived phased plan. (§ P13)
- [x] `[eng S few]` Raise or remove the 1 MB cap on the Harper GitHub release JSON read if it ever truncates. (§ C11) (Rejected: releases/latest is ~54 KB; cap not a real risk.)
- `[idea S few]` Language detection follow-ups: script heuristics before LLM or langdetect, a persistent language cache, and routing LLM detection to a cheaper model. (§ Appendix F: Language detection — optional enhancements)
