# UNO Dialog & Wizard Development Reference

This document is the single reference for building, loading, wiring, and extending **UNO XDL Dialogs, Wizards, and Custom Window Controls** in WriterAgent and LibrePy.

---

## 1. Overview & Architectural Rules

When creating dialogs or multi-step wizards in LibreOffice Python (PyUNO):

1. **XDL Files**: Define UI layouts in XML Description Language (`.xdl` files) under `extension/Dialogs/`.
2. **Context & Loader**: Load dialogs via the shared loaders `load_writeragent_dialog()` or `load_writeragent_dialog_detail()`, which handle fallbacks between `DialogProvider` and `DialogProvider2`, capture diagnostics, and run translation. Do not construct ad-hoc `DialogProvider` instances. **Never** use `vnd.sun.star.script:...?location=application` (causes deadlocks/hangs).
3. **Execution Modes**:
   - **Modal**: `dlg.execute() == 1` (blocks caller until closed; requires `dlg.dispose()` unless closed via Cancel where execute returns False).
   - **Modeless / Non-Blocking**: `dlg.setVisible(True)` with parent container window binding (allows simultaneous document editing). When `closeable="true"` in XDL, `Dialog::Close` (`vcl/source/window/dialog.cxx:Dialog::Close`) leaves toolkit-created modeless dialogs alive and only notifies `windowClosing`; calling `dispose()` from inside that callback crashes soffice with no Python traceback, and a dispose posted from `windowClosing` through `AsyncCallback` also crashed in a probe. Modeless dialogs route `windowClosing` through `ModelessWindowClosingListener` (or an inline listener when they also handle `disposing`) into `close(toolkit_teardown=True)`, and close through `close_modeless_dialog` (`plugin.chatbot.dialogs`). The `windowClosing` path only hides via `setVisible(False)` and does not dispose the hidden dialog afterwards; explicit Close/OK paths pass `toolkit_teardown=False` to hide and dispose once.
4. **Listeners**: Always inherit from `BaseActionListener`, `BaseItemListener`, `BaseTextListener`, or `BaseListener` from `plugin.framework.uno_listeners` to prevent exceptions from crashing PyUNO or LibreOffice.
5. **Localization**: Always run `translate_dialog(dlg)` after loading to auto-translate labels/titles via `gettext` (`_()`).
6. **Multi-Page / Wizards**: LibreOffice does **not** support `tabpagecontainer` or `tabpage` in Python extensions reliably. Use `dlg:page` on controls + `dlg.getModel().Step = page_num` with `TabListener` or Wizard Step buttons.
7. **Button graphics**: VCL `PushButton` (`com.sun.star.awt.UnoControlButtonModel`) supports `ImageURL` and `ImagePosition` (e.g. `LeftCenter = 1`) to place icons directly on buttons alongside labels. Settings provider buttons set `ImageURL` and `ImagePosition` directly at runtime via `apply_provider_button_icon`.

---

## 2. Directory & File Layout

| Path / Module | Purpose |
| :--- | :--- |
| [`extension/Dialogs/*.xdl`](../../extension/Dialogs/) | XDL XML layout definitions for dialogs and panels |
| [`plugin/chatbot/dialogs.py`](../../plugin/chatbot/dialogs.py) | Core dialog helpers: XDL loader, safe getters/setters, message boxes, clipboard |
| [`plugin/chatbot/dialog_views.py`](../../plugin/chatbot/dialog_views.py) | High-level dialog view implementations (`SettingsDialog`, `input_box`) |
| [`plugin/chatbot/eval_dashboard_ui.py`](../../plugin/chatbot/eval_dashboard_ui.py) | Eval dashboard XDL (`EvalDashboard`, `show_eval_dashboard`) |
| [`plugin/chatbot/bug_report.py`](../../plugin/chatbot/bug_report.py) | GitHub issue URL builder and browser launcher |
| [`plugin/chatbot/config_ui_helpers.py`](../../plugin/chatbot/config_ui_helpers.py) | Combobox / Listbox loaders, LRU history, endpoint selectors |
| [`plugin/framework/uno_listeners.py`](../../plugin/framework/uno_listeners.py) | Safe base listener classes (`BaseActionListener`, `BaseItemListener`, `BaseTextListener`, etc.) |
| [`plugin/framework/uno_context.py`](../../plugin/framework/uno_context.py) | Context resolution (`get_ctx`, `get_desktop`, `get_toolkit`, `get_extension_url`) |
| [`plugin/framework/i18n.py`](../../plugin/framework/i18n.py) | Translation wrapper `_()` for localized text |

---

## 3. Catalog of Key UNO Functions & Classes

