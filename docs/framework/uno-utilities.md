# UNO utility helpers — inventory, overlaps, and future-work plan

**Status:** analysis, plus three landed P1 unifies (public `normalize_doc_url`; shared `normalize_file_url` / `get_document_path` `file:/` repair; shared UNO-free `url_utils.path_to_file_url`). Remaining recommendations below are deferred.

This is the catalog of **shared UNO utility helpers** — component context, document identity, LibrePy-safe text/path helpers, chat `DocumentService`, type guards, user-defined properties, dialog accessors, listener bases, visual property helpers, and UNO error wrappers. It is **not** a catalog of domain tools (`plugin/writer/`, `plugin/calc/`, `plugin/draw/` feature modules).

Related catalogs (do not duplicate here):

| Topic | Doc |
|-------|-----|
| XDL dialogs, wizards, control accessors | [uno-dialogs.md](uno-dialogs.md) |
| Main-thread / `guard_uno` | [uno-thread-safety.md](uno-thread-safety.md) |
| Disposed vs leaf catches | [exception-policy.md](exception-policy.md) |
| Streaming drain / toolkit pump | [streaming-and-threading.md](streaming-and-threading.md) |
| Entry-point map | [repo-map.md](../repo-map.md) |

## Invariants (do not undo)

- **No monolithic `uno_helpers.py`.** Helpers stay split: `uno_context`, `text_helpers` / `doc_type` / `udprops`, `document_helpers`, `dialogs`. That split is an AGENTS.md rule.
- **LibrePy must not import `document_helpers`.** Light helpers only (`text_helpers`, `doc_type`, `udprops`). Do not re-export the light helpers from `document_helpers`.
- **Use the extension’s `self.ctx`**, stored via `set_fallback_ctx` / `get_ctx()`. Do not prefer `uno.getComponentContext()` (wrong context in test runners; can segfault on Desktop). Menu icon load uses `get_ctx()`, not `uno.getComponentContext()`.
- **HTTP / LLM URL policy stays in `url_utils`.** One stdlib `path_to_file_url` lives in a separate filesystem / document `file:` section; do not fold it into `normalize_endpoint_url`. PathSettings stay out of `url_utils`.

---

## 1. Inventory of shared helpers

Each row is a **shared utility** (location + one-line purpose). Private `_foo` names are included only when they are the actual implementation other modules copy or should call.

### 1.1 Component context, desktop, toolkit, package URL

Module: [`plugin/framework/uno_context.py`](../../plugin/framework/uno_context.py)

| Symbol | Purpose |
|--------|---------|
| `set_fallback_ctx` / `get_ctx` | Store / return the extension bootstrap component context (prefer this over `uno.getComponentContext()`). Repeat calls return the same object: one guard proxy per target when the dev thread guard is on, the raw context in release. |
| `get_service_manager` | `ctx.ServiceManager` or `ctx.getServiceManager()`. |
| `get_desktop` | `com.sun.star.frame.Desktop` from the extension context. Skips create when `desktop_create_is_unsafe()` (no-VCL `uno.bin` / `unopkg`). That answer is cached; process identity does not change. Tests call `reset_desktop_create_is_unsafe_for_tests()`. |
| `get_toolkit` | `com.sun.star.awt.Toolkit` (event pump / focus). |
| `get_package_info` | `PackageInformationProvider` singleton. |
| `set_package_extension_id` / `resolve_package_extension_id` | Pin / detect LibrePy vs WriterAgent vs LibreHarper OXT id. |
| `get_extension_url` | Package location URL, else `vnd.sun.star.extension://<id>`. |
| `get_extension_path` | Filesystem path of the OXT when the package URL is `file://`. |
| `create_property_value` / `property_arg` | Construct `com.sun.star.beans.PropertyValue` / read property by `Name`. |
| `uno_any` | `uno.Any(type_name, value)` for a typed sequence or struct passed through plain `uno.invoke(...)` (or returned from an add-in). The only `cast("Any", uno)` in `plugin/`; Opengrep rule `uno-any-cast-outside-owner` blocks it elsewhere. |
| `supports_service` | `obj.supportsService(name) is True`; `None`, an object without the method, or any non-disposal error gives `False`, and disposal raises `DocumentDisposedError`. The one service-name probe for Writer, Calc, Draw and doc helpers. |
| `product_display_name` / `is_libreharper` | User-visible product name / LibreHarper probe. |
| `get_active_document` | `desktop.getCurrentComponent()` (Start Center possible when nothing is open). |
| `get_document_from_frame` | Model from a sidebar frame controller (preferred over Desktop for panels). |

Module: [`plugin/framework/vcl_pumping.py`](../../plugin/framework/vcl_pumping.py)

| Symbol | Purpose |
|--------|---------|
| `process_events_to_idle` | Drain VCL via the approved toolkit pump (skips when a chat/MCP drain owner is active). |
| `wait_while_pumping` | Secondary wait loop: PE2I (`force=False`) on the VCL thread; any other thread (Writer linguistic `Dummy-*` waiters) only waits. Drain-owner waits stay on `pump_ui_idle` / `run_blocking_in_thread`. |
| `focus_preserved` | Restore an explicit control after RichTextControl steals focus. No process-wide pin. |

`get_toolkit` / `get_ctx` are also the drain chokepoint for [`plugin/framework/async_stream.py`](../../plugin/framework/async_stream.py). Thread-affinity wrappers live in [`plugin/framework/thread_guard.py`](../../plugin/framework/thread_guard.py) (`guard_uno`, `main_thread_only`) — see [uno-thread-safety.md](uno-thread-safety.md).

Sidebar focus pins, page-click handlers, and the chat panel are per frame, not per process. [`plugin/framework/frame_session.py`](../../plugin/framework/frame_session.py) `FrameSession` is created when the sidebar factory is given a frame and destroyed when that frame closes. The panel is constructed with that session's document id. Clicks, stream restore, and focus restore close over the session. Do not use `getCurrentComponent()`, `get_active_document()`, or `panels[0]` to find the document when the caller already has the frame.

### 1.2 Document resolve-by-URL-or-uid

Still [`uno_context.py`](../../plugin/framework/uno_context.py), plus the research listing layer.

| Symbol | Module | Purpose |
|--------|--------|---------|
| `normalize_doc_url` | `uno_context` | Strip + drop a trailing `/` so URL identity compares. |
| `get_runtime_uid` | `uno_context` | Per-session id (`RuntimeUID` attribute / property); works for untitled docs. |
| `uno_same` | `uno_context` | UNO object identity: `is` → `==` (`PyUNO_cmp` compares wrapped UNO `Any`s, and the debug thread-guard proxy unwraps `_target` in `__eq__`). PyUNO wrappers, not a thread-proxy requirement. Calc shapes canvas uses it to match the active sheet to `getByIndex` (distinct wrappers). |
| `uno_index_of` | `uno_context` | Return the index of the first item matching *target* via `uno_same`, or `-1`. |
| `resolve_document_by_url` | `uno_context` | Walk desktop components; match normalized URL **or** RuntimeUID; return `(model, doc_type)` (registered scratch documents excluded). A failed `nextElement` ends the walk (the enumeration may not advance). A fetched element that then raises is skipped. LibreOffice's desktop enumeration is a finite snapshot (`OComponentAccess::createEnumeration`, `OComponentEnumeration::nextElement`), so the walk needs no limit. |
| `get_open_documents` | `document_research` | List open OfficeDocuments with name/url/uid/path/type/active/modified (untitled kept; registered scratch documents, including hidden research reads, excluded). |
| `open_document_for_read` | `document_research` | Hidden+read-only `load_scratch_document` (`_blank`, HTML files forced to `HTML (StarWriter)`, URL dropped with `attachResource("", ())` so every read loads its own copy and File > Open / `document_open` cannot adopt it), or reuse an already-open component (returning an error if already open as `"unknown"`). A load that is not returned (unsupported type, or an exception after load) is closed. |
| `close_document_research_document` | `document_research` | Close via `close_scratch_document` only if this call loaded a hidden sibling (not a user-visible doc). |
| `load_pptx_as_impress_doc` | `uno_pptx_import` | Hidden+read-only `load_scratch_document` (`ReadOnly=True`) with URL dropped (`attachResource("", ())`) so the import copy takes no lock file and cannot be adopted. |
| `import_pptx_slide_to_odp` | `uno_pptx_import` | Opens a `load_scratch_document` Impress deck, imports one slide, saves ODP, and returns `(doc, page)`; closes the target on any failure and expects the caller to close it with `close_scratch_document` on success. |
| `only_open_calc_document` | `session_manager` | Return the only open Calc document (excluding registered scratch documents), or `None` when zero or several are open. |
| `document_list_open` (tool) | `document_research_tools` | Tool facade over `get_open_documents` (not a second resolver). |

