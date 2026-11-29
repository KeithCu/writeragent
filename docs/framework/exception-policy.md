# UNO exception policy (disposed vs expected failures)

Do **not** catch `com.sun.star.uno.Exception` in order to “avoid” `DisposedException`. In UNO, `DisposedException` subclasses `RuntimeException`, which subclasses `uno.Exception`, so that catch still swallows disposal.

Use the helpers in `plugin/framework/errors.py`: `is_disposal`, `suppress_disposed`, `DocumentDisposedError`, `uno_read`, `uno_call`, `best_effort`, `reraise_if_disposed`.

| Layer | On disposal / bridge teardown | On expected UNO/Python errors | Silent `except Exception: pass` |
|--------|-------------------------------|-------------------------------|----------------------------------|
| UI lifecycle (sidebar, rich text, panel) | `with suppress_disposed(...)` | Keep fallbacks; unexpected `Exception`s are logged (`suppress_all=True`). `KeyboardInterrupt`, `SystemExit`, and `GeneratorExit` propagate | Replace with `suppress_disposed` |
| Document tools (`visual_helpers`, edit review, charts, shapes, notebook) | Re-raise or wrap `DocumentDisposedError` | Leaf types only: `UnknownPropertyException`, `NoSuchElementException`, `IndexOutOfBoundsException`, `IllegalArgumentException`, `AttributeError`, `ValueError` | `log.exception` / `log.debug(..., exc_info=True)` or drop the catch |
| Draw/Impress slide tools (`notes`, `transitions`, `placeholders`, `masters`, headers) | Re-raise disposal from in-range `getByIndex` (`is_disposal`) | `DrawBridge.resolve_page` raises `ToolExecutionError` (`Page index N out of range.`); other in-range `getByIndex` errors propagate to `execute_safe` (`TOOL_EXECUTION_ERROR`) | n/a |

Do **not** wrap UNO dispose as `ToolExecutionError(str(e))`. That strips dispose identity, so `execute_safe` returns `TOOL_EXECUTION_ERROR` instead of `DOCUMENT_DISPOSED`, and the native test runner treats a dead URP as a normal tool failure instead of aborting the remaining suite.

`document_is_disposed` in `plugin/framework/errors.py` probes `getURL()` (SfxModelGuard) and returns true only for `DisposedException` / `DocumentDisposedError`. Any other exception from that probe means the document is still live.

`WriterAgentException` translates short catalog msgids through `i18n._`. A runtime message longer than the gettext msgid bound (`DEAL_MAX_MSGID`) is stored as-is. Passing that string through `_()` raised `deal.PreContractError` in deal-enabled builds, so `NetworkError` and `make_tool_error` never constructed. The `code` argument on `WriterAgentException` is keyword-only (`code=None`) to avoid swapping error message and code.

`resolve_exception_message` and `format_error_message` are total (safely handling failing `.Message` or `str()` calls). `format_error_message` accepts `BaseException` and maps common exceptions to user-friendly, localized advice: it treats `ConnectionError` and `URLError` as network failures; fallback text comes from `resolve_exception_message` (UNO `.Message`, then `str`, then the type name), and a `URLError` whose `reason` is `ssl.SSLError` uses the TLS sentence. `FileNotFoundError`, `PermissionError`, `IsADirectoryError`, `NotADirectoryError`, `FileExistsError`, and `BlockingIOError`, plus errnos `ENOSPC`, `ENOTEMPTY`, `EROFS`, `EDQUOT`, `EFBIG`, `ENAMETOOLONG`, and `EBUSY`, stay filesystem errors. A timeout is a request-timeout hint only when it matches standard socket/HTTP timeout phrases (`timed out` or `the read operation timed out`) on `socket.timeout` / `TimeoutError` or an `OSError` / `URLError` with a non-formula timeout reason. Host timeouts (e.g. Harper LSP or marshal timeouts) preserve their original message. Messages containing `python timed out`, `python execution timed out`, or `worker failed: timed out` still use the Python-timeout sentence (the substring path). Only `urllib.error.HTTPError` is formatted from an HTTP status. Other `http.client.HTTPException` values (for example `RemoteDisconnected`) keep their text on the connection path or via `str(e)`.

`uno_call` re-raises `DocumentDisposedError` only for `DisposedException` (and an already-wrapped `DocumentDisposedError`). A bare `RuntimeException` becomes `UnoObjectError`. `reraise_if_disposed` uses the same `is_disposal` predicate and re-raises an existing `DocumentDisposedError` unchanged. A bare `RuntimeException` is left for the caller.