### 3.1 Dialog Loading & Context Resolution

| Function / Symbol | Location | Purpose & Usage |
| :--- | :--- | :--- |
| `get_ctx()` | `plugin.framework.uno_context` | Resolves the active UNO component context. |
| `get_desktop(ctx=None)` | `plugin.framework.uno_context` | Returns `com.sun.star.frame.Desktop`. |
| `get_toolkit(ctx=None)` | `plugin.framework.uno_context` | Returns `com.sun.star.awt.Toolkit`. |
| `get_extension_url(ctx=None)` | `plugin.framework.uno_context` | Returns the `vnd.sun.star.extension://...` base URL. |
| `load_writeragent_dialog(name, ctx=None)` | `plugin.chatbot.dialogs` | Loads `extension/Dialogs/<name>.xdl`, runs `translate_dialog`, and returns the `UnoControlDialog` instance. |
| `load_writeragent_dialog_detail(name, ctx=None)` | `plugin.chatbot.dialogs` | Returns `(dlg, error_detail)` tuple with deep diagnostics if loading fails. |
| `translate_dialog(dlg)` | `plugin.chatbot.dialogs` | Recursively walks all controls in the dialog and translates `Label`, `Text`, `Title`, `HelpText` using `_()`. |

### 3.2 Safe Control Accessors (Null-Safe & Property Agnostic)

LibreOffice controls often differ in method vs model property names across OS builds and widget types. Always use these safe accessors:

| Function | Location | Description |
| :--- | :--- | :--- |
| `get_optional(dlg, name)` | `plugin.chatbot.dialogs` | Safely gets a control by ID; returns `None` if not present without throwing. |
| `get_control_text(ctrl, default="")` | `plugin.chatbot.dialogs` | Gets text from `.getText()` or `model.Text`. |
| `set_control_text(ctrl, text)` | `plugin.chatbot.dialogs` | Sets text on `.setText()`, `model.Text`, and `model.Label` (ensures FixedText labels update). |
| `is_checkbox_control(ctrl)` | `plugin.chatbot.dialogs` | Checks if a control is a checkbox (`UnoControlCheckBox` or has `State`). |
| `get_checkbox_state(ctrl)` | `plugin.chatbot.dialogs` | Returns `1` (checked) or `0` (unchecked) via `getState()` or `model.State`. |
| `set_checkbox_state(ctrl, value)` | `plugin.chatbot.dialogs` | Sets `1` or `0` on checkbox control / model. |
| `set_control_enabled(ctrl, enabled)` | `plugin.chatbot.dialogs` | Safely enables/disables control via `setEnable()` or `model.Enabled`. |
| `set_control_visible(ctrl, visible)` | `plugin.chatbot.dialogs` | Safely shows/hides control via `setVisible()` or `model.Visible`. |
| `set_model_enabled(control, enabled, why)` | `plugin.chatbot.dialogs` | Sets only `model.Enabled` (skips a control with no model); a disposed control is logged under `why`. Used for the sidebar Send/Stop buttons. |
| `copy_to_clipboard(ctx, text)` | `plugin.chatbot.dialogs` | Sets system clipboard text via `com.sun.star.datatransfer.clipboard.SystemClipboard`. |
| `ModelessWindowClosingListener(owner)` | `plugin.chatbot.dialogs` | `BaseTopWindowListener` subclass that routes `windowClosing` to `owner.close(toolkit_teardown=True)`. |
| `close_modeless_dialog(dlg, *, toolkit_teardown=False, log_label="dialog")` | `plugin.chatbot.dialogs` | Hides a modeless dialog inside `suppress_disposed`, and disposes it once unless `toolkit_teardown=True`. |

### 3.3 Pre-Built Dialog Helpers

| Function / Class | Location | Description |
| :--- | :--- | :--- |
| `msgbox(ctx, title, message, *, box_type=1)` | `plugin.chatbot.dialogs` | Native message box (1=INFO, 2=WARNING, 3=ERROR, 4=QUERY). |
| `msgbox_with_report(ctx, title, message, ...)` | `plugin.chatbot.dialogs` | Error message box with a "Report Issue" button opening GitHub. |
| `input_box(ctx, message, title="", default="")` | `plugin.chatbot.dialog_views` | Multi-line text input dialog (`EditInputDialog.xdl`) with prompt/model LRU comboboxes. The model combo fills from LRU plus provider defaults so Edit/Extend Selection does not block the UI thread on `/v1/models`. |
| `show_text_input_dialog(ctx, message, title="", default="")` | `plugin.chatbot.dialogs` | Simple single-line text input dialog (`ShortTextInputDialog.xdl`). |
| `ask_save_discard_cancel(ctx, *, title, message, log_label)` | `plugin.chatbot.dialogs` | Yes / No / Cancel query box for unsaved editor buffers; returns `save`, `discard`, or `cancel` (no frame window or a failure is `cancel`). |