`DocumentService.resolve_document_by_url` / `get_active_document` are thin wrappers (see §1.4). MCP mutation-gate keys import `normalize_doc_url` + `get_runtime_uid` from `uno_context`.

### 1.3 LibrePy-safe text / path / selection

Module: [`plugin/doc/text_helpers.py`](../../plugin/doc/text_helpers.py)

LibrePy Run Python Script, text analytics, Excel auto-open, and Writer selection offsets use this module **without** loading `document_helpers`.

| Symbol | Purpose |
|--------|---------|
| `normalize_linebreaks` | `\r\n` / `\r` → `\n` so offsets match (Windows UNO/clipboard). |
| `anchors_paragraph_objects` | True when a paragraph anchors any `AT_PARAGRAPH` object (frame, picture, shape, or embedded object) via `SwXParagraph::createContentEnumeration` (`CollectFrameAtNode(..., false)`). |
| `DeletionState` | Carries `in_delete` across consecutive paragraphs of one `XText` (`visible_portions` / `get_string_without_tracked_deletions`). Redline markers exist only in start/end paragraphs (`lcl_FillRedlineArray`), so middle paragraphs and struck tables need the shared state. `saw_delete` records that a Delete marker was read. `visible_portions` resets `para_live`, `para_opens`, and `para_frame` per paragraph, and `lead_live` records whether the paragraph where an open deletion starts has visible content before it; `strikes_paragraph(para, opened)` returns True when a pending deletion leaves nothing visible of *para*. |
| `TrackedDeletions` / `redline_bounds` / `bounds_cover` | Reads a Writer document's pending `Delete` redlines once (`redline_bounds` resolves a table `RedlineStart` via `getAnchor()`); share per request, rebuild after an edit or export. `state_at(text_range)` seeds `DeletionState` at the start of a range, paragraph, cursor, or table (seeding from a leading table's anchor when present); `bounds_cover(bounds, text_range)` is true when one change of any type spans the whole range; `overlaps(text_range)` is true when a pending Delete redline strikes part of *text_range*; `visible_text(text_range)` reads visible text of a whole `XText` or any range inside one (own-text cursor for cell hits, lead-drop for astral prefixes, and enumeration fallback across table edges); `text_of(text_range)` returns line-normalized `getString()` unless `overlaps(text_range)`, then `visible_text(text_range)`; `keeps_frame(portion)` is true when a Frame portion holds an object Accept All keeps; `crossing_matches(pattern)` yields ranges where *pattern* matches visible text on both sides of a pending deletion in one paragraph. Every bound is compared because a body deletion also strikes table cells, which are other `XText`s (`SwXText::CheckForOwnMember`), so bounds cannot be grouped by text. |
| `paragraph_cursor` | Create a text cursor spanning the whole paragraph that holds the start of *position*. |
| `enumerable_range` / `is_whole_text` | One owner for "enumerate the paragraphs and tables a range covers", used by every paragraph-reading site. Whole Writer texts (`com.sun.star.text.Text` — body, header, footer, frame, note — and `com.sun.star.text.CellProperties` — `SwXCell`) come back unchanged because a cursor over a body/header/footer starts after any leading table (`SwXBodyText::CreateTextCursor`, `SwXHeadFootText::CreateTextCursor`, `unotext.cxx`) and a cursor over a cell starting with a text section stops at the section's end (`SwXTextCursor::gotoEnd`, `unoobj.cxx`). Any other range is cloned on its own text (`clone_text_range`) so a table-cell search hit yields its paragraphs instead of the outer table (`SwXTextCursor::createEnumeration`, `unoobj.cxx`; `SwXCell::createXTextCursorByRangeImpl`, `unotbl.cxx`) and an `SwXParagraph` yields itself instead of its portions. |
| `visible_range_text` | Convenience wrapper for a single read: `TrackedDeletions(doc).visible_text(text_range)` (any range or whole `XText` of *doc*, table-edge-safe, astral-safe, and search-hit-safe). |
| `iter_xtext_paragraphs` / `iter_table_paragraphs` | Lazy `(para, state)` paragraph walks across an `XText` and its tables (including nested tables). Skips tables reached inside `state.in_delete`; each live cell gets a fresh `DeletionState()`. |
| `get_string_without_tracked_deletions` | Skip redline Delete portions (accepts optional `state: DeletionState` for multi-paragraph walks). `visible_portions` also accepts optional `deletions: TrackedDeletions` to yield a Frame inside a deletion whose object Accept All keeps. Flattens `ContentControl`, `InContentMetadata`, and `MetadataField` container portions via `iter_portions` so text and redlines inside controls and metadata fields are read and counted. A paragraph concatenates visible portions without a mid-`\n` (an unenumerable paragraph returns `""` and resets `state.in_delete` rather than falling back to `getString()`); a document or multi-para range still joins with `\n` (keeping deleted paragraph breaks, so a wholly struck paragraph keeps its slot as an empty line and offsets count that slot) and descends into table cells (nested included) unless the table is inside an open deletion. Shares `visible_portions` with the `html_export._visible_portions` paint walk used by range copy (paint aborts on portion-enum failure to avoid offset drift; the helper continues). Draw shapes (`com.sun.star.drawing.Shape`, also `shape.getText()`, including Writer shapes with an attached text box) return `getString()`; editeng has no redlines and discarded editeng proxies corrupt the heap over URP. |
| `iter_portions` | Yield `(portion, type)` from a paragraph portion enumeration, flattening `ContentControl`, `InContentMetadata`, and `MetadataField`, and yielding `(None, None)` / `(portion, None)` for unreadable portions. |
| `paragraph_deletion_flags` | Returns `list[bool]` for a text enumeration indicating whether each element starts inside a tracked deletion, seeded at the first element (all `False` without portion walks when the document has no redlines). |
| `normalize_file_url` | Repair `file:/path` → `file:///path` (legacy `urljoin`). Shared with research. |
| `get_document_path` | `file:` URL → repair then `uno.fileUrlToSystemPath`; `None` if untitled / non-file. |
| `live_paragraph_text` | Visible text of a paragraph (LF-normalized), or `None` when a tracked deletion strikes all of it. Always reads via `get_string_without_tracked_deletions` (an unenumerable paragraph returns `""`); returns `None` when it starts inside a deletion or has raw text, blank visible text, and a `Delete` marker. |
| `get_selection_text` | Selected string for Writer (tracked deletions hidden; `None` when selection is not text) / Calc / Draw; `None` if empty. |
| `build_heading_tree` | Outline tree (`HeadingTreeNode`) skipping tracked-deleted heading text (uses `paragraph_deletion_flags` and `live_paragraph_text`). A heading whose text is wholly struck is dropped from the tree and counted in `body_paragraphs` so `para_index` and block sizes stay intact (an empty live heading stays, and a live heading inside a `MetadataField` keeps its visible text with deletions hidden). Optional `chapter_number` from Chapter Numbering (`ListLabelString`, trailing `.` stripped). |
| `visible_point_in_paragraph` | Collapsed position of a visible offset in a paragraph and its paragraph-relative offset (walks portions rather than `goRight` from start; moves offsets inside non-`Text` portions such as fields or footnote numbers to the portion edge). |
| `get_document_length` | Visible Writer character length (tracked deletions hidden, paragraph breaks counted, includes table-cell text and leading/trailing tables; returns 0 for non-Writer or on error) = the space of `get_content` `document_length`, `scope='range'`, `set_selection`, and `search(return_offsets)`. When the body does not start with a table, no check-box or drop-down form field is present, every pending deletion lies in the body without covering a table, and every redline was read, one `getString()` from the body start supplies that length; a form field, a table first in the body, a deletion outside the body or across a table, or a redline the scan could not read keeps the portion walk. |
| `visible_body_range` | Cursor over visible offsets `[start, end)` in `get_content`'s `document_length` space (expanding out of a field or footnote number, raising `ToolExecutionError` for an offset in a table, returning `None` when `start` is at or past the text end). |
| `jump_view_cursor_to_page` | Move a Writer view cursor to 0-based *page*; returns `None` on hit or the page count on miss (guards `0 <= page < 0x7FFF` and compares `vc.getPage()` because `jumpToPage` clamps to the last page). |
| `read_visible_body` | Single-walk visible body text (`get_content` `document_length` space, enumerating the body directly so leading tables and trailing empty paragraphs are included), visible offsets of given UNO positions in document order (`None` outside the body or not reached), and visible offsets of wholly struck body paragraphs. |

