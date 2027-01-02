# Technical Dev Plan: WebView Monaco Code Editor

**Editor backend status:** CodeMirror is now the default Python editor; Monaco is the alternative backend (`scripting.python_editor: monaco`). See [CodeMirror 6 Python editor plan](codemirror-editor-plan.md).

**Parent topic doc:** [Enabling NumPy & Python in LibreOffice](../enabling_numpy_in_libreoffice.md) — venv bridge, `=PY()`, shared kernel, competitive context, and user-facing Monaco summary ([§3 Monaco](../enabling_numpy_in_libreoffice.md#monaco-editor--run-python-script)).

Architectural design for the **LibrePythonista-style Monaco editor** in WriterAgent.

**Status (2026-08):** **Phase 2A + Phase 3 + 2E + 2F shipped; 2D debounce + missing-jedi hint shipped.** Calc **Edit Python in Cell…** (menubar + cell right-click + **Ctrl+Alt+Shift+P**) and **Run Python Script…** Monaco both use a persistent pywebview child in the user venv when available. **Edit Python in Cell…** falls back to native [`PythonCellEditorDialog`](../../extension/Dialogs/PythonCellEditorDialog.xdl) (same Save / Cancel / **Save without =PY()** / **Data:** / status chrome; no venv). Dual save modes, editable **Data:** range textbox, document-attached scripts, init script editor, save feedback, WM-close lifecycle, stderr drain, full-traceback failure dialogs, **automatic LibreOffice theme sync**, sandboxed command wrapping (`wrap_command_for_sandbox` in `plugin/scripting/editor_host.py`), and Excel-style **Ctrl+Alt+Shift+F9** reset are implemented. **Open:** Phase 2B syntax validate, 2C range picker, sheet-level Python cell list. See `plugin/scripting/`, `plugin/calc/python/editor.py`, and `plugin/framework/appearance.py`.

**`=PY()` is not localized:** The Calc add-in always registers the English function name `PYTHON` (programmatic `python`). Formulas stored by Calc must use that token in `getFormula()` / `FormulaLocal`. A localized alias (e.g. a translated function name) is a **bug** in add-in registration — do **not** add `FormulaOpCodeMapper` workarounds in the editor or formula parser.

**Session 1 fixes (post-MVP):** venv path required (no LibreOffice embedded Python for the editor); `resolve_venv_python` tries `bin/python`, `bin/python3`, and `bin/python3.*`; `ready` is sent only after `window.events.loaded` / `shown` (not before `webview.start()`); child uses a WSGI static server in [`editor_main.py`](../../plugin/scripting/venv/editor_main.py) that serves **all** editor HTML/JS/CSS and Monaco `vs/` assets from packages installed in the configured venv (`rocher`); probe/save failures show child stderr + Python tracebacks via [`editor_errors.py`](../../plugin/scripting/editor_errors.py).

**Dual save modes:** Monaco always edits **stripped Python source** (inline `=PY("…")` code is parsed on load; code-only cells use `getString`). Toolbar checkbox **Save without =PY()** (`save_as_plain`) writes `cell.setString(code)` only — for **code-in-a-cell** workflows where another cell runs `=PY($A$1; …)`. Default **Save** wraps `=PY("…")` / `=PY("…")` via `setFormula`, preserving existing data-range suffixes; the **Data:** textbox is disabled while **Save without =PY()** is checked. Plain save shows status **Saved without =PY().** Opening unquoted `=PY($A$1; …)` on the formula cell follows the ref: the editor loads A1’s text, Save writes A1, and the formula stays a ref (`$` kept, including mixed `$A1` / `A$1`). Sheet-qualified refs (`Sheet2.A1`, `'My Sheet'.$B$2`) and the `=PYTHON()` alias follow the same way; a missing sheet shows an error and does not launch. Ranges (`A1:A10`) and unquoted Python (`A1+B1`, `sp.prime(100)`) are not followed. Quoted `=PY("A1")` is not followed. **Data:** stays enabled on a followed formula (ranges live on that cell); changing or clearing it rewrites only the data args and keeps a single closing `)`. Monaco sends the Data text on save while **Save without =PY()** stays checked, a changed range keeps the parsed prefix (`=PYTHON(`, `=py(`, `ORG.EXTENSION…(`) instead of forcing `=PY(`, and a non-formula cell whose text is `PY(…)` / `PYTHON(…)` is edited as plain text because `getFormula()` returns that literal. One Save is one undo step (WriterCompoundUndo around both cells and the geometric reconcile); a plain save also reconciles the geometric registry so a downgraded cell loses its record.

---

## 1. Architectural Overview

The editor is a **separate native window** in the user's configured Python venv. It talks to LibreOffice over **stdin/stdout** (length-prefixed pickle protocol 5), not TCP sockets.

### Core components

| Component | Module | Role |
|-----------|--------|------|
| Editor launcher | [`plugin/scripting/editor_host.py`](../../plugin/scripting/editor_host.py) | Require Settings venv, probe `import webview` via `ManagedSubprocess.run`, spawn via `ManagedSubprocess.start` |
| Editor diagnostics | [`plugin/scripting/editor_errors.py`](../../plugin/scripting/editor_errors.py) | Msgbox text: stderr + `traceback.format_exception` |
| Editor bridge | [`plugin/scripting/editor_host.py`](../../plugin/scripting/editor_host.py) | Pipe reader thread; UNO on main thread via [`QueueExecutor`](../../plugin/framework/queue_executor.py) |
| Editor process | [`plugin/scripting/venv/editor_main.py`](../../plugin/scripting/venv/editor_main.py) | `pywebview` + CodeMirror / Monaco (venv only) |
| Calc integration | [`plugin/calc/python/editor.py`](../../plugin/calc/python/editor.py), [`formula_edit.py`](../../plugin/calc/python/formula_edit.py), [`editor_context_menu.py`](../../plugin/calc/python/editor_context_menu.py) | Active cell `=PY()` load/save; cell context menu |
| Protocol | [`plugin/scripting/editor_ipc.py`](../../plugin/scripting/editor_ipc.py) | `!I` length + pickle protocol 5 |
| Frontend (runtime) | `plugin/contrib/scripting/assets/editor/` (in the OXT); Monaco `vs/` from `rocher` in the configured venv | `index.html`, `editor_config.js` (generated by `wsgi_app`), `editor_shell.js`, `backend_cm6.js`, `backend_monaco.js`, `scripts_manager.js`, `style.css`, Monaco `vs/` — served by child WSGI ([`editor_main.py`](../../plugin/scripting/venv/editor_main.py)); Monaco `vs/` is **not bundled in the OXT** |
| Frontend (dev source) | [`plugin/contrib/scripting/assets/editor/`](../../plugin/contrib/scripting/assets/editor/) | In-repo copies of WriterAgent shell files (edit here; served directly by the child WSGI) |

Menu: `org.extension.writeragent:scripting.edit_python_cell` in [`extension/Addons.xcu`](../../extension/Addons.xcu) (Calc menubar); LibrePy uses `org.extension.librepy:scripting.edit_python_cell` in [`extension-core/Addons.xcu`](../extension-core/Addons.xcu). Cell right-click uses [`editor_context_menu.py`](../../plugin/calc/python/editor_context_menu.py) (`XContextMenuInterceptor` — LibreOffice has no static Addons.xcu merge point for Calc cell popups). The interceptor does not inspect `SourceWindow` (`XWindow`, not a frame), is registered once per Calc controller via `uno_same`, and disposed controllers are dropped from that list. The interceptor resolves CommandURL at click time via `resolve_package_extension_id()` and registers on future Calc views through `GlobalEventBroadcaster` (`OnViewCreated`). Menu detection requires the `.uno:Cut` first item plus at least one cell-only command (`.uno:InsertCell`, `.uno:DeleteCell`, `.uno:MergeCells`, `.uno:DataSelect`, `.uno:CurrentValidation`), so row/column-header and object menus are ignored.

---

## 2. IPC protocol (pipe)

Same framing as [`worker_harness.py`](../../plugin/scripting/venv/worker_harness.py) (`struct.pack("!I", …)` + **pickle protocol 5**). Helpers live in [`editor_ipc.py`](../../plugin/scripting/editor_ipc.py) (`stamp_session`, `target_from_load`, `PARENT_TO_CHILD_TYPES`, `CHILD_TO_PARENT_TYPES`, `read_message` / `write_message`). Host dispatch is `PersistentEditor._incoming_handlers` in [`editor_host.py`](../../plugin/scripting/editor_host.py); the child echoes in [`editor_main.py`](../../plugin/scripting/venv/editor_main.py) and [`editor_shell.js`](../../plugin/contrib/scripting/assets/editor/editor_shell.js).

### Message types

| `type` | Direction | Purpose |
|--------|-----------|---------|
| `ready` | child → LO | GUI up (`window.events.loaded` or `shown`); safe to send `load`. **Process-level only** — no session envelope. |
| `load` | LO → child | Buffer contents: stripped Python (never `=PY()`), optional `title`, `data_binding`, `plain_text_label`, `save_as_plain`, `run_in_flight` (true when the target session owns a deferred run), **`ui`** (see [Localization](#localization)), plus the session envelope below. |
| `save` | child → LO | User saved/ran: `code`, optional `save_as_plain`, optional `data_binding`, optional `action`, optional `script_name`, optional `request`. Echoes the envelope. |
| `stop_run` | child → LO | User pressed **Stop** while a deferred Run is in flight; carries only the session envelope and invokes `DeferredEditorResult.stop`. |
| `saved` / `error` | LO → child | Apply result in UI; `saved` may include `status_ok_text` (e.g. **Saved without =PY().**), `load_follows: true` when a `load` is about to replace the buffer, and, after an `xl()` rewrite, `code` and `data_binding`. Carries the `action` of the `save` it answers (`run`, `save`, `cell_save`) and echoes `request` as `reply_to` when present. Monaco/CM6 replace the buffer only if it is unchanged since that Save; the built-in dialog always replaces it. Same envelope as the `save` they answer. |
| `request_save` | LO → child | Ask the focused buffer to click Save before a different load (any dirty mode). Addressed to that `session_id`; the shell makes the editor, Data, and plain-text checkbox read-only until `saved` (without `load_follows`, not tagged `run`, and matching `reply_to` if present), the matching `scripts_list` (carrying `reply_to` and without `load_follows`), `error` (not tagged `run`, and matching `reply_to` if present), or `load` arrives. Answering Save in the picker's unsaved question takes the same lock. |
| `dirty` | child → LO | Unsaved-edit flag for that session. Page calls pass a monotonic `seq`, and `editor_main.py` drops older `seq` values under `_stdout_lock` so unordered pywebview threads cannot clear a newer edit. |
| `ask_unsaved` | child → LO | Picker asks Save / Don't save / Cancel for the named script; the host answers `unsaved_choice`. |
| `closed` | child → LO | Tear down **that** `session_id`. (The child's reader also stops on a parent `closed`; the host does not send one.) |
| `flush` | LO → child | Asks the pipe reader to reply `flushed` with the same `seq` after every message the window already sent. The host waits for that reply before opening another buffer, draining only editor-tagged UI work while leaving unrelated/chat work queued in FIFO order. No editor job is started after one `_marshal_timeout()`, the 1 s idle budget still applies after that ceiling, and a flush still unanswered then makes the host ask before it replaces the buffer. Until `flushed` arrives, leftover `closed`/`dirty` frames for a session reused since they were sent are ignored. That guard applies whenever `flushed` has not arrived, including when the wait ends on the idle budget before the ceiling. |
| `flushed` | child → LO | Pipe-reader reply to `flush`, echoing `seq`. Not queued for the page. An older `seq` does not end the wait in progress, but it does release sessions reopened at that flush. |
| `scripts_list` / `request_scripts` / `save_script` / … | either | Run Python Script picker; stamp the envelope like any other session message. `save_script` and `delete_script` carry a `request` number, and `_on_picker` echoes it as `reply_to` on every reply (errors included). A requested `save_script` carries `requested: true`; when a queued `load` follows, `scripts_list` carries `load_follows: true`. |
| `script_stored` | LO → child | Name and code of the script a Run stored, sent before the run starts so switching scripts keeps the edit; it answers no Save or Delete. |

### Session envelope

Every message **except** `ready` includes:

| Field | Set by | Meaning |
|--------|--------|---------|
| `session_id` | Host on `load` (uuid hex); child **echoes** afterward | Routing key. Not reused after `closed`. Same `mode`+`target` on relaunch **reuses** the id (for `run_script`, scoped to the same document; see below). |
| `mode` | Host | `calc_cell` \| `run_script` \| `init_script` \| `latex` |
| `target` | Host; child echoes | JSON-safe identity only (no UNO objects): `cell_address`, `script_name`, `script_origin`, `doc_url`, `doc_uid`, `resource`. Empty keys omitted. `doc_uid` is the document's RuntimeUID, which keeps two untitled documents (no `doc_url`) apart. |

Callers put identity on `load` (cell A1, script name, init `resource`, LaTeX object name), and every caller also sends `doc_uid`. `run_script_doc` is **popped** before pickle.

**Flow:** `launch_monaco_editor` mints or reuses a session, registers `on_save` / `on_closed` in `PersistentEditor.sessions[session_id]`, sends stamped `load`. Reusing the same target or ending a session (`end_session`) clears `pending_load`, `pending_on_save`, and `pending_on_closed`, so a `queue_save_then_load` still in flight cannot fire on a later unrelated save or after the session ends. The child's pipe reader stores the last `load`’s envelope. Page calls pass the id the window is showing into `_write_parent`; `ready`, `flushed`, and a window-close `closed` stamp the child's stored id. JS stores `session_id` and ignores `saved`/`error` for a different id. Save and Run send nothing until the page has a session id. Host `_dispatch_incoming` looks up the id; unknown ids are ignored (not applied to the focused editor). Picker messages with an unknown `session_id` return before `handle_editor_script_message`. A save whose `executor.call` raises also clears `pending_load`, `pending_on_save`, and `pending_on_closed` and the save token. `_on_picker` takes the Run Script document when the message arrives, so a save or delete still queued when another document's script opens applies to the document it was made in. A synchronous non-`run` save that returns an error or raises clears `pending_load`. A requested `save_script` (`requested: true`) that is refused or raises drops the queued load; when it succeeds, any queued `run_script` load re-reads the script before `end_session` and `_activate_load`. `launch_monaco_editor` uses `_refresh_load` before `_activate_load` so a script or cell edited while the unsaved prompt was open loads its stored text. A cell load carries `_refresh`; both the proceed path and `_load_after_save` call it, and the host drops the callable before the pickle pipe. When the cell's row, column or sheet was deleted in the meantime, the load keeps the opened text and its snapshot, so the first Save refuses. The manager handles a poll in order and ahead of the shell, and waits at a load so Save uses the name the window still shows. A Delete reply replaces the buffer only while the window still shows the deleted script's text. While Delete is in flight, a list reply adopts no row and keeps a chosen name. A Delete that fails with an error restores the deleted script's name only when no other script was selected meanwhile; a Save As started during that Delete falls back to it if Save As also fails.

**One child process, N host sessions.** UI queues in the child are keyed by `session_id`. **Simple UI (current):** one focused view — opening a *different* target `end_session`s the previous one and sends `load`. A Run Script `load` for the same document during a run keeps the running session and changes its target; a Run Script `load` for another document never shares a session. Any dirty buffer (calc cell, Run Python Script, init script, or LaTeX) confirms first. Yes sends `request_save` on the old id, then loads the new buffer. Choosing No discards the edits. Cancel keeps the current editor. That replace-on-switch policy is UI, not the protocol. Extra windows later keep unfocused sessions in the map (see [Multiple editor views](#multiple-editor-views-windows-vs-tabs)).

---

## 3. Threading (critical)

### LibreOffice parent

- Pipe reader: [`run_in_background`](../../plugin/framework/worker_pool.py) (`editor-pipe-reader`).
- **Never call UNO from the reader thread.** Use [`main.call`](../../plugin/framework/queue_executor.py) for `save` (setFormula, `calculateAll`).
- Monaco `PersistentEditor.send` uses `write_packed_frame_with_timeout` with `VENV_IPC_WRITE_TIMEOUT_SEC`, and `TimeoutExpired` kills the child and raises `RuntimeError` with no retry. Child→host `write_message` stays unbounded.
- **Monaco Run** (`action == "run"`) returns a `DeferredEditorResult` with a `stop` callback backed by `SendCancellation`. Document prep and result insert stay on the UI thread; the venv wait uses `start_native_script_run` off that thread. While a run is in flight, **Run** becomes **Stop** and pressing it sends `stop_run`, which cancels that scope and kills the warm worker (same as chat Stop; in shared session mode every document's shared kernel state is dropped). The saved or error frame is sent when the run finishes (a stopped run sends an error frame with no markers); only `run` frames (or untagged ones) restore **Run**, while a Save reply during a run leaves **Stop**. A `load` carries `run_in_flight` (true when the session it lands on owns a run), and the shell sets **Run** or **Stop** from it; when that `load` replaces the buffer with different code, the shell skips the finished run's markers so they do not land on the other script. Save (`action == "save"`) stays synchronous; a Save sent during a Run makes the Run's reply leave the dirty state as the Save left it. Save and Run replies leave the host's dirty flag alone; the shell clears it with `dirty=false` only when the live buffer still matches that reply's snapshot. A second Run for the same document is refused with "A script is already running." until that run finishes; the flag is the document RuntimeUID, the same value the session `target` carries as `doc_uid`, not the `on_save` closure, so reopening the menu does not clear it; Save is still allowed; another document may Run.
- A script-picker exception is sent as an `error` frame and must not escape the reader. Save and close already wrap their bodies. The save handler's error-frame send is guarded the same way as the picker: a second failure while sending that frame is logged and does not leave `_dispatch_incoming`. An escaping exception used to mark the reader failed and `terminate()` the child, dropping the unsaved buffer. `executor.call` raising is caught the same way. Save and picker send one error frame and do not leave `_dispatch_incoming`. `_run_on_main` passes `bound_scope=None`, so chat Stop does not cancel these handlers. Close and disconnect log and continue. `_dispatch_incoming` catches `Exception` from a handler. Read errors in `_read_loop` still end the reader and release the child (see below).
- Unexpected disconnect ends each snapshotted session by id via `end_session(..., call_closed=True)` (so each `on_closed` runs at most once even if a concurrent launch purged the dead child's sessions), which drops `run_script_doc` and `run_script_doc_url` once no session remains. Those fields are the launch document the picker targets and are set only when a session registers (after ending any previous session). `terminate_persistent_editor` ends all sessions and kills the child. A replacement session registered from `on_closed` keeps its launch document.
- When the reader loop ends and its captured `proc` is still `self._proc`, the reader claims it under `_stdin_lock`, kills the process tree, reaps the leader (or hands it to the shared reaper), closes stdin, closes stdout, ends the snapshotted sessions, and debug-logs the finished stderr tail (`StderrTail.finish_text(1.0)`). This runs on any exit (clean stdout EOF, read error, or child self-exit) so dead processes, pipes, and WebEngine grandchildren never linger. A reader superseded by a new spawn skips process teardown and disconnect and only closes its own stdout.
- The child is started with `start_new_session=True` on POSIX (`setsid` in the child via the C runtime). `preexec_fn=os.setsid` is fork-unsafe in the threaded LibreOffice host. Whichever thread claims `_proc` (`terminate()` or `_read_loop`) runs `_stop_process`: `kill_process_tree` even when `poll()` is already set so Qt/WebEngine grandchildren in that session group still die, then `wait(timeout=2)` only if the leader was alive before the tree kill (handing a stubborn leader to `ManagedSubprocess.wrap_existing(...).abandon()` on `TimeoutExpired`), and closes only stdin. The pipe reader closes stdout; the `start_stderr_drain` thread closes stderr at EOF. `spawn_editor_process` builds that `Popen` with `ManagedSubprocess.start` on `[exe, editor_main.py]` through `wrap_command_for_sandbox`, `base_env=build_editor_child_env(...)`, `drain_stderr=False`, `register=False`, and `log_start_failure=False`; `PersistentEditor.start` starts `start_stderr_drain` (`StderrTail`, 65536 chars). `terminate()` does not call `ManagedSubprocess.close`.
- `send` and the `_proc` swap in `start` / `terminate` / `_read_loop` share `_stdin_lock`; `_stop_process` runs outside that lock. Each child gets its own `StderrTail` instance (no generation counter), so an old drain writes only into its own old tail. `_send_save` holds `_save_lock` only for the token check, then calls `send`, so the timeout path’s `terminate_persistent_editor` is outside `_save_lock`.
- MCP uses the same `QueueExecutor` / `AsyncCallback` pattern.

### Child (`pywebview`)

- **GUI thread:** `js_api` (`notify_save`, `notify_cancel`, `poll_messages`).
- **Pipe thread:** read stdin only; push `load` / `saved` / `error` / `request_save` onto per-`session_id` UI queues (JS `poll_messages`). `flush` is answered here with `flushed` and is not queued.
- **Never call `evaluate_js()` from the pipe thread` (GTK/WebView2 deadlock). JS polls `poll_messages()` ~80ms and updates Monaco.

---

## 4. Dependencies

- **Settings → Python → `scripting.python_venv_path`:** must point at the venv where you run `uv pip install pywebview`. The Monaco editor **does not** use LibreOffice’s embedded Python.
- **`pywebview`** and GUI backends in that venv. For robust cross-platform support (especially in isolated venvs on Linux/Python 3.14), the following stack is verified:
  ```bash
  uv pip install pywebview PyQt6 PyQt6-WebEngine qtpy
  ```
  - **Why:** `pywebview` requires a GUI driver. While it can use system GTK, a venv often cannot see system bindings. `PyQt6` + `WebEngine` provides a self-contained Chromium-based browser engine. `qtpy` is a mandatory shim for the `pywebview` Qt driver.
- **Linux GUI:** child inherits `DISPLAY`, `WAYLAND_DISPLAY`, `XDG_RUNTIME_DIR`, `DBUS_SESSION_BUS_ADDRESS`, `LD_LIBRARY_PATH` from the LO process. Optional `WRITERAGENT_PYWEBVIEW_GUI=qt|gtk` for [`editor_main.py`](../../plugin/scripting/venv/editor_main.py).
- **Monaco / editor UI assets (Monaco only):** Monaco `vs/` assets are served from the **`rocher`** package in the configured venv. When Monaco is selected (`scripting.python_editor: monaco`), run `uv pip install pywebview rocher` in the configured venv. (The default CodeMirror backend bundles its assets in the extension and needs only `pywebview`.)
- **`jedi`** (session 2+): optional, persistent `Environment` in child — see below.

**Note:** **Run Python Script…** opens the Python editor when the configured venv has pywebview (Python syntax highlighting, **Run** button, editor stays open after execution). `probe_webview_import` caches a successful `import webview` until the venv path changes. The probe does not run on the UI thread: `monaco_editor_available` reads the cache and arms a background worker on a cache miss; if there is no fresh row, the open uses the native editor. Failures (timeout, `OSError`, non-zero exit) are cached for `_PROBE_FAILURE_TTL_SEC` (30s) so a hung venv does not repeatedly trigger background probes on every open; installing pywebview is picked up after that TTL. The probe process is `ManagedSubprocess.run` (`capture_output=True`, `text=True`, `timeout=30`, Windows `CREATE_NO_WINDOW` via `get_subprocess_creationflags()`, no new session). If pywebview is unavailable, it falls back to the native multiline dialog in [`python_runner_ui.py`](../../plugin/scripting/python_runner_ui.py). Native **Run** schedules the venv wait with `run_in_background` (`start_native_script_run`) so the XDL dialog event thread stays responsive; document prep and result insert stay on the main thread. While the script runs, **Run** flips to **Stop** (enabled); pressing it cancels the run's `SendCancellation` scope, kills the warm worker like chat Stop, and finishes with `Script stopped.` on the status label and no Execution Error box. A vision run stopped after some images keeps those images inserted and reports Script stopped. Printed stdout is shown in an Output box even when the script also returned a value. Opening the dialog pre-warms the venv on the shared background pool (`dedicated=False`); the first Monaco spawn (`launch_monaco_editor`, only when the process is not already running) pre-warms the same way (`dedicated=False`). That legacy dialog is **modeless by default** (`scripting.native_run_script_modeless` in `writeragent.json`; set `false` for the classic modal dialog). To force native LO dialogs instead of Monaco, set `scripting.force_internal_script_editor` to `true` in `writeragent.json` (default `false`). Changing `scripting.python_venv_path` or `scripting.force_internal_script_editor` terminates the background Monaco process; only the venv-path change clears the webview probe caches. Calc **Edit Python in Cell…** uses the same flag and also falls back when pywebview is missing: native [`PythonCellEditorDialog.xdl`](../../extension/Dialogs/PythonCellEditorDialog.xdl) + [`cell_editor_ui.py`](../../plugin/calc/python/cell_editor_ui.py) (Save / Cancel / **Save without =PY()** / **Data:** / status — twin of Monaco `calc_cell` toolbar). Native cell edit does **not** need a venv. Native Run leaves a read-only-helper warning on the status label through a successful finish and does not cover it with `Running...`. Any other automatic-save warning is a Save message box before the run, and the editor text still runs. A failed venv pre-warm does not cancel opening the dialog. Built-in helper rows in the native dialog and in Monaco say to use Save As to copy one into My Scripts; `[Samples]` scripts (`LowPolySunset`, `Penguin E-Bike`) save in place to `plugin/scripting/samples/` and cannot be deleted. An extension upgrade or reinstall replaces edited sample files, so use Save As to keep a personal copy. In a git-tree developer checkout, Save on a sample modifies a tracked file in `plugin/scripting/samples/`. On a read-only install, native Run shows a Save warning box and still runs modified sample text, whereas Monaco Run surfaces the save error without running.

### Localization

The Monaco **shell** (toolbar, status line, script picker, `prompt()`/`confirm()` text) is localized via GNU gettext on the LibreOffice host — same domain as the rest of WriterAgent (`writeragent`).

- **Catalog:** [`plugin/scripting/editor_ui_strings.py`](../../plugin/scripting/editor_ui_strings.py) — all user-visible English `msgid`s wrapped in `_()`.
- **Injection:** [`launch_monaco_editor()`](../../plugin/scripting/editor_host.py) calls `enrich_monaco_load_message()` on every outbound `load` (including multi-cell reload), attaching a **`ui`** dict of pre-translated strings alongside `theme`.
- **Frontend:** [`editor_shell.js`](../../plugin/contrib/scripting/assets/editor/editor_shell.js) and [`scripts_manager.js`](../../plugin/contrib/scripting/assets/editor/scripts_manager.js) read `load.ui` via `window.waEditorUi.t()` / `fmt()` — no gettext in JS.
- **Parity:** Toolbar labels reuse the same msgids as [`PythonScriptDialog.xdl`](../../extension/Dialogs/PythonScriptDialog.xdl) and [`python_runner_ui.py`](../../plugin/scripting/python_runner_ui.py) where wording matches.
- **Calc cell save modes:** `plain_text_label` → **Save without =PY()**; the plain-save status is the `saved` frame’s `status_ok_text` (`Saved without =PY().` from `plugin/calc/python/editor.py`), not a `ui` key. The native dialog uses the same msgid in `cell_editor_ui.py` when the outcome omits `status_ok_text`. Default formula-save status is `ui.saved_default` (`Saved.`) only when the saved frame has no `status_ok_text`. (LaTeX mode reuses the IPC key `plain_text_label` for a different checkbox — see [`editor_ui_strings.py`](../../plugin/scripting/editor_ui_strings.py).)

**Out of scope:** Monaco’s built-in editor UI (Find/Replace, internal context menus) — that would require `monaco-nls` locale bundles.

---

## 5. Deferred (session 2+)

| Feature | Notes |
|---------|--------|
| Syntax validation | Debounced `compile()` on LO main thread; squiggles in Monaco |
| Range picker | `GlobalCalcRangeSelector` via pipe + main thread (**deferred**; editable textbox for data ranges shipped first) |
| Theme sync | LO VCL → `vs` / `vs-dark` + toolbar chrome (shipped in 2E via appearance.py + editor.js) |
| Flatpak/Snap spawn | `flatpak-spawn --host` (shipped in 2F via `wrap_command_for_sandbox` in `sandbox.py`) |
| Formula bar button | Optional |
| Jedi completions | Persistent `jedi.Environment` in [`editor_main.py`](../../plugin/scripting/venv/editor_main.py); JS debounce (~150ms); missing-`jedi` status hint |

### Autocompletion (Jedi)

- Run Jedi only in the **editor child**, not over the pipe on every key.
- `jedi.create_environment(sys.executable)` runs on the first completion, on that daemon thread. `EditorApi` construction and `ready` do not build it. `is_jedi_available` is only `jedi is not None`.
- A completion that finds that thread still inside `_JEDI_CALL_TIMEOUT_SEC` (5s) returns no items and does not queue. A thread still running after that budget is abandoned with its environment; the next completion creates a new one.
- Target: sub-10ms after warm-up.

---

## 6. File structure (implemented)

```text
plugin/
├── calc/
│   └── python/
│       ├── editor.py                 # Menu entry, launch bridge
│       ├── editor_context_menu.py    # Calc cell right-click entry
│       └── formula_edit.py           # Parse/rebuild =PY() formulas
├── contrib/
│   └── scripting/
│       └── assets/editor/          # Dev source only (runtime: venv rocher)
│           ├── index.html
│           ├── editor_shell.js
│           ├── backend_monaco.js
│           ├── backend_cm6.js
│           ├── scripts_manager.js  # Run Python Script picker (My Scripts + This Document)
│           └── style.css
└── scripting/
    ├── document_scripts.py         # scripts_list IPC, document-attached scripts, Monaco picker handlers
    ├── editor_errors.py              # failure_message / failure_detail
    ├── editor_host.py                # Spawn, PersistentEditor, session launch
    ├── editor_ipc.py                 # Pickle protocol 5 and session identity
    └── editor_main.py                # pywebview child entry (+ JediSession)

tests/
├── calc/
│   └── python/
│       ├── test_formula_edit.py
│       ├── test_editor_save_modes.py
│       ├── test_editor_multi_cell.py
│       └── test_editor_context_menu.py
└── scripting/
    ├── test_editor_host.py
    ├── test_editor_ipc.py
    ├── test_editor_main_closed.py
    └── test_editor_jedi.py
```

---

## 7. Manual test

1. Create or pick a venv; `uv pip install pywebview` (and any packages your `=PY()` code needs).
2. **WriterAgent Settings → Python:** set **Python venv path** to that directory (not merely “venv active” in a terminal).
3. `make deploy`, restart LibreOffice, open Calc.
4. Select any cell (empty or `=PY("result = 1")`).
5. **WriterAgent → Edit Python in Cell…** — Monaco window should open.
6. Edit, **Save** — cell should become/update `=PY("…")` and recalc; toolbar status line shows green **Status: Saved.** and stays until the next action.
7. Close the editor with the window **X** (not Cancel), reopen immediately — should **not** show “already open.”
8. Edit cell A, Save, select cell B, run **Edit Python in Cell…** again — editor reloads B’s code (no blocking dialog).
9. Right-click a cell — **Edit Python in Cell…** should appear at the bottom of the cell context menu.
10. On save error (if reproducible), toolbar shows red error text and the editor stays open.
11. **Run Python Script…** (Writer/Calc/Draw): with venv + pywebview, opens Monaco with colored Python, **Run** / **Save** / **Close** buttons (no **Data:** / **Save without =PY()** controls). **Run** executes and inserts result; **Save** persists script to config only; **Close** hides the editor. Without pywebview, the plain multiline dialog appears (no error msgbox).
12. **Run Python Script… script picker:** **New** creates a named script; **Save As** copies to **My Scripts** or **This Document**; switch between named entries — editor shows that script. Document scripts appear after My Scripts.
13. **Theme follows LO:** Change LibreOffice appearance (Tools ▸ Options ▸ LibreOffice ▸ Appearance or system dark mode with LO on "System"). Re-open editor (cell or Run Python Script). Toolbar must use matching dark/light colors; Monaco must use `vs-dark` vs `vs`; no white-on-white or black-on-black. Switching between cells re-applies current theme. Check both light and dark.
14. **Status copyable:** After **Run** (Monaco) or **Run** in the native fallback dialog, the status line text must be selectable and copyable (drag-select or Ctrl+A, then Ctrl+C). Paste into another app to confirm.

**If it fails:** the msgbox should include child stderr and a Python traceback. Also check `writeragent_debug.log` under the LO user profile (`writeragent.json` directory). Common causes: wrong venv path in Settings, pywebview not installed in *that* venv, or missing display/GTK backend on Linux.

---

## 8. Next development plan (detailed)

Session 1 proves the **pipe + subprocess + Monaco** spine. The work below is ordered by **user-visible value per risk**, not by file layout. Each phase should ship with tests and a short manual checklist before piling on the next.

### Phase 2A — Editor UX hardening (low risk, high polish)

**Goal:** Make the existing flow feel finished, not prototype.

| Task | Detail | Status |
|------|--------|--------|
| **Window lifecycle** | Wire `window.events.closed` (pywebview) to send `closed`; bridge clears session when child exits. | **Done** |
| **Save feedback** | Green status on `saved`; red status on `error` with message; editor stays open. Status line is always visible (`Status: Ready` initially; last message persists). | **Done** |
| **Context menu** | Calc cell right-click via [`editor_context_menu.py`](../../plugin/calc/python/editor_context_menu.py) (`XContextMenuInterceptor`; same dispatch URL as menubar). | **Done** |
| **stderr logging** | Continuous stderr drain thread in [`editor_host.py`](../../plugin/scripting/editor_host.py) (`editor-stderr-drain`); lines logged at debug; tail kept for failure msgboxes. | **Done** |
| **Multi-cell reload** | Editor open on cell A → Save → select B → menu again sends fresh `load` (callbacks retargeted; **Save without =PY()** / `save_as_plain` reflects whether B is inline `=PY()` vs code-only). | **Done** |

**Protocol:** no new message types required.

**Tests:** [`tests/scripting/test_editor_main_closed.py`](../../tests/scripting/test_editor_main_closed.py); optional UNO smoke “open editor on fixture sheet” only if stable in CI.

---

### Phase 2B — Real-time syntax validation (medium risk)

**Goal:** Red squiggles for invalid Python before Save, without blocking the GUI thread in the child.

**Flow:**

1. Monaco `onDidChangeModelContent` debounced (~400ms) in JS.
2. Child sends `{"type": "validate", "code": "…"}` on stdin (GUI thread is fine for writes).
3. LO pipe reader receives `validate` → `main.call(_compile_check, code)`.
4. `_compile_check` uses `compile(code, "<editor>", "exec")`; on `SyntaxError`, return `{type: "validate_result", ok: false, line, col, message}`; else `{ok: true}`.
5. LO writes result to child stdin; pipe thread → `_ui_queue` → `poll_messages` → Monaco `editor.setModelMarkers` or deltaDecorations.

**Why LO for compile:** matches what Calc will eventually run in the venv worker; catches nothing Jedi would miss for syntax-level errors. Keep validation **syntax-only** (no imports execution).

**Protocol additions:**

| `type` | Direction |
|--------|-----------|
| `validate` | child → LO |
| `validate_result` | LO → child |

**Pitfall:** flooding LO with validate while user types fast — debounce in JS **and** drop stale responses (sequence id in message).

**Tests:** pure-Python tests for `_compile_check`; no LO required.

---

### Phase 2C — Calc range picker (medium risk, high value)

**Goal:** “Insert range” inserts `Sheet1.A1:B10` (or active sheet shorthand) at the cursor — WriterAgent style, not LibrePythonista’s `lp("…")` unless we add a helper later.

**Flow:**

1. Toolbar button in `editor.js` → `api.request_range()`.
2. Child writes `{"type": "pick_range"}`.
3. LO main thread: `GlobalCalcRangeSelector` (LibrePythonista-style modal range pick; merged-cell geometry via [`get_cell_geometry`](../../plugin/calc/calc_utils.py)), format range with [`address_utils`](../../plugin/calc/address_utils.py), reply `{"type": "range_result", "text": "A1:B10"}` or cancel.
4. Child queues `range_result` → JS inserts at `editor.getPosition()`.

**Threading:** selector and all UNO on main thread only; child blocks in API method with `threading.Event` until result (same pattern as MCP `main.call` with timeout). Cap wait at 120s.

**UX:** While picker is open, Monaco can stay open behind LO modal — document z-order quirk on Wayland.

**Tests:** `@native_test` in `tests/calc/python/` — open Calc, stub or real selector if automatable; at minimum test range formatting helpers.

---

### Phase 2D — Jedi autocompletion (child-only, performance-sensitive)

**Goal:** IntelliSense that feels instant after warm-up.

**New module:** [`plugin/scripting/venv/editor_main.py`](../../plugin/scripting/venv/editor_main.py) — runs **only** in the venv child (not in LO).

```text
EditorSession.start()
  → JediSession.create(venv_python_path)  # once
on debounced complete (child GUI thread pool or worker thread)
  → Script(full_source, environment=env).complete(line, col)
  → format Completion items for Monaco
  → ui_queue.put({type: "completions", items: [...]})
```

**Rules (non-negotiable):**

- **One** `jedi.create_environment` per editor window.
- Never recreate `Environment` per keystroke.
- `jedi.Script` per request is OK; environment reuse is what buys sub-10ms.
- Do **not** RPC every keypress to LO for Jedi.

**Monaco:** register `monaco.languages.registerCompletionItemProvider('python', …)` in `editor.js`; provider calls exposed `api.complete(line, column, fullText)` which runs Jedi on a **background thread in the child** (not pipe thread) and returns when done — still must not touch `evaluate_js` off-thread; return value via pywebview expose is synchronous from JS’s view if we block expose (acceptable for 150ms debounce) or use async expose pattern if pywebview version supports it.

**Optional Phase 2D+:** LO sends `{"type": "calc_symbols", "names": ["Sheet1", …]}` once on `load` for sheet/tab completion — only if Jedi alone is insufficient.

**Deps:** document `pip install jedi` next to pywebview in Settings helper text.

**Tests:** unit tests with fixed source snippets and mocked `Environment` if needed; manual benchmark log for cold vs warm complete latency.

---

### Phase 2E — Theme sync — Monaco + toolbar automatically follows LibreOffice theme (low/medium risk)

**Shipped (2026-06).** See implementation in `plugin/framework/appearance.py`, `editor_host.py`, `editor_shell.js`, `style.css`, and `tests/framework/test_appearance.py`. The detailed design below is retained as the historical spec.

**Implemented:**
- Central `get_monaco_theme_info()` + `get_style_window()` (shared with chat `get_theme_colors` for debt reduction).
- Theme payload injected on every `load` (cell switch / reopen / Run Python Script) → fresh detection from active window's `StyleSettings`.
- `monaco.editor.setTheme()` + `body.dark`/`body.light` + matching CSS for toolbar chrome.
- Unit tests + updated host tests. Works for both editor surfaces and "no document" Run Python Script case.

**Goal (original):** The editor (Monaco code area + native toolbar chrome in the pywebview window) automatically adopts the active LibreOffice light/dark appearance (and ideally surface colors) **with no manual toggle, no separate setting, and no hard-coded assumption**. It derives the theme at open time from the running LO instance and can be extended to follow live changes.

Current state: `editor.js:377` hard-codes `theme: "vs"`. `style.css` hard-codes light grays (#ffffff, #f3f3f3, #333). No theme key is sent in any `load` message from `editor.py` or `python_runner.py`. Existing heuristic lives only in chat UI.

**Success criteria**
- Open editor while LO is Light (or System + light desktop) → toolbar light, Monaco `vs`, readable text.
- Open (or switch cell) while LO is Dark → toolbar dark, Monaco `vs-dark`.
- Same behavior for **Edit Python in Cell…** and **Run Python Script…** (and any future init-script editor).
- Colors derived live from the active document/frame's window (no global singleton assumption).
- CSS chrome (toolbar, status, inputs, script picker, buttons) updates for contrast.
- Unit tests cover the detector with mocked `StyleSettings`.
- Manual checklist passes on at least one Linux + one Windows build.
- No new user-facing "Editor theme" combobox.

---

#### 1. Theme detection in host (Python / UNO)

Create or centralize a detector. To reduce tech debt, **extract** the luminance logic from [`plugin/chatbot/rich_text.py:get_theme_colors`](../../plugin/chatbot/rich_text.py) into a shared place (recommended: `plugin/framework/appearance.py` or `plugin/scripting/editor_theme.py` for narrow scope).

Core extraction:

```python
def get_lo_style_window(doc=None, style_window=None, ctx=None):
    """Return a window that has .StyleSettings (or None)."""
    ...

def get_lo_theme_info(*, doc=None, style_window=None, ctx=None) -> dict[str, Any]:
    """Return dict suitable for IPC:
    {
      "monaco": "vs" | "vs-dark",
      "is_dark": bool,
      # Optional richer palette (hex strings or 0xRRGGBB ints)
      "bg": 0x1e1e1e,
      "fg": 0xd4d4d4,
      "toolbar_bg": ...,
      "accent": ...,
    }
    """
    # Use FieldColor / DialogColor + luminance (0.2126*R + 0.7152*G + 0.0722*B)
    # < 128 → dark
    ...
    return {"monaco": "vs-dark" if dark else "vs", "is_dark": dark, ...}
```

Adapt the exact luminance + DialogColor darkening trick already proven for chat.

Call sites get a window via the same pattern used for chat:
- From doc: `doc.getCurrentController().getFrame().getContainerWindow()`
- Or the desktop frame when no doc (Run Python Script from menu).
- Fallback to safe light values.

In launch paths (no duplication):

- [`plugin/calc/python/editor.py:_launch_editor_with_code`](../../plugin/calc/python/editor.py) — after resolving doc/cell
- [`plugin/scripting/python_runner.py:_run_python_monaco`](../../plugin/scripting/python_runner.py)
- Any init script launcher

Always do:

```python
theme = get_lo_theme_info(doc=doc, ctx=ctx)
load_msg["theme"] = theme
load_msg["monaco_theme"] = theme["monaco"]  # convenience
```

Keep the computation on the **LO main thread** (inside the `executor.call` or before send).

Add subscription in `editor_host.py` (next to the existing `config:changed` handler for venv) so that if a future "appearance changed" event is available we can push updates.

---

#### 2. Protocol (no new mandatory top-level types for v1)

On `load`:

```json
{
  "type": "load",
  ...,
  "theme": {
    "monaco": "vs-dark",
    "is_dark": true,
    "bg": 0x1e1e1e,
    "toolbar_bg": 0x252526
  }
}
```

Optional future push (while editor is open):

```json
{ "type": "theme", "monaco": "...", "is_dark": true, ... }
```

`scripts_list` etc. never carry theme.

Update the "Protocol evolution summary" table at the bottom of the doc.

---

#### 3. Child / JS side

In `editor.js`:

- After `monaco.editor.create(...)` (or inside `applyLoadMessage` for the first `load`):
  ```js
  if (msg.theme) {
    var t = msg.theme.monaco || (msg.theme.is_dark ? "vs-dark" : "vs");
    monaco.editor.setTheme(t);
    applyChromeTheme(msg.theme);
  }
  ```
- Implement `applyChromeTheme(tinfo)`:
  - `document.body.classList.toggle("dark", !!tinfo.is_dark)`
  - `document.body.classList.toggle("light", !tinfo.is_dark)`
  - Optionally set CSS custom properties on `:root` or directly style a few elements (toolbar, select, input) from the palette if richer data is present.
  - Re-apply on any subsequent `"theme"` message delivered via the poll queue.

Add support in the pipe dispatch of `editor_main.py` if needed (current generic `handleScriptsManagerMessage` + editor.js poll path already works for extra fields on known messages and new `type:"theme"`).

Update initial create to still use `"vs"` as safe default; the load will correct it immediately.

---

#### 4. CSS (style.css)

- Add class-based rules:
  ```css
  body.dark {
    background: #1e1e1e;
    color: #cccccc;
  }
  body.dark #toolbar {
    background: #252526;
    border-bottom-color: #1e1e1e;
  }
  body.dark #data-binding-input,
  body.dark #script-select { ... dark input styles ... }
  body.dark .status-ok { color: #3fb950; }
  /* dark variants for script buttons, focus rings, etc. */
  ```
- Convert repeated color literals to CSS vars where easy (`--wa-toolbar-bg`, `--wa-border`).
- Keep light as the no-class default for backward compat.
- Test high-contrast if LO reports it (map to `hc-light` / `hc-black`).

Use the script-manager colors already present (some GitHub-inspired) and supply `.dark` overrides for them.

---

#### 5. Optional richer matching (Phase 2E+)

After binary works:

- Use richer palette from `StyleSettings` (FaceColor, ButtonTextColor, etc.).
- On the JS side call `monaco.editor.defineTheme('lo-dark', { base: 'vs-dark', inherit: true, rules: [...], colors: { 'editor.background': '#...', 'editor.foreground': ..., 'keyword': '...' } })` then `setTheme('lo-dark')`.
- Pick 6–8 token colors that give Python a pleasant LO-native feel without inventing a full color scheme.
- Toolbar chrome should use the same accent for focus rings / selection if available.

Defer until the simple `vs`/`vs-dark` + chrome class is solid and tested.

---

#### 6. Live / automatic updates while the window is open

"Automatically" implies reacting when the user changes LibreOffice → Options → Appearance (or OS theme while LO is "System").

- Minimum (automatic enough for most users): every `load` message (cell switch, reopen) carries a **fresh** theme computed at send time.
- Nice-to-have: push a `{"type":"theme", ...}` when we notice a change.
  - Hook `get_event_bus()` for `"config:changed"` (some appearance keys may surface).
  - Or install a one-time listener via `com.sun.star.frame.theGlobalEventBroadcaster` if a suitable event exists for style settings.
  - Fallback: a cheap 5–10s poll inside the PersistentEditor reader (only while a session is active) that compares a signature (e.g. FieldColor) and sends delta.
- Child must handle the update without resetting editor content or cursor (just `setTheme` + `applyChromeTheme`).

Document the chosen approach and any platform caveats (Wayland vs X11 theme propagation can be delayed).

---

#### 7. Implementation order & tests inside Phase 2E

1. Extract / add `get_lo_theme_info` + unit test (pure, no UNO).
2. Wire into the two load builders; always include `"theme"`.
3. JS + CSS changes so that dark works on first open. Manual smoke: switch LO appearance, restart LO (or just the editor), verify.
4. Update `applyLoadMessage` / poll path for re-apply.
5. Add support for a pushed `"theme"` message (host can send it later).
6. Add integration-level test: `test_editor_host.py` or new `test_appearance.py` that spies the sent load and asserts `theme` key present with sensible values (mock the StyleSettings object).
7. Extend manual test checklist in §7 of this doc.
8. Update docs (this file + one sentence in `../enabling_numpy_in_libreoffice.md`).

**Unit test example sketch** (no LO needed):

```python
def test_get_lo_theme_info_dark_from_field_color():
    mock_win = MagicMock()
    mock_win.StyleSettings.FieldColor = 0x2d2d2d   # darkish
    mock_win.StyleSettings.DialogColor = 0x1e1e1e
    info = get_lo_theme_info(style_window=mock_win)
    assert info["is_dark"] is True
    assert info["monaco"] == "vs-dark"
```

Add corresponding light case and fallback test.

**UNO / native tests:** optional, only if we can drive Options change in a test runner (rare).

---

#### 8. Edge cases & platform notes

- No document open (Run Python Script from Start Center or menu) → fall back to desktop window or safe default.
- LO in high-contrast mode → map or stay with vs/vs-dark.
- "System" preference: the `StyleSettings` values already reflect what LO chose; we don't need to read the setting key separately.
- Qt WebEngine / GTK pywebview backends: colors are controlled 100% in the web content; native titlebar may follow OS but content follows us.
- Color ints are 0xRRGGBB (matches existing chat code).
- Fallback values must be light (current hard-coded) so a broken detector never produces unreadable white-on-white.
- Update title bar? pywebview title is text only; we cannot easily theme the OS frame from inside.

---

#### 9. Files likely touched

- `plugin/scripting/editor_theme.py` (new, narrow) **or** `plugin/framework/appearance.py` (debt reduction)
- `plugin/scripting/editor_host.py` (load enrichment + change listener)
- `plugin/calc/python/editor.py`
- `plugin/scripting/python_runner.py`
- `plugin/contrib/scripting/assets/editor/editor.js`
- `plugin/contrib/scripting/assets/editor/style.css`
- `tests/framework/test_appearance.py` (new) + updates to `test_editor_host.py` (historical plan text)
- `monaco-editor-dev-plan.md` (this)
- `../enabling_numpy_in_libreoffice.md` (status line)

Keep changes small. Reuse the poll / queue path — no new threads.

---

This phase is intentionally after 2A (UX solid) and can be done in parallel with parts of 2D (Jedi) because it touches a different surface (presentation, not language service).

---

### Phase 2F — Sandboxed LO installs (Flatpak/Snap) — **Shipped**

**Goal:** `Popen` from inside Flatpak can reach the host venv.

[`editor_host.py`](../../plugin/scripting/editor_host.py) wraps both the venv probe and the editor child launch (`ManagedSubprocess(..., command_wrapper=wrap_command_for_sandbox)`) with `wrap_command_for_sandbox` from [`sandbox.py`](../../plugin/scripting/sandbox.py).

**Tests:** hard to automate; maintain a manual matrix in this doc (Flatpak LO + host venv path).

---

### Phase 3 — Broader surfaces

| Item | Rationale | Status |
|------|-----------|--------|
| **Run Python Script… → Monaco** | Reuse bridge with `load` from `last_python_script_name_*` config keys; **Run** persists config and executes (not formula save). Falls back to native dialog when pywebview unavailable. Shared launcher: [`editor_host.py`](../../plugin/scripting/editor_host.py). Script picker UI: [`scripts_manager.js`](../../plugin/contrib/scripting/assets/editor/scripts_manager.js) + [`document_scripts.py`](../../plugin/scripting/document_scripts.py). | **Done** |
| **Sample scratchpad** | Removed in 0.8.64. Scripts are named only (**My Scripts**, then **This Document**). | **Removed** |
| **Formula bar button** | Needs LO UI extension research (Calc input line customization). High effort; do after context menu. Optional: double-click cell → editor when menu path is insufficient. Touch [`editor.py`](../../plugin/calc/python/editor.py), [`Addons.xcu`](../../extension/Addons.xcu). | |
| **Excel-style accelerators** | **Ctrl+Alt+Shift+F9** → **Reset Python Session**; **Ctrl+Alt+Shift+P** → **Edit Python in Cell…** per [enabling_numpy §6 shortcuts](../enabling_numpy_in_libreoffice.md#keyboard-shortcuts-and-recalc). WriterAgent [`extension/Accelerators.xcu`](../../extension/Accelerators.xcu); LibrePy [`extension-core/Accelerators.xcu`](../extension-core/Accelerators.xcu). | **Done** |
| **Tier-2 document store** | [`../enabling_numpy_in_libreoffice.md`](../enabling_numpy_in_libreoffice.md) Tier 2 (formula key + side store) is a **separate** product decision — do not mix with Monaco until formula-in-cell workflow is stable. | |
| **Core extension split** | Keep all editor code in `plugin/scripting/` + thin `plugin/calc/python/editor.py` per [`../ROADMAP.md`](../ROADMAP.md) Phase 3–4 so a future core OXT can ship `=PY()` + editor without the LLM stack. | |
| **Viz plot polish** | Plot anchor/z-order, replace-existing-chart, UNO e2e for `=PYTHON()` image insert — [Visualization](numpy-domains.md#visualization). | |

#### Historical: Sample scratchpad (removed in 0.8.64)

The picker used to have a reserved **Sample** scratchpad (`last_python_script_*` body text, `scripts_list.sample_code`). That entry was removed in 0.8.64; scripts are named only. Use **New** / **Save As**; switching named entries reloads that script.

---

### Protocol evolution summary

```text
Session 1:  ready | load | save | saved | error | closed | cancel
Phase 2B: + validate | validate_result
Phase 2C: + pick_range | range_result
Phase 2D: + completions (child-internal, optional calc_symbols from LO)
Phase 2E: load.theme (and optional pushed "theme") field (no new required top-level type)
Phase 3:  load.mode / save_label / show_plain_text / show_data_binding / status_ok_text / load.ui (no new IPC types)
         scripts_list.sample_code field (removed in 0.8.64; named scripts only)
         load.selected_script_name + scripts_list.selected_script_name (picker sync)
         select_script (child → LO: persist last_python_script_name_* on dropdown change)
```

Consider a top-level `seq: int` on all messages once 2B is in place so async validate/range responses never apply out of order.

---

### Testing strategy (cumulative)

| Layer | What to add |
|-------|-------------|
| **Unit** | `validate` compile helper; Jedi completion formatting (no LO); named-script picker in [`test_document_scripts.py`](../../tests/scripting/test_document_scripts.py) (`scripts_list.sample_code` removed in 0.8.64) |
| **Integration** | subprocess test: spawn `editor_main.py`, write `ready`/`load`, read responses (headless skip if no display); optional probe test against a fixture venv with pywebview |
| **UNO** | range picker happy path; optional “edit cell → save → recalc” one-shot |
| **Manual** | checklist in §7 extended per phase; manual Flatpak row (real-sandbox spawn cannot be automated; unit coverage is in [`test_sandbox.py`](../../tests/scripting/test_sandbox.py) / [`test_editor_host.py`](../../tests/scripting/test_editor_host.py)) |

---

### Suggested implementation order

```mermaid
flowchart TD
    A[2A UX hardening] --> B[2B Syntax validate]
    A --> C[2C Range picker]
    B --> D[2D Jedi completions]
    C --> D
    D --> E[2E Theme sync]
    E --> F[2F Flatpak spawn]
    note right of E: auto-detect from LO StyleSettings + chrome CSS
    F --> G[3 Broader surfaces]
```

**Rationale:** 2A reduces support burden immediately. 2B and 2C are the two features users ask for after “it opens.” Jedi (2D) depends on stable editor loop and should not compete with range picker for main-thread LO time. Theme sync (2E) is high-visibility polish that benefits from a solid UX base (loads, saves, status) but is otherwise independent. Flatpak and Phase 3 after core editing is trusted.

---

### Open questions (decide before large work)

1. **Auto-close on Save?** LP keeps editor open; WriterAgent today shows “Saved.” — default stay open; optional setting later.
2. **Multiple views** — plumbing is done; remaining work is UI. Prefer **windows** over tabs (see below).
3. **Monaco assets:** Monaco `vs/` files come from **`rocher`** in the configured venv (`uv pip install rocher`), needed only when Monaco is selected. Shell and CodeMirror assets live in the OXT under `plugin/contrib/scripting/assets/editor/`.
4. **Validate in child with `ast.parse` instead of LO?** Faster but diverges from worker `compile` mode — prefer LO for consistency unless latency forces child-side AST-only pass first.

### Multiple editor views (windows vs tabs)

**Shipped:** session routing. Not shipped: more than one visible buffer.

The architecture challenge (unaddressed pipe, one `on_save`, process-global dirty/pending load) is done. Extra views are a **localized UI + edge-case** job: stop calling `end_session` on the previous target when opening a new one; give each `session_id` a Monaco model or a pywebview window; cap how many stay alive; dirty on an unfocused buffer; which toolbar/status is current.

**Prefer extra windows (same child process).** `webview.start()` is one GUI loop; more windows after start are the documented pywebview pattern. Each window already has the right chrome (`applyLoadMessage` already swaps Run / picker vs **Data:** / **Save without =PY()** vs LaTeX). The point of a second view is to **see two cells or two scripts at the same time** (compare, copy with both on screen). That is the more valuable workflow.

**Tabs are a weaker substitute.** A tab strip in the existing window would let you keep several buffers, switch without losing unsaved work, and copy/paste between them easily — useful. It does **not** let you look at two chunks of code **at once**. Toolbar mixing (cell vs Run Script vs LaTeX) is also clumsier in one strip (`scripts_manager.js` is still a singleton). Do not build tabs as the main multi-buffer UI; if they ever appear, they are optional convenience on top of windows, not instead of them.

**Implementation sketch (when we do it):**

- Host: keep unfocused sessions in `PersistentEditor.sessions`; do not `end_session` + `on_closed` merely because another cell opened.
- Child: `create_window` per `session_id` (or reuse hidden windows); `poll_messages` already drains per-id queues.
- JS: almost unchanged per window (one model each). Cap 2–3. Same child, not N processes (Chromium cost).
- Do not spawn a second editor process for this.

---

### Success criteria for “editor feature complete”

- **Session 1 (done):** native LO + configured venv with pywebview: menubar **Edit Python in Cell…**, edit any selected Calc cell, Save updates `=PY()` and recalc; failures show full tracebacks.
- **Phase 2A (done):** context menu, stderr drain, multi-cell reload, persistent child reuse.
- **Phase 2E (done):** automatic theme (LO light/dark drives Monaco `vs`/`vs-dark` + full toolbar chrome via shared appearance detector).
- **Phase 2F (done):** Flatpak/Snap sandbox spawn via `wrap_command_for_sandbox` in [`editor_host.py`](../../plugin/scripting/editor_host.py).
- **Later:** syntax squiggles (2B), range picker button (2C). **2D Jedi debounce + missing-jedi hint: done.** Extra windows when we want two buffers on screen ([§2](#2-ipc-protocol-pipe), [multiple views](#multiple-editor-views-windows-vs-tabs)).
- `make test` green; typecheck clean; no UNO calls off main thread in bridge code paths.

### Session 1 behavior reference

| Topic | Behavior |
|-------|----------|
| Cell selection | Uses sheet controller selection ([`editor.py`](../../plugin/calc/python/editor.py)), same idea as Calc extend/edit |
| Empty / non-PYTHON cells | Editor opens; Save (default) writes `=PY("code")` / `=PY("code")`; with **Save without =PY()** checked, writes raw script via `setString` |
| **Save without =PY()** | Checkbox (`save_as_plain`): checked → `setString` only, **Data:** disabled; unchecked → rebuild `=PY("…")` formula with optional data suffix. The Data field stays enabled and is still saved while following a code-cell ref. Checkbox label is `plain_text_label` in `editor_ui_strings.py`. Plain-save status is `status_ok_text` on the saved frame from `editor.py` (`Saved without =PY().`). |
| Load source | Inline PYTHON → stripped `code`; code-only cell → `getString()`; Monaco never shows `=PY()` |
| Data ranges | Editable toolbar textbox (`data_binding` on load/save); written into `=PY("code"; …)` suffix via [`formula_edit.py`](../../plugin/calc/python/formula_edit.py); single range → `data`, multiple comma/semicolon-separated → `ranges` |
| Formula strings | Reads `getFormula()`, `FormulaLocal`, `Formula`; normalizes leading `=`, array braces, smart quotes |
| Unparsed PYTHON (e.g. `=PY(A1; B1)`) | Blocked with msgbox — cannot safely preserve data args |
| Sessions | One **persistent child** process; **N host sessions** keyed by `session_id`. Simple UI: one **focused** view — switching editors sends `load` and ends the previous session. Any dirty mode confirms first (`request_save`, then load, or discard, or cancel). Same cell/script target reuses `session_id`. WM close hides the window, drops that session, process stays warm. |
| Child stderr | `start_stderr_drain` (`editor-stderr-drain`) writes into a per-process bounded `StderrTail` (65536 chars) for failure dialogs (`read_stderr_tail()`) and closes stderr at EOF; the reader debug-logs `finish_text(1.0)` on exit. |
| Child `sys.path` | [`editor_main.py`](../../plugin/scripting/editor_main.py) bootstraps repo root so `plugin.scripting.editor_ipc` imports |
| Save errors to UI | Bridge sends `error` + `traceback` to child; red toolbar status (Phase 2A) |
| Formula function name | Always English `PYTHON`; localized tokens are a bug, not supported |

### Run Python Script behavior reference (Phase 3)

| Topic | Behavior |
|-------|----------|
| Script Categories | Named scripts only: **My Scripts** (JSON `saved_python_scripts`), **This Document** (document UserDefinedProperties), and Built-in Helpers (Vision/Viz/Text/Symbolic). No unnamed scratchpad. |
| Initial load | `load.code` and `load.selected_script_name` from [`resolve_run_script_selection()`](../../plugin/scripting/document_scripts.py) (`last_python_script_name_*` → script body). `scripts_list` repeats `selected_script_name`; JS syncs the dropdown without overwriting editor text on first populate. |
| Picker selection persist | User changes dropdown → `select_script` IPC → `set_config(last_python_script_name_*)` (same as native XDL `_ScriptSelectListener`). |
| Switch script | `onDropdownChange` loads from `scriptIndex[name].code` (from `scripts_list.sections`, updated in place by `script_stored` after a Run stores a script). |
| Save | Intercepted in `scripts_manager.js` → `save_script` IPC with a `request` number (user or document origin; `requested: true` during `request_save`, which locks the editor until `load_follows` + `load`, the matching `scripts_list`, or an error). |
| Run | Sends `save` (`action: "run"`) with the shown script's `script_name` from `waShownScript()`; an empty name runs without storing (`persisted: false`); a name that is no longer in the list is refused by the host. |
| New | Saved first (`save_script` IPC with the starter template); the editor switches to the new script only when `scripts_list` confirms it (and the active script and buffer are unchanged); a failure leaves script and text unchanged. |
| Delete | Intercepted in `scripts_manager.js` → `delete_script` IPC (user or document origin) after confirmation. |

---

## 9. Alternative: Embedded Writer as Python Editor (Research Notes)

Feasibility analysis for replacing Monaco/pywebview with an embedded Writer document (hidden-doc HTML import / paste patterns from the RichTextControl chat sidebar, or a visible frame in a modal dialog) as the Python code editing surface. Preserved here for future reference.

---

### What stays unchanged (editor-agnostic)

- **Formula parser** ([`formula_edit.py`](../../plugin/calc/python/formula_edit.py)) — purely string-level `=PY()` decomposition/reconstruction. No changes needed.
- **Cell resolution** (`editor.py`: `_get_active_calc_cell`, `_load_cell_editor_code`) — finding the active cell and extracting initial code.
- **Save logic** (`editor.py`: `apply_cell_save`; `formula_edit.py`: `build_editor_formula_save`) — writing code back to the cell.
- **Auto-imports** (`venv_sandbox.py`: `apply_auto_imports`) — reusable with any completion backend.

### What gets eliminated

- `editor_main.py`, `editor_bridge.py`, `editor_protocol.py` — the entire subprocess + IPC pipe layer.
- `editor_launcher.py` / `editor_session_launch.py` — venv probing and process spawn.
- `plugin/contrib/scripting/assets/editor/` — dev source for WriterAgent shell files; runtime assets from venv `rocher`.
- The pywebview dependency (and the requirement for a configured venv just to open the editor).
- The persistent child process lifecycle, stderr drain thread, and warm-reuse logic.

### Easy (already proven by the RichTextControl chat sidebar)

| Task | Notes |
|------|-------|
| Hidden Writer doc for formatted paste | Hidden-doc + copy pattern in `rich_text_control.py` / `append_rich_text_with_span` in `rich_text.py` |
| Loading code into it | `text.setString(code)` |
| Extracting code from it | `text.getString()` |
| Monospace font | Set `CharFontName = "Liberation Mono"` on the Standard paragraph style |
| Save/Cancel buttons | Standard XDL dialog hosting the embedded Writer frame + toolbar area |
| Theme-aware background | `get_theme_colors()` from `rich_text.py` |
| No subprocess/IPC | Direct in-process calls; huge architectural simplification |

### Medium difficulty

| Task | Notes |
|------|-------|
| **Python syntax highlighting** | Use stdlib `tokenize` module to map token types → Writer character styles (keyword=blue, string=green, comment=gray, etc.). Apply via `XTextCursor` + `CharColor`. |
| **Re-tokenization on edit** | Attach an `XModifyListener`; debounce and re-tokenize only changed lines. **Key insight:** the realtime grammar checker's proofreader callback ([`grammar_proofread_text.py`](../../plugin/writer/locale/grammar_proofread_text.py)) already solves this exact pattern — paragraph-level change detection, background processing, and applying results back to ranges. The same `XProofreadListener` / work-queue architecture could drive syntax coloring with minimal adaptation. |
| **Performance** | Re-styling the entire document on every keystroke will flicker/lag. Incremental (per-paragraph) re-tokenization + the grammar queue's dedup/supersede pattern keeps it fast. |
| **Code aesthetics** | Writer's default paragraph spacing, line spacing, and text boundaries are prose-oriented. Needs tuning: zero `ParaTopMargin`/`ParaBottomMargin`, tight line spacing, hidden boundaries. |

### Hard (significant effort)

| Task | Notes |
|------|-------|
| **Autocompletion UI** | Writer has no built-in autocomplete dropdown for arbitrary content. Options: (a) custom positioned `XListBox` popup near the cursor, (b) a floating XDL dialog with a list, (c) abuse Writer's own AutoComplete word list (limited). Jedi can run in-process (no pipe needed) but needs a background thread to avoid blocking the main thread. |
| **Line numbers** | No built-in mechanism for an embedded Writer doc. Would need a side panel or paragraph-prefix hack. |
| **Bracket matching** | Must be implemented from scratch — scan for matching `()[]{}` and apply a highlight character style. |
| **Auto-indent** | Writer's autocorrect is prose-oriented. Would need a `XKeyListener` intercepting Enter/Tab to insert appropriate whitespace based on the previous line's indentation and trailing `:`. |
| **Tab → spaces** | Writer tab inserts a tab stop. Need to intercept Tab key and insert 4 spaces instead. |
| **Block selection / multi-cursor** | Not possible in Writer. |
| **The shutdown crash** | Sidebar-parented embedded Writer (removed from chat) had VCL exit crashes. A **modal** dialog hosting an embedded frame has explicit lifecycle and may avoid that; the shipped chat path uses **hidden** Writer docs only (no nested `swriter` in the panel). |

### Trade-off summary

| | Monaco (current) | Writer-embedded |
|---|---|---|
| Syntax highlighting | Excellent (built-in Python tokenizer) | DIY via `tokenize` + CharColor (medium effort, likely inferior) |
| Autocompletion | Full Monaco CompletionProvider | Custom popup from scratch (hard) |
| Code editing UX | Professional IDE-grade | Prose editor repurposed for code (workable but not great) |
| Dependency | Requires pywebview + venv | Zero external deps |
| Architecture | Subprocess + IPC (complex) | In-process (simple) |
| Shutdown | Clean (separate process) | Inherits VCL lifecycle issues (unless modal dialog) |
| Startup time | ~2s first launch (warm after) | Instant (in-process) |
| Bundle size | Zero in OXT; all editor static assets via `rocher` in user venv | Zero |

### When this might make sense

- If pywebview proves too fragile across distros/Flatpak/Wayland.
- If the goal shifts to "lightweight quick-edit" rather than "IDE-grade editor" (e.g., a modal dialog for short snippets that doesn't need full autocomplete).
- If the grammar proofreader's infrastructure is already mature enough that wiring it for syntax highlighting is low marginal effort.

### Recommendation

For a **minimal viable Writer-based editor** (no autocomplete, basic syntax highlighting only), the effort is moderate — perhaps 3–5 days given the sidebar embedding is already proven and the grammar queue pattern exists. For feature parity with Monaco (autocomplete, bracket matching, line numbers), the effort is 2–4 weeks and the result would still feel inferior to a real code editor. The sweet spot may be a hybrid: use the Writer-embedded approach for the "Run Python Script" quick-edit dialog (where full IDE features aren't critical), and keep Monaco for the Calc cell editor where users write longer code.

---

## 10. Document-attached scripts (shipped)

**Status:** Shipped (2026-05, updated 2026-08). Named scripts stored in document `UserDefinedProperties` as `WriterAgentDocumentPythonScripts` (UTF-8 JSON envelope). The Monaco script picker presents sections in order: **My Scripts** (local user library in `writeragent.json`), **This Document** (attached scripts, omitted if empty; list, selection, Save/Delete, and the New/Save As overwrite check use the same `[Doc]` display name as the native picker, while the property key stays the raw name), followed by trusted helper domains (**Vision Helpers**, **Math Helpers**, **Units Helpers**, **Analysis Helpers**, and the rest: **SQL**, **Viz**, **Quant**, **Optimize**, **Forecast**). New and Save As use the attach checkbox to store a script on this document; leaving it unchecked stores My Scripts. There is no separate Attach or Copy button. On a read-only document (or unwritable properties), every saver (the native dialog's Save and Run, the picker's Save, and Monaco Run / Save) fails with the document's read-only sentence and writes nothing to My Scripts; both pickers share one success sentence per event (`script_saved_message`, `"Script '%s' deleted."`). Save As prefills the stored name, not the `[Doc]` or helper display label. An envelope that does not parse is reported as unreadable and left unchanged. An envelope whose `version` is not 1 is reported as an unsupported format and left unchanged. There is no overwrite control.

**Implementation:** [`document_scripts.py`](../../plugin/scripting/document_scripts.py) (`save_script_to_origin`, `delete_script_from_origin`), [`domain_registry.py`](../../plugin/scripting/domain_registry.py), [`editor_host.py`](../../plugin/scripting/editor_host.py) IPC, [`scripts_manager.js`](../../plugin/contrib/scripting/assets/editor/scripts_manager.js). **Tests:** [`test_document_scripts.py`](../../tests/scripting/test_document_scripts.py), [`test_domain_registry.py`](../../tests/scripting/test_domain_registry.py), [`test_document_scripts_uno.py`](../../tests/scripting/test_document_scripts_uno.py).

User workflow and feature context: [../enabling_numpy_in_libreoffice.md §3 Monaco](../enabling_numpy_in_libreoffice.md#monaco-editor--run-python-script) and [§7 document-attached scripts](../enabling_numpy_in_libreoffice.md#run-python-script--document-attached-scripts).

## Open

- `[feature M few]` Real-time syntax validation: debounced `compile()` check on the LibreOffice side with red squiggles in Monaco and stale-response dropping. (§ Phase 2B — Real-time syntax validation (medium risk))
- `[feature M few]` Calc range picker button in the editor that inserts a range such as `Sheet1.A1:B10` at the cursor using `GlobalCalcRangeSelector`. (§ Phase 2C — Calc range picker (medium risk, high value))
- `[feature L few]` Show more than one editor buffer at once by routing extra sessions to extra pywebview windows in the same child process, capped at 2 or 3. (§ Multiple editor views (windows vs tabs))
- `[feature L few]` Formula bar button or double-click-cell entry to open Edit Python in Cell, which needs research into Calc input line customization. (§ Phase 3 — Broader surfaces)
- `[idea S few]` Optional setting to auto-close the editor on Save instead of staying open. (§ Open questions (decide before large work))
- `[idea S few]` Send sheet and tab names from LibreOffice to the editor on load for sheet-name completion if Jedi alone is not enough. (§ Phase 2D — Jedi autocompletion (child-only, performance-sensitive))
- `[fidelity S few]` Viz plot z-order polish (cell anchoring and replace-existing-chart slot reuse are shipped in `plugin/calc/python/image_egress.py`, and UNO end-to-end tests are shipped in `tests/calc/python/test_function_uno.py` and `tests/calc/python/test_image_egress_uno.py`; `ZOrder` handling is still missing). (§ Phase 3 — Broader surfaces)
- `[idea L few]` Embedded-Writer Python editor as a lightweight quick-edit surface for Run Python Script if pywebview proves too fragile. (§ 9. Alternative: Embedded Writer as Python Editor (Research Notes))
- `[eng S few]` Ask before a successful `New` replaces unsaved script edits (`FU-CALC-PY-SCRIPTS` row 2350), and stop a failed Delete from replacing the script editor text (`FU-CALC-PY-SCRIPTS` row 2351).
- `[eng M few]` Add an in-process interrupt (child control channel + non-pool-thread cell runner) so Run Python Script Stop does not kill the shared kernel and drop state for every document (`[3628]`), and redesign venv-worker cancellation for close and Stop (`[4577]`).
- `[fidelity S few]` Make Monaco Run warn-and-run on a sample save failure like the native dialog (`[3638]`), and add a `Save As` stale check to the native XDL dialog so `[Doc]` edits after `Save As` do not land in the new file (`[4539]`).
- `[eng S few]` Editor host follow-ups: fix the test docstring about `StderrTail` (`[4705]`), audit whether a writer thread can be left in `stdin.write` after a timeout (`[4713]`), and move UI-thread terminate calls onto a worker (`[4729]`).
