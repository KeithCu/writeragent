# Rich Text Control Sidebar

**Status:** Shipped; **on by default** via `rich_text_control_sidebar` (requires LibreOffice restart after toggle).  
**Config:** Settings → **Rich Text Control Sidebar**. Uncheck for plain-text chat only.  
**Code:** [`plugin/chatbot/rich_text_control.py`](../../plugin/chatbot/rich_text_control.py), [`plugin/chatbot/rich_text_paste.py`](../../plugin/chatbot/rich_text_paste.py), [`plugin/chatbot/rich_text.py`](../../plugin/chatbot/rich_text.py), wired from [`plugin/chatbot/panel_wiring.py`](../../plugin/chatbot/panel_wiring.py).  
**Tests:** [`tests/chatbot/test_rich_text_control.py`](../../tests/chatbot/test_rich_text_control.py), [`tests/chatbot/test_rich_text_paste.py`](../../tests/chatbot/test_rich_text_paste.py), [`tests/chatbot/test_rich_text_control_uno.py`](../../tests/chatbot/test_rich_text_control_uno.py), [`tests/chatbot/test_rich_text_paste_uno.py`](../../tests/chatbot/test_rich_text_paste_uno.py).  
**Related:** [sidebar-implementation.md](sidebar-implementation.md), [../framework/streaming-and-threading.md](../framework/streaming-and-threading.md), [AGENTS.md](../../AGENTS.md)

**Audience:** Product and engineering — product behavior up front, implementation detail below.

---

## Product summary

### What users get

When **Rich Text Control Sidebar** is enabled (default), the chat transcript area uses LibreOffice’s **`RichTextControl`** (`com.sun.star.form.component.TextField` with `RichText=true`) instead of the plain multiline `dlg:textfield` named `response`. Users see:

- **Role styling:** **You:** and **Assistant:** prefixes with theme-aware colors (light/dark follow sidebar `StyleSettings`). The row color follows the bold role label, and body text that begins with the other label keeps that color.
- **Formatted assistant replies:** bold, lists, code blocks, and other HTML the model emits within the supported tag subset — rendered with LibreOffice-native character and paragraph attributes after the message completes. HTML `<table>` is flattened to tab-separated rows (RichTextControl is EditEngine; it has no table grid); the first row is bold and underlined. Table rows' tab stops and vertical padding are reset on the following paragraph so they do not leak into later rows.
- **Readable layout:** Liberation Sans 10pt, tightened list indents for the narrow sidebar, paragraph margins tuned for chat density.

When the setting is off, behavior reverts to the legacy plain-text sidebar; models are not instructed to use HTML ([`get_chat_response_format_instructions`](../../plugin/framework/prompts.py)).

### Settings and rollout

| Item | Detail |
|------|--------|
| Config key | `rich_text_control_sidebar` ([`plugin/chatbot/module.yaml`](../../plugin/chatbot/module.yaml)) |
| Default | `true` |
| Restart | Required after changing the checkbox — hot toggle is not supported |
| Decks | Same panel factory as Writer/Calc/Draw; formatted path is not Writer-document-specific |

### Streaming experience

During an assistant stream, text is appended as **plain** characters on the RichTextControl (styled with assistant body color). Chunks go through [`StreamingHTMLStripper`](../../plugin/framework/html_stripper.py) (`TurnController.stripper`, read in [`panel.py`](../../plugin/chatbot/panel.py)) so raw HTML tags are not shown mid-stream. Fallback path uses `strip_html_tags` when the stateful stripper is unset. A tag is a known HTML element whose name is followed by a delimiter — end of the tag (`<b>`, `</em>`), whitespace (`<a href="x">`, `<b >`), or a self-closing slash token (`<br/>`, `<a/>`) — a `<!` / `<?` declaration, or any self-closing tag (`<widget/>`). Angle-bracket tokens that are not tags — `List<String>`, `<https://…>`, `<user@host>`, or an element name glued to prose (`<a@b.com>`, `<b, c>`, `<em@x>`) — stay in the live stream and in the committed paint. `text_has_real_html_tag` uses that same check, so the hidden-doc paint does not treat those tokens as leftover HTML.

After **`STREAM_DONE`** / **`FINAL_DONE`**, if the final assistant message contains HTML tags (detected by `text_has_real_html_tag`), the sidebar **re-renders only the tail** of that message: it cuts from `_formatted_len`, then pastes formatted content via the hidden-Writer bridge. Earlier messages in the control keep their formatting.

Producer-side **250 ms batching** of stream chunks reduces UI stutter; see [../framework/streaming-and-threading.md](../framework/streaming-and-threading.md).

### Why RichTextControl instead of embedded Writer in the sidebar

An earlier approach hosted a **visible** embedded Writer document (`private:factory/swriter`) inside the sidebar panel via `toolkit.createWindow` + `XFrame`. That path was removed.

| Embedded Writer in panel | RichTextControl (shipped) |
|--------------------------|---------------------------|
| Nested `swriter` frame and layout manager in the sidebar | Form `TextField` peer over the existing XDL dialog |
| Auto-scroll broken in Browse/Online layout (`MakeVisible` ineffective; `screenDown` workarounds fragile) | Follow EditView caret: insert at end + `scroll_rich_to_tail` |
| Exit-time VCL parent/child teardown crashes (Signal 11) accepted as trade-off | No nested Writer frame in the panel; hidden docs are short-lived |
| Large implementation surface (lazy peer, lifecycle hooks, theme on virtual page) | Smaller footprint; HTML via off-screen Writer + paste |