Paragraph index helpers used by `DocumentService` live in [`plugin/doc/paragraph_search.py`](../../plugin/doc/paragraph_search.py) (`get_paragraph_ranges`, `find_paragraph_for_range`, `search_paragraph_texts`) — shared, but Writer-oriented. `get_paragraph_ranges` keeps tables in the list so indices match the text enumeration (heading trees, bookmarks, and grep count every element). `find_paragraph_for_range` compares only `com.sun.star.text.Paragraph` elements — `SwXTextTable` is not an `XTextRange` — and a point in the gap between paragraphs (a table anchor) maps to that table's slot. `find_paragraph_for_range` returns `None` when the point cannot be placed (empty body, before the first or after the last paragraph, or a compare failure); only a real hit returns `0`.

### 1.4 Chat `DocumentService`

Module: [`plugin/doc/document_helpers.py`](../../plugin/doc/document_helpers.py) — WriterAgent only.

| Symbol | Purpose |
|--------|---------|
| `get_document_context_for_chat` | `[DOCUMENT CONTENT]` assembler. Writer sends one slice when the document fits in `max_context`; head and tail, with the middle omitted, only when it is longer (those windows do not overlap). Windows and selection markers are in visible characters of one body read (`read_visible_body`). When the Writer draw page has objects, appends an `Objects (index, kind, name, anchor):` list after the text (draw-page index, kind: Chart / Formula / EmbeddedObject / Image / TextFrame / shape type, Name, and anchor, capped at 20), built with the shared `plugin.draw.tree.shape_summary_line`. Calc/Draw delegated. Draw/Impress lines show the shape Name and cut a longer summary to a prefix of `max_context` with `[... document truncated ...]` appended. Listed names are the keys for `chart_delete` / `shape_delete`. Selection markers; a caret anywhere in the body, including its start and end, gets an adjacent `[SELECTION_START][SELECTION_END]` pair, and a caret outside the body or in the omitted middle gets none. |
| `resolve_locator` | `paragraph:` is resolved here. Every other locator (`heading:`, `chapter_number:`, `bookmark:`, `heading_text:`, `section:`, `page:`, ...) goes to `TreeService.resolve_writer_locator`. A missing bookmark, or a bookmark whose anchor does not land on a paragraph, raises `ToolExecutionError` (it does not become paragraph 0). |
| `DocumentService` | Chat/MCP facade: active doc, resolve-by-url, length, chat context, page helpers, paragraph ranges. |

`DocumentService` methods that are **wrappers**, not new logic:

| Method | Delegates to |
|--------|----------------|
| `get_active_document` | `uno_context.get_active_document` |
| `resolve_document_by_url` | `uno_context.resolve_document_by_url(get_ctx(), url)` |
| `detect_doc_type` | `doc_type_family_label(get_document_type(doc))` (unknown → `"writer"`) |
| `get_document_length` | `text_helpers.get_document_length` |
| `get_paragraph_ranges` / `find_paragraph_for_range` / `resolve_locator` | `paragraph_search` / module `resolve_locator` |
| `open_doc_types` / `watch_open_doc_types` | `frozenset(open_documents_by_type())` (excluding registered scratch documents by `RuntimeUID`, including hidden research reads; user-hidden documents count) and one process-wide `GlobalEventBroadcaster` listener (`uno_listeners.install_view_doc_listener`) reporting open/unload changes (deferred past in-progress scratch loads via `run_after_scratch_loads`, which keeps all distinct pending reports in order) |

`get_page_for_paragraph` / `get_page_count` are Writer view-cursor walks via `with_view_cursor_left_body_locked` (lockControllers + clone_text_range restore; safe for nested table cells/frames). `get_page_for_paragraph` raises `ToolExecutionError` on failure rather than returning fallback 1; `get_page_count` soft-fails to 0 for tree/outline callers. `doc_key` is `uid:<RuntimeUID>` then `url:<normalized>` (same shape as MCP `_resolve_mcp_doc_key`); empty both → `"unknown"` and do not cache.

### 1.5 Type guards

Module: [`plugin/framework/doc_type.py`](../../plugin/framework/doc_type.py)

| Symbol | Purpose |
|--------|---------|
| `DocumentType` | `UNKNOWN` / `WRITER` / `CALC` / `DRAW` / `IMPRESS`. |
| `get_document_type` | First `supportsService` hit in `_SERVICE_PRIORITY` order. PresentationDocument is before DrawingDocument because Impress supports both; Draw-only stays DRAW. |
| `is_writer` / `is_calc` / `is_draw` | Enum predicates (`is_draw` includes Impress). |
| `get_document_uno_services` | Live `supportsService` set for tool filtering. |
| `uno_services_for_doc_type_label` / `uno_services_for_document` | Label → services without (or with) a live model. |
| `doc_type_label_for_enum` | Distinct lowercase label (`writer`, `calc`, `draw`, `impress`, `unknown`). |
| `doc_type_family_label` | Research / path-family label folding Impress into `draw`. |
| `doc_type_title_for_label` | Sidebar title (`impress` displays as Draw). |
| `agent_label_for_doc_type` | Writer / Calc / Draw for a doc_type label, or `None` when it names no app. |
| `agent_label` | The one sub-agent label resolver (Writer / Calc / Draw) for specialized domains: an app-naming doc_type wins, then exact UNO document service names, then a probe of the document on the main thread only, else Writer. The gateway's `agent_label_for` delegates here. |

Canonical service strings and classification metadata live in `_META`. `_SERVICE_PRIORITY` is the classification priority (`get_document_type` returns the first match). Canonical service constants (`TEXT_DOCUMENT_SERVICE`, `CALC_DOCUMENT_SERVICE`, `DRAW_DOCUMENT_SERVICE`, `IMPRESS_DOCUMENT_SERVICE`, `WEB_DOCUMENT_SERVICE`, `DOCUMENT_SERVICES`) are exported for tools, peer messaging, and visual helpers.

### 1.6 User-defined document properties

Module: [`plugin/doc/udprops.py`](../../plugin/doc/udprops.py)

| Symbol | Purpose |
|--------|---------|
| `get_document_property` | Read `UserDefinedProperties` by name (PropertyBag, not `XNameAccess`). Returns the default, without logging, when there is no model. |
| `set_document_property` | Add or set a removable string UD prop. Returns `False` when there is no model or the document has no usable `UserDefinedProperties` bag. |
| `keep_unmodified` | Context manager: snapshot `isModified()`, then restore `setModified(False)` after the body only when the document started clean. Used around session-property writes on open (Calc Python session id, chat sidebar session id/URL) and around the in-memory Save As stamp on `OnSaveAsDone`. Chat `OnSave` stamps the session URL outside this helper so the value reaches disk. |
| `remove_document_property` | Remove a UD prop. Returns `True` when it is absent afterwards (idempotent). |
| `_user_defined_property_exists` | `PropertySetInfo.hasPropertyByName` (and `hasByName` fallback). |

Used by grammar persistence, document-attached Python scripts, Calc session ids. Intentionally **not** `@main_thread_only` (notebook `XFilter.filter` runs on LO’s dispatch thread).

### 1.7 Dialog load and control accessors

Module: [`plugin/chatbot/dialogs.py`](../../plugin/chatbot/dialogs.py)

LibrePy Settings / Run Python Script / message boxes share this kit. Full how-to: [uno-dialogs.md](uno-dialogs.md). **Never** load XDL via `vnd.sun.star.script:…?location=application` (deadlocks with sidebar components).