These helpers show *title* and *message* as given. Callers translate catalog strings with `_()` first; runtime text (exception text, file names) and brand titles such as `"WriterAgent"` or `product_display_name(ctx)` are passed without `_()`.

### 3.4 Combobox & Dropdown Populators

| Function | Location | Description |
| :--- | :--- | :--- |
| `populate_combobox_with_lru(ctrl, current_val, lru_key, endpoint)` | `plugin.chatbot.config_ui_helpers` | Populates dropdown items from recent history + provider defaults (and `remote_models` when given); never fetches a catalog. `keep_text=True` replaces only the items unless auth-blocked. `keep_blank=True` keeps an empty `current_val` blank instead of substituting the LRU head, provider default, or global model (unless auth-blocked). While `remote_models` is `None`, a `current_val` (chat, image, STT or TTS) and the endpoint's own LRU entries are kept even if `DEFAULT_MODELS` lists them only under another provider, so opening the sidebar or Settings, or switching Settings back to an endpoint, before the catalog arrives does not replace the user's model. Google ids (`models/…`, `gemini-…`, `imagen-…`) are left out on other known hosted providers. |
| `EndpointCombinedListener._apply_dropdowns` | `plugin.chatbot.dialog_views` | The first Settings fill is LRU plus defaults. Every provider then uses the debounced worker; a warm memo applies from cache with no HTTP. The sidebar text and image combos and eval dashboard model combo fill from the warm memo or a background fetch (`memo_text_models_or_fetch` / `memo_image_models_or_fetch`), never performing HTTP or keyring reads on the UI thread; a failed background fetch is held off for 30 s per endpoint and key. Edit/Extend `input_box` fills from LRU plus provider defaults and never fetches a catalog. The sidebar text and image combos commit on item select, focus lost, or Send, not per keystroke. A background catalog repaint or `config:changed` refresh replaces only the list items when the sidebar model box holds uncommitted typed text for the same endpoint, so the text and caret are untouched. In Settings, a same-identity repaint (same provider, or same normalized URL for custom endpoints) keeps edited box text without inserting it into the dropdown list (by tracking the last painted model per combo) and shows the saved model on the first fill. On a Settings endpoint change to a **different provider** or custom URL, drop leftover Text/Chat, image, and STT combobox text before populate. Otherwise an OpenRouter-only LRU slug (e.g. `inception/mercury-2.5`) stays selected on Together: `_is_incompatible_model_for_provider` filters ids catalogued in `DEFAULT_MODELS` for another provider plus Google-style ids (`models/…`, `gemini-…`, `imagen-…`), so uncatalogued slugs from other providers still need the box cleared. Same-provider refreshes still keep the field (an empty or placeholder box refills from the last painted model). A miss fetches on a background worker, including OpenRouter `GET /v1/images/models` and the speech/transcription queries, and only then refreshes the combos. The endpoint dropdown snapshots the debounce generation and Together TTS model id on the UI thread before that worker starts. Typing does not rewrite the API key and does not refetch a catalog already in memory; a preset click loads that preset's saved key. **Test Connection** clears that endpoint+key memo and refetches. Every model-list GET (`/v1/models`, OpenRouter `/v1/images/models` and modality lists, Together `/v1/voices`, the xAI and LM Studio vision lists, and Test Connection) goes through `model_fetcher.fetch_catalog_json`, which sends the chat auth headers and rejects a body over `CATALOG_MAX_BYTES` (16 MiB); Test Connection keeps its 3.5 s connect/read budget and a one-off transport. OK writes changed keys and their LRU list updates in one `set_configs` (one file write, one `config:changed`) and does not write a value that already matches disk, including a missing key whose default is that value. The first Settings OK after an upgrade also runs a second `save` (`migrate_secrets_to_keystore`) to move any remaining plain-text secrets into the OS keystore. An API key is stored only for the endpoint it belongs to: a field that still holds the previous endpoint's saved key is not written under a newly typed URL. That write is one slot merged into `api_keys_by_endpoint` under the config lock. The grammar model box is saved under the endpoint being saved only when its text differs from the slot of the endpoint it was last painted for. `_populate_fields` uses `get_optional`, so one missing control does not abort the dialog. A sidebar model change writes `text_model` and `model_lru` in that same single call. Stored select values are option ids, not translated captions. |
| `populate_endpoint_selector(ctrl, current_endpoint)` | `plugin.chatbot.config_ui_helpers` | Populates the endpoint dropdown with known provider URLs. |
| `update_lru_history(val, lru_key, endpoint)` | `plugin.framework.model_lru` | Prepends a selected item to an LRU list. Settings OK and the sidebar model sync fold that list into the same `set_configs` as the field. Other callers still write through this helper. |