`execute_safe` maps dispose via `is_disposal`. A bare `RuntimeException` from a still-live document is a real UNO error — e.g. `createTextCursorByRange(ViewCursor)` on a Writer body — and surfaces as `TOOL_EXECUTION_ERROR`, not the lying “Document was closed or disposed by LibreOffice” chat string. User-facing text and `original_error` use `resolve_exception_message`, which still falls back to the type name when both `.Message` and `str` are empty. `DisposedException` / `DocumentDisposedError` map to `DOCUMENT_DISPOSED`. `suppress_disposed` uses `_looks_like_teardown` which includes the `RuntimeException` name match for UI lifecycle teardown.

`if is_disposal(exc): raise` before a generic wrap ensures real disposal propagates.

Any generator-based `@contextlib.contextmanager` that a pyuno exception passes through rewrites that exception, whatever the manager itself does. `contextlib._GeneratorContextManager.__exit__` assigns `exc.__traceback__ = traceback` while unwinding, and pyuno exception classes route attribute assignment into the UNO struct (`pyuno/source/module/uno.py:_uno_struct__setattr__`), converting the exception into `RuntimeException: Couldn't convert <traceback object> to a UNO type`. A context manager whose setup, body, or cleanup runs in-process UNO calls must be a class with `__enter__`/`__exit__` whose `__exit__` returns `None` and logs—rather than raises—a failed restore (such as `with_temp_buffer` or `UndoLock`), except where a translating manager intentionally raises a new error `from exc` (such as `_WriteErrors` raising `CalcError`) or `record_changes` (which logs a failed restore while the block's own exception unwinds, and raises `DocumentDisposedError` on disposal only after a finished block), so the original exception unwinds untouched. Generator context managers are only for code with no pyuno (HTTP, subprocess, ctypes, or the venv child), and `plugin/writer`, `plugin/doc`, and `plugin/notebook` are enforced by `tests/framework/test_errors.py::test_no_generator_contextmanager_in_uno_packages`; the lock, flag, and thread-state managers whose bodies reach UNO via `queue_executor.call` or host callbacks (`agent_session`, `drain_owner_scope`, `document_mutation_gate`, `_permit`, `serving_callback`, `_io_session`, and `WarmChild.lease`) are known exceptions pending conversion.

### Disposal predicate truth table

| Exception kind | `is_disposal(exc)` | `_looks_like_teardown(exc)` |
|---|---|---|
| `DocumentDisposedError` | True | True |
| `DisposedException` | True | True |
| `RuntimeException` | False | True |
| `IllegalArgumentException` | False | False |
| `ValueError` | False | False |

Chart listing and notebook Run All use `is_disposal`: real disposal stops them, a live-document `RuntimeException` propagates.

Best-effort probes (missing properties, optional controllers, “is this a graphic?”) may still catch `Exception` and return empty. That is not the hang class of bug. Re-raise disposal where a UI callback or tool loop would otherwise keep running on a dead object; do not sprinkle re-raises through every helper.

UNO listener callbacks (`_catch_and_log` in `plugin/framework/uno_listeners.py`) are the one place that classifies a callback failure. `ListenerBoundary` subclasses `BaseException`, not `Exception`, so a generic `except Exception` cannot turn it into an empty document or a swallowed main-thread check. Kinds:

| Kind | What it is | What leaves the callback |
|------|------------|--------------------------|
| `thread` | `assert_main_thread` `RuntimeError` (`UNO thread violation`) | `ListenerBoundary` |
| `disposed` | `DisposedException` / `DocumentDisposedError` only | `ListenerBoundary`, except `disposing` |
| `veto` | `CloseVetoException` / `TerminationVetoException` | the original UNO exception, so the bridge can still veto |

A bare `RuntimeException` is not disposal: the callback logs it and returns `None` or `False`. A subclass override of `BaseMouseClickHandler.mousePressed` or `mouseReleased` (or `BaseKeyHandler.keyPressed` / `keyReleased`) returns `False` on a soft failure even when the override has no `-> bool`. The value comes from the base annotation. `disposing` logs real disposal and returns, because a throw there stops the broadcaster from notifying the remaining listeners. Any other callback is a query: a dead desktop must not look like a successful empty result. `get_open_documents` calls `reraise_listener_boundary`, so a disposed enumeration is not `[]` and an empty desktop is not disposal.

`TypeError` and `ValueError` go through that same boundary before the typed log. A disposal or veto that subclasses either one is not a soft callback failure. An ordinary `TypeError` or `ValueError` is still logged under its type name and does not enter the bridge. A veto is re-raised as the original UNO exception.

## Structured edit diagnostic codes

Writer editing tools (`apply_content`, `apply_style`, `search`, `set_selection`) report stable `code` identifiers on hard errors and in `warnings` entries (`Diagnostic`).

Inside a tool method, report errors via `self._tool_error(message, code=..., top_level={...}, **details)`. In a module helper that returns a payload, call `make_tool_error(...)` with the same keywords; do not pass the tool into a helper only so it can call `tool._tool_error`. In a helper that aborts, `raise ToolExecutionError(message, code=..., details=...)` and let `execute_safe` format it (no top-level fields on that path). For example, `self._tool_error("Not found", code="NOT_FOUND", top_level={"count": 0})` places `count` at the top level next to `code` and `message`. A `{"status": "error", ...}` literal is allowed only where a comment names the top-level field or the cache reason that forces it; today that is the search-miss builder in `search.py`, the edit-path dicts in `apply_document_content.py`, and the undo-context dicts in `compound_undo.py`.

**Success results:** Calc tools build success dicts with `make_tool_ok(warnings=..., suggested_call=..., **fields)` (`plugin/framework/errors.py`), keeping caller `fields` in call order. `warnings` and `suggested_call` are omitted when empty/unset so empty keys do not cost tokens on every call, and `status`, `code`, and `details` are reserved so a success payload can never look like an error. `append_warnings(result, items)` is the single merge helper for attaching warnings to an existing success dict; later write-report fields (`cells_changed`, `error_cells`, `spill_range`, etc.) are plain keyword fields on `make_tool_ok`.

Code constants remain string literals across call sites. Two warning codes in `html_import_styles.py` (`MATH_IMPORT_FAILED`, `LINK_TARGET_NOT_FOUND`) are module constants; new codes are literals. Codes are JSON wire values compared as strings (`result.get("code") == "..."`) and consumed directly by the model; string literals keep payloads plain and `make_tool_error(code=str)` uniform. Codes are consolidated into non-overlapping identifiers: do not invent overlapping variants (`PARAM_CONFLICT`, `CONTENT_EMPTY`, `OLD_CONTENT_EMPTY`, `ANCHOR_UNSUPPORTED_OPTION`) for parameter validation errors; use `INVALID_PARAM` unless the model must take a distinctly different action.

| Code | Kind | Trigger site(s) | `suggested_call` |
|------|------|-----------------|------------------|
| `OLD_CONTENT_NOT_FOUND` | error | `build_search_not_found_response` (`search.py`), reached by `apply_content`, `apply_style`, `set_selection`, `comment_add`, `footnote_insert`, `page_insert_break` through `occurrence_range_or_error` | None in v1 (near-miss `closest_match` is a 16-character preview + ellipsis; replaying would replace the wrong text). |
| `OLD_CONTENT_TOO_LARGE` | error | Oversized old_content refusal (`search.py`) | None (suggesting blank content violates tool schema). |
| `SEARCH_FAILED` | error | Search execution or regex evaluation failed (`search.py`, `apply_document_content.py`) | None |
| `ANCHOR_START_NOT_FOUND` | error | `_anchor_miss` with `miss_kind="start"` (`apply_document_content.py`) | None |
| `ANCHOR_END_NOT_FOUND` | error | `_anchor_miss` with `miss_kind="end"` (`apply_document_content.py`) | None |
| `ANCHOR_TEXT_DIFFERENT` | error | `_anchor_miss` with `miss_kind="different_text"` (`apply_document_content.py`) | None |
| `SHAPE_TEXT_NEEDS_DELEGATION` | error | `shape_only_search_response` in `search.py` (builder and `_anchor_miss`) | None (delegation tool requires free-text task and active inner-agent endpoint). |
| `STYLE_NOT_FOUND` | error | `_missing_style_error` in `styles.py` | `apply_style` with the corrected `style` when `similar` has exactly one entry; omitted when `old_content` is over 100 characters (no truncated needle). `_missing_style_error` attaches the replay itself when the caller passes `replay`. |
| `OCCURRENCE_OUT_OF_RANGE` | error | `apply_document_content.py`, `styles.py`, `selection.py`, `search.py` (`occurrence_range_or_error`), `comments.py`, `footnotes.py`, `page.py` | None |
| `MATCH_CROSSES_DELETION` | error | Match, selection, or anchor range overlapping a pending tracked deletion: refused when the edit is not recorded for `apply_document_content.py` (`replace`, including regex, selection, anchors and chained matches), `target_resolver.py` (`insert_at_target` with `replace_match=True`), and `indexes.py` (`index_refresh_toc_entry`); always refused for `indexes.py` (`index_create target="search"`); and refused only while recording or in review mode for `styles.py` (`apply_style` for character styles and `style_format_text` with `target="search"`, non-collapsed `target="selection"`, or `target="full_document"` when every character is struck) | None |
| `MATCH_IN_PENDING_INSERTION` | error | Unrecorded `apply_content` replace (search, regex, selection, anchors, `all_matches` skip, dry-run `edit_refused`), `insert_at_target` (`target="search"` with `replace_match=True`), `index_refresh_toc_entry`, and `table_set_cell` (including host paragraphs of a nested host, or any cell of a pending row insertion with a foreign `Insert` author) over a pending insertion not made by WriterAgent (for `table_set_cell` pending rows, own and office-user rows are allowed) | None |
| `MATCH_CROSSES_FORMAT_CHANGE` | error | Recorded `apply_document_content.py` replace (single search match, anchor range, non-collapsed `target="selection"`, or `target="full_document"` covering the body and its tables including leading tables), `insert_at_target` (`target="search"` with `replace_match=True`), `index_refresh_toc_entry`, and `table_set_cell` overlapping another author's pending `Format` redline, which the tracked deletion would delete or trim; `all_matches` skips such matches instead | None |
| `TABLE_IN_ANCHOR_RANGE` | error | `apply_document_content.py` | None |
| `OBJECT_IN_ANCHOR_RANGE` | error | Unrecorded `start_anchor`/`end_anchor` replace whose range contains a footnote, endnote or field (`apply_document_content.py`) | None |
| `TABLE_BLOCK_IN_CELL` | error | Block HTML inserted in table cell (`html_import.py`) | None |
| `TABLE_INSERT_FAILED` | error | Table creation or insertion failed (`html_import.py`) | None |
| `MARKUP_IN_CONTROL` | error | Formatted HTML import inside a content control or input field (`html_import.py`) | None |
| `HTML_IMPORT_FAILED` | error | StarWriter `insertDocumentFromURL` failed (`html_import.py`) | None |
| `SELECTION_SPANS_TABLE` | error | Selection starts in a table and ends outside it (`html_import.py`) | None |
| `SELECTION_NOT_TEXT` | error | Selection is a floating object, several objects, or a cell block rather than text, or the view has no caret (Print Preview) (`html_import.py`) | None |
| `HIDDEN_SECTION` | error | `full_document` on a document with a hidden or conditional (`IsVisible=False`) section outside headers and footers (including tables and frames in them) (`html_import.py`) | None |
| `PROTECTED_SECTION` | error | Protected or index section touched by `apply_content` (`search`, `selection`, `end`, `beginning`, `start_anchor`/`end_anchor`, `full_document` for non-index body sections), `insert_at_target`, or Writer table mutations (`table_set_cell`, `table_manage_structure` delete, `table_delete`, `table_merge_cells`, `table_insert`) (`html_import.py`, `tables.py`) | None |
| `DOCUMENT_INDEX` | error | `full_document` on a document that has any document index (such as a table of contents), which would be flattened into plain text (`apply_document_content.py`) | None |
| `LINKED_SECTION` | error | File- or DDE-linked section touched by `apply_content`, `insert_at_target`, or Writer table mutations (`html_import.py`, `tables.py`) | None |
| `CELLS_PROTECTED` | error | Protected table cell (or host cell) touched by `apply_content` (including `full_document` via `raise_if_protected_cells`), `insert_at_target`, or Writer table mutations (`tables.py`) | None |
| `PENDING_TRACKED_CHANGES` | error | `full_document` with Track Changes off while the body (outside headers and footers) has pending tracked insertions or deletions by anyone (`html_import.py`), and unrecorded whole-text rewrites of a header/footer (`page.py`) or footnote/endnote (`footnotes.py`) with pending insertions or deletions in that region or note | None |
| `HYPERLINK_UPDATE_FAILED` | error | Updating hyperlink URL or bookmark target failed (`apply_document_content.py`, `hyperlink_fixup.py`, also reported by `all_matches`) | None |
| `UNDO_UNAVAILABLE` | error | `compound_undo.undo_unavailable_error` / `undo_unavailable_message` (shared wording); `apply_document_content.py`, `edit_review.py` (`run_in_undo_group`, `record_html_atomically`, `record_preserve_replace`), `styles.py`, `target_resolver.py` (`insert_at_target`), `page.py`, `html_import.py` | None |
| `ROLLBACK_FAILED` | error | `compound_undo.RollbackFailedError` (single owner) raised by `UndoStepOrRollback.__exit__` and returned via `UndoOutcome.rollback_failure` / `UndoOutcome.raise_failure` from `commit_or_rollback` whenever a failed edit could not be undone (`undo()` raised, `leaveUndoContext` raised after a failed body, or the group was not the newest top-level undo step); preserves `WriterAgentException` cause `details`. `page.py` also raises it on a single-match header/footer replace when undo is unavailable. | Preserved from `WriterAgentException` cause if present, else None |
| `UNDO_CONTEXT_LEAK` | error | `commit_or_rollback` (`compound_undo.py`) when `leaveUndoContext` fails after a successful edit; `page.py`, `styles.py`, and `edit_review.run_in_undo_group` (used by `record_html_atomically` and single-match `apply_content`) reword the message and keep the code, `commit_or_rollback_mutation` returns it as-is | None |
| `UNDO_USER_REVIEW` | error | `document_undo` (`plugin/doc/undo.py`) when the next undo step is an Accept or Reject of a tracked change, the user's or one `tracking_manage` dispatched (`is_resolve_undo_title`); carries `undone` for the steps taken before it | None |
| `VALIDATION_ERROR` | error | Produced by `prepare_tool_call` / `ToolBase.validate` after `coerce_call_args`, only for missing required, unknown, or values coercion cannot settle before `execute` (applies on sub-agent paths too). Tool bodies check only ranges, conditional requirements and nested items, with `INVALID_PARAM`. | None |
| `INVALID_PARAM` | error | Parameter validation failures (`INVALID_PARAM` is the only spelling; `INVALID_PARAMETER` is not used): missing query/pattern (`search.py`); invalid style/clear_direct (`styles.py`); selection parameter conflicts/empty values (`selection.py`); `apply_content` parameter conflicts/empty strings; Calc argument refusals, including `range_args` and the sheet-filter criteria | None |
| `INVALID_REGEX` | error | `validate_icu_regex` / `invalid_regex_tool_message` (`search.py`) | None |
| `STYLE_IGNORED_PARTIAL_MATCH` | warning | Partial match style skip (`html_import.py`, `html_import_styles.attach_write_report`) | `apply_style(target="search", old_content=<params.plain>, style=<style>, case_sensitive=True)` when every check in `_partial_match_style_suggestion` (`apply_document_content.py`) passes; never for `target='selection'`. |
| `PARA_PROPERTY_UNSUPPORTED` | warning | Unapplied `data-lo-para` property (`html_import_styles.attach_write_report`) | None |
| `PARA_IGNORED_PARTIAL_MATCH` | warning | Partial match `data-lo-para` skip (`html_import_styles.attach_write_report`) | None |
| `MATH_IMPORT_FAILED` | warning | Formula not converted or not placed during HTML/math import (`html_import_styles.attach_write_report`) | None |
| `LINK_TARGET_NOT_FOUND` | warning | Bare `href="#…"` fragment that matches no heading, element id/name or bookmark, or matches several headings (`html_import_styles.resolve_heading_links`); carries `link_target`; message lists close or colliding heading names | None |
| `LINK_TARGET_STALE` | warning | Outline hyperlink (`#old\|outline`) still naming an old heading title because it holds a field while recording or the edit removed that heading or changed headings in a way that does not show which one replaces it (`html_import_styles.attach_write_report`); carries `link_target` | None |
| `NUMBERING_LOST` | warning | `full_document` write where fewer body paragraphs have a `ListLabelString` afterwards than before, because paragraph-level numbering (such as Word clause numbering) is not preserved across a full HTML replace (`apply_document_content.py`) | None |

*Naming invariant:* A code names the underlying condition, not the tool. Once shipped, a code is never renamed.

`SHAPE_REPLACE_FAILED` is an internal sentinel during shape text replacement, caught internally before returning to the caller. In addition, framework error codes `TOOL_EXECUTION_ERROR` and `UNO_OBJECT_ERROR` may be returned by any tool upon unexpected errors or UNO runtime failures.

Related: [chat sidebar lifecycle](../chat/sidebar-implementation.md#ui-lifecycle-exception-handling-suppress_disposed), [UNO thread safety](uno-thread-safety.md).