Writer is still used **off-screen**: a **hidden** document imports HTML, then a direct portion copy writes formatting into the RichTextControl. Users never see a Writer frame in the sidebar, and the copy does not use the system clipboard.

---

## Shipped features

| Feature | Implementation |
|---------|----------------|
| Programmatic RichText `TextField` over `response` placeholder | `create_sidebar_rich_text_control`, `RichTextControlListener`, [`panel_wiring.py`](../../plugin/chatbot/panel_wiring.py) |
| Plain `response` / label hidden when rich control is active | `set_control_visible` in wiring callback |
| Theme-aware **You:** / **Assistant:** colors | `get_theme_colors` in [`rich_text.py`](../../plugin/chatbot/rich_text.py) |
| Chat typography (Liberation Sans 10pt, para side margins) | `CHAT_FONT_*`, `CHAT_PARA_SIDE_MARGIN`, `apply_chat_char_props`, `configure_hidden_writer_for_chat` in [`rich_text_paste.py`](../../plugin/chatbot/rich_text_paste.py) |
| Spellcheck off for hidden HTML import doc | `zxx` locale on Standard style in `configure_hidden_writer_for_chat` (`rich_text_paste.py`) |
| List indent tightening after HTML import | `_tighten_list_indent` in `append_rich_text_with_span` (`rich_text.py`) |
| Streaming plain append | `RichTextChatWidget.stream_session` via `panel.py` `_append_response` |
| Post-stream HTML rerender | `SendButtonListener.rerender_rich_text_session` → `RichTextChatWidget.rerender_last_assistant_if_html` |
| Truncate stream tail without flattening earlier formatting | `rollback_rich_insert` (cursor delete, not `model.Text = ""`) |
| Failed hidden-doc message rollback keeps earlier formatting | `render_messages_to_hidden_doc` parks `body_end_anchor` before each append and deletes only the failed span with `span_after(...).setString("")` |
| Reveal caret without stealing query focus | `reveal_rich_control_caret` passes that panel's Ask field to `focus_preserved`. Stream chunks call the frame session's `restore_focus`. |
| History reload paints `session.messages` | `RichTextChatWidget.paint_session` → `paint_message_items` |
| Resize / fill the column | [`panel_resize.py`](../../plugin/chatbot/panel_resize.py) stretches `response` / query / status / selectors to the panel margin; [`sync_rich_control_bounds`](../../plugin/chatbot/rich_text_control.py) insets `response_rich` inside that placeholder. Width negotiation is [`sidebar_column_width`](../../plugin/framework/sidebar_column.py) (fill the deck box; ignore frame-sized `getHeightForWidth` hints) |
| LLM HTML format instructions gated on config | `get_chat_response_format_instructions` → `RICH_CHAT_SIDEBAR_INSTRUCTIONS` |
| Web research / librarian share same format + finalize | `finalize_sidebar_assistant_response` in `tool_loop_actions.py` |
| Legacy `AI:` label stripped on rich path | `strip_legacy_assistant_stream_chunk`, `strip_legacy_ai_label` |
| Calc plain cell refs auto-linked | `link_plain_cell_refs` and `render_calc_cell_refs` run once per assistant row in `RichTextChatWidget._with_cell_links` (Calc panels only), so later paint/copy steps do not re-resolve sheet names: links sheet-qualified refs when the sheet exists (case-insensitive, including unquoted sheet names with apostrophes or dots), `$`-absolute refs, and `A1:B5` ranges (jumping to the first cell); leaves no-tag replies untouched; `normalize_cell_address` unquotes `%20` in HTML-imported targets and resolves unquoted apostrophe/dot sheet names from the workbook's sheet list; `render_calc_cell_refs` resolves `cell://` hrefs against those sheet names, keeps apostrophe/dot names quoted so the sidebar link regexes accept them, and re-escapes `&`/`"` in the emitted attribute |
| Calc cell link clicks | The control exposes no caret offset or XAccessibleText, so each link span is tagged with `WriterAgentCell:<address>` in its Asian font style name (`mark_cell_link_range`, never visible on ASCII text). `attach_calc_cell_link_listener` listens to the peer's `.uno:CharFontNameCJK` status, which reports the attributes at the caret the click just placed, and navigates on a plain left click (no drag, no modifier). Text inserted right after a link has the tag cleared, since EditEngine stretches it. |

---

## Architecture

### Where UI can live

```mermaid
flowchart TB
    subgraph lo_window [LibreOffice main window]
        doc_frame[Document frame]
        sidebar_deck[Sidebar deck]
    end

    subgraph in_doc [Inside document model]
        text_frame[TextFrame]
        flow_field[In-flow form field]
    end

    subgraph in_sidebar [Sidebar panel extension UI]
        xdl_dialog[ChatPanelDialog XDL]
        plain_edit[dlg:textfield response plain fallback]
        rich_control[TextField RichText=true shipped]
    end

    doc_frame --> text_frame
    doc_frame --> flow_field
    sidebar_deck --> xdl_dialog
    xdl_dialog --> plain_edit
    xdl_dialog --> rich_control
```

| Surface | Outside document? | Rich text? | WriterAgent chat |
|---------|-------------------|------------|------------------|
| `dlg:textfield` / `UnoControlEdit` | Yes | Plain `Text` | Fallback when config off |
| `TextField` + `RichText=true` | Yes (dialog model) | LO-native attributes | **Default transcript** |
| In-flow `TextField` | No | Plain | Notebook import, not sidebar |
| `TextFrame` | No | Full Writer | Not used for sidebar |
| Out-of-process pywebview | Yes (OS window) | HTML/CSS | Monaco / future rich UI |