| Symbol | Purpose |
|--------|---------|
| `load_writeragent_dialog` / `load_writeragent_dialog_detail` | Load `Dialogs/<name>.xdl` via DialogProvider (+ DP2), then `translate_dialog`. |
| `translate_dialog` | gettext walk of Label/Text/Title/HelpText. |
| `get_optional` | Control by name or `None` (missing / disposed). |
| `get_control_text` / `set_control_text` | Text via method or model. |
| `is_checkbox_control` / `get_checkbox_state` / `set_checkbox_state` | Checkbox State quirks. |
| `set_control_enabled` / `set_control_visible` | Enable/visible via method or model. |
| `add_dialog_button` / `add_dialog_label` / `add_dialog_edit` / `add_dialog_hyperlink` | Programmatic control insert. |
| `msgbox` / `msgbox_with_report` | Message boxes. |
| `copy_to_clipboard` | `SystemClipboard`. |
| `format_exception_detail` | Printable Python + UNO exception (nested Target/Context). |
| `TabListener` | Multi-page `dlg.getModel().Step` (not `tabpagecontainer`). |

### 1.8 Listener bases

Module: [`plugin/framework/uno_listeners.py`](../../plugin/framework/uno_listeners.py)

Empty defaults + `_catch_and_log` so Python exceptions do not leak into the C++ bridge.

| Class | UNO interface |
|-------|----------------|
| `BaseListener` | `XEventListener` (`disposing`) |
| `BaseActionListener` | `XActionListener` |
| `BaseItemListener` | `XItemListener` |
| `BaseTextListener` | `XTextListener` |
| `BaseKeyListener` | `XKeyListener` |
| `BaseKeyHandler` | `XKeyHandler` |
| `BaseWindowListener` | `XWindowListener` |
| `BaseTopWindowListener` | `XTopWindowListener` |
| `BaseContainerListener` | `XContainerListener` |
| `BaseDocumentEventListener` | `XDocumentEventListener` |
| `BaseActivationEventListener` | Calc `XActivationEventListener` |
| `BaseMouseListener` | `XMouseListener` |
| `BaseFocusListener` | `XFocusListener` |
| `BaseMouseClickHandler` | `XMouseClickHandler` |
| `BaseModifyListener` | `XModifyListener` |
| `BaseTerminateListener` | `XTerminateListener` |
| `BaseStatusListener` | `XStatusListener` |

`query_dispatch_state(uno_ctx, frame, command)` returns the synchronous `FeatureStateEvent` for a `.uno:` command, or `None` when parse or dispatch fails.

Dummy parents when PyUNO is absent (unit tests). Subclass overrides of UNO callbacks are wrapped by scanning base methods marked `_CATCH_LOGGED_ATTR`. There is no hand-maintained callback name list. New listeners should subclass these, not raw `unohelper.Base`.

### 1.9 Visual property helpers

Module: [`plugin/doc/visual_helpers.py`](../../plugin/doc/visual_helpers.py)

Shared across Writer / Calc / Draw / Impress image and shape tools. **Not** insertion/gallery (that is `plugin/writer/images/image_tools.py`).

| Symbol | Purpose |
|--------|---------|
| `get_visual_doc_type` | Label for image/shape helpers; WebDocument first, else `doc_type` (unknown → `"writer"`). |
| `has_uno_property` / `safe_set_property` / `safe_get_property` | PropertySetInfo probes (never `hasattr` on UNO attrs). |
| `safe_try_method` | Call a method if present; log and continue. |
| `parse_color_to_uno_int` | Moved to [`plugin/framework/color.py`](../../plugin/framework/color.py): hex / name / `rgb()` / int / tuple → 24-bit UNO RGB. |
| `apply_character_properties` | Batch Char* on a shape/cell/style. Italic sets `CharPosture` to `FontSlant.ITALIC` (IDL value 2). Integer 1 is `OBLIQUE`. |
| `mm_to_unit` / `mm_to_units` / `px_to_units` / `units_to_px` / `graphic_pixel_size` | 1/100 mm ↔ 96-DPI px (`UNITS_PER_INCH` / `PX_PER_INCH`, rounded both ways). |
| `px_to_display_units` / `GENERATED_IMAGE_MAX_DISPLAY_MM` | Px → 1/100 mm, then cap longer edge at 135mm (generate resolution ≠ page size). |
| `is_graphic_object` / `selected_graphic_object` / `graphic_objects_in_selection` | Graphic detection and selection. A selected Writer header, footer, or repeated-heading layout copy is mapped to its master (`writer_layout_master`) so export can read `Graphic`, and `graphic_objects_in_selection` lists each underlying object once (`uno_same`). |
| `list_graphic_objects` / `get_graphic_object_by_name` / `find_image` / `no_image_selected_error` / `graphic_from_object` | Name lookup across Writer text + Draw pages (skipping Writer header/footer/repeated-heading layout copies), and shared vision image resolution. |
| `get_active_draw_page` / `draw_page_for_insert` / `position_on_draw_page` / `remove_graphic_from_draw_pages` | Draw/Impress page and position helpers. |
| `SHAPE_TOOL_UNO_SERVICES` | Union of Writer/Calc/Draw/Impress services for shared tool names. |

Visual helpers read UNO through method spellings only, because PyUNO serves `getX()` and the pseudo-property `X` from the same Invocation; `remove_graphic_from_draw_pages` matches the shape to remove with `==`, which is UNO identity for PyUNO wrappers.

`mm_to_unit` / `mm_to_units` round to the nearest 1/100 mm (`int(round(mm * 100))`); they used to truncate with `int(mm) * 100`, so 12.7 mm became 12 mm. `px_to_units`, `units_to_px`, and `graphic_pixel_size` share `UNITS_PER_INCH = 2540` / `PX_PER_INCH = 96` and round in both directions, so a px → unit → px round trip is stable (it used to lose 1 px: `units_to_px(px_to_units(10))` was 9). `has_uno_property`, `safe_set_property`, `safe_try_method`, `graphic_from_object`, and `graphic_objects_in_selection` raise `DocumentDisposedError` for a closed document and keep their `False` / `None` / `[]` result for ordinary UNO failures; `selected_graphic_object` stays a probe that returns `None`.

`image_tools.get_type_doc`, `_has_uno_property`, `_safe_set_property`, `_selection_graphic_object` are **already** one-line delegates into this module.

### 1.10 UNO error wrappers

Module: [`plugin/framework/errors.py`](../../plugin/framework/errors.py) — UNO-related subset only. Policy: [exception-policy.md](exception-policy.md).

| Symbol | Purpose |
|--------|---------|
| `UnoObjectError` | Stale docs / missing properties (`UNO_OBJECT_ERROR`). |
| `DocumentDisposedError` | Disposed object (`DOCUMENT_DISPOSED`). |
| `is_disposal` | True only for `DisposedException` / `DocumentDisposedError`. |
| `suppress_disposed` | UI lifecycle: swallow disposal (and optionally other `Exception`s). `KeyboardInterrupt`, `SystemExit`, and `GeneratorExit` propagate. |
| `resolve_exception_message` | Prefer UNO `.Message` over empty `str(exc)`. |
| `uno_read` | Return `fn()`, or *default* when it raises an ordinary `Exception`; re-raise only real disposal. |
| `uno_call` | Call a zero-argument UNO method; wrap failures in `UnoObjectError` / `DocumentDisposedError`. |
| `best_effort` | Return `fn()`, or *default* after a DEBUG log; swallows every `Exception`, disposal included. |
| `best_effort_unless_disposed` | Run `fn()`, re-raising disposal unchanged and logging any other `Exception` at DEBUG with the traceback. |
| `reraise_if_disposed` | Re-raise `DisposedException` or `DocumentDisposedError` (existing `DocumentDisposedError` unchanged). |

`dialogs.format_exception_detail` is the **printable nested** formatter; `errors.format_error_payload` is the **JSON tool-error** formatter. Different jobs.

---

## 2. File / path / URL handling

Four URL worlds in this repo. They must not share one helper.