### 3.5 Exception-Safe UNO Listeners (`plugin.framework.uno_listeners`)

All listener base classes catch and log ordinary exceptions in callbacks, so a Python bug does not enter the PyUNO bridge. `ListenerBoundary` is not an `Exception`: the main-thread guard and a disposed desktop leave the callback as that one type, and a generic `except Exception` cannot report them as an empty success. Close and termination vetoes are re-raised as the original UNO exception. `disposing` logs disposal instead of raising, so the broadcaster can notify the remaining listeners. A runtime error is logged and is not reported as disposal:

```python
from plugin.framework.uno_listeners import (
    BaseActionListener,      # override on_action_performed(self, rEvent)
    BaseItemListener,        # override on_item_state_changed(self, rEvent)
    BaseTextListener,        # override on_text_changed(self, rEvent)
    BaseKeyListener,         # override on_key_pressed(self, e), on_key_released(self, e)
    BaseKeyHandler,          # override on_key_pressed(self, e), on_key_released(self, e) returning bool
    BaseWindowListener,      # override on_window_resized, on_window_moved, on_window_shown, on_window_hidden
    BaseTopWindowListener,   # override on_window_closing(self, rEvent)
    BaseDocumentEventListener,
    BaseActivationEventListener, # override on_active_spreadsheet_changed(self, aEvent) for Calc sheets
    BaseModifyListener,      # override on_modified(self, aEvent) for document/sheet changes
    BaseTerminateListener,   # override on_query_termination(self, Event), on_notify_termination(self, Event)
    CallbackListener,        # CallbackListener(fn): calls fn() on a click or an item change
)
```

For a button or list that only needs to call a function, use `CallbackListener(fn)` instead of a one-off subclass. Do not wrap `fn` in its own `try`/`except Exception`: the base class already logs ordinary failures and lets disposal and vetoes through. To end a modal dialog from a button, use `DismissDialogListener(dlg, status)` from `plugin.chatbot.dialogs`.

Dialogs built from one shipped XDL call `dlg.getControl(name)` directly, with no `None` check, because the XDL defines every control the code names. Keep the `None` check after `load_writeragent_dialog` (loading can fail), and on modeless dialogs check `self._dlg is None` before touching a control (the user may have closed the dialog). `get_optional` is for dialogs assembled at runtime, such as Settings.

---

## 4. Multi-Page Wizard Pattern (Step Switching)

In LibreOffice XDL, create controls with `dlg:page="N"` where `N` is the 1-indexed step number. Controls without `dlg:page` (like Next, Back, Cancel buttons) remain visible on all steps.

### 4.1 XDL Snippet (`WizardDialog.xdl`)

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE dlg:window PUBLIC "-//OpenOffice.org//DTD OfficeDocument 1.0//EN" "dialog.dtd">
<dlg:window xmlns:dlg="http://openoffice.org/2000/dialog"
  dlg:id="WizardDialog" dlg:left="100" dlg:top="50" dlg:width="360" dlg:height="240"
  dlg:closeable="true" dlg:moveable="true" dlg:title="Quick Setup Wizard" dlg:page="1">
  <dlg:bulletinboard>
    <!-- Step 1 Controls -->
    <dlg:text dlg:id="lbl_step1" dlg:page="1" dlg:left="10" dlg:top="10" dlg:width="340" dlg:height="12" dlg:value="Step 1: Choose AI Provider"/>
    <dlg:combobox dlg:id="provider_combo" dlg:page="1" dlg:left="10" dlg:top="30" dlg:width="200" dlg:height="14" dlg:dropdown="true"/>

    <!-- Step 2 Controls -->
    <dlg:text dlg:id="lbl_step2" dlg:page="2" dlg:left="10" dlg:top="10" dlg:width="340" dlg:height="12" dlg:value="Step 2: MCP Server Settings"/>
    <dlg:checkbox dlg:id="chk_mcp" dlg:page="2" dlg:left="10" dlg:top="30" dlg:width="200" dlg:height="12" dlg:value="Enable Local MCP Server"/>

    <!-- Navigation Buttons (Always Visible) -->
    <dlg:button dlg:id="btn_back" dlg:left="150" dlg:top="215" dlg:width="60" dlg:height="16" dlg:value="< Back" dlg:enabled="false"/>
    <dlg:button dlg:id="btn_next" dlg:left="215" dlg:top="215" dlg:width="60" dlg:height="16" dlg:value="Next >"/>
    <dlg:button dlg:id="btn_cancel" dlg:left="285" dlg:top="215" dlg:width="65" dlg:height="16" dlg:value="Cancel"/>
  </dlg:bulletinboard>