The sidebar deck is a sibling of the document frame, not inside the document model ([Sidebar for Developers](https://wiki.openoffice.org/wiki/Sidebar_for_Developers), [sidebar-implementation.md](sidebar-implementation.md)).

### Data flow

```mermaid
flowchart LR
    subgraph sidebar [Sidebar XDL dialog]
        RTC[RichTextControl]
    end
    MSG[session.messages]
    MSG --> paint[paint_message_items]
    subgraph paste [fresh hidden Writer]
        HW[Hidden Writer]
    end
    paint --> HW
    HW --> RTC
```

`session.messages` is the transcript. Load/switch, Clear and Stop change that list, then `paint_message_items` wipes the control, re-applies creation-time theme and font defaults (`_clear_and_retheme` / `apply_rich_control_style_defaults`), builds a **new** hidden Writer from the list when HTML is present, and replaces the control, then nudges the control width by 1px (`force_rich_full_reformat`) so the EditEngine lays the refilled text out again. The hidden document stays: copy and paste read the formatted paint. It is not edited in place. A bad element does not leave tags, and a copy that fails halfway is wiped and written again as plain rows of the same list (`You:` / `Assistant:`, role color, blank line). An import whose words are a proper subset of the message is not copied. The row is written as plain text with its role label.

**Streaming:** each assistant chunk grows one open row (`_open_transcript`). `RichTextChatWidget.stream_session` does **not** repaint: it keeps the formatted prefix (everything painted before this turn), appends the turn's user row formatted, and appends assistant text as plain deltas. When a row changes in a way that is not an append (the committed message replaces the open row, think text is dropped), only the plain tail after the prefix is cut and rewritten. The open row is not a history write.

Why not repaint per batch: a wipe-and-refill about 3 times a second built 3 hidden Writer docs a second and left VCL drawing from a stale layout (blank transcript, growing gap below the last line). The greeting painted on load and Clear is kept as the first formatted row (`RichTextChatWidget._greeting`), and the Stop banner is recorded as a plain tail row, so turn 1 and the turn after Stop append instead of repainting. A full repaint still happens when the control length cannot be read or a formatted row changed.

**Stop line display:** `session_history_items` shows the stored `\n[Stopped by user]\n` assistant message as the last paragraph of the answer it stopped (its own row when Stop came before the first token). Display only: `session.messages` and the model context keep the separate message. `plain_transcript_text` iterates `session_history_items` as well, so the plain fallback shows the typed slash line (`_transcript_text`) and the merged stop line.

**Rerender path:** On stream end, `finalize_sidebar_assistant_response` calls `rerender_rich_text_session` when the turn was not stopped and was not an API error. That cuts the plain tail at the end of the formatted prefix and appends this turn's rows formatted (a full repaint when the prefix is unknown). If it does not, an unclosed tag still held by the stream stripper is appended, which records it on the list and paints. Both Stop (`close_stopped`) and a terminal API error (`_handle_stream_error`) finish the stripper before the commit, so the error row is the open-row text plus the banner and the leftover append finds an empty stripper. Stop already painted the partial answer plus `[Stopped by user]` and skips this second paint.

### RichTextControl vs HTML

- Implements **`com.sun.star.text.TextRange`** and character/paragraph properties — not a mini Writer document and not a general HTML layout engine.
- **Not** available from XDL (`dlg:textfield` has no `richtext` attribute in [dialog.dtd](https://github.com/LibreOffice/core/blob/master/xmlscript/dtd/dialog.dtd)); the control is created in Python and registered as `response_rich`.
- Supported HTML for detection and prompts is the constrained set checked by `text_has_real_html_tag` and `RICH_CHAT_SIDEBAR_INSTRUCTIONS` — not arbitrary web HTML.

---

## Comparison to alternatives

| Criterion | Plain multiline | RichTextControl (shipped) | OOP webview |
|-----------|-----------------|---------------------------|-------------|
| Sidebar placement | Config off | Dialog child + hidden Writer bridge | Separate window |
| Exit / teardown | Simple | No nested `swriter` in panel | Process boundary |
| Streaming | `.Text` append | Plain chunks + HTML rerender on done | DOM updates |
| Code blocks / complex CSS | Poor | HTML import via Writer filter | Full CSS |
| Resize | `panel_resize.py` | `sync_rich_control_bounds` | Manual positioning |
| Cost | Done | `rich_text_control.py` + `rich_text_paste.py` + `rich_text.py` | Monaco / pywebview stack |

---

## Limitations and backlog

- **Shipped (do not re-open):** Mid-stream raw HTML flash — fixed via `StreamingHTMLStripper` on the append path; see [Streaming experience](#streaming-experience). Still open below is *formatted* HTML during stream (vs plain stripped text + end-of-stream rerender), which is a different feature.
- **HTML tag detection via `text_has_real_html_tag`** — Unrecognized markup or plain-text-looking tokens that do not look like real HTML tags skip formatted rerender.
- **Form component caveat** — `RichTextControl` is designed around database forms; extension dialogs use form components without a bound DB, but edge cases on some LO builds are possible ([forum discussion](https://forum.openoffice.org/en/forum/viewtopic.php?t=92134)).
- **Calc/Draw QA** — Same wiring as Writer deck; verify formatted paste and resize on non-Writer sidebars when changing behavior.
- **Native UNO HTML paste test** — `test_rich_text_control_append_formatted_row` in `test_rich_text_control_uno.py` verifies direct copy formatting without clipboard transfer or idle pumping.

---

## Developer reference

### Entry points

| Concern | Location |
|---------|----------|
| Enable control, hide plain field | [`panel_wiring.py`](../../plugin/chatbot/panel_wiring.py) § Rich Text Control — constructs `RichTextChatWidget` |
| Send / stream / rerender | [`panel.py`](../../plugin/chatbot/panel.py) `SendButtonListener` via `rich_text_widget` |
| Session clear / history render | [`panel_factory.py`](../../plugin/chatbot/panel_factory.py) via `rich_text_widget.paint_session` |
| Resize stretch | [`panel_resize.py`](../../plugin/chatbot/panel_resize.py) (`compute_chat_panel_layout`, `last_response_rect` → `sync_rich_control_bounds`) |
| Stream finalize hook | [`tool_loop.py`](../../plugin/chatbot/tool_loop.py), [`send_handlers.py`](../../plugin/chatbot/send_handlers.py) → `finalize_sidebar_assistant_response` in [`tool_loop_actions.py`](../../plugin/chatbot/tool_loop_actions.py) |
| Config schema | [`module.yaml`](../../plugin/chatbot/module.yaml) `rich_text_control_sidebar` |

### Key APIs (`rich_text.py`)

| Export | Role |
|--------|------|
| `CHAT_FONT_*`, `CHAT_PARA_SIDE_MARGIN` | Single source of truth for sidebar chat typography |
| `apply_chat_char_props` | Set Liberation Sans / weight / height on cursor, portion, or style |
| `apply_rich_control_para_margins` | EditEngine horizontal inset and reset of table-row tab stops and vertical padding |
| `body_end_anchor` / `span_after` | Park an anchor before a hidden-doc append and select only the appended span |
| `append_rich_text_with_span` | HTML filter import + list tightening |
| `link_plain_cell_refs` | Wrap plain Calc cell refs in `cell://` anchors (HTML replies only) |
| `get_theme_colors` | Theme-aware role colors |

### Key APIs (`rich_text_control.py`)

| Function | Role |
|----------|------|
| `create_sidebar_rich_text_control` | Create `TextField` model + peer, position over placeholder |
| `RichTextControlListener` | Deferred create on `windowShown` / eager init; bounds via `PanelResizeListener.last_response_rect` |
| `RichTextChatWidget` | **Primary panel facade** — paint from `session.messages`, clear, history |
| `append_text_chunk` | Plain-text fallback rows (role color). The transcript paint does not splice with this |
| `rollback_rich_insert` | Drop a tail that a failed single-message copy left behind |
| `reveal_rich_control_caret` | Focus the control so EditView `ShowCursor` follows the view caret |
| `clear_control` | Clear transcript |
| `sync_rich_control_bounds` | Apply inset bounds from `placeholder_rect` (panel listener) or live placeholder size |

### Focus / idle

| Function | Role |
|----------|------|
| `focus_preserved(ctx, restore)` | Context manager in `vcl_pumping`. Restores the control passed in (that panel's Ask field). No process-wide pin. |
| `process_events_to_idle(ctx, rounds=1)` | Drain UI events between append / caret-reveal steps (suppressed under a drain owner or inside an outer pump; the stream relies on the slice returning to VCL for the repaint) |
| `FrameSession.restore_focus` | After stream SelectAll, `setFocus` on this frame's Ask field only while the user still wants it |
| `FrameSession.note_user_left_query` | Stop restoring this frame (Stop/Clear/other sidebar pointer, page click on this frame's controller) |
| `FrameSession.install` | Query focusGained, leave-query controls, and a click handler on `frame.getController()`. Dispose of one frame does not remove another's listeners |

### Key APIs (`rich_text_paste.py`)

| Function | Role |
|----------|------|
| `paint_message_items` | Replace the control with a paint of the message list (used for history reload) |
| `append_formatted_row` | Single message formatted copy (not the transcript source of truth) |
| `append_formatted_rows` | Turn-end tail formatted copy |
| `create_hidden_html_writer` | Short-lived hidden Writer for one paint |
| `configure_hidden_writer_for_chat` | Standard style zero margins, `zxx` locale, font names on hidden import doc |
| `render_messages_to_hidden_doc` | Fill hidden Writer from message items |
| `append_plain_transcript_row` | Write one stripped row to hidden Writer |

`session_history_items`, `fold_transcript_chunk`, `append_slash_local_message`, `OPEN_TRANSCRIPT` and `SLASH_LOCAL` live in `chat_session.py` with `ChatSession`.

The stream appends the new suffix of an open row without stripping the row again. History reload is `paint_message_items`. `append_formatted_rows` is the turn-end tail. During direct copy from the hidden document, `element_skipped` marks a partially written element, whereas a not-yet-written element is inserted as its own visible text.

Shared HTML import and theme: [`html_import.py`](../../plugin/writer/html_import.py) (`insert_html_fragment_at_cursor`), [`rich_text.py`](../../plugin/chatbot/rich_text.py) (`append_rich_text_with_span`, `get_theme_colors`, `text_has_real_html_tag`, sidebar list CSS via `_SIDEBAR_LIST_CSS`).

### Scroll behavior (follow the caret)

Python cannot scroll this control to “end of document.” UNO `insertString` / `gotoEnd` move the **model** cursor. `ShowCursor(AUTOSCROLL)` follows the **EditView caret**. `RichTextEditSource` has no view forwarder; `setSelection` never reaches EditView (`ORichTextPeer` is `VCLXWindow`, not `XTextComponent`). A ZWSP tail insert is the same UNO path and does not move a caret that sits at the start — that hack is **removed**.

**Contract:** insert at the end, then `scroll_rich_to_tail` (collapsed-selection scroll without stealing focus). Do **not** insert dummy tail text — that is the same UNO path as the real append and does not move the EditView caret. Query focus is restored from the frame session that owns the panel. Reliable pin-to-end still needs an LO peer API (`setSelection` / `ShowCursor`).

Resize: stock `layoutWindow()` always `SetVisArea(Point())`, so every `setPosSize` jumps to the top. The C++ patch keeps and clamps the old top-left (like `ImpVclMEdit::Resize`). On stock, after a real bounds change we Hidden-SelectAll (same as stream). That resticks the bottom; a mid-transcript scroll position cannot be restored without the patch.

Width at creation/sync uses `last_response_rect` (placeholder fill, inset only). Do not cap to the Clear button — that left a gutter when the panel grew.

The rerender cut is the widget’s `_formatted_len`. Rich appends from the main-thread drain loop run **inline** (`_run_rich_ui`) so `scroll_rich_to_tail` runs before the next queue item.

### Manual QA checklist

1. Fresh LO with default config: sidebar shows formatted control; plain `response` not visible.
2. Send a message: **You:** styling; assistant streams plain; after completion, HTML reply shows lists/bold/code as appropriate.
3. Toggle setting off, restart: plain multiline only; model should not receive HTML instructions.
4. Toggle on, restart: rich control returns; session history reloads with scroll at bottom.
5. Resize sidebar width: control tracks placeholder and Clear-button right edge.
6. Switch OS/LO light/dark theme: role colors and background remain readable.
7. Calc or Draw deck (if available): open sidebar, send formatted reply, resize.
8. Exit LibreOffice with an active formatted sidebar: no worse than plain path (no nested embedded Writer crash profile).



### References

- [RichTextControl API](https://www.openoffice.org/api/docs/common/ref/com/sun/star/form/component/RichTextControl.html)
- [TextField API](https://api.libreoffice.org/docs/idl/ref/servicecom_1_1sun_1_1star_1_1form_1_1component_1_1TextField.html)
- [UnoControlEdit / plain text DevGuide](https://wiki.openoffice.org/wiki/Documentation/DevGuide/GUI/Text_Field)
- [dialog.dtd — textfield attributes](https://github.com/LibreOffice/core/blob/master/xmlscript/dtd/dialog.dtd)
- [Sidebar for Developers](https://wiki.openoffice.org/wiki/Sidebar_for_Developers)
- [LibreOffice Programming — Clipboard](https://flywire.github.io/lo-p/43-Using_the_Clipboard.html)

---

## Troubleshooting

### Plain multiline `response` field still visible (RichTextControl never took over)

When init succeeds, wiring hides the plain `response` field and shows the programmatic `response_rich` RichTextControl. If you still see the plain multiline field, init never reached `on_rich_control_ready`.

Check `writeragent_debug.log` (same directory as `writeragent.json`) for `[RICH-CONTROL]` lines:

| Log pattern | Meaning |
|-------------|---------|
| `config rich_text_control_sidebar=false` | Setting off — plain sidebar is expected (restart LO after toggling). |
| `RichTextControlListener attached` but no `on_rich_control_ready` | Init stalled before control creation. |
| `phase=eager_init peer=0` | Root window had no VCL peer at wiring time — init cannot run yet. |
| `phase=eager_init peer=1` then `deferred_init result=control_ok` | Normal GNOME path: init at wiring time (sidebar deck often never fires `windowShown`). |
| `phase=window_shown peer=1` | KDE-style fallback: init from `windowShown` when eager init did not run. |
| `_append_response plain fallback while rich_text_control_sidebar enabled` | Messages go to plain field because `rich_text_widget` was never wired. |

Set `log_level` to **DEBUG** in Settings (or `writeragent.json`) if you need peer-creation attempt detail beyond the INFO lifecycle lines.

### Scroll diagnostics

Set `WRITERAGENT_RICH_SCROLL_DEBUG=1` and grep `\[RICH-SCROLL\]`:

```bash
grep '\[RICH-SCROLL\]' ~/.config/libreoffice/4/user/config/writeragent_debug.log
```

DEBUG-level `[RICH-SCROLL]` lines record caret reveal, formatted inserts, layout sync, and `on_rich_control_ready` steps. They are gated off by default, even when `log_level=DEBUG`, because resize and streaming generate many entries. Each line includes a monotonic `seq`, `phase`, optional `reason`, `text_len`, and `main=` (1 when on the UI thread). `phase=reveal_caret` means `setFocus` + idle ran (no document mutation).

**User-send pattern (healthy):** after `phase=copy_done` / `reason=copy`, expect `phase=separator` then another Hidden `scroll_rich_to_tail` (not `reason=user_trailing_break` / `phase=reveal_caret`) before `phase=user_append_done`. A `phase=reveal_caret` on the user insert is the whole-control flash.

**If scroll jumps after open/resize:** look for `phase=sync_bounds` then Hidden SelectAll (not `reason=resize` / `phase=reveal_caret`). Stock `layoutWindow()` resets VisArea to the origin; we restick to the tail. Mid-transcript scroll cannot be restored on stock.

### Formatted insert failed (diagnostics)

The sidebar copies portions from the hidden Writer into the RichTextControl (`_copy_formatted_from_hidden_doc_to_control`). It does not paste the system clipboard into the open document. When the copy fails, or the HTML filter throws, the control is rolled back to the length taken before the batch and the same messages are written as plain text.

Search `writeragent_debug.log` for **WARNING** lines (release default `log_level` is **WARN**):

| Log pattern | Meaning |
|-------------|---------|
| `paint_message_items: formatted copy failed reason=%s; plain paint` | Batch formatted copy failed; fell back to plain paint. |
| `append_formatted_rows: control length unavailable; plain append` | Control length probe returned `None`; plain-appended. |
| `append_formatted_row: HTML import failed role=%s` | Filter threw; raw tags were not inserted. |
| `append_formatted_row: formatted copy failed direct_copy_reason=%s role=%s` | Direct copy failed (`element_skipped`, `no_content_inserted`, `exception`, etc.); plain-appended. |

**Reporter workflow:** reproduce the issue, then grep:

`grep -E 'direct_copy_reason|HTML import failed|formatted copy failed|control length unavailable' writeragent_debug.log`

If logs show no `formatted copy failed` warnings during a document leak, the sidebar copy is unlikely to be the cause — check `enable_agent_log` for `apply_content` tool calls.

---

## Remaining backlog

### Current state

- **`rich_text.py`** — theme, typography, HTML import wrapper, list tightening.
- **`rich_text_control.py`** — `RichTextChatWidget`, lifecycle/layout, streaming, scroll.
- **`rich_text_paste.py`** — hidden Writer import, configure/render helpers, direct copy, plain fallback.

### Shared hidden Writer factory

**Done (Writer side):** [`new_blank_writer(ctx)`](../../plugin/framework/scratch_writer.py) in
`scratch_writer.py` is the shared factory. `create_hidden_html_writer`, the range export
(`_range_to_content_via_temp_doc`), `xtext_to_content`'s hidden Writer and `html_to_plain_text` all
go through it. Every hidden scratch document is opened and closed through
`load_scratch_document` / `close_scratch_document` in that module so it is excluded from the MCP
document catalog by `RuntimeUID`.

It does more than dedupe: `private:factory/swriter` honours the user's **default template**, and
these callers append to the scratch doc and read the whole body back — so a firm whose default
template is its petition model got that model's header glued into range reads and plain-text
conversions. `new_blank_writer` empties the result (`clear_writer_body`: tables, text frames and
drawing shapes as well as the text — a letterhead is often just an empty table or a logo, whose
body string is "").

`load_scratch_document` loads every scratch document with `ViewId=7` (`SwPagePreview`) by default (including `new_blank_writer`, research reads, and the full-read copy in `html_export`): closing a normal `SwView` clears Writer's global active-view pointer (`~SwViewGlueDocShell`), which causes LibreOffice's Manage Changes dialog (`SwRedlineAcceptDlg`) to dereference null and abort. Page-preview controllers have no `getViewCursor`.

**Now shared:** [`plugin/calc/rich_html.py`](../../plugin/calc/rich_html.py) creates its hidden
Writer through `load_scratch_document(..., normal_view=True)` (a normal `SwView`, never closed, so a non-emptiable
template stays open rather than clearing Writer's active-view pointer; it needs
`XSelectionSupplier.select` and `getTransferable`, which `SwPagePreview` lacks) and reuses it from an
idle list, calling `clear_writer_body(..., keep_chars=1)` between pastes so a default-template
letterhead is not pasted into the cell and previous paste formatting does not carry over.

### Smaller cleanups

- Peer creation fallbacks (`_create_rich_control_peer`) — comment why multiple creation attempts exist.

### Risks & verification

**Must not regress:** streaming plain append + assistant color; post-`FINAL_DONE` HTML rerender of assistant tail only; history reload + scroll-to-bottom; focus stays on query field; resize fills the column with no gutter/H-scrollbar; light/dark role colors; Calc/Draw decks; no exit crashes.

Run `make test` and the manual QA checklist above after changes.

### Scroll experiments (2026-08-27)

Live loop on stock LibreOffice (no C++ peer patch). One experiment at a time; revert if it fails.

**Keep:** after Send, Ask/instruct keeps focus. If the user clicks into the Writer document during the stream, typing stays there. Stick-to-bottom must not dump keystrokes into the history control.

**Repro:** `make mock-llm` (http://127.0.0.1:18766, model `writeragent-mock`). Chat: any message. Web Research: mock round 0 is `web_search`, then `visit_webpage` / `final_answer`. Success = viewport stays on the newest text.

**What landed:**
- Stick-to-bottom (exp 6-13): `peer.queryDispatch(".uno:SelectAll")` on the **rich control peer** after each chunk / HTML copy. That stuck the viewport but painted the whole transcript selected (exp 15-16).
- Stick-to-bottom is SelectAll on the rich peer again. Exp 17 (1-char via XAccessibleText then collapse) failed live: `set_selection via=control` (stock no-op), viewport stuck on the greeting while web-research text_len passed 9000.
- Do not `setFocus` / `reveal_rich_control_caret` / `focus_preserved` on stream append. Those steal the document caret.
- Query after Send: `_do_send` already `query.setFocus()`. Restore Ask/instruct after scroll unless the user left.
- Document during stream: query `focusGained` keeps restoring; Writer `controller.addMouseClickHandler` stops restoring. Toolkit `getFocusWindow` does not exist. Toolkit/window `addFocusListener` only sees top-level windows.

**Did not work (reverted):** idle skip, setFocus/reveal on every chunk, `control.setSelection`, restoring live `getFocusWindow`, toolkit/window focus listeners, `focus_preserved(steal_target=...)`.

**Experiments:**

| # | Change | Result |
|---|--------|--------|
| 0-4 | Idle / setFocus / reveal_caret / skip focus_preserved | Fail. Viewport stuck on Line 001. |
| 5 | `control.setSelection(end, end)` | Fail on stock. Peer is VCLXWindow, not XTextComponent. |
| 6-7 | `peer.queryDispatch(".uno:SelectAll")` after insert and after HTML copy | Pass. Mid-stream and post-Ready viewport followed the tail (Line 078-080). |
| 8-9 | Restore live getFocusWindow / steal_target | Fail. getFocusWindow always None. |
| 10 | No setFocus on stream; keep SelectAll | Partial. Document typing works; query lost after Send (SelectAll steals). |
| 11-12 | Toolkit / component-window focus listeners | Partial. Query works; document yank — listeners only see top-level windows. |
| 13 | Query focusGained + Writer `addMouseClickHandler` | Pass. Query after Send (`qqq`). Document click (`xyz`/`zzz`). Stick-to-bottom held. |
| 14 | Web Research on mock | Scroll passed on content-only mock; hung tool loop round 0 until mock emitted tool_calls. Origin mock already does web_search then final_answer. |
| 15 | After SelectAll, dispatch `.uno:GoToEndOfDoc` (fallback `.uno:End`) on the same peer *before* idle | Fail. queryDispatch returned a dispatcher that no-op'd, so we never tried End. Selection stayed visible after every chunk / while typing in Ask/instruct. |
| 16 | Always dispatch `.uno:End` / `.uno:GoToEnd` / `.uno:GoRight` after SelectAll (ignore GoToEndOfDoc). Restore query *before* idle. `HideInactiveSelection=True` on the edit model. | Fail. SelectAll paints immediately (active selection) before hide/collapse. Flash on stream, typing, and window create. |
| 17 | Never SelectAll. 1-char at tail then collapse to 0-char via `XAccessibleText.setSelection` (and control.setSelection). Same helper on stream, HTML copy, and history batch. | Fail. Live web research: accessible miss, `via=control` no-op, viewport stuck on greeting at text_len>9000. Reverted to SelectAll. |
| 18 | Restore query (Hidden mode) before and after SelectAll. Drop reveal_caret after copy/history (GetFocus forces Std and paints All()). | Agent stream: no flash. User message still flashes. |
| 19 | User trailing-break used reveal_caret after SelectAll (GetFocus + Std + All()). Same Hidden scroll as stream; no reveal. | Pass. Keith click-test: You: insert no longer flashes; stream still Hidden; stick-to-bottom held. |
| 20 | After resize `setPosSize`, Hidden SelectAll instead of reveal_caret. Stock layoutWindow jumps VisArea to origin; C++ patch not required for stick-to-bottom. | Nonempty skip removed (was skip_nonempty). Drag restick is Hidden SelectAll with re-entrancy guard, no idle. Click-test: drag width with transcript at bottom; no hang; stay on newest text. |
| 21 | Leftover All() painted as a whole-transcript highlight whenever the viewport got focus (window pop-up/activation, create-time `reveal_caret` in `_on_rich_control_ready`, Tab). `SelectAllCollapseListener`: on focusGained after a stick-to-bottom SelectAll, an AsyncCallback posts Ctrl+End (`XToolkitRobot.keyPress`) to the focused viewport; EditView collapses to a caret at the end, so the view does not move. A click's mousePressed (same VCL event as its focusGained) cancels it; focusLost cancels it (the key goes to the focus window, never post it to Ask). A SelectAll while the transcript is focused collapses at once. | Pass (2026-11-14, gen backend). Focus on transcript: caret at end, no highlight (master: whole transcript highlighted). Create, stream, click-during-stream, click/drag select: no highlight, stick-to-bottom held, click caret and drag selection kept. Model insert/delete, temp paragraph break, and `.uno:End` dispatch do not collapse the selection. Superseded by 22. |
| 22 | First click in the transcript ended a selection instead of starting one. A press inside the hidden All() is a drag-and-drop start in the SelectionEngine (`RichTextViewPort::MouseButtonDown` runs `EditView::MouseButtonDown` before `GrabFocus`, so no focus hook can collapse it first): a drag dragged the whole transcript, a click only placed a caret on release. Mid-stream, every chunk's SelectAll (plus the async Ctrl+End) also replaced a selection the user was making, and `restore_focus` pulled focus back to Ask. Now: `_select_all_collapsed` appends an empty paragraph (fixed 1/100 mm line height, paragraph attributes only so nothing sticks to the next chunk), SelectAll (end PaM lands in it, ShowCursor scrolls to the end), then removes the break; `ImpEditEngine::UpdateSelections` collapses a selection whose end node was deleted, with no focus needed. Net text unchanged; caret ends at the start of the last paragraph. `scroll_rich_to_tail` skips (no restore, no SelectAll) while `RichFocusTracker.has_focus`: no stick-to-bottom while the user is in the transcript, it resumes after focus goes to Ask or the document. A press in the transcript calls `note_user_left_query` so chunks stop refocusing Ask. Ctrl+End robot key and AsyncCallback removed. | Pass (2026-11-14, gen backend, mock ramble at 200 ms/chunk plus gpt-oss-20b). First drag, double-click, click+shift-click work from Ask, document and transcript focus, mid-stream and after; mid-stream selection survives later chunks; copy then paste into document and Ask match. Document selection/caret and Ask text/caret/selection unchanged during streams. Stick-to-bottom held while unfocused; no highlight on create or focus. Expected from the code, not hit in testing: a non-click focus (Tab, window activation) runs ShowCursor to the caret, so a final paragraph taller than the view would scroll to its start. |
| 23 | After the user selected text in the transcript and then clicked the document or Ask, the next press inside that (now hidden, HideInactiveSelection) selection was again a drag-and-drop start: the first drag/click/double-click did nothing new. `RichFocusTracker.focus_lost` runs `collapse_rich_selection_keep_view`: `_select_all_collapsed` (pad trick, as in row 22) and then the vertical scroll bar is put back through its accessible value (`AccessibleRole.SCROLL_BAR`, `XAccessibleValue.setCurrentValue`), so the transcript does not jump to the end. PRIMARY keeps the old text. | Click-test after 3 inserting rounds, from Ask and from the doc: drag, drag + shift-click, click + shift-click, double-click, copy/paste into doc and Ask on an earlier turn; transcript rows outside the selection unchanged. Doc click must not land on an agent tracked change (that opens the Accept/Reject popup, which eats the next press by design). |
| 24 | `ImpEditView` starts in `EESelectionMode::Std` (`editeng/source/editeng/impedit.cxx`, `ImpEditView` ctor) and `RichTextViewPort` applies `HideInactiveSelection` only on `LoseFocus` or when the value changes (`forms/source/richtext/richtextviewport.cxx`, `SetHideInactiveSelection` returns early when `m_bHideInactiveSelection` already equals `true`). On an unfocused frame, `Window::ImplGrabFocus` (`vcl/source/window/mouse.cxx`) skips `GetFocus`, so a transcript that never had focus stayed in `Std` and every stick-to-bottom `SelectAll` XOR-painted the whole transcript through `OutputDevice::Invert` (macOS Packet G `g21` SIGABRT). `_hide_rich_selection_until_focus` pushes `HideInactiveSelection` `False` then `True` to the peer at creation. | Unit tests in `test_rich_text_control.py`; UNO smoke in `test_rich_text_control_uno.py`. Mac CI `g21` is the field check. |

### Sidebar column / H-scroll (2026-08-27)

Experiment log (theories, logs, what not to restack): [sidebar-hscroll-experiments.md](sidebar-hscroll-experiments.md).


Deck ScrolledWindow H-policy is AUTOMATIC. Fill `min(nWidth, parent)`; XDL 180 is AppFont, not pixels.

An 800px "frame hint" cap treated HiDPI columns (900-1200 device px) as the document frame and pinned the panel at `getMinimalWidth` 320. That is the gutter plus deck H-bar on Keith's screen. Cap dropped; if both values agree they are the column.

Do not raise `getMinimalWidth` to the HiDPI child extent. DeckLayouter sets max to min+100 when min exceeds the configured MaximumWidth (500 * DPI). A 600-900px min leaves ~100px of splitter travel, i.e. "cannot resize". Keep 320. Narrow H-bar is overflow: clamp width and X so children stay in the column.

Native weld panels (`SidebarPanelBase::getHeightForWidth`) return height only. GTK `ChildFrame` hexpands; `Layout()` sizes the AWT child to the allocation. AWT HiDPI is different: `GtkSalFrame::SetPosSize` on a SYSTEMCHILD calls `gtk_widget_set_size_request`, and that request sticks. Keith 2026-08-27: `parent_after=992` the whole shrink while `deck_hint` 899→806; H-bar vanished only when the column ≥ 992. Do not `setPosSize` the ChildFrame. That is `gtk_widget_set_size_request` (a minimum).

Keith 2026-08-28: dropping ChildFrame sync did not stop the type-widen. `query_text` then `windowResized` 995→1019 with no `getHeightForWidth` (28+963+24+4). Query is XDL multiline+vscroll; HiDPI adds a ~24px V-scrollbar outside the size-request, we filled it, controls went past the viewport. 1x does not grow (scrollbar already in the empty Ask box). Do not `setPosSize` the dialog from `windowResized` (that can beat `getHeightForWidth` on a widen drag). H8: lay children out to min(window, last deck_hint); seed that from the first layout (320) until hfw. Splitter still fills after getHeightForWidth.

Create-time (Keith 2026-08-27): `[FIRST LAYOUT] root_w=320 max_child_right=1087 overflow=YES` then `parent=1115`. Relayout used to defer until deck negotiation, so HiDPI XDL kids seeded the H-bar. Clamp children first (even at 320). Do not set the ChildFrame. Narrow leftover (~2 inches) is that same 1087 − column.

### Open questions

- Incremental **formatted** HTML during stream (bold/lists live) vs. today’s strip-then-rerender-on-done? (Tag stripping mid-stream is already shipped — do not re-implement that.)
- Preserve real `NumberingRules` on paste and drop manual list-prefix reconstruction?
- Spellcheck/grammar on the transcript?
- Out-of-process webview still worth it long-term?

---

## Open

- `[idea L many]` Render bold, lists and other formatting live during a stream instead of plain stripped text followed by an end-of-stream rerender. (§ Open questions)
- `[fidelity S few]` Preserve real `NumberingRules` when pasting formatted rows into the transcript and drop the manual list-prefix reconstruction. (§ Open questions)
- `[idea S few]` Spellcheck and grammar marking on the transcript control. (§ Open questions)
- `[idea L few]` Out-of-process webview for the transcript if a richer UI is ever wanted. (§ Open questions)
- `[eng S few]` Add the missing explanatory comment on why `_create_rich_control_peer` tries several creation attempts. (§ Smaller cleanups)