| World | Typical scheme | Home | Callers should |
|-------|----------------|------|----------------|
| Document identity | `file:` / empty / RuntimeUID | `uno_context`, `text_helpers`, `document_research` | Share **document** helpers; not HTTP. |
| HTTP / LLM endpoints | `https:` | `url_utils` | Stay separate. |
| Extension / XDL / icons | `vnd.sun.star.extension:` or `file:` package location | `uno_context.get_extension_url` | Stay on package-info helpers. |
| Dispatch / factory | `org.extension.*:`, `private:factory/`, `private:resource/` | `url_utils` (`matches_extension_dispatch_url`, `dispatch_command_from_url`), `main._command_from_dispatch_url`, local loaders | Both products use `matches_extension_dispatch_url` and `dispatch_command_from_url`. WriterAgent appends `URL.Query` only in `main._command_from_dispatch_url`. `private:factory` and `private:resource` stay local. |

### 2.1 Path ↔ `file:` URL conversion

There is **no** single shared converter. Live implementations:

| Helper | Module | Direction | Mechanism |
|--------|--------|-----------|-----------|
| `path_to_file_url` | `url_utils` (filesystem / document `file:` section) | path → URL | `Path(abspath).as_uri()` (forces `file:///` on POSIX). **Landed.** UNO-free; used by `document_research`, `embeddings_fs`, and `format`. |
| `_to_file_url` | `writer/specialized/mail_merge.py` | path or URL → URL | Prefer `uno.systemPathToFileUrl`; fallback `path_to_file_url()`. |
| `_file_url_for_path` | `writer/images/image_tools.py` | path → URL | `uno.systemPathToFileUrl(abspath)`. |
| `_file_url` | `writer/math/math_mml_convert.py` | path → URL | `uno.systemPathToFileUrl(abspath)`. |
| (inline) | `styles.py`, `get_image.py`, `duckdb_tools.py`, `calc/python/image_egress.py`, `librepy/sidebar_menus.py` | path → URL | Raw `uno.systemPathToFileUrl`. |
| `normalize_file_url` | `url_utils` | URL repair | `file:/path` → `file:///path`. Shared by `get_document_path` and research. **Landed.** |
| `get_document_path` | `text_helpers` | URL → path | Repair then `file://` prefix; `uno.fileUrlToSystemPath`. |
| `system_path_from_url` | `document_research` | URL → path | Accepts `file:`; uses shared `normalize_file_url`; then `fileUrlToSystemPath` + `abspath`. `resolve_path_or_name` uses this so a `file:` URL (including ones from `research_list_nearby_files` / `document_list_open`) is an absolute path, not a listing filter. |
| `get_extension_path` | `uno_context` | URL → path | `file://` → `fileUrlToSystemPath`; else returns the URL string (`vnd.sun.star.extension://…`). |
| `path_from_file_url` | `framework/url_utils.py` | URL → path | **stdlib only** (`urlparse`/`unquote`); Windows drive + UNC. Used by `scripting/sandbox.py` and `notebook/writer_importer.py`. |

**Why two conversion styles exist**

- `urljoin("file:", path)` produced `file:/home/...` (two slashes). `loadComponentFromURL` needs `file:///home/...`. `Path.as_uri()` is the documented fix (`url_utils.path_to_file_url`, tests in `tests/framework/test_url_utils.py` and `tests/doc/test_document_research.py`).
- `uno.systemPathToFileUrl` / `fileUrlToSystemPath` are OS-correct **when UNO is available on the main thread**.
- Sandbox and notebook import fallback (via `url_utils.path_from_file_url`) **must not** call UNO (off-main / stdlib-only, with explicit Windows drive/UNC branches).

**Should callers share one helper?**

| Cluster | Share? |
|---------|--------|
| `Path.as_uri()` sites (`document_research`, `embeddings_fs`, `format`) | **Landed** as `url_utils.path_to_file_url` (filesystem section). Same stdlib, no UNO, no `@deal`. |
| `uno.systemPathToFileUrl` at GraphicProvider / `loadComponentFromURL` image/math sites | Optional later; behavior matches `Path.as_uri()` on POSIX. Leave until a Windows mismatch is proven. |
| `get_document_path` vs `system_path_from_url` | **Landed the `file:/` repair** on `get_document_path` via shared `url_utils.normalize_file_url`. Research still adds `abspath`. |
| `url_utils.path_from_file_url` stdlib parser | **Landed** (`url_utils.path_from_file_url`, no UNO, Windows UNC/drive, off-main); single stdlib parser, no other copy. |
| `mail_merge._to_file_url` | Domain helper; can call a shared path→URL once one exists. |

### 2.2 Document-URL identity (trailing slash, `file:/` vs `file:///`)

| Helper | What it normalizes | What it does **not** |
|--------|--------------------|----------------------|
| `uno_context.normalize_doc_url` | strip; drop trailing `/` | Does not repair `file:/` vs `file:///`. |
| `document_scripts_identity` | imports `normalize_doc_url` | URL-only; empty if untitled. |
| `url_utils.normalize_file_url` | `file:/path` → `file:///path` | Does not strip trailing slash. |
| `url_utils.path_from_file_url` | `file:/` → `file://` + rest | Then stdlib parse (no UNO, off-main). |

`resolve_document_by_url` compares `_doc_identity_url(model.getURL())` to `_doc_identity_url(url)`, which repairs `file:/` to `file:///` and unifies `file:` percent-encoding before `normalize_doc_url`. When no URL or uid matches, it compares device and inode of the request's file with each open document's file (`_file_stat`), so symlinks, hard links, and letter-case variants match the open document while an exact URL or uid match wins. `open_document_for_read` **does** run `normalize_file_url` before resolve. `get_document_path` now repairs before `fileUrlToSystemPath`.

Tests: `tests/doc/test_document.py` (`normalize_doc_url` trailing slash), `tests/doc/test_text_helpers.py` (`file:/` repair + `get_document_path`), `tests/framework/test_uno_context.py` (same-file matching).

### 2.3 Untitled / empty URL / RuntimeUID

Untitled documents have `getURL() == ""`. Identity then **must** use RuntimeUID.

| Helper | Untitled behavior |
|--------|-------------------|
| `get_runtime_uid` | Returns uid string or `""`. Accepts only `str`/`int` (mocks cannot fake it). |
| `resolve_document_by_url` | `url` argument may be a RuntimeUID; matches unsaved docs. |
| `get_open_documents` | Keeps untitled rows (`url=""`, `path=""`, `name="Untitled"`, `uid=…`). Never drops them on type-lookup failure. |
| `get_document_path` | Returns `None` (not a `file:` URL after repair). |
| `document_scripts_identity` | Empty string for untitled (URL-only; **no** uid). |
| MCP `_resolve_mcp_doc_key` | Prefers `uid:<RuntimeUID>`; else `url:<normalized>`; else active-document sentinel. Survives Save As. |
| `DocumentService.doc_key` | Prefers `uid:<RuntimeUID>`; else `url:<normalized>`; else `"unknown"` (do not cache). Survives Save As. Modify + `OnUnload` emit `document:cache_invalidated`. |
| `_is_same_document` | Compares RuntimeUID first (guard proxies break `==`). |

`plugin/framework/tool.py` documents `document_url` as “URL or RuntimeUID from `document_list_open`”.

Other RuntimeUID users (domain, not shared utilities): notebook controls, review toolbar, grammar persistence, formula locator cache, Calc workbook lifecycle (`WorkbookState.for_doc` and the `py:` key in `ensure_python_session_cleared_on_unload`), and the Calc workbook lifecycle (`WorkbookState.for_doc`) call `get_runtime_uid` rather than `getPropertyValue("RuntimeUID")` alone. Code should call `get_runtime_uid`, not `getattr(doc, "RuntimeUID", None)`.

### 2.4 PathSettings / work-directory vs config user-profile paths

Three **different** PathSettings properties; do not collapse the meanings.

| Call site | Lookup | Property | Meaning |
|-----------|--------|----------|---------|
| `document_research.path_settings_from_ctx` + `get_work_directory` | singleton `thePathSettings`, else create `PathSettings` | `Work` | LibreOffice “My Documents”; listing root when the active doc is unsaved. |
| `config._resolve_config_path_from_ctx` | create `PathSettings` | `UserConfig` | Directory for `writeragent.json`. |
| `image_tools.add_image_to_gallery` | singleton `thePathSettings` | `Storage_writable` | Gallery theme files. |

`document_research` also expands `$(home)` via `thePathSubstitution` (`_substitute_lo_path_variables`) and requires the result to be an existing directory (`resolve_lo_directory_path`). Config and gallery do not substitute variables.