</dlg:window>
```

### 4.2 Python Wizard Controller

```python
from plugin.chatbot.dialogs import (
    load_writeragent_dialog,
    get_optional,
    set_control_enabled,
    set_control_text,
    get_control_text,
    get_checkbox_state,
)
from plugin.framework.uno_listeners import BaseActionListener

class QuickSetupWizard:
    def __init__(self, ctx):
        self._ctx = ctx
        self._dlg = load_writeragent_dialog("WizardDialog", ctx=ctx)
        self._current_step = 1
        self._max_steps = 2
        self._wire_events()

    def _wire_events(self):
        btn_next = self._dlg.getControl("btn_next")
        btn_back = self._dlg.getControl("btn_back")
        btn_cancel = self._dlg.getControl("btn_cancel")

        class NextListener(BaseActionListener):
            def __init__(self, wizard):
                self._w = wizard
            def on_action_performed(self, rEvent):
                self._w.next_step()

        class BackListener(BaseActionListener):
            def __init__(self, wizard):
                self._w = wizard
            def on_action_performed(self, rEvent):
                self._w.back_step()

        class CancelListener(BaseActionListener):
            def __init__(self, dialog):
                self._dlg = dialog
            def on_action_performed(self, rEvent):
                self._dlg.endExecute()

        btn_next.addActionListener(NextListener(self))
        btn_back.addActionListener(BackListener(self))
        btn_cancel.addActionListener(CancelListener(self._dlg))

    def _update_step_ui(self):
        self._dlg.getModel().Step = self._current_step
        btn_back = self._dlg.getControl("btn_back")
        btn_next = self._dlg.getControl("btn_next")

        set_control_enabled(btn_back, self._current_step > 1)
        if self._current_step == self._max_steps:
            set_control_text(btn_next, "Finish")
        else:
            set_control_text(btn_next, "Next >")

    def next_step(self):
        if self._current_step < self._max_steps:
            self._current_step += 1
            self._update_step_ui()
        else:
            self.save_and_close()

    def back_step(self):
        if self._current_step > 1:
            self._current_step -= 1
            self._update_step_ui()

    def save_and_close(self):
        # Read values using safe accessors
        # set_config(...)
        self._dlg.endExecute()

    def show(self):
        self._update_step_ui()
        res = self._dlg.execute()
        self._dlg.dispose()
        return res
```

---

## 5. Asynchronous Background Probes in Dialogs

To probe network endpoints (like checking Ollama / LM Studio or testing API keys) without freezing the UI dialog:

```python
from plugin.framework.worker_pool import run_in_background
from plugin.chatbot.dialogs import set_control_text, set_control_enabled

def probe_local_servers_async(dlg, status_ctrl, on_complete=None):
    set_control_text(status_ctrl, "Scanning local servers...")
    
    def _worker():
        # Do network requests / socket connect with short timeout
        found_url = None
        # e.g. check http://localhost:11434/api/tags
        # ...
        
        # Update UI back on main thread or directly via safe setter
        def _update_ui():
            if found_url:
                set_control_text(status_ctrl, f"Found local server: {found_url}")
            else:
                set_control_text(status_ctrl, "No local server detected.")
            if on_complete:
                on_complete(found_url)
                
        # Invoke UI update
        _update_ui()

    run_in_background(_worker)
```

---

## 6. Common Pitfalls & Invariants

1. **Double Dispose Segfault**:
   When `dlg.execute()` returns `False` (user pressed Esc or standard window close X), calling `dlg.dispose()` can segfault LibreOffice on some Linux desktop builds. Always guard `dlg.dispose()` or only call when `execute()` returned `True` (or inside a guarded `finally` block with check).
2. **StringItemList on ComboBox / ListBox**:
   Setting `.Text` on a ComboBox only sets the edit line, not the dropdown list. To set choices, assign a tuple of strings to `ctrl.getModel().StringItemList = tuple(items)`.
3. **Use Extension's Component Context**:
   Always pass `self._ctx` (or `get_ctx()`) to dialog constructors. Never call `uno.getComponentContext()` directly.
4. **AppFont Coordinate Scaling**:
   XDL positions (`dlg:left`, `dlg:top`, `dlg:width`, `dlg:height`) are in LibreOffice AppFont units (derived from system font metrics, ~8pt grid), not pixels.