`resolve_listing_directory`: active doc parent (`get_document_directory` → `get_document_path`) else `get_work_directory`.

**Share lookup, not meaning.** `path_settings_from_ctx` exists in `document_research.py` (also used by `draw/designs.py`); `Work` vs `UserConfig` vs `Storage_writable` stay separate.

### 2.5 HTTP / API URL helpers vs document URLs

[`plugin/framework/url_utils.py`](../../plugin/framework/url_utils.py) is primarily an HTTP / dispatch module. One stdlib filesystem helper lives in a **separate** section.

| Symbol | Purpose |
|--------|---------|
| `normalize_endpoint_url` / `get_api_version_suffix` | Strip/restore `/v1`, Open WebUI `/api`, Z.ai `/api/paas/v4`, Gemini `/v1beta/openai`. |
| `get_url_hostname` / `get_url_domain` / `get_url_path` / `get_url_query_dict` / `get_url_path_and_query` | Safe `urllib.parse` for HTTP endpoints. |
| `is_http_url` | Case-insensitive `http://` / `https://` scheme check (`TypeGuard[str]`). |
| `is_pdf_url` | HTTP path ends with `.pdf`. |
| `matches_extension_dispatch_url` / `dispatch_command_from_url` | LibreOffice **dispatch** URLs (`org.extension.librepy:` and `org.extension.writeragent:`), not `file:`. |
| `path_to_file_url` | Filesystem path → document `file:` URL (`Path.as_uri()`). No `@deal`. |

Do not fold document identity or PathSettings into the HTTP helpers. Tests: `tests/framework/test_url_utils.py`.

### 2.6 Extension and dispatch URLs

**Extension / package**

- `get_extension_url` → `PackageInformationProvider.getPackageLocation(id)` or `vnd.sun.star.extension://<id>`.
- Dialogs: `base + "/Dialogs/" + name + ".xdl"` (file URL when the OXT is unpacked; vnd URL as fallback).
- Icons (`menu_icon_dpi.py`): `load_menu_graphic` is the one loader — a stock URL (`private:graphicrepository/...`) goes straight to `queryGraphic`; an asset filename tries the vnd URL (`menu_icon_asset_url`), then `systemPathToFileUrl` on disk (vnd `queryGraphic` throws in a fresh test-runner profile). Settings, Search, LaTeX, and the sidebar TTS checkbox (`chk_voice`, `STOCK_ICON_PLAY` → `avmedia/res/av02049.png`; its accessible name is set on the peer because a checkbox does not fall back to its tooltip, and `ChatPanelDialog.xdl` sets `dlg:valign="center"` so `Button::ImplDrawAlignedImage` in `vcl/source/control/button.cxx` centers the graphic vertically with the checkbox square instead of pinning it to the top edge, while `PanelResizeListener._capture_snapshot` grows `chk_voice` to at least `max(getMinimumSize().Height, Graphic.SizePixel.Height + 2)` because `CheckBox::CalcMinimumSize` in `vcl/source/control/button.cxx` ignores the graphic and macOS maps 12 AppFont to 14 px) use stock icons (`Image::Image(XGraphic)` in `vcl/source/image/Image.cxx` keeps the stock origin, and `ImplImage::getBitmapForHiDPI` in `vcl/source/image/ImplImage.cxx` reloads them at the drawing scale and active dark/light icon theme); brand marks (`python`, `python_cell`, `running`, `stopped`) stay PNG. The PNG ladder is `16/24/32/40` picked by LibreOffice's `CountDPIScaleFactor` DPI buckets (`vcl/source/window/window.cxx`); `resolve_menu_icon_pixel_size` returns 16 on macOS without probing because VCL on Mac draws URL-loaded images at bitmap size in points and CoreGraphics applies the Retina backing scale (issue 3710). The MCP status icon in the menubar has a 16 px ImageManager ceiling (`implts_checkAndScaleGraphic` in `framework/source/uiconfiguration/imagemanagerimpl.cxx`, `FillMenuImages` → `GetImageForCommand` default `ImageType::Small` in `framework/source/uielement/menubarmanager.cxx` / `include/vcl/commandinfoprovider.hxx`), so it is smaller than LibreOffice's own icons at ≥150% on Windows/Qt; this is accepted. Settings, Search, and LaTeX menubar icons come from `STOCK_ACTION_ICONS`, which `MenuIcons.apply` writes into the module ImageManagers: `Addons.xcu` cannot name a stock icon (`AddonsOptions_Impl::ReadImageFromURL` in `framework/source/fwe/classes/addonsoptions.cxx` opens it through UCB and returns a plain bitmap), and `MenuBarManager::FillMenuImages` asks `GetImageForCommand` (ImageManager) before `AddonsOptions`. At 100% the stamped image keeps its stock origin through `insertImages`/`getImages` (`Image::Image(XGraphic)`, `Graphic::Graphic(const Image&)` in `vcl/source/gdi/graph.cxx`) and follows the active theme and scale; above 100%, `ImageRequestParameters::scalePercentage` (`vcl/source/image/ImplImageTree.cxx`) loads it at the device scale and `implts_checkAndScaleGraphic` shrinks it to a 16 px bitmap of the theme active at startup (the same 16 px limit as the MCP icon). The Python icons keep `Addons.xcu` 32 px PNGs, rescaled to 16 × the scale bucket by `AddonsOptions::ScaleImage` (`framework/source/fwe/classes/addonsoptions.cxx`). The Extension Manager icon (`assets/extension_icon.png`) is 94×84 (47:42) so `dp_gui_extlistbox.cxx` `DrawRow` scales it without distortion. Sidebar deck icons ship as 24 px PNGs in `Sidebar.xcu` (the macOS 24-point slot); off macOS `apply_deck_icons` writes the 24/32/48 px asset for the `CountDPIScaleFactor` bucket (100 % → the shipped default 24, 150 % → 32, 200 % and 250 % → 48) into the user-layer `DeckList` when a chat or Python panel is built, read once per window by `ResourceManager::ReadDeckList` (earlier windows show 24), because the stock deck canvas is 24 × bucket (`ImplImage::getBitmapForHiDPI` in `vcl/source/image/ImplImage.cxx`). Deck icons stay PNG: an SVG IconURL is turned into a bitmap at the screen DPI (`vectorgraphicdata.cxx` `convertPrimitive2DSequenceToBitmap`, macOS DPI from `AquaSalGraphics::initResolution`), so it is about 27–33 px on a Mac and gains no HiDPI sharpness (`ImplImage::getBitmapForHiDPI` covers stock and metafile images only). `assets/writeragent_logo.svg` is the source for `logo_24.png`, `writeragent_32.png`, `writeragent_48.png`, and `extension_icon.png`.

**Dispatch (menu / protocol handler)**

| Product | Protocol | Parser |
|---------|----------|--------|
| LibrePy | `org.extension.librepy:` | `url_utils.matches_extension_dispatch_url` / `dispatch_command_from_url` (`main_core.py`) |
| WriterAgent | `org.extension.writeragent:` | `url_utils.matches_extension_dispatch_url` / `dispatch_command_from_url` via `main._command_from_dispatch_url` (`main.py`) |
| Review context menu | `org.extension.writeragent:writer.accept_change` etc. | `change_context_menu.py` |

LibrePy and WriterAgent both use those helpers (`main_core.py` and `main.py`). WriterAgent `Query` joining stays in `main.py` because of `chatbot.debug_sidebar`.

**Forbidden:** `vnd.sun.star.script:…?location=application` for sidebar/XDL (deadlock). Documented in `dialogs.py` and [uno-dialogs.md](uno-dialogs.md).

### 2.7 Non-file schemes actually used

| Scheme / URL | Where | Share a helper? |
|--------------|-------|-----------------|
| `file:` / `file:///` | Documents, XDL, images, config | Document/path cluster only. |
| `vnd.sun.star.extension://<id>` | Package URL fallback | `get_extension_url` already. |
| `org.extension.librepy:` / `org.extension.writeragent:` | Menu dispatch | Product protocol handlers. |
| `private:factory/swriter` | Hidden Writer for HTML import/export, rich-text paste, Calc rich HTML | **Shared (`new_blank_writer`).** Product sites use `new_blank_writer` (`_blank`, `Hidden=True`, `clear_writer_body`); Calc rich HTML uses `load_scratch_document(..., normal_view=True)` directly so a non-emptiable template is left open rather than closed. |
| `private:factory/scalc` | Excel auto-open comment (OnNew vs OnLoadFinished) | Domain. |
| `private:factory/simpress` | PPT-Master import | Domain (loaded via `load_scratch_document`). |
| `private:factory/smath` | Math embed (`math_mml_export._MATH_FACTORY_URL`) | Domain. |
| `private:resource/toolbar/addon_org.extension.writeragent.toolbar` | Review toolbar | Domain. |
| `https:` / `http:` | LLM endpoints; notebook remote images | `url_utils` vs importer fetch — not document URLs. |

No other UNO URL schemes showed up in `plugin/` production code in this inventory (`smb:`, `ftp:`, `vnd.sun.star.expand:` are unused).

### 2.8 Windows vs POSIX (only where the code diverges)

Most converters rely on UNO or `Path.as_uri()` and have **no** extra Windows branch.

Explicit POSIX/Windows splits that exist today:

- `url_utils.path_from_file_url`: `os.name == "nt"` drive-letter (`/C:` → `C:\`) and UNC (`file://server/share`).
- `text_helpers.normalize_linebreaks`: comments Windows `\r\n` from UNO/clipboard.
- Tests name the POSIX `file:///` requirement (`test_path_to_file_url_uses_three_slashes_on_unix`).

Do not invent a Windows file-URL helper until a live `systemPathToFileUrl` vs `Path.as_uri()` mismatch is measured on Windows.

---

## 3. Duplication, overlap, and split-boundary issues

Classification: **intentional split** (keep) / **accidental copy** (unify later) / **thin wrapper** (fine).

### 3.1 Accidental copies (same algorithm, two homes)

| Pair | What’s duplicated | Notes |
|------|-------------------|-------|
| `uno_context.normalize_doc_url` vs `document_scripts._normalize_doc_url` | Trailing-slash strip | **Landed.** Script identity imports `normalize_doc_url`; the document_scripts copy is gone. |
| `document_research._path_to_file_url` vs `embeddings_fs.path_to_file_url` vs `format._file_url` | `Path(abspath).as_uri()` | **Landed.** Shared `url_utils.path_to_file_url` (filesystem section). Old copies deleted; no aliases. |
| `url_utils.normalize_file_url` vs `path_from_file_url` | `file:/` → `file://` + rest | **Landed for UNO callers** (`get_document_path` + research). Off-main/stdlib callers use `url_utils.path_from_file_url` (single stdlib parser, no other copy). |
| Desktop component walks | `resolve_document_by_url`, `open_documents`, `get_open_documents`, `_collect_open_file_urls` | All walk open models through `uno_context.iter_open_models` (with `propagate_enum_errors=True` for `get_open_documents`). `iter_open_models` skips broken elements per-component (including leftover HTML-paste Writers raising PyUNO traceback-conversion, GHA 34593327841) without aborting the listing, falls back to top-level `desktop.getFrames()` when a closing frame makes enumeration raise a disposal, and `get_open_documents` wraps each yielded model with `guard_uno`. |

### 3.2 Intentional splits (do not collapse)

| Split | Why it is intentional |
|-------|------------------------|
| `text_helpers` / `doc_type` / `udprops` vs `document_helpers` | LibrePy import graph. Chat context / `SheetAnalyzer` must not load in LibrePy. |
| `url_utils` HTTP helpers vs document `file:` identity | Different schemes and `@deal` contracts. The one exception is stdlib `path_to_file_url` in the filesystem section. |
| `visual_helpers` vs `doc_type` | Visual adds `WebDocument` (checked first) and unknown→`"writer"`; research uses `doc_type_family_label`. |
| `visual_helpers` vs `image_tools` | Lookup/properties vs insert/gallery/GraphicProvider. Wrappers already delegate. |
| `get_document_from_frame` vs `get_active_document` | Sidebar must bind the **frame’s** document, not Desktop current (wrong-doc bug). |
| `url_utils.path_from_file_url` URL→path vs UNO converters | Off-main, no PyUNO, Windows drive/UNC. |
| `uno_read` vs `uno_call` | `uno_read` returns default on non-disposal Exception; `uno_call` wraps non-disposal failures as `UnoObjectError`. |
| LibrePy vs WriterAgent dispatch parsers | Two OXT protocol ids. |
| PathSettings `Work` vs `UserConfig` vs `Storage_writable` | Different directories. |

### 3.3 Thin wrappers (leave; don’t add more layers)

| Wrapper | Target |
|---------|--------|
| `DocumentService.get_active_document` / `resolve_document_by_url` / `is_*` | `uno_context` / `doc_type` |
| `image_tools.get_type_doc` / `_has_uno_property` / `_safe_set_property` | `visual_helpers` |
| `document_list_open` tool | `get_open_documents` |

### 3.4 Overlapping but **not** identical (document before unifying)

**Doc-type labels (three contracts)**

| Function | Impress | Unknown |
|----------|---------|---------|
| `doc_type_label_for_enum` | `"impress"` | `"unknown"` |
| `doc_type_family_label` / `resolve_document_by_url` / `get_open_documents` | `"draw"` | `"unknown"` (open-docs untitled fallback `"writer"` on success path) |
| `DocumentService.detect_doc_type` | `"draw"` | `"writer"` |
| `get_visual_doc_type` | `"impress"` | `"writer"` (+ `"web"` for WebDocument) |

Unifying `detect_doc_type` onto `doc_type_label_for_enum` would change unknown → `"unknown"` unless the `"writer"` default is preserved on purpose.

**URL → path**

`get_document_path` and `system_path_from_url` both repair `file:/` via `url_utils.normalize_file_url`. Research still applies `abspath` after conversion. Untitled / non-file URLs still return `None`.

**Active document**

| Helper | Filter |
|--------|--------|
| `get_active_document` | Whatever Desktop current is (Start Center possible). |
| MCP `_real_active_document` | OfficeDocument filter (Start Center skipped). |
| `get_document_from_frame` | Frame controller model. |

**Document identity keys**

`get_runtime_uid` (session-stable) vs `DocumentService.doc_key` (`uid:` / `url:`, same as MCP) vs `document_scripts_identity` (URL only, empty if untitled). `_is_same_document` already documents why `==` fails on guard builds.

**Property existence**

`visual_helpers.has_uno_property` vs `udprops._user_defined_property_exists`: both use `PropertySetInfo.hasPropertyByName`; udprops adds `hasByName` because `UserDefinedProperties` is a PropertyBag. Do not merge without keeping the Bag fallback.

**Desktop / GraphicProvider duplication (lower value)**

- Document click handlers use the sidebar frame's controller. They do not call `get_desktop` / `getCurrentComponent()`.
- `create_property_value` (`uno_context.py`) vs inline `PropertyValue()` / `createUnoStruct` at load sites. `open_document_for_read` already imports `create_property_value`.

**Notebook markdown images**

`writer_importer._resolve_markdown_image` resolves `file:` URLs via `_file_url_to_local_path` ([`plugin/notebook/writer_importer.py`](../../plugin/notebook/writer_importer.py)): `normalize_file_url` (`url_utils`), then `uno.fileUrlToSystemPath`, falling back on the shared stdlib `path_from_file_url` helper ([`plugin/framework/url_utils.py`](../../plugin/framework/url_utils.py)).

### 3.5 `uno_context.py` scope creep

`uno_context` keeps the UNO globals (ctx, desktop, toolkit, package URL, resolve-by-url), with VCL pumping and `focus_preserved` implemented in `vcl_pumping`. Sidebar listeners, the focus pin, and the panel live on [`FrameSession`](../../plugin/framework/frame_session.py). Do not put them back in process globals.

Each open frame has one session. Its query `focusGained`, leave-query, and page-click listeners close over that session. A control's own `disposing` forgets the Python binding and does not call `remove*`. Frame close releases this session's query, leave, and click listeners so those closures cannot keep the session alive, and does not remove the frame listener itself (that broadcaster is already walking its list). A dead control's `remove*` is ignored. Explicit panel release removes listeners only when the disposed panel is the one currently bound to that session. A late dispose of a previous sidebar on the same frame clears that control's focus pin when it is still the pin, and leaves the rebound sidebar's listeners in place. A second frame's dispose or click does not touch the first.

The session stays in the open list only when the frame-close listener attached. If that attach fails, nothing would call `dispose`, so the session is not left tracked. `dispose` itself runs only from that callback. `getController`, `addFocusListener`, `addMouseListener`, and `addMouseClickHandler` re-raise a `UNO thread violation` instead of logging it at debug and returning as if the listener were installed. Other attach failures stay a debug log. `install` runs on the main thread. The sidebar caller (`panel_wiring._install_frame_session_listeners`) lets that thread violation propagate and still logs other install failures at debug.

---

## 4. Ranked future-work recommendations

Do **not** re-merge a monolithic `uno_helpers.py`. Prefer the smallest existing home, or a tiny UNO-free module if embeddings must import it.

### Leave as-is / invariant

1. LibrePy vs `document_helpers` import split.
2. HTTP `url_utils` policy vs document identity (except the one stdlib `path_to_file_url` in the filesystem section).
3. `get_document_from_frame` for sidebars vs `get_active_document` for menus/MCP.
4. `visual_helpers` vs `image_tools` (wrappers already delegate).
5. `url_utils.path_from_file_url` (used by sandbox off-main and notebook import fallback; no UNO, Windows).
6. `private:factory/*` loaders (different factory + Hidden/`_blank` contracts).
7. LibrePy vs WriterAgent dispatch protocol parsers.
8. PathSettings property meanings (`Work` / `UserConfig` / `Storage_writable`).
9. `uno_read` vs `uno_call` (read with default vs wrap as error).

### P1 — candidate unify (small, real duplication)

1. **Delete `document_scripts._normalize_doc_url`.** **Landed.** Callers import public `uno_context.normalize_doc_url`. Tests: `tests/doc/test_document.py`, `tests/scripting/test_document_scripts.py`.
2. **UNO-free `path_to_file_url`.** **Landed** in `url_utils` filesystem / document `file:` section (not HTTP helpers, not `text_helpers`, not a new `file_urls.py`). `document_research`, `embeddings_fs`, and `format` import it; old copies deleted; no aliases. Tests: `tests/framework/test_url_utils.py`, `tests/doc/test_document_research.py`, `tests/embeddings/test_embeddings_fs.py`.
3. **Document URL→path: teach `get_document_path` the `file:/` repair.** **Landed.** Shared `url_utils.normalize_file_url`; `get_document_path` and `system_path_from_url` both use it. Off-main/stdlib callers use `url_utils.path_from_file_url`. Tests: `tests/doc/test_text_helpers.py`, `tests/doc/test_document_research.py`.

### P2 — candidate unify after documenting behavior

4. **Desktop enumeration.** Have `resolve_document_by_url` and `get_open_documents` share `_office_model_from_desktop_element` (or move that helper next to `get_desktop`). Keep match policy (URL+uid vs listing metadata) at the callers.
5. **Shared PathSettings locator** (`path_settings_from_ctx`) — **Partly landed** (research and `draw/designs.py` use it; `framework/config.py` and `writer/images/image_tools.py` still create PathSettings locally). Share lookup, not meaning (keep property names at call sites).
6. **`DocumentService.detect_doc_type`** → **Landed.** Delegates to `_doc_type.doc_type_family_label(_doc_type.get_document_type(doc))` in `plugin/doc/document_helpers.py` and maps `"unknown"` to `"writer"`.
7. **`get_active_document_for_scripts`** → **Landed.** The helper was removed. The script picker lists and writes only the document captured at launch.
8. **`_current_document_controller`** → frame controller, not another Desktop create. **Landed** as `FrameSession`: the click handler uses `frame.getController()` and does not call `getCurrentComponent()`.

### P3 — optional / low value

9. Stop adding UI to `uno_context`. **Landed:** stream-focus listeners and the pin are `FrameSession`, not process globals. `focus_preserved` moved to `vcl_pumping`, and takes the panel's Ask field explicitly.
10. GraphicProvider icon load → **Landed.** `load_menu_graphic` (`menu_icon_dpi.py`) is the single loader with stock-URL and disk fallback.
11. Point remaining `uno.systemPathToFileUrl` image/math sites at the P1 helper **after** a Windows smoke check.
12. Notebook `file://` strip fallback → **Landed.** `plugin/notebook/writer_importer.py` (`_file_url_to_local_path`) now falls back to `plugin/framework/url_utils.py` (`path_from_file_url`). Tests: `tests/notebook/test_writer_importer.py`.
13. `DocumentService.doc_key` → `get_runtime_uid` (or uid-or-url like MCP). **Landed.** Tree / proximity / FTS caches key on `uid:` / `url:`; modify and unload emit `document:cache_invalidated`. Tests: `tests/writer/test_document_helpers.py`, `tests/writer/test_tree.py`, `tests/writer/test_tree_uno.py`.
14. Promote `uno_context._normalize_doc_url` to public name when P1 lands. **Landed** as `normalize_doc_url`.

### Explicit non-goals for later refactors

- Do not catalog or “helper-ize” Writer format, Calc charts, Draw shapes, PPT-Master, or Math OLE.
- Do not rewrite [uno-dialogs.md](uno-dialogs.md) / [uno-thread-safety.md](uno-thread-safety.md).
- Do not change AGENTS.md invariants or the LibrePy import split in order to make the catalog prettier.

---

## 5. Existing tests (behavior evidence, not work to extend)

| Area | Tests |
|------|-------|
| `normalize_doc_url` | `tests/doc/test_document.py` |
| resolve by URL or RuntimeUID | `tests/doc/test_resolve_document_by_url.py` |
| `file:///` + `file:/` repair, work directory | `tests/doc/test_document_research.py` |
| `get_open_documents` untitled / Start Center | `tests/doc/test_list_open_documents.py` |
| HTTP `url_utils` + `path_to_file_url` | `tests/framework/test_url_utils.py` |
| `uno_context` getters | `tests/framework/test_uno_context.py` |
| listeners | `tests/framework/test_uno_listeners.py` |
| menu icons and DPI | `tests/framework/test_menu_icon_dpi.py`, `tests/framework/test_menu_icon_dpi_uno.py` |
| type guards | `tests/doc/test_doc_type.py` |
| text helpers | `tests/doc/test_text_helpers.py`, `tests/doc/test_linebreak.py` |
| udprops | `tests/doc/test_udprops.py` |
| visual helpers | `tests/doc/test_visual_helpers.py` |
| UNO errors | `tests/framework/test_errors.py` |
| `guard_uno` boundaries | `tests/framework/test_guard_uno_boundaries.py` |

Any P1 unify should extend the **matching** `test_*.py` for the module that becomes the new home, not add a fourth URL test file.

## Open

- `[eng S few]` Have `resolve_document_by_url` and `get_open_documents` share one desktop-element-to-model helper, keeping each caller's match policy. (§ 4. Ranked future-work recommendations)
- `[eng S few]` Make `plugin/framework/config.py` (`_resolve_config_path_from_ctx`) and `plugin/writer/images/image_tools.py` (`add_image_to_gallery`) use the shared `path_settings_from_ctx` locator (`plugin/doc/document_research.py` and `plugin/draw/designs.py` already use it). (§ 4. Ranked future-work recommendations)
- `[eng S few]` Point the remaining `uno.systemPathToFileUrl` image and math call sites at the shared `path_to_file_url` helper after a Windows smoke check. (§ 4. Ranked future-work recommendations)
- `[eng S few]` Fold `strict` and `propagate_enum_errors` into one mode if more callers need it `[3095]`.
- `[eng M many]` Hoist the remaining ~60 function-local `import uno` sites, and the `com.sun.star...` imports in `image_mark.py`, `page_png.py`, and `shapes.py`, after the stubs are in place (`FU-UNO-IMPORTS-3`).
- `[eng S many]` Replace the module-level `try: from com.sun.star… except ImportError` fallbacks with conftest stubs `[3248]`; find one owner for the optional-`uno` import block (four copies), if a way is found that is not a re-export `[3295]`.
- `[eng S few]` Avoid waiting out the 1.5 s failed-bind backoff on a UI-thread bind that needs no thread hop (`FU-SCRATCH-DOCS-7`).
- `[eng S few]` Prevent an embedded OLE Writer edited in place from binding the host document under the embedded document's id, which blocks the host's own id from binding (`FU-SCRATCH-DOCS-7`).
